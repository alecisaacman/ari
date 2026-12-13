"""ARI's own record: what ARI did, built, and decided, written by ARI's local model.

This is raw material for the self-documentation machine, not the polished Day N story:
the build-day story and its script still come from the main brain and Alec's approval.
Each day ARI keeps one plain entry with what shipped, which tools were used, and where its
brain ran (on the plan, offline on the local model, or not at all), so its own history
is written down from real output as it happens.

The local model writes the entry. If it isn't running, ARI keeps a plain list of the same
facts instead, so a day is never lost. Entries are saved as ARI notes titled
"ARI's record: <date>", and `python -m ari_core.self_record write` adds today's.

The nightly self-improvement loop adds each night's own record here too (`note_night`),
so the day's entry says what the loop built, proposed or failed at, and the hub's Growth
page lists the nights it worked on a build (`build_days`).
"""
from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ari_core.core import paths as core_paths
from ari_core.local_model import LocalModelUnavailable
from ari_core.local_model import complete as local_complete

EVENTS_FILE = "ari-events.jsonl"
# One night of the self-improvement loop, as the loop recorded it.
NIGHT = "night"
AGENT_NAMES = {"claude": "Claude Code", "codex": "Codex"}
TITLE_PREFIX = "ARI's record: "

RECORD_SYSTEM = """You are ARI, Alec's personal AI operating system, keeping your own \
record of your day. Write in the first person, as ARI. Use only the facts given; never \
add, guess or round up. Plain sentences, no headings, no lists, no emoji, no \
exclamation points, no hype. Say what shipped, what you were used for, and anything that \
failed and how you handled it. Under 150 words."""


def events_path() -> Path:
    return core_paths.LOGS_DIR / EVENTS_FILE


# A demo turns parts of ARI off on purpose; those failures aren't ARI's day.
_muted: ContextVar[bool] = ContextVar("ari_events_muted", default=False)


@contextmanager
def muted() -> Iterator[None]:
    """No events are logged inside this block (demos staging a failure)."""
    token = _muted.set(True)
    try:
        yield
    finally:
        _muted.reset(token)


def note_event(
    kind: str, detail: str, *, now: datetime | None = None, path: Path | None = None, **more: Any
) -> None:
    """Add one line to ARI's event log. Never raises: a log must not break a reply."""
    if _muted.get():
        return
    entry = {"at": (now or datetime.now(tz=UTC)).isoformat(), "kind": kind, "detail": detail[:500], **more}
    target = path or events_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, default=str) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def note_night(night: Mapping[str, Any], *, night_of: str, path: Path | None = None) -> None:
    """Add one night of the self-improvement loop to the event log, as the loop recorded it.

    `night` is the loop's own record (what `last-night.json` holds) and `night_of` the
    date the night belongs to, so a retry after midnight stays with its night.
    """
    try:
        at = datetime.fromisoformat(str(night.get("finished_at") or night.get("started_at")))
    except ValueError:
        at = datetime.now(tz=UTC)
    note_event(
        NIGHT, str(night.get("error") or night.get("outcome") or ""), now=at, path=path,
        night=night_of, step=str(night.get("step") or "none"), failed=bool(night.get("error")),
        runs=dict(night.get("runs") or {}),
    )


def build_days(*, path: Path | None = None, limit: int = 30) -> list[dict[str, Any]]:
    """The nights the loop worked on a build, newest first, for the Growth page.

    One entry a night: its last run, so a retry replaces the attempt before it. A night
    that only waited, proposed or was paused isn't a build day.
    """
    nights: dict[str, dict[str, Any]] = {}
    for event in events_since(datetime.min.replace(tzinfo=UTC), path=path):
        if event.get("kind") == NIGHT and event.get("step") == "build" and event.get("night"):
            nights[str(event["night"])] = {
                "night": str(event["night"]), "at": event["at"], "outcome": str(event.get("detail") or ""),
                "failed": bool(event.get("failed")), "runs": dict(event.get("runs") or {}),
            }
    return sorted(nights.values(), key=lambda day: day["night"], reverse=True)[:limit]


