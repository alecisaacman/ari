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
    """git runs for real, in a throwaway repository; the test run is answered without running."""

    def __init__(self, *, tests_pass: bool = True) -> None:
        self.tests_pass = tests_pass
        self.calls: list[list[str]] = []

    def __call__(self, argv, *, cwd=None, timeout=600, env=None):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] != "git":
            return subprocess.CompletedProcess(argv, 0 if self.tests_pass else 1, "", "1 failed")
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)


class Agents:
    """Claude Code and Codex, answered from a script: `build`, `review` and `evaluate`
    answer either agent, `build_codex` and the like answer one. A build edits a file."""

    def __init__(self, on_review: Any = None, *, edits: bool = True, **answers: Any) -> None:
        self.answers = answers
        self.on_review = on_review
        self.edits = edits
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def kinds(self) -> list[str]:
        return [f"{worker} {self._kind(kwargs)}" for worker, kwargs in self.calls]

    @staticmethod
    def _kind(kwargs: dict[str, Any]) -> str:
        if not kwargs["review"]:
            return "build"
        return "evaluate" if "what ARI's own records show" in kwargs["prompt"] else "review"

    def __call__(self, worker: str, **kwargs: Any) -> WorkerRun:
        self.calls.append((worker, kwargs))
        kind = self._kind(kwargs)
        if kind == "review" and self.on_review is not None:
            self.on_review()
        answer = self.answers.get(f"{kind}_{worker}", self.answers.get(kind, {}))
        if "dies" in answer:
            raise RuntimeError(answer["dies"])
        if kind == "build" and self.edits and not answer.get("limit"):
            (Path(kwargs["worktree"]) / f"work-{len(self.calls)}.md").write_text(f"by {worker}\n", encoding="utf-8")
        return WorkerRun(
            worker=worker, mode="real", command=[worker], exit_code=answer.get("exit_code", 0), duration_ms=1,
            limit_message=answer.get("limit"), result=answer.get("result", {
                "status": "done", "summary": "Approve: it does what it says." if kind == "review" else "Built it.",
                "files_changed": [], "tests_run": [], "open_questions": [],
            }),
        )


LIMIT = {"limit": "You've hit your usage limit", "exit_code": 1}


def _verdict(verdict: str, *worse: str) -> dict[str, Any]:
    side = {"tests_passed": 10, "tests_failed": 0, "scenarios_met": 8, "ref": "x", "commit": "x"}
    return {"verdict": verdict, "old": side, "new": side, "worse": list(worse), "better": [], "answers_changed": []}


def _repo(tmp_path: Path) -> Path:
    """ARI's source as the builder sees it: a clone whose origin has a main branch."""
    origin, repo = tmp_path / "origin", tmp_path / "repo"
    origin.mkdir()
    for command in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "test@example.com"],
                    ["git", "config", "user.name", "Test"]):
        subprocess.run(command, cwd=origin, check=True)
    (origin / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=origin, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=origin, check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    for key, value in (("user.email", "test@example.com"), ("user.name", "Test")):
        subprocess.run(["git", "config", key, value], cwd=repo, check=True)
    return repo


def _loop(tmp_path: Path, agents: Agents, *, verdict=None, approved: bool = True, runs: int = 3,
          shell: Shell | None = None):
    factory = create_session_factory(create_engine(f"sqlite+pysqlite:///{tmp_path / 'ari.db'}"))
    builder = Builder(source=_repo(tmp_path), builds_dir=tmp_path / "builds", state_path=tmp_path / "builder.json",
                      run=shell or Shell(), uv="uv")
    build_id = None
    if approved:
        with factory() as session:
            build, _ = propose_build(session, title="Retry the night review", why="It failed twice.",
                                     brief="Retry once.", now=NOW - timedelta(days=1))
            decide_build(session, build.id, "approve", now=NOW - timedelta(hours=12))
            build_id = build.id
    settings = LoopSettings(home=tmp_path / "home", runs_per_agent=runs, conductor_db=tmp_path / "conductor.db")
    loop = Loop(factory, builder, settings, runner=agents,
                scorer=lambda repo, branch, home: verdict or _verdict("same"), clock=lambda: NOW)
    return loop, factory, build_id


def _later(loop: Loop, agents: Agents, *, hours: float = 24) -> Loop:
    """The same loop on a later run: another night, or a restart."""
    return Loop(loop.session_factory, loop.builder, loop.settings, runner=agents, scorer=loop.scorer,
                clock=lambda: NOW + timedelta(hours=hours))


def _tasks(loop: Loop) -> list[dict[str, Any]]:
    import sqlite3

    with sqlite3.connect(loop.settings.conductor_db) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("select * from ari_conductor_tasks order by created_at, rowid")]


