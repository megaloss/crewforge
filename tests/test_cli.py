import asyncio
import shutil

import pytest
from langchain_core.messages import AIMessage

from crewforge import team as team_module
from crewforge.cli import (
    DEFAULT_THREAD,
    ChatSession,
    MessageReader,
    SessionChoice,
    SessionInfo,
    choose_session,
    delete_session,
    is_command,
    list_sessions,
    run_command,
)
from crewforge.team import catalog


def _create_sessions(factory, db_path, threads: list[tuple[str, str]]) -> list[SessionInfo]:
    async def go():
        for thread, text in threads:
            session = await ChatSession.open(thread, llm_factory=factory)
            try:
                await session.send(text)
            finally:
                await session.close()
        return await list_sessions(db_path)

    return asyncio.run(go())


def test_list_sessions_newest_first_with_counts_and_preview(scripted, isolated_settings):
    factory, _ = scripted({"coder": [AIMessage("ok"), AIMessage("ok again")]})

    sessions = _create_sessions(
        factory, isolated_settings.db_path, [("older", "@coder first idea"), ("newer", "@coder second idea")]
    )

    assert [(s.thread_id, s.messages, s.preview) for s in sessions] == [
        ("newer", 2, "@coder second idea"),
        ("older", 2, "@coder first idea"),
    ]


def test_list_sessions_without_db_does_not_create_it(isolated_settings):
    assert asyncio.run(list_sessions(isolated_settings.db_path)) == []
    assert not isolated_settings.db_path.exists()


def test_choose_session_by_number_name_or_default(capsys):
    sessions = [SessionInfo("alpha"), SessionInfo("beta")]

    assert choose_session(sessions, ask=lambda _: "2") == SessionChoice("beta")
    assert choose_session(sessions, ask=lambda _: " my-new ") == SessionChoice("my-new")
    assert choose_session(sessions, ask=lambda _: "7") == SessionChoice("7")  # not listed -> a name
    assert choose_session(sessions, ask=lambda _: "") == SessionChoice(DEFAULT_THREAD)
    assert "1. alpha" in capsys.readouterr().out


def test_choose_session_delete_by_number_or_name():
    sessions = [SessionInfo("alpha"), SessionInfo("add dockerfile")]

    assert choose_session(sessions, ask=lambda _: "d 2") == SessionChoice("add dockerfile", delete=True)
    assert choose_session(sessions, ask=lambda _: "Delete alpha") == SessionChoice("alpha", delete=True)
    with pytest.raises(ValueError, match="No saved session"):
        choose_session(sessions, ask=lambda _: "d 9")


def test_delete_session_removes_only_that_session(scripted, isolated_settings):
    factory, _ = scripted({"coder": [AIMessage("ok"), AIMessage("ok again")]})
    _create_sessions(factory, isolated_settings.db_path, [("keep", "@coder a"), ("drop", "@coder b")])

    asyncio.run(delete_session(isolated_settings.db_path, "drop"))

    remaining = asyncio.run(list_sessions(isolated_settings.db_path))
    assert [(s.thread_id, s.messages) for s in remaining] == [("keep", 2)]


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        # Bracketed paste of several lines, then Enter: one message, not three.
        (
            "\x1b[200~Build a todo app.\r\nUse FastAPI.\nAdd tests.\x1b[201~\r",
            "Build a todo app.\nUse FastAPI.\nAdd tests.",
        ),
        # Esc+Enter inserts a newline instead of sending.
        ("first line\x1b\rsecond line\r", "first line\nsecond line"),
    ],
)
def test_message_reader_keeps_multiline_input_together(keys, expected):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        reader = MessageReader(prompt_input=pipe, prompt_output=DummyOutput())
        assert asyncio.run(reader.read("YOU: ")) == expected


def test_team_commands_are_per_session_and_persist(scripted, isolated_settings, monkeypatch, tmp_path):
    shutil.copytree(isolated_settings.teams_dir, tmp_path / "teams")
    monkeypatch.setattr(isolated_settings, "teams_dir", tmp_path / "teams")
    # Saving and reloading replace the shared catalog; restore it for other tests.
    monkeypatch.setattr(team_module, "_catalog", catalog())
    monkeypatch.setattr(catalog(), "teams", dict(catalog().teams))
    factory, model = scripted({
        "game_architect": [AIMessage("Server-authoritative.\nOUTCOME: ART_NEEDED")],
        "coder": [AIMessage("Nothing to write yet.")],
    })
    assert is_command("/team load game") and not is_command("/etc/hosts is wrong")

    async def go():
        session = await ChatSession.open("game-1", llm_factory=factory)
        try:
            out = [await run_command(session, "/team load game")]
            out.append(await run_command(session, "/fire artist"))
            out.append(await run_command(session, "/hire devops nobody"))
            out.append(await run_command(session, "/flow"))
            await session.send("@architect plan the netcode")
            out.append(await run_command(session, "/team save my_game"))
            out.append(await run_command(session, "/team reload"))
            state = (await session.app.aget_state(session.config)).values
        finally:
            await session.close()
        reopened = await ChatSession.open("game-1", llm_factory=factory)
        other = await ChatSession.open("app-1", llm_factory=factory)
        try:
            return out, state, await reopened.team_status(), await other.team_status()
        finally:
            await reopened.close()
            await other.close()

    out, state, (team, roster), (other_team, _) = asyncio.run(go())

    assert out[0].startswith("Switched to team 'game'")
    assert out[1].startswith("Fired game_artist")
    assert out[2] == "No role 'nobody'. Roles: " + ", ".join(catalog().roles) + "."
    assert "ART_NEEDED → coder" in out[3]
    # Without the artist, ART_NEEDED goes straight to the coder.
    assert [m.name for m in state["messages"][1:]] == ["game_architect", "coder"]
    assert (tmp_path / "teams/my_game.yaml").exists() and "Reloaded" in out[5]
    assert team.name == "my_game" and "game_artist" not in roster and "devops" in roster
    assert other_team.name == "app"
