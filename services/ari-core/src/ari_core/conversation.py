"""One turn of a conversation with ARI, the same on every surface.

Surfaces (iMessage, the hub) only carry text in and out. What a message means is
decided here, in order:

1. control commands ("ARI stop", "ARI resume") pause or resume ARI;
2. while paused, nothing else is acted on;
3. "ARI spend" and "ARI budget N" report or set the monthly model budget;
4. a "yes" or "no" with a proposal waiting approves or declines it. That is
   decided from Alec's own words, never by the model;
5. "yes", "hold", "no" or "ship it" with a build waiting on Alec decides it the same
   way, so a dead API key or an empty budget can't strand a build;
6. anything else goes to ARI's brain, unless this month's budget is used up or
   the request rate looks like a loop.

None of the first five calls a model.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import anthropic
from ari_state import SkillKind
from sqlalchemy.orm import Session, sessionmaker

from ari_core.action_desk import ActionDesk, PendingProposal, describe_result
from ari_core.apple import AppleDesk
from ari_core.brain import BrainResponse, make_tool_dispatcher, respond_to_message, roll_history
from ari_core.brain_usage import (
    ModelCall,
    brain_provider,
    month_spend,
    record_model_call,
    requests_since,
    set_monthly_budget_usd,
)
from ari_core.build_story import Write as StoryWriter
from ari_core.build_story import building_days, run_story, story_repo
from ari_core.builds import BUILT, HELD, PROPOSED, Build, decide_build, list_builds
from ari_core.core import paths as core_paths
from ari_core.core.pause import get_pause_state, pause, resume
from ari_core.email_reader import EmailDesk
from ari_core.local_intents import answer as answer_locally
from ari_core.mac import MacDesk
from ari_core.memory import get_conversation_state, save_conversation_state
from ari_core.pet_status import note_credits
from ari_core.self_review import Write as ReviewWriter
from ari_core.self_review import run_review
from ari_core.skills import build_mcp_request_args, record_skill_invocation

# Circuit breaker: a burst of model requests this large is a loop, not Alec typing.
# Each message takes one to four requests, so this allows a fast exchange.
LOOP_WINDOW = timedelta(minutes=10)
LOOP_MAX_REQUESTS = 30

STOP_RE = re.compile(r"^ari,?\s+(stop|pause)$")
RESUME_RE = re.compile(r"^ari,?\s+(resume|start|go)$")
APPROVE_RE = re.compile(r"^(yes|y|yep|yeah|approve|approved|do it|go ahead)(?:\s+(\d+))?$")
SPEND_RE = re.compile(r"^ari,?\s+(spend|spending|cost|costs|usage)\??$")
BUDGET_RE = re.compile(r"^ari,?\s+budget\s+\$?(\d+(?:\.\d+)?)$")
REVIEW_RE = re.compile(r"^ari,?\s+(review|morning review|night review)$")
STORY_RE = re.compile(r"^ari,?\s+(story|build story)$")
DECLINE_RE = re.compile(r"^(no|n|nope|cancel|decline|don't|dont)(?:\s+(\d+))?$")
HOLD_RE = re.compile(r"^(hold|later|not now|not yet)(?:\s+(\d+))?$")
SHIP_RE = re.compile(r"^(ship it|ship)(?:\s+(\d+))?$")

OUT_OF_CREDITS = (
    "I can't think right now: your Anthropic API credits have run out. Top up at "
    "console.anthropic.com, then text me again. Nothing you sent was lost."
)
KEY_REJECTED = (
    "I can't think right now: Anthropic rejected my API key. Replace ANTHROPIC_API_KEY in "
    "~/ARI/ari.env, then text me again. A plain “yes”, “hold”, “no” or “ship it” on a build still works."
)

Respond = Callable[..., BrainResponse]

# One turn at a time per process, so a channel's conversation is never written by
# two turns at once.
_TURN_LOCK = threading.Lock()


def _last_assistant_text(history: list[dict[str, Any]]) -> str:
    for message in reversed(history):
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        return " ".join(str(part.get("text") or "") for part in content or [] if isinstance(part, dict))
    return ""


# Everything waiting on Alec's word, in one list that every word numbers the same way.
WAITING_ON_ALEC = (PROPOSED, HELD, BUILT)


def _is_built(build: Build) -> bool:
    """Built and waiting to ship. A build held before holding kept it built has a branch."""
    return build.status == BUILT or (build.status == HELD and bool(build.branch))


def _word_fits(command: str, build: Build) -> bool:
    """Whether this word can apply to this build: ship a built one, approve an unbuilt one."""
    if SHIP_RE.match(command):
        return _is_built(build)
    if APPROVE_RE.match(command):
        return not _is_built(build)
    if HOLD_RE.match(command):
        return build.status != HELD
    return True  # no declines anything waiting


def _does_not_fit(command: str, build: Build, number: int) -> str:
    if SHIP_RE.match(command):
        return f"“{build.title}” isn't built yet, so there's nothing to ship. \"yes {number}\" has it built."
    if APPROVE_RE.match(command):
        return f"“{build.title}” is already built. \"ship it {number}\" puts it live."
    return f"“{build.title}” is already on hold."


def _listed(index: int, build: Build) -> str:
    state = "built" if _is_built(build) else "held" if build.status == HELD else "proposed"
    return f"{index}) {build.title} ({state})"


def _waiting_line(waiting: list[Build]) -> str:
    return f"{len(waiting)} waiting: " + "; ".join(_listed(i, b) for i, b in enumerate(waiting, start=1)) + "."


def _numbered(number: int, waiting: list[Build], last: str) -> Build | None:
    """The build Alec means by a number: from the list ARI last showed him, else the current list.

    When ARI's last text was a numbered list, the number is read against it by title, so
    a list that changed since (a build declined or finished) can't shift what N means.
    """
    if re.search(r"(^|\s)1\) ", last):
        shown = [build for build in waiting
                 if re.search(rf"(^|[\s:;]){number}\) {re.escape(build.title)} \(", last)]
        return shown[0] if len(shown) == 1 else None
    return waiting[number - 1] if 1 <= number <= len(waiting) else None


# ARI's own texts after which a bare yes, hold or no can only mean a waiting build: the
# notices that the model can't answer (dead key, no credits, budget used up), after which
# a plain word on a build is the only thing that still works. The gateway's daily
# notices (CREDITS_NOTICE, KEY_NOTICE there) start with the last two.
BUILD_WORD_NOTICES = (
    "I can't think right now",
    "I've used this month's",
    "Heads up: Anthropic is rejecting",
    "Heads up: ARI can't use its Anthropic API",
)


def _about_a_build(match: re.Match[str], waiting: list[Any], history: list[dict[str, Any]]) -> bool:
    """Whether Alec's yes, hold, no or ship it is an answer about a waiting build.

    "Ship it" and a numbered word ("hold 2") only make sense for builds. A bare word does
    only when ARI's last text was about one: it names a waiting build, or it is a notice
    that a plain word on a build still works, or ARI hasn't said anything yet. Otherwise a
    "yes" meant for a reminder or a question would approve a build by accident.
    """
    if SHIP_RE.match(match.group(0)) or match.group(2) is not None:
        return True
    last = _last_assistant_text(history).strip()
    if not last:
        return True
    if any(build.title in last for build in waiting):
        return True
    return last.startswith(BUILD_WORD_NOTICES)


def save_link_for_later(link: str, note: str | None) -> None:
    """Keep a link Alec wants to watch or read later, in ARI's state."""
    saved = core_paths.ARI_ROOT / "state" / "watch-later.md"
    saved.parent.mkdir(parents=True, exist_ok=True)
    suffix = f" - {note}" if note else ""
    with saved.open("a", encoding="utf-8") as handle:
        handle.write(f"- [{datetime.now(tz=UTC).isoformat()}] {link}{suffix}\n")


