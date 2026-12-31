# Requires: pip install pyTelegramBotAPI requests
import base64
import hashlib
import html
import json
import math
import os
import random
import secrets
import threading
import time

import requests
import telebot
from telebot import types

# ================= CONFIG =================
BOT_TOKEN = os.getenv("CUTIE_BOT_TOKEN") or "8856833413:AAF0Z-CTmA-H1s0MDrlfoXhx2WBg1ekRBpI"
SUPABASE_URL = "https://accounts.cutiepage.in"
GAMES_URL = "https://games.cutiepage.in"

SUPABASE_ANON_KEY = (
    os.getenv("CUTIE_ANON_KEY")
    or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiIsImlzcyI6InN1cGFiYXNlIiwiaWF0IjoxNzYxNjI5OTY0LCJleHAiOjE5MTkzODk5NjR9._hiOD7XtuHsys4J3xHwUCzq_gMCOQeJ9cz8I_PT3Pn0"
)
DEFAULT_CAPTCHA_TOKEN = (os.getenv("CAPTCHA_TOKEN") or "").strip()

UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)

# In-memory user sessions (open to all users — no admin restriction)
SESSIONS: dict[int, dict] = {}
LOCK = threading.Lock()

# Buttons
BTN_LOGIN = "📧 Email Login"
BTN_COOKIE = "🍪 Cookie Login"
BTN_BOARD = "🏆 Leaderboard"
BTN_AUTO = "🤖 Auto Play & Submit"
BTN_RUN = "🎮 Start Run"
BTN_SUBMIT = "📤 Submit Score"
BTN_STATUS = "👤 My Status"
BTN_LOGOUT = "🚪 Logout"

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)


# ================= EXACT CUTIE DASH ENGINE (from 8428 JS module 221 & 6476) =================
DT = 1.0 / 60.0
LANE_WIDTH = 2.2
PLAYER_H = 1.4
SLIDE_H = 0.6
PICKUP_Y = 0.75
OBS_D = {"low": 0.4, "high": 0.25, "block": 0.8}
OBS_Y1 = {"low": 0.7, "high": 1.5, "block": 2.3}
POWER_TICKS = {"boots": 600, "hat": 420, "rocket": 270}
POWER_Y = {"hat": 2.8, "rocket": 3.4}
LANE_STEP = 2.2 / 6.0


def _i32(x: int) -> int:
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x & 0x80000000 else x


def _imul(a: int, b: int) -> int:
    return _i32(((a & 0xFFFFFFFF) * (b & 0xFFFFFFFF)) & 0xFFFFFFFF)


def _lane_x(lane: int) -> float:
    return (lane - 1) * LANE_WIDTH


def _speed_at(tick: int) -> float:
    # tick <= 7200: ramps 11 -> 24 over 2 minutes
    if tick <= 7200:
        return 11.0 + 13.0 * tick / 7200.0
    # tick > 7200: +0.04 per second continuously
    return 24.0 + (tick - 7200) * DT * 0.04


