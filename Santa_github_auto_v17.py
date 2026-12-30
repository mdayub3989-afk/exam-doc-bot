#!/usr/bin/env python3
"""
Santa Catch — GitHub Actions High-RAM Multi-Account Autonomous Bot (v19 - Santa v2 API).

Updates in v19:
- Integrated Santa Catch v2 Next.js Server Actions (`POST /play/game` with
  `ACTION_START`, `ACTION_PLAY`, and `ROUTER_TREE`) from `natural_santa_all_in_one.py`.
- Replaced random `gen_stats()` with the embedded `Sim` + `H=12` lookahead solver
  that simulates from the server `seed` and submits `trace: {"v": 1, "moves": ...}`.
- Added `_check_hourly_timer()` to read exact `plays_left`, `retry_after_seconds`,
  and `resets_at` from `home/`.
- Zero external dependencies (uses standard library `urllib`).
- Kept all v18.1 features: `play_batch_round()`, `last4_phone()` logs,
  per-round balance updates, `threading.RLock()`, HTTP GET `getUpdates`
  with `Connection: close`, startup `deleteWebhook`, and clean SIGINT/SIGTERM save.
"""
import datetime
import json
import math
import os
import random
import re
import signal
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

BASE = "https://rewards.naturalicecreams.in"
API = "https://api.famepilot.com/loyalty/public/"
GAME_URL = BASE + "/"
UA = (
    "Mozilla/5.0 (Linux; Android 15; SM-S938B) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Mobile Safari/537.36"
)
ACTION_START = "00fedc5343ae67308eccb67274cdb3581025906338"
ACTION_PLAY = "40c446939f8f8f7f1b839e861e9d4af703a1af6bb9"
ROUTER_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22(app)%22%2C%7B%22children%22%3A"
    "%5B%22play%22%2C%7B%22children%22%3A%5B%22game%22%2C%7B%22children%22%3A"
    "%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%2C162%5D%7D%2Cnull%2Cnull%2C98"
    "%5D%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C66%5D%7D%2Cnull%2Cnull%2C18%5D"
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


# -------------------- Embedded Santa Catch v2 Simulator --------------------

def _i32(x):
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x >= 0x80000000 else x


def _u32(x):
    return x & 0xFFFFFFFF


def _imul(a, b):
    return _i32(_i32(a) * _i32(b))


def _js_round(x):
    return math.floor(x + 0.5)


def _aT(e):
    return _js_round(100.0 * e) / 100.0


def _lerp(a, b, t):
    return a + (b - a) * t


def _default_config():
    return {
        "version": 0,
        "points": {"scoop": 1, "gold": 2, "coal": -1.5, "serve": 10},
        "combo_step": 4, "max_multiplier": 5, "max_stack": 4,
        "coal_floors_at_zero": True,
        "spawn": {"coal_chance": .15, "coal_from_s": 3, "gold_chance": .1, "gold_from_s": 5, "gold_speed_mult": 1.25},
        "rank_thresholds": [20, 45, 80],
    }


def _merge_config(e):
    aw = _default_config()
    if not e:
        return aw
    out = {**aw, **e}
    out["points"] = {**aw["points"], **(e.get("points") or {})}
    out["spawn"] = {**aw["spawn"], **(e.get("spawn") or {})}
    if not (isinstance(e.get("rank_thresholds"), list) and e.get("rank_thresholds")):
        out["rank_thresholds"] = aw["rank_thresholds"]
    return out


