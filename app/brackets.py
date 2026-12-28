"""Commander bracket analysis (official system as updated on December 14, 2026).

The verdict is a maximum over named criteria. Each criterion states the lowest
bracket whose expectations the deck still meets, and the cards responsible, so
the page can show exactly why a deck landed where it did:

* the five card criteria are the article's own restrictions (Game Changers,
  permanent fast mana, extra turns, two-card combos, mass land denial);
* the pace criterion compares the simulated turn of the first elimination
  (app/goldfish.py) with the bracket's "around N turns of setup before losing".

Pace can only RAISE the bracket, and only when the median game beats the
expectation by more than a full turn. The simulator separates EDHREC's average
decks per bracket on their fast draws but hardly on their median, so a fast
median is evidence while a slow one is not.

Nothing here can read intent, which the article insists on. Whatever depends on
it (bracket 1's theme, a planeswalker's unlikely ultimate, a combo that needs an
unnamed third piece) is reported as "to check", never silently decided. The LLM
second opinion (:func:`opinion`) is displayed next to the verdict and never
changes it.
"""
import datetime
import json
import re

from . import commanders as commanders_mod
from . import db, goldfish, llm, parsing, scryfall, spellbook

SOURCE_URL = ("https://magic.wizards.com/en/news/announcements/"
              "commander-brackets-beta-update-december-14-2026")
RULES_DATE = "14 décembre 2026"
# Next check-in announced by the Commander Format Panel: past this date the
# lists below may be outdated and the page says so.
NEXT_REVIEW = datetime.date(2027, 3, 8)

BRACKETS = {
    1: {"name": "Exhibition", "setup_turns": 9,
        "expect": "Decks à thème qui sacrifient volontairement la puissance à l'ambiance ou à l'originalité."},
    2: {"name": "Battlecruiser", "setup_turns": 8,
        "expect": "Peu de pression en début de partie, victoires progressives et annoncées sur plusieurs tours."},
    3: {"name": "Clash", "setup_turns": 7,
        "expect": "Plans de jeu réguliers et interaction fréquente ; un bon board se convertit en victoire en un ou deux tours."},
    4: {"name": "High-Power", "setup_turns": 5,
        "expect": "Parties explosives, victoires soudaines possibles à partir de presque rien."},
    5: {"name": "Unlimited", "setup_turns": None,
        "expect": "Aucune restriction, la partie peut finir à n'importe quel tour. Inclut le cEDH."},
}

GAME_CHANGERS = {
    "Disruption": [
        "Aura Shards", "Braids, Cabal Minion", "Cyclonic Rift", "Drannith Magistrate",
        "Farewell", "Fierce Guardianship", "Force of Will", "Glacial Chasm",
        "Grand Arbiter Augustin IV", "Humility", "Narset, Parter of Veils", "Notion Thief",
        "Opposition Agent", "Orcish Bowmasters", "Teferi's Protection",
        "Tergrid, God of Fright", "The Tabernacle at Pendrell Vale"],
    "Tutors": [
        "Crop Rotation", "Demonic Consultation", "Demonic Tutor", "Enlightened Tutor",
        "Entomb", "Gamble", "Gifts Ungiven", "Imperial Seal", "Intuition", "Mystical Tutor",
        "Natural Order", "Survival of the Fittest", "Tainted Pact", "Vampiric Tutor",
        "Worldly Tutor"],
    "Resource Advantage": [
        "Bolas's Citadel", "Field of the Dead", "Griselbrand", "Jeska's Will", "Mana Drain",
        "Necropotence", "Rhystic Study", "Seedborn Muse", "Smothering Tithe",
        "Sylvan Primordial", "The One Ring"],
    "Permanent Fast Mana": [
        "Ancient Tomb", "Chrome Mox", "Gaea's Cradle", "Gemstone Caverns", "Grim Monolith",
        "Lion's Eye Diamond", "Mana Vault", "Mishra's Workshop", "Mox Amber", "Mox Diamond",
        "Mox Opal", "Serra's Sanctum"],
    "Combo Pieces": [
        "Ad Nauseam", "Displacer Kitten", "Thassa's Oracle", "Underworld Breach"],
}
CATEGORY_LABELS = {
    "Disruption": "Perturbation", "Tutors": "Tuteurs",
    "Resource Advantage": "Avantage de ressources",
    "Permanent Fast Mana": "Mana rapide permanent", "Combo Pieces": "Pièces de combo",
}
_GC_CATEGORY = {scryfall.norm_name(n): cat for cat, names in GAME_CHANGERS.items() for n in names}

