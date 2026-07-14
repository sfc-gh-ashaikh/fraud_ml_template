# Plan: Latency-Optimised EHI Integration

## Architecture flow (current)

```mermaid
flowchart LR
    EHI["Zilch EHI\nThredd webhook"] -->|"POST /score\nPrivateLink"| SPCS

    subgraph SPCS ["SPCS Container (CPU_X64_XS)"]
        UVW["uvicorn\n--workers 2"]
        UVW --> INGEST["daemon thread\ningest queue"]
        UVW --> SCORE["score()"]
        SCORE --> OFS_Q["OFS Feature\nGroup query\nHTTP/1.1\n~11ms p50"]
        SCORE --> DERIVE["_compute_derived\n~0.1ms"]
        SCORE --> XGB["XGBoost\nDMatrix + predict\n~1ms"]
        INGEST -->|"async POST"| OFS_I["OFS ingest\nendpoint"]
    end

    OFS_Q --> OFS["OFS Postgres\nFRAUD_SCORING_FG\n5 FVs, 1 call"]
    OFS_I --> OFS
```

---

## Bottlenecks found (ordered by impact)

### 1. `xgb.DMatrix` construction per request — HIGH IMPACT

**File:** `services/fraud_scorer/app.py` lines 248-249

```python
# Current — allocates a C++ DMatrix object on every request
dmatrix = xgb.DMatrix(feature_vector, feature_names=feature_cols)
proba = float(model.predict(dmatrix)[0])
```

`xgb.Booster.inplace_predict()` takes a numpy array directly, skips DMatrix allocation, and is 2–4× faster for single-row inference:

```python
# Fixed — no DMatrix allocation
proba = float(model.inplace_predict(feature_vector, iteration_range=(0, model.best_iteration + 1 if hasattr(model, 'best_iteration') else 0))[0])
```

Saves roughly 1–3ms per request.

---

### 2. `max_retries=1` doubles tail latency — HIGH IMPACT

**File:** `services/fraud_scorer/app.py` line 81

```python
# Current — integer shorthand is Retry(total=1): retries on EVERY error type
adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=1)
```

If an OFS query times out or gets a transient 5xx, `urllib3` retries it once. That means OFS p99 can become `2 × OFS_TIMEOUT`. Fix with an explicit `Retry` that only retries on connect failures, never on reads:

```python
from urllib3.util.retry import Retry

_retry = Retry(total=0, connect=1, read=0, status=0, raise_on_status=False)
adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=_retry)
```

---

### 3. `OFS_TIMEOUT = 10.0` is 3× too generous — HIGH IMPACT

**File:** `services/fraud_scorer/app.py` line 61

OFS p50 is ~11ms and p99 is ~20ms on the internal mesh. A 10s timeout means a stuck OFS call holds a uvicorn thread for 10s before the 503 is returned to the caller. For a real-time auth service, fail fast:

```python
OFS_TIMEOUT = float(os.environ.get("OFS_TIMEOUT_S", "3.0"))
```

Making it an env var lets production ops tighten it without a rebuild.

---

### 4. CPU request 0.5 for 2 workers — MEDIUM IMPACT (throttling risk)

**File:** `services/fraud_scorer/spec.yaml` lines 23–30

```yaml
resources:
  requests:
    cpu:    "0.5"   # guarantees only 0.25 vCPU per worker
    memory: "1Gi"
  limits:
    cpu:    "2"
    memory: "2Gi"
```

With 2 uvicorn worker processes, a CPU request of 0.5 guarantees only 0.25 vCPU per process. Under burst load, Kubernetes may throttle the container before it reaches the 2-CPU limit (throttling occurs when the guaranteed quota is exceeded). Fix: raise request to `"1"` to match 0.5 vCPU per worker guaranteed.

Also: the `UVICORN_WORKERS` env var is not exposed here — it's hardcoded in the Dockerfile CMD. Expose it so nb04 can inject it from config.

```yaml
resources:
  requests:
    cpu:    "1"
    memory: "2Gi"
  limits:
    cpu:    "2"
    memory: "2Gi"
env:
  UVICORN_WORKERS: __UVICORN_WORKERS__
  OFS_TIMEOUT_S:   "3.0"
```

