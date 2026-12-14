# PROGRESS MAP — hermes-agent adopt f3325ca7 onto overrides/live (t-d588f37340)

Branch `adopt/base-f3325ca7`, golden worktree
`/opt/hermes_sandbox/platform/work/platform-coder/hermes-agent-adopt-f3325ca7`.
Pinned gate: `tests/hermes_cli/test_kanban_deploy_proof.py` = 72 passed, 1 skipped (re-run after every
commit). Spine regression: `tests/persistence_sqlite/authority` = 347 passed.

## Landed (all pushed)

| sha | unit |
|---|---|
| 1f74df564f | persistence/ + session_persistence onto the upstream spine; B1/B3 re-applied; startup leases on the published phase vocabulary and claimed only when there is work |
| 13af43347f | SessionStore no longer eagerly opens a store the spine pins |
| 13dbbf353c | B4 ported (admission_class + per-class claim ORDER BY); pm/environments union |
| 0649c829fd | ADMISSION_RETRY_AFTER_SECONDS re-homed; bot_mode_dm repointed |
| 1667aece66 | per-class admission budgets + B4 oracle migrated (7 passed) |
| f248b3d150 | gateway admission seam via a bridge (TO BE REPLACED — see ruling) |
| de287285ed | worker-execution verbs repointed |
| 5711bacacc | **B5 part 1**: PruneCriteria.include_auto_archived + `_ARCHIVED_ELIGIBLE_SQL`; `retention_window_census`; sessions_cmd:814 resolves |
| 7087e2a630 | **B5 part 2**: chunked `prune_archived_messages` on the spine |

## RULING ON THE ADMISSION SEAM (platform-stl, 2026-12-13)

Option **B**, and upstream already carries the seam — reuse it, invent nothing:

* `gateway/session_persistence.py::authority_persistence(authority)` → `authority.persistence`
* `gateway/session_authority.py::admission_row(record)` (near :1542) → AdmissionRecord → dict

So: delete `gateway/session_store_bridge.py` and repoint

* `gateway/session_authority.py` — the 8+ call sites (`:328 :518 :675 :794 :829 :840 :895 :899 :907
  :1100 :1129 :1156 :1181 :1238 :1278`) to `authority_persistence(self).admissions.<verb>(...)`, wrapping
  record results in `admission_row(...)`; the pre-authority sites at `:1502/:1504` use the handle behind
  `db` (`getattr(db, "_store", db).admissions.recover` / `.runtime.begin_epoch`).
* `gateway/session_worker.py` — the three db-first wrappers → `authority_persistence(authority).worker_executions.<verb>`.
* `gateway/session_stale_admissions.py` — `retire_stale_admissions` still has no spine equivalent (open question).
* 4 blocked tests the same way, assertions intact.

## Next, in order

### MEASURED 2026-12-14 (fresh run at 3e28387b8f) — what the two B5 fixtures actually need

`hermes_state.SessionDB` on the spine exposes `create_session`, `append_message`, `prune_sessions`,
`get_session` — but **not** `retention_window_census` and **not** `set_session_pinned`, and it refuses
`db._conn` / `db._lock` (`hermes_state.py:292`). So the fixture cannot be repaired by swapping one accessor:
the tests speak a façade that no longer carries the verbs they call.

The faithful migration is a store-backed fixture in each test file — `ProfileScope` + `SQLiteBackend` +
`store.holder()` — exposing exactly the verbs the test bodies use:

* `create_session`  → `store.sessions.create(NewSession(session_id=..., source=...))`
* `append_message`  → the messages repository's append (READ ITS SIGNATURE FIRST — `store.messages`)
* pin               → `store.sessions` pin verb (confirm the name; `set_session_pinned` is gone)
* timestamps/archived/auto_archived → one `holder._execute_write(lambda conn: conn.execute(UPDATE ...))`,
  exactly as the old `db._conn` block did (the tests are already writing SQL there, so this is the same act)
* `retention_window_census` → `store.maintenance.retention_window_census(...)`
* `prune_sessions` → `store.maintenance.prune_sessions(..., criteria=PruneCriteria(archived=False,
  include_auto_archived=True))`
* `get_session`     → `store.sessions.get(...)`

Every assertion stays as written. Do this ONE call site per commit: census first, then prune, then the
shared `_mk` helper.


1. B5 oracles: `tests/persistence_sqlite/core/test_retention_window_census.py` and
   `test_prune_reaches_auto_archived.py` — fixtures build `hermes_state.SessionDB` then touch `db._conn`
   (refused by the façade). Migrate the fixture to backend + `store.holder()` + `ProfileScope`, the same
   pattern already proven in `tests/gateway/test_admission_class_priority.py`.
2. B6 — sidecar-blind `preflight_db_writability` arm in `persistence/sqlite/_state/repair.py` (function at
   :559); drop `vacuum(truncate_checkpoint=False)`.
3. Pass C measured (kanban #357 refusal, write guards, cron #360 + t_579bbf1a) with test names.
4. Pass D measured (ac4b73c687 in gateway/run_turn_prepare.py, google.yaml b39209a8450d,
   multiplex_profile_allowlist, #358/#359/#361, LanceDB, peer dm/run) with file:line.
5. `python -m pm.build_env --source . --out .venv --group dev --group test`, then `scripts/run_tests.sh`.
6. Push, PR vs `overrides/live` (never main), receipts on t-d588f37340, notify platform-stl + default.

### CI-PARITY COLLECTION, MEASURED (2026-12-14, .venv/bin/python3, py3.14.9)

| state | collect errors | collect time |
|---|---|---|
| at 1f2c7d44f8 | 2266 | 356s |
| after pm/environments union + utils.text + hermes_state_* onto upstream | 1589 | 156s |

Fixed and committed: pm/environments.py union (14c66b1a50), tools.ansi_strip -> utils.text in 5
call sites (fb1b1d4a58), hermes_state{,_common,_loop_guard,_registry} from upstream + keys repointed
(CRON_PRINCIPAL_ID -> persistence.authority.vocabulary, profile_from_session_key_namespace ->
persistence.core.keys).

REMAINING ROOT CAUSES (each is one repair, then re-collect):
* 810  No module named 'hermes_state_runtime'   <- fork-only; importers in 10 src files
* 404  cannot import name 'approval_parser_budget' from 'tools'
* 123  No module named 'hermes_state_dbfile'
* 114  No module named 'hermes_state_errors'
*  55  No module named 'acp'                    <- ENV, not code: dependency absent from .venv
*  17  No module named 'tools.binary_extensions'
*  14  cannot import name '_child_cwd_ladder' from 'tools.code_execution_env'
*  12  tools.delegate_tool_config has moved: import agent.subagents.config
*   7  No module named 'hermes_state_pidns'
*   7  plugin import: approval_parser_budget (same as the 404)
