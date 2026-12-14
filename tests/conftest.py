from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest


@pytest.fixture(autouse=True)
def _development_host(monkeypatch, tmp_path):
    """Run every test as a development host, whatever machine runs the suite.

    A CI runner or developer shell may carry a production marker. The guard
    tests set their own markers explicitly.
    """
    import billing_service.config as config_module

    monkeypatch.setattr(config_module, "BUILD_PROFILE_FILE", tmp_path / "no-build-profile")
    for name in config_module.PRODUCTION_MARKER_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("BILLING_DEV_MODE", raising=False)
    monkeypatch.delenv("BILLING_AUTH_OPEN", raising=False)
