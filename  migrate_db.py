#!/usr/bin/env python3
"""
migrate_db.py
Idempotent migration: adds missing columns expected by updated app.py.
Run:
    python migrate_db.py
"""

import sqlite3
import os
from pprint import pprint

DB = "database/attendance.db"

EXPECTED = {
    "sessions": [
        ("subject", "TEXT", "''"),
        ("duration_minutes", "INTEGER", "30"),
        ("status", "TEXT", "'OPEN'"),
    ],
    "students": [
        ("email", "TEXT", "''"),
        ("phone", "TEXT", "''"),
        ("embedding", "BLOB", "NULL")  # embedding may already exist
    ],
    "attendance": [
        # nothing to add typically, kept for completeness
    ]
}

def ensure_db_dir():
    os.makedirs(os.path.dirname(DB), exist_ok=True)

def get_existing_columns(con, table):
    cur = con.cursor()
    cur.execute(f"PRAGMA table_info({table})")
    rows = cur.fetchall()
    return [r[1] for r in rows]  # r[1] is column name

def add_column(con, table, name, ctype, default):
    cur = con.cursor()
    sql = f"ALTER TABLE {table} ADD COLUMN {name} {ctype} DEFAULT {default}"
    print("Running:", sql)
    cur.execute(sql)
    con.commit()

def migrate():
    ensure_db_dir()
    if not os.path.exists(DB):
        print(f"Database file {DB} does not exist. No migration needed (app will create new DB on first run).")
        return
    con = sqlite3.connect(DB)
    try:
        for table, cols in EXPECTED.items():
            print(f"\nChecking table `{table}`")
            try:
                existing = get_existing_columns(con, table)
            except Exception as e:
                print(f"  → table `{table}` missing? sqlite error: {e}")
                existing = []
            print("  existing columns:", existing)
            for name, ctype, default in cols:
                if name in existing:
                    print(f"  - column `{name}` already exists")
                else:
                    print(f"  - adding `{name}` ({ctype}) default={default}")
                    add_column(con, table, name, ctype, default)
        print("\n✅ Migration finished. Restart your app now.")
    finally:
        con.close()

if __name__ == "__main__":
    migrate()