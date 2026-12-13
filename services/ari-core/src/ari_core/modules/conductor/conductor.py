"""ARI as conductor: one owner for every coding task, Claude Code and Codex as workers.

ARI owns each task in the Execution Fabric ledger; an agent only ever holds a lease on
one attempt. `tick()` is the whole loop:

1. `ari pause` refuses everything, and the refusal is logged with its reason.
2. Each queued task is routed by fixed rules (router.py), claims its files, gets its own
   git worktree and branch, and its attempt acquires a worker lease.
3. The agents run at the same time, supervised: `ari pause` stops them mid-run.
4. ARI commits what an agent changed, records a checkpoint and the agent's usage, and
   leaves the branch for Alec. An agent that hits its plan limit hands its task, with
   the work so far, to the other agent instead of restarting it.

Nothing is pushed, merged or sent anywhere. See docs/execution/conductor.md.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from ...core import pause as _pause
from ...core.paths import DB_PATH
from ..execution.contracts import (
    CheckpointState,
    ExecutionResultContract,
    ExecutionTaskSpec,
    TaskLifecycleState,
)
from ..execution.session import ExecutionSessionManager
from ..networking.db import get_connection
from .config import ConductorConfig
from .router import WORKERS, Route, other, parse_named_worker, route
from .workers import WorkerRun, run_worker

# Changes here are judged by Alec, never by the scorekeeper they might rewrite.
PROTECTED_PATHS = (
    "services/ari-core/src/ari_core/modules/scorekeeper/", "evals/", "config/sandbox/",
    "services/ari-core/src/ari_core/modules/conductor/", "services/ari-core/src/ari_core/core/pause.py",
    "services/ari-core/src/ari_core/authority.py", "services/ari-core/src/ari_core/approvals.py",
    "services/ari-core/src/ari_core/builder.py", "config/migrations/", "pyproject.toml", "uv.lock",
    "scripts/ari-live", ".github/",
    # What turns Alec's words into decisions, what stops workers on `ari pause`, and what
    # caps spend: a branch that loosens them must not be able to score its way past him.
    "services/ari-core/src/ari_core/conversation.py", "services/ari-core/src/ari_core/action_desk.py",
    "services/ari-core/src/ari_core/builds.py", "services/ari-core/src/ari_core/brain_usage.py",
    "services/ari-core/src/ari_core/modules/execution/session.py",
    # The nightly loop: its score gate, run caps and API-key stripping, and its schemas.
    "services/ari-core/src/ari_core/nightly.py", "config/schemas/",
)
# Files anywhere in the tree that change how the tests themselves run or what they collect.
PROTECTED_NAMES = ("conftest.py", "pytest.ini", "tox.ini", "setup.cfg")
OPEN_STATUSES = ("queued", "running", "built", "needs_you")
WAITING_ON_ALEC = ("built", "needs_you")
TEST_COMMAND = "uv run --quiet --extra dev python -m pytest -q -p no:cacheprovider -x"

BUILD_PROMPT = """You are one of two coding agents that ARI coordinates (Claude Code and Codex). \
ARI gave you exactly one task. Work only on it, unattended: nobody will answer questions.

Task id: {task_id}
Task: {objective}
Done means: {criteria}
Files you may change: {paths}
Where: this folder, a git worktree on branch {branch}. The other agent may be working in \
another folder at the same time; never touch anything outside this one.
{continuation}
How to work:
- Read AGENTS.md first, then the code and docs you will touch. Match the code around it.
- When you change code, add or update tests and run `{test_command}` if you can.
- Do not commit, push, merge or open pull requests: ARI commits your changes when you finish.
- No installs, no network calls, nothing sent to any person.
- This repository is public: never add personal information.
- If the task is unclear or too big, do the smallest useful piece and say what is left.

Finish with only a JSON object that matches this schema, and nothing after it:
{schema}"""

REVIEW_PROMPT = """You are one of two coding agents that ARI coordinates (Claude Code and Codex). \
ARI asked you to review the other agent's work. Do not change any file.

Task id: {task_id}
Review: branch {branch}, built by {built_by}, for the task "{objective}".
See the change with `git diff {base}...HEAD` and `git log {base}..HEAD`.

Check that it does what the task asked, that it doesn't break anything around it, and \
that tests cover it. Start the summary with "Approve:" or "Changes requested:", then say \
why in two or three plain sentences. List anything Alec must decide in open_questions.

Finish with only a JSON object that matches this schema, and nothing after it:
{schema}"""

CONTINUATION = """
This task was started by {previous}, which stopped: {reason}
Its work so far is already in this folder (see `git status` and `git diff`). Continue from \
there; do not redo it. Last note: {note}
"""

Clock = Callable[[], datetime]
Runner = Callable[..., WorkerRun]


class ConductorError(ValueError):
    """A conductor command can't do what was asked; the message says why, plainly."""


@dataclass(slots=True)
class Outcome:
    task_id: str
    worker: str | None
    status: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "worker": self.worker, "status": self.status, "message": self.message}


@dataclass(slots=True)
class _Dispatch:
    task: dict[str, Any]
    worker: str
    route: Route
    attempt_id: str
    worktree: Path
    review: bool
    prompt: str
    mode: str
    run: WorkerRun | None = None
    started_at: str = ""
    newly_claimed: list[str] = field(default_factory=list)


