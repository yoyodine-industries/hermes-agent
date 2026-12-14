"""A text marker for the update downgrade guard of v0.22.7..v0.23.1, and the title constants outside plugins import.

Those updaters read the target tree's root ``hermes_state*.py`` for the runtime ledger table below and refuse the
update as a downgrade when no file carries it. The session store lives in ``persistence/sqlite/``; this file keeps
the text so a host on one of those releases can still update.

The Honcho memory plugin (plugin-catalog/honcho.yaml) imports the two title-provenance constants from here at module
top level, so without them it never registers. They are the values stored in ``sessions.title_source``, so they
cannot change without a data migration; the storage layer keeps its own copy and the code outside it may not import it.
"""

TITLE_SOURCE_DERIVED = "derived"
TITLE_SOURCE_LLM = "llm"

#: Config key the deferred FTS-rebuild marker is stored under, on the store's own key/value table.
#: The fork defers a full FTS rebuild to the next open instead of doing it inside a turn; the
#: constant lives here because both the writer (session store) and the reader (maintenance) resolve
#: it by name and neither may import the other.
FTS_REBUILD_DEFERRAL_KEY = "fts_rebuild_deferral"

__all__ = ["TITLE_SOURCE_DERIVED", "TITLE_SOURCE_LLM", "path_is_under"]


def path_is_under(path, root) -> bool:
    """True when *path* is *root* or a file inside it (normcase, resolved).

    Re-exported because the store and the admission ledger import it by this name; the one
    implementation lives on the persistence side (``persistence.sqlite._state.common``) so a
    containment test can never differ between the two.
    """
    from persistence.sqlite._state.common import path_is_under as _path_is_under

    return _path_is_under(path, root)

# CREATE TABLE IF NOT EXISTS session_admissions
