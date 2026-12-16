"""Did what shipped get used? ARI's week-after review of each release.

Seven days after a release goes live, ARI reads the build log beside its tool use and
judges the release by what it shipped:

- **used**: a tool the release added or changed answered at least once that week.
- **unused**: its tools were there all week and nobody called them.
- **blocked**: it needs a setup step (`ari-live connect-gmail`, the voice sample) that
  still isn't done, so it couldn't be used. Blocked is never counted as unused.
- **failing**: its tools were called, and every call errored.
- **unmeasured**: it changed no tool ARI logs (the loop, the watchdog, the hub), so tool
  use can't say. Unmeasured weighs neither way.

The nightly self-evaluation reads the verdicts, and a new proposal that resembles a
release carries that release's record in its reason: a similar build that went unused
weighs against it, and a used one raises its case. Everything here is deterministic
and read only, so ARI can say why it judged a release the way it did.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ari_memory.tables import BuildLogRow, BuildProposalRow, SkillInvocationRow
from sqlalchemy import select
from sqlalchemy.orm import Session

from ari_core.builds import DONE
from ari_core.core.env import ari_home

# How long a release has to get used before it's judged.
WEEK = timedelta(days=7)
# How far back releases are judged: two weeks of evidence, after their first week.
REACH = timedelta(days=28)

USED, UNUSED, BLOCKED, FAILING, UNMEASURED = "used", "unused", "blocked", "failing", "unmeasured"
# What a similar release's verdict does to a new proposal.
WEIGHS_AGAINST = (UNUSED, FAILING)
WEIGHS_FOR = (USED,)

# Setup steps a release can depend on, and how ARI knows each one is done: the variable
# the step leaves in ~/ARI/ari.env, or the file it leaves under ~/ARI.
SETUP_STEPS: dict[str, dict[str, str]] = {
    "ari-live connect-apple": {"env": "ARI_APPLE_CONNECTED", "what": "Reminders and Calendar access"},
    "ari-live connect-mac": {"env": "ARI_MAC_CONTROL", "what": "Mac control"},
    "ari-live connect-gmail": {"env": "ARI_GMAIL_APP_PASSWORD", "what": "the Gmail app password"},
    "ari-live connect-builds": {"env": "ARI_AUTOBUILD", "what": "the nightly builder"},
    "ari-live connect-replicate": {"env": "REPLICATE_API_TOKEN", "what": "the Replicate token"},
    "the voice sample": {"file": "media/voice/alec-sample.wav", "what": "the one-minute voice sample"},
}
# How a commit names each step.
_STEP_PATTERNS = {
    "ari-live connect-apple": r"connect-apple",
    "ari-live connect-mac": r"connect-mac\b",
    "ari-live connect-gmail": r"connect-gmail",
    "ari-live connect-builds": r"connect-builds",
    "ari-live connect-replicate": r"connect-replicate",
    "the voice sample": r"voice sample|alec-sample\.wav|voice/record\.sh",
}
_OFF = {"", "0", "off", "false", "no"}
# Code paths whose changes say nothing about a feature's use.
_NOT_FEATURE_CODE = ("tests/", "docs/", "evals/", "audit/")
_WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
_STOP = frozenset(
    "the and for are but not all any can its was has had now new add adds feat fix chore docs test tests "
    "ari text texts that this with from when what into have them they then than ever never only also each "
    "make makes made says said build builds built ari's aris alec alec's every once more less "
    "about after before back over under same what's it's doesn't isn't can't won't".split()
)


# --- what a release shipped ----------------------------------------------------------------


def known_tool_names() -> set[str]:
    """Every tool name ARI logs: the brain's tools (which plain requests answered locally share)."""
    from ari_core.brain import TOOLS

    return {str(tool["name"]) for tool in TOOLS if tool.get("name")}


def tools_touched(repo: Path, since: str | None, to: str, known: Iterable[str]) -> list[str]:
    """The tools a release added or changed: known tool names quoted on a changed line of its code.

    Tool names are quoted wherever ARI defines or dispatches one, so a quoted name on an
    added or removed line means that tool's behavior may have changed. Tests and docs
    don't count.
    """
    names = set(known)
    if not names:
        return []
    span = [f"{since}..{to}"] if since else ["--root", to]
    command = ["diff", "-U0", *span] if since else ["diff-tree", "-p", "-U0", "--no-commit-id", *span]
    diff = subprocess.run(["git", "-C", str(repo), *command], capture_output=True, text=True, check=True).stdout
    alternatives = "|".join(sorted(map(re.escape, names), key=len, reverse=True))
    quoted = re.compile(rf"""["']({alternatives})["']""")
    found: set[str] = set()
    old_path, feature_file = "", False
    for line in diff.splitlines():
        if line.startswith("--- "):
            old_path = line[4:].removeprefix("a/")
            continue
        if line.startswith("+++ "):
            new_path = line[4:].removeprefix("b/")
            path = old_path if new_path == "/dev/null" else new_path
            feature_file = not path.startswith(_NOT_FEATURE_CODE)
            continue
        if feature_file and line[:1] in "+-":
            found.update(quoted.findall(line))
    return sorted(found)


def setup_steps_named(text: str) -> list[str]:
    """The setup steps a release's own words say it needs."""
    lowered = text.lower()
    return [step for step, pattern in _STEP_PATTERNS.items() if re.search(pattern, lowered)]


def missing_setup(steps: Iterable[str], *, env: Mapping[str, str], home: Path) -> list[str]:
    """The steps not done yet on this Mac."""
    missing = []
    for step in steps:
        check = SETUP_STEPS[step]
        if "env" in check:
            done = env.get(check["env"], "").strip().lower() not in _OFF
        else:
            done = (home / check["file"]).is_file()
        if not done:
            missing.append(step)
    return missing


