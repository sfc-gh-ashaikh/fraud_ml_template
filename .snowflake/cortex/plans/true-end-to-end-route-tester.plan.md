# Plan: True End-to-End Route Tester

## Context

The previous plan used `time.sleep()` to simulate the microservice hop overhead. The correct approach is to make real HTTP calls to real endpoints and measure actual latency from within the same network context as Zilch's EHI handler — i.e., from inside their AWS VPC, not from a Snowflake Notebook.

This requires a deployable service (`services/route_tester/`) that runs in Zilch's AWS environment and fires real Thredd authorization events at both paths simultaneously.

### The two real paths under test

```
Path A — Direct:
  Thredd ──► EHI ──► [route_tester sends] ──► PrivateLink ──► SPCS
                                                                └── OFS + XGBoost
                                                                └── {decision, timing}

Path B — Via microservices:
  Thredd ──► EHI ──► [route_tester sends] ──► Zilch microservice (AWS VPC)
                                                └── (microservice calls SPCS or its own logic)
                                                └── {decision}
```

Both calls are fired **simultaneously** from route_tester using `ThreadPoolExecutor`, so each path's latency is measured independently rather than sequentially.

### What Zilch needs to provide

One value: `routing.path_b_url` in `config.yaml` — the URL of their existing fraud microservice that accepts Thredd-format POST events.

Everything else (Path A URL, PAT, field names) is already configured.

---

## What is NOT changing

- `services/fraud_scorer/` — the SPCS scoring service is unchanged
- `integrations/thredd_ehi_adapter.py` — `score()` and `health_check()` are unchanged
- All existing notebooks (nb00–nb07) — unchanged
- `config.yaml` existing keys — unchanged, only a new `routing:` section is added

---

## Implementation steps

### Step 1 — Add `score_timed()` to `FraudScorerClient`

**File:** [`integrations/thredd_ehi_adapter.py`](integrations/thredd_ehi_adapter.py)

Single new method — `score()` is unchanged so all existing callers keep working:

```python
def score_timed(self, thredd_event: dict) -> dict:
    """score() plus client_round_trip_ms (wall-clock including HTTP transit)."""
    t0 = time.perf_counter()
    result = self.score(thredd_event)
    client_ms = round((time.perf_counter() - t0) * 1000, 2)
    result = {**result, "client_round_trip_ms": client_ms}
    if result.get("timing"):
        result["timing"]["network_overhead_ms"] = round(
            client_ms - result["timing"]["total_score_ms"], 2
        )
    return result
```

`network_overhead_ms` is the PrivateLink round-trip cost visible to the caller — the delta between what SPCS measured internally and what the caller actually experienced.

---

### Step 2 — Add `routing:` block to `config.yaml` and `config.py`

**File:** [`config.yaml`](config.yaml)

```yaml
# ── Routing test ──────────────────────────────────────────────────────────────
# Used by services/route_tester/ and notebooks/nb08_route_comparison.ipynb
# to benchmark Path A (direct to SPCS) vs Path B (via existing microservice).
routing:
  # Path A endpoint: filled in automatically by nb04 (same as serving endpoint).
  # Override here if you need to test a different SPCS instance.
  path_a_url: ""

  # Path B endpoint: Zilch's existing fraud microservice URL.
  # Must accept a Thredd-format POST body and return a JSON response with "decision".
  # Example: "https://fraud-ms.internal.zilch.com/authorize"
  path_b_url: ""

  # Timeout for each path (seconds). Route tester fails-open if either exceeds this.
  timeout_s: 5.0
```

**File:** [`config.py`](config.py)

```python
ROUTE_PATH_A_URL  = CFG["routing"].get("path_a_url", "")
ROUTE_PATH_B_URL  = CFG["routing"].get("path_b_url", "")
ROUTE_TIMEOUT_S   = CFG["routing"].get("timeout_s", 5.0)
```

---

### Step 3 — Create `services/route_tester/`

New service alongside `services/fraud_scorer/`. Three files:

#### `services/route_tester/app.py`

FastAPI service with three endpoints:

