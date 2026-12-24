"""State-db maintenance has ONE owner: gateway housekeeping.

The classic CLI must not import or expose ``_run_state_db_auto_maintenance``; a dead import made it
look like the CLI ran (or could run) state.db retention.
"""

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_classic_cli_imports_no_state_db_auto_maintenance():
    source = (_REPO_ROOT / "cli.py").read_text()
    assert "_run_state_db_auto_maintenance" not in source
    assert "cli_auto_maintenance" not in source


def test_dead_cli_auto_maintenance_module_is_gone():
    assert not (_REPO_ROOT / "hermes_cli" / "cli_auto_maintenance.py").exists()
