"""A desktop chat with no workspace pick is filed under the profile's ACTIVE project.

The sidebar lists a chat under the project that declares its working directory. The
desktop's own "new chat" is detached by design (no inherited workspace), so without a
binding such a chat sat unowned forever. `session.create` now adopts the ACTIVE declared
project's primary folder when the operator did not pick a workspace — and never overrides
an explicit pick or a cwd that already lies inside a declared project folder.
"""

import os
from pathlib import Path

from hermes_cli import projects_db as pdb
from persistence_assembly import open_persistence, profile_scope
from tui_gateway import server


def _home() -> Path:
    """The profile home the gateway handler resolves when no ``profile`` is passed."""
    return Path(os.environ["HERMES_HOME"])


def _gateway_with_db(monkeypatch):
    db = open_persistence(profile_scope(home=_home()))
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda _sid: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_register_session_cwd", lambda _session: None)
    return db


def _registry(projects):
    """Seed the profile registry with ``[(name, folder)]`` and make the first one active."""
    conn = pdb.connect(_home() / "projects.db")
    try:
        ids = [pdb.create_project(conn, name=name, folders=[str(folder)]) for name, folder in projects]
        pdb.set_active(conn, ids[0])
        return ids
    finally:
        conn.close()


def _run_create(monkeypatch, params):
    db = _gateway_with_db(monkeypatch)
    response = server.handle_request(
        {"id": "create", "method": "session.create",
         "params": {"source": "desktop", **params}}
    )
    assert "result" in response, response
    sid = response["result"]["session_id"]
    try:
        return dict(server._sessions[sid])
    finally:
        server._sessions.pop(sid, None)
        db.close()


def test_desktop_chat_without_a_workspace_pick_lands_in_the_active_project(monkeypatch, tmp_path):
    folder = _home() / "platform-repo"
    folder.mkdir(parents=True, exist_ok=True)
    _registry([("Platform", folder)])

    session = _run_create(monkeypatch, {"cwd": str(tmp_path)})

    assert session["cwd"] == str(folder)
    assert session["explicit_cwd"] is True


def test_desktop_explicit_pick_is_never_overridden(monkeypatch, tmp_path):
    folder = _home() / "platform-repo"
    folder.mkdir(parents=True, exist_ok=True)
    picked = tmp_path / "picked"
    picked.mkdir()
    _registry([("Platform", folder)])

    session = _run_create(monkeypatch, {"cwd": str(picked), "cwd_explicit": True})

    assert session["cwd"] == str(picked)


def test_inherited_cwd_inside_another_declared_project_wins(monkeypatch, tmp_path):
    active = _home() / "platform-repo"
    active.mkdir(parents=True, exist_ok=True)
    other = _home() / "other-repo"
    other.mkdir(parents=True, exist_ok=True)
    _registry([("Platform", active), ("Other", other)])

    session = _run_create(monkeypatch, {"cwd": str(other)})

    assert session["cwd"] == str(other)


def test_no_active_project_leaves_the_chat_as_it_was(monkeypatch, tmp_path):
    folder = _home() / "platform-repo"
    folder.mkdir(parents=True, exist_ok=True)
    conn = pdb.connect(_home() / "projects.db")
    try:
        pdb.create_project(conn, name="Platform", folders=[str(folder)])
    finally:
        conn.close()

    session = _run_create(monkeypatch, {"cwd": str(tmp_path)})

    assert session["cwd"] != str(folder)
