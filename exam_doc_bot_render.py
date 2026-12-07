import os
import re
import io
import json
import time
import html
import math
import base64
import queue
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor

import requests
from requests.adapters import HTTPAdapter
from PIL import Image, ImageOps, ImageEnhance, ImageDraw, ImageFont, ImageFilter

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

try:
    from pypdf import PdfReader, PdfWriter
except ImportError:
    PdfReader = PdfWriter = None

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
except ImportError:
    hashes = serialization = asym_padding = None

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
CLOUD_FB_URL = os.environ.get("CLOUD_FB_URL", "").strip().strip('"').strip("'").rstrip("/")
CLOUD_FB_SECRET = os.environ.get("CLOUD_FB_SECRET", "").strip().strip('"').strip("'")
FB_NODE_NAME = os.environ.get("FB_NODE_NAME", "exam_doc_bot_state").strip().strip("/")
PORT = int(os.environ.get("PORT", "10000"))

if not BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "exam_doc_bot_state.json"
MAX_FILE_BYTES = 18 * 1024 * 1024

HTTP = requests.Session()
_adapter = HTTPAdapter(pool_connections=40, pool_maxsize=40, max_retries=1)
HTTP.mount("https://", _adapter)
HTTP.mount("http://", _adapter)

UPDATE_EXECUTOR = ThreadPoolExecutor(max_workers=8)
STATE_LOCK = threading.RLock()
SESSION_LOCK = threading.RLock()
QUEUE_LOCK = threading.Lock()

USER_SESSIONS = {}
USER_QUEUES = {}
USER_ACTIVE = set()
LAST_CLOUD_SYNC = "Not Configured"
CLOUD_LOAD_OK = True

EXAM_PRESETS = {
    "NTA": {
        "title": "🎓 NTA (JEE / NEET / CUET / IHM)",
        "items": {
            "NTA_PHOTO": {"label": "📸 Passport Photo (10-200 KB)", "kind": "photo", "w": 413, "h": 531, "min_kb": 15, "max_kb": 180, "dpi": 200},
            "NTA_POSTCARD": {"label": "🖼️ NEET Postcard 4×6 Photo", "kind": "photo", "w": 800, "h": 1200, "min_kb": 20, "max_kb": 185, "dpi": 200},
            "NTA_SIG": {"label": "✍️ Signature (4-30 KB Clean)", "kind": "sig", "w": 350, "h": 150, "min_kb": 5, "max_kb": 28, "dpi": 200, "clean": True},
            "NTA_THUMB": {"label": "👍 Thumb Impression (10-200 KB)", "kind": "sig", "w": 350, "h": 200, "min_kb": 15, "max_kb": 180, "dpi": 200, "clean": False},
            "NTA_PDF": {"label": "📄 Category/10th PDF (50-300 KB)", "kind": "pdf", "max_kb": 280}
        }
    },
    "RRB": {
        "title": "🚆 Railway (RRB NTPC / ALP / Group D)",
        "items": {
            "RRB_PHOTO": {"label": "📸 RRB Photo (30-70 KB)", "kind": "photo", "w": 350, "h": 450, "min_kb": 32, "max_kb": 68, "dpi": 200},
            "RRB_SIG": {"label": "✍️ RRB Signature (30-70 KB)", "kind": "sig", "w": 500, "h": 200, "min_kb": 32, "max_kb": 68, "dpi": 200, "clean": True},
            "RRB_PDF": {"label": "📄 SC/ST/OBC/EWS PDF (< 300 KB)", "kind": "pdf", "max_kb": 280}
        }
    },
    "SSC_UPSC": {
        "title": "🏛️ SSC (CGL/CHSL/GD) & UPSC",
        "items": {
            "SSC_PHOTO": {"label": "📸 SSC Photo (20-50 KB)", "kind": "photo", "w": 350, "h": 450, "min_kb": 22, "max_kb": 48, "dpi": 200},
            "SSC_SIG": {"label": "✍️ SSC Signature (10-20 KB)", "kind": "sig", "w": 400, "h": 200, "min_kb": 11, "max_kb": 19, "dpi": 200, "clean": True},
            "UPSC_PHOTO": {"label": "📸 UPSC Square Photo (550×550)", "kind": "photo", "w": 550, "h": 550, "min_kb": 25, "max_kb": 260, "dpi": 200},
            "UPSC_SIG": {"label": "✍️ UPSC Signature (550×550)", "kind": "sig", "w": 550, "h": 550, "min_kb": 25, "max_kb": 260, "dpi": 200, "clean": True},
            "UPSC_PDF": {"label": "📄 UPSC Photo ID PDF (< 300 KB)", "kind": "pdf", "max_kb": 280}
        }
    },
    "BANK": {
        "title": "🏦 Banking (IBPS / SBI PO & Clerk)",
        "items": {
            "BANK_PHOTO": {"label": "📸 Bank Photo (200×230, 20-50 KB)", "kind": "photo", "w": 200, "h": 230, "min_kb": 22, "max_kb": 48, "dpi": 200},
            "BANK_SIG": {"label": "✍️ Bank Sig (140×60, 10-20 KB)", "kind": "sig", "w": 140, "h": 60, "min_kb": 11, "max_kb": 19, "dpi": 200, "clean": True},
            "BANK_THUMB": {"label": "👍 Left Thumb (240×240, 20-50 KB)", "kind": "sig", "w": 240, "h": 240, "min_kb": 22, "max_kb": 48, "dpi": 200, "clean": False},
            "BANK_DECL": {"label": "📝 Declaration (800×400, 50-100 KB)", "kind": "sig", "w": 800, "h": 400, "min_kb": 52, "max_kb": 95, "dpi": 200, "clean": True}
        }
    },
    "STATE": {
        "title": "🗺️ State Govt / PAN / College",
        "items": {
            "ST_PHOTO_50": {"label": "📸 Photo (< 50 KB)", "kind": "photo", "w": 350, "h": 450, "min_kb": 15, "max_kb": 48, "dpi": 200},
            "ST_PHOTO_100": {"label": "📸 Photo HD (< 100 KB)", "kind": "photo", "w": 413, "h": 531, "min_kb": 20, "max_kb": 95, "dpi": 200},
            "PAN_PHOTO": {"label": "🪪 PAN Card Photo (213×213, 300 DPI)", "kind": "photo", "w": 213, "h": 213, "min_kb": 10, "max_kb": 48, "dpi": 300},
            "PAN_SIG": {"label": "✍️ PAN / State Sig (< 20 KB Clean)", "kind": "sig", "w": 350, "h": 140, "min_kb": 8, "max_kb": 19, "dpi": 200, "clean": True},
            "ST_PDF_200": {"label": "📄 Marksheet / ID PDF (< 200 KB)", "kind": "pdf", "max_kb": 190}
        }
    }
}

ALL_PRESETS = {}
for _cat in EXAM_PRESETS.values():
    ALL_PRESETS.update(_cat["items"])


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Exam Doc Bot Running")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        return


def start_health_server():
    try:
        HTTPServer(("0.0.0.0", PORT), HealthHandler).serve_forever()
    except Exception:
        pass


# --- State & Firebase Cloud Sync ---

def default_state():
    return {
        "bot_active": True,
        "maintenance_msg": "🛠️ Bot abhi maintenance mein hai. Thodi der mein wapas live ho jayega!",
        "promo_banner": "🔒 100% Private: Koi bhi photo ya PDF server par save nahi hoti — process hote hi auto-delete ho jaati hai.",
        "force_channel": "",
        "users": {},
        "stats": {
            "total_users": 0,
            "total_processed": 0,
            "photos_done": 0,
            "pdfs_done": 0
        }
    }


STATE = default_state()


def ist_now():
    return datetime.now(IST)


def ist_str():
    return ist_now().strftime("%d %b %Y, %I:%M:%S %p IST")


def esc(val):
    return html.escape(str(val or ""))


def is_admin(chat_id):
    return bool(ADMIN_CHAT_ID) and str(chat_id) == str(ADMIN_CHAT_ID)


