"""Replay requests through one version of ARI. Run as a script, never imported by ARI.

    python replay_runner.py --src <worktree> --cases cases.json --out outcomes.json

It puts the worktree's own packages first on sys.path, so the old and the new version
each answer with their own code, and the scorekeeper grades both the same way. Every
case gets a fresh, empty database and a dry run: nothing real is read or changed, the
Mac and Apple apps are left out, and the model is a recorder that answers "(brain)".
So this measures everything ARI decides before and around the model, for free.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

SRC_DIRS = ("services/ari-core/src", "packages/ari-memory/src", "packages/ari-state/src",
            "packages/ari-events/src", "packages/ari-signals/src", "packages/ari-routines/src",
            "packages/ari-surface-status/src", "packages/ari-imessage-gateway/src")
NOW = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", required=True)
    parser.add_argument("--cases", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    root = Path(args.src).resolve()
    sys.path[:0] = [str(root / part) for part in SRC_DIRS]

    from ari_memory import create_engine, create_session_factory

    from ari_core.brain import BrainResponse
    from ari_core.builds import propose_build
    from ari_core.conversation import Conversation

    class Recorder:
        def __init__(self) -> None:
            self.reached = False

        def __call__(self, *, text, history, **_):  # type: ignore[no-untyped-def]
            self.reached = True
            return BrainResponse(reply="(brain)", messages=[*history, {"role": "user", "content": text},
                                 {"role": "assistant", "content": [{"type": "text", "text": "(brain)"}]}])

    outcomes = []
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="ari-replay-") as scratch:
        for index, case in enumerate(cases):
            factory = create_session_factory(create_engine(f"sqlite+pysqlite:///{scratch}/{index}.db"))
            setup = case.get("setup") or {}
            with factory() as session:
                for title in setup.get("waiting_builds", []):
                    propose_build(session, title=title, why="replay", brief="replay", now=NOW,
                                  source="ari.self-evaluation")
            history = []
            if case.get("ari_said_before"):
                history = [{"role": "assistant", "content": [{"type": "text", "text": case["ari_said_before"]}]}]
            brain = Recorder()
            outcome = {"id": case["id"], "route": None, "reply": None, "error": None}
            try:
                conversation = Conversation(channel=case.get("channel", "imessage"), session_factory=factory,
                                            action_desk=None, respond=brain, now=lambda: NOW, dry_run=True)
                turn = conversation.take(case["message"], history)
                outcome["route"] = "brain" if brain.reached else "ari"
                outcome["reply"] = turn.reply
            except Exception as error:  # noqa: BLE001 - a crash is the result for this case
                outcome["error"] = f"{type(error).__name__}: {error}"[:300]
            outcomes.append(outcome)
    Path(args.out).write_text(json.dumps(outcomes, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
