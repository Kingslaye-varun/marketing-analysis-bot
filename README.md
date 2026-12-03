# WhatsApp Ads Analytics Bot

Ask natural-language questions about advertising spend in WhatsApp (for example, *"Which campaign spent the most this week?"*). The bot translates your question into a read-only SQLite `SELECT` query using an LLM fallback chain (Google Gemini → Groq → local Ollama), executes it safely against `ads.db`, formats the answer in Indian Rupees (`₹`), and replies via the Meta WhatsApp Cloud API.

## Architecture

```
WhatsApp User
   │  text message
   ▼
Meta WhatsApp Cloud API ──► POST /webhook (Flask via ngrok)
                               │
                               ├─► 1. NL → SQL (JSON: {"sql"} or {"clarify"})
                               │      Fallback chain: gemini → groq → ollama
                               │      (4 retries w/ exponential backoff per provider)
                               │
                               ├─► 2. SQL Guard (validate_sql + sqlite3 mode=ro)
                               │      Queries ads.db (campaigns, ad_sets, daily_spends)
                               │
                               └─► 3. Rows → WhatsApp Reply (INR formatting)
                                      Fallback chain: gemini → groq → ollama
WhatsApp User ◄── Graph API /{PHONE_NUMBER_ID}/messages ◄─┘
```

## Features
- **Natural-language to SQL** over Meta & Google Ads campaign data (daily spend, impressions, clicks, conversions, CPC, CTR, CPA, rankings, platform comparisons).
- **Multi-provider LLM fallback chain (`LLM_PROVIDER_ORDER`)** supporting Google Gemini, Groq, and local Ollama with 4-attempt exponential backoff (`1.5s`, `3s`, `6s`), `Retry-After` support on HTTP 429/5xx, and automatic skip for unconfigured providers.
- **Read-only SQL guard**: enforces single `SELECT`/`WITH` statements, blocks DDL/DML keywords, and opens SQLite in `mode=ro`.
- **Resilient WhatsApp webhook**: responds `200 OK` immediately, deduplicates retried webhook message IDs, handles non-text messages politely, and catches send failures without crashing worker threads.
- **Local testing endpoints**: `GET /` health check and `GET /ask?q=...` for testing without WhatsApp.

