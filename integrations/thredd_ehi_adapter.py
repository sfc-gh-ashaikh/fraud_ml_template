"""
thredd_ehi_adapter.py — Drop-in fraud scorer client for Zilch's EHI handler.

This module wraps the SPCS /score endpoint in a fail-open client. A scoring
service outage or timeout never blocks a payment: the client logs a warning and
returns {"decision": "approve", "fraud_probability": None, "error": "..."}.

Usage
-----
    import os
    from thredd_ehi_adapter import FraudScorerClient

    # Initialise once at application startup (not per-request).
    scorer = FraudScorerClient(
        scoring_url=os.environ["SNOWFLAKE_SCORING_URL"],
        pat=os.environ["SNOWFLAKE_PAT"],
    )

    # Inside your Thredd authorization webhook handler:
    result = scorer.score(thredd_event)

    if result["decision"] == "block":
        return decline_response(reason="FRAUD_BLOCK")
    elif result["decision"] == "flag":
        # Approve but require SCA step-up, or queue for manual review.
        return approve_with_review(flag_reason="FRAUD_FLAG")
    else:
        return approve_response()

Environment variables
---------------------
    SNOWFLAKE_SCORING_URL  Public SPCS endpoint (PrivateLink or direct DNS)
    SNOWFLAKE_PAT          Snowflake PAT with FRAUD_MLOPS role

Thredd EHI field names (default)
---------------------------------
The SPCS scoring service already accepts the Thredd field names by default:
    Cust_Ref, Merchant_Id, Token_Ref, IP_Address,
    Trans_Amount, Merch_Country, Trans_DateTime
These match config.yaml → payload_mapping and require no transformation.
"""
import logging
import os
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)


class FraudScorerClient:
    """
    Thread-safe HTTP client for the SPCS fraud scoring service.

    Parameters
    ----------
    scoring_url : str
        Base URL of the SPCS service (e.g. https://<dns-name>).
    pat : str
        Snowflake PAT with FRAUD_MLOPS role.
    timeout_s : float
        Per-request timeout in seconds. Default 4.0. Set this to
        (your_auth_sla_ms - expected_internal_path_ms) / 1000 to leave
        yourself a time budget before the Thredd deadline.
    pool_size : int
        HTTP connection pool size. Match to your EHI's concurrency level.
    """

    def __init__(self, scoring_url: str, pat: str,
                 timeout_s: float = 4.0, pool_size: int = 20):
        self._url = scoring_url.rstrip("/")
        self._timeout = timeout_s

        # Retry only on connect failures — never on reads.
        # A read retry would double the worst-case latency on a slow OFS call.
        _retry = Retry(total=0, connect=1, read=0, status=0, raise_on_status=False)
        adapter = HTTPAdapter(
            pool_connections=pool_size,
            pool_maxsize=pool_size,
            max_retries=_retry,
        )
        self._session = requests.Session()
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)
        self._session.headers.update({
            "Authorization": f'Snowflake Token="{pat}"',
            "Content-Type": "application/json",
        })

        log.info("FraudScorerClient initialised: %s (timeout=%.1fs)", self._url, timeout_s)

    def score(self, thredd_event: dict) -> dict:
        """
        Score a Thredd EHI authorization event.

        The event dict is passed through to the SPCS /score endpoint without
        transformation — the scoring service already understands Thredd field
        names (Cust_Ref, Merchant_Id, Token_Ref, etc.).

        Returns
        -------
        dict with keys:
            fraud_probability : float or None   (None if service unreachable)
            decision          : "approve" | "flag" | "block"
            timing            : dict or None    (ofs_query_ms, xgboost_ms, total_score_ms)
            error             : str or None     (set when fail-open triggered)
        """
        if not thredd_event.get("Trans_DateTime"):
            thredd_event = {**thredd_event,
                            "Trans_DateTime": datetime.now(timezone.utc).isoformat()}
        try:
            resp = self._session.post(
                f"{self._url}/score",
                json=thredd_event,
                timeout=self._timeout,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            # Fail-open: log the error, return approve so no payment is blocked.
            log.warning("FraudScorerClient.score failed (fail-open): %s", exc)
            return {
                "fraud_probability": None,
                "decision": "approve",
                "timing": None,
                "error": str(exc),
            }

    def score_timed(self, thredd_event: dict) -> dict:
        """
        Like score(), but also measures client-side wall-clock latency.

        Returns the same dict as score() plus:
            client_round_trip_ms : float  — wall-clock from HTTP call start to
                                            response received (includes PrivateLink
                                            + SPCS internal + response transit)
            timing.network_overhead_ms : float  — client_round_trip_ms minus
                                                   SPCS total_score_ms; this is the
                                                   pure HTTP transport cost per path
        """
        t0 = time.perf_counter()
        result = self.score(thredd_event)
        client_ms = round((time.perf_counter() - t0) * 1000, 2)
        result = {**result, "client_round_trip_ms": client_ms}
        if result.get("timing"):
            result["timing"]["network_overhead_ms"] = round(
                client_ms - result["timing"]["total_score_ms"], 2
            )
        return result

    def health_check(self) -> bool:
        """
        Returns True if the scoring service is reachable and the model is loaded.
        Use this in your EHI deployment readiness probe.
        """
        try:
            resp = self._session.get(
                f"{self._url}/health",
                timeout=self._timeout,
            )
            data = resp.json()
            return resp.status_code == 200 and data.get("model_loaded", False)
        except Exception as exc:
            log.warning("FraudScorerClient.health_check failed: %s", exc)
            return False
