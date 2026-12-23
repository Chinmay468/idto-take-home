"""Part 3 regression tests for service/app.py (POST /screen).

Each test is designed to fail on the original service/app.py on a behavioural
assertion (status code, billed flag, charges, or logs) and pass after the fix.
"""

import logging

from tests.helpers import assert_envelope

VALID_PC = "27BRKN2014PC481"
VALID_LL = "33DNBR2017LL219"
E214_REG = "24VRDL2019PC777"
E117_REG = "00BRKN2014PC481"


def test_regression_llp_snake_case_succeeds_with_ddmmyyyy_date(service):
    """RC1: LLP snake_case + ISO date payload must succeed and keep DD/MM/YYYY shape."""
    resp = service.post(
        "/screen",
        json={"registration_number": VALID_LL, "director_name": "TANVI MARKANDE"},
        headers={"X-Org-Id": "org_sorrel", "X-Submission-Id": "SRL-7430"},
    )
    body = assert_envelope(resp, http_status=200, error_code=None, billed=True)
    assert body["data"] == {
        "registration_number": VALID_LL,
        "entity_name": "QUORVIN TEXTILES LLP",
        "incorporated_on": "17/03/2017",
        "entity_status": "LIVE",
    }
    charges = service.get("/charge-log", headers={"X-Org-Id": "org_sorrel"}).json()
    assert len(charges) == 1


def test_regression_provider_failed_e214_not_billed(service):
    """RC2: Provider FAILED (E214) must return 502 with billed=False and zero charges."""
    resp = service.post(
        "/screen",
        json={"registration_number": E214_REG},
        headers={"X-Org-Id": "org_sorrel", "X-Submission-Id": "SRL-7451"},
    )
    assert_envelope(resp, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    charges = service.get("/charge-log", headers={"X-Org-Id": "org_sorrel"}).json()
    assert charges == []


def test_regression_malformed_provider_json_returns_502_not_billed(service, provider):
    """RC2/RC5: Truncated/unparseable provider JSON must return 502, not 500, and not bill."""
    provider.post("/_mode/malformed")
    resp = service.post(
        "/screen",
        json={"registration_number": VALID_PC},
        headers={"X-Org-Id": "org_sorrel", "X-Submission-Id": "SRL-MAL"},
    )
    assert_envelope(resp, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert service.get("/charge-log", headers={"X-Org-Id": "org_sorrel"}).json() == []


def test_regression_submission_id_replay_and_conflict(service, provider):
    """RC4: Replaying same X-Submission-Id + body must not re-bill or re-call provider; different body -> 409."""
    headers = {"X-Org-Id": "org_sorrel", "X-Submission-Id": "SRL-IDEM-1"}
    r1 = service.post("/screen", json={"registration_number": VALID_PC, "director_name": "RHEA DASTOOR"}, headers=headers)
    b1 = assert_envelope(r1, http_status=200, error_code=None, billed=True)

    r2 = service.post(
        "/screen",
        json={"registration_number": f"  {VALID_PC.lower()}  ", "director_name": "RHEA DASTOOR"},
        headers=headers,
    )
    b2 = assert_envelope(r2, http_status=200, error_code=None, billed=False, replayed=True)
    assert b2["data"] == b1["data"]
    assert provider.get("/_usage").json()["billable_calls"] == 1
    assert len(service.get("/charge-log", headers={"X-Org-Id": "org_sorrel"}).json()) == 1

    # Different director_name with same submission_id -> 409 SUBMISSION_CONFLICT
    r3 = service.post("/screen", json={"registration_number": VALID_PC, "director_name": "OTHER NAME"}, headers=headers)
    assert_envelope(r3, http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)


def test_regression_logs_redact_pii_and_raw_provider_body(service, caplog):
    """RC5: Logs must never contain full registration number, director name, or raw provider response."""
    with caplog.at_level(logging.INFO, logger="regcheck"):
        service.post(
            "/screen",
            json={"registration_number": VALID_PC, "director_name": "TANVI MARKANDE"},
            headers={"X-Org-Id": "org_sorrel", "X-Submission-Id": "SRL-LOG"},
        )
    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert VALID_PC not in log_text
    assert "TANVI MARKANDE" not in log_text
    assert "HaldenCorporateData" not in log_text


def test_regression_input_normalization_and_validation(service, provider):
    """RC5/Part 3: Trim/uppercase registration_number once; reject invalid format and E117 with 400 envelope."""
    ok = service.post(
        "/screen",
        json={"registration_number": f"  {VALID_PC.lower()}  "},
        headers={"X-Org-Id": "org_sorrel"},
    )
    body = assert_envelope(ok, http_status=200, error_code=None, billed=True)
    assert body["data"]["registration_number"] == VALID_PC

    bad_fmt = service.post(
        "/screen",
        json={"registration_number": "NOT-VALID"},
        headers={"X-Org-Id": "org_sorrel"},
    )
    assert_envelope(bad_fmt, http_status=400, error_code="MALFORMED_REQUEST", billed=False)

    e117 = service.post(
        "/screen",
        json={"registration_number": E117_REG},
        headers={"X-Org-Id": "org_sorrel"},
    )
    assert_envelope(e117, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 1
    assert len(service.get("/charge-log", headers={"X-Org-Id": "org_sorrel"}).json()) == 1


def test_regression_provider_throttled_returns_429_not_billed(service, provider):
    """Part 3: Provider 429/E388 must return 429 REGISTRY_THROTTLED with billed=False and zero charges."""
    provider.post("/_mode/ratelimit")
    resp = service.post(
        "/screen",
        json={"registration_number": VALID_PC},
        headers={"X-Org-Id": "org_sorrel"},
    )
    assert_envelope(resp, http_status=429, error_code="REGISTRY_THROTTLED", billed=False)
    assert service.get("/charge-log", headers={"X-Org-Id": "org_sorrel"}).json() == []
