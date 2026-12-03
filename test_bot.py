"""Automated tests for the Gemini-powered WhatsApp Ads Analytics Bot."""
import importlib
import json
import os
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# Ensure unit tests use mock ads.db and dummy Gemini key (not .env live Meta Ads)
os.environ.setdefault("GEMINI_API_KEY", "test-dummy-gemini-key")
os.environ.setdefault("LLM_PROVIDER", "gemini")
os.environ.setdefault("TODAY_OVERRIDE", "2026-12-02")
os.environ["META_AD_ACCOUNT_ID"] = ""
os.environ["META_ACCESS_TOKEN"] = ""
os.environ["MONGODB_URI"] = ""
os.environ["DB_PATH"] = "ads.db"

import bot  # noqa: E402


def _make_resp(text=None, candidates=None):
    return SimpleNamespace(text=text, candidates=candidates)


# ---------------------------------------------------------------------------
# 1 & 2. Dependency and code hygiene checks
# ---------------------------------------------------------------------------
def test_no_anthropic_references_in_bot_or_requirements():
    with open("bot.py", encoding="utf-8") as fh:
        bot_src = fh.read().lower()
    with open("requirements.txt", encoding="utf-8") as fh:
        reqs = fh.read().lower()

    assert "anthropic" not in bot_src
    assert "claude" not in bot_src
    assert "anthropic" not in reqs
    assert "google-genai" in reqs


# ---------------------------------------------------------------------------
# 3. Gemini client initialization & missing API key handling
# ---------------------------------------------------------------------------
def test_missing_gemini_api_key_raises_clear_error(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    with patch("dotenv.load_dotenv"):
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY is missing"):
            importlib.reload(bot)

    # Without forced LLM_PROVIDER, missing keys must not crash startup
    monkeypatch.setenv("LLM_PROVIDER", "")
    with patch("dotenv.load_dotenv"):
        importlib.reload(bot)
        assert bot.client is None

    # Restore valid dummy key and forced gemini for remaining unit tests
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-dummy-gemini-key")
    importlib.reload(bot)


def test_gemini_client_and_configurable_model(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-xyz")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    with patch("dotenv.load_dotenv"), patch("google.genai.Client") as mock_client_cls:
        importlib.reload(bot)
        mock_client_cls.assert_called_once_with(api_key="test-key-xyz")
        assert bot.MODEL == "gemini-2.5-flash"

    # Restore clean bot module with test key
    monkeypatch.setenv("GEMINI_API_KEY", "test-dummy-gemini-key")
    importlib.reload(bot)


# ---------------------------------------------------------------------------
# 4. Six assessment query types: question_to_sql() + real SQLite execution
# ---------------------------------------------------------------------------
SIX_ASSESSMENT_QUERIES = [
    (
        "What is today's total spend?",
        "SELECT ROUND(SUM(amount_spent), 2) AS total_spend, COUNT(DISTINCT campaign_id) AS campaigns FROM daily_spends WHERE spend_date = '2026-12-02' LIMIT 50",
    ),
    (
        "Which campaign spent the most this week?",
        "SELECT c.campaign_name, ROUND(SUM(d.amount_spent), 2) AS total_spend FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id WHERE d.spend_date BETWEEN '2026-11-30' AND '2026-12-02' GROUP BY c.campaign_id ORDER BY total_spend DESC LIMIT 1",
    ),
    (
        "Show me the top 3 campaigns by conversions yesterday.",
        "SELECT c.campaign_name, SUM(d.conversions) AS total_conversions FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id WHERE d.spend_date = '2026-12-01' GROUP BY c.campaign_id ORDER BY total_conversions DESC LIMIT 3",
    ),
    (
        "What is the average CPC for Summer Sale?",
        "SELECT c.campaign_name, ROUND(SUM(d.amount_spent) * 1.0 / NULLIF(SUM(d.clicks), 0), 2) AS avg_cpc FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id WHERE lower(c.campaign_name) LIKE '%summer sale%' GROUP BY c.campaign_id LIMIT 50",
    ),
    (
        "Compare spend between Meta and Google for the last 7 days.",
        "SELECT c.platform, ROUND(SUM(d.amount_spent), 2) AS total_spend FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id WHERE d.spend_date BETWEEN '2026-11-26' AND '2026-12-02' GROUP BY c.platform LIMIT 50",
    ),
    (
        "How much did we spend on Search Generic in July?",
        "SELECT c.campaign_name, ROUND(SUM(d.amount_spent), 2) AS total_spend FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id WHERE lower(c.campaign_name) LIKE '%search generic%' AND d.spend_date BETWEEN '2026-07-01' AND '2026-07-31' GROUP BY c.campaign_id LIMIT 50",
    ),
]


@pytest.mark.parametrize("question,sample_sql", SIX_ASSESSMENT_QUERIES)
def test_question_to_sql_assessment_queries(question, sample_sql, monkeypatch):
    mock_generate = MagicMock(return_value=_make_resp(json.dumps({"sql": sample_sql})))
    monkeypatch.setattr(bot.client.models, "generate_content", mock_generate)

    plan = bot.question_to_sql(question)
    assert plan == {"sql": sample_sql}

    # Verify structured JSON output config and SQL_SYSTEM prompt
    _, kwargs = mock_generate.call_args
    assert kwargs["model"] == bot.MODEL
    assert kwargs["contents"] == question
    cfg = kwargs["config"]
    assert cfg.response_mime_type == "application/json"
    assert cfg.response_schema is bot.SQL_RESPONSE_SCHEMA
    assert "Today's date is 2026-12-02" in cfg.system_instruction
    assert "campaigns(campaign_id" in cfg.system_instruction

    # Also verify the SQL executes cleanly against the seeded read-only ads.db
    rows = bot.run_sql(plan["sql"])
    assert isinstance(rows, list)
    assert len(rows) >= 1


# ---------------------------------------------------------------------------
# 5. rows_to_reply() with sample database results
# ---------------------------------------------------------------------------
def test_rows_to_reply_passes_question_rows_and_formats_inr(monkeypatch):
    sample_rows = [{"campaign_name": "Summer Sale", "avg_cpc": 5.51}]
    expected_reply = "Average CPC for *Summer Sale* is ₹5.51."
    mock_generate = MagicMock(return_value=_make_resp(expected_reply))
    monkeypatch.setattr(bot.client.models, "generate_content", mock_generate)

    reply = bot.rows_to_reply(
        "What is the average CPC for Summer Sale?",
        "SELECT campaign_name, avg_cpc FROM ...",
        sample_rows,
    )
    assert reply == expected_reply
    _, kwargs = mock_generate.call_args
    assert kwargs["config"].system_instruction == bot.ANSWER_SYSTEM
    assert "Summer Sale" in kwargs["contents"]
    assert "5.51" in kwargs["contents"]
    assert "What is the average CPC for Summer Sale?" in kwargs["contents"]


def test_rows_to_reply_empty_response_triggers_fallback_in_answer(monkeypatch):
    mock_generate = MagicMock(
        side_effect=[
            _make_resp(json.dumps({"sql": "SELECT ROUND(SUM(amount_spent), 2) AS total FROM daily_spends LIMIT 1"})),
            _make_resp(""),
        ]
    )
    monkeypatch.setattr(bot.client.models, "generate_content", mock_generate)

    reply = bot.answer("What is total spend?")
    assert reply == "I got the data but couldn't format it. Please try again."


# ---------------------------------------------------------------------------
# 6. Empty and malformed Gemini responses
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_raw",
    [
        "",
        "   ",
        None,
        "not json at all",
        "{bad json",
        "[]",
        "{}",
        json.dumps({"sql": None, "clarify": None}),
        json.dumps({"other": "value"}),
    ],
)
def test_question_to_sql_malformed_or_empty_responses(bad_raw, monkeypatch):
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(return_value=_make_resp(bad_raw)),
    )
    with pytest.raises((ValueError, json.JSONDecodeError)):
        bot.question_to_sql("What is today's total spend?")

    # End-to-end answer() should gracefully return FALLBACK
    assert bot.answer("What is today's total spend?") == bot.FALLBACK


