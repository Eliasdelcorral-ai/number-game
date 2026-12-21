"""Manual tool-use loop on the Messages API, with server-side web search and web fetch.

The loop owns every client tool call, so each claim goes through code-level checks before it is
stored. Server tools (web search, web fetch) run on Anthropic's side; their results come back in
the assistant content and are collected as evidence for the verifier.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

import anthropic

from ..config import settings

log = logging.getLogger(__name__)

MAX_ITERATIONS = 24

SERVER_TOOLS = [
    {"type": "web_search_20260318", "name": "web_search", "max_uses": 8},
    {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 12},
]


@dataclass
class ClientTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], str]

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "strict": True,
        }


@dataclass
class AgentRun:
    final_text: str = ""
    blocks: list[dict[str, Any]] = field(default_factory=list)  # every assistant block, as dicts
    stop_reason: str = ""
    error: str = ""
    model: str = ""
    usage: dict[str, int] = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "web_searches": 0})


class AgentUnavailable(RuntimeError):
    pass


def _client() -> anthropic.Anthropic:
    if not settings.has_claude:
        raise AgentUnavailable("ANTHROPIC_API_KEY is not set")
    return anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=3, timeout=300)


def run_agent(
    system: str,
    user: str,
    tools: list[ClientTool],
    *,
    effort: str = "medium",
    on_blocks: Callable[[list[dict[str, Any]]], None] | None = None,
    client: anthropic.Anthropic | None = None,
) -> AgentRun:
    """Run until Claude stops calling tools. `on_blocks` sees each assistant turn as it arrives,
    so evidence from web fetches is available before the tool handlers in that turn run."""
    client = client or _client()
    handlers = {t.name: t for t in tools}
    tool_defs = SERVER_TOOLS + [t.definition() for t in tools]
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    run = AgentRun(model=settings.model)
    container_id: str | None = None
    schema_retries = 0

    for _ in range(MAX_ITERATIONS):
        kwargs: dict[str, Any] = dict(
            model=settings.model,
            max_tokens=16000,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            tools=tool_defs,
            thinking={"type": "adaptive"},
            output_config={"effort": effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if container_id:
            kwargs["container"] = container_id
        try:
            response = client.beta.messages.create(**kwargs)
        except anthropic.APIStatusError as exc:
            run.error = f"Claude API error {exc.status_code}: {exc.message}"
            log.error(run.error)
            return run
        except anthropic.APIConnectionError as exc:
            run.error = f"Could not reach the Claude API: {exc}"
            return run

        u = response.usage
        run.usage["input_tokens"] += (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0)
        run.usage["output_tokens"] += u.output_tokens or 0
        stu = getattr(u, "server_tool_use", None)
        if stu is not None:
            run.usage["web_searches"] += getattr(stu, "web_search_requests", 0) or 0
        if getattr(response, "container", None) is not None:
            container_id = response.container.id
        run.model = response.model
        run.stop_reason = response.stop_reason or ""

        if response.stop_reason == "schema_enforcement_failed":
            # Discard this turn and run none of its tool calls; resending can succeed.
            schema_retries += 1
            if schema_retries > 2:
                run.error = "Claude could not produce valid tool input"
                return run
            continue

        block_dicts = [b.to_dict() for b in response.content]
        run.blocks.extend(block_dicts)
        if on_blocks:
            on_blocks(block_dicts)
        messages.append({"role": "assistant", "content": response.content})
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        if text:
            run.final_text = text

        if response.stop_reason == "pause_turn":
            continue
        if response.stop_reason == "end_turn":
            return run
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            run.error = "Claude declined this request" + (f" ({details.category})" if details and details.category else "")
            return run
        if response.stop_reason != "tool_use":
            run.error = f"Claude stopped early ({response.stop_reason})"
            return run

        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            tool = handlers.get(block.name)
            if tool is None:
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": f"Unknown tool {block.name}", "is_error": True})
                continue
            try:
                out = tool.handler(dict(block.input))
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
            except Exception as exc:  # report tool failures back to Claude instead of crashing the run
                log.exception("tool %s failed", block.name)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": f"Error: {exc}", "is_error": True})
        messages.append({"role": "user", "content": results})

    run.error = run.error or "Stopped after too many steps"
    return run


def to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)
