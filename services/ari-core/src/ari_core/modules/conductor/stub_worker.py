"""A stand-in for `claude -p` and `codex exec` that costs nothing.

It prints what the real CLI prints (Claude's one JSON object, Codex's JSONL events), so the
conductor's parsing, usage logging, limit handoff and pause handling all run for real in
tests and in the demo. It edits one file in its worktree so there is something to commit.

ARI_CONDUCTOR_STUB_LIMIT=claude (or codex) makes that agent report a usage limit.
ARI_CONDUCTOR_STUB_SLEEP=SECONDS makes it work slowly, to show `ari pause` stopping it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", required=True, choices=["claude", "codex"])
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--last-message", required=True)
    args = parser.parse_args(argv)
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    task = re.search(r"Task id: (\S+)", prompt)
    task_id = task.group(1) if task else "unknown"
    review = os.environ.get("ARI_CONDUCTOR_STUB_REVIEW") == "1"

    time.sleep(float(os.environ.get("ARI_CONDUCTOR_STUB_SLEEP") or 0))

    if os.environ.get("ARI_CONDUCTOR_STUB_LIMIT", "").lower() == args.agent:
        return _limited(args.agent)

    changed: list[str] = []
    if not review:
        notes = Path.cwd() / "docs" / "conductor-stub" / f"{task_id}.md"
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(f"# Stub work for {task_id}\n\nDone by the {args.agent} stub.\n", encoding="utf-8")
        changed.append(str(notes.relative_to(Path.cwd())))
    result = {
        "status": "done",
        "summary": (
            f"The {args.agent} stub reviewed the branch and approves it."
            if review
            else f"The {args.agent} stub finished task {task_id}."
        ),
        "files_changed": changed,
        "tests_run": [],
        "open_questions": [],
    }
    if args.agent == "claude":
        print(json.dumps({
            "type": "result", "subtype": "success", "is_error": False,
            "duration_ms": 1200, "duration_api_ms": 900, "num_turns": 3,
            "result": json.dumps(result), "structured_output": result,
            "session_id": f"stub-claude-{task_id}", "total_cost_usd": 0.0,
            "usage": {"input_tokens": 1000, "cache_read_input_tokens": 500,
                      "cache_creation_input_tokens": 0, "output_tokens": 200},
        }))
    else:
        Path(args.last_message).write_text(json.dumps(result), encoding="utf-8")
        for event in (
            {"type": "thread.started", "thread_id": f"stub-codex-{task_id}"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(result)}},
            {"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 300,
                                                 "output_tokens": 250}},
        ):
            print(json.dumps(event))
    return 0


def _limited(agent: str) -> int:
    message = "You've hit your usage limit. Try again in 5 hours."
    if agent == "claude":
        print(json.dumps({
            "type": "result", "subtype": "error_during_execution", "is_error": True,
            "duration_ms": 300, "num_turns": 1, "result": f"Claude AI usage limit reached. {message}",
            "session_id": "stub-claude-limited", "total_cost_usd": 0.0,
            "usage": {"input_tokens": 50, "output_tokens": 0},
        }))
    else:
        print(json.dumps({"type": "thread.started", "thread_id": "stub-codex-limited"}))
        print(json.dumps({"type": "turn.failed", "error": {"message": message}}))
    print(message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
