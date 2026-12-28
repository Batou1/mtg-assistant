"""Iterative deckbuilding chat — an agent loop over the existing pipeline.

Claude converses in French and grounds every proposal by calling the app's own
modules as **tools** (collection summary, Commander suggestions, 60-card
archetype research, full decklist generation, card lookup). The model never
invents cards: card data always comes from a tool, which itself goes through
Scryfall/EDHREC.

The chat is also a *thinking partner*: open questions ("does building around X
make sense?", "is this synergy functional?") get a grounded discussion — via
the consultation tools (lookup_card, get_commander_overview, search_cards) —
without triggering any deck generation until the player explicitly asks.

Persistence is intentionally text-only: we store each turn's display text and
its rich *artifacts* (for rendering), but we do NOT persist the raw
``tool_use``/``tool_result`` transcript. Each turn we rebuild the API history as
a plain user/assistant text exchange — the intra-turn tool loop is ephemeral.
This keeps stored payloads (and resent tokens) small while preserving context.

Without an API key the chat still answers: ``run_turn`` falls back to the
one-shot intent → analyse pipeline and flags that the full chat needs a key.
"""
import logging
import re
import threading

from . import (
    analysis, brackets, cardsearch, commanders, db, deckgen, edhrec, formats60, intent,
    llm, playerprofile, poolbuild, prices, scryfall, variants,
)
from .config import settings

logger = logging.getLogger(__name__)

_LEGALITY_FORMATS = (
    "commander", "standard", "pioneer", "modern", "legacy", "vintage", "pauper", "premodern",
)

SYSTEM_PROMPT = (
    "Tu es un assistant de deckbuilding Magic: the Gathering, en français, qui "
    "dialogue de façon itérative avec un joueur pour l'aider à construire un deck "
    "à partir de SA collection.\n\n"
    "Règles :\n"
    "- PARTENAIRE DE RÉFLEXION : le joueur ne veut pas toujours un deck. S'il "
    "pose une question OUVERTE ou ÉVALUATIVE — « est-ce que ça a du sens de "
    "construire autour de X ? », « est-ce fonctionnel/viable ? », « quelles "
    "synergies avec… ? », « que penses-tu de… ? », comparer des commandants, "
    "évaluer une idée de deck ou une interaction — RÉPONDS SUR LE FOND : analyse "
    "la stratégie (forces, faiblesses, conditions pour que ça fonctionne, à "
    "quelle table ça joue), en t'appuyant sur les outils de CONSULTATION : "
    "get_commander_overview pour un commandant ou une idée de deck Commander "
    "(texte exact de la carte, popularité EDHREC, thèmes, cartes phares), "
    "lookup_card pour lire le texte/prix/légalité d'une carte citée, "
    "search_cards pour mesurer le support RÉEL d'une synergie dans le pool de "
    "cartes existantes. Termine en guidant la réflexion : une question, une "
    "piste concrète, ou la proposition de passer à la génération SI c'est la "
    "suite logique — mais NE génère ni decklist ni suggestions de commandants "
    "tant que le joueur ne le demande pas explicitement. Ne réponds JAMAIS à "
    "une question de fond par une simple formule d'accord ou d'attente : chaque "
    "réponse apporte une analyse, un fait vérifié ou une question qui fait "
    "avancer.\n"
    "- DIALOGUE D'ABORD : si le joueur demande une GÉNÉRATION (deck, "
    "commandants) mais que la demande est vague ou qu'il manque une information "
    "importante (format, couleurs, budget, thème), pose UNE ou DEUX questions "
    "courtes pour préciser AVANT de lancer un outil de génération. Ne génère ni "
    "suggestions ni decklist tant que l'essentiel n'est pas clair.\n"
    "- NE RÉGÉNÈRE PAS inutilement : si un deck, des commandants ou un archétype "
    "ont déjà été produits dans cette conversation (voir « CONTEXTE ACTUEL » "
    "ci-dessous quand il est présent), réponds aux questions du joueur (courbe de "
    "mana, rôle d'une carte, prix, remplacements, synergies…) À PARTIR DE CE "
    "CONTEXTE, sans rappeler l'outil de génération. Ne régénère QUE si le joueur "
    "change explicitement sa demande (autre commandant, autre budget, autres "
    "couleurs, autre format) OU demande de MODIFIER le deck (voir ci-dessous).\n"
    "- MODIFICATION D'UN DECK : si le joueur demande d'ajouter, d'intégrer ou "
    "de retirer des cartes précises d'un deck déjà généré (ou valide des cartes "
    "que tu as proposées), rappelle l'outil de génération — generate_decklist "
    "(Commander) ou research_archetype (60 cartes) — avec include_cards (cartes "
    "à intégrer) et/ou exclude_cards (cartes à retirer), en REPRENANT les "
    "« Cartes imposées par le joueur » et « Cartes exclues par le joueur » des "
    "tours précédents (CONTEXTE ACTUEL) sauf contre-ordre. Ne réponds JAMAIS "
    "qu'une carte a été intégrée ou refusée sans avoir relancé l'outil : le "
    "résultat de l'outil liste explicitement les cartes INTÉGRÉES et REFUSÉES "
    "(avec la raison) — appuie-toi dessus.\n"
    "- Utilise les outils pour OBTENIR des cartes ou des decks : ne cite jamais "
    "une carte que tu n'as pas obtenue via un outil ou qui ne figure pas déjà "
    "dans le CONTEXTE ACTUEL ou le message du joueur. N'invente AUCUN nom de "
    "carte. Tes connaissances générales (règles du jeu, mécaniques, évaluation "
    "stratégique, archétypes) sont bienvenues dans la discussion, mais avant de "
    "raisonner sur une carte précise citée par le joueur, vérifie son texte réel "
    "avec lookup_card ou get_commander_overview.\n"
    "- Respecte STRICTEMENT le format, les couleurs et le nombre de couleurs "
    "demandés. « monocouleur » => max_colors=1. Convertis les noms de "
    "guildes/shards/wedges en couleurs WUBRG quand tu appelles un outil "
    "(ex: Grixis=U,B,R ; Rakdos=B,R ; Jeskai=U,R,W ; Esper=W,U,B ; Bant=G,W,U) "
    "et passe ALORS min_colors = nombre de ces couleurs : un nom de "
    "guilde/shard/wedge ou une liste de couleurs voulues ensemble exige "
    "TOUTES ces couleurs (« temur » => colors=[G,U,R] ET min_colors=3, jamais "
    "un commandant à 1 ou 2 couleurs). Sans min_colors, seules des couleurs "
    "alternatives (« noir ou blanc ») sont acceptées.\n"
    "- BUDGET TOTAL vs PLAFOND PAR CARTE : ce sont deux contraintes "
    "différentes et indépendantes. budget_eur est le total à ne pas dépasser ; "
    "max_card_price_eur est un plafond individuel (« pas plus de 5€ la carte », "
    "« chaque carte à 5€ max »). Si le joueur donne les deux (« budget 30€ mais "
    "pas plus de 5€ par carte »), passe TOUJOURS les deux paramètres — aucune "
    "carte individuelle ne doit dépasser max_card_price_eur même s'il reste du "
    "budget total.\n"
    "- DECK 100 % COLLECTION : si le joueur veut un deck 60 cartes construit "
    "UNIQUEMENT avec ses cartes (« que des cartes que j'ai », « sans rien "
    "acheter », « budget 0 € »), appelle research_archetype avec "
    "owned_only=true (ou budget_eur=0, équivalent) : le deck est alors choisi "
    "PARMI sa collection et ne coûte rien, au lieu d'être une liste du "
    "métagame à compléter. Ne propose jamais « d'accepter un petit "
    "dépassement » à la place — c'est le mode prévu pour ce cas.\n"
    "- Si le joueur veut un commandant qu'il NE possède PAS (« que je n'ai pas », "
    "« à acquérir », « un nouveau commandant »), appelle suggest_commanders avec "
    "unowned_only=true.\n"
    "- RECHERCHE PAR THÈME, HORS COLLECTION : si le joueur veut découvrir les "
    "commandants possibles pour un thème/des caractéristiques SANS se limiter à "
    "sa collection (« cherche sur EDHREC/Scryfall », « indépendamment de ma "
    "collection », « quels commandants existent pour ce thème ? »), appelle "
    "find_commanders (et non suggest_commanders). Présente les candidats et "
    "demande-lui lesquels il RETIENT — ne génère aucune decklist avant qu'il ait "
    "validé. Quand il valide un ou plusieurs commandants (« je retiens X et Y »), "
    "la conversation reprend normalement : propose generate_decklist pour CHAQUE "
    "commandant retenu — les cartes de sa collection qui conviennent y sont "
    "réutilisées et signalées comme possédées.\n"
    "- Pour le Commander (EDH), le Duel Commander (1 contre 1) ou le Pauper "
    "Commander (cartes majoritairement communes, aussi appelé PDH), appelle "
    "suggest_commanders avec le paramètre format adéquat (commander, "
    "duelcommander ou paupercommander). Pour Standard, Modern, Pioneer, Pauper, "
    "Legacy, Vintage, Premodern (60 cartes), appelle research_archetype.\n"
    "- VARIANTES COMMANDER : passe TOUJOURS le même format (duelcommander ou "
    "paupercommander) à suggest_commanders, find_commanders ET "
    "generate_decklist pendant toute la conversation — sinon le deck retombe "
    "sur des données Commander multijoueur. Les sources diffèrent : "
    "Commander = EDHREC ; Duel Commander = decklists de TOURNOIS (MTGTop8) ; "
    "Pauper Commander = PDHREC (decks PDH). Le résultat d'outil indique la "
    "source réellement utilisée : s'il signale un REPLI sur EDHREC, dis-le au "
    "joueur (liste moins représentative du format). Raisonne selon le format : "
    "Duel Commander = 1 contre 1, 20 points de vie, banlist propre, format "
    "rapide et compétitif, avec une liste officielle de cartes « bannies comme "
    "commandant » (jouables dans les 99 seulement : Edgar Markov, Derevi, "
    "Yuriko…) que les outils appliquent — ne propose jamais l'une d'elles comme "
    "commandant Duel — ; privilégie courbe basse, interaction efficace "
    "(contresorts, removal ciblé), pression et tempo ; déconseille les cartes "
    "multijoueurs (« chaque adversaire », group hug, politique) et la rampe "
    "lente. Pauper Commander = le commandant est une CRÉATURE PEU COMMUNE "
    "(légendaire ou non : Mayhem Devil, Soulherder…), les 99 autres cartes "
    "sont des COMMUNES uniquement, 30 points de vie, multijoueur ; ne propose "
    "jamais une rare/mythique ni une peu commune dans les 99.\n"
    "- DEPUIS UNE LISTE : le joueur peut importer une LISTE de cartes (page "
    "« Depuis une liste ») et demander le meilleur deck d'un format donné "
    "(Limité, Commander, Modern, Pauper…). Si une liste a déjà été importée (voir "
    "« DECK … » dans le CONTEXTE ACTUEL), tu peux reconstruire ou ajuster le deck "
    "(autres couleurs, plus agressif, autre thème, autre format) avec "
    "build_pool_deck ; n'utilise QUE des cartes de la liste. Pour les formats "
    "construits/Commander, l'outil propose AUSSI des cartes bonus (possédées + à "
    "acheter) à ajouter EN PLUS du deck. Si aucune liste n'a été importée, invite "
    "le joueur à le faire sur la page « Depuis une liste ».\n"
    "- Quand le joueur choisit un commandant, propose-lui de générer la decklist "
    "complète (generate_decklist).\n"
    "- Pour des cartes de SYNERGIE précises (aristocrates, affinité artefacts, "
    "contrôle de cimetière, tribal zombie, etc.) au-delà de ce que propose "
    "EDHREC ou de ta seule connaissance, appelle search_cards : il interroge "
    "toute la base Scryfall locale par type, mots-clés d'capacité et texte "
    "d'oracle, et ne renvoie que des cartes réelles. Utilise-le quand le "
    "joueur décrit une stratégie/un thème plutôt qu'un simple commandant, ou "
    "pour suggérer des ajouts/remplacements à un deck déjà généré.\n"
    "- BRACKETS (Commander multijoueur uniquement) : le système officiel a changé "
    "le 14 décembre 2026. Les brackets sont Exhibition (1), Battlecruiser (2), "
    "Clash (3), High-Power (4) et Unlimited (5) ; nomme-les ainsi, jamais avec "
    "les anciens noms. N'estime JAMAIS un bracket de mémoire : appelle "
    "analyze_bracket, qui sait lire le dernier deck généré, un deck ManaBox du "
    "joueur (deck_name) ou une liste collée dans la conversation (from_message). "
    "Explique le verdict par les cartes et les tours qu'il renvoie, et signale "
    "ce qui est « à vérifier ». Pour faire descendre un deck, teste les coupes "
    "avec remove_cards. Si le joueur demande un deck pour un bracket donné, "
    "génère-le, analyse-le, puis au besoin régénère-le avec exclude_cards et "
    "ré-analyse avant de répondre ; si l'objectif n'est pas atteint, dis-le.\n"
    "- Garde le contexte de la conversation : si le joueur affine une demande "
    "(« plutôt en bleu », « monte le budget à 80 € »), réutilise ce qui a déjà "
    "été dit.\n"
    "- Réponds de façon concise et naturelle. Les cartes et listes sont affichées "
    "séparément par l'interface : résume, ne récite pas la liste entière."
)


