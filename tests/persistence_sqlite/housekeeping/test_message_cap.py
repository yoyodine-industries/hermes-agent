"""Per-session message cap on the SQLite persistence backend (card t_441fb640).

The gateway's housekeeping pass runs ``session_retention.run_auto_prune_and_vacuum`` over the
persistence store; the cap must trim message rows there with the same oldest-first rule the
legacy store's maintenance mixin applies, so the knob is honoured by both carriers.
"""

from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session
from session_retention import run_auto_prune_and_vacuum
from tests.contracts._scopes import MEDIA_ROOT


def test_run_auto_prune_and_vacuum_applies_the_message_cap(backend, scope_a):
    store = backend.open(scope_a)
    admin = backend.open_store_admin(scope_a, read_only=False)
    db = store.holder()
    create_session(db, "s-cap", "local")
    for index in range(30):
        append_message(db, "s-cap", "user", f"payload {index}")

    result = run_auto_prune_and_vacuum(
        store, admin, store_home=db.db_path.parent, media_root=MEDIA_ROOT,
        retention_days=14, min_interval_hours=0, message_cap=10)

    assert result["message_cap"] == 10
    assert result["capped_messages"] == 20, result
    assert result["capped_active_rows"] == 20, result
    assert result["sessions_capped"] == 1, result
    remaining = db._read_all("SELECT COUNT(*) FROM messages WHERE session_id = ?", ("s-cap",))
    assert remaining[0][0] == 10


def test_message_cap_zero_disables_the_bound(backend, scope_a):
    store = backend.open(scope_a)
    admin = backend.open_store_admin(scope_a, read_only=False)
    db = store.holder()
    create_session(db, "s-nocap", "local")
    for index in range(15):
        append_message(db, "s-nocap", "user", f"payload {index}")

    result = run_auto_prune_and_vacuum(
        store, admin, store_home=db.db_path.parent, media_root=MEDIA_ROOT,
        retention_days=14, min_interval_hours=0, message_cap=0)

    assert result["capped_messages"] == 0, result
    assert result["sessions_capped"] == 0, result
    remaining = db._read_all("SELECT COUNT(*) FROM messages WHERE session_id = ?", ("s-nocap",))
    assert remaining[0][0] == 15