class DashSim:
    def __init__(self, seed: int):
        self.tick = 0
        self.z = 0.0
        self.zPrev = 0.0
        self.speed = 11.0
        self.x = 0.0
        self.xPrev = 0.0
        self.lane = 1
        self.y = 0.0
        self.yPrev = 0.0
        self.vy = 0.0
        self.slideTicks = 0
        self.hearts = 0
        self.dead = False
        self.deadBy = -1
        self.obstacles = []
        self.heartsAhead = []
        self.pickups = []
        self.power = None
        self.powerTicks = 0
        self.safeTicks = 0
        self.rng = _i32(seed)
        self.nextRowZ = 45.0
        self.nextId = 1
        self.jumpBuffer = 0
        self.slideQueued = False
        self.lastPickupZ = 0.0
        self.revives = 0
        self._spawn()

    def _rand(self) -> float:
        self.rng = _i32(self.rng + 0x6D2B79F5)
        t = self.rng
        t = _imul(t ^ ((t & 0xFFFFFFFF) >> 15), t | 1)
        t = _i32(t ^ _i32(t + _imul(t ^ ((t & 0xFFFFFFFF) >> 7), t | 61)))
        return ((t ^ ((t & 0xFFFFFFFF) >> 14)) & 0xFFFFFFFF) / 4294967296.0

    def _flying(self) -> bool:
        return self.power in ("hat", "rocket")

    def score(self) -> int:
        return math.floor(self.z) + 10 * self.hearts

    def _spawn(self) -> None:
        while self.nextRowZ < self.z + 140.0:
            t = self.nextRowZ
            i = min(1.0, max(0.0, (self.speed - 11.0) / 20.0))
            a = self._rand()
            r = 3 if a < 0.1 + 0.25 * i else (2 if a < 0.55 + 0.2 * i else 1)
            s = -1 if r == 3 else int(math.floor(3.0 * self._rand()))
            l = int(math.floor(3.0 * self._rand()))
            c = 0
            u = []
            for lane_i in range(3):
                if (lane_i != l) if r == 1 else (lane_i == s):
                    continue
                ak = self._rand()
                kind = "low" if ak < 0.4 else ("high" if ak < 0.7 else "block")
                if kind == "block":
                    c += 1
                    if c == 3:
                        kind = "low"
                look = int(math.floor(self._rand() * 3))
                d = {"id": self.nextId, "kind": kind, "look": look, "lane": lane_i, "z": t}
                self.nextId += 1
                u.append(d)
                self.obstacles.append(d)

            d_gap = max(0.45, 1.2 - 0.035 * (self.speed - 11.0)) + 0.45 * self._rand()
            h = max(9.0, self.speed * d_gap)

            p = next((o for o in u if o["kind"] == "low"), None)
            if p is not None and self._rand() < 0.5:
                for hi in range(-2, 3):
                    self.heartsAhead.append({
                        "id": self.nextId, "lane": p["lane"], "z": t + 2 * hi,
                        "y": 0.9 + 1.1 * (1 - hi * hi / 4.0), "taken": False
                    })
                    self.nextId += 1

            k = min(5, int(math.floor((h - 8.0) / 2.0)))
            if k >= 3 and self._rand() < 0.7:
                hi_lane = int(math.floor(3.0 * self._rand()))
                for n in range(k):
                    self.heartsAhead.append({
                        "id": self.nextId, "lane": hi_lane, "z": t + 5 + 2 * n,
                        "y": 0.9, "taken": False
                    })
                    self.nextId += 1

            if t >= 200.0 and (t - self.lastPickupZ) >= 250.0 and self._rand() < 0.15:
                pi = self._rand()
                pkind = "boots" if pi < 0.4 else ("hat" if pi < 0.75 else "rocket")
                self.pickups.append({
                    "id": self.nextId, "kind": pkind,
                    "lane": int(math.floor(3.0 * self._rand())),
                    "z": t + h / 2.0, "taken": False
                })
                self.nextId += 1
                self.lastPickupZ = t

            self.nextRowZ = t + h

    def _jump(self) -> None:
        self.vy = 15.0 if self.power == "boots" else 10.0
        self.slideTicks = 0
        self.slideQueued = False
        self.jumpBuffer = 0

    def _slide(self) -> None:
        self.slideTicks = 38

    def step(self, actions: list[int]) -> None:
        if self.dead:
            return
        self.xPrev = self.x
        self.yPrev = self.y
        self.zPrev = self.z

        for act in actions:
            if act in (0, 1):
                nl = self.lane + (-1 if act == 0 else 1)
                if 0 <= nl <= 2:
                    self.lane = nl
            elif not self._flying():
                if act == 2:
                    if self.y > 0:
                        self.jumpBuffer = 9
                    else:
                        self._jump()
                elif act == 3:
                    if self.y > 0:
                        self.vy = min(self.vy, -22.0)
                        self.slideQueued = True
                    else:
                        self._slide()

        self.tick += 1
        self.speed = _speed_at(self.tick)
        self.z += self.speed * DT * (1.75 if self.power == "rocket" else 1.0)

        target_x = _lane_x(self.lane)
        dx = target_x - self.x
        if dx > LANE_STEP:
            self.x += LANE_STEP
        elif dx < -LANE_STEP:
            self.x -= LANE_STEP
        else:
            self.x = target_x

        if self._flying():
            ty = POWER_Y[self.power]
            self.vy = 0.0
            self.y = self.y + 0.15 if self.y + 0.15 < ty else ty
        elif self.y > 0 or self.vy > 0:
            self.vy -= 32.0 * DT
            self.y += self.vy * DT
            if self.y <= 0:
                self.y = 0.0
                self.vy = 0.0
                if self.jumpBuffer > 0:
                    self._jump()
                elif self.slideQueued:
                    self._slide()
                self.slideQueued = False
        elif self.slideTicks > 0:
            self.slideTicks -= 1

        if self.jumpBuffer > 0:
            self.jumpBuffer -= 1
        if self.safeTicks > 0:
            self.safeTicks -= 1
        if self.powerTicks > 0:
            self.powerTicks -= 1

        if self.power is not None and self.powerTicks == 0 and not (self.power == "boots" and self.y > 0):
            if self._flying():
                self.safeTicks = 75
            self.power = None
            self.powerTicks = 0

        self._spawn()

        z0 = self.zPrev - 0.3
        z1 = self.z + 0.3
        head_y = self.y + (SLIDE_H if self.slideTicks > 0 else PLAYER_H)
        immune = self._flying() or self.safeTicks > 0

        if not immune:
            for obs in self.obstacles:
                d = OBS_D[obs["kind"]]
                if obs["z"] - d > z1:
                    break
                if obs["z"] + d < z0:
                    continue
                rx = self.x - _lane_x(obs["lane"])
                if not (-1.0 < rx < 1.0):
                    continue
                kind = obs["kind"]
                if kind == "low" and self.y >= 0.55:
                    continue
                if kind == "high" and head_y <= 0.95:
                    continue
                if self.power == "boots" and self.y >= OBS_Y1[kind]:
                    continue
                self.dead = True
                self.deadBy = obs["id"]
                return

        cy = self.y + (SLIDE_H if self.slideTicks > 0 else PLAYER_H) / 2.0
        for h in self.heartsAhead:
            if h["z"] - 0.6 > z1:
                break
            if h["taken"] or h["z"] + 0.6 < z0:
                continue
            if abs(self.x - _lane_x(h["lane"])) < 1.0 and abs(cy - h["y"]) <= 1.1:
                h["taken"] = True
                self.hearts += 1

        for pk in self.pickups:
            if pk["z"] - 0.6 > z1:
                break
            if pk["taken"] or pk["z"] + 0.6 < z0:
                continue
            if abs(self.x - _lane_x(pk["lane"])) < 1.0 and abs(cy - PICKUP_Y) <= 1.1:
                pk["taken"] = True
                kind = pk["kind"]
                self.power = kind
                self.powerTicks = POWER_TICKS[kind]
                if kind in ("hat", "rocket"):
                    self.slideTicks = 0
                    self.slideQueued = False
                    self.jumpBuffer = 0
                    dist = POWER_TICKS[kind] * DT * _speed_at(self.tick + POWER_TICKS[kind]) * (1.75 if kind == "rocket" else 1.0)
                    ln = self.lane
                    cnt = 0
                    sz = self.z + 14.0
                    while sz < self.z + dist - 12.0:
                        if cnt > 0 and cnt % 6 == 0:
                            ln = min(2, max(0, ln + int(math.floor(3.0 * self._rand())) - 1))
                        self.heartsAhead.append({
                            "id": self.nextId, "lane": ln, "z": sz,
                            "y": POWER_Y[kind] + 0.7, "taken": False
                        })
                        self.nextId += 1
                        sz += 4.0
                        cnt += 1
                    self.heartsAhead.sort(key=lambda item: item["z"])

        cut = self.z - 12.0
        while self.obstacles and self.obstacles[0]["z"] < cut:
            self.obstacles.pop(0)
        while self.heartsAhead and self.heartsAhead[0]["z"] < cut:
            self.heartsAhead.pop(0)
        while self.pickups and self.pickups[0]["z"] < cut:
            self.pickups.pop(0)


