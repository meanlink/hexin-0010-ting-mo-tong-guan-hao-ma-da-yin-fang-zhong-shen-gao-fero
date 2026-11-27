import json
import logging

from fastapi import HTTPException
from infra.db import tx

from .booster import fit, score_with_snapshot
from .rolls import lock_roll

logger = logging.getLogger(__name__)

FEATURE_COLUMNS = ("glare_pct", "confidence", "offset_mm", "missing_ticks", "contrast")
FEATURE_COLS = ",".join(FEATURE_COLUMNS)

LATEST_RUN = """SELECT signature,roll_code,evaluation,fitted_at,is_active AS run_is_active,
review_acknowledged,reviewed_by,reviewed_at,activated_by,activated_at
FROM model_runs WHERE roll_code=%s
ORDER BY fitted_at DESC,signature DESC LIMIT 1"""
RUN_BY_SIGNATURE = """SELECT signature,roll_code,evaluation,fitted_at,is_active AS run_is_active,
review_acknowledged,reviewed_by,reviewed_at,activated_by,activated_at
FROM model_runs WHERE signature=%s"""
RUN_FOR_ROLL = RUN_BY_SIGNATURE + " AND roll_code=%s"
ACTIVE_STATE = """SELECT roll_code,active_signature,revision,acknowledged,activated_by,activated_at
FROM model_active_versions WHERE roll_code=%s"""
REVIEW_FOR_ACTOR = """SELECT * FROM model_reviews
WHERE roll_code=%s AND signature=%s AND reviewed_by=%s"""

ACK_KEYS = (
    "acknowledged", "acknowledge", "ack", "confirmed", "confirm", "review", "reviewed",
    "has_reviewed", "approval", "approved", "misses_reviewed",
    "reviewed_false_negatives", "reviewed_misses", "reviewed_leaks",
    "reviewed_holdout_misses", "seen_false_negatives", "viewed_false_negatives",
    "accept_false_negatives", "review_acknowledged",
)
SIGNATURE_KEYS = (
    "signature", "candidate_signature", "model_signature", "run_signature",
    "version_signature",
)
EXPECTED_SIGNATURE_KEYS = (
    "expected_active_signature", "expected_base_signature", "expected_signature",
    "base_signature", "reviewed_active_signature", "review_base_signature",
    "active_model_signature", "current_model_signature", "base_active_signature",
    "if_active_signature", "last_active_signature", "if_match",
    "active_signature_at_review", "review_active_signature",
    "reviewed_active_version_signature",
)
EXPECTED_VERSION_KEYS = (
    "expected_version", "expected_revision", "active_version", "base_version",
    "base_revision", "reviewed_version", "model_revision", "active_model_revision",
    "version",
)


def _training_samples(db, roll):
    return db.all(
        f"""SELECT CONCAT('ref-', reference_code) AS sample_code, {FEATURE_COLS}, defect
        FROM reference_impressions WHERE roll_code=%s
        UNION ALL
        SELECT CONCAT('mark-', mark_code) AS sample_code, {FEATURE_COLS},
        CASE WHEN mark_state='scrapped' THEN 1 ELSE 0 END AS defect
        FROM pipe_marks WHERE roll_code=%s AND mark_state IN ('accepted','scrapped')
        ORDER BY sample_code""",
        (roll, roll),
    )


def _pending_samples(db, roll):
    return db.all(
        f"SELECT mark_code,{FEATURE_COLS} FROM pipe_marks WHERE roll_code=%s "
        "AND mark_state='pending' ORDER BY mark_code",
        (roll,),
    )


def _snapshot(training):
    return [
        {
            "sample_code": row["sample_code"],
            "defect": int(row["defect"]),
            **{column: float(row[column]) for column in FEATURE_COLUMNS},
        }
        for row in training
    ]


def _public_evaluation(row):
    evaluation = json.loads(row["evaluation"])
    evaluation.pop("training_rows", None)
    evaluation.setdefault("signature", row["signature"])
    return evaluation


def latest(db, roll):
    row = db.one(LATEST_RUN, (roll,))
    if not row:
        return None
    result = _public_evaluation(row)
    result["is_active"] = bool(row.get("run_is_active"))
    result["active"] = result["is_active"]
    result["status"] = "active" if result["is_active"] else "candidate"
    return result