# Offline fallback for mass land denial, when Commander Spellbook (which flags
# it per card) is unreachable: the most played ones, not an exhaustive list.
_LAND_DENIAL = {scryfall.norm_name(n) for n in (
    "Acid Rain", "Apocalypse", "Armageddon", "Back to Basics", "Balancing Act",
    "Bend or Break", "Blood Moon", "Boil", "Boiling Seas", "Boom // Bust", "Burning of Xinye",
    "Burning Sands", "Cataclysm", "Catastrophe", "Choke", "Contamination", "Death Cloud",
    "Decree of Annihilation", "Destructive Force", "Devastating Dreams", "Devastation",
    "Epicenter", "Fall of the Thran", "Flashfires", "Global Ruin", "Harbinger of the Seas",
    "Hokori, Dust Drinker", "Impending Disaster", "Infernal Darkness", "Jokulhaups",
    "Keldon Firebombers", "Magus of the Balance", "Magus of the Moon", "Mana Vortex",
    "Myojin of Infinite Rage", "Obliterate", "Price of Glory", "Ravages of War",
    "Realm Razer", "Restore Balance", "Rising Waters", "Ritual of Subdual", "Ruination",
    "Soulscour", "Stasis", "Static Orb", "Storm Cauldron", "Sunder", "Tectonic Break",
    "Tsunami", "Wake of Destruction", "Wildfire", "Winter Moon", "Winter Orb", "Worldfire")}

_EXTRA_TURN_RE = re.compile(r"\btakes? (?:an|two|three|that many|x) extra turns?\b", re.I)
_RECURSION_RE = re.compile(
    r"(?:return|cast|copy)[^.]*\b(?:instant|sorcery)\b[^.]*\bgraveyard|"
    r"\b(?:instant|sorcery)\b[^.]*\bgraveyard[^.]*\b(?:has|have|gains?) flashback|"
    r"return target card from your graveyard to your hand", re.I)
# "a lot of ways to recur instants and sorceries" (article): our reading.
_RECURSION_MANY = 3

_COMMANDER_TAG_RE = re.compile(r"\[commander\b[^\]]*\]|\*cmdr\*", re.I)
_SECTION_RE = re.compile(
    r"^(?:#+\s*|//\s*)?(commanders?|companion|deck|main(?:board| ?deck)?|side ?board|"
    r"maybe ?board|considering|tokens?)\s*:?\s*(?:\(\d+\))?\s*:?$", re.I)
_SKIPPED_SECTIONS = ("side", "maybe", "considering", "token", "companion")

DECK_SIZE = 100
# Basics added to an incomplete manabase stop there: beyond, what is missing is
# spells. Lists missing more cards than that are not decks to complete.
_MAX_LANDS = 40
_MAX_FILLED_LANDS = 40
_BASICS = {"W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest"}

MIN_CARDS_FOR_PACE = 80
MIN_LANDS_FOR_PACE = 20


# --- Decklist ------------------------------------------------------------

def parse(text: str) -> dict:
    """Split a pasted decklist into commanders and main deck.

    ``parsing.parse_decklist`` flattens sections, but here a sideboard card must
    not count as a Game Changer and the commander has to be known. Returns
    ``{"commanders": [names], "main": [(name, qty)], "unrecognized": [lines],
    "isolated": [[names], …]}`` where ``isolated`` holds the first and last
    blank-line-separated blocks when they have one or two cards: that is where
    unlabelled exports put the commander.
    """
    section = "deck"
    commander_lines, main_lines, blocks = [], [], [[]]
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            blocks.append([])
            # The app's own export has no "Deck" header after the commander.
            if section.startswith("commander") and commander_lines:
                section = "deck"
            continue
        header = _SECTION_RE.match(line)
        if header:
            section = header.group(1).lower()
            blocks.append([])
            continue
        if line.lower().startswith("sb:") or section.startswith(_SKIPPED_SECTIONS):
            continue
        if _COMMANDER_TAG_RE.search(line):
            commander_lines.append(_COMMANDER_TAG_RE.sub("", line))
        elif section.startswith("commander"):
            commander_lines.append(line)
        else:
            main_lines.append(line)
            blocks[-1].append(line)
    leaders, bad1 = parsing.parse_decklist("\n".join(commander_lines))
    main, bad2 = parsing.parse_decklist("\n".join(main_lines))
    blocks = [b for b in blocks if b]
    isolated = []
    if len(blocks) > 1:
        for block in (blocks[0], blocks[-1]):
            names = [n for n, _q in parsing.parse_decklist("\n".join(block))[0]]
            if 1 <= len(names) <= 2:
                isolated.append(names)
    return {"commanders": [n for n, _q in leaders], "main": main,
            "unrecognized": bad1 + bad2, "isolated": isolated}


def is_section(line: str) -> bool:
    return bool(_SECTION_RE.match(line.strip()))


