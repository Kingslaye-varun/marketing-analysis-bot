"""Sync real Meta Marketing API data into a local SQLite database (meta_ads.db).

Reads META_AD_ACCOUNT_ID, META_ACCESS_TOKEN, and GRAPH_VERSION from .env / environment.
Matches the schema in schema.sql (campaigns, ad_sets, daily_spends) so bot.py can
answer natural-language SQL queries over live Meta Ads data.

Usage:
    python sync_meta_ads.py
"""
import os
import sqlite3
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()
if os.path.exists("atlas-credentials.env"):
    load_dotenv("atlas-credentials.env")

CONVERSION_PRIORITY = (
    "purchase",
    "omni_purchase",
    "offsite_conversion.fb_pixel_purchase",
    "lead",
    "offsite_conversion.fb_pixel_lead",
)


def _normalize_ad_account(raw: str) -> str:
    s = raw.strip()
    return s if s.startswith("act_") else f"act_{s}"


def _map_status(raw: str) -> str:
    s = (raw or "").upper()
    if s == "ACTIVE":
        return "active"
    if s in {"ARCHIVED", "DELETED", "COMPLETED"}:
        return "ended"
    return "paused"


def _extract_conversions(actions: list | None) -> int:
    if not actions:
        return 0
    by_type: dict[str, int] = {}
    for a in actions:
        atype = a.get("action_type")
        if atype:
            try:
                by_type[atype] = int(float(a.get("value", 0)))
            except (TypeError, ValueError):
                pass
    for key in CONVERSION_PRIORITY:
        if key in by_type:
            return by_type[key]
    return 0


def _fetch_all(url: str, params: dict, headers: dict) -> list[dict]:
    items: list[dict] = []
    next_url: str | None = url
    next_params: dict | None = params
    while next_url:
        r = requests.get(next_url, params=next_params, headers=headers, timeout=30)
        if r.status_code >= 300:
            raise RuntimeError(f"Meta Marketing API error {r.status_code}: {r.text[:300]}")
        payload = r.json()
        items.extend(payload.get("data") or [])
        next_url = (payload.get("paging") or {}).get("next")
        next_params = None  # already embedded in paging.next URL
    return items