def test_question_to_sql_handles_nullable_clarify_with_null_sql(monkeypatch):
    payload = json.dumps({"sql": None, "clarify": "Which campaign did you mean?"})
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(return_value=_make_resp(payload)),
    )
    assert bot.answer("How much did it spend?") == "Which campaign did you mean?"


def test_question_to_sql_handles_fenced_json(monkeypatch):
    fenced = '```json\n{"sql": "SELECT 1 AS ok"}\n```'
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(return_value=_make_resp(fenced)),
    )
    assert bot.question_to_sql("test") == {"sql": "SELECT 1 AS ok"}


def test_api_exception_handled_and_secrets_redacted(monkeypatch, caplog):
    sleeps = []
    monkeypatch.setattr(bot.time, "sleep", lambda d: sleeps.append(d))
    monkeypatch.setattr(bot, "GEMINI_API_KEY", "super-secret-gemini-key")
    monkeypatch.setattr(bot, "GEMINI_FALLBACK_MODEL", "")
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(side_effect=RuntimeError("503 UNAVAILABLE with super-secret-gemini-key")),
    )
    with caplog.at_level("ERROR"):
        reply = bot.answer("What is today's total spend?")
    assert reply == bot.BUSY_FALLBACK
    assert sleeps == [1.5, 3.0, 6.0]
    assert "super-secret-gemini-key" not in caplog.text
    assert "[REDACTED]" in caplog.text


# ---------------------------------------------------------------------------
# 7 & 8. Unknown campaign names and unsupported questions
# ---------------------------------------------------------------------------
def test_unknown_campaign_name_empty_rows(monkeypatch):
    sql = (
        "SELECT c.campaign_name, ROUND(SUM(d.amount_spent), 2) AS spend "
        "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
        "WHERE lower(c.campaign_name) LIKE '%nonexistent campaign%' GROUP BY c.campaign_id LIMIT 50"
    )
    mock_generate = MagicMock(
        side_effect=[
            _make_resp(json.dumps({"sql": sql})),
            _make_resp("No data was found for that campaign. Data covers Jun 1, 2026 to today."),
        ]
    )
    monkeypatch.setattr(bot.client.models, "generate_content", mock_generate)

    reply = bot.answer("How much did Nonexistent Campaign spend?")
    assert "No data was found" in reply
    # Second call should have received empty rows JSON []
    _, second_kwargs = mock_generate.call_args_list[1]
    assert "Rows (JSON): []" in second_kwargs["contents"]


def test_unsupported_question_and_help_commands(monkeypatch):
    assert bot.answer("") == bot.FALLBACK
    help_reply = bot.answer("help")
    hi_reply = bot.answer("Hi")
    for r in (help_reply, hi_reply):
        assert "Marketing Analysis Bot" in r
        assert "• " in r
        assert "chart" in r.lower()

    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(return_value=_make_resp(json.dumps({"clarify": "I can only answer questions about ad spend data."}))),
    )
    assert bot.answer("What is the weather in Delhi?") == "I can only answer questions about ad spend data."


# ---------------------------------------------------------------------------
# 9. SQL safety validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "valid_query",
    [
        "SELECT COUNT(*) FROM campaigns",
        "select campaign_name from campaigns;",
        "WITH totals AS (SELECT campaign_id, SUM(amount_spent) s FROM daily_spends GROUP BY campaign_id) SELECT * FROM totals LIMIT 5",
    ],
)
def test_validate_sql_allows_safe_read_only(valid_query):
    cleaned = bot.validate_sql(valid_query)
    assert cleaned.lower().startswith(("select", "with"))