def normalize_fb_url(raw_url):
    u = (raw_url or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.startswith("http"):
        u = "https://" + u
    if ".json" in u:
        u = u.split(".json")[0]
    return u.rstrip("/")


_FB_SA_INFO = None
_FB_TOKEN_CACHE = {"token": "", "exp": 0.0}
_FB_AUTH_LOCK = threading.Lock()

if CLOUD_FB_SECRET.startswith("{"):
    try:
        _parsed_sa = json.loads(CLOUD_FB_SECRET, strict=False)
        if isinstance(_parsed_sa, dict) and _parsed_sa.get("private_key") and _parsed_sa.get("client_email"):
            _FB_SA_INFO = _parsed_sa
    except Exception:
        _FB_SA_INFO = None


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _get_fb_access_token():
    if not _FB_SA_INFO or not serialization:
        return None
    now = time.time()
    with _FB_AUTH_LOCK:
        if _FB_TOKEN_CACHE["token"] and now < _FB_TOKEN_CACHE["exp"]:
            return _FB_TOKEN_CACHE["token"]
        try:
            pk_str = _FB_SA_INFO["private_key"].replace("\\n", "\n")
            priv_key = serialization.load_pem_private_key(pk_str.encode("utf-8"), password=None)
            token_uri = _FB_SA_INFO.get("token_uri") or "https://oauth2.googleapis.com/token"
            iat = int(now)
            hdr = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
            claims = _b64url(json.dumps({
                "iss": _FB_SA_INFO["client_email"],
                "scope": "https://www.googleapis.com/auth/firebase.database https://www.googleapis.com/auth/userinfo.email",
                "aud": token_uri,
                "iat": iat,
                "exp": iat + 3600
            }, separators=(",", ":")).encode("utf-8"))
            sig = priv_key.sign(f"{hdr}.{claims}".encode("ascii"), asym_padding.PKCS1v15(), hashes.SHA256())
            assertion = f"{hdr}.{claims}.{_b64url(sig)}"
            r = HTTP.post(
                token_uri,
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                timeout=10
            )
            if r.status_code == 200:
                tok = r.json().get("access_token", "")
                exp_in = int(r.json().get("expires_in", 3600))
                if tok:
                    _FB_TOKEN_CACHE["token"] = tok
                    _FB_TOKEN_CACHE["exp"] = now + max(60, exp_in - 120)
                    return tok
        except Exception:
            pass
    return None


def _fb_endpoint(curl):
    base = f"{curl}/{FB_NODE_NAME}.json"
    if _FB_SA_INFO:
        tok = _get_fb_access_token()
        return f"{base}?access_token={tok}" if tok else base
    return f"{base}?auth={CLOUD_FB_SECRET}" if CLOUD_FB_SECRET else base


def _push_cloud_sync(curl, raw_bytes):
    global LAST_CLOUD_SYNC, CLOUD_LOAD_OK
    try:
        r = HTTP.put(_fb_endpoint(curl), data=raw_bytes, timeout=10)
        if r.status_code == 200:
            LAST_CLOUD_SYNC = ist_str()
            CLOUD_LOAD_OK = True
            return True, "OK"
        LAST_CLOUD_SYNC = f"ERR HTTP {r.status_code}"
        return False, f"HTTP {r.status_code} ({r.text[:100]})"
    except Exception as e:
        LAST_CLOUD_SYNC = f"ERR {type(e).__name__}"
        return False, type(e).__name__


def save_state(force_cloud=False):
    with STATE_LOCK:
        raw = json.dumps(STATE, ensure_ascii=False, indent=2)
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                f.write(raw)
        except Exception:
            pass
        curl = normalize_fb_url(CLOUD_FB_URL)
        can_push = CLOUD_LOAD_OK or force_cloud
    if curl and can_push:
        threading.Thread(target=_push_cloud_sync, args=(curl, raw.encode("utf-8")), daemon=True).start()


def load_state():
    global STATE, LAST_CLOUD_SYNC, CLOUD_LOAD_OK
    loaded = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except Exception:
            loaded = {}

    curl = normalize_fb_url(CLOUD_FB_URL)
    if curl:
        CLOUD_LOAD_OK = False
        try:
            r = HTTP.get(_fb_endpoint(curl), timeout=12)
            if r.status_code == 200:
                CLOUD_LOAD_OK = True
                LAST_CLOUD_SYNC = f"Loaded ({ist_str()})"
                data = r.json()
                if isinstance(data, dict):
                    loaded = data
            else:
                LAST_CLOUD_SYNC = f"LOAD ERR HTTP {r.status_code}"
        except Exception as e:
            LAST_CLOUD_SYNC = f"LOAD ERR {type(e).__name__}"

    base = default_state()
    if isinstance(loaded, dict):
        for k, v in loaded.items():
            if k in base:
                if isinstance(base[k], dict) and isinstance(v, dict):
                    merged = dict(base[k])
                    merged.update(v)
                    base[k] = merged
                else:
                    base[k] = v
    STATE = base


def touch_user(chat_obj):
    cid = str(chat_obj.get("id", ""))
    if not cid:
        return None
    name = " ".join(filter(None, [chat_obj.get("first_name"), chat_obj.get("last_name")])).strip() or "User"
    uname = chat_obj.get("username") or ""
    now_s = ist_str()
    with STATE_LOCK:
        users = STATE.setdefault("users", {})
        is_new = cid not in users
        u = users.setdefault(cid, {
            "name": name,
            "username": uname,
            "joined_ist": now_s,
            "last_seen_ist": now_s,
            "docs_done": 0,
            "banned": False
        })
        u["name"] = name
        u["username"] = uname
        u["last_seen_ist"] = now_s
        if is_new:
            STATE["stats"]["total_users"] = len(users)
    if is_new:
        save_state()
        if ADMIN_CHAT_ID and cid != ADMIN_CHAT_ID:
            send_tg(
                ADMIN_CHAT_ID,
                f"👤 <b>New Student Joined</b>\n"
                f"• Name: {esc(name)} (@{esc(uname or 'none')})\n"
                f"• ID: <code>{esc(cid)}</code> | Total: <code>{len(STATE['users'])}</code>"
            )
    return cid


def record_processed(chat_id, is_pdf=False):
    with STATE_LOCK:
        STATE["stats"]["total_processed"] = STATE["stats"].get("total_processed", 0) + 1
        key = "pdfs_done" if is_pdf else "photos_done"
        STATE["stats"][key] = STATE["stats"].get(key, 0) + 1
        u = STATE.get("users", {}).get(str(chat_id))
        if u:
            u["docs_done"] = u.get("docs_done", 0) + 1
    save_state()


# --- Image & Document Engine ---

def _open_image_safe(raw_bytes):
    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        if img.mode in ("RGBA", "LA"):
            bg.paste(img, mask=img.split()[-1])
        else:
            bg.paste(img)
        return bg
    return img.convert("RGB")


def clean_signature_image(img):
    """Flat-field illumination correction: removes uneven phone shadows, outputs crisp ink on pure white."""
    work = img.copy()
    if max(work.size) > 1200:
        work.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
    gray = ImageOps.grayscale(work)
    radius = max(15, min(gray.size) // 8)
    bg = gray.filter(ImageFilter.GaussianBlur(radius=radius))

    g_bytes = gray.tobytes()
    b_bytes = bg.tobytes()
    out = bytearray(len(g_bytes))
    for i in range(len(g_bytes)):
        bv = b_bytes[i]
        val = 255 if bv == 0 else (g_bytes[i] * 255) // bv
        if val >= 218:
            out[i] = 255
        elif val <= 90:
            out[i] = max(0, val // 3)
        else:
            out[i] = int(((val - 90) / 128.0) ** 1.6 * 200)
    return Image.frombytes("L", gray.size, bytes(out)).convert("RGB")


def pad_to_exact_size(img, target_w, target_h, bg_color=(255, 255, 255)):
    copy_img = img.copy()
    copy_img.thumbnail((target_w, target_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), bg_color)
    ox = (target_w - copy_img.width) // 2
    oy = (target_h - copy_img.height) // 2
    canvas.paste(copy_img, (ox, oy))
    return canvas


def fit_photo_smart(img, target_w, target_h, fit_mode="auto", centering=(0.5, 0.28), bg_color=(255, 255, 255)):
    """
    Prevents aggressive side/top cropping when source aspect ratio differs strongly from target.
    Returns (processed_image, used_mode) where used_mode is 'crop' or 'contain'.
    """
    src_ratio = img.width / max(1.0, float(img.height))
    dst_ratio = target_w / max(1.0, float(target_h))
    mismatch = max(src_ratio / dst_ratio, dst_ratio / src_ratio)

    if fit_mode == "crop":
        use_crop = True
    elif fit_mode == "contain":
        use_crop = False
    else:
        use_crop = (mismatch <= 1.32)

    if use_crop:
        return ImageOps.fit(img, (target_w, target_h), method=Image.Resampling.LANCZOS, centering=centering), "crop"
    return pad_to_exact_size(img, target_w, target_h, bg_color=bg_color), "contain"


def _pad_jpeg_min_bytes(jpeg_bytes, min_bytes):
    if len(jpeg_bytes) >= min_bytes or not jpeg_bytes.startswith(b"\xff\xd8"):
        return jpeg_bytes
    out = bytearray(jpeg_bytes[:2])
    need = min_bytes - len(jpeg_bytes)
    while need > 4:
        chunk_len = min(need - 4, 60000)
        seg_len = chunk_len + 2
        out.extend(b"\xff\xfe" + seg_len.to_bytes(2, "big") + (b" " * chunk_len))
        need -= (chunk_len + 4)
    out.extend(jpeg_bytes[2:])
    return bytes(out)


def encode_jpeg_target_kb(img, max_kb, min_kb=0, dpi=200):
    max_bytes = int(max_kb * 1024)
    min_bytes = int(min_kb * 1024) if min_kb and min_kb < max_kb else 0
    work = img.copy()

    def _encode(im, q, subsampling=2):
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=q, optimize=True, dpi=(dpi, dpi), subsampling=subsampling)
        return buf.getvalue()

    best = _encode(work, 95, subsampling=0)
    if len(best) <= max_bytes:
        if min_bytes and len(best) < min_bytes:
            best = _pad_jpeg_min_bytes(best, min_bytes)
        return best, work.size

    lo, hi = 18, 94
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        data = _encode(work, mid)
        if len(data) <= max_bytes:
            best = data
            lo = mid + 1
        else:
            hi = mid - 1

    if best is None:
        for scale in (0.9, 0.8, 0.7, 0.55, 0.4):
            nw = max(80, int(work.width * scale))
            nh = max(80, int(work.height * scale))
            scaled = work.resize((nw, nh), Image.Resampling.LANCZOS)
            data = _encode(scaled, 25)
            if len(data) <= max_bytes:
                best = data
                work = scaled
                break
        if best is None:
            best = _encode(work, 15)

    if min_bytes and len(best) < min_bytes:
        best = _pad_jpeg_min_bytes(best, min_bytes)
    return best, work.size


def process_preset_image(raw_bytes, preset, fit_mode="auto"):
    img = _open_image_safe(raw_bytes)
    if preset.get("clean"):
        img = clean_signature_image(img)
    w, h = preset.get("w"), preset.get("h")
    used_mode = "contain"
    if w and h:
        if preset["kind"] == "photo":
            img, used_mode = fit_photo_smart(img, w, h, fit_mode=fit_mode)
        else:
            img = pad_to_exact_size(img, w, h)
            used_mode = "contain"
    out_b, sz = encode_jpeg_target_kb(
        img,
        max_kb=preset["max_kb"],
        min_kb=preset.get("min_kb", 0),
        dpi=preset.get("dpi", 200)
    )
    return out_b, sz, used_mode


def _load_font(size):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"
    ):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def add_name_date_strip(raw_bytes, name_text, date_text, max_kb=48, w=413, h=531, fit_mode="auto"):
    img = _open_image_safe(raw_bytes)
    strip_h = int(h * 0.21)
    photo_h = h - strip_h
    cropped, used_mode = fit_photo_smart(img, w, photo_h, fit_mode=fit_mode)

    canvas = Image.new("RGB", (w, h), (255, 255, 255))
    canvas.paste(cropped, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.line([(0, photo_h), (w, photo_h)], fill=(30, 30, 30), width=2)

    line1 = name_text.strip().upper()[:30]
    line2 = f"DOP: {date_text.strip()}" if date_text.strip() else ""

    def _fit_font(txt, start_sz):
        sz = start_sz
        while sz >= 11:
            fnt = _load_font(sz)
            bbox = draw.textbbox((0, 0), txt, font=fnt)
            if (bbox[2] - bbox[0]) <= (w - 22):
                return fnt, bbox
            sz -= 2
        fnt = _load_font(11)
        return fnt, draw.textbbox((0, 0), txt, font=fnt)

    f1, b1 = _fit_font(line1, 25)
    tw1, th1 = b1[2] - b1[0], b1[3] - b1[1]

    if line2:
        f2, b2 = _fit_font(line2, 21)
        tw2, th2 = b2[2] - b2[0], b2[3] - b2[1]
        gap = 10
        top_y = photo_h + max(4, (strip_h - (th1 + th2 + gap)) // 2)
        draw.text(((w - tw1) // 2 - b1[0], top_y - b1[1]), line1, fill=(0, 0, 0), font=f1)
        draw.text(((w - tw2) // 2 - b2[0], top_y + th1 + gap - b2[1]), line2, fill=(0, 0, 0), font=f2)
    else:
        top_y = photo_h + max(4, (strip_h - th1) // 2)
        draw.text(((w - tw1) // 2 - b1[0], top_y - b1[1]), line1, fill=(0, 0, 0), font=f1)

    out_b, sz = encode_jpeg_target_kb(canvas, max_kb=max_kb, min_kb=min(15, max_kb - 5), dpi=200)
    return out_b, sz, used_mode


def _draw_dashed_line(draw, x1, y1, x2, y2, color=(175, 175, 175), dash=14, gap=10, width=2):
    dx, dy = x2 - x1, y2 - y1
    dist = math.hypot(dx, dy)
    if dist <= 0:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        end = min(pos + dash, dist)
        draw.line(
            [(x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end)],
            fill=color,
            width=width
        )
        pos += dash + gap


def _choose_a4_grid(count):
    presets = {
        4: (4, 1, 413, 531),
        6: (3, 2, 413, 531),
        8: (4, 2, 413, 531),
        12: (4, 3, 413, 531),
        15: (5, 3, 413, 531),
        16: (4, 4, 413, 531),
        20: (5, 4, 413, 531),
        24: (4, 6, 413, 531),
        25: (5, 5, 413, 531),
        30: (5, 6, 413, 531),
        36: (6, 6, 378, 486)  # Compact studio stamp/passport (3.2x4.1 cm)
    }
    if count in presets:
        return presets[count]
    if count <= 5:
        return count, 1, 413, 531
    if count <= 30:
        cols = 5
        rows = math.ceil(count / cols)
        return cols, rows, 413, 531
    cols = 6
    rows = min(6, math.ceil(count / cols))
    return cols, rows, 378, 486


def make_print_sheet(raw_bytes, sheet_type="A4", count=12, fit_mode="auto"):
    """
    Studio-grade 300 DPI print sheet with crisp inner frame, dark cut border & scissor guides.
    sheet_type: 'A4' (2480x3508 px, 210x297 mm) or '4X6' (1800x1200 px, 6x4 inch landscape)
    """
    img = _open_image_safe(raw_bytes)
    count = max(1, min(36, int(count)))

    if sheet_type == "4X6":
        sheet_w, sheet_h = 1800, 1200  # 6x4 inch landscape at 300 DPI
        cols = 4 if count >= 7 else 3
        rows = 2
        count = min(count, cols * rows)
        pw, ph = 413, 531  # True 3.5 x 4.5 cm Indian passport size
        gap_x = 26 if cols == 4 else 60
        gap_y = 36
        total_w = cols * pw + (cols - 1) * gap_x
        total_h = rows * ph + (rows - 1) * gap_y
        start_x = (sheet_w - total_w) // 2
        start_y = (sheet_h - total_h) // 2
        page_mm = (152.4, 101.6)
        size_label = "6×4 inch Glossy Studio"
    else:
        sheet_w, sheet_h = 2480, 3508  # A4 portrait at 300 DPI
        cols, rows, pw, ph = _choose_a4_grid(count)
        gap_x = 28 if cols == 6 else 36
        gap_y = 34
        total_w = cols * pw + (cols - 1) * gap_x
        total_h = rows * ph + (rows - 1) * gap_y
        start_x = (sheet_w - total_w) // 2
        # If full/near-full sheet (5-6 rows), center vertically; else align cleanly near top so bottom paper is reusable
        start_y = (sheet_h - total_h) // 2 if rows >= 5 else 110
        page_mm = (210.0, 297.0)
        size_label = "A4 Full Sheet (210×297 mm)"

    # Build crisp framed passport tile (4px clean inner white margin + 2px dark hairline border)
    pad = 4
    inner_photo, used_mode = fit_photo_smart(img, pw - pad * 2, ph - pad * 2, fit_mode=fit_mode)
    tile = Image.new("RGB", (pw, ph), (255, 255, 255))
    tile.paste(inner_photo, (pad, pad))
    td = ImageDraw.Draw(tile)
    td.rectangle([0, 0, pw - 1, ph - 1], outline=(45, 45, 45), width=2)

    sheet = Image.new("RGB", (sheet_w, sheet_h), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)

    placed_rows = 0
    for idx in range(count):
        r = idx // cols
        c = idx % cols
        placed_rows = max(placed_rows, r + 1)
        x = start_x + c * (pw + gap_x)
        y = start_y + r * (ph + gap_y)
        sheet.paste(tile, (x, y))

    # Subtle scissor cut-guide ticks in the gaps between rows/cols
    used_h = placed_rows * ph + (placed_rows - 1) * gap_y
    for c in range(1, cols):
        gx = start_x + c * pw + (c - 1) * gap_x + gap_x // 2
        _draw_dashed_line(draw, gx, max(20, start_y - 24), gx, min(sheet_h - 20, start_y + used_h + 24), color=(190, 190, 190), dash=10, gap=10, width=1)
    for r in range(1, placed_rows):
        gy = start_y + r * ph + (r - 1) * gap_y + gap_y // 2
        _draw_dashed_line(draw, max(20, start_x - 24), gy, min(sheet_w - 20, start_x + total_w + 24), gy, color=(190, 190, 190), dash=10, gap=10, width=1)

    # For partial A4 sheets (e.g., 8 or 12 photos), draw a neat bottom paper-saver cut line
    if sheet_type == "A4" and (start_y + used_h) < (sheet_h - 400):
        cut_y = start_y + used_h + 65
        _draw_dashed_line(draw, 80, cut_y, sheet_w - 80, cut_y, color=(150, 150, 150), dash=18, gap=12, width=2)
        fnt = _load_font(24)
        note = "CUT HERE - REMAINING A4 SHEET CAN BE REUSED"
        nb = draw.textbbox((0, 0), note, font=fnt)
        nw = nb[2] - nb[0]
        draw.rectangle([(sheet_w - nw) // 2 - 20, cut_y - 18, (sheet_w + nw) // 2 + 20, cut_y + 18], fill=(255, 255, 255))
        draw.text(((sheet_w - nw) // 2 - nb[0], cut_y - (nb[3] - nb[1]) // 2 - nb[1]), note, fill=(120, 120, 120), font=fnt)

    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=93, dpi=(300, 300), optimize=True)
    meta = {
        "w": sheet_w,
        "h": sheet_h,
        "count": count,
        "cols": cols,
        "rows": placed_rows,
        "sheet_type": sheet_type,
        "size_label": size_label,
        "page_mm": page_mm,
        "used_mode": used_mode
    }
    return buf.getvalue(), meta


def jpg_sheet_to_exact_pdf(jpg_bytes, page_mm=(210.0, 297.0)):
    """Wraps 300 DPI print sheet into exact 1:1 mm PDF so print shops don't distort photo scale."""
    w_pt = page_mm[0] * 72.0 / 25.4
    h_pt = page_mm[1] * 72.0 / 25.4
    if fitz:
        doc = fitz.open()
        try:
            page = doc.new_page(width=w_pt, height=h_pt)
            page.insert_image(fitz.Rect(0, 0, w_pt, h_pt), stream=jpg_bytes)
            return doc.tobytes(garbage=3, deflate=True)
        finally:
            doc.close()
    im = Image.open(io.BytesIO(jpg_bytes)).convert("RGB")
    out = io.BytesIO()
    im.save(out, format="PDF", resolution=300.0)
    return out.getvalue()


def images_to_pdf(image_bytes_list, max_kb=None):
    """Embeds compressed JPEG streams directly into PDF (real exact-KB control, no re-bloat)."""
    imgs = []
    for b in image_bytes_list:
        im = _open_image_safe(b)
        if max(im.size) > 1650:
            im.thumbnail((1650, 1650), Image.Resampling.LANCZOS)
        imgs.append(im)
    if not imgs:
        return None

    def _build_pdf(im_list, qual):
        if fitz:
            doc = fitz.open()
            try:
                for im in im_list:
                    jb = io.BytesIO()
                    im.save(jb, format="JPEG", quality=qual, optimize=True)
                    # Fit cleanly to standard A4-width point scale
                    w_pt = 595.0
                    h_pt = w_pt * (im.height / max(1, im.width))
                    page = doc.new_page(width=w_pt, height=h_pt)
                    page.insert_image(fitz.Rect(0, 0, w_pt, h_pt), stream=jb.getvalue())
                return doc.tobytes(garbage=4, deflate=True)
            finally:
                doc.close()
        out = io.BytesIO()
        im_list[0].save(out, format="PDF", save_all=True, append_images=im_list[1:], resolution=150.0, quality=qual)
        return out.getvalue()

    if not max_kb:
        return _build_pdf(imgs, 82)

    target_bytes = int(max_kb * 1024)
    last_data = None
    for scale in (1.0, 0.85, 0.7, 0.55, 0.42):
        scaled = [
            im if scale == 1.0 else im.resize((max(320, int(im.width * scale)), max(320, int(im.height * scale))), Image.Resampling.LANCZOS)
            for im in imgs
        ]
        for q in (80, 65, 50, 38, 28, 20):
            data = _build_pdf(scaled, q)
            last_data = data
            if len(data) <= target_bytes:
                return data
    return last_data


def compress_pdf_target_kb(pdf_bytes, max_kb):
    target_bytes = int(max_kb * 1024)
    if len(pdf_bytes) <= target_bytes:
        return pdf_bytes, True
    if not fitz:
        return None, False

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    out_bytes = None
    try:
        if len(doc) == 0:
            return None, False
        for dpi, qual in ((150, 72), (130, 60), (110, 50), (95, 42), (80, 35), (70, 28), (60, 22)):
            new_doc = fitz.open()
            try:
                for page in doc:
                    pix = page.get_pixmap(dpi=dpi, alpha=False)
                    im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    jb = io.BytesIO()
                    im.save(jb, format="JPEG", quality=qual, optimize=True)
                    rect = page.rect
                    np = new_doc.new_page(width=rect.width, height=rect.height)
                    np.insert_image(rect, stream=jb.getvalue())
                out_bytes = new_doc.tobytes(garbage=4, deflate=True)
            finally:
                new_doc.close()
            if len(out_bytes) <= target_bytes:
                return out_bytes, True
        return out_bytes, False
    finally:
        doc.close()


def merge_pdfs_bytes(pdf_bytes_list):
    if fitz:
        merged = fitz.open()
        try:
            for b in pdf_bytes_list:
                part = fitz.open(stream=b, filetype="pdf")
                merged.insert_pdf(part)
                part.close()
            return merged.tobytes(garbage=3, deflate=True)
        finally:
            merged.close()
    if PdfReader and PdfWriter:
        writer = PdfWriter()
        for b in pdf_bytes_list:
            reader = PdfReader(io.BytesIO(b))
            for page in reader.pages:
                writer.add_page(page)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    return None


def pdf_to_jpg_list(pdf_bytes, max_pages=8):
    if not fitz:
        return []
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    pages_out = []
    try:
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            pix = page.get_pixmap(dpi=160, alpha=False)
            im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            jb = io.BytesIO()
            im.save(jb, format="JPEG", quality=88, optimize=True)
            pages_out.append((i + 1, jb.getvalue()))
    finally:
        doc.close()
    return pages_out


# --- Telegram Helpers ---

def send_action(chat_id, action="upload_document"):
    try:
        HTTP.post(f"{TG_API}/sendChatAction", data={"chat_id": chat_id, "action": action}, timeout=4)
    except Exception:
        pass


def send_tg(chat_id, text, reply_markup=None):
    if not chat_id:
        return None
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    try:
        r = HTTP.post(f"{TG_API}/sendMessage", data=payload, timeout=12)
        if r.status_code == 200:
            return (r.json().get("result") or {}).get("message_id")
    except Exception:
        pass
    return None


def edit_tg(chat_id, msg_id, text, reply_markup=None):
    if not chat_id or not msg_id:
        return False
    payload = {"chat_id": chat_id, "message_id": msg_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    try:
        r = HTTP.post(f"{TG_API}/editMessageText", data=payload, timeout=10)
        return r.status_code == 200
    except Exception:
        return False


def send_doc(chat_id, file_bytes, filename, caption="", reply_markup=None):
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", str(filename or "file"))[:80]
    data = {"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    try:
        HTTP.post(
            f"{TG_API}/sendDocument",
            data=data,
            files={"document": (safe_name, io.BytesIO(file_bytes))},
            timeout=25
        )
    except Exception:
        pass


def answer_cb(cb_id, text=""):
    try:
        HTTP.post(f"{TG_API}/answerCallbackQuery", data={"callback_query_id": cb_id, "text": text}, timeout=5)
    except Exception:
        pass


def download_tg_file(file_id):
    try:
        r = HTTP.get(f"{TG_API}/getFile", params={"file_id": file_id}, timeout=10)
        if r.status_code != 200:
            return None, "Telegram file info error"
        info = r.json().get("result") or {}
        if info.get("file_size", 0) > MAX_FILE_BYTES:
            return None, "File 18 MB se badi hai! Kripya chhoti file bhejein."
        fpath = info.get("file_path")
        if not fpath:
            return None, "File path nahi mila"
        r2 = HTTP.get(f"{TG_FILE_API}/{fpath}", timeout=25)
        if r2.status_code == 200:
            return r2.content, None
        return None, f"Download HTTP {r2.status_code}"
    except Exception as e:
        return None, type(e).__name__


def check_channel_joined(chat_id):
    if is_admin(chat_id):
        return True
    with STATE_LOCK:
        ch = (STATE.get("force_channel") or "").strip()
    if not ch:
        return True
    try:
        r = HTTP.get(f"{TG_API}/getChatMember", params={"chat_id": ch, "user_id": chat_id}, timeout=6)
        if r.status_code == 200:
            st = (r.json().get("result") or {}).get("status", "")
            return st in ("creator", "administrator", "member")
    except Exception:
        return True
    return False


def broadcast_async(user_ids, text, notify_admin_label=None):
    def _run():
        sent = 0
        for uid in user_ids:
            if send_tg(uid, text):
                sent += 1
            time.sleep(0.07)
        if notify_admin_label and ADMIN_CHAT_ID:
            send_tg(ADMIN_CHAT_ID, f"📣 {notify_admin_label} (<code>{sent}</code> users notified).")
    threading.Thread(target=_run, daemon=True).start()


# --- Keyboards ---

def get_main_kb(chat_id):
    rows = [
        [{"text": "🎯 Exam Form Presets"}, {"text": "🏷️ Photo + Name & Date"}],
        [{"text": "✍️ Clean Signature"}, {"text": "📸 Photo Print Sheet"}],
        [{"text": "📄 PDF Master Tools"}, {"text": "🎛️ Custom Size / KB"}],
        [{"text": "❓ Kaise Use Karein"}]
    ]
    if is_admin(chat_id):
        rows.append([{"text": "👑 Admin Panel"}])
    return {"keyboard": rows, "resize_keyboard": True}


def get_admin_kb():
    with STATE_LOCK:
        maint_on = not STATE.get("bot_active", True)
    m_btn = "🛠️ Maintenance: ON 🔴" if maint_on else "🛠️ Maintenance: OFF 🟢"
    return {
        "keyboard": [
            [{"text": "📊 Admin Analytics"}, {"text": "👥 Recent Users"}],
            [{"text": m_btn}, {"text": "📢 Broadcast All"}],
            [{"text": "📣 Force-Join Channel"}, {"text": "📝 Edit Welcome Tip"}],
            [{"text": "🚫 Ban / Unban User"}, {"text": "📦 Export DB"}],
            [{"text": "🔙 Student Menu"}]
        ],
        "resize_keyboard": True
    }


def kb_exam_categories():
    return {
        "inline_keyboard": [
            [{"text": "🎓 NTA (JEE / NEET / CUET / IHM)", "callback_data": "CAT_NTA"}],
            [{"text": "🚆 Railway (RRB NTPC / ALP / Group D)", "callback_data": "CAT_RRB"}],
            [{"text": "🏛️ SSC (CGL / CHSL / GD) & UPSC", "callback_data": "CAT_SSC_UPSC"}],
            [{"text": "🏦 Banking (IBPS / SBI PO & Clerk)", "callback_data": "CAT_BANK"}],
            [{"text": "🗺️ State Govt / PAN / College", "callback_data": "CAT_STATE"}]
        ]
    }


def kb_exam_items(cat_key):
    cat = EXAM_PRESETS[cat_key]
    rows = [[{"text": item["label"], "callback_data": f"PRE_{k}"}] for k, item in cat["items"].items()]
    rows.append([{"text": "🔙 Back to Exams", "callback_data": "CAT_HOME"}])
    return {"inline_keyboard": rows}


def kb_print_sheet_options():
    return {
        "inline_keyboard": [
            [
                {"text": "✨ 6 Photos (4×6 Studio)", "callback_data": "SHT_4X6_6"},
                {"text": "✨ 8 Photos (4×6 Studio)", "callback_data": "SHT_4X6_8"}
            ],
            [
                {"text": "📄 8 Photos (A4)", "callback_data": "SHT_A4_8"},
                {"text": "📄 12 Photos (A4)", "callback_data": "SHT_A4_12"}
            ],
            [
                {"text": "📄 16 Photos (A4)", "callback_data": "SHT_A4_16"},
                {"text": "📄 24 Photos (A4)", "callback_data": "SHT_A4_24"}
            ],
            [
                {"text": "🔥 30 Photos (A4 Full)", "callback_data": "SHT_A4_30"},
                {"text": "🔥 36 Photos (A4 Mini)", "callback_data": "SHT_A4_36"}
            ],
            [{"text": "🔢 Custom Count on A4 (1-36)", "callback_data": "SHT_A4_CUSTOM"}]
        ]
    }


def kb_pdf_tools():
    return {
        "inline_keyboard": [
            [{"text": "🖼️ Photos → 1 PDF (Marksheet / ID)", "callback_data": "PDF_IMG2PDF"}],
            [{"text": "📉 Compress Heavy PDF (Exact KB)", "callback_data": "PDF_COMPRESS"}],
            [{"text": "📎 Merge 2+ PDFs into 1 PDF", "callback_data": "PDF_MERGE"}],
            [{"text": "🔄 PDF Pages → JPG Images", "callback_data": "PDF_TO_JPG"}]
        ]
    }


def kb_pdf_compress_sizes():
    return {
        "inline_keyboard": [
            [
                {"text": "Under 100 KB", "callback_data": "PDFC_95"},
                {"text": "Under 200 KB", "callback_data": "PDFC_190"}
            ],
            [
                {"text": "Under 300 KB", "callback_data": "PDFC_285"},
                {"text": "Under 500 KB", "callback_data": "PDFC_480"}
            ],
            [{"text": "🎛️ Custom KB daalna hai", "callback_data": "PDFC_CUSTOM"}]
        ]
    }


def kb_quick_image_actions():
    return {
        "inline_keyboard": [
            [{"text": "🎯 Exam Form Presets (JEE/NEET/SSC/RRB)", "callback_data": "CAT_HOME"}],
            [
                {"text": "📸 Photo Print Sheet", "callback_data": "QUICK_SHEET"},
                {"text": "🏷️ Add Name & Date", "callback_data": "QUICK_NAME_DATE"}
            ],
            [
                {"text": "✍️ Clean Signature", "callback_data": "QUICK_CLEAN_SIG"},
                {"text": "🎛️ Custom Size / KB", "callback_data": "QUICK_CUSTOM"}
            ]
        ]
    }


def kb_after_output(include_sheet_pdf=False, toggle_fit=None):
    rows = []
    if toggle_fit == "contain":
        rows.append([{"text": "✂️ Zoom & Fill Frame (Crop Sides)", "callback_data": "TOGGLE_FIT_crop"}])
    elif toggle_fit == "crop":
        rows.append([{"text": "🖼️ Full Photo (No Crop)", "callback_data": "TOGGLE_FIT_contain"}])
    if include_sheet_pdf:
        rows.append([{"text": "📄 Download Exact-Scale Print PDF", "callback_data": "SHEET_TO_PDF"}])
        rows.append([{"text": "🔢 Change Photo Count (Same Photo)", "callback_data": "QUICK_SHEET"}])
    rows.append([
        {"text": "🎯 Exam Presets", "callback_data": "CAT_HOME"},
        {"text": "📄 PDF Tools", "callback_data": "PDF_HOME"}
    ])
    return {"inline_keyboard": rows}


def set_session(chat_id, mode, keep_pending=False, **extra):
    with SESSION_LOCK:
        old = USER_SESSIONS.get(str(chat_id)) or {}
        s = {"mode": mode, "ts": time.time()}
        if keep_pending and old.get("pending_bytes"):
            s["pending_bytes"] = old["pending_bytes"]
            s["pending_kind"] = old.get("pending_kind")
            s["pending_name"] = old.get("pending_name")
        if old.get("last_sheet_jpg"):
            s["last_sheet_jpg"] = old["last_sheet_jpg"]
            s["last_sheet_meta"] = old.get("last_sheet_meta")
        if old.get("last_img_job"):
            s["last_img_job"] = old["last_img_job"]
        s.update(extra)
        USER_SESSIONS[str(chat_id)] = s


def get_session(chat_id):
    with SESSION_LOCK:
        return USER_SESSIONS.get(str(chat_id))


def clear_session(chat_id, keep_last_sheet=False):
    with SESSION_LOCK:
        old = USER_SESSIONS.pop(str(chat_id), None)
        if keep_last_sheet and old and old.get("last_sheet_jpg"):
            USER_SESSIONS[str(chat_id)] = {
                "mode": "IDLE",
                "ts": time.time(),
                "last_sheet_jpg": old["last_sheet_jpg"],
                "last_sheet_meta": old.get("last_sheet_meta"),
                "pending_bytes": old.get("pending_bytes"),
                "pending_kind": old.get("pending_kind"),
                "pending_name": old.get("pending_name")
            }


# --- Processing Runners (Reusable for both direct upload & instant pending file) ---

def run_preset_job(chat_id, pkey, raw, fkind, fit_mode="auto"):
    preset = ALL_PRESETS.get(pkey)
    if not preset:
        return
    send_action(chat_id)
    if preset["kind"] == "pdf":
        if fkind == "image":
            out_pdf = images_to_pdf([raw], max_kb=preset["max_kb"])
        else:
            out_pdf, _ = compress_pdf_target_kb(raw, preset["max_kb"])
        if not out_pdf:
            send_tg(chat_id, "❌ PDF compress nahi ho paya. Kripya valid PDF ya photo bhejein.")
            return
        clear_session(chat_id)
        record_processed(chat_id, is_pdf=True)
        send_doc(
            chat_id,
            out_pdf,
            f"{pkey.lower()}.pdf",
            f"✅ <b>{esc(preset['label'])} Ready!</b>\n"
            f"• Final Size: <code>{len(out_pdf)/1024:.1f} KB</code> (Limit: {preset['max_kb']} KB)\n"
            f"👉 <i>Direct exam portal par upload kar sakte hain!</i>",
            kb_after_output()
        )
    else:
        if fkind != "image":
            send_tg(chat_id, "⚠️ Is preset ke liye <b>Photo / Image</b> bhejein (PDF nahi).")
            return
        out_jpg, (fw, fh), used_mode = process_preset_image(raw, preset, fit_mode=fit_mode)
        show_toggle = used_mode if preset["kind"] == "photo" else None
        set_session(
            chat_id,
            "IDLE",
            pending_bytes=raw,
            pending_kind="image",
            pending_name="photo.jpg",
            last_img_job={"type": "preset", "pkey": pkey, "raw": raw}
        )
        record_processed(chat_id, is_pdf=False)
        fit_lbl = "Full Photo (No Crop)" if used_mode == "contain" else "Filled Frame"
        send_doc(
            chat_id,
            out_jpg,
            f"{pkey.lower()}.jpg",
            f"✅ <b>{esc(preset['label'])} Ready!</b>\n"
            f"• Size: <code>{fw}×{fh} px</code> | DPI: <code>{preset.get('dpi', 200)}</code>\n"
            f"• Weight: <code>{len(out_jpg)/1024:.1f} KB</code> | Fit: <code>{fit_lbl}</code>\n"
            f"👉 <i>Direct portal upload ready!</i>",
            kb_after_output(toggle_fit=show_toggle)
        )


def run_print_sheet_job(chat_id, raw, sheet_type, count, fit_mode="auto"):
    send_action(chat_id)
    sheet_jpg, meta = make_print_sheet(raw, sheet_type=sheet_type, count=count, fit_mode=fit_mode)
    set_session(
        chat_id,
        "IDLE",
        pending_bytes=raw,
        pending_kind="image",
        pending_name="photo.jpg",
        last_sheet_jpg=sheet_jpg,
        last_sheet_meta=meta,
        last_img_job={"type": "sheet", "sheet_type": sheet_type, "count": count, "raw": raw}
    )
    record_processed(chat_id, is_pdf=False)
    fname = f"studio_{sheet_type.lower()}_{meta['count']}_photos.jpg"
    send_doc(
        chat_id,
        sheet_jpg,
        fname,
        f"✅ <b>Studio Print Sheet Ready!</b>\n"
        f"• Layout: <code>{meta['count']} Photos</code> ({meta['cols']}×{meta['rows']} grid)\n"
        f"• Paper: <code>{esc(meta['size_label'])}</code> | 300 DPI\n"
        f"• Crisp cut-borders &amp; scissor guides included.\n\n"
        f"💡 <i>Print shop par exact 1:1 size ke liye neeche se Print PDF bhi le sakte hain!</i>",
        kb_after_output(include_sheet_pdf=True, toggle_fit=meta.get("used_mode"))
    )


def run_name_date_job(chat_id, raw, name_t, date_t, kb_val, fit_mode="auto"):
    send_action(chat_id)
    out_jpg, (fw, fh), used_mode = add_name_date_strip(raw, name_t, date_t, max_kb=kb_val, fit_mode=fit_mode)
    set_session(
        chat_id,
        "IDLE",
        pending_bytes=raw,
        pending_kind="image",
        pending_name="photo.jpg",
        last_img_job={"type": "name_date", "raw": raw, "name": name_t, "date": date_t, "kb": kb_val}
    )
    record_processed(chat_id, is_pdf=False)
    send_doc(
        chat_id,
        out_jpg,
        "photo_name_dop.jpg",
        f"✅ <b>Name &amp; Date Photo Ready!</b>\n"
        f"• Size: <code>{fw}×{fh} px</code> | <code>{len(out_jpg)/1024:.1f} KB</code>\n"
        f"👉 <i>Direct exam form upload ready!</i>",
        kb_after_output(toggle_fit=used_mode)
    )


def run_custom_img_job(chat_id, raw, cw, ch, target_kb, fit_mode="auto"):
    send_action(chat_id)
    img = _open_image_safe(raw)
    used_mode = None
    if cw and ch:
        img, used_mode = fit_photo_smart(img, cw, ch, fit_mode=fit_mode)
    out_jpg, (fw, fh) = encode_jpeg_target_kb(img, max_kb=target_kb, dpi=200)
    set_session(
        chat_id,
        "IDLE",
        pending_bytes=raw,
        pending_kind="image",
        pending_name="photo.jpg",
        last_img_job={"type": "custom", "raw": raw, "w": cw, "h": ch, "kb": target_kb} if (cw and ch) else None
    )
    record_processed(chat_id, is_pdf=False)
    send_doc(
        chat_id,
        out_jpg,
        f"custom_{target_kb}kb.jpg",
        f"✅ <b>Custom Image Ready!</b>\n• Size: <code>{fw}×{fh} px</code> | <code>{len(out_jpg)/1024:.1f} KB</code>",
        kb_after_output(toggle_fit=used_mode)
    )


def run_clean_sig_job(chat_id, raw):
    send_action(chat_id)
    img = clean_signature_image(_open_image_safe(raw))
    img = pad_to_exact_size(img, 400, 180)
    out_jpg, (fw, fh) = encode_jpeg_target_kb(img, max_kb=19, min_kb=8, dpi=200)
    clear_session(chat_id)
    record_processed(chat_id, is_pdf=False)
    send_doc(
        chat_id,
        out_jpg,
        "clean_signature.jpg",
        f"✅ <b>Signature Cleaned (Pure White BG)!</b>\n"
        f"• Shadow Removed | <code>{fw}×{fh} px</code> | <code>{len(out_jpg)/1024:.1f} KB</code>\n"
        f"👉 <i>JEE, NEET, SSC, Railway &amp; Bank sab mein chalega!</i>",
        kb_after_output()
    )


# --- Callback Handler ---

def handle_callback(cb):
    cb_id = cb.get("id")
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    msg_id = msg.get("message_id")
    chat_id = touch_user(msg.get("chat") or cb.get("from", {}))
    if not chat_id:
        return

    admin_flag = is_admin(chat_id)
    with STATE_LOCK:
        u_rec = STATE.get("users", {}).get(chat_id, {})
        force_ch = (STATE.get("force_channel") or "").strip()
        if not admin_flag and u_rec.get("banned"):
            answer_cb(cb_id, "Access restricted.")
            return
        if not admin_flag and not STATE.get("bot_active", True):
            answer_cb(cb_id, "Maintenance Active")
            send_tg(chat_id, STATE.get("maintenance_msg", "🛠️ Maintenance active."))
            return

    if not check_channel_joined(chat_id):
        answer_cb(cb_id, "Pehle channel join karein!")
        ch_clean = force_ch.lstrip("@")
        send_tg(
            chat_id,
            f"🔒 <b>Channel Join Required!</b>\nPehle join karein, phir retry karein 👇",
            {"inline_keyboard": [[{"text": f"📢 Join @{ch_clean}", "url": f"https://t.me/{ch_clean}"}]]}
        )
        return

    sess = get_session(chat_id) or {}
    pend_bytes = sess.get("pending_bytes")
    pend_kind = sess.get("pending_kind")

    if data == "CAT_HOME":
        answer_cb(cb_id)
        txt_out = "🎯 <b>Apna Exam Chunein:</b>\nNiche click karke exact govt-form size banayein 👇"
        if not edit_tg(chat_id, msg_id, txt_out, kb_exam_categories()):
            send_tg(chat_id, txt_out, kb_exam_categories())

    elif data.startswith("CAT_"):
        cat_key = data[4:]
        if cat_key in EXAM_PRESETS:
            answer_cb(cb_id)
            txt_out = f"<b>{EXAM_PRESETS[cat_key]['title']}</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 Kya banana hai select karein:"
            if not edit_tg(chat_id, msg_id, txt_out, kb_exam_items(cat_key)):
                send_tg(chat_id, txt_out, kb_exam_items(cat_key))

    elif data.startswith("PRE_"):
        pkey = data[4:]
        preset = ALL_PRESETS.get(pkey)
        if not preset:
            answer_cb(cb_id, "Not found")
            return
        # If user already uploaded a matching file just before tapping, process immediately!
        if pend_bytes and ((preset["kind"] == "pdf") or (pend_kind == "image")):
            answer_cb(cb_id, "Processing your file...")
            run_preset_job(chat_id, pkey, pend_bytes, pend_kind)
            return

        answer_cb(cb_id, "Selected ✅")
        set_session(chat_id, "WAIT_PRESET_FILE", preset_key=pkey)
        if preset["kind"] == "pdf":
            send_tg(
                chat_id,
                f"📄 <b>{esc(preset['label'])}</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                f"👉 Apna <b>PDF</b> ya <b>Document Photo</b> yahan bhejein (Limit: <code>{preset['max_kb']} KB</code>)."
            )
        else:
            extra_tip = "\n✨ <i>Auto Shadow-Removal &amp; White BG Cleaner ON!</i>" if preset.get("clean") else ""
            send_tg(
                chat_id,
                f"✅ <b>{esc(preset['label'])}</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                f"• Size: <code>{preset['w']}×{preset['h']} px</code> | Range: <code>{preset.get('min_kb', 0)}–{preset['max_kb']} KB</code>{extra_tip}\n\n"
                f"👉 Ab apni <b>Photo / Image</b> yahan bhejein!"
            )

    elif data == "QUICK_SHEET":
        answer_cb(cb_id)
        txt_out = (
            "📸 <b>Studio Photo Print Sheet</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👇 Sheet par <b>kitne photos (parts)</b> chahiye select karein:\n"
            "• <b>4×6 Studio:</b> 6 ya 8 photos (zero waste glossy print)\n"
            "• <b>A4 Full:</b> 8 se 36 photos (cutting guides ke saath)"
        )
        if not edit_tg(chat_id, msg_id, txt_out, kb_print_sheet_options()):
            send_tg(chat_id, txt_out, kb_print_sheet_options())

    elif data.startswith("SHT_"):
        parts = data.split("_")
        sheet_type = parts[1]  # "A4" or "4X6"
        val = parts[2]
        if val == "CUSTOM":
            answer_cb(cb_id)
            set_session(chat_id, "WAIT_SHEET_CUSTOM_COUNT", keep_pending=True, sheet_type="A4")
            send_tg(chat_id, "🔢 A4 sheet par kitne photos chahiye? <b>1 se 36</b> ke beech number bhejein (jaise <code>10</code>, <code>18</code>, <code>25</code>):")
            return

        cnt = int(val)
        if pend_bytes and pend_kind == "image":
            answer_cb(cb_id, f"Making {cnt}-photo sheet...")
            run_print_sheet_job(chat_id, pend_bytes, sheet_type, cnt)
            return

        answer_cb(cb_id, f"{cnt} Photos Selected ✅")
        set_session(chat_id, "WAIT_SHEET_PHOTO", sheet_type=sheet_type, sheet_count=cnt)
        lbl = "4×6 Glossy Studio" if sheet_type == "4X6" else "A4 Sheet"
        send_tg(
            chat_id,
            f"📸 <b>{cnt} Photos on {lbl}</b> Selected!\n━━━━━━━━━━━━━━━━━━━━\n"
            f"👉 Ab apni clear <b>Passport Photo</b> yahan bhejein!"
        )

    elif data == "SHEET_TO_PDF":
        sheet_jpg = sess.get("last_sheet_jpg")
        meta = sess.get("last_sheet_meta") or {}
        if not sheet_jpg:
            answer_cb(cb_id, "Sheet expire ho gayi, dobara banayein.")
            return
        answer_cb(cb_id, "Creating Print PDF...")
        send_action(chat_id)
        pdf_b = jpg_sheet_to_exact_pdf(sheet_jpg, page_mm=meta.get("page_mm", (210.0, 297.0)))
        record_processed(chat_id, is_pdf=True)
        fname = f"print_ready_{meta.get('sheet_type', 'A4').lower()}_{meta.get('count', 8)}_photos.pdf"
        send_doc(
            chat_id,
            pdf_b,
            fname,
            f"✅ <b>Exact-Scale Print PDF Ready!</b>\n"
            f"• Paper: <code>{esc(meta.get('size_label', 'A4'))}</code> | Size: <code>{len(pdf_b)/1024:.1f} KB</code>\n"
            f"💡 <i>Print shop par 'Actual Size / 100%' par print karwayein — exact 3.5×4.5 cm niklega!</i>"
        )

    elif data == "QUICK_NAME_DATE":
        answer_cb(cb_id)
        if pend_bytes and pend_kind == "image":
            set_session(chat_id, "WAIT_NAME_DATE_TEXT", photo_bytes=pend_bytes)
            send_tg(
                chat_id,
                "🏷️ <b>Name &amp; Date Strip</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                "👉 Apna <b>Naam aur Date</b> bhejein:\n"
                "<code>RAHUL SHARMA | 07-12-2026</code>\n"
                "<i>(Sirf naam bhi bhej sakte hain)</i>"
            )
        else:
            set_session(chat_id, "WAIT_NAME_DATE_PHOTO")
            send_tg(chat_id, "🏷️ Pehle apni <b>Passport Photo</b> yahan bhejein!")

    elif data.startswith("NDKB_"):
        kb_val = int(data.split("_")[1])
        raw_p = sess.get("photo_bytes")
        name_t = sess.get("nd_name", "")
        date_t = sess.get("nd_date", "")
        if not raw_p or not name_t:
            answer_cb(cb_id, "Session expired, dubara try karein.")
            return
        answer_cb(cb_id, "Creating photo...")
        run_name_date_job(chat_id, raw_p, name_t, date_t, kb_val)

    elif data.startswith("TOGGLE_FIT_"):
        new_mode = data.split("_")[-1]
        job = sess.get("last_img_job")
        if not job or not job.get("raw"):
            answer_cb(cb_id, "Photo session expired, dobara upload karein.")
            return
        answer_cb(cb_id, "Updating fit...")
        jtype = job.get("type")
        if jtype == "preset":
            run_preset_job(chat_id, job["pkey"], job["raw"], "image", fit_mode=new_mode)
        elif jtype == "sheet":
            run_print_sheet_job(chat_id, job["raw"], job["sheet_type"], job["count"], fit_mode=new_mode)
        elif jtype == "name_date":
            run_name_date_job(chat_id, job["raw"], job["name"], job["date"], job["kb"], fit_mode=new_mode)
        elif jtype == "custom":
            run_custom_img_job(chat_id, job["raw"], job["w"], job["h"], job["kb"], fit_mode=new_mode)

    elif data == "CANCEL_FLOW":
        clear_session(chat_id)
        answer_cb(cb_id, "Cancelled")
        edit_tg(chat_id, msg_id, "❌ Cancelled. Naya tool neeche menu se chunein.")

    elif data == "QUICK_CLEAN_SIG":
        if pend_bytes and pend_kind == "image":
            answer_cb(cb_id, "Cleaning signature...")
            run_clean_sig_job(chat_id, pend_bytes)
        else:
            answer_cb(cb_id)
            set_session(chat_id, "WAIT_CLEAN_SIG")
            send_tg(chat_id, "✍️ Apne signature ki <b>Photo</b> yahan bhejein!")

    elif data == "QUICK_CUSTOM":
        answer_cb(cb_id)
        set_session(chat_id, "WAIT_CUSTOM_SPEC", keep_pending=True)
        send_tg(
            chat_id,
            "🎛️ <b>Custom Size / KB</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "• Sirf target KB: <code>45</code> ya <code>200</code>\n"
            "• Exact px + KB: <code>200x230 | 45</code>"
        )

    elif data == "PDF_HOME":
        answer_cb(cb_id)
        txt_out = "📄 <b>PDF Master Tools</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 Apna tool chunein:"
        if not edit_tg(chat_id, msg_id, txt_out, kb_pdf_tools()):
            send_tg(chat_id, txt_out, kb_pdf_tools())

    elif data == "PDF_IMG2PDF":
        answer_cb(cb_id, "Send photos")
        initial = [pend_bytes] if (pend_bytes and pend_kind == "image") else []
        set_session(chat_id, "COLLECT_IMG2PDF", files=initial, status_msg_id=None)
        if initial:
            mid = send_tg(
                chat_id,
                "🖼️ <b>Photos → PDF Maker</b>\n📥 Photo <code>#1</code> added! Aur photos bhejein ya PDF banayein 👇",
                {
                    "inline_keyboard": [
                        [{"text": "✅ Make PDF (1 page, < 300 KB)", "callback_data": "BUILD_IMG2PDF_285"}],
                        [{"text": "✅ Make HD PDF (1 page)", "callback_data": "BUILD_IMG2PDF_0"}]
                    ]
                }
            )
            with SESSION_LOCK:
                if str(chat_id) in USER_SESSIONS:
                    USER_SESSIONS[str(chat_id)]["status_msg_id"] = mid
        else:
            send_tg(
                chat_id,
                "🖼️ <b>Photos → Single PDF Maker</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                "👉 Apni saari photos bhejein (ek-ek karke ya ek saath album mein).\n"
                "Uske baad <b>Make PDF</b> button daba dein!"
            )

    elif data.startswith("BUILD_IMG2PDF_"):
        if not sess or sess.get("mode") != "COLLECT_IMG2PDF" or not sess.get("files"):
            answer_cb(cb_id, "Pehle kam se kam 1 photo bhejein!")
            return
        max_kb = int(data.split("_")[-1]) or None
        files = list(sess["files"])
        clear_session(chat_id)
        answer_cb(cb_id, "Building PDF...")
        send_action(chat_id)
        pdf_bytes = images_to_pdf(files, max_kb=max_kb)
        if not pdf_bytes:
            send_tg(chat_id, "❌ PDF banane mein error aaya.", get_main_kb(chat_id))
            return
        record_processed(chat_id, is_pdf=True)
        send_doc(
            chat_id,
            pdf_bytes,
            f"exam_document_{int(time.time())}.pdf",
            f"✅ <b>PDF Ready!</b>\n• Pages: <code>{len(files)}</code> | Size: <code>{len(pdf_bytes)/1024:.1f} KB</code>",
            kb_after_output()
        )

    elif data == "PDF_COMPRESS":
        answer_cb(cb_id)
        txt_out = "📉 <b>PDF Compressor</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 PDF kitne KB ke andar chahiye?"
        if not edit_tg(chat_id, msg_id, txt_out, kb_pdf_compress_sizes()):
            send_tg(chat_id, txt_out, kb_pdf_compress_sizes())

    elif data.startswith("PDFC_"):
        val = data[5:]
        if val == "CUSTOM":
            answer_cb(cb_id)
            set_session(chat_id, "WAIT_PDFC_KB", keep_pending=True)
            send_tg(chat_id, "🎛️ Target KB number bhejein (jaise <code>150</code> ya <code>250</code>):")
            return
        kb = int(val)
        if pend_bytes and pend_kind == "pdf":
            answer_cb(cb_id, f"Compressing < {kb} KB...")
            send_action(chat_id)
            out_pdf, ok = compress_pdf_target_kb(pend_bytes, kb)
            clear_session(chat_id)
            if not out_pdf:
                send_tg(chat_id, "❌ PDF compress error.")
                return
            record_processed(chat_id, is_pdf=True)
            send_doc(
                chat_id,
                out_pdf,
                f"compressed_{kb}kb.pdf",
                f"✅ <b>PDF Compressed!</b>\n• Pehle: <code>{len(pend_bytes)/1024:.1f} KB</code> → Ab: <code>{len(out_pdf)/1024:.1f} KB</code>" + ("" if ok else "\n⚠️ <i>Lowest possible size reached.</i>"),
                kb_after_output()
            )
            return

        answer_cb(cb_id)
        set_session(chat_id, "WAIT_PDF_COMPRESS", max_kb=kb)
        send_tg(chat_id, f"📉 Target: <b>Under {kb} KB</b>\n👉 Ab apni <b>PDF file</b> yahan bhejein!")

    elif data == "PDF_MERGE":
        answer_cb(cb_id, "Send PDFs")
        initial = [pend_bytes] if (pend_bytes and pend_kind == "pdf") else []
        set_session(chat_id, "COLLECT_MERGE_PDF", files=initial, status_msg_id=None)
        if initial:
            mid = send_tg(
                chat_id,
                "📥 <code>1</code> PDF added! Ab 2nd PDF (aur baaki) yahan bhejein...",
                {"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "CANCEL_FLOW"}]]}
            )
            with SESSION_LOCK:
                if str(chat_id) in USER_SESSIONS:
                    USER_SESSIONS[str(chat_id)]["status_msg_id"] = mid
        else:
            send_tg(chat_id, "📎 <b>Merge Multiple PDFs</b>\n👉 2 ya zyada PDF files yahan bhejein, phir Merge button dabayein.")

    elif data == "BUILD_MERGE_PDF":
        if not sess or sess.get("mode") != "COLLECT_MERGE_PDF" or len(sess.get("files", [])) < 2:
            answer_cb(cb_id, "Kam se kam 2 PDF bhejein!")
            return
        files = list(sess["files"])
        clear_session(chat_id)
        answer_cb(cb_id, "Merging...")
        send_action(chat_id)
        merged = merge_pdfs_bytes(files)
        if not merged:
            send_tg(chat_id, "❌ PDF merge error.", get_main_kb(chat_id))
            return
        record_processed(chat_id, is_pdf=True)
        send_doc(
            chat_id,
            merged,
            f"merged_{int(time.time())}.pdf",
            f"✅ <b>Merged PDF Ready!</b>\n• Combined: <code>{len(files)}</code> PDFs | Size: <code>{len(merged)/1024:.1f} KB</code>",
            kb_after_output()
        )

    elif data == "PDF_TO_JPG":
        if pend_bytes and pend_kind == "pdf":
            answer_cb(cb_id, "Converting pages...")
            send_action(chat_id)
            pages = pdf_to_jpg_list(pend_bytes, max_pages=8)
            clear_session(chat_id)
            if not pages:
                send_tg(chat_id, "❌ PDF pages convert nahi ho paye.")
                return
            record_processed(chat_id, is_pdf=True)
            for pno, jpg_b in pages:
                send_doc(chat_id, jpg_b, f"page_{pno}.jpg", f"🖼️ Page <code>{pno}</code> (<code>{len(jpg_b)/1024:.1f} KB</code>)")
                time.sleep(0.25)
            send_tg(chat_id, f"✅ <code>{len(pages)}</code> pages JPG mein convert ho gaye!", kb_after_output())
            return

        answer_cb(cb_id)
        set_session(chat_id, "WAIT_PDF_TO_JPG")
        send_tg(chat_id, "🔄 <b>PDF → JPG Converter</b>\n👉 Apni <b>PDF file</b> bhejein (max 8 pages JPG banenge).")

    elif data == "ADMIN_SYNC_CLOUD" and admin_flag:
        answer_cb(cb_id, "Syncing...")
        curl = normalize_fb_url(CLOUD_FB_URL)
        if not curl:
            send_tg(chat_id, "⚠️ <code>CLOUD_FB_URL</code> set nahi hai.", get_admin_kb())
            return
        try:
            r = HTTP.get(_fb_endpoint(curl), timeout=10)
            if r.status_code == 200:
                if not CLOUD_LOAD_OK:
                    load_state()
                with STATE_LOCK:
                    raw = json.dumps(STATE, ensure_ascii=False, indent=2).encode("utf-8")
                ok, info = _push_cloud_sync(curl, raw)
                send_tg(
                    chat_id,
                    f"☁️ <b>Cloud Sync {'SUCCESS ✅' if ok else 'FAILED ❌'}</b>\n"
                    f"• Node: <code>/{esc(FB_NODE_NAME)}.json</code>\n"
                    f"• Status: <code>{esc(info)}</code> | Users: <code>{len(STATE.get('users', {}))}</code>",
                    get_admin_kb()
                )
            else:
                send_tg(chat_id, f"❌ Firebase Auth Error: <code>HTTP {r.status_code}</code>", get_admin_kb())
        except Exception as e:
            send_tg(chat_id, f"❌ Cloud Error: <code>{esc(type(e).__name__)}</code>", get_admin_kb())


# --- File Upload Handler ---

def _extract_incoming_file(msg):
    if msg.get("photo"):
        return msg["photo"][-1]["file_id"], "image", "photo.jpg"
    doc = msg.get("document")
    if doc:
        mime = (doc.get("mime_type") or "").lower()
        fname = doc.get("file_name") or "file"
        if "pdf" in mime or fname.lower().endswith(".pdf"):
            return doc["file_id"], "pdf", fname
        if mime.startswith("image/") or fname.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp")):
            return doc["file_id"], "image", fname
    return None, None, None


def handle_media(chat_id, msg):
    fid, fkind, fname = _extract_incoming_file(msg)
    if not fid:
        send_tg(chat_id, "⚠️ Sirf <b>Photo (JPG/PNG/WebP)</b> ya <b>PDF</b> file bhejein.")
        return

    raw, err = download_tg_file(fid)
    if err:
        send_tg(chat_id, f"❌ File download nahi ho payi: <code>{esc(err)}</code>")
        return

    sess = get_session(chat_id)
    mode = (sess or {}).get("mode")

    # Smart instant-action: if user sent a file directly without choosing a mode first, remember it!
    if not sess or mode in (None, "IDLE"):
        set_session(chat_id, "IDLE", pending_bytes=raw, pending_kind=fkind, pending_name=fname)
        if fkind == "image":
            send_tg(chat_id, "📥 <b>Photo received!</b> Ab bas neeche tap karein — dobara upload nahi karni padegi 👇", kb_quick_image_actions())
        else:
            send_tg(chat_id, "📥 <b>PDF received!</b> Kya karna hai select karein 👇", kb_pdf_tools())
        return

    try:
        if mode == "WAIT_PRESET_FILE":
            run_preset_job(chat_id, sess.get("preset_key"), raw, fkind)

        elif mode == "WAIT_NAME_DATE_PHOTO":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Kripya apni <b>Passport Photo</b> bhejein.")
                return
            set_session(chat_id, "WAIT_NAME_DATE_TEXT", photo_bytes=raw)
            send_tg(
                chat_id,
                "✅ Photo mil gayi!\n━━━━━━━━━━━━━━━━━━━━\n"
                "👉 Ab apna <b>Naam aur Date</b> bhejein:\n"
                "<code>RAHUL SHARMA | 07-12-2026</code>\n\n"
                "<i>(Sirf naam bhi likh sakte hain — agli step mein KB size choose karne ka option milega)</i>"
            )

        elif mode == "WAIT_CLEAN_SIG":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Signature ki <b>Photo</b> bhejein.")
                return
            run_clean_sig_job(chat_id, raw)

        elif mode == "WAIT_SHEET_PHOTO":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Apni <b>Passport Photo</b> bhejein.")
                return
            run_print_sheet_job(chat_id, raw, sess.get("sheet_type", "A4"), sess.get("sheet_count", 12))

        elif mode == "WAIT_CUSTOM_FILE":
            target_kb = sess["max_kb"]
            cw, ch = sess.get("w"), sess.get("h")
            send_action(chat_id)
            if fkind == "pdf":
                out_pdf, ok = compress_pdf_target_kb(raw, target_kb)
                if not out_pdf:
                    send_tg(chat_id, "❌ PDF compress nahi ho paya.")
                    return
                clear_session(chat_id)
                record_processed(chat_id, is_pdf=True)
                note = "" if ok else "\n⚠️ <i>Lowest possible size reached.</i>"
                send_doc(chat_id, out_pdf, f"compressed_{target_kb}kb.pdf", f"✅ <b>Custom PDF Ready!</b>\n• Size: <code>{len(out_pdf)/1024:.1f} KB</code>{note}", kb_after_output())
            else:
                run_custom_img_job(chat_id, raw, cw, ch, target_kb)

        elif mode == "COLLECT_IMG2PDF":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Yahan sirf <b>Photos</b> bhejein, phir Make PDF dabayein.")
                return
            with SESSION_LOCK:
                s = USER_SESSIONS.get(str(chat_id))
                if not s or s.get("mode") != "COLLECT_IMG2PDF":
                    return
                if len(s["files"]) < 25:
                    s["files"].append(raw)
                cnt = len(s["files"])
                st_mid = s.get("status_msg_id")

            kb = {
                "inline_keyboard": [
                    [{"text": f"✅ Make PDF ({cnt} pages, < 300 KB)", "callback_data": "BUILD_IMG2PDF_285"}],
                    [{"text": f"✅ Make HD PDF ({cnt} pages)", "callback_data": "BUILD_IMG2PDF_0"}],
                    [{"text": "❌ Cancel", "callback_data": "CANCEL_FLOW"}]
                ]
            }
            st_txt = f"📥 <code>{cnt}</code> photo(s) added! Aur bhejein ya PDF banayein 👇"
            if st_mid and edit_tg(chat_id, st_mid, st_txt, kb):
                return
            new_mid = send_tg(chat_id, st_txt, kb)
            with SESSION_LOCK:
                if str(chat_id) in USER_SESSIONS:
                    USER_SESSIONS[str(chat_id)]["status_msg_id"] = new_mid

        elif mode == "WAIT_PDF_COMPRESS":
            if fkind != "pdf":
                send_tg(chat_id, "⚠️ Kripya <b>PDF file</b> bhejein.")
                return
            target_kb = sess["max_kb"]
            send_action(chat_id)
            out_pdf, ok = compress_pdf_target_kb(raw, target_kb)
            if not out_pdf:
                send_tg(chat_id, "❌ PDF compress error.")
                return
            clear_session(chat_id)
            record_processed(chat_id, is_pdf=True)
            out_name = fname if fname.lower().endswith(".pdf") else f"{fname}.pdf"
            send_doc(
                chat_id,
                out_pdf,
                f"compressed_{out_name}",
                f"✅ <b>PDF Compressed!</b>\n• Pehle: <code>{len(raw)/1024:.1f} KB</code> → Ab: <code>{len(out_pdf)/1024:.1f} KB</code>" + ("" if ok else "\n⚠️ <i>Lowest possible size reached.</i>"),
                kb_after_output()
            )

        elif mode == "COLLECT_MERGE_PDF":
            if fkind != "pdf":
                send_tg(chat_id, "⚠️ Yahan sirf <b>PDF files</b> bhejein.")
                return
            with SESSION_LOCK:
                s = USER_SESSIONS.get(str(chat_id))
                if not s or s.get("mode") != "COLLECT_MERGE_PDF":
                    return
                if len(s["files"]) < 20:
                    s["files"].append(raw)
                cnt = len(s["files"])
                st_mid = s.get("status_msg_id")

            if cnt < 2:
                kb = {"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "CANCEL_FLOW"}]]}
                st_txt = "📥 <code>1</code> PDF added! Ab 2nd PDF (aur baaki) bhejein..."
            else:
                kb = {
                    "inline_keyboard": [
                        [{"text": f"✅ Merge {cnt} PDFs Now", "callback_data": "BUILD_MERGE_PDF"}],
                        [{"text": "❌ Cancel", "callback_data": "CANCEL_FLOW"}]
                    ]
                }
                st_txt = f"📥 <code>{cnt}</code> PDFs added! Aur bhejein ya merge karein 👇"
            if st_mid and edit_tg(chat_id, st_mid, st_txt, kb):
                return
            new_mid = send_tg(chat_id, st_txt, kb)
            with SESSION_LOCK:
                if str(chat_id) in USER_SESSIONS:
                    USER_SESSIONS[str(chat_id)]["status_msg_id"] = new_mid

        elif mode == "WAIT_PDF_TO_JPG":
            if fkind != "pdf":
                send_tg(chat_id, "⚠️ Kripya <b>PDF file</b> bhejein.")
                return
            send_action(chat_id)
            pages = pdf_to_jpg_list(raw, max_pages=8)
            clear_session(chat_id)
            if not pages:
                send_tg(chat_id, "❌ PDF pages convert nahi ho paye.")
                return
            record_processed(chat_id, is_pdf=True)
            for pno, jpg_b in pages:
                send_doc(chat_id, jpg_b, f"page_{pno}.jpg", f"🖼️ Page <code>{pno}</code> (<code>{len(jpg_b)/1024:.1f} KB</code>)")
                time.sleep(0.25)
            send_tg(chat_id, f"✅ <code>{len(pages)}</code> pages JPG mein convert ho gaye!", kb_after_output())

    except Exception as e:
        clear_session(chat_id)
        send_tg(chat_id, f"❌ File process error: <code>{esc(type(e).__name__)}</code>. Kripya valid JPG/PNG/PDF bhejein.", get_main_kb(chat_id))


# --- Message Handler ---

def handle_message(msg):
    global ADMIN_CHAT_ID
    chat_id = touch_user(msg.get("chat", {}))
    if not chat_id:
        return
    if not ADMIN_CHAT_ID:
        ADMIN_CHAT_ID = chat_id

    admin_flag = is_admin(chat_id)
    with STATE_LOCK:
        u_rec = STATE.get("users", {}).get(chat_id, {})
        if not admin_flag and u_rec.get("banned"):
            return
        bot_on = STATE.get("bot_active", True)
        maint_text = STATE.get("maintenance_msg", "🛠️ Bot abhi maintenance mein hai.")
        force_ch = (STATE.get("force_channel") or "").strip()

    if not admin_flag and not bot_on:
        send_tg(chat_id, maint_text)
        return

    if not check_channel_joined(chat_id):
        ch_clean = force_ch.lstrip("@")
        send_tg(
            chat_id,
            f"🔒 <b>Free Access Ke Liye Channel Join Karein!</b>\n"
            f"Pehle join karein, phir <code>/start</code> dabayein 👇",
            {"inline_keyboard": [[{"text": f"📢 Join @{ch_clean}", "url": f"https://t.me/{ch_clean}"}]]}
        )
        return

    if msg.get("photo") or msg.get("document"):
        handle_media(chat_id, msg)
        return

    txt = (msg.get("text") or "").strip()
    if not txt:
        return

    menu_cmds = {
        "/start", "🎯 Exam Form Presets", "🏷️ Photo + Name & Date", "✍️ Clean Signature",
        "📸 Photo Print Sheet", "📄 PDF Master Tools", "🎛️ Custom Size / KB",
        "❓ Kaise Use Karein", "👑 Admin Panel", "📊 Admin Analytics", "👥 Recent Users",
        "📢 Broadcast All", "📣 Force-Join Channel", "📝 Edit Welcome Tip",
        "🚫 Ban / Unban User", "📦 Export DB", "🔙 Student Menu"
    }
    if txt in menu_cmds or txt.startswith("🛠️ Maintenance:"):
        clear_session(chat_id, keep_last_sheet=True)

    # Multi-step text inputs
    sess = get_session(chat_id)
    if sess and sess.get("mode") not in (None, "IDLE"):
        mode = sess["mode"]

        if mode == "WAIT_SHEET_CUSTOM_COUNT":
            m_num = re.match(r"^\s*(\d{1,2})\s*$", txt)
            if not m_num or not (1 <= int(m_num.group(1)) <= 36):
                send_tg(chat_id, "❌ <b>1 se 36</b> ke beech valid number bhejein (e.g. <code>10</code> ya <code>20</code>):")
                return
            cnt = int(m_num.group(1))
            if sess.get("pending_bytes") and sess.get("pending_kind") == "image":
                run_print_sheet_job(chat_id, sess["pending_bytes"], "A4", cnt)
            else:
                set_session(chat_id, "WAIT_SHEET_PHOTO", sheet_type="A4", sheet_count=cnt)
                send_tg(chat_id, f"✅ Set: <b>{cnt} Photos on A4 Sheet</b>\n👉 Ab apni <b>Passport Photo</b> bhejein!")
            return

        elif mode == "WAIT_NAME_DATE_TEXT":
            sep = "|" if "|" in txt else ("," if "," in txt else None)
            if sep:
                parts = [x.strip() for x in txt.split(sep)]
                name_t = parts[0]
                date_t = parts[1] if len(parts) >= 2 else ""
            else:
                name_t, date_t = txt.strip(), ""
            set_session(chat_id, "WAIT_NAME_DATE_KB", photo_bytes=sess.get("photo_bytes"), nd_name=name_t, nd_date=date_t)
            send_tg(
                chat_id,
                f"🏷️ <b>Preview Text:</b>\n• Name: <code>{esc(name_t.upper())}</code>\n• Date: <code>{esc(date_t or 'No Date')}</code>\n\n"
                f"👇 Target file size chunein:",
                {
                    "inline_keyboard": [
                        [
                            {"text": "< 50 KB (SSC / Bank)", "callback_data": "NDKB_48"},
                            {"text": "< 70 KB (Railway)", "callback_data": "NDKB_68"}
                        ],
                        [{"text": "< 180 KB (JEE / NEET / HD)", "callback_data": "NDKB_175"}]
                    ]
                }
            )
            return

        elif mode == "WAIT_CUSTOM_SPEC":
            m_wh = re.match(r"^\s*(\d{2,4})\s*[xX×]\s*(\d{2,4})\s*\|\s*(\d{1,4})\s*$", txt)
            m_kb = re.match(r"^\s*(\d{1,4})\s*(?:kb|KB)?\s*$", txt)
            if m_wh:
                w, h, kb = int(m_wh.group(1)), int(m_wh.group(2)), max(5, min(5000, int(m_wh.group(3))))
            elif m_kb:
                w, h, kb = None, None, max(5, min(5000, int(m_kb.group(1))))
            else:
                send_tg(chat_id, "❌ Format:\n• Sirf KB: <code>45</code>\n• Pixels + KB: <code>200x230 | 45</code>")
                return

            if sess.get("pending_bytes"):
                raw_p = sess["pending_bytes"]
                fk = sess.get("pending_kind")
                send_action(chat_id)
                if fk == "pdf":
                    out_pdf, ok = compress_pdf_target_kb(raw_p, kb)
                    clear_session(chat_id)
                    if out_pdf:
                        record_processed(chat_id, is_pdf=True)
                        send_doc(chat_id, out_pdf, f"custom_{kb}kb.pdf", f"✅ <b>Custom PDF Ready!</b> Size: <code>{len(out_pdf)/1024:.1f} KB</code>", kb_after_output())
                    else:
                        send_tg(chat_id, "❌ PDF compress error.")
                else:
                    run_custom_img_job(chat_id, raw_p, w, h, kb)
                return

            set_session(chat_id, "WAIT_CUSTOM_FILE", w=w, h=h, max_kb=kb)
            dim_txt = f"<code>{w}×{h} px</code> &amp; " if (w and h) else ""
            send_tg(chat_id, f"✅ Set: {dim_txt}Under <code>{kb} KB</code>\n👉 Ab apni <b>Photo ya PDF</b> yahan bhejein!")
            return

        elif mode == "WAIT_PDFC_KB":
            m_kb = re.match(r"^\s*(\d{2,4})\s*(?:kb|KB)?\s*$", txt)
            if not m_kb:
                send_tg(chat_id, "❌ Sirf number bhejein (jaise <code>150</code> ya <code>300</code>):")
                return
            kb = max(30, min(5000, int(m_kb.group(1))))
            if sess.get("pending_bytes") and sess.get("pending_kind") == "pdf":
                send_action(chat_id)
                out_pdf, ok = compress_pdf_target_kb(sess["pending_bytes"], kb)
                clear_session(chat_id)
                if out_pdf:
                    record_processed(chat_id, is_pdf=True)
                    send_doc(chat_id, out_pdf, f"compressed_{kb}kb.pdf", f"✅ <b>PDF Compressed!</b> Size: <code>{len(out_pdf)/1024:.1f} KB</code>", kb_after_output())
                else:
                    send_tg(chat_id, "❌ PDF compress error.")
                return
            set_session(chat_id, "WAIT_PDF_COMPRESS", max_kb=kb)
            send_tg(chat_id, f"✅ Target: Under <code>{kb} KB</code>\n👉 Ab apni <b>PDF file</b> bhejein!")
            return

        elif mode == "ADMIN_BROADCAST" and admin_flag:
            clear_session(chat_id)
            with STATE_LOCK:
                uids = [uid for uid, ud in STATE.get("users", {}).items() if not ud.get("banned")]
            broadcast_async(uids, f"📢 <b>Update:</b>\n\n{esc(txt)}", notify_admin_label="Broadcast complete")
            send_tg(chat_id, f"⏳ <code>{len(uids)}</code> students ko message bheja ja raha hai...", get_admin_kb())
            return

        elif mode == "ADMIN_FORCE_CH" and admin_flag:
            clear_session(chat_id)
            val = "" if txt.upper() == "OFF" else (txt if txt.startswith("@") else "@" + txt)
            with STATE_LOCK:
                STATE["force_channel"] = val
            save_state()
            send_tg(chat_id, f"✅ Force-Join Channel: <code>{esc(val or 'OFF')}</code>", get_admin_kb())
            return

        elif mode == "ADMIN_EDIT_TIP" and admin_flag:
            clear_session(chat_id)
            with STATE_LOCK:
                STATE["promo_banner"] = txt
            save_state()
            send_tg(chat_id, f"✅ Welcome Tip Updated:\n<i>{esc(txt)}</i>", get_admin_kb())
            return

        elif mode == "ADMIN_BAN" and admin_flag:
            clear_session(chat_id)
            parts = txt.split()
            if len(parts) != 2 or parts[0].upper() not in ("BAN", "UNBAN"):
                send_tg(chat_id, "❌ Format: <code>BAN 12345678</code> ya <code>UNBAN 12345678</code>", get_admin_kb())
                return
            act, tid = parts[0].upper(), parts[1].strip()
            with STATE_LOCK:
                uobj = STATE.get("users", {}).get(tid)
                if not uobj:
                    send_tg(chat_id, "❌ User nahi mila.", get_admin_kb())
                    return
                uobj["banned"] = (act == "BAN")
            save_state()
            send_tg(chat_id, f"{'🚫 BANNED' if act == 'BAN' else '✅ UNBANNED'}: <code>{esc(tid)}</code>", get_admin_kb())
            return

    # Student Menu Commands
    if txt in ("/start", "🔙 Student Menu"):
        with STATE_LOCK:
            tip = STATE.get("promo_banner", "")
        send_tg(
            chat_id,
            f"👋 <b>Welcome to Exam Form Photo &amp; PDF Studio!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"JEE, NEET, IHM, Railway, SSC, UPSC, Bank &amp; State Govt forms ke liye 1-tap studio-grade tools:\n\n"
            f"• 🎯 <b>Exam Form Presets:</b> Exact px, DPI &amp; KB size.\n"
            f"• 🏷️ <b>Photo + Name &amp; Date:</b> Crisp white strip par Name + DOP.\n"
            f"• ✍️ <b>Clean Signature:</b> Phone shadows hatakar pure white BG.\n"
            f"• 📸 <b>Photo Print Sheet:</b> 4×6 Studio ya A4 par 4 se 36 photos + Print PDF.\n"
            f"• 📄 <b>PDF Master Tools:</b> Photos→PDF, Exact KB Compress, Merge &amp; PDF→JPG.\n\n"
            f"💡 <i>Pro Tip: Seedha koi bhi Photo ya PDF bhej do — bot khud options dikha dega!</i>\n"
            f"<i>{esc(tip)}</i>",
            get_main_kb(chat_id)
        )

    elif txt == "🎯 Exam Form Presets":
        send_tg(chat_id, "🎯 <b>Apna Exam Chunein:</b>\nNiche click karke exact govt-form size banayein 👇", kb_exam_categories())

    elif txt == "🏷️ Photo + Name & Date":
        set_session(chat_id, "WAIT_NAME_DATE_PHOTO")
        send_tg(
            chat_id,
            "🏷️ <b>Passport Photo + Name &amp; Date (DOP)</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "Step 1: Apni seedhi <b>Passport Photo</b> yahan bhejein.\n"
            "Step 2: Naam + Date bhejein, phir target KB (50/70/180 KB) select karein!"
        )

    elif txt == "✍️ Clean Signature":
        set_session(chat_id, "WAIT_CLEAN_SIG")
        send_tg(
            chat_id,
            "✍️ <b>Signature Shadow-Remover &amp; Cleaner</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👉 Safed kagaz par black/blue pen se sign karke photo bhejein.\n"
            "Bot uneven phone shadow hata kar pure white background + &lt;20 KB bana dega!"
        )

    elif txt == "📸 Photo Print Sheet":
        send_tg(
            chat_id,
            "📸 <b>Studio Photo Print Sheet</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👇 Sheet par <b>kitne photos (parts)</b> chahiye select karein:\n"
            "• <b>4×6 Studio:</b> 6 ya 8 photos (zero-waste glossy print)\n"
            "• <b>A4 Full:</b> 8, 12, 16, 24, 30, 36 ya Custom count (scissor guides + exact-scale PDF)",
            kb_print_sheet_options()
        )

    elif txt == "📄 PDF Master Tools":
        send_tg(chat_id, "📄 <b>PDF Master Tools</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 Apna tool chunein:", kb_pdf_tools())

    elif txt == "🎛️ Custom Size / KB":
        set_session(chat_id, "WAIT_CUSTOM_SPEC")
        send_tg(
            chat_id,
            "🎛️ <b>Custom Size &amp; KB Mode</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "• Sirf target KB (Photo ya PDF): <code>45</code> ya <code>200</code>\n"
            "• Exact Pixels + KB (Photo): <code>200x230 | 45</code>"
        )

    elif txt == "❓ Kaise Use Karein":
        send_tg(
            chat_id,
            "❓ <b>Easy Guide:</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ Seedha apni <b>Photo ya PDF</b> chat mein bhej do (ya pehle menu button chuno).\n"
            "2️⃣ Exam Preset, Print Sheet count (6/8/12/24/30/36), ya PDF tool select karo.\n"
            "3️⃣ 2 second mein exact KB, DPI &amp; pixel wali file mil jayegi!\n\n"
            "🔒 <i>Privacy: Aapki koi bhi file store nahi hoti.</i>",
            get_main_kb(chat_id)
        )

    # Admin Commands
    elif txt == "👑 Admin Panel" and admin_flag:
        with STATE_LOCK:
            m_st = "🔴 ON" if not STATE.get("bot_active", True) else "🟢 OFF"
            ch = STATE.get("force_channel") or "OFF"
        send_tg(
            chat_id,
            f"👑 <b>Admin Control Center</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            f"• 🛠️ Maintenance: {m_st} | 📣 Force-Join: <code>{esc(ch)}</code>\n"
            f"• 🔥 Firebase Node: <code>/{esc(FB_NODE_NAME)}.json</code>\n"
            f"• 📄 PDF Engine: {'🟢 PyMuPDF' if fitz else '⚠️ Fallback'}",
            get_admin_kb()
        )

    elif txt == "📊 Admin Analytics" and admin_flag:
        with STATE_LOCK:
            st = dict(STATE.get("stats", {}))
            u_cnt = len(STATE.get("users", {}))
        send_tg(
            chat_id,
            f"👑📊 <b>Bot Analytics</b> <i>({ist_str()})</i>\n━━━━━━━━━━━━━━━━━━━━\n"
            f"👥 Total Students: <code>{u_cnt}</code>\n"
            f"⚡ Files Processed: <code>{st.get('total_processed', 0)}</code>\n"
            f"🖼️ Photos/Sheets: <code>{st.get('photos_done', 0)}</code> | 📄 PDFs: <code>{st.get('pdfs_done', 0)}</code>\n"
            f"☁️ Cloud: <code>{esc(LAST_CLOUD_SYNC)}</code>",
            {"inline_keyboard": [[{"text": "🔄 Test & Sync Cloud Now", "callback_data": "ADMIN_SYNC_CLOUD"}]]}
        )

    elif txt == "👥 Recent Users" and admin_flag:
        with STATE_LOCK:
            users = list(STATE.get("users", {}).items())[-25:]
        lines = ["👥 <b>Recent Students:</b>\n━━━━━━━━━━━━━━━━━━━━"]
        for uid, ud in reversed(users):
            flag = " 🚫" if ud.get("banned") else ""
            lines.append(f"• <b>{esc(ud.get('name'))}</b>{flag} (@{esc(ud.get('username') or 'none')}) | <code>{esc(uid)}</code> | Docs: <code>{ud.get('docs_done', 0)}</code>")
        send_tg(chat_id, "\n".join(lines)[:3800], get_admin_kb())

    elif txt.startswith("🛠️ Maintenance:") and admin_flag:
        with STATE_LOCK:
            STATE["bot_active"] = not STATE.get("bot_active", True)
            now_m = not STATE["bot_active"]
            m_msg = STATE.get("maintenance_msg", "🛠️ Maintenance active.")
            uids = [u for u, d in STATE.get("users", {}).items() if not d.get("banned") and u != str(ADMIN_CHAT_ID)]
        save_state()
        if now_m:
            send_tg(chat_id, f"🔴 Maintenance ON! <code>{len(uids)}</code> users ko notify kiya ja raha hai.", get_admin_kb())
            if uids:
                broadcast_async(uids, f"🛠️ <b>Maintenance Notice</b>\n{esc(m_msg)}", "Maintenance notice sent")
        else:
            send_tg(chat_id, "🟢 Maintenance OFF! Bot wapas LIVE hai.", get_admin_kb())
            if uids:
                broadcast_async(uids, "🟢 <b>Bot is Back LIVE!</b> Ab aap apne exam photos aur PDFs bana sakte hain!", "Back-Live notice sent")

    elif txt == "📢 Broadcast All" and admin_flag:
        set_session(chat_id, "ADMIN_BROADCAST")
        send_tg(chat_id, "📢 Sabhi students ko bhejne wala message likhein:", get_admin_kb())

    elif txt == "📣 Force-Join Channel" and admin_flag:
        set_session(chat_id, "ADMIN_FORCE_CH")
        send_tg(chat_id, "📣 Channel username bhejein (e.g. <code>@myexamchannel</code>) ya band karne ke liye <code>OFF</code> likhein.", get_admin_kb())

    elif txt == "📝 Edit Welcome Tip" and admin_flag:
        set_session(chat_id, "ADMIN_EDIT_TIP")
        send_tg(chat_id, "📝 Naya Welcome Tip text bhejein:", get_admin_kb())

    elif txt == "🚫 Ban / Unban User" and admin_flag:
        set_session(chat_id, "ADMIN_BAN")
        send_tg(chat_id, "🚫 Format: <code>BAN 12345678</code> ya <code>UNBAN 12345678</code>", get_admin_kb())

    elif txt == "📦 Export DB" and admin_flag:
        save_state()
        try:
            with open(STATE_FILE, "rb") as f:
                send_doc(chat_id, f.read(), STATE_FILE, f"👑 Exam Doc Bot DB ({ist_str()})")
        except Exception as e:
            send_tg(chat_id, f"❌ Export error: <code>{esc(e)}</code>", get_admin_kb())


def _drain_user_queue(uid):
    while True:
        with QUEUE_LOCK:
            q = USER_QUEUES.get(uid)
            if not q or q.empty():
                USER_ACTIVE.discard(uid)
                USER_QUEUES.pop(uid, None)
                return
            fn, obj = q.get_nowait()
        try:
            fn(obj)
        except Exception:
            pass


def _enqueue_update(uid, fn, obj):
    key = str(uid or "global")
    with QUEUE_LOCK:
        q = USER_QUEUES.setdefault(key, queue.Queue())
        q.put((fn, obj))
        if key not in USER_ACTIVE:
            USER_ACTIVE.add(key)
            UPDATE_EXECUTOR.submit(_drain_user_queue, key)


def poll_telegram():
    offset = 0
    while True:
        try:
            r = HTTP.get(f"{TG_API}/getUpdates", params={"offset": offset, "timeout": 25}, timeout=30)
            if r.status_code == 200:
                for upd in r.json().get("result", []):
                    offset = upd["update_id"] + 1
                    if "message" in upd:
                        m = upd["message"]
                        uid = (m.get("chat") or {}).get("id")
                        _enqueue_update(uid, handle_message, m)
                    elif "callback_query" in upd:
                        cb = upd["callback_query"]
                        uid = ((cb.get("message") or {}).get("chat") or cb.get("from") or {}).get("id")
                        _enqueue_update(uid, handle_callback, cb)
        except Exception:
            time.sleep(2)


def session_ram_cleaner():
    while True:
        time.sleep(300)
        now = time.time()
        with SESSION_LOCK:
            expired = [k for k, v in USER_SESSIONS.items() if (now - v.get("ts", 0)) > 900]
            for k in expired:
                USER_SESSIONS.pop(k, None)


if __name__ == "__main__":
    threading.Thread(target=start_health_server, daemon=True).start()
    threading.Thread(target=session_ram_cleaner, daemon=True).start()
    load_state()
    if ADMIN_CHAT_ID:
        send_tg(
            ADMIN_CHAT_ID,
            f"👑 <b>Exam Doc Studio Bot Live!</b>\n"
            f"🔥 FB Node: <code>/{esc(FB_NODE_NAME)}.json</code> | ☁️ Cloud: <code>{esc(LAST_CLOUD_SYNC)}</code>\n"
            f"📄 PDF Engine: {'🟢 PyMuPDF' if fitz else '⚠️ Fallback'} | 👥 Users: <code>{len(STATE.get('users', {}))}</code>",
            get_main_kb(ADMIN_CHAT_ID)
        )
    poll_telegram()
