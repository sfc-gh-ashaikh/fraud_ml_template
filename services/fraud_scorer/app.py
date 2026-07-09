# Fraud scoring service — SPCS FastAPI container (production-ready)
#
# Optimizations:
#   1. Feature Group: single OFS round-trip for all 5 feature views
#   2. Persistent connection pool: requests.Session with keep-alive
#   3. Dedicated ingest thread: daemon thread with queue decouples I/O from scoring
#   4. Synchronous scoring: no async/thread scheduling jitter on the hot path
#   5. Pre-warmed connections: TCP handshake done at startup, not on first request
#
# Field name configuration:
#   All gateway field names are configurable via environment variables (FIELD_*).
#   Defaults match the Thredd API shape. Override in spec.yaml / config.yaml.
#
# Architecture:
#   Ingest thread: daemon, drains queue, posts to OFS ingest (non-blocking to scorer)
#   Score path:    OFS Feature Group query -> derived features -> XGBoost -> return

import os
import json
import time
import queue
import logging
import threading
from datetime import datetime, timezone
from contextlib import asynccontextmanager

import numpy as np
import requests
import xgboost as xgb
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from fastapi import FastAPI, HTTPException

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Auth + endpoints ──────────────────────────────────────────────────────────
TOKEN      = os.environ.get("SNOWFLAKE_TOKEN", "")
OFS_INGEST = os.environ.get("OFS_INGEST_URL", "").rstrip("/")
OFS_QUERY  = os.environ.get("OFS_QUERY_URL",  "").rstrip("/")

OFS_HEADERS = {
    "Authorization": f'Snowflake Token="{TOKEN}"',
    "Content-Type": "application/json",
}

# ── Gateway field name mapping (configurable via env vars) ────────────────────
# Defaults match the Thredd API shape used by Zilch's EHI.
# Override in spec.yaml to support a different payment gateway payload schema.
F_CUST    = os.environ.get("FIELD_CUSTOMER_ID", "Cust_Ref")
F_MERCH   = os.environ.get("FIELD_MERCHANT_ID", "Merchant_Id")
F_DPAN    = os.environ.get("FIELD_WALLET_DPAN", "Token_Ref")
F_IP      = os.environ.get("FIELD_IP_ADDRESS",  "IP_Address")
F_AMOUNT  = os.environ.get("FIELD_AMOUNT",       "Trans_Amount")
F_COUNTRY = os.environ.get("FIELD_COUNTRY",      "Merch_Country")
F_TS      = os.environ.get("FIELD_TIMESTAMP",    "Trans_DateTime")

# ── Config ────────────────────────────────────────────────────────────────────
MODEL_DIR             = os.environ.get("MODEL_DIR", "/mnt/model")
FEATURE_GROUP_NAME    = "FRAUD_SCORING_FG"
FEATURE_GROUP_VERSION = "V1"
OFS_TIMEOUT           = float(os.environ.get("OFS_TIMEOUT_S", "3.0"))

FV_CONFIGS = [
    ("FRAUD_CUSTOMER_VELOCITY", "V1", "CUSTOMER_ID"),
    ("FRAUD_MERCHANT_VELOCITY", "V1", "MERCHANT_ID"),
    ("FRAUD_DPAN_VELOCITY",     "V1", "WALLET_DPAN"),
    ("FRAUD_IP_VELOCITY",       "V1", "IP_ADDRESS"),
    ("FRAUD_CUSTOMER_PROFILE",  "V1", "CUSTOMER_ID"),
]

# ── Globals (populated at startup) ───────────────────────────────────────────
model: xgb.Booster | None = None
feature_cols: list[str]   = []
ofs_session: requests.Session | None = None
ingest_queue: queue.Queue  = queue.Queue(maxsize=1000)


# ── Connection pool ───────────────────────────────────────────────────────────
def _make_session() -> requests.Session:
    s = requests.Session()
    # Retry only on connect failures — never on reads (avoid doubling tail latency)
    _retry = Retry(total=0, connect=1, read=0, status=0, raise_on_status=False)
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=_retry)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers.update(OFS_HEADERS)
    return s


