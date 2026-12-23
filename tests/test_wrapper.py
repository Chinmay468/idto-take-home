"""Tests for Part 1: wrapper/app.py (POST /v1/validate and GET /v1/billing)."""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.helpers import assert_envelope

VALID_PC = "27BRKN2014PC481"
VALID_LL = "33DNBR2017LL219"
VALID_PB = "27BRKN2018PB100"
NO_MATCH_REG = "27BRKN2014PC310"
STRUCK_OFF_REG = "27BRKN2014PC555"
PROVIDER_REJECT_REG = "00BRKN2014PC481"  # Passes regex, provider returns E117
PROVIDER_E214_REG = "27BRKN2014PC777"    # Provider returns E214


def test_validate_company_found_pc(wrapper, provider):
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": "  27brkn2014pc481  ", "purpose": "vendor onboarding"},
        headers={"X-Org-Id": "org_demo", "X-Submission-Id": "s-1"},
    )
    body = assert_envelope(resp, http_status=200, error_code=None, billed=True)
    assert body["data"] == {
        "registration_number_masked": "27**********481",
        "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
        "incorporated_on": "2014-03-17",
        "entity_status": "LIVE",
    }
    assert "purpose" not in body["data"]
    assert provider.get("/_usage").json()["billable_calls"] == 1


def test_validate_company_found_llp_snake_case_and_iso_date(wrapper):
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_LL},
        headers={"X-Org-Id": "org_demo", "X-Submission-Id": "s-llp"},
    )
    body = assert_envelope(resp, http_status=200, error_code=None, billed=True)
    assert body["data"] == {
        "registration_number_masked": "33**********219",
        "entity_name": "QUORVIN TEXTILES LLP",
        "incorporated_on": "2017-03-17",
        "entity_status": "LIVE",
    }


def test_validate_company_struck_off(wrapper):
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": STRUCK_OFF_REG},
        headers={"X-Org-Id": "org_demo"},
    )
    body = assert_envelope(resp, http_status=200, error_code=None, billed=True)
    assert body["data"]["entity_status"] == "STRUCK_OFF"


def test_validate_no_match(wrapper, provider):
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": NO_MATCH_REG},
        headers={"X-Org-Id": "org_demo"},
    )
    body = assert_envelope(resp, http_status=200, error_code="NO_MATCH", billed=True)
    assert body["data"] is None
    assert provider.get("/_usage").json()["billable_calls"] == 1


@pytest.mark.parametrize(
    "headers,content",
    [
        ({}, '{"registration_number": "27BRKN2014PC481"}'),  # missing X-Org-Id
        ({"X-Org-Id": "   "}, '{"registration_number": "27BRKN2014PC481"}'),  # blank X-Org-Id
        ({"X-Org-Id": "org_demo"}, ""),  # missing body
        ({"X-Org-Id": "org_demo"}, "{not-json"),  # malformed JSON
        ({"X-Org-Id": "org_demo"}, '["not-a-dict"]'),  # JSON array
        ({"X-Org-Id": "org_demo"}, "{}"),  # missing registration_number
        ({"X-Org-Id": "org_demo"}, '{"registration_number": 12345}'),  # non-string reg_no
        ({"X-Org-Id": "org_demo"}, '{"registration_number": "INVALID"}'),  # fails regex
        ({"X-Org-Id": "org_demo"}, '{"registration_number": "27BRKN2014PC481", "purpose": 123}'),  # non-string purpose
    ],
)
def test_validate_malformed_requests_never_call_provider(wrapper, provider, headers, content):
    resp = wrapper.post(
        "/v1/validate",
        content=content,
        headers={"Content-Type": "application/json", **headers},
    )
    assert_envelope(resp, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 0


def test_validate_provider_rejects_number_e117(wrapper, provider):
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": PROVIDER_REJECT_REG},
        headers={"X-Org-Id": "org_demo"},
    )
    assert_envelope(resp, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 0


def test_validate_provider_throttled(wrapper, provider):
    provider.post("/_mode/ratelimit")
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC},
        headers={"X-Org-Id": "org_demo"},
    )
    assert_envelope(resp, http_status=429, error_code="REGISTRY_THROTTLED", billed=False)


