from collections.abc import Iterator

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from crewforge.config import settings

# Distinctive phrase from each role prompt -> agent name (checked in order).
SKILL_MARKERS = {
    "Product/UX Designer": "designer",
    "System Architect": "system_architect",
    "full-stack Developer": "coder",
    "Code Reviewer": "code_reviewer",
    "Application Security Engineer": "cybersec",
    "Game Designer": "game_designer",
    "Game Architect": "game_architect",
    "Game Artist": "game_artist",
    "Game Security Engineer": "game_security",
    "Art Director": "art_reviewer",
    "Playtester": "playtester",
    "DevOps Engineer": "devops",
    "Platform/DevOps Architect": "devops_architect",
    "Kubernetes Engineer": "k8s_engineer",
    "Technical Writer": "tech_writer",
    "Release Manager": "release_manager",
    "Game Engine Architect": "engine_architect",
    "Level Designer": "level_designer",
    "Sound Designer": "sound_designer",
    "Narrative Designer": "narrative_designer",
    "Build and Release Engineer": "game_release",
    "Deployment Engineer": "deployer",
}


class ScriptedChatModel(BaseChatModel):
    """Replies from a per-agent script, picked by the system prompt."""

    scripts: dict[str, Iterator[AIMessage]]
    calls: list[tuple[str, list[BaseMessage]]] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _agent_for(self, messages: list[BaseMessage]) -> str:
        system = next((m.text for m in messages if isinstance(m, SystemMessage)), "")
        for marker, agent in SKILL_MARKERS.items():
            if marker in system:
                return agent
        return "supervisor"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        agent = self._agent_for(messages)
        self.calls.append((agent, list(messages)))
        reply = next(self.scripts[agent]).model_copy()
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.fixture
def scripted():
    """Returns a factory: scripted({agent: [AIMessage, ...]}) -> (llm_factory, model)."""

    def make(scripts: dict[str, list[AIMessage]]):
        model = ScriptedChatModel(scripts={k: iter(v) for k, v in scripts.items()}, calls=[])
        return (lambda name, temperature: model), model

    return make


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", tmp_path / "workspace")
    monkeypatch.setattr(settings, "db_path", tmp_path / "chat.sqlite")
    monkeypatch.setattr(settings, "sandbox_network", "ask")
    monkeypatch.setattr(settings, "web_search", "ask")
    monkeypatch.setattr(settings, "web_search_max_per_turn", 3)
    monkeypatch.setattr(settings, "web_search_engine", "searxng")
    monkeypatch.setattr(settings, "web_search_fallback", "openrouter")
    monkeypatch.setattr(settings, "searxng_manage", False)
    monkeypatch.setattr(settings, "verbose", False)
    monkeypatch.setattr(settings, "team", "app")
    monkeypatch.setattr(settings, "external_agent", "ask")
    monkeypatch.setattr(settings, "remote_exec", "ask")
    monkeypatch.setattr(settings, "remote_targets", {})
    monkeypatch.setattr(settings, "remote_audit_log", tmp_path / "remote_audit.log")
    return settings
