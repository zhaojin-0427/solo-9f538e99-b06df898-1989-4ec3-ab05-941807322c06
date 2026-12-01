"""Pydantic request/response schemas for the venting pre-check API."""

from __future__ import annotations

from typing import List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .model import MAX_COLS, MAX_DISPLACEMENT, MAX_ROWS, MAX_SLOTS

SharingPolicy = Literal["pooled", "per_pocket"]


class SlotIn(BaseModel):
    """One vent slot and the cavity cells where it opens."""

    model_config = ConfigDict(extra="forbid")

    slot_id: str = Field(
        min_length=1,
        max_length=64,
        description="槽的编号/名称；同一编号在多个腔格登记即为多片共用同一条槽。",
        examples=["V1"],
    )
    cells: List[Tuple[int, int]] = Field(
        min_length=1,
        max_length=MAX_ROWS * MAX_COLS,
        description="槽口所在的腔格，[行, 列]，行 0 为图纸最上一行，列 0 为最左列。",
        examples=[[[1, 0], [1, 5]]],
    )
    displacement: int = Field(
        ge=0,
        le=MAX_DISPLACEMENT,
        description="每秒可排出的整数腔格数；0 表示该槽堵死（登记仍保留）。",
        examples=[2],
    )
    blocked: bool = Field(
        default=False,
        description="显式堵槽。为 true 时按 0 格/秒计，仍保留登记。",
    )

    @field_validator("slot_id")
    @classmethod
    def _strip_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("slot_id 不能为空白")
        return stripped


class PrecheckIn(BaseModel):
    """Mould mask plus vent registration for one pre-check."""

    model_config = ConfigDict(extra="forbid")

    mask: List[str] = Field(
        min_length=1,
        max_length=MAX_ROWS,
        description=(
            "等厚模腔格图，最多 32 行、每行最多 32 列。"
            "'#'/'X'/'1' 为腔格，'.'/'0'/'_'/空格 为实体。"
            "图纸按行书写，第 0 行为最上一行；浇注自最下一行向上推进。"
        ),
        examples=[["###..###", "###..###", "###..###", "########"]],
    )
    slots: List[SlotIn] = Field(
        default_factory=list,
        max_length=MAX_SLOTS,
        description="最多 16 条槽的登记；同一槽可登记多个入腔格。",
    )
    sharing_policy: SharingPolicy = Field(
        default="pooled",
        description=(
            "多片共用一条槽时的计分方式。pooled：该槽的排量是各片共享的一份预算，"
            "按最大流判定最短整秒；per_pocket：每片都按该槽的完整排量独立计算（对照用）。"
        ),
    )

    @field_validator("mask")
    @classmethod
    def _check_mask(cls, rows: List[str]) -> List[str]:
        if not rows:
            raise ValueError("mask 至少需要一行")
        width = len(rows[0])
        if width == 0:
            raise ValueError("mask 每行至少需要一列")
        if width > MAX_COLS:
            raise ValueError(f"mask 每行最多 {MAX_COLS} 列，收到 {width} 列")
        for index, line in enumerate(rows):
            if len(line) != width:
                raise ValueError(
                    f"mask 第 {index} 行有 {len(line)} 列，与首行的 {width} 列不一致"
                )
        return rows

    @model_validator(mode="after")
    def _check_slot_count(self) -> "PrecheckIn":
        if len(self.slots) > MAX_SLOTS:
            raise ValueError(f"最多登记 {MAX_SLOTS} 条槽，收到 {len(self.slots)} 条")
        return self


class SlotPatch(BaseModel):
    """Change one slot's displacement and/or blocked flag, then recompute."""

    model_config = ConfigDict(extra="forbid")

    displacement: Optional[int] = Field(
        default=None,
        ge=0,
        le=MAX_DISPLACEMENT,
        description="新的每秒排出格数；设为 0 等同于堵槽。",
    )
    blocked: Optional[bool] = Field(
        default=None,
        description="是否堵槽；false 恢复使用 displacement。",
    )

    @model_validator(mode="after")
    def _at_least_one(self) -> "SlotPatch":
        if self.displacement is None and self.blocked is None:
            raise ValueError("至少提供 displacement 或 blocked 之一")
        return self


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------

class PocketOut(BaseModel):
    index: int
    cells: List[Tuple[int, int]]
    row_cells: List[Tuple[int, int]]
    volume: int
    slot_ids: List[str]
    displacement_sum: int
    isolated_seconds: Optional[int] = Field(
        description="该片独占其槽时所需的整秒数；null 表示无可用槽。"
    )


class SharedSlotOut(BaseModel):
    slot_id: str
    displacement: int
    pocket_indices: List[int]


class RowOut(BaseModel):
    row: int = Field(description="mask 中的行号（0 为最上一行）。")
    pour_step: int = Field(description="浇注推进次序，0 为最下一行。")
    volume: int
    seconds: Optional[int]
    feasible: bool
    pockets: List[PocketOut]
    shared_slots: List[SharedSlotOut]
    blocked_pockets: List[int]


class ComparisonOut(BaseModel):
    pooled_seconds: Optional[int] = Field(
        description="共用槽按共享预算计算时，所有行通用的最短整秒时长。"
    )
    per_pocket_seconds: Optional[int] = Field(
        description="每片都独占槽排量时的对照时长。"
    )
    shared_slots_binding: bool = Field(
        description="是否存在某行因共用槽而比 per_pocket 口径更慢。"
    )
    binding_rows: List[int] = Field(
        description="共用槽使该行所需秒数高于 per_pocket 口径的行号。"
    )


class CheckResultOut(BaseModel):
    feasible: bool
    seconds_per_row: Optional[int] = Field(
        description="所有行通用的最短整秒时长；无法排气时为 null。"
    )
    limiting_rows: List[int] = Field(
        description="所需秒数等于 seconds_per_row 的行号。"
    )
    blocked_row: Optional[int] = Field(
        description="最早无法排气的行号（按浇注次序第一次遇到）；无则 null。"
    )
    blocked_pour_step: Optional[int] = Field(
        description="最早无法排气发生在第几个浇注步（0 为最下一行）。"
    )
    blocked_row_cells: List[Tuple[int, int]] = Field(
        description="该行中必须停止淹没的腔格。"
    )
    blocked_cells: List[Tuple[int, int]] = Field(
        description="无法排气空腔内全部仍露的腔格（含受阻腔格）。"
    )
    blocked_pockets: List[PocketOut]
    sharing_policy: SharingPolicy
    comparison: ComparisonOut
    rows: List[RowOut]
    notes: List[str]


class RegistrationOut(BaseModel):
    id: str
    revision: int = Field(
        description="登记版本号：每次成功保存递增；回包与本次保存的槽值、结论一一对应。"
    )
    mask: List[str]
    slots: List[SlotIn]
    sharing_policy: SharingPolicy
    result: CheckResultOut


class RegistrationSummary(BaseModel):
    id: str
    revision: int
    rows: int
    cols: int
    slot_count: int
    feasible: bool
    seconds_per_row: Optional[int]
    blocked_row: Optional[int]


class RegistrationList(BaseModel):
    registrations: List[RegistrationSummary]


class HealthOut(BaseModel):
    status: str
    service: str
    version: str
