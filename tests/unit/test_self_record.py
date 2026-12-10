from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ari_core import self_record
from ari_core.local_model import LocalModelUnavailable

NOW = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)


def test_events_round_trip_and_age_out(tmp_path):
    path = tmp_path / "events.jsonl"
    self_record.note_event("brain_offline", "old", now=NOW - timedelta(days=2), path=path)
    self_record.note_event("brain_offline", "new", now=NOW, path=path)
    path.open("a").write("not json\n")
    events = self_record.events_since(NOW - timedelta(days=1), path=path)
    assert [e["detail"] for e in events] == ["new"]


def test_note_event_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    self_record.note_event("x", "y", path=blocker / "nested" / "events.jsonl")


def test_local_model_writes_the_entry_from_the_facts(tmp_path):
    saved = {}
    path = tmp_path / "events.jsonl"
    self_record.note_event("brain_offline", "plan failed", now=NOW, path=path)
    prompts = []

    def complete(system, prompt):
        prompts.append(prompt)
        return "I shipped v1.1 today."

    body = self_record.record_day(
        now=NOW,
        builds=[{"release": "v1.1", "shipped": "Wed Dec 9", "changes": [{"what": "plan brain", "why": ""}]}],
        tools_used={"get_open_loops": 3},
        save=lambda title, text: saved.update(title=title, text=text),
        complete=complete,
        events_file=path,
    )
    assert body == "I shipped v1.1 today."
    assert "Shipped v1.1" in prompts[0] and "get_open_loops (3)" in prompts[0] and "local model" in prompts[0]
    assert saved["title"].startswith("ARI's record: ")
    assert "Written by ARI's local model" in saved["text"]


def test_without_the_local_model_the_plain_facts_are_kept(tmp_path):
    saved = {}

    def down(system, prompt):
        raise LocalModelUnavailable("off")

    body = self_record.record_day(
        now=NOW, builds=[], tools_used={"recall": 1}, save=lambda t, x: saved.update(text=x),
        complete=down, events_file=tmp_path / "none.jsonl",
    )
    assert body == "Tools used: recall (1)."
    assert "plain facts" in saved["text"]


def test_an_empty_day_still_gets_an_entry(tmp_path):
    body = self_record.record_day(
        now=NOW, builds=[], tools_used={}, save=lambda t, x: None,
        complete=lambda s, p: "unused", events_file=tmp_path / "none.jsonl",
    )
    assert body.startswith("Nothing to record")
