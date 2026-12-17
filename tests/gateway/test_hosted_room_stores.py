"""The hosted-room store resolution (WA-19 split-brain).

Since WA-19 the gateway imports rooms out of the root ``shared-state.db`` into its own
``state.db`` and fences the source rows. Every surface that read ``default_db_path()`` alone
therefore reported a room the gateway was actively driving as absent or ``worker: down``, and
``hermes groups send`` refused it with ``AuthorityConflictError``. These tests pin the rule the
resolution now applies, and that the three surfaces use it:

* a room the session store's gateway OWNS is served by that store, even when the standalone store
  still holds its fenced copy;
* a standalone room no gateway imported is still served by the standalone store;
* a room a view lists never disappears because the other store holds a leftover copy of it.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import hosted_room_driver as driver
from gateway import hosted_room_stores as stores
from gateway import hosted_rooms as rooms
from gateway.hosted_rooms_gateway_import import handoff_gateway_id

PROCESS = "proc-store-test"
NOW = 1_800_000_000.0
_SEATS = [
    {"handle": "stl", "member_id": "platform-stl", "profile": "platform-stl"},
    {"handle": "coder", "member_id": "platform-coder", "profile": "platform-coder"},
]


def _gw() -> str:
    """The local authority id, read live: it is what a fence and an owner claim are compared to."""
    return rooms.local_authority_gateway_id()


def _room(db_path, room_id: str = "room-shared", name: str = "Platform Team") -> None:
    rooms.create_room(db_path, room_id=room_id, name=name, members=_SEATS,
                      authority_gateway_id=_gw(), now=NOW)


def _own(store, room_id: str) -> None:
    """The owner claim a gateway writes for a room it drives."""
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT OR IGNORE INTO state_meta(key, value) VALUES (?, ?)",
                     (stores.OWNER_KEY_PREFIX + room_id, "uid:502"))


def _fence(store, room_id: str) -> None:
    """Fence a standalone row exactly as the gateway import does."""
    from gateway.hosted_room_replicas import demote_room
    state = rooms.room_state(store, room_id=room_id)
    demote_room(store, room_id=room_id,
                observed_gateway_id=state["authority_gateway_id"] + ":gateway-store",
                observed_epoch=int(state["authority_epoch"]) + 1)


@pytest.fixture()
def homes(tmp_path, monkeypatch):
    """A root home: ``state.db`` (the gateway store) beside ``shared-state.db`` (standalone)."""
    home = tmp_path / "home"
    session_store = home / "state.db"
    shared_store = home / "shared-state.db"
    home.mkdir()
    monkeypatch.setattr(rooms, "default_db_path", lambda: shared_store)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda *a, **k: home)
    return session_store, shared_store


def test_owned_session_room_wins_over_its_fenced_standalone_copy(homes):
    session_store, shared_store = homes
    _room(shared_store)
    _fence(shared_store, "room-shared")
    _room(session_store)
    _own(session_store, "room-shared")

    assert stores.served_room_ids(session_store) == {"room-shared"}
    assert stores.find_room_store("room-shared") == session_store


def test_a_standalone_room_no_gateway_imported_stays_on_the_standalone_store(homes):
    _session_store, shared_store = homes
    _room(shared_store)

    assert stores.find_room_store("room-shared") == shared_store


def test_a_handed_room_with_no_root_store_falls_back_to_its_fenced_copy(homes):
    """Nothing serves it: the fenced copy is what is left, and a write there refuses loudly."""
    _session_store, shared_store = homes
    _room(shared_store)
    _fence(shared_store, "room-shared")

    assert stores.find_room_store("room-shared") == shared_store


def test_unknown_room_resolves_to_no_store(homes):
    _session_store, shared_store = homes
    _room(shared_store)

    assert stores.find_room_store("room-absent") is None


def test_merged_rooms_unions_both_stores_and_hides_handed_leftovers(homes):
    session_store, shared_store = homes
    _room(session_store, room_id="room-owned", name="Owned")
    _own(session_store, "room-owned")
    _room(shared_store, room_id="room-local", name="Local")
    _room(shared_store, room_id="room-handed", name="Handed")
    _fence(shared_store, "room-handed")
    # an unclaimed leftover copy of a room the gateway owns must not appear twice
    _room(shared_store, room_id="room-owned", name="Owned")

    merged = stores.merged_rooms()
    ids = [str(room["room_id"]) for _store, room in merged]

    assert sorted(ids) == ["room-local", "room-owned"]
    assert {store for store, _room_row in merged} == {session_store, shared_store}


def test_merged_rooms_skips_a_session_room_the_gateway_never_claimed(homes):
    """The import copies rows before it claims them: an unclaimed copy has no driver, so a
    listing that showed it would advertise a room nothing runs."""
    session_store, web_shared = homes
    _room(session_store, room_id="room-imported")

    assert stores.merged_rooms() == []


# --- the ``hermes groups`` CLI on a gateway-owned room -------------------------------------


def _cli(*argv: str) -> int:
    from hermes_cli.subcommands.groups import build_groups_parser

    parser = argparse.ArgumentParser()
    build_groups_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["groups", *argv])
    return int(args.func(args))


@pytest.fixture()
def no_gateway(monkeypatch):
    """No gateway serves the home: the CLI runs the verb itself (the pre-existing path)."""
    from hermes_cli.subcommands import groups as cli_groups
    monkeypatch.setattr(cli_groups, "_owner", lambda: None)


def test_cli_state_reads_a_gateway_owned_room(homes, no_gateway, capsys):
    session_store, _shared = homes
    _room(session_store, room_id="rmxa1ggbn-vzotz", name="Platform Strategy Group Chat")
    _own(session_store, "rmxa1ggbn-vzotz")

    assert _cli("state", "rmxa1ggbn-vzotz", "--json") == 0
    room = json.loads(capsys.readouterr().out)["room"]
    assert room["room_id"] == "rmxa1ggbn-vzotz"
    assert room["name"] == "Platform Strategy Group Chat"


def test_cli_send_writes_to_the_gateway_store_not_the_fenced_copy(homes, no_gateway, capsys):
    session_store, shared_store = homes
    _room(shared_store, room_id="rmxa1ggbn-vzotz")
    _fence(shared_store, "rmxa1ggbn-vzotz")
    _room(session_store, room_id="rmxa1ggbn-vzotz")
    _own(session_store, "rmxa1ggbn-vzotz")

    assert _cli("send", "rmxa1ggbn-vzotz", "hello room", "--json") == 0
    event = json.loads(capsys.readouterr().out)["event"]
    assert event["seq"] == 1
    page = rooms.read_events(session_store, room_id="rmxa1ggbn-vzotz")
    assert [e["kind"] for e in page["events"]] == ["message.user"]


def test_cli_list_shows_rooms_from_both_stores(homes, no_gateway, capsys):
    session_store, shared_store = homes
    _room(session_store, room_id="room-owned", name="Owned")
    _own(session_store, "room-owned")
    _room(shared_store, room_id="room-local", name="Local")

    assert _cli("list", "--json") == 0
    listed = json.loads(capsys.readouterr().out)
    assert sorted(room["room_id"] for room in listed["rooms"]) == ["room-local", "room-owned"]


def test_cli_create_forwards_to_the_owning_gateway(monkeypatch, capsys):
    """With a gateway serving the home, the CLI is a client of the owner: the owner claims the
    room and wakes its driver, so the CLI can never create a row the gateway will not run."""
    from hermes_cli.subcommands import groups as cli_groups

    calls = []

    def fake_forward(home, endpoint, method, params):
        calls.append((method, params))
        return {"room": {"room_id": params["room_id"], "name": params["name"],
                         "members": params["members"]}}

    monkeypatch.setattr(cli_groups, "_owner", lambda: (Path("/root-home"), object()))
    monkeypatch.setattr("tui_gateway.owner_forward.forward_rpc", fake_forward)

    assert _cli("create", "--name", "Platform Team", "--room-id", "room-new",
                "--member", "platform-stl:stl", "--member", "platform-coder:coder") == 0
    assert [method for method, _params in calls] == ["groups.create"]
    assert calls[0][1]["room_id"] == "room-new"


def test_cli_db_override_never_forwards(monkeypatch, homes, capsys):
    """``--db`` names a store, not a gateway: the local path must stay available (and unchanged)."""
    from hermes_cli.subcommands import groups as cli_groups

    def boom(*_a, **_k):
        raise AssertionError("--db must never forward to a gateway")

    monkeypatch.setattr(cli_groups, "_owner", lambda: (Path("/root-home"), object()))
    monkeypatch.setattr("tui_gateway.owner_forward.forward_rpc", boom)

    _session_store, shared_store = homes
    for profile in ("alpha", "beta"):
        home = shared_store.parent / "profiles" / profile
        home.mkdir(parents=True)
        (home / "config.yaml").write_text("profile: {}\n", encoding="utf-8")

    assert _cli("create", "--db", str(shared_store), "--name", "Platform Team",
                "--room-id", "room-1",
                "--member", "alpha:alpha-bot", "--member", "beta:beta-bot") == 0
    assert rooms.list_rooms(shared_store)


# --- ``GET /api/rooms`` on a gateway-owned room --------------------------------------------


def test_api_listing_reads_leases_from_the_serving_store(homes):
    from gateway.platforms.api_server_rooms import _rooms_payload

    session_store, shared_store = homes
    _room(shared_store, room_id="room-owned", name="Platform Team")
    _fence(shared_store, "room-owned")
    _room(session_store, room_id="room-owned", name="Platform Team")
    _own(session_store, "room-owned")
    driver.acquire_lease(session_store, room_id="room-owned", gateway_id=_gw(),
                         authority_epoch=1, process_generation=PROCESS, ttl_seconds=30,
                         clock=lambda: 1e12 - 3)

    body = _rooms_payload(limit=50, offset=0)

    assert [room["room_id"] for room in body["data"]] == ["room-owned"]
    [room] = body["data"]
    assert room["worker"] == "live" and room["worker_live"] is True
    assert room["lease_age_s"] < 60
    assert body["has_more"] is False


# --- a multiplex install: the seat's HERMES_HOME is NOT where the rooms live ------------------


def test_a_multiplex_secondary_home_still_sees_the_root_gateways_rooms(homes, monkeypatch):
    """A bot seat runs with ``HERMES_HOME=~/.hermes/profiles/<seat>``. The rooms are owned by the
    ROOT home's gateway, so reading the seat's own ``state.db`` alone found 0 of 5 rooms."""
    session_store, shared_store = homes
    _room(session_store, room_id="rmxa1ggbn-vzotz", name="Platform Strategy Group Chat")
    _own(session_store, "rmxa1ggbn-vzotz")
    seat = shared_store.parent / "profiles" / "platform-stl"
    seat.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda *a, **k: seat)

    assert stores.find_room_store("rmxa1ggbn-vzotz") == session_store
    assert [str(room["room_id"]) for _store, room in stores.merged_rooms()] == ["rmxa1ggbn-vzotz"]


def test_cli_forwards_a_multiplex_secondary_through_the_control_home(homes, monkeypatch, capsys):
    """The secondary's own endpoint refuses every room call with ``permission_denied``; the call
    must go to the control (root) home, which answers for the rooms it owns."""
    session_store, shared_store = homes
    _room(session_store, room_id="rmxa1ggbn-vzotz", name="Platform Strategy Group Chat")
    _own(session_store, "rmxa1ggbn-vzotz")
    root_home = shared_store.parent
    seat = root_home / "profiles" / "platform-stl"
    seat.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda *a, **k: seat)

    def fake_discover(home, timeout=2.0):
        home = Path(home)
        if home == seat:
            return SimpleNamespace(state="ready", endpoint=SimpleNamespace(control_home=str(root_home)))
        if home == root_home:
            return SimpleNamespace(state="ready", endpoint=SimpleNamespace(control_home=None))
        return SimpleNamespace(state="absent", endpoint=None)

    calls = []

    def fake_forward(home, endpoint, method, params):
        calls.append((Path(home), method, params))
        return {"room": {"room_id": params.get("room_id"), "name": "Platform Strategy Group Chat",
                         "authority_gateway_id": "gw", "members": []}}

    from hermes_cli.subcommands import groups as cli_groups
    monkeypatch.setattr(cli_groups, "_owner", cli_groups._owner)  # keep the real control-home logic
    monkeypatch.setattr("hermes_cli.gateway_runtime.discover_gateway_endpoint", fake_discover)
    monkeypatch.setattr("tui_gateway.owner_forward.forward_rpc", fake_forward)

    assert _cli("state", "rmxa1ggbn-vzotz", "--json") == 0
    assert calls and calls[0][0] == root_home, calls
    assert calls[0][1] == "groups.state"


def test_cli_never_forwards_a_room_only_the_standalone_store_holds(homes, monkeypatch, capsys):
    """A live gateway refuses ``groups.*`` on a room it never imported (measured:
    ``permission_denied`` on ``room-platform-strategy``), so that verb must run locally."""
    _session_store, shared_store = homes
    _room(shared_store, room_id="room-platform-strategy", name="Platform Strategy")

    from hermes_cli.subcommands import groups as cli_groups

    monkeypatch.setattr(cli_groups, "_owner", lambda: (Path("/root-home"), object()))

    def boom(*_a, **_k):
        raise AssertionError("a standalone-only room must never be forwarded to the gateway")

    monkeypatch.setattr("tui_gateway.owner_forward.forward_rpc", boom)

    assert _cli("state", "room-platform-strategy", "--json") == 0
    assert json.loads(capsys.readouterr().out)["room"]["room_id"] == "room-platform-strategy"
