"""Goldfish simulator: how early can this Commander deck eliminate a player?

The December 2026 bracket update describes each bracket by a pace ("around
seven turns of setup before losing"). A card list says nothing about pace, so
this module plays the deck a few hundred times against passive opponents and
records the turn the FIRST player is eliminated and the turn the whole table is.

It is a deliberately coarse model, and the UI says so. Each card is reduced to
what its Oracle text states plainly (mana, power, tokens, draw, tutor, drain,
pump). Colours, activated abilities, triggers and opposing interaction are
ignored. ``GROUND_DAMAGE`` stands in for opposing blockers.

How far to trust it (EDHREC average decks, 12 commanders x 5 brackets, December
2026): the fast draws order the brackets correctly (5th percentile of the first
elimination: turn 7.1, 6.9, 6.6, 6.2, 5.2 from Exhibition to cEDH), the median
barely moves (9.2 to 8.7). Hence the asymmetric use made of it in
app/brackets.py.

Runs are seeded from the decklist, so the same list always gets the same answer.
"""
import hashlib
import random
import re
from dataclasses import dataclass, field

from . import scryfall
from .config import settings

LIFE = 40
COMMANDER_DAMAGE = 21
OPPONENTS = 3
MAX_TURN = 15
# Share of a non-evasive creature's power that reaches the defending player.
GROUND_DAMAGE = 0.5

_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
            "six": 6, "seven": 7, "eight": 8, "ten": 10}
_NUM = r"(\d+|an?|one|two|three|four|five|six|seven|eight|ten)"
_ADD_RE = re.compile(r"\badd ((?:\{[^}]+\})+|one mana|two mana|three mana|x mana|an amount)", re.I)
_LAND_RAMP_RE = re.compile(
    r"search your library for ([^.]*?)\b(?:lands?|forest|plains|island|swamp|mountain)\b"
    r"[^.]*\.?[^.]*onto the battlefield", re.I)
_TUTOR_RE = re.compile(r"search your library for (?:up to )?" + _NUM + r" ([^.]*?)cards?\b", re.I)
_DRAW_RE = re.compile(r"\bdraws? " + _NUM + r" (?:additional )?cards?", re.I)
_TOKEN_RE = re.compile(r"creates? " + _NUM + r" (?:tapped )?(\d+)/\d+[^.]*?creature tokens?", re.I)
_DRAIN_RE = re.compile(
    r"(?:each opponent loses (\d+) life|deals? (\d+) damage to each (?:opponent|player))", re.I)
_ANTHEM_RE = re.compile(r"creatures you control (?:get|have)[^.]*?\+(\d+)/\+\d+", re.I)
_EQUIP_RE = re.compile(r"(?:equipped|enchanted) creature gets \+(\d+)/", re.I)
_EVASION_RE = re.compile(r"\b(?:can't be blocked|shadow|horsemanship)\b", re.I)
_REPEAT_RE = re.compile(r"\b(?:whenever|at the beginning of|\{t\}[^.:]*:)", re.I)
_EVASIVE_KEYWORDS = {"flying", "menace", "trample", "fear", "intimidate", "shadow",
                     "horsemanship", "skulk"}


def _number(word: str) -> int:
    word = word.lower()
    return int(word) if word.isdigit() else _NUMBERS.get(word, 1)


@dataclass(slots=True, eq=False)
class Sim:
    """What the simulator knows about one card."""
    name: str
    key: str
    cost: int = 0
    land: bool = False
    tapped: bool = False
    creature: bool = False
    permanent: bool = False
    mana: int = 0            # mana per turn once on the battlefield
    ritual: int = 0          # one-shot mana
    land_ramp: int = 0
    tutor: str = ""          # "", "any", or the card type it is limited to
    tutor_top: bool = False  # puts the card on top: usable next turn
    draw: int = 0
    engine: bool = False     # draws about one extra card a turn
    power: int = 0
    haste: bool = False
    evasive: bool = False
    double: bool = False
    infect: bool = False
    tokens: int = 0          # total power of the tokens made on resolution
    token_bodies: int = 0
    drain: int = 0
    anthem: int = 0
    pump: int = 0
    types: str = ""