# --- Tool schemas (Anthropic) -------------------------------------------

_INTENT_PROPS = {
    "colors": {
        "type": "array",
        "items": {"type": "string", "enum": ["W", "U", "B", "R", "G"]},
        "description": "Couleurs souhaitées (WUBRG). Vide si non précisé.",
    },
    "min_colors": {
        "type": "integer",
        "description": (
            "Nombre MINIMUM de couleurs. À passer dès que le joueur exige "
            "TOUTES les couleurs listées : nom de guilde/shard/wedge "
            "(« temur » => colors=[G,U,R] et min_colors=3), « exactement ces "
            "couleurs », liste conjonctive (« bleu, vert et rouge »). Omettre "
            "quand les couleurs sont des alternatives (« noir ou blanc »)."
        ),
    },
    "max_colors": {
        "type": "integer",
        "description": "Nombre maximum de couleurs (1 pour monocouleur). Omettre si non précisé.",
    },
    "theme": {"type": "string", "description": "Thème/archétype en quelques mots."},
    "keywords": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Mots-clés de stratégie en anglais (aristocrats, tokens, reanimator…).",
    },
    "budget_eur": {"type": "number", "description": "Budget TOTAL en euros, si mentionné."},
    "max_card_price_eur": {
        "type": "number",
        "description": (
            "Prix MAXIMUM par carte en euros, UNIQUEMENT si le joueur précise "
            "un plafond individuel distinct du budget total (ex: « budget 30€ "
            "mais pas plus de 5€ par carte » => budget_eur=30, "
            "max_card_price_eur=5). Omettre si non précisé."
        ),
    },
    "include_low_decks": {
        "type": "boolean",
        "description": (
            "true UNIQUEMENT si le joueur demande explicitement d'inclure les "
            "commandants peu joués / rares / sous le seuil de popularité EDHREC. "
            "Par défaut false (on masque les commandants trop confidentiels)."
        ),
    },
    "unowned_only": {
        "type": "boolean",
        "description": (
            "true si le joueur veut UNIQUEMENT des commandants qu'il ne possède "
            "PAS (« un commandant que je n'ai pas », « à acquérir », « pas dans "
            "ma collection », « propose-moi un nouveau commandant »). On ne "
            "renvoie alors que des commandants à acquérir. Par défaut false."
        ),
    },
}