def _clone_sim(sim: DashSim) -> DashSim:
    c = DashSim.__new__(DashSim)
    c.tick = sim.tick
    c.z = sim.z
    c.zPrev = sim.zPrev
    c.speed = sim.speed
    c.x = sim.x
    c.xPrev = sim.xPrev
    c.lane = sim.lane
    c.y = sim.y
    c.yPrev = sim.yPrev
    c.vy = sim.vy
    c.slideTicks = sim.slideTicks
    c.hearts = sim.hearts
    c.dead = sim.dead
    c.deadBy = sim.deadBy
    c.obstacles = sim.obstacles[:]
    c.heartsAhead = [h.copy() for h in sim.heartsAhead]
    c.pickups = [p.copy() for p in sim.pickups]
    c.power = sim.power
    c.powerTicks = sim.powerTicks
    c.safeTicks = sim.safeTicks
    c.rng = sim.rng
    c.nextRowZ = sim.nextRowZ
    c.nextId = sim.nextId
    c.jumpBuffer = sim.jumpBuffer
    c.slideQueued = sim.slideQueued
    c.lastPickupZ = sim.lastPickupZ
    c.revives = sim.revives
    return c


def _rollout_survives(sim: DashSim, first_act: int | None, horizon: int) -> tuple[bool, int, DashSim]:
    """Simulate taking `first_act` now and coasting for `horizon` ticks.
    Returns (survived_all, ticks_survived, end_state).
    """
    c = _clone_sim(sim)
    c.step([] if first_act is None else [first_act])
    if c.dead:
        return False, 0, c
    survived = 1
    for _ in range(horizon - 1):
        c.step([])
        if c.dead:
            return False, survived, c
        survived += 1
    return True, survived, c


def _eval_end_state(end_sim: DashSim, base_hearts: int, base_power: str | None) -> float:
    """Score a surviving rollout end-state: prefer center lane, power-ups, hearts, and grounded stability."""
    val = 0.0
    if end_sim.lane == 1:
        val += 3.0  # center lane has 2 escape routes
    if end_sim.power is not None and end_sim.power != base_power:
        val += 25.0 if end_sim.power in ("rocket", "hat") else 10.0
    val += (end_sim.hearts - base_hearts) * 1.5
    if end_sim.y <= 0.01:
        val += 0.5  # grounded gives full action options
    return val


def _valid_candidates(sim: DashSim) -> list[int]:
    cands = []
    # Prefer moving toward center lane first when tie-breaking
    if sim.lane == 0:
        cands.append(1)
    elif sim.lane == 2:
        cands.append(0)
    else:
        cands.extend([0, 1])
    if sim.y <= 0.01:
        cands.append(2)
        if sim.slideTicks == 0:
            cands.append(3)
    else:
        cands.append(3)  # fast-fall / queued slide
    return cands


