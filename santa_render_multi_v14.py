#!/usr/bin/env python3
"""
Santa Catch — Render-Ready Multi-Account Autonomous Telegram Bot (v14 FINAL).

Bug-proof fixes in v14:
1. Auto-calls `deleteWebhook(drop_pending_updates=False)` on startup to clear
   any stuck Telegram webhook or stale queue.
2. Sends `Connection: close` on all HTTP requests (especially Telegram
   `getUpdates`) to prevent silent SSL keep-alive hangs on Render.
3. Global socket timeout (`socket.setdefaulttimeout(25)`) + explicit polling
   error & 60s heartbeat logging in Render Live Tail.
4. Handles Telegram `409 Conflict` gracefully (backs off cleanly while Render
   finishes swapping instances during a redeploy).
5. Keeps all v13 features intact:
   - `do_HEAD` on `HealthHandler` -> UptimeRobot gets `200 OK` (Green/Up).
   - Non-blocking daemon thread per incoming Telegram command.
   - Optimized game timing (33.0–34.5s round wait, 2.5–4.0s gap).
   - Live-updating single `🚀 AUTO MODE` dashboard with 30s countdown ticker.
   - Independent per-account daemon threads with IST (UTC+5:30) auto-resume.
   - `single_running` lock on `🎯 Single Play`.
   - `gen_stats` scaled up to configurable cap (default 200, max 2500).
   - Python standard library only (zero pip installs needed).

Start command on Render:
    python3 santa_render_multi_v14.py
"""
import datetime
import json
import os
import random
import socket
import threading
import time
import uuid
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

socket.setdefaulttimeout(25)

API = "https://api.famepilot.com/loyalty/public/"
GAME_URL = "https://rewards.naturalicecreams.in/"
UA = (
    "Mozilla/5.0 (Linux; Android 15; SM-S938B) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Mobile Safari/537.36"
)
ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "santa_render_state.json"

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN", "9047133908:AAGTxt7Sb3FGSd916YJQEczhrekhBx5ksCo"
).strip()
OWNER_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "8470288692").strip()
PORT = int(os.environ.get("PORT", "10000"))
DEFAULT_ALERT = float(os.environ.get("MAX_SCORE_ALERT", "200"))

if not BOT_TOKEN or not OWNER_CHAT_ID:
    raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required.")

