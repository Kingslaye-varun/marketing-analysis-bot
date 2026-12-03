"""Integrity and spot-check audit for ads.db.

Usage: python check_db.py
"""
import sqlite3
import sys
from datetime import date, timedelta

DB_PATH = "ads.db"
START_DATE = date(2026, 6, 1)
END_DATE = date(2026, 12, 3)
STOP_DATES = {
    "Brand Awareness": "2026-11-15",  # paused
    "YouTube Reach": "2026-09-30",    # ended
}


def expected_dates(start: date, end: date) -> list[str]:
    days = []
    cur = start
    while cur <= end:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def main() -> int:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")

    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = ""):
        results.append((name, bool(ok), detail))

    try:
        # 1. Every campaign has data & status stop-dates make sense
        campaigns = con.execute("SELECT * FROM campaigns ORDER BY campaign_id").fetchall()
        check("Campaign count == 12", len(campaigns) == 12, f"found {len(campaigns)}")

        no_data = [
            c["campaign_name"]
            for c in campaigns
            if con.execute(
                "SELECT COUNT(*) FROM daily_spends WHERE campaign_id = ?", (c["campaign_id"],)
            ).fetchone()[0]
            == 0
        ]
        check("Every campaign has daily_spends rows", len(no_data) == 0, f"missing: {no_data}")

        bad_stops = []
        for c in campaigns:
            mx = con.execute(
                "SELECT MAX(spend_date) FROM daily_spends WHERE campaign_id = ?",
                (c["campaign_id"],),
            ).fetchone()[0]
            if c["status"] in ("paused", "ended"):
                expected_stop = STOP_DATES.get(c["campaign_name"])
                if not expected_stop or mx > expected_stop:
                    bad_stops.append((c["campaign_name"], c["status"], mx, expected_stop))
            elif c["status"] == "active" and mx != END_DATE.isoformat():
                bad_stops.append((c["campaign_name"], c["status"], mx, END_DATE.isoformat()))
        check(
            "Campaign statuses match stop/active dates",
            len(bad_stops) == 0,
            f"mismatches: {bad_stops}",
        )

        # 2. No duplicate (spend_date, campaign_id)
        dups = con.execute(
            "SELECT spend_date, campaign_id, COUNT(*) AS n FROM daily_spends "
            "GROUP BY spend_date, campaign_id HAVING n > 1"
        ).fetchall()
        check("No duplicate (spend_date, campaign_id)", len(dups) == 0, f"dups: {len(dups)}")

        # 3. No missing dates for active campaigns between 2026-06-01 and 2026-12-03
        all_days = expected_dates(START_DATE, END_DATE)
        missing_active = []
        for c in campaigns:
            if c["status"] != "active":
                continue
            rows = {
                r[0]
                for r in con.execute(
                    "SELECT spend_date FROM daily_spends WHERE campaign_id = ? "
                    "AND spend_date BETWEEN ? AND ?",
                    (c["campaign_id"], START_DATE.isoformat(), END_DATE.isoformat()),
                ).fetchall()
            }
            diff = [d for d in all_days if d not in rows]
            if diff:
                missing_active.append((c["campaign_name"], len(diff), diff[:3]))
        check(
            "No missing dates for active campaigns (2026-06-01..2026-12-03)",
            len(missing_active) == 0,
            f"missing: {missing_active}",
        )

        # 4 & 5. Sanity of metric values
        bad_metrics = con.execute(
            """
            SELECT COUNT(*) FROM daily_spends
            WHERE amount_spent <= 0
               OR impressions < 0
               OR clicks < 0
               OR conversions < 0
               OR clicks > impressions
               OR conversions > clicks
            """
        ).fetchone()[0]
        bad_budgets = con.execute(
            "SELECT COUNT(*) FROM ad_sets WHERE daily_budget <= 0"
        ).fetchone()[0]
        check(
            "Metric invariants (spend>0, non-negative, clicks<=impr, conv<=clicks, budget>0)",
            bad_metrics == 0 and bad_budgets == 0,
            f"bad_spends={bad_metrics}, bad_budgets={bad_budgets}",
        )

        # 6. Foreign keys valid
        fk_issues = con.execute("PRAGMA foreign_key_check").fetchall()
        check("PRAGMA foreign_key_check clean", len(fk_issues) == 0, f"issues: {len(fk_issues)}")

        # 7. Every campaign has >= 1 ad set
        no_adsets = con.execute(
            """
            SELECT c.campaign_name FROM campaigns c
            LEFT JOIN ad_sets a ON a.campaign_id = c.campaign_id
            GROUP BY c.campaign_id
            HAVING COUNT(a.ad_set_id) = 0
            """
        ).fetchall()
        check(
            "Every campaign has >= 1 ad set",
            len(no_adsets) == 0,
            f"missing: {[r[0] for r in no_adsets]}",
        )

        # 8. >= 30 consecutive days & July 2026 exists
        distinct_dates = sorted(
            r[0]
            for r in con.execute(
                "SELECT DISTINCT spend_date FROM daily_spends ORDER BY spend_date"
            ).fetchall()
        )
        max_streak = 0
        streak = 0
        prev_d = None
        for ds in distinct_dates:
            cur_d = date.fromisoformat(ds)
            streak = streak + 1 if prev_d and (cur_d - prev_d).days == 1 else 1
            max_streak = max(max_streak, streak)
            prev_d = cur_d
        july_rows = con.execute(
            "SELECT COUNT(*) FROM daily_spends WHERE spend_date BETWEEN '2026-07-01' AND '2026-07-31'"
        ).fetchone()[0]
        check("At least 30 consecutive days", max_streak >= 30, f"max_streak={max_streak}")
        check("July 2026 data exists", july_rows > 0, f"july_rows={july_rows}")

        # 9. Spot-check README numbers (as of 2026-12-03)
        r_today = con.execute(
            "SELECT ROUND(SUM(amount_spent), 2) AS spend, COUNT(DISTINCT campaign_id) AS n "
            "FROM daily_spends WHERE spend_date = '2026-12-03'"
        ).fetchone()
        check(
            "README spot-check: 2026-12-03 total ₹14,245.89 over 10 campaigns",
            r_today["spend"] == 14245.89 and r_today["n"] == 10,
            f"got spend={r_today['spend']}, campaigns={r_today['n']}",
        )

        r_week = con.execute(
            "SELECT c.campaign_name, ROUND(SUM(d.amount_spent), 2) AS spend "
            "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
            "WHERE d.spend_date BETWEEN '2026-11-30' AND '2026-12-03' "
            "GROUP BY c.campaign_id ORDER BY spend DESC LIMIT 1"
        ).fetchone()
        check(
            "README spot-check: week top spender Search Generic ₹12,733.74",
            r_week["campaign_name"] == "Search Generic" and r_week["spend"] == 12733.74,
            f"got {r_week['campaign_name']} {r_week['spend']}",
        )

        r_yday = [
            (r["campaign_name"], r["conv"])
            for r in con.execute(
                "SELECT c.campaign_name, SUM(d.conversions) AS conv "
                "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
                "WHERE d.spend_date = '2026-12-02' "
                "GROUP BY c.campaign_id ORDER BY conv DESC LIMIT 3"
            ).fetchall()
        ]
        expected_yday = [("Search Brand", 94), ("Shopping Feed", 28), ("Diwali Bonanza", 25)]
        check(
            "README spot-check: 2026-12-02 top-3 conversions",
            r_yday == expected_yday,
            f"got {r_yday}",
        )

        r_cpc = con.execute(
            "SELECT ROUND(SUM(d.amount_spent) * 1.0 / NULLIF(SUM(d.clicks), 0), 2) AS cpc "
            "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
            "WHERE lower(c.campaign_name) = 'summer sale'"
        ).fetchone()
        check(
            "README spot-check: Summer Sale avg CPC ₹5.27",
            r_cpc["cpc"] == 5.27,
            f"got {r_cpc['cpc']}",
        )

        r_july = con.execute(
            "SELECT ROUND(SUM(d.amount_spent), 2) AS spend "
            "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
            "WHERE lower(c.campaign_name) = 'search generic' "
            "AND d.spend_date BETWEEN '2026-07-01' AND '2026-07-31'"
        ).fetchone()
        check(
            "README spot-check: Search Generic July ₹103,037.75",
            r_july["spend"] == 103037.75,
            f"got {r_july['spend']}",
        )

        r_plat = {
            r["platform"]: r["spend"]
            for r in con.execute(
                "SELECT c.platform, ROUND(SUM(d.amount_spent), 2) AS spend "
                "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
                "WHERE d.spend_date BETWEEN '2026-11-27' AND '2026-12-03' "
                "GROUP BY c.platform"
            ).fetchall()
        }
        check(
            "README spot-check: last 7 days Google ₹56,697.53, Meta ₹44,024.74",
            r_plat.get("Google") == 56697.53 and r_plat.get("Meta") == 44024.74,
            f"got {r_plat}",
        )
    finally:
        con.close()

    passed = sum(1 for _, ok, _ in results if ok)
    failed = len(results) - passed
    print(f"=== ads.db Audit Report ({passed}/{len(results)} passed) ===")
    for name, ok, detail in results:
        tag = "PASS" if ok else "FAIL"
        suffix = f" ({detail})" if detail else ""
        print(f"[{tag}] {name}{suffix}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