def _pick_best_move(sim: DashSim, horizon: int) -> int | None:
    """Score-based 1-step rollout + flexible multi-gap (2, 5, 9) 2-step planner."""
    ok_idle, surv_idle, end_idle = _rollout_survives(sim, None, horizon)
    if ok_idle:
        # Even if idle is safe, check if a quick lane move grabs a power-up safely
        if sim.pickups:
            best_pk_act = None
            best_pk_val = _eval_end_state(end_idle, sim.hearts, sim.power)
            for cand in (0, 1):
                if (cand == 0 and sim.lane == 0) or (cand == 1 and sim.lane == 2):
                    continue
                ok_c, _, end_c = _rollout_survives(sim, cand, horizon)
                if ok_c and end_c.power is not None and end_c.power != sim.power:
                    v = _eval_end_state(end_c, sim.hearts, sim.power)
                    if v > best_pk_val:
                        best_pk_val = v
                        best_pk_act = cand
            if best_pk_act is not None:
                return best_pk_act
        return None

    candidates = _valid_candidates(sim)
    best_safe_act = None
    best_safe_val = -1e9
    best_act = None
    best_surv = surv_idle

    # Pass 1: evaluate ALL single moves and pick the highest-scoring safe one
    for cand in candidates:
        ok, surv, end_c = _rollout_survives(sim, cand, horizon)
        if ok:
            v = _eval_end_state(end_c, sim.hearts, sim.power)
            if v > best_safe_val:
                best_safe_val = v
                best_safe_act = cand
        elif surv > best_surv:
            best_surv = surv
            best_act = cand

    if best_safe_act is not None:
        return best_safe_act

    # Pass 2: flexible 2-move planner testing gaps (2, 5, 9)
    for step_gap in (2, 5, 9):
        if step_gap >= horizon - 4:
            continue
        rem_h = max(12, horizon - step_gap)
        for cand1 in candidates:
            c1 = _clone_sim(sim)
            c1.step([cand1])
            if c1.dead:
                continue
            for _ in range(step_gap - 1):
                c1.step([])
                if c1.dead:
                    break
            if c1.dead:
                continue
            for cand2 in _valid_candidates(c1):
                ok2, surv2, end2 = _rollout_survives(c1, cand2, rem_h)
                total_surv = step_gap + surv2
                if ok2:
                    v = _eval_end_state(end2, sim.hearts, sim.power)
                    if v > best_safe_val:
                        best_safe_val = v
                        best_safe_act = cand1
                elif total_surv > best_surv:
                    best_surv = total_surv
                    best_act = cand1
        if best_safe_act is not None:
            return best_safe_act

    return best_act


def generate_run(seed: int, target_score: int) -> dict:
    """
    Replicates Cutie Dash on `seed` with score-based 2-move rollout AI + short-range
    micro-checkpoint backtracking until `score >= target_score`.
    Returns {"ticks": int, "inputs": list[int], "score": int, "hearts": int}.
    """
    sim = DashSim(seed)
    inputs: list[int] = []
    # No 57-min cap so target > 550,839 (#1) is reachable; strictly 1 input per tick
    max_ticks = 60 * 60 * 120  # 2 hours simulated game time cap

    # Short-range micro-checkpoints (every 28 ticks) — strictly 1 input per tick for server validation
    checkpoints: list[tuple[DashSim, int, int]] = []  # (sim_copy, input_len, retries)
    alt_seqs = [[0], [1], [2], [3]]
    max_retries_per_cp = len(alt_seqs)
    total_backtracks = 0
    max_total_backtracks = 400

    while not sim.dead and sim.tick < max_ticks:
        cur_score = sim.score()
        keep_playing = cur_score < target_score
        # Keep horizon wide enough to see upcoming rows even at high speed
        horizon = 28 if sim.tick <= 7200 else 26

        if sim.tick > 0 and sim.tick % 28 == 0 and keep_playing:
            checkpoints.append((_clone_sim(sim), len(inputs), 0))
            if len(checkpoints) > 12:
                checkpoints.pop(0)

        acts: list[int] = []
        if keep_playing:
            if sim._flying():
                # Actively steer into aerial heart trails while flying (rocket/hat) for faster score
                for h in sim.heartsAhead:
                    if not h["taken"] and h["z"] > sim.z + 1.0 and h["y"] > 2.0:
                        if h["lane"] < sim.lane:
                            acts.append(0)
                        elif h["lane"] > sim.lane:
                            acts.append(1)
                        break
            elif sim.safeTicks <= 0:
                act = _pick_best_move(sim, horizon)
                if act is not None:
                    acts.append(act)

        for a in acts:
            inputs.extend([sim.tick, a])
        sim.step(acts)

        # Short-range backtracking when crashed before target/time-cap
        if sim.dead and keep_playing and checkpoints and total_backtracks < max_total_backtracks:
            while checkpoints:
                cp_sim, cp_len, retries = checkpoints[-1]
                if retries < max_retries_per_cp:
                    checkpoints[-1] = (cp_sim, cp_len, retries + 1)
                    total_backtracks += 1
                    sim = _clone_sim(cp_sim)
                    inputs = inputs[:cp_len]
                    seq = alt_seqs[retries]
                    for a in seq:
                        inputs.extend([sim.tick, a])
                    sim.step(seq)
                    if not sim.dead:
                        break
                else:
                    checkpoints.pop()

    return {
        "ticks": sim.tick,
        "inputs": inputs,
        "score": sim.score(),
        "hearts": sim.hearts,
    }


# ================= HELPERS =================
def _main_kb() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    kb.row(types.KeyboardButton(BTN_LOGIN), types.KeyboardButton(BTN_COOKIE))
    kb.row(types.KeyboardButton(BTN_BOARD))
    kb.row(types.KeyboardButton(BTN_AUTO))
    kb.row(types.KeyboardButton(BTN_RUN), types.KeyboardButton(BTN_SUBMIT))
    kb.row(types.KeyboardButton(BTN_STATUS), types.KeyboardButton(BTN_LOGOUT))
    return kb


def _make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _supabase_headers() -> dict:
    return {
        "Apikey": SUPABASE_ANON_KEY,
        "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": GAMES_URL,
        "Referer": f"{GAMES_URL}/",
        "User-Agent": UA,
        "X-Client-Info": "supabase-ssr/0.10.3 createBrowserClient",
        "X-Supabase-Api-Version": "2024-01-01",
    }


def _game_headers(json_body: bool = False) -> dict:
    hdrs = {
        "Accept": "application/json",
        "Origin": GAMES_URL,
        "Referer": f"{GAMES_URL}/christmas",
        "User-Agent": UA,
    }
    if json_body:
        hdrs["Content-Type"] = "application/json"
    return hdrs


