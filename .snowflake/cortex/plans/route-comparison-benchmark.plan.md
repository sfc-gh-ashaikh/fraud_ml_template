# Plan: Route Comparison Benchmark

## Context

### The measurement gap

Every SPCS `/score` response already returns `timing.total_score_ms`, but this is measured **inside the container** — from the moment the FastAPI handler starts to the moment it returns. It excludes:
- HTTP request transit (caller → SPCS): ~3–8ms via PrivateLink, ~10–50ms over public internet
- HTTP response transit (SPCS → caller): same

To compare the two routing paths the framework needs a second timing layer: client-side wall-clock from `POST /score` start to response received. The delta between that and `total_score_ms` is the pure network overhead per path.

### Two routing paths

| | Path A (Direct) | Path B (Via Microservice) |
|---|---|---|
| Route | EHI → PrivateLink → SPCS | EHI → Zilch microservice → PrivateLink → SPCS |
| Extra hops | 0 | 2 (EHI↔microservice within AWS VPC) |
| Extra processing | — | microservice auth/enrichment logic |
| Expected overhead vs SPCS-internal | ~6–16ms (PrivateLink round-trip) | ~16–46ms (PrivateLink + 2 VPC hops + processing) |
| Advantage | Lowest possible latency | Allows existing fraud orchestration logic to stay in-place |

### What is currently present

- `integrations/thredd_ehi_adapter.py` — `FraudScorerClient.score()` makes the SPCS HTTP call but does not expose client-side wall-clock time
- `notebooks/nb07_ehi_integration.ipynb` — tests the direct path but timing comes from SPCS response body only
- `notebooks/nb06_latency_proof.ipynb` — same pattern, SPCS-internal timing only

---

## Implementation steps

### Step 1 — Add `score_timed()` to `FraudScorerClient`

**File:** [`integrations/thredd_ehi_adapter.py`](integrations/thredd_ehi_adapter.py)

Add one new method alongside `score()`. The existing `score()` is unchanged so all callers keep working:

```python
def score_timed(self, thredd_event: dict) -> dict:
    """Like score(), but also returns client_round_trip_ms (wall-clock including HTTP transit)."""
    t0 = time.perf_counter()
    result = self.score(thredd_event)
    client_ms = (time.perf_counter() - t0) * 1000
    result = {**result, "client_round_trip_ms": round(client_ms, 2)}
    if result.get("timing"):
        result["timing"]["network_overhead_ms"] = round(
            client_ms - result["timing"]["total_score_ms"], 2
        )
    return result
```

`network_overhead_ms` = round-trip HTTP transport cost, making the PrivateLink vs public internet difference visible in the benchmark numbers.

---

### Step 2 — Create `integrations/route_comparison.py`

New file with three components:

**`PathAClient`** — thin wrapper, just calls `score_timed()`:
```python
class PathAClient:
    """Direct path: EHI → PrivateLink → SPCS."""
    def __init__(self, scorer: FraudScorerClient): ...
    def score(self, event): return self._scorer.score_timed(event)
```

**`PathBSimulator`** — adds configurable microservice hop overhead using `time.sleep()` (not fake numbers — sleep actually blocks the thread, matching how a real HTTP call would hold the caller):
```python
class PathBSimulator:
    """
    Simulates: EHI → microservice (AWS VPC) → PrivateLink → SPCS.

    Parameters
    ----------
    scorer           : underlying FraudScorerClient (real SPCS calls)
    transit_ms       : one-way transit EHI ↔ microservice (same VPC, default 3ms)
    processing_ms    : microservice processing time before calling SPCS (default 10ms)

    Defaults represent a minimal well-optimised microservice.
    Increase processing_ms to model enrichment/KYC logic.
    """
    def score(self, event) -> dict:
        t_total = time.perf_counter()
        time.sleep(self._transit_ms / 1000)       # inbound hop EHI → microservice
        time.sleep(self._processing_ms / 1000)    # microservice does its thing
        spcs_result = self._scorer.score_timed(event)
        time.sleep(self._transit_ms / 1000)       # outbound hop microservice → EHI
        total_ms = (time.perf_counter() - t_total) * 1000
        return {
            **spcs_result,
            "path_b_timing": {
                "transit_ms":           self._transit_ms * 2,
                "ms_processing_ms":     self._processing_ms,
                "spcs_round_trip_ms":   spcs_result["client_round_trip_ms"],
                "total_path_b_ms":      round(total_ms, 2),
            }
        }
```

