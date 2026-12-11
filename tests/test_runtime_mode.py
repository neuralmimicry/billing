"""G9: development behaviour can never run in production (estate MCP plan M0).

``BILLING_AUTH_OPEN`` trusts ``X-Debug-*`` headers for identity and service
access. These tests pin the start-up guard and the request-level guard.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import billing_service.config as config_module
from billing_service.app import create_app
from billing_service.config import DEBUG_HEADERS, UnsafeConfigurationError

ROOT = Path(__file__).resolve().parents[1]
# Captured at import, before the autouse fixture points the module elsewhere.
IMAGE_PROFILE_FILE = config_module.BUILD_PROFILE_FILE


def _base_env(monkeypatch):
    monkeypatch.setenv("BILLING_APP_TOKENS", "refiner=test-refiner-token")
    monkeypatch.setenv("BILLING_REQUIRE_CUSTOMERS", "0")
    monkeypatch.delenv("BILLING_CHAIN_API_BASE", raising=False)


def _write_profile(monkeypatch, tmp_path, value):
    path = tmp_path / "billing-build-profile"
    path.write_text(f"{value}\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "BUILD_PROFILE_FILE", path)


def test_auth_open_without_the_dev_flag_refuses_to_start(monkeypatch):
    _base_env(monkeypatch)
    monkeypatch.setenv("BILLING_AUTH_OPEN", "1")
    with pytest.raises(UnsafeConfigurationError, match="BILLING_DEV_MODE"):
        create_app()


@pytest.mark.parametrize(
    ("name", "value"),
    [("BILLING_ENVIRONMENT", "production"), ("NM_ENVIRONMENT", "prod"), ("BILLING_ENVIRONMENT", "Production")],
)
def test_dev_mode_refuses_a_production_environment_marker(monkeypatch, name, value):
    _base_env(monkeypatch)
    monkeypatch.setenv("BILLING_AUTH_OPEN", "1")
    monkeypatch.setenv("BILLING_DEV_MODE", "1")
    monkeypatch.setenv(name, value)
    with pytest.raises(UnsafeConfigurationError, match="production"):
        create_app()


def test_dev_mode_alone_refuses_a_production_marker(monkeypatch):
    _base_env(monkeypatch)
    monkeypatch.setenv("BILLING_DEV_MODE", "1")
    monkeypatch.setenv("BILLING_ENVIRONMENT", "production")
    with pytest.raises(UnsafeConfigurationError):
        create_app()


def test_production_image_refuses_open_auth_even_with_the_dev_flag(monkeypatch, tmp_path):
    _base_env(monkeypatch)
    _write_profile(monkeypatch, tmp_path, "production")
    monkeypatch.setenv("BILLING_AUTH_OPEN", "1")
    monkeypatch.setenv("BILLING_DEV_MODE", "1")
    with pytest.raises(UnsafeConfigurationError, match="build profile"):
        create_app()


def test_unreadable_build_profile_counts_as_production(monkeypatch, tmp_path):
    _base_env(monkeypatch)
    directory = tmp_path / "profile-is-a-directory"
    directory.mkdir()
    monkeypatch.setattr(config_module, "BUILD_PROFILE_FILE", directory)
    monkeypatch.setenv("BILLING_AUTH_OPEN", "1")
    monkeypatch.setenv("BILLING_DEV_MODE", "1")
    with pytest.raises(UnsafeConfigurationError):
        create_app()


def test_development_image_allows_explicit_dev_mode(monkeypatch, tmp_path):
    _base_env(monkeypatch)
    _write_profile(monkeypatch, tmp_path, "development")
    monkeypatch.setenv("BILLING_AUTH_OPEN", "1")
    monkeypatch.setenv("BILLING_DEV_MODE", "1")
    app = create_app()
    health = app.test_client().get("/api/health").get_json()
    assert health["auth_open"] is True
    assert health["dev_mode"] is True


def test_production_defaults_start_normally(monkeypatch, tmp_path):
    _base_env(monkeypatch)
    _write_profile(monkeypatch, tmp_path, "production")
    monkeypatch.setenv("BILLING_ENVIRONMENT", "production")
    monkeypatch.setenv("BILLING_AUTH_OPEN", "false")
    app = create_app()
    health = app.test_client().get("/api/health").get_json()
    assert health["auth_open"] is False
    assert health["dev_mode"] is False


@pytest.mark.parametrize("header", DEBUG_HEADERS)
def test_debug_headers_are_rejected_outside_development(monkeypatch, header):
    _base_env(monkeypatch)
    app = create_app()
    client = app.test_client()
    response = client.get("/api/tokens", headers={header: "admin"})
    assert response.status_code == 403
    assert response.get_json() == {"error": "debug_headers_rejected"}
    # Lower-case header names are the same header.
    response = client.get("/api/health", headers={header.lower(): "billing=control"})
    assert response.status_code == 403


def test_debug_identity_needs_both_flags_even_if_settings_are_changed(monkeypatch, tmp_path):
    """Belt and braces: a Settings object with auth_open but no dev_mode trusts nothing."""
    _base_env(monkeypatch)
    monkeypatch.setenv("BILLING_AUTH_OPEN", "1")
    monkeypatch.setenv("BILLING_DEV_MODE", "1")
    app = create_app()
    client = app.test_client()
    trusted = client.get("/api/tokens", headers={"X-Debug-User": "alice", "X-Debug-Role": "user"})
    assert trusted.status_code != 401

    app.extensions["nm_settings"].dev_mode = False
    untrusted = client.get("/api/tokens", headers={"X-Debug-User": "alice", "X-Debug-Role": "admin"})
    assert untrusted.status_code == 401


def test_containerfile_bakes_the_production_profile_at_the_checked_path():
    text = (ROOT / "Containerfile").read_text(encoding="utf-8")
    assert re.search(r"^ARG BILLING_BUILD_PROFILE=production$", text, re.MULTILINE)
    assert str(IMAGE_PROFILE_FILE) == "/etc/neuralmimicry/billing-build-profile"
    assert str(IMAGE_PROFILE_FILE) in text
