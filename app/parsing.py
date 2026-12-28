"""Parse pasted / uploaded decklist text into normalized (name, quantity) pairs.

Handles the common MTG export formats:
    1 Sol Ring
    1x Atraxa, Praetors' Voice
    2 Lightning Bolt (M10) 146
    Sol Ring
    # comments / // comments and "Creatures (30)" style headers are ignored.
"""
import re

_QTY_RE = re.compile(r"^\s*(\d+)\s*[xX]?\s+(.*)$")
# Trailing set + collector number, e.g. " (M10) 146", " (DOM)", " (SLD) 1512★"
# or " (PLST) ARB-123". The number is any single token: promos use suffixes
# and symbols.
_SET_RE = re.compile(r"\s+\([A-Za-z0-9]{2,6}\)(?:\s+\S+)?\s*$")
# What exporters add AFTER the printing: foil markers ("*F*", "foil"), "[tags]",
# "#tags". They come off first, or the printing before them is not at the end
# of the line any more and stays glued to the card name.
_SUFFIX_RE = re.compile(
    r"(?:\s*\*[A-Za-z]{1,4}\*|\s*\[[^\]]*\]|\s+#\S.*|(?<=\S)\s+(?:foil|etched)"
    r"|(?<=\d)\s+F)\s*$", re.I)
_HEADER_COUNT_RE = re.compile(r"\(\d+\)\s*$")
_SECTION_RE = re.compile(
    r"^(sideboard|commander|deck|maybeboard|companion|about|name)\b", re.I
)
_COMMENT_PREFIXES = ("#", "//")


def _clean_name(name: str) -> str:
    """Card name alone: the printing never matters to identify a card."""
    previous = None
    while previous != name:
        previous, name = name, _SUFFIX_RE.sub("", name).strip()
    # Once only: "Hazmat Suit (Used) (UST) 57" is the card "Hazmat Suit (Used)".
    name = _SET_RE.sub("", name).strip()
    return _SUFFIX_RE.sub("", name).strip()


def parse_decklist(text: str):
    """Return (items, unrecognized).

    items: list of (name, quantity) preserving first-seen order, quantities summed.
    unrecognized: list of raw lines that could not be interpreted as a card.
    """
    items: dict[str, list] = {}
    order: list[str] = []
    unrecognized: list[str] = []

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(_COMMENT_PREFIXES):
            continue

        # Drop sideboard markers like "SB: 1 Card".
        stripped = re.sub(r"^SB:\s*", "", stripped, flags=re.I)

        match = _QTY_RE.match(stripped)
        if match:
            quantity = int(match.group(1))
            name = match.group(2).strip()
        else:
            # A bare line: ignore obvious section/category headers, treat the
            # rest as a single copy of a card.
            if _HEADER_COUNT_RE.search(stripped):
                continue
            if _SECTION_RE.match(stripped) and len(stripped.split()) <= 2:
                continue
            quantity = 1
            name = stripped

        name = _clean_name(name)
        if not name:
            unrecognized.append(line.strip())
            continue

        key = name.lower()
        if key not in items:
            items[key] = [name, 0]
            order.append(key)
        items[key][1] += quantity

    result = [(items[k][0], items[k][1]) for k in order]
    return result, unrecognized
