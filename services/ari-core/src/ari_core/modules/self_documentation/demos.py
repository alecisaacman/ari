"""ARI demos its own features: each shipped feature runs for real, is recorded, and checks itself.

This is the self-documentation machine's first layer. A demo is a short script of real
steps (send ARI a message, turn something off, send it again) with what each step must
show. ARI runs it against its live code in dry-run, so nothing is sent or changed outside
the demo, records every line it printed with timings (an asciicast v2 recording the hub
replays), checks each step, and has the local model caption the run from its real output.

Every run goes on the hub's Growth page, newest first, as the visible record of how ARI
grows. A demo that fails tells Alec by text once; one that passes sends nothing.

A demo runs once per version: changing what a demo shows means raising its version, and
the next night runs it again. `python -m ari_core.modules.self_documentation.demos run <id>`
runs one by hand.
"""
from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ari_core.core import paths as core_paths
from ari_core.local_model import LocalModelUnavailable
from ari_core.local_model import complete as local_complete

CAPTION_SYSTEM = """You are ARI, Alec's personal AI operating system, writing the caption \
for a demo you just ran of one of your own features. Write in the first person, as ARI. \
Say what you tried and what actually happened, from the output given and nothing else. If \
a step failed, say so plainly. Two or three plain sentences. No hype, no selling, no \
emoji, no exclamation points."""

COLUMNS, ROWS = 96, 30


@dataclass(frozen=True, slots=True)
class StepResult:
    name: str
    shown: str
    passed: bool
    why: str = ""


@dataclass(slots=True)
class Recorder:
    """Lines as they were shown, with when, for the transcript and the replay."""

    started: float = field(default_factory=time.monotonic)
    events: list[tuple[float, str]] = field(default_factory=list)

    def say(self, text: str) -> None:
        self.events.append((round(time.monotonic() - self.started, 3), text.rstrip("\n") + "\n"))

    def transcript(self) -> str:
        return "".join(text for _, text in self.events)

    def cast(self, title: str, at: datetime) -> str:
        header = {"version": 2, "width": COLUMNS, "height": ROWS, "timestamp": int(at.timestamp()), "title": title}
        lines = [json.dumps(header)]
        lines += [json.dumps([seconds, "o", text.replace("\n", "\r\n")]) for seconds, text in self.events]
        return "\n".join(lines) + "\n"


@dataclass(frozen=True, slots=True)
class Demo:
    id: str
    version: int
    title: str
    feature: str  # what shipped, in Alec's words
    run: Callable[[Recorder], list[StepResult]]


@dataclass(frozen=True, slots=True)
class DemoRun:
    demo_id: str
    version: int
    title: str
    feature: str
    ran_at: str
    passed: bool
    steps: list[StepResult]
    caption: str
    captioned_by: str  # "local model", or "ARI's code" when the local model was off
    transcript: str
    cast_file: str

    def describe(self) -> dict[str, Any]:
        data = asdict(self)
        data["steps"] = [asdict(step) for step in self.steps]
        return data

    def failure_text(self) -> str:
        failed = next((step for step in self.steps if not step.passed), None)
        detail = f' Step "{failed.name}": {failed.why}' if failed else ""
        return f'The demo of "{self.title}" failed.{detail} It\'s on the Growth page.'


def demos_dir() -> Path:
    return core_paths.ARI_ROOT / "demos"


def run_demo(
    demo: Demo,
    *,
    now: datetime | None = None,
    caption: Callable[[str, str], str] = local_complete,
    root: Path | None = None,
) -> DemoRun:
    """Run one demo for real, record it, check it, caption it, and keep it."""
    at = now or datetime.now(tz=UTC)
    recorder = Recorder()
    recorder.say(f"$ ARI demo: {demo.title}")
    try:
        steps = demo.run(recorder)
    except Exception as error:  # noqa: BLE001 - a broken demo is a failed demo, kept and shown
        recorder.say(f"The demo stopped: {type(error).__name__}: {error}")
        steps = [StepResult(name="run", shown="", passed=False, why=f"{type(error).__name__}: {error}")]
    passed = bool(steps) and all(step.passed for step in steps)
    transcript = recorder.transcript()
    text, by = _caption(demo, transcript, passed, caption)
    folder = (root or demos_dir()) / demo.id
    folder.mkdir(parents=True, exist_ok=True)
    stamp = at.strftime("%Y%m%dT%H%M%SZ")
    cast_path = folder / f"{stamp}.cast"
    cast_path.write_text(recorder.cast(demo.title, at), encoding="utf-8")
    result = DemoRun(
        demo_id=demo.id,
        version=demo.version,
        title=demo.title,
        feature=demo.feature,
        ran_at=at.isoformat(),
        passed=passed,
        steps=steps,
        caption=text,
        captioned_by=by,
        transcript=transcript,
        cast_file=cast_path.name,
    )
    (folder / f"{stamp}.json").write_text(json.dumps(result.describe(), indent=2), encoding="utf-8")
    return result


