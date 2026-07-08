"""
scripts/setup.py — Infrastructure provisioner for fraud_ml_template.

Reads config.yaml, templates setup.sql, and executes it against your
Snowflake account as ACCOUNTADMIN.

Usage:
    python scripts/setup.py

Prerequisites:
    pip install snowflake-connector-python pyyaml
    Configure a default connection in ~/.snowflake/connections.toml
    (or set SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PASSWORD env vars)
"""

import os
import sys
import yaml
import snowflake.connector

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_config():
    with open(os.path.join(ROOT, "config.yaml")) as f:
        return yaml.safe_load(f)


def template_sql(sql: str, cfg: dict) -> str:
    replacements = {
        "{{DB_DEV}}":          cfg["databases"]["dev"],
        "{{DB_STAGING}}":      cfg["databases"]["staging"],
        "{{DB_PROD}}":         cfg["databases"]["prod"],
        "{{ROLE_DS}}":         cfg["roles"]["ds"],
        "{{ROLE_MLOPS}}":      cfg["roles"]["mlops"],
        "{{WH_LOAD}}":         cfg["warehouses"]["load"],
        "{{WH_TRAIN}}":        cfg["warehouses"]["train"],
        "{{WH_SCORE}}":        cfg["warehouses"]["score"],
        "{{COMPUTE_POOL}}":    cfg["compute_pool"],
        "{{SNOWFLAKE_USER}}":  cfg["customer"]["snowflake_user"],
    }
    for placeholder, value in replacements.items():
        sql = sql.replace(placeholder, value)
    # Warn if any unreplaced placeholders remain
    import re
    remaining = re.findall(r"\{\{[A-Z_]+\}\}", sql)
    if remaining:
        print(f"WARNING: unreplaced placeholders: {set(remaining)}", file=sys.stderr)
    return sql


def execute_sql(conn, sql: str):
    statements = [s.strip() for s in sql.split(";") if s.strip()]
    for i, stmt in enumerate(statements, 1):
        # Skip pure comment blocks
        if all(line.startswith("--") for line in stmt.splitlines() if line.strip()):
            continue
        try:
            conn.cursor().execute(stmt)
            # Print first line of statement as progress indicator
            first_line = stmt.splitlines()[0][:80]
            print(f"  [{i}/{len(statements)}] OK: {first_line}")
        except Exception as e:
            print(f"  [{i}/{len(statements)}] ERROR: {e}", file=sys.stderr)
            print(f"  Statement: {stmt[:200]}", file=sys.stderr)
            raise


def main():
    cfg = load_config()

    if cfg["customer"]["snowflake_user"] == "YOUR_USERNAME":
        print("ERROR: Set customer.snowflake_user in config.yaml before running setup.",
              file=sys.stderr)
        sys.exit(1)

    sql_path = os.path.join(ROOT, "scripts", "setup.sql")
    with open(sql_path) as f:
        raw_sql = f.read()

    templated_sql = template_sql(raw_sql, cfg)

    print("Connecting to Snowflake...")
    # Supports connections.toml default profile OR env vars
    conn_kwargs = {}
    if os.environ.get("SNOWFLAKE_ACCOUNT"):
        conn_kwargs = {
            "account":   os.environ["SNOWFLAKE_ACCOUNT"],
            "user":      os.environ.get("SNOWFLAKE_USER", cfg["customer"]["snowflake_user"]),
            "password":  os.environ.get("SNOWFLAKE_PASSWORD", ""),
            "role":      "ACCOUNTADMIN",
        }
    else:
        conn_kwargs = {"connection_name": "default"}

    conn = snowflake.connector.connect(**conn_kwargs)
    print("Connected. Executing setup.sql...\n")

    execute_sql(conn, templated_sql)
    conn.close()

    print("\nSetup complete.")
    print(f"  DEV  database : {cfg['databases']['dev']}")
    print(f"  PROD database : {cfg['databases']['prod']}")
    print(f"  Compute pool  : {cfg['compute_pool']}")
    print(f"  User granted  : {cfg['customer']['snowflake_user']}")
    print("\nNext step: open nb00_data_bridge.ipynb (or nb01_data_generation.ipynb "
          "for synthetic data) in Snowflake Notebooks.")


if __name__ == "__main__":
    main()
