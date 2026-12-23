Subject: Re: Ticket #5823 — Registry check errors and billing adjustment

Hi Sorrel Capital team,

Thank you for flagging this. Our servers were not down; we found three separate causes behind the errors and extra charges:

1. **LLP parsing bug (e.g. `SRL-7430`):** A format change in LLP registry records caused our parser to crash with 500 errors starting Friday morning.
2. **Billing bug on failed checks:** A bug in our billing logic still charged for failed lookups (including retries), which caused 35 erroneous charges on Friday night and 5 on Thursday night.
3. **Upstream maintenance window (e.g. `SRL-7442`):** The underlying business registry had brief unavailability between 02:00 and 02:15 both nights (not billed).

**What we did:**
- Fixed the LLP parser and deployed it so tonight's batch will succeed.
- Fixed our billing logic so failed checks are never billed, and added idempotency on `X-Submission-Id`.
- Initiated a full credit of **INR 240.00** (40 failed checks across Thursday and Friday).

**Recommended on your side:**
- Schedule your batch outside 02:00–02:15, or use exponential backoff (instead of 1-second retries) and keep sending the same `X-Submission-Id` on retries.

Best regards,  
Engineering Support
