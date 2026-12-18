"""The unified cron incident act (ruling t-5d13c2c10e): every failure class reaches an owner.

Red-first contract:
  1. a deliberately failing job reaches its threshold, parks, files ONE card whose id is quoted
     on the incident and in the notice;
  2. a pre-existing ``detected`` incident older than the dispatch window is dispatched on the
     next tick, oldest first, bounded by ``limit``;
  3. a second tick does not file a second card;
  4. ``unreachable_card_error`` is set when filing fails;
  5. the notice names the card, the board, the owner and the resume condition.
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import cron.incident_act as iact
import cron.incidents as incidents
import cron.jobs as cron_jobs
import cron.scheduler as sched
from hermes_time import now as _hermes_now


def _point_db(monkeypatch, tmp_path):
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")


class FakeFiler:
    def __init__(self, card_id="t_card_0001"):
        self.card_id = card_id
        self.calls = []
        self.fail_with = None

    def __call__(self, *, title, body, key, assignee, board):
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append({"title": title, "body": body, "key": key,
                           "assignee": assignee, "board": board})
        return self.card_id


def _job(**over):
    job = {
        "id": "job-1", "name": "nightly job", "prompt": "hello",
        "schedule": {"kind": "interval", "minutes": 5},
        "failure_streak": 0, "enabled": True, "state": "scheduled",
    }
    job.update(over)
    return job


def _incident(job, error):
    iid, _ = incidents.upsert_incident(job["id"], error, job_name=job.get("name"))
    return incidents.get_incident(iid)


def _backdate(incident_id, minutes):
    """Move the row's last_seen_at back by ``minutes`` (a pre-existing detected incident)."""
    when = (_hermes_now() - timedelta(minutes=minutes)).isoformat()
    with incidents._transaction() as conn:
        conn.execute("UPDATE cron_incidents SET last_seen_at=? WHERE id=?", (when, incident_id))


# ── Thresholds ──────────────────────────────────────────────────────────────────────────────

def test_threshold_is_one_for_the_classes_that_cannot_recover_by_themselves():
    for kind in ("config", "auth", "script", "unreachable_path"):
        assert iact.threshold_for(kind, {}) == 1
    for kind in ("rate_limit", "timeout", "agent", "unknown"):
        assert iact.threshold_for(kind, {}) == 3
    assert iact.threshold_for("timeout", {"cron": {"failure_nudge_threshold": 5}}) == 5
    assert iact.threshold_for("timeout", {"cron": {"failure_nudge_threshold": 0}}) == 0


def test_owner_resolution_is_declared_then_prefix_then_default():
    assert iact.owner_for_job("x", {"owner_lane": "research-coder"}) == "research-coder"
    assert iact.owner_for_job("x", {"name": "cross-markets-report"}) == "research-stl"
    assert iact.owner_for_job("x", {"name": "unrelated nightly"}) == "default"
    assert iact.board_for_owner("research-stl") == "research"
    assert iact.board_for_owner("financially-coder") == "financially"
    assert iact.board_for_owner("default") == "platform"


# ── The act: one card, recorded, parked ─────────────────────────────────────────────────────