def _row(factory, build_id) -> BuildProposalRow:
    with factory() as session:
        row = session.get(BuildProposalRow, build_id)
        session.expunge(row)
        return row


@pytest.fixture(autouse=True)
def _no_guarded(monkeypatch):
    monkeypatch.setattr(nightly, "guarded_changes", lambda worktree, base: [])
    # The conductor's own dated caps are tested with the conductor; here only the loop's count.
    monkeypatch.setenv("ARI_CONDUCTOR_CAPS_UNTIL", "never")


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


def test_both_agents_at_their_plan_limits_put_the_build_back_with_its_work_kept(tmp_path) -> None:
    agents = Agents(build=LIMIT)
    loop, factory, build_id = _loop(tmp_path, agents)

    night = loop.run()

    assert agents.kinds() == ["claude build", "codex build"]  # each asked once, neither twice
    assert _row(factory, build_id).status == APPROVED and "plan limits" in night.outcome
    assert [task["status"] for task in _tasks(loop)] == ["queued"]  # the conductor still holds it


def test_claude_at_its_limit_hands_the_build_to_codex_and_claude_reviews_it(tmp_path) -> None:
    agents = Agents(build_claude=LIMIT)
    loop, factory, build_id = _loop(tmp_path, agents)

    night = loop.run()

    # Codex continued from Claude Code's worktree. Claude Code, the only agent allowed to
    # review Codex's branch, is at its limit, so the build is held: built but not announced.
    assert agents.kinds() == ["claude build", "codex build"]
    assert "started by claude" in agents.calls[1][1]["prompt"]
    assert agents.calls[0][1]["worktree"] == agents.calls[1][1]["worktree"]
    assert night.error is None and "held" in night.outcome
    assert _row(factory, build_id).status == BUILDING
    with factory() as session:
        assert unannounced(session) == []

    reviewers = Agents()
    night = _later(loop, reviewers).run()

    assert reviewers.kinds() == ["claude review"]  # nothing is built again
    row = _row(factory, build_id)
    assert row.status == BUILT and night.step == "build"
    assert "Built by Codex" in row.result and "Claude Code review: Approve" in row.result
    assert "Scored same against main" in row.result
    build, review = _tasks(loop)
    assert (build["status"], build["built_by"], review["status"], review["route_worker"]) == (
        "done", "codex", "done", "claude")


def test_codex_at_its_limit_hands_the_build_back_to_claude_and_codex_reviews_it(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(build=LIMIT))
    loop.run()  # both limited; Codex was the last to hold the build

    agents = Agents(build_codex=LIMIT)
    night = _later(loop, agents).run()

    assert agents.kinds() == ["codex build", "claude build"]
    assert "started by codex" in agents.calls[1][1]["prompt"]
    assert "held" in night.outcome and _row(factory, build_id).status == BUILDING

    reviewers = Agents()
    _later(loop, reviewers, hours=48).run()

    assert reviewers.kinds() == ["codex review"]
    row = _row(factory, build_id)
    assert row.status == BUILT and "Codex review: Approve" in row.result
    assert len([task for task in _tasks(loop) if task["kind"] == "build"]) == 1  # one task, start to finish


def test_a_review_that_cannot_run_holds_the_build_one_night_then_lets_it_go_unreviewed(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(review=LIMIT))
    night = loop.run()
    assert _row(factory, build_id).status == BUILDING and "held" in night.outcome

    agents = Agents(review=LIMIT)
    _later(loop, agents).run()

    assert agents.kinds() == ["codex review"]  # never Claude Code, which built it
    row = _row(factory, build_id)
    assert row.status == BUILT and "Codex review: not run" in row.result
    assert [task["status"] for task in _tasks(loop)] == ["done", "dropped"]


def test_a_run_that_dies_mid_build_is_continued_not_started_again(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(build={"dies": "the Mac restarted"}))
    night = loop.run()
    assert night.error and _row(factory, build_id).status == BUILDING

    # A second run the same night: the dead run's lease still holds the task, so nothing starts.
    again = Agents()
    night = _later(loop, again, hours=1).run()
    assert again.calls == [] and "held by an earlier run" in night.outcome

    # The next night the lease has expired: the same task, in the same worktree, continues.
    agents = Agents()
    night = _later(loop, agents).run()
    assert agents.kinds() == ["claude build", "codex review"]
    assert _row(factory, build_id).status == BUILT
    assert len([task for task in _tasks(loop) if task["kind"] == "build"]) == 1