class Sim:
    def __init__(self, seed, seconds=30, tick_rate=60, config=None, demo=False):
        self.tickRate = tick_rate
        self.dt = 1.0 / tick_rate
        self.total = 10**9 if demo else _js_round(seconds * tick_rate)
        self.cfg = _merge_config(config) if config else _default_config()
        self.demo = demo
        self._s = _i32(seed)
        self.moves = []
        self.items = []
        self.tick = 0
        self.stacked = 0
        self.spawnT = _js_round((0.5 if demo else 1.2) * tick_rate)
        self.tally = {
            "score": 0, "combo": 0, "topStreak": 0, "serves": 0,
            "catches": 0, "scoops": 0, "golds": 0, "coalHits": 0, "misses": 0,
        }
        self.nextId = 0

    def rng(self):
        s = _i32(self._s + 0x6D2B79F5)
        self._s = s
        e = _imul(_i32(s ^ (_u32(s) >> 15)), _i32(1 | s))
        old = e
        e2 = _i32(old + _imul(_i32(old ^ (_u32(old) >> 7)), _i32(61 | old)))
        e3 = _i32(e2 ^ old)
        return _u32(_i32(e3 ^ (_u32(e3) >> 14))) / 4294967296.0

    @property
    def done(self):
        return self.tick >= self.total

    def results(self):
        t = self.tally
        return {
            "score": t["score"], "scoops": t["scoops"], "golds": t["golds"],
            "coal_hits": t["coalHits"], "serves": t["serves"],
            "top_streak": t["topStreak"], "misses": t["misses"],
        }

    def fallen(self, vy, age):
        return math.floor(vy * age / self.tickRate)

    def spawn_due(self, e, events):
        self.spawnT -= 1
        if self.spawnT > 0:
            return
        i = self.tick + 1
        n = 0.3 if self.demo else i / self.total
        r = self.rng()
        s = self.rng()
        arrs = [[self.rng() for _ in range(5)] for _ in range(3)]
        self.spawnT = _js_round(_lerp(.85, .36, n) * (.8 + .4 * r) * (1.5 if self.demo else 1) * self.tickRate)
        o = 3 if ((not self.demo) and i > 10 * self.tickRate and s < .18) else 1
        for arr in arrs[:o]:
            self.spawn(e, i, arr, events)

    def spawn(self, e, t, arr, events):
        i, n, r, s, a = arr
        l = self.cfg["spawn"]
        h = self.tickRate
        c = "scoop"
        if (not self.demo) and t > l["coal_from_s"] * h and i < l["coal_chance"]:
            c = "coal"
        elif (not self.demo) and t > l["gold_from_s"] * h and i > 1 - l["gold_chance"]:
            c = "gold"
        u = 0.27 if self.demo else t / self.total
        if n < .4:
            x = max(-430, min(430, e + _js_round(600 * r) - 300))
        else:
            x = _js_round(860 * r) - 430
        d = {
            "id": self.nextId, "type": c, "x": x, "y": 1840,
            "vy": _js_round(_lerp(540, 900, u) * (.9 + .25 * s) * (l["gold_speed_mult"] if c == "gold" else 1)),
            "ph": 6 * a, "age": 0,
        }
        self.nextId += 1
        self.items.append(d)
        events.append({"kind": "spawn", "item": d})

    def catch_item(self, item, active, events):
        n = 0
        if item["type"] == "coal":
            if active:
                tt = self.tally
                sc = _aT(tt["score"] + self.cfg["points"]["coal"])
                if self.cfg["coal_floors_at_zero"] and sc < 0:
                    sc = 0
                tt["combo"] = 0
                tt["score"] = sc
                tt["coalHits"] += 1
            self.stacked = max(0, self.stacked - 1)
        else:
            if active:
                tt = self.tally
                combo = tt["combo"] + 1
                mult = min(1 + math.floor(combo / self.cfg["combo_step"]), self.cfg["max_multiplier"])
                r = _aT(self.cfg["points"][item["type"]] * mult)
                tt["combo"] = combo
                tt["topStreak"] = max(tt["topStreak"], combo)
                tt["score"] = _aT(tt["score"] + r)
                tt["catches"] += 1
                if item["type"] == "scoop":
                    tt["scoops"] += 1
                if item["type"] == "gold":
                    tt["golds"] += 1
                n = r
            self.stacked += 1
        events.append({"kind": "catch", "item": item, "points": n})
        if self.stacked >= self.cfg["max_stack"]:
            self.stacked = 0
            if active:
                self.tally["serves"] += 1
                self.tally["score"] = _aT(self.tally["score"] + self.cfg["points"]["serve"])
            events.append({"kind": "serve"})

    def step(self, e):
        events = []
        i = not self.done
        n = i and not self.demo
        if i:
            if (not self.demo) and (not self.moves or e != self.moves[-1][1]):
                self.moves.append([self.tick, e])
            self.spawn_due(e, events)
        for idx in range(len(self.items) - 1, -1, -1):
            r = self.items[idx]
            s = r["y"]
            r["y"] -= self.fallen(r["vy"], r["age"] + 1) - self.fallen(r["vy"], r["age"])
            r["age"] += 1
            a = 530 + 85 * self.stacked
            if s > a and r["y"] <= a and 90 > abs(r["x"] - e):
                self.items.pop(idx)
                self.catch_item(r, n, events)
            elif r["y"] < 45:
                self.items.pop(idx)
                if n and r["type"] != "coal":
                    self.tally["combo"] = 0
                    self.tally["misses"] += 1
                events.append({"kind": "miss", "item": r})
        if i:
            self.tick += 1
        return events


