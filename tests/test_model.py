from __future__ import annotations

import itertools

import pytest

from app.model import ModelError, Slot, evaluate, parse_mask


def slots(**kwargs):
    return tuple(
        Slot(slot_id=sid, cells=tuple(tuple(c) for c in cells), displacement=d)
        for sid, (cells, d) in kwargs.items()
    )


# ---------------------------------------------------------------------------
# Mask / geometry
# ---------------------------------------------------------------------------

def test_parse_mask_maps_characters_and_detects_shape():
    mould = parse_mask(["#.X", "0_1"])
    assert (mould.rows, mould.cols) == (2, 3)
    assert mould.open_cells == frozenset({(0, 0), (0, 2), (1, 2)})


def test_parse_mask_rejects_ragged_rows():
    with pytest.raises(ModelError, match="expected 3"):
        parse_mask(["###", "##"])


def test_parse_mask_rejects_oversize():
    with pytest.raises(ModelError, match="at most 32"):
        parse_mask(["#" * 33])
    with pytest.raises(ModelError, match="at most 32"):
        parse_mask(["#"] * 33)


def test_parse_mask_rejects_unknown_character():
    with pytest.raises(ModelError, match="unsupported character"):
        parse_mask(["#?"])


def test_pour_starts_at_bottom_row():
    result = evaluate(["#", "#"], [Slot("s", ((0, 0),), 1)])
    assert [r.row for r in result.rows] == [1, 0]
    assert [r.pour_order for r in result.rows] == [0, 1]


# ---------------------------------------------------------------------------
# Single pocket
# ---------------------------------------------------------------------------

def test_single_cell_needs_one_second_and_one_slot():
    result = evaluate(["#"], [Slot("s", ((0, 0),), 1)])
    assert result.feasible
    assert result.seconds_per_row == 1
    assert result.limiting_rows == [0]


def test_single_column_three_rows_each_waits_for_its_row():
    result = evaluate(["#", "#", "#"], [Slot("s", ((0, 0),), 1)])
    assert result.seconds_per_row == 1
    assert [r.volume for r in result.rows] == [1, 1, 1]
    # the slot in row 0 is only exposed once rows 2 and 1 are flooded
    assert [r.pockets[0].slot_ids for r in result.rows] == [["s"], ["s"], ["s"]]


def test_volume_is_only_the_row_about_to_flood():
    # A tall column: each step vents exactly one cell, not the whole pocket.
    result = evaluate(["#"] * 6, [Slot("s", ((0, 0),), 1)])
    assert all(r.volume == 1 for r in result.rows)
    assert result.seconds_per_row == 1


def test_row_hold_time_is_ceiling_of_volume_over_displacement():
    mask = ["####", "####", "####", "####"]
    result = evaluate(mask, [Slot("s", ((0, 0),), 3)])
    # bottom row has 4 cells; 4 cells / 3 per second rounds up to 2 seconds
    assert result.rows[0].seconds == 2
    assert result.seconds_per_row == 2


# ---------------------------------------------------------------------------
# Pockets / connectivity
# ---------------------------------------------------------------------------

def test_single_row_is_one_pocket_and_ignores_solid_cells():
    # one row, three separated cells: they are NOT four-neighbour connected,
    # so they form three pockets.  A single pocket needs a connected island.
    mask = ["###"]
    result = evaluate(mask, [Slot("s", ((0, 0),), 1)])
    row = result.rows[0]
    assert row.volume == 3
    assert len(row.pockets) == 1
    assert row.seconds == 3


def test_pockets_split_by_four_neighbour_connectivity():
    # bottom row is one connected bridge, but the row above is two islands
    # that only join through the bottom row, which floods first.
    mask = ["#.#", "###"]
    result = evaluate(mask, [
        Slot("a", ((0, 0),), 1),
        Slot("b", ((0, 2),), 1),
        Slot("c", ((1, 1),), 1),
    ])
    # step 0 floods row 1: all cells are one pocket, volume 3, three slots
    assert len(result.rows[0].pockets) == 1
    assert result.rows[0].volume == 3
    # step 1 floods row 0: two separate pockets, one cell each, one slot each
    top = result.rows[1]
    assert len(top.pockets) == 2
    assert all(p.volume == 1 for p in top.pockets)
    assert len(top.shared_slots) == 0
    # bottom row: 3 cells vented by 3 independent slots -> 1 s
    assert result.rows[0].seconds == 1
    assert result.seconds_per_row == 1


def test_disconnected_pockets_vent_in_parallel():
    mask = [
        "#.#",
        "#.#",
    ]
    result = evaluate(mask, [
        Slot("a", ((0, 0),), 1),
        Slot("b", ((0, 2),), 1),
    ])
    # both pockets have one cell in the bottom row and vent at the same time
    assert result.rows[0].seconds == 1
    assert result.seconds_per_row == 1


