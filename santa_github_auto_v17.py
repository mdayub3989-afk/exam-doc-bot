#!/usr/bin/env python3
"""
Santa Catch — GitHub Actions High-RAM Multi-Account Autonomous Bot (v18).

Updates in v18:
- Added `play_batch_round(phone, batch_size=3)` to merge 3 rapid plays per logical round (R1/10 .. R10/10).
- Added `last4_phone()` (`••3150` style) for clean dashboard logs.
- Added `"Site unlocked! Auto-started R1/10"` and per-round balance logs:
  `••3150 → ✅ R1/10 Claimed +300 coins (Bal: 19500)`.
- Kept all v17 fixes: `threading.RLock()` deadlock fix, HTTP GET `getUpdates`
  with `Connection: close`, startup `deleteWebhook`, stdout live logging,
  clean SIGINT/SIGTERM state save for GitHub Actions.
"""
import datetime
import json
import os
import random
import signal
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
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
    "TELEGRAM_BOT_TOKEN", "8763719584:AAEnuTkkBmZpUdI0oMf4s-yiYDp6xuIi2rw"
).strip()
OWNER_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "8470288692").strip()
DEFAULT_ALERT = float(os.environ.get("MAX_SCORE_ALERT", "200"))
DEFAULT_WORKERS = int(os.environ.get("WORKERS_PER_ACCOUNT", "1"))

if not BOT_TOKEN or not OWNER_CHAT_ID:
    raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required.")

