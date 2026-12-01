# NORD SMS - Telegram Registration Bot (Render service #3)
# Env (required): BOT_TOKEN, FIREBASE_DB_URL, FIREBASE_SECRET, FIREBASE_PATH  (same Firebase values as the Admin/User services)
# Env (optional): LOGIN_URL (default https://nord-sms.onrender.com/login), OWNER_USERNAME (default NordSms_Owner),
#                 SITE_NAME (default NORD SMS), MAX_ACCOUNTS_PER_TG (default 1, 0 = unlimited), GMAIL_ONLY (set 1 to accept only @gmail.com)
#                 FORCE_JOIN_CHANNELS (comma-separated @usernames or numeric channel IDs),
#                 FORCE_JOIN_LINKS (optional comma-separated invite links in the same order)
# Run with ONE worker: gunicorn Bot:app --workers 1 --threads 4
import os, re, json, time, secrets, hashlib, threading, html, logging
import requests
from flask import Flask
from werkzeug.security import generate_password_hash
from google.oauth2 import service_account
from google.auth.transport.requests import Request as GReq

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("nordbot")
app = Flask(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise RuntimeError("Set BOT_TOKEN.")
DB_URL, DB_SECRET = os.getenv("FIREBASE_DB_URL", "").rstrip("/"), os.getenv("FIREBASE_SECRET", "")
DB_PATH = os.getenv("FIREBASE_PATH", "nordsms").strip("/")
LOGIN_URL = os.getenv("LOGIN_URL", "https://nord-sms.onrender.com/login")
OWNER = os.getenv("OWNER_USERNAME", "NordSms_Owner").lstrip("@")
SITE = os.getenv("SITE_NAME", "NORD SMS")
MAX_PER_TG = int(os.getenv("MAX_ACCOUNTS_PER_TG", "1"))
GMAIL_ONLY = os.getenv("GMAIL_ONLY", "0") == "1"

# Force Join configuration (configured entirely through Render Environment Variables).
# Example: FORCE_JOIN_CHANNELS=@channel_one,@channel_two
# Private channels need matching invite URLs in FORCE_JOIN_LINKS.
FORCE_JOIN_CHANNELS = [x.strip() for x in os.getenv("FORCE_JOIN_CHANNELS", "").split(",") if x.strip()]
FORCE_JOIN_LINKS = [x.strip() for x in os.getenv("FORCE_JOIN_LINKS", "").split(",") if x.strip()]
API = "https://api.telegram.org/bot%s/" % BOT_TOKEN
OWNER_URL = "https://t.me/" + OWNER
STATE_TTL = 900  # seconds a half-finished registration is kept

_tok = {"v": None, "exp": 0}
_tl = threading.Lock()


# ---------------------------------------------------------------- firebase (same logic as Admin.py)
def token():
    with _tl:
        if _tok["v"] and time.time() < _tok["exp"] - 120:
            return _tok["v"]
        if not DB_SECRET:
            raise RuntimeError("FIREBASE_SECRET is missing.")
        sc = ["https://www.googleapis.com/auth/firebase.database", "https://www.googleapis.com/auth/userinfo.email"]
        if DB_SECRET.lstrip().startswith("{"):
            info = json.loads(DB_SECRET)
            if info.get("private_key"):
                info["private_key"] = info["private_key"].replace("\\n", "\n")
            c = service_account.Credentials.from_service_account_info(info, scopes=sc)
        else:
            c = service_account.Credentials.from_service_account_file(DB_SECRET, scopes=sc)
        c.refresh(GReq())
        _tok["v"] = c.token
        _tok["exp"] = c.expiry.replace(tzinfo=__import__("datetime").timezone.utc).timestamp() if c.expiry else time.time() + 3000
        return _tok["v"]


def _url(path):
    if not DB_URL:
        raise RuntimeError("FIREBASE_DB_URL is missing.")
    return DB_URL + "/" + "/".join(x for x in (DB_PATH, path.strip("/")) if x) + ".json"


def db(path="", method="GET", value=None, params=None):
    q = {"access_token": token()}
    q.update(params or {})
    r = requests.request(method, _url(path), params=q, json=value, timeout=25)
    if not r.ok:
        log.error("Firebase %s %s -> %s %s", method, path, r.status_code, r.text[:300])
    r.raise_for_status()
    return r.json() if r.content else None


def get(path, default=None, params=None):
    v = db(path, "GET", None, params)
    return default if v is None else v


def put(path, v): return db(path, "PUT", v)


def create_if_absent(path, value):
    """Write only if the location is empty (atomic). Returns False when something is already there."""
    r = requests.get(_url(path), params={"access_token": token()}, headers={"X-Firebase-ETag": "true"}, timeout=25)
    r.raise_for_status()
    if r.json() is not None:
        return False
    w = requests.put(_url(path), params={"access_token": token()}, json=value, headers={"if-match": r.headers.get("ETag", "")}, timeout=25)
    if w.status_code == 412:
        return False
    w.raise_for_status()
    return True


def e(x): return html.escape("" if x is None else str(x), quote=True)
def safe(s): return re.sub(r"[.$#\[\]/]", "_", str(s))
def sha(s): return hashlib.sha256(s.encode()).hexdigest()
def flag(v): return str(v).strip().lower() in ("1", "true", "yes", "on")


def email_taken(em):
    idx = get("email_index/" + safe(em))
    if idx:
        u = get("users/" + safe(idx))
        if isinstance(u, dict) and str(u.get("email", "")).lower() == em:
            return True
    for v in (get("users", {}) or {}).values():
        if isinstance(v, dict) and str(v.get("email", "")).lower() == em:
            return True
    return False


# ---------------------------------------------------------------- telegram helpers
def tg(method, **p):
    try:
        j = requests.post(API + method, json=p, timeout=30).json()
        if not j.get("ok"):
            log.warning("Telegram %s failed: %s", method, str(j)[:200])
        return j
    except Exception:
        log.exception("Telegram %s error", method)
        return {}


def send(chat, text, markup=None):
    p = dict(chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True)
    if markup:
        p["reply_markup"] = markup
    return tg("sendMessage", **p)


def kb(*rows): return {"inline_keyboard": [list(r) for r in rows]}
def cb(t, d): return {"text": t, "callback_data": d}
def link(t, u): return {"text": t, "url": u}


def force_join_enabled():
    return bool(FORCE_JOIN_CHANNELS)


def force_join_keyboard():
    rows = []
    for i, channel in enumerate(FORCE_JOIN_CHANNELS):
        invite = FORCE_JOIN_LINKS[i] if i < len(FORCE_JOIN_LINKS) else ""
        if not invite and channel.startswith("@"):
            invite = "https://t.me/" + channel.lstrip("@")
        if invite:
            label = channel.lstrip("@") if channel.startswith("@") else "Channel %s" % (i + 1)
            rows.append([link("📢 Join " + label, invite)])
        else:
            log.error("No FORCE_JOIN_LINKS entry configured for private channel %s", channel)
    rows.append([cb("✅ Verify Membership", "verify_join")])
    return {"inline_keyboard": rows}


def force_join_check(user_id):
    """Return True only when the user belongs to every configured channel."""
    if not force_join_enabled():
        return True
    for channel in FORCE_JOIN_CHANNELS:
        result = tg("getChatMember", chat_id=channel, user_id=user_id)
        if not result.get("ok"):
            log.error("Force Join check failed for %s: %s", channel, str(result)[:300])
            return False
        member = result.get("result") or {}
        status = member.get("status")
        if status in ("creator", "administrator", "member"):
            continue
        if status == "restricted" and member.get("is_member") is True:
            continue
        return False
    return True


def send_force_join(chat):
    names = "\n".join("• " + e(ch.lstrip("@")) for ch in FORCE_JOIN_CHANNELS)
    message = (
        "🔒 <b>JOIN REQUIRED CHANNELS</b>\n%s\n"
        "To use %s, please join all required channel(s) below.\n\n"
        "%s\n\n"
        "After joining, tap <b>Verify Membership</b>."
    ) % (LINE, e(SITE), names)
    send(chat, message, force_join_keyboard())


MENU_KB = kb([cb("➕ Create Account", "reg")], [link("🔐 Login Panel", LOGIN_URL), link("💬 Contact Admin", OWNER_URL)])
CANCEL_KB = kb([cb("❌ Cancel", "cancel")])
LINE = "━━━━━━━━━━━━━━━━━━"

# ---------------------------------------------------------------- messages
def welcome():
    return ("✨ <b>Welcome to %s</b> ✨\n%s\n🚀 <i>Premium SMS access, one tap away.</i>\n\n"
            "Create your account in <b>under a minute</b> - no forms, no hassle.\n\n👇 <b>Tap the button below to begin</b>") % (e(SITE), LINE)


def ask(step):
    return {
        "email": "📧 <b>STEP 1 / 4  ·  GMAIL</b>\n%s\nSend your <b>Gmail address</b> 👇\n\n<i>Example:</i> <code>yourname@gmail.com</code>" % LINE,
        "name": "👤 <b>STEP 2 / 4  ·  FULL NAME</b>\n%s\nSend your <b>full name</b> 👇\n\n<i>Example:</i> <code>Rahim Uddin</code>" % LINE,
        "username": "🆔 <b>STEP 3 / 4  ·  USERNAME</b>\n%s\nChoose a unique <b>username</b> 👇\n\n"
                    "• 3 to 32 characters\n• Letters, numbers and <code>_ . -</code> only" % LINE,
        "password": "🔐 <b>STEP 4 / 4  ·  PASSWORD</b>\n%s\nCreate a strong <b>password</b> 👇\n\n"
                    "• At least 8 characters\n🛡 <i>Your message is deleted instantly for safety.</i>" % LINE,
    }[step]


def success_text(nm, un, em, pw):
    return ("🎉 <b>REGISTRATION SUCCESSFUL</b> 🎉\n%s\n"
            "Welcome aboard, <b>%s</b>! Your %s account is now <b>live</b> ✅\n\n"
            "┌─── 🪪 <b>ACCOUNT CARD</b>\n"
            "├ 👤 <b>Name</b>  ➜  %s\n"
            "├ 🆔 <b>Username</b>  ➜  <code>%s</code>\n"
            "├ 📧 <b>Email</b>  ➜  <code>%s</code>\n"
            "├ 🔐 <b>Password</b>  ➜  <tg-spoiler>%s</tg-spoiler>\n"
            "└─────────────\n\n"
            "🌐 <b>Login via</b>  ➜  %s\n\n"
            "💡 <i>Tap the blurred password to reveal it. Keep it safe!</i>") % (LINE, e(nm), e(SITE), e(nm), e(un), e(em), e(pw), e(LOGIN_URL))


def api_text(un, enabled):
    if enabled:
        return ("🔑 <b>API KEY  ·  ACTIVE</b> ⚡\n%s\nYour personal <b>API key</b> is ready to use.\n\n"
                "📍 Log in and open <b>Profile</b> to see your key.") % LINE
    return ("🔑 <b>API KEY  ·  LOCKED</b> 🔒\n%s\n"
            "Your personal <b>API key</b> has been generated, but it is <b>locked</b> for now.\n\n"
            "🔓 <b>How to unlock</b>\n"
            "  1️⃣ Message the admin  ➜  @%s\n"
            "  2️⃣ Send your username  ➜  <code>%s</code>\n"
            "  3️⃣ Get approved and start using the API ⚡\n\n"
            "✨ <i>Fast approval  ·  Friendly support</i>") % (LINE, e(OWNER), e(un))


# ---------------------------------------------------------------- registration flow
STATE = {}  # chat_id -> {"step", "d", "t", "tid", "tuser"}  (bot runs with ONE worker, so memory is fine)


def show_menu(chat, prefix=""):
    send(chat, prefix + welcome(), MENU_KB)


def cancel(chat):
    had = STATE.pop(chat, None)
    send(chat, ("❌ <b>Registration cancelled</b>\n%s\nNo account was created. You can start again anytime.\n\n" % LINE if had else "") + welcome(), MENU_KB)


def begin(chat, frm):
    tid = frm["id"]
    if MAX_PER_TG > 0 and len(get("tg_index/%s" % tid, {}) or {}) >= MAX_PER_TG:
        send(chat, "🚫 <b>Account limit reached</b>\n%s\nThis Telegram account has already registered.\n"
                   "Need help? Contact @%s" % (LINE, e(OWNER)), kb([link("💬 Contact Admin", OWNER_URL)]))
        return
    STATE[chat] = {"step": "email", "d": {}, "t": time.time(), "tid": tid, "tuser": frm.get("username", "")}
    send(chat, ask("email"), CANCEL_KB)


def retry(chat, st, msg):
    send(chat, "⚠️ %s\n\n%s" % (msg, ask(st["step"])), CANCEL_KB)


def handle_text(chat, msg):
    st = STATE.get(chat)
    text = (msg.get("text") or "").strip()
    if st and time.time() - st["t"] > STATE_TTL:
        STATE.pop(chat, None)
        st = None
        send(chat, "⏳ <b>Session expired</b>\nPlease start again.", MENU_KB)
        return
    if not st:
        show_menu(chat)
        return
    st["t"] = time.time()
    step, d = st["step"], st["d"]

    if step == "email":
        em = text.lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", em) or len(em) > 100:
            return retry(chat, st, "That email doesn't look right.")
        if GMAIL_ONLY and not em.endswith("@gmail.com"):
            return retry(chat, st, "Please use a <b>@gmail.com</b> address.")
        if email_taken(em):
            return retry(chat, st, "This email is already registered. Try another one.")
        d["email"], st["step"] = em, "name"
        send(chat, "✅ <b>Email saved</b>\n\n" + ask("name"), CANCEL_KB)

    elif step == "name":
        nm = " ".join(text.split())
        if not (2 <= len(nm) <= 50):
            return retry(chat, st, "Name must be 2 to 50 characters.")
        d["name"], st["step"] = nm, "username"
        send(chat, "✅ <b>Name saved</b>\n\n" + ask("username"), CANCEL_KB)

    elif step == "username":
        un = text
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", un):
            return retry(chat, st, "Invalid username format.")
        if get("users/" + safe(un.lower())) is not None:
            return retry(chat, st, "<code>%s</code> is already taken. Try another one." % e(un))
        d["username"], st["step"] = un, "password"
        send(chat, "✅ <b>Username available</b>\n\n" + ask("password"), CANCEL_KB)

    elif step == "password":
        tg("deleteMessage", chat_id=chat, message_id=msg["message_id"])  # never leave the password in the chat
        pw = msg.get("text") or ""
        if len(pw) < 8 or len(pw) > 64:
            return retry(chat, st, "Password must be 8 to 64 characters.")
        finish(chat, st, pw)


def finish(chat, st, pw):
    d = st["d"]
    un, em, nm = d["username"], d["email"], d["name"]
    uid = safe(un.lower())
    key = "nord_" + secrets.token_urlsafe(32)
    en = flag((get("settings/site", {}) or {}).get("api_default", "0"))
    first, _, last = nm.partition(" ")
    rec = {"username": un, "email": em, "name": nm, "first_name": first, "last_name": last, "phone": "",
           "password_hash": generate_password_hash(pw), "api_key": key, "api_key_hash": sha(key), "api_enabled": en,
           "status": "active", "balance": 0, "lifetime_earning": 0, "created_at": int(time.time()), "role": "user",
           "source": "telegram", "tg_id": st["tid"], "tg_username": st["tuser"]}
    if not create_if_absent("users/" + uid, rec):
        st["step"] = "username"
        return retry(chat, st, "That username was just taken. Pick another one.")
    put("api_keys/" + sha(key), uid)
    put("email_index/" + safe(em), uid)
    put("tg_index/%s/%s" % (st["tid"], uid), int(time.time()))
    STATE.pop(chat, None)
    log.info("Registered %s via Telegram (%s)", uid, st["tid"])
    send(chat, success_text(nm, un, em, pw), kb([link("🚀 Login Now", LOGIN_URL)]))
    send(chat, api_text(un, en), kb([link("💬 Contact Admin", OWNER_URL)]))


# ---------------------------------------------------------------- update routing
def process(u):
    if "callback_query" in u:
        q = u["callback_query"]
        tg("answerCallbackQuery", callback_query_id=q["id"])
        m = q.get("message") or {}
        if (m.get("chat") or {}).get("type") != "private":
            return
        chat = m["chat"]["id"]
        action = q.get("data")
        if action == "verify_join":
            if force_join_check(q["from"]["id"]):
                tg("answerCallbackQuery", callback_query_id=q["id"], text="Membership verified!")
                show_menu(chat, "✅ <b>Membership verified successfully!</b>\n\n")
            else:
                tg("answerCallbackQuery", callback_query_id=q["id"], text="Please join all required channels first.", show_alert=True)
                send_force_join(chat)
            return
        if action == "cancel":
            cancel(chat)
            return
        if not force_join_check(q["from"]["id"]):
            send_force_join(chat)
            return
        if action == "reg":
            begin(chat, q["from"])
        return
    m = u.get("message")
    if not m or m["chat"].get("type") != "private":
        return
    chat, text = m["chat"]["id"], (m.get("text") or "")
    if not text.startswith("/cancel") and not force_join_check(m["from"]["id"]):
        send_force_join(chat)
        return
    if text.startswith("/start"):
        STATE.pop(chat, None)
        show_menu(chat)
    elif text.startswith("/cancel"):
        cancel(chat)
    elif text.startswith("/register"):
        begin(chat, m["from"])
    elif text:
        handle_text(chat, m)
    elif chat in STATE:
        send(chat, "⚠️ Please send <b>text</b> only.\n\n" + ask(STATE[chat]["step"]), CANCEL_KB)


def safe_process(u):
    try:
        process(u)
    except Exception:
        log.exception("update failed")
        try:
            chat = ((u.get("message") or (u.get("callback_query") or {}).get("message") or {}).get("chat") or {}).get("id")
            if chat:
                STATE.pop(chat, None)
                send(chat, "⚠️ <b>Something went wrong.</b>\nPlease try again in a moment.", MENU_KB)
        except Exception:
            pass


def poll():
    tg("deleteWebhook", drop_pending_updates=False)
    tg("setMyCommands", commands=[{"command": "start", "description": "Open the menu"},
                                  {"command": "register", "description": "Create a new account"},
                                  {"command": "cancel", "description": "Cancel registration"}])
    off = 0
    log.info("Bot polling started")
    while True:
        try:
            r = requests.post(API + "getUpdates", json={"offset": off, "timeout": 50, "allowed_updates": ["message", "callback_query"]}, timeout=65).json()
            if not r.get("ok"):
                log.warning("getUpdates: %s", str(r)[:200])
                time.sleep(5)
                continue
            for u in r.get("result", []):
                off = u["update_id"] + 1
                safe_process(u)
            now = time.time()
            for c in [c for c, s in STATE.items() if now - s["t"] > STATE_TTL * 2]:
                STATE.pop(c, None)
        except Exception:
            log.exception("poll error")
            time.sleep(5)


# ---------------------------------------------------------------- web (keeps Render happy) + start
@app.get("/")
@app.get("/health")
def health():
    return "NORD SMS bot is running"


_started = False
_sl = threading.Lock()


def start_poller():
    global _started
    with _sl:
        if _started:
            return
        _started = True
        threading.Thread(target=poll, daemon=True).start()


start_poller()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
