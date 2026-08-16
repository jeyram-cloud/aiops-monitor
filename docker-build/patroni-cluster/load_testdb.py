#!/usr/bin/env python3
"""Create testdb with 20+ tables and insert 100k rows into each.

Connects to the Patroni leader (postnode1) and runs DDL + bulk COPY
load. The DDL is replicated automatically across the cluster; we only
insert on the leader.
"""
import csv
import io
import random
import string
import time
import uuid
from datetime import date, datetime, timezone

import psycopg2

LEADER = "192.168.32.170"
PG_USER = "postgres"
PG_PASS = "Postgres@123"
TARGET_DB = "testdb"
ROWS_PER_TABLE = 100_000
NUM_TABLES = 24

COUNTRIES = ["US", "CA", "GB", "DE", "FR", "IN", "JP", "AU", "BR", "MX"]
STATUSES = ["pending", "paid", "shipped", "delivered", "cancelled", "refunded"]
METHODS = ["card", "paypal", "bank", "crypto", "apple_pay", "google_pay"]
CATEGORIES = ["electronics", "books", "clothing", "home", "toys", "sports",
              "grocery", "beauty", "auto", "garden"]
CARRIERS = ["ups", "fedex", "usps", "dhl", "ontrac"]
TICKET_STATUS = ["open", "pending", "closed"]
AUTHOR_KINDS = ["customer", "agent"]
NOTIF_KINDS = ["order", "promo", "system", "security", "review"]
EMAIL_TPL = ["welcome", "order_confirm", "shipped", "review_request", "reset_password"]


def rnd_str(n, alphabet=string.ascii_letters + string.digits):
    return "".join(random.choices(alphabet, k=n))


def rnd_date(start_year=2020, end_year=2025):
    start = date(start_year, 1, 1).toordinal()
    end = date(end_year, 12, 31).toordinal()
    return date.fromordinal(random.randint(start, end))


def rnd_ts(start_year=2023, end_year=2025):
    d = rnd_date(start_year, end_year)
    return datetime(d.year, d.month, d.day,
                    random.randint(0, 23), random.randint(0, 59),
                    random.randint(0, 59), tzinfo=timezone.utc)