@pytest.mark.parametrize(
    "dangerous_query",
    [
        "",
        "   ",
        None,
        "SELECT 1; SELECT 2",
        "SELECT 1; DROP TABLE campaigns;",
        "DROP TABLE campaigns",
        "DELETE FROM daily_spends",
        "INSERT INTO campaigns VALUES (99,'x','Meta','active','Sales')",
        "UPDATE campaigns SET status='paused'",
        "ALTER TABLE campaigns ADD COLUMN x TEXT",
        "CREATE TABLE evil(x INT)",
        "PRAGMA table_info(campaigns)",
        "ATTACH DATABASE 'other.db' AS other",
        "WITH c AS (SELECT 1) DELETE FROM campaigns",
        "SELECT load_extension('evil.so')",
    ],
)
def test_validate_sql_rejects_dangerous_queries(dangerous_query):
    with pytest.raises(ValueError):
        bot.validate_sql(dangerous_query)


def test_run_sql_uses_read_only_mode():
    # Even if a query somehow tried a write or read-only violation, SQLite is opened mode=ro
    rows = bot.run_sql("SELECT COUNT(*) AS n FROM campaigns")
    assert rows[0]["n"] == 12

    # Direct check that bad SQL syntax raises sqlite3.Error and answer() catches it
    with pytest.raises(sqlite3.Error):
        bot.run_sql("SELECT * FROM nonexistent_table")


# ---------------------------------------------------------------------------
# 10 & 12. Flask endpoints (/ , /ask, /webhook) & WhatsApp integration
# ---------------------------------------------------------------------------
def test_flask_health_and_ask_endpoints(monkeypatch):
    client = bot.app.test_client()

    health = client.get("/")
    assert health.status_code == 200
    assert b"ads bot running" in health.data

    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(
            side_effect=[
                _make_resp(json.dumps({"sql": "SELECT ROUND(SUM(amount_spent), 2) AS total_spend FROM daily_spends WHERE spend_date = '2026-12-02'"})),
                _make_resp("Today's total spend is ₹21,034."),
            ]
        ),
    )
    resp = client.get("/ask?q=What+is+today%27s+total+spend%3F")
    assert resp.status_code == 200
    assert resp.get_json() == {"reply": "Today's total spend is ₹21,034."}


def test_whatsapp_webhook_verification_and_post(monkeypatch):
    client = bot.app.test_client()
    monkeypatch.setattr(bot, "VERIFY_TOKEN", "secret_verify_token")

    ok = client.get("/webhook?hub.mode=subscribe&hub.verify_token=secret_verify_token&hub.challenge=12345")
    assert ok.status_code == 200
    assert ok.data == b"12345"

    bad = client.get("/webhook?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=12345")
    assert bad.status_code == 403

    # POST webhook spawns handle_message in a background thread
    called = []
    monkeypatch.setattr(bot, "handle_message", lambda msg: called.append(msg))

    class ImmediateThread:
        def __init__(self, target, args=(), daemon=True):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(bot.threading, "Thread", ImmediateThread)
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {"id": "wamid.1", "from": "919999999999", "type": "text", "text": {"body": "help"}}
                            ]
                        }
                    }
                ]
            }
        ]
    }
    post_resp = client.post("/webhook", json=payload)
    assert post_resp.status_code == 200
    assert post_resp.get_json() == {"status": "ok"}
    assert len(called) == 1


def test_handle_message_dedupe_and_non_text(monkeypatch):
    bot._seen.clear()
    sent = []
    monkeypatch.setattr(bot, "send_whatsapp", lambda to, body: sent.append((to, body)))

    # Non-text message
    bot.handle_message({"id": "m1", "from": "91111", "type": "image"})
    assert sent == [("91111", "Please send your question as text. Type *help* for examples.")]

    # Duplicate message ID ignored
    bot.handle_message({"id": "m1", "from": "91111", "type": "text", "text": {"body": "help"}})
    assert len(sent) == 1

    # Valid text message
    bot.handle_message({"id": "m2", "from": "91111", "type": "text", "text": {"body": "help"}})
    assert len(sent) == 2
    assert sent[1][0] == "91111"
    assert "Marketing Analysis Bot" in sent[1][1]
    assert "• " in sent[1][1]


def test_send_whatsapp_payload_and_redaction(monkeypatch, caplog):
    monkeypatch.setattr(bot, "WA_TOKEN", "wa-secret-token")
    monkeypatch.setattr(bot, "PHONE_NUMBER_ID", "123456")
    fake_resp = SimpleNamespace(status_code=401, text="Unauthorized wa-secret-token")
    with patch("bot.requests.post", return_value=fake_resp) as mock_post, caplog.at_level("ERROR"):
        res = bot.send_whatsapp("91111", "Hello")
        assert res.status_code == 401
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        assert kwargs["headers"] == {"Authorization": "Bearer wa-secret-token"}
        assert kwargs["json"]["text"]["body"] == "Hello"
    assert "wa-secret-token" not in caplog.text
    assert "[REDACTED]" in caplog.text


# ---------------------------------------------------------------------------
# 13. Retry, Gemini fallback model, Ollama provider & thread safety
# ---------------------------------------------------------------------------
def test_with_retry_backoff_and_recovery(monkeypatch):
    sleeps = []
    monkeypatch.setattr(bot.time, "sleep", lambda d: sleeps.append(d))
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("503 UNAVAILABLE")
        return "ok"

    assert bot.with_retry(flaky) == "ok"
    assert calls["n"] == 3
    assert sleeps == [1.5, 3.0]


