# Root Cause Analysis: Ticket #5823 (Nightly Verification Failures & Overbilling)

**Date:** 2026-11-28  
**Service:** Registry check service v2 (`service/app.py`, `POST /screen`)  
**Reported by:** Sorrel Capital (`org_sorrel`)  
**Additional affected customer identified:** `org_brightferry`

---

## 1. Executive Summary

Sorrel Capital reported nightly server errors on Thursday 26 Nov and Friday 27 Nov 2026, plus 44 billed checks for an 18-business Friday batch. Our service was not down; the incident was caused by four interacting issues:

1. **Silent upstream schema change for LLPs** between Thu 26 Nov 14:59 and Fri 27 Nov 01:03 caused unhandled `KeyError: 'EntityName'` (HTTP 500) on every LLP lookup.
2. **Unconditional billing in `finally: book_charge(...)` and `source_fault(billed=True)`** charged customers for HTTP 500 crashes and upstream `FAILED` (`E214`) 502s.
3. **Recurring upstream outage/maintenance window (~02:00–02:15)** returned HTTP 503 HTML, surfaced as HTTP 502.
4. **No idempotency on `X-Submission-Id` (and no `X-Call-Id` sent upstream)** multiplied Sorrel's 4× retries into 5× erroneous charges and 30 unnecessary billable upstream calls.
5. **Secondary security/compliance finding:** `service/app.py` logs full registration numbers, director names, and raw upstream response bodies in plaintext.

---

## 2. Timeline (All Times Service Local)

| Time | Event | Log Evidence |
|---|---|---|
| 2026-11-25 18:32:06 | `regcheck` v2.9.4 started (`workers=1`). | L1 |
| 2026-11-26 00:50–03:27 | `org_sorrel` Thu batch (16 businesses, 28 calls). All 5 LLPs succeed with PascalCase (`EntityName`, `IncorpDate`). | L2–103 (e.g., L6–9 `SRL-7305`) |
| 2026-11-26 02:04–02:14 | Upstream returns HTTP 503 HTML; `SRL-7323` and `SRL-7326` fail 5× each with HTTP 502 (0 billed). | L30–59 |
| 2026-11-26 02:34:49–54 | `SRL-7332` (`24VRDL2019PC777`) gets upstream `FAILED`/`E214`; returns 502 but bills 5× (INR 30.00). | L64–83 |
| 2026-11-26 09:54–14:59 | `org_brightferry` daytime calls (6 businesses, including 3 LLPs). Last PascalCase LLP reply at 14:59:07 (`BFL-243`). | L104–127 (L124–127) |
| 2026-11-26 14:59 – 2026-11-27 01:03 | **Upstream silently switches LLP payload to snake_case + ISO date** (`entity_name`, `incorp_date: YYYY-MM-DD`, `entity_status`). | L125 vs L133 |
| 2026-11-27 00:54–03:37 | `org_sorrel` Fri batch (18 businesses, 54 calls). 6 LLPs crash 5× each with `KeyError` (30× HTTP 500, all billed). `SRL-7451` (`E214`) fails 5× with 502 (all billed). | L128–479 |
| 2026-11-27 02:02–02:13 | Upstream returns HTTP 503 HTML again; `SRL-7442` and `SRL-7445` fail 5× each with HTTP 502 (0 billed). | L279–308 |
| 2026-11-27 11:02–15:53 | `org_brightferry` daytime calls (7 businesses): 2 LLPs crash with 500 (`BFL-245`, `BFL-248`) and 1 `E214` 502 (`BFL-247`), all 3 erroneously billed. | L480–521 (L488–512) |

---

## 3. Impact

| Customer | Window | Total Calls | Failed Calls | Legitimate Charges | Erroneous Charges | Refund Due (INR 6.00/call) |
|---|---|---:|---:|---:|---:|---:|
| `org_sorrel` | Thu 26 Nov (16 businesses) | 28 | 15 (10× 502 outage, 5× 502 E214) | 13 (INR 78.00) | 5 (5× E214) | **INR 30.00** |
| `org_sorrel` | Fri 27 Nov (18 businesses) | 54 | 45 (30× 500 LLP, 10× 502 outage, 5× 502 E214) | 9 (INR 54.00) | 35 (30× 500 + 5× E214) | **INR 210.00** |
| `org_brightferry` | Fri 27 Nov (7 businesses) | 7 | 3 (2× 500 LLP, 1× 502 E214) | 4 (INR 24.00) | 3 (2× 500 + 1× E214) | **INR 18.00** |
| **Total** | **26–27 Nov** | **89** | **63** | **26 (INR 156.00)** | **43** | **INR 258.00** |

*Reconciling Sorrel's Friday dashboard (44 charges for 18 businesses):* 9 legitimate `200 OK` checks (including 1 `NO_MATCH`, `SRL-7466` at L431) + 30 crashed LLP attempts (`6 × 5`) + 5 failed `E214` attempts (`1 × 5`) + 0 outage attempts (`2 × 5`) = **44 charges** (INR 264.00 total; INR 210.00 overbilled).

*Upstream cost impact:* Because the provider returned `"state": "DONE"` on all 30 crashed `org_sorrel` LLP attempts and 2 `org_brightferry` LLP attempts without `X-Call-Id` deduplication, Halden Corporate Data billed us for 32 lookups that we failed to serve.

