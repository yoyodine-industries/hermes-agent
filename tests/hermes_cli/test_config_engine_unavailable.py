"""A missing YAML engine is a dependency problem, not a ``config.yaml`` formatting error.

Card t-b2ade3e408 (measured live 2026-12-14): ``~/.local/bin/hermes`` exec'd a bare
``python-3.14.7`` without ``ruamel.yaml``; the config error handler reported the resulting
ImportError as "Your settings file (config.yaml) has a formatting error" and wrote a
``.corrupt`` backup of the intact, valid 55-key file.
"""

from __future__ import annotations

import sys

import pytest


def _missing_engine():
    return ModuleNotFoundError("No module named 'ruamel'", name="ruamel")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = tmp_path / "config.yaml"
    config.write_text("model: test\nterminal:\n  backend: local\n", encoding="utf-8")
    from hermes_cli.config_read_errors import _CONFIG_PARSE_FAILURES, _CONFIG_PARSE_WARNED
    _CONFIG_PARSE_FAILURES.clear()
    _CONFIG_PARSE_WARNED.clear()
    return tmp_path


def test_missing_engine_is_not_reported_as_a_formatting_error(home):
    from hermes_cli.config_read_errors import format_config_parse_failure

    msg = format_config_parse_failure(home / "config.yaml", _missing_engine())

    assert "ruamel.yaml" in msg and sys.executable in msg
    assert "NOT known to be malformed" in msg
    assert "formatting error" not in msg


def test_missing_engine_writes_no_corrupt_backup_and_says_why(home, capsys):
    from hermes_cli.config_read_errors import _warn_config_parse_failure

    _warn_config_parse_failure(home / "config.yaml", _missing_engine())

    err = capsys.readouterr().err
    assert "ruamel.yaml" in err and sys.executable in err
    assert "formatting error" not in err
    assert "A copy of the broken file" not in err
    assert not list(home.rglob("*corrupt*")), "an intact config.yaml must not be backed up as corrupt"


def test_real_malformed_yaml_still_gets_the_formatting_error_and_a_backup(home, capsys):
    from hermes_cli.config_read_errors import _warn_config_parse_failure, format_config_parse_failure

    exc = ValueError("mapping values are not allowed here")
    assert "formatting error" in format_config_parse_failure(home / "config.yaml", exc)
    _warn_config_parse_failure(home / "config.yaml", exc)
    assert list(home.rglob("*corrupt*")), "a genuinely broken file is still backed up"


def test_config_check_exits_non_zero_when_the_engine_is_missing(home, monkeypatch, capsys):
    import hermes_cli.config as cfg
    import hermes_cli.config_backend as backend
    from hermes_cli.config import _cmd_config_check

    def _boom(_path):
        raise _missing_engine()

    monkeypatch.setattr(cfg, "read_config_doc", _boom)
    monkeypatch.setattr(backend, "read_config_doc", _boom)
    with pytest.raises(SystemExit) as excinfo:
        _cmd_config_check(None)
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "ruamel.yaml" in captured.out + captured.err


def test_write_guard_refuses_with_the_engine_reason(home, monkeypatch):
    import hermes_cli.config as cfg

    monkeypatch.setattr(cfg, "read_config_doc", lambda _p: (_ for _ in ()).throw(_missing_engine()))
    with pytest.raises(RuntimeError) as excinfo:
        cfg.require_readable_config_before_write(home / "config.yaml")
    msg = str(excinfo.value)
    assert "ruamel.yaml" in msg and "NOT known to be malformed" in msg
    assert "formatting error" not in msg