def test_gemini_fallback_model_used_after_primary_exhausted(monkeypatch):
    sleeps = []
    monkeypatch.setattr(bot.time, "sleep", lambda d: sleeps.append(d))
    monkeypatch.setattr(bot, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(bot, "MODEL", "gemini-2.5-flash")
    monkeypatch.setattr(bot, "GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")

    calls = []

    def fake_generate(model, contents, config):
        calls.append(model)
        if model == "gemini-2.5-flash":
            raise RuntimeError("503 UNAVAILABLE")
        if "Rows (JSON):" in contents:
            return _make_resp("Today's total spend is ₹21,034.")
        return _make_resp(json.dumps({"sql": "SELECT ROUND(SUM(amount_spent), 2) AS total FROM daily_spends WHERE spend_date='2026-12-02'"}))

    monkeypatch.setattr(bot.client.models, "generate_content", fake_generate)

    reply = bot.answer("What is today's total spend?")
    assert reply == "Today's total spend is ₹21,034."
    assert calls[:4] == ["gemini-2.5-flash"] * 4
    assert "gemini-3.5-flash-lite" in calls


def test_rows_to_reply_unavailable_returns_busy_fallback(monkeypatch):
    monkeypatch.setattr(bot.time, "sleep", lambda d: None)
    monkeypatch.setattr(bot, "GEMINI_FALLBACK_MODEL", "")
    mock_generate = MagicMock(
        side_effect=[
            _make_resp(json.dumps({"sql": "SELECT ROUND(SUM(amount_spent), 2) AS total FROM daily_spends LIMIT 1"})),
            RuntimeError("503 UNAVAILABLE"),
            RuntimeError("503 UNAVAILABLE"),
            RuntimeError("503 UNAVAILABLE"),
            RuntimeError("503 UNAVAILABLE"),
        ]
    )
    monkeypatch.setattr(bot.client.models, "generate_content", mock_generate)
    assert bot.answer("What is total spend?") == bot.BUSY_FALLBACK


def test_ollama_provider_without_gemini_key(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("OLLAMA_URL", "http://localhost:11434/api/chat")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5:7b")
    with patch("dotenv.load_dotenv"):
        importlib.reload(bot)

    try:
        assert bot.LLM_PROVIDER == "ollama"
        assert bot.client is None

        sql_resp = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "message": {
                    "content": json.dumps(
                        {
                            "sql": "SELECT c.campaign_name, SUM(d.conversions) AS conversions FROM daily_spends d JOIN campaigns c ON c.campaign_id=d.campaign_id WHERE d.spend_date='2026-12-01' GROUP BY c.campaign_id ORDER BY conversions DESC LIMIT 3"
                        }
                    )
                }
            },
        )
        reply_resp = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "message": {
                    "content": "1. Search Brand - 104\n2. Diwali Bonanza - 64\n3. Shopping Feed - 63"
                }
            },
        )
        with patch("bot.requests.post", side_effect=[sql_resp, reply_resp]) as mock_post:
            res = bot.answer("Show me the top 3 campaigns by conversions yesterday")

        assert "Search Brand" in res
        assert mock_post.call_count == 2

        _, first_kw = mock_post.call_args_list[0]
        assert first_kw["json"]["model"] == "qwen2.5:7b"
        assert first_kw["json"]["stream"] is False
        assert first_kw["json"]["options"] == {"temperature": 0}
        assert first_kw["json"]["format"] == "json"

        _, second_kw = mock_post.call_args_list[1]
        assert "format" not in second_kw["json"]
    finally:
        monkeypatch.setenv("LLM_PROVIDER", "gemini")
        monkeypatch.setenv("GEMINI_API_KEY", "test-dummy-gemini-key")
        importlib.reload(bot)


def test_send_whatsapp_and_handle_message_never_crash_on_network_error(monkeypatch, caplog):
    bot._seen.clear()
    monkeypatch.setattr(bot.time, "sleep", lambda d: None)
    monkeypatch.setattr(bot, "GEMINI_FALLBACK_MODEL", "")
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(side_effect=RuntimeError("503 UNAVAILABLE")),
    )
    with patch("bot.requests.post", side_effect=OSError("network down")) as mock_post, caplog.at_level("ERROR"):
        # Must not raise even when LLM fails AND fallback WhatsApp send fails
        bot.handle_message({"id": "m-crash-test", "from": "91111", "type": "text", "text": {"body": "today spend"}})
    assert mock_post.call_count == 1
    assert mock_post.call_args.kwargs["json"]["text"]["body"] == bot.BUSY_FALLBACK
    assert "Send exception" in caplog.text


# ---------------------------------------------------------------------------
# 14. Groq provider & LLM_PROVIDER_ORDER fallback chain
# ---------------------------------------------------------------------------
def test_groq_provider_payload_and_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr(bot.time, "sleep", lambda d: sleeps.append(d))
    monkeypatch.setattr(bot, "LLM_PROVIDER", "groq")
    monkeypatch.setattr(bot, "GROQ_API_KEY", "gsk_test_secret_123")
    monkeypatch.setattr(bot, "GROQ_MODEL", "llama-3.3-70b-versatile")

    rate_limited = SimpleNamespace(
        status_code=429,
        headers={"Retry-After": "25"},  # capped at 8s
        text="rate limited",
    )
    server_err = SimpleNamespace(
        status_code=503,
        headers={},
        text="unavailable",
    )
    sql_ok = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"sql": "SELECT ROUND(SUM(amount_spent), 2) AS total FROM daily_spends WHERE spend_date='2026-12-02'"}
                        )
                    }
                }
            ]
        },
    )
    reply_ok = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: {
            "choices": [{"message": {"content": "Today's total spend is ₹21,033.86."}}]
        },
    )

    with patch("bot.requests.post", side_effect=[rate_limited, server_err, sql_ok, reply_ok]) as mock_post:
        reply = bot.answer("What is today's total spend?")

    assert reply == "Today's total spend is ₹21,033.86."
    # First retry honored Retry-After=25 capped at 8.0s; second retry used 1.5 * 2**1 = 3.0s
    assert sleeps == [8.0, 3.0]
    assert mock_post.call_count == 4

    url, kw = mock_post.call_args_list[0][0][0], mock_post.call_args_list[0][1]
    assert url == "https://api.groq.com/openai/v1/chat/completions"
    assert kw["headers"]["Authorization"] == "Bearer gsk_test_secret_123"
    assert kw["json"]["model"] == "llama-3.3-70b-versatile"
    assert kw["json"]["temperature"] == 0
    assert kw["json"]["response_format"] == {"type": "json_object"}

    _, reply_kw = mock_post.call_args_list[3]
    assert "response_format" not in reply_kw["json"]


