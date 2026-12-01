"""Serialisation helpers: model dataclasses -> API response models."""

from __future__ import annotations

from . import schemas
from .model import CheckResult, PocketReport, RowReport
from .service import Evaluation


def _pocket(report: PocketReport) -> schemas.PocketOut:
    return schemas.PocketOut(
        index=report.index,
        cells=[tuple(cell) for cell in report.cells],
        row_cells=[tuple(cell) for cell in report.row_cells],
        volume=report.volume,
        slot_ids=list(report.slot_ids),
        displacement_sum=report.displacement_sum,
        isolated_seconds=report.isolated_seconds,
    )


def _row(report: RowReport) -> schemas.RowOut:
    return schemas.RowOut(
        row=report.row,
        pour_step=report.pour_order,
        volume=report.volume,
        seconds=report.seconds,
        feasible=report.feasible,
        pockets=[_pocket(p) for p in report.pockets],
        shared_slots=[
            schemas.SharedSlotOut(
                slot_id=s.slot_id,
                displacement=s.displacement,
                pocket_indices=list(s.pocket_indices),
            )
            for s in report.shared_slots
        ],
        blocked_pockets=list(report.blocked_pockets),
    )


def check_result(result: CheckResult, evaluation: Evaluation) -> schemas.CheckResultOut:
    return schemas.CheckResultOut(
        feasible=result.feasible,
        seconds_per_row=result.seconds_per_row,
        limiting_rows=list(result.limiting_rows),
        blocked_row=result.blocked_row,
        blocked_pour_step=result.blocked_pour_step,
        blocked_row_cells=[tuple(cell) for cell in result.blocked_row_cells],
        blocked_cells=[tuple(cell) for cell in result.blocked_cells],
        blocked_pockets=[_pocket(p) for p in result.blocked_pockets],
        sharing_policy=result.sharing_policy,  # type: ignore[arg-type]
        comparison=schemas.ComparisonOut(
            pooled_seconds=evaluation.pooled.seconds_per_row,
            per_pocket_seconds=evaluation.per_pocket.seconds_per_row,
            shared_slots_binding=bool(evaluation.binding_rows),
            binding_rows=evaluation.binding_rows,
        ),
        rows=[_row(r) for r in result.rows],
        notes=list(result.notes),
    )
