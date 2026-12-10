"""ARI's local model: a small open-weight model on this Mac, for narrow jobs only.

It never runs the 43-tool brain. An 8 GB M1 holds a 2B to 4B model, and models that
small break multi-step tool calls. It does two things:

1. Answers simple texts when Claude on Alec's plan can't be reached, and says so.
2. Writes ARI's own record of what ARI did (`ari_core.self_record`), the raw material
   for the self-documentation machine.

It talks to an OpenAI-style server on this machine: Apple's mlx-lm serving the official
Qwen 3.5 4B (`Qwen/Qwen3.5-4B`), converted to 4-bit on the Mac. No abliterated or other
community-modified weights (docs/local-model.md). Only a loopback
address is accepted, so nothing ARI knows leaves the Mac through this path, and a
server exposed to the network is never used. Setup is in docs/local-model.md.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

DEFAULT_URL = "http://127.0.0.1:8080/v1"
# mlx_lm.server answers with whichever model it was started with.
DEFAULT_MODEL = "default_model"
TIMEOUT_SECONDS = 60.0
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

OFFLINE_SYSTEM = """You are ARI's offline backup, a small model on Alec's Mac. ARI's main \
brain (Claude on Alec's plan) didn't answer, so you are replying instead. You can't look \
anything up, read his records, or take any action. Answer only from the conversation \
shown. If the message needs a lookup, a change, or real judgment, say plainly that you'll \
pick it up when the main brain is back. Calm, direct, short. No emoji, no exclamation \
points, no filler."""

OFFLINE_NOTE = "(Answered offline by ARI's local model: Claude on your plan didn't respond.)"
HISTORY_TURNS = 6

Complete = Callable[[str, str], str]


class LocalModelUnavailable(RuntimeError):
    """The local model isn't configured, isn't running, or didn't answer."""


def configured_url() -> str:
    return os.environ.get("ARI_LOCAL_MODEL_URL", DEFAULT_URL)


def is_loopback(url: str) -> bool:
    return (urlparse(url).hostname or "") in LOOPBACK_HOSTS


def make_client(url: str | None = None) -> Any:
    from openai import OpenAI

    base_url = url or configured_url()
    if not is_loopback(base_url):
        raise LocalModelUnavailable(f"refusing a local model URL that isn't on this Mac: {base_url}")
    # The server needs no key; the SDK insists on one, so it gets a placeholder.
    return OpenAI(base_url=base_url, api_key="local", timeout=TIMEOUT_SECONDS, max_retries=0)


def complete(system: str, prompt: str, *, max_tokens: int = 600, client: Any | None = None) -> str:
    """One answer from the local model, or LocalModelUnavailable."""
    if os.environ.get("ARI_LOCAL_MODEL") == "off":
        raise LocalModelUnavailable("the local model is turned off (ARI_LOCAL_MODEL=off)")
    try:
        client = client or make_client()
        response = client.chat.completions.create(
            model=os.environ.get("ARI_LOCAL_MODEL") or DEFAULT_MODEL,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            max_tokens=max_tokens,
        )
    except LocalModelUnavailable:
        raise
    except Exception as error:  # connection refused, timeout, a bad answer: all mean "not now"
        raise LocalModelUnavailable(f"the local model didn't answer: {error}") from error
    raw = (response.choices[0].message.content or "") if response.choices else ""
    text = _without_reasoning(raw)
    if not text:
        raise LocalModelUnavailable("the local model gave no final answer")
    return text


def offline_reply(text: str, history: list[dict[str, Any]], *, complete: Complete | None = None) -> str:
    """A plain answer to a simple text while the main brain is down, labelled as such."""
    ask = complete or (lambda system, prompt: globals()["complete"](system, prompt))
    transcript = render_transcript(history[-HISTORY_TURNS * 2 :])
    prompt = f"{transcript}\n\nAlec: {text}" if transcript else f"Alec: {text}"
    return f"{ask(OFFLINE_SYSTEM, prompt)}\n\n{OFFLINE_NOTE}"


def render_transcript(messages: list[dict[str, Any]]) -> str:
    """The words of a stored conversation, without tool calls or thinking."""
    lines = []
    for message in messages:
        words = message_text(message)
        if words:
            lines.append(f"{'Alec' if message.get('role') == 'user' else 'ARI'}: {words}")
    return "\n".join(lines)


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and not block.get("text", "").startswith("(Sent ")
    ]
    return " ".join(part.strip() for part in parts if part.strip())


def _without_reasoning(text: str) -> str:
    """The final answer only. Qwen-style models put reasoning in <think> tags first;
    reasoning that never closed (cut off by the token limit) has no answer at all."""
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1].strip()
    if "<think>" in text:
        return ""
    return text.strip()
