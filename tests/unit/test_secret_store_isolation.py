"""Unit tests for secret-store service isolation (GAP-2 fix, 2026-11-29).

On Windows the keyring backend is GLOBAL: ``get_secret_store(data_dir)``
returns a :class:`KeyringSecretStore` and ``data_dir`` only scopes the
file fallbacks. Without a service-name override, ANY test that stored a
secret wrote straight into the production Windows Credential Manager
entries (service ``"NSEBridge"``) — ``test_local_api_auth``'s
PUT /settings did exactly that with a dummy ``server_token`` and
terminal-failed the machine's live device on its next boot.

The fix: ``NSE_BRIDGE_SECRETS_SERVICE`` overrides the service name, and
``tests/conftest.py`` sets it (``NSEBridge-Test``) for the whole run
plus a loud guard that refuses to execute a test which would resolve
the production name on win32. These tests pin that behaviour.

Label: unit. The keyring roundtrip test only runs when a real keyring
backend answers — it always targets the ISOLATED service name, never
the production one, and cleans up after itself.
"""

from __future__ import annotations

import pytest

from nse_bridge.secrets import (
    SECRETS_SERVICE_ENV,
    SERVICE_NAME,
    KeyringSecretStore,
    _keyring_usable,
    secrets_service_name,
)

pytestmark = pytest.mark.unit


def test_default_service_name_is_production(monkeypatch):
    """Without the override the store uses the production service name
    (real deployments keep their entries where they have always
    been). The store-construction assertion is keyring-gated: the
    Linux CI runner has no keyring package at all (win32-only
    dependency) and only the pure name resolution runs there."""
    monkeypatch.delenv(SECRETS_SERVICE_ENV, raising=False)
    assert secrets_service_name() == SERVICE_NAME
    if _keyring_usable():
        assert KeyringSecretStore().service_name == SERVICE_NAME


def test_service_name_override_is_honoured(monkeypatch):
    monkeypatch.setenv(SECRETS_SERVICE_ENV, "NSEBridge-MyTest")
    assert secrets_service_name() == "NSEBridge-MyTest"
    if _keyring_usable():
        assert KeyringSecretStore().service_name == "NSEBridge-MyTest"


def test_pytest_runs_with_isolated_service_name():
    """The conftest setdefault is in effect for the whole run: under
    pytest the resolved service name is NEVER the production one. On
    Windows this is the loud-guard regression test — if a future change
    drops the conftest override, this test fails before any secret
    write can reach the real Credential Manager."""
    assert secrets_service_name() != SERVICE_NAME, (
        "tests must run with NSE_BRIDGE_SECRETS_SERVICE set to an isolated "
        f"service name (not {SERVICE_NAME!r}) — see tests/conftest.py"
    )


@pytest.mark.skipif(not _keyring_usable(), reason="no real keyring backend on this host")
def test_isolated_keyring_service_roundtrip_is_not_production(tmp_path, monkeypatch):
    """A set/get/delete through the store lands on the ISOLATED service
    name — verified by reading the same entry back through a store
    constructed with the production name, which must NOT see it."""
    monkeypatch.setenv(SECRETS_SERVICE_ENV, "NSEBridge-Test")
    isolated = KeyringSecretStore()
    assert isolated.service_name == "NSEBridge-Test"
    isolated.set_secret("server_token", "nsek_" + "e" * 44)
    try:
        assert isolated.get_secret("server_token") == "nsek_" + "e" * 44
        # The production-namespaced store must not see the test entry.
        production_view = KeyringSecretStore(service_name=SERVICE_NAME)
        assert production_view.get_secret("server_token") != "nsek_" + "e" * 44
    finally:
        isolated.delete_secret("server_token")
    assert isolated.get_secret("server_token") is None