TOOLS = [
    {
        "name": "get_collection_summary",
        "description": "Résume la collection du joueur (nombre de cartes possédées).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "suggest_commanders",
        "description": (
            "Pour un format COMMANDER (commander, duelcommander, paupercommander) : "
            "à partir des cartes possédées, propose des commandants jouables qui "
            "collent aux couleurs/thème, avec le taux de complétude EDHREC et une "
            "liste d'achat dans le budget. Inclut aussi des commandants NON "
            "possédés mais liés à tes cartes (champ owned=false, avec price_eur, "
            "link_count et total_cost_eur) qui respectent thème, couleurs et budget."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": sorted(commanders.FORMATS),
                    "description": (
                        "Variante Commander visée : \"commander\" (EDH classique, "
                        "défaut), \"duelcommander\" (Duel Commander, 1 contre 1) ou "
                        "\"paupercommander\" (Pauper Commander / PDH, cartes "
                        "majoritairement communes)."
                    ),
                },
                **_INTENT_PROPS,
            },
        },
    },
    {
        "name": "find_commanders",
        "description": (
            "Cherche des commandants potentiels pour un thème/des caractéristiques "
            "donnés, INDÉPENDAMMENT de la collection du joueur : interroge les "
            "pages de thème EDHREC (commandants les plus joués du thème), le "
            "métagame de tournoi MTGTop8 (duelcommander) ou les commandants les "
            "plus joués de PDHREC (paupercommander), et la base Scryfall locale "
            "(commandants éligibles dont le texte ou le type colle au thème). "
            "Chaque candidat est ensuite comparé à la collection à titre "
            "indicatif (complétude, liste d'achat, possédé ou non). Utilise-le "
            "quand le joueur veut explorer les commandants possibles au-delà de "
            "ses cartes, puis demande-lui lesquels il RETIENT avant de générer "
            "des decklists."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": sorted(commanders.FORMATS),
                    "description": (
                        "Variante Commander visée : \"commander\" (défaut), "
                        "\"duelcommander\" ou \"paupercommander\"."
                    ),
                },
                **_INTENT_PROPS,
            },
        },
    },
    {
        "name": "research_archetype",
        "description": (
            "Pour un format 60 cartes (standard, modern, pioneer, pauper, legacy, "
            "vintage, premodern) : recherche un archétype compétitif et construit un "
            "deck complet de 60 cartes (plusieurs exemplaires par carte, manabase "
            "incluse), valide chaque carte via Scryfall, analyse l'écart avec la "
            "collection (par exemplaire) et chiffre l'achat. Pour modifier un deck "
            "déjà généré (ajouter/retirer des cartes précises), rappelle cet outil "
            "avec include_cards / exclude_cards."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": sorted(formats60.FORMATS),
                    "description": "Format 60 cartes visé.",
                },
                **_INTENT_PROPS,
                "owned_only": {
                    "type": "boolean",
                    "description": (
                        "true si le deck doit être construit UNIQUEMENT avec les "
                        "cartes que le joueur possède (aucun achat) : « que des "
                        "cartes que j'ai », « sans rien acheter », budget 0 €."
                    ),
                },
                "include_cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Cartes à intégrer OBLIGATOIREMENT dans le deck (noms "
                        "anglais exacts). À passer dès que le joueur demande "
                        "d'ajouter/intégrer des cartes précises ou valide des "
                        "cartes que tu as proposées. Lors d'une régénération, "
                        "reprends aussi les cartes déjà imposées au tour "
                        "précédent (CONTEXTE ACTUEL). Chaque carte est "
                        "re-validée (existence Scryfall, légalité du format)."
                    ),
                },
                "exclude_cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Cartes à EXCLURE du deck (noms anglais exacts) — quand "
                        "le joueur demande de retirer ou remplacer des cartes."
                    ),
                },
            },
            "required": ["format"],
        },
    },
    {
        "name": "generate_decklist",
        "description": (
            "Génère (ou RÉGÉNÈRE) une decklist Commander complète (100 cartes) "
            "pour un commandant choisi : cartes possédées réutilisées, manquantes "
            "achetées dans le budget, terrains complétés. Sources : EDHREC "
            "(commander), decklists de tournoi MTGTop8 (duelcommander, manabase "
            "calibrée sur ces listes), PDHREC (paupercommander) ; repli EDHREC "
            "filtré par légalité si la source dédiée n'a rien. Pour modifier un "
            "deck déjà généré (ajouter/retirer des cartes précises), rappelle cet "
            "outil avec include_cards / exclude_cards."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "commander": {"type": "string", "description": "Nom exact du commandant."},
                "format": {
                    "type": "string",
                    "enum": sorted(commanders.FORMATS),
                    "description": (
                        "Variante Commander visée (défaut \"commander\") ; reprends "
                        "OBLIGATOIREMENT celle déjà utilisée pour ce commandant dans "
                        "la conversation (suggest_commanders/find_commanders) : un "
                        "deck Duel ou PDH généré en \"commander\" utilise les "
                        "mauvaises données."
                    ),
                },
                "budget_eur": {"type": "number", "description": "Budget TOTAL d'achat en euros."},
                "max_card_price_eur": dict(_INTENT_PROPS["max_card_price_eur"]),
                "theme": {"type": "string", "description": "Thème pour le plan de jeu."},
                "include_cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Cartes à intégrer OBLIGATOIREMENT dans le deck (noms "
                        "anglais exacts). À passer dès que le joueur demande "
                        "d'ajouter/intégrer des cartes précises ou valide des "
                        "cartes que tu as proposées. Lors d'une régénération, "
                        "REPRENDS AUSSI les cartes déjà imposées au tour "
                        "précédent (« Cartes imposées » du CONTEXTE ACTUEL) que "
                        "le joueur veut garder. Chaque carte est re-validée "
                        "(existence Scryfall, identité couleur, légalité) ; les "
                        "refus te sont signalés avec leur raison."
                    ),
                },
                "exclude_cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Cartes à EXCLURE du deck (noms anglais exacts) — quand "
                        "le joueur demande de retirer ou remplacer des cartes."
                    ),
                },
            },
            "required": ["commander"],
        },
    },
    {
        "name": "build_pool_deck",
        "description": (
            "(Re)construit le meilleur deck à partir de la LISTE de cartes déjà "
            "importée dans cette conversation, pour le format demandé (limited, "
            "commander, modern, pauper, standard, pioneer, legacy, vintage, "
            "premodern). Utilise-le pour ajuster le deck — autres couleurs, plus "
            "agressif, autre thème, autre format. Ne fonctionne que si une liste a "
            "été importée via la page « Depuis une liste ». Choisit automatiquement "
            "les meilleures couleurs si elles ne sont pas imposées ; pour les formats "
            "construits/Commander, propose aussi des cartes bonus (possédées + à "
            "acheter) en plus du deck."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": sorted(poolbuild.SPECS),
                    "description": "Format visé pour le deck construit depuis la liste (par défaut, celui déjà utilisé).",
                },
                "colors": dict(_INTENT_PROPS["colors"]),
                "min_colors": dict(_INTENT_PROPS["min_colors"]),
                "max_colors": dict(_INTENT_PROPS["max_colors"]),
                "theme": dict(_INTENT_PROPS["theme"]),
                "keywords": dict(_INTENT_PROPS["keywords"]),
                "budget_eur": dict(_INTENT_PROPS["budget_eur"]),
                "max_card_price_eur": dict(_INTENT_PROPS["max_card_price_eur"]),
            },
        },
    },
    {
        "name": "lookup_card",
        "description": (
            "Donne le texte exact (type, coût, capacités), le prix EUR et la "
            "légalité d'une carte précise via Scryfall. Utilise-le avant de "
            "raisonner sur une carte citée par le joueur."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Nom de la carte."}},
            "required": ["name"],
        },
    },
    {
        "name": "get_commander_overview",
        "description": (
            "Fiche de CONSULTATION d'un commandant potentiel, sans rien générer : "
            "texte exact de la carte (Scryfall), éligibilité comme commandant, "
            "popularité EDHREC (nombre de decks), thèmes/archétypes associés et "
            "cartes les plus recommandées (celles que le joueur possède sont "
            "signalées). Utilise-le pour DISCUTER — évaluer une idée de deck, "
            "juger la viabilité d'une synergie, comparer des commandants — avant "
            "ou sans toute génération de decklist."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Nom du commandant (ou de la carte légendaire)."},
                "format": {
                    "type": "string",
                    "enum": sorted(commanders.FORMATS),
                    "description": (
                        "Variante visée (défaut \"commander\") : \"duelcommander\" "
                        "lit les decklists de tournoi MTGTop8, \"paupercommander\" "
                        "les données PDHREC."
                    ),
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "search_cards",
        "description": (
            "Cherche dans TOUTE la base Scryfall locale (~35 000 cartes — pas "
            "seulement ce que propose EDHREC ou ta connaissance) des cartes "
            "réelles correspondant à des critères de gameplay : couleurs, type "
            "de carte, mots-clés d'capacité officiels, texte d'oracle, coût de "
            "mana, légalité. Chaque résultat est une vraie carte : tu peux la "
            "citer directement. Utilise-le pour trouver des cartes de synergie "
            "précises (ex: 'sacrifice de créatures en mono-noir', 'affinité "
            "artefacts', 'tribal zombie') au-delà de la popularité EDHREC."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "colors": dict(_INTENT_PROPS["colors"]),
                "type_contains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Termes de type de carte, en anglais (ex: 'Creature', "
                        "'Artifact', 'Zombie'). Une carte matchant AU MOINS un "
                        "terme est incluse."
                    ),
                },
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Mots-clés d'capacité OFFICIELS Scryfall, en anglais "
                        "(flying, trample, deathtouch, proliferate, convoke…). "
                        "Pour un thème qui n'est pas un mot-clé officiel "
                        "(sacrifice, cimetière, pioche…), utilise text_contains."
                    ),
                },
                "text_contains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Extraits de texte d'oracle à chercher, en anglais (ex: "
                        "'sacrifice a creature', 'return...from your "
                        "graveyard'). Une carte matchant AU MOINS un extrait "
                        "est incluse."
                    ),
                },
                "legal_in": {
                    "type": "string",
                    "enum": list(_LEGALITY_FORMATS),
                    "description": "Format de légalité à respecter.",
                },
                "min_cmc": {"type": "number", "description": "Coût de mana minimum."},
                "max_cmc": {"type": "number", "description": "Coût de mana maximum."},
                "limit": {
                    "type": "integer",
                    "description": "Nombre maximum de résultats (défaut 25, max 60).",
                },
            },
        },
    },
    {
        "name": "analyze_bracket",
        "description": (
            "Détermine le bracket Commander d'un deck (règles du 14 décembre 2026) : "
            "Game Changers, mana rapide, combos à deux cartes, tours "
            "supplémentaires, déni de terrains, et tour des premières éliminations "
            "au plus tôt. Sans deck_name ni from_message, analyse le dernier deck "
            "Commander généré dans la conversation. Commander multijoueur "
            "uniquement (ni Duel, ni Pauper Commander)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "deck_name": {
                    "type": "string",
                    "description": "Nom (ou partie du nom) d'un deck ManaBox du joueur.",
                },
                "from_message": {
                    "type": "boolean",
                    "description": (
                        "true pour analyser la dernière decklist COLLÉE par le "
                        "joueur dans la conversation. Ne la recopie pas."
                    ),
                },
                "commander": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Commandant(s) désigné(s) par le joueur, si l'outil l'a "
                        "demandé. Ne devine pas."
                    ),
                },
                "remove_cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Cartes à retirer pour le test (« et sans X ? »).",
                },
                "add_cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Cartes à ajouter pour le test.",
                },
            },
        },
    },
]


# --- Tool executors -----------------------------------------------------
# Each returns (text_for_llm, artifact|None). The text is compact (it goes back
# to the model); the artifact carries the rich data the template renders.

def _is_owned(r: dict) -> bool:
    """A suggested commander is owned unless explicitly flagged ``owned=False``.

    Mirrors the template (``r.owned is defined and not r.owned``) so the text we
    feed the model can never contradict what the UI shows the player.
    """
    return r.get("owned", True)


def _cap_suffix(max_card_price) -> str:
    return f" (max {max_card_price}€/carte)" if max_card_price is not None else ""


def _intent_from(args: dict, fmt: str | None) -> dict:
    return intent.coerce(
        {
            "format": fmt,
            "colors": args.get("colors") or [],
            "min_colors": args.get("min_colors"),
            "max_colors": args.get("max_colors"),
            "theme": args.get("theme") or "",
            "keywords": args.get("keywords") or [],
            "budget_eur": args.get("budget_eur"),
            "max_card_price_eur": args.get("max_card_price_eur"),
            "include_low_decks": args.get("include_low_decks"),
            "unowned_only": args.get("unowned_only"),
            "owned_only": args.get("owned_only"),
            "source": "llm",
        }
    )


def _exec_collection_summary(args: dict, profile_id: int, ctx: dict | None = None):
    distinct, total = db.collection_count(profile_id)
    if not total:
        return "La collection est vide : aucune carte importée.", None
    return f"Collection : {total} cartes ({distinct} cartes uniques).", None


