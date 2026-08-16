#!/usr/bin/env python3
"""Create schema `analytics` under testdb with 10 tables and a few rows each."""

import io
import re

import psycopg2

LEADER = dict(
    host="192.168.32.170",
    port=5432,
    dbname="testdb",
    user="postgres",
    password="Postgres@123",
)

SCHEMA = "analytics"

# (table_name, ddl_without_pk, rows)
# id is BIGSERIAL so we don't insert it explicitly.
TABLES = [
    ("daily_page_views",
     "view_date DATE NOT NULL, path TEXT NOT NULL, views INTEGER NOT NULL, unique_visitors INTEGER NOT NULL",
     [
         ("2026-08-10", "/home", 12345, 8421),
         ("2026-08-10", "/products", 8123, 5210),
         ("2026-08-10", "/checkout", 1102, 901),
         ("2026-08-11", "/home", 13201, 8904),
         ("2026-08-11", "/products", 8502, 5402),
     ]),
    ("user_signups",
     "signup_date DATE NOT NULL, country TEXT NOT NULL, source TEXT NOT NULL, count INTEGER NOT NULL",
     [
         ("2026-08-10", "US", "google", 142),
         ("2026-08-10", "IN", "facebook", 87),
         ("2026-08-10", "DE", "direct", 31),
         ("2026-08-11", "US", "google", 158),
         ("2026-08-11", "BR", "twitter", 22),
     ]),
    ("revenue_daily",
     "revenue_date DATE NOT NULL, gross_cents BIGINT NOT NULL, net_cents BIGINT NOT NULL, refunds_cents BIGINT NOT NULL",
     [
         ("2026-08-09", 12450000, 11200000, 250000),
         ("2026-08-10", 13820000, 12400000, 310000),
         ("2026-08-11", 15120000, 13500000, 420000),
     ]),
    ("top_products",
     "rank INTEGER NOT NULL, product_id BIGINT NOT NULL, product_name TEXT NOT NULL, units_sold INTEGER NOT NULL",
     [
         (1, 101, "Widget Pro", 982),
         (2, 102, "Gadget Plus", 770),
         (3, 103, "Sprocket Mini", 612),
         (4, 104, "Cog Deluxe", 489),
         (5, 105, "Bracket Lite", 401),
     ]),
    ("funnel_steps",
     "step_name TEXT NOT NULL, step_order INTEGER NOT NULL, visitors INTEGER NOT NULL, conversions INTEGER NOT NULL",
     [
         ("landing", 1, 10000, 10000),
         ("product_view", 2, 7200, 7200),
         ("add_to_cart", 3, 4100, 4100),
         ("checkout_start", 4, 1800, 1800),
         ("purchase", 5, 1450, 1450),
     ]),
    ("campaign_metrics",
     "campaign_name TEXT NOT NULL, impressions INTEGER NOT NULL, clicks INTEGER NOT NULL, spend_cents BIGINT NOT NULL",
     [
         ("summer_sale", 500000, 18230, 2500000),
         ("brand_awareness", 320000, 5400, 1800000),
         ("retargeting", 90000, 4200, 750000),
     ]),
    ("error_rates",
     "hour_bucket TIMESTAMP NOT NULL, status_code INTEGER NOT NULL, request_count INTEGER NOT NULL, error_count INTEGER NOT NULL",
     [
         ("2026-08-11 10:00:00", 200, 12450, 12),
         ("2026-08-11 10:00:00", 404, 1802, 1802),
         ("2026-08-11 10:00:00", 500, 412, 412),
         ("2026-08-11 11:00:00", 200, 13102, 14),
         ("2026-08-11 11:00:00", 502, 88, 88),
     ]),
    ("apdex_scores",
     "service_name TEXT NOT NULL, sample_size INTEGER NOT NULL, satisfied INTEGER NOT NULL, tolerating INTEGER NOT NULL, frustrated INTEGER NOT NULL",
     [
         ("checkout-api", 10000, 8800, 900, 300),
         ("product-api", 25000, 22000, 2100, 900),
         ("search-api", 18000, 16000, 1500, 500),
     ]),
    ("db_query_stats",
     "query_hash TEXT NOT NULL, calls BIGINT NOT NULL, total_ms BIGINT NOT NULL, mean_ms NUMERIC(10,2) NOT NULL",
     [
         ("abc123def456", 45000, 120000, 2.67),
         ("xyz789ghi012", 12000, 95000, 7.92),
         ("qrs345tuv678", 8900, 240000, 26.97),
         ("lmn901opq234", 2100, 48000, 22.86),
     ]),
    ("login_attempts",
     "attempt_date DATE NOT NULL, success INTEGER NOT NULL, failure INTEGER NOT NULL, locked INTEGER NOT NULL",
     [
         ("2026-08-10", 14820, 312, 28),
         ("2026-08-11", 15210, 287, 22),
     ]),
]


def main():
    conn = psycopg2.connect(**LEADER)
    conn.autocommit = True
    cur = conn.cursor()

    print(f"==== creating schema {SCHEMA} in testdb ====")
    cur.execute(f'CREATE SCHEMA IF NOT EXISTS {SCHEMA}')

    print(f"==== creating tables in {SCHEMA} ====")
    for tname, col_def, _ in TABLES:
        cur.execute(
            f'CREATE TABLE IF NOT EXISTS {SCHEMA}.{tname} '
            f'(id BIGSERIAL PRIMARY KEY, {col_def})'
        )
    print(f"  {len(TABLES)} tables created")

    print(f"==== inserting rows ====")
    for tname, col_def, rows in TABLES:
        # extract column names from col_def, handling NUMERIC(10,2) etc.
        parts = []
        depth = 0
        cur_str = ""
        for ch in col_def:
            if ch == "(":
                depth += 1
                cur_str += ch
            elif ch == ")":
                depth -= 1
                cur_str += ch
            elif ch == "," and depth == 0:
                parts.append(cur_str.strip())
                cur_str = ""
            else:
                cur_str += ch
        if cur_str.strip():
            parts.append(cur_str.strip())
        col_names = [p.split()[0] for p in parts]
        col_list_csv = ",".join(col_names)
        buf = io.StringIO()
        for row in rows:
            buf.write("\t".join(str(v) for v in row) + "\n")
        buf.seek(0)
        cur.copy_expert(
            f"COPY {SCHEMA}.{tname}({col_list_csv}) "
            f"FROM STDIN WITH (FORMAT text)",
            buf
        )
        print(f"  {tname}: {len(rows)} rows")

    print(f"==== verifying {SCHEMA} ====")
    cur.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = %s ORDER BY table_name", (SCHEMA,)
    )
    tables = [r[0] for r in cur.fetchall()]
    for t in tables:
        cur.execute(f'SELECT count(*) FROM {SCHEMA}."{t}"')
        n = cur.fetchone()[0]
        print(f"  {t:<22} {n:>5} rows")

    cur.close()
    conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