def test_validate_provider_failures(wrapper, provider):
    # Provider E214
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": PROVIDER_E214_REG},
        headers={"X-Org-Id": "org_demo"},
    )
    assert_envelope(resp, http_status=502, error_code="REGISTRY_FAILURE", billed=False)

    # Provider outage (503 HTML)
    provider.post("/_mode/outage")
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC},
        headers={"X-Org-Id": "org_demo"},
    )
    assert_envelope(resp, http_status=502, error_code="REGISTRY_FAILURE", billed=False)

    # Provider malformed JSON (truncated)
    provider.post("/_mode/malformed")
    resp = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC},
        headers={"X-Org-Id": "org_demo"},
    )
    assert_envelope(resp, http_status=502, error_code="REGISTRY_FAILURE", billed=False)


def test_billing_endpoint_and_missing_org_header(wrapper):
    # Missing X-Org-Id returns MALFORMED_REQUEST envelope
    resp = wrapper.get("/v1/billing")
    assert_envelope(resp, http_status=400, error_code="MALFORMED_REQUEST", billed=False)

    # Two billable validations (one found, one NO_MATCH) + one error (not billed)
    wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC},
        headers={"X-Org-Id": "org_demo", "X-Submission-Id": "s-1"},
    )
    wrapper.post(
        "/v1/validate",
        json={"registration_number": NO_MATCH_REG},
        headers={"X-Org-Id": "org_demo"},
    )
    wrapper.post(
        "/v1/validate",
        json={"registration_number": PROVIDER_E214_REG},
        headers={"X-Org-Id": "org_demo", "X-Submission-Id": "s-err"},
    )

    bill_resp = wrapper.get("/v1/billing", headers={"X-Org-Id": "org_demo"})
    assert bill_resp.status_code == 200
    assert bill_resp.json() == {
        "org_id": "org_demo",
        "currency": "INR",
        "total": "12.00",
        "charges": [
            {"submission_id": "s-1", "error_code": None, "amount": "6.00"},
            {"submission_id": None, "error_code": "NO_MATCH", "amount": "6.00"},
        ],
    }


def test_submission_id_replay_and_conflict(wrapper, provider):
    h = {"X-Org-Id": "org_demo", "X-Submission-Id": "sub-1"}

    first = wrapper.post(
        "/v1/validate",
        json={"registration_number": " 27brkn2014pc481 ", "purpose": "onboarding"},
        headers=h,
    )
    first_body = assert_envelope(first, http_status=200, error_code=None, billed=True)

    # Same body (after trimming/uppercasing reg_no) -> replay, not billed, no second provider call
    replay = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC, "purpose": "onboarding"},
        headers=h,
    )
    replay_body = assert_envelope(replay, http_status=200, error_code=None, billed=False, replayed=True)
    assert replay_body["data"] == first_body["data"]
    assert provider.get("/_usage").json()["billable_calls"] == 1
    assert wrapper.get("/v1/billing", headers={"X-Org-Id": "org_demo"}).json()["total"] == "6.00"

    # Different registration_number -> SUBMISSION_CONFLICT
    conflict_reg = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PB, "purpose": "onboarding"},
        headers=h,
    )
    assert_envelope(conflict_reg, http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)

    # Different purpose -> SUBMISSION_CONFLICT (every other field compared exactly)
    conflict_purpose = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC, "purpose": "renewal"},
        headers=h,
    )
    assert_envelope(conflict_purpose, http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)

    # Invalid request with known submission_id -> 400 (validation runs before lookup)
    bad = wrapper.post(
        "/v1/validate",
        json={"registration_number": "BAD"},
        headers=h,
    )
    assert_envelope(bad, http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_submission_id_scoped_per_org(wrapper, provider):
    r1 = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_PC},
        headers={"X-Org-Id": "org_a", "X-Submission-Id": "shared-id"},
    )
    assert_envelope(r1, http_status=200, error_code=None, billed=True)

    r2 = wrapper.post(
        "/v1/validate",
        json={"registration_number": VALID_LL},
        headers={"X-Org-Id": "org_b", "X-Submission-Id": "shared-id"},
    )
    b2 = assert_envelope(r2, http_status=200, error_code=None, billed=True)
    assert b2["data"]["entity_name"] == "QUORVIN TEXTILES LLP"
    assert provider.get("/_usage").json()["billable_calls"] == 2


