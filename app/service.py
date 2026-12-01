"""Application service: evaluate, compare sharing policies, keep registrations."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .model import CheckResult, Slot, evaluate


@dataclass(frozen=True)
class SlotSpec:
    slot_id: str
    cells: Tuple[Tuple[int, int], ...]
    displacement: int
    blocked: bool = False

    def to_model(self) -> Slot:
        return Slot(
            slot_id=self.slot_id,
            cells=self.cells,
            displacement=self.displacement,
            blocked=self.blocked,
        )

    def with_patch(self, displacement: Optional[int], blocked: Optional[bool]) -> "SlotSpec":
        new_disp = self.displacement if displacement is None else displacement
        new_blocked = self.blocked if blocked is None else blocked
        return SlotSpec(self.slot_id, self.cells, new_disp, new_blocked)


@dataclass(frozen=True)
class Registration:
    id: str
    mask: Tuple[str, ...]
    slots: Tuple[SlotSpec, ...]
    sharing_policy: str


@dataclass
class Evaluation:
    pooled: CheckResult
    per_pocket: CheckResult
    policy: str

    @property
    def primary(self) -> CheckResult:
        return self.pooled if self.policy == "pooled" else self.per_pocket

    @property
    def binding_rows(self) -> List[int]:
        """Rows where the shared-slot budget makes the step strictly longer."""
        by_row = {r.row: r for r in self.per_pocket.rows}
        result = []
        for row in self.pooled.rows:
            other = by_row.get(row.row)
            if other is None:
                continue
            if row.seconds is None or other.seconds is None:
                continue
            if row.seconds > other.seconds:
                result.append(row.row)
        return sorted(result)


class RegistrationStore:
    """Thread-safe in-memory store.  Registrations survive failed pre-checks."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: Dict[str, Registration] = {}

    def create(
        self,
        mask: Sequence[str],
        slots: Sequence[SlotSpec],
        sharing_policy: str,
    ) -> Registration:
        record = Registration(
            id=uuid.uuid4().hex,
            mask=tuple(mask),
            slots=tuple(slots),
            sharing_policy=sharing_policy,
        )
        with self._lock:
            self._items[record.id] = record
        return record

    def get(self, reg_id: str) -> Optional[Registration]:
        with self._lock:
            return self._items.get(reg_id)

    def list(self) -> List[Registration]:
        with self._lock:
            return list(self._items.values())

    def update_slots(self, reg_id: str, patches: Dict[str, SlotSpec]) -> Optional[Registration]:
        with self._lock:
            current = self._items.get(reg_id)
            if current is None:
                return None
            new_slots = tuple(patches.get(s.slot_id, s) for s in current.slots)
            updated = Registration(
                id=current.id,
                mask=current.mask,
                slots=new_slots,
                sharing_policy=current.sharing_policy,
            )
            self._items[reg_id] = updated
            return updated


def run_evaluation(
    mask: Sequence[str],
    slots: Sequence[SlotSpec],
    policy: str,
) -> Evaluation:
    model_slots = [s.to_model() for s in slots]
    pooled = evaluate(mask, model_slots, sharing_policy="pooled")
    per_pocket = evaluate(mask, model_slots, sharing_policy="per_pocket")
    return Evaluation(pooled=pooled, per_pocket=per_pocket, policy=policy)
