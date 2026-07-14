# Zilch Runbook: Real-Time Fraud Detection on Snowflake

## Overview

This runbook walks through deploying the Snowflake real-time fraud detection stack against Zilch's existing transaction data. Expected total setup time: ~30 minutes (excluding Docker build).

**Two integration paths — both supported and benchmarkable:**

```
Path A — Direct (lowest latency):
  Thredd EHI ──► AWS PrivateLink ──► SPCS Scoring Service
                                           │
                                           ├── OFS Feature Group (~11ms)
                                           └── XGBoost predict (~1ms)
                                                     └── {fraud_probability, decision}

Path B — Via existing microservice:
  Thredd EHI ──► Zilch AWS Microservice ──► AWS PrivateLink ──► SPCS Scoring Service
                 (existing fraud logic)                               └── {decision}
```

Run `notebooks/nb08_route_comparison.ipynb` to benchmark both paths against your live
infrastructure. All tests use real transaction data — no simulation.

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Snowflake account | ACCOUNTADMIN role needed for setup only |
| Python 3.11 locally | For `scripts/setup.py` |
| Docker Desktop | Running locally for nb04 image build |
| Transaction data in Snowflake | See "Data requirements" section below |

---

## Data Requirements

Your transaction table must have these columns (actual names configured in `config.yaml`):

| Column purpose | Required type | Notes |
|---|---|---|
| Transaction ID | STRING | Unique per transaction |
| Customer identifier | STRING | Used for customer velocity features |
| Merchant identifier | STRING | Used for merchant velocity features |
| Wallet/card token (DPAN) | STRING | Used for DPAN velocity features |
| IP address | STRING | Used for IP velocity features |
| Transaction amount | FLOAT | Any currency |
| Merchant country code | STRING | ISO 3166 (e.g. `GBR`, `USA`) |
| Transaction timestamp | TIMESTAMP | When the transaction occurred |
| Fraud label | BOOLEAN or 0/1 | Used for training. Can be a chargeback signal with 24–48h delay. |

**Minimum recommended data volume:** 100,000 rows (for meaningful velocity feature aggregations). More historical data produces a better-trained model.

---

## Step 0: Clone and Configure

```bash
git clone <repo-url> fraud_ml_template
cd fraud_ml_template
```

Edit `config.yaml`:

```yaml
customer:
  snowflake_user: "YOUR_SNOWFLAKE_USERNAME"   # e.g. JANE.DOE@ZILCH.COM

data:
  use_synthetic_data: false
  source_database: "ZILCH_PROD"               # your database
  source_schema:   "TRANSACTIONS"             # your schema
  source_table:    "CARD_TRANSACTIONS"        # your table name

  column_mapping:
    transaction_id:   "TXN_ID"               # your exact column names
    customer_id:      "CUSTOMER_REF"
    merchant_id:      "MERCHANT_REF"
    wallet_dpan:      "TOKEN_REF"
    ip_address:       "IP_ADDR"
    purchase_amount:  "AMOUNT_GBP"
    merchant_country: "COUNTRY_CODE"
    transaction_ts:   "AUTH_TIMESTAMP"
    is_fraud:         "IS_CONFIRMED_FRAUD"

# Zilch uses the Thredd API shape — these defaults are already correct.
# Only change payload_mapping if your gateway sends different field names.
payload_mapping:
  customer_id:      "Cust_Ref"
  merchant_id:      "Merchant_Id"
  wallet_dpan:      "Token_Ref"
  ip_address:       "IP_Address"
  amount_usd:       "Trans_Amount"
  merchant_country: "Merch_Country"
  event_ts:         "Trans_DateTime"
```

---

## Step 1: Provision Infrastructure

```bash
pip install snowflake-connector-python pyyaml
python scripts/setup.py
```

This creates:
- 3 databases (`FRAUD_DEMO_DEV`, `FRAUD_DEMO_STAGING`, `FRAUD_DEMO_PROD`)
- 3 warehouses (`FRAUD_OFS_LOAD_WH`, `FRAUD_OFS_TRAIN_WH`, `FRAUD_OFS_SCORE_WH`)
- 1 compute pool (`FRAUD_OFS_CPU_POOL`, CPU_X64_XS, min=1 max=2)
- 2 roles (`FRAUD_DS_DEV`, `FRAUD_MLOPS`) granted to your user
- Stages and image repository for model artifacts and Docker images

