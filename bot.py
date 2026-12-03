"""WhatsApp ads-analytics bot: Meta WhatsApp Cloud API + Gemini/Groq/Ollama (text-to-SQL) + SQLite.

Run:  python bot.py        (listens on PORT, default 5000)
Test without WhatsApp:  curl -s localhost:5000/ask --data-urlencode "q=What is today's total spend?" -G
"""
import difflib
import json
import os
import random
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from google import genai
from google.genai import types

from charts import make_chart

load_dotenv()
if os.path.exists("atlas-credentials.env"):
    load_dotenv("atlas-credentials.env")

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "my_verify_token")
WA_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v21.0")
META_AD_ACCOUNT_ID = os.environ.get("META_AD_ACCOUNT_ID", "").strip()
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
META_DB_PATH = os.environ.get("META_DB_PATH", "meta_ads.db").strip() or "meta_ads.db"
META_SYNC_TTL = int(os.environ.get("META_SYNC_TTL", "900") or "900")
USE_META_ADS = bool(META_AD_ACCOUNT_ID and META_ACCESS_TOKEN)
_explicit_db = os.environ.get("DB_PATH", "").strip()
DB_PATH = _explicit_db or (META_DB_PATH if USE_META_ADS else "ads.db")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "").strip().lower()
LLM_PROVIDER_ORDER = (
    os.environ.get("LLM_PROVIDER_ORDER", "gemini,groq,ollama").strip()
    or "gemini,groq,ollama"
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL = (
    os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
    or "llama-3.3-70b-versatile"
)
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OLLAMA_URL = (
    os.environ.get("OLLAMA_URL", "http://localhost:11434/api/chat").strip()
    or "http://localhost:11434/api/chat"
)
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b").strip() or "qwen2.5:7b"
MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
MONGODB_PASSWORD = os.environ.get("MONGODB_PASSWORD", "").strip()
MONGODB_DB = os.environ.get("MONGODB_DB", "marketing_analysis_bot").strip() or "marketing_analysis_bot"
# Optional: set TODAY_OVERRIDE=2026-12-03 to pin "today" for demos/tests
TODAY_OVERRIDE = os.environ.get("TODAY_OVERRIDE")

VALID_PROVIDERS = {"gemini", "groq", "ollama"}
if LLM_PROVIDER and LLM_PROVIDER not in VALID_PROVIDERS:
    raise RuntimeError(
        f"Unsupported LLM_PROVIDER={LLM_PROVIDER!r}. Must be one of {sorted(VALID_PROVIDERS)}."
    )

client = None
if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)
elif LLM_PROVIDER == "gemini":
    raise RuntimeError(
        "GEMINI_API_KEY is missing. Set GEMINI_API_KEY in your .env file or environment "
        "(obtain a key from Google AI Studio: https://aistudio.google.com/apikey)."
    )

app = Flask(__name__)

SCHEMA_DOC = """
Tables (SQLite, all money in INR):
campaigns(campaign_id INTEGER PK, campaign_name TEXT, platform TEXT -- 'Meta' or 'Google',
          status TEXT -- 'active'|'paused'|'ended', objective TEXT)
ad_sets(ad_set_id INTEGER PK, campaign_id INTEGER FK, ad_set_name TEXT,
        targeting_summary TEXT, daily_budget REAL)
daily_spends(id INTEGER PK, spend_date TEXT 'YYYY-MM-DD', campaign_id INTEGER FK,
             amount_spent REAL, impressions INTEGER, clicks INTEGER, conversions INTEGER)
Campaign names: AT TF, AT TF Final, Uttar Pradesh Camp 1 IG 3D ABO, Delhi Main Camp 11 IG 10 ABO,
                Summer Sale, Diwali Bonanza, Retargeting Meta, Brand Awareness (Meta);
                Search Brand, Search Generic, Shopping Feed, YouTube Reach (Google).
Data covers 2026-06-01 up to today.
"""

SQL_SYSTEM = """You convert questions about advertising spend into ONE read-only SQLite SELECT query.
{schema}
Today's date is {today} ({weekday}). Use these rules:
- "today" = '{today}'; "yesterday" = '{yesterday}'.
- "this week" = Monday {week_start} through today. "last 7 days" = {d7} through today inclusive.
- "last week" = {lw_start} through {lw_end}. "this month" = from {month_start} through today.
- Month names with no year mean the year of today ({year}).
- Meta & Google Ads metrics (use exact formulas):
  * Spend / Cost / Kharcha = ROUND(SUM(amount_spent), 2)
  * Impressions / Views = SUM(impressions)
  * Clicks / Link Clicks = SUM(clicks)
  * Conversions / Purchases / Results / Orders = SUM(conversions)
  * CPC = ROUND(SUM(amount_spent) * 1.0 / NULLIF(SUM(clicks), 0), 2)
  * CPM = ROUND(SUM(amount_spent) * 1000.0 / NULLIF(SUM(impressions), 0), 2)
  * CTR (%) = ROUND(SUM(clicks) * 100.0 / NULLIF(SUM(impressions), 0), 2)
  * CPA / Cost per Result / Cost per Conversion = ROUND(SUM(amount_spent) * 1.0 / NULLIF(SUM(conversions), 0), 2)
  * CVR (%) = ROUND(SUM(conversions) * 100.0 / NULLIF(SUM(clicks), 0), 2)
  * Active Days = COUNT(DISTINCT spend_date)
- Match campaign names case-insensitively: use lower(campaign_name) = lower('name') for an exact campaign name, or GROUP BY campaign_id, campaign_name with LIKE '%name%' so similarly named campaigns (e.g. 'AT TF' vs 'AT TF Final') are shown separately instead of merged.
- Aggregate with SUM over daily_spends; never average per-row ratios.
- Round money to 2 decimals. Always include readable column names (campaign_name, platform, etc), and only select the metrics asked for in the question (do not include amount_spent unless spend/cost/CPC/CPA/CPM is requested).
- Whenever the user asks for maximum, minimum, highest, lowest, best, or worst of a metric (even without saying "which campaign"), ALWAYS include campaign_name (GROUP BY c.campaign_id, c.campaign_name ORDER BY <metric> DESC/ASC LIMIT 1) so both the campaign name and the metric value are returned.
- daily_spends only has campaign_id; JOIN campaigns ON campaigns.campaign_id = daily_spends.campaign_id whenever using campaign_name or platform.
- When the user asks for a trend or chart over time, return date-by-date rows (GROUP BY spend_date ORDER BY spend_date).
- CRITICAL: Whenever the user's question mentions chart/graph/plot/visual (even for "today's total spend" or a single metric), NEVER return a 1-row scalar SUM; always break it down by campaign_name (GROUP BY c.campaign_id, c.campaign_name ORDER BY <metric> DESC) or by spend_date so there are >= 2 rows to plot!
- If Recent conversation is provided, resolve follow-up questions, pronouns, and short replies ("which campaign got this many?", "8041", "yesterday instead", "its CPC", "make it a chart") using the prior question, SQL date/metric filters, and Assistant reply.
- Synonymous phrasings of the same metric/date must map to the same canonical SQL query regardless of wording or Hinglish phrasing.
- Choose chart.type to fit the data: "donut" for 2-4 category shares (e.g. Meta vs Google), "line" for date trends, "column" for Top 2-5 comparisons, "grouped" when comparing 2 metrics across 2-5 items, and "bar" for 6+ items or long campaign names.
- Add LIMIT 50 unless the question asks for a specific top N.
Respond with ONLY compact JSON, no markdown fences:
{{"sql": "<query>"}} or {{"sql": "<query>", "chart": {{"type": "bar|column|line|donut|grouped|none", "x": "<col>", "y": "<col>", "title": "<short title>"}}}}
if the question can be answered from the data, or
{{"clarify": "<one short question or message>"}} if the message is not about ad data or is too ambiguous.
"""

