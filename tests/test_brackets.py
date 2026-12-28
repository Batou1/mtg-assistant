"""Bracket verdict: each official restriction, the pace rule, and the page."""
import importlib

import pytest

from app import brackets as B


def _card(name, type_line="Artifact", text="", cmc=3.0, **extra):
    return {"name": name, "type_line": type_line, "oracle_text": text, "cmc": cmc,
            "keywords": [], "color_identity": [], "legalities": {"commander": "legal"},
            "prices": {}, **extra}


SPECIAL = {
    "boss": _card("Boss", "Legendary Creature — Giant", power="3", toughness="3"),
    "other boss": _card("Other Boss", "Legendary Creature — Giant", power="3", toughness="3"),
    "time warp": _card("Time Warp", "Sorcery", "Target player takes an extra turn after this one."),
    "time stretch": _card("Time Stretch", "Sorcery", "Target player takes two extra turns after this one."),
    "ral zarek": _card("Ral Zarek", "Legendary Planeswalker — Ral",
                       "−7: Flip five coins. Take an extra turn after this one for each coin that comes up heads."),
    "chronologist": _card("Chronologist", "Creature — Human",
                          "At the beginning of each end step, take an extra turn after this one.",
                          power="1", toughness="3"),
    "stranglehold": _card("Stranglehold", "Enchantment",
                          "If an opponent would begin an extra turn, that player skips that turn instead."),
    "commit": _card("Commit // Memory", "Instant // Sorcery"),
}
for _i in range(4):
    SPECIAL[f"regrowth {_i}"] = _card(
        f"Regrowth {_i}", "Sorcery", "Return target instant or sorcery card from your graveyard to your hand.")


def _combo(*cards, **over):
    base = {"id": "1-2", "cards": list(cards), "templates": [], "produces": ["Infinite damage"],
            "wins": True, "single": False, "decisive": True, "demanding": False, "mana": 0,
            "prerequisites": "", "relevant": True, "lock": False, "land_denial": False,
            "extra_turn": False}
    return {**base, **over}


@pytest.fixture()
def analyze(monkeypatch):
    """analyze(*cards, combos=…, flags=…, offline=…) without any network."""
    def resolve(names, client=None):
        return {n.lower(): SPECIAL.get(n.lower()) or _card(n) for n in names
                if n != "Nonexistent"}, [n for n in names if n == "Nonexistent"]
    monkeypatch.setattr(B.scryfall, "resolve_cards", resolve)

    def run(*cards, combos=(), flags=None, offline=False, text=None, chosen=None):
        book = {"_error": True} if offline else {"combos": list(combos), "flags": flags or {}}
        monkeypatch.setattr(B.spellbook, "analyze", lambda *a, **k: book)
        if text is None:
            text = "Commander\n1 Boss\n\nDeck\n" + "\n".join(f"1 {c}" for c in cards or ["Filler"])
        return B.analyze(text, chosen)
    return run


def _row(result, key):
    return next(c for c in result["criteria"] if c["key"] == key)


def test_official_list_shape():
    sizes = {k: len(v) for k, v in B.GAME_CHANGERS.items()}
    assert sizes == {"Disruption": 17, "Tutors": 15, "Resource Advantage": 11,
                     "Permanent Fast Mana": 12, "Combo Pieces": 4}
    assert len(B._GC_CATEGORY) == 59
    for removed in ("biorhythm", "coalition victory", "consecrated sphinx", "panoptic mirror", "sol ring"):
        assert removed not in B._GC_CATEGORY


SLOW_GC = B.GAME_CHANGERS["Disruption"]
FAST_GC = B.GAME_CHANGERS["Permanent Fast Mana"]


@pytest.mark.parametrize("cards, bracket", [
    ([], 2), (SLOW_GC[:1], 3), (SLOW_GC[:3], 3), (SLOW_GC[:4], 4), (SLOW_GC[:6], 4),
    (SLOW_GC[:7], 5), (FAST_GC[:1], 4), (FAST_GC[:3], 4), (FAST_GC[:4], 5),
    (FAST_GC[:3] + SLOW_GC[:3], 4), (["Sol Ring"], 2),
])
def test_game_changer_thresholds(analyze, cards, bracket):
    assert analyze(*cards)["verdict"]["bracket"] == bracket


def test_clean_deck_may_be_exhibition(analyze):
    v = analyze()["verdict"]
    assert v["bracket"] == 2 and v["maybe_exhibition"] and not v["reasons"]


