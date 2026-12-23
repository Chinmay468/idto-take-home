"""Current production integration (v2): POST /screen, one charge per registry check."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Any

import httpx
from fastapi import Body, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE_PER_CHECK = 6.00
REG_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("regcheck")

app = FastAPI(title="Registry check service v2")
http = httpx.Client(timeout=45)

_state_lock = threading.Lock()
LEDGER: list[dict[str, Any]] = []
SUBMISSION_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
IN_FLIGHT: dict[tuple[str, str], dict[str, Any]] = {}


def mask_registration_number(reg_no: str) -> str:
    return f"{reg_no[:2]}{'*' * 10}{reg_no[-3:]}"


def normalize_ddmmyyyy(raw_date: Any) -> str | None:
    """Parse DD/MM/YYYY or YYYY-MM-DD and format as DD/MM/YYYY for /screen compatibility."""
    if not isinstance(raw_date, str):
        return None
    val = raw_date.strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(val, fmt).strftime("%d/%m/%Y")
        except ValueError:
            continue
    return None


def parse_entity(entity: Any, reg_no: str) -> dict[str, str] | None:
    """Parse provider entity (PascalCase or snake_case) into the /screen data shape."""
    if not isinstance(entity, dict):
        return None
    entity_name = entity.get("EntityName") or entity.get("entity_name")
    raw_date = entity.get("IncorpDate") or entity.get("incorp_date")
    entity_status = entity.get("EntityStatus") or entity.get("entity_status")

    incorp_date = normalize_ddmmyyyy(raw_date)
    if (
        not isinstance(entity_name, str)
        or not entity_name.strip()
        or not isinstance(entity_status, str)
        or not entity_status.strip()
        or incorp_date is None
    ):
        return None

    return {
        "registration_number": reg_no,
        "entity_name": entity_name,
        "incorporated_on": incorp_date,
        "entity_status": entity_status,
    }


def book_charge(org_id: str, submission_id: str | None) -> None:
    LEDGER.append({"org_id": org_id, "submission_id": submission_id, "amount": PRICE_PER_CHECK})
    log.info("charge_booked org=%s submission_id=%s amount=%.2f", org_id, submission_id, PRICE_PER_CHECK)


def _call_provider(reg_no: str, call_id: str) -> tuple[str | None, str, dict[str, Any] | None]:
    started = time.monotonic()
    try:
        resp = http.post(
            f"{PROVIDER_URL}/api/v3/entity/fetch",
            json={"brn": reg_no},
            headers={"X-Call-Id": call_id},
        )
    except httpx.TimeoutException:
        log.warning("source_timeout elapsed_ms=%d", int((time.monotonic() - started) * 1000))
        return "REGISTRY_TIMEOUT", "The registry provider did not answer in time.", None
    except httpx.HTTPError as exc:
        log.warning("source_http_error type=%s elapsed_ms=%d", type(exc).__name__, int((time.monotonic() - started) * 1000))
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None

    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info("source_reply http=%d elapsed_ms=%d", resp.status_code, elapsed_ms)

    if resp.status_code == 429:
        return "REGISTRY_THROTTLED", "The registry provider throttled the request.", None
    if resp.status_code != 200:
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None

    try:
        body = resp.json()
    except ValueError:
        log.warning("source_invalid_json http=%d elapsed_ms=%d", resp.status_code, elapsed_ms)
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None

    if not isinstance(body, dict):
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None

    state = body.get("state")
    if state == "FAILED":
        code = body.get("code")
        if code == "E117":
            return "MALFORMED_REQUEST", "Registration number was rejected by the registry.", None
        if code == "E388":
            return "REGISTRY_THROTTLED", "The registry provider throttled the request.", None
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None

    if state == "DONE":
        if "entity" not in body:
            return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None
        entity = body["entity"]
        if entity is None:
            return "NO_MATCH", "No company matches this registration number.", None
        parsed = parse_entity(entity, reg_no)
        if parsed is None:
            return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None
        return None, "Company found.", parsed

    return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None


@app.exception_handler(RequestValidationError)
def handle_validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
    return envelope("MALFORMED_REQUEST", "Invalid or incomplete request.", billed=False)


@app.exception_handler(StarletteHTTPException)
def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    if exc.status_code in (400, 422):
        return envelope("MALFORMED_REQUEST", "Invalid or incomplete request.", billed=False)
    return envelope("REGISTRY_FAILURE", "Request could not be processed.", billed=False)


@app.exception_handler(Exception)
def handle_unexpected_exception(_request: Request, exc: Exception) -> JSONResponse:
    log.error("unhandled_error type=%s", type(exc).__name__)
    return envelope("REGISTRY_FAILURE", "The registry lookup could not be completed.", billed=False)


@app.post("/screen")
def check(
    payload: Any = Body(None),
    x_org_id: str | None = Header(None),
    x_submission_id: str | None = Header(None),
) -> JSONResponse:
    # 1. Validate request and normalize registration_number once before anything else.
    if not isinstance(x_org_id, str) or not x_org_id.strip():
        return envelope("MALFORMED_REQUEST", "Missing required header X-Org-Id.", billed=False)
    org_id = x_org_id.strip()

    if not isinstance(payload, dict):
        return envelope("MALFORMED_REQUEST", "Request body must be a JSON object.", billed=False)

    raw_reg = payload.get("registration_number")
    if not isinstance(raw_reg, str):
        return envelope("MALFORMED_REQUEST", "registration_number must be a string.", billed=False)

    if "director_name" in payload and payload["director_name"] is not None and not isinstance(payload["director_name"], str):
        return envelope("MALFORMED_REQUEST", "director_name must be a string.", billed=False)

    reg_no = raw_reg.strip().upper()
    if not REG_PATTERN.match(reg_no):
        return envelope("MALFORMED_REQUEST", "Invalid registration_number format.", billed=False)

    submission_id = x_submission_id.strip() if isinstance(x_submission_id, str) and x_submission_id.strip() else None
    normalized_body = {**payload, "registration_number": reg_no}
    reg_masked = mask_registration_number(reg_no)

    log.info("request received org=%s submission_id=%s reg_masked=%s", org_id, submission_id, reg_masked)

    # 2. Without submission_id, run directly and bill only on success.
    if submission_id is None:
        call_id = f"{org_id}:{uuid.uuid4().hex}"
        error_code, message, data = _call_provider(reg_no, call_id)
        billed = error_code in SUCCESS_CODES
        if billed:
            with _state_lock:
                book_charge(org_id, None)
        return envelope(error_code, message, data, billed=billed)

    # 3. With submission_id, deduplicate completed and in-flight requests.
    key = (org_id, submission_id)
    while True:
        with _state_lock:
            cached = SUBMISSION_CACHE.get(key)
            if cached is not None:
                if cached["body"] != normalized_body:
                    return envelope(
                        "SUBMISSION_CONFLICT",
                        "X-Submission-Id was already used with a different request body.",
                        billed=False,
                    )
                return envelope(
                    cached["error_code"],
                    cached["message"],
                    cached["data"],
                    billed=False,
                    replayed=True,
                )

            inflight = IN_FLIGHT.get(key)
            if inflight is not None:
                if inflight["body"] != normalized_body:
                    return envelope(
                        "SUBMISSION_CONFLICT",
                        "X-Submission-Id is already in use with a different request body.",
                        billed=False,
                    )
                wait_event = inflight["event"]
                leader = False
            else:
                inflight = {"body": normalized_body, "event": threading.Event(), "result": None}
                IN_FLIGHT[key] = inflight
                leader = True

        if not leader:
            wait_event.wait()
            result = inflight["result"]
            if result is not None:
                return envelope(
                    result["error_code"],
                    result["message"],
                    result["data"],
                    billed=False,
                    replayed=True,
                )
            continue

        call_id = f"{org_id}:{submission_id}:{uuid.uuid4().hex}"
        try:
            error_code, message, data = _call_provider(reg_no, call_id)
            billed = error_code in SUCCESS_CODES
        except Exception:
            with _state_lock:
                IN_FLIGHT.pop(key, None)
                inflight["event"].set()
            raise

        with _state_lock:
            if billed:
                result = {"error_code": error_code, "message": message, "data": data}
                SUBMISSION_CACHE[key] = {"body": normalized_body, **result}
                book_charge(org_id, submission_id)
                inflight["result"] = result
            IN_FLIGHT.pop(key, None)
            inflight["event"].set()

        return envelope(error_code, message, data, billed=billed)


@app.get("/charge-log")
def charges(x_org_id: str = Header(...)):
    with _state_lock:
        return [row for row in LEDGER if row["org_id"] == x_org_id]
