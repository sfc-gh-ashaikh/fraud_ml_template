-- =============================================================================
-- fraud_ml_template: Infrastructure Setup
-- =============================================================================
-- Run this script ONCE as ACCOUNTADMIN before executing any notebook.
--
-- This file is auto-templated by scripts/setup.py from config.yaml.
-- Do NOT edit object names here directly — edit config.yaml instead.
--
-- Execution time: ~2 minutes
-- =============================================================================

USE ROLE ACCOUNTADMIN;

-- ── Databases ─────────────────────────────────────────────────────────────────
CREATE DATABASE IF NOT EXISTS {{DB_DEV}};
CREATE DATABASE IF NOT EXISTS {{DB_STAGING}};
CREATE DATABASE IF NOT EXISTS {{DB_PROD}};

-- ── Schemas ───────────────────────────────────────────────────────────────────
CREATE SCHEMA IF NOT EXISTS {{DB_DEV}}.TRANSACTIONS;
CREATE SCHEMA IF NOT EXISTS {{DB_DEV}}.FEATURES;
CREATE SCHEMA IF NOT EXISTS {{DB_DEV}}.ML;
CREATE SCHEMA IF NOT EXISTS {{DB_DEV}}.SERVING;
CREATE SCHEMA IF NOT EXISTS {{DB_DEV}}.MONITORING;

CREATE SCHEMA IF NOT EXISTS {{DB_STAGING}}.TRANSACTIONS;
CREATE SCHEMA IF NOT EXISTS {{DB_STAGING}}.FEATURES;
CREATE SCHEMA IF NOT EXISTS {{DB_STAGING}}.ML;
CREATE SCHEMA IF NOT EXISTS {{DB_STAGING}}.SERVING;
CREATE SCHEMA IF NOT EXISTS {{DB_STAGING}}.MONITORING;

CREATE SCHEMA IF NOT EXISTS {{DB_PROD}}.TRANSACTIONS;
CREATE SCHEMA IF NOT EXISTS {{DB_PROD}}.FEATURES;
CREATE SCHEMA IF NOT EXISTS {{DB_PROD}}.ML;
CREATE SCHEMA IF NOT EXISTS {{DB_PROD}}.SERVING;
CREATE SCHEMA IF NOT EXISTS {{DB_PROD}}.MONITORING;

-- ── Warehouses ────────────────────────────────────────────────────────────────
-- WH_LOAD: one-time data generation (~10 min), then suspend forever.
CREATE WAREHOUSE IF NOT EXISTS {{WH_LOAD}}
    WAREHOUSE_SIZE = 'LARGE'
    AUTO_SUSPEND   = 60
    AUTO_RESUME    = TRUE
    INITIALLY_SUSPENDED = TRUE
    COMMENT = 'One-time bulk data generation. Suspend after nb01 completes.';

-- WH_TRAIN: Snowpark-Optimized MEDIUM — 256 GB dedicated RAM for XGBoost.
-- Runs ~5 minutes per monthly retraining cycle (~0.5 credits/run).
CREATE WAREHOUSE IF NOT EXISTS {{WH_TRAIN}}
    WAREHOUSE_SIZE         = 'MEDIUM'
    WAREHOUSE_TYPE         = 'SNOWPARK-OPTIMIZED'
    MAX_CONCURRENCY_LEVEL  = 1
    AUTO_SUSPEND           = 60
    AUTO_RESUME            = TRUE
    INITIALLY_SUSPENDED    = TRUE
    COMMENT = 'ML training only (~5 min/month). SP-Opt MEDIUM = 256 GB RAM.';

-- WH_SCORE: Standard XS — dedicated to feature store reads and notebook queries.
-- Kept separate from WH_TRAIN so a training run cannot queue scoring requests.
CREATE WAREHOUSE IF NOT EXISTS {{WH_SCORE}}
    WAREHOUSE_SIZE = 'XSMALL'
    AUTO_SUSPEND   = 60
    AUTO_RESUME    = TRUE
    INITIALLY_SUSPENDED = FALSE
    COMMENT = 'Feature store reads and scoring path. Dedicated, always-on.';

-- ── Compute Pool ─────────────────────────────────────────────────────────────
-- CPU_X64_XS: 2 vCPU + 8 GB RAM — right-sized for XGBoost inference.
-- MIN=1 keeps one node warm. MAX=2 provides burst capacity.
CREATE COMPUTE POOL IF NOT EXISTS {{COMPUTE_POOL}}
    MIN_NODES       = 1
    MAX_NODES       = 2
    INSTANCE_FAMILY = CPU_X64_XS
    COMMENT = 'Fraud scoring service. XS right-sized for XGBoost at ~60 txn/min.';

-- ── Roles ─────────────────────────────────────────────────────────────────────
CREATE ROLE IF NOT EXISTS {{ROLE_DS}};
CREATE ROLE IF NOT EXISTS {{ROLE_MLOPS}};

GRANT ROLE {{ROLE_DS}}    TO ROLE SYSADMIN;
GRANT ROLE {{ROLE_MLOPS}} TO ROLE SYSADMIN;

-- Grant roles to the deploying user (set in config.yaml → customer.snowflake_user)
GRANT ROLE {{ROLE_DS}}    TO USER {{SNOWFLAKE_USER}};
GRANT ROLE {{ROLE_MLOPS}} TO USER {{SNOWFLAKE_USER}};