## Requirements
- Python 3.10+ (tested on Python 3.12)
- Dependencies in `requirements.txt`: `flask`, `requests`, `google-genai`, `python-dotenv`
- `pytest` (for running the automated test suite)
- At least one LLM backend:
  - Google Gemini API key (Google AI Studio)
  - Groq API key (Groq Console)
  - Local [Ollama](https://ollama.com/) server (optional local fallback)
- A Meta Developer app with WhatsApp Cloud API enabled + `ngrok` (for live WhatsApp messages)

## 1. Installation & Database Setup

Windows PowerShell:
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python init_db.py      # builds ads.db from schema.sql + seed.sql
python check_db.py     # verifies integrity and README spot-check totals
```

macOS / Linux:
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python gen_seed.py     # optional: regenerates deterministic seed.sql (2026-06-01 -> 2026-12-03)
python init_db.py      # builds ads.db and mirrors to MongoDB Atlas if configured
python check_db.py     # verifies integrity and README spot-check totals
```

- `gen_seed.py` uses `random.seed(42)` and a fixed end date (`2026-12-03`) so `seed.sql` and all documented figures remain deterministic. Re-run `python gen_seed.py` followed by `python init_db.py` only if you want to regenerate `seed.sql`.

## 2. LLM Providers & Environment Configuration

Copy `.env.example` to `.env` and fill in your credentials:
```powershell
Copy-Item .env.example .env
```

### Fallback Chain (`LLM_PROVIDER_ORDER`)
By default, `LLM_PROVIDER_ORDER=gemini,groq,ollama`. For every LLM step (`question_to_sql` and `rows_to_reply`):
1. Providers are tried in the configured comma-separated order.
2. Unconfigured providers (missing `GEMINI_API_KEY` or `GROQ_API_KEY`) are skipped without crashing.
3. Each provider retries up to 4 times with exponential backoff (`1.5s`, `3s`, `6s`; Groq honors `Retry-After` headers capped at `8s`). For Gemini, if `GEMINI_FALLBACK_MODEL` is set, it also tries the fallback model before moving to the next provider.
4. Only if **all** configured providers fail after retries does the bot reply: *"The AI service is busy right now. Please try again in a few seconds."*
5. Set `LLM_PROVIDER=gemini`, `groq`, or `ollama` if you want to force a single provider instead of using the chain.

### Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `LLM_PROVIDER_ORDER` | No | `gemini,groq,ollama` | Comma-separated fallback order |
| `LLM_PROVIDER` | No | *(unset)* | Optional override to force one provider (`gemini`, `groq`, `ollama`) |
| `GEMINI_API_KEY` | For Gemini | *(unset)* | API key from [Google AI Studio](https://aistudio.google.com/apikey) |
| `GEMINI_MODEL` | No | `gemini-2.5-flash` | Primary Gemini model |
| `GEMINI_FALLBACK_MODEL` | No | *(unset)* | Optional secondary Gemini model (e.g. `gemini-3.5-flash-lite`) |
| `GROQ_API_KEY` | For Groq | *(unset)* | API key from [Groq Console](https://console.groq.com/keys) |
| `GROQ_MODEL` | No | `llama-3.3-70b-versatile` | Groq chat completions model |
| `OLLAMA_URL` | No | `http://localhost:11434/api/chat` | Local Ollama chat endpoint |
| `OLLAMA_MODEL` | No | `qwen2.5:7b` | Local Ollama model name |
| `WHATSAPP_TOKEN` | For WhatsApp | *(unset)* | Meta Graph API bearer token |
| `PHONE_NUMBER_ID` | For WhatsApp | *(unset)* | WhatsApp Business Phone Number ID (not the phone digits) |
| `VERIFY_TOKEN` | For WhatsApp | `my_verify_token` | Custom string matching Meta webhook verification |
| `GRAPH_VERSION` | No | `v21.0` | Meta Graph API version |
| `DB_PATH` | No | `ads.db` | Path to SQLite database (defaults to `meta_ads.db` when Meta Ads keys are set) |
| `META_AD_ACCOUNT_ID` | No | *(unset)* | Meta Ad Account ID for live Marketing API sync into `meta_ads.db` |
| `META_ACCESS_TOKEN` | No | *(unset)* | Meta Marketing API access token (`ads_read`) |
| `META_SYNC_TTL` | No | `900` | Seconds between automatic Meta Ads refreshes |
| `MONGODB_URI` | No | *(unset)* | MongoDB Atlas URI for persistent per-chat context & logs (auto-loaded from `atlas-credentials.env` if present) |
| `MONGODB_DB` | No | `marketing_analysis_bot` | MongoDB database name |
| `TODAY_OVERRIDE` | No | *(unset)* | Optional `YYYY-MM-DD` pin for "today" (e.g. `2026-12-03`) |
| `PORT` | No | `5000` | Flask HTTP port |

## 3. Meta WhatsApp Cloud API Setup

1. Go to [Meta for Developers](https://developers.facebook.com) → **My Apps → Create App** → select **Business**.
2. Add the **WhatsApp** product (**Set up**). Meta provisions a test WhatsApp Business Account and test phone number.
3. Open **WhatsApp → API Setup**:
   - Copy the **Temporary access token** (valid 24h) into `WHATSAPP_TOKEN` (or generate a permanent System User token under **Business Settings → Users → System users** with `whatsapp_business_messaging` and `whatsapp_business_management`).
   - Copy the **Phone number ID** into `PHONE_NUMBER_ID`.
   - Under **To**, add your personal WhatsApp number (including country code, e.g. `+91...`) and verify it via the OTP sent to your WhatsApp.
4. Start the Flask server and ngrok (next section), then go to **WhatsApp → Configuration → Webhook → Edit**:
   - **Callback URL**: `https://<your-ngrok-domain>/webhook`
   - **Verify token**: same value as `VERIFY_TOKEN` in `.env`
   - Click **Verify and save**.
5. Under **Webhook fields**, click **Manage** and **Subscribe** to `messages`.

### WhatsApp Troubleshooting
- **Error `131030` (Recipient phone number not in allowed list)**: Add the recipient number (with country code) under **WhatsApp → API Setup → To** and verify it with the OTP. Test numbers can message up to 5 verified numbers.
- **Error `131037` (Display name / certificate approval)**: Ensure you are using an approved business phone number display name or Meta's provisioned test number, and that registration/certificate steps in WhatsApp Manager are complete.
- **Errors `401` / `190` (Expired token)**: Temporary tokens expire after 24 hours; copy a new token from **API Setup** or switch to a permanent System User token.
- **Reply not delivered after 24 hours**: Meta's 24-hour customer-service window closed; send a new message from your phone to the bot first.
- **Shared `+1 555` test number not firing inbound webhooks**: Meta's shared sandbox test number often drops inbound user messages even when the dashboard **Test** button works. Register your own phone number under **API Setup → Add phone number** for reliable inbound webhook delivery.
- **Webhook verification fails**: Confirm `VERIFY_TOKEN` matches `.env`, `python bot.py` was restarted after editing `.env`, and the Callback URL ends with `/webhook`.

## 4. Running, Local Testing & Automated Tests

Start the bot and expose it over HTTPS:
```powershell
python bot.py                  # terminal 1 (listens on port 5000)
ngrok http 5000                # terminal 2 (copy the https forwarding URL)
```

Test locally without WhatsApp using `/ask` (pass `&chart=1` to also save `./out/chart.png`):
```powershell
curl.exe -G http://localhost:5000/ask --data-urlencode "q=What is today's total spend?"
curl.exe -G "http://localhost:5000/ask?chart=1" --data-urlencode "q=Show spend trend for last 14 days"
```

### Temporary WhatsApp Web Bridge (`whatsapp-web.js`)
If Meta Cloud API display-name approval (`#131037`) is pending, you can temporarily link your own WhatsApp number using `whatsapp-web.js`:
```powershell
# Terminal 1: start the Flask backend
python bot.py

# Terminal 2: install once and start the WhatsApp Web bridge
$env:PUPPETEER_SKIP_DOWNLOAD='true'; npm install
node wa_web_bot.js
```
Scan the terminal QR code in WhatsApp (**Linked Devices → Link a device**). By default (`WA_ALLOWED_NUMBERS` in `.env`), the bridge ignores old synced messages on startup, ignores groups/status updates, and **only replies to your allowlisted number(s)**. Add comma-separated numbers to `WA_ALLOWED_NUMBERS` (or set `WA_SELF_ONLY=true` for self-chat only).

Run database audit and automated tests:
```powershell
python check_db.py
pytest -v
```

## 5. Replies and Charts (Marketing Analysis Bot)
The bot uses the **Marketing Analysis Bot** persona for engaging, WhatsApp-friendly replies and automatic visual charts:
- **Structured replies**: opens with a topic emoji headline (`💰`, `🏆`, `📊`, `🎯`, `🖱️`), highlights key INR metrics in `*bold*` (`₹1,54,665`), uses `🥇🥈🥉` for rankings, includes a data-backed `💡 Insight:` line, and closes with an _italic_ follow-up suggestion.
- **Automatic charts (`charts.py`)**: renders clean `1000×600` PNG graphs (headless `matplotlib` `Agg` backend) for rankings, comparisons, and time-series trends (`>= 2` rows), or whenever your message includes `chart`, `graph`, `plot`, `visual`, or `trend`. Single-metric answers stay text-only.
- **Delivery order**: sends the text answer first, then uploads (`POST /{PHONE_NUMBER_ID}/media`) and sends the PNG (`type: image`). Chart failures never block the text reply.

Sample reply format:
```text
🏆 *Top 3 Campaigns by Conversions (Yesterday)*
🥇 Search Brand — *104* conversions
🥈 Diwali Bonanza — *64* conversions
🥉 Shopping Feed — *63* conversions
💡 Insight: Search Brand drove *45%* of the top-3 conversions, 40 ahead of Diwali Bonanza.
_Want to see a spend vs conversions chart for these campaigns?_
```
*(Screenshots of live WhatsApp replies and charts will be placed in `/screenshots`.)*

## 6. Example Queries & Expected Outputs
Values below are verified against `ads.db` with `TODAY_OVERRIDE=2026-12-03` (exact LLM wording may vary slightly):

| Query | Expected reply | Chart |
|---|---|---|
| `What is today's total spend?` | Today's total spend is `₹14,245.89` across 10 active campaigns. | None (single value) |
| `Which campaign spent the most this week?` | *Search Generic* – `₹12,733.74` (Mon 30 Nov – 3 Dec 2026). | Bar chart (if multi-row) |
| `Show me the top 3 campaigns by conversions yesterday` | 🥇 Search Brand – 94 · 🥈 Shopping Feed – 28 · 🥉 Diwali Bonanza – 25 | Horizontal bar chart |
| `What is the average CPC for Summer Sale?` | Average CPC for Summer Sale is `₹5.27`. | None (single value) |
| `Compare spend between Meta and Google for the last 7 days` | Google `₹56,697.53` vs Meta `₹44,024.74` (29% ahead). | Donut / comparison chart |
| `How much did we spend on Search Generic in July?` | `₹1,03,037.75` | None (single value) |
| `Show spend trend for last 14 days` | Daily spend summary across 14 days with peak/low insight. | Line chart with markers |
| `Compare Meta vs Google spend last 7 days chart` | Platform comparison with difference & share insight. | Donut chart |
| `Top 5 campaigns by conversions this month` | Top 5 ranked with 🥇🥈🥉 and conversion counts. | Horizontal bar chart |
| `asdf blah` | `I didn't understand that. Could you rephrase? Type *help* to see example questions.` | None |

## 7. Security Notes
- `validate_sql()` rejects empty/non-string queries, multiple statements (`;`), queries not starting with `SELECT` or `WITH`, and DDL/DML/extension keywords (`INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `REPLACE`, `ATTACH`, `DETACH`, `PRAGMA`, `VACUUM`, `REINDEX`, `TRUNCATE`, `LOAD_EXTENSION`).
- `run_sql()` connects to SQLite in strict read-only URI mode (`file:ads.db?mode=ro`) and caps fetched rows at 100.
- API keys (`GEMINI_API_KEY`, `GROQ_API_KEY`, `WHATSAPP_TOKEN`) are redacted from logs via `_sanitize_text()`.

## 8. Project Structure

| File | Purpose |
|---|---|
| `bot.py` | Flask app, `/webhook` & `/ask` routes, Marketing Analysis Bot prompts, LLM fallback chain, SQL guard, WhatsApp sender |
| `charts.py` | Headless `matplotlib` (`Agg`) PNG chart generator (line, bar, column, grouped, donut) |
| `sync_meta_ads.py` | Syncs live Meta Marketing API campaigns, ad sets, and insights into `meta_ads.db` |
| `wa_web_bot.js` | Temporary `whatsapp-web.js` bridge supporting text replies and chart images |
| `schema.sql` | SQLite schema (`campaigns`, `ad_sets`, `daily_spends`) |
| `gen_seed.py` | Deterministic seed generator (`random.seed(42)`, `2026-06-01` → `2026-12-03`) |
| `seed.sql` | Generated deterministic SQLite seed data |
| `init_db.py` | Rebuilds `ads.db` from `schema.sql` + `seed.sql` |
| `check_db.py` | Integrity and README spot-check audit script for `ads.db` |
| `test_bot.py` | `pytest` unit/integration suite (mocked LLM & Meta HTTP calls) |
| `.env.example` | Environment variable template (no real secrets) |
| `.gitignore` | Excludes `.env`, virtualenvs, caches, and logs |
| `requirements.txt` | Python dependencies |

## 9. Limitations
- In-memory `_seen` set for webhook deduplication resets when `bot.py` restarts (per-chat conversation memory persists in MongoDB Atlas when `MONGODB_URI` is configured).
- Uses Flask's built-in development server (use a WSGI server like Gunicorn/Waitress for production).
- Seeded dataset covers `2026-06-01` through `2026-12-03`; set `TODAY_OVERRIDE=2026-12-03` when testing relative phrases (`today`, `yesterday`, `this week`) on later dates.
