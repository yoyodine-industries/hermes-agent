"""The auto-decompose budget must not follow a fixed board order.

``auto_decompose_tick`` spends ONE host-wide ``auto_decompose_per_tick``
allowance across every board it visits. With a fixed board order the first board
holding triage work spends that allowance on every tick, so a board later in the
list is decomposed only once the earlier board's triage queue drains — until
then it reads as idle rather than starved (no refusal, no log line).

The tick now rotates which board is offered the budget first. Nothing else
moves: the cap is still host-wide and unchanged, every board is still visited
(one with no triage work is a step in the loop, not a skip), and the spawn-side
``rotation_cursor`` (``board_visit_order``) keeps its own cadence.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from gateway import kanban_watchers_dispatcher as kwd
from hermes_cli import kanban_db as kb


def _dispatcher():
    settings = kwd._DispatcherSettings(60.0, None, None, 2, 0, True, None, None)
    return kwd._KanbanDispatcher(SimpleNamespace(DEFAULT_BOARD="default"), settings)


@pytest.fixture
def install(monkeypatch, tmp_path):
    """Install ``slugs`` as the dispatcher's boards, each with its triage ids.

    Returns a ``picked`` list: the triage ids the decomposer was actually asked
    to decompose, in order, across every tick.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)

    def _install(slugs, triage):
        for slug in slugs:
            kb.create_board(slug)
        kb.set_current_board(slugs[0])
        monkeypatch.setattr(kwd, "_board_slugs", lambda _kb: list(slugs))

        queue = {slug: list(ids) for slug, ids in triage.items()}
        picked: list[str] = []

        def list_triage_ids():
            # The decomposer resolves the board itself; the tick pins it per board.
            return list(queue.get(kb.get_current_board(), []))

        def decompose_task(task_id, author=None):
            picked.append(task_id)
            board = kb.get_current_board()
            if task_id in queue.get(board, []):
                queue[board].remove(task_id)
            return SimpleNamespace(ok=True, fanout=False, child_ids=None, reason=None)

        fake = SimpleNamespace(list_triage_ids=list_triage_ids, decompose_task=decompose_task)
        monkeypatch.setitem(sys.modules, "hermes_cli.kanban_decompose", fake)
        import hermes_cli

        monkeypatch.setattr(hermes_cli, "kanban_decompose", fake, raising=False)
        return picked

    return _install


def test_board_later_in_the_list_is_decomposed_within_one_rotation_cycle(install):
    """``zzz`` sits after ``aaa`` and gets its turn on the SECOND tick, not after ``aaa`` drains.

    Fixed order: tick 1 and tick 2 both spend the single-slot budget on ``aaa``
    (``aaa-0`` then ``aaa-1``) while ``zzz-0`` waits for a board ahead of it to
    empty. Rotated: tick 2 offers ``zzz`` the head of the budget.
    """
    picked = install(
        ["aaa", "zzz"],
        {"aaa": ["aaa-0", "aaa-1", "aaa-2"], "zzz": ["zzz-0"]},
    )
    dispatcher = _dispatcher()

    assert dispatcher.auto_decompose_tick(1) == 1
    assert picked == ["aaa-0"]

    assert dispatcher.auto_decompose_tick(1) == 1
    assert picked == ["aaa-0", "zzz-0"]


def test_the_earlier_board_is_not_starved_after_its_turn_passes(install):
    """Rotation is not a hand-off: ``aaa`` takes the budget again on tick 3.

    Fairness here is turn-taking over the SAME shared allowance, so the earlier
    board must keep being served — a rotation that gave the head permanently to
    the last board would trade one starvation for another.
    """
    picked = install(
        ["aaa", "zzz"],
        {"aaa": ["aaa-0", "aaa-1", "aaa-2"], "zzz": ["zzz-0"]},
    )
    dispatcher = _dispatcher()

    for _ in range(3):
        dispatcher.auto_decompose_tick(1)

    assert picked == ["aaa-0", "zzz-0", "aaa-1"]


def test_the_cap_stays_host_wide_and_every_board_is_still_visited(install):
    """A cap of 2 is two decompositions for the HOST, never two per board.

    Both boards hold work; over two ticks each board gets a turn at the budget,
    and no tick exceeds the cap.
    """
    picked = install(
        ["aaa", "zzz"],
        {"aaa": ["aaa-0", "aaa-1"], "zzz": ["zzz-0", "zzz-1"]},
    )
    dispatcher = _dispatcher()

    assert dispatcher.auto_decompose_tick(2) == 2
    assert picked == ["aaa-0", "aaa-1"]

    assert dispatcher.auto_decompose_tick(2) == 2
    assert picked == ["aaa-0", "aaa-1", "zzz-0", "zzz-1"]


def test_a_single_board_host_keeps_its_order_untouched(install):
    """The one-board host — the overwhelming majority — is byte-identical in behaviour."""
    picked = install(["solo"], {"solo": ["s-0", "s-1", "s-2"]})
    dispatcher = _dispatcher()

    for _ in range(3):
        dispatcher.auto_decompose_tick(1)

    assert picked == ["s-0", "s-1", "s-2"]
    assert dispatcher.decompose_rotation_cursor == 0


def test_decompose_rotation_does_not_advance_the_spawn_cursor(install):
    """The decompose cursor is SEPARATE: both ticks run once per gateway tick.

    Sharing ``rotation_cursor`` would advance the spawn tie-break twice per tick
    and perturb an ordering the spawn-budget tests pin.
    """
    install(["aaa", "zzz"], {"aaa": ["aaa-0"], "zzz": ["zzz-0"]})
    dispatcher = _dispatcher()

    dispatcher.auto_decompose_tick(1)
    dispatcher.auto_decompose_tick(1)

    assert dispatcher.rotation_cursor == 0
    assert dispatcher.decompose_rotation_cursor == 2