def _get_state(chat_id: int) -> dict:
    with LOCK:
        return SESSIONS.setdefault(chat_id, {})


def _set_state(chat_id: int, **kwargs) -> None:
    with LOCK:
        SESSIONS.setdefault(chat_id, {}).update(kwargs)


def _clear_step(chat_id: int) -> None:
    with LOCK:
        SESSIONS.setdefault(chat_id, {}).pop("step", None)


def _get_session(chat_id: int) -> requests.Session:
    st = _get_state(chat_id)
    s = st.get("session")
    return s if isinstance(s, requests.Session) else requests.Session()


def _fetch_leaderboard(session: requests.Session | None = None) -> str:
    s = session or requests.Session()
    try:
        r = s.get(f"{GAMES_URL}/api/games/dash/board", headers=_game_headers(), timeout=15)
        if r.status_code != 200:
            return f"❌ Leaderboard error: HTTP {r.status_code}"
        data = r.json()
    except Exception as e:
        return f"❌ Leaderboard load nahi hua: <code>{html.escape(str(e)[:200])}</code>"

    top = data.get("top") or []
    players = data.get("players", 0)
    me = data.get("me") or {}

    lines = [
        "<b>🏆 Cutie Dash Leaderboard</b>",
        f"<i>Total Players: {players}</i>",
        "━━━━━━━━━━━━━━━━━━",
    ]
    for item in top[:20]:
        rank = item.get("rank", "?")
        name = html.escape(str(item.get("name") or "Player"))
        score = item.get("score", 0)
        tag = " 👈" if item.get("me") else ""
        lines.append(f"<b>#{rank}</b> {name} — <code>{score}</code>{tag}")

    if isinstance(me, dict) and me.get("name"):
        lines.append("━━━━━━━━━━━━━━━━━━")
        lines.append(
            f"<b>👤 You:</b> <code>{html.escape(str(me['name']))}</code>\n"
            f"• Rank: <b>#{me.get('rank', '?')}</b> | Best: <code>{me.get('best', 0)}</code>\n"
            f"• Runs Left Today: <b>{me.get('runsLeft', '?')}</b>"
        )
    elif not data.get("signedIn"):
        lines.append("━━━━━━━━━━━━━━━━━━\n<i>Apna rank dekhne ke liye 📧 Email Login karein.</i>")

    return "\n".join(lines)



def _apply_cookie_login(session: requests.Session, raw_cookie: str) -> tuple[bool, str]:
    raw = raw_cookie.strip()
    domain_cookies = []
    if raw.startswith("{") or raw.startswith("["):
        data = json.loads(raw)
        items = data.items() if isinstance(data, dict) else data
        for k, v in items:
            if isinstance(k, str):
                val = v if isinstance(v, str) else json.dumps(v)
                domain_cookies.append((k.strip(), val))
    else:
        for part in raw.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                domain_cookies.append((k.strip(), v.strip()))
    if not domain_cookies:
        return False, "Cookie parse nahi hui. <code>name=value; name2=value2</code> ya JSON bhejein."
    for k, v in domain_cookies:
        session.cookies.set(k, v, domain=".cutiepage.in", path="/")
        session.cookies.set(k, v, domain="games.cutiepage.in", path="/")
    try:
        r = session.get(f"{GAMES_URL}/api/games/dash/board", headers=_game_headers(), timeout=15)
        if r.status_code != 200:
            return False, f"Board check failed: HTTP {r.status_code}"
        info = r.json()
        if info.get("signedIn"):
            me = info.get("me") or {}
            name = me.get("name") or "Signed-in User"
            return True, f"Signed in as <b>{html.escape(str(name))}</b> (Best: <code>{me.get('best', 0)}</code>)"
        return False, "Cookies set ho gayi, par session <code>signedIn: false</code> dikha raha hai (expired ya wrong domain)."
    except Exception as e:
        return False, f"Session verify error: <code>{html.escape(str(e)[:200])}</code>"

# ================= HANDLERS =================
@bot.message_handler(commands=["start", "help"])
def cmd_start(msg):
    _clear_step(msg.chat.id)
    text = (
        "<b>🎮 Cutie Dash — Auto-Play &amp; OTP Bot</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "• <b>📧 Email Login</b> — OTP login &amp; session save\n"
        "• <b>🏆 Leaderboard</b> — Live Top 20 + your rank\n"
        "• <b>🤖 Auto Play &amp; Submit</b> — Target score (default 5.5L–6L) par automatic valid run\n"
        "• <b>🎮 Start Run</b> — Manual run token &amp; seed\n"
        "• <b>📤 Submit Score</b> — Manual JSON submit\n"
        "• <b>👤 My Status</b> | <b>🚪 Logout</b>\n\n"
        "<i>Neeche ke buttons use karein 👇</i>"
    )
    bot.reply_to(msg, text, parse_mode="HTML", reply_markup=_main_kb())


@bot.message_handler(commands=["board", "leaderboard"])
def cmd_board(msg):
    wait = bot.reply_to(msg, "⏳ Leaderboard load ho raha hai...")
    txt = _fetch_leaderboard(_get_session(msg.chat.id))
    bot.edit_message_text(txt, msg.chat.id, wait.message_id, parse_mode="HTML")


@bot.message_handler(commands=["login"])
def cmd_login(msg):
    _set_state(msg.chat.id, step="await_email")
    bot.reply_to(msg, "📧 Apna <b>Email Address</b> bhejein:", parse_mode="HTML", reply_markup=_main_kb())


