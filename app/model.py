"""Core model of the plaster trial-pour venting pre-check.

Coordinates and pour order
--------------------------
``mask`` is written the way a drawing is read: ``mask[0]`` is the top row and
``mask[r][c]`` is the cell in row ``r``, column ``c``.  The plaster enters at
the bottom, so the liquid surface rises through the rows in the order
``rows - 1, rows - 2, ..., 0``.  Rows are indexed exactly as in the mask (the
reported row numbers are therefore stable and directly readable).

Pockets and the volume to vent
------------------------------
Before a row is flooded, every open cell that the plaster has not reached yet
(rows ``<=`` the current row) is still full of air.  These cells are split into
*pockets* by four-neighbour connectivity.  Only the part of a pocket that the
current row will submerge has to be vented during that step, i.e. the number of
cells of the pocket that lie in the current row.

A vent slot is registered on one or more open cells.  A slot can only be used
by a pocket that contains at least one of those cells *while the liquid is held
before the current row floods*.  Cells that are already flooded (row index
above the current one) are gone; cells that are still unflooded are part of the
same connected pocket, so air pushed out of the current row can travel up
through the pocket and leave through a slot higher up.  Because of that, a slot
in the flooding row itself and a slot in a higher row are both usable.

Shared slots and time
---------------------
Every registered slot has an integer displacement in cells of air per second;
zero means the slot is blocked (the registration is kept).  When several
pockets of the same step use the same slot, that slot is one physical channel:
its displacement is a single shared budget, not a per-pocket budget.  The
minimum whole number of seconds for the step is found with a max-flow check
(``pooled`` policy).  The alternative ``per_pocket`` policy is provided for
comparison: it gives every pocket the slot's full displacement independently.

All rows use one common whole-second hold time, so the answer is
``max`` of the per-row minima.  Rows attaining that maximum are the limiting
rows.  If a pocket that has volume to vent has no usable slot with a positive
displacement, the row cannot be vented.  The pour must stop before that row;
the registration is kept and the row plus the air-locked cavity cells are
reported.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

Cell = Tuple[int, int]

MAX_ROWS = 32
MAX_COLS = 32
MAX_SLOTS = 16
MAX_DISPLACEMENT = 1_000_000
POLICIES = ("pooled", "per_pocket")

OPEN_CHARS = frozenset("#X1")
SOLID_CHARS = frozenset(". 0_")

NEIGHBOURS = ((1, 0), (-1, 0), (0, 1), (0, -1))


class ModelError(ValueError):
    """Invalid mould description or vent registration."""


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Slot:
    slot_id: str
    cells: Tuple[Cell, ...]
    displacement: int
    blocked: bool = False

    @property
    def effective_displacement(self) -> int:
        """A blocked slot is recorded as zero; the registration is retained."""
        if self.blocked:
            return 0
        return max(0, self.displacement)


@dataclass(frozen=True)
class Mould:
    rows: int
    cols: int
    open_cells: frozenset[Cell]

    @property
    def pour_order(self) -> List[int]:
        return list(range(self.rows - 1, -1, -1))


def parse_mask(mask: Sequence[str]) -> Mould:
    """Parse the text mask and validate its shape."""
    rows = list(mask)
    if not rows:
        raise ModelError("mask must contain at least one row")
    if len(rows) > MAX_ROWS:
        raise ModelError(f"mask has {len(rows)} rows; at most {MAX_ROWS} are allowed")
    cols = len(rows[0])
    if cols == 0:
        raise ModelError("mask rows must contain at least one column")
    if cols > MAX_COLS:
        raise ModelError(f"mask has {cols} columns; at most {MAX_COLS} are allowed")
    open_cells: Set[Cell] = set()
    for r, line in enumerate(rows):
        if len(line) != cols:
            raise ModelError(
                f"mask row {r} has {len(line)} columns, expected {cols}"
            )
        for c, ch in enumerate(line):
            if ch in OPEN_CHARS:
                open_cells.add((r, c))
            elif ch in SOLID_CHARS:
                continue
            else:
                raise ModelError(
                    f"mask row {r} column {c}: unsupported character {ch!r}; "
                    "use '#', 'X' or '1' for cavity and '.', '0', ' ' or '_' for solid"
                )
    return Mould(rows=len(rows), cols=cols, open_cells=frozenset(open_cells))


def validate_slots(mould: Mould, slots: Sequence[Slot]) -> None:
    """Validate the vent registration against the mould geometry."""
    if len(slots) > MAX_SLOTS:
        raise ModelError(f"{len(slots)} slots registered; at most {MAX_SLOTS} are allowed")
    ids: Set[str] = set()
    cell_owner: Dict[Cell, str] = {}
    for slot in slots:
        if not slot.slot_id or not slot.slot_id.strip():
            raise ModelError("slot_id must not be empty")
        if slot.slot_id in ids:
            raise ModelError(f"duplicate slot_id {slot.slot_id!r}")
        ids.add(slot.slot_id)
        if not slot.cells:
            raise ModelError(f"slot {slot.slot_id!r}: at least one cavity cell is required")
        if len(set(slot.cells)) != len(slot.cells):
            raise ModelError(f"slot {slot.slot_id!r}: the same cell is listed twice")
        if slot.displacement < 0:
            raise ModelError(f"slot {slot.slot_id!r}: displacement must be >= 0")
        if slot.displacement > MAX_DISPLACEMENT:
            raise ModelError(
                f"slot {slot.slot_id!r}: displacement must be <= {MAX_DISPLACEMENT}"
            )
        for cell in slot.cells:
            r, c = cell
            if not (0 <= r < mould.rows and 0 <= c < mould.cols):
                raise ModelError(
                    f"slot {slot.slot_id!r}: cell {(r, c)} is outside the "
                    f"{mould.rows}x{mould.cols} mask"
                )
            if cell not in mould.open_cells:
                raise ModelError(
                    f"slot {slot.slot_id!r}: cell {(r, c)} is not a cavity cell"
                )
            if cell in cell_owner:
                raise ModelError(
                    f"cell {(r, c)} is registered for both slot "
                    f"{cell_owner[cell]!r} and slot {slot.slot_id!r}"
                )
            cell_owner[cell] = slot.slot_id


# ---------------------------------------------------------------------------
# Grid helpers
# ---------------------------------------------------------------------------

def components(cells: Set[Cell]) -> List[Set[Cell]]:
    """Four-neighbour connected components, in deterministic order."""
    remaining = set(cells)
    result: List[Set[Cell]] = []
    while remaining:
        seed = min(remaining)
        remaining.remove(seed)
        stack = [seed]
        comp = {seed}
        while stack:
            r, c = stack.pop()
            for dr, dc in NEIGHBOURS:
                nxt = (r + dr, c + dc)
                if nxt in remaining:
                    remaining.remove(nxt)
                    comp.add(nxt)
                    stack.append(nxt)
        result.append(comp)
    result.sort(key=min)
    return result


def _sorted_cells(cells: Iterable[Cell]) -> List[List[int]]:
    return [[r, c] for r, c in sorted(cells)]


# ---------------------------------------------------------------------------
# Max-flow feasibility for shared slots (pooled policy)
# ---------------------------------------------------------------------------

class _Dinic:
    def __init__(self, n: int) -> None:
        self.n = n
        self.graph: List[List[List[int]]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> None:
        self.graph[u].append([v, cap, len(self.graph[v])])
        self.graph[v].append([u, 0, len(self.graph[u]) - 1])

    def _bfs(self, s: int, t: int) -> List[int]:
        level = [-1] * self.n
        level[s] = 0
        q: deque[int] = deque([s])
        while q:
            u = q.popleft()
            for v, cap, _ in self.graph[u]:
                if cap > 0 and level[v] < 0:
                    level[v] = level[u] + 1
                    q.append(v)
        return level

    def _dfs(self, u: int, t: int, pushed: int, level: List[int], it: List[int]) -> int:
        if u == t:
            return pushed
        while it[u] < len(self.graph[u]):
            edge = self.graph[u][it[u]]
            v, cap, rev = edge
            if cap > 0 and level[v] == level[u] + 1:
                got = self._dfs(v, t, min(pushed, cap), level, it)
                if got:
                    edge[1] -= got
                    self.graph[v][rev][1] += got
                    return got
            it[u] += 1
        return 0

    def max_flow(self, s: int, t: int) -> int:
        flow = 0
        while True:
            level = self._bfs(s, t)
            if level[t] < 0:
                return flow
            it = [0] * self.n
            while True:
                pushed = self._dfs(s, t, 10**18, level, it)
                if not pushed:
                    break
                flow += pushed


def _pooled_feasible(
    pockets: List["PocketDraft"],
    slot_displacement: Dict[str, int],
    seconds: int,
) -> bool:
    """Can all pockets vent their volume in ``seconds`` using shared slots?"""
    total_demand = sum(p.volume for p in pockets)
    if total_demand == 0:
        return True
    active_slots = sorted(
        {
            slot_id
            for p in pockets
            for slot_id in p.slot_ids
            if slot_displacement.get(slot_id, 0) > 0
        }
    )
    slot_index = {sid: 1 + i for i, sid in enumerate(active_slots)}
    first_pocket = 1 + len(active_slots)
    sink = first_pocket + len(pockets)
    dinic = _Dinic(sink + 1)
    source = 0
    for sid in active_slots:
        dinic.add_edge(source, slot_index[sid], slot_displacement[sid] * seconds)
    for i, p in enumerate(pockets):
        node = first_pocket + i
        dinic.add_edge(node, sink, p.volume)
        for sid in p.slot_ids:
            if sid in slot_index:
                dinic.add_edge(slot_index[sid], node, total_demand)
    return dinic.max_flow(source, sink) == total_demand


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@dataclass
class PocketDraft:
    index: int
    cells: Set[Cell]
    row_cells: Set[Cell]
    slot_ids: List[str]

    @property
    def volume(self) -> int:
        return len(self.row_cells)

    @property
    def inert(self) -> bool:
        """A pocket with no cell in the flooding row needs no venting here."""
        return self.volume == 0


@dataclass
class PocketReport:
    index: int
    cells: List[List[int]]
    row_cells: List[List[int]]
    volume: int
    slot_ids: List[str]
    displacement_sum: int
    isolated_seconds: Optional[int]


@dataclass
class SharedSlotReport:
    slot_id: str
    displacement: int
    pocket_indices: List[int]


@dataclass
class RowReport:
    row: int
    pour_order: int
    volume: int
    seconds: Optional[int]
    feasible: bool
    pockets: List[PocketReport]
    blocked_pockets: List[int]
    shared_slots: List[SharedSlotReport]


@dataclass
class CheckResult:
    feasible: bool
    seconds_per_row: Optional[int]
    limiting_rows: List[int]
    rows: List[RowReport]
    blocked_row: Optional[int]
    blocked_pour_step: Optional[int]
    blocked_cells: List[List[int]]
    blocked_row_cells: List[List[int]]
    blocked_pockets: List[PocketReport]
    sharing_policy: str
    notes: List[str] = field(default_factory=list)


def _ceil_div(a: int, b: int) -> int:
    return (a + b - 1) // b


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def evaluate(
    mask: Sequence[str],
    slots: Sequence[Slot],
    sharing_policy: str = "pooled",
) -> CheckResult:
    """Evaluate every row and derive the common whole-second hold time."""
    if sharing_policy not in POLICIES:
        raise ModelError(
            f"sharing_policy must be one of {', '.join(POLICIES)}, got {sharing_policy!r}"
        )
    mould = parse_mask(mask)
    validate_slots(mould, slots)
    slot_displacement = {s.slot_id: s.effective_displacement for s in slots}
    slot_cells: Dict[str, Tuple[Cell, ...]] = {s.slot_id: s.cells for s in slots}

    rows: List[RowReport] = []
    blocked_row: Optional[int] = None
    blocked_pour_step: Optional[int] = None
    blocked_cells: Set[Cell] = set()
    blocked_row_cells: Set[Cell] = set()
    blocked_reports: List[PocketReport] = []
    notes: List[str] = []

    zero_slots = sorted(sid for sid, d in slot_displacement.items() if d == 0)
    if zero_slots:
        notes.append(
            "blocked slot(s) recorded as 0 cells/s (registration kept): "
            + ", ".join(zero_slots)
        )

    for order, flood_row in enumerate(mould.pour_order):
        unflooded = {cell for cell in mould.open_cells if cell[0] <= flood_row}
        drafts: List[PocketDraft] = []
        for comp in components(unflooded):
            row_cells = {cell for cell in comp if cell[0] == flood_row}
            slot_ids = sorted(
                sid
                for sid, cells in slot_cells.items()
                if any(cell in comp for cell in cells)
            )
            drafts.append(
                PocketDraft(
                    index=len(drafts),
                    cells=comp,
                    row_cells=row_cells,
                    slot_ids=slot_ids,
                )
            )

        # Slots used by two or more venting pockets of this step share one budget.
        active = [p for p in drafts if p.volume > 0]
        shared: List[SharedSlotReport] = []
        for sid in sorted(slot_cells):
            users = [p.index for p in active if sid in p.slot_ids]
            if len(users) >= 2:
                shared.append(
                    SharedSlotReport(
                        slot_id=sid,
                        displacement=slot_displacement[sid],
                        pocket_indices=users,
                    )
                )

        total_volume = sum(p.volume for p in drafts)
        blocked_here = [
            p.index
            for p in drafts
            if p.volume > 0
            and not any(slot_displacement[sid] > 0 for sid in p.slot_ids)
        ]

        pocket_reports: List[PocketReport] = []
        for p in drafts:
            disp = sum(slot_displacement[sid] for sid in p.slot_ids)
            if p.volume == 0:
                isolated: Optional[int] = 0
            elif disp == 0:
                isolated = None
            else:
                isolated = _ceil_div(p.volume, disp)
            pocket_reports.append(
                PocketReport(
                    index=p.index,
                    cells=_sorted_cells(p.cells),
                    row_cells=_sorted_cells(p.row_cells),
                    volume=p.volume,
                    slot_ids=p.slot_ids,
                    displacement_sum=disp,
                    isolated_seconds=isolated,
                )
            )

        if blocked_here:
            for p in drafts:
                if p.index in blocked_here:
                    blocked_cells.update(p.cells)
                    blocked_row_cells.update(p.row_cells)
                    blocked_reports.append(pocket_reports[p.index])
            row_report = RowReport(
                row=flood_row,
                pour_order=order,
                volume=total_volume,
                seconds=None,
                feasible=False,
                pockets=pocket_reports,
                blocked_pockets=blocked_here,
                shared_slots=shared,
            )
            rows.append(row_report)
            blocked_row = flood_row
            blocked_pour_step = order
            notes.append(
                f"row {flood_row} cannot vent: pocket(s) {blocked_here} have volume "
                "but no usable slot with a positive displacement; stop the pour "
                "before this row. The registration is retained."
            )
            break

        if total_volume == 0:
            seconds = 0
        elif sharing_policy == "per_pocket":
            seconds = max(r.isolated_seconds or 0 for r in pocket_reports)
        else:
            low, high = 1, total_volume
            while low < high:
                mid = (low + high) // 2
                if _pooled_feasible(drafts, slot_displacement, mid):
                    high = mid
                else:
                    low = mid + 1
            seconds = low

        rows.append(
            RowReport(
                row=flood_row,
                pour_order=order,
                volume=total_volume,
                seconds=seconds,
                feasible=True,
                pockets=pocket_reports,
                blocked_pockets=[],
                shared_slots=shared,
            )
        )

    if blocked_row is not None:
        return CheckResult(
            feasible=False,
            seconds_per_row=None,
            limiting_rows=[],
            rows=rows,
            blocked_row=blocked_row,
            blocked_pour_step=blocked_pour_step,
            blocked_cells=_sorted_cells(blocked_cells),
            blocked_row_cells=_sorted_cells(blocked_row_cells),
            blocked_pockets=blocked_reports,
            sharing_policy=sharing_policy,
            notes=notes,
        )

    step = max((r.seconds or 0 for r in rows), default=0)
    limiting = [r.row for r in rows if step > 0 and r.seconds == step]
    if step == 0 and mould.open_cells:
        notes.append("cavity cells exist but every row is already vented effortlessly")
    if not mould.open_cells:
        notes.append("the mask has no cavity cells; there is nothing to vent")
    return CheckResult(
        feasible=True,
        seconds_per_row=step,
        limiting_rows=limiting,
        rows=rows,
        blocked_row=None,
        blocked_pour_step=None,
        blocked_cells=[],
        blocked_row_cells=[],
        blocked_pockets=[],
        sharing_policy=sharing_policy,
        notes=notes,
    )
