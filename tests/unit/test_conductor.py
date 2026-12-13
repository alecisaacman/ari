"""ARI as conductor: routing, duplicates, file claims, caps, limit handoff and pause.

Agents here are the stub worker (ari_core.modules.conductor.stub_worker), which prints
what `claude -p` and `codex exec` print, so these tests spend nothing.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ari_core.core import pause as pause_module
from ari_core.modules.conductor import Conductor, ConductorError, route
from ari_core.modules.conductor.config import ConductorConfig
from ari_core.modules.conductor.workers import (
    BareModeRefused,
    WorkerRun,
    claude_command,
    codex_command,
    guard_command,
    plan_env,
    run_worker,
)
from ari_core.modules.execution.session import ExecutionSessionManager

AVAILABLE = {"claude": True, "codex": True}


@pytest.fixture(autouse=True)
def _never_left_paused():
    pause_module.resume()
    yield
    pause_module.resume()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    for command in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(command, cwd=path, check=True)
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _conductor(tmp_path: Path, repo: Path, monkeypatch, **env: str) -> Conductor:
    for key in ("ARI_CONDUCTOR_STUB_LIMIT", "ARI_CONDUCTOR_STUB_SLEEP"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    config = ConductorConfig.from_env(
        {
            "ARI_HOME": str(tmp_path / "home"),
            "ARI_CONDUCTOR_REPO": str(repo),
            "ARI_CONDUCTOR_WORKERS": "stub",
            **env,
        }
    )
    return Conductor(tmp_path / "ari.db", config=config)


# ----- routing ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("objective", "paths", "worker", "rule"),
    [
        ("Refresh docs/status/next-step.md to match main", [], "claude", 4),
        ("Add tests for core/pause.py", [], "codex", 5),
        ("Fix the failing watchdog script", [], "codex", 5),
        ("Tidy things up", ["docs/roadmap.md"], "claude", 4),
        ("Tidy things up", ["services/x.py"], "codex", 5),
    ],
)
def test_routing_rules(objective, paths, worker, rule) -> None:
    chosen = route(objective=objective, kind="build", target_paths=paths, named_worker=None,
                   available=AVAILABLE, recent_attempts={})
    assert (chosen.worker, chosen.rule) == (worker, rule)


def test_named_agent_wins_and_waits_when_it_cannot_run() -> None:
    assert route(objective="Write docs", kind="build", target_paths=[], named_worker="codex",
                 available=AVAILABLE, recent_attempts={}).worker == "codex"
    waiting = route(objective="Write docs", kind="build", target_paths=[], named_worker="codex",
                    available={"claude": True, "codex": False}, recent_attempts={})
    assert waiting.worker is None and waiting.rule == 1


def test_limited_agent_sends_work_to_the_other() -> None:
    chosen = route(objective="Write docs", kind="build", target_paths=[], named_worker=None,
                   available={"claude": False, "codex": True}, recent_attempts={})
    assert (chosen.worker, chosen.rule) == ("codex", 2)


def test_review_goes_to_the_agent_that_did_not_build_it() -> None:
    chosen = route(objective="Review: x", kind="review", target_paths=[], named_worker=None,
                   available=AVAILABLE, recent_attempts={}, built_by="claude")
    assert (chosen.worker, chosen.rule) == ("codex", 3)
    waits = route(objective="Review: x", kind="review", target_paths=[], named_worker=None,
                  available={"claude": True, "codex": False}, recent_attempts={}, built_by="claude")
    assert waits.worker is None


def test_no_rule_fits_picks_the_less_used_agent() -> None:
    chosen = route(objective="Tidy things up", kind="build", target_paths=[], named_worker=None,
                   available=AVAILABLE, recent_attempts={"claude": 1, "codex": 3})
    assert (chosen.worker, chosen.rule) == ("claude", 6)


# ----- plan billing only ----------------------------------------------------------------


def test_agents_never_get_api_keys() -> None:
    env = plan_env({
        "ANTHROPIC_API_KEY": "a", "ANTHROPIC_AUTH_TOKEN": "b", "OPENAI_API_KEY": "c",
        "CODEX_API_KEY": "d", "PATH": "/usr/bin", "HOME": "/h",
    })
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY"} & set(env)
    assert env["HOME"] == "/h"


def test_bare_mode_is_refused(tmp_path: Path) -> None:
    command = claude_command("claude", "hi", review=False, schema=None)
    assert "--bare" not in command and "-p" in command
    with pytest.raises(BareModeRefused):
        guard_command(["claude", "--bare", "-p", "hi"])
    codex = codex_command("codex", worktree=tmp_path, review=True,
                          schema_path=tmp_path / "s.json", last_message_path=tmp_path / "m")
    assert codex[:2] == ["codex", "exec"] and "read-only" in codex


# ----- intake -------------------------------------------------------------------------


def test_the_same_job_twice_returns_the_open_task(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    first = conductor.add("Refresh docs/status/next-step.md to match main")
    again = conductor.add("  refresh docs/status/next-step.md   to match main ")
    assert first["duplicate"] is False and again["duplicate"] is True
    assert again["task"]["task_id"] == first["task"]["task_id"]
    other = conductor.add("Add tests for core/pause.py")
    assert other["task"]["task_id"] != first["task"]["task_id"]


# ----- the loop -----------------------------------------------------------------------


def test_two_agents_work_at_once_in_their_own_worktrees(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    docs = conductor.add("Refresh docs/status/next-step.md", paths=["docs/status"])["task"]
    tests = conductor.add("Add tests for core/pause.py", paths=["tests/unit"])["task"]

    outcomes = {o.task_id: o for o in conductor.tick()}

    assert outcomes[docs["task_id"]].status == "built" and outcomes[docs["task_id"]].worker == "claude"
    assert outcomes[tests["task_id"]].status == "built" and outcomes[tests["task_id"]].worker == "codex"
    status = {task["task_id"]: task for task in conductor.status()["tasks"]}
    for task_id in (docs["task_id"], tests["task_id"]):
        branch = status[task_id]["branch"]
        log = subprocess.run(["git", "log", "--format=%B", "-1", branch], cwd=repo,
                             capture_output=True, text=True, check=True).stdout
        assert "ARI conductor" in log
    assert status[docs["task_id"]]["worktree"] != status[tests["task_id"]]["worktree"]

    usage = conductor.usage()
    assert usage["totals"]["claude (stub)"]["output_tokens"] == 200
    assert usage["totals"]["codex (stub)"]["input_tokens"] == 1200
    lines = conductor.config.usage_log.read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["status"] == "ok"

    ledger_task = conductor.ledger.get_task(docs["task_id"])
    assert ledger_task["lifecycle_state"] == "succeeded"


def test_overlapping_files_wait_for_the_first_task(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    first = conductor.add("codex: Fix docs build", paths=["docs"])["task"]
    second = conductor.add("claude: Rewrite docs/roadmap.md", paths=["docs/roadmap.md"])["task"]
    outcomes = {o.task_id: o for o in conductor.tick()}
    assert outcomes[first["task_id"]].status == "built"
    assert outcomes[second["task_id"]].status == "waiting"
    assert first["task_id"] in outcomes[second["task_id"]].message


def test_nothing_new_starts_while_a_branch_waits_on_alec(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    built = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    conductor.tick()
    later = conductor.add("Refresh docs/b.md", paths=["docs/b.md"])["task"]
    outcomes = {o.task_id: o for o in conductor.tick()}
    assert outcomes[later["task_id"]].status == "waiting"
    conductor.done(built["task_id"])
    outcomes = {o.task_id: o for o in conductor.tick()}
    assert outcomes[later["task_id"]].status == "built"


def test_review_by_the_other_agent_once(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    built = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    conductor.tick()
    review = conductor.review(built["task_id"])
    outcomes = {o.task_id: o for o in conductor.tick()}
    assert outcomes[review["task_id"]].status == "reviewed"
    assert outcomes[review["task_id"]].worker == "codex"
    with pytest.raises(ConductorError, match="one review"):
        conductor.review(built["task_id"])


def test_a_plan_limit_hands_the_task_to_the_other_agent(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch, ARI_CONDUCTOR_STUB_LIMIT="claude")
    task = conductor.add("Refresh docs/status/next-step.md", paths=["docs/status"])["task"]

    outcomes = conductor.tick()

    assert [o.status for o in outcomes if o.task_id == task["task_id"]] == ["handed_off", "built"]
    worker = conductor.status()["workers"]["claude"]
    assert worker["state"] == "limited" and worker["limited_until"]
    final = next(t for t in conductor.status()["tasks"] if t["task_id"] == task["task_id"])
    assert final["built_by"] == "codex"
    attempts = conductor.ledger._many(
        "select executor_id, status from ari_execution_attempts where task_id = ? order by started_at",
        (task["task_id"],),
    )
    assert [a["status"] for a in attempts][-2:] == ["limited", "completed"]
    assert attempts[-1]["executor_id"] == "conductor.codex"
    runs = conductor.usage()["runs"]
    assert runs[0]["status"] == "limited" and "limit" in runs[0]["limit_message"].lower()


def test_pause_refuses_dispatch_and_logs_why(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    task = conductor.add("Refresh docs/a.md")["task"]
    pause_module.pause("finals")
    outcomes = conductor.tick()
    assert [o.status for o in outcomes] == ["paused"]
    assert "finals" in outcomes[0].message
    events = [json.loads(line) for line in conductor.config.event_log.read_text().splitlines()]
    assert any(e["event"] == "tick.refused" and "finals" in e["reason"] for e in events)
    assert next(t for t in conductor.status()["tasks"] if t["task_id"] == task["task_id"])["status"] == "queued"


def test_pause_stops_an_agent_mid_run_and_keeps_the_task(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch, ARI_CONDUCTOR_STUB_SLEEP="30")
    task = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    original = conductor.runner

    def fast_poll(*args, **kwargs):
        kwargs["poll_seconds"] = 0.2
        return original(*args, **kwargs)

    conductor.runner = fast_poll
    threading.Timer(1.0, lambda: pause_module.pause("stop now")).start()
    started = time.monotonic()
    outcomes = conductor.tick()
    assert time.monotonic() - started < 15
    assert [o.status for o in outcomes] == ["stopped"]
    row = next(t for t in conductor.status()["tasks"] if t["task_id"] == task["task_id"])
    assert row["status"] == "queued"
    assert conductor.usage()["runs"][0]["status"] == "stopped_by_pause"

    pause_module.resume()
    monkeypatch.setenv("ARI_CONDUCTOR_STUB_SLEEP", "0")
    outcomes = conductor.tick()
    assert [o.status for o in outcomes] == ["built"]


def test_session_leases_refuse_while_ari_is_paused(tmp_path) -> None:
    from ari_core.modules.execution.contracts import ExecutionTaskSpec

    sessions = ExecutionSessionManager(tmp_path / "ledger.db")
    _, attempt = sessions.ledger.create_task(
        ExecutionTaskSpec(task_id="t-1", objective="x", success_criteria=("y",)),
        executor_id="test", backend_id="test",
    )
    pause_module.pause("hold")
    with pytest.raises(ValueError, match="paused"):
        sessions.acquire_lease(task_id="t-1", attempt_id=attempt, worker_identity="w", lease_seconds=60)
    with pytest.raises(ValueError, match="paused"):
        sessions.hand_off_to_worker(attempt, worker_identity="w", lease_seconds=60)
    pause_module.resume()
    sessions.acquire_lease(task_id="t-1", attempt_id=attempt, worker_identity="w", lease_seconds=60)


def test_worker_backend_does_not_start_while_paused() -> None:
    from ari_core.runtime import worker_backend

    # Other suites reload ari_core, so pause through the module worker_backend holds.
    backend_pause = worker_backend._pause
    backend_pause.pause("hold")
    try:
        result = worker_backend.StubWorkerBackend().invoke("hello")
    finally:
        backend_pause.resume()
    assert result.success is False and "paused" in result.stderr


# ----- caps ---------------------------------------------------------------------------


def _fake_runner(worker, **kwargs):
    worktree = kwargs["worktree"]
    if not kwargs["review"]:
        (Path(worktree) / f"{worker}.txt").write_text("x\n", encoding="utf-8")
    return WorkerRun(
        worker=worker, mode=kwargs["mode"], command=[worker], exit_code=0, duration_ms=10,
        result={"status": "done", "summary": "ok", "files_changed": [], "tests_run": [], "open_questions": []},
    )


def test_caps_hold_real_runs_to_the_window_and_daily_limit(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch, ARI_CONDUCTOR_WORKERS="real",
                           ARI_CONDUCTOR_DAILY_CAP="1", ARI_CONDUCTOR_CAPS_UNTIL="2099-01-01",
                           ARI_CONDUCTOR_WINDOW="00:00-00:01", ARI_CONDUCTOR_WIP_LIMIT="5")
    conductor.runner = _fake_runner
    noon = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    conductor.clock = lambda: noon
    conductor.sessions.clock = lambda: noon
    first = conductor.add("codex: fix a", paths=["a"])["task"]
    outcomes = conductor.tick()
    assert outcomes[0].status == "waiting" and "only" in outcomes[0].message

    outcomes = {o.task_id: o for o in conductor.tick(now_override=True)}
    assert outcomes[first["task_id"]].status == "built"
    conductor.done(first["task_id"])
    second = conductor.add("codex: fix b", paths=["b"])["task"]
    outcomes = {o.task_id: o for o in conductor.tick(now_override=True)}
    assert outcomes[second["task_id"]].status == "waiting"


def test_caps_end_after_their_date(tmp_path, repo, monkeypatch) -> None:
    config = ConductorConfig.from_env({"ARI_CONDUCTOR_CAPS_UNTIL": "2026-12-21"})
    assert config.caps_apply(datetime(2026, 12, 20, 12, tzinfo=UTC))
    assert not config.caps_apply(datetime(2026, 12, 23, 12, tzinfo=UTC))
    assert config.daily_cap == 3 and config.window is not None


# ----- surfaces -----------------------------------------------------------------------


def test_status_file_feeds_the_hummingbird(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    conductor.add("Refresh docs/a.md", paths=["docs/a.md"])
    conductor.tick()
    status = json.loads(conductor.config.status_file.read_text())
    assert status["claude"] is None and "waiting on you" in status["line"]


def test_cli_status_runs_without_a_model(tmp_path, monkeypatch, capsys) -> None:
    from ari_core.ari import main

    monkeypatch.setenv("ARI_CONDUCTOR_WORKERS", "stub")
    assert main(["coord", "status"], db_path=tmp_path / "cli.db") == 0
    assert "claude" in capsys.readouterr().out


def test_stub_worker_output_parses_like_the_real_clis(tmp_path, repo) -> None:
    schema = Path(__file__).resolve().parents[2] / "config" / "schemas" / "worker_result.json"
    for worker in ("claude", "codex"):
        run = run_worker(worker, mode="stub", prompt="Task id: coord-x\n", worktree=repo,
                         review=True, schema_path=schema)
        assert run.ok, run.stderr_tail
        assert run.result["status"] == "done" and run.input_tokens and run.output_tokens


# ----- the scorekeeper gate --------------------------------------------------------------


def _built_task(tmp_path, repo, monkeypatch):
    (repo / "mathlib.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_math.py").write_text(
        "from mathlib import add\n\n\ndef test_adds():\n    assert add(1, 1) == 2\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "a test"], cwd=repo, check=True)
    conductor = _conductor(tmp_path, repo, monkeypatch)
    task = conductor.add("Add tests for core/pause.py", paths=["tests/unit"])["task"]
    conductor.tick()
    task = conductor.status()["tasks"][0]
    assert task["status"] == "built"
    return conductor, task, Path(task["worktree"])


def _commit(worktree: Path, path: str, text: str) -> None:
    target = worktree / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=worktree, check=True)


def test_a_branch_that_breaks_a_test_is_dropped_before_alec_sees_it(tmp_path, repo, monkeypatch) -> None:
    conductor, task, worktree = _built_task(tmp_path, repo, monkeypatch)
    _commit(worktree, "mathlib.py", "def add(a, b):\n    return a - b\n")

    gated = conductor._gate(task["task_id"], worktree, "Built.")

    assert gated is not None and gated[0] == "dropped"
    after = conductor.status()["tasks"][0] if conductor.status()["tasks"] else conductor._task(task["task_id"])
    assert after["status"] == "dropped" and "test now fails" in after["note"]


def test_a_branch_that_scores_the_same_waits_on_alec_with_its_score(tmp_path, repo, monkeypatch) -> None:
    conductor, task, worktree = _built_task(tmp_path, repo, monkeypatch)
    assert conductor._gate(task["task_id"], worktree, "Built.") is None
    assert "Scored same: tests 1 to 1 passing" in conductor._task(task["task_id"])["note"]


def test_a_branch_that_edits_the_grader_goes_to_alec_unscored(tmp_path, repo, monkeypatch) -> None:
    conductor, task, worktree = _built_task(tmp_path, repo, monkeypatch)
    _commit(worktree, "evals/replay/scenarios.json", "[]\n")

    gated = conductor._gate(task["task_id"], worktree, "Built.")

    assert gated is not None and gated[0] == "needs_you"
    assert "guardrails" in conductor._task(task["task_id"])["note"]


def test_a_branch_that_weakens_an_existing_test_goes_to_alec_unscored(tmp_path, repo, monkeypatch) -> None:
    # Codex's case: break the code, then swap the assertion that catches it for a trivial one.
    conductor, task, worktree = _built_task(tmp_path, repo, monkeypatch)
    _commit(worktree, "mathlib.py", "def add(a, b):\n    return a - b\n")
    _commit(worktree, "test_math.py", "def test_adds():\n    assert True\n")

    gated = conductor._gate(task["task_id"], worktree, "Built.")

    assert gated is not None and gated[0] == "needs_you"
    assert "test_math.py" in conductor._task(task["task_id"])["note"]


def test_a_branch_that_only_adds_tests_is_still_scored(tmp_path, repo, monkeypatch) -> None:
    conductor, task, worktree = _built_task(tmp_path, repo, monkeypatch)
    _commit(worktree, "test_more.py", "from mathlib import add\n\n\ndef test_zero():\n    assert add(0, 0) == 0\n")

    assert conductor._gate(task["task_id"], worktree, "Built.") is None
    assert "Scored same" in conductor._task(task["task_id"])["note"]


def test_a_branch_that_edits_a_conftest_goes_to_alec_unscored(tmp_path, repo, monkeypatch) -> None:
    # A conftest can skip or rewrite tests, so the suite it changes can't grade it.
    conductor, task, worktree = _built_task(tmp_path, repo, monkeypatch)
    _commit(worktree, "tests/unit/conftest.py", "collect_ignore = ['test_hard.py']\n")

    gated = conductor._gate(task["task_id"], worktree, "Built.")

    assert gated is not None and gated[0] == "needs_you"
    assert "conftest.py" in conductor._task(task["task_id"])["note"]


@pytest.mark.parametrize("path", [
    "services/ari-core/src/ari_core/conversation.py",
    "services/ari-core/src/ari_core/modules/execution/session.py",
])
def test_a_branch_that_edits_decisions_or_pause_goes_to_alec_unscored(tmp_path, repo, monkeypatch, path) -> None:
    conductor, task, worktree = _built_task(tmp_path, repo, monkeypatch)
    _commit(worktree, path, "# loosened\n")

    gated = conductor._gate(task["task_id"], worktree, "Built.")

    assert gated is not None and gated[0] == "needs_you"


# ----- Codex review of PR 9 ------------------------------------------------------------


def test_a_review_whose_reviewer_hits_its_limit_waits_rather_than_self_review(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    built = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    conductor.tick()
    assert conductor._task(built["task_id"])["built_by"] == "claude"
    review = conductor.review(built["task_id"])
    monkeypatch.setenv("ARI_CONDUCTOR_STUB_LIMIT", "codex")

    outcomes = [o for o in conductor.tick() if o.task_id == review["task_id"]]

    assert [o.status for o in outcomes] == ["waiting"]
    assert all(o.worker != "claude" for o in outcomes)
    assert conductor._task(review["task_id"])["status"] == "queued"
    monkeypatch.delenv("ARI_CONDUCTOR_STUB_LIMIT")
    later = [o for o in conductor.tick(now_override=True) if o.task_id == review["task_id"]]
    assert all(o.worker != "claude" for o in later)


def test_a_run_that_died_with_the_conductor_is_recovered_once_its_lease_expires(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    start = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    clock = {"now": start}
    conductor.clock = lambda: clock["now"]
    conductor.sessions.clock = lambda: clock["now"]
    task = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    dispatches, _ = conductor._plan(mode="stub", now_override=False)  # dispatched, then the process died
    assert [d.task["task_id"] for d in dispatches] == [task["task_id"]]
    assert conductor._task(task["task_id"])["status"] == "running"

    conductor.tick()  # the lease is still healthy: nothing is touched
    assert conductor._task(task["task_id"])["status"] == "running"

    clock["now"] = start + timedelta(seconds=conductor.config.run_timeout_seconds + 601)
    outcomes = {o.task_id: o for o in conductor.tick()}
    assert outcomes[task["task_id"]].status == "built"


def test_a_worker_that_fails_after_reporting_a_result_is_not_built(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)

    def failing(worker, **kwargs):
        run = _fake_runner(worker, **kwargs)
        run.exit_code = 1
        return run

    conductor.runner = failing
    task = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    outcomes = {o.task_id: o for o in conductor.tick()}
    assert outcomes[task["task_id"]].status == "failed"
    after = conductor._task(task["task_id"])
    assert after["status"] == "failed" and "kept on" in after["note"]
    log = subprocess.run(["git", "-C", after["worktree"], "log", "--oneline", "main..HEAD"],
                         capture_output=True, text=True, check=True).stdout
    assert log.strip()  # the partial work is on the branch


def test_status_shows_the_working_agent_while_it_works(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    seen: list[dict] = []

    def watching(worker, **kwargs):
        seen.append(json.loads(conductor.config.status_file.read_text()))
        return _fake_runner(worker, **kwargs)

    conductor.runner = watching
    task = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    conductor.tick()
    assert seen and seen[0]["claude"] == task["task_id"]


# ----- the nightly loop's builds: own keys, a first choice, one tick at a time ----------------


def test_a_first_choice_gets_the_task_and_the_other_agent_takes_it_when_it_cannot(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    # "Fix ... bug" would go to Codex by rule 5; the caller asked for Claude Code first.
    task = conductor.add("Fix the failing watchdog bug", first="claude", key="build:one")["task"]
    conductor.tick()
    routed = conductor.task(task["task_id"])
    assert (routed["built_by"], routed["route_rule"]) == ("claude", 1) and "asked for first" in routed["route_reason"]
    conductor.done(task["task_id"])

    conductor.set_worker("claude", "off")
    other_task = conductor.add("Fix another bug", first="claude", key="build:two")["task"]
    conductor.tick()
    routed = conductor.task(other_task["task_id"])
    assert (routed["built_by"], routed["route_rule"]) == ("codex", 2)  # unlike a named agent, it doesn't wait


def test_a_callers_own_key_branch_and_worktree_are_kept(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    worktree = tmp_path / "builds" / "build-abc"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "ari/build-abc", str(worktree), "main"],
                   check=True)

    first = conductor.add("Retry the night review", key="build:abc", branch="ari/build-abc", worktree=worktree)
    again = conductor.add("Retry the night review, reworded", key="build:abc")
    assert not first["duplicate"] and again["duplicate"]
    assert again["task"]["task_id"] == first["task"]["task_id"]
    assert [task["task_id"] for task in conductor.open_tasks("build:")] == [first["task"]["task_id"]]

    conductor.tick()
    built = conductor.task(first["task"]["task_id"])
    assert (built["status"], built["branch"], built["worktree"]) == ("built", "ari/build-abc", str(worktree))
    assert subprocess.run(["git", "-C", str(repo), "rev-list", "--count", "main..ari/build-abc"],
                          capture_output=True, text=True, check=True).stdout.strip() == "1"


def test_only_one_tick_runs_at_a_time(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    task = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]

    with conductor._one_tick() as mine:  # another process is mid-tick
        assert mine
        outcomes = _conductor(tmp_path, repo, monkeypatch).tick()
    assert [o.status for o in outcomes] == ["busy"]
    assert conductor.task(task["task_id"])["status"] == "queued" and conductor.usage()["runs"] == []

    assert [o.status for o in conductor.tick()] == ["built"]  # the lock was given back


def test_a_tick_for_one_task_leaves_the_rest_of_the_queue(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    mine = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    theirs = conductor.add("Refresh docs/b.md", paths=["docs/b.md"])["task"]
    conductor.tick(only=mine["task_id"])
    assert conductor.task(mine["task_id"])["status"] == "built"
    assert conductor.task(theirs["task_id"])["status"] == "queued"


def test_the_callers_own_limit_keeps_an_agent_from_work(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    conductor.may_run = lambda worker: worker != "claude"
    task = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]  # docs: Claude Code by rule 4
    conductor.tick()
    assert conductor.task(task["task_id"])["built_by"] == "codex"


def _die_once_on(conductor: Conductor, monkeypatch, status: str) -> None:
    """The process dies just before the task's status would have been written."""
    real, died = conductor._set, []

    def dying(task_id: str, **changes):
        if changes.get("status") == status and not died:
            died.append(task_id)
            raise KeyboardInterrupt("the Mac restarted")
        real(task_id, **changes)

    monkeypatch.setattr(conductor, "_set", dying)


