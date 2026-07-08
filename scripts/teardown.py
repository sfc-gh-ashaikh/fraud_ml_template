"""
scripts/teardown.py — Removes all Snowflake objects created by setup.py.

Usage:
    python scripts/teardown.py

WARNING: This drops databases, warehouses, roles, and the compute pool.
All data will be permanently deleted.
"""

import os
import sys
import yaml
import snowflake.connector

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    with open(os.path.join(ROOT, "config.yaml")) as f:
        cfg = yaml.safe_load(f)

    confirm = input(
        f"This will permanently drop databases {cfg['databases']['dev']}, "
        f"{cfg['databases']['staging']}, {cfg['databases']['prod']}, "
        f"warehouses, roles, and compute pool.\nType 'yes' to confirm: "
    )
    if confirm.strip().lower() != "yes":
        print("Aborted.")
        sys.exit(0)

    conn_kwargs = {}
    if os.environ.get("SNOWFLAKE_ACCOUNT"):
        conn_kwargs = {
            "account":  os.environ["SNOWFLAKE_ACCOUNT"],
            "user":     os.environ.get("SNOWFLAKE_USER", cfg["customer"]["snowflake_user"]),
            "password": os.environ.get("SNOWFLAKE_PASSWORD", ""),
            "role":     "ACCOUNTADMIN",
        }
    else:
        conn_kwargs = {"connection_name": "default"}

    conn = snowflake.connector.connect(**conn_kwargs)
    cur = conn.cursor()

    stmts = [
        f"USE ROLE ACCOUNTADMIN",
        f"DROP DATABASE IF EXISTS {cfg['databases']['prod']}",
        f"DROP DATABASE IF EXISTS {cfg['databases']['staging']}",
        f"DROP DATABASE IF EXISTS {cfg['databases']['dev']}",
        f"DROP WAREHOUSE IF EXISTS {cfg['warehouses']['load']}",
        f"DROP WAREHOUSE IF EXISTS {cfg['warehouses']['train']}",
        f"DROP WAREHOUSE IF EXISTS {cfg['warehouses']['score']}",
        f"DROP COMPUTE POOL IF EXISTS {cfg['compute_pool']}",
        f"DROP ROLE IF EXISTS {cfg['roles']['mlops']}",
        f"DROP ROLE IF EXISTS {cfg['roles']['ds']}",
    ]

    for stmt in stmts:
        cur.execute(stmt)
        print(f"  OK: {stmt}")

    conn.close()
    print("\nTeardown complete.")


if __name__ == "__main__":
    main()
