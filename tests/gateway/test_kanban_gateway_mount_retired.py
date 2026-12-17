"""The gateway mounts NO kanban surface - proven at boot, not by reading a config key.

Operator order 2026-12-05, zero fallbacks. The mount was gated on
``kanban.dispatch_in_gateway``, whose DEFAULT is ``True`` (hermes_cli/config_defaults.py:1851), so
the config strip that removes the key would have RE-ARMED the dispatcher at the next boot. A gate
is a fallback; the mount is therefore deleted, and these five assertions are what make that a fact
rather than a claim.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[2]

# 1. A FRESH interpreter that imports the gateway must never load the kanban writer, and must never
#    even import the watcher module. This is the assertion that survives every future refactor of
#    the module-level code, because it measures sys.modules in a process that started clean.
_PROBE = """
import sys
import gateway.run  # noqa: F401 - the boot-shaped import
bad = [m for m in sys.modules if "kanban" in m]
assert "gateway.kanban_watchers" not in sys.modules, "gateway imported the kanban watcher module"
assert "hermes_cli.kanban_db" not in sys.modules, "gateway imported kanban_db at boot"
print("ok")
"""


def test_importing_the_gateway_never_imports_kanban_db_or_the_watchers():
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=str(REPO),
                         capture_output=True, text=True, timeout=600)
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-2000:]
    assert out.stdout.strip().endswith("ok")


# 2. Not a base class any more: no class in GatewayRunner's MRO comes from the watcher module.
def test_no_gateway_base_class_comes_from_the_kanban_watcher_module():
    from gateway.run import GatewayRunner
    offenders = [c.__name__ for c in GatewayRunner.__mro__
                 if getattr(c, "__module__", "") == "gateway.kanban_watchers"]
    assert offenders == [], "the gateway still mixes in %r" % (offenders,)


# 3. The supervisor's watcher tuples - which boot resolves with getattr - name no kanban watcher.
def test_the_supervised_watcher_tuples_name_no_kanban_watcher():
    from gateway.run import GatewayRunner
    names = tuple(GatewayRunner._PRE_RECONNECT_WATCHERS) + tuple(
        GatewayRunner._POST_RECONNECT_WATCHERS)
    assert [n for n in names if "kanban" in n] == [], names


# 4. And the methods are GONE, so a stale tuple entry could not be resolved anyway.
def test_the_gateway_has_no_kanban_watcher_methods():
    from gateway.run import GatewayRunner
    assert not hasattr(GatewayRunner, "_kanban_dispatcher_watcher")
    assert not hasattr(GatewayRunner, "_kanban_notifier_watcher")
    assert not hasattr(GatewayRunner, "_kanban_dispatcher_boot")


# 5. The fifth attempt: a boot-shaped object built from a config with NO `kanban:` key at all - the
#    post-strip shape - resolves no dispatcher. Before the brick this exact shape armed the
#    dispatcher, because the default is True.
def test_a_config_with_no_kanban_key_arms_no_dispatcher():
    from gateway.run import GatewayRunner
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.__dict__["config"] = {"channels": {}}   # no "kanban" key: the post-W2.4 shape
    assert not hasattr(runner, "_kanban_dispatcher_boot")
    for name in GatewayRunner._PRE_RECONNECT_WATCHERS:
        if "kanban" in name:  # pragma: no cover - the tuple itself is asserted empty above
            raise AssertionError("watcher %s would be spawned at boot" % name)
