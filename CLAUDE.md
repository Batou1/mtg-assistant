# CLAUDE.md — Guide pour agents IA

Application web **locale et personnelle** d'aide au deckbuilding Magic: the Gathering.
L'utilisateur importe sa collection (CSV ManaBox), décrit en français le deck qu'il
veut, et obtient des suggestions de commandants, des decklists complètes, une analyse
de complétude et une liste d'achat en EUR — le tout piloté soit par formulaire, soit
par un chat itératif (tool-calling Claude).

## ⚠️ Base de données = données de production

`data/app.db` contient les **vraies collections des utilisateurs** (c'est la base
que le service launchd déployé utilise aussi). Ne JAMAIS tester un import, une
suppression de profil ou toute écriture contre le serveur de dev lancé sur ce
répertoire : une requête sans cookie atterrit sur le premier profil et
`replace_collection` écrase sa collection sans confirmation. Pour tout test
manuel, lancer une instance isolée :

```bash
MTG_DB_PATH=/tmp/test.db MTG_BULK_AUTO_REFRESH=0 .venv/bin/uvicorn app.main:app --port 8991
```

## Commandes

```bash
./run.sh                      # lance l'app en local (crée .venv, installe les deps)
.venv/bin/python -m pytest tests/ -q     # tests (~1s, AUCUN réseau requis)
.venv/bin/python -m app.bulk_data        # import bulk Scryfall forcé (long, ~2.7 GB)
.venv/bin/python -m app.bulk_data data/all-cards-*.jsonl  # bootstrap depuis un fichier local
.venv/bin/python -m app.prices   # reconstruit l'index « édition la moins chère » (~20 s)
.venv/bin/python -m app.rules    # (ré)importe les Comprehensive Rules depuis wizards.com (~1 Mo)
.venv/bin/python -m app.rules "MagicCompRules 20260819.txt"  # import depuis un .txt local
./deploy/install-service.sh   # installe le service launchd macOS (prod perso)
```

Secrets dans `.env` (gitignoré, sourcé par `run.sh` et `deploy/serve.sh`) :
`ANTHROPIC_API_KEY` (chat/intent/archétypes), `MTG_BRAVE_API_KEY` (recherche web 60 cartes).
**Sans clé Anthropic, l'app doit continuer à fonctionner** (parsing heuristique,
pas de chat complet) — toute nouvelle fonctionnalité LLM doit avoir un fallback ou
un message explicite.

## Stack et architecture