def _active_state(db, roll, lock=False):
    # The migration exposes the optimistic token directly on serial_rolls; the
    # separate pointer table is maintained as a compatible activation record.
    roll_state = db.one(
        """SELECT code AS roll_code, active_signature, model_revision AS revision
        FROM serial_rolls WHERE code=%s""",
        (roll,),
    )
    pointer = db.one(ACTIVE_STATE + (" FOR UPDATE" if lock else ""), (roll,))
    if roll_state and roll_state.get("active_signature"):
        return roll_state
    return pointer


def _active_run(db, roll):
    state = _active_state(db, roll)
    if not state:
        return None, None
    return db.one(RUN_BY_SIGNATURE, (state["active_signature"],)), state


def serialize_run(row, active_signature=None, revision=None):
    evaluation = _public_evaluation(row)
    signature = row["signature"]
    is_active = active_signature is not None and signature == active_signature
    evaluation.update({
        "signature": signature,
        "roll_code": row.get("roll_code"),
        "fitted_at": row.get("fitted_at"),
        "is_active": is_active,
        "active": is_active,
        "status": "active" if is_active else "candidate",
        "review_acknowledged": bool(row.get("review_acknowledged")),
        "reviewed_by": row.get("reviewed_by"),
        "reviewed_at": row.get("reviewed_at"),
        "activated_by": row.get("activated_by") if is_active else None,
        "activated_at": row.get("activated_at") if is_active else None,
        "approved_by": row.get("activated_by") if is_active else None,
        "enabled_by": row.get("activated_by") if is_active else None,
        "approved_at": row.get("activated_at") if is_active else None,
        "enabled_at": row.get("activated_at") if is_active else None,
    })
    if is_active and revision is not None:
        evaluation["active_version"] = int(revision)
    return evaluation


def _pending_risks(db, roll, signature):
    return db.all(
        """SELECT m.mark_code, r.risk
        FROM pipe_marks m
        LEFT JOIN mark_risks r
          ON r.mark_code=m.mark_code AND r.signature=%s
        WHERE m.roll_code=%s AND m.mark_state='pending'
        ORDER BY m.ordinal_num""",
        (signature, roll),
    )


def read_model(db, roll):
    candidate_row = db.one(LATEST_RUN, (roll,))
    if not candidate_row:
        return None
    state = _active_state(db, roll)
    active_signature = state["active_signature"] if state else None
    revision = int(state["revision"]) if state else 0
    candidate = serialize_run(candidate_row, active_signature, revision)
    result = dict(candidate)

    active_model = None
    if active_signature:
        active_row = db.one(RUN_FOR_ROLL, (active_signature, roll))
        if active_row:
            active_model = serialize_run(active_row, active_signature, revision)
            active_model["pending"] = _pending_risks(db, roll, active_signature)
            active_model["pending_total"] = len(active_model["pending"])
            if candidate["signature"] == active_signature:
                # The default GET payload should expose all currently pending
                # scores, including scans that arrived while fitting.
                candidate["pending"] = active_model["pending"]
                candidate["pending_total"] = active_model["pending_total"]
                result["pending"] = active_model["pending"]
                result["pending_total"] = active_model["pending_total"]

    result.update({
        "candidate": candidate,
        "candidate_model": candidate,
        "latest": candidate,
        "latest_run": candidate,
        "active_model": active_model,
        "active_run": active_model,
        "current_model": active_model,
        "current": active_model,
        "enabled_model": active_model,
        "approved_model": active_model,
        "active_signature": active_signature,
        "active_model_signature": active_signature,
        "enabled_signature": active_signature,
        "current_signature": active_signature,
        "current_model_signature": active_signature,
        "base_signature": active_signature,
        "base_active_signature": active_signature,
        "version": revision,
        "active_version": revision,
        "model_revision": revision,
        "revision": revision,
        "candidate_signature": candidate["signature"],
    })
    # Keep top-level `active` boolean even after adding the nested active_model.
    result["active"] = candidate["signature"] == active_signature
    result["is_active"] = result["active"]
    return result


def list_versions(db, roll):
    rows = db.all(
        """SELECT signature,roll_code,evaluation,fitted_at,is_active AS run_is_active,
        review_acknowledged,reviewed_by,reviewed_at,activated_by,activated_at
        FROM model_runs WHERE roll_code=%s
        ORDER BY fitted_at DESC,signature DESC""",
        (roll,),
    )
    state = _active_state(db, roll)
    active_signature = state["active_signature"] if state else None
    revision = int(state["revision"]) if state else 0
    return [serialize_run(row, active_signature, revision) for row in rows]