# ── Ingest thread (daemon) ────────────────────────────────────────────────────
def _ingest_worker():
    while True:
        event = ingest_queue.get()
        try:
            r = ofs_session.post(
                f"{OFS_INGEST}/api/v1/ingest",
                json={"dry_run": False, "records": {"FRAUD_TXN_EVENTS": [event]}},
                timeout=OFS_TIMEOUT,
            )
            if r.status_code not in (200, 207):
                log.warning("OFS ingest %s: %s", r.status_code, r.text[:200])
        except Exception as e:
            log.warning("OFS ingest error: %s", e)
        finally:
            ingest_queue.task_done()


# ── FastAPI lifespan ──────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global model, feature_cols, ofs_session

    log.info("Loading model from %s", MODEL_DIR)
    model = xgb.Booster()
    model.load_model(os.path.join(MODEL_DIR, "fraud_model.json"))

    with open(os.path.join(MODEL_DIR, "feature_cols.json")) as f:
        feature_cols = json.load(f)
    log.info("Model loaded. %d features.", len(feature_cols))

    ofs_session = _make_session()

    # Pre-warm OFS connection
    if OFS_QUERY:
        try:
            ofs_session.get(f"{OFS_QUERY}/health", timeout=5)
            log.info("OFS connection pre-warmed.")
        except Exception:
            log.warning("OFS pre-warm failed (will retry on first request).")

    # Start daemon ingest thread
    t = threading.Thread(target=_ingest_worker, daemon=True, name="ingest-worker")
    t.start()
    log.info("Ingest daemon thread started.")

    yield  # application runs

    log.info("Shutdown: draining ingest queue (%d items).", ingest_queue.qsize())
    ingest_queue.join()


app = FastAPI(title="Fraud Scoring Service", lifespan=lifespan)


# ── Feature Group query ───────────────────────────────────────────────────────
def _query_feature_group(customer_id: str, merchant_id: str,
                          wallet_dpan: str, ip_address: str) -> dict:
    payload = {
        "name": FEATURE_GROUP_NAME,
        "version": FEATURE_GROUP_VERSION,
        "object_type": "feature_group",
        "request_rows": [{
            "entity": {
                "CUSTOMER_ID": customer_id,
                "MERCHANT_ID": merchant_id,
                "WALLET_DPAN": wallet_dpan,
                "IP_ADDRESS":  ip_address,
            }
        }],
    }
    r = ofs_session.post(
        f"{OFS_QUERY}/api/v1/query",
        json=payload,
        timeout=OFS_TIMEOUT,
    )
    if r.status_code not in (200, 207):
        raise RuntimeError(f"OFS Feature Group query failed: {r.status_code} {r.text[:300]}")
    results = r.json().get("results", [])
    if not results:
        return {}
    return dict(zip(results[0].get("feature_names", []), results[0].get("features", [])))