def _resolve(names: list[str]) -> tuple[dict, list[str]]:
    """``({norm name: card}, not found)``. Split cards are looked up by front
    face: Scryfall's batch endpoint does not match the "A // B" form."""
    fronts = {scryfall.norm_name(n): n.split("//")[0].strip() for n in names}
    results, _missing = scryfall.resolve_cards(list(fronts.values()))
    cards = {}
    for key in fronts:
        card = results.get(key)
        if card:
            cards[key] = card
    return cards, [n for n in names if scryfall.norm_name(n) not in cards]


def _canonical(name: str, cards: dict) -> str:
    """Scryfall's name for ``name``; ``cards`` learns the new key if it differs."""
    card = cards.get(scryfall.norm_name(name))
    if not card or scryfall.norm_name(card["name"]) == scryfall.norm_name(name):
        return name
    cards[scryfall.norm_name(card["name"])] = card
    return card["name"]


def _find_commanders(deck: dict, cards: dict, chosen: list[str],
                     ask: bool = False) -> tuple[list[str], list[str]]:
    """``(commanders, candidates to choose from)``: exactly one is non-empty,
    unless the list holds no possible commander at all.

    A commander's colour identity contains the whole deck's, which usually
    leaves a single possibility. When no card covers it alone the deck is led by
    partners, and every candidate is offered. ``ask`` skips the deduction (the
    player says it was wrong)."""
    if chosen:
        return chosen[:2], []
    if deck["commanders"]:
        return deck["commanders"][:2], []

    def eligible(name):
        card = cards.get(scryfall.norm_name(name))
        return bool(card) and commanders_mod.is_commander(card)

    for block in deck["isolated"]:
        if all(eligible(n) for n in block):
            return block, []
    candidates = [n for n, _q in deck["main"] if eligible(n)]
    if ask:
        return [], candidates
    colors = {c for card in cards.values() for c in scryfall.color_identity(card)}
    covering = [n for n in candidates
                if colors <= set(scryfall.color_identity(cards[scryfall.norm_name(n)]))]
    candidates = covering or candidates
    return (candidates, []) if len(candidates) == 1 else ([], candidates)


def _land_type(card: dict) -> str:
    """``"basic"``, ``"land"`` or ``""``, from the front face."""
    front = (card.get("type_line") or "").split("//")[0]
    return "" if "Land" not in front else "basic" if "Basic" in front else "land"


def _missing_basics(main, commanders, cards, missing: int) -> dict[str, int]:
    """``{basic land: copies}`` completing a deck whose basics are under-counted.

    Many ManaBox collections hold one copy of each basic, whatever the deck
    really plays: the export then says "1 Mountain", and the true number exists
    nowhere in it. Split by the coloured symbols of the spells."""
    spells = [(cards[scryfall.norm_name(n)], q) for n, q in main
              if not _land_type(cards[scryfall.norm_name(n)])]
    lands = sum(q for n, q in main if _land_type(cards[scryfall.norm_name(n)]))
    # Several copies of several spells: a 60-card deck, not an incomplete Commander.
    if not 0 < missing <= _MAX_FILLED_LANDS or sum(1 for _c, q in spells if q > 1) > 1:
        return {}
    count = min(missing, _MAX_LANDS - lands)
    if count <= 0:
        return {}
    leaders = [cards[scryfall.norm_name(n)] for n in commanders]
    identity = {c for card in leaders or [c for c, _q in spells]
                for c in scryfall.color_identity(card)}
    names = [_BASICS[c] for c in _BASICS if c in identity] or ["Wastes"]
    pips = "".join(scryfall.mana_cost(c) for c in leaders + [c for c, _q in spells])
    weights = {n: 1 + sum(c in symbol for symbol in re.findall(r"\{([^}]*)\}", pips))
               for c, n in _BASICS.items() if n in names} or {"Wastes": 1}
    total = sum(weights.values())
    added = {n: count * w // total for n, w in weights.items()}
    for n in sorted(weights, key=lambda n: -(count * weights[n] % total))[:count - sum(added.values())]:
        added[n] += 1
    return {n: q for n, q in added.items() if q}


def _add_basics(main, added: dict[str, int], cards: dict) -> list[tuple[str, int]]:
    left = dict(added)
    out = [(n, q + left.pop(n, 0)) for n, q in main]
    for name in left:
        color = next((c for c, n in _BASICS.items() if n == name), None)
        # Good enough for the simulation, and never worth a network call.
        cards.setdefault(scryfall.norm_name(name), {
            "name": name, "type_line": f"Basic Land — {name}", "cmc": 0, "keywords": [],
            "oracle_text": f"({{T}}: Add {{{color or 'C'}}}.)", "produced_mana": [color or "C"],
            "color_identity": [color] if color else [], "legalities": {"commander": "legal"}})
    return out + list(left.items())


# --- Criteria ------------------------------------------------------------

def _criterion(key, label, rule, limits, floor, found, cards=(), status=None, note="") -> dict:
    """One row of the verdict table. ``floor`` is the lowest bracket allowed by
    this criterion, None when it could not be evaluated."""
    if status is None:
        status = "unknown" if floor is None else "raise" if floor > 1 else "ok"
    return {
        "key": key, "label": label, "rule": rule, "floor": floor, "found": found,
        "cards": list(cards), "status": status, "note": note,
        "cells": [{"bracket": b, "limit": limits[b],
                   "ok": None if floor is None else b >= floor} for b in BRACKETS],
    }


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n <= 1 else many}"


