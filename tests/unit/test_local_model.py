from __future__ import annotations

from types import SimpleNamespace

import pytest
from ari_core import local_model
from ari_core.local_model import LocalModelUnavailable


def test_only_loopback_urls_are_used():
    assert local_model.is_loopback("http://127.0.0.1:8080/v1")
    assert local_model.is_loopback("http://localhost:8080/v1")
    assert not local_model.is_loopback("http://192.168.1.5:8080/v1")
    with pytest.raises(LocalModelUnavailable):
        local_model.make_client("http://0.0.0.0:8080/v1")


def _client(text: str):
    message = SimpleNamespace(content=text)
    completions = SimpleNamespace(create=lambda **kwargs: SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


def test_complete_strips_reasoning(monkeypatch):
    monkeypatch.delenv("ARI_LOCAL_MODEL", raising=False)
    assert local_model.complete("s", "p", client=_client("<think>hmm</think>\nAnswer.")) == "Answer."


def test_empty_or_failed_answers_are_unavailable(monkeypatch):
    monkeypatch.delenv("ARI_LOCAL_MODEL", raising=False)
    with pytest.raises(LocalModelUnavailable):
        local_model.complete("s", "p", client=_client("  "))

    def boom(**kwargs):
        raise ConnectionError("refused")

    broken = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=boom)))
    with pytest.raises(LocalModelUnavailable):
        local_model.complete("s", "p", client=broken)


def test_off_switch(monkeypatch):
    monkeypatch.setenv("ARI_LOCAL_MODEL", "off")
    with pytest.raises(LocalModelUnavailable):
        local_model.complete("s", "p", client=_client("x"))


def test_transcript_skips_tools_and_timestamps():
    history = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "text", "text": "(Sent Monday.)"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "name": "x"}, {"type": "text", "text": "Hello."}]},
        {"role": "user", "content": [{"type": "tool_result", "content": "secret"}]},
    ]
    assert local_model.render_transcript(history) == "Alec: hi\nARI: Hello."


def test_reasoning_without_an_answer_is_unavailable(monkeypatch):
    monkeypatch.delenv("ARI_LOCAL_MODEL", raising=False)
    for text in ("<think>reasoning only</think>", "<think>cut off mid thought"):
        with pytest.raises(LocalModelUnavailable):
            local_model.complete("s", "p", client=_client(text))
