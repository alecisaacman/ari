"""Running Claude Code and Codex headless, on Alec's plans, and reading what they used.

Both CLIs run signed in to Alec's own plans: `claude -p` on his Claude plan and
`codex exec` on ChatGPT Plus. Neither may ever bill an API: every key that would switch
them to API billing is stripped from their environment, and `--bare` (which makes Claude
Code skip the plan login) is refused outright.

A run is supervised: while it works, the conductor checks `ari pause` every couple of
seconds and stops the agent if ARI is paused.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# Variables that make either CLI bill an API account instead of Alec's plan: the keys, and
# CLAUDE_CONFIG_DIR, which points Claude Code at a different login than the plan's.
API_BILLING_KEYS = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "CLAUDE_CONFIG_DIR",
)
USER_BIN = Path.home() / ".local" / "bin"

# Read and edit inside the worktree and run the tests. ARI commits, so git writes are not
# listed; in print mode a tool that isn't listed is refused, not asked about.
CLAUDE_BUILD_TOOLS = (
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(uv run:*)", "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(ls:*)",
)
CLAUDE_REVIEW_TOOLS = (
    "Read", "Glob", "Grep",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(ls:*)",
)

# Only error output is checked for these, never the agent's own summary, which may well
# talk about rate limits in the code it worked on.
LIMIT_PATTERN = re.compile(
    r"usage.?limit|hit your limit|limit reached|rate.?limit|out of (extra )?usage|"
    r"quota|try again (in|at)|too many requests|\b429\b",
    re.I,
)

PausedCheck = Callable[[], bool]


class BareModeRefused(ValueError):
    """`claude --bare` bills the Anthropic API; the conductor never runs it."""


@dataclass(slots=True)
class WorkerRun:
    worker: str
    mode: str
    command: list[str]
    exit_code: int
    duration_ms: int
    stopped_by_pause: bool = False
    timed_out: bool = False
    result: dict[str, Any] | None = None
    raw_text: str = ""
    session_ref: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    api_equivalent_usd: float | None = None
    num_turns: int | None = None
    limit_message: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    stderr_tail: str = ""

    @property
    def ok(self) -> bool:
        return (
            self.exit_code == 0
            and not self.stopped_by_pause
            and not self.timed_out
            and self.limit_message is None
            and self.result is not None
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["command"] = [_shorten(part) for part in self.command]
        return data


def plan_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The agents' environment: Alec's plan logins, never API credits."""
    source = os.environ if environ is None else environ
    env = {key: value for key, value in source.items() if key not in API_BILLING_KEYS}
    path = env.get("PATH", "/usr/bin:/bin")
    if str(USER_BIN) not in path.split(":"):
        env["PATH"] = f"{USER_BIN}:{path}"
    return env


def guard_command(command: Sequence[str]) -> list[str]:
    if any(part == "--bare" or part.startswith("--bare=") for part in command):
        raise BareModeRefused("`--bare` makes Claude Code bill the API; the conductor never uses it.")
    return list(command)


def claude_command(
    executable: str,
    prompt: str,
    *,
    review: bool,
    schema: dict[str, Any] | None,
    settings: Path | None = None,
) -> list[str]:
    command = [executable, "-p", prompt, "--output-format", "json"]
    if settings is not None:
        # The sandbox: no reading ari.env or keys, no network but package installs.
        command += ["--settings", str(settings)]
    if schema is not None:
        command += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
    if review:
        command += ["--allowedTools", *CLAUDE_REVIEW_TOOLS]
    else:
        command += ["--permission-mode", "acceptEdits", "--allowedTools", *CLAUDE_BUILD_TOOLS]
    return guard_command(command)


def codex_command(
    executable: str,
    *,
    worktree: Path,
    review: bool,
    schema_path: Path,
    last_message_path: Path,
) -> list[str]:
    return guard_command(
        [
            executable, "exec", "--json",
            "--output-schema", str(schema_path),
            "--sandbox", "read-only" if review else "workspace-write",
            "-c", "sandbox_workspace_write.network_access=false",
            "-C", str(worktree),
            "-o", str(last_message_path),
            "-",
        ]
    )