def _game_changers(names: list[str]) -> tuple[list[dict], list[dict]]:
    found = [{"name": n, "category": _GC_CATEGORY[scryfall.norm_name(n)]}
             for n in names if scryfall.norm_name(n) in _GC_CATEGORY]
    fast = [g for g in found if g["category"] == "Permanent Fast Mana"]
    count, quick = len(found), len(fast)
    floor = 1 if count == 0 else 3 if count <= 3 else 4 if count <= 6 else 5
    fast_floor = 1 if quick == 0 else 4 if quick <= 3 else 5
    return found, [
        _criterion("game_changers", "Game Changers",
                   "Aucun en Exhibition et Battlecruiser, trois au plus en Clash, six au plus "
                   "en High-Power.",
                   {1: "0", 2: "0", 3: "≤ 3", 4: "≤ 6", 5: "libre"}, floor,
                   _plural(count, "carte", "cartes"), [g["name"] for g in found]),
        _criterion("fast_mana", "dont mana rapide permanent",
                   "Interdit jusqu'en Clash, trois au plus en High-Power. Sol Ring n'en fait "
                   "pas partie.",
                   {1: "0", 2: "0", 3: "0", 4: "≤ 3", 5: "libre"}, fast_floor,
                   _plural(quick, "carte", "cartes"), [g["name"] for g in fast]),
    ]


def _is_planeswalker(card: dict) -> bool:
    return "planeswalker" in (card.get("type_line") or "").lower()


def _extra_turns(names, cards, flags, combos) -> dict:
    rule = ("La question officielle : as-tu l'intention de prendre plus d'un tour "
            "supplémentaire ? Repère : pas plus d'une carte de ce type par deck.")
    limits = {1: "≤ 1", 2: "≤ 1", 3: "≤ 1", 4: "libre", 5: "libre"}
    counted, unlikely = [], []
    for name in names:
        card = cards[scryfall.norm_name(name)]
        text = scryfall.oracle_text(card)
        flag = flags.get(scryfall.norm_name(name), {}).get("extra_turn")
        if not (flag or _EXTRA_TURN_RE.search(text)):
            continue
        # The article's own example: Ral Zarek alone is fine, his ultimate is
        # too unlikely to count as an intention.
        (unlikely if _is_planeswalker(card) else counted).append(name)
    looping = [c for c in combos if c["extra_turn"] and not c["templates"]]
    recursion = [n for n in names if n not in counted
                 and _RECURSION_RE.search(scryfall.oracle_text(cards[scryfall.norm_name(n)]))]
    note, status, floor = "", None, 1
    shown = counted + unlikely
    if looping:
        floor = 4
        note = "Le deck contient une combo de tours supplémentaires : " + \
            " + ".join(looping[0]["cards"]) + "."
        shown = shown + [n for n in looping[0]["cards"] if n not in shown]
    elif len(counted) >= 2:
        floor = 4
    elif counted:
        card = cards[scryfall.norm_name(counted[0])]
        spell = re.search(r"instant|sorcery", (card.get("type_line") or "").lower())
        if spell and len(recursion) >= _RECURSION_MANY:
            floor = 4
            note = ("Une seule carte, mais " + str(len(recursion)) + " façons de la rejouer ("
                    + ", ".join(recursion[:5]) + ") : c'est le cas que l'article exclut.")
        elif not spell:
            status = "check"
            note = f"{counted[0]} reste en jeu et peut donner plusieurs tours : à toi de juger."
        elif recursion:
            status = "check"
            note = "Une façon de la rejouer existe (" + ", ".join(recursion) + ")."
    if unlikely and not note:
        status = status or "check"
        note = ("Planeswalkers non comptés, leur ultime étant improbable : "
                + ", ".join(unlikely) + ".")
    return _criterion("extra_turns", "Tours supplémentaires", rule, limits, floor,
                      _plural(len(counted), "carte", "cartes"), shown, status, note)


def _is_pair(combo: dict) -> bool:
    return len(combo["cards"]) == 2 and (combo["relevant"] or combo["lock"])


def _two_card(combo: dict) -> bool:
    """A two-card combo in the article's sense: these two cards alone "create a
    loop, lock, or win". One that also needs ten lands, or an unnamed third
    piece, is a different deckbuilding choice and is left to the player."""
    return (_is_pair(combo) and combo["decisive"] and not combo["templates"]
            and not combo["demanding"])