def model_card(card: dict) -> Sim:
    """Reduce a Scryfall card to its :class:`Sim` profile."""
    faces = card.get("card_faces") or []
    front = faces[0] if faces and faces[0].get("oracle_text") is not None else card
    types = (front.get("type_line") or card.get("type_line") or "").split("//")[0].lower()
    text = front.get("oracle_text") or card.get("oracle_text") or ""
    # Reminder text describes rules, not this card's own effect.
    text = re.sub(r"\([^)]*\)", "", text)
    low = text.lower()
    keywords = {k.lower() for k in card.get("keywords") or []}
    sim = Sim(name=card.get("name", ""), key=scryfall.norm_name(card.get("name", "")),
              cost=int(card.get("cmc") or 0), types=types)
    sim.land = "land" in types
    sim.creature = "creature" in types
    sim.permanent = not ("instant" in types or "sorcery" in types)

    add = _ADD_RE.search(text)
    amount = 0
    if add:
        clause = add.group(1).lower()
        amount = clause.count("{") or {"two mana": 2, "three mana": 3}.get(clause, 1)
        if "for each" in low[add.start():add.start() + 60] or clause in ("x mana", "an amount"):
            amount = 2
    if sim.land:
        sim.cost = 0
        sim.mana = max(1, amount)
        sim.tapped = "enters tapped" in low and "unless" not in low and "you may pay" not in low
        return sim
    if add:
        before = low[low.rfind("\n", 0, add.start()) + 1:add.start()]
        one_shot = not sim.permanent or "sacrifice" in before or "doesn't untap" in low \
            or "exile" in before
        if one_shot:
            sim.ritual = amount
        elif "{t}" in before or sim.creature or "artifact" in types:
            sim.mana = amount
        if "basalt monolith" == sim.key:  # untaps itself for exactly what it makes
            sim.mana, sim.ritual = 0, 3

    ramp = _LAND_RAMP_RE.search(text)
    if ramp:
        # Cultivate finds two lands but only one hits the battlefield.
        two = "two" in ramp.group(1).lower() and "and the other" not in low
        sim.land_ramp = 2 if two else 1
    else:
        tutor = _TUTOR_RE.search(text)
        if tutor and "land" not in tutor.group(2).lower():
            wanted = tutor.group(2).lower()
            kinds = [t for t in ("instant", "sorcery", "artifact", "enchantment", "creature")
                     if t in wanted]
            sim.tutor = "|".join(kinds) or ("any" if not wanted.strip() else "")
            sim.tutor_top = "on top" in low and "into your hand" not in low
            if "graveyard" in low[tutor.start():tutor.start() + 120]:
                sim.tutor = ""

    draw = _DRAW_RE.search(text)
    if draw:
        if sim.permanent and _REPEAT_RE.search(low[max(0, low.rfind("\n", 0, draw.start())):draw.start()]) \
                and not re.search(r"when \S.* enters", low[:draw.start()]):
            sim.engine = True
        else:
            sim.draw = min(7, _number(draw.group(1)))
    if sim.creature:
        try:
            sim.power = max(0, int(front.get("power") or card.get("power") or 0))
        except ValueError:
            sim.power = 2  # "*": scales with something we do not track
        sim.haste = "haste" in keywords
        sim.evasive = bool(keywords & _EVASIVE_KEYWORDS) or bool(_EVASION_RE.search(text))
        sim.double = "double strike" in keywords
        sim.infect = "infect" in keywords or "toxic" in keywords
    for tok in _TOKEN_RE.finditer(text):
        n = _number(tok.group(1))
        sim.token_bodies += n
        sim.tokens += n * int(tok.group(2))
    drain = _DRAIN_RE.search(text)
    if drain:
        sim.drain = int(drain.group(1) or drain.group(2))
    anthem = _ANTHEM_RE.search(text)
    if anthem:
        sim.anthem = int(anthem.group(1))
    equip = _EQUIP_RE.search(text)
    if equip:
        sim.pump = int(equip.group(1))
    return sim


@dataclass(slots=True)
class Line:
    """A combo that ends the game on assembly."""
    keys: frozenset
    extra_mana: int = 0
    label: str = ""
    single: bool = False     # eliminates one player, not the table