---

### 5. `total_ms` excludes derived feature computation — MEDIUM IMPACT (measurement accuracy)

**File:** `services/fraud_scorer/app.py` lines 235–251

```python
# Current: total_ms = ofs_ms + xgb_ms  (missing derived feature time + serialisation)
```

Fix by using a single wall-clock span covering the entire compute path:

```python
t_start = time.perf_counter()
raw_features = _query_feature_group(...)
ofs_ms = (time.perf_counter() - t_start) * 1000

features = _compute_derived(raw_features, amount_usd, is_gbr)
feature_vector = ...

t_xgb = time.perf_counter()
proba = float(model.inplace_predict(feature_vector)[0])
xgb_ms = (time.perf_counter() - t_xgb) * 1000

total_ms = (time.perf_counter() - t_start) * 1000   # true wall-clock
```

---

### 6. Uvicorn per-request access logs under load — LOW IMPACT

**File:** `services/fraud_scorer/Dockerfile` line 21

```dockerfile
# Current — default log-level "info" writes one access log line per request
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "2"]
```

Per-request stdout syscalls add ~0.1ms cumulative jitter under high concurrency. Use `--log-level warning` in production. Also: make workers configurable from the env var injected by spec.yaml:

```dockerfile
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port 8080 --workers ${UVICORN_WORKERS:-2} --log-level warning"]
```

---

### 7. `MIN_INSTANCES=1` — single point of queueing — NOTE FOR nb04

**File:** `notebooks/nb04_serving.ipynb` (nb04 c4)

With `MIN_INSTANCES=1`, all traffic goes to one container until SPCS scales up. For a POC this is acceptable. Add a comment and a `config.yaml` key so Zilch can set `MIN_INSTANCES=2` for production without touching notebook code.

Add to `config.yaml`:
```yaml
serving:
  min_instances: 1   # set to 2 for production HA (doubles cost)
  max_instances: 2
  uvicorn_workers: 2
```

And read it in nb04 via `CFG["serving"]`.

---

## Implementation steps

### Step 1 — `services/fraud_scorer/app.py` (5 edits)

1. Replace `xgb.DMatrix` + `model.predict()` with `model.inplace_predict()`
2. Replace `max_retries=1` with explicit `Retry(total=0, connect=1, read=0, status=0)`
3. Change `OFS_TIMEOUT = 10.0` to `float(os.environ.get("OFS_TIMEOUT_S", "3.0"))`
4. Fix `total_ms` to wall-clock span (single `t_start` → `total_ms = (time.perf_counter() - t_start) * 1000`)
5. Add `from urllib3.util.retry import Retry` to imports

### Step 2 — `services/fraud_scorer/spec.yaml`

1. CPU request `"0.5"` → `"1"`
2. Memory request `"1Gi"` → `"2Gi"` (accommodates 2 processes)
3. Add env var `UVICORN_WORKERS: __UVICORN_WORKERS__`
4. Add env var `OFS_TIMEOUT_S: "3.0"`

### Step 3 — `services/fraud_scorer/Dockerfile`

1. Change CMD to shell form with `${UVICORN_WORKERS:-2}` and `--log-level warning`

### Step 4 — `config.yaml` + `config.py`

1. Add `serving.min_instances`, `serving.max_instances`, `serving.uvicorn_workers` to `config.yaml`
2. Expose `SERVING_MIN_INSTANCES`, `SERVING_MAX_INSTANCES`, `SERVING_WORKERS` in `config.py`

### Step 5 — `notebooks/nb04_serving.ipynb`

1. Inject `__UVICORN_WORKERS__` into spec during the spec-injection cell (c4)
2. Use `SERVING_MIN_INSTANCES` / `SERVING_MAX_INSTANCES` in the `CREATE SERVICE` SQL
3. Add a comment noting `min_instances: 2` is recommended for production

### Step 6 — `integrations/thredd_ehi_adapter.py` (NEW)

