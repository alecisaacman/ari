from __future__ import annotations

import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from ari_core.build_log import record_release
from ari_core.builds import DONE, list_builds
from ari_core.release_review import (
    BLOCKED,
    FAILING,
    UNMEASURED,
    UNUSED,
    USED,
    missing_setup,
    review_releases,
    setup_steps_named,
    tools_touched,
)
from ari_core.self_evaluation import evidence, propose
from ari_memory import create_engine, create_session_factory
from ari_memory.tables import BuildProposalRow, SkillInvocationRow
from sqlalchemy import inspect

NOW = datetime(2026, 12, 16, 6, 0, tzinfo=UTC)
SHIPPED = NOW - timedelta(days=9)
KNOWN = {"mac_open", "calendar_delete", "email_search", "get_calendar", "recall"}


def _factory(tmp_path: Path):
    return create_session_factory(create_engine(f"sqlite+pysqlite:///{tmp_path / 'ari.db'}"))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
        _git(repo, "add", name)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    return repo


def _release(session, name: str, *, subject: str, tools: list[str] | None, body: str = "",
             shipped: datetime = SHIPPED, commit: str | None = None) -> None:
    record_release(
        session, release=name, commit=commit or uuid4().hex, shipped_at=shipped,
        commits=[{"sha": "abc1234", "subject": subject, "body": body}], files=["x.py"], tools=tools,
    )


def _call(session, tool: str, *, at: datetime, error: bool = False) -> None:
    session.add(SkillInvocationRow(
        id=uuid4(), occurred_at=at, channel="imessage", skill_kind="custom_tool", skill_name="brain",
        tool_name=tool, summary="", payload={}, is_error=error,
    ))
    session.commit()


def _verdicts(session, **kwargs) -> dict[str, dict]:
    return {verdict["release"]: verdict for verdict in review_releases(session, now=NOW, **kwargs)}


def test_a_release_records_the_tools_its_code_changed_not_its_tests_or_docs(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = _commit(repo, {"brain.py": 'TOOLS = [{"name": "mac_open"}]\n'}, "feat: mac")
    second = _commit(repo, {
        "brain.py": 'TOOLS = [{"name": "mac_open"}, {"name": "calendar_delete"}]\n',
        "tests/test_brain.py": 'assert call("email_search")\n',
        "docs/calendar.md": 'ARI can "recall" now.\n',
    }, "feat(calendar): delete events")
    # The line that changed holds both names, so both tools may have changed.
    assert tools_touched(repo, first, second, KNOWN) == ["calendar_delete", "mac_open"]
    assert tools_touched(repo, None, first, KNOWN) == ["mac_open"]
    third = _commit(repo, {"local.py": 'INTENT = "get_calendar"  # was recall, unquoted\n'}, "feat: local")
    assert tools_touched(repo, second, third, KNOWN) == ["get_calendar"]


def test_each_release_is_judged_by_its_first_week(tmp_path: Path) -> None:
    with _factory(tmp_path)() as session:
        _release(session, "used", subject="feat(mac): open apps", tools=["mac_open"])
        _release(session, "unused", subject="feat(calendar): delete events", tools=["calendar_delete"])
        _release(session, "failing", subject="feat(email): search", tools=["email_search"])
        _release(session, "unmeasured", subject="fix(watchdog): text once", tools=[])
        _release(session, "too new", subject="feat: recall", tools=["recall"], shipped=NOW - timedelta(days=3))
        _release(session, "too old", subject="feat: recall", tools=["recall"], shipped=NOW - timedelta(days=40))
        _call(session, "mac_open", at=SHIPPED + timedelta(days=1))
        _call(session, "mac_open", at=SHIPPED + timedelta(days=2))
        _call(session, "email_search", at=SHIPPED + timedelta(days=1), error=True)
        # A call after the first week, or before the release, isn't the release's.
        _call(session, "calendar_delete", at=SHIPPED + timedelta(days=8))
        _call(session, "calendar_delete", at=SHIPPED - timedelta(hours=1))
        verdicts = _verdicts(session, env={}, home=tmp_path)
    assert set(verdicts) == {"used", "unused", "failing", "unmeasured"}
    assert verdicts["used"]["verdict"] == USED and verdicts["used"]["why"] == "used in its first week: mac_open 2x"
    assert verdicts["unused"]["verdict"] == UNUSED
    assert verdicts["unused"]["why"] == "nobody called calendar_delete in its first week"
    assert verdicts["failing"]["verdict"] == FAILING
    assert verdicts["unmeasured"]["verdict"] == UNMEASURED


def test_a_release_waiting_on_a_setup_step_is_blocked_not_unused(tmp_path: Path) -> None:
    body = "Run `ari-live connect-gmail` once to give ARI the app password."
    with _factory(tmp_path)() as session:
        _release(session, "gmail", subject="feat(email): ARI reads Gmail", body=body, tools=["email_search"])
        _release(session, "voice", subject="feat(studio): narrate in my voice from the voice sample", tools=[])
        blocked = _verdicts(session, env={}, home=tmp_path)
        assert blocked["gmail"]["verdict"] == BLOCKED
        assert "ari-live connect-gmail (the Gmail app password)" in blocked["gmail"]["why"]
        # A feature with no tool of its own still reports what it's waiting on.
        assert blocked["voice"]["verdict"] == BLOCKED
        # Once the step is done and nobody uses it, it's unused; once used, used.
        sample = tmp_path / "media" / "voice" / "alec-sample.wav"
        sample.parent.mkdir(parents=True)
        sample.write_bytes(b"RIFF")
        done = _verdicts(session, env={"ARI_GMAIL_APP_PASSWORD": "x" * 16}, home=tmp_path)
        assert done["gmail"]["verdict"] == UNUSED and done["voice"]["verdict"] == UNMEASURED
        _call(session, "email_search", at=SHIPPED + timedelta(days=1))
        assert _verdicts(session, env={}, home=tmp_path)["gmail"]["verdict"] == USED


def test_setup_steps_are_read_from_the_releases_own_words() -> None:
    assert setup_steps_named("Turn it on with ari-live connect-builds; needs connect-replicate too.") == [
        "ari-live connect-builds", "ari-live connect-replicate",
    ]
    assert setup_steps_named("connect-mac lets ARI open apps") == ["ari-live connect-mac"]
    assert setup_steps_named("feat: a better watchdog") == []
    assert missing_setup(["ari-live connect-mac"], env={"ARI_MAC_CONTROL": "0"}, home=Path("/nowhere")) == [
        "ari-live connect-mac"
    ]
    assert missing_setup(["ari-live connect-mac"], env={"ARI_MAC_CONTROL": "1"}, home=Path("/nowhere")) == []


def test_a_release_logged_before_tools_were_recorded_is_read_from_its_commits(tmp_path: Path) -> None:
    with _factory(tmp_path)() as session:
        _release(session, "old", subject="feat(mac): mac_open opens any app", tools=None)
        _call(session, "mac_open", at=SHIPPED + timedelta(days=1))
        verdict = _verdicts(session, env={}, home=tmp_path)["old"]
    assert verdict["tools"] == ["mac_open"] and verdict["verdict"] == USED


def test_a_release_that_shipped_a_build_from_the_list_is_named_by_it(tmp_path: Path) -> None:
    sha = "abc1234" + "0" * 33
    with _factory(tmp_path)() as session:
        session.add(BuildProposalRow(
            id=uuid4(), title="Delete calendar events", why="Asked twice.", brief="Add calendar_delete.",
            status=DONE, source="ari.self-evaluation", created_at=SHIPPED - timedelta(days=2),
            result="Shipped as abc1234 and live.",
        ))
        session.commit()
        _release(session, "r", subject="feat: add it", tools=["calendar_delete"], commit=sha)
        verdict = _verdicts(session, env={}, home=tmp_path)["r"]
    assert verdict["build"] == "Delete calendar events" and verdict["verdict"] == UNUSED


def test_an_unused_build_weighs_against_a_similar_proposal_and_a_used_one_for_it(tmp_path: Path) -> None:
    with _factory(tmp_path)() as session:
        _release(session, "cal", subject="feat(calendar): delete calendar events from a text", tools=["calendar_delete"])
        _release(session, "mac", subject="feat(mac): open apps on the Mac", tools=["mac_open"])
        _release(session, "infra", subject="fix(watchdog): text each failure once", tools=[])
        _call(session, "mac_open", at=SHIPPED + timedelta(days=1))
        evidence_now = evidence(session, now=NOW, home=tmp_path)["did_what_shipped_get_used"]
        assert [verdict["verdict"] for verdict in evidence_now] == [UNUSED, USED, UNMEASURED]

        against = propose(session, title="Move calendar events", why="He moves meetings by hand.",
                          brief="Add calendar_move beside calendar_delete.", now=NOW)
        assert against == "proposed: Move calendar events (weighed against by a similar release)"
        [build] = list_builds(session)
        assert build.why.startswith("He moves meetings by hand. Weighing against it: a similar build")
        assert "nobody called calendar_delete in its first week" in build.why
        session.get(BuildProposalRow, build.id).status = "declined"
        session.commit()

        favor = propose(session, title="Quit apps on the Mac", why="Asked for it.",
                        brief="Quit apps on the Mac from a text, like opening apps.", now=NOW)
        assert favor == "proposed: Quit apps on the Mac (weighed for by a similar release)"
        assert "In its favor" in list_builds(session)[0].why and "mac_open 1x" in list_builds(session)[0].why
        session.get(BuildProposalRow, list_builds(session)[0].id).status = "declined"
        session.commit()

        # An unrelated proposal, or one like a release tool use can't judge, carries nothing.
        plain = propose(session, title="Text the watchdog's failures once", why="Noise.",
                        brief="Text each watchdog failure once.", now=NOW)
        assert plain == "proposed: Text the watchdog's failures once"
        assert list_builds(session)[0].why == "Noise."


def test_a_live_store_from_before_gets_the_tools_column(tmp_path: Path) -> None:
    path = tmp_path / "ari.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            'CREATE TABLE build_log (id CHAR(32) PRIMARY KEY, "release" VARCHAR(64) UNIQUE, "commit" VARCHAR(64), '
            "shipped_at DATETIME, commits JSON, files JSON)"
        )
    engine = create_engine(f"sqlite+pysqlite:///{path}")
    assert "tools" in {column["name"] for column in inspect(engine).get_columns("build_log")}


def test_installing_a_release_records_the_real_tools_it_changed(tmp_path: Path, monkeypatch) -> None:
    from ari_core import build_log
    from ari_memory.tables import BuildLogRow
    from sqlalchemy import select

    repo = _repo(tmp_path)
    first = _commit(repo, {"brain.py": "TOOLS = []\n"}, "feat: start")
    second = _commit(repo, {"brain.py": 'TOOLS = [{"name": "mac_open"}]\n'}, "feat(mac): open apps")
    database = f"sqlite+pysqlite:///{tmp_path / 'ari.db'}"
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setattr("ari_core.core.env.load_local_env", lambda *args, **kwargs: None)
    assert build_log.main(["record", "--release", "r1", "--repo", str(repo), "--to", second, "--since", first]) == 0
    with create_session_factory(create_engine(database))() as session:
        row = session.scalars(select(BuildLogRow)).one()
    assert row.tools == ["mac_open"]
