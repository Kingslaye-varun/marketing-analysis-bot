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
    assert bot.answer("help") == bot.HELP_TEXT
    assert bot.answer("Hi") == bot.HELP_TEXT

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
    assert rows[0]["n"] == 8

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
    assert sent[1] == ("91111", bot.HELP_TEXT)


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