A self-contained module Zilch drops into their EHI codebase:

```python
"""
thredd_ehi_adapter.py — Drop-in fraud scorer client for Zilch's EHI handler.

Usage:
    scorer = FraudScorerClient(
        scoring_url=os.environ["SNOWFLAKE_SCORING_URL"],
        pat=os.environ["SNOWFLAKE_PAT"],
    )

    # Inside the Thredd auth webhook handler:
    result = scorer.score(thredd_event)
    if result["decision"] == "block":
        return decline_response()
    elif result["decision"] == "flag":
        return approve_with_sca_response()
"""
import os, logging, requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

class FraudScorerClient:
    def __init__(self, scoring_url, pat, timeout_s=4.0):
        ...  # persistent session, same pool pattern as app.py
           # Retry(total=0, connect=1, read=0) — fail-open, never retry on read
    
    def score(self, thredd_event: dict) -> dict:
        """
        Call the SPCS /score endpoint. Fail-open: returns {"decision": "approve",
        "fraud_probability": None, "error": "..."} on any exception or timeout.
        """
        ...
    
    def health_check(self) -> bool:
        """Returns True if the scoring service is reachable and model is loaded."""
        ...
```

Fail-open contract: scoring service outage never blocks a payment.

### Step 7 — `notebooks/nb07_ehi_integration.ipynb` (NEW)

End-to-end demo using real transaction data:

| Cell | Content |
|---|---|
| c1 setup | Load config, get SPCS endpoint and auth from session |
| Section 7.1 | Single Thredd event: sample 1 row from `TXN_TABLE`, format as Thredd EHI payload, call `/score`, print `fraud_probability` + `decision` + timing |
| Section 7.2 | Batch: 50 real rows, score all, show decision distribution (approve/flag/block) + p50/p99 from response timing |
| Section 7.3 | Card-testing burst: `SELECT TOP 1 CUSTOMER_ID FROM TXN_TABLE ORDER BY ...` to pick a real customer with history, send 10 x £1.00 transactions, watch probability escalate — uses real velocity state |
| Section 7.4 | Fail-open: call `thredd_ehi_adapter.FraudScorerClient` with a bad URL, verify it returns `approve` rather than raising |

### Step 8 — `docs/ZILCH_RUNBOOK.md`

1. Add **Step 8: Wire Your EHI Handler** with copy-paste integration code for 3 integration patterns:
   - Synchronous block (safest for POC): call `scorer.score()` before returning auth response
   - Fire-and-forget flag (lowest added latency): approve immediately, flag asynchronously
   - Timeout budget: suggest setting `timeout_s` to `(auth_sla_ms - expected_path_ms) / 1000`
2. Update **Check 3** burst test to sample a real `CUSTOMER_ID` from `TXN_TABLE` (current version uses a synthetic cold-start customer with no OFS state, which undersells the velocity signal)
3. Add a **Performance Notes** section summarising the 5 optimisations and their expected impact

---

## Expected latency improvements

| Optimisation | Est. saving |
|---|---|
| `inplace_predict` vs DMatrix | 1–3ms per request |
| `Retry(read=0)` eliminates retry amplification | removes 2–10s from p99 tail on OFS errors |
| `OFS_TIMEOUT` 10s → 3s | 503 returned 7s faster on failure |
| CPU request 0.5 → 1 | eliminates CPU throttle under burst |
| `--log-level warning` | ~0.1ms jitter under high concurrency |

Cumulative: p50 improves ~2ms; p99 tail dramatically better under any OFS instability.

---

## Critical files

- [`services/fraud_scorer/app.py`](services/fraud_scorer/app.py) — 5 targeted edits (core scoring path)
- [`services/fraud_scorer/spec.yaml`](services/fraud_scorer/spec.yaml) — CPU/memory + env vars
- [`services/fraud_scorer/Dockerfile`](services/fraud_scorer/Dockerfile) — configurable workers + log level
- [`config.yaml`](config.yaml) — add `serving:` block
- [`integrations/thredd_ehi_adapter.py`](integrations/thredd_ehi_adapter.py) — new adapter module