# --- the verdicts ---------------------------------------------------------------------------


def review_releases(
    session: Session, *, now: datetime, env: Mapping[str, str] | None = None, home: Path | None = None
) -> list[dict[str, Any]]:
    """Every release at least a week old and shipped in the last four weeks, judged by its first week."""
    environ = os.environ if env is None else env
    root = home or ari_home()
    rows = session.scalars(
        select(BuildLogRow)
        .where(BuildLogRow.shipped_at >= now - REACH, BuildLogRow.shipped_at <= now - WEEK)
        .order_by(BuildLogRow.shipped_at)
    ).all()
    if not rows:
        return []
    logged = set(session.scalars(select(SkillInvocationRow.tool_name).distinct()).all())
    try:
        known = known_tool_names() | logged
    except Exception:  # noqa: BLE001 - the review still runs on what tool use itself has seen
        known = logged
    return [_judge(session, row, known=known, env=environ, home=root) for row in rows]


def _judge(
    session: Session, row: BuildLogRow, *, known: set[str], env: Mapping[str, str], home: Path
) -> dict[str, Any]:
    shipped = _utc(row.shipped_at)
    build = _build_for(session, row)
    words = _release_text(row, build)
    # A release logged before tools were recorded is read from its commits' own words.
    tools = sorted(set(row.tools or []) | (_mentioned(words, known) if row.tools is None else set()))
    calls = session.scalars(
        select(SkillInvocationRow).where(
            SkillInvocationRow.tool_name.in_(tools),
            SkillInvocationRow.occurred_at >= shipped,
            SkillInvocationRow.occurred_at < shipped + WEEK,
        )
    ).all() if tools else []
    answered = sum(1 for call in calls if not call.is_error)
    steps = setup_steps_named(words)
    missing = missing_setup(steps, env=env, home=home)
    if answered:
        verdict = USED
        by_tool: dict[str, int] = {}
        for call in calls:
            if not call.is_error:
                by_tool[call.tool_name] = by_tool.get(call.tool_name, 0) + 1
        why = "used in its first week: " + ", ".join(f"{name} {count}x" for name, count in sorted(by_tool.items()))
    elif missing:
        verdict = BLOCKED
        why = "couldn't be used yet: waiting on " + ", ".join(
            f"{step} ({SETUP_STEPS[step]['what']})" for step in missing
        )
    elif calls:
        verdict = FAILING
        why = f"called {len(calls)}x in its first week, and every call errored"
    elif tools:
        verdict = UNUSED
        why = "nobody called " + ", ".join(tools) + " in its first week"
    else:
        verdict = UNMEASURED
        why = "it changed no tool ARI logs, so tool use can't say whether it got used"
    return {
        "release": row.release,
        "shipped": shipped.astimezone().strftime("%a %b %-d"),
        "build": build.title if build else None,
        "what": [commit["subject"] for commit in row.commits][:5],
        "tools": tools,
        "setup_steps": steps,
        "verdict": verdict,
        "why": why,
    }


def _build_for(session: Session, row: BuildLogRow) -> BuildProposalRow | None:
    """The build from the list that shipped as this release, if one did ("ship it" names its commit)."""
    short = row.commit[:7]
    return session.scalars(
        select(BuildProposalRow).where(BuildProposalRow.status == DONE, BuildProposalRow.result.contains(short))
    ).first()


def _release_text(row: BuildLogRow, build: BuildProposalRow | None) -> str:
    parts = [f"{commit['subject']}\n{commit.get('body', '')}" for commit in row.commits]
    if build is not None:
        parts += [build.title, build.why, build.brief]
    return "\n".join(parts)


def _mentioned(text: str, known: set[str]) -> set[str]:
    return {name for name in known if re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", text)}


# --- weighing a new proposal ----------------------------------------------------------------


def track_record(
    session: Session,
    *,
    title: str,
    brief: str,
    now: datetime,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    """Judged releases that resemble a proposal, the closest first. Unmeasured ones don't count."""
    proposal = _words(f"{title}\n{brief}")
    similar = []
    for verdict in review_releases(session, now=now, env=env, home=home):
        if verdict["verdict"] not in (*WEIGHS_AGAINST, *WEIGHS_FOR):
            continue
        release = _words(" ".join([verdict["build"] or "", *verdict["what"]])) | set(verdict["tools"])
        shared_tools = proposal & set(verdict["tools"])
        overlap = len(proposal & release) / max(1, min(len(proposal), len(release)))
        if shared_tools or (len(proposal & release) >= 2 and overlap >= 0.3):
            similar.append((len(shared_tools), overlap, verdict))
    similar.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [verdict for _, _, verdict in similar]


def weigh(why: str, record: list[dict[str, Any]]) -> tuple[str, str | None]:
    """The proposal's reason with the closest similar release's record added, and how it weighs."""
    if not record:
        return why, None
    closest = record[0]
    name = closest["build"] or (closest["what"][0] if closest["what"] else closest["release"])
    if closest["verdict"] in WEIGHS_AGAINST:
        note = (f"Weighing against it: a similar build, “{name}”, shipped {closest['shipped']} "
                f"and {closest['why']}.")
        return f"{why.rstrip()} {note}".strip(), "against"
    note = f"In its favor: a similar build, “{name}”, shipped {closest['shipped']} and was {closest['why']}."
    return f"{why.rstrip()} {note}".strip(), "for"


def _words(text: str) -> set[str]:
    return {word for word in _WORD.findall(text.lower()) if word not in _STOP}


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)