def _combos_criterion(combos: list[dict], checked: bool) -> dict:
    rule = ("Pas de combo à deux cartes qui crée une boucle, un verrou ou une victoire "
            "avant High-Power, quel que soit le tour.")
    limits = {1: "0", 2: "0", 3: "0", 4: "libre", 5: "libre"}
    if not checked:
        return _criterion("combos", "Combos à deux cartes", rule, limits, None, "non vérifié",
                          note="Commander Spellbook ne répond pas : relance l'analyse plus tard.")
    pairs = [c for c in combos if _two_card(c)]
    maybe = [c for c in combos if _is_pair(c) and not _two_card(c)]
    cards = list(dict.fromkeys(n for c in pairs for n in c["cards"]))
    note, status = "", None
    if maybe and not pairs:
        status = "check"
        c = maybe[0]
        note = ("À surveiller : " + " + ".join(c["cards"] + c["templates"])
                + (f" (et {len(maybe) - 1} autres)" if len(maybe) > 1 else "")
                + ". Il faut une pièce ou un board en plus, donc non compté.")
    return _criterion("combos", "Combos à deux cartes", rule, limits, 4 if pairs else 1,
                      _plural(len(pairs), "combo", "combos"), cards, status, note)


def _land_denial(names, cards, flags, combos, checked: bool) -> dict:
    rule = "Pas de destruction ni de blocage massif des terrains avant Unlimited."
    limits = {1: "0", 2: "0", 3: "0", 4: "0", 5: "libre"}
    found, unlikely = [], []
    for name in names:
        key = scryfall.norm_name(name)
        if flags.get(key, {}).get("land_denial") or (not checked and key in _LAND_DENIAL):
            # Same reading as for extra turns: an ultimate is not a plan.
            (unlikely if _is_planeswalker(cards[key]) else found).append(name)
    note, status = "", None
    if unlikely:
        note = "Planeswalkers non comptés, leur ultime étant improbable : " + ", ".join(unlikely) + "."
        status = None if found else "check"
    wiping = next((c for c in combos if c["land_denial"] and not found), None)
    if wiping:
        note = "Combinaison qui peut détruire les terrains : " + " + ".join(wiping["cards"]) + "."
        status = "check"
    if not checked:
        note = "Vérifié sur une liste locale réduite, Commander Spellbook ne répondant pas."
        status = None if found else "check"
    return _criterion("land_denial", "Déni de terrains de masse", rule, limits,
                      5 if found else 1, _plural(len(found), "carte", "cartes"),
                      found + unlikely, status, note)


def _pace_floor(median: int) -> int:
    """Lowest bracket whose expected setup the median game respects. "Around N
    turns" gets one turn of slack: a loss on turn N is still within it."""
    for bracket, info in BRACKETS.items():
        if info["setup_turns"] is None or median >= info["setup_turns"]:
            return bracket
    return 5


def _pace(deck_main, commanders, cards, combos) -> tuple[dict | None, dict]:
    rule = ("Attente officielle : environ N tours de mise en place avant qu'un joueur perde. "
            "Ce critère relève le bracket seulement si la partie médiane élimine quelqu'un "
            "avant le tour N.")
    limits = {b: (f"≈ {i['setup_turns']} tours" if i["setup_turns"] else "libre")
              for b, i in BRACKETS.items()}
    library = []
    for name, qty in deck_main:
        library += [goldfish.model_card(cards[scryfall.norm_name(name)])] * min(qty, 99)
    lands = sum(1 for c in library if c.land)
    if len(library) < MIN_CARDS_FOR_PACE or lands < MIN_LANDS_FOR_PACE:
        return None, _criterion(
            "pace", "Première élimination", rule, limits, None, "non simulé",
            note=f"Liste incomplète ({len(library)} cartes, {lands} terrains) : "
                 "le rythme n'aurait pas de sens.")
    leaders = [goldfish.model_card(cards[scryfall.norm_name(n)]) for n in commanders]
    lines = [goldfish.Line(frozenset(scryfall.norm_name(n) for n in c["cards"]), c["mana"], c["id"],
                           c["single"])
             for c in combos if not c["templates"] and not c["demanding"]
             and (c["wins"] or c["relevant"])]
    res = goldfish.simulate(library, leaders, lines)
    never = goldfish.MAX_TURN + 1

    def turn(value):
        return None if value >= never else value

    first, table = res.first, res.table
    median = res.quantile(first, .5)
    pace = {
        "games": res.games, "max_turn": goldfish.MAX_TURN,
        "first_early": turn(res.quantile(first, .05)), "first_median": turn(median),
        "table_early": turn(res.quantile(table, .05)),
        "table_median": turn(res.quantile(table, .5)),
        "causes": [{"label": k, "share": round(100 * v / res.games)}
                   for k, v in sorted(res.causes.items(), key=lambda kv: -kv[1])],
        "by_turn": [{"turn": t, "first": round(100 * res.share_by(first, t)),
                     "table": round(100 * res.share_by(table, t))}
                    for t in range(3, 13)],
        "before_setup": [
            {"bracket": b, "name": i["name"], "turns": i["setup_turns"],
             "share": round(100 * res.share_by(first, i["setup_turns"]))}
            for b, i in BRACKETS.items() if i["setup_turns"]],
        "lines": {k: {"share": round(100 * len(v) / res.games), "early": min(v)}
                  for k, v in res.line_turns.items()},
    }
    floor = _pace_floor(median)
    found = (f"tour {median} en médiane" if median < never
             else f"après le tour {goldfish.MAX_TURN}")
    if pace["first_early"]:
        found += f", tour {pace['first_early']} au plus tôt"
    return pace, _criterion("pace", "Première élimination", rule, limits, floor, found)


