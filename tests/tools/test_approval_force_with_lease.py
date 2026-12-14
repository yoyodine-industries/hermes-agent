"""`git push --force-with-lease` is its own consent class - and only for the caller's own branch.

Carried from closed-unmerged upstream PR #136404 (ruling `keep` -> override, card t_e96a5c94);
the detector rows landed on the live line by another route and these are the proofs that the
lease key (a) is not the bare `--force` class, (b) never covers main/master/bulk, and (c) actually
clears the unattended (`-q`/cron) deny path for the own-branch form only.
"""

from unittest.mock import patch as mock_patch

import approval.gate as approval_module
import approval.context as approval_context
from approval.detection.patterns import detect_dangerous_command


class TestForceWithLeaseDetectorKey:
    def test_force_with_lease_gets_its_own_detector_key(self):
        lease_key = "git push --force-with-lease (lease-checked force push)"
        for cmd in (
            "git push --force-with-lease origin wt/card-branch",
            "git push --force-with-lease=origin/wt/card-branch origin wt/card-branch",
            "git push origin wt/card-branch --force-with-lease",
            "git push --force-with-lease origin HEAD:wt/card-branch",
        ):
            dangerous, key, desc = detect_dangerous_command(cmd)
            assert dangerous is True, cmd
            assert key == lease_key, (cmd, key)
            assert desc == lease_key, (cmd, desc)

    def test_force_with_lease_to_main_keeps_the_bare_key(self):
        bare_key = "git force push (rewrites remote history)"
        for cmd in (
            "git push --force-with-lease origin main",
            "git push --force-with-lease origin master",
            "git push origin main --force-with-lease",
            "git push --force-with-lease origin HEAD:main",
            "git push --force-with-lease origin refs/heads/master",
            "git push --force-with-lease origin +main",
            "git push --force-with-lease origin wt/card-branch:main",
            "git push --force-with-lease=main origin main",
            "git push --force-with-lease --all",
            "git push --mirror --force-with-lease",
        ):
            dangerous, key, desc = detect_dangerous_command(cmd)
            assert dangerous is True, cmd
            assert key == bare_key, (cmd, key)

    def test_lease_key_does_not_swallow_bare_force_or_short_flag(self):
        for cmd, key in (
            ("git push --force origin wt/card-branch", "git force push (rewrites remote history)"),
            ("git push -f origin wt/card-branch", "git force push short flag (rewrites remote history)"),
            ("git push --force-with-leas origin wt/card-branch", "git force push (rewrites remote history)"),
        ):
            dangerous, got, _ = detect_dangerous_command(cmd)
            assert dangerous is True, cmd
            assert got == key, (cmd, got)

    def test_force_with_lease_verdict_is_segment_bounded(self):
        for cmd in (
            "git push --force-with-lease origin wt/card-branch && git log main",
            "git push --force-with-lease origin wt/card-branch; git checkout master",
        ):
            dangerous, key, _ = detect_dangerous_command(cmd)
            assert dangerous is True, cmd
            assert key == "git push --force-with-lease (lease-checked force push)", (cmd, key)


class TestForceWithLeaseUnattendedScope:
    LEASE_KEY = "git push --force-with-lease (lease-checked force push)"

    def test_lease_key_allowlisted_clears_own_branch_and_nothing_else(self):
        own = "git push --force-with-lease origin wt/card-branch"
        with mock_patch.object(approval_module, "_permanent_approved", {self.LEASE_KEY}), \
                mock_patch.object(approval_context, "_get_single_query_approval_mode", return_value="deny"):
            assert approval_module._unattended_deny(
                own, approval_module._SINGLE_QUERY_CTX) is None, (
                "allowlisting the lease key must clear the -q deny path for the own-branch form"
            )
            for cmd, why in (
                ("git push --force-with-lease origin main", "leased push to main"),
                ("git push --force-with-lease origin master", "leased push to master"),
                ("git push --force origin wt/card-branch", "bare --force"),
                ("git push -f origin wt/card-branch", "bare -f"),
            ):
                blocked = approval_module._unattended_deny(cmd, approval_module._SINGLE_QUERY_CTX)
                assert blocked is not None and blocked.get("approved") is False, (why, blocked)
                assert blocked.get("pattern_key") != self.LEASE_KEY, (why, blocked)

    def test_without_the_allowlist_entry_the_lease_form_still_denies(self):
        with mock_patch.object(approval_module, "_permanent_approved", set()), \
                mock_patch.object(approval_context, "_get_single_query_approval_mode", return_value="deny"):
            blocked = approval_module._unattended_deny(
                "git push --force-with-lease origin wt/card-branch", approval_module._SINGLE_QUERY_CTX)
            assert blocked is not None and blocked.get("approved") is False, blocked
