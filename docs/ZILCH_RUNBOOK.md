# Zilch Runbook: Real-Time Fraud Detection on Snowflake

## Overview

This runbook walks through deploying the Snowflake real-time fraud detection stack against Zilch's existing transaction data. Expected total setup time: ~30 minutes (excluding Docker build).

**Architecture being deployed:**

```
Zilch EHI (Thredd webhook handler)
    │
    └── POST /score → AWS PrivateLink → SPCS Scoring Service
                                              │
                                              ├── OFS Feature Group query (1 call, 5 views, ~11ms)
                                              ├── Derived features inline (~0.1ms)
                                              └── XGBoost predict (~1ms)
                                                        │
                                                        └── {fraud_probability, decision}
```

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

**Do not run nb01** — that generates synthetic data from scratch and is only for demo environments without real transaction data.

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

## Step 7: Run the Demo

Open `notebooks/nb06_latency_proof.ipynb`.

This notebook uses the Snowflake session token automatically — no PAT needed.

### Section 6.2: Feature Freshness

Ingests one transaction and measures how long until the velocity feature updates.

**Expected result: < 2 seconds (typically ~280ms).**

This demonstrates the core advantage over batch-based pipelines: CONTINUOUS aggregation makes features live immediately, covering the card-testing burst detection window.

### Section 6.3: Scoring Latency

Samples 100 real transactions from your data, sends them to the SPCS service.

**Expected result: ~14ms p99 on internal mesh.**

In production with PrivateLink ingress: ~17–22ms p99 total.

Timing is extracted from the response body (SPCS container-side) — it reflects the internal mesh path, not the Notebooks→SPCS hop.

---

## Validation Checklist

After completing all steps, run these three checks:

### Check 1: Feature freshness < 2s
nb06 section 6.2 must show the feature count incrementing within 2000ms.

### Check 2: Scoring latency p99 < 20ms (internal)
nb06 section 6.3 must show end-to-end p99 < 20ms on the internal mesh.

### Check 3: Velocity signal catches card-testing burst
Send 10 transactions for the same customer ID in rapid succession and verify `fraud_probability` rises above 0.5 by transaction 3–4:

```python
import requests

SCORING_URL = "https://<your-service-dns>"
AUTH = {"Authorization": 'Snowflake Token="<your-pat>"', "Content-Type": "application/json"}

for i in range(10):
    r = requests.post(f"{SCORING_URL}/score", headers=AUTH, json={
        "Cust_Ref": "BURST_TEST_CUST",
        "Merchant_Id": f"MERCH_{i}",
        "Token_Ref": "BURST_DPAN",
        "IP_Address": "1.2.3.4",
        "Trans_Amount": 1.00,
        "Merch_Country": "GBR",
        "Trans_DateTime": "2024-01-01T12:00:00Z",
    })
    data = r.json()
    print(f"  txn {i+1:2d}: probability={data['fraud_probability']:.3f}  decision={data['decision']}")
```

Expected output: probability climbs from ~0.01 on txn 1 to > 0.5 by txn 3–4 as the L1H velocity feature accumulates.

---

## On the "Same AWS VPC" Concern

Zilch's current stack (DynamoDB, SageMaker, Kinesis) runs on AWS, but each service still communicates via HTTP to a managed service endpoint — not shared memory. A DynamoDB read from within the same VPC typically costs 1–5ms p50, 10–30ms p99 under load. A SageMaker endpoint invocation adds another 5–20ms of service-plane overhead before model execution begins.

Snowflake SPCS runs on AWS EC2 in the same AWS region. AWS PrivateLink — the same networking primitive AWS uses for its own managed services — routes traffic from Zilch's VPC to Snowflake's VPC without touching the public internet. The ~3–8ms PrivateLink ingress hop is comparable to an EKS → DynamoDB or EKS → SageMaker call within Zilch's current "same VPC" setup.

The structural advantage is hop count:
- Zilch's current path: EHI → API Gateway → Kinesis → SageMaker → DynamoDB → Triton (**~5 service hops**)
- Snowflake path: EHI → PrivateLink → SPCS → OFS internal mesh (**~2 hops**)

Fewer hops at equivalent per-hop cost is why ~14ms p99 is competitive with, and in aggregate faster than, a multi-service AWS pipeline.

---

## Teardown

To remove all Snowflake objects created by this deployment:

```bash
python scripts/teardown.py
```

This drops all three databases, warehouses, roles, and the compute pool. All data is permanently deleted.
