"""FastAPI application: plaster trial-pour venting pre-check."""

from __future__ import annotations

from typing import Dict, List

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import RedirectResponse

from . import __version__, schemas
from .model import ModelError
from .serializers import check_result
from .service import Registration, RegistrationStore, SlotSpec, run_evaluation

APP_TITLE = "石膏试浇排气预检"
APP_DESCRIPTION = """
石膏试浇的排气预检 API。

**怎么用**

1. 在 `POST /precheck` 一次提交等厚模腔格图（`mask`，最多 32 行 × 32 列）
   和最多 16 条槽的登记（`slots`）。`mask` 按图纸行序书写，第 0 行为最上一行；
   浇注自最下一行向上逐行推进。
2. 每次推进前，按未淹腔格的四邻连通划分空腔（片）。每片只需排出本行即将
   淹没的那部分体积，且只能用仍露在本片内的槽口。
3. 多片共用一条槽时，该槽的排量按**共享预算**计分（默认 `pooled`），
   用最大流求每行最短整秒；同时返回 `per_pocket` 对照，便于看共用槽是否限速。
4. 所有行取同一整秒时长（`seconds_per_row`），`limiting_rows` 给出限速行。
5. 无法排气时 `feasible=false`，登记仍保留；响应给出最早须停的行
   （`blocked_row`、`blocked_pour_step`）和腔格（`blocked_row_cells`、`blocked_cells`）。

`POST /registrations` 可登记并预检，随后用
`PATCH /registrations/{reg_id}/slots/{slot_id}` 改排量或堵槽，
服务端保留登记并立即重算。
"""

app = FastAPI(
    title=APP_TITLE,
    description=APP_DESCRIPTION,
    version=__version__,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

store = RegistrationStore()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", response_model=schemas.HealthOut, summary="健康检查")
def health() -> schemas.HealthOut:
    return schemas.HealthOut(status="ok", service="plaster-venting-precheck", version=__version__)


def _specs(payload: schemas.PrecheckIn) -> List[SlotSpec]:
    return [
        SlotSpec(
            slot_id=s.slot_id,
            cells=tuple((int(r), int(c)) for r, c in s.cells),
            displacement=s.displacement,
            blocked=s.blocked,
        )
        for s in payload.slots
    ]


def _serialize_registration(reg: Registration) -> schemas.RegistrationOut:
    evaluation = run_evaluation(reg.mask, reg.slots, reg.sharing_policy)
    primary = evaluation.primary
    return schemas.RegistrationOut(
        id=reg.id,
        mask=list(reg.mask),
        slots=[
            schemas.SlotIn(
                slot_id=s.slot_id,
                cells=[[r, c] for r, c in s.cells],
                displacement=s.displacement,
                blocked=s.blocked,
            )
            for s in reg.slots
        ],
        sharing_policy=reg.sharing_policy,  # type: ignore[arg-type]
        result=check_result(primary, evaluation),
    )


def _evaluate_payload(payload: schemas.PrecheckIn) -> schemas.CheckResultOut:
    evaluation = run_evaluation(payload.mask, _specs(payload), payload.sharing_policy)
    return check_result(evaluation.primary, evaluation)


@app.post(
    "/precheck",
    response_model=schemas.CheckResultOut,
    summary="无状态预检：录入格图与槽，返回通用最短整秒和限速行",
)
def precheck(payload: schemas.PrecheckIn) -> schemas.CheckResultOut:
    """Run the pre-check without keeping a registration."""
    try:
        return _evaluate_payload(payload)
    except ModelError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@app.post(
    "/registrations",
    response_model=schemas.RegistrationOut,
    status_code=status.HTTP_201_CREATED,
    summary="登记格图与槽并预检；无法排气也照样登记",
)
def create_registration(payload: schemas.PrecheckIn) -> schemas.RegistrationOut:
    try:
        _evaluate_payload(payload)  # validate geometry before storing
    except ModelError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    record = store.create(payload.mask, _specs(payload), payload.sharing_policy)
    return _serialize_registration(record)


@app.get(
    "/registrations",
    response_model=schemas.RegistrationList,
    summary="列出已登记的预检",
)
def list_registrations() -> schemas.RegistrationList:
    summaries = []
    for reg in store.list():
        evaluation = run_evaluation(reg.mask, reg.slots, reg.sharing_policy)
        result = evaluation.primary
        summaries.append(
            schemas.RegistrationSummary(
                id=reg.id,
                rows=len(reg.mask),
                cols=len(reg.mask[0]) if reg.mask else 0,
                slot_count=len(reg.slots),
                feasible=result.feasible,
                seconds_per_row=result.seconds_per_row,
                blocked_row=result.blocked_row,
            )
        )
    return schemas.RegistrationList(registrations=summaries)


@app.get(
    "/registrations/{reg_id}",
    response_model=schemas.RegistrationOut,
    summary="读取登记并按当前排量复算",
)
def get_registration(reg_id: str) -> schemas.RegistrationOut:
    record = store.get(reg_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="登记不存在")
    return _serialize_registration(record)


@app.patch(
    "/registrations/{reg_id}/slots/{slot_id}",
    response_model=schemas.RegistrationOut,
    summary="改一条槽的排量或堵槽，保留登记并重算",
)
def patch_slot(reg_id: str, slot_id: str, patch: schemas.SlotPatch) -> schemas.RegistrationOut:
    record = store.get(reg_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="登记不存在")
    current: Dict[str, SlotSpec] = {s.slot_id: s for s in record.slots}
    if slot_id not in current:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"登记中没有槽 {slot_id!r}",
        )
    updated_spec = current[slot_id].with_patch(patch.displacement, patch.blocked)
    try:
        new_specs = [updated_spec if s.slot_id == slot_id else s for s in record.slots]
        run_evaluation(record.mask, new_specs, record.sharing_policy)
    except ModelError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    updated = store.update_slots(reg_id, {slot_id: updated_spec})
    assert updated is not None
    return _serialize_registration(updated)
