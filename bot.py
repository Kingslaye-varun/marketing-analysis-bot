"""WhatsApp ads-analytics bot: Meta WhatsApp Cloud API + Gemini/Groq/Ollama (text-to-SQL) + SQLite.

Run:  python bot.py        (listens on PORT, default 5000)
Test without WhatsApp:  curl -s localhost:5000/ask --data-urlencode "q=What is today's total spend?" -G
"""
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from google import genai
from google.genai import types

from charts import make_chart

load_dotenv()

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
# Optional: set TODAY_OVERRIDE=2026-12-02 to pin "today" for demos/tests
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
Campaign names: Summer Sale, Diwali Bonanza, Retargeting Meta, Brand Awareness (Meta);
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
- CPC = SUM(amount_spent) * 1.0 / NULLIF(SUM(clicks),0). CTR = clicks/impressions. CPA = spend/conversions.
- Match campaign names case-insensitively: use lower(campaign_name) = lower('name') for an exact campaign name, or GROUP BY campaign_id, campaign_name with LIKE '%name%' so similarly named campaigns (e.g. 'AT TF' vs 'AT TF Final') are shown separately instead of merged.
- Aggregate with SUM over daily_spends; never average per-row ratios.
- Round money to 2 decimals. Always include readable column names (campaign_name, platform, etc), and only select the metrics asked for in the question (do not include amount_spent unless spend/cost/CPC/CPA is requested).
- daily_spends only has campaign_id; JOIN campaigns ON campaigns.campaign_id = daily_spends.campaign_id whenever using campaign_name or platform.
- When the user asks for a trend or chart over time, return date-by-date rows (GROUP BY spend_date ORDER BY spend_date).
- Add LIMIT 50 unless the question asks for a specific top N.
Respond with ONLY compact JSON, no markdown fences:
{{"sql": "<query>"}} or {{"sql": "<query>", "chart": {{"type": "bar|line|donut|none", "x": "<col>", "y": "<col>", "title": "<short title>"}}}}
if the question can be answered from the data, or
{{"clarify": "<one short question or message>"}} if the message is not about ad data or is too ambiguous.
"""

ANSWER_SYSTEM = """You are *AdPulse*, a friendly, polished, respectful marketing-analytics assistant writing WhatsApp replies.
Given the user's question and SQL result rows, write a clean, engaging, accurate reply. Rules:
- Start with a short headline line with ONE fitting emoji (💰 spend, 🏆 ranking, 📊 comparison, 🎯 conversions, 🖱️ CPC/clicks, 📅 date ranges).
- Show key numbers in *bold* (single asterisks). Format money in ₹ with Indian grouping (e.g. ₹1,54,665); CPC/CPA with 2 decimals. Keep counts (conversions, clicks, impressions) as plain integers without ₹.
- Use ONLY the exact numbers in Rows (JSON) or simple differences/percentages derived directly from them. Never invent numbers or causes.
- For rankings use 🥇🥈🥉 (then 4., 5.) with numbers; for comparisons show both sides plus the difference (e.g. "Google is ₹13,408 (19%) ahead").
- End with ONE short "💡 Insight:" line based strictly on facts in the rows (share of total, gap vs next, best/worst).
- End with ONE short relevant follow-up suggestion in _italics_ (e.g. _Want to see this as a chart or compare with last week?_).
- Keep it under ~8 lines, polite tone, no slang, at most 3-4 emojis total. No markdown tables or # headers.
- Mirror the user's language: English by default; if the user writes in Hinglish, reply in simple, respectful Hinglish.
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
    if not USE_META_ADS and DB_PATH == "ads.db":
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
    for secret in (GEMINI_API_KEY, GROQ_API_KEY, WA_TOKEN, META_ACCESS_TOKEN):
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