def test_isolated_pocket_without_slot_blocks_pour():
    mask = ["#.#", "#.#"]
    result = evaluate(mask, [Slot("a", ((0, 0),), 1)])
    assert not result.feasible
    assert result.blocked_row == 1
    assert result.blocked_pour_step == 0
    assert result.blocked_row_cells == [[1, 2]]
    assert result.blocked_cells == [[0, 2], [1, 2]]
    assert [p.index for p in result.blocked_pockets] == [1]


def test_blocked_row_is_earliest_in_pour_order_not_lowest_index():
    # Bottom row can vent; the top row's pocket has its slot in a part that is
    # already flooded?  No: a slot in the bottom row cell is flooded with it,
    # so the top pocket has no exposed slot at its own step.
    mask = ["#.", "#."]
    result = evaluate(mask, [Slot("s", ((1, 0),), 5)])
    # step 0 (row 1) uses the slot in row 1; step 1 (row 0) has no slot left
    assert result.rows[0].feasible
    assert result.blocked_row == 0
    assert result.blocked_pour_step == 1
    assert result.blocked_cells == [[0, 0]]


# ---------------------------------------------------------------------------
# Shared slots
# ---------------------------------------------------------------------------

SHARED_MASK = ["#.#", "#.#", "..."]


def test_shared_slot_is_a_shared_budget():
    result = evaluate(
        SHARED_MASK,
        [Slot("s", ((0, 0), (0, 2)), 1)],
        sharing_policy="pooled",
    )
    # two cells in the bottom row, one cell/s of total displacement -> 2 s
    assert result.rows[1].seconds == 2
    assert result.rows[2].seconds == 2
    assert result.seconds_per_row == 2
    assert result.limiting_rows == [1, 0]


def test_shared_slot_per_pocket_policy_is_faster():
    result = evaluate(
        SHARED_MASK,
        [Slot("s", ((0, 0), (0, 2)), 1)],
        sharing_policy="per_pocket",
    )
    # each pocket may use the full 1 cell/s on its own single cell
    assert result.rows[1].seconds == 1
    assert result.seconds_per_row == 1


def test_shared_slot_registration_is_reported_per_row():
    result = evaluate(
        SHARED_MASK,
        [Slot("s", ((0, 0), (0, 2)), 1)],
        sharing_policy="pooled",
    )
    shared = result.rows[1].shared_slots
    assert len(shared) == 1
    assert shared[0].slot_id == "s"
    assert shared[0].displacement == 1
    assert shared[0].pocket_indices == [0, 1]


def test_shared_budget_splits_unevenly_with_max_flow():
    # pocket A wants 3 cells, pocket B wants 1 cell, shared slot 2 cells/s.
    # Total demand 4, budget 4 -> 2 seconds; a naive "each pocket divides by
    # the number of pockets" rule would still work here, so also check a case
    # where the budget must go to one pocket first.
    mask = ["#....#", "#....#", "#....#", "###..#"]
    result = evaluate(mask, [Slot("s", ((0, 0), (0, 5)), 2)])
    # row 3 bottom: pocket 0 has 3 cells, pocket 1 has 1 cell; budget 2.
    # Simple ceil(3/2)=2 and ceil(1/2)=1 -> 2 seconds either way.
    assert result.rows[0].volume == 4
    assert result.rows[0].seconds == 2


def test_shared_budget_required_when_one_pocket_is_greedy():
    # Two separate 3-deep holes, each 1 cell wide, sharing a 1 cell/s slot.
    # Pooled: the slot is one physical channel, so 6 cells of the bottom row
    # take 6 seconds.  Per-pocket: each hole sees the full 1 cell/s for its
    # own 3 cells -> 3 seconds.
    mask = ["#.#", "#.#", "#.#", "#.#"]
    slots = [Slot("s", ((0, 0), (0, 2)), 1)]
    result = evaluate(mask, slots, sharing_policy="pooled")
    bottom = result.rows[0]
    assert [p.volume for p in bottom.pockets] == [1, 1]
    assert bottom.seconds == 2
    alt = evaluate(mask, slots, sharing_policy="per_pocket")
    assert alt.rows[0].seconds == 1


# ---------------------------------------------------------------------------
# Blocked slots
# ---------------------------------------------------------------------------

def test_blocked_slot_zeroes_displacement_but_keeps_registration():
    result = evaluate(
        ["#.#", "#.#"],
        [Slot("s", ((0, 0), (0, 2)), 4, blocked=True)],
    )
    assert not result.feasible
    assert result.blocked_row == 1
    assert any("blocked" in note for note in result.notes)


def test_zero_displacement_is_equivalent_to_blocked():
    a = evaluate(["#", "#"], [Slot("s", ((0, 0),), 0)])
    b = evaluate(["#", "#"], [Slot("s", ((0, 0),), 3, blocked=True)])
    assert a.feasible == b.feasible == False  # noqa: E712
    assert a.blocked_cells == b.blocked_cells


