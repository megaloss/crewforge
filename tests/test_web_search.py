import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, Interrupt

from crewforge import cli, tools
from crewforge.approvals import refusal
from crewforge.graph import build_app, tools_for_agent

CONFIG = {"configurable": {"thread_id": "t1"}, "recursion_limit": 25}


def search_calls(*queries: str, step: str = "w") -> AIMessage:
    calls = [{"name": "web_search", "args": {"query": q}, "id": f"{step}{i}"} for i, q in enumerate(queries)]
    return AIMessage(content="", tool_calls=calls)


@pytest.fixture
def fake_search(monkeypatch) -> list[str]:
    queries: list[str] = []

    async def run(query: str) -> str:
        queries.append(query)
        return f"- Result for {query} — https://example.com"

    monkeypatch.setattr(tools, "_run_web_search", run)
    return queries


def _architect_tool_results(model) -> list[ToolMessage]:
    last_input = [msgs for agent, msgs in model.calls if agent == "system_architect"][-1]
    return [m for m in last_input if isinstance(m, ToolMessage)]


def test_search_asks_permission_and_respects_denial_and_approval(scripted, fake_search):
    factory, model = scripted({
        "system_architect": [
            search_calls("fastapi latest version", "sqlalchemy 2 async"),
            AIMessage("Done."),
        ],
    })

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@architect pick versions")]}, CONFIG)
        # Both parallel searches are asked about in one interrupt, before anything runs.
        [pending] = (await app.aget_state(CONFIG)).interrupts
        requests = pending.value["requests"]
        assert [r["detail"] for r in requests] == ["fastapi latest version", "sqlalchemy 2 async"]
        answers = {r["id"]: r["detail"].startswith("fastapi") for r in requests}
        await app.ainvoke(Command(resume={pending.id: answers}), CONFIG)

    asyncio.run(go())

    assert fake_search == ["fastapi latest version"]  # approved search ran exactly once
    results = {m.tool_call_id: m.text for m in _architect_tool_results(model)}
    assert results["w0"].startswith(tools.WEB_RESULT_HEADER) and "Result for fastapi" in results["w0"]
    assert "denied" in results["w1"]


def test_search_is_capped_per_turn(scripted, fake_search, isolated_settings, monkeypatch):
    monkeypatch.setattr(isolated_settings, "web_search", "on")
    monkeypatch.setattr(isolated_settings, "web_search_max_per_turn", 2)
    factory, model = scripted({
        "system_architect": [search_calls("a", "b"), search_calls("c", step="s2-"), AIMessage("Done.")],
    })

    async def go():
        app = await build_app(InMemorySaver(), factory)
        await app.ainvoke({"messages": [HumanMessage("@architect research")]}, CONFIG)

    asyncio.run(go())

    assert fake_search == ["a", "b"]
    assert "limit reached" in _architect_tool_results(model)[-1].text


def test_search_off_removes_the_tool(isolated_settings, monkeypatch):
    assert "web_search" in [t.name for t in tools_for_agent("cybersec", {})]
    assert "web_search" not in [t.name for t in tools_for_agent("coder", {})]
    monkeypatch.setattr(isolated_settings, "web_search", "off")
    assert "web_search" not in [t.name for t in tools_for_agent("cybersec", {})]


def test_cli_allow_all_searches_for_the_session(monkeypatch):
    monkeypatch.setattr(cli, "ALWAYS_ALLOWED", set())

    def approvals(*requests: tuple[str, str]) -> Interrupt:
        reqs = [{"id": f"c{i}", "type": kind, "detail": "x"} for i, (kind, _) in enumerate(requests)]
        return Interrupt(value={"type": "approvals", "agent": "cybersec", "requests": reqs}, id="i")

    answers = iter(["a", "a"])
    first = cli.ask_approval(
        approvals(("web_search_approval", "q1"), ("network_approval", "pip")), ask=lambda _: next(answers)
    )
    # 'a' allows searches for the session, but never network access.
    assert first == {"c0": True, "c1": False}
    never_ask = lambda _: pytest.fail("asked again")  # noqa: E731
    later = cli.ask_approval(approvals(("web_search_approval", "q2")), ask=never_ask)
    assert later == {"c0": True}