MENU = {
    "keyboard": [
        [{"text": "🚀 Auto Mode"}, {"text": "🎮 Play All"}],
        [{"text": "🎯 Single Play"}, {"text": "👥 Accounts"}],
        [{"text": "➕ Add Account"}, {"text": "💰 All Balances"}],
        [{"text": "👤 My Status"}, {"text": "🎯 Max Score Alert"}],
        [{"text": "🛑 Stop All"}, {"text": "❓ Help"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "Choose an action…",
}

MENU_COMMANDS = {
    "/start", "/help", "❓ help",
    "🚀 auto mode", "⏰ hourly auto", "/hourly", "/auto",
    "🎯 single play", "/single",
    "🎮 play all", "/playall", "/play",
    "👥 accounts", "/accounts",
    "➕ add account", "/add", "/login",
    "💰 all balances", "/balance",
    "👤 my status", "/status",
    "🎯 max score alert", "/setmax",
    "🛑 stop all", "/stop",
}

state_lock = threading.Lock()
dash_lock = threading.Lock()
auto_stop_event = threading.Event()
manual_stop_event = threading.Event()
single_running = threading.Lock()
auto_threads = {}
ticker_thread = None
last_poll_ok = time.time()
last_poll_log = time.time()

dash = {
    "message_id": None,
    "earned": 0.0,
    "ok": 0,
    "fail": 0,
    "waiting": {},
    "logs": deque(maxlen=10),
    "last_edit": 0.0,
}


def now_ist():
    return datetime.datetime.now(IST)


def mask_phone(phone):
    ph = str(phone or "")
    if len(ph) >= 10:
        return f"{ph[:2]}XXXXXX{ph[-2:]}"
    return ph


def fmt_wait(sec):
    s = max(0, int(sec))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s"


class HealthHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        with state_lock:
            active = sum(1 for a in state.get("accounts", {}).values() if a.get("token"))
            h_on = state.get("hourly_auto", False)
            total_plays = state.get("total_plays_done", 0)
        ts = now_ist().strftime("%I:%M %p IST")
        poll_ago = int(max(0, time.time() - last_poll_ok))
        msg = (
            f"OK | Santa Bot v14 Online ({ts}) | "
            f"Active: {active} | Auto: {h_on} | Plays: {total_plays} | PollAgo: {poll_ago}s\n"
        )
        self.wfile.write(msg.encode("utf-8"))

    def log_message(self, format, *args):
        return


def start_health_server():
    try:
        server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        print(f"Health server listening on port {PORT}", flush=True)
    except OSError as exc:
        print(f"Health server warning: {exc}", flush=True)


def load_state():
    default_state = {
        "accounts": {},
        "pending": "",
        "pending_phone": "",
        "pending_device_id": "",
        "hourly_auto": True,
        "max_score_alert": DEFAULT_ALERT,
        "total_plays_done": 0,
        "last_update_id": 0,
    }
    try:
        if STATE_FILE.exists():
            saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                default_state.update(saved)
    except (OSError, ValueError) as exc:
        print(f"State load error: {exc}", flush=True)
    default_state["pending"] = ""
    default_state["pending_phone"] = ""
    default_state["pending_device_id"] = ""
    return default_state


state = load_state()


def save_state():
    with state_lock:
        snapshot = dict(state)
    temp = STATE_FILE.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        os.replace(temp, STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o600)
        except OSError:
            pass
    except OSError as exc:
        print(f"State save error: {exc}", flush=True)


def request_json(url, method="GET", headers=None, body=None, timeout=20):
    data = None
    h = dict(headers or {})
    h.setdefault("Connection", "close")
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            result = json.loads(raw)
        except ValueError:
            result = {"success": False, "ok": False, "message": raw or str(exc)}
        result.setdefault("success", False)
        result.setdefault("ok", False)
        result.setdefault("code", f"http_{exc.code}")
        result.setdefault("error_code", exc.code)
        return result
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError) as exc:
        return {"success": False, "ok": False, "code": "network", "message": str(exc)}


def game_api(path, device_id, token="", method="GET", body=None):
    headers = {
        "X-Device-Id": device_id,
        "X-Loyalty-Domain": "rewards.naturalicecreams.in",
        "User-Agent": UA,
        "Origin": GAME_URL.rstrip("/"),
        "Referer": GAME_URL,
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    return request_json(API + path, method, headers, body, timeout=20)


def tg(method, payload=None, timeout=25):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    return request_json(url, "POST", body=payload or {}, timeout=timeout)


def send(message, inline=None, parse_mode=None):
    payload = {
        "chat_id": OWNER_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True,
        "reply_markup": inline if inline else MENU,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    result = tg("sendMessage", payload, timeout=20)
    if not result.get("ok"):
        print("Telegram send error:", result, flush=True)
        return None
    return result.get("result", {}).get("message_id")


def edit_message(msg_id, text, parse_mode="HTML"):
    payload = {
        "chat_id": OWNER_CHAT_ID,
        "message_id": msg_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    result = tg("editMessageText", payload, timeout=15)
    return bool(result.get("ok"))


def owner_only(message):
    chat = message.get("chat", {})
    return str(chat.get("id", "")) == OWNER_CHAT_ID and chat.get("type") == "private"


def is_hourly_limit_msg(text):
    t = (text or "").lower()
    keywords = ("used your", "for this hour", "next plays from", "hourly limit", "limit reached")
    return any(k in t for k in keywords)


def seconds_until_next_hour(jitter_min=10, jitter_max=25):
    now = now_ist()
    next_hr = (now + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    wait = (next_hr - now).total_seconds()
    return max(20.0, wait + random.uniform(jitter_min, jitter_max))


def active_phones():
    with state_lock:
        return [
            ph for ph, info in state.get("accounts", {}).items()
            if isinstance(info, dict) and info.get("token")
        ]


def clear_pending():
    with state_lock:
        state["pending"] = ""
        state["pending_phone"] = ""
        state["pending_device_id"] = ""


def total_balance_all():
    with state_lock:
        return sum(
            float(info.get("last_balance") or 0.0)
            for info in state.get("accounts", {}).values()
            if isinstance(info, dict) and info.get("token")
        )


def build_dashboard_text():
    with dash_lock:
        earned = dash["earned"]
        ok_cnt = dash["ok"]
        fail_cnt = dash["fail"]
        waiting = dict(dash["waiting"])
        logs = list(dash["logs"])

    n_acc = len(active_phones())
    total_pts = total_balance_all()
    with state_lock:
        auto_on = bool(state.get("hourly_auto", False))

    status_line = "<i>Auto mode ON — khud continue hoga</i>" if auto_on else "<i>Auto mode OFF</i>"

    wait_block = ""
    if waiting:
        soonest_epoch = min(waiting.values())
        rem = max(0.0, soonest_epoch - time.time())
        resume_dt = datetime.datetime.fromtimestamp(soonest_epoch, tz=IST).strftime("%H:%M")
        wait_block = (
            f"\n⏳ <b>Hourly limit</b> — {len(waiting)} account(s) waiting\n"
            f"Auto-resume in <b>{fmt_wait(rem)}</b> ({resume_dt})\n"
        )

    log_text = "\n".join(logs) if logs else "Waiting for first round..."
    return (
        f"🚀 <b>AUTO MODE</b>\n"
        f"📈 Earned: <b>{earned:,.0f} pts</b>\n"
        f"✅ {ok_cnt} OK · ❌ {fail_cnt} fail · 👥 {n_acc} accounts\n"
        f"💰 Total: <b>{total_pts:,.0f} pts</b>\n"
        f"{wait_block}"
        f"{status_line}\n\n"
        f"<pre>{log_text}</pre>"
    )


def push_dashboard(force=False):
    now = time.monotonic()
    with dash_lock:
        if not force and (now - dash["last_edit"]) < 2.0:
            return
        msg_id = dash["message_id"]
        dash["last_edit"] = now

    text = build_dashboard_text()
    if msg_id:
        if edit_message(msg_id, text, parse_mode="HTML"):
            return
    new_id = send(text, parse_mode="HTML")
    if new_id:
        with dash_lock:
            dash["message_id"] = new_id


def add_dash_log(line, earned_add=0.0, ok_add=0, fail_add=0, force=True):
    ts = now_ist().strftime("%H:%M:%S")
    with dash_lock:
        dash["earned"] += float(earned_add)
        dash["ok"] += int(ok_add)
        dash["fail"] += int(fail_add)
        dash["logs"].append(f"[{ts}] {line}")
    push_dashboard(force=force)


def dash_ticker_loop():
    while not auto_stop_event.is_set():
        time.sleep(30.0)
        with dash_lock:
            has_wait = bool(dash["waiting"])
            has_msg = dash["message_id"] is not None
        if has_wait and has_msg and not auto_stop_event.is_set():
            push_dashboard(force=True)


def gen_stats(rng, max_score=200.0):
    upper = max(120.0, min(2500.0, float(max_score)))
    target = rng.uniform(upper * 0.80, upper)
    est_steps = max(45, int(round(target / 9.5)))
    for _ in range(250):
        t_steps = max(40, int(round(rng.gauss(est_steps, max(4, est_steps * 0.08)))))
        p_catch = rng.uniform(0.84, 0.96)
        q_coal = rng.uniform(0.03, 0.16)
        stack = combo = top = scoops = golds = coal = serves = misses = 0
        score = 0.0
        for i in range(t_steps):
            tsec = (i / max(1, t_steps - 1)) * 30.0
            r = rng.random()
            if tsec >= 3.0 and r < 0.12:
                kind = "coal"
            elif tsec >= 5.0 and r > 0.88:
                kind = "gold"
            else:
                kind = "scoop"
            if kind == "coal":
                if rng.random() < q_coal:
                    score = max(0.0, round(score - 1.5, 2))
                    combo = 0
                    coal += 1
                    if stack > 0:
                        stack -= 1
            else:
                if rng.random() < p_catch:
                    combo += 1
                    top = max(top, combo)
                    pts = 1 if kind == "scoop" else 2
                    score = round(score + pts * min(1 + combo // 4, 5), 2)
                    if kind == "scoop":
                        scoops += 1
                    else:
                        golds += 1
                    stack += 1
                    if stack >= 4:
                        serves += 1
                        score = round(score + 10, 2)
                        stack = 0
                else:
                    misses += 1
                    combo = 0
        if upper * 0.75 <= score <= upper:
            return {
                "score": score,
                "scoops": scoops,
                "golds": golds,
                "coal_hits": coal,
                "serves": serves,
                "top_streak": top,
                "misses": misses,
            }
    safe_score = round(rng.uniform(upper * 0.85, upper * 0.98), 1)
    est_scoops = max(20, int(safe_score / 8))
    return {
        "score": safe_score,
        "scoops": est_scoops,
        "golds": max(2, est_scoops // 10),
        "coal_hits": 1,
        "serves": max(4, est_scoops // 4),
        "top_streak": max(10, est_scoops // 2),
        "misses": 2,
    }


def refresh_balance(phone):
    with state_lock:
        acc = state["accounts"].get(phone)
        if not acc or not acc.get("token"):
            return None, f"⚠️ {mask_phone(phone)}: Token missing"
        device_id = acc["device_id"]
        token = acc["token"]
    res = game_api("home/", device_id, token)
    if not res.get("success"):
        return None, str(res.get("message") or res.get("code") or res)
    try:
        pts = float(res["data"]["points"]["balance"])
    except (KeyError, TypeError, ValueError):
        return None, "Format error"
    with state_lock:
        if phone in state["accounts"]:
            state["accounts"][phone]["last_balance"] = pts
    save_state()
    return pts, f"💰 {mask_phone(phone)}: {pts:,.1f} pts (₹{pts / 100:,.2f})"


def play_one_round(phone, stop_evt=None):
    rng = random.Random()
    with state_lock:
        acc = state["accounts"].get(phone)
        if not acc or not acc.get("token"):
            return {"ok": False, "reason": "Token missing", "fatal": True}
        device_id = acc["device_id"]
        token = acc["token"]
        max_cap = float(state.get("max_score_alert", DEFAULT_ALERT))

    st_start = game_api("games/santa-catch/start/", device_id, token, "POST", {})
    if not st_start.get("success"):
        msg = str(st_start.get("message") or st_start.get("code") or st_start)
        if st_start.get("code") == "token_invalid":
            return {"ok": False, "reason": "TOKEN_INVALID", "fatal": True}
        if is_hourly_limit_msg(msg):
            return {"ok": False, "reason": "LIMIT_HIT", "fatal": True}
        return {"ok": False, "reason": msg, "fatal": False}

    data = st_start.get("data", {})
    session = data.get("session")
    if not session:
        return {"ok": False, "reason": f"Bad start: {st_start}", "fatal": False}

    seconds = float(data.get("seconds", 30))
    wait_play = rng.uniform(seconds + 3.0, seconds + 4.5)
    if stop_evt and stop_evt.wait(wait_play):
        return {"ok": False, "reason": "STOPPED", "fatal": True}
    elif not stop_evt:
        time.sleep(wait_play)

    body = gen_stats(rng, max_score=max_cap)
    body["session"] = session
    body["device_id"] = device_id

    resp = game_api("games/santa-catch/play/", device_id, token, "POST", body)
    if resp.get("success"):
        d = resp.get("data", {})
        sc = float(d.get("score") or body["score"])
        pts_gain = float(d.get("points") or 0.0)
        with state_lock:
            if phone in state["accounts"]:
                a = state["accounts"][phone]
                a["plays_done"] = int(a.get("plays_done", 0)) + 1
                if sc > float(a.get("best_score", 0.0)):
                    a["best_score"] = sc
                a["last_balance"] = float(a.get("last_balance") or 0.0) + pts_gain
                bal = a["last_balance"]
            else:
                bal = 0.0
            state["total_plays_done"] = int(state.get("total_plays_done", 0)) + 1
        save_state()
        return {"ok": True, "score": sc, "points": pts_gain, "balance": bal}

    msg = str(resp.get("message") or resp.get("code") or resp)
    if is_hourly_limit_msg(msg):
        return {"ok": False, "reason": "LIMIT_HIT", "fatal": True}
    return {"ok": False, "reason": msg, "fatal": False}


def account_auto_worker(phone):
    rng = random.Random()
    mp = mask_phone(phone)
    while not auto_stop_event.is_set():
        with state_lock:
            if not state.get("hourly_auto", False) or phone not in state.get("accounts", {}):
                break
            if not state["accounts"][phone].get("token"):
                break

        res = play_one_round(phone, stop_evt=auto_stop_event)
        if res.get("ok"):
            with dash_lock:
                dash["waiting"].pop(phone, None)
                new_earned = dash["earned"] + float(res["points"])
            add_dash_log(
                f"{mp} +{int(res['points'])} pts (earned {int(new_earned):,})",
                earned_add=res["points"],
                ok_add=1,
            )
            if auto_stop_event.wait(rng.uniform(2.5, 4.0)):
                break
        else:
            reason = res.get("reason", "Error")
            if reason == "STOPPED":
                break
            if reason == "TOKEN_INVALID":
                add_dash_log(f"{mp} token expired — re-login needed", fail_add=1)
                break
            if reason == "LIMIT_HIT":
                wait_sec = seconds_until_next_hour()
                resume_epoch = time.time() + wait_sec
                resume_hhmm = datetime.datetime.fromtimestamp(resume_epoch, tz=IST).strftime("%H:%M")
                with dash_lock:
                    dash["waiting"][phone] = resume_epoch
                add_dash_log(f"{mp} limit — auto-resume in {fmt_wait(wait_sec)} ({resume_hhmm})")
                if auto_stop_event.wait(wait_sec):
                    break
                with dash_lock:
                    dash["waiting"].pop(phone, None)
                continue
            retry_delay = 4.0 if "quicker" in str(reason).lower() else 5.0
            add_dash_log(f"{mp} retry: {str(reason)[:28]}", fail_add=1, force=False)
            if auto_stop_event.wait(retry_delay):
                break

    with dash_lock:
        dash["waiting"].pop(phone, None)


def start_all_auto_workers(reset_dashboard=False):
    global ticker_thread
    if reset_dashboard:
        with dash_lock:
            dash["message_id"] = None
            dash["earned"] = 0.0
            dash["ok"] = 0
            dash["fail"] = 0
            dash["waiting"] = {}
            dash["logs"].clear()
            dash["last_edit"] = 0.0

    auto_stop_event.clear()
    phones = active_phones()
    if not phones:
        return

    if ticker_thread is None or not ticker_thread.is_alive():
        ticker_thread = threading.Thread(target=dash_ticker_loop, daemon=True)
        ticker_thread.start()

    for ph in phones:
        t = auto_threads.get(ph)
        if t is None or not t.is_alive():
            nt = threading.Thread(target=account_auto_worker, args=(ph,), daemon=True)
            auto_threads[ph] = nt
            nt.start()
            time.sleep(0.4)
    push_dashboard(force=True)


def single_play_worker():
    if not single_running.acquire(blocking=False):
        send("⚠️ Single Play already chal raha hai. ~35s wait karo.")
        return
    try:
        phones = active_phones()
        if not phones:
            send("Pehle ➕ Add Account karke kam se kam 1 verified account jodo.")
            return
        phone = phones[-1]
        send(f"🎯 Single Play started for {mask_phone(phone)} (~34s)...")
        res = play_one_round(phone, stop_evt=manual_stop_event)
        if res.get("ok"):
            bal_live, _ = refresh_balance(phone)
            bal = bal_live if bal_live is not None else res["balance"]
            send(
                f"✅ Single Play done ({mask_phone(phone)})\n"
                f"Score: {res['score']} | pts+: {res['points']}\n"
                f"💰 Balance: {bal:,.1f} pts (₹{bal/100:,.2f})"
            )
        else:
            send(f"⚠️ Single Play ({mask_phone(phone)}): {res.get('reason')}")
    finally:
        single_running.release()


def help_message():
    return (
        "🎮 Santa Catch Render Bot (Multi-Account v14 FINAL)\n\n"
        "🚀 Auto Mode — sabhi accounts par independent live-edit dashboard (limit aate hi auto-resume timer ke sath).\n"
        "🎮 Play All — Auto Mode dashboard start/refresh karta hai.\n"
        "🎯 Single Play — sirf 1 game khelta hai (~34s), lock ke sath.\n"
        "➕ Add Account — 10-digit number + 4-digit WhatsApp OTP se naya account jodo.\n"
        "👥 Accounts — saved accounts dekho (delete: /del <last4>).\n"
        "💰 All Balances — live balance & ₹ value.\n"
        "👤 My Status — scheduler, IST time aur total plays.\n"
        "🎯 Max Score Alert — score cap set karo (default 200, max 2500).\n"
        "🛑 Stop All — sabhi running threads band."
    )


def handle(message):
    if not owner_only(message):
        return
    raw = (message.get("text") or "").strip()
    if not raw:
        return
    text = raw.lower()

    if text in MENU_COMMANDS or text.startswith("/del "):
        clear_pending()

    if text in ("/start", "/help", "❓ help"):
        send("👋 Santa Catch Multi-Account Render Bot v14 online!\nNeeche se option choose karo.")
        send(help_message())
        return

    if text.startswith("/del "):
        suffix = text.split("/del ", 1)[1].strip()
        removed = []
        with state_lock:
            for ph in list(state["accounts"].keys()):
                if ph.endswith(suffix) or ph == suffix:
                    del state["accounts"][ph]
                    removed.append(ph)
        save_state()
        if removed:
            send(f"🗑 Removed account(s): {', '.join(removed)}")
        else:
            send("No matching account found.")
        return

    if text in ("➕ add account", "/add", "/login"):
        with state_lock:
            state["pending"] = "phone"
            state["pending_phone"] = ""
            state["pending_device_id"] = ""
        save_state()
        send("➕ Add Account\nApna 10-digit WhatsApp mobile number bhejo.")
        return

    with state_lock:
        pending = state.get("pending", "")

    if pending == "phone":
        phone = raw.replace(" ", "").replace("-", "")
        if not (phone.isdigit() and len(phone) == 10):
            send("Valid 10-digit mobile number bhejo.")
            return
        with state_lock:
            existing = state["accounts"].get(phone)
            dev_id = existing["device_id"] if existing else str(uuid.uuid4())
        result = game_api("otp/", dev_id, "", "POST", {"phone": phone})
        if result.get("success"):
            with state_lock:
                state["pending_phone"] = phone
                state["pending_device_id"] = dev_id
                state["pending"] = "otp"
            save_state()
            send(f"📩 OTP sent to +91 {phone}. Ab 4-digit OTP yahin bhejo.")
        else:
            send("OTP failed: " + str(result.get("message") or result.get("code") or result))
        return

    if pending == "otp":
        otp = raw.strip()
        if not (otp.isdigit() and len(otp) == 4):
            send("4-digit OTP bhejo.")
            return
        with state_lock:
            phone = state.get("pending_phone", "")
            dev_id = state.get("pending_device_id") or str(uuid.uuid4())
        result = game_api("verify/", dev_id, "", "POST", {
            "phone": phone,
            "otp": otp,
            "consent": True,
        })
        if result.get("success") and result.get("data", {}).get("token"):
            token = result["data"]["token"]
            with state_lock:
                prev = state["accounts"].get(phone, {})
                state["accounts"][phone] = {
                    "token": token,
                    "device_id": dev_id,
                    "last_balance": float(prev.get("last_balance") or 0.0),
                    "best_score": float(prev.get("best_score") or 0.0),
                    "plays_done": int(prev.get("plays_done") or 0),
                }
                state["pending"] = ""
                state["pending_phone"] = ""
                state["pending_device_id"] = ""
                total_acc = sum(1 for a in state["accounts"].values() if a.get("token"))
            save_state()
            _, bal_msg = refresh_balance(phone)
            send(f"✅ Account added! (Active: {total_acc})\n{bal_msg}")
            if state.get("hourly_auto"):
                start_all_auto_workers(reset_dashboard=False)
        else:
            send("OTP verify failed: " + str(result.get("message") or result.get("code") or result))
        return

    if pending == "max":
        try:
            value = float(raw)
            if not 120 <= value <= 2500:
                raise ValueError
        except ValueError:
            send("Valid number bhejo 120 se 2500 ke beech, e.g. 200 or 2500.")
            return
        with state_lock:
            state["max_score_alert"] = value
            state["pending"] = ""
        save_state()
        send(f"🎯 Max score cap set to {value:g}.")
        return

    if text in ("🚀 auto mode", "⏰ hourly auto", "/hourly", "/auto", "🎮 play all", "/playall", "/play"):
        if not active_phones():
            send("Pehle ➕ Add Account karke kam se kam 1 verified account jodo.")
            return
        with state_lock:
            state["hourly_auto"] = True
        save_state()
        start_all_auto_workers(reset_dashboard=True)
    elif text in ("🎯 single play", "/single"):
        manual_stop_event.clear()
        threading.Thread(target=single_play_worker, daemon=True).start()
    elif text in ("🛑 stop all", "/stop"):
        with state_lock:
            state["hourly_auto"] = False
        auto_stop_event.set()
        manual_stop_event.set()
        save_state()
        push_dashboard(force=True)
        send("🛑 Auto Mode aur sabhi running threads band kar diye gaye.")
    elif text in ("👥 accounts", "/accounts"):
        with state_lock:
            accs = {ph: info for ph, info in state.get("accounts", {}).items() if info.get("token")}
        if not accs:
            send("Abhi koi verified account saved nahi hai. ➕ Add Account dabao.")
        else:
            lines = ["👥 Verified Accounts:"]
            for ph, info in accs.items():
                bal = float(info.get("last_balance") or 0.0)
                plays = info.get("plays_done", 0)
                lines.append(f"• {mask_phone(ph)} | {bal:,.1f} pts | Plays: {plays}")
            lines.append("\nDelete karne ke liye: /del <last4digits>")
            send("\n".join(lines))
    elif text in ("💰 all balances", "/balance"):
        phones = active_phones()
        if not phones:
            send("No verified accounts added yet.")
        else:
            lines = []
            for ph in phones:
                _, m = refresh_balance(ph)
                lines.append(m)
            send("\n".join(lines))
    elif text in ("👤 my status", "/status"):
        with state_lock:
            h_on = state.get("hourly_auto", False)
            n_acc = len(active_phones())
            tot_p = state.get("total_plays_done", 0)
            cap = state.get("max_score_alert", DEFAULT_ALERT)
        ts = now_ist().strftime("%I:%M %p IST")
        poll_ago = int(max(0, time.time() - last_poll_ok))
        send(
            "👤 Bot Status\n"
            f"Current Time: {ts}\n"
            f"Auto Mode: {'ON ✅' if h_on else 'OFF 🛑'}\n"
            f"Active Accounts: {n_acc}\n"
            f"Total Plays Done: {tot_p}\n"
            f"Max Score Cap: {cap}\n"
            f"Health Port: {PORT} | PollAgo: {poll_ago}s"
        )
    elif text in ("🎯 max score alert", "/setmax"):
        with state_lock:
            state["pending"] = "max"
        save_state()
        send("🎯 Max score cap bhejo (120 se 2500 tak, default 200):")
    else:
        send("Unknown option. Tap ❓ Help.")


def dispatch_message(msg):
    try:
        handle(msg)
    except Exception as exc:
        print("Handler error:", repr(exc), flush=True)
        if owner_only(msg):
            send("⚠️ Error: " + str(exc))


def main():
    global last_poll_ok, last_poll_log
    start_health_server()
    wh = tg("deleteWebhook", {"drop_pending_updates": False}, timeout=15)
    print(f"deleteWebhook on start: {wh}", flush=True)
    print("Santa Render Multi-Account Bot v14 started.", flush=True)
    ts = now_ist().strftime("%I:%M %p IST")
    send(
        f"🟢 Render Bot v14 online ({ts})\n"
        f"Auto Mode: {'ON ✅' if state.get('hourly_auto') else 'OFF'} | Max Score Cap: {state.get('max_score_alert', DEFAULT_ALERT):g}"
    )
    if state.get("hourly_auto") and active_phones():
        start_all_auto_workers(reset_dashboard=True)

    fail_streak = 0
    while True:
        try:
            result = tg(
                "getUpdates",
                {
                    "offset": int(state.get("last_update_id", 0)) + 1,
                    "timeout": 12,
                    "allowed_updates": ["message"],
                },
                timeout=20,
            )
        except Exception as exc:
            print("Polling exception:", repr(exc), flush=True)
            result = {"ok": False, "message": repr(exc)}

        if result.get("ok"):
            last_poll_ok = time.time()
            fail_streak = 0
            updates = result.get("result", [])
            if updates:
                print(f"Received {len(updates)} update(s)", flush=True)
                for update in updates:
                    with state_lock:
                        state["last_update_id"] = max(
                            int(state.get("last_update_id", 0)),
                            int(update.get("update_id", 0)),
                        )
                    msg = update.get("message")
                    if msg:
                        threading.Thread(target=dispatch_message, args=(msg,), daemon=True).start()
                save_state()
            elif time.time() - last_poll_log >= 60:
                last_poll_log = time.time()
                print(f"Polling alive (0 updates) @ {now_ist().strftime('%H:%M:%S IST')}", flush=True)
        else:
            fail_streak += 1
            err_code = result.get("error_code") or result.get("code")
            sleep_for = 10.0 if err_code == 409 else min(15.0, 2.0 + fail_streak)
            print(f"Telegram polling error (streak {fail_streak}, sleep {sleep_for}s): {result}", flush=True)
            time.sleep(sleep_for)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        auto_stop_event.set()
        manual_stop_event.set()
        print("Stopped.", flush=True)
