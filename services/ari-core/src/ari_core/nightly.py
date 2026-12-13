"""ARI's nightly self-improvement loop, on Alec's plans. Nothing here calls the API.

Each night launchd runs `python -m ari_core.nightly run` once (`ari-live setup` installs
it; it does nothing until `ari-live connect-builds`). The run takes one step:

1. An approved build waits: the loop claims it (the builder's claim, so "ship it" works
   as before) and hands it to the conductor as one task. Claude Code is asked first and
   builds it in the build's own worktree; if Claude Code is at its plan limit the task
   goes to Codex with the work so far, and back the same way. ARI runs the tests
   itself, the agent that didn't build the branch reviews it read-only, and the
   scorekeeper scores it against main. A change that scores worse is dropped and never
   reaches Alec. One that touches ARI's guardrails waits for him unscored. Otherwise it
   waits as built, with the review and the score in its result, and the poller texts
   him once. A build the conductor still holds from an earlier night (both agents
   limited, a restart, a review that had to wait) is picked up where it stopped, never
   started again.
2. Nothing approved and nothing waiting on Alec: Claude Code reads ARI's own records
   (`self_evaluation.evidence`) and the code, read-only, and proposes the one build that
   would help most. The poller texts him the proposal in the morning.

Both agents run with their plan logins: API keys are stripped from their environment
and from this process. Each agent runs at most ARI_LOOP_RUNS_PER_AGENT times a night
(3 by default). Every run is written to ~/ARI/state/loop/last-night.json, and a run that
failed or didn't happen reaches Alec by text through the watchdog.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from ari_memory.tables import BuildProposalRow
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ari_core.builder import RESULT_CHARS, Builder, BuildError
from ari_core.builds import APPROVED, BUILDING, BUILT, DECLINED, DONE, PROPOSED, SHIPPING, STUCK
from ari_core.core.env import ari_home
from ari_core.core.paths import CONFIG_DIR, DB_PATH
from ari_core.core.pause import is_paused
from ari_core.modules.conductor.conductor import Conductor, guarded_changes
from ari_core.modules.conductor.config import ConductorConfig
from ari_core.modules.conductor.router import WORKERS, other
from ari_core.modules.conductor.workers import API_BILLING_KEYS, WorkerRun, run_worker

DEFAULT_RUNS_PER_AGENT = 3
# A night starts at noon: a run at 11 PM and its retry at 1 AM count against the same night.
NIGHT_STARTS_HOUR = 12
# How long after the last run the watchdog says the loop didn't run.
MISSED_AFTER = timedelta(hours=26)
PROPOSAL_SCHEMA = CONFIG_DIR / "schemas" / "build_proposal.json"
BASE_REF = "origin/main"
# A build on Alec's list is one conductor task, entered under this key plus the build's id.
BUILD_KEY = "build:"
# Claude Code builds unless it can't take work; then the conductor gives the build to Codex.
FIRST_BUILDER = "claude"
NAMES = {"claude": "Claude Code", "codex": "Codex"}

EVALUATE_PROMPT = """You are ARI's nightly self-evaluation, running unattended and read-only in \
ARI's repository. Nobody will answer questions. Do not change any file.

ARI is Alec's personal AI operating system. Where it is heading, in order: a \
self-improvement loop that runs unattended (this one); the conductor routing work between \
Claude Code and Codex; a self-documentation machine that turns each building day into \
honest content; the pasture where the agents talk; later a local model. Principles: one \
brain, spine before surfaces, explainable, premium or nothing, fix problems where they \
start, failures reach Alec by text.

Here is what ARI's own records show from the last days (tool use and errors, what Alec \
asked for, what shipped and whether it is used, what the watchdog has open, spend):

{evidence}

Read docs/roadmap.md, AGENTS.md and the code these records point at. Then pick the ONE \
build that would help Alec most now: small enough for one unattended session, testable, \
and grounded in the records above, not a guess. Never propose anything that sends \
messages, spends money, or changes anything outside the repository.