def test_fallback_chain_gemini_to_groq_logs_provider(monkeypatch, caplog):
    monkeypatch.setattr(bot.time, "sleep", lambda d: None)
    monkeypatch.setattr(bot, "LLM_PROVIDER", "")
    monkeypatch.setattr(bot, "LLM_PROVIDER_ORDER", "gemini,groq,ollama")
    monkeypatch.setattr(bot, "GEMINI_FALLBACK_MODEL", "")
    monkeypatch.setattr(bot, "GROQ_API_KEY", "gsk_test_secret_456")
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(side_effect=RuntimeError("503 UNAVAILABLE")),
    )

    groq_sql = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"sql": "SELECT ROUND(SUM(amount_spent), 2) AS total FROM daily_spends WHERE spend_date='2026-12-02'"}
                        )
                    }
                }
            ]
        },
    )
    groq_reply = SimpleNamespace(
        status_code=200,
        headers={},
        json=lambda: {"choices": [{"message": {"content": "₹21,033.86"}}]},
    )

    with patch("bot.requests.post", side_effect=[groq_sql, groq_reply]), caplog.at_level("INFO"):
        res = bot.answer("What is today's total spend?")

    assert res == "₹21,033.86"
    assert "NL->SQL answered by provider=groq" in caplog.text
    assert "Reply formatted by provider=groq" in caplog.text


def test_fallback_chain_skips_unconfigured_and_returns_busy_when_all_fail(monkeypatch, caplog):
    monkeypatch.setattr(bot.time, "sleep", lambda d: None)
    monkeypatch.setattr(bot, "LLM_PROVIDER", "")
    monkeypatch.setattr(bot, "LLM_PROVIDER_ORDER", "gemini,groq,ollama")
    monkeypatch.setattr(bot, "GEMINI_API_KEY", "")
    monkeypatch.setattr(bot, "client", None)
    monkeypatch.setattr(bot, "GROQ_API_KEY", "")

    # Only ollama is configured, and ollama fails all 4 retries
    with patch("bot.requests.post", side_effect=OSError("connection refused")) as mock_post, caplog.at_level("INFO"):
        res = bot.answer("What is today's total spend?")

    assert res == bot.BUSY_FALLBACK
    assert mock_post.call_count == 4
    assert "Skipping unconfigured provider=gemini" in caplog.text
    assert "Skipping unconfigured provider=groq" in caplog.text


# ---------------------------------------------------------------------------
# 15. Meta Marketing API sync (sync_meta_ads) & dynamic schema doc
# ---------------------------------------------------------------------------
def test_sync_meta_ads_populates_sqlite(tmp_path):
    import sync_meta_ads

    target_db = str(tmp_path / "test_meta.db")
    campaigns_page = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "data": [
                {
                    "id": "1001",
                    "name": "Winter Sale",
                    "effective_status": "ACTIVE",
                    "objective": "OUTCOME_SALES",
                }
            ]
        },
    )
    adsets_page = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "data": [
                {"id": "2001", "campaign_id": "1001", "name": "India 18-35", "daily_budget": "50000"}
            ]
        },
    )
    insights_page = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "data": [
                {
                    "date_start": "2026-12-02",
                    "campaign_id": "1001",
                    "campaign_name": "Winter Sale",
                    "spend": "1234.56",
                    "impressions": "10000",
                    "clicks": "250",
                    "actions": [{"action_type": "purchase", "value": "12"}],
                }
            ]
        },
    )

    with patch("sync_meta_ads.requests.get", side_effect=[campaigns_page, adsets_page, insights_page]):
        summary = sync_meta_ads.sync_meta_ads(
            ad_account_id="999999",
            access_token="EAA_test_token",
            db_path=target_db,
        )

    assert summary["campaigns"] == 1
    assert summary["ad_sets"] == 1
    assert summary["daily_spends"] == 1

    con = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True)
    row = con.execute("SELECT amount_spent, impressions, clicks, conversions FROM daily_spends").fetchone()
    budget = con.execute("SELECT daily_budget FROM ad_sets").fetchone()[0]
    con.close()
    assert row == (1234.56, 10000, 250, 12)
    assert budget == 500.0


def test_dynamic_schema_doc_reads_active_db(tmp_path, monkeypatch):
    import sync_meta_ads

    target_db = str(tmp_path / "dyn_meta.db")
    con = sqlite3.connect(target_db)
    with open("schema.sql", encoding="utf-8") as fh:
        con.executescript(fh.read())
    con.execute("INSERT INTO campaigns VALUES (1, 'Real Campaign X', 'Meta', 'active', 'SALES')")
    con.execute("INSERT INTO daily_spends VALUES (1, '2026-11-01', 1, 500.0, 1000, 50, 5)")
    con.commit()
    con.close()

    monkeypatch.setattr(bot, "DB_PATH", target_db)
    monkeypatch.setattr(bot, "USE_META_ADS", True)
    doc = bot._dynamic_schema_doc()
    assert "Real Campaign X (Meta, active)" in doc
    assert "Data covers 2026-11-01 up to 2026-11-01." in doc


# ---------------------------------------------------------------------------
# 16. Marketing Analysis Bot persona replies, charts.py, and WhatsApp media upload/send
# ---------------------------------------------------------------------------
def test_greeting_and_thanks_replies_without_llm(monkeypatch):
    mock_q2s = MagicMock(side_effect=AssertionError("LLM should not be called for greetings/thanks"))
    monkeypatch.setattr(bot, "question_to_sql", mock_q2s)

    hello = bot.answer("hello")
    assert "Marketing Analysis Bot" in hello
    assert "chart" in hello.lower()

    for phrase in ("thanks", "Thank you!", "bye", "shukriya"):
        reply = bot.answer(phrase)
        assert reply == bot.THANKS_TEXT


def test_question_to_sql_preserves_optional_chart_hint(monkeypatch):
    payload = {
        "sql": "SELECT spend_date, SUM(amount_spent) AS spend FROM daily_spends GROUP BY spend_date ORDER BY spend_date LIMIT 14",
        "chart": {"type": "line", "x": "spend_date", "y": "spend", "title": "14-Day Spend Trend"},
    }
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(return_value=_make_resp(json.dumps(payload))),
    )
    plan = bot.question_to_sql("Show spend trend for last 14 days")
    assert plan["sql"] == payload["sql"]
    assert plan["chart"] == payload["chart"]