# --- Verdict -------------------------------------------------------------

def _verdict(criteria: list[dict]) -> dict:
    known = [c for c in criteria if c["floor"] is not None]
    floor = max(c["floor"] for c in known)
    # Brackets 1 and 2 have identical card restrictions: what separates them is
    # the commitment to a theme, which a decklist cannot show.
    bracket = max(2, floor)
    reasons = [c for c in known if c["floor"] == bracket and floor >= 2]
    return {
        "bracket": bracket, "floor": floor, "name": BRACKETS[bracket]["name"],
        "expect": BRACKETS[bracket]["expect"],
        "reasons": reasons, "maybe_exhibition": floor == 1,
        "at_least": any(c["status"] == "unknown" for c in criteria),
        "to_check": [c for c in criteria if c["status"] == "check"],
        "raised_by_pace": bracket > 2 and all(c["key"] == "pace" for c in reasons),
    }


def analyze(text: str, chosen: list[str] | None = None, ask: bool = False,
            size: int = DECK_SIZE) -> dict:
    """Full analysis of a pasted decklist.

    Returns ``{"error": …}``, ``{"candidates": [...]}`` when the commander has to
    be picked by the user, or the result rendered by ``bracket.html``.
    ``size`` is the number of cards the list should hold: basic lands are added
    up to it when they are visibly under-counted, and the result says so.
    """
    deck = parse(text)
    chosen = [c.strip() for c in chosen or [] if c and c.strip()]
    if not deck["main"] and not deck["commanders"]:
        return {"error": "Aucune carte reconnue dans cette liste."}
    all_names = list(dict.fromkeys(
        chosen + deck["commanders"] + [n for n, _q in deck["main"]]))
    cards, not_found = _resolve(all_names)
    if not cards:
        return {"error": "Aucune de ces cartes n'existe sur Scryfall."}
    # From here on, names are Scryfall's: the official lists are matched by name,
    # and an export may spell them otherwise or use a printed alias.
    not_found_qty = sum(q for n, q in deck["main"] if scryfall.norm_name(n) not in cards)
    chosen = [_canonical(n, cards) for n in chosen]
    deck = {**deck, "commanders": [_canonical(n, cards) for n in deck["commanders"]],
            "main": [(_canonical(n, cards), q) for n, q in deck["main"]],
            "isolated": [[_canonical(n, cards) for n in b] for b in deck["isolated"]]}
    commanders, candidates = _find_commanders(deck, cards, chosen, ask)
    if candidates:
        return {"candidates": candidates}
    commanders = [c for c in commanders if scryfall.norm_name(c) in cards]
    leader_keys = {scryfall.norm_name(c) for c in commanders}
    main = [(n, q) for n, q in deck["main"]
            if scryfall.norm_name(n) in cards and scryfall.norm_name(n) not in leader_keys]
    counted = sum(q for _n, q in main) + len(commanders)
    added = _missing_basics(main, commanders, cards, size - counted - not_found_qty)
    main = _add_basics(main, added, cards)
    names = commanders + [n for n, _q in main]

    book = spellbook.analyze(main, commanders)
    checked = not book.get("_error")
    combos = book.get("combos", [])
    flags = {scryfall.norm_name(n): f for n, f in (book.get("flags") or {}).items()}

    found, criteria = _game_changers(names)
    criteria.append(_combos_criterion(combos, checked))
    criteria.append(_extra_turns(names, cards, flags, combos))
    criteria.append(_land_denial(names, cards, flags, combos, checked))
    pace, pace_row = _pace(main, commanders, cards, combos)
    criteria.append(pace_row)

    shown = []
    for c in combos:
        if not (c["relevant"] or c["wins"] or c["lock"]):
            continue
        line = (pace or {}).get("lines", {}).get(c["id"])
        shown.append({**c, "two_card": _two_card(c), "share": line and line["share"],
                      "early": line and line["early"]})
    shown.sort(key=lambda c: (not c["two_card"], len(c["cards"]) + len(c["templates"]),
                              c["early"] or 99))

    total = sum(q for _n, q in main) + len(commanders)
    return {
        "verdict": _verdict(criteria), "criteria": criteria, "pace": pace,
        "commanders": commanders,
        "image": scryfall.image(cards[scryfall.norm_name(commanders[0])]) if commanders else None,
        "game_changers": found, "combos": shown, "total": total,
        "lands_added": added,
        "warnings": _land_note(added, counted + not_found_qty)
        + _warnings(names, cards, flags, total, commanders, not_found),
        "unrecognized": deck["unrecognized"],
    }