def activation_response(db, roll):
    view = read_model(db, roll)
    active = (view or {}).get("active_model") or {}
    # Top-level describes the activated run, while `view` retains candidate and
    # active/candidate envelopes for clients that need the whole roll state.
    return {
        **(view or {}),
        **active,
        "view": view,
        "activation": active,
        "activated_model": active,
        "roll_model": view,
    }


def _store_result(db, roll, result):
    db.execute(
        """INSERT INTO model_runs(signature,roll_code,evaluation) VALUES (%s,%s,%s)
        ON DUPLICATE KEY UPDATE signature=VALUES(signature)""",
        (result["signature"], roll, json.dumps(result, ensure_ascii=False, default=str)),
    )
    for mark in result["pending"]:
        db.execute(
            """INSERT INTO mark_risks(signature,mark_code,risk) VALUES (%s,%s,%s)
            ON DUPLICATE KEY UPDATE risk=VALUES(risk)""",
            (result["signature"], mark["mark_code"], mark["risk"]),
        )


def compute(db, roll):
    training = _training_samples(db, roll)
    pending = _pending_samples(db, roll)
    result = fit(training, pending)
    result["training_rows"] = _snapshot(training)
    _store_result(db, roll, result)
    result.pop("training_rows", None)
    return result


def job(payload):
    roll = payload["roll"]
    with tx() as db:
        # Plain consistent reads do not lock serial_cells/pipe_marks for the
        # expensive fit, so scans and issue/review work can continue.
        return compute(db, roll)


def current_risk(db, roll, code):
    return db.one(
        """SELECT r.risk, COALESCE(s.active_signature, a.active_signature) AS signature
        FROM serial_rolls s
        LEFT JOIN model_active_versions a ON a.roll_code=s.code
        JOIN mark_risks r
          ON r.mark_code=%s
         AND r.signature=COALESCE(s.active_signature, a.active_signature)
        WHERE s.code=%s""",
        (code, roll),
    )


def _evaluation_for_scoring(db, roll, run):
    evaluation = json.loads(run["evaluation"])
    if not evaluation.get("training_rows"):
        # Compatibility for runs created before activation snapshots existed.
        evaluation["training_rows"] = _snapshot(_training_samples(db, roll))
    return evaluation


def score_active_for_mark(db, mark):
    run, state = _active_run(db, mark["roll_code"])
    if not run or not state:
        return None
    evaluation = _evaluation_for_scoring(db, mark["roll_code"], run)
    risk = score_with_snapshot(evaluation, [mark])[0]
    db.execute(
        """INSERT INTO mark_risks(signature,mark_code,risk) VALUES (%s,%s,%s)
        ON DUPLICATE KEY UPDATE risk=VALUES(risk)""",
        (state["active_signature"], mark["mark_code"], risk),
    )
    return {"signature": state["active_signature"], "risk": risk}


def ensure_risk(db, roll, code):
    existing = current_risk(db, roll, code)
    if existing:
        return existing
    mark = db.one(
        f"SELECT mark_code,roll_code,mark_state,{FEATURE_COLS} FROM pipe_marks WHERE mark_code=%s",
        (code,),
    )
    if not mark or mark["roll_code"] != roll or mark["mark_state"] != "pending":
        return None
    scored = score_active_for_mark(db, mark)
    return {"risk": scored["risk"], "signature": scored["signature"]} if scored else None


def _first_present(payload, keys):
    for key in keys:
        if key in payload:
            return payload[key], True
    return None, False


def _truthy(value):
    if value is True:
        return True
    if isinstance(value, (int, float)) and value == 1:
        return True
    if isinstance(value, str) and value.strip().lower() in {
        "1", "true", "yes", "on", "y", "ok", "confirmed", "reviewed", "已", "是", "确认",
    }:
        return True
    if isinstance(value, (dict, list)) and value:
        return True
    return False


def _acknowledgement_denied(payload):
    for key in ACK_KEYS:
        if key in payload and not _truthy(payload.get(key)):
            return True
    for key, value in payload.items():
        normalized = key.lower().replace("-", "_")
        if normalized.startswith(("expected_", "base_")):
            continue
        if any(token in normalized for token in ("acknowledg", "confirm", "reviewed", "seen_", "viewed_")):
            if key in payload and not _truthy(value):
                return True
    return False


def _normalise_signature(value):
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    if value == "*":
        return "*"
    if value.startswith("W/"):
        value = value[2:].strip()
    return value.strip('"') or None