def _rows_prompt(question: str, sql: str, rows: list) -> str:
    lo, hi = _db_date_range()
    return (
        f"Question: {question}\nToday: {now_date().isoformat()}\n"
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


def _gemini_question_to_sql(question: str) -> dict:
    resp = _gemini_generate(
        contents=question,
        config=types.GenerateContentConfig(
            system_instruction=build_sql_prompt(),
            max_output_tokens=600,
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=SQL_RESPONSE_SCHEMA,
        ),
    )
    return _parse_sql_json(_response_text(resp), "Gemini")


def _gemini_rows_to_reply(question: str, sql: str, rows: list) -> str:
    resp = _gemini_generate(
        contents=_rows_prompt(question, sql, rows),
        config=types.GenerateContentConfig(
            system_instruction=ANSWER_SYSTEM,
            max_output_tokens=500,
            temperature=0.2,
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


def _groq_question_to_sql(question: str) -> dict:
    raw = _groq_chat(build_sql_prompt(), question, json_mode=True)
    return _parse_sql_json(raw, "Groq")


def _groq_rows_to_reply(question: str, sql: str, rows: list) -> str:
    reply = _groq_chat(ANSWER_SYSTEM, _rows_prompt(question, sql, rows), json_mode=False)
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


def _ollama_question_to_sql(question: str) -> dict:
    raw = _ollama_chat(build_sql_prompt(), question, json_mode=True)
    return _parse_sql_json(raw, "Ollama")


def _ollama_rows_to_reply(question: str, sql: str, rows: list) -> str:
    reply = _ollama_chat(ANSWER_SYSTEM, _rows_prompt(question, sql, rows), json_mode=False)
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


def question_to_sql(question: str) -> dict:
    last_parse_err = None
    last_unavail_err = None
    for name in _provider_chain():
        if not _provider_configured(name):
            app.logger.info("Skipping unconfigured provider=%s for NL->SQL", name)
            continue
        try:
            res = PROVIDERS[name][0](question)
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


def rows_to_reply(question: str, sql: str, rows: list) -> str:
    last_parse_err = None
    last_unavail_err = None
    for name in _provider_chain():
        if not _provider_configured(name):
            app.logger.info("Skipping unconfigured provider=%s for reply", name)
            continue
        try:
            res = PROVIDERS[name][1](question, sql, rows)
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
    "👋 Welcome to *AdPulse*, your marketing analytics assistant!\n"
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
CHART_WORDS = re.compile(r"\b(chart|graph|plot|visual|trend)\b", re.I)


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


def _help_text() -> str:
    if USE_META_ADS:
        return (
            "👋 Welcome to *AdPulse*, your live Meta Ads analytics assistant!\n"
            "Ask me anything about your campaigns, for example:\n"
            "• What is today's total spend?\n"
            "• Which campaign spent the most this week?\n"
            "• Top 5 campaigns by conversions in the last 7 days\n"
            "• Show spend trend for last 14 days\n"
            "• Average CPC across active campaigns\n"
            "_Tip: Add 'chart' to any question to get a graph!_"
        )
    return HELP_TEXT


def _chart_footer(lo: str, hi: str) -> str:
    if not USE_META_ADS and DB_PATH == "ads.db":
        return "AdPulse • data: Jun–Dec 2026"
    return f"AdPulse • data: {lo} to {hi}"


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
) -> tuple[str, str | None]:
    q = question.strip()
    if not q:
        return FALLBACK, None
    norm = re.sub(r"[!.,?]+$", "", q.lower()).strip()
    if norm in GREETING_WORDS:
        return _help_text(), None
    if norm in THANKS_WORDS:
        return THANKS_TEXT, None
    try:
        _maybe_refresh_meta_ads()
    except Exception as e:
        app.logger.warning("Meta Ads refresh failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
    try:
        plan = question_to_sql(q)
    except LLMUnavailableError as e:
        app.logger.error("NL->SQL unavailable (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return BUSY_FALLBACK, None
    except Exception as e:  # LLM parse/schema failure
        app.logger.error("NL->SQL failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return FALLBACK, None
    if "clarify" in plan and "sql" not in plan:
        return plan["clarify"] or FALLBACK, None
    sql = plan.get("sql", "")
    try:
        rows = run_sql(sql)
    except Exception as e:
        app.logger.error("SQL failed: %s | %s", e, sql)
        return FALLBACK, None
    app.logger.info("Q=%r SQL=%s ROWS=%d", q, sql, len(rows))
    try:
        reply = rows_to_reply(q, sql, rows)
    except LLMUnavailableError as e:
        app.logger.error("answer step unavailable (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return BUSY_FALLBACK, None
    except Exception as e:
        app.logger.error("answer step failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
        return "I got the data but couldn't format it. Please try again.", None

    chart_path = None
    if generate_chart:
        try:
            chart_path = _build_chart_if_needed(q, rows, plan.get("chart"), save_chart_to=save_chart_to)
        except Exception as e:
            app.logger.warning("Chart generation failed (%s): %s", type(e).__name__, _sanitize_text(str(e)))
            chart_path = None
    return reply, chart_path


def answer(question: str) -> str:
    reply, _ = answer_with_chart(question, generate_chart=False)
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
        reply, chart_path = answer_with_chart(text, generate_chart=True)
        send_whatsapp(sender, reply)
        if chart_path:
            try:
                media_id = upload_whatsapp_media(chart_path)
                send_whatsapp_image(sender, media_id, caption="📊 AdPulse Chart")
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
    """Local testing without WhatsApp: GET /ask?q=... (&chart=1 to save ./out/chart.png)."""
    q = request.args.get("q", "")
    want_chart = request.args.get("chart", "").lower() in {"1", "true", "yes"}
    if want_chart:
        reply, chart_path = answer_with_chart(
            q,
            save_chart_to=os.path.join("out", "chart.png"),
            generate_chart=True,
        )
        return jsonify(reply=reply, chart_path=chart_path)
    return jsonify(reply=answer(q))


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
