"""The demos ARI runs of its own features, one per shipped feature that has a face.

Each demo runs real code with real models on Alec's Mac. Only what the demo is about is
turned off on purpose, and only for the demo. Raise a demo's version when what it shows
changes; the next night runs it again.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ari_core.modules.self_documentation.demos import Demo, Recorder, StepResult

ASK = "What's on my plate today?"
DOWN_FOR_DEMO = "turned off for this demo"

Respond = Callable[..., Any]


def _dry_run_tools() -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """ARI's real tools on its real records, with every change only described, not made."""
    from ari_memory import DatabaseSettings, create_engine, create_session_factory

    from ari_core.brain import make_tool_dispatcher

    factory = create_session_factory(create_engine(DatabaseSettings().database_url))
    return make_tool_dispatcher(factory, save_for_later=lambda url, note: None, dry_run=True)


def answers_when_claude_is_down(
    recorder: Recorder,
    *,
    respond: Respond | None = None,
    tools: Callable[[], Callable[[str, dict[str, Any]], dict[str, Any]]] = _dry_run_tools,
) -> list[StepResult]:
    """Ask ARI the same thing three times: on the plan, with the plan off, with both off."""
    from ari_core.brain import respond_to_message
    from ari_core.brain_plan import PlanUnavailable
    from ari_core.local_model import OFFLINE_NOTE, LocalModelUnavailable
    from ari_core.self_record import muted

    ask = respond or respond_to_message
    dispatch = tools()

    def plan_off(**kwargs: Any) -> str:
        raise PlanUnavailable(DOWN_FOR_DEMO)

    def local_off(text: str, history: list[dict[str, Any]]) -> str:
        raise LocalModelUnavailable(DOWN_FOR_DEMO)

    steps: list[StepResult] = []

    recorder.say("\n# 1. Claude on Alec's plan is up")
    recorder.say(f"Alec: {ASK}")
    reply = ask(text=ASK, history=[], dispatch_tool=dispatch, provider="plan").reply or ""
    recorder.say(f"ARI: {reply}")
    fine = bool(reply.strip()) and OFFLINE_NOTE not in reply and "couldn't answer" not in reply
    steps.append(StepResult("plan answers", reply, fine, "" if fine else "the plan didn't give a normal answer"))

    recorder.say("\n# 2. Claude is down; ARI's local model is up")
    recorder.say(f"Alec: {ASK}")
    with muted():
        reply = ask(text=ASK, history=[], dispatch_tool=dispatch, provider="plan", plan=plan_off).reply or ""
    recorder.say(f"ARI: {reply}")
    fine = reply.rstrip().endswith(OFFLINE_NOTE) and len(reply) > len(OFFLINE_NOTE) + 2
    steps.append(StepResult(
        "local model covers", reply, fine, "" if fine else "the local model didn't answer, or didn't say it was offline"
    ))

    recorder.say("\n# 3. Claude and the local model are both down")
    recorder.say(f"Alec: {ASK}")
    with muted():
        reply = ask(
            text=ASK, history=[], dispatch_tool=dispatch, provider="plan", plan=plan_off, offline=local_off
        ).reply or ""
    recorder.say(f"ARI: {reply}")
    fine = "couldn't answer" in reply and DOWN_FOR_DEMO in reply
    steps.append(StepResult("says what failed", reply, fine, "" if fine else "ARI didn't say which part failed"))
    return steps


CATALOG: list[Demo] = [
    Demo(
        id="answers-when-claude-is-down",
        version=1,
        title="ARI keeps answering when Claude is down",
        feature=(
            "ARI's brain runs on Alec's Claude plan. When the plan can't answer, a small model "
            "on his Mac replies and says it's offline. When both are down, ARI says which failed."
        ),
        run=answers_when_claude_is_down,
    ),
]
