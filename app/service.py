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


@dataclass(frozen=True)
class CommittedRegistration:
    """A registration and the evaluation that took effect together with it.

    The pair is committed (and replaced) atomically, so readers always see
    slot values and pre-check conclusions that belong to the same save.
    """

    registration: Registration
    evaluation: Evaluation
    revision: int


class SlotNotFound(KeyError):
    """The registration exists but has no slot with this id."""


def run_evaluation(
    mask: Sequence[str],
    slots: Sequence[SlotSpec],
    policy: str,
) -> Evaluation:
    model_slots = [s.to_model() for s in slots]
    pooled = evaluate(mask, model_slots, sharing_policy="pooled")
    per_pocket = evaluate(mask, model_slots, sharing_policy="per_pocket")
    return Evaluation(pooled=pooled, per_pocket=per_pocket, policy=policy)


class RegistrationStore:
    """Thread-safe in-memory store.  Registrations survive failed pre-checks.

    Concurrency contract
    --------------------
    * Each registration has its own lock.  ``patch_slot`` holds it for the
      whole read-merge-evaluate-commit cycle, so two concurrent patches to
      the same slot (or to different slots of one registration) are
      serialised and each patch only merges the fields it carries -- a
      later save cannot silently revert a field it never touched.
    * The committed ``(registration, evaluation)`` pair is swapped in one
      assignment.  Readers never take the per-registration lock, so while
      a recompute is running they still see the last committed slot values
      together with the conclusions that were computed for them, and
      patches to *other* registrations proceed untouched.
    * If the recompute raises, nothing is committed: only that one request
      is rolled back, the previously committed pair stays in effect.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()  # guards the two maps below
        self._items: Dict[str, CommittedRegistration] = {}
        self._locks: Dict[str, threading.Lock] = {}

    def _lock_for(self, reg_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(reg_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[reg_id] = lock
            return lock

    def create(
        self,
        mask: Sequence[str],
        slots: Sequence[SlotSpec],
        sharing_policy: str,
    ) -> CommittedRegistration:
        """Evaluate, then store the pair.  Raises ModelError before storing."""
        specs = tuple(slots)
        evaluation = run_evaluation(mask, specs, sharing_policy)
        committed = CommittedRegistration(
            registration=Registration(
                id=uuid.uuid4().hex,
                mask=tuple(mask),
                slots=specs,
                sharing_policy=sharing_policy,
            ),
            evaluation=evaluation,
            revision=1,
        )
        with self._guard:
            self._items[committed.registration.id] = committed
        return committed

    def get(self, reg_id: str) -> Optional[CommittedRegistration]:
        """The last committed pair; never blocks on an ongoing recompute."""
        with self._guard:
            return self._items.get(reg_id)

    def list(self) -> List[CommittedRegistration]:
        with self._guard:
            return list(self._items.values())

    def patch_slot(
        self,
        reg_id: str,
        slot_id: str,
        displacement: Optional[int],
        blocked: Optional[bool],
    ) -> Optional[CommittedRegistration]:
        """Merge one slot patch into the latest committed state and recommit.

        Returns ``None`` when the registration does not exist, raises
        ``SlotNotFound`` when the slot is unknown, and re-raises
        ``ModelError`` from the recompute without committing anything.
        On success the returned pair is exactly what this save committed.
        """
        lock = self._lock_for(reg_id)
        with lock:
            committed = self._items.get(reg_id)
            if committed is None:
                return None
            current = committed.registration
            specs = list(current.slots)
            index = next(
                (i for i, s in enumerate(specs) if s.slot_id == slot_id),
                None,
            )
            if index is None:
                raise SlotNotFound(slot_id)
            specs[index] = specs[index].with_patch(displacement, blocked)
            new_slots = tuple(specs)
            # Recompute before committing: an infeasible result is stored,
            # but a ModelError aborts this patch and leaves the previous
            # committed pair untouched.
            evaluation = run_evaluation(current.mask, new_slots, current.sharing_policy)
            updated = CommittedRegistration(
                registration=Registration(
                    id=current.id,
                    mask=current.mask,
                    slots=new_slots,
                    sharing_policy=current.sharing_policy,
                ),
                evaluation=evaluation,
                revision=committed.revision + 1,
            )
            self._items[reg_id] = updated
            return updated
