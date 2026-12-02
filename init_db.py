"""Creates ads.db from schema.sql + seed.sql (no sqlite3 CLI needed).
Usage: python init_db.py
"""
import sqlite3, os

DB = "ads.db"
if os.path.exists(DB):
    os.remove(DB)
con = sqlite3.connect(DB)
for f in ("schema.sql", "seed.sql"):
    with open(f) as fh:
        con.executescript(fh.read())
con.commit()
n, lo, hi, total = con.execute(
    "SELECT COUNT(*), MIN(spend_date), MAX(spend_date), ROUND(SUM(amount_spent)) FROM daily_spends"
).fetchone()
print(f"ads.db ready: {n} rows, {lo} -> {hi}, total spend Rs {total:,.0f}")
con.close()