**Time: ~2 minutes.**

Verify:
```sql
SHOW WAREHOUSES LIKE 'FRAUD%';
SHOW COMPUTE POOLS LIKE 'FRAUD%';
```

---

## Step 2: Map Your Transaction Data

Open `notebooks/nb00_data_bridge.ipynb` in Snowflake Notebooks.

This notebook reads `config.yaml` and creates:
```sql
CREATE OR REPLACE VIEW FRAUD_DEMO_DEV.TRANSACTIONS.FRAUD_TRANSACTIONS AS
SELECT
    <your_col> AS TRANSACTION_ID,
    <your_col> AS CUSTOMER_ID,
    ...
FROM ZILCH_PROD.TRANSACTIONS.CARD_TRANSACTIONS;
```

Then validates: row count, fraud label rate, nulls in key columns, date range.

**Do not run nb01** — that generates synthetic data and is only for environments without real transaction data. With `use_synthetic_data: false` set in `config.yaml`, nb01 is not used in this deployment.

---

## Step 3: Create Online Feature Store

Open `notebooks/nb02_feature_store.ipynb`.

**Before running: create a PAT in Snowsight.**

In a Snowsight SQL worksheet:
```sql
-- Run as your user (not ACCOUNTADMIN)
CREATE OR REPLACE SECRET FRAUD_DEMO_PROD.ML.OFS_PAT
    TYPE = SNOWFLAKE_PAT
    ROLE_RESTRICTION = FRAUD_MLOPS;
```

Copy the generated token value. Paste it into the `OFS_PAT = 'YOUR_PAT_HERE'` cell in nb02.

This notebook:
1. Provisions the OFS Postgres online service — **waits ~3–5 minutes for READY status**
2. Registers 4 entities: customer, merchant, DPAN, IP
3. Creates 4 CONTINUOUS velocity feature views (1h/6h/24h/48h/7d aggregations)
4. Creates 1 batch customer profile feature view (daily refresh)
5. Registers `FRAUD_SCORING_FG/V1` feature group (all 5 views, single round-trip)

**Time: ~10 minutes.**

Verify with the optional freshness benchmark at the end of nb02:
- Ingest a test event
- Feature count should increment within 2 seconds

---

## Step 4: Train the XGBoost Model

Open `notebooks/nb03_training.ipynb`.

This runs against your actual transaction data (via the view from Step 2).

Key parameters (all configurable in `config.yaml`):
- `n_estimators: 300` — reduce to 100 for faster iteration
- `scale_pos_weight` — auto-computed from your actual fraud rate; no manual change needed

**Time: ~5 minutes on FRAUD_OFS_TRAIN_WH (Snowpark-Optimized MEDIUM).**

Outputs:
- `FRAUD_DEMO_DEV.ML.TRAINING_SET` — materialized training features
- `FRAUD_DEMO_DEV/STAGING/PROD.ML.FRAUD_DETECTION_MODEL/v1` — in Model Registry
- `@FRAUD_DEMO_PROD.ML.MODEL_STAGE/fraud_model.json` + `feature_cols.json`

---

## Step 5: Build and Deploy Scoring Service

Open `notebooks/nb04_serving.ipynb`.

**Requires Docker Desktop running on your local machine.**

The notebook will print the exact commands to run. Copy-paste them into your local terminal:

```bash
cd ~/fraud_ml_template/services/fraud_scorer

docker login <your-account>.registry.snowflakecomputing.com
# username: your Snowflake username
# password: your Snowflake password or PAT

docker build --platform linux/amd64 -t <image-url> .

docker push <image-url>
```

After the push, return to the notebook. It will:
1. Read OFS internal URLs automatically
2. Inject all config.yaml values into spec.yaml (image URL, OFS URLs, field mappings)
3. Deploy `FRAUD_SCORING_SERVICE` to `FRAUD_OFS_CPU_POOL`
4. Smoke-test `/health` and `/score`

**Time: ~8 minutes (Docker build + SPCS startup).**

---

## Step 6: Set Up Monitoring (Optional for POC)

Open `notebooks/nb05_monitoring.ipynb`.

