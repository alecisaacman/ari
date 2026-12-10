from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from ari_core import brain, brain_plan
from ari_core.brain_plan import PlanUnavailable
from ari_core.local_model import OFFLINE_NOTE, LocalModelUnavailable


def no_tools(name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    raise AssertionError("no tool expected")


def test_plan_is_the_default_provider(monkeypatch):
    monkeypatch.delenv("ARI_BRAIN_PROVIDER", raising=False)
    assert brain.brain_provider() == "plan"
    monkeypatch.setenv("ARI_BRAIN_PROVIDER", "api")
    assert brain.brain_provider() == "api"
    monkeypatch.setenv("ARI_BRAIN_PROVIDER", "nonsense")
    assert brain.brain_provider() == "plan"


def test_plan_reply_is_kept_as_plain_turns(monkeypatch):
    monkeypatch.delenv("ARI_BRAIN_PROVIDER", raising=False)
    seen: dict[str, Any] = {}

    def plan(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "Two loops are open."

    result = brain.respond_to_message(text="what's open?", history=[], dispatch_tool=no_tools, plan=plan)
    assert result.reply == "Two loops are open."
    assert seen["tools"] is brain.TOOLS and seen["deep"] is False
    assert [m["role"] for m in result.messages] == ["user", "assistant"]
    assert result.messages[1]["content"] == [{"type": "text", "text": "Two loops are open."}]


def test_plan_failure_falls_back_to_the_local_model(monkeypatch, tmp_path):
    monkeypatch.setattr(brain_plan, "TIMEOUT_SECONDS", 1)
    monkeypatch.setattr("ari_core.core.paths.LOGS_DIR", tmp_path)

    def plan(**kwargs: Any) -> str:
        raise PlanUnavailable("usage limit")

    result = brain.respond_to_message(
        text="hi", history=[], dispatch_tool=no_tools, plan=plan, offline=lambda text, history: "Here."
    )
    assert result.reply == "Here."
    assert "brain_offline" in (tmp_path / "ari-events.jsonl").read_text()


def test_both_down_says_which_failed(monkeypatch, tmp_path):
    monkeypatch.setattr("ari_core.core.paths.LOGS_DIR", tmp_path)

    def plan(**kwargs: Any) -> str:
        raise PlanUnavailable("not signed in")

    def offline(text: str, history: list[dict[str, Any]]) -> str:
        raise LocalModelUnavailable("connection refused")

    result = brain.respond_to_message(text="hi", history=[], dispatch_tool=no_tools, plan=plan, offline=offline)
    assert "not signed in" in result.reply and "connection refused" in result.reply
    assert "brain_down" in (tmp_path / "ari-events.jsonl").read_text()


def test_no_reply_sentinel_means_silence():
    result = brain.respond_to_message(
        text="ok", history=[], dispatch_tool=no_tools, provider="plan", plan=lambda **kwargs: "NO_REPLY"
    )
    assert result.reply is None


def test_deep_request_asks_for_more_effort():
    seen: dict[str, Any] = {}
    brain.respond_to_message(
        text="think: how should I prep?", history=[], dispatch_tool=no_tools, provider="plan",
        plan=lambda **kwargs: seen.update(kwargs) or "Plan.",
    )
    assert seen["deep"] is True


def test_respond_via_plan_runs_the_sdk_and_reads_the_result():
    class ResultMessage(SimpleNamespace):
        pass

    async def fake_query(*, prompt: str, options: Any):
        assert "Alec's new message" in prompt and "earlier" in prompt
        assert options.permission_mode == "dontAsk"
        assert options.tools == ["WebSearch"]
        assert "mcp__ari__get_open_loops" in options.allowed_tools
        assert options.env["ANTHROPIC_API_KEY"] == "" and options.env["ANTHROPIC_AUTH_TOKEN"] == ""
        yield ResultMessage(is_error=False, result=" Done. ")

    reply = brain_plan.respond_via_plan(
        text="now",
        history=[{"role": "user", "content": "earlier"}],
        dispatch_tool=no_tools,
        system="sys",
        tools=brain.TOOLS,
        mcp_servers=[],
        log_invocation=lambda *args: None,
        deep=False,
        query=fake_query,
    )
    assert reply == "Done."


def test_a_failed_session_is_plan_unavailable():
    class ResultMessage(SimpleNamespace):
        pass

    async def fake_query(*, prompt: str, options: Any):
        yield ResultMessage(is_error=True, result="You've hit your limit", errors=None, subtype="error")

    try:
        brain_plan.respond_via_plan(
            text="x", history=[], dispatch_tool=no_tools, system="s", tools=[], mcp_servers=[],
            log_invocation=lambda *args: None, deep=False, query=fake_query,
        )
    except PlanUnavailable as error:
        assert "hit your limit" in str(error)
    else:
        raise AssertionError("expected PlanUnavailable")


def test_ari_tools_run_through_dispatch_and_are_logged():
    import asyncio

    calls: list[tuple[str, dict[str, Any]]] = []
    logged: list[tuple[Any, ...]] = []
    spec = next(tool for tool in brain.TOOLS if tool["name"] == "get_open_loops")
    sdk_tool = brain_plan._as_mcp_tool(
        spec, lambda name, args: calls.append((name, args)) or {"loops": []}, lambda *args: logged.append(args)
    )
    result = asyncio.run(sdk_tool.handler({}))
    assert calls == [("get_open_loops", {})]
    assert result["content"][0]["text"] == "{'loops': []}" and result["is_error"] is False
    assert logged[0][2] == "get_open_loops"


def test_remote_mcp_servers_convert_to_claude_code_format():
    converted = brain_plan.remote_mcp_servers(
        [{"type": "url", "url": "https://x.example/mcp", "name": "notion", "authorization_token": "t"}, {"type": "url"}]
    )
    assert converted == {"notion": {"type": "http", "url": "https://x.example/mcp", "headers": {"Authorization": "Bearer t"}}}
    assert list(brain_plan.remote_mcp_servers([{"type": "url", "url": "https://y.example", "name": "ari"}])) == ["skill_ari"]


def test_offline_note_is_on_local_replies():
    from ari_core.local_model import offline_reply

    reply = offline_reply("hi", [{"role": "assistant", "content": [{"type": "text", "text": "Morning."}]}],
                          complete=lambda system, prompt: "Hello." if "ARI: Morning." in prompt else "?")
    assert reply.startswith("Hello.") and reply.endswith(OFFLINE_NOTE)


def _result_query(**fields: Any):
    class ResultMessage(SimpleNamespace):
        pass

    seen: dict[str, Any] = {}

    async def fake_query(*, prompt: str, options: Any):
        seen["options"] = options
        seen["prompt"] = prompt
        yield ResultMessage(is_error=False, **fields)

    return fake_query, seen


def test_complete_returns_structured_output_with_no_ari_tools():
    fake, seen = _result_query(result="", structured_output={"message": "Good day."})
    written = brain_plan.complete("sys", "facts", schema={"type": "object"}, effort="low", query=fake)
    assert written == {"message": "Good day."}
    options = seen["options"]
    assert options.tools == [] and options.mcp_servers == {}
    assert options.output_format == {"type": "json_schema", "schema": {"type": "object"}}
    assert options.env["ANTHROPIC_API_KEY"] == ""


def test_complete_without_the_schema_shape_is_unavailable():
    fake, _ = _result_query(result="prose", structured_output=None)
    try:
        brain_plan.complete("sys", "facts", schema={"type": "object"}, query=fake)
    except PlanUnavailable:
        pass
    else:
        raise AssertionError("expected PlanUnavailable")


def test_complete_with_web_search_allows_only_web_search():
    fake, seen = _result_query(result=" text ")
    assert brain_plan.complete("sys", "q", web_search=True, query=fake) == "text"
    assert seen["options"].tools == ["WebSearch"] and seen["options"].allowed_tools == ["WebSearch"]


def test_nightly_jobs_run_on_the_plan_by_default(monkeypatch):
    from ari_core import build_story, company_research, script_review, self_review

    monkeypatch.delenv("ARI_BRAIN_PROVIDER", raising=False)
    calls: list[dict[str, Any]] = []

    def fake_complete(system, prompt, **kwargs):
        calls.append(kwargs)
        return '{"summary": "ok", "findings": []}' if kwargs.get("web_search") else {"message": "m"}

    for module in (self_review, build_story, script_review):
        monkeypatch.setattr(module, "plan_complete", fake_complete)
        monkeypatch.setattr(module, "make_client", lambda: (_ for _ in ()).throw(AssertionError("API used")))
    monkeypatch.setattr(brain_plan, "complete", fake_complete)

    assert self_review.write_with_model("morning", {}) == ({"message": "m"}, None)
    assert build_story.write_with_model({"day": 3}) == ({"message": "m"}, None)
    assert script_review.write_with_model({"day": 3}) == ({"message": "m"}, None)
    research = company_research.research_company("Acme")
    assert research.summary == "ok" and research.call is None
    assert [bool(call.get("schema")) for call in calls] == [True, True, True, False]


def test_a_review_the_plan_cant_write_is_skipped_with_the_reason(monkeypatch):
    from ari_core import self_review

    reasons: list[str] = []

    def down(kind, facts):
        raise PlanUnavailable("usage limit")

    monkeypatch.setattr(self_review, "month_spend", lambda session, now: SimpleNamespace(exhausted=False))
    monkeypatch.setattr(self_review, "gather", lambda session, **kwargs: {})
    assert self_review.run_review(None, kind="morning", write=down, on_skip=reasons.append) is None
    assert "usage limit" in reasons[0]


def test_inherited_api_credentials_are_neutralized(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-live")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    env = brain_plan.plan_env()
    assert env["ANTHROPIC_API_KEY"] == "" and env["ANTHROPIC_AUTH_TOKEN"] == ""


def test_a_stalled_session_is_cancelled_at_the_deadline():
    import asyncio
    import time

    cancelled: list[bool] = []

    async def stalls(*, prompt: str, options: Any):
        try:
            await asyncio.sleep(5)
            yield None
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    started = time.monotonic()
    try:
        brain_plan.complete("s", "p", query=stalls, timeout=0.2)
    except PlanUnavailable as error:
        assert "within" in str(error)
    else:
        raise AssertionError("expected PlanUnavailable")
    assert time.monotonic() - started < 2
    time.sleep(0.1)
    assert cancelled == [True]


def test_plan_and_offline_replies_are_counted_for_loop_detection(monkeypatch, tmp_path):
    monkeypatch.setattr("ari_core.core.paths.LOGS_DIR", tmp_path)
    recorded: list[Any] = []

    def plan(**kwargs: Any) -> str:
        raise PlanUnavailable("down")

    brain.respond_to_message(
        text="hi", history=[], dispatch_tool=no_tools, provider="plan", plan=plan,
        offline=lambda text, history: "ok", record_call=lambda call, deep: recorded.append(call),
    )
    assert [call.model for call in recorded] == ["plan", "local"]
    assert all(call.cost_usd == 0 for call in recorded)


def test_web_search_and_remote_mcp_calls_are_audited():
    from ari_state import SkillKind

    class AssistantMessage(SimpleNamespace):
        pass

    class ResultMessage(SimpleNamespace):
        pass

    async def fake_query(*, prompt: str, options: Any):
        yield AssistantMessage(content=[
            SimpleNamespace(name="WebSearch", input={"query": "acme layoffs"}),
            SimpleNamespace(name="mcp__notion__search", input={"q": "x"}),
            SimpleNamespace(name="mcp__ari__get_open_loops", input={}),
            SimpleNamespace(text="thinking aloud"),
        ])
        yield ResultMessage(is_error=False, result="Done.")

    logged: list[tuple[Any, ...]] = []
    brain_plan.respond_via_plan(
        text="x", history=[], dispatch_tool=no_tools, system="s", tools=[], mcp_servers=[],
        log_invocation=lambda *args: logged.append(args), deep=False, query=fake_query,
    )
    assert [(row[0], row[1], row[2]) for row in logged] == [
        (SkillKind.WEB_SEARCH, "web_search", "WebSearch"),
        (SkillKind.MCP, "notion", "mcp__notion__search"),
    ]


def test_the_api_budget_never_blocks_the_plan(monkeypatch):
    from ari_core import brain_usage

    monkeypatch.setattr(brain_usage, "month_spend", lambda session, now=None: SimpleNamespace(exhausted=True))
    monkeypatch.delenv("ARI_BRAIN_PROVIDER", raising=False)
    assert brain_usage.api_budget_blocks(None) is False
    monkeypatch.setenv("ARI_BRAIN_PROVIDER", "api")
    assert brain_usage.api_budget_blocks(None) is True