def _caption(demo: Demo, transcript: str, passed: bool, caption: Callable[[str, str], str]) -> tuple[str, str]:
    try:
        prompt = f"Feature: {demo.feature}\nResult: {'passed' if passed else 'failed'}\n\nOutput:\n{transcript}"
        return caption(CAPTION_SYSTEM, prompt), "local model"
    except LocalModelUnavailable:
        return (f"I ran the demo of {demo.title.lower()}. It {'passed' if passed else 'failed'}."), "ARI's code"


def runs(*, root: Path | None = None) -> list[dict[str, Any]]:
    """Every kept run, newest first."""
    base = root or demos_dir()
    found = []
    for path in base.glob("*/*.json") if base.exists() else []:
        try:
            found.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(found, key=lambda run: run.get("ran_at", ""), reverse=True)


def due(catalog: list[Demo], *, root: Path | None = None) -> list[Demo]:
    """Demos with no run yet at their current version."""
    done = {(run.get("demo_id"), run.get("version")) for run in runs(root=root)}
    return [demo for demo in catalog if (demo.id, demo.version) not in done]


def growth_view(*, root: Path | None = None, events_file: Path | None = None) -> dict[str, Any]:
    """The Growth page: the nights the loop worked on a build, and every demo run,
    newest first, without the long transcript."""
    from ari_core.self_record import build_days

    items = []
    for run in runs(root=root):
        items.append({key: value for key, value in run.items() if key != "transcript"})
    return {
        "runs": items, "passed": sum(1 for run in items if run.get("passed")), "total": len(items),
        "days": build_days(path=events_file),
    }


def read_cast(demo_id: str, cast_file: str, *, root: Path | None = None) -> str | None:
    """A run's recording, only from inside ARI's demos folder."""
    base = (root or demos_dir()).resolve()
    path = (base / demo_id / cast_file).resolve()
    if base not in path.parents or path.suffix != ".cast" or not path.exists():
        return None
    return path.read_text(encoding="utf-8")


def run_due_demos(
    *, now: datetime | None = None, catalog: list[Demo] | None = None, root: Path | None = None
) -> list[DemoRun]:
    """Run every demo that hasn't run at its current version. The nightly poll calls this."""
    from ari_core.modules.self_documentation.demo_catalog import CATALOG

    return [run_demo(demo, now=now, root=root) for demo in due(catalog or CATALOG, root=root)]


def main(argv: list[str] | None = None) -> int:
    from ari_core.core.env import load_local_env
    from ari_core.modules.self_documentation.demo_catalog import CATALOG

    parser = argparse.ArgumentParser(prog="ari_core.modules.self_documentation.demos")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run one demo now, even if it already ran.")
    run.add_argument("demo_id", choices=[demo.id for demo in CATALOG])
    commands.add_parser("due", help="Run every demo that hasn't run at its current version.")
    commands.add_parser("list", help="Every kept run, newest first.")
    args = parser.parse_args(argv)
    load_local_env()
    if args.command == "list":
        print(json.dumps(growth_view(), indent=2))
        return 0
    chosen = [demo for demo in CATALOG if demo.id == args.demo_id] if args.command == "run" else None
    results = [run_demo(demo) for demo in chosen] if chosen else run_due_demos()
    for result in results:
        print(result.transcript)
        print(("PASSED: " if result.passed else "FAILED: ") + result.caption)
    return 0 if all(result.passed for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
