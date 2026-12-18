"""Tests for cron/scheduler.py — cron session titling and the repeated-failure review nudge."""

from unittest.mock import MagicMock, patch


class TestSetCronSessionTitle:
    """Robust cron session titling: #50535/#50536/#50537."""

    def test_dedupes_on_duplicate_title(self):
        # First write collides (ValueError); helper falls back to lineage #N.
        from cron.scheduler import _set_cron_session_title
        sessions = MagicMock()
        sessions.set_title.side_effect = [ValueError("in use"), True]
        sessions.next_title_in_lineage.return_value = "Nightly Synthesis #2"
        out = _set_cron_session_title(sessions, "sess-1", "Nightly Synthesis")
        assert out == "Nightly Synthesis #2"
        sessions.next_title_in_lineage.assert_called_once_with("Nightly Synthesis")

class TestFailureStreakNudge:
    """The repeated-failure notice reports the incident ACT's statement (ruling t-5d13c2c10e)."""

    def _job(self, streak, kind="cron", name="scout", act=None):
        job = {
            "id": "j1",
            "name": name,
            "failure_streak": streak,
            "schedule": {"kind": kind},
        }
        if act is not None:
            job["_incident_act"] = act
            job["_failure_incident_id"] = "j1_abc123"
        return job

    def _act(self, *, acted=False, threshold=3, streak=1, card_id=None, error=None,
             parked=False):
        from cron.incident_act import ActResult, RESUME_CONDITION
        return ActResult(
            incident_id="j1_abc123", acted=acted, card_id=card_id, board="platform",
            owner="default", parked=parked, error=error, threshold=threshold, streak=streak,
            reason=("below threshold" if not acted else "filed card"),
            resume_condition=RESUME_CONDITION,
        )

    def test_declined_below_threshold_states_the_threshold(self):
        from cron.scheduler import _failure_streak_nudge
        with patch("cron.scheduler.load_config", return_value={}):
            text = _failure_streak_nudge(self._job(0, act=self._act(streak=1)))
            assert text and "threshold" in text and "3" in text
            assert "hermes cron pause" not in text

    def test_acted_states_card_board_owner_and_resume_condition(self):
        from cron.scheduler import _failure_streak_nudge
        act = self._act(acted=True, card_id="t_card_1", streak=3, parked=True)
        with patch("cron.scheduler.load_config", return_value={}):
            text = _failure_streak_nudge(self._job(2, act=act))
            assert "t_card_1" in text and "platform" in text and "default" in text
            assert "job parked until" in text
            assert "worth a review" not in text

    def test_oneshot_never_nudges(self):
        from cron.scheduler import _failure_streak_nudge
        with patch("cron.scheduler.load_config", return_value={}):
            assert _failure_streak_nudge(self._job(10, kind="once", act=self._act())) == ""

    def test_config_threshold_and_disable(self):
        from cron.scheduler import _failure_streak_nudge
        cfg5 = {"cron": {"failure_nudge_threshold": 5}}
        with patch("cron.scheduler.load_config", return_value=cfg5):
            assert _failure_streak_nudge(self._job(3, act=self._act(threshold=5, streak=4)))
        with patch("cron.scheduler.load_config", return_value={"cron": {"failure_nudge_threshold": 0}}):
            assert _failure_streak_nudge(self._job(50, act=self._act())) == ""

    def test_missing_act_result_is_silent_backcompat(self):
        from cron.scheduler import _failure_streak_nudge
        job = {"id": "old", "schedule": {"kind": "interval"}}  # pre-field job
        with patch("cron.scheduler.load_config", return_value={}):
            assert _failure_streak_nudge(job) == ""
