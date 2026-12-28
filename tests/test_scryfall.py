"""Paper-printing enforcement: nothing the app prices may be MTGO/Arena-only.

Scryfall's canonical pick for a card name is sometimes a digital printing
(Vintage Masters, Masters Edition, Alchemy). Those objects carry no Cardmarket
price, which used to make expensive staples look free and blow the budget maths
apart — Mishra's Workshop priced at 0 €.
"""
import importlib

import pytest


@pytest.fixture()
def sf(tmp_path, monkeypatch):
    """app.scryfall + app.db pointed at a throwaway SQLite file."""
    monkeypatch.setenv("MTG_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("MTG_REQUEST_DELAY", "0")
    import app.config as config
    importlib.reload(config)
    import app.db as db
    importlib.reload(db)
    import app.scryfall as scryfall
    importlib.reload(scryfall)
    db.init_db()
    return scryfall, db


DIGITAL = {
    "id": "mtgo-1", "name": "Mishra's Workshop", "games": ["mtgo"], "digital": True,
    "legalities": {"vintage": "restricted"}, "prices": {"eur": None, "tix": "40"},
}
PAPER = {
    "id": "paper-1", "name": "Mishra's Workshop", "games": ["paper"],
    "legalities": {"vintage": "restricted"}, "prices": {"eur": "949.00"},
}


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _FakeClient:
    """Stands in for httpx.Client: records the searches it was asked to run."""

    def __init__(self, printings):
        self.printings = printings
        self.queries = []

    def get(self, url, params=None):
        self.queries.append((params or {}).get("q"))
        return _Resp({"data": self.printings})


def test_is_paper_uses_games_then_digital_flag(sf):
    scryfall, _db = sf
    assert scryfall.is_paper(PAPER) is True
    assert scryfall.is_paper(DIGITAL) is False
    # Older/slimmer objects without a games list fall back to the digital flag.
    assert scryfall.is_paper({"name": "X"}) is True
    assert scryfall.is_paper({"name": "X", "digital": True}) is False


def test_digital_only_result_is_swapped_for_a_paper_printing(sf):
    scryfall, db = sf
    db.set_card("mishra's workshop", DIGITAL)
    client = _FakeClient([PAPER])

    resolved, _nf = scryfall.resolve_cards(["Mishra's Workshop"], client=client)

    card = resolved["mishra's workshop"]
    assert card["id"] == "paper-1"
    assert scryfall.price_eur(card) == 949.0
    # The poisoned cache entry is repaired in place, so the next lookup (and
    # every other profile) gets the paper printing without a new search.
    assert db.get_card("mishra's workshop")["id"] == "paper-1"
    assert client.queries == ['!"Mishra\'s Workshop" game:paper']


def test_paper_printing_with_a_price_wins_over_a_priceless_one(sf):
    scryfall, db = sf
    db.set_card("mishra's workshop", DIGITAL)
    promo = {"id": "paper-2", "name": "Mishra's Workshop", "games": ["paper"],
             "prices": {"eur": None}}
    client = _FakeClient([promo, PAPER])

    resolved, _nf = scryfall.resolve_cards(["Mishra's Workshop"], client=client)
    assert resolved["mishra's workshop"]["id"] == "paper-1"


def test_card_with_no_paper_printing_is_kept_and_not_searched_twice(sf):
    """Alchemy/Arena-only cards genuinely have no paper printing: keep them,
    but remember the miss so every later lookup doesn't re-run the search."""
    scryfall, db = sf
    alchemy = {"id": "arena-1", "name": "A-Fake Card", "games": ["arena"],
               "digital": True}
    db.set_card("a-fake card", alchemy)
    client = _FakeClient([])

    resolved, _nf = scryfall.resolve_cards(["A-Fake Card"], client=client)
    assert resolved["a-fake card"]["id"] == "arena-1"
    assert len(client.queries) == 1

    scryfall.resolve_cards(["A-Fake Card"], client=client)
    assert len(client.queries) == 1


def test_paper_results_are_left_alone(sf):
    scryfall, db = sf
    db.set_card("mishra's workshop", PAPER)
    client = _FakeClient([PAPER])
    resolved, _nf = scryfall.resolve_cards(["Mishra's Workshop"], client=client)
    assert resolved["mishra's workshop"]["id"] == "paper-1"
    assert client.queries == []


class _Scryfall:
    """Batch + named endpoints over a small set of cards, front-face matching
    like the real one ("Fire // Ice" is refused, "Fire" is not)."""

    def __init__(self, *cards, fuzzy=None):
        self.cards, self.fuzzy, self.named = cards, fuzzy or {}, []

    def post(self, url, json=None):
        found = [c for i in json["identifiers"] for c in self.cards
                 if i["name"].lower() in (c["name"].lower(), c.get("alias"),
                                          c["name"].split(" // ")[0].lower())]
        resp = _Resp({"data": found, "not_found": []})
        resp.raise_for_status = lambda: None
        return resp

    def get(self, url, params=None):
        self.named.append(params["fuzzy"])
        card = self.fuzzy.get(params["fuzzy"])
        return _Resp(card or {}, 200 if card else 404)


def _paper(name, **extra):
    return {"id": name, "name": name, "games": ["paper"], **extra}


@pytest.mark.parametrize("asked", ["Fire // Ice", "Fire / Ice", "Fire"])
def test_two_faced_cards_resolve_in_every_form(sf, asked):
    scryfall, _db = sf
    client = _Scryfall(_paper("Fire // Ice"))
    for _ in range(2):   # from the API, then from the cache
        found, missing = scryfall.resolve_cards([asked], client=client)
        assert missing == []
        assert found[asked.lower()]["name"] == found[scryfall.norm_name(asked)]["name"] == "Fire // Ice"


def test_bulk_cached_two_faced_card_is_found_by_front_key(sf):
    scryfall, db = sf
    db.set_card("fire // ice", _paper("Fire // Ice"))
    assert "fire" in scryfall.resolve_cards(["Fire // Ice"])[0]


def test_spelling_differences_still_match(sf):
    scryfall, _db = sf
    client = _Scryfall(_paper("Lim-Dûl's Vault", alias="lim-dul’s vault"))
    found, missing = scryfall.resolve_cards(["Lim-Dul’s Vault"], client=client)
    assert missing == [] and found["lim-dul’s vault"]["name"] == "Lim-Dûl's Vault"


def test_printed_alias_is_accepted_but_a_guess_is_not(sf):
    scryfall, _db = sf
    client = _Scryfall(fuzzy={
        "Godzilla, King of the Monsters": _paper(
            "Zilortha, Strength Incarnate", flavor_name="Godzilla, King of the Monsters"),
        "Sol Rng": _paper("Oathsworn Giant")})
    found, missing = scryfall.resolve_cards(
        ["Godzilla, King of the Monsters", "Sol Rng"], client=client)
    assert found["godzilla, king of the monsters"]["name"] == "Zilortha, Strength Incarnate"
    assert missing == ["Sol Rng"]


def test_single_card_does_not_stand_in_for_a_split_card(sf):
    scryfall, db = sf
    db.set_card("bind", _paper("Bind"))
    client = _Scryfall(_paper("Bind"), fuzzy={"Bind // Free": _paper("Bind // Free")})
    found, _missing = scryfall.resolve_cards(["Bind // Free"], client=client)
    assert found["bind // free"]["name"] == "Bind // Free"
