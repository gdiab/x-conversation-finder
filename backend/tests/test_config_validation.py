"""Tests for config validation."""

import pytest
from pydantic import ValidationError
from backend.config import Settings


def test_poll_interval_fake_adapter_allows_zero():
    """Fake adapter can use 0-hour poll interval for tests."""
    settings = Settings(
        x_client_adapter='fake',
        watch_poll_interval_hours=0
    )
    assert settings.watch_poll_interval_hours == 0


def test_poll_interval_real_adapter_rejects_zero():
    """Real adapter must use at least 1-hour poll interval."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            x_client_adapter='real',
            watch_poll_interval_hours=0
        )
    assert "must be at least 1" in str(exc_info.value)


def test_poll_interval_real_adapter_accepts_one():
    """Real adapter accepts 1+ hour poll interval."""
    settings = Settings(
        x_client_adapter='real',
        watch_poll_interval_hours=1
    )
    assert settings.watch_poll_interval_hours == 1


def test_poll_interval_no_adapter_specified_uses_default_fake():
    """When adapter not specified, it defaults to 'fake' and allows 0 hours."""
    settings = Settings(
        watch_poll_interval_hours=0
    )
    # Default adapter is 'fake' per settings definition
    assert settings.x_client_adapter == 'fake'
    assert settings.watch_poll_interval_hours == 0


def test_api_security_and_rate_limit_defaults(monkeypatch):
    """API defaults bind to loopback, disable reload, and cap suggestion rate."""
    for var in ("API_HOST", "API_RELOAD", "API_AUTH_TOKEN", "SUGGEST_RATE_LIMIT_PER_MIN"):
        monkeypatch.delenv(var, raising=False)
    settings = Settings(_env_file=None)
    assert settings.api_host == "127.0.0.1"
    assert settings.api_reload is False
    assert settings.api_auth_token == ""
    assert settings.suggest_rate_limit_per_min == 10


def test_suggest_rate_limit_zero_disables_and_negative_is_rejected():
    assert Settings(_env_file=None, suggest_rate_limit_per_min=0).suggest_rate_limit_per_min == 0
    with pytest.raises(ValidationError):
        Settings(_env_file=None, suggest_rate_limit_per_min=-1)


def test_settings_env_override_case_insensitive(monkeypatch):
    monkeypatch.setenv("api_host", "localhost")
    monkeypatch.setenv("API_RELOAD", "true")
    monkeypatch.setenv("API_AUTH_TOKEN", "secret-token")
    monkeypatch.setenv("SUGGEST_RATE_LIMIT_PER_MIN", "25")
    settings = Settings(_env_file=None)
    assert settings.api_host == "localhost"
    assert settings.api_reload is True
    assert settings.api_auth_token == "secret-token"
    assert settings.suggest_rate_limit_per_min == 25