---

## 4. Root Causes & Evidence

### RC1: Fragile LLP Response Parsing (`KeyError: 'EntityName'` -> HTTP 500)
- **Code:** `service/app.py:63-64` directly accesses `entity["EntityName"]`, `entity["IncorpDate"]`, and `entity["EntityStatus"]`.
- **Evidence:** On 26 Nov (L7, L125) Halden returned PascalCase keys and `DD/MM/YYYY` dates for LLPs. Starting 27 Nov (L133, L182, L231, L310, L379, L436, L489, L506), Halden returned `{"entity_name": ..., "incorp_date": "YYYY-MM-DD", "entity_status": ...}` for `LL` entities, triggering `KeyError: 'EntityName'` (e.g., `SRL-7430` at L181–224, `BFL-245` at L488–495).

### RC2: Unconditional Billing on Failures (`finally: book_charge`)
- **Code:** `service/app.py:52-68` places `book_charge(x_org_id, x_submission_id)` in a `finally:` block, and line 54 passes `billed=True` to `source_fault(billed=True)` when `body.get("state") == "FAILED"`.
- **Evidence:** Every `KeyError` 500 still logged `charge_booked` before raising (e.g., `SRL-7424` L134–139, `SRL-7430` L183–188, `BFL-245` L490–495). Every `E214` 502 also logged `charge_booked` (e.g., `SRL-7332` L64–83, `SRL-7451` L354–373, `BFL-247` L501–504).

### RC3: Recurring Upstream Outage Window (~02:00–02:15)
- **Evidence:** Halden returned HTTP 503 HTML (`Service Unavailable`) on both Thu 26 Nov (`02:04:39–02:14:04`, L30–59) and Fri 27 Nov (`02:02:52–02:13:30`, L279–308, including ticket example `SRL-7442`). Sorrel's 1-second retry loop exhausted all 5 attempts within ~6 seconds, well inside the ~15-minute outage.

### RC4: Missing Request Idempotency (`X-Submission-Id` Ignored)
- **Code:** `service/app.py:42-46` accepts `X-Submission-Id` only for logging/ledger metadata, does not cache/coalesce by `(org_id, submission_id)`, and omits `X-Call-Id` when calling upstream.
- **Evidence:** Repeated calls with identical `X-Submission-Id` (e.g., `SRL-7430` L181/190/199/208/217, `SRL-7451` L354/358/362/366/370) all hit upstream and were charged 5 times.

### RC5: Sensitive Data Logged in Plaintext & Missing Input/Error Normalization
- **Code:** `service/app.py:43-48` logs raw `registration_number`, `director_name`, and raw provider `resp.text` (exposing PII and provider name `HaldenCorporateData`). It also lacks registration number normalization/validation and JSON error handling (`resp.json()` on line 51 would raise unhandled `JSONDecodeError` on truncated replies).

---

## 5. Fix Implemented (Part 3)

Patched `service/app.py` (while preserving the `/screen` response contract including `DD/MM/YYYY` `incorporated_on`):
1. **Schema-tolerant entity parser:** Accepts both PascalCase (`EntityName`, `IncorpDate`, `EntityStatus`) and snake_case (`entity_name`, `incorp_date`, `entity_status`), converting ISO `YYYY-MM-DD` dates back to `DD/MM/YYYY` for `/screen`, and returning `502 REGISTRY_FAILURE` (`billed: false`) if required fields are missing or JSON is malformed.
2. **Bill only on success:** Removed `finally: book_charge(...)`. Charges are recorded exclusively on `error_code in (None, "NO_MATCH")` and never on `FAILED`, `5xx`, or exceptions.
3. **Idempotency & in-flight coalescing:** Added `(org_id, submission_id)` caching (replays return `billed: false, replayed: true` without re-calling upstream; mismatched bodies return `409 SUBMISSION_CONFLICT`; errors are not cached) plus in-flight request coalescing.
4. **Validation & error mapping:** Trim/uppercase `registration_number` once before use, validate format before calling upstream (`400 MALFORMED_REQUEST`), map `E117` -> `400 MALFORMED_REQUEST` and `429`/`E388` -> `429 REGISTRY_THROTTLED`, and return all errors in the standard envelope.
5. **Safe logging:** Masked registration numbers (`27**********481`), removed `director_name` and raw provider `resp.text` from all log lines.

---

## 6. Prevention & Follow-up Actions

1. **Refunds:** Issue credits of **INR 240.00** to `org_sorrel` (40 calls) and **INR 18.00** to `org_brightferry` (3 calls), and notify `org_brightferry` proactively.
2. **Regression & contract tests:** Added regression tests covering every root cause above (LLP snake_case parsing, zero billing on 500/502/E214, idempotency replay/conflict, safe logs, malformed input/JSON).
3. **Alerting & monitoring:** Add alerts on any `5xx` rate > 1% or any unparsed upstream schema change, and monitor the 02:00–02:15 upstream maintenance window (plus adopt the v1 wrapper's timeouts, retries, and circuit breaker).
4. **Provider follow-up:** Contact Halden Corporate Data regarding unannounced LLP schema changes, recurring 02:00–02:15 503 maintenance windows, and `E214` errors.