FastAPI + Jinja2 (rendu serveur, pas de build JS) + SQLite (`data/app.db`) + httpx.
LLM : API Anthropic (`claude-opus-5-6` par défaut, `MTG_ANTHROPIC_MODEL` pour changer).
Réflexion adaptative toujours active ; sa profondeur est réglée **par tâche** via
`output_config.effort` (`settings.effort_*`, env `MTG_EFFORT_*`) : `low` pour les
transformations courtes (intent, requête Scryfall, mémoire du style, plan de jeu),
`high` pour choisir des cartes (pool/Limité/60 cartes), le chat et le juge. Tout
nouvel appel LLM passe un effort explicite (le défaut d'Opus 5.6 est `medium`) et un
`max_tokens` qui couvre la réflexion EN PLUS du texte (sinon réponse vide).
Un seul worker uvicorn ; l'état en mémoire (caches, registre `_inflight` du chat)
suppose ce déploiement mono-process.

### Flux principal (formulaire `/suggest`)

```
wish (texte FR) → intent.parse_intent (LLM + fallback heuristique, backfill croisé)
  → format Commander ?  → analysis.analyze  (candidats = commandants POSSÉDÉS
  |                        + discovery des non-possédés via pages carte EDHREC ;
  |                        données par variante via variants.py : PDHREC, MTGTop8)
  |    « hors collection » → analysis.find_commanders (pages thème EDHREC + pool
  |                          Scryfall local, marche avec collection vide)
  → format 60 cartes ?  → formats60.analyze (Brave Search → LLM propose un deck
                           complet 60 cartes {name,count} + manabase → CHAQUE carte
                           validée Scryfall existence + légalité, copies clampées à 4,
                           complété à 60 avec des bases ; possession comptée PAR
                           exemplaire ; deck chiffré aux vrais prix puis RECONSTRUIT
                           par le LLM tant qu'il dépasse le budget (2 passes max) ;
                           decklist_text exportable)
                           budget 0 € ou owned_only → mode 100 % COLLECTION : le
                           LLM reçoit le pool des cartes POSSÉDÉES (légales, dans
                           les couleurs, copies libres, cache local) et choisit
                           dedans ; chaque count est borné aux exemplaires
                           possédés, une carte hors pool est ÉCARTÉE (not_owned),
                           jamais achetée ; repli heuristique sans clé)
Résultats → buylist.build (glouton, ordre EDHREC, budget + plafond/carte en EUR ;
                           accepte nom seul ou (nom, qté))
```

### Filtres de la collection (`/collection`)

```
GET /collection?ask=…&q=…&qgen=…&panel=…&type=…&colors=…&mana=…&sort=…&dir=…
  q ≠ qgen (boîte modifiée à la main) → `q` GAGNE, rien d'autre n'est appliqué
  sinon ask (français) → nlquery.translate  (LLM → requête Scryfall, RE-PARSÉE
                     par scryquery ; 1 tentative de réparation avec l'erreur du
                     parseur, sinon repli heuristique ; cache dans `meta`)
                     → REMPLACE la requête
  sinon panneau → collection.panel_query + combine  (termes AJOUTÉS à `q`)
  → scryquery.parse         (AST ; QueryError = message affiché, aucun résultat)
  → collection.search       (filtrage puis tri côté serveur, cache local uniquement)
```

Les clés propres à la collection (`qty`, `deck`, `total`, `is:indeck`,
`is:spare`, `indeck:<nom de deck ManaBox>`) lisent le dict `extra` de
`collection.search`, jamais la carte Scryfall ; le sélecteur « Deck » du
panneau émet `indeck="<nom>"` (correspondance exacte), la boîte en français
`indeck:<sous-chaîne>`.
Quand la requête EXIGE un deck (terme `indeck` positif, hors `or`/`-` —
`Query.deck_scope`), la quantité affichée et la valeur sont celles des copies
DANS ce(s) deck(s), lues dans la table `collection_decks` (copies par deck,
remplie à l'import) ; `owned_qty` garde le total possédé. La ligne
`collection` ne suffit pas : l'import fusionne les printings identiques de
plusieurs decks et perd la répartition.

Le filtrage est **entièrement côté serveur** : la page n'embarque que les cartes
qui matchent.

**La boîte `q` est l'état.** Le panneau de filtres et la boîte en français sont
des *constructeurs* à usage unique : ce qu'ils expriment est compilé dans la
boîte `q`, puis leurs champs sont re-rendus VIDES. La requête affichée décrit
donc toujours exactement ce qui est filtré, et reste modifiable — sans relancer
le LLM. Deux champs cachés portent cet état : `qgen` (la requête générée au
rendu précédent, pour distinguer une modification manuelle d'un simple écho) et
`panel` (l'ouverture du `<details>`, qui est une décision de l'utilisateur :
filtrer ne doit ni l'ouvrir ni le refermer).

### Onglet Règles (`/rules`)

```
question FR → judge.generate_reply (même boucle agent que le chat, tools du juge)
  search_rules / get_rule / lookup_glossary → rules.py (corpus CR local, en anglais)
  lookup_card → Scryfall (texte Oracle + rulings Gatherer)
  → texte « Réponse : … / Explication : … » → judge.build_artifact
     (artefact `ruling` : réponse, explication, citations VÉRIFIÉES dans le corpus)
  → rendu : rules_html() transforme [702.19b] en lien vers /rules/r/702.19b
     (drawer dans la page) ; un numéro absent du corpus est affiché barré « non vérifié »
```

Les conversations du juge partagent les tables `conversations`/`messages` avec
le chat, distinguées par la colonne `kind` (`deck` | `rules`) et un cookie
séparé (`rules_conversation_id`) ; `db.list_conversations(pid, kind)` ne
mélange jamais les deux onglets, et la mémoire du style de jeu n'est pas
alimentée par les questions de règles.

### Onglet Bracket (`/bracket`)

```
decklist (texte, .txt, deck ManaBox, bouton d'un deck généré)
  → brackets.parse (sections : la réserve ne compte pas ; commandant déduit, sinon demandé)
  → critères officiels : Game Changers, mana rapide, combos à 2 cartes (spellbook.py),
    tours supplémentaires, déni de terrains   → un plancher de bracket par critère
  → goldfish.simulate : tour de la 1re élimination / de la table → plancher de rythme
  → verdict = max des planchers, affiché critère par critère
  → chat : outil `analyze_bracket` (dernier deck généré, y compris pendant le tour en
    cours via `ctx["artifacts"]` ; deck ManaBox ; liste collée), artefact `bracket`
  → /bracket/opinion (à la demande) : second avis LLM, CONSULTATIF
```

### Modules (`app/`)

| Module | Rôle |
|---|---|
| `main.py` | Routes FastAPI, profils (cookie), rendu Jinja. Pas de logique métier. |
| `config.py` | `settings` (dataclass figée), tout surchargeable par env `MTG_*`. |
| `db.py` | Tout le SQLite : profils, collections, caches cards/edhrec, conversations, meta. |
| `intent.py` | Wish FR → intent structuré. LLM d'abord, heuristique en secours, backfill croisé. |
| `analysis.py` | Suggestions de commandants (possédés + discovery + finder par thème). |
| `edhrec.py` | Client EDHREC (endpoints json.edhrec.com non officiels) + extraction défensive. |
| `variants.py` | Choix de la source par variante (EDHREC / PDHREC / MTGTop8), repli EDHREC signalé, complément de pool, `source_info`. |
| `pdhrec.py` | Client PDHREC (Pauper Commander) : pages commandant, staples, listes par couleur → payload forme EDHREC. |
| `mtgtop8.py` | Client MTGTop8 (Duel Commander) : decklists de tournoi agrégées + `deck_stats` manabase, métagame récent. |
| `duelbans.py` | Liste officielle Duel Commander « bannis comme commandant » (duelcommander.org), mémoïsée, repli Scryfall `restricted`. |
| `webfetch.py` | GET HTML/texte poli (en-têtes navigateur, throttle, backoff) pour les sources scrapées. |
| `scryfall.py` | Résolution nom/id → carte (batch `/cards/collection`), accesseurs (prix **de ce printing**, image…), rulings officiels (`rulings`, cachés dans `meta`). |
| `prices.py` | Index « édition la moins chère » par nom (prix d'ACHAT), construit depuis le bulk. |
| `bulk_data.py` | Import des exports bulk Scryfall + rafraîchissement auto en thread démon. |
| `cardsearch.py` | Recherche dans le pool Scryfall local en mémoire (type/keyword/texte oracle). |
| `scryquery.py` | Parseur + évaluateur de la syntaxe Scryfall (`t:`, `o:`, `mv<=3`, `or`, `-`, regex…). |
| `nlquery.py` | Question en français → requête Scryfall (LLM validé par `scryquery`, repli mots-clés). |
| `deckgen.py` | Decklist Commander 100 cartes depuis la page EDHREC (déterministe). |
| `poolbuild.py` | Meilleur deck depuis une liste fournie (`FormatSpec` par format ; LLM + fallback). |
| `formats60.py` | Deck 60 cartes complet par archétype (Brave → LLM → validation Scryfall, 4-of, manabase). |
| `chat.py` | Boucle agent (tools Anthropic sur les modules ci-dessus), tours en thread. `_agent_loop`/`start_turn` acceptent d'autres outils et un autre générateur : c'est ce que réutilise le juge. |
| `rules.py` | Comprehensive Rules officielles : téléchargement du `.txt` lié sur magic.wizards.com/en/rules, parsing (règles numérotées, exemples, glossaire) en SQLite, index mémoire pour la recherche par mots-clés, `get_rule` (parent/chapitre/sous-règles), vérification mensuelle en thread. |
| `judge.py` | Onglet Règles : agent « juge » (tools `search_rules`, `get_rule`, `lookup_glossary`, `lookup_card` + rulings Scryfall), réponse directe puis explication, citations `[702.19b]` re-vérifiées dans le corpus, rendu HTML des citations cliquables. Repli sans clé : recherche par mots-clés. |
| `brackets.py` | Bracket Commander (règles du 14/12/2026) : listes officielles, critères, verdict, second avis LLM validé. |
| `spellbook.py` | Client Commander Spellbook : combos contenues dans une liste + drapeaux par carte (déni de terrains, tour supplémentaire). |
| `goldfish.py` | Simulation sans adversaire (déterministe, graine = la liste) : tour de la première élimination et de la victoire. |
| `playerprofile.py` | Mémoire du style de jeu par profil (decks ManaBox + chats + formulaires) : synthèse LLM avec repli heuristique, stockée dans `meta` (`player_profile:<pid>`), rafraîchie en thread après chaque échange/import, injectée dans le system prompt du chat et affichée sur l'accueil. |
| `buylist.py` | Liste d'achat gloutonne sous budget, prix EUR Cardmarket. |
| `collection.py` | Enrichissement + recherche de la collection depuis le cache local uniquement. |
| `commanders.py` | Éligibilité commandant + variantes (`FORMATS`, `SCRYFALL_LEGALITY`). |
| `manabox.py` / `parsing.py` | Parsing CSV ManaBox / decklists collées. |
| `research.py` | Brave Search API (titres+snippets pour ancrer le LLM). |
| `textutil.py` | Aides de présentation (paragraphes, strip Markdown). |

## Invariants à respecter absolument

1. **Ancrage anti-hallucination** : le LLM ne « décide » jamais seul d'une carte.
   Tout nom de carte sorti d'un prompt est re-vérifié en aval — existence Scryfall,
   légalité du format, appartenance au pool fourni (`poolbuild`), appartenance à la
   liste des possédées (`pool_bonus`). Si tu ajoutes un usage LLM qui produit des
   noms de cartes, ajoute la validation correspondante.

2. **Une source de cartes par variante Commander** (`variants.fetch_commander`).
   EDHREC n'agrège que le Commander multijoueur : filtrer sa page par légalité
   donnait du « Commander moins les cartes illégales », pas du Duel ni du PDH.
   Commander → EDHREC ; **Pauper Commander → PDHREC** (`pdhrec.py`, HTML
   scrapé, pages par commandant + staples + listes par couleur) ;
   **Duel Commander → MTGTop8** (`mtgtop8.py`, format `EDH` là-bas : les N
   decklists de tournoi les plus récentes du commandant sont agrégées, avec
   `deck_stats` = nb moyen de terrains/bases, qui dimensionne la manabase de
   `deckgen`). Toutes renvoient la forme de payload EDHREC. Si la source
   dédiée n'a rien, repli sur la page EDHREC, **signalé** (`_fallback`,
   affiché dans l'UI et dans le texte d'outil du chat). Pour un deck
   (`complete=True`), un pool trop court est complété par EDHREC puis les
   staples PDH, en tier STRICTEMENT inférieur (`complement`, rempli après
   épuisement du pool natif). La légalité Scryfall (`commanders.SCRYFALL_LEGALITY` :
   `duel`, `paupercommander`) reste appliquée à chaque carte, quelle que soit
   la source. Ne jamais construire d'URL EDHREC spécifique à ces variantes.
   **Commandant PDH = créature (ou Background) avec une impression peu
   commune, légendaire ou non** (`commanders.is_pdh_commander`) : Scryfall
   marque ces cartes `not_legal` en `paupercommander` (illégales dans les 99),
   ce statut ne doit donc PAS les rejeter ; la rareté vient de l'index
   `card_rarities` (construit avec `card_prices` à l'import `all_cards`).
   **Duel Commander a une liste « bannis comme commandant »** (jouables dans
   les 99 : Edgar Markov, Yuriko…) : Scryfall les marque `restricted` en
   `duel`, que `scryfall.legal_in` compte comme légal (juste pour les 99).
   `duelbans.py` lit la liste officielle (duelcommander.org/banlist), qui
   prime ; dernière copie gardée dans `meta`, et sans aucune copie repli sur
   `restricted`. Appliqué par `commanders.is_eligible_commander`.
   Le mode `scoring=True` (analyse de nombreux candidats) n'agrège MTGTop8
   que pour les commandants du métagame récent, avec un échantillon réduit.

3. **Sentinelles EDHREC** : `edhrec.fetch_*` renvoie `{"_not_found": True}` (mis en
   cache) ou `{"_error": True}` (JAMAIS mis en cache, pour réessayer plus tard).
   Toujours tester les deux avant d'utiliser une réponse.

4. **Normalisation des noms** : la clé canonique d'une carte est
   `name.split("//")[0].strip().lower()` (face avant, minuscules). C'est la clé de
   la table `cards`, de `owned_name_keys`, des pools… Toute comparaison de noms
   doit passer par cette normalisation (helper `_norm` dans plusieurs modules).
   `scryfall.resolve_cards` répond sous le nom demandé ET sous cette clé. Il interroge
   Scryfall par la face avant (la forme « A // B » est refusée en lot), tolère accents et
   apostrophes, et ne croit la recherche approximative que si la carte porte vraiment le
   nom demandé. L'édition n'identifie jamais une carte : `parsing` la retire.

5. **Deux contraintes budgétaires indépendantes** : `budget_eur` (total) et
   `max_card_price_eur` (plafond par carte). Elles se propagent ensemble partout
   (intent → analyse → buylist → deckgen → artefacts). Ne pas en fusionner une
   dans l'autre. Le total d'une buylist s'ARRÊTE au budget : ne jamais l'afficher
   comme « le prix du deck » (c'est ce qui faisait passer un deck Vintage à
   4 000 € pour un deck à 190 €). Le coût réel des exemplaires manquants est un
   champ distinct (`deck_cost_eur` + `budget_exceeded`), toujours annoncé.
   **Un budget de 0 € n'est pas un petit budget** : aucune commande Cardmarket
   n'est gratuite, donc « rabaisser » une liste du métagame ne converge jamais.
   `formats60.owned_only(intent)` (budget ≤ 0 ou flag `owned_only`) bascule
   la génération 60 cartes sur la collection (pool possédé → LLM → clamp aux
   exemplaires possédés) : le deck coûte 0 € par construction. Seule une
   carte imposée par le joueur (`include_cards`) peut encore manquer.

6. **Persistance du chat = texte + artefacts uniquement.** Le transcript
   `tool_use`/`tool_result` est éphémère (intra-tour). Le contexte inter-tours est
   reconstruit via `_context_snapshot` (les derniers artefacts re-sérialisés en
   texte dans le system prompt). Si tu ajoutes un type d'artefact : l'enregistrer
   dans `_SNAPSHOT_BUILDERS`, dans `_artifacts.html`, et penser à la
   rétro-compatibilité des artefacts déjà stockés (cf. `db._backfill_artifact`).

7. **Tours de chat asynchrones** : un tour peut dépasser le timeout edge
   Cloudflare (~100 s), donc `POST /chat/message` répond immédiatement et le tour
   tourne dans un thread (`chat.start_turn`) ; la page poll `/chat/status`.
   Ne jamais rendre le traitement d'un tour bloquant dans la requête.

8. **Requêtes lentes hors event loop** : les routes async qui font du travail
   bloquant (Scryfall/EDHREC/LLM) passent par `run_in_threadpool`. Idem pour tout
   nouveau pipeline.

9. **Caches et TTL** : cartes 7 j (`cache_ttl_days`), prix 1 j (`price_ttl_days`),
   EDHREC 7 j. Le cache `cards` est partagé entre profils ; les stats de la page
   d'accueil (`collection_stats:<pid>`) et les prix des printings possédés
   (`collection_prices:<pid>`) sont cachés dans `meta` et invalidés à l'import
   de collection et après un refresh bulk. **Le TTL ne sert qu'à déclencher un
   re-fetch** (`scryfall.resolve_*`) : un lecteur qui ne consulte QUE le cache
   local (page collection, pool possédé de `formats60`, mémoire du style de
   jeu, `card_text_info`) passe `ttl_days=db.ANY_AGE` — pour lui une carte est
   résolue ou non, jamais « périmée ». Sinon, le jour où le refresh bulk
   s'arrête (ça s'est produit : Scryfall a renommé `size` en
   `compressed_size` et le scheduler a planté 40 jours), toute la collection
   devient « non résolue » et disparaît de chaque filtre par type/couleur.

10. **Deux prix différents pour deux questions différentes.** « Combien vaut ma
    carte ? » et « combien va me coûter cette carte ? » n'ont pas la même
    réponse, et le printing canonique de Scryfall (« la version reconnaissable
    la plus récente ») ne répond correctement ni à l'une ni à l'autre.
    - **Collection = l'édition possédée.** `scryfall.price_eur(card, foil=…)`
      price le printing qu'on lui donne ; `collection` le résout via l'entrée
      `id:<uuid>` de la ligne ManaBox (Chainer, Dementia Master vaut 44 € en
      Torment et 0,24 € dans le printing canonique ; un foil est chiffré au
      prix foil). Lire ces printings coûte une ligne éparpillée dans une table
      de plusieurs Go PAR exemplaire possédé, donc le résultat est mémoïsé dans
      `meta` (`collection_prices:<pid>`) et invalidé exactement là où les stats
      le sont : import de collection + refresh bulk. Le prix ET le code
      d'édition affichés viennent de cette carte, et `scryquery` filtre dessus
      via `extra` (`eur:`, `s:`) — cf. invariant 14.
    - **Deck / decklist / buylist = l'édition la moins chère.** Une decklist
      nomme une carte, pas une édition : `prices.buy_price_eur` répond depuis
      l'index `card_prices`, construit *pendant* l'import `all_cards` (le seul
      passage qui voit tous les printings) et reconstructible depuis le cache
      local (`prices.rebuild_from_cache`, appelé par le scheduler). Sans index
      il retombe sur le prix du printing en main — l'app doit marcher sans
      import bulk. Les printings **non jouables** (bordure or/argent : World
      Championship, Collector's Edition, Un-cards ; `set_type` memorabilia,
      funny, token…) sont exclus de l'index : ils sont souvent les moins chers
      et ne sont légaux nulle part.

11. **Jamais de printing numérique pour un prix.** Le choix canonique de
    Scryfall pour un nom de carte est parfois une édition MTGO/Arena (Vintage
    Masters, Masters Edition, Alchemy) : `prices.eur` y est nul, donc la carte
    passe pour gratuite (Mishra's Workshop à 0 €). `scryfall.resolve_cards`
    rebascule automatiquement sur un printing papier (`_ensure_paper`, qui
    répare le cache au passage) et l'import bulk `oracle_cards` saute les cartes
    non papier. Toute nouvelle source de cartes doit passer par
    `scryfall.is_paper`.

12. **Politesse envers les APIs externes** : throttle `request_delay`, User-Agent
    dédié, backoff avec jitter sur EDHREC (qui est derrière Cloudflare et bloque
    les clients non-navigateur — les en-têtes `_EDHREC_HEADERS` sont nécessaires).

13. **Copies déjà en deck ≠ copies disponibles.** La colonne ManaBox
    « Binder Type » alimente `collection.deck_qty` ; `db.owned_quantities`
    renvoie `{name_key: (total, deck_qty)}`. La génération de decks minimise le
    recours aux copies en deck : `deckgen` les prend en dernier recours (flag
    `from_deck`, compteur `counts.from_decks`), `formats60` ne compte comme
    possédées que les copies libres (`in_deck_qty` pour l'affichage), et le
    bonus de `poolbuild` les exclut. Toute nouvelle consommation de la
    collection pour construire un deck doit suivre cette convention.

14. **Un seul moteur de filtre pour la collection.** Les contrôles structurés
    de `/collection` sont *compilés* en syntaxe Scryfall par
    `collection.panel_query`, et la recherche en langage naturel est *traduite*
    en syntaxe Scryfall par `nlquery.translate` — jamais évalués par un second
    chemin de code (ni en Python, ni en JS) : c'est ce qui garantit que les
    trois entrées ne peuvent pas diverger, et que la requête affichée dans la
    boîte `q` décrit exactement ce qui a été filtré. Corollaire : toute nouvelle
    entrée de filtrage doit écrire dans cette boîte, jamais filtrer à côté
    d'elle, et une requête modifiée à la main l'emporte toujours. Côté LLM :
    ce qu'il produit est une *requête*, systématiquement re-parsée par
    `scryquery` avant d'être appliquée — c'est l'ancrage anti-hallucination
    (invariant 1) transposé aux filtres, une clé inventée est rejetée, jamais
    appliquée. Une clé inconnue lève
    `scryquery.QueryError` (message affiché, zéro résultat) plutôt que d'être
    ignorée. Une carte que le cache n'a pas encore résolue n'a que son nom :
    tout filtre portant sur des données de carte doit répondre « non » pour
    elle (`_Term.needs_card`), sinon une identité de couleur absente rendrait
    `id<=u` vrai partout. Même règle pour ce qui dépend de l'exemplaire et non
    du nom : quantités (`qty`, `deck`, `total`), mais aussi **prix et édition**
    (`eur`, `price`, `is:priced`, `s:`) passent par le dict `extra` fourni par
    `collection.search`, pour filtrer sur le printing possédé — celui-là même
    que la page affiche — et non sur le choix canonique de Scryfall.

15. **Le juge cite les Comprehensive Rules, pas sa mémoire.** Le corpus
    (`rules`/`rules_glossary`) est la seule source des citations : le modèle
    doit passer par `search_rules`/`get_rule`, et chaque numéro de règle du
    texte final est re-vérifié (`judge.citations`) — un numéro inconnu est
    affiché comme non vérifié, jamais rendu cliquable. Les règles changent
    à chaque sortie : `rules.needs_check` relit la page wizards.com tous les
    `rules_refresh_days` (30 par défaut, contrôle mensuel) et ré-importe si le
    lien `.txt` a changé ; la date d'entrée en vigueur est affichée dans
    l'onglet et injectée dans le system prompt. Sans corpus (premier
    démarrage hors ligne), les outils répondent explicitement « règles non
    chargées » et l'onglet propose un import manuel — rien ne bloque.
    `MTG_BULK_AUTO_REFRESH=0` coupe TOUS les threads réseau de fond (bulk
    Scryfall et règles) : c'est ce que font les tests.

16. **Le bracket est un calcul explicable, pas un avis.** Chaque critère donne un
    plancher et les cartes responsables ; le verdict est leur maximum. Ce qui
    relève de l'intention (thème du bracket 1, ultime de planeswalker, combo qui
    exige un board) est marqué « à vérifier », jamais tranché en silence. La
    simulation ne peut que RELEVER le bracket, et seulement si la partie médiane
    bat l'attente officielle : mesurée sur les decks moyens d'EDHREC, sa médiane
    distingue mal les brackets, donc un résultat lent ne prouve rien. L'avis du
    LLM ne modifie jamais le verdict et ne peut citer que des cartes du deck.
    Spellbook injoignable = combos « non vérifiées » et « au moins bracket N »,
    jamais « aucune combo ». Les listes de `brackets.py` sont à mettre à jour à
    chaque annonce officielle (`RULES_DATE`, `NEXT_REVIEW` : prochain point le
    8 mars 2027) ; dans l'UI, un bracket se nomme par son nom officiel actuel
    (Exhibition, Battlecruiser, Clash, High-Power, Unlimited), le numéro en second.
    L'export ManaBox ne dit pas qui est le commandant : il est déduit de
    l'identité de couleur du deck, sinon demandé, et le choix du joueur est
    mémorisé par deck dans `meta` (`bracket_commanders:<pid>`). Des terrains de base
    sous-comptés (souvent un exemplaire de chaque dans ManaBox) sont complétés jusqu'à
    100 cartes (`_missing_basics`), toujours signalé dans `warnings`, jamais en silence. Un écart avec les drapeaux Spellbook est signalé dans la page.

## Conventions

- **UI et prompts LLM en français ; code, docstrings et commentaires en anglais.**
  Les réponses du modèle destinées à l'utilisateur sont en français.
- Docstrings expliquant le *pourquoi* (contraintes, pièges), pas le *quoi*.
- Tests dans `tests/`, sans réseau : les appels httpx/LLM sont monkeypatchés
  (`conftest.py` bloque `webfetch.get_text` pour TOUS les tests : PDHREC et
  MTGTop8 y apparaissent en erreur, donc en repli EDHREC),
  la DB pointe vers un fichier temporaire via `MTG_DB_PATH` (voir les fixtures
  existantes). Toute nouvelle fonctionnalité suit ce modèle.
- Piège Jinja connu : ne pas nommer une clé de dict `items` (collision avec
  `dict.items` — cf. `buylist` qui utilise `to_buy`).
- Le schéma SQLite se migre en place au démarrage (`db.init_db` +
  `_migrate_collection`) : pas d'outil de migration, ajouter les colonnes/tables
  avec `IF NOT EXISTS` ou une migration idempotente du même style.
- **Incrémenter `APP_VERSION`** (`app/main.py`, affiché dans le footer via
  `base.html`) à CHAQUE nouvelle PR, même pour un correctif mineur (+0.1 ;
  passage majeur seulement pour une refonte significative).

## Déploiement (perso)

Service launchd macOS (`deploy/install-service.sh`), uvicorn lié à `127.0.0.1`
uniquement, exposé via un tunnel Cloudflare existant (`deploy/tunnel-ingress.snippet.yml`).
L'app n'a **aucune authentification propre** : la protection attendue est
**Cloudflare Access** devant le hostname. Ne jamais binder sur `0.0.0.0` ni
supposer que les routes sont privées.