def test_submission_id_errors_not_remembered(wrapper, provider):
    h = {"X-Org-Id": "org_demo", "X-Submission-Id": "sub-retry"}
    provider.post("/_mode/outage")
    err = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=h)
    assert_envelope(err, http_status=502, error_code="REGISTRY_FAILURE", billed=False)

    provider.post("/_mode/normal")
    ok = wrapper.post("/v1/validate", json={"registration_number": VALID_PC}, headers=h)
    assert_envelope(ok, http_status=200, error_code=None, billed=True)
    assert wrapper.get("/v1/billing", headers={"X-Org-Id": "org_demo"}).json()["total"] == "6.00"


def test_inflight_submission_id_coalescing(wrapper, provider, monkeypatch):
    import wrapper.app as wrapper_app

    entered = threading.Event()
    release = threading.Event()
    orig_post = wrapper_app.http.post

    def slow_post(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return orig_post(*args, **kwargs)

    monkeypatch.setattr(wrapper_app.http, "post", slow_post)

    headers = {"X-Org-Id": "org_demo", "X-Submission-Id": "sub-concurrent"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(wrapper.post, "/v1/validate", json={"registration_number": VALID_PC}, headers=headers)
        assert entered.wait(timeout=5)
        f2 = pool.submit(wrapper.post, "/v1/validate", json={"registration_number": VALID_PC}, headers=headers)
        # Give f2 a moment to block on the in-flight event
        threading.Event().wait(0.1)
        release.set()
        r1, r2 = f1.result(), f2.result()

    bodies = [r1.json(), r2.json()]
    assert sorted(b["billed"] for b in bodies) == [False, True]
    assert sum(1 for b in bodies if b.get("replayed") is True) == 1
    assert provider.get("/_usage").json()["billable_calls"] == 1
    assert wrapper.get("/v1/billing", headers={"X-Org-Id": "org_demo"}).json()["total"] == "6.00"


def test_inflight_submission_id_retries_fresh_if_first_errors(wrapper, provider, monkeypatch):
    import wrapper.app as wrapper_app

    entered = threading.Event()
    release = threading.Event()
    calls = 0
    orig_post = wrapper_app.http.post

    def fail_then_succeed(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            release.wait(timeout=5)
            provider.post("/_mode/malformed")
            resp = orig_post(*args, **kwargs)
            provider.post("/_mode/normal")
            return resp
        return orig_post(*args, **kwargs)

    monkeypatch.setattr(wrapper_app.http, "post", fail_then_succeed)

    headers = {"X-Org-Id": "org_demo", "X-Submission-Id": "sub-err-wait"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(wrapper.post, "/v1/validate", json={"registration_number": VALID_PC}, headers=headers)
        assert entered.wait(timeout=5)
        f2 = pool.submit(wrapper.post, "/v1/validate", json={"registration_number": VALID_PC}, headers=headers)
        threading.Event().wait(0.1)
        release.set()
        r1, r2 = f1.result(), f2.result()

    assert_envelope(r1, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert_envelope(r2, http_status=200, error_code=None, billed=True)
    assert wrapper.get("/v1/billing", headers={"X-Org-Id": "org_demo"}).json()["total"] == "6.00"


def test_logs_never_leak_sensitive_data(wrapper, caplog):
    with caplog.at_level(logging.INFO, logger="wrapper"):
        resp = wrapper.post(
            "/v1/validate",
            json={"registration_number": VALID_PC, "purpose": "secret_purpose_token"},
            headers={"X-Org-Id": "org_demo", "X-Submission-Id": "s-log"},
        )
    assert resp.status_code == 200
    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert VALID_PC not in log_text
    assert "secret_purpose_token" not in log_text
    assert "HaldenCorporateData" not in log_text
    assert "QUORVIN TEXTILES" not in log_text
    assert "27**********481" in log_text