Creates:
- `FRAUD_DEMO_PROD.MONITORING.INFERENCE_LOG` — the scoring service writes here on every request
- `FRAUD_MODEL_MONITOR` — tracks AUC-PR with 48h label delay (configurable)
- `RETRAIN_ON_DRIFT` task — monthly retraining cron (configurable threshold in config.yaml)

---

## Step 7: Validate Feature Freshness and Scoring Latency

Open `notebooks/nb06_latency_proof.ipynb`.

All requests go to live SPCS and OFS endpoints — no simulation.

### Section 6.1: Feature Freshness

Ingests a transaction for a real customer from `TXN_TABLE` and measures how long until
`PURCHASES_NUM_L1H` increments in the Online Feature Store.

**Expected result: < 2000ms (typically ~280ms).**

This uses a real customer ID, not a synthetic key. The test measures actual OFS behaviour
for your production customer population.

### Section 6.2: Scoring Latency (n=100)

Scores 100 real transactions and reports three timing layers:

| Metric | What it measures |
|---|---|
| `spcs_internal_ms` | OFS Feature Group query + XGBoost inside SPCS |
| `network_overhead_ms` | HTTP transport cost (PrivateLink round-trip) |
| `client_round_trip_ms` | Wall-clock from POST to response (full observable latency) |

**Expected result: ~12–18ms SPCS internal, ~20–28ms client round-trip from Zilch VPC.**

---

## Validation Checklist

After completing all steps, run these four checks. All use real data — no simulation.

### Check 1: Feature freshness < 2s
`nb06` section 6.1 must show `PURCHASES_NUM_L1H` incrementing for a real customer within 2000ms.

### Check 2: Scoring latency p99 < 30ms (client round-trip)
`nb06` section 6.2 must show client round-trip p99 < 30ms. This measures the full observable
latency from the calling side (SPCS-internal + HTTP transport). From Zilch's AWS VPC via
PrivateLink, network overhead will be ~3–8ms giving a p99 of ~20–28ms.

### Check 3: Velocity signal catches card-testing burst
`nb07` section 7.3 picks a real customer from your transaction data (OFS velocity features
already warm) and sends 10 rapid £1.00 transactions.

Expected: `fraud_probability` climbs from near-baseline on txn 1 to > 0.5 by txn 3–4.

### Check 4: Route comparison shows Path A vs Path B overhead
`nb08` must complete with both paths returning successful responses. The `overhead_b_vs_a_ms`
value tells you whether keeping your existing microservice in the call path fits your auth SLA.

Rule of thumb: if Path B overhead p99 > 30ms, use Path A (Direct) to stay inside a 50ms
fraud-check budget.

---

## Step 8: Validate EHI Integration

Open `notebooks/nb07_ehi_integration.ipynb`.

Four sections confirm the EHI path is working correctly before go-live:

- **7.1** Single real Thredd-format event scored end-to-end with client timing
- **7.2** 50 real transactions with decision distribution and p99 latency
- **7.3** Card-testing burst on a real customer with warm OFS velocity state
- **7.4** Pre-flight connectivity check — verifies SPCS and Path B endpoints are reachable

---

## Step 9: Wire Your EHI Handler

This step adds fraud scoring to Zilch's existing Thredd EHI authorization webhook. It requires three sub-steps: get the scoring endpoint, set environment variables, and add three lines of code to the handler.

**Time: ~15 minutes.**

---

### 8.1 Get the scoring service endpoint

The SPCS service endpoint was printed at the end of nb04. If you need it again, run this in a Snowflake SQL worksheet:

```sql
USE ROLE FRAUD_MLOPS;
SHOW SERVICES LIKE 'FRAUD_SCORING_SERVICE' IN SCHEMA FRAUD_DEMO_PROD.ML;
-- Copy the value in the "dns_name" column
```

The DNS name looks like `<hash>.snowflakecomputing.com`. Your scoring URL is `https://<dns_name>`.

> **AWS PrivateLink (recommended for production):** Zilch's EHI runs on AWS. To route scoring traffic without touching the public internet, set up an AWS PrivateLink endpoint from Zilch's VPC to Snowflake. Contact your Snowflake account team for the service name — it takes ~10 minutes to configure and reduces ingress latency by ~3ms compared to the public endpoint.

---

### 8.2 Create a Snowflake PAT for the EHI service

