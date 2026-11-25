"""Tests for OpenAIService JSON_SCHEMA startup probe gating and fallback."""

from unittest.mock import MagicMock, patch

import pytest

from config.config_schemas import UFOConfig
from ufo.llm.openai import OpenAIService
from ufo.llm.response_schema import HostAgentResponse


def _make_config(**agent_overrides):
    agent = {
        "API_TYPE": "openai",
        "API_BASE": "https://example.invalid/v1",
        "API_KEY": "test-key",
        "API_MODEL": "mimo-v2.6-pro",
    }
    agent.update(agent_overrides)
    return {"appagent": agent, "MAX_RETRY": 1, "TIMEOUT": 10}


@pytest.mark.parametrize("overrides", [{}, {"JSON_SCHEMA": False}])
def test_startup_probe_skipped_when_json_schema_disabled(overrides):
    """When JSON_SCHEMA is omitted or False, init must skip the remote startup probe."""
    mock_client = MagicMock()

    with patch.object(OpenAIService, "get_openai_client", return_value=mock_client):
        service = OpenAIService(_make_config(**overrides), "appagent")

    assert service.json_schema_enabled is False
    mock_client.beta.chat.completions.parse.assert_not_called()


def test_startup_probe_runs_and_keeps_enabled_when_json_schema_true():
    """When JSON_SCHEMA is explicitly True and probe succeeds, json_schema_enabled stays True."""
    mock_client = MagicMock()

    with patch.object(OpenAIService, "get_openai_client", return_value=mock_client):
        service = OpenAIService(_make_config(JSON_SCHEMA=True), "appagent")

    assert service.json_schema_enabled is True
    mock_client.beta.chat.completions.parse.assert_called_once()


def test_startup_probe_validation_error_falls_back_without_crashing(caplog):
    """If JSON_SCHEMA is True and probe returns malformed JSON, init degrades cleanly."""
    mock_client = MagicMock()

    def raise_validation_error(*args, **kwargs):
        HostAgentResponse.model_validate_json('{ "Observation": "ok" }{ "extra": 1 }')

    mock_client.beta.chat.completions.parse.side_effect = raise_validation_error

    with patch.object(OpenAIService, "get_openai_client", return_value=mock_client):
        with caplog.at_level("WARNING"):
            service = OpenAIService(_make_config(JSON_SCHEMA=True), "appagent")

    assert service.json_schema_enabled is False
    assert service.config_llm["JSON_SCHEMA"] is False
    assert any(
        "Startup probe for model mimo-v2.6-pro failed with ValidationError" in rec.message
        for rec in caplog.records
    )


def test_sentry_settings_inherits_and_overrides_json_schema():
    """SENTRY_AGENT inherits JSON_SCHEMA from APP_AGENT unless explicitly overridden."""
    inherited = UFOConfig.sentry_settings({"APP_AGENT": {"JSON_SCHEMA": True}})
    assert inherited["JSON_SCHEMA"] is True

    overridden = UFOConfig.sentry_settings(
        {"APP_AGENT": {"JSON_SCHEMA": True}, "SENTRY_AGENT": {"JSON_SCHEMA": False}}
    )
    assert overridden["JSON_SCHEMA"] is False
