"""
config.py — Central configuration loader for fraud_ml_template.

Add this to a code cell at the top of every notebook:

    import sys, os
    sys.path.insert(0, '/path/to/fraud_ml_template')
    from config import *

Or for Snowflake Notebooks using Git integration, the import works directly.
"""
import yaml
import os

_here = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(_here, "config.yaml")) as f:
    CFG = yaml.safe_load(f)

# ── Databases ─────────────────────────────────────────────────────────────────
DB_DEV     = CFG["databases"]["dev"]
DB_STAGING = CFG["databases"]["staging"]
DB_PROD    = CFG["databases"]["prod"]

# ── Roles ─────────────────────────────────────────────────────────────────────
ROLE_DS    = CFG["roles"]["ds"]
ROLE_MLOPS = CFG["roles"]["mlops"]

# ── Warehouses ────────────────────────────────────────────────────────────────
WH_LOAD  = CFG["warehouses"]["load"]
WH_TRAIN = CFG["warehouses"]["train"]
WH_SCORE = CFG["warehouses"]["score"]

# ── Compute ───────────────────────────────────────────────────────────────────
COMPUTE_POOL       = CFG["compute_pool"]
FEATURE_STORE_NAME = CFG["feature_store_name"]

# ── Data source ───────────────────────────────────────────────────────────────
USE_SYNTHETIC  = CFG["data"]["use_synthetic_data"]
SRC_DATABASE   = CFG["data"].get("source_database", "")
SRC_SCHEMA     = CFG["data"].get("source_schema", "")
SRC_TABLE      = CFG["data"].get("source_table", "")
COL            = CFG["data"]["column_mapping"]   # dict: logical_name → actual_column

# Fully-qualified transaction table (the view created by nb00, or the synthetic table)
TXN_TABLE = f"{DB_DEV}.TRANSACTIONS.FRAUD_TRANSACTIONS"

# ── Payload field mapping ─────────────────────────────────────────────────────
PAYLOAD = CFG["payload_mapping"]

# ── Routing comparison ────────────────────────────────────────────────────────
ROUTE_PATH_A_URL = CFG["routing"].get("path_a_url", "")
ROUTE_PATH_B_URL = CFG["routing"].get("path_b_url", "")
ROUTE_TIMEOUT_S  = float(CFG["routing"].get("timeout_s", 5.0))

# ── Serving ───────────────────────────────────────────────────────────────────
SERVING_MIN_INSTANCES = CFG["serving"]["min_instances"]
SERVING_MAX_INSTANCES = CFG["serving"]["max_instances"]
SERVING_WORKERS       = CFG["serving"]["uvicorn_workers"]
SERVING_OFS_TIMEOUT_S = CFG["serving"]["ofs_timeout_s"]

# ── Model ─────────────────────────────────────────────────────────────────────
MODEL_NAME    = CFG["model"]["name"]
MODEL_VERSION = CFG["model"]["version"]
MODEL_STAGE   = f"@{DB_PROD}.ML.MODEL_STAGE"

# ── Monitoring ────────────────────────────────────────────────────────────────
AUC_PR_THRESHOLD  = CFG["monitoring"]["auc_pr_threshold"]
LABEL_DELAY_HOURS = CFG["monitoring"]["label_delay_hours"]

# ── Derived names (no need to edit) ──────────────────────────────────────────
IMAGE_REPO       = f"{DB_PROD}.ML.FRAUD_SCORER_REPO"
SCORING_SERVICE  = f"{DB_PROD}.ML.FRAUD_SCORING_SERVICE"
INFERENCE_LOG    = f"{DB_PROD}.MONITORING.INFERENCE_LOG"
FEATURE_STORE_DB = f"{DB_DEV}.{FEATURE_STORE_NAME}"