@dataclass
class Result:
    games: int
    first: list = field(default_factory=list)    # turn of the first elimination, per game
    table: list = field(default_factory=list)    # turn the last opponent falls
    causes: dict = field(default_factory=dict)   # cause -> number of first eliminations
    line_turns: dict = field(default_factory=dict)  # combo label -> [turns]

    @staticmethod
    def quantile(turns: list, q: float) -> int:
        ordered = sorted(turns)
        return ordered[min(len(ordered) - 1, int(q * len(ordered)))]

    @staticmethod
    def share_by(turns: list, turn: int) -> float:
        """Share of games where the event happened on ``turn`` or before."""
        return sum(1 for t in turns if t <= turn) / len(turns)


def seed_for(names) -> int:
    blob = "\n".join(sorted(names)).encode()
    return int.from_bytes(hashlib.sha256(blob).digest()[:8], "big")


def simulate(library: list[Sim], commanders: list[Sim], lines: list[Line],
             games: int | None = None) -> Result:
    """Play ``games`` goldfish games. An event that never happens within
    ``MAX_TURN`` is recorded as ``MAX_TURN + 1``."""
    games = games or settings.bracket_games
    rng = random.Random(seed_for([c.name for c in library + commanders]))
    out = Result(games=games)
    for _ in range(games):
        first, cause, table, line = _play(library, commanders, lines, rng)
        out.first.append(first)
        out.table.append(table)
        if first <= MAX_TURN:
            out.causes[cause] = out.causes.get(cause, 0) + 1
        if line:
            out.line_turns.setdefault(line, []).append(table)
    return out


def _opening_hand(library: list[Sim], rng: random.Random) -> list[Sim]:
    """Shuffled deck, top card last. Up to two free-ish mulligans to a hand with
    2-5 mana-producing cards, which is roughly how people keep at a table."""
    deck = list(library)
    for _ in range(3):
        rng.shuffle(deck)
        if 2 <= sum(1 for c in deck[-7:] if c.land) <= 5:
            break
    return deck


def _can_fetch(tutor: Sim, target: Sim) -> bool:
    return tutor.tutor == "any" or any(t in target.types for t in tutor.tutor.split("|"))


def _play(library, commanders, lines, rng):
    deck = _opening_hand(library, rng)
    hand = [deck.pop() for _ in range(min(7, len(deck)))]
    in_zone = list(commanders)
    board_keys: set = set()
    sources = 0            # mana available each turn
    pending = 0            # mana sources that start working next turn
    engines = anthem = pump = 0
    attackers: list = []   # (power, evasive, double, infect, is commander)
    fresh: list = []       # same, summoning sick
    life = [float(LIFE)] * OPPONENTS
    cmd_damage = [0.0] * OPPONENTS
    poison = [0.0] * OPPONENTS
    first, cause = MAX_TURN + 1, ""

    def dead(i):
        return life[i] <= 0 or cmd_damage[i] >= COMMANDER_DAMAGE or poison[i] >= 10

    for turn in range(1, MAX_TURN + 1):
        sources += pending
        pending = 0
        attackers += fresh
        fresh = []
        for _ in range(1 + engines):   # multiplayer: the first player draws too
            if deck:
                hand.append(deck.pop())

        lands = [c for c in hand if c.land]
        mana = sources
        if lands:
            land = max(lands, key=lambda c: (c.mana, not c.tapped))
            hand.remove(land)
            board_keys.add(land.key)
            sources += land.mana
            if not land.tapped:
                mana += land.mana

        while True:
            # 1. Win on the spot if a combo is assembled.
            if lines:
                won, mana = _try_combo(lines, hand, board_keys, in_zone, deck, mana)
                if won:
                    if first > MAX_TURN:
                        first, cause = turn, "combo"
                    if not won.single:
                        return first, cause, turn, won.label
                    victim = next(i for i in range(OPPONENTS) if not dead(i))
                    life[victim] = 0
                    if all(dead(i) for i in range(OPPONENTS)):
                        return first, cause, turn, won.label
                    lines = [ln for ln in lines if not ln.single]
                    mana = 0
            # 2. Otherwise spend mana: ramp early, then the biggest threat.
            options = [c for c in hand if not c.land and c.cost <= mana and _useful(c)]
            options += [c for c in in_zone if c.cost <= mana]
            if not options:
                break
            card = max(options, key=lambda c: _priority(c, turn, in_zone))
            mana -= card.cost
            if card in in_zone:
                in_zone.remove(card)
            else:
                hand.remove(card)
            if card.permanent:
                board_keys.add(card.key)
            if card.mana:
                if card.creature and not card.haste:
                    pending += card.mana
                else:
                    sources += card.mana
                    mana += card.mana
            mana += card.ritual if card.ritual > card.cost else 0
            pending += card.land_ramp
            engines = min(3, engines + card.engine)
            for _ in range(card.draw):
                if deck:
                    hand.append(deck.pop())
            anthem += card.anthem if card.permanent else 0
            pump += card.pump
            if card.creature and (card.power or card.pump):
                body = (card.power, card.evasive, card.double, card.infect, card in commanders)
                (attackers if card.haste else fresh).append(body)
            if card.token_bodies:
                each = card.tokens / card.token_bodies
                fresh += [(each, False, False, False, False)] * min(card.token_bodies, 20)
            if card.drain:
                for i in range(OPPONENTS):
                    life[i] -= card.drain

        # 3. Combat: everything goes at one player until they are out.
        target = next((i for i in range(OPPONENTS) if not dead(i)), None)
        if target is not None and attackers:
            best = max(range(len(attackers)), key=lambda i: (attackers[i][4], attackers[i][1],
                                                             attackers[i][0]))
            for i, (power, evasive, double, infect, is_cmd) in enumerate(attackers):
                hit = (power + anthem + (pump if i == best else 0)) * (2 if double else 1)
                hit *= 1 if evasive else GROUND_DAMAGE
                if infect:
                    poison[target] += hit
                else:
                    life[target] -= hit
                    if is_cmd:
                        cmd_damage[target] += hit
        out = [i for i in range(OPPONENTS) if dead(i)]
        if out and first > MAX_TURN:
            first = turn
            hit = out[0]
            cause = ("commandant" if cmd_damage[hit] >= COMMANDER_DAMAGE and life[hit] > 0
                     else "poison" if poison[hit] >= 10 and life[hit] > 0 else "dégâts")
        if len(out) == OPPONENTS:
            return first, cause, turn, None
        hand.sort(key=lambda c: c.cost)
        del hand[10:]
    return first, cause, MAX_TURN + 1, None


