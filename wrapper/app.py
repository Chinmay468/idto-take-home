"""Standardized business verification wrapper API (v1)."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx
from fastapi import Body, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE_PER_CHECK = Decimal("6.00")
REG_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}$")

# Reliability settings (Part 4)
ATTEMPT_TIMEOUT_SECONDS = 3.5
TOTAL_BUDGET_SECONDS = 11.0
MAX_RETRIES = 2  # up to 3 attempts total on retryable 5xx / connect errors
RETRY_BACKOFF_BASE = 0.25  # seconds (0.25s, 0.5s)

# Circuit breaker settings (Part 4 bonus)
CB_FAILURE_THRESHOLD = 3
CB_RECOVERY_SECONDS = 15.0

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("wrapper")

app = FastAPI(title="Business verification wrapper API v1")
http = httpx.Client(timeout=ATTEMPT_TIMEOUT_SECONDS)

_state_lock = threading.Lock()
BILLING_LEDGER: dict[str, list[dict[str, Any]]] = {}
SUBMISSION_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
IN_FLIGHT: dict[tuple[str, str], dict[str, Any]] = {}


class CircuitBreaker:
    """Minimal 3-state circuit breaker (closed -> open -> half-open)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.consecutive_failures = 0
        self.opened_until = 0.0
        self.probe_in_flight = False

    def allow_request(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if self.opened_until == 0.0:
                return True
            if now < self.opened_until:
                return False
            # Cooldown elapsed: allow a single half-open probe.
            if self.probe_in_flight:
                return False
            self.probe_in_flight = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0
            self.opened_until = 0.0
            self.probe_in_flight = False

    def record_failure(self) -> None:
        now = time.monotonic()
        with self._lock:
            self.probe_in_flight = False
            self.consecutive_failures += 1
            if self.consecutive_failures >= CB_FAILURE_THRESHOLD or self.opened_until > 0.0:
                self.opened_until = now + CB_RECOVERY_SECONDS


circuit_breaker = CircuitBreaker()


def mask_registration_number(reg_no: str) -> str:
    """Keep first 2 and last 3 characters; replace the middle 10 with '*'."""
    return f"{reg_no[:2]}{'*' * 10}{reg_no[-3:]}"


def normalize_date(raw_date: Any) -> str | None:
    """Parse DD/MM/YYYY or YYYY-MM-DD into YYYY-MM-DD, returning None if invalid."""
    if not isinstance(raw_date, str):
        return None
    val = raw_date.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(val, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_entity(entity: Any, reg_no: str) -> dict[str, str] | None:
    """Normalize provider entity payload (PascalCase or snake_case) into standard data shape."""
    if not isinstance(entity, dict):
        return None
    entity_name = entity.get("EntityName") or entity.get("entity_name")
    raw_date = entity.get("IncorpDate") or entity.get("incorp_date")
    entity_status = entity.get("EntityStatus") or entity.get("entity_status")

    incorp_date = normalize_date(raw_date)
    if (
        not isinstance(entity_name, str)
        or not entity_name.strip()
        or not isinstance(entity_status, str)
        or not entity_status.strip()
        or incorp_date is None
    ):
        return None

    return {
        "registration_number_masked": mask_registration_number(reg_no),
        "entity_name": entity_name,
        "incorporated_on": incorp_date,
        "entity_status": entity_status,
    }


def _record_charge(org_id: str, submission_id: str | None, error_code: str | None) -> None:
    """Record a single billable validation in the in-memory ledger (caller holds _state_lock)."""
    BILLING_LEDGER.setdefault(org_id, []).append(
        {
            "submission_id": submission_id,
            "error_code": error_code,
            "amount": f"{PRICE_PER_CHECK:.2f}",
        }
    )


def _single_provider_attempt(
    reg_no: str, call_id: str, timeout: float
) -> tuple[str | None, str, dict[str, Any] | None, bool, bool]:
    """Execute one provider HTTP call.

    Returns: (error_code, message, data, retryable, counts_as_outage)
    """
    started = time.monotonic()
    try:
        resp = http.post(
            f"{PROVIDER_URL}/api/v3/entity/fetch",
            json={"brn": reg_no},
            headers={"X-Call-Id": call_id},
            timeout=timeout,
        )
    except httpx.TimeoutException:
        log.warning("provider_timeout elapsed_ms=%d", int((time.monotonic() - started) * 1000))
        # Do NOT retry timeouts: provider docs state timed-out keys are not stored,
        # so retrying could cause double provider billing.
        return "REGISTRY_TIMEOUT", "The registry provider did not answer in time.", None, False, True
    except httpx.HTTPError as exc:
        log.warning("provider_http_error type=%s elapsed_ms=%d", type(exc).__name__, int((time.monotonic() - started) * 1000))
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None, True, True

    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info("provider_reply http=%d elapsed_ms=%d", resp.status_code, elapsed_ms)

    if resp.status_code == 429:
        # Never retry throttled responses: provider bills every E388 response.
        return "REGISTRY_THROTTLED", "The registry provider throttled the request. Please retry later.", None, False, False
    if resp.status_code >= 500:
        # Safe to retry 5xx with the same X-Call-Id (provider did not bill or complete).
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None, True, True
    if resp.status_code != 200:
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None, False, False

    try:
        body = resp.json()
    except ValueError:
        log.warning("provider_invalid_json http=%d elapsed_ms=%d", resp.status_code, elapsed_ms)
        # Do NOT retry malformed 200: provider may have already counted it as DONE/billed.
        return "REGISTRY_FAILURE", "The registry provider returned an unusable response.", None, False, False

    if not isinstance(body, dict):
        return "REGISTRY_FAILURE", "The registry provider returned an unusable response.", None, False, False

    state = body.get("state")
    if state == "FAILED":
        code = body.get("code")
        if code == "E117":
            return "MALFORMED_REQUEST", "Registration number was rejected by the registry.", None, False, False
        if code == "E388":
            return "REGISTRY_THROTTLED", "The registry provider throttled the request. Please retry later.", None, False, False
        return "REGISTRY_FAILURE", "The registry lookup could not be completed.", None, False, False

    if state == "DONE":
        if "entity" not in body:
            return "REGISTRY_FAILURE", "The registry provider returned an unusable response.", None, False, False
        entity = body["entity"]
        if entity is None:
            return "NO_MATCH", "No company matches this registration number.", None, False, False
        parsed = parse_entity(entity, reg_no)
        if parsed is None:
            return "REGISTRY_FAILURE", "The registry provider returned an unusable response.", None, False, False
        return None, "Company found.", parsed, False, False

    return "REGISTRY_FAILURE", "The registry provider returned an unusable response.", None, False, False


def _call_provider(reg_no: str, call_id: str) -> tuple[str | None, str, dict[str, Any] | None]:
    """Call the upstream provider with circuit breaker, per-attempt timeout, total budget, and safe retries."""
    if not circuit_breaker.allow_request():
        log.warning("circuit_open failing_fast=True")
        return "REGISTRY_DOWN", "The registry provider is temporarily unavailable. Please retry later.", None

    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
    last_error: tuple[str | None, str, dict[str, Any] | None] = (
        "REGISTRY_FAILURE",
        "The registry lookup could not be completed.",
        None,
    )
    outage_failure = False

    for attempt in range(MAX_RETRIES + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            circuit_breaker.record_failure()
            return "REGISTRY_TIMEOUT", "The registry provider did not answer in time.", None

        attempt_timeout = min(ATTEMPT_TIMEOUT_SECONDS, remaining)
        error_code, message, data, retryable, counts_as_outage = _single_provider_attempt(
            reg_no, call_id, attempt_timeout
        )
        last_error = (error_code, message, data)
        outage_failure = counts_as_outage

        if not retryable:
            if counts_as_outage:
                circuit_breaker.record_failure()
            else:
                circuit_breaker.record_success()
            return error_code, message, data

        if attempt < MAX_RETRIES:
            backoff = RETRY_BACKOFF_BASE * (2 ** attempt)
            remaining_after = deadline - time.monotonic()
            if remaining_after <= backoff:
                circuit_breaker.record_failure()
                return "REGISTRY_TIMEOUT", "The registry provider did not answer in time.", None
            time.sleep(backoff)

    if outage_failure:
        circuit_breaker.record_failure()
    return last_error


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
    return envelope("REGISTRY_FAILURE", "An internal error occurred.", billed=False)


@app.post("/v1/validate")
def validate(
    payload: Any = Body(None),
    x_org_id: str | None = Header(None),
    x_submission_id: str | None = Header(None),
) -> JSONResponse:
    # 1. Request validation always runs before submission_id lookup.
    if not isinstance(x_org_id, str) or not x_org_id.strip():
        return envelope("MALFORMED_REQUEST", "Missing required header X-Org-Id.", billed=False)
    org_id = x_org_id.strip()

    if not isinstance(payload, dict):
        return envelope("MALFORMED_REQUEST", "Request body must be a JSON object.", billed=False)

    raw_reg = payload.get("registration_number")
    if not isinstance(raw_reg, str):
        return envelope("MALFORMED_REQUEST", "registration_number must be a string.", billed=False)

    if "purpose" in payload and payload["purpose"] is not None and not isinstance(payload["purpose"], str):
        return envelope("MALFORMED_REQUEST", "purpose must be a string.", billed=False)

    reg_no = raw_reg.strip().upper()
    if not REG_PATTERN.match(reg_no):
        return envelope("MALFORMED_REQUEST", "Invalid registration_number format.", billed=False)

    submission_id = x_submission_id.strip() if isinstance(x_submission_id, str) and x_submission_id.strip() else None
    normalized_body = {**payload, "registration_number": reg_no}
    reg_masked = mask_registration_number(reg_no)

    log.info("validate_received org=%s submission_id=%s reg_masked=%s", org_id, submission_id, reg_masked)

    # 2. If no submission_id, execute directly without idempotency caching.
    if submission_id is None:
        call_id = f"{org_id}:{uuid.uuid4().hex}"
        error_code, message, data = _call_provider(reg_no, call_id)
        billed = error_code in SUCCESS_CODES
        if billed:
            with _state_lock:
                _record_charge(org_id, None, error_code)
        log.info(
            "validate_complete org=%s submission_id=None reg_masked=%s error_code=%s billed=%s replayed=False",
            org_id, reg_masked, error_code, billed,
        )
        return envelope(error_code, message, data, billed=billed)

    # 3. With submission_id: check cache, coalesce in-flight requests, or lead execution.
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
                log.info(
                    "validate_replay org=%s submission_id=%s reg_masked=%s error_code=%s",
                    org_id, submission_id, reg_masked, cached["error_code"],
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
                log.info(
                    "validate_inflight_replay org=%s submission_id=%s reg_masked=%s error_code=%s",
                    org_id, submission_id, reg_masked, result["error_code"],
                )
                return envelope(
                    result["error_code"],
                    result["message"],
                    result["data"],
                    billed=False,
                    replayed=True,
                )
            # First request errored; loop to make a fresh attempt.
            continue

        # Leader executes the provider lookup.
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
                _record_charge(org_id, submission_id, error_code)
                inflight["result"] = result
            IN_FLIGHT.pop(key, None)
            inflight["event"].set()

        log.info(
            "validate_complete org=%s submission_id=%s reg_masked=%s error_code=%s billed=%s replayed=False",
            org_id, submission_id, reg_masked, error_code, billed,
        )
        return envelope(error_code, message, data, billed=billed)


@app.get("/v1/billing")
def billing(x_org_id: str | None = Header(None)) -> JSONResponse:
    if not isinstance(x_org_id, str) or not x_org_id.strip():
        return envelope("MALFORMED_REQUEST", "Missing required header X-Org-Id.", billed=False)
    org_id = x_org_id.strip()
    with _state_lock:
        charges = list(BILLING_LEDGER.get(org_id, []))
    total = sum((Decimal(c["amount"]) for c in charges), Decimal("0.00"))
    return JSONResponse(
        {
            "org_id": org_id,
            "currency": "INR",
            "total": f"{total:.2f}",
            "charges": charges,
        }
    )
