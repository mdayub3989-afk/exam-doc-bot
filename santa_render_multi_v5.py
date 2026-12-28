#!/usr/bin/env python3
"""
Santa Catch — Render-Ready Multi-Account Autonomous Telegram Bot (v5).

Fixes in v5:
1. Unverified OTP bug fixed: accounts are only considered active (and picked up
   by Hourly Auto / Play All) AFTER OTP verification succeeds and a valid
   bearer token is stored. No more "Token missing" right after entering a phone!
2. IST (UTC+5:30) timezone fix: Render runs in UTC, which caused 6:52 PM IST to
   show "Next auto run: 02:00 PM" (14:00 UTC). All timestamps and "Next auto run"
   displays now use Indian Standard Time (IST, UTC+5:30).
3. Added a scheduler wakeup event (`wakeup_event`) so adding a new account
   immediately wakes up the Hourly Auto scheduler instead of waiting a full hour.
4. Also fixed `stop_event` vs `hourly_auto` toggling so stopping/restarting
   works cleanly without dead threads.

Dependencies: Python standard library only (runs cleanly on Render, GitHub
Actions, and Pydroid 3).
"""
import datetime
import json
import os
import random
import threading
import time
import uuid
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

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
        [{"text": "⏰ Hourly Auto"}, {"text": "👥 Accounts"}],
        [{"text": "➕ Add Account"}, {"text": "🎮 Play All"}],
        [{"text": "💰 All Balances"}, {"text": "👤 My Status"}],
        [{"text": "🎯 Max Score Alert"}, {"text": "🛑 Stop All"}],
        [{"text": "❓ Help"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "Choose an action…",
}

state_lock = threading.Lock()
stop_event = threading.Event()
wakeup_event = threading.Event()
hourly_thread = None


def now_ist():
    return datetime.datetime.now(IST)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        with state_lock:
            active = sum(1 for a in state.get("accounts", {}).values() if a.get("token"))
            h_on = state.get("hourly_auto", False)
            total_plays = state.get("total_plays_done", 0)
        ts = now_ist().strftime("%I:%M %p IST")
        msg = f"OK | Santa Bot Online ({ts}) | Active Accounts: {active} | Hourly Auto: {h_on} | Plays: {total_plays}\n"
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
        "accounts": {},  # phone -> {token, device_id, last_balance, best_score, plays_done}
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


def request_json(url, method="GET", headers=None, body=None, timeout=30):
    data = None
    h = dict(headers or {})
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
            result = {"success": False, "message": raw or str(exc)}
        result.setdefault("success", False)
        result.setdefault("code", f"http_{exc.code}")
        return result
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {"success": False, "code": "network", "message": str(exc)}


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
    return request_json(API + path, method, headers, body)


def tg(method, payload=None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    return request_json(url, "POST", body=payload or {}, timeout=35)


def send(message, inline=None):
    payload = {
        "chat_id": OWNER_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True,
        "reply_markup": inline if inline else MENU,
    }
    result = tg("sendMessage", payload)
    if not result.get("ok"):
        print("Telegram send error:", result, flush=True)
    return bool(result.get("ok"))


def owner_only(message):
    chat = message.get("chat", {})
    return str(chat.get("id", "")) == OWNER_CHAT_ID and chat.get("type") == "private"


def is_hourly_limit_msg(text):
    t = (text or "").lower()
    keywords = ("used your", "for this hour", "next plays from", "hourly limit", "limit reached")
    return any(k in t for k in keywords)


def seconds_until_next_hour(jitter_min=15, jitter_max=45):
    now = now_ist()
    next_hr = (now + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    wait = (next_hr - now).total_seconds()
    return max(30.0, wait + random.uniform(jitter_min, jitter_max))


def active_phones():
    with state_lock:
        return [
            ph for ph, info in state.get("accounts", {}).items()
            if isinstance(info, dict) and info.get("token")
        ]


def gen_stats(rng, max_score=520.0):
    upper = max(120.0, float(max_score))
    lower = min(100.0, upper * 0.5)
    for _ in range(300):
        t_steps = int(max(46, min(71, round(rng.gauss(58, 5)))))
        p_catch = rng.uniform(0.78, 0.94)
        q_coal = rng.uniform(0.08, 0.30)
        stack = combo = top = scoops = golds = coal = serves = misses = 0
        score = 0.0
        for i in range(t_steps):
            tsec = (i / max(1, t_steps - 1)) * 30.0
            r = rng.random()
            if tsec >= 3.0 and r < 0.15:
                kind = "coal"
            elif tsec >= 5.0 and r > 0.90:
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
        if lower <= score <= upper and top <= 70:
            return {
                "score": score,
                "scoops": scoops,
                "golds": golds,
                "coal_hits": coal,
                "serves": serves,
                "top_streak": top,
                "misses": misses,
            }
    return {
        "score": round(min(150.0, upper), 2),
        "scoops": 35,
        "golds": 3,
        "coal_hits": 2,
        "serves": 8,
        "top_streak": 12,
        "misses": 4,
    }


def refresh_balance(phone):
    with state_lock:
        acc = state["accounts"].get(phone)
        if not acc or not acc.get("token"):
            return None, f"⚠️ {phone[-4:]}: Token missing"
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
    return pts, f"💰 {phone[-4:]}: {pts:,.1f} pts (₹{pts / 100:,.2f})"


def play_account_until_limit(phone, stop_evt=None):
    rng = random.Random()
    round_plays = 0
    while True:
        if stop_evt and stop_evt.is_set():
            break
        with state_lock:
            acc = state["accounts"].get(phone)
            if not acc or not acc.get("token"):
                return round_plays, "Token missing"
            device_id = acc["device_id"]
            token = acc["token"]
            max_cap = float(state.get("max_score_alert", 520.0))

        st_start = game_api("games/santa-catch/start/", device_id, token, "POST", {})
        if not st_start.get("success"):
            msg = str(st_start.get("message") or st_start.get("code") or st_start)
            if st_start.get("code") == "token_invalid":
                return round_plays, "TOKEN_INVALID"
            if is_hourly_limit_msg(msg):
                return round_plays, "LIMIT_HIT"
            if stop_evt and stop_evt.wait(8.0):
                break
            continue

        data = st_start.get("data", {})
        session = data.get("session")
        if not session:
            return round_plays, f"Bad start: {st_start}"

        seconds = float(data.get("seconds", 30))
        wait_play = rng.uniform(seconds + 0.5, seconds + 1.5)
        if stop_evt:
            if stop_evt.wait(wait_play):
                break
        else:
            time.sleep(wait_play)

        score_cap = max_cap if max_cap >= 120.0 else 520.0
        body = gen_stats(rng, max_score=score_cap)
        body["session"] = session
        body["device_id"] = device_id

        resp = game_api("games/santa-catch/play/", device_id, token, "POST", body)
        if resp.get("success"):
            d = resp.get("data", {})
            sc = float(d.get("score") or body["score"])
            pts_gain = float(d.get("points") or 0.0)
            round_plays += 1
            with state_lock:
                if phone in state["accounts"]:
                    a = state["accounts"][phone]
                    a["plays_done"] = int(a.get("plays_done", 0)) + 1
                    if sc > float(a.get("best_score", 0.0)):
                        a["best_score"] = sc
                    a["last_balance"] = float(a.get("last_balance") or 0.0) + pts_gain
                state["total_plays_done"] = int(state.get("total_plays_done", 0)) + 1
            save_state()
        else:
            msg = str(resp.get("message") or resp.get("code") or resp)
            if is_hourly_limit_msg(msg):
                return round_plays, "LIMIT_HIT"
            print(f"[{phone}] Play error: {msg}", flush=True)
            if stop_evt and stop_evt.wait(6.0):
                break

        if stop_evt and stop_evt.wait(rng.uniform(0.8, 1.8)):
            break

    return round_plays, "STOPPED"


def run_all_accounts_once(notify_prefix="⏰ Hourly Auto"):
    phones = active_phones()
    if not phones:
        return False

    send(f"{notify_prefix} started for {len(phones)} account(s)...")
    results = []
    threads = []
    res_lock = threading.Lock()

    def worker(ph):
        cnt, reason = play_account_until_limit(ph, stop_evt=stop_event)
        bal, _ = refresh_balance(ph)
        bal_str = f"{bal:,.1f} pts (₹{bal/100:,.2f})" if bal is not None else "N/A"
        with res_lock:
            results.append(f"• {ph[-4:]}: +{cnt} plays ({reason}) | {bal_str}")

    for ph in phones:
        t = threading.Thread(target=worker, args=(ph,), daemon=True)
        threads.append(t)
        t.start()
        time.sleep(0.5)

    for t in threads:
        t.join()

    if results:
        send(f"✅ {notify_prefix} done!\n" + "\n".join(results))
    return True


def hourly_scheduler_loop():
    """Zero-touch loop using IST timezone and instant wakeup on new account login."""
    print("Hourly autonomous scheduler started (IST).", flush=True)
    while not stop_event.is_set():
        with state_lock:
            enabled = bool(state.get("hourly_auto", False))
        phones = active_phones()

        if enabled and phones:
            run_all_accounts_once("⏰ Hourly Auto")
            wait_sec = seconds_until_next_hour()
            next_time = (now_ist() + datetime.timedelta(seconds=wait_sec)).strftime("%I:%M %p IST")
            send(f"😴 Sabhi accounts ki hourly limit complete. Next auto run: {next_time}")
            wakeup_event.clear()
            wakeup_event.wait(wait_sec)
        else:
            wakeup_event.clear()
            wakeup_event.wait(10.0)


def ensure_scheduler():
    global hourly_thread
    if hourly_thread is None or not hourly_thread.is_alive():
        stop_event.clear()
        hourly_thread = threading.Thread(target=hourly_scheduler_loop, daemon=True)
        hourly_thread.start()


def help_message():
    return (
        "🎮 Santa Catch Render Bot (Multi-Account v5)\n\n"
        "➕ Add Account — 10-digit number + 4-digit WhatsApp OTP se naya account jodo.\n"
        "👥 Accounts — saare saved accounts dekho (delete: /del <last4>).\n"
        "⏰ Hourly Auto — ON/OFF toggle (IST time ke hisaab se har ghante auto play).\n"
        "🎮 Play All — abhi turant saare verified accounts ek sath play karo.\n"
        "💰 All Balances — sabhi accounts ka live balance & ₹ value.\n"
        "👤 My Status — scheduler, IST time aur total plays ka status.\n"
        "🎯 Max Score Alert — score cap set karo (e.g. 200 or 520).\n"
        "🛑 Stop All — hourly auto band karo."
    )


def handle(message):
    if not owner_only(message):
        return
    raw = (message.get("text") or "").strip()
    if not raw:
        return
    text = raw.lower()

    if text in ("/start", "/help", "❓ help"):
        send("👋 Santa Catch Multi-Account Render Bot online!\nNeeche se option choose karo.")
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
                ensure_scheduler()
                wakeup_event.set()
        else:
            send("OTP verify failed: " + str(result.get("message") or result.get("code") or result))
        return

    if pending == "max":
        try:
            value = float(raw)
            if not 0 <= value <= 1_000_000:
                raise ValueError
        except ValueError:
            send("Valid number bhejo, e.g. 200 or 520.")
            return
        with state_lock:
            state["max_score_alert"] = value
            state["pending"] = ""
        save_state()
        send(f"🎯 Max score cap set to {value:g}.")
        return

    if text in ("⏰ hourly auto", "/hourly"):
        with state_lock:
            state["hourly_auto"] = not bool(state.get("hourly_auto", False))
            on = state["hourly_auto"]
        save_state()
        if on:
            ensure_scheduler()
            wakeup_event.set()
            send("⏰ Hourly Auto: ON ✅\nAb bot har ghante (IST) khud sabhi verified accounts play karega.")
        else:
            stop_event.set()
            wakeup_event.set()
            send("⏰ Hourly Auto: OFF 🛑")
    elif text in ("🛑 stop all", "/stop"):
        with state_lock:
            state["hourly_auto"] = False
        stop_event.set()
        wakeup_event.set()
        save_state()
        send("🛑 Hourly Auto stopped.")
    elif text in ("🎮 play all", "/playall", "/play"):
        if not active_phones():
            send("Pehle ➕ Add Account karke kam se kam 1 verified account jodo.")
        else:
            threading.Thread(
                target=run_all_accounts_once,
                args=("🎮 Manual Play All",),
                daemon=True,
            ).start()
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
                lines.append(f"• {ph} | {bal:,.1f} pts | Plays: {plays}")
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
        send(
            "👤 Bot Status\n"
            f"Current Time: {ts}\n"
            f"Hourly Auto: {'ON ✅' if h_on else 'OFF 🛑'}\n"
            f"Active Accounts: {n_acc}\n"
            f"Total Plays Done: {tot_p}\n"
            f"Max Score Cap: {cap}\n"
            f"Health Port: {PORT}"
        )
    elif text in ("🎯 max score alert", "/setmax"):
        with state_lock:
            state["pending"] = "max"
        save_state()
        send("🎯 Max score cap bhejo, e.g. 200 or 520.")
    else:
        send("Unknown option. Tap ❓ Help.")


def main():
    start_health_server()
    if state.get("hourly_auto"):
        ensure_scheduler()
    print("Santa Render Multi-Account Bot v5 started.", flush=True)
    ts = now_ist().strftime("%I:%M %p IST")
    send(
        f"🟢 Render Bot v5 online ({ts})\n"
        f"Hourly Auto: {'ON ✅' if state.get('hourly_auto') else 'OFF'}"
    )

    while True:
        result = tg("getUpdates", {
            "offset": int(state.get("last_update_id", 0)) + 1,
            "timeout": 20,
            "allowed_updates": ["message"],
        })
        if result.get("ok"):
            for update in result.get("result", []):
                with state_lock:
                    state["last_update_id"] = max(
                        int(state.get("last_update_id", 0)),
                        int(update.get("update_id", 0)),
                    )
                msg = update.get("message")
                if msg:
                    try:
                        handle(msg)
                    except Exception as exc:
                        print("Handler error:", repr(exc), flush=True)
                        if owner_only(msg):
                            send("⚠️ Error: " + str(exc))
            save_state()
        else:
            print("Telegram polling error:", result, flush=True)
            time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        stop_event.set()
        wakeup_event.set()
        print("Stopped.", flush=True)
