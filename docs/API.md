# Business Verification Wrapper API (v1)

Standardized HTTP JSON API for verifying registered business entities.

## Base URL

```text
http://127.0.0.1:8001
```

## Authentication & Common Headers

| Header | Required | Description |
|---|---|---|
| `X-Org-Id` | Yes | Your organization identifier. Missing or blank returns `400 MALFORMED_REQUEST`. |
| `X-Submission-Id` | Optional (`POST /v1/validate`) | Client-generated idempotency key scoped to your `X-Org-Id`. |
| `Content-Type` | Yes (`POST /v1/validate`) | `application/json` |

---

## Endpoints

### 1. `POST /v1/validate`

Validates a 15-character business registration number and returns normalized company details.

#### Request Body

```json
{
  "registration_number": "27BRKN2014PC481",
  "purpose": "vendor onboarding"
}
```

- `registration_number` (string, required): Trimmed and uppercased before validation. Must match `^[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}$`.
- `purpose` (string, optional): Free text for your own workflow tracking. Never forwarded upstream and never echoed back.

#### Standard Response Envelope

Every response (including 4xx/5xx validation errors) uses this exact envelope:

```json
{
  "status": "success",
  "error_code": null,
  "message": "Company found.",
  "data": {
    "registration_number_masked": "27**********481",
    "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
    "incorporated_on": "2014-03-17",
    "entity_status": "LIVE"
  },
  "billed": true
}
```

- `registration_number_masked`: First 2 and last 3 characters kept; middle 10 replaced with `*`.
- `incorporated_on`: Always normalized to `YYYY-MM-DD`.
- `replayed`: Present and `true` only when serving a cached/coalesced result for a repeated `X-Submission-Id` (in which case `"billed": false`).

#### No Match Example (`HTTP 200`, billed)

```json
{
  "status": "success",
  "error_code": "NO_MATCH",
  "message": "No company matches this registration number.",
  "data": null,
  "billed": true
}
```

#### Error Example (`HTTP 400`, not billed)

```json
{
  "status": "error",
  "error_code": "MALFORMED_REQUEST",
  "message": "Invalid registration_number format.",
  "data": null,
  "billed": false
}
```

---

### 2. `GET /v1/billing`

Returns recorded charges for your organization (`X-Org-Id` required). Returns plain JSON (not wrapped in the response envelope); missing `X-Org-Id` returns the `400 MALFORMED_REQUEST` envelope.

#### Response Example (`HTTP 200`)

```json
{
  "org_id": "org_demo",
  "currency": "INR",
  "total": "12.00",
  "charges": [
    {"submission_id": "s-1", "error_code": null, "amount": "6.00"},
    {"submission_id": null, "error_code": "NO_MATCH", "amount": "6.00"}
  ]
}
```

---

## Error Codes & Billing

A validation costs **INR 6.00** and is billed **only when `"billed": true`**.

| Outcome | `error_code` | HTTP | `billed` | Client Action |
|---|---|---:|---|---|
| Company found | `null` | 200 | `true` | Done |
| Valid format, no company on register | `NO_MATCH` | 200 | `true` | Done (no match) |
| Invalid input, missing `X-Org-Id`, bad JSON, or rejected number | `MALFORMED_REQUEST` | 400 | `false` | Fix request; do not retry |
| `X-Submission-Id` reused with a different body | `SUBMISSION_CONFLICT` | 409 | `false` | Use a new `X-Submission-Id` |
| Upstream registry throttled the request | `REGISTRY_THROTTLED` | 429 | `false` | Retry later with backoff |
| Upstream registry error or unusable payload | `REGISTRY_FAILURE` | 502 | `false` | Retry with backoff & same `X-Submission-Id` |
| Upstream registry circuit open (fail fast) | `REGISTRY_DOWN` | 503 | `false` | Retry after cooldown (15s+) |
| Upstream registry did not respond in time | `REGISTRY_TIMEOUT` | 504 | `false` | Retry with backoff & same `X-Submission-Id` |

---

## Idempotency (`X-Submission-Id`)

- Keys are scoped to `(X-Org-Id, X-Submission-Id)`.
- Input validation runs before idempotency lookup (invalid requests always return `400`).
- Repeating a successful lookup (`null` or `NO_MATCH`) with the same body (after trimming/uppercasing `registration_number`; all other fields compared exactly) returns the original result with `"billed": false` and `"replayed": true`.
- Concurrent requests with the same `(X-Org-Id, X-Submission-Id)` and body wait for the in-flight request and receive its result as a replay (one charge total). If the first request errors, the waiter makes a fresh attempt.
- Errors are never cached: retrying after a `429`/`502`/`503`/`504` with the same `X-Submission-Id` performs a fresh attempt.

## Timeouts, Retries & Circuit Breaker

- **Per-attempt timeout:** 3.5 seconds. **Total request budget:** 11 seconds.
- **Internal retries:** Up to 2 automatic retries (3 attempts total, exponential backoff 0.25s / 0.5s) on transient upstream `5xx` and connection errors only.
- **No internal retries** on `429` (throttled), `504` (timeout), malformed `200`, or `4xx` errors so neither you nor our upstream account is ever double-billed.
- **Circuit breaker:** After 3 consecutive upstream outage/timeout failures, the wrapper fails fast with `503 REGISTRY_DOWN` for 15 seconds, then allows a single half-open probe to restore traffic.