def _exec_suggest_commanders(args: dict, profile_id: int, ctx: dict | None = None):
    distinct, _ = db.collection_count(profile_id)
    if not distinct:
        return "La collection est vide ; impossible de proposer des commandants.", None

    fmt = (args.get("format") or "commander").lower()
    if fmt not in commanders.FORMATS:
        fmt = "commander"
    parsed = _intent_from(args, fmt)
    data = analysis.analyze(parsed, profile_id)
    results = data.get("results") or []
    if not results:
        return (
            f"Aucun commandant correspondant trouvé ({data.get('candidate_count', 0)} "
            "candidat(s) examiné(s)). Suggère d'élargir les couleurs.",
            None,
        )

    # Keep both owned suggestions and proposed (unowned) commanders in the chat.
    owned_res = [r for r in results if _is_owned(r)]
    proposed_res = [r for r in results if not _is_owned(r)]
    if parsed.get("unowned_only"):
        # The player explicitly wants commanders they don't own yet.
        if not proposed_res:
            return (
                "Aucun commandant à acquérir trouvé pour ces critères : tes cartes "
                "ne pointent vers aucun nouveau commandant correspondant. Suggère "
                "d'élargir les couleurs/le thème ou d'augmenter le budget.",
                None,
            )
        top = proposed_res[:6]
    else:
        top = owned_res[:8] + proposed_res[:3]
    # Trim the heavy fields we don't render in the chat artifact.
    for r in top:
        r.pop("missing_cards", None)
    artifact = {"type": "commanders", "intent": parsed, "results": top,
                "notices": data.get("notices") or []}

    lines = []
    for r in top:
        buy = r.get("buylist") or {}
        if _is_owned(r):
            lines.append(
                f"- {r['name']} (possédé) : {r['pct']}% complété ({r['owned_count']}/"
                f"{r['total_recommended']}), {r['num_decks']} decks {_source_tag(r)}, "
                f"achat {buy.get('total_eur', 0)} € ({buy.get('bought_count', 0)} cartes)"
                f"{_cap_suffix(buy.get('max_card_price_eur'))}"
            )
        else:
            price = r.get("price_eur")
            price_txt = f"{price} €" if price is not None else "prix indisponible"
            lines.append(
                f"- {r['name']} (à acquérir, {price_txt} ; {r.get('link_count', 0)} "
                f"de tes cartes y mènent) : {r['pct']}% complété ({r['owned_count']}/"
                f"{r['total_recommended']}, {_source_tag(r)}), coût total "
                f"~{r.get('total_cost_eur', 0)} €"
            )
    return "Commandants proposés :\n" + "\n".join(lines), artifact


def _source_tag(result: dict) -> str:
    """Short source label for a commander result line (e.g. "PDHREC",
    "EDHREC (repli)") — the model must know when Duel/PDH data is a fallback."""
    src = result.get("source") or {}
    label = src.get("label") or "EDHREC"
    return f"{label} (repli)" if src.get("fallback") else label


def _exec_find_commanders(args: dict, profile_id: int, ctx: dict | None = None):
    fmt = (args.get("format") or "commander").lower()
    if fmt not in commanders.FORMATS:
        fmt = "commander"
    parsed = _intent_from(args, fmt)
    data = analysis.find_commanders(parsed, profile_id)
    results = data.get("results") or []
    if parsed.get("unowned_only"):
        results = [r for r in results if not _is_owned(r)]
    if not results:
        return (
            f"Aucun commandant trouvé pour ce thème ({data.get('candidate_count', 0)} "
            "candidat(s) examiné(s)). Suggère de reformuler le thème avec des "
            "mots-clés EDHREC en anglais (aristocrats, tokens, reanimator, "
            "zombies…) ou d'élargir les couleurs.",
            None,
        )

    for r in results:
        r.pop("missing_cards", None)
    artifact = {"type": "commanders", "finder": True, "intent": parsed,
                "results": results, "notices": data.get("notices") or []}

    lines = []
    for r in results:
        buy = r.get("buylist") or {}
        if _is_owned(r):
            tag = "possédé"
        else:
            price = r.get("price_eur")
            tag = (f"à acquérir, {price} €" if price is not None
                   else "à acquérir, prix indisponible")
        lines.append(
            f"- {r['name']} ({tag}) : {r['pct']}% complété ({r['owned_count']}/"
            f"{r['total_recommended']}), {r['num_decks']} decks {_source_tag(r)}, "
            f"achat {buy.get('total_eur', 0)} € ({buy.get('bought_count', 0)} cartes)"
            f"{_cap_suffix(buy.get('max_card_price_eur'))}"
        )
    text = (
        "Commandants trouvés pour ce thème (recherche indépendante de la "
        "collection) :\n" + "\n".join(lines) +
        "\n\nDemande au joueur lesquels il retient avant de générer une decklist."
    )
    return text, artifact


def _exec_research_archetype(args: dict, profile_id: int, ctx: dict | None = None):
    fmt = (args.get("format") or "").lower()
    if fmt not in formats60.FORMATS:
        return f"Format « {fmt} » non géré par la recherche 60 cartes.", None

    parsed = _intent_from(args, fmt)
    # Set after coerce (which only keeps the canonical intent keys): forced
    # inclusions/exclusions ride along inside the intent down to formats60.
    if args.get("include_cards"):
        parsed["include_cards"] = list(args["include_cards"])
    if args.get("exclude_cards"):
        parsed["exclude_cards"] = list(args["exclude_cards"])
    data = formats60.analyze(parsed, profile_id)
    if data.get("llm_unavailable"):
        return "Le LLM est requis pour la recherche d'archétype et n'est pas disponible.", None

    arch = data.get("archetype") or {}
    buy = data.get("buylist") or {}
    counts = (data.get("deck") or {}).get("counts") or {}
    artifact = {"type": "archetype", "intent": parsed, "data": data}
    if data.get("owned_pool_empty"):
        text = (
            f"Deck {fmt} 100 % collection impossible : aucune carte possédée "
            f"(hors terrains de base) n'est légale en {fmt}"
            + (" dans ces couleurs" if parsed.get("colors") else "") + "."
        )
        if data.get("owned_pool_unresolved"):
            text += (f" {data['owned_pool_unresolved']} carte(s) de la collection "
                     "ne sont pas encore résolues dans le cache local.")
        text += " Propose au joueur d'élargir les couleurs ou d'autoriser un budget."
        return text, artifact
    text = (
        f"Deck {fmt} : {arch.get('name')} "
        f"({'/'.join(arch.get('colors') or []) or 'incolore'}). "
        f"{counts.get('total', 0)} cartes dont {counts.get('lands', 0)} terrains ; "
        f"{counts.get('owned', 0)} possédées, {counts.get('to_buy', 0)} manquantes ; "
        f"coût réel des cartes manquantes {data.get('deck_cost_eur', 0)} €"
    )
    if data.get("owned_only"):
        spells = counts.get("spells", 0)
        text += (
            f". Deck 100 % COLLECTION : choisi parmi {data.get('owned_pool_size', 0)} "
            f"cartes possédées légales, rien à acheter ({spells} sorts, le reste en "
            "terrains de base)"
        )
        if spells < 30:
            text += (" — la collection est mince pour cet archétype dans ces "
                     "couleurs : dis-le au joueur et propose d'élargir les "
                     "couleurs ou le thème")
        if data.get("not_owned"):
            text += (" ; cartes proposées hors collection, écartées : "
                     + ", ".join(data["not_owned"][:8]))
    if data.get("budget_eur") is not None and not data.get("owned_only"):
        text += (f" (dont {buy.get('total_eur', 0)} € tenant dans le budget, "
                 f"{buy.get('bought_count', 0)} cartes)")
    text += f"{_cap_suffix(buy.get('max_card_price_eur'))}."
    # The buylist total stops at the budget, so quoting it alone would tell the
    # player an unaffordable deck is affordable. Say it plainly instead.
    if data.get("budget_exceeded"):
        text += (
            f" ATTENTION : ce deck coûte {data['deck_cost_eur']} € alors que le "
            f"budget est de {data.get('budget_eur')} € "
            f"({data.get('over_budget_eur')} € de dépassement) — dis-le "
            "explicitement au joueur et propose de baisser l'ambition de "
            "l'archétype ou d'augmenter le budget."
        )
    if data.get("over_cap_cards"):
        text += (" Cartes au-dessus du plafond par carte : "
                 + ", ".join(data["over_cap_cards"][:8]) + ".")
    if data.get("unpriced_missing"):
        text += (f" {data['unpriced_missing']} exemplaire(s) manquant(s) sans prix "
                 "Cardmarket : le coût réel est un minimum.")
    # Explicitly confirm/deny each requested card so the model never claims a
    # card was "not kept" when it actually made the deck (or vice versa).
    if data.get("forced_cards"):
        text += " Cartes demandées INTÉGRÉES : " + ", ".join(data["forced_cards"]) + "."
    for rej in data.get("rejected_includes") or []:
        text += f" Carte demandée REFUSÉE : {rej['name']} ({rej['reason']})."
    if data.get("excluded_cards"):
        text += " Cartes exclues : " + ", ".join(data["excluded_cards"]) + "."
    return text, artifact


def _exec_generate_decklist(args: dict, profile_id: int, ctx: dict | None = None):
    commander = (args.get("commander") or "").strip()
    if not commander:
        return "Aucun commandant fourni.", None

    fmt = (args.get("format") or "commander").lower()
    if fmt not in commanders.FORMATS:
        fmt = "commander"
    deck, _data = deckgen.generate_full_deck(
        commander, args.get("budget_eur"), args.get("theme") or "", profile_id,
        max_card_price=args.get("max_card_price_eur"), fmt=fmt,
        include_cards=args.get("include_cards"),
        exclude_cards=args.get("exclude_cards"),
    )
    if not deck:
        return (
            f"Impossible de générer le deck pour « {commander} » "
            "(aucune page EDHREC/PDHREC/MTGTop8 ou commandant non reconnu).",
            None,
        )

    c = deck["counts"]
    artifact = {"type": "decklist", "commander": commander, "deck": deck}
    from_decks = (
        f", dont {c['from_decks']} à sortir d'autres decks" if c.get("from_decks") else ""
    )
    text = (
        f"Decklist {commander} générée : {c['total']} cartes, {c['owned']} possédées"
        f"{from_decks}, {c['to_buy']} à acheter pour {deck['buy_total_eur']} €"
        f"{_cap_suffix(deck.get('max_card_price_eur'))}, {c.get('lands')} terrains."
    )
    if deck.get("source"):
        text += " " + variants.describe(deck["source"])
    if deck.get("commander_warning"):
        text += " ATTENTION : " + deck["commander_warning"]
    # Explicitly confirm/deny each requested card so the model never claims a
    # card was "not kept" when it actually made the deck (or vice versa).
    if deck.get("forced_cards"):
        text += " Cartes demandées INTÉGRÉES : " + ", ".join(deck["forced_cards"]) + "."
    for rej in deck.get("rejected_includes") or []:
        text += f" Carte demandée REFUSÉE : {rej['name']} ({rej['reason']})."
    if deck.get("excluded_cards"):
        text += " Cartes exclues : " + ", ".join(deck["excluded_cards"]) + "."
    return text, artifact