The EHI service needs its own non-expiring credential. Run this in a Snowflake SQL worksheet as your user (not ACCOUNTADMIN):

```sql
-- Creates a PAT restricted to the FRAUD_MLOPS role
CREATE OR REPLACE SECRET FRAUD_DEMO_PROD.ML.EHI_SCORING_PAT
    TYPE = SNOWFLAKE_PAT
    ROLE_RESTRICTION = FRAUD_MLOPS;
```

Copy the token value from the result. You will not be able to retrieve it again — store it in your secrets manager immediately.

---

### 8.3 Set environment variables in your EHI deployment

Add these two variables to your EHI service's environment (ECS task definition, K8s Secret, or your secrets manager):

| Variable | Value |
|---|---|
| `SNOWFLAKE_SCORING_URL` | `https://<dns_name>` from step 8.1 |
| `SNOWFLAKE_PAT` | Token from step 8.2 |

---

### 8.4 Copy the adapter module

Copy `integrations/thredd_ehi_adapter.py` from this repo into your EHI codebase. Place it alongside your existing handler file so the import path is simple:

```
your-ehi-repo/
├── thredd_ehi_handler.py    ← existing file
└── thredd_ehi_adapter.py    ← copied from integrations/
```

---

### 8.5 Add the integration code

**Step A — Import and initialise once at application startup** (not inside the handler function — the connection pool is shared across requests):

```python
# thredd_ehi_handler.py — add near the top, at module level
import os
from thredd_ehi_adapter import FraudScorerClient

scorer = FraudScorerClient(
    scoring_url=os.environ["SNOWFLAKE_SCORING_URL"],
    pat=os.environ["SNOWFLAKE_PAT"],
    timeout_s=4.0,   # see Performance Notes for how to set this against your auth SLA
)
```

**Step B — Add three lines inside your existing authorization handler:**

The `thredd_event` below is the raw webhook payload dict exactly as Thredd delivers it — no transformation needed. The adapter already understands the Thredd field names (`Cust_Ref`, `Merchant_Id`, `Token_Ref`, `IP_Address`, `Trans_Amount`, `Merch_Country`, `Trans_DateTime`).

```python
# thredd_ehi_handler.py — existing authorization function, e.g. handle_authorization_request()
def handle_authorization_request(thredd_event: dict) -> dict:

    # --- ADD FROM HERE ---
    fraud = scorer.score(thredd_event)

    if fraud["decision"] == "block":
        return decline_authorization(reason="FRAUD_BLOCK")
    elif fraud["decision"] == "flag":
        # Option A: allow but force SCA step-up challenge
        return approve_with_sca_required()
        # Option B: allow and queue for manual review
        # review_queue.put({"event": thredd_event, "score": fraud["fraud_probability"]})
    # --- TO HERE (decision "approve" falls through) ---

    # ... rest of your existing handler logic ...
```

> **Fail-open guarantee:** If the scoring service is unreachable, times out, or returns an error, `scorer.score()` logs a warning and returns `{"decision": "approve", "fraud_probability": None, "error": "..."}`. Your authorization flow is never blocked by a Snowflake infrastructure issue.

---

### 8.6 Add a readiness check (optional but recommended)

Call `health_check()` once at startup to surface misconfigured credentials before you go live:

```python
# thredd_ehi_handler.py — at startup / in your health endpoint
if not scorer.health_check():
    logger.warning("Fraud scoring service not reachable — operating in fail-open mode")
```

---

### 8.7 Verify the integration end-to-end

Run `notebooks/nb07_ehi_integration.ipynb`. It uses your real transaction data to confirm:

1. **Section 7.1** — A single Thredd-format event scores and returns `fraud_probability`, `decision`, and `client_round_trip_ms`
2. **Section 7.2** — 50 real transactions score with p99 client round-trip reported
3. **Section 7.3** — A real customer's `fraud_probability` rises above 0.5 by transaction 3–4 in the card-testing burst, confirming OFS velocity features are live
4. **Section 7.4** — Pre-flight check confirms SPCS and Path B endpoints are reachable

All four sections must pass before go-live.

---

## Step 10: Route Comparison — Path A vs Path B

Open `notebooks/nb08_route_comparison.ipynb`.

### 10.1 Configure Path B endpoint