Finish with only a JSON object that matches this schema, and nothing after it:
{schema}"""

Runner = Callable[..., WorkerRun]


class _HeldByAnotherRun(Exception):
    """The review is out with another run of the loop (or one that died and still holds
    its lease), so this run settles nothing."""

Scorer = Callable[[Path, str, str], dict[str, Any]]


@dataclass(slots=True)
class Night:
    started_at: str
    step: str = "none"
    outcome: str = ""
    runs: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    finished_at: str | None = None


@dataclass(slots=True)
class LoopSettings:
    home: Path
    runs_per_agent: int = DEFAULT_RUNS_PER_AGENT
    claude: str = "claude"
    codex: str = "codex"
    mode: str = "real"
    claude_settings: Path | None = CONFIG_DIR / "sandbox" / "claude-worker.json"
    timeout_seconds: int = 2 * 60 * 60
    # The conductor's own database, the one `ari coord` reads, so its status shows the build.
    conductor_db: Path = DB_PATH

    @classmethod
    def from_env(cls) -> LoopSettings:
        return cls(
            home=ari_home(),
            runs_per_agent=int(os.environ.get("ARI_LOOP_RUNS_PER_AGENT") or DEFAULT_RUNS_PER_AGENT),
            claude=os.environ.get("ARI_CLAUDE") or "claude",
            codex=os.environ.get("ARI_CODEX") or "codex",
        )

    @property
    def state_dir(self) -> Path:
        return self.home / "state" / "loop"


def score_against_main(repo: Path, branch: str, home: Path) -> dict[str, Any]:
    """The scorekeeper's verdict on a branch against main (both lanes, no model)."""
    from ari_core.modules.scorekeeper.__main__ import all_cases
    from ari_core.modules.scorekeeper.score import compare, score_ref

    cases = all_cases(home)
    return compare(score_ref(repo, BASE_REF, cases), score_ref(repo, branch, cases))