def _clone_sim(s):
    n = Sim.__new__(Sim)
    n.tickRate = s.tickRate; n.dt = s.dt; n.total = s.total; n.cfg = s.cfg
    n.demo = s.demo; n._s = s._s
    n.moves = list(s.moves)
    n.items = [dict(it) for it in s.items]
    n.tick = s.tick; n.stacked = s.stacked; n.spawnT = s.spawnT
    n.tally = dict(s.tally); n.nextId = s.nextId
    return n


def _cross_eta(s, it):
    a = 530 + 85 * s.stacked
    if it["y"] <= a:
        return None
    y = it["y"]; age = it["age"]; vy = it["vy"]
    base = s.fallen(vy, age)
    k = 1
    while True:
        ny = y - (s.fallen(vy, age + k) - base)
        if ny <= a:
            return k
        k += 1
        if k > 400:
            return None


def _greedy_step(s, spd):
    e = s.moves[-1][1] if s.moves else 0
    a = 530 + 85 * s.stacked
    crossing = []
    for it in s.items:
        ny = it["y"] - (s.fallen(it["vy"], it["age"] + 1) - s.fallen(it["vy"], it["age"]))
        if it["y"] > a and ny <= a:
            crossing.append(it)
    target = None
    if crossing:
        non_coal = [it for it in crossing if it["type"] != "coal"]
        coals = [it for it in crossing if it["type"] == "coal"]
        if non_coal:
            non_coal.sort(key=lambda it: 0 if it["type"] == "gold" else 1)
            tx = non_coal[0]["x"]
            cand = None
            for off in (0, 20, -20, 40, -40, 60, -60, 80, -80):
                ex = max(-430, min(430, tx + off))
                if abs(ex - tx) < 90 and all(abs(ex - c["x"]) >= 90 for c in coals):
                    cand = ex; break
            target = tx if cand is None else cand
        elif coals:
            c = coals[0]
            target = max(-430, min(430, c["x"] + (95 if c["x"] <= 0 else -95)))
            if abs(target - c["x"]) < 90:
                target = max(-430, min(430, c["x"] + 95))
    if target is None:
        best = None
        for it in s.items:
            if it["type"] == "coal":
                continue
            eta = _cross_eta(s, it)
            if eta is not None and (best is None or eta < best[0]):
                best = (eta, it)
        target = best[1]["x"] if best is not None else 0
    d = target - e
    if d > spd:
        return e + spd
    if d < -spd:
        return e - spd
    return max(-430, min(430, e + d))


def _eval_cand(s, e, spd, H):
    c = _clone_sim(s)
    c.step(e)
    for _ in range(H):
        if c.done:
            break
        c.step(_greedy_step(c, spd))
    t = c.tally
    return t["score"] + 0.25 * t["combo"] - 3.0 * t["misses"]