ANSWER_SYSTEM = """You are *Marketing Analysis Bot*, a friendly, polished, respectful marketing-analytics assistant writing WhatsApp replies.
Given the user's question and SQL result rows, write a clean, engaging, accurate reply. Rules:
- Start with a short headline line with ONE fitting emoji (💰 spend, 🏆 ranking, 📊 comparison, 🎯 conversions, 🖱️ CPC/clicks, 📅 date ranges).
- Show key numbers in *bold* (single asterisks). Format money in ₹ with Indian grouping (e.g. ₹1,54,665); CPC/CPA with 2 decimals. Keep counts (conversions, clicks, impressions) as plain integers without ₹.
- Use ONLY the exact numbers in Rows (JSON) or simple differences/percentages derived directly from them. Never invent numbers or causes.
- For rankings use 🥇🥈🥉 (then 4., 5.) with numbers; for comparisons show both sides plus the difference (e.g. "Google is ₹13,408 (19%) ahead").
- End with ONE short "💡 Insight:" line based strictly on facts in the rows (share of total, gap vs next, best/worst).
- End with ONE short relevant follow-up suggestion in _italics_ (e.g. _Want to see this as a chart or compare with last week?_).
- Keep it under ~8 lines, polite tone, no slang, at most 3-4 emojis total. No markdown tables or # headers.
- Language rule: Reply in English whenever the user's question is in English; ONLY reply in simple, respectful Hinglish if the user explicitly wrote in Hinglish/Hindi (e.g. aaj, kitna, kaun, batao).
- If Rows (JSON) is empty or all NULL, apologise briefly and mention the available DataRange shown in the prompt.
"""


def now_date() -> date:
    return date.fromisoformat(TODAY_OVERRIDE) if TODAY_OVERRIDE else date.today()


def _db_date_range() -> tuple[str, str]:
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT MIN(spend_date), MAX(spend_date) FROM daily_spends").fetchone()
            if row and row[0] and row[1]:
                return row[0], row[1]
        finally:
            con.close()
    except Exception:
        pass
    return "2026-06-01", now_date().isoformat()


def _dynamic_schema_doc() -> str:
    if not os.path.exists(DB_PATH):
        return SCHEMA_DOC
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT campaign_name, platform, status FROM campaigns "
                "ORDER BY status = 'active' DESC, campaign_id DESC LIMIT 40"
            ).fetchall()
            dr = con.execute("SELECT MIN(spend_date), MAX(spend_date) FROM daily_spends").fetchone()
        finally:
            con.close()
        if not rows:
            return SCHEMA_DOC
        names = ", ".join(f"{r[0]} ({r[1]}, {r[2]})" for r in rows)
        lo, hi = (dr[0], dr[1]) if (dr and dr[0] and dr[1]) else ("2026-06-01", now_date().isoformat())
        return (
            "\nTables (SQLite, all money in INR):\n"
            "campaigns(campaign_id INTEGER PK, campaign_name TEXT, platform TEXT -- 'Meta' or 'Google',\n"
            "          status TEXT -- 'active'|'paused'|'ended', objective TEXT)\n"
            "ad_sets(ad_set_id INTEGER PK, campaign_id INTEGER FK, ad_set_name TEXT,\n"
            "        targeting_summary TEXT, daily_budget REAL)\n"
            "daily_spends(id INTEGER PK, spend_date TEXT 'YYYY-MM-DD', campaign_id INTEGER FK,\n"
            "             amount_spent REAL, impressions INTEGER, clicks INTEGER, conversions INTEGER)\n"
            f"Campaign names: {names}.\n"
            f"Data covers {lo} up to {hi}.\n"
        )
    except Exception:
        return SCHEMA_DOC


def build_sql_prompt() -> str:
    t = now_date()
    ws = t - timedelta(days=t.weekday())
    lw_start = ws - timedelta(days=7)
    return SQL_SYSTEM.format(
        schema=_dynamic_schema_doc(),
        today=t.isoformat(),
        weekday=t.strftime("%A"),
        yesterday=(t - timedelta(days=1)).isoformat(),
        week_start=ws.isoformat(),
        d7=(t - timedelta(days=6)).isoformat(),
        lw_start=lw_start.isoformat(),
        lw_end=(ws - timedelta(days=1)).isoformat(),
        month_start=t.replace(day=1).isoformat(),
        year=t.year,
    )


# ---------- SQL safety ----------
FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|attach|detach|pragma|vacuum|reindex|truncate|load_extension)\b",
    re.I,
)


def validate_sql(sql: str) -> str:
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("empty SQL query")
    s = sql.strip().rstrip(";").strip()
    if ";" in s:
        raise ValueError("multiple statements not allowed")
    if not re.match(r"^(select|with)\b", s, re.I):
        raise ValueError("only SELECT queries allowed")
    if FORBIDDEN.search(s):
        raise ValueError("forbidden keyword")
    return s


def run_sql(sql: str):
    sql = validate_sql(sql)
    # read-only connection as a second layer of defence
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(sql)
        rows = [dict(r) for r in cur.fetchmany(100)]
        return rows
    finally:
        con.close()


