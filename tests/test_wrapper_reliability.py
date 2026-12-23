"""Tests for Part 4: timeouts, total budget, safe retries, and circuit breaker."""

import time

import httpx

from tests.helpers import assert_envelope

VALID_PC = "27BRKN2014PC481"
HEADERS = {"X-Org-Id": "org_demo"}


def test_single_attempt_timeout_returns_504_without_retrying(wrapper, monkeypatch):
    import wrapper.app as wrapper_app

    calls = 0
    seen_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_timeouts.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("provider stalled", request=request)

    monkeypatch.setattr(wrapper_app, "http", httpx.Client(transport=httpx.MockTransport(handler)))

    resp = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=HEADERS)
    assert_envelope(resp, http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert calls == 1  # Never retried on timeout to prevent double provider billing
    assert seen_timeouts[0] <= 3.5


def test_total_budget_enforced_across_retries(wrapper, monkeypatch):
    import wrapper.app as wrapper_app

    calls = 0
    seen_timeouts: list[float] = []
    monkeypatch.setattr(wrapper_app, "ATTEMPT_TIMEOUT_SECONDS", 3.5)
    monkeypatch.setattr(wrapper_app, "TOTAL_BUDGET_SECONDS", 0.35)
    monkeypatch.setattr(wrapper_app, "RETRY_BACKOFF_BASE", 0.2)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_timeouts.append(request.extensions["timeout"]["read"])
        time.sleep(0.15)
        return httpx.Response(502, json={"error": "bad gateway"})

    monkeypatch.setattr(wrapper_app, "http", httpx.Client(transport=httpx.MockTransport(handler)))

    started = time.monotonic()
    resp = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=HEADERS)
    elapsed = time.monotonic() - started

    assert_envelope(resp, http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert calls == 1  # Second retry skipped because remaining budget <= backoff
    assert elapsed < 0.6
    assert seen_timeouts[0] <= 0.35


def test_retries_recover_from_transient_502_with_single_billable_call(wrapper, monkeypatch):
    import wrapper.app as wrapper_app

    monkeypatch.setattr(wrapper_app, "RETRY_BACKOFF_BASE", 0.01)
    call_ids: list[str] = []
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        call_ids.append(request.headers["x-call-id"])
        if attempts < 3:
            return httpx.Response(502, json={"error": "bad gateway"})
        return httpx.Response(
            200,
            json={
                "state": "DONE",
                "entity": {
                    "EntityName": "QUORVIN TEXTILES PRIVATE LIMITED",
                    "IncorpDate": "17/03/2014",
                    "EntityStatus": "LIVE",
                },
                "ref": "HCD-PC481",
                "source": "HaldenCorporateData",
            },
        )

    monkeypatch.setattr(wrapper_app, "http", httpx.Client(transport=httpx.MockTransport(handler)))

    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC},
        headers={**HEADERS, "X-Submission-Id": "sub-flaky"},
    )
    body = assert_envelope(resp, http_status=200, error_code=None, billed=True)
    assert body["data"]["entity_name"] == "QUORVIN TEXTILES PRIVATE LIMITED"
    assert attempts == 3
    assert len(set(call_ids)) == 1  # Same X-Call-Id reused across 5xx retries
    assert wrapper.get("/v1/billing", headers=HEADERS).json()["total"] == "6.00"


def test_ratelimit_429_is_never_retried(wrapper, provider):
    provider.post("/_mode/ratelimit")
    resp = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=HEADERS)
    assert_envelope(resp, http_status=429, error_code="REGISTRY_THROTTLED", billed=False)
    # Provider bills every throttled call; must only have been called once.
    assert provider.get("/_usage").json()["billable_calls"] == 1
    assert wrapper.get("/v1/billing", headers=HEADERS).json()["total"] == "0.00"


def test_circuit_breaker_opens_on_outage_and_recovers(wrapper, provider, monkeypatch):
    import wrapper.app as wrapper_app

    monkeypatch.setattr(wrapper_app, "RETRY_BACKOFF_BASE", 0.005)
    monkeypatch.setattr(wrapper_app, "CB_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(wrapper_app, "CB_RECOVERY_SECONDS", 0.15)

    provider.post("/_mode/outage")

    # First 2 requests fail with 502 and trip the breaker.
    r1 = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=HEADERS)
    assert_envelope(r1, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    r2 = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=HEADERS)
    assert_envelope(r2, http_status=502, error_code="REGISTRY_FAILURE", billed=False)

    # Third request fails fast with 503 REGISTRY_DOWN without calling the provider.
    called_while_open = False
    orig_post = wrapper_app.http.post

    def spy_post(*args, **kwargs):
        nonlocal called_while_open
        called_while_open = True
        return orig_post(*args, **kwargs)

    monkeypatch.setattr(wrapper_app.http, "post", spy_post)
    r3 = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=HEADERS)
    assert_envelope(r3, http_status=503, error_code="REGISTRY_DOWN", billed=False)
    assert called_while_open is False

    # After cooldown + provider recovery, half-open probe succeeds and closes breaker.
    provider.post("/_mode/normal")
    time.sleep(0.18)
    r4 = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=HEADERS)
    assert_envelope(r4, http_status=200, error_code=None, billed=True)
    assert called_while_open is True