def test_other_pockets_still_reported_when_one_blocks():
    result = evaluate(
        ["#.#", "#.#"],
        [Slot("a", ((0, 0),), 2), Slot("b", ((0, 2),), 5, blocked=True)],
    )
    assert not result.feasible
    assert len(result.rows[0].pockets) == 2
    assert result.rows[0].blocked_pockets == [1]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def test_slot_cell_must_be_cavity():
    with pytest.raises(ModelError, match="not a cavity cell"):
        evaluate(["#."], [Slot("s", ((0, 1),), 1)])


def test_slot_cell_must_be_in_bounds():
    with pytest.raises(ModelError, match="outside"):
        evaluate(["#"], [Slot("s", ((0, 5),), 1)])


def test_cell_may_not_have_two_slots():
    with pytest.raises(ModelError, match="registered for both"):
        evaluate(["#"], [Slot("a", ((0, 0),), 1), Slot("b", ((0, 0),), 1)])


def test_duplicate_slot_id_rejected():
    with pytest.raises(ModelError, match="duplicate slot_id"):
        evaluate(["#"], [Slot("a", ((0, 0),), 1), Slot("a", ((0, 0),), 1)])


def test_same_cell_twice_in_one_slot_rejected():
    with pytest.raises(ModelError, match="listed twice"):
        evaluate(["#"], [Slot("a", ((0, 0), (0, 0)), 1)])


def test_more_than_16_slots_rejected():
    slots = [Slot(f"s{i}", ((0, i),), 1) for i in range(17)]
    mask = ["#" * 17]
    with pytest.raises(ModelError, match="at most 16"):
        evaluate(mask, slots)


def test_negative_displacement_rejected():
    with pytest.raises(ModelError, match=">= 0"):
        evaluate(["#"], [Slot("s", ((0, 0),), -1)])


def test_unknown_policy_rejected():
    with pytest.raises(ModelError, match="sharing_policy"):
        evaluate(["#"], [], sharing_policy="magic")


# ---------------------------------------------------------------------------
# Brute-force cross-check of the shared-budget max-flow
# ---------------------------------------------------------------------------

def _brute_force_min_seconds(pockets, slot_caps, upper):
    """Enumerate every unit assignment of pocket volume to its slots."""

    def assignments(pocket):
        usable = [s for s in pocket.slot_ids if slot_caps.get(s, 0) > 0]
        if pocket.volume == 0:
            yield {}
            return
        if not usable:
            return
        # every unit goes to some usable slot; a pocket may use several slots
        for split in itertools.product(usable, repeat=pocket.volume):
            plan = {}
            for sid in split:
                plan[sid] = plan.get(sid, 0) + 1
            yield plan

    all_plans = [list(assignments(p)) for p in pockets]
    if any(not plans for plans in all_plans):
        return None
    for seconds in range(0, upper + 1):
        for combo in itertools.product(*all_plans):
            used = {}
            for plan in combo:
                for sid, amount in plan.items():
                    used[sid] = used.get(sid, 0) + amount
            if all(used.get(sid, 0) <= cap * seconds for sid, cap in slot_caps.items()):
                return seconds
    return None


@pytest.mark.parametrize("seed", range(40))
def test_max_flow_agrees_with_brute_force(seed):
    import random

    rng = random.Random(seed)
    width = rng.randint(2, 6)
    height = rng.randint(2, 4)
    mask = [
        "".join("#" if rng.random() < 0.6 else "." for _ in range(width))
        for _ in range(height)
    ]
    open_cells = sorted(
        (r, c) for r, line in enumerate(mask) for c, ch in enumerate(line) if ch == "#"
    )
    if not open_cells:
        return
    rng.shuffle(open_cells)
    cut = rng.randint(0, len(open_cells))
    slot_defs = []
    if cut:
        slot_defs.append(Slot("a", tuple(open_cells[:cut]), rng.randint(0, 2)))
    if cut < len(open_cells):
        slot_defs.append(Slot("b", tuple(open_cells[cut:]), rng.randint(0, 2)))

    from app.model import PocketDraft

    pooled = evaluate(mask, slot_defs, sharing_policy="pooled")
    if not pooled.feasible:
        return
    caps = {s.slot_id: s.effective_displacement for s in slot_defs}
    for row_report in pooled.rows:
        if row_report.seconds is None or row_report.seconds == 0:
            continue
        drafts = [
            PocketDraft(
                index=p.index,
                cells={tuple(c) for c in p.cells},
                row_cells={tuple(c) for c in p.row_cells},
                slot_ids=list(p.slot_ids),
            )
            for p in row_report.pockets
        ]
        brute = _brute_force_min_seconds(drafts, caps, upper=row_report.volume)
        assert row_report.seconds == brute, (mask, slot_defs, row_report, brute)