def test_sideboard_game_changers_do_not_count(analyze):
    res = analyze(text="Commander\n1 Boss\n\nDeck\n1 Filler\n\nSideboard\n1 Mana Vault")
    assert res["game_changers"] == []


@pytest.mark.parametrize("combo, bracket, status", [
    (_combo("Left", "Right"), 4, "raise"),
    (_combo("Left", "Right", relevant=False, wins=False, lock=True), 4, "raise"),
    (_combo("Left", "Right", demanding=True), 2, "check"),
    (_combo("Left", "Right", templates=["Sacrifice outlet"]), 2, "check"),
    (_combo("Left", "Right", decisive=False, wins=False), 2, "check"),
    (_combo("Left", "Right", "Third"), 2, "ok"),
])
def test_two_card_combo_rule(analyze, combo, bracket, status):
    res = analyze("Left", "Right", "Third", combos=[combo])
    assert res["verdict"]["bracket"] == bracket
    assert _row(res, "combos")["status"] == status


def test_unreachable_spellbook_is_not_a_clean_bill(analyze):
    res = analyze("Armageddon", offline=True)
    assert _row(res, "combos")["status"] == "unknown" and res["verdict"]["at_least"]
    assert res["verdict"]["bracket"] == 5            # local land-denial fallback


@pytest.mark.parametrize("cards, bracket, status", [
    (["Time Warp"], 2, "ok"),
    (["Time Warp", "Time Stretch"], 4, "raise"),
    (["Ral Zarek"], 2, "check"),                      # the article's own example
    (["Time Warp", "Ral Zarek"], 2, "check"),
    (["Chronologist"], 2, "check"),
    (["Stranglehold"], 2, "ok"),
    (["Time Warp", "Regrowth 0"], 2, "check"),
    (["Time Warp", "Regrowth 0", "Regrowth 1", "Regrowth 2"], 4, "raise"),
])
def test_extra_turn_intent(analyze, cards, bracket, status):
    res = analyze(*cards)
    assert res["verdict"]["bracket"] == bracket
    assert _row(res, "extra_turns")["status"] == status


def test_land_denial_is_bracket_five_except_ultimates(analyze):
    flag = {"land_denial": True, "game_changer": False}
    assert analyze("Armageddon", flags={"Armageddon": flag})["verdict"]["bracket"] == 5
    res = analyze("Ral Zarek", flags={"Ral Zarek": flag})
    assert res["verdict"]["bracket"] == 2 and _row(res, "land_denial")["status"] == "check"


@pytest.mark.parametrize("median, bracket", [(12, 1), (9, 1), (8, 2), (7, 3), (6, 4), (5, 4), (4, 5)])
def test_pace_floor(median, bracket):
    assert B._pace_floor(median) == bracket


def test_pace_needs_a_full_deck(analyze):
    res = analyze()
    assert res["pace"] is None and _row(res, "pace")["status"] == "unknown"


def test_pace_can_raise_and_says_so(analyze, monkeypatch):
    fake = B.goldfish.Result(games=10, first=[6] * 10, table=[9] * 10, causes={"dégâts": 10})
    monkeypatch.setattr(B.goldfish, "simulate", lambda *a, **k: fake)
    SPECIAL["forest"] = _card("Forest", "Basic Land — Forest")
    res = analyze(text="Commander\n1 Boss\n\n36 Forest\n63 Filler")
    assert res["verdict"]["bracket"] == 4 and res["verdict"]["raised_by_pace"]
    assert res["pace"]["first_early"] == 6 and res["total"] == 100


def test_commander_detection(analyze):
    assert analyze(text="1 Filler\n1 Boss\n1 Thing")["commanders"] == ["Boss"]
    ask = analyze(text="1 Filler\n1 Boss\n1 Other Boss\n1 Thing")
    assert ask == {"candidates": ["Boss", "Other Boss"]}
    assert analyze(text="1 Filler\n1 Boss\n1 Other Boss", chosen=["Other Boss"])["commanders"] == ["Other Boss"]
    assert analyze(text="1 Filler\n1 Other Boss\n1 Thing\n\n1 Boss")["commanders"] == ["Boss"]
    tagged = analyze(text="1x Boss (abc) 12 [Commander{top}]\n1x Other Boss (abc) 1 [Creature]")
    assert tagged["commanders"] == ["Boss"] and tagged["total"] == 2