def stub_command(worker: str, prompt_file: Path, last_message_path: Path) -> list[str]:
    """A stand-in agent that prints what the real CLI prints; costs nothing."""
    return [
        sys.executable, "-m", "ari_core.modules.conductor.stub_worker",
        "--agent", worker, "--prompt-file", str(prompt_file), "--last-message", str(last_message_path),
    ]


def run_worker(
    worker: str,
    *,
    mode: str,
    prompt: str,
    worktree: Path,
    review: bool,
    schema_path: Path,
    claude_executable: str = "claude",
    codex_executable: str = "codex",
    timeout_seconds: int = 7200,
    is_paused: PausedCheck | None = None,
    poll_seconds: float = 2.0,
    environ: Mapping[str, str] | None = None,
    claude_settings: Path | None = None,
) -> WorkerRun:
    """Run one agent in its worktree, supervised, and read its result and usage."""
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    env = plan_env(environ)
    with tempfile.TemporaryDirectory(prefix="ari-conductor-") as scratch:
        scratch_dir = Path(scratch)
        last_message = scratch_dir / "last-message.json"
        prompt_file = scratch_dir / "prompt.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        stdin_text: str | None = None
        if mode == "stub":
            command = stub_command(worker, prompt_file, last_message)
            env["ARI_CONDUCTOR_STUB_REVIEW"] = "1" if review else "0"
            # The stand-in must import ari_core even where ari is not pip-installed.
            source_root = str(Path(__file__).resolve().parents[3])
            existing = env.get("PYTHONPATH", "")
            if source_root not in existing.split(os.pathsep):
                env["PYTHONPATH"] = os.pathsep.join(p for p in (source_root, existing) if p)
        elif worker == "claude":
            command = claude_command(claude_executable, prompt, review=review, schema=schema,
                                     settings=claude_settings)
        else:
            command = codex_command(
                codex_executable, worktree=worktree, review=review,
                schema_path=schema_path, last_message_path=last_message,
            )
            stdin_text = prompt

        run = _supervise(
            worker, mode, command, cwd=worktree, env=env, stdin_text=stdin_text,
            timeout_seconds=timeout_seconds, is_paused=is_paused, poll_seconds=poll_seconds,
        )
        if (
            worker == "claude" and mode != "stub" and run.exit_code != 0
            and "--json-schema" in run.stderr_tail and "unknown option" in run.stderr_tail.lower()
        ):
            # An older Claude Code without --json-schema; ask for the JSON in the prompt instead.
            command = claude_command(claude_executable, prompt, review=review, schema=None,
                                     settings=claude_settings)
            run = _supervise(
                worker, mode, command, cwd=worktree, env=env, stdin_text=None,
                timeout_seconds=timeout_seconds, is_paused=is_paused, poll_seconds=poll_seconds,
            )
        last_text = last_message.read_text(encoding="utf-8") if last_message.exists() else None
    if worker == "claude":
        _read_claude(run)
    else:
        _read_codex(run, last_text)
    return run


def _supervise(
    worker: str,
    mode: str,
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None,
    timeout_seconds: int,
    is_paused: PausedCheck | None,
    poll_seconds: float,
) -> WorkerRun:
    started = time.monotonic()
    with tempfile.TemporaryFile("w+", encoding="utf-8") as out, tempfile.TemporaryFile(
        "w+", encoding="utf-8"
    ) as err:
        try:
            process = subprocess.Popen(
                command, cwd=cwd, env=env, text=True,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=out, stderr=err, start_new_session=True,
            )
        except FileNotFoundError as error:
            return WorkerRun(
                worker=worker, mode=mode, command=command, exit_code=-1, duration_ms=0,
                stderr_tail=f"{command[0]} isn't installed or isn't on PATH: {error}",
            )
        if stdin_text is not None and process.stdin is not None:
            process.stdin.write(stdin_text)
            process.stdin.close()
        stopped_by_pause = timed_out = False
        while True:
            try:
                process.wait(timeout=poll_seconds)
                break
            except subprocess.TimeoutExpired:
                pass
            if is_paused is not None and is_paused():
                stopped_by_pause = True
                _stop(process)
                break
            if time.monotonic() - started > timeout_seconds:
                timed_out = True
                _stop(process)
                break
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(), err.read()
    return WorkerRun(
        worker=worker, mode=mode, command=command,
        exit_code=process.returncode if process.returncode is not None else -1,
        duration_ms=int((time.monotonic() - started) * 1000),
        stopped_by_pause=stopped_by_pause, timed_out=timed_out,
        raw_text=stdout, stderr_tail=stderr[-4000:],
    )