**`GET /health`** — checks both Path A and Path B are reachable:
```python
@app.get("/health")
def health():
    return {
        "path_a_reachable": _check_url(PATH_A_URL),
        "path_b_reachable": _check_url(PATH_B_URL),
        "path_a_url": PATH_A_URL,
        "path_b_url": PATH_B_URL,
    }
```

**`POST /compare`** — fires a Thredd event at both paths simultaneously and returns timing:
```python
@app.post("/compare")
def compare(payload: dict):
    """
    Send one Thredd event to both Path A (SPCS direct) and Path B (microservice)
    simultaneously. Returns side-by-side timing.

    The same payload is used for both calls so results are directly comparable.
    """
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_a = ex.submit(_score_path_a, payload)
        f_b = ex.submit(_score_path_b, payload)
        result_a = f_a.result()
        result_b = f_b.result()

    return {
        "path_a": result_a,
        "path_b": result_b,
        "comparison": {
            "spcs_internal_ms":         result_a.get("spcs_internal_ms"),
            "path_a_client_ms":         result_a.get("client_round_trip_ms"),
            "path_b_client_ms":         result_b.get("client_round_trip_ms"),
            "overhead_b_vs_a_ms":       round(
                (result_b.get("client_round_trip_ms") or 0)
                - (result_a.get("client_round_trip_ms") or 0), 2
            ),
        },
    }
```

`_score_path_a` uses `FraudScorerClient.score_timed()`. `_score_path_b` is a raw `requests.Session.post()` to `PATH_B_URL` with client-side wall-clock. Both are fail-open.

**`POST /benchmark`** — runs n comparisons and returns percentiles:
```python
@app.post("/benchmark")
def benchmark(n: int = 50):
    """Run n compare() calls against the same test payload, report p50/p95/p99."""
```

This endpoint is what nb08 calls when deployed in Zilch's VPC. It returns:
```json
{
  "n": 50,
  "path_a": {"p50_ms": 20.1, "p95_ms": 24.3, "p99_ms": 28.7},
  "path_b": {"p50_ms": 38.4, "p95_ms": 45.1, "p99_ms": 52.6},
  "overhead_b_vs_a": {"p50_ms": 18.3, "p95_ms": 20.8, "p99_ms": 23.9}
}
```

#### `services/route_tester/Dockerfile`

Follows the same pattern as `services/fraud_scorer/Dockerfile` — python:3.11-slim, installs fastapi + uvicorn + requests + xgboost, exposes 8081:

```dockerfile
FROM --platform=linux/amd64 python:3.11-slim
WORKDIR /app
COPY app.py .
RUN pip install --no-cache-dir fastapi==0.115.0 uvicorn[standard]==0.32.0 requests==2.32.3 numpy==1.26.4 xgboost==2.1.1
EXPOSE 8081
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port 8081 --log-level warning"]
```

#### `services/route_tester/spec.yaml`

SPCS spec for deploying the route tester alongside the scoring service (optional — can also be deployed on plain AWS ECS/EKS):

```yaml
spec:
  containers:
    - name: route-tester
      image: __ROUTE_TESTER_IMAGE_URL__
      env:
        SNOWFLAKE_PAT:   __SNOWFLAKE_PAT__
        PATH_A_URL:      __PATH_A_URL__
        PATH_B_URL:      __PATH_B_URL__
        ROUTE_TIMEOUT_S: __ROUTE_TIMEOUT_S__
      resources:
        requests: { cpu: "0.5", memory: "512Mi" }
        limits:   { cpu: "1",   memory: "1Gi" }
  endpoints:
    - name: route-tester
      port: 8081
      public: true
```

---

### Step 4 — Create `notebooks/nb08_route_comparison.ipynb`

Five cells using real data — no simulation:

