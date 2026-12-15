"""t-704944e671: the plugin-capability floors must see the plugin NAME in every caller,
and an already-enabled plugin that does not fit must sit out instead of blocking admission."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest


def _pin_version(monkeypatch, version="0.23.6"):
    from hermes_cli import plugins_manifest as pm

    monkeypatch.setattr(pm, "running_hermes_version", lambda: version)


def test_catalog_hermes_error_sees_the_plugin_name_for_the_google_floor(monkeypatch):
    from hermes_cli.plugins_cmd_catalog import catalog_hermes_error

    _pin_version(monkeypatch)
    google = SimpleNamespace(name="google", requires_hermes=">=0.23.6")
    assert catalog_hermes_error(google) is None
    other = SimpleNamespace(name="hermes-mobile-app-connector", requires_hermes=">=0.23.6")
    assert catalog_hermes_error(other) is None
    _pin_version(monkeypatch, "0.23.2")
    assert catalog_hermes_error(google) is not None


def test_held_for_newer_hermes_sees_the_plugin_name_for_the_google_floor(monkeypatch):
    from hermes_cli.plugins_updates import CheckResult, held_for_newer_hermes

    _pin_version(monkeypatch)
    google = CheckResult(name="google", klass="git", min_hermes=">=0.23.6")
    assert held_for_newer_hermes(google) is None
    other = CheckResult(name="hermes-mobile-app-connector", klass="git", min_hermes=">=0.23.6")
    assert held_for_newer_hermes(other) is None
    _pin_version(monkeypatch, "0.23.2")
    assert held_for_newer_hermes(google) is not None


def _plugin_dir(tmp_path: Path, name: str, requires: str) -> Path:
    d = tmp_path / name
    d.mkdir()
    (d / "plugin.yaml").write_text(
        "name: %s\nversion: 1.0.0\nrequires_hermes: \"%s\"\n" % (name, requires),
        encoding="utf-8")
    return d


def test_admitted_existing_misfit_sits_out_without_raising(monkeypatch, tmp_path):
    from pm.publication import _admitted

    _pin_version(monkeypatch, "0.23.2")
    plugin = _plugin_dir(tmp_path, "hermes-mobile-app-connector", ">=0.23.6")
    assert _admitted(plugin, new=False) is False
    with pytest.raises(ValueError):
        _admitted(plugin, new=True)


def test_admitted_existing_google_uses_the_measured_version(monkeypatch, tmp_path):
    from pm.publication import _admitted

    _pin_version(monkeypatch)
    plugin = _plugin_dir(tmp_path, "google", ">=0.23.6")
    assert _admitted(plugin, new=False) is True
    _pin_version(monkeypatch, "0.23.2")
    assert _admitted(plugin, new=False) is False


def test_admitted_existing_schema_misfit_still_raises(monkeypatch, tmp_path):
    from pm.publication import _admitted

    _pin_version(monkeypatch)
    d = tmp_path / "bad-schema"
    d.mkdir()
    (d / "plugin.yaml").write_text(
        "name: bad-schema\nversion: 1.0.0\nmanifest_version: 999\n", encoding="utf-8")
    with pytest.raises(ValueError):
        _admitted(d, new=False)