@pytest.mark.parametrize(
    ("call", "mode_attr", "mode", "approvals", "expected"),
    [
        ({"name": "web_search", "args": {"query": "q"}, "id": "w0"}, "web_search", "off", {}, "denied"),
        ({"name": "web_search", "args": {"query": "q"}, "id": "w0"}, "web_search", "ask", {}, "denied"),
        ({"name": "web_search", "args": {"query": "q"}, "id": "w0"}, "web_search", "ask", {"w0": True}, None),
        ({"name": "web_search", "args": {"query": "q"}, "id": "w0"}, "web_search", "on", {}, None),
        ({"name": "run_in_podman", "args": {"command": "pip i x", "network": True}, "id": "w0"},
         "sandbox_network", "off", {"w0": True}, "denied"),
        ({"name": "run_in_podman", "args": {"command": "pytest"}, "id": "w0"},
         "sandbox_network", "off", {}, None),
        ({"name": "read_file", "args": {"path": "a"}, "id": "w0"}, "web_search", "off", {}, None),
    ],
)
def test_refusal_policy(isolated_settings, monkeypatch, call, mode_attr, mode, approvals, expected):
    monkeypatch.setattr(isolated_settings, mode_attr, mode)
    messages = [AIMessage(content="", tool_calls=[call])]
    reason = refusal(call, messages, approvals)
    assert (reason is None) if expected is None else (expected in reason)


@pytest.fixture
def searxng_returns(monkeypatch):
    """Route the SearXNG HTTP call to a canned response: searxng_returns(status, json_body)."""
    import httpx

    real_client = httpx.AsyncClient

    def install(status: int, body: dict):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["format"] == "json"
            return httpx.Response(status, json=body)

        monkeypatch.setattr(
            tools.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
        )

    return install


def test_searxng_results_are_capped_and_formatted(searxng_returns, isolated_settings, monkeypatch):
    monkeypatch.setattr(isolated_settings, "web_search_max_results", 2)
    searxng_returns(200, {
        "answers": [{"answer": "FastAPI 0.168.4"}],
        "results": [
            {"title": "Release notes", "url": "https://a.example", "content": "x " * 500,
             "publishedDate": "2026-12-21T10:00:00"},
            {"title": "PyPI", "url": "https://b.example", "content": "fastapi"},
            {"title": "Third", "url": "https://c.example", "content": "dropped"},
        ],
    })

    out = asyncio.run(tools._search_searxng("fastapi version")).splitlines()

    assert out[0] == "Answer: FastAPI 0.168.4"
    assert out[1] == "1. Release notes - https://a.example (2026-12-21)"
    assert len(out[2]) <= tools.MAX_SNIPPET_CHARS + 3
    assert out[3:] == ["2. PyPI - https://b.example", "   fastapi"]


@pytest.mark.parametrize(
    ("status", "body"),
    [(200, {"results": [], "unresponsive_engines": [["google", "CAPTCHA"]]}), (500, {})],
)
def test_searxng_empty_or_error_is_unavailable(searxng_returns, status, body):
    searxng_returns(status, body)
    with pytest.raises(tools.SearchUnavailable):
        asyncio.run(tools._search_searxng("q"))


def _engines(monkeypatch, **behaviour):
    async def make(name, result):
        if isinstance(result, Exception):
            raise result
        return result

    for name, result in behaviour.items():
        monkeypatch.setitem(tools.SEARCH_ENGINE_FUNCS, name, lambda q, n=name, r=result: make(n, r))


def test_failover_to_openrouter_when_searxng_fails(monkeypatch):
    _engines(monkeypatch, searxng=tools.SearchUnavailable("down"), openrouter="- result")
    out = asyncio.run(tools._run_web_search("q"))
    assert out == "[via openrouter (fallback; searxng: down)]\n- result"


def test_no_failover_when_disabled_and_error_when_all_fail(isolated_settings, monkeypatch):
    calls = []
    _engines(monkeypatch, searxng=tools.SearchUnavailable("down"), openrouter=RuntimeError("no credits"))
    original = tools.SEARCH_ENGINE_FUNCS["openrouter"]
    monkeypatch.setitem(tools.SEARCH_ENGINE_FUNCS, "openrouter", lambda q: calls.append(q) or original(q))

    monkeypatch.setattr(isolated_settings, "web_search_fallback", "none")
    with pytest.raises(tools.SearchUnavailable, match="searxng: down"):
        asyncio.run(tools._run_web_search("q"))
    assert calls == []

    monkeypatch.setattr(isolated_settings, "web_search_fallback", "openrouter")
    out = asyncio.run(tools.web_search.ainvoke({"query": "q"}))
    assert out.startswith("Error: web search failed") and "searxng: down; openrouter: no credits" in out