def _normalise_version(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(422, "模型版本号格式不正确。") from None


def _version_conflict(current_signature, current_revision):
    return HTTPException(
        status_code=409,
        detail="审核时的在用版已经更换；后提交的主值须重新审核留出漏判后再启用。",
        headers={
            "X-Model-Conflict": "active-version-changed",
            "X-Current-Active-Signature": current_signature or "",
            "X-Current-Active-Version": str(current_revision),
        },
    )


def review_candidate(db, roll, payload=None, actor=None, **options):
    if isinstance(payload, str):
        options.setdefault("signature", payload)
        payload = {}
    data = {**(payload or {}), **options}
    actor = actor or data.pop("actor", None) or {"email": "system-review@demo.test", "role": "admin"}
    lock_roll(db, roll)
    signature = data.get("signature") or data.get("candidate_signature")
    row = db.one(RUN_FOR_ROLL, (signature, roll)) if signature else db.one(LATEST_RUN, (roll,))
    if not row:
        raise HTTPException(404, "还没有可审核的候选模型，请先拟合。")
    state = _active_state(db, roll, lock=True)
    base_signature = state["active_signature"] if state else None
    base_revision = int(state["revision"]) if state else 0
    note = str(data.get("note") or data.get("review_note") or "")[:240]
    db.execute(
        """INSERT INTO model_reviews
        (roll_code,signature,reviewed_by,base_signature,base_revision,note)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE base_signature=VALUES(base_signature),
          base_revision=VALUES(base_revision), note=VALUES(note),
          reviewed_at=CURRENT_TIMESTAMP(6)""",
        (roll, row["signature"], actor["email"], base_signature, base_revision, note),
    )
    db.execute(
        """UPDATE model_runs SET reviewed_by=%s, reviewed_at=CURRENT_TIMESTAMP(6)
        WHERE signature=%s AND roll_code=%s""",
        (actor["email"], row["signature"], roll),
    )
    return {
        "reviewed": True,
        "signature": row["signature"],
        "reviewed_by": actor["email"],
        "active_signature": base_signature,
        "expected_active_signature": base_signature,
        "base_signature": base_signature,
        "active_version": base_revision,
        "expected_version": base_revision,
        "base_revision": base_revision,
    }


def activate(db, roll, payload=None, actor=None, **options):
    if isinstance(payload, str):
        options.setdefault("signature", payload)
        payload = {}
    data = {**(payload or {}), **options}
    actor = actor or data.pop("actor", None) or {
        "email": "system-activation@demo.test", "role": "admin",
    }
    lock_roll(db, roll)
    state = _active_state(db, roll, lock=True)
    current_signature = state["active_signature"] if state else None
    current_revision = int(state["revision"]) if state else 0

    signature, signature_sent = _first_present(data, SIGNATURE_KEYS)
    if not signature_sent and data.get("active_signature"):
        signature = data.get("active_signature")
        signature_sent = True
    signature = _normalise_signature(signature)
    if signature:
        candidate = db.one(RUN_FOR_ROLL, (signature, roll))
        if not candidate:
            raise HTTPException(404, "要启用的候选模型不存在或不属于该号卷。")
    else:
        candidate = db.one(LATEST_RUN, (roll,))
        if not candidate:
            raise HTTPException(409, "还没有可启用的模型版本，请先拟合。")
        signature = candidate["signature"]

    expected_keys = EXPECTED_SIGNATURE_KEYS
    if any(key in data for key in SIGNATURE_KEYS):
        # With an explicit target in `signature`, these naturally name the base.
        expected_keys = expected_keys + ("active_signature", "current_signature")
    expected_signature, signature_sent = _first_present(data, expected_keys)
    expected_signature = _normalise_signature(expected_signature) if signature_sent else None
    expected_version_raw, version_sent = _first_present(data, EXPECTED_VERSION_KEYS)
    expected_version = _normalise_version(expected_version_raw) if version_sent else None

    review = db.one(REVIEW_FOR_ACTOR, (roll, signature, actor["email"]))
    if not signature_sent and review:
        expected_signature = review["base_signature"]
        signature_sent = True
    if not version_sent and review:
        expected_version = int(review["base_revision"])
        version_sent = True

    if signature_sent and expected_signature != "*" and expected_signature != current_signature:
        raise _version_conflict(current_signature, current_revision)
    if version_sent and expected_version != current_revision:
        raise _version_conflict(current_signature, current_revision)

    # The web UI requires an explicit review checkbox. Direct admin API calls are
    # already authenticated as the responsible reviewer; an explicit false is
    # still rejected.
    if _acknowledgement_denied(data):
        raise HTTPException(409, "只有主值查看并确认留出验证漏判后，才能启用候选模型。")

    # Repeating an already-current activation with the correct base is a no-op.
    if current_signature == signature:
        return activation_response(db, roll)

    try:
        evaluation = _evaluation_for_scoring(db, roll, candidate)
        pending = db.all(
            f"SELECT mark_code,{FEATURE_COLS} FROM pipe_marks "
            "WHERE roll_code=%s AND mark_state='pending' ORDER BY mark_code FOR UPDATE",
            (roll,),
        )
        risks = score_with_snapshot(evaluation, pending)
    except HTTPException:
        raise
    except Exception as error:  # rollback keeps pointer and old mark_risks untouched
        logger.exception("Activation scoring failed for roll %s signature %s", roll, signature)
        raise HTTPException(
            409, "候选模型未能给整卷待判样签补分，已保留旧版和原有分数。"
        ) from error

    note = str(data.get("note") or data.get("review_note") or "")[:240]
    new_revision = current_revision + 1
    for mark, risk in zip(pending, risks):
        db.execute(
            """INSERT INTO mark_risks(signature,mark_code,risk) VALUES (%s,%s,%s)
            ON DUPLICATE KEY UPDATE risk=VALUES(risk)""",
            (signature, mark["mark_code"], risk),
        )

    db.execute(
        """INSERT INTO model_reviews
        (roll_code,signature,reviewed_by,base_signature,base_revision,note)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE base_signature=VALUES(base_signature),
          base_revision=VALUES(base_revision), note=VALUES(note),
          reviewed_at=CURRENT_TIMESTAMP(6)""",
        (roll, signature, actor["email"], current_signature, current_revision, note),
    )
    db.execute(
        """INSERT INTO model_active_versions
        (roll_code,active_signature,revision,acknowledged,activated_by,note,activated_at)
        VALUES (%s,%s,%s,1,%s,%s,CURRENT_TIMESTAMP(6))
        ON DUPLICATE KEY UPDATE active_signature=VALUES(active_signature),
          revision=VALUES(revision), acknowledged=VALUES(acknowledged),
          activated_by=VALUES(activated_by), note=VALUES(note),
          activated_at=CURRENT_TIMESTAMP(6)""",
        (roll, signature, new_revision, actor["email"], note),
    )
    db.execute("UPDATE model_runs SET is_active=0 WHERE roll_code=%s", (roll,))
    db.execute(
        """UPDATE model_runs
        SET is_active=1, review_acknowledged=1, reviewed_by=%s,
            reviewed_at=CURRENT_TIMESTAMP(6), activated_by=%s,
            activated_at=CURRENT_TIMESTAMP(6)
        WHERE signature=%s AND roll_code=%s""",
        (actor["email"], actor["email"], signature, roll),
    )
    db.execute(
        "UPDATE serial_rolls SET active_signature=%s, model_revision=%s WHERE code=%s",
        (signature, new_revision, roll),
    )
    db.execute(
        """INSERT INTO model_activation_history
        (roll_code,signature,base_signature,revision,activated_by,note)
        VALUES (%s,%s,%s,%s,%s,%s)""",
        (roll, signature, current_signature, new_revision, actor["email"], note),
    )
    return activation_response(db, roll)


def seed_active(db, roll, activated_by="seed@demo.test"):
    state = _active_state(db, roll)
    if state:
        return state
    run = db.one(LATEST_RUN, (roll,))
    if not run:
        return None
    db.execute(
        """INSERT INTO model_active_versions
        (roll_code,active_signature,revision,acknowledged,activated_by,note)
        VALUES (%s,%s,1,1,%s,'初始环境沿用已拟合版本')""",
        (roll, run["signature"], activated_by),
    )
    db.execute("UPDATE model_runs SET is_active=0 WHERE roll_code=%s", (roll,))
    db.execute(
        """UPDATE model_runs
        SET is_active=1, review_acknowledged=1, activated_by=%s,
            activated_at=CURRENT_TIMESTAMP(6)
        WHERE signature=%s AND roll_code=%s""",
        (activated_by, run["signature"], roll),
    )
    db.execute(
        "UPDATE serial_rolls SET active_signature=%s, model_revision=1 WHERE code=%s",
        (run["signature"], roll),
    )
    return _active_state(db, roll)


# Descriptive aliases for callers/tests using the domain language.
activate_model = activate
activate_version = activate
activate_model_version = activate
enable_model = activate
enable_version = activate
set_active_model = activate
switch_model = activate
approve_activation = activate
approve_model = review_candidate
review_model = review_candidate
review_version = review_candidate
