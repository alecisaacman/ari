"""Replay cases: Alec's real past requests, kept on his Mac, never in this public repo.

Each night `harvest` reads the conversation ARI keeps per channel (the last 60
messages at most) and appends what's new to ~/ARI/state/scorekeeper/cases.jsonl, so
the set grows past what the rolling history holds. A request counts as accepted when
Alec's next message in the same channel doesn't correct it. Nothing here calls a model.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

# Alec's next message reads like "that's not what I asked": the answer wasn't accepted.
CORRECTION = re.compile(
    r"^(no\b|nope|wrong|that's wrong|that is wrong|not what i|that's not|stop|undo|why did you|you didn't)",
    re.I,
)
SENT_PREFIX = "(Sent "


def cases_path(home: Path) -> Path:
    return home / "state" / "scorekeeper" / "cases.jsonl"


def text_of(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text", "")) for block in content
        if isinstance(block, dict) and block.get("type") == "text"
        and not str(block.get("text", "")).startswith(SENT_PREFIX)
    ).strip()


def extract(channel: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One case per thing Alec said: the message, what ARI said back, and whether it stuck."""
    turns = [(message.get("role"), text_of(message)) for message in messages]
    turns = [(role, text) for role, text in turns if text]
    cases = []
    for index, (role, text) in enumerate(turns):
        if role != "user":
            continue
        reply = next((t for r, t in turns[index + 1:] if r == "assistant"), None)
        if reply is None:
            continue  # ARI hasn't answered yet
        following = next((t for r, t in turns[index + 1:] if r == "user"), None)
        accepted = following is None or not CORRECTION.match(following.strip())
        before = next((t for r, t in reversed(turns[:index]) if r == "assistant"), "")
        cases.append({
            "id": hashlib.sha256(f"{channel}\n{before}\n{text}".encode()).hexdigest()[:16],
            "channel": channel,
            "message": text,
            "ari_said_before": before,
            "ari_replied": reply,
            "accepted": accepted,
        })
    return cases


def append_new(path: Path, cases: list[dict[str, Any]]) -> int:
    """Add new cases; returns how many. A known case whose acceptance changed is updated.

    A request harvested before Alec's next message counts as accepted. If that next
    message turns out to correct it, the stored case is changed to not accepted, so the
    replay set never keeps a rejected answer as a good one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    stored = load(path)
    known = {case["id"]: case for case in stored}
    new = [case for case in cases if case["id"] not in known]
    changed = False
    for case in cases:
        before = known.get(case["id"])
        if before is not None and before.get("accepted") != case["accepted"]:
            before["accepted"] = case["accepted"]
            changed = True
    if changed:
        temporary = path.with_suffix(".tmp")
        temporary.write_text("".join(json.dumps(case) + "\n" for case in [*stored, *new]), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(path)
    else:
        with path.open("a", encoding="utf-8") as handle:
            for case in new:
                handle.write(json.dumps(case) + "\n")
    path.chmod(0o600)  # his own words
    return len(new)


def load(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def harvest(session: Any, home: Path, channels: tuple[str, ...] = ("imessage", "hub")) -> int:
    from ari_core.memory import get_conversation_state

    found: list[dict[str, Any]] = []
    for channel in channels:
        state = get_conversation_state(session, channel=channel)
        if state is not None:
            found.extend(extract(channel, list(state.messages)))
    return append_new(cases_path(home), found)
