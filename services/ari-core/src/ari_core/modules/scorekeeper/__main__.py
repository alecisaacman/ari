"""`python -m ari_core.modules.scorekeeper harvest | score OLD NEW [--no-tests]`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from ...core.env import ari_home, load_local_env
from .cases import cases_path, harvest, load
from .score import compare, score_ref

SCENARIOS = Path(__file__).resolve().parents[6] / "evals" / "replay" / "scenarios.json"


def all_cases(home: Path, scenarios: Path = SCENARIOS) -> list[dict]:
    fixed = json.loads(scenarios.read_text(encoding="utf-8")) if scenarios.exists() else []
    return fixed + load(cases_path(home))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ari_core.modules.scorekeeper")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("harvest", help="Add new requests from ARI's conversations to the replay set.")
    score = commands.add_parser("score", help="Score two versions and say whether the new one is worse.")
    score.add_argument("old")
    score.add_argument("new")
    score.add_argument("--repo", default=".")
    score.add_argument("--no-tests", action="store_true", help="Replay only (seconds instead of minutes).")
    args = parser.parse_args(argv)
    load_local_env()
    home = ari_home()
    if args.command == "harvest":
        from ari_core.builder import _session_factory

        with _session_factory()() as session:
            print(f"{harvest(session, home)} new request(s) in {cases_path(home)}")
        return 0
    cases = all_cases(home)
    repo = Path(args.repo)
    old = score_ref(repo, args.old, cases, run_tests=not args.no_tests)
    new = score_ref(repo, args.new, cases, run_tests=not args.no_tests)
    result = compare(old, new)
    print(json.dumps(result, indent=2))
    return 1 if result["verdict"] == "worse" else 0


if __name__ == "__main__":
    raise SystemExit(main())
