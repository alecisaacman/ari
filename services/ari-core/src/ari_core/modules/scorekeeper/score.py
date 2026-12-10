"""Score one version of ARI, and compare two: is the new one better, the same, or worse?

A card for a git ref holds two lanes, both free:

- tests: the whole suite, run in a throwaway worktree of that ref;
- replay: Alec's real past requests (kept on his Mac) plus the scenarios in
  evals/replay/scenarios.json, each sent through that version's conversation code
  with a recorder in place of the model (replay_runner.py).

`compare` calls a change worse when a test that passed now fails or is gone (deleted,
renamed or skipped), fewer tests pass, a scenario the old version met is now missed, or a request that worked now crashes. A
worse change never reaches Alec. A real request whose answer changed is listed for him
to look at, since the change may be the point.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ElementTree
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

RUNNER = Path(__file__).with_name("replay_runner.py")
TEST_TIMEOUT_SECONDS = 30 * 60


@dataclass
class Card:
    ref: str
    commit: str
    tests_passed: int = 0
    tests_passed_names: list[str] = field(default_factory=list)
    tests_failed: list[str] = field(default_factory=list)
    tests_error: str | None = None
    replay: dict[str, dict[str, Any]] = field(default_factory=dict)
    replay_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def scenarios_met(self) -> int:
        return sum(1 for case in self.replay.values() if case.get("met") is True)


def test_command() -> list[str]:
    raw = os.environ.get("ARI_SCORE_TEST_COMMAND")
    return shlex.split(raw) if raw else [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]


def score_ref(repo: Path, ref: str, cases: list[dict[str, Any]], *, run_tests: bool = True) -> Card:
    """Check out `ref` in a throwaway worktree and score it."""
    commit = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    card = Card(ref=ref, commit=commit[:12])
    with tempfile.TemporaryDirectory(prefix="ari-score-") as scratch:
        worktree = Path(scratch) / "tree"
        _git(repo, "worktree", "add", "--detach", "--quiet", str(worktree), commit)
        try:
            if run_tests:
                _run_tests(worktree, Path(scratch) / "junit.xml", card)
            _replay(worktree, cases, Path(scratch), card)
        finally:
            _git(repo, "worktree", "remove", "--force", str(worktree))
    return card


def _run_tests(worktree: Path, junit: Path, card: Card) -> None:
    try:
        done = subprocess.run([*test_command(), f"--junitxml={junit}"], cwd=worktree, capture_output=True,
                              text=True, timeout=TEST_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        card.tests_error = "the tests ran out of time"
        return
    if not junit.exists():
        card.tests_error = "the tests didn't run"
        return
    for case in ElementTree.parse(junit).getroot().iter("testcase"):
        name = f"{case.get('classname')}::{case.get('name')}"
        if case.find("failure") is not None or case.find("error") is not None:
            card.tests_failed.append(name)
        elif case.find("skipped") is None:
            card.tests_passed += 1
            card.tests_passed_names.append(name)
    # pytest exits 1 when tests fail and 5 when there are none. Any other failure, or a 1
    # with no failing test (a
    # session hook like the protected-state guard in tests/conftest.py failed the run),
    # is something the per-test comparison can't see, so the version can't be scored.
    if done.returncode not in (0, 1, 5) or (done.returncode == 1 and not card.tests_failed):
        tail = (done.stdout.strip().splitlines() or [""])[-1][:200]
        card.tests_error = f"the test run failed outside any test (exit {done.returncode}): {tail}"


def _replay(worktree: Path, cases: list[dict[str, Any]], scratch: Path, card: Card) -> None:
    if not cases or not (worktree / "services" / "ari-core" / "src").is_dir():
        return  # nothing to replay, or not an ARI checkout (another repo the conductor works on)
    cases_file, out = scratch / "cases.json", scratch / "outcomes.json"
    cases_file.write_text(json.dumps(cases), encoding="utf-8")
    env = {**os.environ, "ARI_HOME": str(scratch / "home")}
    env.pop("ANTHROPIC_API_KEY", None)  # the replay never reaches a model; make sure of it
    done = subprocess.run(
        [sys.executable, "-I", str(RUNNER), "--src", str(worktree), "--cases", str(cases_file), "--out", str(out)],
        cwd=scratch, capture_output=True, text=True, timeout=600, check=False, env=env,
    )
    if done.returncode != 0 or not out.exists():
        card.replay_error = (done.stderr.strip().splitlines() or ["the replay didn't run"])[-1][:300]
        return
    by_id = {case["id"]: case for case in cases}
    for outcome in json.loads(out.read_text(encoding="utf-8")):
        case = by_id[outcome["id"]]
        outcome["met"] = _met(case.get("expect"), outcome)
        outcome["accepted"] = case.get("accepted", True)
        card.replay[outcome["id"]] = outcome


def _met(expect: dict[str, Any] | None, outcome: dict[str, Any]) -> bool | None:
    if not expect:
        return None  # a real request: judged against the other version, not a fixed answer
    if outcome.get("error"):
        return False
    if "route" in expect and outcome.get("route") != expect["route"]:
        return False
    wanted = expect.get("reply_contains")
    return not (wanted and wanted.lower() not in str(outcome.get("reply") or "").lower())


def compare(old: Card, new: Card) -> dict[str, Any]:
    worse: list[str] = []
    better: list[str] = []
    changed: list[str] = []
    for card in (old, new):
        if card.tests_error or card.replay_error:
            worse.append(f"{card.ref} couldn't be scored: {card.tests_error or card.replay_error}")
    newly_failing = sorted(set(new.tests_failed) - set(old.tests_failed))
    fixed = sorted(set(old.tests_failed) - set(new.tests_failed))
    worse += [f"test now fails: {name}" for name in newly_failing]
    # A test that passed and is now gone (deleted, renamed or skipped) counts against the
    # change: otherwise a branch could delete the test it broke and add a trivial one.
    gone = sorted(set(old.tests_passed_names) - set(new.tests_passed_names) - set(new.tests_failed))
    worse += [f"test that passed is gone (removed, renamed or skipped): {name}" for name in gone]
    if new.tests_passed < old.tests_passed and not newly_failing and not gone:
        worse.append(f"fewer tests pass ({old.tests_passed} before, {new.tests_passed} now): were tests removed or skipped?")
    better += [f"test now passes: {name}" for name in fixed]
    for case_id, before in old.replay.items():
        after = new.replay.get(case_id)
        if after is None:
            continue
        if after.get("error") and not before.get("error"):
            worse.append(f"request {case_id} now crashes: {after['error']}")
        elif before.get("met") is True and after.get("met") is False:
            worse.append(f"scenario {case_id} no longer met")
        elif before.get("met") is False and after.get("met") is True:
            better.append(f"scenario {case_id} now met")
        elif before.get("met") is None and before.get("accepted") and (
            before.get("route"), before.get("reply")) != (after.get("route"), after.get("reply")):
            changed.append(case_id)
    verdict = "worse" if worse else "better" if better else "same"
    return {
        "verdict": verdict,
        "old": {"ref": old.ref, "commit": old.commit, "tests_passed": old.tests_passed,
                "tests_failed": len(old.tests_failed), "scenarios_met": old.scenarios_met},
        "new": {"ref": new.ref, "commit": new.commit, "tests_passed": new.tests_passed,
                "tests_failed": len(new.tests_failed), "scenarios_met": new.scenarios_met},
        "worse": worse, "better": better, "answers_changed": changed,
    }


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=120, check=False)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout
