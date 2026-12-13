from __future__ import annotations

import subprocess
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from ari_core import brain_usage
from ari_core.action_desk import ActionDesk
from ari_core.brain import BrainResponse
from ari_core.brain_usage import ModelCall, record_model_call
from ari_core.core import pause as pause_module
from ari_imessage_gateway.config import ImessageSettings
from ari_imessage_gateway.gateway import ImessageGateway
from ari_imessage_gateway.launchd import dump_query, render_plists
from ari_imessage_gateway.messages_app import MessagesApp
from ari_memory import create_engine, create_session_factory
from ari_memory.tables import AlertRow
from sqlalchemy.orm import Session, sessionmaker

SELF = "+15555550100"


class FakeMessages(MessagesApp):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []

    def send(self, handle: str, body: str) -> bool:
        self.sent.append((handle, body))
        return True


class FakeBrain:
    """Stands in for ARI's brain; records what reached it and can call tools."""

    def __init__(self, reply: str = "On it.", tool_call: tuple[str, dict[str, Any]] | None = None) -> None:
        self.reply = reply
        self.tool_call = tool_call
        self.texts: list[str] = []
        self.tool_results: list[dict[str, Any]] = []

    def __call__(self, *, text, history, dispatch_tool, **_: Any) -> BrainResponse:
        self.texts.append(text)
        if self.tool_call is not None:
            self.tool_results.append(dispatch_tool(*self.tool_call))
        messages = [
            *history,
            {"role": "user", "content": text},
            {"role": "assistant", "content": [{"type": "text", "text": self.reply}]},
        ]
        return BrainResponse(reply=self.reply, messages=messages)


@pytest.fixture
def ledger_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("ari-state")


@pytest.fixture
def session_factory(ledger_dir: Path) -> sessionmaker[Session]:
    return create_session_factory(create_engine(f"sqlite+pysqlite:///{ledger_dir / 'ari.db'}"))


@pytest.fixture(autouse=True)
def isolated_pause(monkeypatch: pytest.MonkeyPatch, ledger_dir: Path) -> None:
    monkeypatch.setattr(pause_module, "PAUSED_MARKER_PATH", ledger_dir / ".paused")
    monkeypatch.setattr(brain_usage, "_budget_file", lambda: ledger_dir / "brain-budget.json")
    monkeypatch.delenv("ARI_BRAIN_MONTHLY_BUDGET_USD", raising=False)


@pytest.fixture
def settings(ledger_dir: Path) -> ImessageSettings:
    state_dir = ledger_dir / "imessage"
    state_dir.mkdir()
    return ImessageSettings(
        self_identifiers=(SELF,),
        reply_to=SELF,
        dump_path=state_dir / "self-thread.tsv",
        state_dir=state_dir,
        quiet_hours=None,
    )


def write_dump(settings: ImessageSettings, *rows: tuple[int, str] | tuple[int, str, int]) -> None:
    lines = []
    for row in rows:
        rowid, text = row[0], row[1]
        associated = row[2] if len(row) > 2 else 0
        lines.append(f"{rowid}|{text.encode().hex()}||0|{SELF}|{associated}")
    settings.dump_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def make_gateway(
    settings, session_factory, *, brain=None, desk=None, messages=None, signal_engine=False, **kwargs
) -> ImessageGateway:
    # The signal engine stays off unless a test turns it on.
    return ImessageGateway(
        settings=settings,
        session_factory=session_factory,
        action_desk=desk,
        messages_app=messages or FakeMessages(),
        respond=brain or FakeBrain(),
        signal_engine=signal_engine,
        **kwargs,
    )


def seed(gateway: ImessageGateway, settings: ImessageSettings, last_rowid: int = 1) -> None:
    write_dump(settings, (last_rowid, "old message"))
    assert gateway.poll_once().status == "seeded"


def test_first_poll_starts_from_now_instead_of_replaying_the_thread(settings, session_factory) -> None:
    brain = FakeBrain()
    gateway = make_gateway(settings, session_factory, brain=brain)
    write_dump(settings, (1, "very old"), (2, "also old"))

    assert gateway.poll_once().status == "seeded"
    assert gateway.poll_once().handled == 0
    assert brain.texts == []


def test_new_message_reaches_the_brain_and_the_reply_is_sent(settings, session_factory) -> None:
    brain = FakeBrain(reply="You have two open loops.")
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "What's on my plate?"))

    report = gateway.poll_once()

    assert report.handled == 1
    assert brain.texts == ["What's on my plate?"]
    assert messages.sent == [(SELF, "You have two open loops.")]


def test_own_replies_and_tapbacks_are_not_treated_as_new_messages(settings, session_factory) -> None:
    brain = FakeBrain(reply="Filed it.")
    gateway = make_gateway(settings, session_factory, brain=brain)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "Remind me to call Sam"))
    gateway.poll_once()
    # ARI's reply lands in the self-thread as if Alec sent it, plus a tapback.
    write_dump(settings, (1, "old message"), (2, "Remind me to call Sam"), (3, "Filed it."), (4, "Loved it", 2000))

    assert gateway.poll_once().handled == 0
    assert brain.texts == ["Remind me to call Sam"]


def test_a_message_that_fails_is_retried_without_replaying_earlier_ones(settings, session_factory) -> None:
    calls: list[str] = []

    def flaky(*, text, history, **_: Any) -> BrainResponse:
        calls.append(text)
        if text == "second" and calls.count("second") == 1:
            raise RuntimeError("model unavailable")
        return BrainResponse(reply=f"ok {text}", messages=[*history, {"role": "user", "content": text}])

    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=flaky, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "first"), (3, "second"))

    assert gateway.poll_once().status == "error"
    assert gateway.poll_once().status == "ok"
    assert calls == ["first", "second", "second"]
    assert [body for _, body in messages.sent] == ["ok first", "ok second"]


def test_stop_pauses_ari_and_nothing_else_is_acted_on_until_resume(settings, session_factory) -> None:
    brain = FakeBrain()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "ARI stop"), (3, "draft my cover letter"))

    gateway.poll_once()

    assert pause_module.get_pause_state()["paused"] is True
    assert brain.texts == []
    write_dump(settings, (1, "old"), (2, "ARI stop"), (3, "draft my cover letter"), (4, "ARI resume"), (5, "hi"))
    gateway.poll_once()
    assert pause_module.get_pause_state()["paused"] is False
    assert brain.texts == ["hi"]
    assert "Paused" in messages.sent[0][1]
    assert "Resumed" in messages.sent[1][1]


def test_proposal_waits_for_alec_and_yes_runs_it_once_through_the_gateway(
    settings, session_factory, ledger_dir: Path, tmp_path: Path
) -> None:
    desk = ActionDesk(ledger_dir / "ledger.db", pause_state_reader=lambda: {"paused": False})
    brain = FakeBrain(
        reply="I can add that note. Reply yes to approve.",
        tool_call=(
            "propose_action",
            {
                "action_type": "write_file",
                "path": "notes/today.md",
                "content": "Call Sam Thursday\n",
                "summary": "Write notes/today.md with the reminder to call Sam.",
            },
        ),
    )
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, desk=desk, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "Add 'call Sam Thursday' to today's notes"))

    gateway.poll_once()

    assert "proposal_id" in brain.tool_results[0]
    assert not (tmp_path / "notes" / "today.md").exists()
    assert [item.summary for item in desk.pending()] == ["Write notes/today.md with the reminder to call Sam."]

    write_dump(settings, (1, "old"), (2, "Add 'call Sam Thursday' to today's notes"), (3, "Yes"))
    gateway.poll_once()

    assert (tmp_path / "notes" / "today.md").read_text(encoding="utf-8") == "Call Sam Thursday\n"
    assert desk.pending() == []
    assert messages.sent[-1][1].startswith("Done.")
    # "Yes" was decided by ARI from Alec's reply; it never reached the model.
    assert brain.texts == ["Add 'call Sam Thursday' to today's notes"]


def test_no_cancels_the_proposal(settings, session_factory, ledger_dir: Path, tmp_path: Path) -> None:
    desk = ActionDesk(ledger_dir / "ledger.db", pause_state_reader=lambda: {"paused": False})
    desk.propose(
        {"action_type": "write_file", "path": "x.txt", "content": "x", "summary": "Write x.txt."},
        surface="imessage",
    )
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, desk=desk, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "no"))

    gateway.poll_once()

    assert desk.pending() == []
    assert not (tmp_path / "x.txt").exists()
    assert messages.sent[-1][1] == "Cancelled: Write x.txt."


def test_yes_with_several_proposals_asks_which_one(settings, session_factory, ledger_dir: Path) -> None:
    desk = ActionDesk(ledger_dir / "ledger.db", pause_state_reader=lambda: {"paused": False})
    for name in ("a", "b"):
        desk.propose(
            {"action_type": "write_file", "path": f"{name}.txt", "content": name, "summary": f"Write {name}.txt."},
            surface="imessage",
        )
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, desk=desk, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "yes"))

    gateway.poll_once()

    assert "2 things are waiting" in messages.sent[-1][1]
    assert len(desk.pending()) == 2


def test_proposal_outside_the_workspace_is_refused(ledger_dir: Path) -> None:
    desk = ActionDesk(ledger_dir / "ledger.db", pause_state_reader=lambda: {"paused": False})

    result = desk.propose(
        {"action_type": "write_file", "path": "../escape.txt", "content": "x", "summary": "Escape."},
        surface="imessage",
    )

    assert "error" in result
    assert desk.pending() == []


def test_approval_survives_an_expired_lease(ledger_dir: Path, tmp_path: Path) -> None:
    clock = {"now": datetime(2026, 10, 20, 9, 0, tzinfo=UTC)}
    desk = ActionDesk(
        ledger_dir / "ledger.db",
        clock=lambda: clock["now"],
        pause_state_reader=lambda: {"paused": False},
    )
    desk.propose(
        {"action_type": "write_file", "path": "late.txt", "content": "late\n", "summary": "Write late.txt."},
        surface="imessage",
    )
    # Alec answers the next day, long after the worker's lease expired.
    clock["now"] += timedelta(days=1)

    step = desk.approve(desk.pending()[0].task_id, approved_by="alec", reason="test")

    assert step.succeeded
    assert (tmp_path / "late.txt").read_text(encoding="utf-8") == "late\n"


def test_important_alerts_are_sent_once_with_their_reason(settings, session_factory) -> None:
    now = datetime(2026, 10, 20, 15, 0, tzinfo=UTC)
    with session_factory() as session:
        for level, title in (("elevated", "Application deadline"), ("visible", "Minor note")):
            session.add(
                AlertRow(
                    id=uuid4(),
                    state_date=date(2026, 10, 20),
                    fingerprint=title,
                    status="pending",
                    channel="phone",
                    escalation_level=level,
                    title=title,
                    message="",
                    reason="The Stripe application closes tomorrow and is still a draft",
                    source_signal_ids=[],
                    created_at=now - timedelta(hours=1),
                )
            )
        session.commit()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now)
    seed(gateway, settings)

    assert gateway.poll_once().alerts_sent == 1
    assert gateway.poll_once().alerts_sent == 0
    assert messages.sent == [
        (SELF, "Application deadline. The Stripe application closes tomorrow and is still a draft")
    ]


def test_dry_run_sends_and_saves_nothing(settings, session_factory) -> None:
    gateway = make_gateway(settings, session_factory)
    seed(gateway, settings)
    messages = FakeMessages()
    dry = make_gateway(settings, session_factory, messages=messages, dry_run=True)
    write_dump(settings, (1, "old"), (2, "hello"))

    report = dry.poll_once()

    assert report.replies == ["On it."]
    assert messages.sent == []
    assert make_gateway(settings, session_factory).poll_once().handled == 1


def test_stale_dump_is_reported_not_guessed(settings, session_factory) -> None:
    write_dump(settings, (1, "x"))
    old = (datetime.now() - timedelta(minutes=10)).timestamp()
    import os

    os.utime(settings.dump_path, (old, old))

    assert make_gateway(settings, session_factory).poll_once().status == "dump_unavailable"


def test_messages_app_passes_text_as_arguments_not_script() -> None:
    calls: list[list[str]] = []

    def runner(argv, **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    MessagesApp(runner=runner).send(SELF, 'say "hi" & do shell script "rm -rf ~"')

    assert calls[0][-2:] == [SELF, 'say "hi" & do shell script "rm -rf ~"']
    assert "rm -rf" not in calls[0][2]


def test_dump_job_runs_sqlite3_directly_and_escapes_identifiers(settings) -> None:
    query = dump_query(("+15555550100", "o'brien@icloud.com"))
    plists = render_plists(settings, label_prefix="com.test.ari", source_root=Path("/src"))

    assert "'o''brien@icloud.com'" in query
    import plistlib

    dump = plistlib.loads(plists["com.test.ari.imessage-dump.plist"])
    assert dump["ProgramArguments"][0] == "/usr/bin/sqlite3"
    assert "-readonly" in dump["ProgramArguments"]
    poll = plistlib.loads(plists["com.test.ari.imessage-poll.plist"])
    assert "ANTHROPIC_API_KEY" not in poll.get("EnvironmentVariables", {})
    # Files the jobs write (the message snapshot, logs, state) are owner-only.
    assert dump["Umask"] == poll["Umask"] == 0o077


def spend(session_factory, model: str, output_tokens: int) -> None:
    with session_factory() as session:
        record_model_call(
            session,
            ModelCall(model=model, input_tokens=0, output_tokens=output_tokens, cache_write_tokens=0,
                      cache_read_tokens=0, web_searches=0),
            channel="imessage",
            escalated=model.startswith("claude-sonnet"),
        )


def test_spend_command_reports_this_month_without_calling_a_model(settings, session_factory) -> None:
    spend(session_factory, "claude-sonnet-5-5", 100_000)  # $1.00
    brain = FakeBrain()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "ARI spend?"))

    gateway.poll_once()

    assert brain.texts == []
    # The watchdog also notices a $1 day, after the reply.
    assert messages.sent[0][1] == "$1.00 of $10.00 this month, over 1 model requests (1 on the deeper model)."


def test_exhausted_budget_stops_model_calls_until_alec_raises_it(settings, session_factory, monkeypatch) -> None:
    monkeypatch.setenv("ARI_BRAIN_PROVIDER", "api")  # the API budget only gates the API provider
    spend(session_factory, "claude-sonnet-5-5", 1_000_000)  # $10.00
    brain = FakeBrain(reply="Here you go.")
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "what's on today?"))

    gateway.poll_once()

    assert brain.texts == []
    assert "budget" in messages.sent[0][1]
    write_dump(settings, (1, "old"), (2, "what's on today?"), (3, "ARI budget 15"), (4, "what's on today, then?"))
    gateway.poll_once()
    assert brain_usage.monthly_budget_usd() == 15.0
    assert brain.texts == ["what's on today, then?"]


def test_brain_requests_are_recorded_through_the_gateway(settings, session_factory) -> None:
    def costly(*, text, history, record_call, **_: Any) -> BrainResponse:
        record_call(ModelCall("claude-haiku-5-5", 2_000, 100, 0, 0, 0), False)
        return BrainResponse(reply="ok", messages=[*history, {"role": "user", "content": text}])

    gateway = make_gateway(settings, session_factory, brain=costly)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "hi"))
    gateway.poll_once()

    with session_factory() as session:
        month = brain_usage.month_spend(session)
    assert month.requests == 1
    assert abs(month.spent_usd - 0.00025) < 1e-9


def test_local_env_skips_placeholders_and_never_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ari_core.core.env import load_local_env

    env_file = tmp_path / "ari.env"
    env_file.write_text("# comment\nARI_TEST_BLANK=\nARI_TEST_SET='value'\nARI_TEST_KEEP=file\n", encoding="utf-8")
    monkeypatch.delenv("ARI_TEST_BLANK", raising=False)
    monkeypatch.delenv("ARI_TEST_SET", raising=False)
    monkeypatch.setenv("ARI_TEST_KEEP", "environment")

    load_local_env(env_file)

    import os

    assert "ARI_TEST_BLANK" not in os.environ
    assert os.environ["ARI_TEST_SET"] == "value"
    assert os.environ["ARI_TEST_KEEP"] == "environment"
    monkeypatch.delenv("ARI_TEST_SET")


def test_a_failed_send_is_reported_not_swallowed(settings, session_factory) -> None:
    class Refusing(FakeMessages):
        def send(self, handle: str, body: str) -> bool:
            self.last_error = "Not authorized to send Apple events to Messages. (-1743)"
            return False

    gateway = make_gateway(settings, session_factory, messages=Refusing())
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "hello"))

    report = gateway.poll_once()

    assert report.status == "send_failed"
    assert "-1743" in report.detail


def attributed_body(text: str) -> bytes:
    """An attributedBody blob laid out the way Messages stores one (typedstream)."""
    raw = text.encode("utf-8")
    if len(raw) < 0x80:
        length = bytes([len(raw)])
    else:
        length = b"\x81" + len(raw).to_bytes(2, "little")
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84"
        b"\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x95\x84\x01+"
        + length
        + raw
        + b"\x86\x84\x02iI\x01\x10\x92\x84\x84\x84\x0cNSDictionary\x00"
    )


def test_text_is_read_by_its_stored_length_not_guessed() -> None:
    from ari_imessage_gateway.dump import extract_text

    # 106 bytes long: the length byte is "j", which a guess used to keep.
    reply = "Nothing on your plate right now. No open loops, and no daily state recorded for today, Tuesday Oct 27."
    assert extract_text(None, attributed_body(reply)) == reply
    long_reply = "x" * 188
    assert extract_text(None, attributed_body(long_reply)) == long_reply
    assert extract_text(None, attributed_body("What’s on my plate \U0001F37D")) == "What’s on my plate \U0001F37D"


def test_attachment_only_message_has_no_text() -> None:
    from ari_imessage_gateway.dump import extract_text

    assert extract_text(None, attributed_body("￼")) is None
    assert extract_text(None, b"\x04\x0bstreamtyped garbage kIMBaseWritingDirectionAttributeName") is None


def test_reply_echoed_back_in_binary_form_is_not_answered(settings, session_factory) -> None:
    # Tonight's loop: ARI's reply came back with no text column, only attributedBody.
    brain = FakeBrain(reply="Nothing on your plate right now. No open loops, and no daily state for today.")
    gateway = make_gateway(settings, session_factory, brain=brain)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "What’s on my plate"))
    gateway.poll_once()
    echo = attributed_body("Nothing on your plate right now.  No open loops, and no daily state for today.")
    lines = settings.dump_path.read_text().splitlines()
    lines.append(f"3||{echo.hex()}|0|{SELF}|0")
    lines.append(f"4||{attributed_body(chr(0xFFFC)).hex()}|0|{SELF}|0")
    settings.dump_path.write_text("\n".join(lines) + "\n")

    assert gateway.poll_once().handled == 0
    assert brain.texts == ["What’s on my plate"]


def test_circuit_breaker_pauses_ari_instead_of_looping(settings, session_factory) -> None:
    from ari_core.conversation import LOOP_MAX_REQUESTS

    for _ in range(LOOP_MAX_REQUESTS):
        spend(session_factory, "claude-haiku-5-5", 10)
    brain = FakeBrain()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "something that would loop"))

    gateway.poll_once()

    assert brain.texts == []
    assert pause_module.get_pause_state()["paused"] is True
    assert "paused myself" in messages.sent[-1][1]


def apple_ns(moment: datetime) -> int:
    return int((moment - datetime(2001, 1, 1, tzinfo=UTC)).total_seconds() * 1e9)


def dump_line(rowid: int, text: str, sent_at: datetime) -> str:
    return f"{rowid}|{text.encode().hex()}||{apple_ns(sent_at)}|{SELF}|0"


def test_late_reply_explains_the_downtime_from_recorded_facts(settings, session_factory) -> None:
    now = datetime(2026, 10, 28, 4, 57, tzinfo=UTC)
    brain = FakeBrain(reply="Nothing on your plate right now.")
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages, now=lambda: now)
    seed(gateway, settings)
    # ARI last ran at 4:20; the Mac slept; Alec texted at 4:41.
    (settings.state_dir / "last-run").write_text((now - timedelta(minutes=37)).isoformat())
    settings.dump_path.write_text(
        "\n".join([f"1|{b'old'.hex()}||0|{SELF}|0", dump_line(2, "What's on my plate", now - timedelta(minutes=16))]) + "\n"
    )

    gateway.poll_once()

    notice, reply = (body for _, body in messages.sent)
    assert notice.startswith("Sorry for the slow reply. You sent this at ")
    assert "I wasn't running from" in notice and "most likely because your Mac was asleep" in notice
    assert reply == "Nothing on your plate right now."
    # The notice comes back into the thread too, and is never answered.
    settings.dump_path.write_text(settings.dump_path.read_text() + dump_line(3, notice, now) + "\n")
    assert gateway.poll_once().handled == 0
    assert brain.texts == ["What's on my plate"]


def test_gap_notice_says_what_ari_is_catching_up_on(settings, session_factory) -> None:
    from ari_core.reminders import set_reminder

    now = datetime(2026, 10, 28, 4, 57, tzinfo=UTC)
    with session_factory() as session:
        set_reminder(session, text="Stretch.", remind_at=now - timedelta(minutes=30), now=now - timedelta(hours=1))
    brain = FakeBrain(reply="Done.")
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages, now=lambda: now)
    seed(gateway, settings)
    # ARI slept from 4:10; Alec texted twice while it was off, and a reminder came due.
    (settings.state_dir / "last-run").write_text((now - timedelta(minutes=47)).isoformat())
    settings.dump_path.write_text(
        "\n".join([
            f"1|{b'old'.hex()}||0|{SELF}|0",
            dump_line(2, "add milk", now - timedelta(minutes=20)),
            dump_line(3, "and eggs", now - timedelta(minutes=19)),
        ]) + "\n"
    )

    gateway.poll_once()

    sent = [body for _, body in messages.sent]
    notice = sent[0]
    assert "I wasn't running from" in notice
    assert "Catching up now: answering your 2 messages in order and sending 1 reminder that came due" in notice
    # One notice for the whole gap, then the replies, then the reminder it promised.
    assert sum("slow reply" in body for body in sent) == 1
    assert sent[-1].startswith("Reminder: Stretch.")
    assert brain.texts == ["add milk", "and eggs"]


def test_prompt_reply_has_no_notice(settings, session_factory) -> None:
    now = datetime(2026, 10, 28, 4, 57, tzinfo=UTC)
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now)
    seed(gateway, settings)
    settings.dump_path.write_text(dump_line(2, "hi", now - timedelta(seconds=15)) + "\n")

    gateway.poll_once()

    assert [body for _, body in messages.sent] == ["On it."]


def test_own_messages_are_never_answered_even_with_an_empty_conversation(settings, session_factory) -> None:
    brain = FakeBrain()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "ARI stop"))
    gateway.poll_once()
    with session_factory() as session:
        from ari_core.memory import save_conversation_state

        save_conversation_state(session, channel="imessage", cursor=2, messages=[])
    write_dump(settings, (1, "old"), (2, "ARI stop"), (3, messages.sent[-1][1]))

    assert gateway.poll_once().handled == 0


def test_signal_engine_runs_on_schedule_and_asks_for_a_check_in(settings, session_factory) -> None:
    now = datetime(2026, 10, 28, 16, 0, tzinfo=UTC)
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now, signal_engine=True)
    seed(gateway, settings)

    report = gateway.poll_once()

    assert report.signals_raised >= 1
    assert messages.sent == [
        (SELF, "You haven't checked in today. What are your priorities, and what would make today a win?")
    ]
    # Within the half hour it doesn't run again, and the alert is never repeated.
    assert gateway.poll_once().signals_raised == 0
    assert len(messages.sent) == 1


def test_signal_engine_waits_while_ari_is_paused(settings, session_factory) -> None:
    pause_module.pause("test")
    gateway = make_gateway(settings, session_factory, signal_engine=True)
    seed(gateway, settings)

    assert gateway.poll_once().signals_raised == 0
    assert not (settings.state_dir / "last-orchestration").exists()


def _pending_alert(state_date, created_at, fingerprint: str) -> AlertRow:
    return AlertRow(
        id=uuid4(),
        state_date=state_date,
        fingerprint=fingerprint,
        status="pending",
        channel="phone",
        escalation_level="elevated",
        title="No daily check-in recorded",
        message="",
        reason="",
        source_signal_ids=[],
        created_at=created_at,
    )


def test_alert_about_a_day_that_is_over_is_dismissed_not_sent(settings, session_factory) -> None:
    now = datetime(2026, 10, 28, 16, 0, tzinfo=UTC)
    yesterday = _pending_alert((now - timedelta(days=1)).astimezone().date(), now - timedelta(hours=8), "yesterday")
    yesterday_id = yesterday.id
    with session_factory() as session:
        session.add(yesterday)
        session.commit()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now, signal_engine=True)
    seed(gateway, settings)

    gateway.poll_once()

    with session_factory() as session:
        assert session.get(AlertRow, yesterday_id).status == "dismissed"
    # Only today's check-in question goes out, once.
    assert [text for _, text in messages.sent] == [
        "You haven't checked in today. What are your priorities, and what would make today a win?"
    ]


def test_alert_whose_condition_cleared_is_dismissed_before_it_is_sent(settings, session_factory) -> None:
    from ari_core.state import DailyStateUpdate, update_daily_state

    now = datetime(2026, 10, 28, 16, 0, tzinfo=UTC)
    with session_factory() as session:
        # Raised overnight, held for quiet hours; Alec then checked in before it went out.
        session.add(_pending_alert(now.astimezone().date(), now - timedelta(hours=8), "overnight"))
        session.commit()
        update_daily_state(
            session,
            day=now.astimezone().date(),
            update=DailyStateUpdate(priorities=["Outline"], win_condition="Outline done"),
            checked_at=now - timedelta(minutes=5),
        )
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now, signal_engine=True)
    seed(gateway, settings)

    gateway.poll_once()

    assert not any("checked in" in text for _, text in messages.sent)


def test_out_of_credits_is_explained_once_per_message_not_retried(settings, session_factory) -> None:
    import anthropic

    calls: list[str] = []

    def broke(*, text, **_: Any) -> BrainResponse:
        calls.append(text)
        error = anthropic.BadRequestError.__new__(anthropic.BadRequestError)
        Exception.__init__(error, "Your credit balance is too low to access the Anthropic API.")
        raise error

    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=broke, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "what's on my plate"))

    assert gateway.poll_once().status == "ok"
    assert gateway.poll_once().handled == 0  # not retried
    assert calls == ["what's on my plate"]
    assert "credits have run out" in messages.sent[-1][1]


def test_reminder_is_texted_when_due_even_in_quiet_hours_and_only_once(settings, session_factory) -> None:
    from dataclasses import replace

    from ari_core.reminders import set_reminder

    now = datetime(2026, 10, 28, 15, 0, tzinfo=UTC)
    with session_factory() as session:
        set_reminder(session, text="Call Sam about the Ramp offer.", remind_at=now + timedelta(minutes=1), now=now)
    clock = {"now": now}
    messages = FakeMessages()
    quiet_all_day = replace(settings, quiet_hours=(0, 23))
    gateway = make_gateway(quiet_all_day, session_factory, messages=messages, now=lambda: clock["now"])
    seed(gateway, quiet_all_day)

    assert gateway.poll_once().reminders_sent == 0  # not due yet
    clock["now"] = now + timedelta(minutes=1, seconds=5)
    assert gateway.poll_once().reminders_sent == 1
    assert gateway.poll_once().reminders_sent == 0
    assert messages.sent == [(SELF, "Reminder: Call Sam about the Ramp offer.")]


def test_late_reminder_says_when_it_was_due(settings, session_factory) -> None:
    from ari_core.reminders import set_reminder

    now = datetime(2026, 10, 28, 15, 0, tzinfo=UTC)
    with session_factory() as session:
        set_reminder(session, text="Submit the Stripe application.", remind_at=now + timedelta(minutes=1), now=now)
    messages = FakeMessages()
    later = now + timedelta(hours=2)
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: later)
    seed(gateway, settings)

    gateway.poll_once()

    text = messages.sent[-1][1]
    assert text.startswith("Reminder: Submit the Stripe application.")
    assert "This was due at" in text and "I wasn't running then" in text


def test_reminders_wait_while_ari_is_paused(settings, session_factory) -> None:
    from ari_core.reminders import set_reminder

    now = datetime(2026, 10, 28, 15, 0, tzinfo=UTC)
    with session_factory() as session:
        set_reminder(session, text="Stretch.", remind_at=now + timedelta(seconds=1), now=now)
    pause_module.pause("test")
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now + timedelta(minutes=1))
    seed(gateway, settings)

    assert gateway.poll_once().reminders_sent == 0
    assert messages.sent == []


def test_reminder_in_apple_reminders_is_not_texted_again(settings, session_factory) -> None:
    from ari_core.apple import AppleDesk
    from ari_core.reminders import pending_reminders, set_reminder

    now = datetime(2026, 10, 28, 15, 0, tzinfo=UTC)
    apple = AppleDesk(run=lambda command, payload: {"reminder": {"id": "apple-1", "title": payload["title"]}})
    with session_factory() as session:
        set_reminder(session, text="Call Sam.", remind_at=now + timedelta(minutes=1), now=now, apple=apple)
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now + timedelta(minutes=2))
    seed(gateway, settings)

    assert gateway.poll_once().reminders_sent == 0
    assert messages.sent == []
    with session_factory() as session:
        assert pending_reminders(session) == []


def test_morning_and_night_reviews_go_out_once_each_on_time(settings, session_factory) -> None:
    written: list[str] = []

    def write(kind, facts):
        written.append(kind)
        return {"message": f"{kind} review", "build": None}, None

    local = datetime(2026, 10, 28, 7, 30).astimezone()
    clock = {"now": local}
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: clock["now"], review_writer=write)
    seed(gateway, settings)

    gateway.poll_once()
    assert written == []  # before 8
    clock["now"] = local.replace(hour=11, minute=40)  # the Mac slept through 8
    assert gateway.poll_once().reviews_sent == 1
    assert gateway.poll_once().reviews_sent == 0
    clock["now"] = local.replace(hour=21, minute=5)
    assert gateway.poll_once().reviews_sent == 1
    assert written == ["morning", "night"]
    assert [text for _, text in messages.sent] == ["morning review", "night review"]


def test_a_morning_review_missed_until_afternoon_is_skipped(settings, session_factory) -> None:
    def write(kind, facts):
        raise AssertionError("stale review")

    afternoon = datetime(2026, 10, 28, 13, 0).astimezone()
    gateway = make_gateway(settings, session_factory, now=lambda: afternoon, review_writer=write)
    seed(gateway, settings)

    assert gateway.poll_once().reviews_sent == 0


def test_ari_review_on_demand(settings, session_factory) -> None:
    def write(kind, facts):
        return {"message": f"{kind} review now", "build": None}, None

    evening = datetime(2026, 10, 28, 18, 0).astimezone()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: evening, review_writer=write)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "ARI review"))

    gateway.poll_once()

    assert messages.sent[-1][1] == "night review now"


def test_the_poller_keeps_the_desktop_pets_status_current(settings, session_factory, ledger_dir) -> None:
    import json

    path = ledger_dir / "pet-status.json"
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, pet_status_path=path)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "what's on my plate"))

    gateway.poll_once()

    status = json.loads(path.read_text())
    assert status["thinking"] is False
    assert status["paused"] is False
    assert status["outOfCredits"] is False
    assert status["latest"] == messages.sent[-1][1]
    assert "of $" in status["spend"]


def test_the_pet_knows_when_ari_is_out_of_credits(settings, session_factory, ledger_dir) -> None:
    import json

    import anthropic
    import httpx

    def broke(**kwargs):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx.Response(400, request=request)
        raise anthropic.BadRequestError("Your credit balance is too low", response=response, body=None)

    path = ledger_dir / "pet-status.json"
    gateway = make_gateway(settings, session_factory, brain=broke, pet_status_path=path)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "hello"))

    gateway.poll_once()

    assert json.loads(path.read_text())["outOfCredits"] is True


class FakeGetDone:
    """GET DONE as the EventKit helper reports it."""

    def __init__(self, *titles: str) -> None:
        self.items = [{"id": f"r{n}", "title": title, "completed": False} for n, title in enumerate(titles)]

    def add(self, title: str) -> None:
        self.items.append({"id": f"r{len(self.items)}", "title": title, "completed": False})

    def __call__(self, command: str, payload: dict) -> dict:
        if command == "reminders":
            return {"reminders": list(self.items)}
        if command == "add-reminder":
            self.add(payload["title"])
            return {"reminder": self.items[-1]}
        raise AssertionError(command)


def test_ari_asks_about_what_alec_added_to_get_done_once(settings, session_factory, ledger_dir) -> None:
    from ari_core.apple import AppleDesk

    get_done = FakeGetDone("Buy milk")
    apple = AppleDesk(run=get_done, own_log=ledger_dir / "own.json")
    clock = {"now": datetime(2026, 10, 28, 15, 0, tzinfo=UTC)}
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: clock["now"], apple=apple)
    seed(gateway, settings)

    gateway.poll_once()  # first look only remembers the list
    assert messages.sent == []

    get_done.add("Email the landlord")  # added on his phone, offline
    apple.add_reminder("Call Sam")  # ARI's own item is never asked about
    clock["now"] += timedelta(minutes=2)
    assert gateway.poll_once().get_done_noticed == 1
    assert len(messages.sent) == 1
    assert "Email the landlord" in messages.sent[0][1] and "Call Sam" not in messages.sent[0][1]

    clock["now"] += timedelta(minutes=2)
    assert gateway.poll_once().get_done_noticed == 0


def test_get_done_question_waits_for_quiet_hours_to_end(settings, session_factory, ledger_dir) -> None:
    from ari_core.apple import AppleDesk

    get_done = FakeGetDone()
    apple = AppleDesk(run=get_done)
    local = datetime(2026, 10, 28, 23, 0).astimezone()
    clock = {"now": local}
    quiet = replace(settings, quiet_hours=(22, 7))
    messages = FakeMessages()
    gateway = make_gateway(quiet, session_factory, messages=messages, now=lambda: clock["now"], apple=apple)
    seed(gateway, quiet)
    clock["now"] = local.replace(hour=21)
    gateway.poll_once()  # remembers the empty list

    clock["now"] = local
    get_done.add("Renew passport")
    assert gateway.poll_once().get_done_noticed == 0
    clock["now"] = local + timedelta(hours=9)  # 8 AM
    assert gateway.poll_once().get_done_noticed == 1


def test_a_review_that_comes_back_empty_is_reported_not_swallowed(settings, session_factory) -> None:
    local = datetime(2026, 10, 28, 8, 30).astimezone()
    messages = FakeMessages()
    gateway = make_gateway(
        settings, session_factory, messages=messages, now=lambda: local,
        review_writer=lambda kind, facts: ({"message": "", "build": None}, None),
    )
    seed(gateway, settings)
    report = gateway.poll_once()
    assert report.reviews_sent == 0 and "morning review didn't get written" in report.detail


def test_a_stale_dump_after_sleep_is_refreshed_instead_of_skipping_the_poll(settings, session_factory) -> None:
    import os
    import time

    brain = FakeBrain()
    refreshed: list[bool] = []

    def refresh() -> None:  # launchd running the dump job: a fresh snapshot appears
        refreshed.append(True)
        write_dump(settings, (1, "old message"), (2, "are you there?"))

    gateway = make_gateway(settings, session_factory, brain=brain, refresh_dump=refresh)
    seed(gateway, settings)
    old = time.time() - 600  # the Mac slept; the snapshot is ten minutes old
    os.utime(settings.dump_path, (old, old))

    report = gateway.poll_once()
    assert refreshed and report.status == "ok" and report.handled == 1


def test_the_jobs_wake_on_new_messages_not_only_on_a_timer(settings) -> None:
    import plistlib

    from ari_imessage_gateway.launchd import render_plists

    plists = render_plists(settings, label_prefix="com.test.ari", source_root=Path("/tmp/ari"))
    dump = plistlib.loads(plists["com.test.ari.imessage-dump.plist"])
    poll = plistlib.loads(plists["com.test.ari.imessage-poll.plist"])
    assert dump["ProgramArguments"][0] == "/usr/bin/sqlite3"  # still launchd's direct child
    assert any(path.endswith("chat.db-wal") for path in dump["WatchPaths"])
    assert poll["WatchPaths"] == [str(settings.dump_path)]
    assert dump["ThrottleInterval"] == poll["ThrottleInterval"] == 1


def test_the_build_story_goes_out_once_at_night_on_a_day_with_work(settings, session_factory, monkeypatch, tmp_path) -> None:
    from ari_core import build_story
    from ari_core.build_story import Story

    calls: list[object] = []
    today = datetime(2026, 10, 29, 20, 0).astimezone()

    def fake_run_story(session, *, repo, day, now, write):
        calls.append(day)
        return Story(title="Build story, Day 24 (Oct 29)", lessons=["x"], story="ARI learned to run the Mac.", scripts=[])

    monkeypatch.setattr("ari_imessage_gateway.gateway.story_repo", lambda: tmp_path)
    monkeypatch.setattr("ari_imessage_gateway.gateway.building_days", lambda repo: [today.date()])
    monkeypatch.setattr("ari_imessage_gateway.gateway.run_story", fake_run_story)
    clock = {"now": today}
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: clock["now"],
                           story_writer=build_story.write_with_model)
    seed(gateway, settings)
    gateway.poll_once()
    assert calls == []  # before 9:30 PM
    clock["now"] = today.replace(hour=21, minute=45)
    assert gateway.poll_once().stories_sent == 1
    assert calls == [today.date()] and "ARI learned to run the Mac." in messages.sent[-1][1]
    clock["now"] = today.replace(hour=22, minute=30)
    assert gateway.poll_once().stories_sent == 0


def test_a_review_stopped_by_empty_credits_tells_alec_once_a_day(settings, session_factory) -> None:
    import anthropic

    def broke(kind, facts):
        request = __import__("httpx").Request("POST", "https://api.anthropic.com/v1/messages")
        response = __import__("httpx").Response(400, request=request)
        raise anthropic.BadRequestError("Your credit balance is too low to access the Anthropic API.", response=response, body=None)

    local = datetime(2026, 11, 10, 8, 30).astimezone()
    clock = {"now": local}
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: clock["now"], review_writer=broke)
    seed(gateway, settings)
    gateway.poll_once()
    notices = [body for _, body in messages.sent if "can't use its Anthropic API" in body]
    assert len(notices) == 1
    clock["now"] = local.replace(hour=21, minute=5)  # the night review fails too, the same day
    gateway.poll_once()
    assert len([body for _, body in messages.sent if "can't use its Anthropic API" in body]) == 1


def test_a_reached_spend_limit_also_tells_alec(settings, session_factory) -> None:
    import anthropic
    import httpx

    def limited(kind, facts):
        response = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
        raise anthropic.BadRequestError("You have reached your specified API usage limits.", response=response, body=None)

    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages,
                           now=lambda: datetime(2026, 11, 10, 8, 30).astimezone(), review_writer=limited)
    seed(gateway, settings)
    gateway.poll_once()
    assert any("spend limit reached" in body for _, body in messages.sent)


def test_a_message_that_keeps_failing_reaches_alec_once_and_again_when_it_works(settings, session_factory) -> None:
    start = datetime(2026, 11, 10, 15, 0).astimezone()
    clock = {"now": start}
    broken = {"on": True}

    def brain(*, text, history, **_: Any) -> BrainResponse:
        if broken["on"]:
            raise RuntimeError("tool registry missing")
        return BrainResponse(reply="ok", messages=[*history, {"role": "user", "content": text}])

    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages, now=lambda: clock["now"])
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "what's next?"))
    assert gateway.poll_once().watchdog_sent == 0  # a blip, maybe
    clock["now"] = start + timedelta(minutes=11)
    report = gateway.poll_once()
    assert report.watchdog_sent == 1 and "keeps failing (RuntimeError: tool registry missing)" in messages.sent[-1][1]
    clock["now"] = start + timedelta(minutes=20)
    assert gateway.poll_once().watchdog_sent == 0  # told once
    broken["on"] = False
    clock["now"] = start + timedelta(minutes=21)
    gateway.poll_once()
    assert messages.sent[-2:] == [(SELF, "ok"), (SELF, "Answering your messages is working again.")]


def test_a_review_that_fails_for_another_reason_is_texted_not_only_logged(settings, session_factory) -> None:
    local = datetime(2026, 11, 10, 8, 30).astimezone()
    messages = FakeMessages()
    gateway = make_gateway(
        settings, session_factory, messages=messages, now=lambda: local,
        review_writer=lambda kind, facts: ({"message": "", "build": None}, None),
    )
    seed(gateway, settings)
    assert gateway.poll_once().watchdog_sent == 1
    assert "morning review didn't get written" in messages.sent[-1][1]
    assert gateway.poll_once().watchdog_sent == 0


def test_watchdog_texts_wait_for_quiet_hours_to_end(settings, session_factory) -> None:
    quiet = replace(settings, quiet_hours=(22, 7))
    night = datetime(2026, 11, 10, 23, 30).astimezone()
    clock = {"now": night}

    def brain(*, text, history, **_: Any) -> BrainResponse:
        raise RuntimeError("down")

    messages = FakeMessages()
    gateway = make_gateway(quiet, session_factory, brain=brain, messages=messages, now=lambda: clock["now"])
    seed(gateway, quiet)
    write_dump(quiet, (1, "old message"), (2, "late thought"))
    gateway.poll_once()
    clock["now"] = night + timedelta(hours=1)
    assert gateway.poll_once().watchdog_sent == 0  # past ten minutes, but it's the middle of the night
    clock["now"] = night + timedelta(hours=8)  # 7:30 AM
    assert gateway.poll_once().watchdog_sent == 1


def test_a_nightly_proposal_is_texted_once_in_the_morning(settings, session_factory) -> None:
    from ari_core.self_evaluation import propose

    quiet = replace(settings, quiet_hours=(22, 7))
    night = datetime(2026, 11, 12, 23, 10).astimezone()
    clock = {"now": night}
    messages = FakeMessages()
    gateway = make_gateway(quiet, session_factory, messages=messages, now=lambda: clock["now"])
    seed(gateway, quiet)
    with session_factory() as session:
        propose(session, title="Delete calendar events", why="You asked twice.", brief="Add a tool.", now=night)
    assert gateway.poll_once().builds_announced == 0  # the session runs at night; the text waits
    clock["now"] = night + timedelta(hours=8)
    assert gateway.poll_once().builds_announced == 1
    assert "“Delete calendar events”. You asked twice." in messages.sent[-1][1]
    assert gateway.poll_once().builds_announced == 0


def test_no_check_in_prompt_when_ari_already_knows_the_day(settings, session_factory) -> None:
    now = datetime(2026, 10, 28, 16, 0, tzinfo=UTC)
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: now, signal_engine=True)
    seed(gateway, settings)
    write_dump(settings, (1, "old message"), (2, "what's on today?"))  # Alec talked to ARI today

    gateway.poll_once()

    assert not any("haven't checked in" in body for _, body in messages.sent)


# ----- builds are answered from Alec's words, even when the API key is dead -------------


def _waiting_build(session_factory, title: str = "Retry the night review") -> Any:
    from ari_core.builds import propose_build

    with session_factory() as session:
        build, _ = propose_build(session, title=title, why="It failed twice.", brief="Retry once.",
                                 now=datetime.now(tz=UTC), source="ari.self-evaluation")
    return build


def _status(session_factory, build_id) -> str:
    from ari_memory.tables import BuildProposalRow

    with session_factory() as session:
        return session.get(BuildProposalRow, build_id).status


class DeadKeyBrain(FakeBrain):
    """The brain when Anthropic refuses ARI's key."""

    def __call__(self, *, text, **_: Any) -> BrainResponse:
        import anthropic
        import httpx

        self.texts.append(text)
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx.Response(401, request=request)
        raise anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)


def test_yes_approves_a_waiting_build_without_the_model(settings, session_factory) -> None:
    build = _waiting_build(session_factory)
    brain = DeadKeyBrain()
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "Yes"))

    gateway.poll_once()

    assert _status(session_factory, build.id) == "approved"
    assert messages.sent[-1][1].startswith("Approved: “Retry the night review”")
    assert brain.texts == []  # the dead key never mattered


def test_hold_and_no_decide_a_waiting_build(settings, session_factory) -> None:
    held, declined = _waiting_build(session_factory, "A"), _waiting_build(session_factory, "B")
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "hold"))
    gateway.poll_once()
    assert any("2 builds are waiting" in body for _, body in messages.sent)

    # Numbers stay put: A is still 1 after it is held, so B is 2.
    write_dump(settings, (1, "old"), (2, "hold"), (3, "hold 1"), (4, "no 2"))
    gateway.poll_once()
    assert _status(session_factory, held.id) == "held"
    assert _status(session_factory, declined.id) == "declined"


def test_yes_to_another_question_still_goes_to_the_brain(settings, session_factory) -> None:
    from ari_core.conversation import Conversation

    build = _waiting_build(session_factory)
    brain = FakeBrain()
    conversation = Conversation(channel="imessage", session_factory=session_factory, action_desk=None, respond=brain)
    history = [{"role": "assistant", "content": [{"type": "text", "text": "Want me to remind you at 5?"}]}]
    conversation.take("yes", history)
    assert brain.texts == ["yes"]
    assert _status(session_factory, build.id) == "proposed"


def test_a_rejected_key_is_one_plain_line_a_day(settings, session_factory) -> None:
    import anthropic
    import httpx

    def dead_key(kind, facts):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        raise anthropic.AuthenticationError(
            "Error code: 401 - invalid x-api-key", response=httpx.Response(401, request=request), body=None
        )

    local = datetime(2026, 12, 7, 8, 30).astimezone()
    clock = {"now": local}
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: clock["now"],
                           review_writer=dead_key)
    seed(gateway, settings)
    gateway.poll_once()
    clock["now"] = local.replace(hour=21, minute=5)
    gateway.poll_once()

    key_texts = [body for _, body in messages.sent if "rejecting ARI's API key" in body]
    assert len(key_texts) == 1
    assert not any("401" in body or "x-api-key" in body for _, body in messages.sent)


def _ari_said(text: str) -> list[dict[str, Any]]:
    return [{"role": "assistant", "content": [{"type": "text", "text": text}]}]


def test_a_bare_yes_after_an_unrelated_text_goes_to_the_brain(settings, session_factory) -> None:
    from ari_core.conversation import Conversation

    build = _waiting_build(session_factory)
    brain = FakeBrain()
    conversation = Conversation(channel="imessage", session_factory=session_factory, action_desk=None, respond=brain)
    for word in ("yes", "later", "no"):
        conversation.take(word, _ari_said("Reminder set for 5 PM."))
    assert brain.texts == ["yes", "later", "no"]
    assert _status(session_factory, build.id) == "proposed"


def test_a_bare_yes_after_ari_names_the_build_approves_it(settings, session_factory) -> None:
    from ari_core.conversation import Conversation
    from ari_core.self_evaluation import announcement
    from ari_memory.tables import BuildProposalRow

    build = _waiting_build(session_factory)
    with session_factory() as session:
        said = announcement(session.get(BuildProposalRow, build.id))
    brain = FakeBrain()
    conversation = Conversation(channel="imessage", session_factory=session_factory, action_desk=None, respond=brain)
    conversation.take("yes", _ari_said(said))
    assert brain.texts == []
    assert _status(session_factory, build.id) == "approved"


def test_a_numbered_word_or_a_key_notice_still_decides_a_build(settings, session_factory) -> None:
    from ari_core.conversation import KEY_REJECTED, Conversation

    held, approved = _waiting_build(session_factory, "A"), _waiting_build(session_factory, "B")
    brain = FakeBrain()
    conversation = Conversation(channel="imessage", session_factory=session_factory, action_desk=None, respond=brain)
    conversation.take("hold 1", _ari_said("Reminder set for 5 PM."))
    conversation.take("yes 2", _ari_said(KEY_REJECTED))
    assert brain.texts == []
    assert _status(session_factory, held.id) == "held"
    assert _status(session_factory, approved.id) == "approved"


# ----- Codex review of v1.0: held builds, explicit ship it, and stable numbers -----------


def _built(session_factory, title: str) -> Any:
    from ari_memory.tables import BuildProposalRow

    build = _waiting_build(session_factory, title)
    with session_factory() as session:
        row = session.get(BuildProposalRow, build.id)
        row.status, row.branch = "built", f"ari/build-{title.lower()}"
        session.commit()
    return build


def _talk(session_factory, brain=None):
    from ari_core.conversation import Conversation

    return Conversation(channel="imessage", session_factory=session_factory, action_desk=None,
                        respond=brain or FakeBrain())


def test_a_held_proposal_can_still_be_approved_or_declined_without_the_model(settings, session_factory) -> None:
    approved, declined = _waiting_build(session_factory, "A"), _waiting_build(session_factory, "B")
    brain = DeadKeyBrain()
    talk = _talk(session_factory, brain)
    talk.take("hold 1", _ari_said("Reminder set."))
    talk.take("hold 2", _ari_said("Reminder set."))
    talk.take("no 2", _ari_said("Reminder set."))
    talk.take("yes 1", _ari_said("Reminder set."))
    assert brain.texts == []
    assert _status(session_factory, approved.id) == "approved"
    assert _status(session_factory, declined.id) == "declined"


def test_holding_a_built_build_keeps_it_shippable(settings, session_factory, monkeypatch) -> None:
    import ari_core.builder as builder

    build = _built(session_factory, "B")
    spawned: list[list[str]] = []
    monkeypatch.setattr(builder, "_spawn_detached", spawned.append)
    monkeypatch.setenv("ARI_AUTOBUILD", "1")
    talk = _talk(session_factory)
    held = talk.take("hold", _ari_said("I built “B” on branch ari/build-b. Say “ship it” to put it live, or “hold”."))
    assert "stays built" in held.reply
    assert _status(session_factory, build.id) == "built"
    shipped = talk.take("ship it", _ari_said("Reminder set."))
    assert shipped.reply.startswith("Shipping “B”")
    assert _status(session_factory, build.id) == "shipping"
    assert len(spawned) == 1


def test_a_build_held_the_old_way_can_still_ship(settings, session_factory, monkeypatch) -> None:
    import ari_core.builder as builder
    from ari_memory.tables import BuildProposalRow

    build = _built(session_factory, "B")
    with session_factory() as session:
        session.get(BuildProposalRow, build.id).status = "held"  # before holding kept it built
        session.commit()
    monkeypatch.setattr(builder, "_spawn_detached", lambda command: None)
    monkeypatch.setenv("ARI_AUTOBUILD", "1")
    assert _talk(session_factory).take("ship it", []).reply.startswith("Shipping “B”")
    assert _status(session_factory, build.id) == "shipping"


def test_ship_it_is_not_blocked_by_an_unrelated_question(settings, session_factory, monkeypatch) -> None:
    import ari_core.builder as builder

    build = _built(session_factory, "B")
    monkeypatch.setattr(builder, "_spawn_detached", lambda command: None)
    monkeypatch.setenv("ARI_AUTOBUILD", "1")
    brain = FakeBrain()
    turn = _talk(session_factory, brain).take("ship it", _ari_said("New in GET DONE: call the bank. Want me to act on it now?"))
    assert brain.texts == []
    assert turn.reply.startswith("Shipping “B”")
    assert _status(session_factory, build.id) == "shipping"


def test_a_number_means_the_build_alec_was_shown(settings, session_factory, monkeypatch) -> None:
    # Codex's case: proposal A, then built B and C. "hold" lists 1) A 2) B 3) C, so
    # "ship it 2" must ship B, not C (the 2nd built one).
    import ari_core.builder as builder

    a = _waiting_build(session_factory, "A")
    b, c = _built(session_factory, "B"), _built(session_factory, "C")
    monkeypatch.setattr(builder, "_spawn_detached", lambda command: None)
    monkeypatch.setenv("ARI_AUTOBUILD", "1")
    talk = _talk(session_factory)
    listing = talk.take("hold", []).reply
    assert "1) A (proposed); 2) B (built); 3) C (built)" in listing
    assert talk.take("ship it 2", _ari_said(listing)).reply.startswith("Shipping “B”")
    assert _status(session_factory, b.id) == "shipping"
    assert _status(session_factory, c.id) == "built"
    assert _status(session_factory, a.id) == "proposed"


def test_a_number_that_doesnt_fit_the_word_is_refused_not_moved(settings, session_factory, monkeypatch) -> None:
    a = _waiting_build(session_factory, "A")
    c = _built(session_factory, "C")
    monkeypatch.setenv("ARI_AUTOBUILD", "1")
    talk = _talk(session_factory)
    reply = talk.take("ship it 1", []).reply
    assert "isn't built yet" in reply
    assert _status(session_factory, a.id) == "proposed"
    assert _status(session_factory, c.id) == "built"
    assert "already built" in talk.take("yes 2", []).reply


def test_a_number_from_a_list_that_has_since_changed_is_refused(settings, session_factory) -> None:
    from ari_core.builds import decide_build

    a, b = _waiting_build(session_factory, "A"), _waiting_build(session_factory, "B")
    talk = _talk(session_factory)
    listing = talk.take("no", []).reply
    assert "1) A (proposed); 2) B (proposed)" in listing
    with session_factory() as session:
        decide_build(session, a.id, "decline", now=datetime.now(tz=UTC))
    # The shown 2 was B; it still is, even though B is now 1st on the list.
    talk.take("hold 2", _ari_said(listing))
    assert _status(session_factory, b.id) == "held"
    # The shown 1 was A, which is gone: refused rather than moved to B.
    assert "no build 1" in talk.take("no 1", _ari_said(listing)).reply
    assert _status(session_factory, b.id) == "held"


@pytest.mark.parametrize("notice", ["CREDITS_NOTICE", "KEY_NOTICE"])
def test_a_bare_yes_after_the_gateways_daily_notice_decides_the_build(settings, session_factory, notice) -> None:
    import ari_imessage_gateway.gateway as gateway_module

    build = _waiting_build(session_factory)
    brain = DeadKeyBrain()
    _talk(session_factory, brain).take("yes", _ari_said(getattr(gateway_module, notice)))
    assert brain.texts == []
    assert _status(session_factory, build.id) == "approved"


def test_aris_own_record_is_kept_once_a_night_and_sends_nothing(settings, session_factory) -> None:
    kept: list[datetime] = []
    today = datetime(2026, 12, 10, 21, 0).astimezone()
    clock = {"now": today}
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, messages=messages, now=lambda: clock["now"])
    gateway.record_keeper = lambda session, now: kept.append(now)
    seed(gateway, settings)
    gateway.poll_once()
    assert kept == []  # before 10:30 PM
    clock["now"] = today.replace(hour=22, minute=40)
    sent_before = len(messages.sent)
    gateway.poll_once()
    gateway.poll_once()
    assert len(kept) == 1 and len(messages.sent) == sent_before


class _DemoResult:
    def __init__(self, demo_id: str, passed: bool) -> None:
        self.demo_id, self.version, self.passed = demo_id, 1, passed

    def failure_text(self) -> str:
        return f'The demo of "{self.demo_id}" failed.'


def test_demos_run_once_a_night_and_only_a_failure_is_reported(settings, session_factory) -> None:
    ran: list[datetime] = []
    today = datetime(2026, 12, 10, 21, 0).astimezone()
    clock = {"now": today}
    gateway = make_gateway(settings, session_factory, messages=FakeMessages(), now=lambda: clock["now"])

    def runner(now: datetime) -> list[_DemoResult]:
        ran.append(now)
        return [_DemoResult("held-up", True), _DemoResult("broke", False)]

    gateway.demo_runner = runner
    seed(gateway, settings)
    gateway.poll_once()
    assert ran == []  # before 10:30 PM
    clock["now"] = today.replace(hour=22, minute=40)
    first = gateway.poll_once()
    second = gateway.poll_once()
    assert len(ran) == 1
    keys = [problem.key for problem in first.problems]
    assert "demo-broke-1" in keys and "demo-held-up-1" not in keys
    assert not any(problem.key.startswith("demo") for problem in second.problems)


def test_a_demo_runner_that_breaks_is_reported_not_fatal(settings, session_factory) -> None:
    clock = {"now": datetime(2026, 12, 10, 22, 40).astimezone()}
    gateway = make_gateway(settings, session_factory, messages=FakeMessages(), now=lambda: clock["now"])

    def runner(now: datetime) -> list[_DemoResult]:
        raise RuntimeError("no demos folder")

    gateway.demo_runner = runner
    seed(gateway, settings)
    report = gateway.poll_once()
    assert any(problem.key.startswith("demos-") for problem in report.problems)


def test_an_exhausted_api_budget_doesnt_stop_the_plan(settings, session_factory, monkeypatch) -> None:
    monkeypatch.delenv("ARI_BRAIN_PROVIDER", raising=False)
    spend(session_factory, "claude-sonnet-5-5", 1_000_000)  # $10.00
    brain = FakeBrain(reply="Here you go.")
    messages = FakeMessages()
    gateway = make_gateway(settings, session_factory, brain=brain, messages=messages)
    seed(gateway, settings)
    write_dump(settings, (1, "old"), (2, "what's on today?"))
    gateway.poll_once()
    assert brain.texts == ["what's on today?"]
