"""Decklist lines as exporters write them: only the card name must remain."""
import pytest

from app.parsing import parse_decklist


@pytest.mark.parametrize("line, expected", [
    ("1 Arcane Signet (ELD) 331 *F*", ("Arcane Signet", 1)),
    ("1 Sol Ring (SLD) 1512★ *E*", ("Sol Ring", 1)),
    ("1 Sol Ring (PLST) C21-263", ("Sol Ring", 1)),
    ("1 Sol Ring (C21) 263 [Ramp]", ("Sol Ring", 1)),
    ("1 Sol Ring (C21) 263 foil #ramp", ("Sol Ring", 1)),
    ("1x Fire // Ice (MH2) 290 *F*", ("Fire // Ice", 1)),
    ("1 Hazmat Suit (Used) (UST) 57", ("Hazmat Suit (Used)", 1)),
    ("1 Foil", ("Foil", 1)),
    ("12 Forest (BLB) 280 *F*", ("Forest", 12)),
])
def test_printing_is_dropped(line, expected):
    assert parse_decklist(line) == ([expected], [])


def test_printings_of_a_basic_are_summed():
    assert parse_decklist("4 Swamp (UST) 214 *F*\n8 Swamp (BLB) 3")[0] == [("Swamp", 12)]