def test_a_second_run_while_the_first_is_mid_tick_touches_nothing(tmp_path) -> None:
    holder: dict[str, Any] = {}

    def second_run_starts() -> None:
        # While Codex reviews, launchd (or Alec) starts the loop again.
        other = Agents()
        night = _later(holder["loop"], other, hours=0).run()
        holder.update(calls=other.calls, outcome=night.outcome, status=_row(holder["factory"], holder["id"]).status)

    loop, factory, build_id = _loop(tmp_path, Agents(on_review=second_run_starts))
    holder.update(loop=loop, factory=factory, id=build_id)
    loop.run()

    assert holder["calls"] == [] and "held by an earlier run" in holder["outcome"]
    assert holder["status"] == BUILDING  # the second run left the row for the first to settle
    assert _row(factory, build_id).status == BUILT
    assert len([task for task in _tasks(loop) if task["kind"] == "build"]) == 1


def test_a_restart_after_the_build_settled_closes_the_task_and_builds_nothing(tmp_path, monkeypatch) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents())
    monkeypatch.setattr(Loop, "_close", lambda self, conductor, task_id, accepted: None)  # died before closing
    loop.run()
    monkeypatch.undo()
    assert _row(factory, build_id).status == BUILT and _tasks(loop)[0]["status"] == "built"

    agents = Agents()
    night = _later(loop, agents).run()

    assert agents.calls == [] and night.step == "wait"
    assert _tasks(loop)[0]["status"] == "done"


def test_codex_builds_under_its_own_sandbox_and_claude_under_the_worker_settings(tmp_path) -> None:
    from ari_core.modules.conductor.workers import codex_command

    agents = Agents(build_claude=LIMIT)
    loop, _, _ = _loop(tmp_path, agents)
    loop.run()
    assert all(kwargs["claude_settings"] == loop.settings.claude_settings for _, kwargs in agents.calls)
    command = codex_command("codex", worktree=tmp_path, review=False, schema_path=tmp_path / "s",
                            last_message_path=tmp_path / "m")
    assert command[command.index("--sandbox") + 1] == "workspace-write"
    assert "sandbox_workspace_write.network_access=false" in command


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
    (state / "runs.json").write_text(json.dumps({"night": loop._night_of(NOW), "runs": {"claude": 1, "codex": 1}}))
    night = loop.run()
    assert agents.calls == [] and "used tonight's runs" in night.outcome
    assert _row(factory, build_id).status == APPROVED


def test_an_agent_out_of_tonights_runs_leaves_the_build_to_the_other(tmp_path) -> None:
    agents = Agents()
    loop, factory, build_id = _loop(tmp_path, agents, runs=1)
    state = tmp_path / "home" / "state" / "loop"
    state.mkdir(parents=True)
    (state / "runs.json").write_text(json.dumps({"night": loop._night_of(NOW), "runs": {"claude": 1}}))
    loop.run()
    assert agents.kinds() == ["codex build"]  # and Claude Code, out of runs, can't review tonight
    assert _row(factory, build_id).status == BUILDING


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



# ----- Codex review of PR 12 ---------------------------------------------------------------


def test_ari_commits_the_agents_edits_before_checking_the_branch(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents())
    loop.run()
    row = _row(factory, build_id)
    message = subprocess.run(["git", "-C", str(loop.builder.source), "log", "-1", "--format=%B", row.branch],
                             capture_output=True, text=True, check=True).stdout
    assert "Retry the night review" in message and "Built it." in message and "Built-By: claude" in message
    assert row.status == BUILT


def test_an_agent_that_changed_nothing_leaves_the_build_stuck(tmp_path) -> None:
    loop, factory, build_id = _loop(tmp_path, Agents(edits=False))
    loop.run()
    row = _row(factory, build_id)
    assert row.status == STUCK and "changed nothing" in row.result
    assert _tasks(loop)[0]["status"] == "dropped"


def test_a_build_whose_tests_fail_is_stuck_and_never_reviewed(tmp_path) -> None:
    agents = Agents()
    loop, factory, build_id = _loop(tmp_path, agents, shell=Shell(tests_pass=False))
    loop.run()
    row = _row(factory, build_id)
    assert row.status == STUCK and "The tests fail" in row.result and agents.kinds() == ["claude build"]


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