def _useful(card: Sim) -> bool:
    """Reactive spells stay in hand: goldfishing gives them nothing to answer."""
    return bool(card.permanent or card.land_ramp or card.draw or card.tokens or card.drain) \
        or bool(card.ritual > card.cost)


def _priority(card: Sim, turn: int, in_zone: list) -> tuple:
    ramp = bool(card.mana or card.land_ramp or card.ritual > card.cost)
    if ramp and turn <= 5:
        return (3, -card.cost)
    if card in in_zone:
        return (2, card.cost)
    return (1 if card.power or card.tokens or card.engine or card.anthem or card.pump else 0,
            card.cost)


def _try_combo(lines, hand, board_keys, in_zone, deck, mana):
    """(line, mana left) when a combo is completed this turn, else (None, mana).

    A piece in play is free and a commander is always reachable. Up to two
    missing pieces are tutored for, one tutor at a time: straight to hand if the mana covers everything this
    turn, otherwise the tutor is cast and the piece waits in hand (or on top).
    """
    reach = {c.key: c for c in in_zone}
    reach.update((c.key, c) for c in hand)
    burst = mana + sum(c.ritual - c.cost for c in hand if c.ritual > c.cost and c.cost <= mana)
    for line in lines:
        cost, missing = line.extra_mana, []
        for key in line.keys:
            if key in board_keys:
                continue
            card = reach.get(key)
            if card is None:
                missing.append(key)
            else:
                cost += card.cost
        if not missing:
            if cost <= burst:
                return line, mana
            continue
        if len(missing) > 2:
            continue
        found = [(t, c) for c in deck if c.key in missing for t in hand
                 if t.tutor and t.key not in line.keys and t.cost <= mana and _can_fetch(t, c)]
        if not found:
            continue
        tutor, target = min(found, key=lambda f: (f[0].tutor_top, f[0].cost))
        if len(missing) == 1 and not tutor.tutor_top \
                and tutor.cost + cost + target.cost <= burst:
            return line, mana - tutor.cost
        hand.remove(tutor)
        deck.remove(target)
        if tutor.tutor_top:
            deck.append(target)
        else:
            hand.append(target)
        return None, mana - tutor.cost
    return None, mana