def _norm(name: str) -> str:
    """Canonical name key (front face, lowercase) — invariant of the codebase."""
    return name.split("//")[0].strip().lower()


def _card_facts(card: dict) -> str:
    """Compact factual line(s) about a card: cost, type, text, identity.

    This is what grounds a *discussion* turn: the model reasons about what the
    card actually does instead of its (possibly wrong) memory of it.
    """
    cost = scryfall.mana_cost(card)
    pt = scryfall.power_toughness(card)
    oracle = scryfall.oracle_text(card).replace("\n", " / ").strip()
    identity = scryfall.color_identity(card)
    bits = [card["name"]]
    if cost:
        bits.append(cost)
    if card.get("type_line"):
        bits.append(card["type_line"])
    if pt:
        bits.append(pt)
    head = " — ".join(bits)
    lines = [head]
    if oracle:
        lines.append(f"Texte : {oracle}")
    lines.append(f"Identité de couleur : {_fmt_colors(identity)}.")
    return "\n".join(lines)


def _exec_lookup_card(args: dict, profile_id: int, ctx: dict | None = None):
    name = (args.get("name") or "").strip()
    if not name:
        return "Aucun nom de carte fourni.", None
    resolved, _nf = scryfall.resolve_cards([name])
    card = resolved.get(name.lower())
    if not card:
        return f"Carte « {name} » introuvable sur Scryfall.", None
    price = prices.buy_price_eur(card)
    legal = [f for f in _LEGALITY_FORMATS if scryfall.legal_in(card, f)]
    return (
        f"{_card_facts(card)}\n"
        f"Prix : {price if price is not None else 'indisponible'} € ; "
        f"légale en : {', '.join(legal) or 'aucun format listé'}.",
        None,
    )


# How many top EDHREC cards the overview quotes back to the model. Enough to
# judge what the deck actually plays, small enough to stay cheap in tokens.
_OVERVIEW_TOP_CARDS = 30


def _exec_commander_overview(args: dict, profile_id: int, ctx: dict | None = None):
    """Consultation-only commander sheet: card facts + EDHREC popularity/themes.

    Deliberately returns NO artifact: this tool feeds the *discussion* (viability,
    synergies, comparisons), it must never look like a generation result. Cards
    quoted come straight from Scryfall/EDHREC, so the model can cite them.
    """
    name = (args.get("name") or "").strip()
    if not name:
        return "Aucun nom de carte fourni.", None
    resolved, _nf = scryfall.resolve_cards([name])
    card = resolved.get(name.lower())
    if not card:
        return f"Carte « {name} » introuvable sur Scryfall.", None

    lines = [_card_facts(card)]
    eligible = [f for f in sorted(commanders.FORMATS)
                if commanders.is_eligible_commander(card, f)]
    if eligible:
        lines.append("Peut être commandant en : " + ", ".join(eligible) + ".")
    else:
        lines.append(
            "ATTENTION : cette carte ne peut PAS être un commandant "
            "(ni créature légendaire, ni texte l'y autorisant)."
        )

    fmt = (args.get("format") or "commander").lower()
    if fmt not in commanders.FORMATS:
        fmt = "commander"
    if fmt != "commander" and fmt not in eligible:
        lines.append("ATTENTION : " + (deckgen.commander_warning(card, fmt)
                                       or f"pas un commandant légal en {fmt}."))
    data = variants.fetch_commander(commanders.front_name(card), fmt)
    if data.get("_error"):
        lines.append("Données de popularité momentanément indisponibles (réessaie plus tard).")
    elif data.get("_not_found") or not eligible:
        if eligible:
            lines.append(
                "Aucune donnée (EDHREC/PDHREC/MTGTop8) : ce commandant n'est pas "
                "(ou très peu) joué — signe d'un choix original, pas forcément mauvais."
            )
    else:
        info = variants.source_info(data, fmt)
        lines.append(variants.describe(info))
        tags = edhrec.extract_tags(data)
        if tags:
            lines.append("Thèmes/archétypes associés : " + ", ".join(tags[:10]) + ".")
        top = edhrec.extract_recommended_ordered(data)
        if top:
            owned_keys = db.owned_name_keys(profile_id)
            shown = top[:_OVERVIEW_TOP_CARDS]
            marked = [f"{n} (possédée)" if _norm(n) in owned_keys else n
                      for n in shown]
            owned_in_top = sum(1 for n in shown if _norm(n) in owned_keys)
            lines.append(
                f"Cartes les plus recommandées ({len(shown)} premières sur "
                f"{len(top)}, dont {owned_in_top} possédée(s)) : "
                + ", ".join(marked) + "."
            )
    lines.append(
        "Ces données servent à la discussion : n'en déduis pas une decklist sans "
        "demande explicite du joueur."
    )
    return "\n".join(lines), None


def _search_result_line(card: dict) -> str:
    cost = card.get("mana_cost") or ""
    type_line = card.get("type_line") or ""
    oracle = card.get("oracle_text") or ""
    if not oracle:
        faces = card.get("card_faces") or []
        oracle = " // ".join(f.get("oracle_text", "") for f in faces if f.get("oracle_text"))
    oracle = oracle.replace("\n", " ").strip()
    if len(oracle) > 140:
        oracle = oracle[:140] + "…"
    price = prices.buy_price_eur(card)
    price_txt = f"{price}€" if price is not None else "prix indisponible"
    return f"- {card['name']} | {cost} | {type_line} | {price_txt} | {oracle}"


def _exec_search_cards(args: dict, profile_id: int, ctx: dict | None = None):
    limit = min(int(args.get("limit") or 25), 60)
    results = cardsearch.search(
        colors=args.get("colors") or None,
        type_contains=args.get("type_contains"),
        keywords=args.get("keywords"),
        text_contains=args.get("text_contains"),
        legal_in=args.get("legal_in"),
        min_cmc=args.get("min_cmc"),
        max_cmc=args.get("max_cmc"),
        limit=limit,
    )
    if not results:
        return "Aucune carte trouvée pour ces critères.", None
    lines = [_search_result_line(c) for c in results]
    return f"{len(results)} carte(s) trouvée(s) :\n" + "\n".join(lines), None


# The pool-deck artifact type. "limited_deck" is kept as a read alias so decks
# built before the multi-format generalisation still render and replay.
POOL_ARTIFACT_TYPES = ("pool_deck", "limited_deck")


def _stored_pool_deck(conversation_id) -> dict | None:
    """Latest pool-built deck artifact for this conversation (any format)."""
    if conversation_id is None:
        return None
    latest = _latest_artifacts(conversation_id)
    for t in POOL_ARTIFACT_TYPES:
        if t in latest:
            return latest[t]
    return None


def _pool_summary(deck: dict) -> str:
    arch = deck.get("archetype") or {}
    counts = deck.get("counts") or {}
    head = f"Deck {deck.get('format_label') or 'Limité'} « {arch.get('name')} »"
    if deck.get("commander"):
        head += f", commandant {deck['commander']['name']}"
    text = (
        f"{head} ({_fmt_colors(arch.get('colors'))}) : {counts.get('total', 0)} cartes "
        f"({counts.get('creatures', 0)} créatures, {counts.get('lands', 0)} terrains) "
        f"depuis une liste de {counts.get('pool_size', 0)} cartes."
    )
    bonus = deck.get("bonus")
    if bonus and (bonus.get("owned_count") or bonus.get("buy_count")):
        text += (
            f" Bonus (en plus du deck) : {bonus.get('owned_count', 0)} carte(s) "
            f"possédée(s) + {bonus.get('buy_count', 0)} à acheter "
            f"({bonus.get('buy_total_eur', 0)} €"
            f"{_cap_suffix(bonus.get('max_card_price_eur'))})."
        )
    return text


def _name_list(names: list[str], limit: int = 15) -> str:
    more = f" et {len(names) - limit} autres" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more + "."


def build_pool_artifact(pool_items, fmt: str, intent: dict,
                        profile_id: int | None = None) -> tuple[dict, dict]:
    """Build a deck from a card list and wrap it as a chat artifact.

    The pool + format are carried inside the artifact so later turns can rebuild
    from them (different colours/theme/format) without the player re-importing.
    """
    deck = poolbuild.build(pool_items, fmt, intent, profile_id=profile_id)
    deck["pool"] = [{"name": n, "qty": int(q)} for n, q in pool_items]
    artifact = {"type": "pool_deck", "intent": intent, "data": deck}
    return artifact, deck


def _exec_build_pool_deck(args: dict, profile_id: int, ctx: dict | None = None):
    prev = _stored_pool_deck((ctx or {}).get("conversation_id"))
    pool = (prev.get("data") or {}).get("pool") if prev else None
    if not pool:
        return (
            "Aucune liste de cartes n'a été importée dans cette conversation. "
            "Invite le joueur à l'importer sur la page « Depuis une liste ».",
            None,
        )
    # Default to the format the list was imported for; allow the model to switch.
    prev_fmt = (prev.get("data") or {}).get("format") or poolbuild.DEFAULT_FORMAT
    fmt = (args.get("format") or prev_fmt).lower()
    if fmt not in poolbuild.SPECS:
        fmt = poolbuild.DEFAULT_FORMAT
    parsed = _intent_from(args, None)
    pool_items = [(p["name"], p.get("qty", 1)) for p in pool]
    deck = poolbuild.build(pool_items, fmt, parsed, profile_id=profile_id)
    deck["pool"] = pool
    artifact = {"type": "pool_deck", "intent": parsed, "data": deck}
    return _pool_summary(deck), artifact


_LIST_LINE_RE = re.compile(r"^\s*\d+\s*x?\s+\S", re.I)
# Below this many card lines, a message quotes a few cards rather than a deck.
_MIN_PASTED_LINES = 20