@bot.message_handler(commands=["logout"])

@bot.message_handler(commands=["cookie"])
def cmd_cookie(msg):
    _set_state(msg.chat.id, step="await_cookie")
    bot.reply_to(
        msg,
        "🍪 Browser se <code>games.cutiepage.in</code> ki <b>Cookies</b> paste karein\n"
        "(format: <code>name=val; name2=val2</code> ya JSON):",
        parse_mode="HTML",
        reply_markup=_main_kb(),
    )


def cmd_logout(msg):
    with LOCK:
        SESSIONS.pop(msg.chat.id, None)
    bot.reply_to(msg, "✅ Logged out! Session clear ho gaya.", reply_markup=_main_kb())


@bot.message_handler(commands=["status"])
def cmd_status(msg):
    st = _get_state(msg.chat.id)
    if not st.get("logged_in"):
        bot.reply_to(msg, "ℹ️ Aap abhi logged in nahi hain. <b>📧 Email Login</b> tap karein.", parse_mode="HTML")
        return
    email = html.escape(str(st.get("email") or "Unknown"))
    last_seed = st.get("last_seed")
    run_line = f"\n• Last Run Seed: <code>{last_seed}</code>" if last_seed else ""
    bot.reply_to(msg, f"<b>✅ Logged In</b>\n• Email: <code>{email}</code>{run_line}", parse_mode="HTML")


@bot.message_handler(commands=["auto", "autoplay"])
def cmd_auto(msg):
    st = _get_state(msg.chat.id)
    if not st.get("logged_in"):
        bot.reply_to(msg, "⚠️ Pehle <b>📧 Email Login</b> karein.", parse_mode="HTML")
        return
    _set_state(msg.chat.id, step="await_target")
    bot.reply_to(
        msg,
        "🎯 <b>Target Score</b> bhejein (jaise <code>560000</code>), ya random <b>5.5L–6L (550000–600000)</b> ke liye <code>ok</code> bhejein:",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["run"])
def cmd_run(msg):
    st = _get_state(msg.chat.id)
    if not st.get("logged_in"):
        bot.reply_to(msg, "⚠️ Pehle <b>📧 Email Login</b> karein.", parse_mode="HTML")
        return
    wait = bot.reply_to(msg, "⏳ New run start ho raha hai...")
    try:
        r = _get_session(msg.chat.id).post(
            f"{GAMES_URL}/api/games/dash/run",
            headers=_game_headers(json_body=True),
            json={"v": 3},
            timeout=15,
        )
        if r.status_code != 200:
            bot.edit_message_text(f"❌ <b>Run Failed ({r.status_code})</b>\n<code>{html.escape(r.text[:300])}</code>", msg.chat.id, wait.message_id, parse_mode="HTML")
            return
        data = r.json()
        token = data.get("token", "")
        seed = data.get("seed", 0)
        _set_state(msg.chat.id, last_run_token=token, last_seed=seed)
        bot.edit_message_text(
            f"🎮 <b>Run Started!</b>\n• Seed: <code>{seed}</code>\n• Token: <code>{html.escape(token[:40])}...</code>",
            msg.chat.id, wait.message_id, parse_mode="HTML",
        )
    except Exception as e:
        bot.edit_message_text(f"❌ Run Error: <code>{html.escape(str(e)[:250])}</code>", msg.chat.id, wait.message_id, parse_mode="HTML")


@bot.message_handler(commands=["submit"])
def cmd_submit(msg):
    st = _get_state(msg.chat.id)
    if not st.get("logged_in"):
        bot.reply_to(msg, "⚠️ Pehle <b>📧 Email Login</b> karein.", parse_mode="HTML")
        return
    _set_state(msg.chat.id, step="await_submit_json")
    bot.reply_to(
        msg,
        "📤 Apna submit JSON paste karein:\n<code>{\"ticks\": 735, \"inputs\": [157, 1, ...]}</code>",
        parse_mode="HTML",
    )


