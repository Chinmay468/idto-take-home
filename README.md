# Business Verification Wrapper & Incident Remediation

Complete solution for Parts 1–6 (all must-do, should-do, and bonus circuit breaker items). Everything runs offline on Python 3.11+ against the local mock provider.

## How to Run Everything

### 1. Environment setup

```bash
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 2. Start servers (optional, for manual testing)

```bash
# Terminal 1: mock provider
uvicorn provider.mock_provider:app --port 9000

# Terminal 2: patched v2 service
PROVIDER_URL=http://127.0.0.1:9000 uvicorn service.app:app --port 8000

# Terminal 3: new v1 wrapper
PROVIDER_URL=http://127.0.0.1:9000 uvicorn wrapper.app:app --port 8001
```

### 3. Run the full test suite (offline, no servers needed)

```bash
pytest -v
```

---

## Documents

- [docs/API.md](docs/API.md) — Customer-facing API documentation (Part 6a)
- [docs/RCA.md](docs/RCA.md) — Engineering Root Cause Analysis for Ticket #5823 (Part 6b)
- [docs/CUSTOMER_REPLY.md](docs/CUSTOMER_REPLY.md) — Ready-to-paste customer email, <200 words (Part 6c)
- [docs/AI_USE.md](docs/AI_USE.md) — AI usage log (Part 5)
- [docs/STUCK_LOG.md](docs/STUCK_LOG.md) — Debugging / stuck log (Part 5)

---

## Design Decisions & Assumptions

1. **Provider `X-Call-Id` deduplication strategy:**
   - The provider scopes `X-Call-Id` globally to our partner account (not per customer), and stores keys even on `FAILED` or `malformed` replies. Forwarding raw `X-Submission-Id` would leak data across orgs if two customers pick `"SUB-1"`, and would stick failed results on later retries.
   - Instead, our wrapper/service enforces `(X-Org-Id, X-Submission-Id)` idempotency locally (including in-flight request coalescing via `threading.Lock` + `threading.Event`), and sends a unique scoped `X-Call-Id` (`{org_id}:{submission_id}:{uuid}` or `{org_id}:{uuid}`) per logical lookup attempt.
   - Across internal `5xx`/connect retries of the *same* logical attempt, we reuse the same `X-Call-Id` so the provider deduplicates if an upstream gateway failed after processing.
2. **Retry & timeout policy (Part 4):**
   - **Per-attempt timeout:** `3.5s`; **Total request budget:** `11.0s` (each attempt receives `min(3.5, remaining_budget)`, and backoff sleeps are skipped if remaining budget is insufficient).
   - **Retried (up to 2 retries = 3 attempts, backoff `0.25s`, `0.5s`):** HTTP `5xx` and network/connect errors only, where the provider has not billed us.
   - **Never retried:** `429`/`E388` (provider bills every throttled call), `ReadTimeout` (provider docs state timed-out keys are not stored, so retrying risks double provider billing), malformed `200` JSON (provider may have already billed `"state": "DONE"`), and `4xx`/`E117`/`E214`.
3. **Circuit breaker (Part 4 bonus):**
   - Minimal 3-state (`CLOSED` -> `OPEN` -> `HALF_OPEN`) breaker opens after `3` consecutive outage/timeout failures, fails fast with `503 REGISTRY_DOWN` (`billed: false`) for `15s`, then permits a single half-open probe to close the circuit on recovery.
4. **Backward compatibility for `/screen` (Part 3):**
   - Preserved `/screen`'s exact response shape (`data.registration_number` normalized/unmasked, `incorporated_on` formatted as `DD/MM/YYYY`) and `/charge-log`'s list shape while applying Part 1's validation, billing, idempotency, error envelope, and log redaction rules.
5. **Assumptions:**
   - In-memory state (`BILLING_LEDGER`, `SUBMISSION_CACHE`, `IN_FLIGHT`, `circuit_breaker`) is sufficient for this single-process offline exercise; in production these would live in Postgres + Redis.

---

## Part 3 Regression Tests: Before vs. After

### Before (against unmodified `service/app.py`, commit `a0b9a8d`)

```text
$ pytest tests/test_service_regression.py -v --tb=line
collected 7 items

tests/test_service_regression.py::test_regression_llp_snake_case_succeeds_with_ddmmyyyy_date FAILED [ 14%]
tests/test_service_regression.py::test_regression_provider_failed_e214_not_billed FAILED [ 28%]
tests/test_service_regression.py::test_regression_malformed_provider_json_returns_502_not_billed FAILED [ 42%]
tests/test_service_regression.py::test_regression_submission_id_replay_and_conflict FAILED [ 57%]
tests/test_service_regression.py::test_regression_logs_redact_pii_and_raw_provider_body FAILED [ 71%]
tests/test_service_regression.py::test_regression_input_normalization_and_validation FAILED [ 85%]
tests/test_service_regression.py::test_regression_provider_throttled_returns_429_not_billed FAILED [100%]

=========================== short test summary info ===========================
FAILED tests/test_service_regression.py::test_regression_llp_snake_case_succeeds_with_ddmmyyyy_date - AssertionError: Internal Server Error (500 on LLP KeyError)
FAILED tests/test_service_regression.py::test_regression_provider_failed_e214_not_billed - AssertionError: billed was True on 502 E214
FAILED tests/test_service_regression.py::test_regression_malformed_provider_json_returns_502_not_billed - AssertionError: Internal Server Error (500 on JSONDecodeError)
FAILED tests/test_service_regression.py::test_regression_submission_id_replay_and_conflict - AssertionError: replay billed twice & missing replayed=True
FAILED tests/test_service_regression.py::test_regression_logs_redact_pii_and_raw_provider_body - AssertionError: full registration_number / director_name / provider body logged
FAILED tests/test_service_regression.py::test_regression_input_normalization_and_validation - AssertionError: '  27brkn2014pc481  ' != '27BRKN2014PC481'
FAILED tests/test_service_regression.py::test_regression_provider_throttled_returns_429_not_billed - AssertionError: returned 502 REGISTRY_FAILURE instead of 429 REGISTRY_THROTTLED
======================== 7 failed, 1 warning in 1.34s =========================
```

### After (against patched `service/app.py`)

```text
$ pytest tests/test_service_regression.py -v
collected 7 items

tests/test_service_regression.py::test_regression_llp_snake_case_succeeds_with_ddmmyyyy_date PASSED [ 14%]
tests/test_service_regression.py::test_regression_provider_failed_e214_not_billed PASSED [ 28%]
tests/test_service_regression.py::test_regression_malformed_provider_json_returns_502_not_billed PASSED [ 42%]
tests/test_service_regression.py::test_regression_submission_id_replay_and_conflict PASSED [ 57%]
tests/test_service_regression.py::test_regression_logs_redact_pii_and_raw_provider_body PASSED [ 71%]
tests/test_service_regression.py::test_regression_input_normalization_and_validation PASSED [ 85%]
tests/test_service_regression.py::test_regression_provider_throttled_returns_429_not_billed PASSED [100%]

======================== 7 passed, 1 warning in 1.36s =========================
```

Full suite (`pytest -v`): **38 passed**.

---

## Real Time Spent & What Is Left

- **Real time spent:** ~3.5 hours across Parts 1–6 (including log investigation, before/after regression testing, reliability testing, and documentation).
- **What is left:** None of the must-do, should-do, or bonus requirements remain open. Optional production hardening (persistent Postgres/Redis storage for idempotency & billing, metrics/alerting hooks, real-server integration test) is out of scope for the offline take-home.