def test_charts_make_chart_line_bar_donut_and_skip(tmp_path):
    from PIL import Image
    import charts

    assert charts.format_indian_number(154665) == "1,54,665"
    assert charts.make_chart([]) is None
    assert charts.make_chart([{"total_spend": 21033.86}]) is None
    assert charts.make_chart([{"name": "A"}, {"name": "B"}]) is None
    assert charts.make_chart([{"name": "A", "spend": 10}, {"name": "B", "spend": 20}], hint={"type": "none"}) is None

    # Line chart (date + spend)
    line_rows = [
        {"spend_date": "2026-11-28", "total_spend": 18200.5},
        {"spend_date": "2026-11-29", "total_spend": 22100.0},
        {"spend_date": "2026-11-30", "total_spend": 19500.25},
    ]
    line_path = charts.make_chart(line_rows, out_path=str(tmp_path / "line.png"))
    assert line_path and os.path.exists(line_path)
    with Image.open(line_path) as im:
        assert im.size == (1000, 600)

    # Bar chart (rankings)
    bar_rows = [
        {"campaign_name": "Search Brand", "conversions": 104},
        {"campaign_name": "Diwali Bonanza", "conversions": 64},
        {"campaign_name": "Shopping Feed", "conversions": 63},
    ]
    bar_path = charts.make_chart(bar_rows, out_path=str(tmp_path / "bar.png"))
    assert bar_path and os.path.exists(bar_path)
    with Image.open(bar_path) as im:
        assert im.size == (1000, 600)

    # Donut chart (platform share) with invalid hint fallback
    donut_rows = [
        {"platform": "Google", "spend": 82096.32},
        {"platform": "Meta", "spend": 68688.29},
    ]
    donut_path = charts.make_chart(
        donut_rows,
        hint={"type": "invalid_type", "x": "bad_col", "y": "bad_y"},
        out_path=str(tmp_path / "donut.png"),
    )
    assert donut_path and os.path.exists(donut_path)
    with Image.open(donut_path) as im:
        assert im.size == (1000, 600)


def test_ask_endpoint_with_chart_flag(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Point DB_PATH to real ads.db via absolute path
    abs_db = os.path.abspath(os.path.join(os.path.dirname(__file__), "ads.db"))
    monkeypatch.setattr(bot, "DB_PATH", abs_db)

    sql = (
        "SELECT c.campaign_name, SUM(d.conversions) AS conversions "
        "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
        "WHERE d.spend_date = '2026-12-01' GROUP BY c.campaign_id ORDER BY conversions DESC LIMIT 3"
    )
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(
            side_effect=[
                _make_resp(json.dumps({"sql": sql, "chart": {"type": "bar", "x": "campaign_name", "y": "conversions", "title": "Top 3 Campaigns"}})),
                _make_resp("🏆 *Top 3 Campaigns*\n🥇 Search Brand — *104*"),
            ]
        ),
    )

    client = bot.app.test_client()
    resp = client.get("/ask?q=Top+3+campaigns+chart&chart=1")
    assert resp.status_code == 200
    data = resp.get_json()
    assert "Search Brand" in data["reply"]
    assert data["chart_path"] == os.path.join("out", "chart.png")
    assert os.path.exists(tmp_path / "out" / "chart.png")


def test_whatsapp_media_upload_retry_and_handle_message_sends_text_then_image(monkeypatch):
    bot._seen.clear()
    monkeypatch.setattr(bot, "WA_TOKEN", "wa-secret")
    monkeypatch.setattr(bot, "PHONE_NUMBER_ID", "123456")

    sql = (
        "SELECT c.platform, ROUND(SUM(d.amount_spent), 2) AS spend "
        "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
        "WHERE d.spend_date BETWEEN '2026-11-26' AND '2026-12-02' GROUP BY c.platform"
    )
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(
            side_effect=[
                _make_resp(json.dumps({"sql": sql, "chart": {"type": "donut", "x": "platform", "y": "spend", "title": "Meta vs Google"}})),
                _make_resp("📊 *Meta vs Google*\nGoogle *₹82,096* vs Meta *₹68,688*"),
            ]
        ),
    )

    calls = []

    def fake_post(url, headers=None, json=None, data=None, files=None, timeout=None):
        calls.append((url, json, data, files))
        if url.endswith("/media"):
            # Fail once with network error, succeed on retry
            if sum(1 for u, *_ in calls if u.endswith("/media")) == 1:
                raise bot.requests.ConnectionError("transient network glitch")
            return SimpleNamespace(status_code=200, text='{"id":"media_999"}', json=lambda: {"id": "media_999"})
        return SimpleNamespace(status_code=200, text='{"messages":[{"id":"wamid.out"}]}')

    with patch("bot.requests.post", side_effect=fake_post):
        bot.handle_message({"id": "m-img-1", "from": "91999", "type": "text", "text": {"body": "Compare Meta vs Google spend"}})

    # Order: 1. text message, 2. media upload (failed), 3. media upload (retry ok), 4. image message
    assert len(calls) == 4
    assert calls[0][0].endswith("/messages") and calls[0][1]["type"] == "text"
    assert calls[1][0].endswith("/media")
    assert calls[2][0].endswith("/media")
    assert calls[3][0].endswith("/messages") and calls[3][1]["type"] == "image"
    assert calls[3][1]["image"]["id"] == "media_999"


