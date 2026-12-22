"""The goldfish simulator: card modelling and the orderings that must hold."""
from app import goldfish as g


def _card(name, type_line, text="", cmc=0, **extra):
    return {"name": name, "type_line": type_line, "oracle_text": text, "cmc": cmc,
            "keywords": [], **extra}


FOREST = _card("Forest", "Basic Land — Forest", "({T}: Add {G}.)")
BEAR = _card("Bear", "Creature — Bear", cmc=2, power="2", toughness="2")
BOSS = g.model_card(_card("Boss", "Legendary Creature — Giant", cmc=4, power="4", toughness="4"))


def _library(*cards, size=99, lands=37):
    lib = [g.model_card(c) for c in cards]
    lib += [g.model_card(FOREST)] * lands
    return lib + [g.model_card(BEAR)] * (size - len(lib))


def test_model_mana_sources():
    assert g.model_card(FOREST).mana == 1
    assert g.model_card(_card("Sol Ring", "Artifact", "{T}: Add {C}{C}.", 1)).mana == 2
    vault = g.model_card(_card(
        "Mana Vault", "Artifact",
        "Mana Vault doesn't untap during your untap step.\n{T}: Add {C}{C}{C}.", 1))
    assert (vault.mana, vault.ritual) == (0, 3)      # one burst, not three mana a turn
    cultivate = g.model_card(_card(
        "Cultivate", "Sorcery",
        "Search your library for up to two basic land cards, reveal those cards, put one onto "
        "the battlefield tapped and the other into your hand, then shuffle.", 3))
    assert cultivate.land_ramp == 1 and not cultivate.tutor


def test_model_tutors_keep_their_restriction():
    anything = g.model_card(_card("Demonic Tutor", "Sorcery",
                                  "Search your library for a card, put that card into your hand, "
                                  "then shuffle.", 2))
    limited = g.model_card(_card("Mystical Tutor", "Instant",
                                 "Search your library for an instant or sorcery card, reveal it, "
                                 "then shuffle and put that card on top.", 1))
    creature = g.model_card(BEAR)
    assert g._can_fetch(anything, creature) and not g._can_fetch(limited, creature)
    assert limited.tutor_top and not anything.tutor_top


def test_reminder_text_is_not_an_effect():
    treasure = g.model_card(_card(
        "Maker", "Creature", "Create a Treasure token. (It's an artifact with \"{T}, Sacrifice "
        "this artifact: Add one mana of any color.\")", 3, power="1", toughness="1"))
    assert treasure.mana == 0 and treasure.ritual == 0


def test_same_list_gives_same_answer():
    lib = _library()
    one, two = (g.simulate(lib, [BOSS], [], games=60) for _ in range(2))
    assert one.first == two.first and one.table == two.table


def test_first_elimination_never_after_the_table():
    res = g.simulate(_library(), [BOSS], [], games=80)
    assert all(f <= t for f, t in zip(res.first, res.table))
    assert res.quantile(res.first, .05) <= res.quantile(res.first, .5)


def test_fast_mana_and_combo_are_faster_than_a_curve():
    combo = [_card("Left", "Artifact", cmc=1), _card("Right", "Artifact", cmc=2)]
    tutors = [_card(f"Tutor {i}", "Sorcery", "Search your library for a card, put that card "
                    "into your hand, then shuffle.", 2) for i in range(10)]
    line = g.Line(frozenset({"left", "right"}), 0, "win")
    slow = g.simulate(_library(), [BOSS], [], games=200)
    fast = g.simulate(_library(*combo, *tutors), [BOSS], [line], games=200)
    assert fast.quantile(fast.table, .05) < slow.quantile(slow.table, .05)
    assert fast.causes["combo"] > 0 and set(fast.line_turns) == {"win"}


def test_combo_needs_its_mana():
    combo = [_card("Left", "Artifact", cmc=1), _card("Right", "Artifact", cmc=2)]
    line = g.Line(frozenset({"left", "right"}), 90, "win")
    assert not g.simulate(_library(*combo), [BOSS], [line], games=100).line_turns


def test_single_target_combo_does_not_end_the_game():
    combo = [_card("Left", "Artifact", cmc=0), _card("Right", "Artifact", cmc=0)]
    lib = _library(*combo, size=60, lands=20)
    line = g.Line(frozenset({"left", "right"}), 0, "one", single=True)
    res = g.simulate(lib, [BOSS], [line], games=200)
    by_combo = [(f, t) for f, t in zip(res.first, res.table) if f <= 3]
    assert res.causes["combo"] and by_combo
    assert all(t > f for f, t in by_combo)