**`run_comparison()`** — runs both paths on the same payload list, returns a results dict with per-path timing arrays for reporting:
```python
def run_comparison(path_a, path_b, payloads, warmup=5):
    """Returns {"path_a": [...timings], "path_b": [...timings]}"""
```

---

### Step 3 — Create `notebooks/nb08_route_comparison.ipynb`

Five cells:

| Cell | Content |
|---|---|
| Setup | Load config, get SPCS endpoint, build `FraudScorerClient`, `PathAClient`, `PathBSimulator` |
| 8.1 Architecture | Markdown + ASCII path diagrams showing hop-by-hop expected latency for each route |
| 8.2 Path A benchmark | 50 real transactions via `PathAClient`; reports `client_round_trip_ms`, `total_score_ms`, `network_overhead_ms` at p50/p95/p99 |
| 8.3 Path B benchmark | Same 50 transactions via `PathBSimulator` (default: 3ms transit, 10ms processing); reports `total_path_b_ms`, decomposed timing; re-runs with `processing_ms=20` to show enrichment cost |
| 8.4 Comparison + recommendation | Side-by-side table; calculates overhead vs Path A; prints a clear recommendation paragraph |

The comparison table output will look like:

```
                    Path A (Direct)    Path B (10ms proc)    Path B (20ms proc)
────────────────────────────────────────────────────────────────────────────────
SPCS internal p50       ~12ms               ~12ms                 ~12ms
SPCS internal p99       ~18ms               ~18ms                 ~18ms
Client round-trip p50   ~20ms               ~39ms                 ~49ms
Client round-trip p99   ~30ms               ~49ms                 ~59ms
Overhead vs Path A p99   0ms               +19ms                 +29ms
```

The cell explicitly states: "SPCS-internal latency is identical on both paths — the difference is entirely network topology and microservice processing. If Zilch's microservices add ≤ 10ms of processing and the EHI SLA is 200ms+, Path B is viable. If processing grows to 30–50ms under load, Path A is the only option that stays inside a 50ms fraud-check budget."

---

### Step 4 — Update `docs/ZILCH_RUNBOOK.md`

Add a "Routing Architecture Options" section between Step 8 and the Validation Checklist:

```markdown
## Routing Architecture Options

Two integration patterns are supported. Run `notebooks/nb08_route_comparison.ipynb`
to benchmark both against your live SPCS service.

### Option A — Direct (recommended for lowest latency)
EHI → PrivateLink → SPCS

The `FraudScorerClient` in `integrations/thredd_ehi_adapter.py` implements this
directly. Total path: ~20–30ms p99 (6–12ms PrivateLink round-trip + ~12–20ms SPCS internal).

### Option B — Via existing microservices
EHI → Zilch AWS microservice → PrivateLink → SPCS

Use this if your existing fraud orchestration service must remain in the call path
(e.g. for KYC checks, rate limiting, or audit logging that cannot move to the EHI
handler directly). The `PathBSimulator` in `integrations/route_comparison.py`
benchmarks this path with configurable microservice overhead.

Rule of thumb: if your microservice adds > 30ms of processing under p99 load,
Option A is necessary to stay within a 50ms fraud-check budget.
```

---

## Timing model (reference for the benchmark cells)

```
Path A:
  [EHI] ──→ network_in (~3-8ms) ──→ [SPCS: OFS+XGB ~12-20ms] ──→ network_out (~3-8ms) ──→ [EHI]
  client_round_trip_ms ≈ 18–36ms p99

Path B (10ms microservice):
  [EHI] ──→ transit (~3ms) ──→ [MS: 10ms] ──→ transit (~3ms+PL ~3-8ms) ──→ [SPCS: ~12-20ms]
         ──→ transit back (~3-8ms+3ms) ──→ [EHI]
  total_path_b_ms ≈ 37–55ms p99
```

---

## Critical files

- [`integrations/thredd_ehi_adapter.py`](integrations/thredd_ehi_adapter.py) — add `score_timed()` method (1 new method, existing `score()` unchanged)
- [`integrations/route_comparison.py`](integrations/route_comparison.py) — new: `PathAClient`, `PathBSimulator`, `run_comparison()`
- [`notebooks/nb08_route_comparison.ipynb`](notebooks/nb08_route_comparison.ipynb) — new: benchmark notebook
- [`docs/ZILCH_RUNBOOK.md`](docs/ZILCH_RUNBOOK.md) — add "Routing Architecture Options" section
