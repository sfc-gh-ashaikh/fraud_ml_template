# Plan: True End-to-End Simplification

## What changes and why

| File | Problem | Fix |
|---|---|---|
| `nb06` Section 6.2 | `DEMO_CUST_{random}` — synthetic customer ID | Sample a real customer from `TXN_TABLE` |
| `nb06` Section 6.1 | Verbose platform commentary, not a test | Remove, keep single endpoint check |
| `nb06` Section 6.3 | Reports SPCS-internal timing only, misses HTTP transport | Add client-side wall-clock (`score_timed`) |
| `nb07` Section 7.4 | `https://does-not-exist.invalid` fake-URL simulation | Remove — replace with real endpoint pre-flight |
| `nb07` Sections 7.1–7.3 | Use `scorer.score()`, missing client-side timing | Upgrade to `scorer.score_timed()` |
| No nb08 | No real two-path route comparison | Create with real HTTP calls to both paths |
| No `services/route_tester/` | No deployable in-VPC tester for Path B | Create FastAPI service |
| `config.yaml` | No routing config | Add `routing:` block |
| Runbook | References simulation, no route comparison step | Update Steps 7–9, architecture diagram |

---

## Final notebook structure

```
nb00  Data bridge (real customer table → FRAUD_TRANSACTIONS view)
nb01  Synthetic data (sandbox only — clearly marked, skip for real data)
nb02  Online Feature Store setup
nb03  XGBoost training
nb04  SPCS deployment
nb05  Monitoring + retraining task
nb06  Feature Freshness + Scoring Latency      ← cleaned, real data only
nb07  EHI Integration (scoring via adapter)    ← remove simulation section
nb08  Route Comparison: Path A vs Path B       ← new, real HTTP only
```

---

## Step 1 — Add `score_timed()` to `integrations/thredd_ehi_adapter.py`

One new method, `score()` unchanged:

```python
import time

def score_timed(self, thredd_event: dict) -> dict:
    """score() plus client_round_trip_ms and network_overhead_ms."""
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

`network_overhead_ms` = HTTP round-trip cost (PrivateLink + serialisation) visible to the caller.

---

## Step 2 — Update `config.yaml` + `config.py`

Add a `routing:` block to [`config.yaml`](config.yaml). This is the only value Zilch needs to fill in before running nb08:

```yaml
# ── Routing comparison ────────────────────────────────────────────────────────
# Used by nb08_route_comparison.ipynb and services/route_tester/.
routing:
  # Path A: filled automatically by nb04 (same as the SPCS serving endpoint).
  path_a_url: ""

  # Path B: Zilch's existing fraud microservice URL.
  # Must accept a Thredd-format POST body (same fields as payload_mapping above).
  # Example: "https://fraud-service.internal.zilch.com/authorize"
  path_b_url: ""

  # Timeout for each path (seconds).
  timeout_s: 5.0
```

Add to [`config.py`](config.py):
```python
ROUTE_PATH_A_URL = CFG["routing"].get("path_a_url", "")
ROUTE_PATH_B_URL = CFG["routing"].get("path_b_url", "")
ROUTE_TIMEOUT_S  = CFG["routing"].get("timeout_s", 5.0)
```

---

## Step 3 — Rewrite `notebooks/nb06_latency_proof.ipynb`

**Section removed:** verbose 6.1 platform commentary.

**Section 6.1 — Feature Freshness (real customer)**

Replace `DEMO_CUST_{random}` with a real customer sampled from `TXN_TABLE`. This tests that OFS CONTINUOUS aggregation picks up events for real production customers in < 2s:

```python
# Sample a real customer with recent transaction history
fresh_row = session.sql(f'''
    SELECT CUSTOMER_ID, MERCHANT_ID, WALLET_DPAN, IP_ADDRESS,
           PURCHASE_AMOUNT, MERCHANT_COUNTRY
    FROM {TXN_TABLE}
    ORDER BY TRANSACTION_TS DESC
    LIMIT 1
''').collect()[0]
test_cust  = fresh_row['CUSTOMER_ID']
# ... ingest via OFS REST, poll PURCHASES_NUM_L1H, measure to < 2s
```

**Section 6.2 — Scoring Latency with client-side timing**

Section 6.3 currently reports SPCS-internal timing only. Upgrade to use `score_timed()` and report both SPCS-internal and client round-trip:

```python
from integrations.thredd_ehi_adapter import FraudScorerClient
scorer = FraudScorerClient(scoring_url=SCORING_URL, pat=PAT)

timings = []
for row in samples:
    r = scorer.score_timed(build_payload(row))
    if r.get("timing"):
        timings.append(r["timing"])
        timings[-1]["client_round_trip_ms"] = r["client_round_trip_ms"]

