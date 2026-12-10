"""ARI's brain on Alec's Claude plan, through the Claude Agent SDK.

The same brain as `ari_core.brain` (system prompt, tools, approvals), run by Claude
Code under Alec's plan login instead of the Anthropic API, so texting ARI spends no API
key. ARI's tools are offered as an in-process MCP server whose handlers call the same
`dispatch_tool`, so every read, write and proposal still goes through ARI's own code
and its approval path. Claude Code's own tools are off apart from WebSearch.

The API key is stripped from the session's environment (`builder.claude_env`), the
same rule the builder follows, so a plan session can never bill API credits.

Anything that stops the plan answering (not signed in, a usage limit, the CLI missing,
a timeout) raises PlanUnavailable, and `brain.respond_to_message` falls back to the
local model, then to a plain text saying what failed.
"""
from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from ari_state import SkillKind

from ari_core.builder import claude_env
from ari_core.local_model import render_transcript

SERVER_NAME = "ari"
HISTORY_MESSAGES = 20
TIMEOUT_SECONDS = 180.0
MAX_TURNS = 14
ONE_SHOT_TIMEOUT_SECONDS = 300.0
ONE_SHOT_MAX_TURNS = 8
DEFAULT_MODEL = "sonnet"
PLAN_ADDENDUM = """

You are running inside Claude Code on Alec's plan. ARI's tools are the mcp__ari__ tools; \
use them exactly as described. WebSearch is your only other tool. The conversation so far \
is given as a transcript before Alec's new message."""


class PlanUnavailable(RuntimeError):
    """Claude on Alec's plan didn't answer."""


def respond_via_plan(
    *,
    text: str,
    history: list[dict[str, Any]],
    dispatch_tool: Callable[[str, dict[str, Any]], dict[str, Any]],
    system: str,
    tools: list[dict[str, Any]],
    mcp_servers: list[dict[str, Any]],
    log_invocation: Callable[..., None],
    deep: bool,
    query: Callable[..., Any] | None = None,
    timeout: float = TIMEOUT_SECONDS,
) -> str:
    """The plan's final reply text to one message, or PlanUnavailable."""
    prompt = _prompt(text, history)
    options = _options(system, tools, mcp_servers, dispatch_tool, log_invocation, deep)
    run = query or _sdk_query()
    with ThreadPoolExecutor(max_workers=1) as pool:
        # A fresh event loop on its own thread, so this works from sync and async callers.
        future = pool.submit(asyncio.run, _collect(run, prompt, options))
        try:
            return future.result(timeout=timeout)
        except FutureTimeout as error:
            raise PlanUnavailable(f"no answer within {int(timeout)} seconds") from error
        except PlanUnavailable:
            raise
        except Exception as error:  # CLI missing, not signed in, process died
            raise PlanUnavailable(f"{type(error).__name__}: {error}") from error


def complete(
    system: str,
    prompt: str,
    *,
    schema: dict[str, Any] | None = None,
    model: str | None = None,
    effort: str = "medium",
    web_search: bool = False,
    query: Callable[..., Any] | None = None,
    timeout: float = ONE_SHOT_TIMEOUT_SECONDS,
) -> Any:
    """One answer from Claude on Alec's plan, with no ARI tools: text, or a dict matching schema.

    For ARI's writing jobs (reviews, the build story, script review, research). Raises
    PlanUnavailable when the plan can't answer or the answer doesn't fit the schema.
    """
    from claude_agent_sdk import ClaudeAgentOptions

    tools = ["WebSearch"] if web_search else []
    options = ClaudeAgentOptions(
        system_prompt=system,
        tools=tools,
        allowed_tools=list(tools),
        permission_mode="dontAsk",
        mcp_servers={},
        strict_mcp_config=True,
        setting_sources=[],
        model=model or os.environ.get("ARI_PLAN_MODEL") or DEFAULT_MODEL,
        effort=effort,
        max_turns=ONE_SHOT_MAX_TURNS if web_search else 3,
        env=claude_env(),
        cli_path=os.environ.get("ARI_CLAUDE") or None,
        output_format={"type": "json_schema", "schema": schema} if schema else None,
    )
    run = query or _sdk_query()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(asyncio.run, _collect_result(run, prompt, options))
        try:
            result = future.result(timeout=timeout)
        except FutureTimeout as error:
            raise PlanUnavailable(f"no answer within {int(timeout)} seconds") from error
        except PlanUnavailable:
            raise
        except Exception as error:
            raise PlanUnavailable(f"{type(error).__name__}: {error}") from error
    if schema is None:
        return (getattr(result, "result", None) or "").strip()
    structured = getattr(result, "structured_output", None)
    if not isinstance(structured, dict):
        raise PlanUnavailable("the plan's answer didn't fit the expected shape")
    return structured


