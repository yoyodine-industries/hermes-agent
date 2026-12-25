"""Gateway housekeeping is the single automatic owner of state.db storage hygiene.

The transcript lane caps assume the gateway tick runs the store's full maintenance set:
FTS segment merge, admission-result-cache trim (including legacy unledgered blobs), and the
other storage bounds. These tests drive the entry point itself, not the individual helpers,
so a future rework that drops a step fails here.
"""

from __future__ import annotations

import sqlite3
import time

import gateway.run as gateway_run
from persistence_assembly import open_persistence, profile_scope, store_location
from tests.fixtures.storage_seed import seed_messages, seed_session


def _live_bytes(db):
    con = sqlite3.connect(str(db))
    try:
        page_count = con.execute("PRAGMA page_count").fetchone()[0]
        freelist = con.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = con.execute("PRAGMA page_size").fetchone()[0]
        return (page_count - freelist) * page_size
    finally:
        con.close()


def _seed_store(home):
    """Create a store, add messages, then delete rows directly to leave FTS work behind."""
    with open_persistence(profile_scope(home=home), eager=True) as store:
        sid = seed_session(store, "s-hygiene", "api_server")
        ids = seed_messages(store, sid, *[
            {"role": "user", "content": "needle-%d %s" % (i, "payload " * 200)}
            for i in range(24)
        ])
    db = store_location(profile_scope(home=home))
    con = sqlite3.connect(str(db))
    try:
        con.executemany("DELETE FROM messages WHERE id = ?", [(row_id,) for row_id in ids[:18]])
        # Legacy unledgered admission-result blobs: the ledger marker exists, but these keys
        # predate it. The maintenance trim must re-seed before evicting.
        con.execute(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            ("gateway.admission.result.v1.legacy-a", "x" * 700_000),
        )
        con.execute(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            ("gateway.admission.result.v1.legacy-b", "y" * 700_000),
        )
        con.commit()
    finally:
        con.close()
    return db


def _unledgered_blob_count(db):
    con = sqlite3.connect(str(db))
    try:
        return con.execute(
            "SELECT COUNT(*) FROM state_meta m WHERE m.key LIKE 'gateway.admission.result.v1.%' "
            "AND NOT EXISTS (SELECT 1 FROM admission_result_cache c WHERE c.key = m.key)"
        ).fetchone()[0]
    finally:
        con.close()


def test_gateway_housekeeping_compacts_fts_and_trims_unledgered_admission_results(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"sessions": {"auto_archive": False, "auto_prune": False,
                              "min_interval_hours": 24, "retention_days": 5}},
    )
    db = _seed_store(home)
    before = _live_bytes(db)
    assert _unledgered_blob_count(db) == 2

    gateway_run._housekeeping_state_db_maintenance()

    assert _live_bytes(db) < before, "gateway housekeeping did not reclaim any live bytes"
    assert _unledgered_blob_count(db) == 0, "maintenance trim left legacy unledgered blobs"

    # The hygiene throttle lives in state_meta: a second call inside the window is a no-op.
    con = sqlite3.connect(str(db))
    try:
        con.execute(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            ("gateway.admission.result.v1.after-throttle", "z" * 700_000),
        )
        con.commit()
    finally:
        con.close()
    gateway_run._housekeeping_state_db_maintenance()
    assert _unledgered_blob_count(db) == 1, "a rerun inside min_interval_hours was not a no-op"
