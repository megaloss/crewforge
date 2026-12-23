import asyncio

import pytest
from langchain_core.messages import AIMessage

from devteam.cli import (
    DEFAULT_THREAD,
    ChatSession,
    MessageReader,
    SessionChoice,
    SessionInfo,
    choose_session,
    delete_session,
    list_sessions,
)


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