@bot.message_handler(content_types=["text"])
def handle_text(msg):
    text = (msg.text or "").strip()
    cid = msg.chat.id

    if text == BTN_LOGIN:
        cmd_login(msg); return
    if text == BTN_COOKIE:
        cmd_cookie(msg); return
    if text == BTN_BOARD:
        cmd_board(msg); return
    if text == BTN_AUTO:
        cmd_auto(msg); return
    if text == BTN_RUN:
        cmd_run(msg); return
    if text == BTN_SUBMIT:
        cmd_submit(msg); return
    if text == BTN_STATUS:
        cmd_status(msg); return
    if text == BTN_LOGOUT:
        cmd_logout(msg); return

    st = _get_state(cid)
    step = st.get("step")

    if step == "await_email":
        if "@" not in text or "." not in text:
            bot.reply_to(msg, "❌ Valid email address bhejein (jaise <code>you@gmail.com</code>).", parse_mode="HTML")
            return
        _set_state(cid, email=text)
        if DEFAULT_CAPTCHA_TOKEN:
            _send_otp(msg, text, DEFAULT_CAPTCHA_TOKEN)
        else:
            _set_state(cid, step="await_captcha")
            bot.reply_to(msg, "🛡️ Fresh <b>Cloudflare Turnstile <code>captcha_token</code></b> paste karein:", parse_mode="HTML")
        return

    if step == "await_captcha":
        if len(text) < 20:
            bot.reply_to(msg, "❌ Valid <code>captcha_token</code> paste karein.", parse_mode="HTML")
            return
        _send_otp(msg, st.get("email", ""), text)
        return

    if step == "await_otp":
        if not text.isdigit() or len(text) < 4:
            bot.reply_to(msg, "❌ Email par aaya hua <b>6-digit OTP</b> bhejein.", parse_mode="HTML")
            return
        _verify_otp(msg, text)
        return

    if step == "await_cookie":
        _clear_step(cid)
        wait = bot.reply_to(msg, "⏳ Cookies verify ho rahi hain...")
        s = requests.Session()
        ok, info_msg = _apply_cookie_login(s, text)
        if not ok:
            bot.edit_message_text(f"❌ <b>Cookie Login Failed</b>\n{info_msg}", cid, wait.message_id, parse_mode="HTML")
            return
        _set_state(cid, logged_in=True, session=s, email="cookie-session")
        bot.edit_message_text(
            f"🎉 <b>Cookie Login Successful!</b>\n• {info_msg}\n\n"
            "Ab <b>🤖 Auto Play &amp; Submit</b> dabakar 5.5L–6L score submit kar sakte hain!",
            cid, wait.message_id, parse_mode="HTML",
        )
        return

    if step == "await_target":
        _clear_step(cid)
        if text.isdigit():
            target = max(1000, min(1000000, int(text)))
        else:
            target = random.randint(550000, 600000)
        threading.Thread(target=_auto_play_and_submit, args=(msg, target), daemon=True).start()
        return

    if step == "await_submit_json":
        _submit_score(msg, text)
        return

    bot.reply_to(msg, "Neeche ke buttons use karein 👇", reply_markup=_main_kb())