# ---- DDL ----
DDL = [
    """CREATE TABLE IF NOT EXISTS customers(
        id BIGSERIAL PRIMARY KEY,
        email TEXT NOT NULL,
        full_name TEXT NOT NULL,
        country_code CHAR(2) NOT NULL,
        signup_date DATE NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        lifetime_value NUMERIC(12,2) NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS products(
        id BIGSERIAL PRIMARY KEY,
        sku TEXT NOT NULL,
        name TEXT NOT NULL,
        category TEXT NOT NULL,
        price NUMERIC(10,2) NOT NULL,
        stock_qty INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS orders(
        id BIGSERIAL PRIMARY KEY,
        customer_id BIGINT NOT NULL,
        order_date TIMESTAMPTZ NOT NULL DEFAULT now(),
        status TEXT NOT NULL,
        total_amount NUMERIC(12,2) NOT NULL,
        shipping_country CHAR(2) NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS order_items(
        id BIGSERIAL PRIMARY KEY,
        order_id BIGINT NOT NULL,
        product_id BIGINT NOT NULL,
        quantity INTEGER NOT NULL,
        unit_price NUMERIC(10,2) NOT NULL,
        line_total NUMERIC(12,2) NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS payments(
        id BIGSERIAL PRIMARY KEY,
        order_id BIGINT NOT NULL,
        paid_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        method TEXT NOT NULL,
        amount NUMERIC(12,2) NOT NULL,
        currency CHAR(3) NOT NULL DEFAULT 'USD',
        succeeded BOOLEAN NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS addresses(
        id BIGSERIAL PRIMARY KEY,
        customer_id BIGINT NOT NULL,
        line1 TEXT NOT NULL,
        city TEXT NOT NULL,
        region TEXT,
        postal_code TEXT,
        country CHAR(2) NOT NULL,
        is_default BOOLEAN NOT NULL DEFAULT FALSE
    )""",
    """CREATE TABLE IF NOT EXISTS categories(
        id BIGSERIAL PRIMARY KEY,
        parent_id BIGINT,
        name TEXT NOT NULL,
        slug TEXT NOT NULL UNIQUE,
        sort_order INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS inventory_movements(
        id BIGSERIAL PRIMARY KEY,
        product_id BIGINT NOT NULL,
        warehouse_id INTEGER NOT NULL,
        delta INTEGER NOT NULL,
        reason TEXT NOT NULL,
        moved_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS warehouses(
        id BIGSERIAL PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        region TEXT NOT NULL,
        capacity INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS shipments(
        id BIGSERIAL PRIMARY KEY,
        order_id BIGINT NOT NULL,
        carrier TEXT NOT NULL,
        tracking_no TEXT,
        shipped_at TIMESTAMPTZ,
        delivered_at TIMESTAMPTZ,
        status TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reviews(
        id BIGSERIAL PRIMARY KEY,
        product_id BIGINT NOT NULL,
        customer_id BIGINT NOT NULL,
        rating SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
        title TEXT NOT NULL,
        body TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS sessions(
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        token TEXT NOT NULL UNIQUE,
        ip INET NOT NULL,
        user_agent TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expires_at TIMESTAMPTZ NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS audit_log(
        id BIGSERIAL PRIMARY KEY,
        actor_id BIGINT,
        action TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id BIGINT,
        payload JSONB,
        occurred_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS coupons(
        id BIGSERIAL PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        discount_pct NUMERIC(5,2) NOT NULL,
        valid_from DATE NOT NULL,
        valid_to DATE NOT NULL,
        max_uses INTEGER NOT NULL DEFAULT 0,
        used_count INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS wishlist_items(
        id BIGSERIAL PRIMARY KEY,
        customer_id BIGINT NOT NULL,
        product_id BIGINT NOT NULL,
        added_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS suppliers(
        id BIGSERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        contact_email TEXT,
        country CHAR(2) NOT NULL,
        rating NUMERIC(3,2),
        onboarded_at DATE NOT NULL DEFAULT CURRENT_DATE
    )""",
    """CREATE TABLE IF NOT EXISTS purchase_orders(
        id BIGSERIAL PRIMARY KEY,
        supplier_id BIGINT NOT NULL,
        warehouse_id INTEGER NOT NULL,
        ordered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        expected_at DATE,
        status TEXT NOT NULL,
        total NUMERIC(12,2) NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS support_tickets(
        id BIGSERIAL PRIMARY KEY,
        customer_id BIGINT NOT NULL,
        subject TEXT NOT NULL,
        body TEXT NOT NULL,
        priority SMALLINT NOT NULL DEFAULT 3,
        status TEXT NOT NULL DEFAULT 'open',
        opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        closed_at TIMESTAMPTZ
    )""",
    """CREATE TABLE IF NOT EXISTS ticket_messages(
        id BIGSERIAL PRIMARY KEY,
        ticket_id BIGINT NOT NULL,
        author_kind TEXT NOT NULL,
        author_id BIGINT,
        body TEXT NOT NULL,
        posted_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS notifications(
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        kind TEXT NOT NULL,
        payload JSONB,
        read_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS page_views(
        id BIGSERIAL PRIMARY KEY,
        session_id BIGINT,
        url TEXT NOT NULL,
        referrer TEXT,
        viewed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        duration_ms INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS search_events(
        id BIGSERIAL PRIMARY KEY,
        session_id BIGINT,
        query TEXT NOT NULL,
        results INTEGER NOT NULL,
        clicked_position INTEGER,
        searched_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS feature_flags(
        id BIGSERIAL PRIMARY KEY,
        key TEXT NOT NULL UNIQUE,
        enabled BOOLEAN NOT NULL DEFAULT FALSE,
        rollout_pct INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS email_events(
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT,
        template TEXT NOT NULL,
        subject TEXT NOT NULL,
        sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        opened_at TIMESTAMPTZ,
        bounced BOOLEAN NOT NULL DEFAULT FALSE
    )""",
]