def _stop(process: subprocess.Popen[str]) -> None:
    """Stop the agent and anything it started (its own process group)."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()


def _read_claude(run: WorkerRun) -> None:
    """`claude -p --output-format json` prints one JSON object with result and usage."""
    payload = _last_json_object(run.raw_text)
    if payload is None:
        _note_limit(run, run.stderr_tail)
        return
    usage = payload.get("usage") or {}
    run.usage = {key: payload.get(key) for key in (
        "duration_ms", "duration_api_ms", "num_turns", "total_cost_usd", "is_error", "subtype",
    )} | {"usage": usage, "modelUsage": payload.get("modelUsage")}
    run.session_ref = payload.get("session_id")
    run.num_turns = payload.get("num_turns")
    run.api_equivalent_usd = payload.get("total_cost_usd")
    run.input_tokens = _int(usage.get("input_tokens"))
    cached = _int(usage.get("cache_read_input_tokens"))
    created = _int(usage.get("cache_creation_input_tokens"))
    run.cached_input_tokens = (cached or 0) + (created or 0) if cached or created else None
    run.output_tokens = _int(usage.get("output_tokens"))
    if payload.get("is_error") or run.exit_code != 0:
        _note_limit(run, f"{payload.get('result', '')}\n{run.stderr_tail}")
    structured = payload.get("structured_output")
    if isinstance(structured, dict):
        run.result = structured
    else:
        run.result = _parse_result(str(payload.get("result") or ""))


def _read_codex(run: WorkerRun, last_message: str | None) -> None:
    """`codex exec --json` prints JSONL events; turn.completed carries the usage."""
    totals = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    turns = 0
    errors: list[str] = []
    agent_text: str | None = None
    for line in run.raw_text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "thread.started":
            run.session_ref = event.get("thread_id")
        elif kind == "turn.completed":
            turns += 1
            for key in totals:
                totals[key] += _int((event.get("usage") or {}).get(key)) or 0
        elif kind == "turn.failed":
            errors.append(str((event.get("error") or {}).get("message", "")))
        elif kind == "error":
            errors.append(str(event.get("message", "")))
        elif kind == "item.completed":
            item = event.get("item") or {}
            if item.get("type") in {"agent_message", "assistant_message"}:
                agent_text = item.get("text") or agent_text
    run.num_turns = turns or None
    if turns:
        run.input_tokens = totals["input_tokens"]
        run.cached_input_tokens = totals["cached_input_tokens"]
        run.output_tokens = totals["output_tokens"]
    run.usage = {"usage": totals, "turns": turns, "errors": errors[-3:]}
    if errors or run.exit_code != 0:
        _note_limit(run, "\n".join(errors) + "\n" + run.stderr_tail)
    run.result = _parse_result(last_message or agent_text or "")


def _note_limit(run: WorkerRun, text: str) -> None:
    match = LIMIT_PATTERN.search(text or "")
    if match is None:
        return
    line = next((part.strip() for part in text.splitlines() if LIMIT_PATTERN.search(part)), match.group(0))
    run.limit_message = line[:300]


def _parse_result(text: str) -> dict[str, Any] | None:
    payload = _last_json_object(text)
    if payload is None or "summary" not in payload:
        return None
    return {
        "status": str(payload.get("status") or "partial"),
        "summary": str(payload.get("summary") or ""),
        "files_changed": [str(item) for item in payload.get("files_changed") or []],
        "tests_run": [str(item) for item in payload.get("tests_run") or []],
        "open_questions": [str(item) for item in payload.get("open_questions") or []],
    }


def _last_json_object(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
        return payload if isinstance(payload, dict) else None
    except json.JSONDecodeError:
        pass
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    for candidate in reversed(fenced):
        try:
            payload = json.loads(candidate)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            continue
    start = text.rfind("{")
    while start != -1:
        try:
            payload, _ = json.JSONDecoder().raw_decode(text[start:])
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass
        start = text.rfind("{", 0, start)
    return None


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _shorten(part: str) -> str:
    return part if len(part) <= 160 else part[:157] + "..."