def _sdk_query() -> Callable[..., Any]:
    from claude_agent_sdk import query

    return query


async def _collect(run: Callable[..., Any], prompt: str, options: Any) -> str:
    result = await _collect_result(run, prompt, options)
    return (getattr(result, "result", None) or "").strip()


async def _collect_result(run: Callable[..., Any], prompt: str, options: Any) -> Any:
    result = None
    async for message in run(prompt=prompt, options=options):
        if type(message).__name__ == "ResultMessage":
            result = message
    if result is None:
        raise PlanUnavailable("the session ended without a result")
    if getattr(result, "is_error", False):
        detail = getattr(result, "result", None) or getattr(result, "errors", None) or getattr(result, "subtype", "")
        raise PlanUnavailable(f"the plan session failed: {detail}")
    return result


def _prompt(text: str, history: list[dict[str, Any]]) -> str:
    transcript = render_transcript(history[-HISTORY_MESSAGES:])
    if not transcript:
        return text
    return f"Conversation so far:\n{transcript}\n\nAlec's new message:\n{text}"


def _options(
    system: str,
    tools: list[dict[str, Any]],
    mcp_servers: list[dict[str, Any]],
    dispatch_tool: Callable[[str, dict[str, Any]], dict[str, Any]],
    log_invocation: Callable[..., None],
    deep: bool,
) -> Any:
    from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server

    ari_tools = [_as_mcp_tool(spec, dispatch_tool, log_invocation) for spec in tools if "input_schema" in spec]
    servers: dict[str, Any] = {SERVER_NAME: create_sdk_mcp_server(name=SERVER_NAME, tools=ari_tools)}
    servers.update(remote_mcp_servers(mcp_servers))
    allowed = [f"mcp__{SERVER_NAME}__{spec['name']}" for spec in tools if "input_schema" in spec]
    allowed += [f"mcp__{name}" for name in servers if name != SERVER_NAME]
    allowed.append("WebSearch")
    return ClaudeAgentOptions(
        system_prompt=system + PLAN_ADDENDUM,
        tools=["WebSearch"],  # Claude Code's own tools: only web search
        allowed_tools=allowed,
        permission_mode="dontAsk",  # anything not listed is refused, never asked about
        mcp_servers=servers,
        strict_mcp_config=True,
        setting_sources=[],  # none of Alec's Claude Code settings, hooks or CLAUDE.md files
        model=os.environ.get("ARI_PLAN_MODEL") or DEFAULT_MODEL,
        effort="high" if deep else "medium",
        max_turns=MAX_TURNS,
        env=claude_env(),
        cli_path=os.environ.get("ARI_CLAUDE") or None,
    )


def _as_mcp_tool(
    spec: dict[str, Any],
    dispatch_tool: Callable[[str, dict[str, Any]], dict[str, Any]],
    log_invocation: Callable[..., None],
) -> Any:
    from claude_agent_sdk import tool

    name = spec["name"]

    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        result = dispatch_tool(name, dict(args or {}))
        failed = isinstance(result, dict) and "error" in result
        log_invocation(
            SkillKind.CUSTOM_TOOL, "ari.brain", name, f"custom_tool:{name}", {"input": args, "result": result}, failed
        )
        return {"content": [{"type": "text", "text": str(result)}], "is_error": failed}

    return tool(name, spec.get("description", ""), spec["input_schema"])(handler)


def remote_mcp_servers(servers: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Alec's registered MCP servers, in Claude Code's format instead of the API's."""
    converted: dict[str, dict[str, Any]] = {}
    for server in servers:
        if server.get("type") != "url" or not server.get("url") or not server.get("name"):
            continue
        entry: dict[str, Any] = {"type": "http", "url": server["url"]}
        if server.get("authorization_token"):
            entry["headers"] = {"Authorization": f"Bearer {server['authorization_token']}"}
        converted[server["name"]] = entry
    return converted
