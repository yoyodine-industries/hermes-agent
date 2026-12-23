"""Tests for the Yaanban creation gate in projects_db.create_project."""

import os
import sqlite3

import pytest


def _make_yaanban_db(path, slugs=("alpha",)):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE project (id TEXT PRIMARY KEY, slug TEXT NOT NULL, state TEXT NOT NULL, "
        "title TEXT, owner_seat TEXT)"
    )
    for i, slug in enumerate(slugs):
        conn.execute(
            "INSERT INTO project (id, slug, state, title, owner_seat) VALUES (?, ?, 'active', ?, 'platform-stl')",
            (f"proj-{i}", slug, slug.title()),
        )
    conn.commit()
    conn.close()
    return path


def _make_projects_db(tmp_path):
    from hermes_cli import projects_db as pdb

    return pdb.connect(tmp_path / "projects.db")


def test_create_project_accepts_active_yaanban_project(monkeypatch, tmp_path):
    from hermes_cli import projects_db as pdb

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("YANBAN_DB", str(_make_yaanban_db(tmp_path / "yaanban.db", ("alpha",))))
    conn = _make_projects_db(tmp_path)
    try:
        pid = pdb.create_project(conn, name="Alpha", slug="alpha")
        assert pdb.get_project(conn, pid).slug == "alpha"
    finally:
        conn.close()


def test_create_project_refuses_non_yaanban_slug_before_writing(monkeypatch, tmp_path):
    from hermes_cli import projects_db as pdb

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("YANBAN_DB", str(_make_yaanban_db(tmp_path / "yaanban.db", ("alpha",))))
    conn = _make_projects_db(tmp_path)
    try:
        with pytest.raises(ValueError) as exc:
            pdb.create_project(conn, name="Not Chartered", slug="not-chartered")
        msg = str(exc.value)
        assert "not an active Yaanban project" in msg
        assert "yaanban_project" in msg and "charter" in msg
        assert pdb.list_projects(conn) == []
    finally:
        conn.close()


def test_create_project_refuses_when_yaanban_store_unreadable(monkeypatch, tmp_path):
    from hermes_cli import projects_db as pdb

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("YANBAN_DB", str(tmp_path / "missing-yanban.db"))
    conn = _make_projects_db(tmp_path)
    try:
        with pytest.raises(ValueError) as exc:
            pdb.create_project(conn, name="Alpha", slug="alpha")
        assert "cannot verify project 'alpha'" in str(exc.value)
        assert pdb.list_projects(conn) == []
    finally:
        conn.close()


def test_create_project_test_bypass_is_pytest_only(monkeypatch, tmp_path):
    from hermes_cli import projects_db as pdb

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "yes")
    monkeypatch.setenv("HERMES_TEST_PROJECT_CREATE_BYPASS", "1")
    monkeypatch.setenv("YANBAN_DB", str(tmp_path / "missing-yanban.db"))
    conn = _make_projects_db(tmp_path)
    try:
        pid = pdb.create_project(conn, name="Test Only", slug="test-only")
        assert pdb.get_project(conn, pid).slug == "test-only"
    finally:
        conn.close()