def sync_meta_ads(
    ad_account_id: str | None = None,
    access_token: str | None = None,
    graph_version: str | None = None,
    db_path: str | None = None,
) -> dict:
    raw_acct = (ad_account_id or os.environ.get("META_AD_ACCOUNT_ID", "")).strip()
    token = (access_token or os.environ.get("META_ACCESS_TOKEN", "")).strip()
    ver = (graph_version or os.environ.get("GRAPH_VERSION", "v21.0")).strip() or "v21.0"
    target_db = (db_path or os.environ.get("META_DB_PATH", "meta_ads.db")).strip() or "meta_ads.db"

    if not raw_acct or not token:
        raise RuntimeError(
            "META_AD_ACCOUNT_ID and META_ACCESS_TOKEN must be set to sync Meta Ads data."
        )

    act = _normalize_ad_account(raw_acct)
    base = f"https://graph.facebook.com/{ver}/{act}"
    headers = {"Authorization": f"Bearer {token}"}

    campaigns_raw = _fetch_all(
        f"{base}/campaigns",
        {"fields": "id,name,status,effective_status,objective", "limit": 200},
        headers,
    )
    adsets_raw = _fetch_all(
        f"{base}/adsets",
        {"fields": "id,campaign_id,name,daily_budget,lifetime_budget", "limit": 200},
        headers,
    )
    insights_raw = _fetch_all(
        f"{base}/insights",
        {
            "level": "campaign",
            "time_increment": 1,
            "date_preset": "maximum",
            "fields": "date_start,campaign_id,campaign_name,spend,impressions,clicks,actions",
            "limit": 500,
        },
        headers,
    )

    schema_sql = Path("schema.sql").read_text(encoding="utf-8")
    tmp_db = f"{target_db}.tmp"
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    con = sqlite3.connect(tmp_db)
    try:
        con.executescript(schema_sql)

        # Ensure unique campaign_name even if Meta account has duplicate names
        used_names: set[str] = set()
        known_cids: set[int] = set()
        for c in campaigns_raw:
            cid = int(c["id"])
            name = (c.get("name") or f"Campaign {cid}").strip()
            if name in used_names:
                name = f"{name} ({cid})"
            used_names.add(name)
            known_cids.add(cid)
            status = _map_status(c.get("effective_status") or c.get("status"))
            objective = c.get("objective") or ""
            con.execute(
                "INSERT INTO campaigns (campaign_id, campaign_name, platform, status, objective) "
                "VALUES (?, ?, 'Meta', ?, ?)",
                (cid, name, status, objective),
            )

        # Include any insight-only historical campaigns if not returned by /campaigns
        for row in insights_raw:
            cid = int(row["campaign_id"])
            if cid not in known_cids:
                name = (row.get("campaign_name") or f"Campaign {cid}").strip()
                if name in used_names:
                    name = f"{name} ({cid})"
                used_names.add(name)
                known_cids.add(cid)
                con.execute(
                    "INSERT INTO campaigns (campaign_id, campaign_name, platform, status, objective) "
                    "VALUES (?, ?, 'Meta', 'ended', '')",
                    (cid, name),
                )

        for a in adsets_raw:
            aid = int(a["id"])
            cid = int(a["campaign_id"])
            if cid not in known_cids:
                continue
            aname = (a.get("name") or f"Ad Set {aid}").strip()
            # Meta budgets are in minor units (paise for INR)
            raw_budget = a.get("daily_budget") or a.get("lifetime_budget") or 0
            budget = round(float(raw_budget) / 100.0, 2)
            con.execute(
                "INSERT INTO ad_sets (ad_set_id, campaign_id, ad_set_name, targeting_summary, daily_budget) "
                "VALUES (?, ?, ?, '', ?)",
                (aid, cid, aname, budget),
            )

        seen_spend: set[tuple[str, int]] = set()
        spend_rows = 0
        for row in insights_raw:
            sdate = row.get("date_start")
            cid = int(row["campaign_id"])
            if not sdate or (sdate, cid) in seen_spend:
                continue
            seen_spend.add((sdate, cid))
            spend = round(float(row.get("spend") or 0), 2)
            impr = int(float(row.get("impressions") or 0))
            clicks = int(float(row.get("clicks") or 0))
            convs = _extract_conversions(row.get("actions"))
            con.execute(
                "INSERT INTO daily_spends (spend_date, campaign_id, amount_spent, impressions, clicks, conversions) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sdate, cid, spend, impr, clicks, convs),
            )
            spend_rows += 1

        con.commit()
    finally:
        con.close()

    os.replace(tmp_db, target_db)
    mongo_synced = _mirror_sqlite_to_mongo(target_db)
    return {
        "db_path": target_db,
        "ad_account": act,
        "campaigns": len(known_cids),
        "ad_sets": len(adsets_raw),
        "daily_spends": spend_rows,
        "mongodb_synced": mongo_synced,
    }


def _mirror_sqlite_to_mongo(sqlite_path: str) -> bool:
    """Mirror synced SQLite tables to MongoDB Atlas when MONGODB_URI is configured."""
    mongo_uri = os.environ.get("MONGODB_URI", "").strip()
    if not mongo_uri:
        return False
    mongo_db_name = os.environ.get("MONGODB_DB", "marketing_analysis_bot").strip() or "marketing_analysis_bot"
    con = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        import certifi
        from pymongo import MongoClient

        client = MongoClient(mongo_uri, tlsCAFile=certifi.where(), serverSelectionTimeoutMS=5000)
        mdb = client[mongo_db_name]
        for table in ("campaigns", "ad_sets", "daily_spends"):
            rows = [dict(r) for r in con.execute(f"SELECT * FROM {table}").fetchall()]
            col = mdb[table]
            col.delete_many({})
            if rows:
                col.insert_many(rows)
        return True
    except Exception as exc:
        print(f"MongoDB mirror skipped/failed: {exc}", file=sys.stderr)
        return False
    finally:
        con.close()


if __name__ == "__main__":
    try:
        summary = sync_meta_ads()
        print("Meta Ads sync complete:", summary)
    except Exception as exc:
        print("Meta Ads sync failed:", exc, file=sys.stderr)
        sys.exit(1)