# Report both layers
print(f'  SPCS internal   p50={pct(tot_arr,50)}ms  p99={pct(tot_arr,99)}ms')
print(f'  Client round-trip p50={pct(rtt_arr,50)}ms  p99={pct(rtt_arr,99)}ms')
print(f'  Network overhead  p50={pct(net_arr,50)}ms  p99={pct(net_arr,99)}ms')
```

Header updated to remove "internal mesh only" caveat — nb06 now measures the full observable latency from the caller's perspective.

---

## Step 4 — Rewrite `notebooks/nb07_ehi_integration.ipynb`

**Section removed:** 7.4 Fail-open (fake URL simulation).

**Sections 7.1–7.3 upgraded:** replace `scorer.score()` with `scorer.score_timed()` throughout so all timing output includes `client_round_trip_ms`.

**Section 7.4 replaced with: Pre-flight Connectivity Check**

Instead of a fake URL, verify real endpoints are reachable before go-live:

```python
print('7.4 PRE-FLIGHT CONNECTIVITY CHECK')
# Check SPCS health endpoint
health = scorer.health_check()
print(f'  SPCS health     : {"OK" if health else "FAIL"}')
print(f'  Model loaded    : {health}')
print(f'  Field mapping   :')
for k in ['customer_id', 'merchant_id', 'wallet_dpan', 'ip_address', 'amount_usd']:
    print(f'    {k:20s} → {PAYLOAD[k]}')

# If Path B is configured, check it too
if ROUTE_PATH_B_URL:
    try:
        r = req.get(f'{ROUTE_PATH_B_URL}/health', timeout=5)
        print(f'  Path B endpoint : {r.status_code}')
    except Exception as e:
        print(f'  Path B endpoint : UNREACHABLE — {e}')
else:
    print('  Path B endpoint : not configured (set routing.path_b_url in config.yaml for nb08)')

print()
print('All checks passed — integration is ready.' if health else 'Fix failures above before go-live.')
```

This tells Zilch whether their real infrastructure is wired up correctly, not whether a fake URL fails.

---

## Step 5 — Create `services/route_tester/`

Three files following the same pattern as `services/fraud_scorer/`.

### `services/route_tester/app.py`

FastAPI service that fires one Thredd event at both paths simultaneously and returns real measured latency:

```python
# Env vars
PATH_A_URL      = os.environ["PATH_A_URL"]      # SPCS endpoint
PATH_B_URL      = os.environ["PATH_B_URL"]      # Zilch microservice endpoint
SNOWFLAKE_PAT   = os.environ["SNOWFLAKE_PAT"]
ROUTE_TIMEOUT_S = float(os.environ.get("ROUTE_TIMEOUT_S", "5.0"))

# Initialise scorer for Path A
scorer = FraudScorerClient(scoring_url=PATH_A_URL, pat=SNOWFLAKE_PAT, timeout_s=ROUTE_TIMEOUT_S)

@app.get("/health")
def health():
    return {
        "path_a_reachable": scorer.health_check(),
        "path_b_reachable": _check_reachable(PATH_B_URL),
        "path_a_url": PATH_A_URL,
        "path_b_url": PATH_B_URL,
    }

@app.post("/compare")
def compare(payload: dict):
    """Fire one Thredd event at both paths simultaneously. Returns side-by-side timing."""
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_a = ex.submit(scorer.score_timed, payload)
        f_b = ex.submit(_call_path_b, payload)
        result_a = f_a.result()
        result_b = f_b.result()
    return {
        "path_a": result_a,
        "path_b": result_b,
        "comparison": {
            "spcs_internal_ms":     result_a.get("timing", {}).get("total_score_ms"),
            "path_a_client_ms":     result_a.get("client_round_trip_ms"),
            "path_b_client_ms":     result_b.get("client_round_trip_ms"),
            "overhead_b_vs_a_ms":   round(
                (result_b.get("client_round_trip_ms") or 0)
                - (result_a.get("client_round_trip_ms") or 0), 2
            ),
        },
    }

@app.post("/benchmark")
def benchmark(n: int = 100):
    """Run n /compare calls and return p50/p95/p99 for both paths."""
```

`_call_path_b` is a raw `requests.Session.post()` to `PATH_B_URL` with wall-clock timing — no wrapping, no transformation. Path B's response shape is whatever their microservice returns.

### `services/route_tester/Dockerfile`

```dockerfile
FROM --platform=linux/amd64 python:3.11-slim
WORKDIR /app
COPY app.py thredd_ehi_adapter.py ./
RUN pip install --no-cache-dir fastapi==0.115.0 uvicorn[standard]==0.32.0 requests==2.32.3 numpy==1.26.4
EXPOSE 8081
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port 8081 --log-level warning"]
```

Copies `thredd_ehi_adapter.py` alongside `app.py` so the container is self-contained. Zilch deploys this as an ECS task or EKS pod in the same VPC as their EHI handler.

### `services/route_tester/spec.yaml`

Optional SPCS deployment spec (if Zilch prefers to run it in Snowflake rather than AWS):

```yaml
spec:
  containers:
    - name: route-tester
      image: __ROUTE_TESTER_IMAGE_URL__
      env:
        PATH_A_URL:      __PATH_A_URL__
        PATH_B_URL:      __PATH_B_URL__
        SNOWFLAKE_PAT:   __SNOWFLAKE_PAT__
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

