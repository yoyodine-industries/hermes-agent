"""Every session must carry a readable title; none may be left "Untitled".

Measured live on 2026-12-21: multiple sessions in every lane showed "Untitled". Two gaps let
that happen:

* a turn context that skipped the LLM titler (one-shot runs, cron, subagent-delegate children
  before their own title, and any opener the LLM refused) wrote no title at all;
* rows already in the store with a NULL title stayed NULL forever.

``ensure_session_title`` closes the first with a free derived/fallback title (no model call,
never replaces an existing title); ``list_untitled_sessions`` + ``hermes sessions
retitle-untitled`` close the second.
"""

from __future__ import annotations

import pytest

from agent.title_generator import ensure_session_title, fallback_title_text
from persistence.conversation.sessions import SessionQuery, SessionWindow
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.fixture()
def db(tmp_path):
    session_db = open_persistence(profile_scope(home=tmp_path))
    yield session_db
    session_db.close()


def _seed(db, session_id, content, *, title=None, source="cli", reply="On it."):
    seed_session(db, session_id, source, model="m")
    seed_messages(db, session_id, {"role": "user", "content": content},
                  {"role": "assistant", "content": reply})
    if title:
        db.sessions.set_title(session_id, title)


def _listed(db):
    return [entry.as_list_row() for entry in db.sessions.list_sessions(SessionQuery(), SessionWindow(limit=20))]


class TestUntitledLookup:

    def test_finds_untitled_sessions_with_their_first_user_content(self, db):
        _seed(db, "20261221_120000_a", "Fix the gateway restart loop")
        _seed(db, "20261221_120100_b", "why is my deploy timing out", title="Deploy Timeout")
        rows = db.sessions.list_untitled_sessions()
        assert [row.session_id for row in rows] == ["20261221_120000_a"]
        assert rows[0].content == "Fix the gateway restart loop"
        assert rows[0].source == "cli"

    def test_limit_is_honored(self, db):
        for i in range(3):
            _seed(db, f"20261221_13000{i}_x", f"session {i}")
        assert len(db.sessions.list_untitled_sessions(limit=2)) == 2
        assert db.sessions.list_untitled_sessions(limit=10) and len(db.sessions.list_untitled_sessions()) == 3

    def test_blank_title_is_untitled_too(self, db):
        _seed(db, "20261221_140000_c", "something")
        db.sessions.set_title("20261221_140000_c", "   ")
        rows = db.sessions.list_untitled_sessions()
        assert [row.session_id for row in rows] == ["20261221_140000_c"]


class TestEnsureSessionTitle:

    def test_writes_a_derived_title_for_an_untitled_session(self, db):
        _seed(db, "20261221_150000_a", "Fix the gateway restart loop in the delivery sweep")
        title = ensure_session_title(None, "20261221_150000_a", "Fix the gateway restart loop in the delivery sweep",
                                     source="cli", persistence=db)
        assert title
        assert title == fallback_title_text("20261221_150000_a", "Fix the gateway restart loop in the delivery sweep", source="cli")
        assert "Untitled" not in title
        assert db.sessions.get_title_source("20261221_150000_a").value == "derived"

    def test_never_replaces_an_existing_title(self, db):
        _seed(db, "20261221_150100_b", "Fix the gateway restart loop", title="Gateway Restart Loop")
        assert ensure_session_title(None, "20261221_150100_b", "Fix the gateway restart loop",
                                    source="cli", persistence=db) is None
        row = next(r for r in _listed(db) if r["id"] == "20261221_150100_b")
        assert row["title"] == "Gateway Restart Loop"

    def test_machine_scaffolding_falls_back_to_source_and_stamp(self, db):
        _seed(db, "20261221_150200_c", "[CONTEXT COMPACTION — REFERENCE ONLY] earlier turns")
        title = ensure_session_title(None, "20261221_150200_c",
                                     "[CONTEXT COMPACTION — REFERENCE ONLY] earlier turns",
                                     source="cron", persistence=db)
        assert title == "Scheduled run 2026-12-21 15:02"

    def test_empty_opener_still_names_the_session(self, db):
        _seed(db, "20261221_150300_d", "")
        title = ensure_session_title(None, "20261221_150300_d", "", source="", persistence=db)
        assert title == "Session 2026-12-21 15:03"

    def test_no_model_call_is_ever_made(self, db, monkeypatch):
        import agent.title_generator as tg

        def _boom(*a, **kw):
            raise AssertionError("ensure_session_title must never call the model titler")

        monkeypatch.setattr(tg, "generate_title", _boom)
        monkeypatch.setattr(tg, "maybe_auto_title", _boom)
        _seed(db, "20261221_150400_e", "Fix the gateway restart loop")
        assert ensure_session_title(None, "20261221_150400_e", "Fix the gateway restart loop",
                                    source="cli", persistence=db)


