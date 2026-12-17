"""Fire-time dispatch ledger (card t-6a97d3bfe9).

``job["last_dispatch"]`` is last-writer-wins: the evidence for a given scheduled instant was
destroyed by that row's next dispatch, so "did the 07:00 row fire?" could not be asked a day later
and never-fired / fired-and-declined / fired-and-refused all read as an empty hour. The due scan now
appends every dispatch to ``<HERMES_HOME>/logs/cron-dispatch.jsonl`` keyed by
``(job_id, scheduled_at)``; ``last_dispatch`` stays as the projection the CLI reads.
"""

from datetime import datetime, timedelta, UTC
import json

import pytest

from cron import dispatch_ledger
from cron.jobs import get_due_jobs, load_jobs, mark_job_run, save_jobs

FIXED_NOW = datetime(2026, 9, 1, 9, 31, 0, tzinfo=UTC)


@pytest.fixture()
def cron_store(tmp_path, monkeypatch):
    """Redirect cron storage AND the hermes home (the ledger's parent) to a temp dir."""
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: FIXED_NOW)
    monkeypatch.setattr("cron.dispatch_ledger.get_hermes_home", lambda: tmp_path / "home")
    return tmp_path


def _interval_job(jid, next_run_dt, **extra):
    job = {
        "id": jid,
        "name": jid,
        "prompt": "x",
        "schedule": {"kind": "interval", "minutes": 60},
        "next_run_at": next_run_dt.isoformat(),
        "last_run_at": None,
        "enabled": True,
        "state": "scheduled",
        "repeat": {"times": None, "completed": 0},
        "deliver": "local",
    }
    job.update(extra)
    return job


def _oneshot_job(jid, next_run_dt, **extra):
    job = {
        "id": jid,
        "name": jid,
        "prompt": "x",
        "schedule": {"kind": "once"},
        "next_run_at": next_run_dt.isoformat(),
        "last_run_at": None,
        "enabled": True,
        "state": "scheduled",
        "repeat": {"times": 1, "completed": 0},
        "deliver": "local",
    }
    job.update(extra)
    return job


class TestFireTimeLedger:
    def test_two_dispatches_both_recorded_while_last_dispatch_holds_only_the_second(
            self, cron_store, monkeypatch):
        scheduled = FIXED_NOW - timedelta(seconds=30)
        save_jobs([_interval_job("hourly", scheduled)])

        first = get_due_jobs()
        assert [d["id"] for d in first] == ["hourly"]
        # The run completes: the slot is consumed, so the tick advances to the next one.
        mark_job_run("hourly", True)
        second_slot = load_jobs()[0]["next_run_at"]

        # Second dispatch of the SAME row, one interval later.
        later = FIXED_NOW + timedelta(minutes=61)
        monkeypatch.setattr("cron.jobs._hermes_now", lambda: later)
        second = get_due_jobs()
        assert [d["id"] for d in second] == ["hourly"]

        rows = dispatch_ledger.read(job_id="hourly")
        assert len(rows) == 2, rows
        assert [r["scheduled_at"] for r in rows] == [scheduled.isoformat(), second_slot]
        assert all(r["ledger"] == "cron-dispatch" for r in rows)
        assert all(r["source"] == "schedule" for r in rows)

        # The projection holds ONLY the latest instant -- which is exactly why the ledger exists.
        persisted = load_jobs()[0]
        assert persisted["last_dispatch"]["scheduled_at"] == rows[1]["scheduled_at"]
        # ... and the older instant is still answerable, from the ledger.
        older = dispatch_ledger.fired_at("hourly", scheduled)
        assert older is not None
        assert older["dispatched_at"] == FIXED_NOW.isoformat()

    def test_ledger_write_failure_still_dispatches(self, cron_store, monkeypatch):
        # An unwritable ledger parent (a FILE where the directory must be) must not stop a launch.
        blocker = cron_store / "home"
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_text("not a directory", encoding="utf-8")
        monkeypatch.setattr("cron.dispatch_ledger.get_hermes_home", lambda: blocker)

        scheduled = FIXED_NOW - timedelta(seconds=30)
        save_jobs([_interval_job("hourly", scheduled)])

        due = get_due_jobs()

        assert [d["id"] for d in due] == ["hourly"]
        assert due[0]["last_dispatch"]["scheduled_at"] == scheduled.isoformat()
        assert dispatch_ledger.read(job_id="hourly") == []

    def test_one_shot_dispatch_recorded_even_though_it_carries_no_last_dispatch(self, cron_store):
        scheduled = FIXED_NOW - timedelta(seconds=5)
        save_jobs([_oneshot_job("oneshot", scheduled)])

        due = get_due_jobs()

        assert [d["id"] for d in due] == ["oneshot"]
        assert "last_dispatch" not in due[0]
        row = dispatch_ledger.fired_at("oneshot", scheduled)
        assert row is not None
        assert row["schedule_kind"] == "once"

    def test_gate_verdict_carried_when_the_pre_dispatch_shim_supplied_one(self, cron_store):
        scheduled = FIXED_NOW - timedelta(seconds=30)
        save_jobs([_interval_job("hourly", scheduled, _dispatch_gate={"verdict": "allow"})])

        get_due_jobs()

        row = dispatch_ledger.fired_at("hourly", scheduled)
        assert row is not None
        assert row["gate"] == {"verdict": "allow"}

    def test_ledger_path_is_the_logs_dir_of_the_hermes_home(self, cron_store):
        assert dispatch_ledger.ledger_path() == cron_store / "home" / "logs" / dispatch_ledger.LEDGER_NAME

    def test_a_corrupt_line_is_skipped_not_fatal(self, cron_store):
        scheduled = FIXED_NOW - timedelta(seconds=30)
        save_jobs([_interval_job("hourly", scheduled)])
        get_due_jobs()

        path = dispatch_ledger.ledger_path()
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("{not json\n")
            fh.write(json.dumps({"ledger": "other-ledger", "job_id": "hourly"}) + "\n")

        rows = dispatch_ledger.read(job_id="hourly")
        assert len(rows) == 1
        assert dispatch_ledger.fired_at("hourly", scheduled) is not None