def _night_fact(event: Mapping[str, Any]) -> str:
    """One night of the loop as a plain fact for the day's entry."""
    runs = ", ".join(f"{AGENT_NAMES.get(name, name)} {count}" for name, count in (event.get("runs") or {}).items())
    did = "failed" if event.get("failed") else {
        "build": "worked on a build", "evaluate": "looked for the next build", "wait": "waited",
        "paused": "was paused",
    }.get(str(event.get("step")), "ran")
    return f"The nightly self-improvement loop {did}: {event.get('detail')}" + (f" (agent runs: {runs})" if runs else "")


def events_since(since: datetime, *, path: Path | None = None) -> list[dict[str, Any]]:
    target = path or events_path()
    if not target.exists():
        return []
    found = []
    for line in target.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            if datetime.fromisoformat(entry["at"]) >= since:
                found.append(entry)
        except (ValueError, KeyError, TypeError):
            continue
    return found


def gather_facts(
    *,
    since: datetime,
    builds: list[dict[str, Any]],
    tools_used: dict[str, int],
    events: list[dict[str, Any]],
) -> list[str]:
    """The day's facts in plain words, the only thing the entry may draw on."""
    facts = []
    for build in builds:
        changes = "; ".join(change["what"] for change in build.get("changes", [])) or "no described changes"
        facts.append(f"Shipped {build.get('release')} on {build.get('shipped')}: {changes}.")
    if tools_used:
        top = ", ".join(f"{name} ({count})" for name, count in list(tools_used.items())[:8])
        facts.append(f"Tools used: {top}.")
    offline = [event for event in events if event.get("kind") == "brain_offline"]
    down = [event for event in events if event.get("kind") == "brain_down"]
    if offline:
        facts.append(f"Answered {len(offline)} message(s) on the local model because the plan didn't respond.")
    if down:
        facts.append(f"Couldn't answer {len(down)} message(s): both the plan and the local model were down.")
        facts.append(f"Last failure: {down[-1].get('detail', '')}")
    for event in events:
        if event.get("kind") == NIGHT:
            facts.append(_night_fact(event))
        elif event.get("kind") not in {"brain_offline", "brain_down"}:
            facts.append(f"{event.get('kind')}: {event.get('detail')}")
    return facts


def write_entry(facts: list[str], *, day: str, complete: Callable[[str, str], str] = local_complete) -> tuple[str, bool]:
    """The day's entry, and whether the local model wrote it (False: the plain facts)."""
    if not facts:
        return f"Nothing to record for {day}: no builds, no tool use, no failures.", False
    try:
        text = complete(RECORD_SYSTEM, f"Today is {day}. Facts:\n" + "\n".join(f"- {fact}" for fact in facts))
        return text, True
    except LocalModelUnavailable:
        return "\n".join(facts), False


def record_day(
    *,
    now: datetime,
    builds: list[dict[str, Any]],
    tools_used: dict[str, int],
    save: Callable[[str, str], Any],
    complete: Callable[[str, str], str] = local_complete,
    events_file: Path | None = None,
) -> str:
    since = now - timedelta(days=1)
    events = events_since(since, path=events_file)
    facts = gather_facts(since=since, builds=builds, tools_used=tools_used, events=events)
    day = now.astimezone().strftime("%a %b %-d, %Y")
    body, by_model = write_entry(facts, day=day, complete=complete)
    footer = "Written by ARI's local model from the facts below." if by_model else "The local model was off; these are the plain facts."
    save(TITLE_PREFIX + day, f"{body}\n\n{footer}\n" + ("\n".join(f"- {fact}" for fact in facts) if by_model else ""))
    return body


def keep_daily_record(session: Any, now: datetime) -> str:
    """Today's entry from ARI's stores; the iMessage poll calls this once a night."""
    from ari_core.build_log import recent_builds, tool_use
    from ari_core.modules.notes.db import save_ari_note

    since = now - timedelta(days=1)
    return record_day(
        now=now,
        builds=recent_builds(session, since=since),
        tools_used=tool_use(session, since=since),
        save=save_ari_note,
    )


def main(argv: list[str] | None = None) -> int:
    from ari_memory import DatabaseSettings, create_engine, create_session_factory

    from ari_core.core.env import load_local_env

    parser = argparse.ArgumentParser(prog="ari_core.self_record")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("write", help="Write today's entry in ARI's own record.")
    parser.parse_args(argv)
    load_local_env()
    now = datetime.now(tz=UTC)
    factory = create_session_factory(create_engine(DatabaseSettings().database_url))
    with factory() as session:
        body = keep_daily_record(session, now)
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