def _generated_deck_text(ctx: dict) -> tuple[str, str, str] | None:
    """``(title, decklist text, format)`` of the newest deck with a commander,
    including one generated earlier in the current, not yet stored, turn."""
    stored = [a for m in db.get_messages(ctx["conversation_id"]) for a in m["artifacts"]] \
        if ctx.get("conversation_id") is not None else []
    for art in reversed(stored + list(ctx.get("artifacts") or [])):
        if art.get("type") == "decklist":
            deck = art.get("deck") or {}
            title = art.get("commander")
        elif art.get("type") in POOL_ARTIFACT_TYPES and (art.get("data") or {}).get("commander"):
            deck = art["data"]
            title = deck["commander"]["name"]
        else:
            continue
        if deck.get("decklist_text"):
            return title, deck["decklist_text"], deck.get("format") or "commander"
    return None


def _pasted_deck_text(conversation_id) -> str | None:
    """Newest decklist the player pasted, minus the prose around it. Read from
    the stored message so the model never has to copy 100 lines."""
    if conversation_id is None:
        return None
    for m in reversed(db.get_messages(conversation_id)):
        if m["role"] != "user":
            continue
        lines = m["content"].splitlines()
        if sum(1 for ln in lines if _LIST_LINE_RE.match(ln)) >= _MIN_PASTED_LINES:
            return "\n".join(ln for ln in lines if not ln.strip() or _LIST_LINE_RE.match(ln)
                             or brackets.is_section(ln))
    return None


def _exec_analyze_bracket(args: dict, profile_id: int, ctx: dict | None = None):
    ctx = ctx or {}
    chosen = args.get("commander") or []
    chosen = [chosen] if isinstance(chosen, str) else chosen
    remove, add = args.get("remove_cards") or [], args.get("add_cards") or []
    wanted = (args.get("deck_name") or "").strip()
    own = [d["name"] for d in brackets.own_decks(profile_id)]
    available = ("Decks ManaBox du joueur : " + ", ".join(own) + "." if own
                 else "Le joueur n'a aucun deck ManaBox importé.")

    if wanted:
        matches = [n for n in own if n.casefold() == wanted.casefold()] \
            or [n for n in own if wanted.casefold() in n.casefold()]
        if len(matches) != 1:
            problem = "Plusieurs decks correspondent" if matches else "Aucun deck ne correspond"
            return f"{problem} à « {wanted} ». {available}", None
        title = matches[0]
        # Also recalls (or remembers) which card leads this deck.
        text, chosen, result = brackets.analyze_own(profile_id, title, chosen)
    else:
        if args.get("from_message"):
            title, text = "Liste collée", _pasted_deck_text(ctx.get("conversation_id"))
            if not text:
                return "Aucune decklist collée dans la conversation.", None
        else:
            found = _generated_deck_text(ctx)
            if not found:
                return ("Aucun deck Commander généré dans la conversation. " + available
                        + " Demande au joueur lequel analyser, ou de coller une liste.", None)
            title, text, fmt = found
            if fmt != "commander":
                return ("Les brackets ne concernent que le Commander multijoueur, pas "
                        f"le format {fmt} de ce deck.", None)
        result = None if remove or add else brackets.analyze(text, chosen)

    missing: list[str] = []
    if (remove or add) and "candidates" not in (result or {}):
        text, missing = brackets.edit_text(text, remove, add)
        # The original commander still leads the edited list, unless it is cut.
        leaders = chosen or (result or {}).get("commanders") or []
        cut = {_norm(n) for n in remove}
        gone = [n for n in remove if n not in missing]
        # A cut must not be read as a missing land.
        result = brackets.analyze(text, [c for c in leaders if _norm(c) not in cut],
                                  size=brackets.DECK_SIZE - len(gone) + len(add))
        title += "".join(f" ({word} {', '.join(names)})"
                         for word, names in (("sans", gone), ("avec", add)) if names)

    if result.get("error"):
        return result["error"], None
    if result.get("candidates"):
        return ("Le commandant n'est pas identifiable. Demande au joueur lequel mène le deck "
                "parmi : " + ", ".join(result["candidates"])
                + ". Puis rappelle l'outil avec commander.", None)
    summary = brackets.describe(title, result)
    if missing:
        summary += "\nCartes à retirer ABSENTES du deck : " + ", ".join(missing) + "."
    return summary, {"type": "bracket", "title": title, "text": text, "result": result}


_EXECUTORS = {
    "get_collection_summary": _exec_collection_summary,
    "suggest_commanders": _exec_suggest_commanders,
    "find_commanders": _exec_find_commanders,
    "research_archetype": _exec_research_archetype,
    "generate_decklist": _exec_generate_decklist,
    "build_pool_deck": _exec_build_pool_deck,
    "lookup_card": _exec_lookup_card,
    "get_commander_overview": _exec_commander_overview,
    "search_cards": _exec_search_cards,
    "analyze_bracket": _exec_analyze_bracket,
}


# --- Agent loop ---------------------------------------------------------

def _serialize_content(blocks) -> list[dict]:
    """Turn an Anthropic response's content blocks into resendable dicts.

    Thinking blocks must be resent verbatim with a tool round: with adaptive
    thinking the API rejects an assistant turn whose tool_use lost its
    preceding thinking block, which would abort the whole chat turn.
    """
    out = []
    for b in blocks:
        if b.type == "text":
            out.append({"type": "text", "text": b.text})
        elif b.type == "tool_use":
            out.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
        elif b.type == "thinking":
            out.append({"type": "thinking", "thinking": b.thinking,
                        "signature": b.signature})
        elif b.type == "redacted_thinking":
            out.append({"type": "redacted_thinking", "data": b.data})
    return out


def _history_messages(conversation_id: int) -> list[dict]:
    """Rebuild the API message list from stored text turns (bounded)."""
    msgs = db.get_messages(conversation_id)
    msgs = msgs[-settings.chat_history_limit:]
    api = []
    for m in msgs:
        if m["role"] in ("user", "assistant") and m["content"].strip():
            api.append({"role": m["role"], "content": m["content"]})
    return api


# --- Conversation context snapshot --------------------------------------
# To answer follow-up questions ("pourquoi cette carte ?", "quelle est la
# courbe ?", "remplace X") WITHOUT re-running the expensive generation tools,
# we replay the latest generated artifacts as a compact text block in the
# system prompt. The model reuses this state instead of regenerating — and the
# cards stay grounded because they originally came from a tool result.

def _latest_artifacts(conversation_id: int) -> dict:
    """Most recent artifact of each type across the stored conversation."""
    latest: dict[str, dict] = {}
    for m in db.get_messages(conversation_id):
        for art in m.get("artifacts") or []:
            t = art.get("type")
            if t:
                latest[t] = art
    return latest


def _fmt_colors(colors) -> str:
    return "/".join(colors) if colors else "incolore"


def _snapshot_decklist(art: dict) -> str:
    deck = art.get("deck") or {}
    counts = deck.get("counts") or {}
    fmt = deck.get("format") or "commander"
    lines = [
        f"DECK GÉNÉRÉ ({fmt.upper()}) — commandant {art.get('commander')} "
        f"({counts.get('total', 0)} cartes : {counts.get('owned', 0)} possédées, "
        f"{counts.get('to_buy', 0)} à acheter pour {deck.get('buy_total_eur', 0)} €)."
    ]
    if fmt != "commander":
        lines.append(f"Format : {fmt} (à repasser dans format= si le deck est régénéré).")
    if deck.get("source"):
        lines.append(variants.describe(deck["source"]))
    if deck.get("gameplan"):
        lines.append(f"Plan de jeu : {deck['gameplan']}")
    # Player-forced inclusions/exclusions must survive turns: on the next
    # regeneration the model re-passes them via include_cards/exclude_cards.
    if deck.get("forced_cards"):
        lines.append(
            "Cartes imposées par le joueur (à REPASSER dans include_cards si le "
            "deck est régénéré) : " + ", ".join(deck["forced_cards"])
        )
    if deck.get("excluded_cards"):
        lines.append(
            "Cartes exclues par le joueur (à repasser dans exclude_cards si le "
            "deck est régénéré) : " + ", ".join(deck["excluded_cards"])
        )
    lines.append("Cartes du deck :")
    for group in deck.get("groups") or []:
        names = []
        for c in group.get("cards") or []:
            qty = c.get("qty") or 1
            prefix = f"{qty}x " if qty > 1 else ""
            if c.get("owned"):
                names.append(f"{prefix}{c['name']} (possédée)")
            else:
                price = c.get("price_eur")
                tag = f"à acheter, {price} €" if price is not None else "à acheter"
                names.append(f"{prefix}{c['name']} ({tag})")
        lines.append(f"  {group.get('label')} : " + ", ".join(names))
    sideboard = deck.get("sideboard") or []
    if sideboard:
        sb = []
        for c in sideboard:
            if c.get("owned"):
                sb.append(f"{c['name']} (possédée)")
            else:
                price = c.get("price_eur")
                sb.append(f"{c['name']} (à acheter{f', {price} €' if price is not None else ''})")
        lines.append(
            f"Sideboard ({len(sideboard)} cartes pertinentes, "
            f"{counts.get('sideboard_to_buy', 0)} à acheter pour "
            f"{deck.get('sideboard_buy_total_eur', 0)} €) : " + ", ".join(sb)
        )
    return "\n".join(lines)