def _land_note(added: dict[str, int], counted: int) -> list[str]:
    if not added:
        return []
    count = sum(added.values())
    detail = ", ".join(f"{q} {n}" for n, q in added.items())
    return [f"La liste ne compte que {counted} cartes : {count} terrain{'s' if count > 1 else ''} "
            f"de base ajouté{'s' if count > 1 else ''} pour l'analyse ({detail}). Pour le compte "
            "exact, corrige les quantités dans ManaBox ou colle l'export texte du deck."]


def _warnings(names, cards, flags, total, commanders, not_found) -> list[str]:
    out = []
    if not commanders:
        out.append("Aucun commandant identifié : le rythme est simulé sans lui.")
    if total != 100:
        out.append(f"La liste compte {total} cartes au lieu de 100.")
    if not_found:
        out.append("Cartes introuvables sur Scryfall, ignorées : " + ", ".join(not_found[:10]) + ".")
    # Live flags know about bans and list changes before this file does; the
    # local card cache may on the contrary predate the last announcement.
    banned = [n for n in names if (
        flags[scryfall.norm_name(n)].get("banned") if scryfall.norm_name(n) in flags
        else (cards[scryfall.norm_name(n)].get("legalities") or {}).get("commander") == "banned")]
    if banned:
        out.append("Cartes bannies en Commander : " + ", ".join(banned) + ".")
    changed = [n for n in names if scryfall.norm_name(n) in flags
               and flags[scryfall.norm_name(n)].get("game_changer")
               != (scryfall.norm_name(n) in _GC_CATEGORY)]
    if changed:
        out.append("Commander Spellbook n'a pas la même liste de Game Changers pour : "
                   + ", ".join(changed) + ". La liste officielle a peut-être changé.")
    if datetime.date.today() >= NEXT_REVIEW:
        out.append(f"Les règles utilisées datent du {RULES_DATE} et un point officiel était prévu "
                   f"le {NEXT_REVIEW.strftime('%d/%m/%Y')} : vérifie qu'elles sont à jour.")
    return out


# --- Second opinion (LLM) ------------------------------------------------

def opinion(text: str, chosen: list[str] | None = None) -> dict | None:
    """Claude's reading of the deck's game plan and fastest lines.

    Covers what the simulator cannot see (synergies, activated abilities). Every
    line must be made only of cards from the deck, otherwise it is dropped. The
    result is advisory: None when the LLM is unavailable or unusable.
    """
    if not llm.is_available():
        return None
    result = analyze(text, chosen)
    if "verdict" not in result:
        return None
    deck = parse(text)
    names = list(dict.fromkeys(result["commanders"] + [n for n, _q in deck["main"]]))
    allowed = {scryfall.norm_name(n): n for n in names}
    data = llm.bracket_opinion(names, result, BRACKETS)
    if not isinstance(data, dict):
        return None
    lines = []
    for line in data.get("lines") or []:
        if not isinstance(line, dict) or not isinstance(line.get("cards"), list):
            continue
        used = [allowed.get(scryfall.norm_name(str(c))) for c in line["cards"]]
        turn = line.get("turn")
        if not used or None in used or not isinstance(turn, int) or not 1 <= turn <= 20:
            continue
        lines.append({"cards": used, "turn": turn, "kills_table": bool(line.get("kills_table")),
                      "how": str(line.get("how") or "")})
    bracket = data.get("bracket")
    summary = str(data.get("summary") or "").strip()
    if bracket not in BRACKETS or not summary:
        return None
    # The card restrictions are not a matter of opinion.
    hard = max([c["floor"] for c in result["criteria"]
                if c["floor"] is not None and c["key"] != "pace"])
    bracket = max(bracket, hard)
    return {"bracket": bracket, "name": BRACKETS[bracket]["name"], "summary": summary,
            "lines": sorted(lines, key=lambda x: x["turn"])[:5],
            "agrees": bracket == result["verdict"]["bracket"]
            or (bracket == 1 and result["verdict"]["maybe_exhibition"])}


