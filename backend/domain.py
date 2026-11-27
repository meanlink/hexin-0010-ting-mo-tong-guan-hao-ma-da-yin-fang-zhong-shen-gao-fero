from fastapi import APIRouter, Body, Depends, HTTPException, Request

from infra.auth import access
from infra.db import tx
from infra.queue import enqueue

from pressrun import analytics, closeout, inspection, rolls
from pressrun.demo import seed
from pressrun.schemas import CloseoutInput, MarkInput, ReviewInput, Span

router = APIRouter()
JOBS = {"fit-impression-risk": analytics.job}
read = Depends(access())
write = Depends(access("operator", "admin"))
admin = Depends(access("admin"))


@router.get("/rolls", dependencies=[read])
def list_rolls():
    with tx() as db:
        return db.all(rolls.ROLLS)


@router.get("/rolls/{roll}/cells", dependencies=[read])
def serial_register(roll: str):
    with tx() as db:
        return db.all(rolls.CELLS, (roll,))


@router.post("/rolls/{roll}/issue", dependencies=[write])
def issue_numbers(roll: str, values: Span):
    with tx() as db:
        return rolls.issue(db, roll, values)


@router.get("/rolls/{roll}/marks", dependencies=[read])
def scan_log(roll: str):
    with tx() as db:
        return db.all(inspection.READ, (roll,))


@router.post("/rolls/{roll}/marks", status_code=201, dependencies=[write])
def scan_mark(roll: str, values: MarkInput):
    with tx() as db:
        return inspection.submit(db, roll, values)


@router.put("/marks/{code}/verdict")
def review_mark(code: str, values: ReviewInput, actor=write):
    with tx() as db:
        return inspection.review(db, code, values, actor)


@router.get("/rolls/{roll}/model", dependencies=[read])
def read_model(
    roll: str,
    view: str | None = None,
    status: str | None = None,
    scope: str | None = None,
    active: bool | None = None,
):
    with tx() as db:
        model = analytics.read_model(db, roll)
    if not model:
        return None
    selected = (scope or view or status or "").strip().lower()
    if active is True or selected in {"active", "current", "enabled", "approved"}:
        return model.get("active_model")
    if active is False or selected in {"candidate", "latest", "pending"}:
        return model.get("candidate")
    return model


@router.get("/rolls/{roll}/model/active", dependencies=[read])
def read_active_model(roll: str):
    with tx() as db:
        model = analytics.read_model(db, roll)
        return (model or {}).get("active_model")


@router.get("/rolls/{roll}/model/candidate", dependencies=[read])
def read_candidate_model(roll: str):
    with tx() as db:
        model = analytics.read_model(db, roll)
        return (model or {}).get("candidate")


@router.get("/rolls/{roll}/model/versions", dependencies=[read])
def list_model_versions(roll: str):
    with tx() as db:
        return analytics.list_versions(db, roll)


@router.get("/rolls/{roll}/model/history", dependencies=[read])
def model_history(roll: str):
    with tx() as db:
        return analytics.list_versions(db, roll)


@router.get("/rolls/{roll}/model/latest", dependencies=[read])
def read_latest_model_alias(roll: str):
    with tx() as db:
        return analytics.latest(db, roll)


@router.get("/rolls/{roll}/model/current", dependencies=[read])
def read_current_model(roll: str):
    with tx() as db:
        model = analytics.read_model(db, roll)
        return (model or {}).get("active_model")


@router.post("/rolls/{roll}/model", status_code=202, dependencies=[write])
def run_model(roll: str):
    with tx() as db:
        rolls.lock_roll(db, roll)
    return {"job_id": enqueue("fit-impression-risk", {"roll": roll})}


def _activation_payload(body, request: Request, signature: str | None = None):
    payload = dict(request.query_params)
    payload.update(body or {})
    if signature:
        payload.setdefault("signature", signature)
    header_signature = request.headers.get("x-expected-active-signature")
    header_base = request.headers.get("x-base-signature")
    if header_signature:
        payload.setdefault("expected_active_signature", header_signature)
    if header_base:
        payload.setdefault("base_signature", header_base)
    if request.headers.get("if-match"):
        etag = request.headers["if-match"]
        cleaned = etag.strip()
        if cleaned.startswith("W/"):
            cleaned = cleaned[2:].strip()
        cleaned = cleaned.strip('"')
        if cleaned.isdigit():
            payload.setdefault("expected_version", int(cleaned))
        else:
            payload.setdefault("if_match", etag)
    if request.headers.get("x-expected-version"):
        payload.setdefault("expected_version", request.headers["x-expected-version"])
    return payload


