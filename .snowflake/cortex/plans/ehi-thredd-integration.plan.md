# Plan: EHI Thredd Integration

## What's already there

The scoring service (`services/fraud_scorer/app.py`) already:
- Accepts the exact Thredd field names (`Cust_Ref`, `Merchant_Id`, `Token_Ref`, `IP_Address`, `Trans_Amount`, `Merch_Country`, `Trans_DateTime`) as defaults
- `config.yaml → payload_mapping` is pre-filled with these Thredd names
- The runbook shows the architecture: `Zilch EHI → POST /score → PrivateLink → SPCS`

What's missing is **a concrete adapter module and demo** showing Zilch exactly where and how to wire this into their existing Thredd handler.

---

## Deliverables

### 1. `integrations/thredd_ehi_adapter.py`

A self-contained module Zilch drops into their EHI codebase (or vendors directly).

```python
# How Zilch uses it in their existing handler:
from thredd_ehi_adapter import FraudScorerClient

scorer = FraudScorerClient(
    scoring_url=os.environ["SNOWFLAKE_SCORING_URL"],
    pat=os.environ["SNOWFLAKE_PAT"],
)

# Inside the authorization webhook handler:
result = scorer.score(thredd_event)
# result → {"fraud_probability": 0.82, "decision": "block", "timing": {...}}

if result["decision"] == "block":
    return auth_response(decline=True, reason="FRAUD_BLOCK")
elif result["decision"] == "flag":
    # Allow but add SCA step-up or flag for review
    return auth_response(approve=True, sca_required=True)
```

Key implementation details:
- `FraudScorerClient` wraps `requests.Session` with keep-alive (same pool pattern as the scoring service)
- `score(event)` maps Thredd fields directly — no transformation needed since defaults already match
- Configurable `timeout_ms` (default 4000ms — tight enough not to hold the auth thread)
- **Fail-open**: on any exception or timeout, logs a warning and returns `{"decision": "approve", "fraud_probability": None, "error": "..."}` — fraud scoring must never block a payment on service failure
- `health_check()` method for readiness probe in Zilch's deployment

### 2. `notebooks/nb07_ehi_integration.ipynb`

End-to-end demo notebook using real Zilch transaction data:

| Cell | What it does |
|---|---|
| Setup | Load config, get SPCS endpoint, set up auth headers |
| Section 7.1 | Single EHI event: sample 1 real row from `TXN_TABLE`, format as Thredd event, call `/score`, show response |
| Section 7.2 | Batch: sample 50 real rows, score all, show decision distribution (approve/flag/block) and p50/p99 latency |
| Section 7.3 | Card-testing burst: pick 1 real customer, send 10 rapid transactions at £1.00 each, watch `fraud_probability` escalate |
| Section 7.4 | Fail-open validation: deliberately call `/score` with wrong URL, verify adapter returns `approve` not an exception |

Uses `TXN_TABLE` and `PAYLOAD` from `config.py` — so it automatically uses Zilch's actual column names and field mappings without any hardcoding.

### 3. Runbook: Step 8 — "Wire Your EHI Handler"

Added after Step 7 in `ZILCH_RUNBOOK.md`:

```markdown
## Step 8: Wire Your EHI Handler

Copy `integrations/thredd_ehi_adapter.py` into your EHI codebase.

Set two environment variables in your EHI deployment:
- `SNOWFLAKE_SCORING_URL` — the PrivateLink endpoint from nb04
- `SNOWFLAKE_PAT` — a Snowflake PAT with FRAUD_MLOPS role

Add three lines to your Thredd authorization handler:

    result = scorer.score(thredd_event)
    if result["decision"] == "block":
        # decline
    elif result["decision"] == "flag":
        # step-up or queue for review

The adapter is fail-open: if the scoring service is unreachable, it logs and returns "approve" so no payment is blocked on infrastructure failure.
```

Also adds a note to "Check 3" in the validation checklist pointing to the real-data burst test in nb07.

### 4. Minor: Update runbook Check 3 burst test

The current hardcoded burst test uses `"BURST_TEST_CUST"` — a synthetic customer with no OFS history. The demo is more compelling if it uses a real customer ID from `TXN_TABLE` (their velocity features are already warm from training). Add a SQL snippet that fetches a high-frequency customer from real data.

---

## Files touched

| File | Change |
|---|---|
| `integrations/thredd_ehi_adapter.py` | **New** — drop-in adapter module |
| `notebooks/nb07_ehi_integration.ipynb` | **New** — EHI end-to-end demo |
| `docs/ZILCH_RUNBOOK.md` | **Update** — Step 8 + improved Check 3 |