# ── Derived feature computation ───────────────────────────────────────────────
def _safe(val, default=0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _compute_derived(raw: dict, amount_usd: float, is_gbr: float) -> dict:
    feat = {k: _safe(raw.get(k)) for k in feature_cols if k in raw}

    # Velocity ratios (guard against division by zero)
    feat["AMOUNT_TO_AVG_RATIO"] = (
        amount_usd / feat.get("AVG_TXN_AMOUNT_30D", 1.0)
        if feat.get("AVG_TXN_AMOUNT_30D", 0) > 0 else 1.0
    )
    feat["L1H_TO_L24H_RATIO"] = (
        feat.get("PURCHASES_NUM_L1H", 0) / feat.get("PURCHASES_NUM_L24H", 1.0)
        if feat.get("PURCHASES_NUM_L24H", 0) > 0 else 0.0
    )
    feat["MERCH_VELOCITY_RATIO"] = (
        feat.get("MERCHANT_TXN_NUM_L1H", 0) / feat.get("MERCHANT_TXN_NUM_L24H", 1.0)
        if feat.get("MERCHANT_TXN_NUM_L24H", 0) > 0 else 0.0
    )

    # Transaction context
    feat["PURCHASE_AMOUNT"] = amount_usd
    feat["IS_GBR"]          = is_gbr

    return feat


# ── Score endpoint ────────────────────────────────────────────────────────────
@app.post("/score")
def score(payload: dict):
    # Parse fields using configurable names (Thredd defaults)
    customer_id = str(payload.get(F_CUST)  or payload.get("customer_id", ""))
    merchant_id = str(payload.get(F_MERCH) or payload.get("merchant_id", ""))
    wallet_dpan = str(payload.get(F_DPAN)  or payload.get("wallet_dpan", ""))
    ip_address  = str(payload.get(F_IP)    or payload.get("ip_address",  ""))
    amount_usd  = float(payload.get(F_AMOUNT)  or payload.get("amount_usd",  0))
    country     = str(payload.get(F_COUNTRY)  or payload.get("merchant_country", ""))
    event_ts    = str(payload.get(F_TS)       or payload.get("event_ts",
                      datetime.now(timezone.utc).isoformat()))
    is_gbr = 1.0 if country.upper() == "GBR" else 0.0

    # Async: enqueue thin event for ingest (non-blocking)
    try:
        ingest_queue.put_nowait({
            "CUSTOMER_ID": customer_id,
            "MERCHANT_ID": merchant_id,
            "WALLET_DPAN": wallet_dpan,
            "IP_ADDRESS":  ip_address,
            "AMOUNT_USD":  amount_usd,
            "IS_GBR":      is_gbr,
            "EVENT_TS":    event_ts,
        })
    except queue.Full:
        log.warning("Ingest queue full — dropping event.")

    # Sync: Feature Group query
    t_start = time.perf_counter()
    try:
        raw_features = _query_feature_group(customer_id, merchant_id, wallet_dpan, ip_address)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"OFS query failed: {e}")
    ofs_ms = (time.perf_counter() - t_start) * 1000

    # Sync: compute derived features
    features = _compute_derived(raw_features, amount_usd, is_gbr)
    feature_vector = np.array([[features.get(c, 0.0) for c in feature_cols]], dtype=np.float32)

    # Sync: XGBoost inference (inplace_predict avoids DMatrix allocation per request)
    t_xgb = time.perf_counter()
    proba = float(model.inplace_predict(feature_vector)[0])
    xgb_ms = (time.perf_counter() - t_xgb) * 1000

    # Wall-clock total: OFS query + derived features + XGBoost
    total_ms = (time.perf_counter() - t_start) * 1000

    decision = "block" if proba > 0.8 else "flag" if proba > 0.5 else "approve"

    return {
        "fraud_probability": round(proba, 4),
        "decision": decision,
        "timing": {
            "ofs_query_ms":    round(ofs_ms, 2),
            "xgboost_ms":      round(xgb_ms, 2),
            "total_score_ms":  round(total_ms, 2),
        },
    }


# ── Health endpoint ───────────────────────────────────────────────────────────
@app.get("/health")
def health():
    return {
        "status":        "healthy",
        "model_loaded":  model is not None,
        "feature_count": len(feature_cols),
        "ingest_queue":  ingest_queue.qsize(),
        "ofs_ingest":    OFS_INGEST,
        "ofs_query":     OFS_QUERY,
        "field_mapping": {
            "customer_id": F_CUST, "merchant_id": F_MERCH,
            "wallet_dpan": F_DPAN, "ip_address":  F_IP,
            "amount":      F_AMOUNT, "country":   F_COUNTRY,
        },
    }


# ── Benchmark endpoint ────────────────────────────────────────────────────────
@app.post("/benchmark")
def benchmark(n: int = 50):
    """Self-contained latency benchmark. Scores n synthetic requests and returns percentiles."""
    results = []
    for i in range(n):
        p = {
            F_CUST:    f"BENCH_CUST_{i:05d}",
            F_MERCH:   f"BENCH_MERCH_{i:05d}",
            F_DPAN:    f"BENCH_DPAN_{i:05d}",
            F_IP:      "10.0.0.1",
            F_AMOUNT:  float(10 + i),
            F_COUNTRY: "GBR",
            F_TS:      datetime.now(timezone.utc).isoformat(),
        }
        r = score(p)
        results.append(r["timing"]["total_score_ms"])

    def pct(p): return round(float(np.percentile(results, p)), 1)
    return {
        "n": n,
        "p50_ms": pct(50), "p95_ms": pct(95), "p99_ms": pct(99),
        "max_ms": pct(100), "min_ms": pct(0),
    }