Edit `config.yaml`:
```yaml
routing:
  path_b_url: "https://your-fraud-service.internal.zilch.com/authorize"
```

Path A URL is filled in automatically by nb04.

### 10.2 Option 1 — Run from Snowflake Notebooks

Sections 8.1 and 8.2 make real HTTP calls from Snowflake Notebooks. Results include the
Snowflake datacenter → endpoint network path, so network overhead will be higher than
in-VPC. Use these numbers to confirm both endpoints are working and get relative comparison.

### 10.3 Option 2 — Deploy route_tester in Zilch's AWS VPC (most accurate)

Build and deploy `services/route_tester/` as an ECS task or EKS pod in the same VPC as
your EHI handler:

```bash
cd services/route_tester

# Copy thredd_ehi_adapter.py alongside app.py
cp ../../integrations/thredd_ehi_adapter.py .

# Build and push to your container registry
docker build --platform linux/amd64 -t <your-registry>/route-tester:latest .
docker push <your-registry>/route-tester:latest
```

Set environment variables in the container:
```
PATH_A_URL      = <SPCS scoring URL from nb04>
PATH_B_URL      = <Zilch microservice URL>
SNOWFLAKE_PAT   = <PAT with FRAUD_MLOPS role>
ROUTE_TIMEOUT_S = 5.0
```

Then in `nb08` section 8.3, set `ROUTE_TESTER_URL` to the deployed container's endpoint.
The `/benchmark?n=100` call returns p50/p95/p99 for both paths measured from inside the VPC.

---

## On the "Same AWS VPC" Concern

Zilch's current stack (DynamoDB, SageMaker, Kinesis) runs on AWS, but each service still communicates via HTTP to a managed service endpoint — not shared memory. A DynamoDB read from within the same VPC typically costs 1–5ms p50, 10–30ms p99 under load. A SageMaker endpoint invocation adds another 5–20ms of service-plane overhead before model execution begins.

Snowflake SPCS runs on AWS EC2 in the same AWS region. AWS PrivateLink — the same networking primitive AWS uses for its own managed services — routes traffic from Zilch's VPC to Snowflake's VPC without touching the public internet. The ~3–8ms PrivateLink ingress hop is comparable to an EKS → DynamoDB or EKS → SageMaker call within Zilch's current "same VPC" setup.

The structural advantage is hop count:
- Zilch's current path: EHI → API Gateway → Kinesis → SageMaker → DynamoDB → Triton (**~5 service hops**)
- Snowflake path: EHI → PrivateLink → SPCS → OFS internal mesh (**~2 hops**)

Fewer hops at equivalent per-hop cost is why ~14ms p99 is competitive with, and in aggregate faster than, a multi-service AWS pipeline.

---

## Performance Notes

The scoring service is optimised for minimum p99 latency. Key decisions:

| Optimisation | Why it matters |
|---|---|
| `inplace_predict` instead of `DMatrix` per request | Avoids C++ object allocation on every score call (~1–3ms saved) |
| `Retry(total=0, connect=1, read=0)` on OFS session | `max_retries=1` (integer) retries on read timeout — doubling p99. Explicit Retry prevents this. |
| `OFS_TIMEOUT_S=3.0` (configurable) | OFS p50 is ~11ms. A 10s timeout holds a thread for 10s on failure. 3s is a generous budget that fails fast. |
| CPU request `"1"` for 2 uvicorn workers | A 0.5 CPU guarantee means 0.25 vCPU per worker — Kubernetes throttles before the 2-CPU limit is reached under burst. |
| `--log-level warning` | Per-request access log writes to stdout add cumulative jitter at high concurrency. |

**Production HA:** Set `serving.min_instances: 2` in `config.yaml` before running nb04. This ensures no single-container bottleneck under burst load. It doubles the compute pool cost — acceptable for production, unnecessary for a POC.

**Tuning `timeout_s` in the EHI adapter:** Set this to `(your_auth_sla_ms - expected_path_ms) / 1000`. With a 200ms Thredd auth SLA and ~20ms expected total score path, a 180ms / 0.18s budget leaves ample headroom. The default 4s is conservative for initial integration.

---

## Teardown

To remove all Snowflake objects created by this deployment:

```bash
python scripts/teardown.py
```

This drops all three databases, warehouses, roles, and the compute pool. All data is permanently deleted.