def test_a_restart_mid_handoff_moves_the_task_on_without_running_it_twice(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch, ARI_CONDUCTOR_STUB_LIMIT="claude")
    task = conductor.add("Refresh docs/status/next-step.md", paths=["docs/status"])["task"]
    # Claude hits its limit; the attempt is rotated to Codex in the ledger; then ARI dies
    # before the task is queued again.
    _die_once_on(conductor, monkeypatch, "queued")
    with pytest.raises(KeyboardInterrupt):
        conductor.tick()
    assert conductor.task(task["task_id"])["status"] == "running"

    restarted = _conductor(tmp_path, repo, monkeypatch, ARI_CONDUCTOR_STUB_LIMIT="claude")
    outcomes = [o.status for o in restarted.tick() if o.task_id == task["task_id"]]

    assert outcomes == ["built"]
    final = restarted.task(task["task_id"])
    assert final["built_by"] == "codex"
    runs = [(run["worker"], run["status"]) for run in restarted.usage()["runs"]]
    assert runs == [("claude", "limited"), ("codex", "ok")]  # each agent ran it once


def test_a_restart_after_the_result_was_recorded_does_not_run_the_task_again(tmp_path, repo, monkeypatch) -> None:
    conductor = _conductor(tmp_path, repo, monkeypatch)
    task = conductor.add("Refresh docs/a.md", paths=["docs/a.md"])["task"]
    _die_once_on(conductor, monkeypatch, "built")
    with pytest.raises(KeyboardInterrupt):
        conductor.tick()
    assert conductor.task(task["task_id"])["status"] == "running"

    restarted = _conductor(tmp_path, repo, monkeypatch)
    restarted.tick()

    final = restarted.task(task["task_id"])
    assert (final["status"], final["built_by"]) == ("built", "claude") and "restarted" in final["note"]
    assert len(restarted.usage()["runs"]) == 1
