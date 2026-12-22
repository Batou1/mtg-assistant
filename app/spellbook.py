"""Commander Spellbook client: which combos does this decklist contain?

``POST /estimate-bracket`` returns every known combo fully contained in the
list, plus per-card flags (Game Changer, mass land denial, extra turn). Its own
``bracketTag`` is NOT used: it follows Spellbook's scale, not the brackets, and
the point of app/brackets.py is to show which rule put the deck where.

Sentinel: ``{"_error": True}`` when the service cannot be reached. It is never
cached, and callers must report "combos not checked", not "no combo".
"""
import hashlib
import re

import httpx

from . import db
from .config import settings

# Outcomes that end the game by themselves. The other loops (infinite mana,
# storm count…) still need an outlet, so they do not count as a kill.
_WIN_MARKERS = ("win the game", "opponents lose the game", "infinite damage",
                "infinite lifeloss", "infinite mill", "infinite turns", "infinite combat")
_NOT_A_KILL = ("self-mill", "yourself", "you lose")


# Prerequisites that amount to a further piece or an already dominant board
# ("You control at least ten lands"), as opposed to routine ones ("you have a
# way to gain life", "attached to that creature").
_DEMANDING_RE = re.compile(
    r"\b(?:five|six|seven|eight|nine|ten)\b|total power|"
    r"you control an? (?:additional|nontoken permanent|creature that can tap)", re.I)


def _is_win(feature: str) -> bool:
    low = feature.lower()
    return any(m in low for m in _WIN_MARKERS) and not any(m in low for m in _NOT_A_KILL)


def _combo(entry: dict) -> dict:
    variant = entry.get("combo") or {}
    produces = [p["feature"]["name"] for p in variant.get("produces") or []]
    prerequisites = (variant.get("notablePrerequisites") or "").strip()
    lock = bool(entry.get("lock"))
    wins = any(_is_win(p) for p in produces)
    single = [p for p in produces if "target opponent" in p.lower()]
    return {
        "id": str(variant.get("id") or ""),
        "cards": [u["card"]["name"] for u in variant.get("uses") or []],
        # "A sacrifice outlet", "a creature with power 4"…: a further card that
        # Spellbook matched by description rather than by name.
        "templates": [r["template"]["name"] for r in variant.get("requires") or []],
        "produces": produces,
        "wins": wins,
        # Eliminates one chosen player rather than the table.
        "single": bool(single) and all(p in single for p in produces),
        # The official wording: "create a loop, lock, or win".
        "decisive": wins or lock or any("infinite" in p.lower() for p in produces),
        "demanding": bool(_DEMANDING_RE.search(prerequisites)),
        "mana": int(variant.get("manaValueNeeded") or 0),
        "prerequisites": prerequisites,
        "relevant": bool(entry.get("relevant")),
        "lock": lock,
        "land_denial": bool(entry.get("massLandDenial")),
        "extra_turn": bool(entry.get("extraTurn")),
    }


def analyze(main: list[tuple[str, int]], commanders: list[str],
            client: httpx.Client | None = None) -> dict:
    """``{"combos": [...], "flags": {name: {...}}}`` or ``{"_error": True}``."""
    body = {
        "main": [{"card": n, "quantity": q} for n, q in sorted(main)],
        "commanders": [{"card": n, "quantity": 1} for n in sorted(commanders)],
    }
    key = "spellbook:" + hashlib.sha256(repr(body).encode()).hexdigest()[:32]
    cached = db.get_edhrec(key)
    if cached is not None:
        return cached
    owns = client is None
    client = client or httpx.Client(timeout=30, headers={"User-Agent": settings.user_agent})
    try:
        resp = client.post(f"{settings.spellbook_api}/estimate-bracket", json=body)
        resp.raise_for_status()
        payload = resp.json()
        out = {
            "combos": [_combo(c) for c in payload["combos"]],
            "flags": {
                c["card"]["name"]: {
                    "game_changer": bool(c.get("gameChanger")),
                    "land_denial": bool(c.get("massLandDenial")),
                    "extra_turn": bool(c.get("extraTurn")),
                    "banned": bool(c.get("banned")),
                } for c in payload["cards"]
            },
        }
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {"_error": True}
    finally:
        if owns:
            client.close()
    db.set_edhrec(key, out)
    return out
