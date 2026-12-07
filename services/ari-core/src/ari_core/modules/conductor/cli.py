"""`ari coord ...`: add work, run the conductor, decide branches, read usage."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .conductor import Conductor, ConductorError


def add_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    coord = subparsers.add_parser(
        "coord", help="ARI as conductor: route coding work between Claude Code and Codex."
    )
    commands = coord.add_subparsers(dest="coord_command", required=True)

    add = commands.add_parser("add", help="Add one task. `claude: ...` or `codex: ...` picks the agent.")
    add.add_argument("objective", nargs="+")
    add.add_argument("--paths", nargs="*", default=[], help="Files or folders the task may change.")
    add.add_argument("--repo", help="Repository to work in (default: ARI_CONDUCTOR_REPO or ~/Code/ari).")
    add.add_argument("--done-when", action="append", default=[], help="A success criterion; repeatable.")

    tick = commands.add_parser("tick", help="Dispatch what can run now and wait for the agents.")
    tick.add_argument("--now", action="store_true", help="Run outside the overnight window (the daily cap still applies).")
    tick.add_argument("--stub", action="store_true", help="Use stand-in agents that cost nothing.")

    review = commands.add_parser("review", help="Queue one review of a built branch by the other agent.")
    review.add_argument("task")

    commands.add_parser("status", help="Tasks, agents, caps and pause.")

    usage = commands.add_parser("usage", help="What each agent run used.")
    usage.add_argument("--days", type=float, default=7)
    usage.add_argument("--runs", action="store_true", help="List every run, not only totals.")

    done = commands.add_parser("done", help="You accepted a branch (merge or ship it yourself).")
    done.add_argument("task")
    drop = commands.add_parser("drop", help="You don't want it; frees its files.")
    drop.add_argument("task")

    worker = commands.add_parser("worker", help="Turn an agent off or back on.")
    worker.add_argument("name", choices=["claude", "codex"])
    worker.add_argument("state", choices=["on", "off"])

    for parser in (add, tick, review, done, drop, worker):
        parser.add_argument("--json", action="store_true", dest="as_json")
    for parser in (commands.choices["status"], usage):
        parser.add_argument("--json", action="store_true", dest="as_json")


def handle(args: argparse.Namespace, *, db_path: Path) -> int:
    conductor = Conductor(db_path)
    try:
        payload, text = _dispatch(conductor, args)
    except ConductorError as error:
        print(json.dumps({"error": str(error)}) if getattr(args, "as_json", False) else str(error))
        return 1
    print(json.dumps(payload, indent=2, default=str) if args.as_json else text)
    return 0


def _dispatch(conductor: Conductor, args: argparse.Namespace) -> tuple[Any, str]:
    command = args.coord_command
    if command == "add":
        added = conductor.add(
            " ".join(args.objective), paths=args.paths,
            repo=Path(args.repo) if args.repo else None, criteria=args.done_when,
        )
        task = added["task"]
        if added["duplicate"]:
            return added, f"Already open as {task['task_id']} ({task['status']}). Not added twice."
        return added, f"Added {task['task_id']}: {task['objective']}"
    if command == "tick":
        outcomes = conductor.tick(now_override=args.now, stub=True if args.stub else None)
        lines = [f"{o.task_id}  {o.status:<11} {o.worker or '-':<6} {o.message}" for o in outcomes]
        return [o.to_dict() for o in outcomes], "\n".join(lines) or "Nothing queued."
    if command == "review":
        task = conductor.review(args.task)
        return task, f"Queued {task['task_id']}: {task['objective']}. Run `ari coord tick` to start it."
    if command == "status":
        return conductor.status(), _status_text(conductor.status())
    if command == "usage":
        report = conductor.usage(days=args.days)
        return report, _usage_text(report, runs=args.runs)
    if command == "done":
        task = conductor.done(args.task)
        return task, f"{task['task_id']} is done. Its branch {task['branch']} is yours to merge or ship."
    if command == "drop":
        task = conductor.drop(args.task)
        return task, (
            f"Dropped {task['task_id']}. Its branch and worktree stay until you delete them:\n"
            f"  git -C {task['repo_path']} worktree remove {task['worktree'] or '<path>'}\n"
            f"  git -C {task['repo_path']} branch -D {task['branch'] or '<branch>'}"
        )
    if command == "worker":
        conductor.set_worker(args.name, "available" if args.state == "on" else "off")
        return {"worker": args.name, "state": args.state}, f"{args.name} is {args.state}."
    raise ConductorError("Unknown coord command.")


def _status_text(status: dict[str, Any]) -> str:
    lines = []
    pause = status["paused"]
    if pause["paused"]:
        lines.append(f"PAUSED ({pause.get('reason') or 'no reason given'}). Nothing dispatches until `ari resume`.")
    caps = status["caps"]
    if caps["apply"]:
        lines.append(
            f"Caps until {caps['until']}: {caps['daily_cap']} runs per agent a day, {caps['window']}"
            f" ({'inside' if caps['in_window'] else 'outside'} the window now)."
        )
    else:
        lines.append("No caps in force.")
    for name, worker in status["workers"].items():
        state = worker["state"]
        if state == "limited":
            state += f" until {worker['limited_until']}"
        lines.append(f"{name:<6} {state}, {worker['runs_24h']} real runs in 24h, can run now: {worker['can_run_now']}")
    if status["tasks"]:
        lines.append("")
        for task in status["tasks"]:
            who = task["route_worker"] or "-"
            lines.append(f"{task['task_id']}  {task['status']:<9} {task['kind']:<6} {who:<6} {task['objective']}")
            if task["note"]:
                lines.append(f"    {task['note']}")
    return "\n".join(lines)


def _usage_text(report: dict[str, Any], *, runs: bool) -> str:
    lines = [f"Since {report['since'][:16]} (log: {report['log']})"]
    if not report["totals"]:
        lines.append("No agent runs yet.")
    for key, total in report["totals"].items():
        cost = f", ${total['api_equivalent_usd']:.2f} at API rates (your plan pays, not this)" if total["api_equivalent_usd"] else ""
        lines.append(
            f"{key}: {total['runs']} runs, {total['minutes']:.1f} min, "
            f"{total['input_tokens']:,} in / {total['cached_input_tokens']:,} cached / {total['output_tokens']:,} out tokens"
            f"{cost}, {total['limit_hits']} limit hits"
        )
    if runs:
        for run in report["runs"]:
            lines.append(
                f"  {run['started_at'][:16]} {run['worker']:<6} {run['status']:<16} {run['task_id']} "
                f"{(run['duration_ms'] or 0) / 1000:.0f}s in={run['input_tokens']} out={run['output_tokens']}"
                + (f" limit: {run['limit_message']}" if run["limit_message"] else "")
            )
    return "\n".join(lines)