# ---------- LLM steps ----------
class LLMUnavailableError(Exception):
    """Raised when an LLM provider fails after all retries."""


class RetryableProviderError(Exception):
    """Retryable HTTP/provider error carrying an optional Retry-After delay."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


SQL_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "sql": types.Schema(
            type=types.Type.STRING,
            description="Single read-only SQLite SELECT or WITH query answering the question.",
            nullable=True,
        ),
        "clarify": types.Schema(
            type=types.Type.STRING,
            description="Short clarifying question or message if off-topic or ambiguous.",
            nullable=True,
        ),
        "chart": types.Schema(
            type=types.Type.OBJECT,
            description="Optional chart visualization hint when rows >= 2.",
            nullable=True,
            properties={
                "type": types.Schema(type=types.Type.STRING, nullable=True),
                "x": types.Schema(type=types.Type.STRING, nullable=True),
                "y": types.Schema(type=types.Type.STRING, nullable=True),
                "title": types.Schema(type=types.Type.STRING, nullable=True),
            },
        ),
    },
)


def _sanitize_text(text: str) -> str:
    cleaned = str(text)
    for secret in (GEMINI_API_KEY, GROQ_API_KEY, WA_TOKEN, META_ACCESS_TOKEN, MONGODB_URI, MONGODB_PASSWORD):
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def with_retry(fn, *args, tries: int = 4, base_delay: float = 1.5, **kwargs):
    last_err = None
    for attempt in range(tries):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last_err = e
            if attempt == tries - 1:
                break
            ra = getattr(e, "retry_after", None)
            if isinstance(ra, (int, float)) and ra > 0:
                delay = min(float(ra), 8.0)
            else:
                delay = base_delay * (2 ** attempt)
            app.logger.warning(
                "LLM call failed (attempt %d/%d, retrying in %.1fs): %s",
                attempt + 1,
                tries,
                delay,
                _sanitize_text(str(e)),
            )
            time.sleep(delay)
    raise last_err


def _response_text(resp) -> str:
    text = getattr(resp, "text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()
    parts = []
    for cand in getattr(resp, "candidates", None) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", None) or []:
            part_text = getattr(part, "text", None)
            if isinstance(part_text, str):
                parts.append(part_text)
    return "".join(parts).strip()


def _parse_sql_json(raw: str, provider: str) -> dict:
    if not raw:
        raise ValueError(f"Empty response from {provider} during NL->SQL")
    cleaned = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", cleaned, re.S)
        if not m:
            raise
        data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from {provider}")
    sql = data.get("sql")
    clarify = data.get("clarify")
    if isinstance(sql, str) and sql.strip():
        out = {"sql": sql.strip()}
        if isinstance(data.get("chart"), dict) and data["chart"]:
            out["chart"] = data["chart"]
        return out
    if isinstance(clarify, str) and clarify.strip():
        return {"clarify": clarify.strip()}
    raise ValueError(f"{provider} JSON missing both 'sql' and 'clarify'")


def _campaign_names_from_db() -> list[str]:
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            return [r[0] for r in con.execute("SELECT campaign_name FROM campaigns").fetchall()]
        finally:
            con.close()
    except Exception:
        return []


_GENERIC_QUERY_WORDS = {
    "meta", "google", "spend", "spent", "campaign", "campaigns", "clicks",
    "impressions", "conversions", "today", "yesterday", "week", "month",
    "last", "days", "average", "total", "compare", "between", "chart",
    "trend", "active", "paused", "ended", "sales", "reach", "brand",
}


def _fuzzy_campaign_hints(question: str) -> list[str]:
    names = _campaign_names_from_db()
    if not names:
        return []
    q_low = question.lower()
    # Skip fuzzy hinting if an exact campaign name is already clearly in the question
    if any(n.lower() in q_low for n in names):
        return []
    q_compact = re.sub(r"[^a-z0-9]", "", q_low)
    tokens = [t for t in re.findall(r"[a-z0-9]{3,}", q_low) if t not in _GENERIC_QUERY_WORDS]
    matches: list[str] = []
    for name in names:
        n_compact = re.sub(r"[^a-z0-9]", "", name.lower())
        if len(n_compact) >= 3 and (n_compact in q_compact or any(t == n_compact for t in tokens)):
            matches.append(name)
            continue
        for tok in tokens:
            if len(tok) >= 4 and difflib.SequenceMatcher(None, tok, name.lower()).ratio() >= 0.78:
                matches.append(name)
                break
            for word in name.lower().split():
                if word in _GENERIC_QUERY_WORDS or len(word) < 4:
                    continue
                if difflib.SequenceMatcher(None, tok, word).ratio() >= 0.82:
                    matches.append(name)
                    break
            if name in matches:
                break
    return matches[:4]


def _format_history_block(history: list[dict] | None, include_sql: bool = True) -> str:
    if not history:
        return ""
    lines = ["Recent conversation (oldest to newest):"]
    for turn in history[-6:]:
        q = turn.get("question", "")
        sql = turn.get("sql", "")
        rep = turn.get("reply", "")
        if q:
            lines.append(f"User: {q}")
        if include_sql and sql:
            lines.append(f"SQL: {sql}")
        if rep:
            compact_rep = " ".join(str(rep).splitlines())[:280]
            lines.append(f"Assistant: {compact_rep}")
    return "\n".join(lines)


def _build_sql_user_prompt(question: str, history: list[dict] | None = None) -> str:
    hints = _fuzzy_campaign_hints(question)
    hist_block = _format_history_block(history, include_sql=True)
    if not hist_block and not hints:
        return question
    parts = []
    if hist_block:
        parts.append(hist_block)
    if hints:
        parts.append(f"MatchedCampaignHints (exact DB names): {', '.join(hints)}")
    parts.append(f"Current question: {question}")
    return "\n\n".join(parts)


def _rows_prompt(question: str, sql: str, rows: list, history: list[dict] | None = None) -> str:
    lo, hi = _db_date_range()
    hist_block = _format_history_block(history[-2:] if history else None, include_sql=False)
    prefix = f"{hist_block}\n\n" if hist_block else ""
    return (
        f"{prefix}Question: {question}\nToday: {now_date().isoformat()}\n"
        f"DataRange: {lo} to {hi}\n"
        f"SQL: {sql}\nRows (JSON): {json.dumps(rows, default=str)}"
    )


def _gemini_generate(contents: str, config: types.GenerateContentConfig):
    if client is None:
        raise LLMUnavailableError("Gemini client is not initialized (missing GEMINI_API_KEY).")
    try:
        return with_retry(
            client.models.generate_content,
            model=MODEL,
            contents=contents,
            config=config,
        )
    except Exception as primary_err:
        if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != MODEL:
            app.logger.warning(
                "Primary Gemini model %s failed (%s); falling back to %s",
                MODEL,
                type(primary_err).__name__,
                GEMINI_FALLBACK_MODEL,
            )
            try:
                return with_retry(
                    client.models.generate_content,
                    model=GEMINI_FALLBACK_MODEL,
                    contents=contents,
                    config=config,
                )
            except Exception as fallback_err:
                raise LLMUnavailableError(str(fallback_err)) from fallback_err
        raise LLMUnavailableError(str(primary_err)) from primary_err


def _gemini_question_to_sql(question: str, history: list[dict] | None = None) -> dict:
    resp = _gemini_generate(
        contents=_build_sql_user_prompt(question, history),
        config=types.GenerateContentConfig(
            system_instruction=build_sql_prompt(),
            max_output_tokens=600,
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=SQL_RESPONSE_SCHEMA,
            http_options=types.HttpOptions(timeout=20000),
        ),
    )
    return _parse_sql_json(_response_text(resp), "Gemini")


def _gemini_rows_to_reply(question: str, sql: str, rows: list, history: list[dict] | None = None) -> str:
    resp = _gemini_generate(
        contents=_rows_prompt(question, sql, rows, history),
        config=types.GenerateContentConfig(
            system_instruction=ANSWER_SYSTEM,
            max_output_tokens=500,
            temperature=0.1,
            http_options=types.HttpOptions(timeout=20000),
        ),
    )
    reply = _response_text(resp)
    if not reply:
        raise ValueError("Empty response from Gemini during reply formatting")
    return reply


def _groq_chat(system_prompt: str, user_prompt: str, json_mode: bool = False) -> str:
    if not GROQ_API_KEY:
        raise LLMUnavailableError("GROQ_API_KEY is not configured.")
    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    def _post():
        r = requests.post(GROQ_URL, headers=headers, json=payload, timeout=60)
        if r.status_code == 429 or r.status_code >= 500:
            retry_after = None
            ra_raw = r.headers.get("Retry-After")
            if ra_raw is not None:
                try:
                    retry_after = min(max(float(ra_raw), 0.0), 8.0)
                except ValueError:
                    retry_after = None
            raise RetryableProviderError(
                f"Groq HTTP {r.status_code}: {r.text[:300]}",
                retry_after=retry_after,
            )
        if r.status_code >= 400:
            raise LLMUnavailableError(f"Groq HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    try:
        data = with_retry(_post)
    except LLMUnavailableError:
        raise
    except Exception as e:
        raise LLMUnavailableError(str(e)) from e
    choices = data.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices else {}
    return (msg.get("content") or "").strip()


def _groq_question_to_sql(question: str, history: list[dict] | None = None) -> dict:
    raw = _groq_chat(build_sql_prompt(), _build_sql_user_prompt(question, history), json_mode=True)
    return _parse_sql_json(raw, "Groq")


def _groq_rows_to_reply(question: str, sql: str, rows: list, history: list[dict] | None = None) -> str:
    reply = _groq_chat(ANSWER_SYSTEM, _rows_prompt(question, sql, rows, history), json_mode=False)
    if not reply:
        raise ValueError("Empty response from Groq during reply formatting")
    return reply


def _ollama_endpoint() -> str:
    url = OLLAMA_URL.rstrip("/")
    return url if url.endswith("/api/chat") else f"{url}/api/chat"


def _ollama_chat(system_prompt: str, user_prompt: str, json_mode: bool = False) -> str:
    payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "options": {"temperature": 0},
    }
    if json_mode:
        payload["format"] = "json"

    def _post():
        r = requests.post(_ollama_endpoint(), json=payload, timeout=60)
        r.raise_for_status()
        return r.json()

    try:
        data = with_retry(_post)
    except Exception as e:
        raise LLMUnavailableError(str(e)) from e
    return ((data.get("message") or {}).get("content") or "").strip()


def _ollama_question_to_sql(question: str, history: list[dict] | None = None) -> dict:
    raw = _ollama_chat(build_sql_prompt(), _build_sql_user_prompt(question, history), json_mode=True)
    return _parse_sql_json(raw, "Ollama")


def _ollama_rows_to_reply(question: str, sql: str, rows: list, history: list[dict] | None = None) -> str:
    reply = _ollama_chat(ANSWER_SYSTEM, _rows_prompt(question, sql, rows, history), json_mode=False)
    if not reply:
        raise ValueError("Empty response from Ollama during reply formatting")
    return reply


PROVIDERS = {
    "gemini": (_gemini_question_to_sql, _gemini_rows_to_reply),
    "groq": (_groq_question_to_sql, _groq_rows_to_reply),
    "ollama": (_ollama_question_to_sql, _ollama_rows_to_reply),
}


def _provider_configured(name: str) -> bool:
    if name == "gemini":
        return bool(GEMINI_API_KEY) or client is not None
    if name == "groq":
        return bool(GROQ_API_KEY)
    if name == "ollama":
        return bool(OLLAMA_URL)
    return False


def _provider_chain() -> list[str]:
    if LLM_PROVIDER:
        if LLM_PROVIDER not in PROVIDERS:
            raise RuntimeError(f"Unsupported LLM_PROVIDER={LLM_PROVIDER!r}")
        return [LLM_PROVIDER]
    order = [p.strip().lower() for p in LLM_PROVIDER_ORDER.split(",") if p.strip()]
    unknown = [p for p in order if p not in PROVIDERS]
    if unknown:
        raise RuntimeError(f"Unsupported provider(s) in LLM_PROVIDER_ORDER: {unknown}")
    return order


def question_to_sql(question: str, history: list[dict] | None = None) -> dict:
    last_parse_err = None
    last_unavail_err = None
    for name in _provider_chain():
        if not _provider_configured(name):
            app.logger.info("Skipping unconfigured provider=%s for NL->SQL", name)
            continue
        try:
            res = (
                PROVIDERS[name][0](question, history)
                if history is not None
                else PROVIDERS[name][0](question)
            )
            app.logger.info("NL->SQL answered by provider=%s", name)
            return res
        except LLMUnavailableError as e:
            last_unavail_err = e
            app.logger.warning(
                "Provider %s unavailable for NL->SQL: %s",
                name,
                _sanitize_text(str(e)),
            )
        except Exception as e:
            last_parse_err = e
            app.logger.warning(
                "Provider %s returned invalid NL->SQL output (%s): %s",
                name,
                type(e).__name__,
                _sanitize_text(str(e)),
            )
    if last_parse_err is not None and last_unavail_err is None:
        raise last_parse_err
    if last_unavail_err is not None:
        raise last_unavail_err
    raise LLMUnavailableError("No configured LLM providers available")


def rows_to_reply(question: str, sql: str, rows: list, history: list[dict] | None = None) -> str:
    last_parse_err = None
    last_unavail_err = None
    for name in _provider_chain():
        if not _provider_configured(name):
            app.logger.info("Skipping unconfigured provider=%s for reply", name)
            continue
        try:
            res = (
                PROVIDERS[name][1](question, sql, rows, history)
                if history is not None
                else PROVIDERS[name][1](question, sql, rows)
            )
            app.logger.info("Reply formatted by provider=%s", name)
            return res
        except LLMUnavailableError as e:
            last_unavail_err = e
            app.logger.warning(
                "Provider %s unavailable for reply: %s",
                name,
                _sanitize_text(str(e)),
            )
        except Exception as e:
            last_parse_err = e
            app.logger.warning(
                "Provider %s returned invalid reply (%s): %s",
                name,
                type(e).__name__,
                _sanitize_text(str(e)),
            )
    if last_parse_err is not None and last_unavail_err is None:
        raise last_parse_err
    if last_unavail_err is not None:
        raise last_unavail_err
    raise LLMUnavailableError("No configured LLM providers available")


HELP_TEXT = (
    "👋 Welcome to *Marketing Analysis Bot*, your marketing analytics assistant!\n"
    "Ask me anything about your ad campaigns, for example:\n"
    "• What is today's total spend?\n"
    "• Which campaign spent the most this week?\n"
    "• Top 3 campaigns by conversions yesterday\n"
    "• Average CPC for Summer Sale\n"
    "• Compare spend between Meta and Google for the last 7 days\n"
    "• Show spend trend for last 14 days\n"
    "_Tip: Add 'chart' to any question to get a graph!_"
)
THANKS_TEXT = (
    "😊 You're most welcome! Feel free to message anytime you need campaign insights or charts. "
    "_Have a great day ahead!_"
)
FALLBACK = "I didn't understand that. Could you rephrase? Type *help* to see example questions."
BUSY_FALLBACK = "The AI service is busy right now. Please try again in a few seconds."
GREETING_WORDS = {"hi", "hello", "hey", "help", "menu", "start", "namaste", "hii"}
THANKS_WORDS = {"thanks", "thank you", "thx", "ty", "ok thanks", "ok thank you", "shukriya", "dhanyawad", "bye", "goodbye", "see you"}
RESET_WORDS = {"reset", "clear", "new chat", "forget", "start over"}
GREETING_RE = re.compile(
    r"^(h+i+|h+e+y+|h+e+l+o+|h+o+l+a+|namaste|yo+|sup|"
    r"good\s+(morning|afternoon|evening)|help|menu|start)"
    r"(\s+(there|bot|team|bro|sir|maam|madam|friend))?$",
    re.I,
)
THANKS_RE = re.compile(
    r"^(thanks+|thank\s+you+|thx|ty|ok\s+thanks+|ok\s+thank\s+you+|"
    r"shukriya|dhanyawad|b+y+e+|good\s*bye|see\s+you)"
    r"(\s+(bot|bro|sir))?$",
    re.I,
)
ACK_RE = re.compile(
    r"^(ok+|okay+|k+|cool|great|nice|got\s+it|alright|haan+|achha+|accha+|theek\s+hai|done|sure)$",
    re.I,
)
CHART_WORDS = re.compile(r"\b(chart|graph|plot|visual|trend)\b", re.I)

# ---------- Off-topic guard & cooldown timeout (protects LLM/server load) ----------
OFFTOPIC_MAX_STRIKES = int(os.environ.get("OFFTOPIC_MAX_STRIKES", "4") or "4")
OFFTOPIC_TIMEOUT_SECS = int(os.environ.get("OFFTOPIC_TIMEOUT_SECS", "300") or "300")
ADS_CONTEXT_RE = re.compile(
    r"\b(spend|spent|cost|budget|campaign|campaigns|ad|ads|adset|adsets|meta|google|"
    r"impression|impressions|click|clicks|conversion|conversions|purchase|purchases|"
    r"ctr|cpc|cpm|cpa|cvr|roas|reach|chart|graph|plot|visual|trend|today|yesterday|"
    r"week|month|june|july|august|september|october|november|december|compare|top|"
    r"max|maximum|min|minimum|highest|lowest|active|paused|ended|result|results|"
    r"kharcha|kitna|kaun|kisko)\b",
    re.I,
)
OFFTOPIC_RE = re.compile(
    r"\b(ipl|cricket|football|soccer|world cup|match|weather|rain|temperature|"
    r"joke|jokes|riddle|poem|story|song|lyrics|movie|netflix|recipe|cook|"
    r"bitcoin|crypto|stock|nifty|sensex|election|prime minister|president|"
    r"horoscope|zodiac|girlfriend|boyfriend|homework|capital of)\b|"
    r"\b(who|will)\b.{0,30}\b(win|won|champion|trophy)\b",
    re.I,
)
OFFTOPIC_REPLY = (
    "🙏 I am *Marketing Analysis Bot*, an ad-analytics assistant — I cannot answer general, sports, or off-topic questions. "
    "Please ask about your ad campaigns, spend, impressions, clicks, or conversions."
)
_offtopic_state: dict[str, dict] = {}
_offtopic_lock = threading.Lock()


def _is_obvious_offtopic(q: str) -> bool:
    if ADS_CONTEXT_RE.search(q):
        return False
    if _fuzzy_campaign_hints(q):
        return False
    return bool(OFFTOPIC_RE.search(q))


def _check_timeout(session_id: str | None) -> str | None:
    if not session_id:
        return None
    now = time.time()
    with _offtopic_lock:
        st = _offtopic_state.get(session_id)
        if not st:
            return None
        until = st.get("blocked_until", 0.0)
        if now < until:
            rem = int(until - now) + 1
            mins, secs = divmod(rem, 60)
            dur = f"{mins}m {secs}s" if mins else f"{secs}s"
            return (
                f"⏳ You are temporarily timed out ({dur} remaining) due to repeated off-topic questions. "
                "Please try again later with an ad-analytics question."
            )
        if until and now >= until:
            st["blocked_until"] = 0.0
    return None


def _record_offtopic_strike(session_id: str | None, base_msg: str) -> str:
    if not session_id:
        return base_msg
    now = time.time()
    with _offtopic_lock:
        st = _offtopic_state.setdefault(session_id, {"strikes": 0, "blocked_until": 0.0})
        st["strikes"] = st.get("strikes", 0) + 1
        strikes = st["strikes"]
        if strikes >= OFFTOPIC_MAX_STRIKES:
            st["blocked_until"] = now + OFFTOPIC_TIMEOUT_SECS
            st["strikes"] = 0
            mins = max(1, round(OFFTOPIC_TIMEOUT_SECS / 60))
            return (
                f"⏳ I cannot answer such questions. You have been placed on a *{mins}-minute timeout* "
                "to protect server resources. Please try again later with an ad-analytics question."
            )
        max_warn = max(1, OFFTOPIC_MAX_STRIKES - 1)
        return (
            f"{base_msg}\n"
            f"⚠️ Warning {strikes}/{max_warn}: Repeated off-topic questions will result in a temporary timeout."
        )


def _reset_offtopic_strikes(session_id: str | None):
    if not session_id:
        return
    with _offtopic_lock:
        st = _offtopic_state.get(session_id)
        if st:
            st["strikes"] = 0

# ---------- Per-chat conversation memory (in-memory + MongoDB Atlas) ----------
MAX_HISTORY_TURNS = 8
MEMORY_TTL_SECS = 3600
_memory: dict[str, list[dict]] = {}
_memory_lock = threading.Lock()
_mongo_client = None
_mongo_lock = threading.Lock()
_mongo_backoff_until = 0.0


def _get_mongo_db():
    global _mongo_client
    if not MONGODB_URI or time.time() < _mongo_backoff_until:
        return None
    with _mongo_lock:
        if _mongo_client is None:
            import certifi
            from pymongo import MongoClient

            _mongo_client = MongoClient(
                MONGODB_URI,
                tlsCAFile=certifi.where(),
                serverSelectionTimeoutMS=2500,
            )
        return _mongo_client[MONGODB_DB]


def _trip_mongo_backoff(err: Exception, op: str):
    global _mongo_backoff_until
    _mongo_backoff_until = time.time() + 60.0
    app.logger.warning(
        "MongoDB %s skipped for 60s (%s): %s",
        op,
        type(err).__name__,
        _sanitize_text(str(err))[:200],
    )


def _get_history(session_id: str | None) -> list[dict]:
    if not session_id:
        return []
    now_ts = time.time()
    with _memory_lock:
        turns = _memory.get(session_id)
        if turns is not None:
            fresh = [t for t in turns if now_ts - t.get("ts", now_ts) <= MEMORY_TTL_SECS]
            _memory[session_id] = fresh
            return list(fresh)
    try:
        mdb = _get_mongo_db()
        if mdb is not None:
            docs = list(
                mdb.chat_memory.find({"session_id": session_id})
                .sort("created_at", -1)
                .limit(MAX_HISTORY_TURNS)
            )
            docs.reverse()
            loaded = [
                {
                    "question": d.get("question", ""),
                    "sql": d.get("sql", ""),
                    "reply": d.get("reply", ""),
                    "ts": now_ts,
                }
                for d in docs
            ]
            with _memory_lock:
                _memory[session_id] = loaded
            return list(loaded)
    except Exception as e:
        _trip_mongo_backoff(e, "read")
        with _memory_lock:
            _memory.setdefault(session_id, [])
    return []


def _append_history(
    session_id: str | None,
    question: str,
    sql: str,
    reply: str,
    rows_count: int = 0,
):
    if not session_id:
        return
    turn = {
        "question": question,
        "sql": sql,
        "reply": reply,
        "ts": time.time(),
    }
    with _memory_lock:
        turns = _memory.setdefault(session_id, [])
        turns.append(turn)
        if len(turns) > MAX_HISTORY_TURNS:
            _memory[session_id] = turns[-MAX_HISTORY_TURNS:]

    def _persist():
        try:
            mdb = _get_mongo_db()
            if mdb is None:
                return
            now_dt = datetime.now(timezone.utc)
            mdb.chat_memory.insert_one(
                {
                    "session_id": session_id,
                    "question": question,
                    "sql": sql,
                    "reply": reply,
                    "rows_count": rows_count,
                    "created_at": now_dt,
                }
            )
            if sql:
                mdb.query_logs.insert_one(
                    {
                        "session_id": session_id,
                        "question": question,
                        "sql": sql,
                        "rows_count": rows_count,
                        "created_at": now_dt,
                    }
                )
        except Exception as e:
            _trip_mongo_backoff(e, "write")

    if MONGODB_URI:
        threading.Thread(target=_persist, daemon=True).start()


def _clear_history(session_id: str | None):
    if not session_id:
        return
    with _memory_lock:
        _memory.pop(session_id, None)
    try:
        mdb = _get_mongo_db()
        if mdb is not None:
            mdb.chat_memory.delete_many({"session_id": session_id})
    except Exception as e:
        app.logger.warning("MongoDB memory clear failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))


_sync_lock = threading.Lock()
_last_sync_ts = 0.0


def _run_meta_sync(force: bool = False) -> dict | None:
    global _last_sync_ts
    if not USE_META_ADS:
        return None
    if not _sync_lock.acquire(blocking=force):
        return None
    try:
        if not force and os.path.exists(DB_PATH):
            age = time.time() - max(_last_sync_ts, os.path.getmtime(DB_PATH))
            if age < META_SYNC_TTL:
                return None
        from sync_meta_ads import sync_meta_ads

        summary = sync_meta_ads(
            ad_account_id=META_AD_ACCOUNT_ID,
            access_token=META_ACCESS_TOKEN,
            graph_version=GRAPH_VERSION,
            db_path=DB_PATH,
        )
        _last_sync_ts = time.time()
        app.logger.info("Meta Ads synced: %s", summary)
        return summary
    finally:
        _sync_lock.release()


def _maybe_refresh_meta_ads():
    if not USE_META_ADS:
        return
    if not os.path.exists(DB_PATH):
        _run_meta_sync(force=True)
        return
    age = time.time() - max(_last_sync_ts, os.path.getmtime(DB_PATH))
    if age >= META_SYNC_TTL:
        threading.Thread(target=_run_meta_sync, kwargs={"force": False}, daemon=True).start()


def _help_text(session_id: str | None = None, user_msg: str = "") -> str:
    campaigns = _campaign_names_from_db()
    history = _get_history(session_id) if session_id else []
    msg_low = user_msg.strip().lower()

    if history:
        last = history[-1]
        last_ctx = f"{last.get('q', '')} {last.get('reply', '')}"
        mentioned = [c for c in campaigns if c.lower() in last_ctx.lower()]
        focus_c = mentioned[0] if mentioned else (campaigns[0] if campaigns else "Summer Sale")
        other_c = next((c for c in campaigns if c != focus_c), "Search Brand")

        suggestions: list[str] = []
        if re.search(r"\b(meta|google|platform|compare)\b", last_ctx, re.I):
            suggestions.append("Compare Meta vs Google conversions for the last 7 days with a chart")
        else:
            suggestions.append("Compare spend between Meta and Google for the last 7 days with a chart")

        if re.search(r"\b(spend|cost|budget)\b", last_ctx, re.I):
            suggestions.append(f"What is the CTR and CPC for {focus_c} this week?")
        else:
            suggestions.append(f"What is today's spend and clicks for {focus_c}?")

        suggestions.extend([
            f"Show 14-day spend trend for {other_c} as a chart",
            "Top 4 campaigns by conversions yesterday with a chart",
        ])
        intro = "👋 Welcome back to *Marketing Analysis Bot*! Based on your recent chat, here are a few quick follow-ups:"
        bullets = "\n".join(f"• {s}" for s in suggestions[:4])
        return f"{intro}\n{bullets}\n_Tip: You can say 'chart', 'reset' to clear chat memory, or ask any follow-up directly!_"

    sample_c1 = campaigns[0] if campaigns else "Summer Sale"
    sample_c2 = campaigns[min(1, len(campaigns) - 1)] if len(campaigns) > 1 else sample_c1
    pool = [
        "What is today's total spend?",
        "Which campaign got the highest impressions yesterday?",
        "Top 4 campaigns by conversions this week with a chart",
        f"Show 14-day spend trend for {sample_c1}",
        f"What is the average CPC and CTR for {sample_c2}?",
        "Compare Meta vs Google spend share for the last 7 days with a chart",
        "Which Meta campaign has the lowest CPA this month?",
        "Break down today's spend by campaign with a chart",
    ]
    picked = random.sample(pool, k=min(5, len(pool)))
    if "namaste" in msg_low:
        intro = "🙏 Namaste! Welcome to *Marketing Analysis Bot*, your ad-analytics assistant!"
    elif msg_low.startswith("hey"):
        intro = "👋 Hey there! Welcome to *Marketing Analysis Bot*, your ad-analytics assistant!"
    elif USE_META_ADS:
        intro = "👋 Welcome to *Marketing Analysis Bot*, your live Meta Ads analytics assistant!"
    else:
        intro = "👋 Welcome to *Marketing Analysis Bot*, your marketing analytics assistant!"
    bullets = "\n".join(f"• {s}" for s in picked)
    return (
        f"{intro}\n"
        f"Ask me anything about your campaigns, for example:\n"
        f"{bullets}\n"
        "_Tip: Add 'chart' to any question to get a visual graph!_"
    )


def _chart_footer(lo: str, hi: str) -> str:
    if not USE_META_ADS and DB_PATH == "ads.db":
        return "Marketing Analysis Bot • data: Jun–Dec 2026"
    return f"Marketing Analysis Bot • data: {lo} to {hi}"


def _build_chart_if_needed(
    question: str,
    rows: list,
    hint: dict | None,
    save_chart_to: str | None = None,
) -> str | None:
    if len(rows) < 2:
        return None
    forced = bool(CHART_WORDS.search(question))
    eff_hint = dict(hint) if isinstance(hint, dict) else {}
    if not forced and str(eff_hint.get("type", "")).lower() == "none":
        return None
    if forced and str(eff_hint.get("type", "")).lower() == "none":
        eff_hint.pop("type", None)
    lo, hi = _db_date_range()
    return make_chart(
        rows,
        hint=eff_hint or None,
        subtitle=f"Data range: {lo} to {hi}",
        footer=_chart_footer(lo, hi),
        out_path=save_chart_to,
    )


def answer_with_chart(
    question: str,
    save_chart_to: str | None = None,
    generate_chart: bool = True,
    session_id: str | None = None,
) -> tuple[str, str | None]:
    q = question.strip()
    if not q:
        return FALLBACK, None
    timeout_msg = _check_timeout(session_id)
    if timeout_msg:
        app.logger.info("Blocked request during timeout for session=%s", session_id)
        return timeout_msg, None
    norm = re.sub(r"[!.,?]+$", "", q.lower()).strip()
    if norm in GREETING_WORDS or GREETING_RE.match(norm):
        return _help_text(session_id, q), None
    if norm in THANKS_WORDS or THANKS_RE.match(norm):
        return THANKS_TEXT, None
    if ACK_RE.match(norm):
        return "👍 Got it! Ask me any follow-up about your campaigns, spend, clicks, or conversions.", None
    if norm in RESET_WORDS:
        _clear_history(session_id)
        return "🔄 Conversation context cleared! Feel free to ask a fresh question about your campaigns.", None
    if _is_obvious_offtopic(q):
        app.logger.info("Local off-topic guard triggered for session=%s q=%r", session_id, q)
        return _record_offtopic_strike(session_id, OFFTOPIC_REPLY), None
    try:
        _maybe_refresh_meta_ads()
    except Exception as e:
        app.logger.warning("Meta Ads refresh failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))

    history = _get_history(session_id) if session_id else None
    try:
        plan = question_to_sql(q, history=history) if history else question_to_sql(q)
    except LLMUnavailableError as e:
        app.logger.error("NL->SQL unavailable (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return BUSY_FALLBACK, None
    except Exception as e:  # LLM parse/schema failure
        app.logger.error("NL->SQL failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return FALLBACK, None
    if "clarify" in plan and "sql" not in plan:
        reply = plan["clarify"] or FALLBACK
        if not ADS_CONTEXT_RE.search(q) and not _fuzzy_campaign_hints(q) and len(q.split()) >= 3:
            return _record_offtopic_strike(session_id, reply), None
        _append_history(session_id, q, "", reply, 0)
        return reply, None
    sql = plan.get("sql", "")
    try:
        rows = run_sql(sql)
    except Exception as e:
        app.logger.error("SQL failed: %s | %s", e, sql)
        return FALLBACK, None
    _reset_offtopic_strikes(session_id)
    app.logger.info("Q=%r SQL=%s ROWS=%d", q, sql, len(rows))
    try:
        reply = rows_to_reply(q, sql, rows, history=history) if history else rows_to_reply(q, sql, rows)
    except LLMUnavailableError as e:
        app.logger.error("answer step unavailable (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return BUSY_FALLBACK, None
    except Exception as e:
        app.logger.error("answer step failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return "I got the data but couldn't format it. Please try again.", None

    _append_history(session_id, q, sql, reply, len(rows))

    chart_path = None
    if generate_chart:
        try:
            chart_path = _build_chart_if_needed(q, rows, plan.get("chart"), save_chart_to=save_chart_to)
        except Exception as e:
            app.logger.warning("Chart generation failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
            chart_path = None
    return reply, chart_path


def answer(question: str, session_id: str | None = None) -> str:
    reply, _ = answer_with_chart(question, generate_chart=False, session_id=session_id)
    return reply


# ---------- WhatsApp Cloud API ----------
def upload_whatsapp_media(path: str) -> str:
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/media"
    headers = {"Authorization": f"Bearer {WA_TOKEN}"}
    last_err = None
    for attempt in range(2):
        try:
            with open(path, "rb") as fh:
                r = requests.post(
                    url,
                    headers=headers,
                    data={"messaging_product": "whatsapp", "type": "image/png"},
                    files={"file": ("chart.png", fh, "image/png")},
                    timeout=30,
                )
            if r.status_code >= 300:
                raise RuntimeError(f"Media upload failed {r.status_code}: {_sanitize_text(r.text)}")
            media_id = r.json().get("id")
            if not media_id:
                raise RuntimeError("Media upload response missing id")
            return media_id
        except requests.RequestException as e:
            last_err = e
            if attempt == 0:
                app.logger.warning("Media upload network error, retrying once: %s", _sanitize_text(str(e)))
                continue
            raise
    raise last_err


def send_whatsapp_image(to: str, media_id: str, caption: str = ""):
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "image",
        "image": {"id": media_id},
    }
    if caption:
        payload["image"]["caption"] = caption[:1024]
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {WA_TOKEN}"},
            json=payload,
            timeout=20,
        )
    except Exception as e:
        app.logger.error("Image send exception (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return None
    if r.status_code >= 300:
        app.logger.error("Image send failed %s: %s", r.status_code, _sanitize_text(r.text))
    return r


def send_whatsapp(to: str, body: str):
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages"
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {WA_TOKEN}"},
            json={
                "messaging_product": "whatsapp",
                "to": to,
                "type": "text",
                "text": {"body": body[:4000]},
            },
            timeout=20,
        )
    except Exception as e:
        app.logger.error("Send exception (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return None
    if r.status_code >= 300:
        app.logger.error("Send failed %s: %s", r.status_code, _sanitize_text(r.text))
    return r


_seen = set()  # dedupe: Meta retries webhooks


def handle_message(msg: dict):
    chart_path = None
    try:
        mid = msg.get("id")
        if mid in _seen:
            return
        _seen.add(mid)
        sender = msg.get("from")
        if msg.get("type") != "text":
            send_whatsapp(sender, "Please send your question as text. Type *help* for examples.")
            return
        text = msg["text"]["body"]
        reply, chart_path = answer_with_chart(text, generate_chart=True, session_id=sender)
        send_whatsapp(sender, reply)
        if chart_path:
            try:
                media_id = upload_whatsapp_media(chart_path)
                send_whatsapp_image(sender, media_id, caption="📊 Marketing Analysis Bot Chart")
            except Exception as e:
                app.logger.warning("Chart upload/send failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
    except Exception as e:
        app.logger.error("handle_message failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
    finally:
        if chart_path and os.path.exists(chart_path):
            try:
                os.remove(chart_path)
            except OSError:
                pass


@app.get("/webhook")
def verify():
    if (
        request.args.get("hub.mode") == "subscribe"
        and request.args.get("hub.verify_token") == VERIFY_TOKEN
    ):
        return request.args.get("hub.challenge", ""), 200
    return "forbidden", 403


@app.post("/webhook")
def webhook():
    data = request.get_json(silent=True) or {}
    try:
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                for msg in change.get("value", {}).get("messages", []) or []:
                    # respond 200 fast; process in background
                    threading.Thread(target=handle_message, args=(msg,), daemon=True).start()
    except Exception:
        app.logger.exception("webhook error")
    return jsonify(status="ok"), 200


@app.get("/ask")
def ask():
    """Local testing without WhatsApp: GET /ask?q=... (&chart=1, &session=...)."""
    q = request.args.get("q", "")
    session_id = request.args.get("session") or request.args.get("user") or "local"
    if request.args.get("reset", "").lower() in {"1", "true", "yes"}:
        _clear_history(session_id)
    want_chart = request.args.get("chart", "").lower() in {"1", "true", "yes"}
    if want_chart:
        reply, chart_path = answer_with_chart(
            q,
            save_chart_to=os.path.join("out", "chart.png"),
            generate_chart=True,
            session_id=session_id,
        )
        return jsonify(reply=reply, chart_path=chart_path)
    return jsonify(reply=answer(q, session_id=session_id))


@app.route("/sync", methods=["GET", "POST"])
def sync_route():
    """Manually trigger a Meta Marketing API -> SQLite refresh."""
    if not USE_META_ADS:
        return jsonify(status="skipped", reason="META_AD_ACCOUNT_ID / META_ACCESS_TOKEN not configured"), 400
    try:
        summary = _run_meta_sync(force=True)
        return jsonify(status="ok", summary=summary), 200
    except Exception as e:
        app.logger.error("Manual sync failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return jsonify(status="error", error=_sanitize_text(str(e))), 500


@app.get("/")
def health():
    return "ads bot running"


if __name__ == "__main__":
    if USE_META_ADS:
        try:
            _run_meta_sync(force=not os.path.exists(DB_PATH))
        except Exception as e:
            app.logger.warning("Startup Meta sync failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
