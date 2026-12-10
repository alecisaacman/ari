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
BACKSTOP_SECONDS = 15.0
# The SDK merges ARI's own environment under options.env, so leaving the API key out
# isn't enough: it is set empty, which Claude Code treats as no key, and the plan login
# is used. ARI loads the key from ari.env for the API provider only.
NO_API_CREDENTIALS = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}
# Alec's registered MCP servers can't take the name of ARI's own tool server.
REMOTE_PREFIX = "skill_"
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
    result = _run_with_deadline(run, prompt, options, timeout, on_message=_auditor(log_invocation))
    return (getattr(result, "result", None) or "").strip()


def _auditor(log_invocation: Callable[..., None]) -> Callable[[Any], None]:
    """Logs the tools that don't run through ARI's own handlers: WebSearch and remote MCP.

    ARI's tools are logged by their handlers with their results. These run inside Claude
    Code, so ARI sees the call and logs what was asked, the same audit row the API path
    writes for server-side web search and MCP tools."""

    def audit(message: Any) -> None:
        for block in getattr(message, "content", None) or []:
            name = getattr(block, "name", None)
            if not isinstance(name, str) or not hasattr(block, "input"):
                continue
            if name in {"WebSearch", "web_search"}:
                kind, skill = SkillKind.WEB_SEARCH, "web_search"
            elif name.startswith("mcp__") and not name.startswith(f"mcp__{SERVER_NAME}__"):
                kind, skill = SkillKind.MCP, name.split("__")[1]
            else:
                continue
            payload = {"input": getattr(block, "input", None)}
            log_invocation(kind, skill, name, f"{kind.value}:{name}", payload, False)

    return audit


def _run_with_deadline(
    run: Callable[..., Any], prompt: str, options: Any, timeout: float, on_message: Callable[[Any], None] | None = None
) -> Any:
    """The session's ResultMessage, or PlanUnavailable. A stalled session is cancelled.

    The deadline is enforced inside the session's own event loop, so cancelling it
    closes the SDK's stream and its Claude subprocess; the caller never waits on a
    stuck worker. The outer wait is only a backstop.
    """

    async def bounded() -> Any:
        return await asyncio.wait_for(_collect_result(run, prompt, options, on_message), timeout)

    # A fresh event loop on its own thread, so this works from sync and async callers.
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(asyncio.run, bounded())
    try:
        return future.result(timeout=timeout + BACKSTOP_SECONDS)
    except (TimeoutError, FutureTimeout) as error:
        raise PlanUnavailable(f"no answer within {int(timeout)} seconds") from error
    except PlanUnavailable:
        raise
    except Exception as error:  # CLI missing, not signed in, process died
        raise PlanUnavailable(f"{type(error).__name__}: {error}") from error
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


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
        env=plan_env(),
        cli_path=os.environ.get("ARI_CLAUDE") or None,
        output_format={"type": "json_schema", "schema": schema} if schema else None,
    )
    run = query or _sdk_query()
    result = _run_with_deadline(run, prompt, options, timeout)
    if schema is None:
        return (getattr(result, "result", None) or "").strip()
    structured = getattr(result, "structured_output", None)
    if not isinstance(structured, dict):
        raise PlanUnavailable("the plan's answer didn't fit the expected shape")
    return structured


def _sdk_query() -> Callable[..., Any]:
    from claude_agent_sdk import query

    return query


async def _collect_result(
    run: Callable[..., Any], prompt: str, options: Any, on_message: Callable[[Any], None] | None = None
) -> Any:
    result = None
    async for message in run(prompt=prompt, options=options):
        if on_message is not None and type(message).__name__ == "AssistantMessage":
            on_message(message)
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
        env=plan_env(),
        cli_path=os.environ.get("ARI_CLAUDE") or None,
    )


def plan_env() -> dict[str, str]:
    """The plan session's environment: Alec's login, with API credentials neutralized."""
    return {**claude_env(), **NO_API_CREDENTIALS}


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
        name = str(server["name"])
        converted[name if name != SERVER_NAME else f"{REMOTE_PREFIX}{name}"] = entry
    return converted