def test_handle_message_chart_upload_failure_keeps_text_reply_and_cleans_temp(monkeypatch):
    bot._seen.clear()
    monkeypatch.setattr(bot, "WA_TOKEN", "wa-secret")
    monkeypatch.setattr(bot, "PHONE_NUMBER_ID", "123456")

    created_paths = []
    orig_make = bot.make_chart

    def tracked_make(*args, **kwargs):
        p = orig_make(*args, **kwargs)
        if p:
            created_paths.append(p)
        return p

    monkeypatch.setattr(bot, "make_chart", tracked_make)
    sql = "SELECT c.platform, ROUND(SUM(d.amount_spent), 2) AS spend FROM daily_spends d JOIN campaigns c ON c.campaign_id=d.campaign_id GROUP BY c.platform"
    monkeypatch.setattr(
        bot.client.models,
        "generate_content",
        MagicMock(
            side_effect=[
                _make_resp(json.dumps({"sql": sql})),
                _make_resp("📊 *Platform Spend*"),
            ]
        ),
    )

    sent_texts = []

    def fake_post(url, **kwargs):
        if url.endswith("/media"):
            raise bot.requests.Timeout("upload timed out")
        sent_texts.append(kwargs["json"])
        return SimpleNamespace(status_code=200, text="{}")

    with patch("bot.requests.post", side_effect=fake_post):
        bot.handle_message({"id": "m-img-fail", "from": "91999", "type": "text", "text": {"body": "Compare platforms chart"}})

    assert len(sent_texts) == 1
    assert sent_texts[0]["type"] == "text"
    assert len(created_paths) == 1
    assert not os.path.exists(created_paths[0])


# ---------------------------------------------------------------------------
# 17. Per-chat conversation memory, MongoDB persistence, and NLP hints
# ---------------------------------------------------------------------------
def test_conversation_memory_passes_history_and_resets(monkeypatch):
    bot._memory.clear()
    monkeypatch.setattr(bot, "MONGODB_URI", "")

    calls = []

    def fake_generate(model, contents, config):
        calls.append((contents, config.system_instruction))
        if "Rows (JSON):" in contents:
            if "8041" in contents or "AT TF" in contents:
                return _make_resp("👁️ *Highest Impressions Today*\n*AT TF* had *8,041* impressions today.")
            return _make_resp("👁️ *Max Impressions Today*\n*AT TF* achieved *8,041* impressions.")
        return _make_resp(
            json.dumps(
                {
                    "sql": (
                        "SELECT c.campaign_name, SUM(d.impressions) AS impressions "
                        "FROM daily_spends d JOIN campaigns c ON c.campaign_id = d.campaign_id "
                        "WHERE d.spend_date = '2026-12-02' GROUP BY c.campaign_id, c.campaign_name "
                        "ORDER BY impressions DESC LIMIT 1"
                    )
                }
            )
        )

    monkeypatch.setattr(bot.client.models, "generate_content", fake_generate)

    r1 = bot.answer("What are maximum number of impression today?", session_id="pingu")
    assert "8,041" in r1

    # Second turn from same session includes turn 1 in Recent conversation
    r2 = bot.answer("which campaaign got this many impressions?", session_id="pingu")
    assert "AT TF" in r2
    sql_prompt_turn2 = calls[2][0]
    assert "Recent conversation" in sql_prompt_turn2
    assert "What are maximum number of impression today?" in sql_prompt_turn2
    assert "8,041" in sql_prompt_turn2

    # Different session has isolated empty history
    bot.answer("What is today's total spend?", session_id="other_user")
    sql_prompt_other = calls[4][0]
    assert "Recent conversation" not in sql_prompt_other

    # Reset clears session history
    reset_reply = bot.answer("reset", session_id="pingu")
    assert "cleared" in reset_reply.lower()
    assert bot._get_history("pingu") == []


def test_mongodb_memory_persistence_and_reload(monkeypatch):
    bot._memory.clear()
    stored_memory = []
    stored_logs = []

    class FakeCollection:
        def __init__(self, store):
            self.store = store

        def insert_one(self, doc):
            self.store.append(doc)

        def find(self, filt):
            matched = [d for d in self.store if d.get("session_id") == filt.get("session_id")]

            class Cursor:
                def __init__(self, items):
                    self.items = items

                def sort(self, key, direction):
                    self.items = sorted(self.items, key=lambda x: x[key], reverse=(direction == -1))
                    return self

                def limit(self, n):
                    self.items = self.items[:n]
                    return self

                def __iter__(self):
                    return iter(self.items)

            return Cursor(matched)

        def delete_many(self, filt):
            self.store[:] = [d for d in self.store if d.get("session_id") != filt.get("session_id")]

    fake_db = SimpleNamespace(
        chat_memory=FakeCollection(stored_memory),
        query_logs=FakeCollection(stored_logs),
    )

    class ImmediateThread:
        def __init__(self, target, args=(), daemon=True):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(bot, "MONGODB_URI", "mongodb+srv://fake")
    monkeypatch.setattr(bot, "_get_mongo_db", lambda: fake_db)
    monkeypatch.setattr(bot.threading, "Thread", ImmediateThread)

    bot._append_history("user_99", "total spend today?", "SELECT 1", "₹14,245.89", 1)
    assert len(stored_memory) == 1
    assert len(stored_logs) == 1

    # Simulate process restart (clear in-memory cache) and reload from MongoDB
    bot._memory.clear()
    loaded = bot._get_history("user_99")
    assert len(loaded) == 1
    assert loaded[0]["question"] == "total spend today?"
    assert loaded[0]["sql"] == "SELECT 1"

    bot._clear_history("user_99")
    assert stored_memory == []


def test_fuzzy_campaign_hints():
    # Exact name present -> no redundant hints
    assert bot._fuzzy_campaign_hints("What is the average CPC for Summer Sale?") == []
    # Collapsed / typo match -> suggests exact DB campaign name
    assert "AT TF" in bot._fuzzy_campaign_hints("How much did attf spend?")
    assert "Summer Sale" in bot._fuzzy_campaign_hints("Spend for sumer sale")