def test_config_failure_acts_at_first_failure_parks_and_records_one_card(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    job = _job()
    inc = _incident(job, "config validation failed: missing prompt")
    filer = FakeFiler("t_card_0001")
    parked = []

    def parker(job_id, incident_id, sig):
        parked.append((job_id, incident_id, sig))
        return True

    res = iact.act_on_incident(inc, job, {}, filer=filer, parker=parker)

    assert res.acted is True
    assert res.card_id == "t_card_0001"
    assert res.parked is True
    assert len(filer.calls) == 1
    call = filer.calls[0]
    assert call["key"] == f"cron_incident:{inc['id']}"
    assert call["assignee"] == "default"
    assert call["board"] == "platform"
    assert iact.RESUME_CONDITION in call["body"]
    row = incidents.get_incident(inc["id"])
    assert row["unreachable_card_id"] == "t_card_0001"
    assert row["unreachable_card_board"] == "platform"
    assert row["parked_at"]
    assert row["resume_condition"] == iact.RESUME_CONDITION
    assert parked == [("job-1", inc["id"], iact.job_config_signature(job))]


def test_transient_failure_declines_below_threshold_and_acts_at_it(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    job = _job(failure_streak=0)
    inc = _incident(job, "request timed out after 30s")
    filer = FakeFiler()

    res = iact.act_on_incident(inc, job, {}, filer=filer, parker=lambda *a: True)
    assert res.acted is False
    assert filer.calls == []
    notice = iact.notice_text(job, res, inc["id"])
    assert "threshold" in notice and "3" in notice

    job2 = _job(failure_streak=2)
    res2 = iact.act_on_incident(inc, job2, {}, filer=filer, parker=lambda *a: True)
    assert res2.acted is True
    assert len(filer.calls) == 1


def test_a_second_act_on_the_same_incident_files_no_second_card(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    job = _job()
    inc = _incident(job, "config validation failed: missing prompt")
    filer = FakeFiler()

    first = iact.act_on_incident(inc, job, {}, filer=filer, parker=lambda *a: True)
    again = iact.act_on_incident(incidents.get_incident(inc["id"]), job, {}, filer=filer,
                                 parker=lambda *a: True)

    assert first.acted and not again.acted
    assert len(filer.calls) == 1


def test_filing_failure_records_the_error_on_the_incident_and_never_raises(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    job = _job()
    inc = _incident(job, "config validation failed: missing prompt")
    filer = FakeFiler()
    filer.fail_with = RuntimeError("board unavailable")

    res = iact.act_on_incident(inc, job, {}, filer=filer, parker=lambda *a: True)

    assert res.acted is False and "board unavailable" in (res.error or "")
    row = incidents.get_incident(inc["id"])
    assert row["unreachable_card_id"] is None
    assert "board unavailable" in row["unreachable_card_error"]


def test_closed_incident_is_not_acted_on_again(monkeypatch, tmp_path):
    """An operator acked signature is terminal: a repeat must not file a second card or park."""
    _point_db(monkeypatch, tmp_path)
    job = _job()
    inc = _incident(job, "config validation failed: missing prompt")
    assert incidents.ack_incident(inc["id"]) is True
    filer = FakeFiler()
    parks = []

    res = iact.act_on_incident(
        incidents.get_incident(inc["id"]), job, {}, filer=filer,
        parker=lambda *a: parks.append(a) or True, force=True)

    assert res.acted is False
    assert "closed by operator (acked)" in res.reason
    assert filer.calls == [] and parks == []
    assert incidents.get_incident(inc["id"])["state"] == "closed"


def test_already_acted_card_retries_the_park_when_the_prior_park_failed(monkeypatch, tmp_path):
    """A card filed on an earlier failure whose park failed is parked on the next act."""
    _point_db(monkeypatch, tmp_path)
    job = _job()
    inc = _incident(job, "config validation failed: missing prompt")
    incidents.record_unreachable_card(inc["id"], card_id="t_card_0001", board="platform",
                                      error=None)
    filer = FakeFiler()
    parks = []

    def parker(job_id, incident_id, sig):
        parks.append((job_id, incident_id, sig))
        return True

    res = iact.act_on_incident(
        incidents.get_incident(inc["id"]), job, {}, filer=filer, parker=parker)

    assert res.acted is False and res.card_id == "t_card_0001"
    assert parks and parks[0][0] == job["id"] and parks[0][1] == inc["id"]
    assert filer.calls == [], "no second card for an incident that already names its card"
    assert incidents.get_incident(inc["id"])["parked_at"]


# ── Backlog sweep: pre-existing detected rows drain, oldest first and bounded ───────────────

def test_sweep_dispatches_pre_existing_detected_incidents_oldest_first_and_bounded(
    monkeypatch, tmp_path
):
    _point_db(monkeypatch, tmp_path)
    ids = []
    for i in range(3):
        job = _job(id=f"old-{i}", name=f"old job {i}")
        inc = _incident(job, f"config validation failed: case {i}")
        _backdate(inc["id"], 120 - i * 10)  # old-2 newest
        ids.append(inc["id"])
    fresh_job = _job(id="fresh", name="fresh job")
    fresh = _incident(fresh_job, "config validation failed: fresh")
    filer = FakeFiler()

    results = iact.run_incident_sweep({"cron": {"incident_sweep_limit": 2}}, filer=filer)

    assert [r.incident_id for r in results] == [ids[0], ids[1]]  # oldest first, limit 2
    assert len(filer.calls) == 2
    assert incidents.get_incident(ids[2])["unreachable_card_id"] is None
    assert incidents.get_incident(fresh["id"])["unreachable_card_id"] is None

    # A second sweep files the remaining backlog row, not the ones already carded.
    iact.run_incident_sweep({"cron": {"incident_sweep_limit": 10}}, filer=filer)
    assert incidents.get_incident(ids[2])["unreachable_card_id"] == "t_card_0001"
    assert len(filer.calls) == 3  # ids[0], ids[1], then ids[2]; nothing refiled twice
    assert incidents.get_incident(fresh["id"])["unreachable_card_id"] is None


def test_sweep_ignores_incidents_younger_than_the_dispatch_window(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    job = _job(id="young", name="young")
    inc = _incident(job, "config validation failed: young")
    filer = FakeFiler()

    results = iact.run_incident_sweep({}, filer=filer)

    assert results == []
    assert filer.calls == []
    assert incidents.get_incident(inc["id"])["unreachable_card_id"] is None


# ── Notice (R3) ─────────────────────────────────────────────────────────────────────────────

def test_notice_names_card_board_owner_and_resume_condition_and_no_cli_remedy(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    job = _job(name="cross-markets-report", failure_streak=0)
    inc = _incident(job, "config validation failed: missing key")
    filer = FakeFiler("t_card_0009")
    res = iact.act_on_incident(inc, job, {}, filer=filer, parker=lambda *a: True)
    job["_incident_act"] = res
    job["_failure_incident_id"] = inc["id"]

    text = sched._failure_streak_nudge(job)

    assert "t_card_0009" in text
    assert "research" in text
    assert "research-stl" in text
    assert iact.RESUME_CONDITION in text
    assert "hermes cron pause" not in text
    assert "worth a review" not in text


# ── Parking and the resume condition ────────────────────────────────────────────────────────

def _real_job(name="cross-markets-report"):
    job = cron_jobs.create_job(prompt="hello", schedule="every 5m", name=name)
    return job


def test_act_parks_the_real_job_and_resumes_when_the_incident_resolves(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    with cron_jobs.use_cron_store(tmp_path):
        job = _real_job()
        inc = _incident(job, "config validation failed: missing prompt")
        res = iact.act_on_incident(inc, job, {}, filer=FakeFiler())
        assert res.parked is True
        parked = cron_jobs.get_job(job["id"])
        assert parked["state"] == "paused"
        assert parked["paused_reason"].startswith(f"cron-incident {inc['id']}: parked until")
        assert iact.parse_park_reason(parked["paused_reason"])[0] == inc["id"]

        # Parked means parked: nothing resumes it while the incident is open and config unchanged.
        assert iact.resume_parked_jobs() == []
        assert cron_jobs.get_job(job["id"])["state"] == "paused"

        incidents.set_incident_state(inc["id"], "resolved")
        assert iact.resume_parked_jobs() == [job["id"]]
        assert cron_jobs.get_job(job["id"])["state"] == "scheduled"


def test_editing_the_job_config_resumes_a_parked_job(monkeypatch, tmp_path):
    _point_db(monkeypatch, tmp_path)
    with cron_jobs.use_cron_store(tmp_path):
        job = _real_job()
        inc = _incident(job, "config validation failed: missing prompt")
        iact.act_on_incident(inc, job, {}, filer=FakeFiler())
        assert cron_jobs.get_job(job["id"])["state"] == "paused"

        cron_jobs.update_job(job["id"], {"prompt": "fixed prompt"})
        assert iact.resume_parked_jobs() == [job["id"]]
        assert cron_jobs.get_job(job["id"])["state"] == "scheduled"


# ── The real seam call (subprocess contract) ────────────────────────────────────────────────

def test_board_seam_filer_runs_the_door_and_reads_its_json(monkeypatch, tmp_path):
    stub = tmp_path / "filer.py"
    stub.write_text(
        "import json, sys\n"
        "args = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
        "print(json.dumps({'id': 't_seam_1', 'key': args['--key'], 'assignee': args['--assignee']}))\n"
    )
    filer = iact.BoardSeamFiler(str(stub))
    card = filer(title="t", body="b", key="cron_incident:x", assignee="default", board="platform")
    assert card == "t_seam_1"


def test_board_seam_filer_raises_the_door_refusal_text(tmp_path):
    stub = tmp_path / "filer.py"
    stub.write_text("import sys\nsys.stderr.write('board_file_card: refused on purpose\\n')\nsys.exit(1)\n")
    filer = iact.BoardSeamFiler(str(stub))
    try:
        filer(title="t", body="b", key="k", assignee="default", board="platform")
        assert False, "expected a refusal"
    except RuntimeError as exc:
        assert "refused on purpose" in str(exc)
