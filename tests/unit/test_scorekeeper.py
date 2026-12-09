"""The scorekeeper: replay cases from real conversations, and old-vs-new verdicts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from ari_core.modules.scorekeeper.cases import append_new, extract, load
from ari_core.modules.scorekeeper.score import Card, compare, score_ref


def _say(role: str, text: str) -> dict:
    return {"role": role, "content": [{"type": "text", "text": text}]}


def test_a_request_alec_corrected_is_not_accepted() -> None:
    cases = extract("imessage", [
        _say("user", "what's on my plate?"), _say("assistant", "Three things."),
        _say("user", "remind me at 5"), _say("assistant", "Done, 5 AM."),
        _say("user", "no, 5 PM"), _say("assistant", "Fixed: 5 PM."),
    ])
    assert [(case["message"], case["accepted"]) for case in cases] == [
        ("what's on my plate?", True), ("remind me at 5", False), ("no, 5 PM", True),
    ]
    assert cases[1]["ari_said_before"] == "Three things."


def test_harvest_keeps_each_request_once(tmp_path: Path) -> None:
    path = tmp_path / "cases.jsonl"
    cases = extract("imessage", [_say("user", "hi"), _say("assistant", "Hi.")])
    assert append_new(path, cases) == 1
    assert append_new(path, cases) == 0
    assert len(load(path)) == 1


def _card(ref: str, *, passed: int = 10, failed: tuple[str, ...] = (), replay: dict | None = None) -> Card:
    return Card(ref=ref, commit=ref, tests_passed=passed, tests_failed=list(failed), replay=replay or {})


def test_a_newly_failing_test_makes_the_change_worse() -> None:
    result = compare(_card("old"), _card("new", passed=9, failed=("t::a",)))
    assert result["verdict"] == "worse"
    assert result["worse"] == ["test now fails: t::a"]


def test_removed_tests_count_as_worse() -> None:
    assert compare(_card("old"), _card("new", passed=7))["verdict"] == "worse"


def test_a_missed_scenario_is_worse_and_a_changed_real_answer_is_only_flagged() -> None:
    old = _card("old", replay={
        "s": {"met": True, "route": "ari", "reply": "ok", "error": None, "accepted": True},
        "r": {"met": None, "route": "brain", "reply": "(brain)", "error": None, "accepted": True},
    })
    new = _card("new", replay={
        "s": {"met": False, "route": "brain", "reply": "(brain)", "error": None, "accepted": True},
        "r": {"met": None, "route": "ari", "reply": "Approved", "error": None, "accepted": True},
    })
    result = compare(old, new)
    assert result["verdict"] == "worse"
    assert result["worse"] == ["scenario s no longer met"]
    assert result["answers_changed"] == ["r"]


def test_replay_runs_each_version_with_its_own_code(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    cases = [{"id": "stop", "message": "ARI stop", "expect": {"route": "ari", "reply_contains": "Paused"}}]
    card = score_ref(repo, head, cases, run_tests=False)
    assert card.replay_error is None, card.replay_error
    assert card.replay["stop"]["met"] is True
    json.dumps(card.to_dict())


def test_a_deleted_test_swapped_for_a_trivial_one_is_worse() -> None:
    # The count stays level and nothing is "newly failing", but the test that broke is gone.
    old = Card(ref="old", commit="old", tests_passed=2, tests_passed_names=["t::real", "t::other"])
    new = Card(ref="new", commit="new", tests_passed=2, tests_passed_names=["t::other", "t::trivial"])
    result = compare(old, new)
    assert result["verdict"] == "worse"
    assert result["worse"] == ["test that passed is gone (removed, renamed or skipped): t::real"]


def test_a_test_that_now_fails_is_reported_once_not_also_as_gone() -> None:
    old = Card(ref="old", commit="old", tests_passed=1, tests_passed_names=["t::a"])
    new = Card(ref="new", commit="new", tests_passed=0, tests_failed=["t::a"])
    assert compare(old, new)["worse"] == ["test now fails: t::a"]


def test_added_tests_alone_are_not_worse() -> None:
    old = Card(ref="old", commit="old", tests_passed=1, tests_passed_names=["t::a"])
    new = Card(ref="new", commit="new", tests_passed=2, tests_passed_names=["t::a", "t::b"])
    assert compare(old, new)["verdict"] == "same"