## Step 6 — Create `notebooks/nb08_route_comparison.ipynb`

Four cells, no simulation:

**Setup:** Load config, check `ROUTE_PATH_B_URL` is set (raise clear error if not), discover SPCS endpoint, verify both endpoints via route_tester `/health`. If route_tester is not deployed, fall back to calling both paths directly from the notebook with a note that in-VPC numbers from route_tester will be lower.

**Section 8.1 — Path A: Direct to SPCS**

50 real Thredd-format payloads from `TXN_TABLE` → `scorer.score_timed()`:
```
Reports: SPCS internal p50/p95/p99, client round-trip p50/p95/p99, network overhead p50/p95/p99
```

**Section 8.2 — Path B: Via Zilch Microservice**

Same 50 payloads → raw `requests.post(ROUTE_PATH_B_URL)` with wall-clock:
```
Reports: client round-trip p50/p95/p99 for the full microservice path
```

**Section 8.3 — Side-by-side comparison + recommendation**

```
                     Path A (Direct)    Path B (Microservice)
──────────────────────────────────────────────────────────────
SPCS internal p99    ~18ms              ~18ms  (identical)
Client p50           ~20ms              ?ms
Client p99           ~28ms              ?ms
Overhead vs A p99    0ms                +?ms

Recommendation: If Path B overhead exceeds 30ms p99, Path A is required
to stay within a 50ms real-time fraud check budget.
```

**Note in notebook:** "These measurements run from Snowflake Notebooks. For EHI-native numbers (lower and more accurate), deploy `services/route_tester/` in your AWS VPC and call its `/benchmark?n=100` endpoint instead of sections 8.1–8.2."

---

## Step 7 — Update `notebooks/nb04_serving.ipynb`

Add one cell at the end of nb04 that writes the deployed SPCS URL back to `config.yaml → routing.path_a_url`:

```python
# Persist scoring URL to config.yaml so nb08 picks it up automatically
import yaml, re
config_path = os.path.join(REPO_ROOT, 'config.yaml')
with open(config_path) as f:
    raw = f.read()
raw = re.sub(r"(path_a_url:\s*)['\"].*?['\"]", f'path_a_url: "{SCORING_URL}"', raw)
with open(config_path, 'w') as f:
    f.write(raw)
print(f'routing.path_a_url set to: {SCORING_URL}')
print()
print('Next: set routing.path_b_url in config.yaml to your microservice URL, then run nb08.')
```

---

## Step 8 — Update `docs/ZILCH_RUNBOOK.md`

**Overview architecture diagram** — replace single-path diagram with both paths:

```
Path A (Direct):
  Thredd EHI ──► AWS PrivateLink ──► SPCS Scoring Service ──► {decision}

Path B (Via Microservice):
  Thredd EHI ──► Zilch AWS Microservice ──► AWS PrivateLink ──► SPCS ──► {decision}

Run notebooks/nb08_route_comparison.ipynb to benchmark both paths against
your live infrastructure and determine which fits your latency budget.
```

**Step 7** (currently "Run the Demo") — rewritten:
- Refers to nb06 (feature freshness + scoring latency with client-side timing)
- No simulation language

**Step 8** (EHI wiring) — no changes needed to the content

**Step 9: Route Comparison** — new:
- Fill in `routing.path_b_url` in config.yaml
- Deploy `services/route_tester/` in Zilch's AWS VPC (Dockerfile provided) OR run from Snowflake Notebooks
- Run nb08, read the side-by-side table
- Decision rule: if Path B p99 overhead > 30ms, use Path A

**Validation Checklist** — replace Check 1/2/3 with:
- Check 1: Feature freshness < 2s (nb06 section 6.1 — PASS/FAIL from real customer)
- Check 2: End-to-end latency p99 < 30ms client round-trip (nb06 section 6.2)
- Check 3: Card-testing burst escalates by txn 3–4 (nb07 section 7.3)
- Check 4: Route comparison shows Path A overhead < Path B (nb08)

**nb01 reference** — add a note in the "Step 2: Map Your Transaction Data" section: "Do not run nb01 — synthetic data generation is not used in this deployment."

---

## Critical files

- [`notebooks/nb06_latency_proof.ipynb`](notebooks/nb06_latency_proof.ipynb) — rewrite: real customer freshness + client-side timing
- [`notebooks/nb07_ehi_integration.ipynb`](notebooks/nb07_ehi_integration.ipynb) — remove simulation section, upgrade to score_timed
- [`services/route_tester/app.py`](services/route_tester/app.py) — new: real two-path comparison service
- [`integrations/thredd_ehi_adapter.py`](integrations/thredd_ehi_adapter.py) — add score_timed()
- [`docs/ZILCH_RUNBOOK.md`](docs/ZILCH_RUNBOOK.md) — updated overview, Steps 7–9, validation checklist