class TestOneShotStillTitiles:

    def test_oneshot_session_gets_a_derived_title_without_a_model_call(self, db, monkeypatch):
        from agent import turn_context
        from unittest.mock import MagicMock, patch

        class _Agent:
            platform = "cli"
            session_id = "20261221_160000_f"
            model, provider, base_url = "m", "openrouter", "https://openrouter.ai/api/v1"
            api_key, api_mode = "k", "chat_completions"
            _session_db_created = True

            def __init__(self):
                self._session_db = MagicMock()

        monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
        _seed(db, "20261221_160000_f", "Fix the gateway restart loop")
        monkeypatch.setattr("agent.agent_init_session.agent_interface", lambda agent: db)
        with patch("agent.title_generator.maybe_auto_title") as titler:
            turn_context._maybe_title_session_at_turn_start(
                _Agent(), [{"role": "user", "content": "Fix the gateway restart loop"}])
        assert titler.called is False
        assert db.sessions.get_title_source("20261221_160000_f") is not None
        assert "Untitled" not in next(r for r in _listed(db) if r["id"] == "20261221_160000_f")["title"]


class TestBriefTitles:
    """Machine briefs get a title that names the work, not the boilerplate first line."""

    def test_override_repair_worker_names_the_path(self, db):
        _seed(db, "20261221_180000_a", "ROLE: you are ONE worker of the `hermes-update` lane's "
              "override-repair wave. One worker, one override-repair card.\n\noverride path: `tools/approval.py`\n")
        title = ensure_session_title(None, "20261221_180000_a",
                                     "ROLE: you are ONE worker of the `hermes-update` lane's override-repair wave. "
                                     "One worker, one override-repair card.\n\noverride path: `tools/approval.py`\n",
                                     source="oneshot", persistence=db)
        assert title == "Override repair: tools/approval.py"

    def test_pr_remediation_worker_names_the_pr(self, db):
        body = ("ROLE: you are ONE worker of the `hermes_pr_update` lane's remediation wave. One worker, one pull "
                "request.\n\nPR: `yoyodine-industries/hermes-agent#200`\n")
        assert fallback_title_text("20261221_180100_b", body, source="oneshot") == \
            "PR remediation: hermes-agent#200"

    def test_tree_preflight_remediation_brief(self):
        body = ("IMMEDIATELY. You are the PLATFORM senior tech lead - the design authority for the Platform "
                "domain.\nThe hermes-update tree preflight has REFUSED the tree about to be served.\n")
        assert fallback_title_text("20261221_180200_c", body, source="oneshot") == \
            "Tree preflight remediation (platform)"

    def test_triage_handoff_brief(self):
        body = ("You are the platform senior tech lead handling the HOST-HEALTH triage handoff.\n"
                "The deterministic nodes have already measured.\n")
        assert fallback_title_text("20261221_180300_d", body, source="oneshot") == \
            "Host-health triage (platform)"

    def test_skills_publish_review_brief(self):
        body = ("You are the `platform-stl` lane (owner of the shared skills repo)\nreviewing ONE lane's "
                "skill-draft commit before it is published.\n")
        assert fallback_title_text("20261221_180400_e", body, source="oneshot") == \
            "Skills publish review (platform-stl)"

    def test_diddler_brief_has_no_trailing_period(self):
        body = ("YOU ARE BEING DIDDLED — unattended pass. PROFILE platform-stl. No human answers: ACT, RECORD, EXIT.")
        assert fallback_title_text("20261221_180500_f", body, source="oneshot") == "Diddler pass platform-stl"


class TestRetitleUntitledCli:

    def test_dry_run_lists_and_apply_writes(self, db, capsys):
        from hermes_cli.sessions_cmd import _cmd_retitle_untitled

        _seed(db, "20261221_170000_a", "Fix the gateway restart loop")
        _seed(db, "20261221_170100_b", "why is my deploy timing out", title="Deploy Timeout")

        class _Args:
            apply = False
            limit = 500

        _cmd_retitle_untitled(_Args(), persistence=db)
        out = capsys.readouterr().out
        assert "20261221_170000_a" in out
        assert "1 untitled session(s)" in out
        assert "dry run" in out
        assert db.sessions.list_untitled_sessions(), "dry run must not write"

        _Args.apply = True
        _cmd_retitle_untitled(_Args(), persistence=db)
        out = capsys.readouterr().out
        assert "Titled 1 session(s)" in out
        assert not db.sessions.list_untitled_sessions()
        # The titled neighbour is untouched.
        row = next(r for r in _listed(db) if r["id"] == "20261221_170100_b")
        assert row["title"] == "Deploy Timeout"
