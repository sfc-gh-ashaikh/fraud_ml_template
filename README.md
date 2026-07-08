# fraud_ml_template

Plug-and-play template for real-time fraud detection using Snowflake Online Feature Store, SPCS, and XGBoost.

## What this is

A fully parameterized version of the Snowflake real-time fraud detection architecture. All Snowflake object names, data sources, and field mappings are controlled from a single `config.yaml` — nothing else needs to be changed for a standard deployment.

## Architecture

```
Payment gateway (EHI)
       │
       ▼ POST /score (Thredd-format payload)
       │
AWS PrivateLink (~3-8ms)
       │
       ▼
SPCS Scoring Container (FastAPI)
       ├── Thread A: ASYNC Snowpipe Streaming → FRAUD_TRANSACTIONS (full record)
       ├── Thread B: ASYNC OFS REST Ingest → 4 CONTINUOUS velocity pipelines (thin 7-field event)
       └── Thread C: SYNC OFS Feature Group query (1 call, all 5 FVs) → ~11ms p50
                          → Derived features (~0.1ms)
                          → XGBoost predict (~1ms)
                          → Return {fraud_probability, decision, timing}
```

**Measured performance (SPCS internal mesh):**

| Metric | Result |
|---|---|
| Feature freshness | ~280ms (< 2s guarantee) |
| OFS Feature Group p50 | ~11ms |
| XGBoost inference p50 | ~1ms |
| End-to-end p99 | ~14ms |
| + PrivateLink ingress (production) | +3–8ms |

## Quick start

### 1. Configure

```bash
git clone <this-repo> fraud_ml_template
cd fraud_ml_template
# Edit config.yaml — set your Snowflake username, database names, and data source
```

### 2. Provision infrastructure

```bash
pip install snowflake-connector-python pyyaml
python scripts/setup.py
```

### 3. Run notebooks in order

| Notebook | Purpose | Skip if |
|---|---|---|
| `nb00_data_bridge.ipynb` | Map your existing transaction table | `use_synthetic_data: true` |
| `nb01_data_generation.ipynb` | Generate 12M synthetic transactions | `use_synthetic_data: false` |
| `nb02_feature_store.ipynb` | Create OFS + 5 feature views + feature group | Never |
| `nb03_training.ipynb` | Train XGBoost model | Never |
| `nb04_serving.ipynb` | Build Docker image + deploy SPCS service | Never |
| `nb05_monitoring.ipynb` | Inference log + model monitor + retraining task | Optional |
| `nb06_latency_proof.ipynb` | Customer-facing freshness + latency demo | Never |

## Repository structure

```
fraud_ml_template/
├── config.yaml                     # All customer-specific parameters
├── config.py                       # Python loader (imported by every notebook)
├── requirements.txt
├── scripts/
│   ├── setup.py                    # Provisions all Snowflake infrastructure
│   ├── setup.sql                   # Templated SQL (executed by setup.py)
│   └── teardown.py                 # Full cleanup
├── notebooks/
│   ├── nb00_data_bridge.ipynb
│   ├── nb01_data_generation.ipynb
│   ├── nb02_feature_store.ipynb
│   ├── nb03_training.ipynb
│   ├── nb04_serving.ipynb
│   ├── nb05_monitoring.ipynb
│   └── nb06_latency_proof.ipynb
├── services/
│   └── fraud_scorer/
│       ├── app.py                  # FastAPI scoring service
│       ├── Dockerfile
│       └── spec.yaml               # SPCS service spec (placeholders injected by nb04)
└── docs/
    └── ZILCH_RUNBOOK.md            # Full step-by-step runbook
```

## Prerequisites

| Requirement | Notes |
|---|---|
| Snowflake account | ACCOUNTADMIN role needed for `scripts/setup.py` only |
| Python 3.11 locally | For `scripts/setup.py` and Docker commands |
| Docker Desktop | Required for `nb04_serving.ipynb` image build and push |
| `snowflake-connector-python` | `pip install -r requirements.txt` |
| Transaction data in Snowflake | See `config.yaml → data.column_mapping` for required columns |

See `docs/ZILCH_RUNBOOK.md` for the full step-by-step guide.