-- DS role: full access to DEV, read-only to STAGING/PROD
GRANT ALL     ON DATABASE {{DB_DEV}}     TO ROLE {{ROLE_DS}};
GRANT ALL     ON ALL SCHEMAS IN DATABASE {{DB_DEV}}     TO ROLE {{ROLE_DS}};
GRANT USAGE   ON DATABASE {{DB_STAGING}} TO ROLE {{ROLE_DS}};
GRANT USAGE   ON ALL SCHEMAS IN DATABASE {{DB_STAGING}} TO ROLE {{ROLE_DS}};
GRANT USAGE   ON DATABASE {{DB_PROD}}    TO ROLE {{ROLE_DS}};
GRANT USAGE   ON ALL SCHEMAS IN DATABASE {{DB_PROD}}    TO ROLE {{ROLE_DS}};

-- MLOPS role: full access to all three environments
GRANT ALL ON DATABASE {{DB_DEV}}     TO ROLE {{ROLE_MLOPS}};
GRANT ALL ON ALL SCHEMAS IN DATABASE {{DB_DEV}}     TO ROLE {{ROLE_MLOPS}};
GRANT ALL ON DATABASE {{DB_STAGING}} TO ROLE {{ROLE_MLOPS}};
GRANT ALL ON ALL SCHEMAS IN DATABASE {{DB_STAGING}} TO ROLE {{ROLE_MLOPS}};
GRANT ALL ON DATABASE {{DB_PROD}}    TO ROLE {{ROLE_MLOPS}};
GRANT ALL ON ALL SCHEMAS IN DATABASE {{DB_PROD}}    TO ROLE {{ROLE_MLOPS}};

GRANT USAGE   ON WAREHOUSE {{WH_LOAD}}  TO ROLE {{ROLE_DS}};
GRANT USAGE   ON WAREHOUSE {{WH_TRAIN}} TO ROLE {{ROLE_DS}};
GRANT USAGE   ON WAREHOUSE {{WH_SCORE}} TO ROLE {{ROLE_DS}};
GRANT USAGE   ON WAREHOUSE {{WH_LOAD}}  TO ROLE {{ROLE_MLOPS}};
GRANT USAGE   ON WAREHOUSE {{WH_TRAIN}} TO ROLE {{ROLE_MLOPS}};
GRANT USAGE   ON WAREHOUSE {{WH_SCORE}} TO ROLE {{ROLE_MLOPS}};

GRANT USAGE   ON COMPUTE POOL {{COMPUTE_POOL}} TO ROLE {{ROLE_MLOPS}};
GRANT MONITOR ON COMPUTE POOL {{COMPUTE_POOL}} TO ROLE {{ROLE_DS}};

GRANT ALL ON FUTURE TABLES IN DATABASE {{DB_DEV}} TO ROLE {{ROLE_DS}};
GRANT ALL ON FUTURE VIEWS  IN DATABASE {{DB_DEV}} TO ROLE {{ROLE_DS}};
GRANT SELECT ON FUTURE TABLES IN DATABASE {{DB_STAGING}} TO ROLE {{ROLE_DS}};
GRANT SELECT ON FUTURE TABLES IN DATABASE {{DB_PROD}}    TO ROLE {{ROLE_DS}};

-- Online Feature Store requires CREATE SCHEMA privilege
GRANT CREATE SCHEMA ON DATABASE {{DB_DEV}}  TO ROLE {{ROLE_MLOPS}};
GRANT CREATE SCHEMA ON DATABASE {{DB_PROD}} TO ROLE {{ROLE_MLOPS}};

-- ── Stages ────────────────────────────────────────────────────────────────────
CREATE STAGE IF NOT EXISTS {{DB_DEV}}.ML.MODEL_STAGE
    COMMENT = 'Development model artifacts and experiment metadata';
CREATE STAGE IF NOT EXISTS {{DB_STAGING}}.ML.MODEL_STAGE
    COMMENT = 'Validated model artifacts awaiting production promotion';
CREATE STAGE IF NOT EXISTS {{DB_PROD}}.ML.MODEL_STAGE
    COMMENT = 'Production model artifacts (fraud_model.json + feature_cols.json)';

-- ── Image Repository ──────────────────────────────────────────────────────────
CREATE IMAGE REPOSITORY IF NOT EXISTS {{DB_PROD}}.ML.FRAUD_SCORER_REPO
    COMMENT = 'Container images for the SPCS fraud scoring service';

GRANT READ  ON IMAGE REPOSITORY {{DB_PROD}}.ML.FRAUD_SCORER_REPO TO ROLE {{ROLE_MLOPS}};
GRANT WRITE ON IMAGE REPOSITORY {{DB_PROD}}.ML.FRAUD_SCORER_REPO TO ROLE {{ROLE_MLOPS}};

-- Required for the scoring service to expose a public HTTPS endpoint
GRANT BIND SERVICE ENDPOINT ON ACCOUNT TO ROLE {{ROLE_MLOPS}};

-- =============================================================================
-- Setup complete. Run notebooks in this order:
--   nb00 (or nb01) → nb02 → nb03 → nb04 → nb05 → nb06
-- =============================================================================
