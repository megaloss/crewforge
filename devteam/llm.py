from collections.abc import Callable

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI

from .config import settings

LLMFactory = Callable[[str, float], BaseChatModel]


class MissingAPIKeyError(RuntimeError):
    pass


def make_openrouter_llm(model: str, temperature: float = 0.2) -> BaseChatModel:
    if not settings.openrouter_api_key:
        raise MissingAPIKeyError(
            "OPENROUTER_API_KEY is not set. Add it to .env or export it in your shell."
        )
    return ChatOpenAI(
        model=model,
        api_key=settings.openrouter_api_key,
        base_url=settings.openrouter_base_url,
        temperature=temperature,
        timeout=settings.llm_timeout_sec,
        # The only retry layer for LLM calls (429/5xx/timeouts, with backoff).
        max_retries=settings.llm_max_retries,
        default_headers={
            "HTTP-Referer": "http://localhost:3000",
            "X-Title": "App Dev Multi-Agent Chat",
        },
    )
