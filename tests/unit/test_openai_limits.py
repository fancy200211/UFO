"""Tests for OpenAIService max_tokens forwarding and per-call wall-clock timeout."""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ufo.llm.openai import OpenAIService


def _make_config(**overrides):
    cfg = {
        "appagent": {
            "API_TYPE": "openai",
            "API_BASE": "https://example.invalid/v1",
            "API_KEY": "test-key",
            "API_MODEL": "mimo-v2.6-pro",
            "JSON_SCHEMA": False,
        },
        "MAX_RETRY": 1,
        "TIMEOUT": 60,
        "READ_TIMEOUT": 120,
        "TEMPERATURE": 0.0,
        "TOP_P": 0.7,
        "MAX_TOKENS": 4096,
    }
    cfg.update(overrides)
    return cfg


class _FakeStream:
    def __init__(self, chunks, delay_s=0.0):
        self._chunks = chunks
        self._delay_s = delay_s
        self.closed = False

    def __iter__(self):
        for chunk in self._chunks:
            if self._delay_s:
                time.sleep(self._delay_s)
            yield chunk

    def close(self):
        self.closed = True


def _chunk(text="", usage=None, finish_reason=None):
    delta = SimpleNamespace(content=text)
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


def test_chat_completion_passes_max_tokens_and_logs_usage(caplog):
    from ufo.llm.llm_call import pop_last_finish_reason

    mock_client = MagicMock()
    usage = SimpleNamespace(
        prompt_tokens=100,
        completion_tokens=450,
        completion_tokens_details=SimpleNamespace(reasoning_tokens=300),
    )
    stream = _FakeStream(
        [_chunk('{"ok":'), _chunk("true}", usage=usage, finish_reason="length")]
    )
    mock_client.chat.completions.create.return_value = stream

    with patch.object(OpenAIService, "get_openai_client", return_value=mock_client):
        service = OpenAIService(_make_config(MAX_TOKENS=4096, COMPLETION_TIMEOUT=120), "appagent")
        with caplog.at_level("WARNING"):
            content, _ = service.chat_completion(
                [{"role": "user", "content": "hi"}], n=1, stream=True
            )

    assert content == ['{"ok":true}']
    assert pop_last_finish_reason() == "length"
    assert stream.closed is True
    call_kwargs = mock_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["max_tokens"] == 4096
    assert any(
        "prompt_tokens=100 completion_tokens=450 reasoning_tokens=300" in rec.message
        for rec in caplog.records
    )


def test_streaming_completion_enforces_wall_clock_timeout():
    mock_client = MagicMock()
    stream = _FakeStream([_chunk("a"), _chunk("b"), _chunk("c")], delay_s=0.06)
    mock_client.chat.completions.create.return_value = stream

    with patch.object(OpenAIService, "get_openai_client", return_value=mock_client):
        service = OpenAIService(_make_config(COMPLETION_TIMEOUT=0.08), "appagent")
        with pytest.raises(TimeoutError, match="wall-clock timeout"):
            service.chat_completion(
                [{"role": "user", "content": "hi"}], n=1, stream=True
            )

    assert stream.closed is True
