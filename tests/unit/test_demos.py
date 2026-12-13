from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from ari_core import brain
from ari_core.local_model import OFFLINE_NOTE, LocalModelUnavailable
from ari_core.modules.self_documentation import demo_catalog, demos
from ari_core.modules.self_documentation.demos import Demo, StepResult

NOW = datetime(2026, 12, 10, 23, 0, tzinfo=UTC)


def _demo(passed: bool = True, version: int = 1) -> Demo:
    def run(recorder):
        recorder.say("Alec: hi")
        recorder.say("ARI: hello")
        return [StepResult("greets", "hello", passed, "" if passed else "no greeting")]

    return Demo(id="greets", version=version, title="ARI says hello", feature="Greeting", run=run)


def test_a_run_is_recorded_checked_captioned_and_kept(tmp_path):
    prompts = []
    result = demos.run_demo(
        _demo(), now=NOW, root=tmp_path, caption=lambda system, prompt: prompts.append(prompt) or "I said hello."
    )
    assert result.passed and result.caption == "I said hello." and result.captioned_by == "local model"
    assert "ARI: hello" in prompts[0] and "passed" in prompts[0]
    cast = (tmp_path / "greets" / result.cast_file).read_text().splitlines()
    assert json.loads(cast[0])["version"] == 2
    assert json.loads(cast[-1])[1:] == ["o", "ARI: hello\r\n"]
    view = demos.growth_view(root=tmp_path)
    assert view["total"] == 1 and view["passed"] == 1 and "transcript" not in view["runs"][0]
    assert demos.growth_view(root=tmp_path, events_file=tmp_path / "none.jsonl")["days"] == []


def test_without_the_local_model_the_caption_is_plain(tmp_path):
    def down(system, prompt):
        raise LocalModelUnavailable("off")

    result = demos.run_demo(_demo(passed=False), now=NOW, root=tmp_path, caption=down)
    assert not result.passed and result.captioned_by == "ARI's code" and "failed" in result.caption
    assert 'Step "greets": no greeting' in result.failure_text()


def test_a_demo_that_crashes_is_a_failed_run(tmp_path):
    def boom(recorder):
        raise RuntimeError("no database")

    result = demos.run_demo(Demo("x", 1, "X", "x", boom), now=NOW, root=tmp_path, caption=lambda s, p: "c")
    assert not result.passed and "no database" in result.steps[0].why


def test_demos_run_once_per_version(tmp_path):
    demos.run_demo(_demo(), now=NOW, root=tmp_path, caption=lambda s, p: "c")
    assert demos.due([_demo()], root=tmp_path) == []
    assert [d.version for d in demos.due([_demo(version=2)], root=tmp_path)] == [2]


def test_casts_are_only_read_from_the_demos_folder(tmp_path):
    result = demos.run_demo(_demo(), now=NOW, root=tmp_path, caption=lambda s, p: "c")
    assert demos.read_cast("greets", result.cast_file, root=tmp_path)
    assert demos.read_cast("greets", "../../etc/passwd", root=tmp_path) is None
    assert demos.read_cast("..", "greets/" + result.cast_file.replace(".cast", ".json"), root=tmp_path) is None


def test_the_first_demo_passes_on_the_real_fallback_path(tmp_path, monkeypatch):
    monkeypatch.setattr("ari_core.core.paths.LOGS_DIR", tmp_path)

    def respond(**kwargs: Any):
        return brain.respond_to_message(
            **kwargs,
            **({} if "plan" in kwargs else {"plan": lambda **k: "Two loops are open."}),
            **({} if "offline" in kwargs else {"offline": lambda text, history: f"Can't check right now.\n\n{OFFLINE_NOTE}"}),
        )

    recorder = demos.Recorder()
    steps = demo_catalog.answers_when_claude_is_down(recorder, respond=respond, tools=lambda: (lambda n, a: {}))
    assert [step.passed for step in steps] == [True, True, True], steps
    transcript = recorder.transcript()
    assert "Two loops are open." in transcript and OFFLINE_NOTE in transcript and "couldn't answer" in transcript
    assert not (tmp_path / "ari-events.jsonl").exists()  # staged failures aren't ARI's day


def test_the_first_demo_fails_honestly_when_the_local_model_is_off(tmp_path, monkeypatch):
    monkeypatch.setattr("ari_core.core.paths.LOGS_DIR", tmp_path)

    def respond(**kwargs: Any):
        def local_down(text, history):
            # Other suites purge ari_core from sys.modules; raise the class brain imports now.
            from ari_core.local_model import LocalModelUnavailable as Unavailable

            raise Unavailable("connection refused")

        kwargs.setdefault("offline", local_down)
        kwargs.setdefault("plan", lambda **k: "Two loops are open.")
        return brain.respond_to_message(**kwargs)

    steps = demo_catalog.answers_when_claude_is_down(demos.Recorder(), respond=respond, tools=lambda: (lambda n, a: {}))
    assert [step.passed for step in steps] == [True, False, True]


def test_catalog_ids_are_unique():
    ids = [demo.id for demo in demo_catalog.CATALOG]
    assert len(ids) == len(set(ids)) and all(SimpleNamespace(v=d.version).v >= 1 for d in demo_catalog.CATALOG)