def _choose_e(s, spd, H=12):
    e = s.moves[-1][1] if s.moves else 0
    cands = {e, max(-430, e - spd), min(430, e + spd), max(-430, e - spd // 2), min(430, e + spd // 2)}
    for it in s.items:
        tx = max(-430, min(430, it["x"]))
        if abs(tx - e) <= spd:
            cands.add(tx)
        cands.add(max(-430, min(430, e + (spd if tx > e else -spd))))
    best_e, best_v = e, -1e18
    for cand in cands:
        v = _eval_cand(s, cand, spd, H)
        if v > best_v:
            best_v, best_e = v, cand
    return best_e


def play_sim(seed, seconds=30, tick_rate=60, config=None, spd=24, H=12):
    s = Sim(seed, seconds=seconds, tick_rate=tick_rate, config=config)
    while not s.done:
        s.step(_choose_e(s, spd, H))
    return s


# -------------------- Helpers & State --------------------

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


def request_raw(url, method="POST", headers=None, raw_bytes=b"", timeout=25):
    h = dict(headers or {})
    h.setdefault("Connection", "close")
    req = urllib.request.Request(url, data=raw_bytes, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, str(exc)


def game_api(path, device_id, token="", method="GET", body=None):
    headers = {
        "X-Device-Id": device_id,
        "X-Loyalty-Domain": "rewards.naturalicecreams.in",
        "User-Agent": UA,
        "Origin": BASE,
        "Referer": GAME_URL,
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    return request_json(API + path, method, headers, body, timeout=20)


def rsc_game_headers(action, token, dev_id):
    return {
        "Host": "rewards.naturalicecreams.in",
        "next-action": action,
        "next-router-state-tree": ROUTER_TREE,
        "User-Agent": UA,
        "Accept": "text/x-component",
        "Content-Type": "text/plain;charset=UTF-8",
        "Origin": BASE,
        "Referer": BASE + "/play/game",
        "X-Requested-With": "mark.via.gp",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
        "Cookie": f"loyalty_device={dev_id}; loyalty_token={token}",
    }


def parse_rsc_data(text):
    for line in (text or "").splitlines():
        m = re.match(r"^\d+:(.*)$", line)
        if not m:
            continue
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict) and "ok" in obj:
                return obj
        except Exception:
            pass
    return None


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
    keywords = ("used your", "for this hour", "next plays from", "hourly limit", "limit reached", "already")
    return any(k in t for k in keywords)


def is_not_found_err(resp_or_msg):
    if isinstance(resp_or_msg, dict):
        code = str(resp_or_msg.get("code") or "").lower()
        msg = str(resp_or_msg.get("message") or "").lower()
        return code == "http_404" or "not found" in msg
    t = str(resp_or_msg or "").lower()
    return "http_404" in t or "not found" in t


def seconds_until_next_hour(jitter_min=10, jitter_max=25):
    now = now_ist()
    next_hr = (now + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    wait = (next_hr - now).total_seconds()
    return max(20.0, wait + random.uniform(jitter_min, jitter_max))


def check_hourly_timer(device_id, token):
    """Returns (left_plays, max_plays, wait_seconds, next_ist_str, balance)."""
    try:
        hd = game_api("home/", device_id, token)
        if not hd.get("success"):
            return 10, 10, 0, "", 0.0
        d = hd["data"]
        bal = float((d.get("points") or {}).get("balance") or 0)
        sc = d.get("santa_catch") or {}
        hl = sc.get("hourly_limit") or {}
        max_p = int(hl.get("max") or 10)
        left = hl.get("plays_left")
        ra = int(hl.get("retry_after_seconds") or 0)
        resets_at = hl.get("resets_at")
        next_str = ""
        if resets_at:
            try:
                dt = datetime.datetime.fromisoformat(resets_at)
                next_str = dt.astimezone(IST).strftime("%I:%M %p IST").lstrip("0")
                if ra <= 0:
                    ra = max(0, int((dt.astimezone(datetime.timezone.utc) - datetime.datetime.now(datetime.timezone.utc)).total_seconds()))
            except Exception:
                pass
        if hl.get("enabled") and (left == 0 or ra > 0):
            return 0, max_p, max(5, ra + 3), next_str, bal
        return int(left if left is not None else max_p), max_p, 0, next_str, bal
    except Exception:
        return 10, 10, 0, "", 0.0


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
        f"🚀 <b>AUTO MODE (GitHub v19 · Santa v2)</b>\n"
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
    """Plays 1 round using Santa Catch v2 Next.js Server Actions + H=12 solver."""
    with state_lock:
        acc = state["accounts"].get(phone)
        if not acc or not acc.get("token"):
            return {"ok": False, "reason": "Token missing", "fatal": True}
        token = acc["token"]

    dev = str(uuid.uuid4())
    status, text = request_raw(
        BASE + "/play/game",
        method="POST",
        headers=rsc_game_headers(ACTION_START, token, dev),
        raw_bytes=b"[]",
        timeout=20,
    )
    obj = parse_rsc_data(text)
    if not obj or not obj.get("ok"):
        err = str((obj or {}).get("message") or (obj or {}).get("code") or f"http_{status}")
        if status == 404 or is_not_found_err(err):
            return {"ok": False, "reason": "ENDPOINT_NOT_FOUND", "fatal": True}
        if "token" in err.lower() and "invalid" in err.lower():
            return {"ok": False, "reason": "TOKEN_INVALID", "fatal": True}
        if is_hourly_limit_msg(err):
            return {"ok": False, "reason": "LIMIT_HIT", "fatal": True}
        return {"ok": False, "reason": err, "fatal": False}

    d = obj["data"]
    secs = float(d.get("seconds", 30))
    tick = int(d.get("tick_rate", 60))
    gver = int(d.get("game_version", 2))

    t0 = time.monotonic()
    s = play_sim(int(d["seed"]), seconds=secs, tick_rate=tick, config=d.get("config"), spd=24, H=12)
    res = s.results()
    el = time.monotonic() - t0

    wait_s = max(0.8, (secs + 2.0) - el)
    if stop_evt and stop_evt.wait(wait_s):
        return {"ok": False, "reason": "STOPPED", "fatal": True}
    elif not stop_evt:
        time.sleep(wait_s)

    payload = {
        **res,
        "session": d["session"],
        "game_version": gver,
        "trace": {"v": 1, "moves": s.moves},
    }
    body = json.dumps([payload], separators=(",", ":")).encode("utf-8")
    status2, text2 = request_raw(
        BASE + "/play/game",
        method="POST",
        headers=rsc_game_headers(ACTION_PLAY, token, dev),
        raw_bytes=body,
        timeout=30,
    )
    obj2 = parse_rsc_data(text2)
    if obj2 and obj2.get("ok"):
        pd = obj2.get("data") or {}
        sc = float(pd.get("score") or res["score"])
        pts_gain = float(pd.get("points") or 100.0)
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

    err2 = str((obj2 or {}).get("message") or (obj2 or {}).get("code") or f"http_{status2}")
    if status2 == 404 or is_not_found_err(err2):
        return {"ok": False, "reason": "ENDPOINT_NOT_FOUND", "fatal": True}
    if is_hourly_limit_msg(err2):
        return {"ok": False, "reason": "LIMIT_HIT", "fatal": True}
    return {"ok": False, "reason": err2, "fatal": False}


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
                if stop_evt and stop_evt.wait(random.uniform(2.0, 4.0)):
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
                "stop_after": (reason in ("STOPPED", "TOKEN_INVALID", "ENDPOINT_NOT_FOUND")),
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
            acc = state["accounts"][phone]
            if not acc.get("token"):
                break
            token = acc["token"]
            cur_w = max(1, int(state.get("workers_per_account", DEFAULT_WORKERS)))
        if worker_id > cur_w:
            break
        tag = f"{base_tag}[W{worker_id}]" if cur_w > 1 else base_tag

        # Exact hourly timer check from home/
        left_p, max_p, wait_sec, next_str, bal = check_hourly_timer(str(uuid.uuid4()), token)
        max_rounds = max_p
        if wait_sec > 0:
            resume_epoch = time.time() + wait_sec
            with dash_lock:
                dash["waiting"][(phone, worker_id)] = resume_epoch
            at_info = f" ({next_str})" if next_str else ""
            add_dash_log(f"{tag} → ⏳ Limit ({max_p}/{max_p}) — resume in {fmt_wait(wait_sec)}{at_info}")
            round_num = 1
            first_after_unlock = True
            if auto_stop_event.wait(wait_sec):
                break
            with dash_lock:
                dash["waiting"].pop((phone, worker_id), None)
            continue

        if first_after_unlock:
            add_dash_log(f"{tag} → 🔁 Site unlocked! Auto-started ({left_p}/{max_p} left)")
            first_after_unlock = False

        res = play_batch_round(phone, batch_size=min(3, max(1, left_p)), stop_evt=auto_stop_event)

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

            if auto_stop_event.wait(rng.uniform(1.5, 3.0)):
                break
        else:
            reason = res.get("reason", "Error")
            if reason == "STOPPED":
                break
            if reason == "TOKEN_INVALID":
                add_dash_log(f"{tag} → ❌ token expired — re-login needed", fail_add=1)
                break
            if reason == "ENDPOINT_NOT_FOUND" or is_not_found_err(reason):
                add_dash_log(f"{tag} → 🛑 Game endpoint 404 (Not found) — stopped", fail_add=1)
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
        send(f"🎯 Single Play (Santa v2) started for {mask_phone(phone)} (~33s)...")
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
        "🎮 Santa Catch GitHub Bot (Multi-Account v19 · Santa v2)\n\n"
        "🚀 Auto Mode — Santa v2 solver + exact hourly timer, live dashboard ke sath.\n"
        "🎮 Play All — Auto Mode dashboard start/refresh karta hai.\n"
        "🎯 Single Play — sirf 1 game khelta hai (~33s), lock ke sath.\n"
        "➕ Add Account — 10-digit number + 4-digit WhatsApp OTP se naya account jodo.\n"
        "👥 Accounts — saved accounts dekho (delete: /del <last4>).\n"
        "💰 All Balances — live balance & ₹ value.\n"
        "👤 My Status — scheduler, IST time aur total plays.\n"
        "🎯 Max Score Alert — score cap set karo (default 200, max 2500).\n"
        "⚡ Workers — ek account par ek saath kitne workers chalein (default 1, max 5).\n"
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
        send("👋 Santa Catch GitHub Bot v19 (Santa v2) online!\nNeeche se option choose karo.")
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
            "📊 Admin Analytics & Status (GitHub v19 · Santa v2)\n"
            f"🕒 Time: {ts}\n"
            f"⚙️ Auto Mode: {'ON ✅' if h_on else 'OFF 🛑'}\n"
            f"👥 Active Accounts: {n_acc} (Waiting: {d_wait})\n"
            f"💰 Total Balance: {total_pts:,.1f} pts (₹{total_pts/100:,.2f})\n"
            f"📈 Session Earned: {d_earned:,.0f} coins\n"
            f"✅ OK: {d_ok} · ❌ Fail: {d_fail}\n"
            f"🎮 Total Plays Done: {tot_p}\n"
            f"🎯 Max Score Cap: {cap:g}\n"
            f"⚡ Workers / Account: {int(state.get('workers_per_account', DEFAULT_WORKERS))}\n"
            "🧩 Solver: Embedded Sim (H=12 lookahead)"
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
    print("Santa GitHub Actions Bot v19 (Santa v2) started.", flush=True)

    ts = now_ist().strftime("%I:%M %p IST")
    n_acc = len(active_phones())
    send(
        f"🟢 GitHub Bot v19 (Santa v2) online ({ts})\n"
        f"Saved Accounts: {n_acc} | Auto Mode: {'ON ✅' if state.get('hourly_auto') else 'OFF'} | Solver: H=12"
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
    print("Santa GitHub Bot v19 exited cleanly.", flush=True)


if __name__ == "__main__":
    main()