@router.post("/rolls/{roll}/model/review")
def review_model(
    roll: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request)
    with tx() as db:
        return analytics.review_candidate(db, roll, payload, actor)


@router.post("/rolls/{roll}/model/acknowledge")
@router.post("/rolls/{roll}/model/confirm")
def acknowledge_model(
    roll: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request)
    with tx() as db:
        return analytics.review_candidate(db, roll, payload, actor)


@router.post("/rolls/{roll}/model/activate")
def activate_model(
    roll: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request)
    with tx() as db:
        return analytics.activate(db, roll, payload, actor)


@router.put("/rolls/{roll}/model/active")
def put_active_model(
    roll: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request)
    with tx() as db:
        return analytics.activate(db, roll, payload, actor)


@router.post("/rolls/{roll}/model/switch")
@router.post("/rolls/{roll}/model/enable")
def enable_model(
    roll: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request)
    with tx() as db:
        return analytics.activate(db, roll, payload, actor)


@router.post("/rolls/{roll}/model/approve")
@router.put("/rolls/{roll}/model/approve")
@router.post("/rolls/{roll}/model/approval")
def approve_model(
    roll: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request)
    payload.setdefault("acknowledged", True)
    with tx() as db:
        return analytics.activate(db, roll, payload, actor)


@router.patch("/rolls/{roll}/model")
@router.put("/rolls/{roll}/model")
def patch_model(
    roll: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request)
    action = str(payload.get("action") or payload.get("op") or "activate").lower()
    with tx() as db:
        if action in {"review", "ack", "acknowledge"}:
            return analytics.review_candidate(db, roll, payload, actor)
        return analytics.activate(db, roll, payload, actor)


@router.post("/rolls/{roll}/model/{signature}/enable")
def enable_named_model(
    roll: str,
    signature: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request, signature)
    with tx() as db:
        return analytics.activate(db, roll, payload, actor)


@router.post("/model-runs/{signature}/enable")
def enable_global_model(signature: str, request: Request, body: dict | None = Body(default=None), actor=admin):
    payload = _activation_payload(body, request, signature)
    with tx() as db:
        row = db.one("SELECT roll_code FROM model_runs WHERE signature=%s", (signature,))
        if not row:
            raise HTTPException(404, "模型版本不存在。")
        return analytics.activate(db, row["roll_code"], payload, actor)


@router.post("/rolls/{roll}/model/{signature}/review")
@router.post("/rolls/{roll}/model/{signature}/acknowledge")
@router.post("/rolls/{roll}/model/versions/{signature}/review")
def review_named_model(
    roll: str,
    signature: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request, signature)
    with tx() as db:
        return analytics.review_candidate(db, roll, payload, actor)


@router.post("/rolls/{roll}/model/{signature}/activate")
@router.post("/rolls/{roll}/model/versions/{signature}/activate")
@router.post("/rolls/{roll}/model/version/{signature}/activate")
@router.post("/rolls/{roll}/model/runs/{signature}/activate")
def activate_named_model(
    roll: str,
    signature: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request, signature)
    with tx() as db:
        return analytics.activate(db, roll, payload, actor)


@router.put("/rolls/{roll}/model/{signature}/active")
def put_named_active_model(
    roll: str,
    signature: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request, signature)
    with tx() as db:
        return analytics.activate(db, roll, payload, actor)


@router.post("/model-runs/{signature}/activate")
def activate_global_model(
    signature: str,
    request: Request,
    body: dict | None = Body(default=None),
    actor=admin,
):
    payload = _activation_payload(body, request, signature)
    with tx() as db:
        row = db.one("SELECT roll_code FROM model_runs WHERE signature=%s", (signature,))
        if not row:
            raise HTTPException(404, "模型版本不存在。")
        return analytics.activate(db, row["roll_code"], payload, actor)


@router.get("/rolls/{roll}/sealouts", dependencies=[read])
def list_sealouts(roll: str):
    with tx() as db:
        return db.all("SELECT * FROM sealouts WHERE roll_code=%s ORDER BY closed_at DESC,code", (roll,))


@router.post("/rolls/{roll}/sealouts", status_code=201)
def sealout(roll: str, values: CloseoutInput, actor=write):
    with tx() as db:
        return closeout.register(db, roll, values, actor)
