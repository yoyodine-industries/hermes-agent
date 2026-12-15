"""Offline contract + import smoke for the Track 0 google plugin backport (t-a36e98baf7).

The plugin source is NOT vendored: point GOOGLE_PLUGIN_SRC at a checkout of
NousResearch/hermes-official-plugins@b39209a8 (the `google/` subdir) to run the import
smoke; without it the structural contract checks still run.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def test_catalog_pins_official_google_plugin():
    text = (REPO / "plugin-catalog" / "google.yaml").read_text(encoding="utf-8")
    assert "name: google" in text
    assert "repo: https://github.com/NousResearch/hermes-official-plugins" in text
    assert "sha: b39209a8450d8c67adcc25a6f988574574681da1" in text
    assert "requires_hermes:" in text and "0.23.6" in text


def test_bundled_gemini_and_solstice_providers_are_removed():
    assert not (REPO / "plugins" / "model-providers" / "gemini").exists()
    assert not (REPO / "plugins" / "model-providers" / "solstice").exists()


def test_requires_hermes_is_measured_literally_without_a_backport_floor(monkeypatch):
    from hermes_cli import plugins_manifest as pm

    monkeypatch.setattr(pm, "running_hermes_version", lambda: "0.23.2")
    assert pm.requires_hermes_error({"name": "google", "requires_hermes": ">=0.23.6"}) is not None
    monkeypatch.setattr(pm, "running_hermes_version", lambda: "0.23.6")
    assert pm.requires_hermes_error({"name": "google", "requires_hermes": ">=0.23.6"}) is None
    assert pm.requires_hermes_error({"name": "google", "requires_hermes": ">=0.99"}) is not None
    assert pm.requires_hermes_error({"name": "other", "requires_hermes": ">=0.23.6"}) is None


def _plugin_src() -> Path:
    candidates = [os.environ.get("GOOGLE_PLUGIN_SRC", ""),
                  "/Volumes/yoyofs1/hermes_sandbox/platform/work/platform-coder/"
                  "google-plugin-b39209a8/google"]
    for c in candidates:
        if c and (Path(c) / "plugin.yaml").is_file():
            return Path(c)
    pytest.skip("google plugin checkout not present (set GOOGLE_PLUGIN_SRC)")


def test_google_plugin_imports_and_registers_on_the_carrier():
    src = _plugin_src()
    parent = str(src.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    pkg = "google"
    sys.modules.pop(pkg, None)
    mod = importlib.import_module(pkg)
    assert mod.__file__ and Path(mod.__file__).parent == src
    for name in ("google.api_key", "google.account", "google.account_auth", "google.dpop"):
        sys.modules.pop(name, None)
        assert importlib.import_module(name) is not None, name
    from providers import get_provider_profile
    assert get_provider_profile("gemini") is not None
    assert get_provider_profile("google-ai-ultra") is not None
