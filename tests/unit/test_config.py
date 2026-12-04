"""Tests for api/core/config.py Settings.

Covers the @test comments on the Settings class:
- env vars of the same name override the members
- unset env vars fall back to declared defaults
- strings / numbers / empty strings / URLs all load as the defaults exemplify
"""

import pytest
from pydantic import ValidationError

from api.core.config import Settings


@pytest.mark.parametrize("value", [None, ""])
def test_tdei_api_backend_url_is_required(monkeypatch, value):
    # No default: a missing (or compose-blank) value must fail at startup
    # rather than send tokens to the wrong TDEI environment.
    if value is None:
        monkeypatch.delenv("TDEI_API_BACKEND_URL", raising=False)
    else:
        monkeypatch.setenv("TDEI_API_BACKEND_URL", value)

    with pytest.raises(ValidationError, match="TDEI_API_BACKEND_URL"):
        Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg


def test_defaults_loaded_when_env_unset():
    # _env_file=None ignores any local .env so we observe the declared defaults.
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg

    assert s.PROJECT_NAME == "Workspaces API"
    assert s.CORS_ORIGINS == ""
    assert s.DEBUG is False
    assert s.SENTRY_DSN == ""
    assert s.WS_OSM_HOST == "http://osm-web"
    assert s.TDEI_OIDC_REALM == "tdei"
    assert s.WS_USER_INFO_CACHE_TTL_SECONDS == 15
    assert s.WS_USER_INFO_SERVE_STALE_SECONDS == 300
    assert s.WS_HTTP_KEEPALIVE_SECONDS == 60
    assert s.TASK_DATABASE_URL.startswith("postgresql+asyncpg://")
    assert s.OSM_DATABASE_URL.startswith("postgresql+asyncpg://")


def test_env_vars_override_members(monkeypatch):
    monkeypatch.setenv("PROJECT_NAME", "Custom Name")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("WS_OSM_HOST", "http://osm.example")
    monkeypatch.setenv("SENTRY_DSN", "https://sentry.example/123")
    monkeypatch.setenv("WS_USER_INFO_CACHE_TTL_SECONDS", "30")
    monkeypatch.setenv("WS_USER_INFO_SERVE_STALE_SECONDS", "0")
    monkeypatch.setenv("WS_HTTP_KEEPALIVE_SECONDS", "20")

    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg

    assert s.PROJECT_NAME == "Custom Name"
    assert s.DEBUG is True
    assert s.WS_OSM_HOST == "http://osm.example"
    assert s.SENTRY_DSN == "https://sentry.example/123"
    assert s.WS_USER_INFO_CACHE_TTL_SECONDS == 30
    assert s.WS_USER_INFO_SERVE_STALE_SECONDS == 0
    assert s.WS_HTTP_KEEPALIVE_SECONDS == 20


def test_cors_origins_parsed_from_json_env(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example,https://b.example")

    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg

    assert s.CORS_ORIGINS == "https://a.example,https://b.example"


def test_cors_origins_list_comma_separated(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example, https://b.example")
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg
    assert s.cors_origins_list == ["https://a.example", "https://b.example"]


def test_cors_origins_list_json_array(monkeypatch):
    # The deployment stack supplies a JSON array; it must parse, not become one
    # malformed bracketed origin.
    monkeypatch.setenv("CORS_ORIGINS", '["https://a.example","https://b.example"]')
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg
    assert s.cors_origins_list == ["https://a.example", "https://b.example"]


def test_cors_origins_list_single_json_array(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", '["https://only.example"]')
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg
    assert s.cors_origins_list == ["https://only.example"]


def test_cors_origins_list_empty_and_wildcard(monkeypatch):
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg
    assert s.cors_origins_list == []

    monkeypatch.setenv("CORS_ORIGINS", "*")
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg
    assert s.cors_origins_list == ["*"]


def test_cors_origins_list_malformed_json_falls_back_to_comma(monkeypatch):
    # A value that starts with "[" but isn't valid JSON should not crash; fall
    # back to comma-splitting rather than raising.
    monkeypatch.setenv("CORS_ORIGINS", "[not json")
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg
    assert s.cors_origins_list == ["[not json"]


def test_value_types_and_formats():
    s = Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings init kwarg

    assert isinstance(s.PROJECT_NAME, str)
    assert isinstance(s.CORS_ORIGINS, str)
    assert isinstance(s.DEBUG, bool)
    # empty-string default is preserved (not coerced to None):
    assert s.SENTRY_DSN == ""
    # URL-shaped defaults load verbatim:
    assert s.TDEI_BACKEND_URL.startswith("https://")
    assert s.LONGFORM_SCHEMA_URL.startswith("https://")
    assert s.IMAGERY_SCHEMA_URL.startswith("https://")