def _auto_play_and_submit(msg, target: int) -> None:
    cid = msg.chat.id
    s = _get_session(cid)
    wait = bot.reply_to(
        msg,
        f"🤖 Target <b>~{target:,}</b> ke liye run start &amp; simulate ho raha hai...\n"
        "<i>(5.5L–6L ke liye simulation me kuch seconds lag sakte hain.)</i>",
        parse_mode="HTML",
    )
    try:
        r = s.post(f"{GAMES_URL}/api/games/dash/run", headers=_game_headers(json_body=True), json={"v": 3}, timeout=15)
        if r.status_code != 200:
            bot.edit_message_text(f"❌ <b>Run Failed ({r.status_code})</b>\n<code>{html.escape(r.text[:300])}</code>", cid, wait.message_id, parse_mode="HTML")
            return
        run_data = r.json()
        token = run_data.get("token", "")
        seed = run_data.get("seed", 0)
        _set_state(cid, last_run_token=token, last_seed=seed)

        sim_res = generate_run(seed, target)
        wait_sec = (sim_res["ticks"] / 60.0) + 1.5
        remaining = wait_sec
        chunk = 60.0
        elapsed = 0.0
        while remaining > 0:
            step_sleep = min(chunk, remaining)
            pct = min(100.0, (elapsed / wait_sec) * 100.0) if wait_sec > 0 else 100.0
            try:
                bot.edit_message_text(
                    f"⏳ Simulated <b>{sim_res['score']:,}</b> ({sim_res['ticks']:,} ticks) · <b>{pct:.0f}%</b>\n"
                    f"Server time check: <b>{remaining:.1f}s</b> remaining...",
                    cid, wait.message_id, parse_mode="HTML",
                )
            except Exception:
                pass
            time.sleep(step_sleep)
            elapsed += step_sleep
            remaining = max(0.0, wait_sec - elapsed)
        try:
            bot.edit_message_text(
                f"📤 Submitting <b>{sim_res['score']:,}</b> ({sim_res['ticks']:,} ticks)...",
                cid, wait.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

        payload = {
            "token": token,
            "ticks": sim_res["ticks"],
            "inputs": sim_res["inputs"],
        }

        sr = s.post(f"{GAMES_URL}/api/games/dash/submit", headers=_game_headers(json_body=True), json=payload, timeout=90)
        if sr.status_code != 200:
            bot.edit_message_text(
                f"❌ <b>Submit Failed ({sr.status_code})</b>\n"
                f"• Local Sim Score: <code>{sim_res['score']:,}</code> (ticks: {sim_res['ticks']:,})\n"
                f"• Error: <code>{html.escape(sr.text[:300])}</code>",
                cid, wait.message_id, parse_mode="HTML",
            )
            return
        res = sr.json()
        bot.edit_message_text(
            f"✅ <b>Auto-Play Submitted!</b>\n"
            f"• Target: <code>{target:,}</code>\n"
            f"• Server Score: <b><code>{res.get('score', '?')}</code></b>\n"
            f"• Hearts: <code>{res.get('hearts', '?')}</code>\n"
            f"• Ticks: <code>{sim_res['ticks']:,}</code> | Inputs: <code>{len(sim_res['inputs']) // 2:,}</code>\n"
            f"• Counted: <b>{'Yes ✅' if res.get('counted') else 'No'}</b>\n"
            f"• Best: <code>{res.get('best', '?')}</code>"
            + (f"\n• Rank: <b>#{res.get('rank')}</b>" if res.get("rank") else "")
            + (f"\n• Runs Left: <b>{res.get('runsLeft')}</b>" if res.get("runsLeft") is not None else ""),
            cid, wait.message_id, parse_mode="HTML",
        )
    except Exception as e:
        bot.edit_message_text(f"❌ Auto-Play Error: <code>{html.escape(str(e)[:250])}</code>", cid, wait.message_id, parse_mode="HTML")


def _send_otp(msg, email: str, captcha_token: str) -> None:
    cid = msg.chat.id
    wait = bot.reply_to(msg, "⏳ OTP bheja ja raha hai...")
    _, challenge = _make_pkce()
    payload = {
        "email": email,
        "create_user": True,
        "data": {},
        "code_challenge": challenge,
        "code_challenge_method": "s256",
        "gotrue_meta_security": {"captcha_token": captcha_token},
    }
    try:
        r = requests.post(f"{SUPABASE_URL}/auth/v1/otp", headers=_supabase_headers(), json=payload, timeout=20)
        if r.status_code in (200, 204):
            _set_state(cid, step="await_otp", email=email)
            bot.edit_message_text(
                f"✅ <b>OTP Sent!</b>\n<code>{html.escape(email)}</code> par aaya hua <b>6-digit OTP</b> yahan bhejein:",
                cid, wait.message_id, parse_mode="HTML",
            )
        else:
            bot.edit_message_text(f"❌ <b>OTP Failed ({r.status_code})</b>\n<code>{html.escape(r.text[:350])}</code>", cid, wait.message_id, parse_mode="HTML")
            _clear_step(cid)
    except Exception as e:
        bot.edit_message_text(f"❌ Error: <code>{html.escape(str(e)[:250])}</code>", cid, wait.message_id, parse_mode="HTML")
        _clear_step(cid)


def _verify_otp(msg, otp: str) -> None:
    cid = msg.chat.id
    email = _get_state(cid).get("email", "")
    wait = bot.reply_to(msg, "⏳ OTP verify ho raha hai...")
    try:
        s = requests.Session()
        r = s.post(
            f"{SUPABASE_URL}/auth/v1/verify",
            headers=_supabase_headers(),
            json={"email": email, "token": otp, "type": "email", "gotrue_meta_security": {}},
            timeout=20,
        )
        if r.status_code != 200:
            bot.edit_message_text(f"❌ <b>Verify Failed ({r.status_code})</b>\n<code>{html.escape(r.text[:350])}</code>", cid, wait.message_id, parse_mode="HTML")
            return
        token = r.json().get("access_token") or ""
        if token:
            s.headers.update({"Authorization": f"Bearer {token}"})
        try:
            cr = s.post(f"{GAMES_URL}/api/auth/complete", headers=_game_headers(json_body=True), json={"next": "/christmas"}, timeout=15)
            comp = f"OK ({cr.status_code})"
        except Exception as ce:
            comp = str(ce)[:80]
        _set_state(cid, step=None, logged_in=True, session=s, access_token=token)
        bot.edit_message_text(
            f"🎉 <b>Login Successful!</b>\n• Email: <code>{html.escape(email)}</code>\n• Session: <code>{html.escape(comp)}</code>\n\n"
            "Ab <b>🤖 Auto Play &amp; Submit</b> dabakar 5.5L–6L ke aas-paas score submit kar sakte hain!",
            cid, wait.message_id, parse_mode="HTML",
        )
    except Exception as e:
        bot.edit_message_text(f"❌ Verify Error: <code>{html.escape(str(e)[:250])}</code>", cid, wait.message_id, parse_mode="HTML")


def _submit_score(msg, raw_json: str) -> None:
    cid = msg.chat.id
    _clear_step(cid)
    try:
        payload = json.loads(raw_json)
        if not isinstance(payload, dict):
            raise ValueError("JSON object bhejein.")
    except Exception as e:
        bot.reply_to(msg, f"❌ Invalid JSON: <code>{html.escape(str(e))}</code>", parse_mode="HTML")
        return
    st = _get_state(cid)
    if not payload.get("token") and st.get("last_run_token"):
        payload["token"] = st["last_run_token"]
    if not payload.get("token") or "ticks" not in payload or "inputs" not in payload:
        bot.reply_to(msg, "❌ Payload me <code>token</code>, <code>ticks</code>, aur <code>inputs</code> zaroori hain.", parse_mode="HTML")
        return
    wait = bot.reply_to(msg, "⏳ Score submit ho raha hai...")
    try:
        r = _get_session(cid).post(f"{GAMES_URL}/api/games/dash/submit", headers=_game_headers(json_body=True), json=payload, timeout=20)
        if r.status_code != 200:
            bot.edit_message_text(f"❌ <b>Submit Failed ({r.status_code})</b>\n<code>{html.escape(r.text[:350])}</code>", cid, wait.message_id, parse_mode="HTML")
            return
        res = r.json()
        bot.edit_message_text(
            f"✅ <b>Score Submitted!</b>\n• Score: <code>{res.get('score', '?')}</code>\n• Hearts: <code>{res.get('hearts', '?')}</code>\n"
            f"• Counted: <b>{'Yes ✅' if res.get('counted') else 'No'}</b>\n• Best: <code>{res.get('best', '?')}</code>",
            cid, wait.message_id, parse_mode="HTML",
        )
    except Exception as e:
        bot.edit_message_text(f"❌ Submit Error: <code>{html.escape(str(e)[:250])}</code>", cid, wait.message_id, parse_mode="HTML")


if __name__ == "__main__":
    print("[bot] Cutie Dash Auto-Play Bot (v10 - #1 push >550k + 1-input/tick + flying heart farming) running...")
    bot.infinity_polling(timeout=60, long_polling_timeout=60, skip_pending=True)