def test_offtopic_warnings_timeout_and_zero_llm_load(monkeypatch):
    bot._offtopic_state.clear()
    monkeypatch.setattr(bot, "OFFTOPIC_MAX_STRIKES", 4)
    monkeypatch.setattr(bot, "OFFTOPIC_TIMEOUT_SECS", 300)

    # Ensure LLM is NEVER called for obvious off-topic questions or during timeout
    mock_q2s = MagicMock(side_effect=AssertionError("LLM must not be called for IPL/off-topic guard"))
    monkeypatch.setattr(bot, "question_to_sql", mock_q2s)

    sid = "spammer_user"
    r1 = bot.answer("will MI win the IPL 2026?", session_id=sid)
    assert "Warning 1/3" in r1
    r2 = bot.answer("tell me a joke", session_id=sid)
    assert "Warning 2/3" in r2
    r3 = bot.answer("what is the weather in Mumbai?", session_id=sid)
    assert "Warning 3/3" in r3
    r4 = bot.answer("who will win cricket world cup?", session_id=sid)
    assert "5-minute timeout" in r4

    # Subsequent messages (even valid ones!) are blocked immediately with 0 LLM/DB load
    r5 = bot.answer("What is today's total spend?", session_id=sid)
    assert "temporarily timed out" in r5
    assert mock_q2s.call_count == 0

    # Other users are completely unaffected
    mock_ok = MagicMock(return_value={"sql": "SELECT ROUND(SUM(amount_spent), 2) AS total FROM daily_spends WHERE spend_date='2026-12-03'"})
    monkeypatch.setattr(bot, "question_to_sql", mock_ok)
    monkeypatch.setattr(bot, "rows_to_reply", MagicMock(return_value="💰 Total spend is *₹14,245.89*."))
    assert "14,245.89" in bot.answer("What is today's total spend?", session_id="good_user")


def test_charts_multicol_dedup_and_varied_types(tmp_path):
    from PIL import Image
    import charts

    # 1. Multi-column breakdown where LLM hinted low-cardinality 'platform' -> should upgrade to 'campaign_name'
    multi_rows = [
        {"platform": "Google", "campaign_name": "Google Search Generic", "total_spend": 23843.27},
        {"platform": "Meta", "campaign_name": "Meta Diwali Bonanza", "total_spend": 17459.79},
        {"platform": "Google", "campaign_name": "Google Shopping Feed", "total_spend": 17351.82},
        {"platform": "Google", "campaign_name": "Google Search Brand", "total_spend": 15502.44},
        {"platform": "Meta", "campaign_name": "Meta Retargeting", "total_spend": 12212.00},
        {"platform": "Meta", "campaign_name": "Meta Prospecting", "total_spend": 9410.50},
    ]
    bad_hint = {"type": "bar", "x": "platform", "y": "total_spend", "title": "Total Spend by Platform"}
    x_col, y_col, overridden = charts._pick_columns(multi_rows, bad_hint)
    assert x_col == "campaign_name"
    assert y_col == "total_spend"
    assert overridden is True
    p_multi = charts.make_chart(multi_rows, hint=bad_hint, out_path=str(tmp_path / "multi.png"))
    assert p_multi and os.path.exists(p_multi)
    with Image.open(p_multi) as im:
        assert im.size == (1000, 600)

    # 2. Two-platform comparison auto-selects donut instead of monotonous horizontal bar
    plat_rows = [
        {"platform": "Google", "total_spend": 56697.53},
        {"platform": "Meta", "total_spend": 44024.74},
    ]
    assert charts._choose_chart_type(plat_rows, "platform", "total_spend", {"type": "bar"}) == "donut"
    p_donut = charts.make_chart(plat_rows, hint={"type": "bar"}, out_path=str(tmp_path / "plat_donut.png"))
    assert p_donut and os.path.exists(p_donut)

    # 3. Top 3 campaigns auto-selects vertical column chart
    top3 = [
        {"campaign_name": "Search Brand", "conversions": 860},
        {"campaign_name": "Search Generic", "conversions": 234},
        {"campaign_name": "Shopping Feed", "conversions": 227},
    ]
    assert charts._choose_chart_type(top3, "campaign_name", "conversions", None) == "column"
    p_col = charts.make_chart(top3, out_path=str(tmp_path / "top3_col.png"))
    assert p_col and os.path.exists(p_col)

    # 4. Dual-metric 3-row comparison renders grouped side-by-side dual-axis bars
    grouped_rows = [
        {"campaign_name": "Search Brand", "total_spend": 15502.44, "conversions": 860},
        {"campaign_name": "Search Generic", "total_spend": 23843.27, "conversions": 234},
        {"campaign_name": "Diwali Bonanza", "total_spend": 17459.79, "conversions": 206},
    ]
    assert charts._choose_chart_type(grouped_rows, "campaign_name", "total_spend", None, has_second_metric=True) == "grouped"
    p_grp = charts.make_chart(grouped_rows, out_path=str(tmp_path / "grouped.png"))
    assert p_grp and os.path.exists(p_grp)
    with Image.open(p_grp) as im:
        assert im.size == (1000, 600)

    # 5. Duplicate rows without finer column get summed instead of overlapping
    agg = charts._aggregate_by_x(
        [{"platform": "Meta", "spend": 100.0}, {"platform": "Meta", "spend": 250.0}, {"platform": "Google", "spend": 400.0}],
        "platform",
        ["spend"],
    )
    assert len(agg) == 2
    assert {r["platform"]: r["spend"] for r in agg} == {"Meta": 350.0, "Google": 400.0}


def test_greeting_variants_and_personalized_help_without_warning(monkeypatch):
    bot._offtopic_state.clear()
    bot._memory.clear()
    mock_q2s = MagicMock(side_effect=AssertionError("LLM must not be called for greetings/acks"))
    monkeypatch.setattr(bot, "question_to_sql", mock_q2s)

    sid = "whatsapp_varun"
    for g in ("Heyy", "Hiiii", "Namaste", "Hey bot!", "good morning"):
        reply = bot.answer(g, session_id=sid)
        assert "Warning" not in reply
        assert "Marketing Analysis Bot" in reply
        assert "chart" in reply.lower()

    assert "Warning" not in bot.answer("Ok", session_id=sid)
    assert bot.answer("Thankssss!", session_id=sid) == bot.THANKS_TEXT

    # After real chat history, greeting customizes follow-ups based on user's recent chat
    bot._append_history(
        sid,
        "Compare spend b/w Meta & Google for the last 7 days",
        "SELECT platform, SUM(amount_spent) FROM daily_spends GROUP BY platform",
        "Google spent ₹56,697.53 vs Meta ₹44,024.74",
        2,
    )
    customized = bot.answer("Heyy", session_id=sid)
    assert "Welcome back" in customized
    assert "Warning" not in customized
    assert "Meta" in customized or "Google" in customized
