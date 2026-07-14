# Route tester — deployable FastAPI service for comparing Path A vs Path B latency.
#
# Deploy this in Zilch's AWS VPC (ECS task or EKS pod) to measure latency from
# the same network context as the EHI handler. Latency numbers from inside the VPC
# reflect what the EHI handler will actually experience in production.
#
# Endpoints:
#   GET  /health     — checks both Path A (SPCS) and Path B (microservice) are reachable
#   POST /compare    — fires one Thredd event at both paths simultaneously, returns timing
#   POST /benchmark  — runs n /compare calls, returns p50/p95/p99 for both paths
#
# Environment variables (required):
#   PATH_A_URL      — SPCS scoring service endpoint (from nb04 output)
#   PATH_B_URL      — Zilch's existing fraud microservice endpoint
#   SNOWFLAKE_PAT   — Snowflake PAT with FRAUD_MLOPS role
#
# Environment variables (optional):
#   ROUTE_TIMEOUT_S — per-request timeout in seconds (default: 5.0)

import os
import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager

import numpy as np
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from fastapi import FastAPI

# Import FraudScorerClient — copied alongside this file by the Dockerfile
from thredd_ehi_adapter import FraudScorerClient

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
PATH_A_URL      = os.environ["PATH_A_URL"]
PATH_B_URL      = os.environ["PATH_B_URL"]
SNOWFLAKE_PAT   = os.environ["SNOWFLAKE_PAT"]
ROUTE_TIMEOUT_S = float(os.environ.get("ROUTE_TIMEOUT_S", "5.0"))

# ── Clients (initialised at startup) ─────────────────────────────────────────
scorer_a: FraudScorerClient | None = None
session_b: requests.Session | None = None


def _make_b_session() -> requests.Session:
    s = requests.Session()
    _retry = Retry(total=0, connect=1, read=0, status=0, raise_on_status=False)
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=_retry)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


@asynccontextmanager
async def lifespan(app: FastAPI):
    global scorer_a, session_b
    scorer_a  = FraudScorerClient(scoring_url=PATH_A_URL, pat=SNOWFLAKE_PAT,
                                  timeout_s=ROUTE_TIMEOUT_S)
    session_b = _make_b_session()
    log.warning("Route tester ready. Path A: %s  Path B: %s", PATH_A_URL, PATH_B_URL)
    yield


app = FastAPI(title="Route Tester", lifespan=lifespan)


# ── Path B call ───────────────────────────────────────────────────────────────
def _call_path_b(payload: dict) -> dict:
    """Raw HTTP call to Path B microservice with client-side wall-clock."""
    t0 = time.perf_counter()
    try:
        resp = session_b.post(PATH_B_URL, json=payload, timeout=ROUTE_TIMEOUT_S)
        client_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "status_code": resp.status_code,
            "decision": resp.json().get("decision") if resp.status_code < 400 else None,
            "client_round_trip_ms": client_ms,
            "error": None,
        }
    except Exception as exc:
        client_ms = round((time.perf_counter() - t0) * 1000, 2)
        log.warning("Path B call failed: %s", exc)
        return {
            "status_code": None,
            "decision": None,
            "client_round_trip_ms": client_ms,
            "error": str(exc),
        }


# ── Health endpoint ───────────────────────────────────────────────────────────
@app.get("/health")
def health():
    a_ok = scorer_a.health_check() if scorer_a else False
    try:
        r = session_b.get(f"{PATH_B_URL}/health", timeout=5)
        b_ok = r.status_code < 400
    except Exception:
        b_ok = False
    return {
        "path_a_reachable": a_ok,
        "path_b_reachable": b_ok,
        "path_a_url": PATH_A_URL,
        "path_b_url": PATH_B_URL,
    }


# ── Compare endpoint ──────────────────────────────────────────────────────────
@app.post("/compare")
def compare(payload: dict):
    """
    Fire one Thredd event at both Path A and Path B simultaneously.
    Returns side-by-side latency so you can directly compare the two routes
    from the same network context (this service's deployment location).
    """
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_a = ex.submit(scorer_a.score_timed, payload)
        f_b = ex.submit(_call_path_b, payload)
        result_a = f_a.result()
        result_b = f_b.result()

    a_rtt = result_a.get("client_round_trip_ms", 0)
    b_rtt = result_b.get("client_round_trip_ms", 0)

    return {
        "path_a": {
            "decision":             result_a.get("decision"),
            "fraud_probability":    result_a.get("fraud_probability"),
            "spcs_internal_ms":     result_a.get("timing", {}).get("total_score_ms"),
            "network_overhead_ms":  result_a.get("timing", {}).get("network_overhead_ms"),
            "client_round_trip_ms": a_rtt,
        },
        "path_b": {
            "decision":             result_b.get("decision"),
            "client_round_trip_ms": b_rtt,
            "error":                result_b.get("error"),
        },
        "comparison": {
            "path_a_client_ms":     a_rtt,
            "path_b_client_ms":     b_rtt,
            "overhead_b_vs_a_ms":   round(b_rtt - a_rtt, 2),
        },
    }


# ── Benchmark endpoint ────────────────────────────────────────────────────────
@app.post("/benchmark")
def benchmark(n: int = 100):
    """
    Run n compare() calls using a representative Thredd-format test payload.
    Returns p50/p95/p99 for both paths.

    This is what nb08 calls when route_tester is deployed in Zilch's VPC.
    The numbers reflect latency from inside the VPC — the same context as
    the EHI handler.
    """
    from datetime import datetime, timezone
    test_payload = {
        "Cust_Ref":      "BENCH_CUST",
        "Merchant_Id":   "BENCH_MERCH",
        "Token_Ref":     "BENCH_DPAN",
        "IP_Address":    "10.0.0.1",
        "Trans_Amount":  10.0,
        "Merch_Country": "GBR",
        "Trans_DateTime": datetime.now(timezone.utc).isoformat(),
    }

    a_rtts, b_rtts = [], []
    errors = 0
    for _ in range(n):
        r = compare(test_payload)
        a_rtts.append(r["comparison"]["path_a_client_ms"])
        b_rtts.append(r["comparison"]["path_b_client_ms"])
        if r["path_b"].get("error"):
            errors += 1

    def pct(arr, p): return round(float(np.percentile(arr, p)), 1)

    return {
        "n":            n,
        "path_b_errors": errors,
        "path_a": {
            "p50_ms": pct(a_rtts, 50),
            "p95_ms": pct(a_rtts, 95),
            "p99_ms": pct(a_rtts, 99),
        },
        "path_b": {
            "p50_ms": pct(b_rtts, 50),
            "p95_ms": pct(b_rtts, 95),
            "p99_ms": pct(b_rtts, 99),
        },
        "overhead_b_vs_a": {
            "p50_ms": round(pct(b_rtts, 50) - pct(a_rtts, 50), 1),
            "p95_ms": round(pct(b_rtts, 95) - pct(a_rtts, 95), 1),
            "p99_ms": round(pct(b_rtts, 99) - pct(a_rtts, 99), 1),
        },
    }