@dataclass(frozen=True, slots=True)
class Turn:
    reply: str | None  # None when ARI has nothing to say (paused, or the brain chose not to)
    messages: list[dict[str, Any]]  # the conversation to keep, append-only


class Conversation:
    """A channel's conversation with ARI's one brain."""

    def __init__(
        self,
        *,
        channel: str,
        session_factory: sessionmaker[Session],
        action_desk: ActionDesk | None,
        save_for_later: Callable[[str, str | None], None] = save_link_for_later,
        respond: Respond = respond_to_message,
        now: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
        dry_run: bool = False,
        apple: AppleDesk | None = None,
        review_writer: ReviewWriter | None = None,
        mac: MacDesk | None = None,
        mail: EmailDesk | None = None,
        story_writer: StoryWriter | None = None,
    ) -> None:
        self.channel = channel
        self.apple = apple
        self.mac = mac
        self.mail = mail
        # The weekly build story calls a model; without a writer it is off.
        self.story_writer = story_writer
        self.review_writer = review_writer
        self.session_factory = session_factory
        self.action_desk = action_desk
        self.save_for_later = save_for_later
        self.respond = respond
        self.now = now
        self.dry_run = dry_run

    def say(self, text: str) -> Turn:
        """Take a turn in this channel's stored conversation, and keep the result.

        For surfaces without their own cursor, such as the hub. iMessage keeps its
        cursor alongside the conversation and calls take() itself.
        """
        with _TURN_LOCK:
            with self.session_factory() as session:
                state = get_conversation_state(session, channel=self.channel)
            history = [] if state is None else list(state.messages)
            turn = self.take(text, history)
            if not self.dry_run:
                with self.session_factory() as session:
                    cursor = 0 if state is None else state.cursor
                    save_conversation_state(
                        session, channel=self.channel, cursor=cursor, messages=roll_history(turn.messages)
                    )
            return turn

    def take(self, text: str, history: list[dict[str, Any]]) -> Turn:
        command = " ".join(text.lower().split()).rstrip(".!")

        if STOP_RE.match(command):
            if not self.dry_run:
                pause(f"Alec said stop ({self.channel}).")
            return self._said(history, text, "Paused. Nothing runs until you say \"ARI resume\".")
        if RESUME_RE.match(command):
            if not self.dry_run:
                resume()
            return self._said(history, text, "Resumed. I didn't act on anything you sent while I was paused.")
        if SPEND_RE.match(command):
            with self.session_factory() as session:
                return self._said(history, text, month_spend(session).describe())
        budget = BUDGET_RE.match(command)
        if budget:
            if not self.dry_run:
                set_monthly_budget_usd(float(budget.group(1)))
            return self._said(history, text, f"Monthly budget set to ${float(budget.group(1)):.2f}.")
        if get_pause_state()["paused"]:
            return Turn(reply=None, messages=history)
        review = REVIEW_RE.match(command)
        if review:
            return self._said(history, text, self._review(review.group(1)))

        if STORY_RE.match(command):
            return self._said(history, text, self._story())

        approval = APPROVE_RE.match(command) or DECLINE_RE.match(command)
        pending = self.action_desk.pending() if self.action_desk else []
        if approval and pending:
            return self._said(history, text, self._decide(approval, pending))

        build_word = approval or HOLD_RE.match(command) or SHIP_RE.match(command)
        if build_word:
            decided = self._decide_build(build_word, history)
            if decided is not None:
                return self._said(history, text, decided)

        # Plain everyday requests ARI answers itself, so they never cost a model call.
        local = answer_locally(text, apple=self.apple, mac=self.mac, now=self.now(), dry_run=self.dry_run)
        if local is not None:
            self._log_invocation(
                SkillKind.CUSTOM_TOOL, "ari.local", local.intent, f"answered without a model: {local.intent}",
                {"message": text[:200]}, False,
            )
            return self._said(history, text, local.reply)

        with self.session_factory() as session:
            spend = month_spend(session)
            recent_requests = requests_since(session, self.now() - LOOP_WINDOW)
        if recent_requests >= LOOP_MAX_REQUESTS:
            # Whatever the cause, a runaway exchange stops here instead of burning tokens.
            if not self.dry_run:
                pause(f"ARI paused itself: {recent_requests} model requests in 10 minutes looks like a loop.")
            return self._said(
                history,
                text,
                f"I paused myself: {recent_requests} model requests in the last 10 minutes looks like a loop. "
                "Say \"ARI resume\" when you want me back.",
            )
        if spend.exhausted and brain_provider() == "api":  # the plan bills no API money
            return self._said(
                history,
                text,
                f"I've used this month's ${spend.budget_usd:.2f} budget, so I'm not calling a model. "
                "Say \"ARI budget\" with a new amount to raise it.",
            )

        dispatch = make_tool_dispatcher(
            self.session_factory,
            save_for_later=self.save_for_later,
            propose_action=self._propose if self.action_desk else None,
            dry_run=self.dry_run,
            apple=self.apple,
            mac=self.mac,
            mail=self.mail,
        )
        try:
            response = self.respond(
                text=text,
                history=history,
                dispatch_tool=dispatch,
                get_mcp_request_args=self._mcp_request_args,
                log_invocation=self._log_invocation,
                record_call=self._record_call,
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
            return self._said(history, text, KEY_REJECTED)
        except anthropic.BadRequestError as error:
            if "credit balance" not in str(error).lower():
                raise
            if not self.dry_run:
                note_credits(out=True)
            # Retrying can't help until Alec tops up, so say so instead of going silent.
            return self._said(history, text, OUT_OF_CREDITS)
        if not self.dry_run:
            note_credits(out=False)
        return Turn(reply=response.reply, messages=response.messages)

    def _review(self, asked: str) -> str:
        if self.review_writer is None or self.dry_run:
            return "Reviews aren't set up on this surface."
        kind = "night" if asked == "night review" or (asked == "review" and self.now().astimezone().hour >= 15) else "morning"
        with self.session_factory() as session:
            review = run_review(session, kind=kind, now=self.now(), apple=self.apple, write=self.review_writer)
        return review.message if review else "I couldn't write a review right now: the budget is used up or the model didn't answer."

    def _story(self) -> str:
        repo = story_repo()
        if self.story_writer is None or self.dry_run or repo is None:
            return "Build stories aren't set up on this surface."
        days = building_days(repo)
        if not days:
            return "There's no building day to tell yet."
        with self.session_factory() as session:
            story = run_story(session, repo=repo, day=days[-1], now=self.now(), write=self.story_writer)
        return story.message() if story else "I couldn't write the story right now: the budget is used up or the model didn't answer."

    def _said(self, history: list[dict[str, Any]], text: str, reply: str) -> Turn:
        # Appended, never edited, so the brain's earlier thinking stays valid.
        return Turn(
            reply=reply,
            messages=[
                *history,
                {"role": "user", "content": text},
                {"role": "assistant", "content": [{"type": "text", "text": reply}]},
            ],
        )

    def _decide_build(self, match: re.Match[str], history: list[dict[str, Any]]) -> str | None:
        """Alec's yes, hold, no or ship it on a build waiting on him. None when no build waits.

        Decided from his words alone, like the action desk: before this, only the model read
        these replies, so when Anthropic refused the key his "yes" was lost and the proposal
        sat unanswered, which also stopped the nightly evaluation from proposing anything new.

        Every word numbers the same list (everything waiting on Alec, oldest first), and a
        number is read against the list ARI last showed him when there is one, so "ship it 2"
        always means the 2 he saw. A number that points at a build the word can't apply to
        is refused, never moved to another build.
        """
        command = match.group(0)
        word = match.group(1)
        number = match.group(2)
        with self.session_factory() as session:
            waiting = list_builds(session, statuses=WAITING_ON_ALEC)
            fits = [build for build in waiting if _word_fits(command, build)]
            if not fits:
                return None
            if not _about_a_build(match, waiting, history):
                return None  # ARI's last text was about something else; this word answers that
            if number is None:
                if len(fits) > 1:
                    listing = "; ".join(_listed(index, build) for index, build in enumerate(waiting, start=1))
                    return f"{len(waiting)} builds are waiting: {listing}. Reply \"{word} 1\" or similar."
                build = fits[0]
            else:
                found = _numbered(int(number), waiting, _last_assistant_text(history))
                if found is None:
                    return f"There's no build {number} on the list. {_waiting_line(waiting)}"
                build = found
                if not _word_fits(command, build):
                    return _does_not_fit(command, build, int(number))
            if self.dry_run:
                return f"(dry run) Would record \"{word}\" for “{build.title}”."
            if SHIP_RE.match(command):
                if os.environ.get("ARI_AUTOBUILD") != "1":
                    return "ARI's builder isn't turned on, so I can't ship it. `ari-live connect-builds` turns it on."
                if build.status == HELD:
                    # Held before holding kept a build built; its branch is still there.
                    from ari_memory.tables import BuildProposalRow

                    row = session.get(BuildProposalRow, build.id)
                    if row is not None:
                        row.status = BUILT
                        session.commit()
                # Imported here so `python -m ari_core.builder` doesn't load itself twice.
                from ari_core.builder import start_ship

                started = start_ship(session, build.id)
                if "error" in started:
                    return str(started["error"])
                return f"Shipping “{build.title}”: testing it again, then putting it live. I'll text you when it's done."
            if APPROVE_RE.match(command):
                decide_build(session, build.id, "approve", now=self.now())
                return f"Approved: “{build.title}”. The next build session builds it."
            if HOLD_RE.match(command):
                decide_build(session, build.id, "hold", now=self.now())
                if _is_built(build):
                    return f"Holding “{build.title}”: it stays built. Say “ship it” when you want it live."
                return f"Holding “{build.title}”. It stays on the list."
            decide_build(session, build.id, "decline", now=self.now())
            return f"Declined: “{build.title}”."

    def _decide(self, match: re.Match[str], pending: list[PendingProposal]) -> str:
        assert self.action_desk is not None
        approving = APPROVE_RE.match(match.group(0)) is not None
        number = match.group(2)
        if number is None and len(pending) > 1:
            listing = "; ".join(f"{index}) {item.summary}" for index, item in enumerate(pending, start=1))
            verb = "yes" if approving else "no"
            return f"{len(pending)} things are waiting: {listing}. Reply \"{verb} 1\" or similar."
        index = int(number) - 1 if number else 0
        if not 0 <= index < len(pending):
            return f"There's no item {number}. {len(pending)} waiting."
        proposal = pending[index]
        if self.dry_run:
            return f"(dry run) Would {'approve' if approving else 'decline'}: {proposal.summary}"
        if not approving:
            self.action_desk.decline(proposal.task_id, reason=f"Alec declined ({self.channel}).")
            return f"Cancelled: {proposal.summary}"
        step = self.action_desk.approve(proposal.task_id, approved_by="alec", reason=f"Approved by Alec ({self.channel}).")
        return describe_result(step)

    def _propose(self, tool_input: dict[str, Any]) -> dict[str, Any]:
        assert self.action_desk is not None
        return self.action_desk.propose(tool_input, surface=self.channel)

    def _record_call(self, call: ModelCall, deep: bool) -> None:
        # Recorded even in a dry run: the model was really called and really billed.
        with self.session_factory() as session:
            record_model_call(session, call, channel=self.channel, escalated=deep)

    def _mcp_request_args(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self.session_factory() as session:
            return build_mcp_request_args(session)

    def _log_invocation(self, skill_kind, skill_name, tool_name, summary, payload, is_error) -> None:  # type: ignore[no-untyped-def]
        if self.dry_run:
            return
        with self.session_factory() as session:
            record_skill_invocation(
                session,
                channel=self.channel,
                skill_kind=skill_kind,
                skill_name=skill_name,
                tool_name=tool_name,
                summary=summary,
                payload=payload,
                is_error=is_error,
            )