COLS = {
    "customers": ["email", "full_name", "country_code", "signup_date", "is_active", "lifetime_value"],
    "products":  ["sku", "name", "category", "price", "stock_qty", "created_at"],
    "orders":    ["customer_id", "order_date", "status", "total_amount", "shipping_country"],
    "order_items": ["order_id", "product_id", "quantity", "unit_price", "line_total"],
    "payments":  ["order_id", "paid_at", "method", "amount", "currency", "succeeded"],
    "addresses": ["customer_id", "line1", "city", "region", "postal_code", "country", "is_default"],
    "categories": ["parent_id", "name", "slug", "sort_order"],
    "inventory_movements": ["product_id", "warehouse_id", "delta", "reason", "moved_at"],
    "warehouses": ["code", "name", "region", "capacity"],
    "shipments": ["order_id", "carrier", "tracking_no", "shipped_at", "delivered_at", "status"],
    "reviews": ["product_id", "customer_id", "rating", "title", "body", "created_at"],
    "sessions": ["user_id", "token", "ip", "user_agent", "created_at", "expires_at"],
    "audit_log": ["actor_id", "action", "entity_type", "entity_id", "payload", "occurred_at"],
    "coupons": ["code", "discount_pct", "valid_from", "valid_to", "max_uses", "used_count"],
    "wishlist_items": ["customer_id", "product_id", "added_at"],
    "suppliers": ["name", "contact_email", "country", "rating", "onboarded_at"],
    "purchase_orders": ["supplier_id", "warehouse_id", "ordered_at", "expected_at", "status", "total"],
    "support_tickets": ["customer_id", "subject", "body", "priority", "status", "opened_at", "closed_at"],
    "ticket_messages": ["ticket_id", "author_kind", "author_id", "body", "posted_at"],
    "notifications": ["user_id", "kind", "payload", "read_at", "created_at"],
    "page_views": ["session_id", "url", "referrer", "viewed_at", "duration_ms"],
    "search_events": ["session_id", "query", "results", "clicked_position", "searched_at"],
    "feature_flags": ["key", "enabled", "rollout_pct", "updated_at"],
    "email_events": ["user_id", "template", "subject", "sent_at", "opened_at", "bounced"],
}


def g_customers(_):
    return ( f"{rnd_str(8)}@example.com", rnd_str(12), random.choice(COUNTRIES),
            rnd_date(2000, 2025), random.choice([True, False]), round(random.uniform(0, 10000), 2))

def g_products(_):
    return ( f"SKU-{rnd_str(8)}", rnd_str(15), random.choice(CATEGORIES),
            round(random.uniform(1, 1000), 2), random.randint(0, 500), rnd_ts(2023, 2025).isoformat())

def g_orders(_):
    return ( random.randint(1, ROWS_PER_TABLE), rnd_ts(2023, 2025).isoformat(),
            random.choice(STATUSES), round(random.uniform(0, 5000), 2), random.choice(COUNTRIES))

def g_order_items(_):
    qty = random.randint(1, 10); price = round(random.uniform(1, 1000), 2)
    return ( random.randint(1, ROWS_PER_TABLE), random.randint(1, ROWS_PER_TABLE),
            qty, price, round(qty * price, 2))

def g_payments(_):
    return ( random.randint(1, ROWS_PER_TABLE), rnd_ts(2023, 2025).isoformat(),
            random.choice(METHODS), round(random.uniform(1, 5000), 2), "USD",
            random.choice([True, False]))

def g_addresses(_):
    return ( random.randint(1, ROWS_PER_TABLE), rnd_str(20), rnd_str(10),
            rnd_str(8) if random.random() < 0.7 else None, rnd_str(6),
            random.choice(COUNTRIES), random.choice([True, False]))

def g_categories(_):
    pid = random.randint(1, 200) if random.random() < 0.7 else None
    return ( pid, rnd_str(10), f"slug-{rnd_str(6)}", random.randint(0, 100))

def g_inventory_movements(_):
    return ( random.randint(1, ROWS_PER_TABLE), random.randint(1, 50),
            random.randint(-100, 100), rnd_str(10), rnd_ts(2023, 2025).isoformat())

