"""ARI's nightly self-improvement loop, on Alec's plans. Nothing here calls the API.

Each night launchd runs `python -m ari_core.nightly run` once (`ari-live setup` installs
it; it does nothing until `ari-live connect-builds`). The run takes one step:

1. An approved build waits: Claude Code builds it in its own worktree (the builder's
   claim and finish, so "ship it" works as before), ARI runs the tests itself, Codex
   reviews the branch read-only, and the scorekeeper scores it against main. A change
   that scores worse is dropped and never reaches Alec. One that touches ARI's
   guardrails waits for him unscored. Otherwise it waits as built, with the review and
   the score in its result, and the poller texts him once.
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
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from ari_memory.tables import BuildProposalRow
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ari_core.builder import RESULT_CHARS, Builder, BuildError
from ari_core.builds import APPROVED, BUILT, DECLINED, PROPOSED, STUCK
from ari_core.core.env import ari_home
from ari_core.core.paths import CONFIG_DIR
from ari_core.core.pause import is_paused
from ari_core.modules.conductor.conductor import REVIEW_PROMPT, guarded_changes
from ari_core.modules.conductor.workers import API_BILLING_KEYS, WorkerRun, run_worker

DEFAULT_RUNS_PER_AGENT = 3
# A night starts at noon: a run at 11 PM and its retry at 1 AM count against the same night.
NIGHT_STARTS_HOUR = 12
# How long after the last run the watchdog says the loop didn't run.
MISSED_AFTER = timedelta(hours=26)
RESULT_SCHEMA = CONFIG_DIR / "schemas" / "worker_result.json"
PROPOSAL_SCHEMA = CONFIG_DIR / "schemas" / "build_proposal.json"
BASE_REF = "origin/main"

BUILD_TAIL = """

When you are done, finish with only a JSON object that matches this schema, and nothing after it:
{schema}"""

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
        with self.session_factory() as session:
            # A build a dead run left `building` goes back to approved before anything else.
            self.builder.recover_abandoned(session, now=now)
            approved = session.scalars(
                select(BuildProposalRow).where(BuildProposalRow.status == APPROVED)
            ).first()
            waiting = session.scalars(
                select(BuildProposalRow).where(BuildProposalRow.status.in_((PROPOSED, BUILT)))
            ).first()
        if approved is not None:
            return "build", self._build(night, now)
        if waiting is not None:
            return "wait", f"“{waiting.title}” is waiting on Alec; nothing new tonight."
        return "evaluate", self._evaluate(night, now)

    # ----- build, review, score ---------------------------------------------------------

    def _build(self, night: Night, now: datetime) -> str:
        if not self._may_run(night, "claude"):
            return "Claude Code has used tonight's runs; the build waits for tomorrow."
        with self.session_factory() as session:
            claimed = self.builder.claim(session, now=now)
        if isinstance(claimed, str):
            return f"Didn't build: {claimed}."
        build_id = UUID(claimed["id"])
        worktree = Path(claimed["worktree"])
        schema = RESULT_SCHEMA.read_text(encoding="utf-8").strip()
        run = self._run("claude", night, prompt=claimed["instructions"] + BUILD_TAIL.format(schema=schema),
                        worktree=worktree, review=False, schema_path=RESULT_SCHEMA)
        if run.limit_message:
            with self.session_factory() as session:
                self.builder.give_back(session, build_id, reason=f"Waiting for Claude's plan: {run.limit_message}")
            return f"Claude Code hit its plan limit; “{claimed['title']}” waits for the next night."
        summary = (run.result or {}).get("summary") or ""
        if not run.ok:
            why = "it ran out of time" if run.timed_out else (
                run.stderr_tail.strip().splitlines()[-1] if run.stderr_tail.strip() else f"exit code {run.exit_code}")
            summary = f"Claude Code stopped: {why}. {summary}".strip()
        # The agent edits; ARI commits (the build tools have no git writes), then checks the
        # branch itself. The row stays `building` (not shippable, not announced) until the
        # review and the score are in.
        try:
            self._commit(worktree, claimed["title"], summary)
            if not run.ok:
                # A run that failed is never built, even if what it left passes: its work
                # stays committed on the branch for Alec to look at.
                raise BuildError(f"{summary} Its work so far is kept on {claimed['branch']}.")
            self.builder.verify(worktree, summary=summary or "none")
        except (BuildError, subprocess.TimeoutExpired) as error:
            self._settle(build_id, STUCK, str(error))
            return f"Couldn't finish “{claimed['title']}”: {error}"
        review = self._review(night, claimed, worktree)
        return self._gate(build_id, claimed, worktree, f"{summary or 'Built.'} {review}")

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

    def _review(self, night: Night, claimed: dict[str, Any], worktree: Path) -> str:
        if not self._may_run(night, "codex"):
            return "Codex review: not run, tonight's runs are used."
        schema = RESULT_SCHEMA.read_text(encoding="utf-8").strip()
        prompt = REVIEW_PROMPT.format(task_id=claimed["id"], branch=claimed["branch"], built_by="claude",
                                      objective=claimed["title"], base=BASE_REF, schema=schema)
        run = self._run("codex", night, prompt=prompt, worktree=worktree, review=True, schema_path=RESULT_SCHEMA)
        if run.limit_message:
            return f"Codex review: not run, Codex hit its plan limit ({run.limit_message[:80]})."
        if not run.ok or run.result is None:
            return "Codex review: didn't finish."
        return f"Codex review: {run.result['summary']}"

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
    try:
        loop = Loop(_session_factory(), builder, LoopSettings.from_env())
    except Exception as error:  # noqa: BLE001 - a night that can't start is still a failed night
        night = _could_not_start(error)
    else:
        night = loop.run()
    print(json.dumps(asdict(night), indent=1))
    return 1 if night.error else 0


def _could_not_start(error: Exception) -> Night:
    """Record a night that failed before it began (its database wouldn't open, say).

    Without a record the watchdog would see the previous night's and stay quiet until
    the loop had been silent for 26 hours.
    """
    now = datetime.now(tz=UTC).isoformat()
    night = Night(started_at=now, error=f"The loop couldn't start: {type(error).__name__}: {error}"[:500],
                  finished_at=now)
    state_dir = ari_home() / "state" / "loop"
    state_dir.mkdir(parents=True, exist_ok=True)
    _write(state_dir / "last-night.json", asdict(night))
    return night


if __name__ == "__main__":
    raise SystemExit(main())
