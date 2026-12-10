"""Which agent gets a task: six fixed rules, first match wins, no model call.

The chosen rule and its reason are saved with the task, so ARI can always explain a
route. See docs/adr/0002-provider-routing.md.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

WORKERS = ("claude", "codex")

_DOCS_WORDS = re.compile(
    r"\b(docs?|readme|spec|specs|plan|plans|roadmap|changelog|notes?|write[- ]?up|"
    r"documentation|document|wording|copy|voice|explain|refactor|rename|architecture)\b",
    re.I,
)
_CODE_WORDS = re.compile(
    r"\b(tests?|pytest|fix|bug|bugs|failing|script|scripts|function|implement|"
    r"endpoint|crash|error|regression|lint|type ?check)\b",
    re.I,
)
_CODE_SUFFIXES = (".py", ".swift", ".sh", ".ts", ".tsx", ".js", ".sql", ".toml")


@dataclass(frozen=True, slots=True)
class Route:
    worker: str | None
    rule: int
    reason: str


def other(worker: str) -> str:
    return "codex" if worker == "claude" else "claude"


def parse_named_worker(objective: str) -> tuple[str | None, str]:
    """`claude: ...` or `codex: ...` names the agent; the prefix is removed."""
    match = re.match(r"\s*(claude|codex)\s*:\s*(.+)", objective, re.I | re.S)
    if match is None:
        return None, objective.strip()
    return match.group(1).lower(), match.group(2).strip()


def route(
    *,
    objective: str,
    kind: str,
    target_paths: Sequence[str],
    named_worker: str | None,
    available: Mapping[str, bool],
    recent_attempts: Mapping[str, int],
    built_by: str | None = None,
) -> Route:
    """Pick the agent for one task. `worker` is None when the task has to wait."""
    if named_worker in WORKERS:
        if available.get(named_worker, False):
            return Route(named_worker, 1, f"You asked for {named_worker}.")
        return Route(None, 1, f"You asked for {named_worker}, and it can't take work right now.")

    if kind == "review":
        # Rule 3 runs before rule 2 for reviews: a review by the agent that built the
        # branch would repeat it, not check it, so the review waits instead.
        reviewer = other(built_by or "claude")
        if available.get(reviewer, False):
            return Route(reviewer, 3, f"{reviewer} reviews because {built_by} built it.")
        return Route(None, 3, f"{reviewer} should review {built_by}'s work but can't take work right now.")

    up = [worker for worker in WORKERS if available.get(worker, False)]
    if not up:
        return Route(None, 2, "Neither agent can take work right now.")
    if len(up) == 1:
        return Route(up[0], 2, f"{other(up[0])} can't take work right now, so {up[0]} does it.")

    docs_only_paths = bool(target_paths) and all(path.endswith(".md") for path in target_paths)
    code_paths = any(path.endswith(_CODE_SUFFIXES) for path in target_paths)
    code_words = bool(_CODE_WORDS.search(objective))
    docs_words = bool(_DOCS_WORDS.search(objective)) or ".md" in objective

    if docs_only_paths or (docs_words and not code_words and not code_paths):
        return Route("claude", 4, "Docs, plans and writing go to Claude.")
    if code_words or code_paths:
        return Route("codex", 5, "A scoped code change goes to Codex.")

    claude_count = recent_attempts.get("claude", 0)
    codex_count = recent_attempts.get("codex", 0)
    worker = "claude" if claude_count < codex_count else "codex"
    return Route(
        worker,
        6,
        f"No rule fit; {worker} has run less in the last 5 hours "
        f"(claude {claude_count}, codex {codex_count}).",
    )