| Cell | Content |
|---|---|
| Setup | Load config, confirm `ROUTE_PATH_B_URL` is set, discover SPCS endpoint, initialise `FraudScorerClient`, verify both endpoints via `/health` |
| 8.1 Architecture | Diagram showing both paths with hop labels, explains what each measurement captures |
| 8.2 Path A benchmark | 50 real Thredd-format payloads from `TXN_TABLE` → `score_timed()` → report `client_round_trip_ms`, `spcs_internal_ms`, `network_overhead_ms` at p50/p95/p99 |
| 8.3 Path B benchmark | Same 50 payloads → `requests.post(ROUTE_PATH_B_URL)` with wall-clock → report `client_round_trip_ms` at p50/p95/p99 |
| 8.4 Comparison + recommendation | Side-by-side table; if `route_tester` is deployed in Zilch's VPC, call `/benchmark?n=100` on it to get in-VPC numbers; explicit recommendation paragraph |

The notebook includes a prominent note:

> **Measurement context matters.** Sections 8.2 and 8.3 measure latency from Snowflake Notebooks, which includes the Snowflake datacenter → Zilch's network path. For true EHI-native numbers, deploy `services/route_tester/` inside Zilch's AWS VPC (see runbook Step 9) and call its `/benchmark` endpoint from here — those numbers reflect the path as the EHI handler itself would experience it.

---

### Step 5 — Update `notebooks/nb04_serving.ipynb`

Add a cell at the end of nb04 that:
- Writes the resolved `SCORING_URL` back to `config.yaml → routing.path_a_url`
- Prints a reminder to fill in `routing.path_b_url` before running nb08

This ensures `path_a_url` is always in sync with the deployed service without manual copy-paste.

---

### Step 6 — Update `docs/ZILCH_RUNBOOK.md`

Add **Step 9: Route Comparison Testing** before the Validation Checklist:

```markdown
## Step 9: Route Comparison Testing

Benchmarks Path A (EHI → SPCS direct) vs Path B (EHI → existing microservice → SPCS)
using real Thredd-format events from your transaction data.

### 9.1 Configure Path B endpoint
Edit config.yaml:
  routing.path_b_url: "https://your-fraud-ms.internal.zilch.com/authorize"

### 9.2 Option 1 — Run from Snowflake Notebooks (quick)
Open notebooks/nb08_route_comparison.ipynb.
Results reflect Snowflake→Zilch network path, not in-VPC latency.

### 9.3 Option 2 — Deploy route_tester in Zilch's AWS VPC (accurate)
Build and deploy services/route_tester/ to an ECS task or EKS pod
in the same VPC as your EHI handler. Call its /benchmark endpoint
from nb08 Section 8.4 for true EHI-native latency numbers.

### 9.4 Interpreting results
- path_a client_round_trip_ms: what your EHI pays per transaction on Path A
- path_b client_round_trip_ms: what your EHI pays on Path B
- overhead_b_vs_a_ms: the cost of keeping the microservice in the call path
- spcs_internal_ms: identical on both paths — this is never the bottleneck
```

Also update the Overview architecture diagram at the top of the runbook to show both routing options.

---

## Files changed

| File | Change |
|---|---|
| [`config.yaml`](config.yaml) | Add `routing:` section |
| [`config.py`](config.py) | Expose `ROUTE_PATH_A_URL`, `ROUTE_PATH_B_URL`, `ROUTE_TIMEOUT_S` |
| [`integrations/thredd_ehi_adapter.py`](integrations/thredd_ehi_adapter.py) | Add `score_timed()` method |
| [`services/route_tester/app.py`](services/route_tester/app.py) | New — FastAPI service with `/health`, `/compare`, `/benchmark` |
| [`services/route_tester/Dockerfile`](services/route_tester/Dockerfile) | New — deployable in Zilch's AWS VPC |
| [`services/route_tester/spec.yaml`](services/route_tester/spec.yaml) | New — optional SPCS deployment |
| [`notebooks/nb08_route_comparison.ipynb`](notebooks/nb08_route_comparison.ipynb) | New — real end-to-end benchmark notebook |
| [`notebooks/nb04_serving.ipynb`](notebooks/nb04_serving.ipynb) | Auto-populate `routing.path_a_url` after deploy |
| [`docs/ZILCH_RUNBOOK.md`](docs/ZILCH_RUNBOOK.md) | Step 9 + updated overview diagram |