def test_colour_identity_narrows_the_commander(analyze, monkeypatch):
    for key, colors in {"boss": ["B"], "other boss": ["B", "R"], "red card": ["R"]}.items():
        card = SPECIAL.get(key) or _card("Red Card")
        monkeypatch.setitem(SPECIAL, key, {**card, "color_identity": colors})
    text = "1 Boss\n1 Other Boss\n1 Red Card"
    assert analyze(text=text)["commanders"] == ["Other Boss"]
    assert B.analyze(text, ask=True) == {"candidates": ["Boss", "Other Boss"]}
    # Nobody covers green: partners, so the player picks among everyone.
    monkeypatch.setitem(SPECIAL, "green card", _card("Green Card", color_identity=["G"]))
    assert analyze(text=text + "\n1 Green Card") == {"candidates": ["Boss", "Other Boss"]}


def test_split_cards_and_unknown_names(analyze):
    res = analyze("Commit // Memory", "Nonexistent")
    assert res["total"] == 2
    assert any("Nonexistent" in w for w in res["warnings"])


def test_live_list_mismatch_is_reported(analyze):
    res = analyze("Filler", flags={"Filler": {"game_changer": True}})
    assert any("Filler" in w and "Game Changers" in w for w in res["warnings"])


def test_nothing_usable(analyze):
    assert "error" in analyze(text="")


def test_opinion_is_anchored_to_the_deck(analyze, monkeypatch):
    monkeypatch.setattr(B.llm, "is_available", lambda: True)
    monkeypatch.setattr(B.llm, "bracket_opinion", lambda *a: {
        "bracket": 1, "summary": "Un avis.", "lines": [
            {"cards": ["boss", "Mana Vault"], "turn": 5, "how": "x"},
            {"cards": ["Black Lotus"], "turn": 2, "how": "inventée"},
            {"cards": ["Boss"], "turn": "tôt"}, "n'importe quoi"]})
    analyze("Mana Vault")
    out = B.opinion("Commander\n1 Boss\n\nDeck\n1 Mana Vault")
    assert out["bracket"] == 4 and out["agrees"]      # never below the card rules
    assert [ln["cards"] for ln in out["lines"]] == [["Boss", "Mana Vault"]]


def test_opinion_without_key(monkeypatch):
    monkeypatch.setattr(B.llm, "is_available", lambda: False)
    assert B.opinion("1 Boss") is None


# --- Commander Spellbook client -------------------------------------------

def _variant(cards, produces, prereq="", **flags):
    return {"combo": {"id": "7", "uses": [{"card": {"name": c}} for c in cards], "requires": [],
                      "produces": [{"feature": {"name": p}} for p in produces],
                      "manaValueNeeded": 3, "notablePrerequisites": prereq},
            "relevant": True, "lock": False, "massLandDenial": False, "extraTurn": False, **flags}


def test_spellbook_combo_reading():
    from app import spellbook
    c = spellbook._combo(_variant(["A", "B"], ["Win the game"]))
    assert c["wins"] and c["decisive"] and not c["single"] and c["mana"] == 3
    c = spellbook._combo(_variant(["A", "B"], ["Infinite colorless mana"]))
    assert not c["wins"] and c["decisive"]
    c = spellbook._combo(_variant(["A", "B"], ["Target opponent loses the game"]))
    assert c["single"] and not c["decisive"]
    c = spellbook._combo(_variant(["A", "B"], ["Infinite lifeloss for target opponent"]))
    assert c["single"] and c["wins"]
    demanding = ["You control at least ten lands.", "You control an additional Squirrel.",
                 "You control a nontoken permanent that can be cast using {C}."]
    assert all(spellbook._combo(_variant("AB", ["Win the game"], p))["demanding"] for p in demanding)
    assert not spellbook._combo(_variant("AB", ["Win the game"], "You have a way to gain life."))["demanding"]


def test_spellbook_failure_is_not_cached(tmp_path, monkeypatch):
    import httpx
    from app import db, spellbook
    stored = {}
    monkeypatch.setattr(db, "get_edhrec", stored.get)
    monkeypatch.setattr(db, "set_edhrec", stored.__setitem__)
    down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert spellbook.analyze([("A", 1)], ["B"], down) == {"_error": True} and not stored
    up = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"combos": [], "cards": []})))
    assert spellbook.analyze([("A", 1)], ["B"], up) == {"combos": [], "flags": {}} and stored


# --- Page ------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MTG_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from fastapi.testclient import TestClient
    for name in ("app.config", "app.db", "app.main"):
        importlib.reload(importlib.import_module(name))
    import app.main as main
    importlib.reload(importlib.import_module("app.scryfall"))
    pid = main.db.ensure_default_profile()

    def row(name, deck):
        return {"scryfall_id": "", "name_key": name.lower(), "raw_name": name, "set_code": "ABC",
                "foil": 0, "condition": "nm", "quantity": 1, "binder_type": "deck",
                "binder_name": deck}
    main.db.replace_collection(pid, [
        row("Boss", "Mon deck"), row("Mana Vault", "Mon deck"),
        row("Boss", "Duo"), row("Other Boss", "Duo")])
    return TestClient(main.app)