class Conductor:
    def __init__(
        self,
        db_path: Path = DB_PATH,
        *,
        config: ConductorConfig | None = None,
        clock: Clock | None = None,
        runner: Runner = run_worker,
        is_paused: Callable[[], bool] | None = None,
        may_run: Callable[[str], bool] | None = None,
    ) -> None:
        self.db_path = db_path
        # A limit of the caller's own on top of the conductor's (the nightly loop's runs
        # per agent per night): an agent it refuses can't take work right now.
        self.may_run = may_run
        self.config = config or ConductorConfig.from_env()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.runner = runner
        self.is_paused = is_paused or _pause.is_paused
        self.sessions = ExecutionSessionManager(
            db_path, clock=self.clock, pause_state_reader=self._pause_state
        )
        self.ledger = self.sessions.ledger

    # ----- intake -------------------------------------------------------------------

    def add(
        self,
        objective: str,
        *,
        paths: Sequence[str] = (),
        repo: Path | None = None,
        criteria: Sequence[str] = (),
        key: str | None = None,
        branch: str | None = None,
        worktree: Path | None = None,
        first: str | None = None,
    ) -> dict[str, Any]:
        """Enter one job. The same job entered again returns the open task, not a new one.

        A caller that already owns the job's record (the nightly loop and its build list)
        passes its own `key`, and may bring the `branch` and `worktree` it made and the
        agent it wants asked `first`. Unlike a named agent, a first choice that can't take
        work doesn't wait: the other agent takes the job.
        """
        named, objective = parse_named_worker(objective)
        if not objective:
            raise ConductorError("Say what the task is.")
        if first is not None and first not in WORKERS:
            raise ConductorError(f"{first} isn't one of ARI's agents.")
        repo_path = (repo or self.config.default_repo).expanduser().resolve()
        target_paths = sorted({_clean_path(path) for path in paths if path.strip()})
        key = key or work_key(repo_path, objective, target_paths)
        existing = self._one(
            f"select * from ari_conductor_tasks where work_key = ? and status in {_IN_OPEN}", (key,)
        )
        if existing is not None:
            self._log("intake.duplicate", task_id=existing["task_id"], objective=objective)
            return {"duplicate": True, "task": existing}
        return {"duplicate": False, "task": self._create(
            kind="build", objective=objective, repo_path=repo_path, target_paths=target_paths,
            named=named, key=key, criteria=criteria, branch=branch, worktree=worktree,
            first=None if named else first,
        )}

    def review(self, task_ref: str) -> dict[str, Any]:
        """Queue one review of a built branch by the agent that did not build it."""
        built = self._task(task_ref)
        if built["kind"] != "build" or built["status"] != "built" or not built["branch"]:
            raise ConductorError(f"{built['task_id']} has no finished branch to review.")
        earlier = self._one(
            "select task_id from ari_conductor_tasks where review_of_task_id = ?", (built["task_id"],)
        )
        if earlier is not None:
            raise ConductorError(
                f"{built['task_id']} already had its one review ({earlier['task_id']}). "
                "If the agents disagree, the call is yours."
            )
        return self._create(
            kind="review", objective=f"Review: {built['objective']}",
            repo_path=Path(built["repo_path"]), target_paths=[], named=None,
            key=f"review:{built['task_id']}", criteria=(), review_of=built,
        )

    def _create(
        self,
        *,
        kind: str,
        objective: str,
        repo_path: Path,
        target_paths: Sequence[str],
        named: str | None,
        key: str,
        criteria: Sequence[str],
        review_of: dict[str, Any] | None = None,
        branch: str | None = None,
        worktree: Path | None = None,
        first: str | None = None,
    ) -> dict[str, Any]:
        task_id = f"coord-{uuid4().hex[:8]}"
        success = tuple(criteria) or (f"Complete: {objective}",)
        self.ledger.create_task(
            ExecutionTaskSpec(
                task_id=task_id,
                objective=objective,
                success_criteria=success,
                linked_task_id=review_of["task_id"] if review_of else None,
                restrictions=(
                    "Work only inside the task's own git worktree.",
                    "No push, merge, network call or message without Alec's approval.",
                ),
                authority_scope={"worktree_only": True, "target_paths": list(target_paths)},
            ),
            executor_id="ari.conductor",
            backend_id="conductor",
            provenance={"surface": "ari coord", "kind": kind},
        )
        now = self._now_iso()
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    insert into ari_conductor_tasks (
                        task_id, work_key, kind, objective, repo_path, target_paths_json,
                        named_worker, status, route_worker, built_by, branch, worktree,
                        review_of_task_id, created_at, updated_at
                    ) values (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id, key, kind, objective, str(repo_path), json.dumps(list(target_paths)),
                        # route_worker before any dispatch is the agent to ask first.
                        named, first, review_of["built_by"] if review_of else None,
                        review_of["branch"] if review_of else branch,
                        str(worktree) if worktree else None,
                        review_of["task_id"] if review_of else None, now, now,
                    ),
                )
        except sqlite3.IntegrityError:
            # Entered twice at the same moment: keep the first, cancel this one.
            self.sessions.set_task_lifecycle(
                task_id, TaskLifecycleState.CANCELLED, reason="Duplicate of an open task."
            )
            existing = self._one(
                f"select * from ari_conductor_tasks where work_key = ? and status in {_IN_OPEN}", (key,)
            )
            if existing is None:
                raise
            return existing
        self._log("intake.added", task_id=task_id, kind=kind, objective=objective)
        task = self._task(task_id)
        self.write_status()
        return task

    # ----- the loop -----------------------------------------------------------------

    def tick(self, *, now_override: bool = False, stub: bool | None = None,
             only: str | None = None) -> list[Outcome]:
        """Dispatch every task that can go now, run the agents together, record results.

        `only` dispatches just that task (the nightly loop runs its one build and leaves
        the rest of the queue alone). One tick runs at a time: a second one, from another
        process or a restart, is told so and dispatches nothing.
        """
        with self._one_tick() as mine:
            if not mine:
                self._log("tick.refused", reason="another tick is running")
                return [Outcome(only or "-", None, "busy", "Another tick is already running; nothing dispatched.")]
            return self._tick(now_override=now_override, stub=stub, only=only)

    @contextmanager
    def _one_tick(self) -> Iterator[bool]:
        """Hold the tick lock, or yield False when another tick has it.

        The lock is what makes recovery safe: whoever holds it knows no other tick is
        partway through settling a task. The system drops it if the process dies.
        """
        path = self.config.ari_home / "state" / "conductor.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _tick(self, *, now_override: bool, stub: bool | None, only: str | None) -> list[Outcome]:
        mode = "stub" if (stub if stub is not None else self.config.worker_mode == "stub") else "real"
        outcomes: list[Outcome] = []
        for _ in range(3):  # a handoff after a plan limit gets dispatched in the same tick
            if self.is_paused():
                state = _pause.get_pause_state()
                reason = state.get("reason") or "no reason given"
                self._log("tick.refused", reason=f"paused: {reason}")
                outcomes.append(Outcome("-", None, "paused", f"ARI is paused ({reason}); nothing dispatched."))
                break
            self._refresh_workers()
            self._recover_stale_runs()
            dispatches, waiting = self._plan(mode=mode, now_override=now_override, only=only)
            if not outcomes:
                outcomes.extend(waiting)
            if not dispatches:
                break
            self.write_status()  # the desktop pet shows who is working while they work
            self._run_all(dispatches)
            handed_off = False
            for dispatch in dispatches:
                outcome = self._settle(dispatch)
                outcomes.append(outcome)
                self.write_status()
                handed_off = handed_off or outcome.status == "handed_off"
            if not handed_off:
                break
        self.write_status()
        return outcomes

    def _recover_stale_runs(self) -> None:
        """Put back a task whose run died with the conductor (a crash or a restart).

        A task is marked running when it is dispatched and settled when its agent returns.
        If the process died in between, the row stays running and holds its agent forever.
        Its execution lease says whether anyone still works on it: once the lease has
        expired, the attempt is rotated and the task queued again, with its work kept.

        A tick can also die partway through settling a run, after the ledger was written
        and before the task's own status was. The ledger then says what the status should
        have been, and the task is finished from there instead of run again:
        - the attempt was already rotated (a plan-limit handoff, a pause): the task is
          queued for the next agent, or waits on Alec if that is why it was rotated;
        - the result was already recorded: the task is built, reviewed or failed.
        Only the holder of the tick lock gets here, so no live tick is mid-settle.
        """
        now = self.clock()
        for row in self._many("select * from ari_conductor_tasks where status = 'running'", ()):
            bundle = self.ledger.get_task_bundle(row["task_id"])
            if bundle is None:
                continue
            active = bundle["task"]["active_attempt_id"]
            attempt = next((item for item in bundle["attempts"] if item["attempt_id"] == active), None)
            if attempt is None:
                continue
            if attempt["ended_at"] is not None:
                self._finish_interrupted(row, bundle["result"])
                continue
            if not attempt["lease_expires_at"]:
                self._requeue_interrupted(row, bundle["attempts"], str(active))
                continue
            expires = datetime.fromisoformat(str(attempt["lease_expires_at"]).replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if expires > now:
                continue
            worker = row["route_worker"] or "claude"
            self.sessions.rotate_attempt(
                str(active), next_executor_id=f"conductor.{worker}", next_backend_id=f"{worker}-cli",
                status="lease_expired", reason="The run stopped without settling (ARI restarted or crashed).",
            )
            self._set(row["task_id"], status="queued",
                      note=f"{worker}'s run stopped without finishing (ARI restarted?); its work so far is kept.")
            self._log("recovered.stale", task_id=row["task_id"], worker=worker)

    def _requeue_interrupted(self, row: dict[str, Any], attempts: list[dict[str, Any]], active: str) -> None:
        """Its attempt was rotated and the tick died before saying where the task went."""
        worker = row["route_worker"] or "claude"
        rotated = next((item for item in attempts if item["replacement_attempt_id"] == active), None)
        why = (rotated or {}).get("status")
        if why == "needs_alec":
            self._set(row["task_id"], status="needs_you",
                      note=f"{worker} stopped because it needs you (ARI restarted before noting why).")
        else:
            reason = {"limited": "hit its plan limit", "stopped_by_pause": "was stopped by `ari pause`"}.get(
                str(why), "stopped")
            self._set(row["task_id"], status="queued",
                      note=f"{worker} {reason} and ARI restarted mid-handoff; its work so far is kept.")
        self._log("recovered.mid_settle", task_id=row["task_id"], worker=worker, rotated=why)

    def _finish_interrupted(self, row: dict[str, Any], result: dict[str, Any] | None) -> None:
        """Its result was recorded and the tick died before the task's status was written."""
        worker = row["route_worker"] or "claude"
        task_id = row["task_id"]
        outcome = str((result or {}).get("outcome") or "")
        if result is None or result.get("status") != "completed":
            self._set(task_id, status="failed", note=outcome or f"{worker} failed (ARI restarted before noting why).")
            self._release(task_id)
        elif row["kind"] == "review":
            self._set(task_id, status="done", note=outcome)
            self._set(row["review_of_task_id"], note=f"{worker} reviewed it: {outcome}")
        else:
            self._set(task_id, status="built", built_by=worker,
                      note=f"{outcome} Not scored: ARI restarted before scoring it.")
        self._log("recovered.mid_settle", task_id=task_id, worker=worker,
                  result=(result or {}).get("status"))

    def _plan(self, *, mode: str, now_override: bool,
              only: str | None = None) -> tuple[list[_Dispatch], list[Outcome]]:
        now = self.clock()
        queued = self._many(
            "select * from ari_conductor_tasks where status = 'queued' order by created_at, task_id", ()
        )
        if only is not None:
            queued = [task for task in queued if task["task_id"] == only]
        busy = {row["route_worker"] for row in self._many(
            "select route_worker from ari_conductor_tasks where status = 'running'", ()
        )}
        builds_open = self._count("select count(*) from ari_conductor_tasks where kind = 'build' and status in ('running', 'built', 'needs_you')")
        waiting_on_alec = self._count(
            f"select count(*) from ari_conductor_tasks where kind = 'build' and status in {_sql_list(WAITING_ON_ALEC)}"
        )
        dispatches: list[_Dispatch] = []
        waiting: list[Outcome] = []
        for task in queued:
            task_id = task["task_id"]
            is_review = task["kind"] == "review"
            resuming = self._count("select count(*) from ari_conductor_runs where task_id = ?", (task_id,)) > 0
            if not is_review and not resuming:
                if waiting_on_alec:
                    waiting.append(Outcome(task_id, None, "waiting",
                                           "A finished branch is waiting on you; nothing new starts until you decide it."))
                    continue
                if builds_open >= self.config.wip_limit:
                    waiting.append(Outcome(task_id, None, "waiting",
                                           f"{self.config.wip_limit} tasks are already open (the work-in-progress limit)."))
                    continue
            available = {worker: self._can_run(worker, now, mode, now_override) and worker not in busy
                         for worker in WORKERS}
            previous = task["route_worker"]
            if previous and not task["named_worker"] and not is_review:
                # A review keeps to rule 3 even on a retry: only the agent that didn't build
                # the branch may review it, so a review whose reviewer is out waits.
                # Work in progress continues with the agent that started it, or moves to
                # the other one when that agent hit its limit (rule 2). A task that hasn't
                # been dispatched yet but has an agent here was entered with a first choice.
                started = resuming or task["route_rule"] is not None
                if available.get(previous):
                    chosen = Route(previous, int(task["route_rule"] or (6 if started else 1)),
                                   f"{previous} continues the work it started." if started
                                   else f"{previous} was asked for first.")
                elif available.get(other(previous)):
                    chosen = Route(other(previous), 2,
                                   f"{previous} can't take work right now, so {other(previous)} "
                                   f"{'continues' if started else 'does'} it.")
                else:
                    chosen = Route(None, 2, "Neither agent can take work right now.")
            else:
                chosen = route(
                    objective=task["objective"], kind=task["kind"],
                    target_paths=json.loads(task["target_paths_json"]),
                    named_worker=task["named_worker"], available=available,
                    recent_attempts=self._recent_runs(hours=5), built_by=task["built_by"],
                )
            if chosen.worker is None:
                waiting.append(Outcome(task_id, None, "waiting", chosen.reason + self._cap_note(now, mode, now_override)))
                continue
            claimed: list[str] = []
            if not is_review:
                conflict, claimed = self._claim(task)
                if conflict:
                    waiting.append(Outcome(task_id, None, "waiting", conflict))
                    continue
            try:
                dispatch = self._prepare(task, chosen, mode=mode, resuming=resuming)
            except (ConductorError, ValueError, subprocess.SubprocessError) as error:
                self._release(task_id, only=claimed)
                waiting.append(Outcome(task_id, chosen.worker, "waiting", str(error)))
                if self.is_paused():
                    break
                continue
            dispatch.newly_claimed = claimed
            dispatches.append(dispatch)
            busy.add(chosen.worker)
            if not is_review and not resuming:
                builds_open += 1
        return dispatches, waiting

    def _prepare(self, task: dict[str, Any], chosen: Route, *, mode: str, resuming: bool) -> _Dispatch:
        task_id = task["task_id"]
        if chosen.worker is None:
            raise ConductorError(f"{task_id} has no agent to run it.")
        review = task["kind"] == "review"
        worktree = self._worktree(task)
        if not review:
            self._set(task_id, worktree=str(worktree), branch=self._branch(task))
            task = self._task(task_id)
        ledger_task = self.ledger.get_task(task_id)
        assert ledger_task is not None
        attempt_id = str(ledger_task["active_attempt_id"])
        # The lease is the claim lock: a second dispatch of a leased task fails here.
        self.sessions.acquire_lease(
            task_id=task_id, attempt_id=attempt_id, worker_identity=f"conductor.{chosen.worker}",
            lease_seconds=self.config.run_timeout_seconds + 600, worker_session_ref=mode,
        )
        schema = self.config.schema_path.read_text(encoding="utf-8").strip()
        if review:
            prompt = REVIEW_PROMPT.format(
                task_id=task_id, branch=task["branch"], built_by=task["built_by"],
                objective=task["objective"].removeprefix("Review: "),
                base=self.config.base_ref, schema=schema,
            )
        else:
            paths = json.loads(task["target_paths_json"])
            continuation = ""
            if resuming and task["note"]:
                continuation = CONTINUATION.format(
                    previous=task["route_worker"] or "another agent",
                    reason=task["note"], note=self._last_summary(task_id) or "none",
                )
            prompt = BUILD_PROMPT.format(
                task_id=task_id, objective=task["objective"],
                criteria="; ".join(ledger_task["success_criteria"]),
                paths=", ".join(paths) if paths else "any, but keep the change as small as the task allows",
                branch=self._branch(task), continuation=continuation,
                test_command=TEST_COMMAND, schema=schema,
            )
        now = self._now_iso()
        with self._connect() as connection:
            connection.execute(
                """
                update ari_conductor_tasks
                set status = 'running', route_worker = ?, route_rule = ?, route_reason = ?,
                    worktree = ?, branch = coalesce(branch, ?), updated_at = ?
                where task_id = ?
                """,
                (chosen.worker, chosen.rule, chosen.reason, str(worktree),
                 None if review else self._branch(task), now, task_id),
            )
        self._log("dispatch", task_id=task_id, worker=chosen.worker, rule=chosen.rule,
                  reason=chosen.reason, mode=mode)
        return _Dispatch(task=self._task(task_id), worker=chosen.worker, route=chosen,
                         attempt_id=attempt_id, worktree=worktree, review=review, prompt=prompt,
                         mode=mode)

    def _run_all(self, dispatches: list[_Dispatch]) -> None:
        def work(dispatch: _Dispatch) -> None:
            dispatch.started_at = self._now_iso()
            dispatch.run = self.runner(
                dispatch.worker,
                mode=dispatch.mode,
                prompt=dispatch.prompt, worktree=dispatch.worktree, review=dispatch.review,
                schema_path=self.config.schema_path,
                claude_executable=self.config.claude_command,
                codex_executable=self.config.codex_command,
                timeout_seconds=self.config.run_timeout_seconds,
                is_paused=self.is_paused,
                claude_settings=self.config.claude_settings,
            )

        threads = [threading.Thread(target=work, args=(dispatch,), daemon=True) for dispatch in dispatches]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _settle(self, dispatch: _Dispatch) -> Outcome:
        run = dispatch.run
        assert run is not None
        task = dispatch.task
        task_id = task["task_id"]
        worker = dispatch.worker
        self._record_run(dispatch)

        if run.stopped_by_pause:
            self.sessions_rotate(dispatch, status="stopped_by_pause", reason="`ari pause` stopped the run.",
                                 next_worker=worker)
            self._set(task_id, status="queued", note=f"{worker} was stopped by `ari pause`; its work so far is kept.")
            return Outcome(task_id, worker, "stopped", f"{worker} was stopped by `ari pause`; the task waits for `ari resume`.")

        if run.limit_message:
            until = self.clock() + timedelta(hours=self.config.limit_hours)
            self._set_worker(worker, "limited", until=until, reason=run.limit_message)
            self._checkpoint(dispatch, trigger="worker_limited", summary=f"{worker} hit its plan limit: {run.limit_message}")
            # A review waits for its reviewer; it never moves to the agent that built the branch.
            next_worker = worker if dispatch.review else other(worker)
            self.sessions_rotate(dispatch, status="limited", reason=run.limit_message, next_worker=next_worker)
            self._set(task_id, status="queued",
                      note=f"{worker} hit its plan limit ({run.limit_message}); its work so far is kept.")
            if dispatch.review:
                return Outcome(task_id, worker, "waiting",
                               f"{worker} hit its plan limit; the review waits for it, since {other(worker)} built the branch.")
            return Outcome(task_id, worker, "handed_off",
                           f"{worker} hit its plan limit; the task goes to {other(worker)} with the work so far.")

        if run.result is None or run.exit_code != 0 or run.timed_out:
            reason = "it ran out of time" if run.timed_out else (
                run.stderr_tail.strip().splitlines()[-1] if run.stderr_tail.strip() else f"exit code {run.exit_code}"
            )
            if run.result is not None and not dispatch.review and self._commit(dispatch, run.result):
                # It reported a result and then failed: keep its work on the branch for Alec
                # to look at, but never count it as built.
                reason += f"; its work so far is kept on {task['branch'] or self._branch(task)}"
            self._checkpoint(dispatch, trigger="worker_failed", summary=f"{worker} failed: {reason}")
            self._finish_ledger(dispatch, status="failed", outcome=f"{worker} failed: {reason}")
            self._set(task_id, status="failed", note=f"{worker} failed: {reason}")
            self._release(task_id)
            return Outcome(task_id, worker, "failed", f"{worker} failed: {reason}")

        result = run.result
        self._checkpoint(dispatch, trigger="worker_finished", summary=result["summary"], result=result)
        if dispatch.review:
            self._finish_ledger(dispatch, status="completed", outcome=result["summary"])
            self._set(task_id, status="done", note=result["summary"], result=result)
            self._set(task["review_of_task_id"], note=f"{worker} reviewed it: {result['summary']}")
            return Outcome(task_id, worker, "reviewed", result["summary"])

        committed = self._commit(dispatch, result)
        if result["status"] == "blocked" or not committed:
            why = "it changed nothing" if not committed and result["status"] != "blocked" else "it needs you"
            self.sessions_rotate(dispatch, status="needs_alec", reason=why, next_worker=worker)
            self._set(task_id, status="needs_you", note=f"{why}: {result['summary']}", result=result)
            return Outcome(task_id, worker, "needs_you", result["summary"])
        self._finish_ledger(dispatch, status="completed", outcome=result["summary"])
        note = result["summary"] if result["status"] == "done" else f"Partly done: {result['summary']}"
        self._set(task_id, status="built", built_by=worker, result=result, note=note)
        if self.config.score_builds and dispatch.mode != "stub":
            gated = self._gate(task_id, dispatch.worktree, note)
            if gated is not None:
                return Outcome(task_id, worker, gated[0], gated[1])
        return Outcome(task_id, worker, "built",
                       f"{worker} built branch {task['branch']}: {result['summary']}")

    def _gate(self, task_id: str, worktree: Path, note: str) -> tuple[str, str] | None:
        """Score a built branch against its base before Alec sees it. None: it waits on him as built.

        A branch that touches the grader or ARI's guardrails goes to Alec unscored: a change
        that edits its own scorekeeper can't be judged by it. A branch that scores worse is
        dropped, with the reasons, and never reaches him.
        """
        from ..scorekeeper.__main__ import all_cases
        from ..scorekeeper.score import compare, score_ref

        guarded = guarded_changes(worktree, self.config.base_ref)
        if guarded:
            self._set(task_id, status="needs_you",
                      note=f"{note} It changes ARI's guardrails ({', '.join(guarded[:3])}), so it isn't scored: yours to judge.")
            return "needs_you", f"{task_id} changes ARI's guardrails; it waits for you unscored."
        task = self._task(task_id)
        repo = Path(task["repo_path"])
        cases = all_cases(self.config.ari_home)
        try:
            verdict = compare(score_ref(repo, self.config.base_ref, cases), score_ref(repo, task["branch"], cases))
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            self._set(task_id, note=f"{note} Not scored: {error}")
            return None
        self._log("gate.scored", task_id=task_id, verdict=verdict["verdict"], worse=verdict["worse"][:5])
        old, new = verdict["old"], verdict["new"]
        score = (f"Scored {verdict['verdict']}: tests {old['tests_passed']} to {new['tests_passed']} passing, "
                 f"scenarios {old['scenarios_met']} to {new['scenarios_met']} met")
        if verdict["answers_changed"]:
            score += f", {len(verdict['answers_changed'])} of your past requests now answered differently"
        if verdict["verdict"] == "worse":
            self._set(task_id, status="dropped", note=f"{score}. Dropped: {'; '.join(verdict['worse'][:3])}")
            self._release(task_id)
            return "dropped", f"{task_id} scored worse than {self.config.base_ref}, so it was dropped."
        self._set(task_id, note=f"{note} {score}.")
        return None

    # ----- Alec's decisions -----------------------------------------------------------

    def done(self, task_ref: str, *, note: str | None = None) -> dict[str, Any]:
        """Alec accepted a branch (he merges or ships it himself). Frees its claims.

        The nightly loop also closes its build here once the build list holds the result,
        with a `note` saying so: from then on "ship it" decides the branch.
        """
        task = self._task(task_ref)
        if task["status"] not in ("built", "needs_you"):
            raise ConductorError(f"{task['task_id']} is {task['status']}, not waiting on you.")
        self._set(task["task_id"], status="done", **({"note": note} if note else {}))
        self._release(task["task_id"])
        self._log("decision.done", task_id=task["task_id"])
        self.write_status()
        return self._task(task["task_id"])

    def drop(self, task_ref: str, *, note: str | None = None) -> dict[str, Any]:
        """Alec doesn't want it. The branch and worktree stay until he deletes them."""
        task = self._task(task_ref)
        if task["status"] in ("done", "dropped", "failed"):
            raise ConductorError(f"{task['task_id']} is already {task['status']}.")
        if task["status"] == "running":
            raise ConductorError(f"{task['task_id']} is running; `ari pause` stops it first.")
        ledger_task = self.ledger.get_task(task["task_id"])
        if ledger_task is not None and ledger_task["result_id"] is None:
            self.sessions.set_task_lifecycle(task["task_id"], TaskLifecycleState.CANCELLED, reason="Alec dropped it.")
        self._set(task["task_id"], status="dropped", **({"note": note} if note else {}))
        self._release(task["task_id"])
        self._log("decision.dropped", task_id=task["task_id"])
        self.write_status()
        return self._task(task["task_id"])

    def set_worker(self, worker: str, state: str) -> None:
        if worker not in WORKERS or state not in ("available", "off"):
            raise ConductorError("Use `ari coord worker claude|codex on|off`.")
        self._set_worker(worker, state, until=None, reason="set by Alec" if state == "off" else None)
        self.write_status()

    # ----- reading --------------------------------------------------------------------

    def task(self, task_ref: str) -> dict[str, Any]:
        return self._task(task_ref)

    def open_tasks(self, key_prefix: str) -> list[dict[str, Any]]:
        """The open tasks a caller entered under its own keys (`add(key=...)`)."""
        return self._many(
            f"select * from ari_conductor_tasks where work_key like ? and status in {_IN_OPEN} order by created_at",
            (f"{key_prefix}%",),
        )

    def review_of(self, task_ref: str) -> dict[str, Any] | None:
        """The one review of a built task, if it was ever queued."""
        return self._one(
            "select * from ari_conductor_tasks where review_of_task_id = ?", (self._task(task_ref)["task_id"],)
        )

    def status(self) -> dict[str, Any]:
        self._refresh_workers()
        now = self.clock()
        tasks = self._many(
            "select * from ari_conductor_tasks where status in ('queued','running','built','needs_you') "
            "or updated_at >= ? order by created_at",
            ((now - timedelta(days=2)).isoformat(),),
        )
        workers = {
            worker: {
                **self._worker(worker),
                "runs_24h": self._runs_since(worker, now - timedelta(hours=24), real_only=True),
                "can_run_now": self._can_run(worker, now, "real", False),
            }
            for worker in WORKERS
        }
        return {
            "paused": _pause.get_pause_state(),
            "caps": {
                "apply": self.config.caps_apply(now),
                "until": self.config.caps_until.isoformat() if self.config.caps_until else None,
                "daily_cap": self.config.daily_cap,
                "window": _window_text(self.config),
                "in_window": self.config.in_window(now),
            },
            "workers": workers,
            "tasks": tasks,
        }

    def usage(self, *, days: float = 7) -> dict[str, Any]:
        since = (self.clock() - timedelta(days=days)).isoformat()
        runs = self._many("select * from ari_conductor_runs where started_at >= ? order by started_at", (since,))
        totals: dict[str, dict[str, Any]] = {}
        for run in runs:
            key = f"{run['worker']} ({run['mode']})"
            bucket = totals.setdefault(key, {
                "runs": 0, "limit_hits": 0, "minutes": 0.0, "input_tokens": 0,
                "cached_input_tokens": 0, "output_tokens": 0, "api_equivalent_usd": 0.0,
            })
            bucket["runs"] += 1
            bucket["limit_hits"] += 1 if run["limit_message"] else 0
            bucket["minutes"] += (run["duration_ms"] or 0) / 60000
            for column in ("input_tokens", "cached_input_tokens", "output_tokens"):
                bucket[column] += run[column] or 0
            bucket["api_equivalent_usd"] += run["api_equivalent_usd"] or 0.0
        return {"since": since, "runs": runs, "totals": totals, "log": str(self.config.usage_log)}

    def pet_line(self) -> str | None:
        """One line for the hummingbird: who holds which task, or None when idle."""
        running = self._many("select task_id, route_worker, objective from ari_conductor_tasks where status = 'running'", ())
        waiting = self._count(f"select count(*) from ari_conductor_tasks where status in {_sql_list(WAITING_ON_ALEC)}")
        parts = [f"{_display(row['route_worker'])}: {_short(row['objective'])}" for row in running]
        if waiting:
            parts.append(f"{waiting} branch{'es' if waiting != 1 else ''} waiting on you")
        return " · ".join(parts) or None

    def write_status(self) -> None:
        """Feeds pet-status.json's coordination block (pet_status.py reads this file)."""
        running = self._many("select task_id, route_worker from ari_conductor_tasks where status = 'running'", ())
        payload = {
            "updatedAt": self._now_iso(),
            "paused": self.is_paused(),
            "claude": next((row["task_id"] for row in running if row["route_worker"] == "claude"), None),
            "codex": next((row["task_id"] for row in running if row["route_worker"] == "codex"), None),
            "line": self.pet_line(),
        }
        target = self.config.status_file
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(target)

    # ----- internals ------------------------------------------------------------------

    def _can_run(self, worker: str, now: datetime, mode: str, now_override: bool) -> bool:
        state = self._worker(worker)
        if state["state"] != "available":
            return False
        if self.may_run is not None and not self.may_run(worker):
            return False
        if mode == "stub" or not self.config.caps_apply(now):
            return True
        if not now_override and not self.config.in_window(now.astimezone()):
            return False
        return self._runs_since(worker, now - timedelta(hours=24), real_only=True) < self.config.daily_cap

    def _cap_note(self, now: datetime, mode: str, now_override: bool) -> str:
        if mode == "stub" or not self.config.caps_apply(now):
            return ""
        if not now_override and not self.config.in_window(now.astimezone()):
            return f" Agents run only {_window_text(self.config)} until {self.config.caps_until}; `--now` runs one sooner."
        return f" Each agent gets {self.config.daily_cap} runs a day until {self.config.caps_until}."

    def _claim(self, task: dict[str, Any]) -> tuple[str | None, list[str]]:
        """Claim the task's files. Returns (why it must wait, newly claimed keys)."""
        repo = task["repo_path"]
        paths = json.loads(task["target_paths_json"]) or ["*"]
        wanted = [f"{repo}::{path}" for path in paths]
        with self._connect() as connection:
            connection.execute("begin immediate")
            active = connection.execute(
                "select resource_key, task_id from ari_conductor_claims where released_at is null"
            ).fetchall()
            mine = {row["resource_key"] for row in active if row["task_id"] == task["task_id"]}
            for row in active:
                if row["task_id"] == task["task_id"]:
                    continue
                for key in wanted:
                    if _overlaps(key, row["resource_key"]):
                        connection.execute("rollback")
                        return (
                            f"Its files overlap {row['task_id']}'s ({row['resource_key'].split('::', 1)[1]}).",
                            [],
                        )
            new = [key for key in wanted if key not in mine]
            for key in new:
                connection.execute(
                    "insert into ari_conductor_claims (claim_id, resource_key, task_id, claimed_at) values (?, ?, ?, ?)",
                    (f"claim-{uuid4().hex[:12]}", key, task["task_id"], self._now_iso()),
                )
            connection.execute("commit")
        return None, new

    def _release(self, task_id: str, *, only: Sequence[str] | None = None) -> None:
        with self._connect() as connection:
            if only is None:
                connection.execute(
                    "update ari_conductor_claims set released_at = ? where task_id = ? and released_at is null",
                    (self._now_iso(), task_id),
                )
            else:
                for key in only:
                    connection.execute(
                        "update ari_conductor_claims set released_at = ? where task_id = ? and resource_key = ? and released_at is null",
                        (self._now_iso(), task_id, key),
                    )

    def _branch(self, task: dict[str, Any]) -> str:
        return task["branch"] or f"coord/{task['task_id'].removeprefix('coord-')}"

    def _worktree(self, task: dict[str, Any]) -> Path:
        if task["worktree"] and Path(task["worktree"]).exists():
            return Path(task["worktree"])
        repo = Path(task["repo_path"])
        if not (repo / ".git").exists():
            raise ConductorError(f"{repo} isn't a git repository; set ARI_CONDUCTOR_REPO or use --repo.")
        suffix = "-review" if task["kind"] == "review" else ""
        path = self.config.builds_dir / f"{task['task_id']}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        branch_exists = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{self._branch(task)}"],
            capture_output=True, text=True, check=False,
        ).returncode == 0
        if task["kind"] == "review":
            command = ["git", "-C", str(repo), "worktree", "add", "--detach", str(path), task["branch"]]
        elif branch_exists:
            command = ["git", "-C", str(repo), "worktree", "add", str(path), self._branch(task)]
        else:
            command = ["git", "-C", str(repo), "worktree", "add", "-b", self._branch(task), str(path), self.config.base_ref]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
        if completed.returncode != 0:
            raise ConductorError(f"Couldn't make the worktree: {completed.stderr.strip() or completed.stdout.strip()}")
        return path

    def _commit(self, dispatch: _Dispatch, result: dict[str, Any]) -> bool:
        worktree = dispatch.worktree
        subprocess.run(["git", "-C", str(worktree), "add", "-A"], capture_output=True, text=True, check=False)
        staged = subprocess.run(["git", "-C", str(worktree), "diff", "--cached", "--quiet"],
                                capture_output=True, text=True, check=False)
        if staged.returncode == 0:
            # Nothing new now; an earlier run of this task may already have committed.
            ahead = subprocess.run(
                ["git", "-C", str(worktree), "rev-list", "--count", f"{self.config.base_ref}..HEAD"],
                capture_output=True, text=True, check=False,
            )
            return ahead.stdout.strip() not in ("", "0")
        title = _short(dispatch.task["objective"], 70)
        message = (
            f"{title}\n\n{result['summary']}\n\n"
            f"Built-By: {dispatch.worker} (ARI conductor, task {dispatch.task['task_id']}, "
            f"route rule {dispatch.route.rule})\n"
        )
        committed = subprocess.run(["git", "-C", str(worktree), "commit", "-q", "-m", message],
                                   capture_output=True, text=True, check=False)
        if committed.returncode != 0:
            raise ConductorError(f"Couldn't commit in {worktree}: {committed.stderr.strip()}")
        return True

    def _checkpoint(self, dispatch: _Dispatch, *, trigger: str, summary: str,
                    result: dict[str, Any] | None = None) -> None:
        run = dispatch.run
        assert run is not None
        ledger_task = self.ledger.get_task(dispatch.task["task_id"])
        assert ledger_task is not None
        self.ledger.record_boundary(
            task_id=dispatch.task["task_id"], attempt_id=dispatch.attempt_id, trigger=trigger,
            event_type=f"conductor.{trigger}",
            state=CheckpointState(
                objective=dispatch.task["objective"],
                success_criteria=tuple(ledger_task["success_criteria"]),
                completed_steps=({"worker": dispatch.worker, "summary": summary},),
                artifacts=tuple({"path": path} for path in (result or {}).get("files_changed", [])),
                verification_results=tuple({"command": cmd} for cmd in (result or {}).get("tests_run", [])),
                errors=({"limit": run.limit_message},) if run.limit_message else (),
                provider={"executor_id": f"conductor.{dispatch.worker}", "backend_id": f"{dispatch.worker}-cli",
                          "mode": run.mode, "session_ref": run.session_ref},
                capacity_observations=({"usage": _usage_record(dispatch)},),
                next_recommended_action=summary,
                provenance={"route_rule": dispatch.route.rule, "route_reason": dispatch.route.reason},
            ),
            event_payload={"summary": summary, "worker": dispatch.worker},
        )

    def _finish_ledger(self, dispatch: _Dispatch, *, status: str, outcome: str) -> None:
        ledger_task = self.ledger.get_task(dispatch.task["task_id"])
        assert ledger_task is not None
        run = dispatch.run
        assert run is not None
        result = run.result or {}
        self.ledger.record_result(
            task_id=dispatch.task["task_id"], attempt_id=dispatch.attempt_id,
            result=ExecutionResultContract(
                task_id=dispatch.task["task_id"], status=status,
                objective=dispatch.task["objective"], outcome=outcome,
                success_criteria_evaluation=({"met": status == "completed", "by": dispatch.worker},),
                artifacts=tuple({"path": path} for path in result.get("files_changed", [])),
                verification=tuple({"command": cmd} for cmd in result.get("tests_run", [])),
                unresolved_issues=tuple({"question": q} for q in result.get("open_questions", [])),
                recommended_next_action="Alec reviews the branch." if status == "completed" else None,
                provider_provenance=({"worker": dispatch.worker, "session_ref": run.session_ref},),
            ),
            final_checkpoint_id=str(ledger_task["latest_checkpoint_id"]),
        )

    def sessions_rotate(self, dispatch: _Dispatch, *, status: str, reason: str, next_worker: str) -> None:
        self.sessions.rotate_attempt(
            dispatch.attempt_id, next_executor_id=f"conductor.{next_worker}",
            next_backend_id=f"{next_worker}-cli", status=status, reason=reason,
        )

    def _record_run(self, dispatch: _Dispatch) -> None:
        record = _usage_record(dispatch)
        with self._connect() as connection:
            connection.execute(
                """
                insert into ari_conductor_runs (
                    run_id, task_id, attempt_id, worker, mode, status, started_at, ended_at,
                    duration_ms, exit_code, input_tokens, cached_input_tokens, output_tokens,
                    api_equivalent_usd, num_turns, session_ref, limit_message, usage_json
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["run_id"], record["task_id"], dispatch.attempt_id, record["worker"], record["mode"],
                    record["status"], record["started_at"], record["ended_at"], record["duration_ms"],
                    record["exit_code"], record["input_tokens"], record["cached_input_tokens"],
                    record["output_tokens"], record["api_equivalent_usd"], record["num_turns"],
                    record["session_ref"], record["limit_message"], json.dumps(record["raw_usage"]),
                ),
            )
        self.config.usage_log.parent.mkdir(parents=True, exist_ok=True)
        with self.config.usage_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({key: value for key, value in record.items() if key != "raw_usage"}) + "\n")

    def _refresh_workers(self) -> None:
        now = self.clock()
        for worker in WORKERS:
            state = self._worker(worker)
            if state["state"] == "limited" and state["limited_until"] and datetime.fromisoformat(state["limited_until"]) <= now:
                self._set_worker(worker, "available", until=None, reason=None)

    def _worker(self, worker: str) -> dict[str, Any]:
        row = self._one("select * from ari_conductor_workers where worker = ?", (worker,))
        return row or {"worker": worker, "state": "available", "limited_until": None, "reason": None}

    def _set_worker(self, worker: str, state: str, *, until: datetime | None, reason: str | None) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                insert into ari_conductor_workers (worker, state, limited_until, reason, updated_at)
                values (?, ?, ?, ?, ?)
                on conflict(worker) do update set state = excluded.state,
                    limited_until = excluded.limited_until, reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (worker, state, until.isoformat() if until else None, reason, self._now_iso()),
            )
        self._log("worker.state", worker=worker, state=state, until=until.isoformat() if until else None, reason=reason)

    def _recent_runs(self, *, hours: float) -> dict[str, int]:
        since = self.clock() - timedelta(hours=hours)
        return {worker: self._runs_since(worker, since, real_only=False) for worker in WORKERS}

    def _runs_since(self, worker: str, since: datetime, *, real_only: bool) -> int:
        sql = "select count(*) from ari_conductor_runs where worker = ? and started_at >= ?"
        if real_only:
            sql += " and mode = 'real'"
        return self._count(sql, (worker, since.isoformat()))

    def _last_summary(self, task_id: str) -> str | None:
        ledger_task = self.ledger.get_task(task_id)
        if ledger_task is None or ledger_task["latest_checkpoint_id"] is None:
            return None
        checkpoint = self.ledger.get_checkpoint(str(ledger_task["latest_checkpoint_id"]))
        return (checkpoint or {}).get("next_recommended_action")

    def _set(self, task_id: str, **changes: Any) -> None:
        if "result" in changes:
            changes["result_json"] = json.dumps(changes.pop("result"))
        changes["updated_at"] = self._now_iso()
        assignments = ", ".join(f"{column} = ?" for column in changes)
        with self._connect() as connection:
            connection.execute(
                f"update ari_conductor_tasks set {assignments} where task_id = ?",
                (*changes.values(), task_id),
            )
        if "status" in changes:
            self._log("task.status", task_id=task_id, status=changes["status"], note=changes.get("note"))

    def _task(self, task_ref: str) -> dict[str, Any]:
        ref = task_ref.strip()
        if not ref.startswith("coord-"):
            ref = f"coord-{ref}"
        rows = self._many("select * from ari_conductor_tasks where task_id like ?", (f"{ref}%",))
        if not rows:
            raise ConductorError(f"No conductor task matches {task_ref}.")
        if len(rows) > 1:
            raise ConductorError(f"{task_ref} matches more than one task; use more of the id.")
        return rows[0]

    def _pause_state(self) -> dict[str, Any]:
        state = _pause.get_pause_state()
        if self.is_paused() and not state["paused"]:
            return {"paused": True, "reason": "paused", "pausedAt": None}
        return state

    def _log(self, event: str, **fields: Any) -> None:
        self.config.event_log.parent.mkdir(parents=True, exist_ok=True)
        with self.config.event_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": self._now_iso(), "event": event, **fields}) + "\n")

    def _connect(self) -> sqlite3.Connection:
        connection = get_connection(self.db_path)
        connection.isolation_level = None
        return _AutoClose(connection)  # type: ignore[return-value]

    def _one(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        rows = self._many(sql, params)
        return rows[0] if rows else None

    def _many(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        connection = get_connection(self.db_path)
        try:
            return [dict(row) for row in connection.execute(sql, params).fetchall()]
        finally:
            connection.close()

    def _count(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        connection = get_connection(self.db_path)
        try:
            return int(connection.execute(sql, params).fetchone()[0])
        finally:
            connection.close()

    def _now_iso(self) -> str:
        return self.clock().isoformat()


class _AutoClose:
    """`with self._connect() as c:` runs statements in autocommit and closes afterwards."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def __enter__(self) -> sqlite3.Connection:
        return self.connection

    def __exit__(self, *exc: object) -> None:
        self.connection.close()


def guarded_changes(worktree: Path, base_ref: str) -> list[str]:
    """The files a branch changes that the scorekeeper can't judge: ARI's guardrails, the
    grader itself, how the tests run, and lines taken out of existing tests. A branch that
    touches any of them goes to Alec unscored."""
    changed = subprocess.run(
        ["git", "-C", str(worktree), "diff", "--name-only", f"{base_ref}...HEAD"],
        capture_output=True, text=True, check=False,
    ).stdout.split()
    guarded = [path for path in changed
               if path.startswith(PROTECTED_PATHS) or path.rsplit("/", 1)[-1] in PROTECTED_NAMES]
    return guarded + [path for path in _tests_rewritten(worktree, base_ref) if path not in guarded]


def _is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") or "/tests/" in path or (name.startswith("test_") and name.endswith(".py"))


def _tests_rewritten(worktree: Path, base_ref: str) -> list[str]:
    """Test files the branch takes lines out of: an existing test edited or deleted.

    Adding tests is scored as usual. Changing or removing one is not, because the suite
    is the grader: a branch could weaken the test that catches its own regression and
    still score "same".
    """
    numstat = subprocess.run(
        ["git", "-C", str(worktree), "diff", "--numstat", f"{base_ref}...HEAD"],
        capture_output=True, text=True, check=False,
    ).stdout
    rewritten = []
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and _is_test_file(parts[2]) and parts[1] not in ("0", "-"):
            rewritten.append(parts[2])
    return rewritten


def work_key(repo: Path, objective: str, target_paths: Sequence[str]) -> str:
    """Same repo, same job, same files: the same key, however it was typed."""
    normalized = re.sub(r"[^a-z0-9./_-]+", " ", objective.lower()).strip()
    normalized = re.sub(r"\s+", " ", normalized)
    material = json.dumps([str(repo), normalized, sorted(target_paths)])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _usage_record(dispatch: _Dispatch) -> dict[str, Any]:
    run = dispatch.run
    assert run is not None
    status = (
        "stopped_by_pause" if run.stopped_by_pause else
        "limited" if run.limit_message else
        "timed_out" if run.timed_out else
        "ok" if run.result is not None and run.exit_code == 0 else
        "failed"
    )
    return {
        "run_id": f"run-{uuid4().hex[:12]}",
        "task_id": dispatch.task["task_id"],
        "worker": dispatch.worker,
        "mode": run.mode,
        "review": dispatch.review,
        "status": status,
        "started_at": dispatch.started_at,
        "ended_at": datetime.now(UTC).isoformat(),
        "duration_ms": run.duration_ms,
        "exit_code": run.exit_code,
        "input_tokens": run.input_tokens,
        "cached_input_tokens": run.cached_input_tokens,
        "output_tokens": run.output_tokens,
        "api_equivalent_usd": run.api_equivalent_usd,
        "num_turns": run.num_turns,
        "session_ref": run.session_ref,
        "limit_message": run.limit_message,
        "raw_usage": run.usage,
    }


def _clean_path(path: str) -> str:
    return path.strip().lstrip("./").rstrip("/") or "*"


def _overlaps(left: str, right: str) -> bool:
    left_repo, left_path = left.split("::", 1)
    right_repo, right_path = right.split("::", 1)
    if left_repo != right_repo:
        return False
    if "*" in (left_path, right_path):
        return True
    return left_path == right_path or left_path.startswith(right_path + "/") or right_path.startswith(left_path + "/")


def _sql_list(values: Sequence[str]) -> str:
    return "(" + ", ".join(f"'{value}'" for value in values) + ")"


_IN_OPEN = _sql_list(OPEN_STATUSES)


def _display(worker: str | None) -> str:
    return {"claude": "Claude", "codex": "Codex"}.get(worker or "", worker or "?")


def _short(text: str, limit: int = 48) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _window_text(config: ConductorConfig) -> str:
    if config.window is None:
        return "any time"
    start, end = config.window
    return f"{start.strftime('%H:%M')} to {end.strftime('%H:%M')}"