class Loop:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        builder: Builder,
        settings: LoopSettings,
        *,
        runner: Runner = run_worker,
        scorer: Scorer = score_against_main,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    ) -> None:
        self.session_factory = session_factory
        self.builder = builder
        self.settings = settings
        self.runner = runner
        self.scorer = scorer
        self.clock = clock

    # ----- the night --------------------------------------------------------------------

    def run(self) -> Night:
        now = self.clock()
        night = Night(started_at=now.isoformat(), runs=self._runs_tonight(now))
        try:
            night.step, night.outcome = self._step(night, now)
        except Exception as error:  # noqa: BLE001 - any failure is recorded and reaches Alec
            night.error = f"{type(error).__name__}: {error}"[:500]
        night.finished_at = self.clock().isoformat()
        self._save(night, now)
        return night

    def _step(self, night: Night, now: datetime) -> tuple[str, str]:
        if is_paused():
            return "paused", "ARI is paused; nothing ran."
        conductor = self._conductor(night)
        with self.session_factory() as session:
            # A build the conductor still holds is continued, not claimed again.
            held = self._held(session, conductor, now)
            # Any other build a dead run left `building` goes back to approved.
            self.builder.recover_abandoned(session, now=now)
            approved = session.scalars(
                select(BuildProposalRow).where(BuildProposalRow.status == APPROVED)
            ).first()
            waiting = session.scalars(
                select(BuildProposalRow).where(BuildProposalRow.status.in_((PROPOSED, BUILT)))
            ).first()
        if held is not None or approved is not None:
            return "build", self._build(night, now, conductor, held)
        if waiting is not None:
            return "wait", f"“{waiting.title}” is waiting on Alec; nothing new tonight."
        return "evaluate", self._evaluate(night, now)

    # ----- build, review, score ---------------------------------------------------------

    def _conductor(self, night: Night) -> Conductor:
        """The conductor, set up for the loop: its agents, its sandbox, its count of runs."""

        def counted(worker: str, **kwargs: Any) -> WorkerRun:
            night.runs[worker] = night.runs.get(worker, 0) + 1
            self._save(night, self.clock())  # counted before it starts, so a crash still counts
            return self.runner(worker, **kwargs)

        config = replace(
            ConductorConfig.from_env(),
            ari_home=self.settings.home, default_repo=self.builder.source, base_ref=BASE_REF,
            worker_mode=self.settings.mode, claude_command=self.settings.claude,
            codex_command=self.settings.codex, run_timeout_seconds=self.settings.timeout_seconds,
            # The loop scores the build itself (`_gate`), and Claude Code always runs sandboxed.
            score_builds=False, claude_settings=self.settings.claude_settings,
        )
        return Conductor(self.settings.conductor_db, config=config, clock=self.clock, runner=counted,
                         is_paused=is_paused, may_run=lambda worker: self._may_run(night, worker))

    def _held(self, session: Session, conductor: Conductor, now: datetime) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The build the conductor still holds from an earlier run, with its task.

        Its work is in its worktree and its runs are in the ledger, so it is continued from
        there. A task whose build is already settled (the run died between the two writes)
        is closed here instead.
        """
        found = None
        for task in conductor.open_tasks(BUILD_KEY):
            row = session.get(BuildProposalRow, UUID(task["work_key"].removeprefix(BUILD_KEY)))
            if row is not None and row.status in (APPROVED, BUILDING) and row.branch and found is None:
                # built_at marks when building started; now, so it isn't taken for abandoned.
                row.status, row.built_at = BUILDING, now
                session.commit()
                found = ({
                    "id": str(row.id), "title": row.title, "why": row.why, "brief": row.brief or row.title,
                    "branch": row.branch,
                    "worktree": task["worktree"] or str(self.builder.builds_dir / row.branch.removeprefix("ari/")),
                }, task)
            elif row is None or row.status not in (APPROVED, BUILDING):
                self._close(conductor, task["task_id"],
                            accepted=row is not None and row.status in (BUILT, SHIPPING, DONE))
        return found

    def _build(self, night: Night, now: datetime, conductor: Conductor,
               held: tuple[dict[str, Any], dict[str, Any]] | None) -> str:
        if held is None:
            if not any(self._may_run(night, worker) for worker in WORKERS):
                return "Both agents have used tonight's runs; the build waits for tomorrow."
            with self.session_factory() as session:
                claimed = self.builder.claim(session, now=now)
            if isinstance(claimed, str):
                return f"Didn't build: {claimed}."
            # One task per build, under the build's own id: entering it again (a second run
            # tonight, a restart) returns this task instead of starting another.
            task = conductor.add(
                claimed["title"], repo=self.builder.source,
                criteria=(claimed["brief"], f"Why Alec approved it: {claimed['why'] or '-'}"),
                key=f"{BUILD_KEY}{claimed['id']}", branch=claimed["branch"],
                worktree=Path(claimed["worktree"]), first=FIRST_BUILDER,
            )["task"]
        else:
            claimed, task = held
        build_id, title, task_id = UUID(claimed["id"]), claimed["title"], task["task_id"]
        worktree = Path(claimed["worktree"])

        outcomes = []
        if task["status"] in ("queued", "running"):
            # A task still `running` is one an earlier run left: the tick puts it back once
            # its lease has expired, and leaves it alone while someone may still hold it.
            outcomes = [o for o in conductor.tick(now_override=True, only=task_id) if o.task_id in (task_id, "-")]
            task = conductor.task(task_id)
        said = outcomes[-1].message if outcomes else ""
        if task["status"] == "running" or any(o.status == "busy" for o in outcomes):
            # Another run of the loop has it, or one that died still holds its lease. Either
            # way the build's row is that run's to settle, so it is left as it is.
            return f"“{title}” is held by an earlier run that hasn't settled; nothing new tonight. {said}".strip()
        if task["status"] == "queued":
            limited = [NAMES[o.worker] for o in outcomes if o.status == "handed_off" and o.worker]
            why = (f"{' and '.join(limited)} hit {'their plan limits' if len(limited) > 1 else 'its plan limit'}"
                   if limited else said or "no agent could take it")
            with self.session_factory() as session:
                self.builder.give_back(session, build_id, reason=f"Waiting for an agent, with the work so far kept: {why}")
            return f"“{title}” waits for the next night, with its work so far kept: {why}"

        worker = task["built_by"] or task["route_worker"] or FIRST_BUILDER
        summary = str((json.loads(task["result_json"]) if task["result_json"] else {}).get("summary") or "")
        if task["status"] != "built":
            # The run failed, changed nothing or needs Alec. ARI commits whatever it left, so
            # the work is kept on the branch for him to look at, and the build is stuck.
            try:
                self._commit(worktree, title, summary)
            except BuildError:
                pass
            note = str(task["note"] or task["status"]).rstrip(".").removeprefix(f"{worker} failed: ")
            why = f"{NAMES[worker]} didn't finish: {note}."
            if task["status"] == "failed" and "kept on" not in why:
                why += f" Its work so far is kept on {claimed['branch']}."
            self._settle(build_id, STUCK, why)
            self._close(conductor, task_id, accepted=False)
            return f"Couldn't finish “{title}”: {why}"
        # The conductor committed the agent's work (the agents have no git writes); ARI checks
        # the branch itself. The row stays `building` (not shippable, not announced) until
        # the review and the score are in.
        try:
            self.builder.verify(worktree, summary=summary or "none")
        except (BuildError, subprocess.TimeoutExpired) as error:
            self._settle(build_id, STUCK, str(error))
            self._close(conductor, task_id, accepted=False)
            return f"Couldn't finish “{title}”: {error}"
        try:
            review = self._review(conductor, task, now)
        except _HeldByAnotherRun:
            return f"“{title}” is held by an earlier run that hasn't settled its review; nothing new tonight."
        if review is None:
            return (f"{NAMES[worker]} built “{title}”. {NAMES[other(worker)]} can't review it tonight, "
                    "so it is held, unannounced, for one more night.")
        # Who built it, and why when it wasn't the agent asked first.
        built = f"Built by {NAMES[worker]}" + (
            "." if worker == FIRST_BUILDER else f", because {NAMES[other(worker)]} couldn't take work.")
        message = self._gate(build_id, claimed, worktree, f"{built} {summary or 'Built.'} {review}")
        with self.session_factory() as session:
            row = session.get(BuildProposalRow, build_id)
            accepted = row is not None and row.status == BUILT
        self._close(conductor, task_id, accepted=accepted)
        return message

    def _close(self, conductor: Conductor, task_id: str, *, accepted: bool) -> None:
        """The build list holds the result now; the conductor's task is finished with."""
        review = conductor.review_of(task_id)
        if review is not None and review["status"] == "queued":
            conductor.drop(review["task_id"], note="The nightly loop settled the build without this review.")
        status = conductor.task(task_id)["status"]
        if accepted and status in ("built", "needs_you"):
            conductor.done(task_id, note="On Alec's build list as built; “ship it” decides it from here.")
        elif status in ("queued", "built", "needs_you"):
            conductor.drop(task_id, note="Settled on Alec's build list by the nightly loop.")

    def _commit(self, worktree: Path, title: str, summary: str) -> None:
        run = self.builder.run
        run(["git", "-C", str(worktree), "add", "-A"])
        if run(["git", "-C", str(worktree), "diff", "--cached", "--quiet"]).returncode == 0:
            return  # nothing new to commit (the agent may have committed itself)
        message = f"{title}\n\n{summary or 'Built by the nightly loop.'}\n\nCo-Authored-By: Claude <noreply@anthropic.com>"
        committed = run(["git", "-C", str(worktree), "commit", "-q", "-m", message])
        if committed.returncode != 0:
            raise BuildError(f"ARI couldn't commit the work: {(committed.stderr or committed.stdout).strip()[-300:]}")

    def _settle(self, build_id: UUID, status: str, result: str) -> None:
        """The one write that makes a build visible: built, stuck or dropped, with its result."""
        with self.session_factory() as session:
            row = session.get(BuildProposalRow, build_id)
            assert row is not None
            row.status, row.result, row.built_at = status, result.strip()[:RESULT_CHARS], self.clock()
            session.commit()
        self.builder._save_state(last_built_at=self.clock().isoformat())

    def _review(self, conductor: Conductor, task: dict[str, Any], now: datetime) -> str | None:
        """The other agent's verdict on the branch, or None when the build should wait for it.

        The conductor only ever gives a review to the agent that didn't build the branch.
        When that agent can't take work tonight, the build is held one night for it; if it
        still can't the next night, the build goes to Alec marked as not reviewed.
        """
        name = NAMES[other(task["built_by"])]
        review = conductor.review_of(task["task_id"])
        waited = review is not None and self._night_of(datetime.fromisoformat(review["created_at"])) != self._night_of(now)
        if review is None:
            review = conductor.review(task["task_id"])
        if review["status"] in ("queued", "running"):
            conductor.tick(now_override=True, only=review["task_id"])
            review = conductor.task(review["task_id"])
        if review["status"] == "running":
            raise _HeldByAnotherRun
        if review["status"] == "done":
            return f"{name} review: {review['note']}"
        if review["status"] in ("failed", "dropped"):
            return f"{name} review: didn't finish."
        if not waited:
            return None
        if review["status"] == "queued":
            conductor.drop(review["task_id"], note=f"{name} couldn't take work two nights running.")
        return f"{name} review: not run, {name} couldn't take work two nights running."

    def _gate(self, build_id: UUID, claimed: dict[str, Any], worktree: Path, result: str) -> str:
        guarded = guarded_changes(worktree, BASE_REF)
        if guarded:
            score = f"Not scored: it changes ARI's guardrails ({', '.join(guarded[:3])}), so it's yours to judge."
        else:
            try:
                verdict = self.scorer(self.builder.source, claimed["branch"], self.settings.home)
            except (RuntimeError, OSError) as error:
                verdict = None
                score = f"Not scored: {error}"
            if verdict is not None:
                old, new = verdict["old"], verdict["new"]
                score = (f"Scored {verdict['verdict']} against main: tests {old['tests_passed']} to "
                         f"{new['tests_passed']} passing, scenarios {old['scenarios_met']} to {new['scenarios_met']}.")
                if verdict["verdict"] == "worse":
                    # Dropped, never shown: a worse change doesn't reach Alec as "built".
                    self._settle(build_id, DECLINED,
                                 f"Dropped by the nightly loop. {score} {'; '.join(verdict['worse'][:3])}")
                    return f"“{claimed['title']}” scored worse than main and was dropped."
        self._settle(build_id, BUILT, f"{result} {score}")
        return f"Built “{claimed['title']}” on {claimed['branch']}. {result} {score}"

    # ----- evaluate ---------------------------------------------------------------------

    def _evaluate(self, night: Night, now: datetime) -> str:
        from ari_core.self_evaluation import evidence, propose

        if not self._may_run(night, "claude"):
            return "Claude Code has used tonight's runs; no evaluation."
        with self.session_factory() as session:
            records = evidence(session, now=now, home=self.settings.home)
        schema = PROPOSAL_SCHEMA.read_text(encoding="utf-8").strip()
        prompt = EVALUATE_PROMPT.format(evidence=json.dumps(records, indent=1, default=str)[:20000], schema=schema)
        run = self._run("claude", night, prompt=prompt, worktree=self.builder.source, review=True,
                        schema_path=PROPOSAL_SCHEMA)
        if run.limit_message:
            return f"Claude Code hit its plan limit; no evaluation tonight ({run.limit_message[:80]})."
        proposal = _proposal(run)
        if proposal is None or run.exit_code != 0 or run.timed_out:
            raise RuntimeError("the evaluation didn't return a proposal" + (
                f": {run.stderr_tail.strip().splitlines()[-1]}" if run.stderr_tail.strip() else ""))
        with self.session_factory() as session:
            return propose(session, title=proposal["title"], why=proposal["why"], brief=proposal["brief"], now=now)

    # ----- runs, caps and the record ----------------------------------------------------

    def _run(self, worker: str, night: Night, **kwargs: Any) -> WorkerRun:
        night.runs[worker] = night.runs.get(worker, 0) + 1
        self._save(night, self.clock())  # counted before it starts, so a crash still counts
        return self.runner(worker, mode=self.settings.mode, claude_executable=self.settings.claude,
                           codex_executable=self.settings.codex, timeout_seconds=self.settings.timeout_seconds,
                           is_paused=is_paused, claude_settings=self.settings.claude_settings, **kwargs)

    def _may_run(self, night: Night, worker: str) -> bool:
        return night.runs.get(worker, 0) < self.settings.runs_per_agent

    def _night_of(self, when: datetime) -> str:
        return (when.astimezone() - timedelta(hours=NIGHT_STARTS_HOUR)).date().isoformat()

    def _runs_tonight(self, now: datetime) -> dict[str, int]:
        try:
            saved = json.loads((self.settings.state_dir / "runs.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return dict(saved.get("runs") or {}) if saved.get("night") == self._night_of(now) else {}

    def _save(self, night: Night, now: datetime) -> None:
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        _write(self.settings.state_dir / "runs.json", {"night": self._night_of(now), "runs": night.runs})
        _write(self.settings.state_dir / "last-night.json", asdict(night))


def _write(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    temporary.replace(path)


def _proposal(run: WorkerRun) -> dict[str, str] | None:
    """The proposal from Claude's structured output, or from the JSON at the end of its text."""
    from ari_core.modules.conductor.workers import _last_json_object

    candidates: list[dict[str, Any] | None] = [run.result]
    payload = _last_json_object(run.raw_text)
    if payload is not None:
        candidates += [payload.get("structured_output") if isinstance(payload.get("structured_output"), dict) else None,
                       _last_json_object(str(payload.get("result") or ""))]
    for candidate in candidates:
        if candidate and all(str(candidate.get(key) or "").strip() for key in ("title", "why", "brief")):
            return {key: str(candidate[key]).strip() for key in ("title", "why", "brief")}
    return None


def last_night(home: Path | None = None) -> dict[str, Any] | None:
    try:
        return json.loads(((home or ari_home()) / "state" / "loop" / "last-night.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def main(argv: list[str] | None = None) -> int:
    from ari_core.builder import _session_factory
    from ari_core.core.env import load_local_env

    parser = argparse.ArgumentParser(prog="ari_core.nightly")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Run tonight's step: build what Alec approved, or propose the next build.")
    commands.add_parser("status", help="Print what the last night did.")
    args = parser.parse_args(argv)
    load_local_env()
    # The loop runs on Alec's plans. Nothing it starts may bill the API.
    for key in API_BILLING_KEYS:
        os.environ.pop(key, None)
    if args.command == "status":
        print(json.dumps(last_night(), indent=1))
        return 0
    builder = Builder.connected()
    if builder is None:
        print("The loop is off: `ari-live connect-builds` turns it on.")
        return 0
    night = Loop(_session_factory(), builder, LoopSettings.from_env()).run()
    print(json.dumps(asdict(night), indent=1))
    return 1 if night.error else 0


if __name__ == "__main__":
    raise SystemExit(main())