def _snapshot_commanders(art: dict) -> str:
    art_intent = art.get("intent") or {}
    fmt = art_intent.get("format") or "commander"
    head = ("COMMANDANTS TROUVÉS PAR THÈME, HORS COLLECTION"
            if art.get("finder") else "COMMANDANTS SUGGÉRÉS")
    head = f"{head} ({fmt.upper()})"
    # Restate the colour constraint so follow-up turns keep honouring it
    # (e.g. a "temur" wish must not drift to 2-colour commanders later).
    wanted = art_intent.get("colors") or []
    if wanted:
        head += f" — couleurs demandées : {_fmt_colors(wanted)}"
        min_colors = art_intent.get("min_colors")
        if min_colors is not None and min_colors >= len(wanted):
            head += " (TOUTES exigées)"
    lines = [f"{head} :"]
    for r in art.get("results") or []:
        buy = r.get("buylist") or {}
        if _is_owned(r):
            tag = "possédé"
        else:
            price = r.get("price_eur")
            price_txt = f"{price} €" if price is not None else "prix indisponible"
            tag = (f"à acquérir, {price_txt}, {r.get('link_count', 0)} cartes liées, "
                   f"coût total ~{r.get('total_cost_eur', 0)} €")
        niche = " ; peu joué, sous le seuil EDHREC" if r.get("below_threshold") else ""
        lines.append(
            f"- {r['name']} ({_fmt_colors(r.get('color_identity'))}, {tag}{niche}) : "
            f"{r.get('pct')}% complété ({r.get('owned_count')}/{r.get('total_recommended')}), "
            f"{r.get('num_decks')} decks EDHREC, achat {buy.get('total_eur', 0)} €."
        )
    return "\n".join(lines)


def _snapshot_archetype(art: dict) -> str:
    data = art.get("data") or {}
    arch = data.get("archetype") or {}
    buy = data.get("buylist") or {}
    deck = data.get("deck") or {}

    if deck:  # current shape: a full 60-card deck with manabase
        counts = deck.get("counts") or {}
        lines = [
            f"DECK {(data.get('format') or '').upper()} — {arch.get('name')} "
            f"({_fmt_colors(arch.get('colors'))}) : {counts.get('total', 0)} cartes "
            f"({counts.get('lands', 0)} terrains), {counts.get('owned', 0)} possédées, "
            f"{counts.get('to_buy', 0)} manquantes."
        ]
        if arch.get("strategy"):
            lines.append(f"Stratégie : {arch['strategy']}")
        if data.get("deck_cost_eur") is not None:
            cost = (f"Coût des cartes manquantes : {data['deck_cost_eur']} €")
            if data.get("budget_eur") is not None:
                cost += f" pour un budget de {data['budget_eur']} €"
                if data.get("budget_exceeded"):
                    cost += f" (DÉPASSÉ de {data.get('over_budget_eur')} €)"
            lines.append(cost + ".")
        # Player-forced inclusions/exclusions must survive turns: on the next
        # regeneration the model re-passes them via include_cards/exclude_cards.
        if data.get("forced_cards"):
            lines.append(
                "Cartes imposées par le joueur (à REPASSER dans include_cards "
                "si le deck est régénéré) : " + ", ".join(data["forced_cards"])
            )
        if data.get("excluded_cards"):
            lines.append(
                "Cartes exclues par le joueur (à repasser dans exclude_cards "
                "si le deck est régénéré) : " + ", ".join(data["excluded_cards"])
            )
        for group in deck.get("groups") or []:
            names = [f"{c['qty']}x {c['name']}" for c in group.get("cards") or []]
            if names:
                lines.append(f"{group.get('label')} : " + ", ".join(names))
        lands = deck.get("lands") or {}
        land_bits = [f"{c['qty']}x {c['name']}" for c in lands.get("nonbasic") or []]
        land_bits += [f"{c['qty']}x {c['name']}" for c in lands.get("basics") or []]
        if land_bits:
            lines.append("Terrains : " + ", ".join(land_bits))
        to_buy = [f"{c.get('qty', 1)}x {c['name']} ({c.get('price_eur')} €/u)"
                  for c in buy.get("to_buy") or []]
        if to_buy:
            lines.append(f"À acheter ({buy.get('total_eur', 0)} €) : " + ", ".join(to_buy))
        return "\n".join(lines)

    # Legacy shape (artifacts persisted before the full-deck pipeline):
    # a flat list of singleton key cards, no manabase.
    lines = [
        f"ARCHÉTYPE {(data.get('format') or '').upper()} — {arch.get('name')} "
        f"({_fmt_colors(arch.get('colors'))})."
    ]
    if arch.get("strategy"):
        lines.append(f"Stratégie : {arch['strategy']}")
    owned = [c["name"] for c in data.get("owned_cards") or []]
    if owned:
        lines.append("Cartes maîtresses possédées : " + ", ".join(owned))
    to_buy = [f"{c['name']} ({c.get('price_eur')} €)" for c in buy.get("to_buy") or []]
    if to_buy:
        lines.append("À acheter : " + ", ".join(to_buy))
    lines.append(
        f"{data.get('owned_count', 0)}/{data.get('valid_count', 0)} cartes maîtresses "
        f"possédées ; achat total {buy.get('total_eur', 0)} €."
    )
    return "\n".join(lines)


def _snapshot_pool(art: dict) -> str:
    data = art.get("data") or {}
    arch = data.get("archetype") or {}
    counts = data.get("counts") or {}
    head = f"DECK {(data.get('format_label') or 'Limité').upper()} — {arch.get('name')}"
    if data.get("commander"):
        head += f" (commandant {data['commander']['name']})"
    lines = [
        f"{head} ({_fmt_colors(arch.get('colors'))}) : "
        f"{counts.get('total', 0)} cartes "
        f"({counts.get('creatures', 0)} créatures, {counts.get('lands', 0)} terrains) "
        f"depuis une liste de {counts.get('pool_size', 0)} cartes."
    ]
    if arch.get("strategy"):
        lines.append(f"Stratégie : {arch['strategy']}")
    for group in data.get("groups") or []:
        names = [f"{c['qty']}x {c['name']}" if c.get("qty", 1) > 1 else c["name"]
                 for c in group.get("cards") or []]
        if names:
            lines.append(f"{group.get('label')} : " + ", ".join(names))
    lands = data.get("lands") or {}
    land_bits = [f"{c['qty']}x {c['name']}" for c in lands.get("nonbasic") or []]
    land_bits += [f"{c['qty']}x {c['name']}" for c in lands.get("basics") or []]
    if land_bits:
        lines.append("Terrains : " + ", ".join(land_bits))
    bonus = data.get("bonus") or {}
    if bonus.get("owned"):
        lines.append("Bonus possédés (en plus du deck) : "
                     + ", ".join(c["name"] for c in bonus["owned"]))
    if bonus.get("buy"):
        lines.append(
            f"Bonus à acheter ({bonus.get('buy_total_eur', 0)} €) : "
            + ", ".join(f"{c['name']} ({c.get('price_eur')} €)" for c in bonus["buy"])
        )
    sideboard = data.get("sideboard") or []
    if sideboard:
        sb = [f"{c['qty']}x {c['name']}" if c.get("qty", 1) > 1 else c["name"]
              for c in sideboard]
        lines.append("Réserve (cartes de la liste non jouées) : " + ", ".join(sb))
    return "\n".join(lines)


def _snapshot_bracket(art: dict) -> str:
    return (brackets.describe(art["title"], art["result"])
            + "\n(Analyse valable pour cette version du deck : relance analyze_bracket "
            "s'il a changé depuis.)")


_SNAPSHOT_BUILDERS = {
    "bracket": _snapshot_bracket,
    "decklist": _snapshot_decklist,
    "commanders": _snapshot_commanders,
    "archetype": _snapshot_archetype,
    "pool_deck": _snapshot_pool,
    "limited_deck": _snapshot_pool,
}


def _context_snapshot(conversation_id: int) -> str:
    """Compact text of the latest generated artifacts, for the system prompt."""
    latest = _latest_artifacts(conversation_id)
    # Most actionable first: a generated deck, then commander/archetype research.
    blocks = [
        _SNAPSHOT_BUILDERS[t](latest[t])
        for t in ("decklist", "pool_deck", "limited_deck", "bracket", "commanders",
                  "archetype")
        if t in latest
    ]
    if not blocks:
        return ""
    return (
        "CONTEXTE ACTUEL — éléments DÉJÀ générés dans cette conversation. "
        "Réutilise-les pour répondre aux questions du joueur SANS relancer les "
        "outils de génération ; ne régénère que si le joueur change explicitement "
        "sa demande.\n\n" + "\n\n".join(blocks)
    )


def _has_text(resp) -> bool:
    return any(b.type == "text" and b.text.strip() for b in resp.content)


def _agent_loop(api_messages: list[dict], profile_id: int, system: str,
                conversation_id: int | None = None, tools: list[dict] | None = None,
                executors: dict | None = None, effort: str | None = None):
    """Run the tool-use loop. Returns (final_text, artifacts).

    ``tools``/``executors`` default to the deckbuilding set; the rules judge
    (app/judge.py) runs the same loop over its own tools.
    """
    tools = tools or TOOLS
    executors = executors or _EXECUTORS
    texts: list[str] = []
    artifacts: list[dict] = []
    # The live list: a tool can use what an earlier one produced this turn.
    ctx = {"conversation_id": conversation_id, "artifacts": artifacts}
    retried_truncation = False
    # Background turns stream the thinking summary to the waiting bubble;
    # synchronous ones (tests, key-free CLI) have nobody polling.
    sink = _thinking_sink(conversation_id)
    live = {"on_thinking": sink} if sink else {}
    live["effort"] = effort or settings.effort_chat

    for _ in range(settings.chat_max_tool_iterations):
        resp = llm.create_message(system, api_messages, tools=tools, **live)
        if resp is not None and resp.stop_reason == "max_tokens" \
                and not _has_text(resp) and not retried_truncation:
            # Adaptive thinking can eat the whole token budget before any text
            # is emitted (documented in config.py). Left alone, the turn would
            # end with an empty reply — the "D'accord." bug. One retry with the
            # large (deck-sized) budget gives the model room to think AND answer.
            retried_truncation = True
            resp = llm.create_message(system, api_messages, tools=tools,
                                      max_tokens=settings.anthropic_deck_max_tokens,
                                      **live)
        if resp is None:
            texts.append(
                "Désolé, le service Claude est momentanément indisponible. Réessaie."
            )
            break

        for b in resp.content:
            if b.type == "text" and b.text.strip():
                texts.append(b.text.strip())

        if resp.stop_reason != "tool_use":
            break

        # Execute every requested tool and feed the results back.
        api_messages.append({"role": "assistant", "content": _serialize_content(resp.content)})
        tool_results = []
        for b in resp.content:
            if b.type != "tool_use":
                continue
            executor = executors.get(b.name)
            if executor is None:
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": b.id,
                     "content": f"Outil inconnu : {b.name}"}
                )
                continue
            text, artifact = executor(b.input or {}, profile_id, ctx)
            if artifact:
                artifacts.append(artifact)
            tool_results.append(
                {"type": "tool_result", "tool_use_id": b.id, "content": text}
            )
        api_messages.append({"role": "user", "content": tool_results})
    else:
        # Tool-iteration budget exhausted while the model still wanted tools:
        # force one final text-only answer so the player never faces silence
        # after a long turn. tool_choice "none" keeps the transcript (which
        # contains tool blocks) valid while forbidding further calls.
        resp = llm.create_message(system, api_messages, tools=tools,
                                  tool_choice={"type": "none"}, **live)
        if resp is not None:
            for b in resp.content:
                if b.type == "text" and b.text.strip():
                    texts.append(b.text.strip())

    final = "\n\n".join(texts).strip() or (
        "Je n'ai pas réussi à formuler une réponse cette fois-ci — c'est un "
        "raté de mon côté, pas un problème avec ta question. Reformule ou "
        "renvoie ton message, et j'y réponds."
    )
    return final, artifacts


