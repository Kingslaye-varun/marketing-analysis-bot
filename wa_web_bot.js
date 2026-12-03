/**
 * Temporary WhatsApp Web bridge using whatsapp-web.js.
 * Links a personal WhatsApp number (QR scan) and forwards text messages
 * to the local Flask bot at BOT_ASK_URL (default http://127.0.0.1:5000/ask).
 *
 * Usage:
 *   Terminal 1: python bot.py
 *   Terminal 2: node wa_web_bot.js
 */
const fs = require("fs");
const path = require("path");
const qrcode = require("qrcode-terminal");
const { Client, LocalAuth, MessageMedia } = require("whatsapp-web.js");

const BOT_ASK_URL = process.env.BOT_ASK_URL || "http://127.0.0.1:5000/ask";

function loadDotEnv() {
  try {
    if (!fs.existsSync(".env")) return;
    for (const line of fs.readFileSync(".env", "utf8").split(/\r?\n/)) {
      const s = line.trim();
      if (!s || s.startsWith("#") || !s.includes("=")) continue;
      const idx = s.indexOf("=");
      const k = s.slice(0, idx).trim();
      const v = s.slice(idx + 1).trim().replace(/^["']|["']$/g, "");
      if (k && !(k in process.env)) {
        process.env[k] = v;
      }
    }
  } catch (_) {}
}
loadDotEnv();

const SELF_ONLY = (process.env.WA_SELF_ONLY || "").toLowerCase() === "true";
const RAW_ALLOWED = (process.env.WA_ALLOWED_NUMBERS || "").trim();
const ALLOW_ALL = RAW_ALLOWED === "*";
const ALLOWED_DIGITS = RAW_ALLOWED.split(",")
  .map((s) => s.replace(/\D/g, ""))
  .filter(Boolean);

function matchesAllowed(digits) {
  if (ALLOW_ALL) return true;
  if (!digits) return false;
  return ALLOWED_DIGITS.some(
    (a) => digits === a || (digits.length >= 10 && a.length >= 10 && digits.slice(-10) === a.slice(-10))
  );
}

let acceptingMessages = false;

async function resolvePhoneDigits(jid) {
  if (!jid) return "";
  if (jid.endsWith("@c.us")) {
    return jid.split("@")[0].replace(/\D/g, "");
  }
  try {
    const res = await client.getContactLidAndPhone([jid]);
    const pn = res && res[0] && res[0].pn ? String(res[0].pn) : "";
    if (pn) return pn.split("@")[0].replace(/\D/g, "");
  } catch (_) {}
  try {
    const contact = await client.getContactById(jid);
    if (contact && contact.number) return String(contact.number).replace(/\D/g, "");
  } catch (_) {}
  return String(jid).split("@")[0].replace(/\D/g, "");
}

function findBrowser() {
  const candidates = [
    process.env.CHROME_PATH,
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  ].filter(Boolean);
  return candidates.find((p) => fs.existsSync(p));
}

const executablePath = findBrowser();
const client = new Client({
  authStrategy: new LocalAuth({ dataPath: ".wwebjs_auth" }),
  puppeteer: {
    headless: true,
    ...(executablePath ? { executablePath } : {}),
    args: ["--no-sandbox", "--disable-setuid-sandbox"],
  },
});

const seenIds = new Set();
const recentBotReplies = new Map(); // body -> timestamp to avoid self-chat loops

function rememberBotReply(text) {
  const now = Date.now();
  recentBotReplies.set(text, now);
  for (const [k, ts] of recentBotReplies) {
    if (now - ts > 60_000) recentBotReplies.delete(k);
  }
}

async function askBot(question, sessionId) {
  const url = new URL(BOT_ASK_URL);
  url.searchParams.set("q", question);
  url.searchParams.set("chart", "1");
  if (sessionId) {
    url.searchParams.set("session", sessionId);
  }
  const res = await fetch(url, { signal: AbortSignal.timeout(90_000) });
  if (!res.ok) {
    throw new Error(`Flask /ask returned HTTP ${res.status}`);
  }
  const data = await res.json();
  return {
    reply: data.reply || "Sorry, I couldn't generate a reply.",
    chartPath: data.chart_path || null,
  };
}

async function sendReply(target, body) {
  rememberBotReply(body);
  await client.sendMessage(target, body);
}

client.on("qr", (qr) => {
  console.log("\nScan this QR code in WhatsApp -> Linked Devices:");
  qrcode.generate(qr, { small: true });
});

client.on("authenticated", () => {
  console.log("WhatsApp Web authenticated (session saved in .wwebjs_auth).");
});

client.on("auth_failure", (msg) => {
  console.error("WhatsApp Web auth failure:", msg);
});

client.on("ready", () => {
  const me = client.info && client.info.wid ? client.info.wid.user : "unknown";
  console.log(`WhatsApp Web bot ready! Linked number: +${me}`);
  const modeLabel = SELF_ONLY
    ? "Self-chat ONLY"
    : ALLOW_ALL
      ? "All private DMs"
      : `Allowlist ONLY (+${ALLOWED_DIGITS.join(", +")})`;
  console.log(`Forwarding messages to ${BOT_ASK_URL} | Mode: ${modeLabel} (other chats ignored)`);
  // Short warmup window skips cached messages replayed right at startup
  setTimeout(() => {
    acceptingMessages = true;
    console.log("Listening for live WhatsApp messages...");
  }, 3000);
});

client.on("message_create", async (msg) => {
  try {
    const id = msg.id && msg.id._serialized;
    if (!id || seenIds.has(id)) return;
    seenIds.add(id);
    if (seenIds.size > 2000) {
      const first = seenIds.values().next().value;
      seenIds.delete(first);
    }

    if (!acceptingMessages) {
      return;
    }

    // Ignore status broadcasts and group chats
    if (
      msg.isStatus ||
      msg.from === "status@broadcast" ||
      msg.to === "status@broadcast" ||
      (msg.from && msg.from.endsWith("@g.us")) ||
      (msg.to && msg.to.endsWith("@g.us"))
    ) {
      return;
    }

    const myWid = client.info && client.info.wid ? client.info.wid._serialized : "";
    const myDigits = client.info && client.info.wid ? String(client.info.wid.user || "").replace(/\D/g, "") : "";
    const toDigits = msg.fromMe ? await resolvePhoneDigits(msg.to) : "";
    const isSelfChat = Boolean(
      (myWid && msg.from === myWid && msg.to === myWid) ||
      (msg.from && msg.to && msg.from === msg.to) ||
      (myDigits && toDigits && toDigits === myDigits)
    );

    if (msg.fromMe) {
      // Only process self-chat ("Message Yourself"); never auto-reply to outgoing DMs to others
      if (!isSelfChat) return;
      if (recentBotReplies.has(msg.body)) return;
    } else if (SELF_ONLY) {
      return;
    }

    const target = msg.fromMe ? msg.to : msg.from;
    const senderDigits = msg.fromMe ? (toDigits || myDigits) : await resolvePhoneDigits(target);
    if (!matchesAllowed(senderDigits)) {
      console.log(`[WA ignored] unauthorized sender=${target} digits=${senderDigits}`);
      return;
    }

    if (msg.type !== "chat") {
      await sendReply(target, "Please send your question as text. Type *help* for examples.");
      return;
    }

    const text = (msg.body || "").trim();
    if (!text) return;

    console.log(`[WA->Bot] from=${msg.from} q=${JSON.stringify(text)}`);
    let reply;
    let chartPath = null;
    try {
      const result = await askBot(text, target);
      reply = result.reply;
      chartPath = result.chartPath;
    } catch (err) {
      console.error("Failed calling Flask /ask:", err.message);
      reply = "Bot backend is not reachable right now. Please make sure `python bot.py` is running.";
    }

    await sendReply(target, reply);
    console.log(`[Bot->WA] to=${target} (${reply.length} chars)`);

    if (chartPath && fs.existsSync(chartPath)) {
      try {
        const caption = "📊 Marketing Analysis Bot Chart";
        rememberBotReply(caption);
        const media = MessageMedia.fromFilePath(path.resolve(chartPath));
        await client.sendMessage(target, media, { caption });
        console.log(`[Bot->WA] sent chart to=${target}`);
      } catch (err) {
        console.warn("Chart send failed:", err.message);
      }
    }
  } catch (err) {
    console.error("Error handling WhatsApp message:", err);
  }
});

client.initialize();
