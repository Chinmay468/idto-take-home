# AI Use Log

## Prompts That Mattered Most

1. **Starter & brief ingestion:** Asked the AI to extract `take-home-C-e799c263.zip`, inspect the brief PDF and every starter file (`mock_provider.py`, `PROVIDER_DOCS.md`, `service/app.py`, `envelope.py`, `conftest.py`, `ticket.md`), and map out all must-do, should-do, and bonus requirements before writing code.
2. **Part 1 wrapper design & concurrency:** Asked to implement `wrapper/app.py` using sync FastAPI endpoints with `threading.Lock` + `threading.Event` for in-flight `X-Submission-Id` coalescing, strict request validation before idempotency lookup, and schema-tolerant parsing for both PascalCase and snake_case provider payloads.
3. **Log forensics script (Part 2):** Asked for a Python script to parse all 521 lines of `support/service.log` by organization, date, submission ID, HTTP status, and charge events so every number in `docs/RCA.md` was verified programmatically rather than eyeballed.
4. **Before/after regression testing (Part 3):** Asked to write behavioural regression tests *before* editing `service/app.py`, verify all 7 fail on the original code on behaviour assertions (not import/attribute errors), and then patch `service/app.py` while preserving `/screen`'s `DD/MM/YYYY` contract.
5. **Safe retry & circuit breaker design (Part 4):** Asked to cross-check `PROVIDER_DOCS.md` and `mock_provider.py` billing rules before deciding which failure modes are safe to retry without double-billing.

## Where AI Output Was Wrong or Risky (and How I Caught It)

1. **Initial assumption about Thursday's batch having no LLPs:** During early Part 2 analysis, the initial hypothesis was that Thursday's batch succeeded simply because it had no LLPs. When we inspected the chronological request list in `support/service.log`, lines 6, 22, 60, 88, 100, and 124 showed LLPs *did* run on Thursday — and succeeded with PascalCase keys! Comparing L125 (`2026-11-26 14:59`, PascalCase) against L133 (`2026-11-27 01:03`, snake_case) revealed the actual root cause: an unannounced upstream LLP schema change overnight.
2. **PowerShell inline Python quoting:** An inline `python -c` command failed in Windows PowerShell 5.1 because regex groups inside double quotes were parsed as PowerShell subexpressions. Caught immediately from the stderr output and moved the log analyzer to a standalone script.
3. **Retry policy interacting with existing in-flight test:** Adding Part 4's automatic 503 retries caused the Part 1 `test_inflight_submission_id_retries_fresh_if_first_errors` test (which used `outage` mode for call 1) to auto-recover on call 1 instead of failing. Verified the trace, confirmed the retry behaviour was correct, and updated that test to use non-retryable `malformed` mode so both behaviours stay tested independently.

## What I Chose Not to Delegate to AI (and Why)

- **Final billing & refund reconciliation:** Manually cross-checked the exact per-night arithmetic (`9 + 30 + 5 = 44` for Friday, `13 + 5 = 18` for Thursday, plus `org_brightferry`'s 3 overbilled calls = INR 258.00 total) against raw log lines before putting refund amounts in the RCA and customer email.
- **Customer communication tone & redaction check:** Manually reviewed `docs/CUSTOMER_REPLY.md` to ensure it stays under 200 words, never names Halden Corporate Data, and contains zero personal data (no director names or registration numbers).
- **Git commit boundaries and submission checks:** Kept each Part in its own clean commit without squashing so the history matches the progression of work.