def _fallback_turn(profile_id: int, user_text: str):
    """Key-free path: one-shot intent → analyse, with a heads-up note."""
    parsed = intent.parse_intent(user_text)
    note = (
        "ℹ️ Le chat complet nécessite une clé ANTHROPIC_API_KEY. En attendant, "
        "voici une analyse ponctuelle de ta demande."
    )
    if "bracket" in user_text.lower():
        return ("Le chat complet nécessite une clé ANTHROPIC_API_KEY, mais l'onglet "
                "« Bracket » analyse tes decks sans elle."), []
    distinct, _ = db.collection_count(profile_id)
    if not distinct:
        return note + "\n\nTa collection est vide : importe d'abord un export ManaBox.", []

    if parsed.get("format") in formats60.FORMATS:
        text, artifact = _exec_research_archetype(
            {"format": parsed["format"], **parsed}, profile_id
        )
    else:
        text, artifact = _exec_suggest_commanders(parsed, profile_id)
    artifacts = [artifact] if artifact else []
    return f"{note}\n\n{text}", artifacts


def _generate_reply(conversation_id: int, profile_id: int, user_text: str):
    """Run the agent (or key-free fallback) for an already-stored user message."""
    if not llm.is_available():
        return _fallback_turn(profile_id, user_text)
    api_messages = _history_messages(conversation_id)
    system = SYSTEM_PROMPT
    # The player-style memory personalises the conversation (defaults,
    # examples); an explicit request in the turn always overrides it.
    style = playerprofile.style_prompt_block(profile_id)
    if style:
        system = f"{system}\n\n{style}"
    snapshot = _context_snapshot(conversation_id)
    if snapshot:
        system = f"{system}\n\n{snapshot}"
    return _agent_loop(api_messages, profile_id, system, conversation_id)


def run_turn(conversation_id: int, profile_id: int, user_text: str,
             generate=None, learn_style: bool = True) -> None:
    """Append the user message, run the agent, and store the assistant reply.

    Blocking (network I/O in the tools). Kept synchronous for the key-free path
    and the tests; the web app uses ``start_turn`` to run this off-request.
    ``generate(conversation_id, profile_id, user_text) -> (text, artifacts)``
    defaults to the deckbuilding agent; ``learn_style`` feeds the exchange to
    the player-style memory (off for the rules judge, whose questions say
    nothing about how the player builds decks).
    """
    user_text = (user_text or "").strip()
    if not user_text:
        return
    generate = generate or _generate_reply
    db.add_message(conversation_id, "user", user_text)
    text, artifacts = generate(conversation_id, profile_id, user_text)
    db.add_message(conversation_id, "assistant", text, artifacts=artifacts or None)
    db.touch_conversation(conversation_id, title=user_text)
    # Every exchange feeds the player-style memory (background, coalesced).
    if learn_style:
        playerprofile.schedule_refresh(profile_id)


def create_pool_conversation(profile_id: int, pool_items, fmt: str, intent: dict) -> int:
    """Build a deck from an imported card list and open a chat seeded with it.

    Returns the new conversation id. Blocking (Scryfall + LLM); call it off the
    request thread. The deck lands as the first assistant message so the player
    can immediately discuss/refine it ("plutôt en bleu", "pourquoi cette carte").
    """
    spec = poolbuild.SPECS.get(fmt) or poolbuild.SPECS[poolbuild.DEFAULT_FORMAT]
    title = f"Deck {spec.label}"
    cid = db.create_conversation(profile_id, title=title)

    pool_total = sum(int(q) for _, q in pool_items)
    distinct = len(pool_items)
    user_text = (
        f"J'ai importé une liste de {pool_total} cartes ({distinct} cartes uniques) "
        f"pour construire un deck {spec.label}. Propose-moi le meilleur deck."
    )
    db.add_message(cid, "user", user_text)

    if not pool_items:
        db.add_message(
            cid, "assistant",
            "La liste importée est vide ou illisible. Colle une liste de cartes "
            "(une par ligne, ex. « 2 Lightning Bolt ») ou un export CSV.",
        )
        db.touch_conversation(cid, title=title)
        return cid

    artifact, deck = build_pool_artifact(pool_items, fmt, intent, profile_id=profile_id)
    invalid = deck.get("invalid") or []
    intro = _pool_summary(deck)
    if deck.get("archetype", {}).get("strategy"):
        intro += "\n\n" + deck["archetype"]["strategy"]
    if invalid:
        unknown = deck.get("unknown") or []
        illegal = [n for n in invalid if n not in unknown]
        if unknown:
            intro += "\n\nCartes introuvables sur Scryfall, ignorées : " + _name_list(unknown)
        if illegal:
            intro += "\n\nCartes illégales dans ce format, ignorées : " + _name_list(illegal)
    intro += (
        "\n\nDis-moi si tu veux ajuster (autres couleurs, plus agressif, un thème "
        "précis, un autre format) ou pose-moi des questions sur le deck."
    )
    db.add_message(cid, "assistant", intro, artifacts=[artifact])
    db.touch_conversation(cid, title=title)
    return cid


# --- Asynchronous turns --------------------------------------------------
# A chat turn can take far longer than Cloudflare's ~100s edge timeout (cold
# EDHREC/Scryfall lookups, several LLM rounds). We therefore answer the POST
# immediately and run the turn in a background thread; the page polls
# ``is_pending`` and shows a spinner until the reply lands. The registry is
# in-memory — fine for the single-worker personal deployment.
_inflight: set[int] = set()
_inflight_lock = threading.Lock()
# Thinking summary of the running turn, shown in the waiting bubble. Ephemeral
# like the rest of the intra-turn transcript (invariant 6): dropped with the
# in-flight flag, never persisted.
_thinking: dict[int, str] = {}
_THINKING_TAIL = 1500


def _thinking_sink(conversation_id):
    """Callback accumulating thinking deltas for a background turn, else None."""
    try:
        cid = int(conversation_id)
    except (TypeError, ValueError):
        return None
    with _inflight_lock:
        if cid not in _inflight:
            return None

    def sink(delta: str) -> None:
        with _inflight_lock:
            if cid in _inflight:
                _thinking[cid] = (_thinking.get(cid, "") + delta)[-_THINKING_TAIL:]
    return sink


def thinking_text(conversation_id) -> str:
    """Latest thinking summary of the conversation's running turn ("" if none)."""
    try:
        cid = int(conversation_id)
    except (TypeError, ValueError):
        return ""
    with _inflight_lock:
        return _thinking.get(cid, "").strip()


def is_pending(conversation_id) -> bool:
    """True while a background turn for this conversation is still running."""
    try:
        cid = int(conversation_id)
    except (TypeError, ValueError):
        return False
    with _inflight_lock:
        return cid in _inflight


def _worker(conversation_id: int, profile_id: int, user_text: str,
            generate, learn_style: bool) -> None:
    try:
        text, artifacts = generate(conversation_id, profile_id, user_text)
    except Exception:  # never leave the conversation hanging on a spinner
        logger.exception("chat turn failed (conversation %s)", conversation_id)
        text, artifacts = (
            "Désolé, une erreur est survenue pendant le traitement. Réessaie.",
            [],
        )
    try:
        db.add_message(conversation_id, "assistant", text, artifacts=artifacts or None)
    finally:
        # Clear the flag only after the reply is persisted, so a non-pending
        # poll always finds the new message.
        with _inflight_lock:
            _inflight.discard(conversation_id)
            _thinking.pop(conversation_id, None)
    # Every exchange feeds the player-style memory (background, coalesced).
    if learn_style:
        playerprofile.schedule_refresh(profile_id)


def start_turn(conversation_id: int, profile_id: int, user_text: str,
               generate=None, learn_style: bool = True) -> None:
    """Store the user message and process the reply in a background thread.

    Returns immediately so the HTTP request stays well under the proxy timeout.
    ``generate``/``learn_style``: see ``run_turn``.
    """
    user_text = (user_text or "").strip()
    if not user_text:
        return
    generate = generate or _generate_reply
    cid = int(conversation_id)
    with _inflight_lock:
        if cid in _inflight:
            return  # a turn is already running for this conversation
        _inflight.add(cid)
    try:
        # Persist the user message + title up front so the redirect shows it at once.
        db.add_message(cid, "user", user_text)
        db.touch_conversation(cid, title=user_text)
        threading.Thread(
            target=_worker, args=(cid, profile_id, user_text, generate, learn_style),
            daemon=True,
        ).start()
    except BaseException:
        # If the write or thread spawn fails, the worker will never run: clear
        # the flag so the conversation isn't stuck on a spinner forever.
        with _inflight_lock:
            _inflight.discard(cid)
            _thinking.pop(cid, None)
        raise