def g_warehouses(_):
    return ( f"WH-{uuid.uuid4().hex[:8].upper()}", rnd_str(12), rnd_str(8), random.randint(100, 10000))

def g_shipments(_):
    s_at = rnd_ts(2023, 2025).isoformat()
    d_at = rnd_ts(2023, 2025).isoformat() if random.random() < 0.7 else None
    return ( random.randint(1, ROWS_PER_TABLE), random.choice(CARRIERS),
            rnd_str(12), s_at, d_at, random.choice(STATUSES))

def g_reviews(_):
    return ( random.randint(1, ROWS_PER_TABLE), random.randint(1, ROWS_PER_TABLE),
            random.randint(1, 5), rnd_str(30), rnd_str(200), rnd_ts(2023, 2025).isoformat())

def g_sessions(_):
    return ( random.randint(1, ROWS_PER_TABLE), f"tok-{rnd_str(32)}",
            f"{random.randint(1,255)}.{random.randint(0,255)}.{random.randint(0,255)}.{random.randint(0,255)}",
            rnd_str(40), rnd_ts(2023, 2025).isoformat(), rnd_ts(2026, 2027).isoformat())

def g_audit_log(_):
    actor = random.randint(1, ROWS_PER_TABLE) if random.random() < 0.9 else None
    return ( actor, rnd_str(15), rnd_str(10), random.randint(1, ROWS_PER_TABLE),
            f'{{"k":"{rnd_str(8)}","n":{random.randint(0,1000)}}}', rnd_ts(2023, 2025).isoformat())

def g_coupons(_):
    return ( f"CODE-{rnd_str(6)}", round(random.uniform(1, 75), 2),
            rnd_date(2023, 2025), rnd_date(2025, 2027),
            random.randint(0, 1000), random.randint(0, 500))

def g_wishlist_items(_):
    return ( random.randint(1, ROWS_PER_TABLE), random.randint(1, ROWS_PER_TABLE),
            rnd_ts(2023, 2025).isoformat())

def g_suppliers(_):
    return ( rnd_str(15), f"{rnd_str(6)}@example.com", random.choice(COUNTRIES),
            round(random.uniform(1.0, 5.0), 2), rnd_date(2020, 2025))

def g_purchase_orders(_):
    return ( random.randint(1, ROWS_PER_TABLE), random.randint(1, 50),
            rnd_ts(2023, 2025).isoformat(), rnd_date(2023, 2025),
            random.choice(STATUSES), round(random.uniform(100, 100000), 2))

def g_support_tickets(_):
    closed = rnd_ts(2023, 2025).isoformat() if random.random() < 0.4 else None
    return ( random.randint(1, ROWS_PER_TABLE), rnd_str(20), rnd_str(100),
            random.randint(1, 5), random.choice(TICKET_STATUS),
            rnd_ts(2023, 2025).isoformat(), closed)

def g_ticket_messages(_):
    return ( random.randint(1, ROWS_PER_TABLE), random.choice(AUTHOR_KINDS),
            random.randint(1, ROWS_PER_TABLE) if random.random() < 0.9 else None,
            rnd_str(200), rnd_ts(2023, 2025).isoformat())

def g_notifications(_):
    read_at = rnd_ts(2023, 2025).isoformat() if random.random() < 0.5 else None
    return ( random.randint(1, ROWS_PER_TABLE), random.choice(NOTIF_KINDS),
            f'{{"x":{random.randint(0,1000)}}}', read_at, rnd_ts(2023, 2025).isoformat())

def g_page_views(_):
    return ( random.randint(1, ROWS_PER_TABLE) if random.random() < 0.7 else None,
            f"/{rnd_str(10)}", f"https://ref.com/{rnd_str(8)}",
            rnd_ts(2023, 2025).isoformat(), random.randint(0, 60000))

def g_search_events(_):
    clicked = random.randint(0, 10) if random.random() < 0.5 else None
    return ( random.randint(1, ROWS_PER_TABLE) if random.random() < 0.7 else None,
            rnd_str(15), random.randint(0, 500), clicked, rnd_ts(2023, 2025).isoformat())

def g_feature_flags(_):
    return ( f"flag-{rnd_str(8)}", random.choice([True, False]),
            random.randint(0, 100), rnd_ts(2023, 2025).isoformat())

