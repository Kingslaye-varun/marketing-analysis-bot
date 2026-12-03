"""Creates ads.db from schema.sql + seed.sql and mirrors to MongoDB Atlas if configured.
Usage: python init_db.py
"""
import os
import sqlite3

from dotenv import load_dotenv

load_dotenv()
if os.path.exists("atlas-credentials.env"):
    load_dotenv("atlas-credentials.env")

DB = "ads.db"
if os.path.exists(DB):
    os.remove(DB)

con = sqlite3.connect(DB)
con.row_factory = sqlite3.Row
for f in ("schema.sql", "seed.sql"):
    with open(f, encoding="utf-8") as fh:
        con.executescript(fh.read())
con.commit()
n, lo, hi, total = con.execute(
    "SELECT COUNT(*), MIN(spend_date), MAX(spend_date), ROUND(SUM(amount_spent)) FROM daily_spends"
).fetchone()
print(f"ads.db ready: {n} rows, {lo} -> {hi}, total spend Rs {total:,.0f}")

mongo_uri = os.environ.get("MONGODB_URI", "").strip()
mongo_db_name = os.environ.get("MONGODB_DB", "marketing_analysis_bot").strip() or "marketing_analysis_bot"
if mongo_uri:
    try:
        import certifi
        from pymongo import MongoClient

        client = MongoClient(mongo_uri, tlsCAFile=certifi.where(), serverSelectionTimeoutMS=8000)
        mdb = client[mongo_db_name]
        for table in ("campaigns", "ad_sets", "daily_spends"):
            rows = [dict(r) for r in con.execute(f"SELECT * FROM {table}").fetchall()]
            col = mdb[table]
            col.delete_many({})
            if rows:
                col.insert_many(rows)
        mdb.chat_memory.create_index([("session_id", 1), ("created_at", -1)])
        print(f"MongoDB Atlas ({mongo_db_name}) synced: campaigns, ad_sets, daily_spends ({n} rows)")
    except Exception as exc:
        print(f"MongoDB sync skipped/failed: {exc}")

con.close()
