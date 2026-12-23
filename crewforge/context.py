"""Build the per-agent view of the shared team conversation."""

from collections.abc import Sequence

from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, HumanMessage, trim_messages

CONTINUE_PROMPT = "[SUPERVISOR]: Continue with your part of the task."


def speaker_label(msg: BaseMessage) -> str:
    if msg.type == "human":
        return "USER"
    return (msg.name or "assistant").upper()


def render_for_agent(
    messages: Sequence[AnyMessage], agent_name: str, max_tokens: int
) -> list[BaseMessage]:
    """Return a text-only, trimmed history from `agent_name`'s point of view.

    - The agent's own replies stay as AI messages; everyone else (user and other
      agents) becomes a labeled human message, so the model can tell speakers apart.
    - Tool calls/results and empty messages are dropped (they are private to the agent
      that made them), which also prevents dangling tool calls from older threads.
    - Consecutive messages of the same role are merged; some providers reject them.
    - The result always ends with a human message.
    """
    rendered: list[BaseMessage] = []
    for msg in messages:
        if msg.type not in {"human", "ai"}:
            continue
        text = msg.text.strip()
        if not text:
            continue
        own = msg.type == "ai" and msg.name == agent_name
        cls = AIMessage if own else HumanMessage
        content = text if own else f"[{speaker_label(msg)}]:\n{text}"
        if rendered and isinstance(rendered[-1], cls):
            rendered[-1] = cls(content=f"{rendered[-1].content}\n\n{content}")
        else:
            rendered.append(cls(content=content))

    trimmed = trim_messages(
        rendered,
        max_tokens=max_tokens,
        token_counter="approximate",
        strategy="last",
        start_on="human",
    )
    if not trimmed and rendered:
        # A single oversized message: keep its tail rather than sending nothing.
        last = rendered[-1]
        budget = max_tokens * 4
        trimmed = [type(last)(content="[...truncated...]\n" + str(last.content)[-budget:])]

    if not trimmed or not isinstance(trimmed[-1], HumanMessage):
        trimmed.append(HumanMessage(content=CONTINUE_PROMPT))
    return trimmed


def router_transcript(messages: Sequence[AnyMessage], limit: int, max_chars: int = 1500) -> str:
    """Labeled transcript of the last `limit` text messages, for the routing LLM."""
    lines = []
    for msg in messages:
        if msg.type not in {"human", "ai"}:
            continue
        text = msg.text.strip()
        if not text:
            continue
        if len(text) > max_chars:
            text = text[:max_chars] + " [...]"
        lines.append(f"{speaker_label(msg)}: {text}")
    return "\n\n".join(lines[-limit:])
