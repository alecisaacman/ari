"""The nightly self-improvement loop: build, review, score, or propose. No model, no API."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ari_core import nightly
from ari_core.builder import Builder, unannounced
from ari_core.builds import (
    APPROVED,
    BUILDING,
    BUILT,
    DECLINED,
    PROPOSED,
    STUCK,
    decide_build,
    propose_build,
)
from ari_core.modules.conductor.workers import WorkerRun
from ari_core.nightly import Loop, LoopSettings
from ari_core.watchdog import check_loop
from ari_memory import create_engine, create_session_factory
from ari_memory.tables import BuildProposalRow

NOW = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)  # 11 PM Pacific


class Shell:
    """git and the test run, answered without running anything."""

    def __init__(self, *, edits: bool = True) -> None:
        self.edits = edits
        self.calls: list[list[str]] = []

    def __call__(self, argv, *, cwd=None, timeout=600, env=None):
        argv = list(argv)
        self.calls.append(argv)
        if "rev-list" in argv:
            committed = any("commit" in call for call in self.calls)
            return subprocess.CompletedProcess(argv, 0, "1\n" if committed else "0\n", "")
        if "--cached" in argv:
            return subprocess.CompletedProcess(argv, 1 if self.edits else 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


class Agents:
    """Claude Code and Codex, answered from a script."""

    def __init__(self, on_review: Any = None, **answers: Any) -> None:
        self.answers = answers
        self.on_review = on_review
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, worker: str, **kwargs: Any) -> WorkerRun:
        self.calls.append((worker, kwargs))
        kind = "review" if kwargs["review"] and worker == "codex" else (
            "evaluate" if kwargs["review"] else "build")
        if kind == "review" and self.on_review is not None:
            self.on_review()
        answer = self.answers.get(kind, {})
        return WorkerRun(
            worker=worker, mode="real", command=[worker], exit_code=answer.get("exit_code", 0), duration_ms=1,
            limit_message=answer.get("limit"), result=answer.get("result", {
                "status": "done", "summary": "Approve: it does what it says." if kind == "review" else "Built it.",
                "files_changed": [], "tests_run": [], "open_questions": [],
            }),
        )


def _verdict(verdict: str, *worse: str) -> dict[str, Any]:
    side = {"tests_passed": 10, "tests_failed": 0, "scenarios_met": 8, "ref": "x", "commit": "x"}
    return {"verdict": verdict, "old": side, "new": side, "worse": list(worse), "better": [], "answers_changed": []}


def _loop(tmp_path: Path, agents: Agents, *, verdict=None, approved: bool = True, runs: int = 3,
          shell: Shell | None = None):
    factory = create_session_factory(create_engine(f"sqlite+pysqlite:///{tmp_path / 'ari.db'}"))
    builder = Builder(source=tmp_path / "repo", builds_dir=tmp_path / "builds", state_path=tmp_path / "builder.json",
                      run=shell or Shell(), uv="uv")
    build_id = None
    if approved:
        with factory() as session:
            build, _ = propose_build(session, title="Retry the night review", why="It failed twice.",
                                     brief="Retry once.", now=NOW - timedelta(days=1))
            decide_build(session, build.id, "approve", now=NOW - timedelta(hours=12))
            build_id = build.id
    settings = LoopSettings(home=tmp_path / "home", runs_per_agent=runs)
    loop = Loop(factory, builder, settings, runner=agents,
                scorer=lambda repo, branch, home: verdict or _verdict("same"), clock=lambda: NOW)
    return loop, factory, build_id


def _row(factory, build_id) -> BuildProposalRow:
    with factory() as session:
        row = session.get(BuildProposalRow, build_id)
        session.expunge(row)
        return row


@pytest.fixture(autouse=True)
def _no_guarded(monkeypatch):
    monkeypatch.setattr(nightly, "guarded_changes", lambda worktree, base: [])


def test_an_approved_build_is_built_reviewed_scored_and_waits_on_alec(tmp_path) -> None:
    agents = Agents()
    loop, factory, build_id = _loop(tmp_path, agents)

    night = loop.run()

    assert night.error is None and night.step == "build"
    row = _row(factory, build_id)
    assert row.status == BUILT
    assert "Approve: it does what it says." in row.result and "Scored same against main" in row.result
    assert [worker for worker, _ in agents.calls] == ["claude", "codex"]
    build, review = agents.calls[0][1], agents.calls[1][1]
    assert build["review"] is False and "Retry once." in build["prompt"] and build["claude_settings"]
    assert review["review"] is True and "Changes requested" in review["prompt"]
    with factory() as session:
        assert [r.id for r in unannounced(session)] == [build_id]  # the poller texts Alec once
    saved = json.loads((tmp_path / "home" / "state" / "loop" / "last-night.json").read_text())
    assert saved["runs"] == {"claude": 1, "codex": 1}


def test_a_build_that_scores_worse_is_dropped_and_never_shown(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(), verdict=_verdict("worse", "test now fails: t::a"))
    night = loop.run()
    row = _row(factory, build_id)
    assert row.status == DECLINED and "test now fails: t::a" in row.result
    assert "dropped" in night.outcome
    with factory() as session:
        assert unannounced(session) == []


def test_a_build_that_touches_guardrails_waits_unscored(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(nightly, "guarded_changes", lambda worktree, base: ["evals/replay/scenarios.json"])
    scored: list[str] = []
    loop, factory, build_id = _loop(tmp_path, Agents())
    loop.scorer = lambda repo, branch, home: scored.append(branch) or _verdict("same")
    loop.run()
    row = _row(factory, build_id)
    assert row.status == BUILT and "Not scored" in row.result and scored == []


def test_a_plan_limit_puts_the_build_back_for_the_next_night(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(build={"limit": "You've hit your usage limit", "exit_code": 1}))
    night = loop.run()
    assert _row(factory, build_id).status == APPROVED and "plan limit" in night.outcome


def test_codex_out_of_runs_still_leaves_a_built_branch_marked_unreviewed(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(review={"limit": "rate limit reached", "exit_code": 1}))
    loop.run()
    row = _row(factory, build_id)
    assert row.status == BUILT and "Codex review: not run" in row.result


def test_with_nothing_approved_it_proposes_one_build_from_the_records(tmp_path) -> None:
    proposal = {"title": "Retry failed reviews", "why": "Two reviews failed this week.", "brief": "Retry once."}
    agents = Agents(evaluate={"result": proposal})
    loop, factory, _ = _loop(tmp_path, agents, approved=False)

    night = loop.run()

    assert night.step == "evaluate" and night.error is None
    worker, call = agents.calls[0]
    assert worker == "claude" and call["review"] is True and "what ARI's own records show" in call["prompt"]
    with factory() as session:
        rows = session.query(BuildProposalRow).all()
        assert [(r.title, r.status) for r in rows] == [("Retry failed reviews", PROPOSED)]


def test_a_proposal_waiting_on_alec_means_nothing_runs(tmp_path) -> None:
    agents = Agents()
    loop, factory, _ = _loop(tmp_path, agents, approved=False)
    with factory() as session:
        propose_build(session, title="Waiting", why="-", brief="-", now=NOW)
    night = loop.run()
    assert night.step == "wait" and agents.calls == []


def test_runs_per_agent_hold_across_runs_in_one_night(tmp_path) -> None:
    agents = Agents()
    loop, factory, build_id = _loop(tmp_path, agents, runs=1)
    state = tmp_path / "home" / "state" / "loop"
    state.mkdir(parents=True)
    (state / "runs.json").write_text(json.dumps({"night": loop._night_of(NOW), "runs": {"claude": 1}}))
    night = loop.run()
    assert agents.calls == [] and "used tonight's runs" in night.outcome
    assert _row(factory, build_id).status == APPROVED


def test_a_failed_night_reaches_alec_through_the_watchdog(tmp_path) -> None:
    loop, factory, _ = _loop(tmp_path, Agents(evaluate={"result": {"summary": "no idea"}}), approved=False)
    night = loop.run()
    assert night.error and "didn't return a proposal" in night.error
    problems = check_loop(now=NOW, loop_on=True, home=tmp_path / "home")
    assert len(problems) == 1 and "failed" in problems[0].text
    assert check_loop(now=NOW, loop_on=False, home=tmp_path / "home") == []


def test_a_missed_night_reaches_alec_through_the_watchdog(tmp_path) -> None:
    loop, factory, _ = _loop(tmp_path, Agents(), approved=False)
    with factory() as session:
        propose_build(session, title="Waiting", why="-", brief="-", now=NOW)
    loop.run()
    assert check_loop(now=NOW + timedelta(hours=2), loop_on=True, home=tmp_path / "home") == []
    later = check_loop(now=NOW + timedelta(hours=30), loop_on=True, home=tmp_path / "home")
    assert len(later) == 1 and "hasn't run since" in later[0].text


def test_paused_means_nothing_runs(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(nightly, "is_paused", lambda: True)
    agents = Agents()
    loop, factory, build_id = _loop(tmp_path, agents)
    assert loop.run().step == "paused" and agents.calls == []


def test_the_loop_process_never_holds_an_api_key(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ARI_HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    import os

    assert nightly.main(["status"]) == 0
    assert "ANTHROPIC_API_KEY" not in os.environ and "OPENAI_API_KEY" not in os.environ


def test_the_loop_process_never_keeps_another_claude_login(tmp_path, monkeypatch) -> None:
    # A shell set up for API billing through CLAUDE_CONFIG_DIR must not pass it to the loop.
    monkeypatch.setenv("ARI_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "api-login"))
    import os

    assert nightly.main(["status"]) == 0
    assert "CLAUDE_CONFIG_DIR" not in os.environ


def test_a_night_that_cannot_start_is_recorded_and_reaches_alec(tmp_path, monkeypatch, capsys) -> None:
    # Found on a real run: the database wouldn't open, the loop died before writing its
    # record, and the watchdog went on reading the night before's.
    home = tmp_path / "home"
    monkeypatch.setenv("ARI_HOME", str(home))
    monkeypatch.setenv("ARI_AUTOBUILD", "1")
    monkeypatch.setenv("ARI_SOURCE_REPO", str(tmp_path / "repo"))

    def no_database():
        raise OSError("unable to open database file")

    monkeypatch.setattr("ari_core.builder._session_factory", no_database)

    assert nightly.main(["run"]) == 1

    saved = json.loads((home / "state" / "loop" / "last-night.json").read_text())
    assert "couldn't start" in saved["error"] and "unable to open database file" in saved["error"]
    problems = check_loop(now=datetime.now(tz=UTC), loop_on=True, home=home)
    assert len(problems) == 1 and "failed" in problems[0].text



# ----- Codex review of PR 12 ---------------------------------------------------------------


def test_ari_commits_the_agents_edits_before_checking_the_branch(tmp_path) -> None:
    shell = Shell()
    loop, factory, build_id = _loop(tmp_path, Agents(), shell=shell)
    loop.run()
    commit = next(call for call in shell.calls if "commit" in call)
    assert "Retry the night review" in commit[-1] and "Built it." in commit[-1]
    assert _row(factory, build_id).status == BUILT


def test_an_agent_that_changed_nothing_leaves_the_build_stuck(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(), shell=Shell(edits=False))
    loop.run()
    row = _row(factory, build_id)
    assert row.status == STUCK and "No commits" in row.result


def test_a_build_is_not_shippable_or_announced_until_review_and_score_are_in(tmp_path) -> None:
    seen: list[tuple[str, list]] = []
    holder: dict[str, Any] = {}

    def during_review() -> None:
        with holder["factory"]() as session:
            row = session.get(BuildProposalRow, holder["id"])
            seen.append((row.status, unannounced(session)))

    loop, factory, build_id = _loop(tmp_path, Agents(on_review=during_review))
    holder.update(factory=factory, id=build_id)
    loop.run()
    assert seen == [(BUILDING, [])]
    assert _row(factory, build_id).status == BUILT


def test_a_failed_build_run_is_stuck_even_if_its_work_passes(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(build={"exit_code": 1}))
    loop.run()
    row = _row(factory, build_id)
    assert row.status == STUCK and "kept on ari/build-" in row.result


def test_a_build_left_building_by_a_dead_run_is_built_the_next_night(tmp_path) -> None:
    agents = Agents()
    loop, factory, build_id = _loop(tmp_path, agents)
    with factory() as session:
        row = session.get(BuildProposalRow, build_id)
        row.status, row.built_at = BUILDING, NOW - timedelta(days=1)
        session.commit()
    night = loop.run()
    assert night.step == "build" and _row(factory, build_id).status == BUILT


def test_a_loop_that_never_runs_is_caught(tmp_path) -> None:
    home = tmp_path / "home"
    assert check_loop(now=NOW, loop_on=True, home=home) == []  # first seen now
    assert check_loop(now=NOW + timedelta(hours=20), loop_on=True, home=home) == []
    late = check_loop(now=NOW + timedelta(hours=27), loop_on=True, home=home)
    assert len(late) == 1 and "hasn't run once" in late[0].text


def test_the_nightly_loop_itself_is_a_guardrail() -> None:
    from ari_core.modules.conductor.conductor import PROTECTED_PATHS

    assert "services/ari-core/src/ari_core/nightly.py".startswith(PROTECTED_PATHS)
    assert "config/schemas/build_proposal.json".startswith(PROTECTED_PATHS)