def test_own_deck_in_one_click(client, analyze):
    analyze()       # installs the network-free resolvers
    page = client.get("/bracket").text
    assert 'value="Mon deck"' in page and 'value="Duo"' in page and "2 cartes" in page
    body = client.post("/bracket", data={"deck": "Mon deck"}).text
    assert "Au moins High-Power" in body and "Mana Vault" in body
    assert "plus dans ta collection" in client.post("/bracket", data={"deck": "Parti"}).text


def test_own_deck_commander_is_asked_once(client, analyze):
    analyze()
    ask = "Qui est le commandant"
    first = client.post("/bracket", data={"deck": "Duo"}).text
    assert ask in first and 'name="deck" value="Duo"' in first
    picked = client.post("/bracket", data={"deck": "Duo", "commander": "Other Boss"}).text
    assert ask not in picked and "Duo · Other Boss" in picked
    again = client.post("/bracket", data={"deck": "Duo"}).text
    assert ask not in again and "Duo · Other Boss" in again
    assert ask in client.post("/bracket", data={"deck": "Duo", "forget": "1"}).text


def test_pasted_list_page(client, analyze):
    analyze()
    body = client.post("/bracket", data={"text": "1 Boss\n1 Other Boss\n1 Filler"}).text
    assert "Qui est le commandant" in body and 'value="Other Boss"' in body
    assert "Aucune carte reconnue" in client.post("/bracket", data={"text": ""}).text


def test_opinion_fragment_without_key(client):
    resp = client.post("/bracket/opinion", data={"text": "1 Boss"})
    assert resp.status_code == 200 and "pas pu donner d'avis" in resp.text


def _undercounted(monkeypatch, spells=62, extra=()):
    """A black-red Commander list holding one copy of each basic."""
    monkeypatch.setitem(SPECIAL, "boss", {**SPECIAL["boss"], "color_identity": ["B", "R"]})
    for name in ("Swamp", "Mountain"):
        monkeypatch.setitem(SPECIAL, name.lower(), _card(name, f"Basic Land — {name}", cmc=0))
    for i in range(spells):
        monkeypatch.setitem(SPECIAL, f"spell {i}", _card(
            f"Spell {i}", mana_cost="{R}" if i % 4 else "{1}{B}"))
    lines = [f"1 Spell {i}" for i in range(spells)] + ["1 Swamp", "1 Mountain", *extra]
    return "Commander\n1 Boss\n\nDeck\n" + "\n".join(lines)


def test_undercounted_basics_are_completed_and_said(analyze, monkeypatch):
    result = analyze(text=_undercounted(monkeypatch))
    assert result["total"] == 100 and sum(result["lands_added"].values()) == 35
    assert result["lands_added"]["Mountain"] > result["lands_added"]["Swamp"] > 5
    assert result["pace"]                      # 2 lands alone could not be simulated
    assert "ne compte que 65 cartes" in result["warnings"][0]


def test_basics_are_not_added_without_reason(analyze, monkeypatch):
    full = analyze(text=_undercounted(monkeypatch, extra=["35 Mountain"]))
    assert full["lands_added"] == {} and full["warnings"] == []
    # Unknown cards are cards of the deck, not missing lands.
    text = _undercounted(monkeypatch, extra=["34 Mountain", "1 Nonexistent"])
    assert analyze(text=text)["lands_added"] == {}
    # Cutting a card in the chat does not call for a land.
    text = _undercounted(monkeypatch, spells=61, extra=["35 Mountain"])
    assert B.analyze(text, size=99)["lands_added"] == {}
    # A 60-card deck, or a few cards, is not an incomplete Commander deck.
    text = _undercounted(monkeypatch, spells=0, extra=[f"4 Spell X{i}" for i in range(15)])
    assert analyze(text=text)["lands_added"] == {}
    assert analyze("Filler")["lands_added"] == {}


def test_printed_alias_counts_as_the_real_card(analyze, monkeypatch):
    monkeypatch.setitem(SPECIAL, "alias of rhystic", _card("Rhystic Study", "Enchantment"))
    result = analyze("Alias of Rhystic")
    assert [g["name"] for g in result["game_changers"]] == ["Rhystic Study"]
