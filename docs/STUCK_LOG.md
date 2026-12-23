# Stuck Log

## 1. Why did Thursday's batch succeed while Friday's batch crashed on LLPs?
- **What I was trying to do:** Establish the exact root cause and timeline for `org_sorrel`'s HTTP 500 errors in `support/service.log`.
- **What I tried in order:**
  1. Grouped all non-200 requests in `service.log` by status code and saw 30 `KeyError: 'EntityName'` crashes on Friday night (all LLPs) and zero on Thursday night.
  2. Initially assumed Thursday's batch simply contained no LLP registration numbers.
  3. Printed every `request received` line chronologically and noticed `LL` registration numbers *were* present on Thursday (`SRL-7305` L6, `SRL-7317` L22, `BFL-243` L124) and all returned HTTP 200.
- **How I got unstuck:** Read the raw `source_reply` lines at L7, L125, and L133 side by side. That proved the upstream provider silently switched LLP responses from PascalCase + `DD/MM/YYYY` to snake_case + `YYYY-MM-DD` between Thu 14:59 and Fri 01:03.
- **What I would try next:** Add schema-drift alerting on unexpected/missing keys so upstream payload changes page engineering before a batch runs.

## 2. Preventing double provider billing on retries and timeouts (`X-Call-Id`)
- **What I was trying to do:** Design Part 4's retry policy and `X-Call-Id` strategy so neither the customer nor our partner account is ever double-billed.
- **What I tried in order:**
  1. Considered forwarding the customer's `X-Submission-Id` directly as `X-Call-Id` and retrying on timeouts and 5xx.
  2. Re-read `PROVIDER_DOCS.md` and `mock_provider.py`: provider `X-Call-Id` is scoped globally to our partner account (not per org), timed-out keys are not guaranteed to be stored (docs say send a new `X-Call-Id`), `mock_provider.py` increments `billable_calls` *before* sleeping in `slow` mode and *before* truncating in `malformed` mode, and `E388` (429) is also billed on every attempt.
- **How I got unstuck:** Scoped `X-Call-Id` per logical lookup (`{org_id}:{submission_id}:{uuid}`), reused the same `X-Call-Id` only across `5xx`/connect retries, and explicitly disabled retries on timeouts (`ReadTimeout`), `429`/`E388`, and malformed `200` responses.
- **What I would try next:** If the provider adds idempotent timeout handling in a future API version, re-evaluate retrying timeouts with the same `X-Call-Id`.

## 3. Part 4 retries broke an existing Part 1 in-flight concurrency test
- **What I was trying to do:** Run the full test suite after adding Part 4's retry loop to `wrapper/app.py`.
- **What I tried in order:**
  1. Ran `pytest -v`; 37/38 passed, and `test_inflight_submission_id_retries_fresh_if_first_errors` failed because request 1 returned `200 OK` instead of `502`.
  2. Checked the captured log output: request 1 hit `503` in `outage` mode, switched back to `normal`, and Part 4's retry loop automatically retried attempt 2 and succeeded!
- **How I got unstuck:** Changed call 1 in that test from `outage` (retryable 503) to `malformed` (non-retryable 502) so request 1 genuinely errors and request 2's fresh-attempt path is exercised cleanly.
- **What I would try next:** Add an explicit test verifying that an in-flight waiter also benefits from a leader's successful internal retry on transient 502s.
