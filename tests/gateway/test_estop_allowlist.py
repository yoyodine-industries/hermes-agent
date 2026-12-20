"""ESTOP gateway turn gate — a SCOPED lockdown admits the lanes it names.

Card t-00e085de5e (measured live 2026-12-14): a scoped lockdown naming
``lanes=[default, platform-coder, platform-stl]`` blocked `default`, `platform-stl` and
`platform-coder` on every gateway turn while its own notice said "those lanes keep working".
The gate called ``estop.paused_reply()`` unconditionally and never asked ``is_allowed`` or
``work_admitted``.

These tests pin the BEHAVIOUR of the real ``GatewayRunner._hm_estop_gate`` against a real
temp HERMES_HOME and a real armed hold registry: allowlisted lanes and allowlisted user ids
are SERVED, everyone else gets the scoped notice, and a legacy total hold still refuses.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent import estop

OPERATOR = "operator-uid-7"
PEER = "bot-peer-1"
SCOPED_LANES = ["default", "platform-coder", "platform-stl"]


def _stamp(delta_seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).isoformat()


@pytest.fixture(autouse=True)
def operator_context(monkeypatch):
    """Arm as the operator from a non-worker venue (see tests/cron/test_estop_lockdown.py)."""
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv(DELEGATED_CHILD_ENV_MARKER, raising=False)
    monkeypatch.setenv("HERMES_ESTOP_ACTOR", "operator")
    monkeypatch.setattr(estop, "_stdin_is_tty", lambda: True)


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Point HERMES_HOME at a temp dir and reset estop module log state."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "nobody")
    estop._logged_components.clear()
    estop._expired_logged.clear()
    return home


class _FakeSource:
    platform = None
    chat_id = "c1"
    user_name = "user"
    chat_type = "dm"

    def __init__(self, user_id=None, profile=None):
        self.user_id = user_id
        self.profile = profile


class _FakeEvent:
    internal = False
    text = "hello"
    user_id = None

    def __init__(self, source):
        self.source = source


def _gate(user_id=None, profile=None):
    """The real gate on a bare runner: notice str when the turn is REFUSED, None when served."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    source = _FakeSource(user_id=user_id, profile=profile)
    return runner._hm_estop_gate(_FakeEvent(source), source, is_internal=False)


def _arm_scoped(**allow):
    allow.setdefault("profiles", list(SCOPED_LANES))
    return estop.acquire(
        owner="ops-head", mode=estop.MODE_LOCKDOWN, reason="hermes-update window", allow=allow,
    )


def test_scoped_lockdown_admits_every_named_lane(hermes_home):
    """The measured outage: a lockdown naming three lanes blocked all three on every turn."""
    _arm_scoped()

    for lane in SCOPED_LANES:
        assert _gate(user_id=PEER, profile=lane) is None, f"named lane {lane} must be served"


def test_scoped_lockdown_refuses_an_unnamed_lane_with_its_scope(hermes_home):
    """A lane outside the lockdown gets the notice, which names the admitted lanes."""
    _arm_scoped()

    notice = _gate(user_id=PEER, profile="research-stl")
    assert notice is not None
    assert "hermes-update window" in notice
    assert "research-stl" not in notice
    assert "default" in notice


def test_scoped_lockdown_admits_the_default_lane_when_no_profile_is_stated(hermes_home):
    """A default-home runner resolves the lane to 'default', which the lockdown names."""
    _arm_scoped()

    assert _gate(user_id=PEER, profile=None) is None


def test_operator_identity_is_served_while_a_peer_is_refused(hermes_home):
    """`--allow-user <uid>` admits that authenticated identity while a peer is still refused."""
    _arm_scoped(user_ids=[OPERATOR])

    assert _gate(user_id=OPERATOR, profile="research-stl") is None
    assert _gate(user_id=PEER, profile="research-stl") is not None


def test_allowlist_matches_identity_not_profile_when_both_are_present(hermes_home):
    """Identity is primary: an allowlisted id passes even on an unlisted (or absent) profile."""
    estop.engage(mode=estop.MODE_LOCKDOWN, allow={"user_ids": [OPERATOR]}, reason="window")

    assert _gate(user_id=OPERATOR, profile="some-other-profile") is None
    assert _gate(user_id=PEER, profile="platform-coder") is not None


def test_profile_key_is_the_secondary_fallback_for_a_lane(hermes_home):
    """A maintenance lane can be admitted by profile when its user id is not the operator's."""
    estop.engage(mode=estop.MODE_LOCKDOWN, allow={"profiles": ["platform-stl"]}, reason="window")

    assert _gate(user_id=PEER, profile="platform-stl") is None
    assert _gate(user_id=PEER, profile="research-coder") is not None


def test_missing_allowlist_admits_nobody(hermes_home):
    """Default must stay fail-closed: a lockdown naming no lane holds every turn, operator included."""
    estop.engage(reason="plain pause", mode=estop.MODE_LOCKDOWN)

    assert _gate(user_id=OPERATOR) is not None


def test_legacy_total_hold_refuses_a_non_allowlisted_turn(hermes_home):
    """A pre-ruling total body still reads as TOTAL and blocks a non-allowlisted turn."""
    body = {"reason": "legacy halt", "engaged_at": "2026-12-14T00:00:00+00:00"}
    estop.sentinel_path().write_text(json.dumps(body) + "\n", encoding="utf-8")

    notice = _gate(user_id=PEER, profile="default")
    assert notice is not None
    assert "LEGACY fleet-wide halt" in notice
    assert _gate(user_id=OPERATOR, profile="default") is not None, "no allowlist admits nobody"


def test_allowlist_ids_are_compared_as_strings(hermes_home):
    """A numeric id from config and a string id from the platform are the same identity."""
    _arm_scoped(profiles=["some-other-lane"], user_ids=[424242])

    assert _gate(user_id="424242", profile="research-stl") is None


def test_expired_deadman_serves_every_turn(hermes_home):
    """Past expires_at the pause is gone, so the gate stops refusing — the fleet wakes itself."""
    estop.engage(reason="window", mode=estop.MODE_LOCKDOWN, allow={"user_ids": [OPERATOR]})
    (hermes_home / "ESTOP").write_text(
        json.dumps({"reason": "window", "expires_at": _stamp(-60), "allow": {"user_ids": [OPERATOR]}}),
        encoding="utf-8")

    assert estop.is_engaged() is False
    assert _gate(user_id=PEER) is None


def test_no_sentinel_means_no_gate(hermes_home):
    assert _gate(user_id=PEER, profile="research-stl") is None