def deck_text(profile_deck: list[dict]) -> str:
    """Decklist text of a ManaBox deck (``db.deck_memberships`` entry)."""
    return "\n".join(f"{c['qty']} {c['raw_name']}" for c in profile_deck)


# --- The player's own ManaBox decks ---------------------------------------

_LEADERS_META_PREFIX = "bracket_commanders:"


def own_decks(profile_id: int) -> list[dict]:
    """``[{"name", "count"}]`` for the named decks of the last ManaBox import."""
    decks = db.deck_memberships(profile_id)
    return [{"name": name, "count": sum(c["qty"] for c in cards)}
            for name, cards in sorted(decks.items(), key=lambda kv: kv[0].casefold()) if name]


def _saved_leaders(profile_id: int) -> dict:
    try:
        return json.loads(db.get_meta(f"{_LEADERS_META_PREFIX}{profile_id}") or "{}")
    except ValueError:
        return {}


def edit_text(text: str, remove: list[str], add: list[str]) -> tuple[str, list[str]]:
    """Decklist ``text`` without/with some cards, for "what if I cut X?".

    Returns the new text and the names of ``remove`` that were not in it.
    Additions go first: the end of a list may be its sideboard section.
    """
    pending = {scryfall.norm_name(n): n for n in remove}
    hit, lines = set(), []
    for line in text.splitlines():
        items = parsing.parse_decklist(line)[0]
        key = scryfall.norm_name(items[0][0]) if items else None
        if key in pending:
            hit.add(key)
        else:
            lines.append(line)
    return ("\n".join([f"1 {n}" for n in add] + lines),
            [n for key, n in pending.items() if key not in hit])


def describe(title: str, result: dict) -> str:
    """The analysis as compact French text, for the chat model."""
    v = result["verdict"]
    lines = [f"BRACKET de « {title} » : {'au moins ' if v['at_least'] else ''}{v['name']} "
             f"(bracket {v['bracket']}), règles du {RULES_DATE}. "
             f"Commandant : {', '.join(result['commanders']) or 'inconnu'}."]
    if v["maybe_exhibition"]:
        lines.append("Exhibition est possible si le deck sacrifie de la puissance pour un thème.")
    if v["raised_by_pace"]:
        lines.append("Seule la vitesse simulée relève le bracket, pas les cartes.")
    for c in result["criteria"]:
        floor = f"minimum {BRACKETS[c['floor']]['name']}" if c["floor"] else "non évalué"
        lines.append(f"- {c['label']} : {c['found']} → {floor}"
                     + (f" [{', '.join(c['cards'])}]" if c["cards"] else "")
                     + (f" À VÉRIFIER : {c['note']}" if c["status"] == "check"
                        else f" {c['note']}" if c["note"] else ""))
    pace = result["pace"]
    if pace:
        def turn(value):
            return f"tour {value}" if value else f"après le tour {pace['max_turn']}"
        lines.append(
            f"- Simulation sans riposte : premier joueur éliminé {turn(pace['first_early'])} au "
            f"plus tôt, {turn(pace['first_median'])} en médiane ; table éliminée "
            f"{turn(pace['table_early'])} au plus tôt, {turn(pace['table_median'])} en médiane.")
    for combo in result["combos"][:8]:
        lines.append(f"- Combo{' à deux cartes' if combo['two_card'] else ''} : "
                     + " + ".join(combo["cards"] + combo["templates"])
                     + f" ({', '.join(combo['produces'][:2])})")
    return "\n".join(lines + [f"Attention : {w}" for w in result["warnings"]])


def analyze_own(profile_id: int, name: str, chosen: list[str] | None = None,
                forget: bool = False) -> tuple[str, list[str], dict]:
    """``(decklist text, commanders used, result)`` for one ManaBox deck.

    The CSV export does not say which card is the commander, so the player's
    pick is remembered per deck: they are asked once, not at every analysis. A
    pick no longer in the deck (edited since) is ignored; ``forget`` asks again.
    """
    cards = db.deck_memberships(profile_id).get(name) or []
    if not cards:
        return "", [], {"error": f"Le deck « {name} » n'est plus dans ta collection importée."}
    present = {c["name_key"] for c in cards}
    saved = _saved_leaders(profile_id)
    leaders = [c for c in chosen or [] if scryfall.norm_name(c) in present]
    if not leaders and not forget:
        leaders = [c for c in saved.get(name, []) if scryfall.norm_name(c) in present]
    text = deck_text(cards)
    result = analyze(text, leaders, ask=forget)
    if leaders and "verdict" in result and saved.get(name) != leaders:
        db.set_meta(f"{_LEADERS_META_PREFIX}{profile_id}", json.dumps({**saved, name: leaders}))
    return text, leaders, result