MENU = {
    "keyboard": [
        [{"text": "🚀 Auto Mode"}, {"text": "🎮 Play All"}],
        [{"text": "🎯 Single Play"}, {"text": "👥 Accounts"}],
        [{"text": "➕ Add Account"}, {"text": "💰 All Balances"}],
        [{"text": "👤 My Status"}, {"text": "🎯 Max Score Alert"}],
        [{"text": "⚡ Workers"}, {"text": "🛑 Stop All"}],
        [{"text": "❓ Help"}],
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
    "⚡ workers", "/workers", "/worker",
    "🛑 stop all", "/stop",
}

state_lock = threading.RLock()
dash_lock = threading.RLock()
shutdown_event = threading.Event()
auto_stop_event = threading.Event()
manual_stop_event = threading.Event()
single_running = threading.Lock()
auto_threads = {}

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


def last4_phone(phone):
    ph = str(phone or "")
    return f"••{ph[-4:]}" if len(ph) >= 4 else ph


def fmt_wait(sec):
    s = max(0, int(sec))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s"


def load_state():
    default_state = {
        "accounts": {},
        "pending": "",
        "pending_phone": "",
        "pending_device_id": "",
        "hourly_auto": True,
        "max_score_alert": DEFAULT_ALERT,
        "workers_per_account": DEFAULT_WORKERS,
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


def request_json(url, method="GET", headers=None, body=None, timeout=15):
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
        return result
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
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


def tg(method, payload=None, timeout=15):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    return request_json(url, "POST", body=payload or {}, timeout=timeout)


def tg_get_updates(offset, timeout_s=10):
    params = urllib.parse.urlencode({
        "offset": int(offset),
        "timeout": int(timeout_s),
        "limit": 20,
    })
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates?{params}"
    return request_json(url, "GET", timeout=timeout_s + 5)


def send(message, inline=None, parse_mode=None):
    payload = {
        "chat_id": OWNER_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True,
        "reply_markup": inline if inline else MENU,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    result = tg("sendMessage", payload, timeout=15)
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
    result = tg("editMessageText", payload, timeout=12)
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
        f"🚀 <b>AUTO MODE (GitHub v18)</b>\n"
        f"📈 Earned: <b>{earned:,.0f} coins</b>\n"
        f"✅ {ok_cnt} OK · ❌ {fail_cnt} fail · 👥 {n_acc} accounts\n"
        f"💰 Total: <b>{total_pts:,.0f} pts</b>\n"
        f"{wait_block}"
        f"{status_line}\n\n"
        f"📋 <b>Recent Activity</b>\n"
        f"<blockquote>{log_text}</blockquote>"
    )


def push_dashboard(force=False):
    now = time.monotonic()
    with dash_lock:
        if not force and (now - dash["last_edit"]) < 2.5:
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
    ts = now_ist().strftime("%H:%M")
    with dash_lock:
        dash["earned"] += float(earned_add)
        dash["ok"] += int(ok_add)
        dash["fail"] += int(fail_add)
        dash["logs"].append(f"{ts} {line}")
    push_dashboard(force=force)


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


def play_batch_round(phone, batch_size=3, stop_evt=None):
    """Ek round mein batch_size (default 3) plays khel kar total points return karta hai."""
    total_pts = 0.0
    total_score = 0.0
    last_bal = 0.0
    plays_ok = 0

    for i in range(batch_size):
        if stop_evt and stop_evt.is_set():
            if plays_ok > 0:
                break
            return {"ok": False, "reason": "STOPPED", "fatal": True}

        res = play_one_round(phone, stop_evt=stop_evt)
        if res.get("ok"):
            plays_ok += 1
            total_pts += float(res.get("points") or 0.0)
            total_score += float(res.get("score") or 0.0)
            last_bal = float(res.get("balance") or last_bal)
            if i < batch_size - 1:
                if stop_evt and stop_evt.wait(random.uniform(8.0, 15.0)):
                    break
        else:
            reason = res.get("reason", "Error")
            if plays_ok == 0:
                return res
            return {
                "ok": True,
                "score": total_score,
                "points": total_pts,
                "balance": last_bal,
                "plays_ok": plays_ok,
                "limit_after": (reason == "LIMIT_HIT"),
                "stop_after": (reason in ("STOPPED", "TOKEN_INVALID")),
            }

    return {
        "ok": True,
        "score": total_score,
        "points": total_pts,
        "balance": last_bal,
        "plays_ok": plays_ok,
        "limit_after": False,
        "stop_after": False,
    }


def account_auto_worker(phone, worker_id=1):
    rng = random.Random()
    base_tag = last4_phone(phone)
    with state_lock:
        w_cnt = max(1, int(state.get("workers_per_account", DEFAULT_WORKERS)))
    tag = f"{base_tag}[W{worker_id}]" if w_cnt > 1 else base_tag
    round_num = 1
    max_rounds = 10
    first_after_unlock = True

    while not auto_stop_event.is_set() and not shutdown_event.is_set():
        with state_lock:
            if not state.get("hourly_auto", False) or phone not in state.get("accounts", {}):
                break
            if not state["accounts"][phone].get("token"):
                break
            cur_w = max(1, int(state.get("workers_per_account", DEFAULT_WORKERS)))
        if worker_id > cur_w:
            break
        tag = f"{base_tag}[W{worker_id}]" if cur_w > 1 else base_tag

        if first_after_unlock:
            add_dash_log(f"{tag} → 🔁 Site unlocked! Auto-started R{round_num}/{max_rounds}")
            first_after_unlock = False

        res = play_batch_round(phone, batch_size=3, stop_evt=auto_stop_event)

        if res.get("ok"):
            with dash_lock:
                dash["waiting"].pop((phone, worker_id), None)
            pts_gain = int(res["points"])
            bal_now = int(res["balance"])
            add_dash_log(
                f"{tag} → ✅ R{round_num}/{max_rounds} Claimed +{pts_gain} coins (Bal: {bal_now})",
                earned_add=res["points"],
                ok_add=res.get("plays_ok", 1),
            )
            round_num = 1 if round_num >= max_rounds else round_num + 1

            if res.get("stop_after"):
                break
            if res.get("limit_after"):
                wait_sec = seconds_until_next_hour()
                resume_epoch = time.time() + wait_sec
                resume_hhmm = datetime.datetime.fromtimestamp(resume_epoch, tz=IST).strftime("%H:%M")
                with dash_lock:
                    dash["waiting"][(phone, worker_id)] = resume_epoch
                add_dash_log(f"{tag} → ⏳ Limit — resume in {fmt_wait(wait_sec)} ({resume_hhmm})")
                round_num = 1
                first_after_unlock = True
                if auto_stop_event.wait(wait_sec):
                    break
                with dash_lock:
                    dash["waiting"].pop((phone, worker_id), None)
                continue

            if auto_stop_event.wait(rng.uniform(2.5, 4.0)):
                break
        else:
            reason = res.get("reason", "Error")
            if reason == "STOPPED":
                break
            if reason == "TOKEN_INVALID":
                add_dash_log(f"{tag} → ❌ token expired — re-login needed", fail_add=1)
                break
            if reason == "LIMIT_HIT":
                wait_sec = seconds_until_next_hour()
                resume_epoch = time.time() + wait_sec
                resume_hhmm = datetime.datetime.fromtimestamp(resume_epoch, tz=IST).strftime("%H:%M")
                with dash_lock:
                    dash["waiting"][(phone, worker_id)] = resume_epoch
                add_dash_log(f"{tag} → ⏳ Limit — resume in {fmt_wait(wait_sec)} ({resume_hhmm})")
                round_num = 1
                first_after_unlock = True
                if auto_stop_event.wait(wait_sec):
                    break
                with dash_lock:
                    dash["waiting"].pop((phone, worker_id), None)
                continue

            rl = str(reason).lower()
            if "invalid" in rl:
                retry_delay = random.uniform(20.0, 35.0)
            elif "server" in rl or "http_5" in rl:
                retry_delay = random.uniform(15.0, 25.0)
            elif "quicker" in rl:
                retry_delay = random.uniform(8.0, 12.0)
            else:
                retry_delay = random.uniform(8.0, 15.0)
            add_dash_log(f"{tag} → ⚠️ retry ({int(retry_delay)}s): {str(reason)[:22]}", fail_add=1, force=False)
            if auto_stop_event.wait(retry_delay):
                break

    with dash_lock:
        dash["waiting"].pop((phone, worker_id), None)


def start_all_auto_workers(reset_dashboard=False):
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

    with state_lock:
        w_per_acc = max(1, int(state.get("workers_per_account", DEFAULT_WORKERS)))

    for ph in phones:
        for wid in range(1, w_per_acc + 1):
            key = (ph, wid)
            t = auto_threads.get(key)
            if t is None or not t.is_alive():
                nt = threading.Thread(target=account_auto_worker, args=(ph, wid), daemon=True)
                auto_threads[key] = nt
                nt.start()
                time.sleep(0.3)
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
        "🎮 Santa Catch GitHub Bot (Multi-Account v18)\n\n"
        "🚀 Auto Mode — sabhi accounts par 3-play batch round (R1/10) live dashboard ke sath.\n"
        "🎮 Play All — Auto Mode dashboard start/refresh karta hai.\n"
        "🎯 Single Play — sirf 1 game khelta hai (~34s), lock ke sath.\n"
        "➕ Add Account — 10-digit number + 4-digit WhatsApp OTP se naya account jodo.\n"
        "👥 Accounts — saved accounts dekho (delete: /del <last4>).\n"
        "💰 All Balances — live balance & ₹ value.\n"
        "👤 My Status — scheduler, IST time aur total plays.\n"
        "🎯 Max Score Alert — score cap set karo (default 200, max 2500).\n"
        "⚡ Workers — ek account par ek saath kitne plays/workers chalein (default 1, max 5).\n"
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
        send("👋 Santa Catch GitHub Bot v18 online!\nNeeche se option choose karo.")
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

    if pending == "workers":
        try:
            w_val = int(raw)
            if not 1 <= w_val <= 5:
                raise ValueError
        except ValueError:
            send("Valid number bhejo 1 se 5 ke beech, e.g. 1, 2 ya 3.")
            return
        with state_lock:
            state["workers_per_account"] = w_val
            state["pending"] = ""
            auto_on = bool(state.get("hourly_auto", False))
        save_state()
        if auto_on and active_phones():
            start_all_auto_workers(reset_dashboard=False)
        send(f"⚡ Workers per account set to {w_val} (default 1).")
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
        n_acc = len(active_phones())
        total_pts = total_balance_all()
        with state_lock:
            h_on = state.get("hourly_auto", False)
            tot_p = state.get("total_plays_done", 0)
            cap = state.get("max_score_alert", DEFAULT_ALERT)
        with dash_lock:
            d_ok = dash["ok"]
            d_fail = dash["fail"]
            d_earned = dash["earned"]
            d_wait = len(dash["waiting"])
        ts = now_ist().strftime("%d %b %Y, %I:%M:%S %p IST")
        send(
            "📊 Admin Analytics & Status (GitHub v18)\n"
            f"🕒 Time: {ts}\n"
            f"⚙️ Auto Mode: {'ON ✅' if h_on else 'OFF 🛑'}\n"
            f"👥 Active Accounts: {n_acc} (Waiting: {d_wait})\n"
            f"💰 Total Balance: {total_pts:,.1f} pts (₹{total_pts/100:,.2f})\n"
            f"📈 Session Earned: {d_earned:,.0f} coins\n"
            f"✅ OK: {d_ok} · ❌ Fail: {d_fail}\n"
            f"🎮 Total Plays Done: {tot_p}\n"
            f"🎯 Max Score Cap: {cap:g}\n"
            f"⚡ Workers / Account: {int(state.get('workers_per_account', DEFAULT_WORKERS))}\n"
            "⏱ Batch Delay: 8–15s | Invalid Backoff: 20–35s"
        )
    elif text in ("🎯 max score alert", "/setmax"):
        with state_lock:
            state["pending"] = "max"
        save_state()
        send("🎯 Max score cap bhejo (120 se 2500 tak, default 200):")
    elif text in ("⚡ workers", "/workers", "/worker"):
        with state_lock:
            cur_w = int(state.get("workers_per_account", DEFAULT_WORKERS))
            state["pending"] = "workers"
        save_state()
        send(f"⚡ Abhi har account par {cur_w} worker chal raha hai.\nNaya number bhejo (1 se 5 tak, default 1):")
    else:
        send("Unknown option. Tap ❓ Help.")


def _handle_signal(signum, frame):
    print(f"Signal {signum} received — saving state & exiting cleanly...", flush=True)
    shutdown_event.set()
    auto_stop_event.set()
    manual_stop_event.set()
    save_state()


def main():
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    wh = tg("deleteWebhook", {"drop_pending_updates": False}, timeout=12)
    print(f"deleteWebhook: {wh.get('ok')} ({wh.get('description', '')})", flush=True)
    print("Santa GitHub Actions Bot v18 started.", flush=True)

    ts = now_ist().strftime("%I:%M %p IST")
    n_acc = len(active_phones())
    send(
        f"🟢 GitHub Bot v18 online ({ts})\n"
        f"Saved Accounts: {n_acc} | Auto Mode: {'ON ✅' if state.get('hourly_auto') else 'OFF'} | Max Cap: {state.get('max_score_alert', DEFAULT_ALERT):g}"
    )
    if state.get("hourly_auto") and n_acc > 0:
        start_all_auto_workers(reset_dashboard=True)

    last_hb = time.time()
    while not shutdown_event.is_set():
        try:
            offset = int(state.get("last_update_id", 0)) + 1
            result = tg_get_updates(offset, timeout_s=10)
        except Exception as exc:
            print("Telegram polling exception:", repr(exc), flush=True)
            time.sleep(3)
            continue

        if result.get("ok"):
            updates = result.get("result", [])
            if updates:
                print(f"Received {len(updates)} update(s) (first id={updates[0].get('update_id')})", flush=True)
                for update in updates:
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
            elif time.time() - last_hb >= 60:
                last_hb = time.time()
                print(f"Polling alive (0 updates) @ {now_ist().strftime('%H:%M:%S IST')}", flush=True)
        else:
            print("Telegram polling error:", result, flush=True)
            time.sleep(3)

    save_state()
    print("Santa GitHub Bot v18 exited cleanly.", flush=True)


if __name__ == "__main__":
    main()