def g_email_events(_):
    opened = rnd_ts(2023, 2025).isoformat() if random.random() < 0.3 else None
    return ( random.randint(1, ROWS_PER_TABLE) if random.random() < 0.8 else None,
            random.choice(EMAIL_TPL), rnd_str(30), rnd_ts(2023, 2025).isoformat(),
            opened, random.choice([True, False]))


GENERATORS = {
    "customers": g_customers, "products": g_products, "orders": g_orders,
    "order_items": g_order_items, "payments": g_payments, "addresses": g_addresses,
    "categories": g_categories, "inventory_movements": g_inventory_movements,
    "warehouses": g_warehouses, "shipments": g_shipments, "reviews": g_reviews,
    "sessions": g_sessions, "audit_log": g_audit_log, "coupons": g_coupons,
    "wishlist_items": g_wishlist_items, "suppliers": g_suppliers,
    "purchase_orders": g_purchase_orders, "support_tickets": g_support_tickets,
    "ticket_messages": g_ticket_messages, "notifications": g_notifications,
    "page_views": g_page_views, "search_events": g_search_events,
    "feature_flags": g_feature_flags, "email_events": g_email_events,
}


def copy_rows(cur, table, rows):
    cols = COLS[table]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for r in rows:
        writer.writerow(["" if v is None else v for v in r])
    buf.seek(0)
    cur.copy_expert(
        f"COPY {table} ({', '.join(cols)}) FROM STDIN WITH (FORMAT csv, NULL '')",
        buf,
    )


def main():
    print("=" * 70)
    print(f"Target: {TARGET_DB} @ {LEADER}:5432  ({len(DDL)} tables, {ROWS_PER_TABLE:,} rows/table)")
    print("=" * 70)

    admin = psycopg2.connect(host=LEADER, port=5432, user=PG_USER, password=PG_PASS, dbname="postgres")
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (TARGET_DB,))
        if cur.fetchone() is None:
            cur.execute(f"CREATE DATABASE {TARGET_DB}")
            print(f"[+] CREATE DATABASE {TARGET_DB}")
        else:
            print(f"[=] {TARGET_DB} already exists")
    admin.close()

    conn = psycopg2.connect(host=LEADER, port=5432, user=PG_USER, password=PG_PASS, dbname=TARGET_DB)
    conn.autocommit = False

    print("\n[DDL]")
    with conn.cursor() as cur:
        for ddl in DDL:
            cur.execute(ddl)
        conn.commit()
    print(f"  [+] {len(DDL)} tables created")

    print("\n[INSERT]")
    BATCH = 10_000
    overall_t = time.time()
    for i, (table, gen) in enumerate(GENERATORS.items(), 1):
        t0 = time.time()
        try:
            with conn.cursor() as cur:
                cur.execute(f"TRUNCATE {table} RESTART IDENTITY")
                for start in range(0, ROWS_PER_TABLE, BATCH):
                    n = min(BATCH, ROWS_PER_TABLE - start)
                    copy_rows(cur, table, [gen(None) for _ in range(n)])
                conn.commit()
        except Exception as e:
            conn.rollback()
            print(f"  [!] {table} FAILED: {e}")
            continue
        print(f"  ({i:2d}/{len(GENERATORS)}) {table:25s} {ROWS_PER_TABLE:>7,} rows in {time.time()-t0:5.1f}s")

    print(f"\n  Total load time: {time.time()-overall_t:.1f}s")

    print("\n[VERIFY]")
    with conn.cursor() as cur:
        for t in COLS.keys():
            cur.execute(f"SELECT COUNT(*) FROM {t}")
            n = cur.fetchone()[0]
            flag = "OK" if n >= ROWS_PER_TABLE else "LOW"
            print(f"  {t:25s} {n:>7,}  [{flag}]")
        cur.execute("SELECT pg_size_pretty(pg_database_size(%s))", (TARGET_DB,))
        print(f"\n  testdb total size: {cur.fetchone()[0]}")

    conn.close()
    print("\nDONE")


if __name__ == "__main__":
    main()
