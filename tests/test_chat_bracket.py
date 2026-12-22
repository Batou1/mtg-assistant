"""The chat's analyze_bracket tool: which deck it reads, and what it returns."""
import pytest

from app import brackets
from tests.test_brackets import analyze  # noqa: F401 (fixture)
from tests.test_chat import _resp, _row, _text_block, _tool_block, env  # noqa: F401 (fixture)

DECK_TEXT = "Commander\n1 Boss\n\n1 Mana Vault\n1 Filler\n\nSideboard\n1 Chrome Mox"


def _deck(text=DECK_TEXT, fmt="commander"):
    return {"type": "decklist", "commander": "Boss",
            "deck": {"decklist_text": text, "format": fmt}}


@pytest.fixture()
def tool(env, analyze):  # noqa: F811
    analyze()        # installs the network-free resolvers
    pid = env.db.ensure_default_profile()
    env.db.replace_collection(pid, [
        {**_row(n), "binder_type": "deck", "binder_name": d}
        for n, d in (("Boss", "Gros Bras"), ("Mana Vault", "Gros Bras"),
                     ("Boss", "Duo"), ("Other Boss", "Duo"))])
    cid = env.db.create_conversation(pid)

    def run(artifacts=(), **args):
        return env.chat._exec_analyze_bracket(
            args, pid, {"conversation_id": cid, "artifacts": list(artifacts)})
    run.env, run.cid, run.pid = env, cid, pid
    return run


def test_reads_deck_of_the_current_turn_before_stored_ones(tool):
    tool.env.db.add_message(tool.cid, "assistant", "x", artifacts=[_deck("Commander\n1 Boss\n\n1 Filler")])
    assert "Battlecruiser" in tool()[0]
    text, art = tool([_deck()])
    assert "High-Power" in text and "Mana Vault" in text
    assert "Chrome Mox" not in text                       # sideboard
    assert art["type"] == "bracket" and art["result"]["verdict"]["bracket"] == 4


def test_what_if_cut_and_addition(tool):
    text, art = tool([_deck()], remove_cards=["mana vault", "Absente"])
    assert art["result"]["verdict"]["bracket"] == 2 and "sans mana vault" in art["title"]
    assert "ABSENTES du deck : Absente" in text
    _text, art = tool([_deck()], add_cards=["Rhystic Study"], remove_cards=["Mana Vault"])
    assert art["result"]["verdict"]["name"] == "Clash"
    assert art["result"]["commanders"] == ["Boss"]


def test_own_deck_by_partial_name(tool):
    text, art = tool(deck_name="gros")
    assert art["title"] == "Gros Bras" and "High-Power" in text
    text, art = tool(deck_name="inconnu")
    assert art is None and "Gros Bras" in text and "Duo" in text


def test_own_deck_asks_for_the_commander_then_remembers(tool):
    text, art = tool(deck_name="Duo", remove_cards=["Boss"])
    assert art is None and "Demande au joueur" in text and "Other Boss" in text
    assert tool(deck_name="Duo", commander=["Other Boss"])[1]["result"]["commanders"] == ["Other Boss"]
    assert tool(deck_name="Duo", remove_cards=["Boss"])[1]["result"]["commanders"] == ["Other Boss"]


def test_pasted_list_is_read_from_the_message(tool):
    cards = "\n".join(f"1 Filler {i}" for i in range(25))
    tool.env.db.add_message(tool.cid, "user",
                            f"Quel bracket pour ça ?\n\nCommander\n1 Boss\n\nDeck\n1 Mana Vault\n{cards}\nMerci")
    tool.env.db.add_message(tool.cid, "user", "alors ?")
    _text, art = tool(from_message=True)
    assert art["result"]["commanders"] == ["Boss"] and art["result"]["total"] == 27
    assert "Merci" not in art["text"]


def test_refusals_are_explicit(tool):
    assert "Aucun deck Commander généré" in tool()[0]
    assert "Aucune decklist collée" in tool(from_message=True)[0]
    text, art = tool([_deck(fmt="duelcommander")])
    assert art is None and "multijoueur" in text


def test_generate_then_analyze_in_one_turn_and_render(tool, monkeypatch):
    chat, db = tool.env.chat, tool.env.db
    monkeypatch.setattr(chat.llm, "is_available", lambda: True)
    monkeypatch.setitem(chat._EXECUTORS, "generate_decklist", lambda *a: ("ok", _deck()))
    replies = iter([
        _resp([_tool_block("1", "generate_decklist", {"commander": "Boss"})], "tool_use"),
        _resp([_tool_block("2", "analyze_bracket", {})], "tool_use"),
        _resp([_text_block("C'est un High-Power.")], "end_turn")])
    monkeypatch.setattr(chat.llm, "create_message", lambda *a, **k: next(replies))
    chat.run_turn(tool.cid, tool.pid, "un deck Boss, quel bracket ?")
    arts = db.get_messages(tool.cid)[-1]["artifacts"]     # survived the JSON round-trip
    assert [a["type"] for a in arts] == ["decklist", "bracket"]
    snapshot = chat._context_snapshot(tool.cid)
    assert "BRACKET de « Boss »" in snapshot and "High-Power" in snapshot

    import app.main as main
    macros = main.templates.env.get_template("_artifacts.html").module
    html = str(macros.render(arts[1]))
    assert "High-Power" in html and "Mana Vault" in html and 'action="/bracket"' in html
    assert "High-Power" in str(macros.label(arts[1]))


def test_prompt_and_registration(env):  # noqa: F811
    assert "analyze_bracket" in {t["name"] for t in env.chat.TOOLS} & set(env.chat._EXECUTORS)
    assert all(b["name"] in env.chat.SYSTEM_PROMPT for b in brackets.BRACKETS.values())


def test_keyless_chat_points_to_the_tab(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(env.chat.llm, "is_available", lambda: False)
    text, arts = env.chat._fallback_turn(env.db.ensure_default_profile(), "Quel bracket ?")
    assert "onglet" in text and arts == []
