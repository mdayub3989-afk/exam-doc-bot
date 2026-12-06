import os
import re
import io
import json
import time
import html
import base64
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor

import requests
from requests.adapters import HTTPAdapter
from PIL import Image, ImageOps, ImageEnhance, ImageDraw, ImageFont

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

# --- Config ---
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
MAX_FILE_BYTES = 18 * 1024 * 1024  # 18 MB Telegram safe limit

HTTP = requests.Session()
_adapter = HTTPAdapter(pool_connections=40, pool_maxsize=40, max_retries=1)
HTTP.mount("https://", _adapter)
HTTP.mount("http://", _adapter)

UPDATE_EXECUTOR = ThreadPoolExecutor(max_workers=8)
STATE_LOCK = threading.RLock()
SESSION_LOCK = threading.RLock()

USER_SESSIONS = {}  # {chat_id: {"mode": ..., "preset": ..., "files": [...], "ts": ...}}
LAST_CLOUD_SYNC = "Not Configured"
CLOUD_LOAD_OK = True

# --- Exam Presets ---
# mode: "photo" (center crop), "sig" (white-pad + optional clean), "pdf" (PDF target KB)
EXAM_PRESETS = {
    "NTA": {
        "title": "🎓 NTA (JEE / NEET / CUET / IHM)",
        "items": {
            "NTA_PHOTO": {"label": "📸 Passport Photo (10-200 KB)", "kind": "photo", "w": 413, "h": 531, "min_kb": 15, "max_kb": 180, "dpi": 200},
            "NTA_POSTCARD": {"label": "🖼️ Postcard 4x6 Photo (NEET)", "kind": "photo", "w": 800, "h": 1200, "min_kb": 20, "max_kb": 185, "dpi": 200},
            "NTA_SIG": {"label": "✍️ Signature (4-30 KB Clean)", "kind": "sig", "w": 350, "h": 150, "min_kb": 5, "max_kb": 28, "dpi": 200, "clean": True},
            "NTA_THUMB": {"label": "👍 Thumb Impression (10-200 KB)", "kind": "sig", "w": 350, "h": 200, "min_kb": 15, "max_kb": 180, "dpi": 200, "clean": False},
            "NTA_PDF": {"label": "📄 Category/Doc PDF (50-300 KB)", "kind": "pdf", "max_kb": 280}
        }
    },
    "RRB": {
        "title": "🚆 Railway (RRB NTPC / ALP / Group D)",
        "items": {
            "RRB_PHOTO": {"label": "📸 RRB Photo (30-70 KB)", "kind": "photo", "w": 350, "h": 450, "min_kb": 32, "max_kb": 68, "dpi": 200},
            "RRB_SIG": {"label": "✍️ RRB Signature (30-70 KB)", "kind": "sig", "w": 500, "h": 200, "min_kb": 32, "max_kb": 68, "dpi": 200, "clean": True},
            "RRB_PDF": {"label": "📄 SC/ST/OBC PDF (< 300 KB)", "kind": "pdf", "max_kb": 280}
        }
    },
    "SSC_UPSC": {
        "title": "🏛️ SSC (CGL/CHSL/GD) & UPSC",
        "items": {
            "SSC_PHOTO": {"label": "📸 SSC Photo (20-50 KB)", "kind": "photo", "w": 350, "h": 450, "min_kb": 22, "max_kb": 48, "dpi": 200},
            "SSC_SIG": {"label": "✍️ SSC Signature (10-20 KB)", "kind": "sig", "w": 400, "h": 200, "min_kb": 11, "max_kb": 19, "dpi": 200, "clean": True},
            "UPSC_PHOTO": {"label": "📸 UPSC Square Photo (20-300 KB)", "kind": "photo", "w": 450, "h": 450, "min_kb": 25, "max_kb": 250, "dpi": 200},
            "UPSC_SIG": {"label": "✍️ UPSC Signature (20-300 KB)", "kind": "sig", "w": 450, "h": 450, "min_kb": 25, "max_kb": 250, "dpi": 200, "clean": True},
            "UPSC_PDF": {"label": "📄 UPSC ID / Doc PDF (< 300 KB)", "kind": "pdf", "max_kb": 280}
        }
    },
    "BANK": {
        "title": "🏦 Banking (IBPS / SBI PO & Clerk)",
        "items": {
            "BANK_PHOTO": {"label": "📸 Bank Photo (200x230, 20-50 KB)", "kind": "photo", "w": 200, "h": 230, "min_kb": 22, "max_kb": 48, "dpi": 200},
            "BANK_SIG": {"label": "✍️ Bank Sig (140x60, 10-20 KB)", "kind": "sig", "w": 140, "h": 60, "min_kb": 11, "max_kb": 19, "dpi": 200, "clean": True},
            "BANK_THUMB": {"label": "👍 Left Thumb (240x240, 20-50 KB)", "kind": "sig", "w": 240, "h": 240, "min_kb": 22, "max_kb": 48, "dpi": 200, "clean": False},
            "BANK_DECL": {"label": "📝 Declaration (800x400, 50-100 KB)", "kind": "sig", "w": 800, "h": 400, "min_kb": 52, "max_kb": 95, "dpi": 200, "clean": True}
        }
    },
    "STATE": {
        "title": "🗺️ State Govt / College Forms",
        "items": {
            "ST_PHOTO_50": {"label": "📸 Photo (< 50 KB)", "kind": "photo", "w": 350, "h": 450, "min_kb": 15, "max_kb": 48, "dpi": 200},
            "ST_PHOTO_100": {"label": "📸 Photo HD (< 100 KB)", "kind": "photo", "w": 413, "h": 531, "min_kb": 20, "max_kb": 95, "dpi": 200},
            "ST_SIG_20": {"label": "✍️ Signature (< 20 KB Clean)", "kind": "sig", "w": 300, "h": 120, "min_kb": 8, "max_kb": 19, "dpi": 200, "clean": True},
            "ST_PDF_200": {"label": "📄 Marksheet / ID PDF (< 200 KB)", "kind": "pdf", "max_kb": 190}
        }
    }
}

ALL_PRESETS = {}
for _cat in EXAM_PRESETS.values():
    ALL_PRESETS.update(_cat["items"])


# --- Health Server ---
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


# --- State & Firebase Cloud Sync (Separate Node from IPO Bot) ---
def default_state():
    return {
        "bot_active": True,
        "maintenance_msg": "🛠️ Bot abhi maintenance mein hai. Thodi der mein wapas live ho jayega!",
        "promo_banner": "🔒 100% Private: Aapki koi bhi photo ya PDF server par save nahi hoti — process hote hi auto-delete ho jaati hai!",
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
                f"👤 <b>New Student Joined!</b>\n"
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


# --- Image & PDF Engine (100% In-Memory, Zero Disk Storage) ---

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
    """Turns dull grey paper photo into crisp dark ink on pure white background."""
    gray = ImageOps.grayscale(img)
    gray = ImageOps.autocontrast(gray, cutoff=2)
    gray = ImageEnhance.Contrast(gray).enhance(2.2)
    # Push light paper pixels (>= 185) cleanly to pure white (255) while keeping dark ink sharp
    lut = [255 if i >= 185 else max(0, int((i / 185.0) ** 1.35 * 145)) for i in range(256)]
    cleaned = gray.point(lut)
    return cleaned.convert("RGB")


def pad_to_exact_size(img, target_w, target_h, bg_color=(255, 255, 255)):
    """Aspect-ratio safe resize with white padding (ideal for signatures & declarations)."""
    copy_img = img.copy()
    copy_img.thumbnail((target_w, target_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), bg_color)
    ox = (target_w - copy_img.width) // 2
    oy = (target_h - copy_img.height) // 2
    canvas.paste(copy_img, (ox, oy))
    return canvas


def _pad_jpeg_min_bytes(jpeg_bytes, min_bytes):
    """Safely adds standard JPEG COM comment segment if file is smaller than portal min_kb."""
    if len(jpeg_bytes) >= min_bytes or not jpeg_bytes.startswith(b"\xff\xd8"):
        return jpeg_bytes
    out = bytearray(jpeg_bytes[:2])
    need = min_bytes - len(jpeg_bytes)
    while need > 0:
        chunk_len = min(need, 60000)
        seg_len = chunk_len + 2
        out.extend(b"\xff\xfe" + seg_len.to_bytes(2, "big") + (b" " * chunk_len))
        need -= (chunk_len + 4)
    out.extend(jpeg_bytes[2:])
    return bytes(out)


def encode_jpeg_target_kb(img, max_kb, min_kb=0, dpi=200):
    """Binary search JPEG quality to stay cleanly under max_kb with highest clarity."""
    max_bytes = int(max_kb * 1024)
    min_bytes = int(min_kb * 1024) if min_kb else 0
    work = img.copy()

    def _encode(im, q, subsampling=2):
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=q, optimize=True, dpi=(dpi, dpi), subsampling=subsampling)
        return buf.getvalue()

    # Fast path: max quality already fits
    best = _encode(work, 95, subsampling=0)
    if len(best) <= max_bytes:
        if min_bytes and len(best) < min_bytes:
            best = _pad_jpeg_min_bytes(best, min_bytes)
        return best, work.size

    # Binary search quality 18..94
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

    # If still > max_bytes, gently downscale only if needed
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


def process_preset_image(raw_bytes, preset):
    img = _open_image_safe(raw_bytes)
    if preset.get("clean"):
        img = clean_signature_image(img)
    w, h = preset.get("w"), preset.get("h")
    if w and h:
        if preset["kind"] == "photo":
            img = ImageOps.fit(img, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.38))
        else:
            img = pad_to_exact_size(img, w, h)
    data, final_sz = encode_jpeg_target_kb(
        img,
        max_kb=preset["max_kb"],
        min_kb=preset.get("min_kb", 0),
        dpi=preset.get("dpi", 200)
    )
    return data, final_sz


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


def add_name_date_strip(raw_bytes, name_text, date_text, max_kb=48, w=413, h=531):
    """Adds clean exam-compliant white strip with Name & DOP at bottom of passport photo."""
    img = _open_image_safe(raw_bytes)
    strip_h = int(h * 0.21)
    photo_h = h - strip_h
    cropped = ImageOps.fit(img, (w, photo_h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.35))

    canvas = Image.new("RGB", (w, h), (255, 255, 255))
    canvas.paste(cropped, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.line([(0, photo_h), (w, photo_h)], fill=(40, 40, 40), width=2)

    line1 = name_text.strip().upper()[:28]
    line2 = f"DOP: {date_text.strip()}" if date_text.strip() else ""

    def _fit_font(txt, start_sz):
        sz = start_sz
        while sz >= 11:
            fnt = _load_font(sz)
            bbox = draw.textbbox((0, 0), txt, font=fnt)
            if (bbox[2] - bbox[0]) <= (w - 20):
                return fnt, (bbox[2] - bbox[0]), (bbox[3] - bbox[1])
            sz -= 2
        fnt = _load_font(11)
        bbox = draw.textbbox((0, 0), txt, font=fnt)
        return fnt, (bbox[2] - bbox[0]), (bbox[3] - bbox[1])

    f1, tw1, th1 = _fit_font(line1, 26)
    if line2:
        f2, tw2, th2 = _fit_font(line2, 22)
        total_th = th1 + th2 + 10
        y1 = photo_h + max(4, (strip_h - total_th) // 2)
        draw.text(((w - tw1) // 2, y1), line1, fill=(0, 0, 0), font=f1)
        draw.text(((w - tw2) // 2, y1 + th1 + 8), line2, fill=(0, 0, 0), font=f2)
    else:
        y1 = photo_h + max(4, (strip_h - th1) // 2)
        draw.text(((w - tw1) // 2, y1), line1, fill=(0, 0, 0), font=f1)

    return encode_jpeg_target_kb(canvas, max_kb=max_kb, min_kb=15, dpi=200)


def make_a4_passport_sheet(raw_bytes, count=8):
    """Creates a ready-to-print A4 sheet (300 DPI) with 8 crisp 3.5x4.5 cm passport photos."""
    img = _open_image_safe(raw_bytes)
    pw, ph = 413, 531  # 3.5 x 4.5 cm at 300 DPI
    photo = ImageOps.fit(img, (pw, ph), method=Image.Resampling.LANCZOS, centering=(0.5, 0.35))

    # A4 portrait at 300 DPI = 2480 x 3508 px; place 2 rows x 4 cols at top half (easy cut)
    a4 = Image.new("RGB", (2480, 3508), (255, 255, 255))
    draw = ImageDraw.Draw(a4)
    cols = 4
    margin_x, gap_x = 220, 129
    margin_y, gap_y = 180, 100

    for i in range(min(count, 16)):
        r = i // cols
        c = i % cols
        x = margin_x + c * (pw + gap_x)
        y = margin_y + r * (ph + gap_y)
        a4.paste(photo, (x, y))
        draw.rectangle([x - 1, y - 1, x + pw, y + ph], outline=(160, 160, 160), width=2)

    buf = io.BytesIO()
    a4.save(buf, format="JPEG", quality=92, dpi=(300, 300), optimize=True)
    return buf.getvalue(), a4.size


def images_to_pdf(image_bytes_list, max_kb=None):
    """Converts 1 or more images into a single clean PDF, optionally compressed under max_kb."""
    imgs = []
    for b in image_bytes_list:
        im = _open_image_safe(b)
        if max(im.size) > 1600:
            im.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        imgs.append(im)
    if not imgs:
        return None

    def _build_pdf(im_list, qual):
        # Re-encode pages via JPEG into a single PDF using Pillow
        re_imgs = []
        for im in im_list:
            jb = io.BytesIO()
            im.save(jb, format="JPEG", quality=qual, optimize=True)
            jb.seek(0)
            re_imgs.append(Image.open(jb).convert("RGB"))
        out = io.BytesIO()
        re_imgs[0].save(out, format="PDF", save_all=True, append_images=re_imgs[1:], resolution=150.0)
        return out.getvalue()

    if not max_kb:
        return _build_pdf(imgs, 82)

    target_bytes = int(max_kb * 1024)
    for scale in (1.0, 0.85, 0.7, 0.55, 0.42):
        scaled = [
            im if scale == 1.0 else im.resize((max(300, int(im.width * scale)), max(300, int(im.height * scale))), Image.Resampling.LANCZOS)
            for im in imgs
        ]
        for q in (80, 65, 50, 38, 28, 20):
            data = _build_pdf(scaled, q)
            if len(data) <= target_bytes:
                return data
    return _build_pdf(imgs, 20)


def compress_pdf_target_kb(pdf_bytes, max_kb):
    """Compresses a PDF under target max_kb using PyMuPDF (fitz)."""
    target_bytes = int(max_kb * 1024)
    if len(pdf_bytes) <= target_bytes:
        return pdf_bytes, True
    if not fitz:
        return None, False

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        page_count = len(doc)
        if page_count == 0:
            return None, False
        # Try progressive DPI + JPEG quality combinations until <= target_bytes
        for dpi, qual in ((150, 72), (130, 60), (110, 50), (95, 42), (80, 35), (70, 28), (60, 22)):
            new_doc = fitz.open()
            for page in doc:
                pix = page.get_pixmap(dpi=dpi, alpha=False)
                im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                jb = io.BytesIO()
                im.save(jb, format="JPEG", quality=qual, optimize=True)
                rect = page.rect
                np = new_doc.new_page(width=rect.width, height=rect.height)
                np.insert_image(rect, stream=jb.getvalue())
            out_bytes = new_doc.tobytes(garbage=4, deflate=True)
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


# --- Telegram API Helpers ---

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


def send_doc(chat_id, file_bytes, filename, caption="", reply_markup=None):
    data = {"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    try:
        HTTP.post(
            f"{TG_API}/sendDocument",
            data=data,
            files={"document": (filename, io.BytesIO(file_bytes))},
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
        [{"text": "✍️ Clean Signature"}, {"text": "📸 A4 Print Sheet (8 Photos)"}],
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
            [{"text": "🗺️ State Govt / College Forms", "callback_data": "CAT_STATE"}]
        ]
    }


def kb_exam_items(cat_key):
    cat = EXAM_PRESETS[cat_key]
    rows = [[{"text": item["label"], "callback_data": f"PRE_{k}"}] for k, item in cat["items"].items()]
    rows.append([{"text": "🔙 Back to Exams", "callback_data": "CAT_HOME"}])
    return {"inline_keyboard": rows}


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


def kb_after_img():
    return {
        "inline_keyboard": [
            [
                {"text": "🎯 Dusra Exam Preset", "callback_data": "CAT_HOME"},
                {"text": "📄 PDF Tools", "callback_data": "PDF_HOME"}
            ]
        ]
    }


def set_session(chat_id, mode, **extra):
    with SESSION_LOCK:
        s = {"mode": mode, "ts": time.time()}
        s.update(extra)
        USER_SESSIONS[str(chat_id)] = s


def get_session(chat_id):
    with SESSION_LOCK:
        return USER_SESSIONS.get(str(chat_id))


def clear_session(chat_id):
    with SESSION_LOCK:
        USER_SESSIONS.pop(str(chat_id), None)


# --- Callback Handler ---

def handle_callback(cb):
    cb_id = cb.get("id")
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    chat_id = touch_user(msg.get("chat") or cb.get("from", {}))
    if not chat_id:
        return

    admin_flag = is_admin(chat_id)
    with STATE_LOCK:
        u_rec = STATE.get("users", {}).get(chat_id, {})
        if not admin_flag and u_rec.get("banned"):
            answer_cb(cb_id, "Access restricted.")
            return
        if not admin_flag and not STATE.get("bot_active", True):
            answer_cb(cb_id, "Maintenance Active")
            send_tg(chat_id, STATE.get("maintenance_msg", "🛠️ Maintenance active."))
            return

    if data == "CAT_HOME":
        answer_cb(cb_id)
        send_tg(chat_id, "🎯 <b>Apna Exam Chunein:</b>\nNiche click karke exact govt-form size banayein 👇", kb_exam_categories())

    elif data.startswith("CAT_"):
        cat_key = data[4:]
        if cat_key in EXAM_PRESETS:
            answer_cb(cb_id)
            send_tg(chat_id, f"<b>{EXAM_PRESETS[cat_key]['title']}</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 Kya banana hai select karein:", kb_exam_items(cat_key))

    elif data.startswith("PRE_"):
        pkey = data[4:]
        preset = ALL_PRESETS.get(pkey)
        if not preset:
            answer_cb(cb_id, "Preset not found")
            return
        answer_cb(cb_id, "Selected ✅")
        set_session(chat_id, "WAIT_PRESET_FILE", preset_key=pkey)
        if preset["kind"] == "pdf":
            send_tg(
                chat_id,
                f"📄 <b>{esc(preset['label'])}</b>\n━━━━━━━━━━━━━━━━━━━━\n"
                f"👉 Apna <b>PDF</b> ya <b>Document Photo</b> abhi yahan bhejein.\n"
                f"Bot use automatically <code>{preset['max_kb']} KB</code> ke andar form-ready PDF bana dega!"
            )
        else:
            extra_tip = "\n✨ <i>Auto White-Background Cleaner ON hai!</i>" if preset.get("clean") else ""
            send_tg(
                chat_id,
                f"✅ <b>{esc(preset['label'])}</b> Selected!\n━━━━━━━━━━━━━━━━━━━━\n"
                f"• Size: <code>{preset['w']}×{preset['h']} px</code> | Range: <code>{preset.get('min_kb', 0)}–{preset['max_kb']} KB</code>{extra_tip}\n\n"
                f"👉 Ab apni <b>Photo / Image</b> yahan bhejein (Normal ya Document dono chalega)!"
            )

    elif data == "PDF_HOME":
        answer_cb(cb_id)
        send_tg(chat_id, "📄 <b>PDF Master Tools</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 Kya karna hai chunein:", kb_pdf_tools())

    elif data == "PDF_IMG2PDF":
        answer_cb(cb_id, "Send photos")
        set_session(chat_id, "COLLECT_IMG2PDF", files=[])
        send_tg(
            chat_id,
            "🖼️ <b>Photos → Single PDF Maker</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👉 Apni saari photos ek-ek karke bhejein (jaise 10th/12th marksheet, Aadhaar front+back).\n"
            "Jab sab bhej dein, neeche wala button dabaiye 👇",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "✅ Make PDF (< 300 KB Form Ready)", "callback_data": "BUILD_IMG2PDF_285"}],
                    [{"text": "✅ Make HD PDF (No Limit)", "callback_data": "BUILD_IMG2PDF_0"}]
                ]
            }
        )

    elif data.startswith("BUILD_IMG2PDF_"):
        sess = get_session(chat_id)
        if not sess or sess.get("mode") != "COLLECT_IMG2PDF" or not sess.get("files"):
            answer_cb(cb_id, "Pehle kam se kam 1 photo bhejein!")
            return
        max_kb = int(data.split("_")[-1]) or None
        files = list(sess["files"])
        clear_session(chat_id)
        answer_cb(cb_id, "Making PDF...")
        send_tg(chat_id, f"⏳ <code>{len(files)}</code> photos ko 1 PDF mein jod raha hun...")
        pdf_bytes = images_to_pdf(files, max_kb=max_kb)
        if not pdf_bytes:
            send_tg(chat_id, "❌ PDF banane mein error aaya. Dobara try karein.", get_main_kb(chat_id))
            return
        kb_sz = len(pdf_bytes) / 1024.0
        record_processed(chat_id, is_pdf=True)
        send_doc(
            chat_id,
            pdf_bytes,
            f"exam_document_{int(time.time())}.pdf",
            f"✅ <b>PDF Ready!</b>\n• Pages: <code>{len(files)}</code> | Size: <code>{kb_sz:.1f} KB</code>",
            kb_after_img()
        )

    elif data == "PDF_COMPRESS":
        answer_cb(cb_id)
        send_tg(chat_id, "📉 <b>PDF Compressor</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 PDF kitne KB ke andar chahiye?", kb_pdf_compress_sizes())

    elif data.startswith("PDFC_"):
        val = data[5:]
        answer_cb(cb_id)
        if val == "CUSTOM":
            set_session(chat_id, "WAIT_PDFC_KB")
            send_tg(chat_id, "🎛️ Target KB number bhejein (jaise <code>150</code> ya <code>250</code>):")
        else:
            kb = int(val)
            set_session(chat_id, "WAIT_PDF_COMPRESS", max_kb=kb)
            send_tg(chat_id, f"📉 Target: <b>Under {kb} KB</b>\n👉 Ab apni <b>PDF file</b> yahan bhejein!")

    elif data == "PDF_MERGE":
        answer_cb(cb_id, "Send PDFs")
        set_session(chat_id, "COLLECT_MERGE_PDF", files=[])
        send_tg(
            chat_id,
            "📎 <b>Merge Multiple PDFs</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👉 2 ya zyada PDF files ek-ek karke bhejein.\n"
            "Jab sab bhej dein, neeche button dabaiye 👇",
            reply_markup={"inline_keyboard": [[{"text": "✅ Merge All PDFs Now", "callback_data": "BUILD_MERGE_PDF"}]]}
        )

    elif data == "BUILD_MERGE_PDF":
        sess = get_session(chat_id)
        if not sess or sess.get("mode") != "COLLECT_MERGE_PDF" or len(sess.get("files", [])) < 2:
            answer_cb(cb_id, "Kam se kam 2 PDF bhejein!")
            return
        files = list(sess["files"])
        clear_session(chat_id)
        answer_cb(cb_id, "Merging...")
        merged = merge_pdfs_bytes(files)
        if not merged:
            send_tg(chat_id, "❌ PDF merge error aaya.", get_main_kb(chat_id))
            return
        record_processed(chat_id, is_pdf=True)
        send_doc(
            chat_id,
            merged,
            f"merged_{int(time.time())}.pdf",
            f"✅ <b>Merged PDF Ready!</b>\n• Combined: <code>{len(files)}</code> PDFs | Size: <code>{len(merged)/1024:.1f} KB</code>",
            kb_after_img()
        )

    elif data == "PDF_TO_JPG":
        answer_cb(cb_id)
        set_session(chat_id, "WAIT_PDF_TO_JPG")
        send_tg(chat_id, "🔄 <b>PDF → JPG Converter</b>\n👉 Apni <b>PDF file</b> bhejein (max 8 pages per file JPG mein convert honge).")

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
    """Returns (file_id, kind, filename) where kind is 'image' or 'pdf'."""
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

    sess = get_session(chat_id)
    if not sess:
        send_tg(
            chat_id,
            "👇 Pehle neeche se choose karein ki is file ka kya banana hai (phir file bhejein):",
            kb_exam_categories() if fkind == "image" else kb_pdf_tools()
        )
        return

    mode = sess.get("mode")
    raw, err = download_tg_file(fid)
    if err:
        send_tg(chat_id, f"❌ File download nahi ho payi: <code>{esc(err)}</code>")
        return

    try:
        if mode == "WAIT_PRESET_FILE":
            preset = ALL_PRESETS.get(sess.get("preset_key"))
            if not preset:
                clear_session(chat_id)
                return
            if preset["kind"] == "pdf":
                send_tg(chat_id, "⏳ Form-ready PDF bana raha hun...")
                if fkind == "image":
                    out_pdf = images_to_pdf([raw], max_kb=preset["max_kb"])
                else:
                    out_pdf, _ = compress_pdf_target_kb(raw, preset["max_kb"])
                if not out_pdf:
                    send_tg(chat_id, "❌ PDF compress nahi ho paya (Check PyMuPDF). Dobara try karein.")
                    return
                clear_session(chat_id)
                record_processed(chat_id, is_pdf=True)
                send_doc(
                    chat_id,
                    out_pdf,
                    f"{sess['preset_key'].lower()}.pdf",
                    f"✅ <b>{esc(preset['label'])} Ready!</b>\n"
                    f"• Final Size: <code>{len(out_pdf)/1024:.1f} KB</code> (Limit: {preset['max_kb']} KB)\n"
                    f"🔒 <i>Original file memory se delete ho gayi.</i>",
                    kb_after_img()
                )
            else:
                if fkind != "image":
                    send_tg(chat_id, "⚠️ Is preset ke liye <b>Photo / Image</b> bhejein (PDF nahi).")
                    return
                out_jpg, (fw, fh) = process_preset_image(raw, preset)
                clear_session(chat_id)
                record_processed(chat_id, is_pdf=False)
                send_doc(
                    chat_id,
                    out_jpg,
                    f"{sess['preset_key'].lower()}.jpg",
                    f"✅ <b>{esc(preset['label'])} Ready!</b>\n"
                    f"• Dimensions: <code>{fw}×{fh} px</code> | DPI: <code>{preset.get('dpi', 200)}</code>\n"
                    f"• Exact Size: <code>{len(out_jpg)/1024:.1f} KB</code> (JPG)\n"
                    f"👉 <i>Seedha portal par upload kar sakte hain!</i>",
                    kb_after_img()
                )

        elif mode == "WAIT_NAME_DATE_PHOTO":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Kripya apni <b>Passport Photo</b> bhejein.")
                return
            set_session(chat_id, "WAIT_NAME_DATE_TEXT", photo_bytes=raw)
            send_tg(
                chat_id,
                "✅ Photo mil gayi!\n━━━━━━━━━━━━━━━━━━━━\n"
                "👉 Ab apna <b>Naam aur Photo ki Date</b> is format mein bhejein:\n"
                "<code>RAHUL SHARMA | 06-12-2026</code>\n\n"
                "<i>(Agar sirf naam likhna ho toh sirf naam bhej dein, aur agar 50KB ki jagah 150KB chahiye toh end mein | 150 likh dein)</i>"
            )

        elif mode == "WAIT_CLEAN_SIG":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Signature ki <b>Photo</b> bhejein.")
                return
            img = clean_signature_image(_open_image_safe(raw))
            img = pad_to_exact_size(img, 400, 180)
            out_jpg, (fw, fh) = encode_jpeg_target_kb(img, max_kb=19, min_kb=8, dpi=200)
            clear_session(chat_id)
            record_processed(chat_id, is_pdf=False)
            send_doc(
                chat_id,
                out_jpg,
                "clean_signature.jpg",
                f"✅ <b>Signature Cleaned (White Background)!</b>\n"
                f"• Size: <code>{fw}×{fh} px</code> | <code>{len(out_jpg)/1024:.1f} KB</code>\n"
                f"👉 <i>NTA, SSC, Railway aur Banking sab mein chalega!</i>",
                kb_after_img()
            )

        elif mode == "WAIT_A4_SHEET":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Apni <b>Passport Photo</b> bhejein.")
                return
            send_tg(chat_id, "⏳ A4 Print Sheet (8 Passport Photos, 300 DPI) bana raha hun...")
            sheet_jpg, (fw, fh) = make_a4_passport_sheet(raw, count=8)
            clear_session(chat_id)
            record_processed(chat_id, is_pdf=False)
            send_doc(
                chat_id,
                sheet_jpg,
                "A4_8_passport_photos.jpg",
                f"✅ <b>A4 Print Sheet Ready (8 Photos)!</b>\n"
                f"• Print Size: <code>A4 (300 DPI, {fw}×{fh} px)</code>\n"
                f"💡 <i>Kisi bhi cyber cafe / print shop par ₹10 mein color A4 glossy print nikalwa lein!</i>",
                kb_after_img()
            )

        elif mode == "WAIT_CUSTOM_FILE":
            target_kb = sess["max_kb"]
            cw, ch = sess.get("w"), sess.get("h")
            if fkind == "pdf":
                send_tg(chat_id, f"⏳ PDF ko <code>{target_kb} KB</code> ke andar compress kar raha hun...")
                out_pdf, ok = compress_pdf_target_kb(raw, target_kb)
                if not out_pdf:
                    send_tg(chat_id, "❌ PDF compress nahi ho paya.")
                    return
                clear_session(chat_id)
                record_processed(chat_id, is_pdf=True)
                note = "" if ok else "\n⚠️ <i>Max compression applied (bahut zyada pages the).</i>"
                send_doc(
                    chat_id,
                    out_pdf,
                    f"compressed_{target_kb}kb.pdf",
                    f"✅ <b>Custom PDF Ready!</b>\n• Size: <code>{len(out_pdf)/1024:.1f} KB</code>{note}",
                    kb_after_img()
                )
            else:
                img = _open_image_safe(raw)
                if cw and ch:
                    img = ImageOps.fit(img, (cw, ch), method=Image.Resampling.LANCZOS, centering=(0.5, 0.4))
                out_jpg, (fw, fh) = encode_jpeg_target_kb(img, max_kb=target_kb, dpi=200)
                clear_session(chat_id)
                record_processed(chat_id, is_pdf=False)
                send_doc(
                    chat_id,
                    out_jpg,
                    f"custom_{target_kb}kb.jpg",
                    f"✅ <b>Custom Image Ready!</b>\n• Dimensions: <code>{fw}×{fh} px</code> | Size: <code>{len(out_jpg)/1024:.1f} KB</code>",
                    kb_after_img()
                )

        elif mode == "COLLECT_IMG2PDF":
            if fkind != "image":
                send_tg(chat_id, "⚠️ Yahan sirf <b>Photos</b> bhejein, phir Make PDF button dabayein.")
                return
            with SESSION_LOCK:
                s = USER_SESSIONS.get(str(chat_id))
                if s and len(s["files"]) < 15:
                    s["files"].append(raw)
                    cnt = len(s["files"])
                else:
                    cnt = 15
            send_tg(
                chat_id,
                f"📥 Photo <code>#{cnt}</code> add ho gayi! Aur bhejein ya PDF banayein 👇",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": f"✅ Make PDF ({cnt} pages, < 300 KB)", "callback_data": "BUILD_IMG2PDF_285"}],
                        [{"text": f"✅ Make HD PDF ({cnt} pages)", "callback_data": "BUILD_IMG2PDF_0"}]
                    ]
                }
            )

        elif mode == "WAIT_PDF_COMPRESS":
            if fkind != "pdf":
                send_tg(chat_id, "⚠️ Kripya <b>PDF file</b> bhejein.")
                return
            target_kb = sess["max_kb"]
            send_tg(chat_id, f"⏳ PDF compress ho rahi hai (Target: &lt; {target_kb} KB)...")
            out_pdf, ok = compress_pdf_target_kb(raw, target_kb)
            if not out_pdf:
                send_tg(chat_id, "❌ PDF compress error.")
                return
            clear_session(chat_id)
            record_processed(chat_id, is_pdf=True)
            old_kb = len(raw) / 1024.0
            new_kb = len(out_pdf) / 1024.0
            send_doc(
                chat_id,
                out_pdf,
                f"compressed_{fname}",
                f"✅ <b>PDF Compressed!</b>\n"
                f"• Pehle: <code>{old_kb:.1f} KB</code> → Ab: <code>{new_kb:.1f} KB</code>" + ("" if ok else "\n⚠️ <i>Lowest possible size reached.</i>"),
                kb_after_img()
            )

        elif mode == "COLLECT_MERGE_PDF":
            if fkind != "pdf":
                send_tg(chat_id, "⚠️ Yahan sirf <b>PDF files</b> bhejein.")
                return
            with SESSION_LOCK:
                s = USER_SESSIONS.get(str(chat_id))
                if s and len(s["files"]) < 10:
                    s["files"].append(raw)
                    cnt = len(s["files"])
                else:
                    cnt = 10
            send_tg(
                chat_id,
                f"📥 PDF <code>#{cnt}</code> add ho gayi! Aur bhejein ya merge karein 👇",
                reply_markup={"inline_keyboard": [[{"text": f"✅ Merge {cnt} PDFs Now", "callback_data": "BUILD_MERGE_PDF"}]]}
            )

        elif mode == "WAIT_PDF_TO_JPG":
            if fkind != "pdf":
                send_tg(chat_id, "⚠️ Kripya <b>PDF file</b> bhejein.")
                return
            send_tg(chat_id, "⏳ PDF pages ko JPG mein convert kar raha hun...")
            pages = pdf_to_jpg_list(raw, max_pages=8)
            clear_session(chat_id)
            if not pages:
                send_tg(chat_id, "❌ PDF pages convert nahi ho paye.")
                return
            record_processed(chat_id, is_pdf=True)
            for pno, jpg_b in pages:
                send_doc(chat_id, jpg_b, f"page_{pno}.jpg", f"🖼️ Page <code>{pno}</code> (<code>{len(jpg_b)/1024:.1f} KB</code>)")
                time.sleep(0.25)
            send_tg(chat_id, f"✅ <code>{len(pages)}</code> pages JPG mein convert ho gaye!", kb_after_img())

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
            f"Pehle hamara channel join karein, phir <code>/start</code> dabayein 👇",
            reply_markup={"inline_keyboard": [[{"text": f"📢 Join @{ch_clean}", "url": f"https://t.me/{ch_clean}"}]]}
        )
        return

    # Media message?
    if msg.get("photo") or msg.get("document"):
        handle_media(chat_id, msg)
        return

    txt = (msg.get("text") or "").strip()
    if not txt:
        return

    menu_cmds = {
        "/start", "🎯 Exam Form Presets", "🏷️ Photo + Name & Date", "✍️ Clean Signature",
        "📸 A4 Print Sheet (8 Photos)", "📄 PDF Master Tools", "🎛️ Custom Size / KB",
        "❓ Kaise Use Karein", "👑 Admin Panel", "📊 Admin Analytics", "👥 Recent Users",
        "📢 Broadcast All", "📣 Force-Join Channel", "📝 Edit Welcome Tip",
        "🚫 Ban / Unban User", "📦 Export DB", "🔙 Student Menu"
    }
    if txt in menu_cmds or txt.startswith("🛠️ Maintenance:"):
        clear_session(chat_id)

    # Multi-step text inputs
    sess = get_session(chat_id)
    if sess:
        mode = sess.get("mode")

        if mode == "WAIT_NAME_DATE_TEXT":
            parts = [x.strip() for x in txt.split("|")]
            name_t = parts[0]
            date_t = parts[1] if len(parts) >= 2 else ""
            max_kb = 48
            if len(parts) >= 3 and parts[2].isdigit():
                max_kb = max(15, min(500, int(parts[2])))
            raw = sess.get("photo_bytes")
            clear_session(chat_id)
            out_jpg, (fw, fh) = add_name_date_strip(raw, name_t, date_t, max_kb=max_kb)
            record_processed(chat_id, is_pdf=False)
            send_doc(
                chat_id,
                out_jpg,
                "photo_name_dop.jpg",
                f"✅ <b>Name &amp; Date Photo Ready!</b>\n"
                f"• Size: <code>{fw}×{fh} px</code> | <code>{len(out_jpg)/1024:.1f} KB</code>\n"
                f"👉 <i>Exam portal par upload ke liye ready hai!</i>",
                kb_after_img()
            )
            return

        elif mode == "WAIT_CUSTOM_SPEC":
            m_wh = re.match(r"^\s*(\d{2,4})\s*[xX×]\s*(\d{2,4})\s*\|\s*(\d{1,4})\s*$", txt)
            m_kb = re.match(r"^\s*(\d{1,4})\s*(?:kb|KB)?\s*$", txt)
            if m_wh:
                w, h, kb = int(m_wh.group(1)), int(m_wh.group(2)), int(m_wh.group(3))
                kb = max(5, min(5000, kb))
                set_session(chat_id, "WAIT_CUSTOM_FILE", w=w, h=h, max_kb=kb)
                send_tg(chat_id, f"✅ Set: <code>{w}×{h} px</code> &amp; Under <code>{kb} KB</code>\n👉 Ab apni <b>Photo</b> yahan bhejein!")
            elif m_kb:
                kb = max(5, min(5000, int(m_kb.group(1))))
                set_session(chat_id, "WAIT_CUSTOM_FILE", w=None, h=None, max_kb=kb)
                send_tg(chat_id, f"✅ Set: Under <code>{kb} KB</code>\n👉 Ab apni <b>Photo ya PDF</b> yahan bhejein!")
            else:
                send_tg(chat_id, "❌ Format galat hai!\n• Sirf KB ke liye: <code>45</code>\n• Exact px + KB ke liye: <code>200x230 | 45</code>")
            return

        elif mode == "WAIT_PDFC_KB":
            m_kb = re.match(r"^\s*(\d{2,4})\s*(?:kb|KB)?\s*$", txt)
            if not m_kb:
                send_tg(chat_id, "❌ Sirf number bhejein (jaise <code>150</code> ya <code>300</code>):")
                return
            kb = max(30, min(5000, int(m_kb.group(1))))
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
            f"👋 <b>Welcome to Exam Form Photo &amp; PDF Master!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Koi bhi exam form (JEE, NEET, IHM, Railway, SSC, UPSC, Bank, State Govt) ke liye 1-tap mein documents ready karein:\n\n"
            f"• 🎯 <b>Exam Form Presets:</b> Exact px &amp; KB size (auto-crop).\n"
            f"• 🏷️ <b>Photo + Name &amp; Date:</b> Photo ke neeche crisp white strip par Name + DOP.\n"
            f"• ✍️ <b>Clean Signature:</b> Grey kagaz ko pure white background banaye.\n"
            f"• 📸 <b>A4 Print Sheet:</b> 1 photo se 8 passport photos (₹10 print ready).\n"
            f"• 📄 <b>PDF Master Tools:</b> Photos→PDF, Exact KB Compress, Merge &amp; PDF→JPG.\n\n"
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
            "Step 2: Bot aapse Name &amp; Date puchega aur clean white strip laga kar dega!"
        )

    elif txt == "✍️ Clean Signature":
        set_session(chat_id, "WAIT_CLEAN_SIG")
        send_tg(
            chat_id,
            "✍️ <b>Signature White-Background Cleaner</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👉 Safed kagaz par black/blue pen se sign karke uski photo yahan bhejein.\n"
            "Bot grey shadow hata kar pure white background + &lt;20 KB bana dega!"
        )

    elif txt == "📸 A4 Print Sheet (8 Photos)":
        set_session(chat_id, "WAIT_A4_SHEET")
        send_tg(
            chat_id,
            "📸 <b>A4 Passport Photo Print Sheet (8 Photos)</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👉 Apni 1 clear <b>Passport Photo</b> bhejein.\n"
            "Bot 300 DPI A4 sheet par 8 photos cutting border ke saath bana dega — ₹10 mein print nikalwa lein!"
        )

    elif txt == "📄 PDF Master Tools":
        send_tg(chat_id, "📄 <b>PDF Master Tools</b>\n━━━━━━━━━━━━━━━━━━━━\n👇 Apna tool chunein:", kb_pdf_tools())

    elif txt == "🎛️ Custom Size / KB":
        set_session(chat_id, "WAIT_CUSTOM_SPEC")
        send_tg(
            chat_id,
            "🎛️ <b>Custom Size &amp; KB Mode</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "👉 Niche diye format mein size bhejein:\n"
            "• Sirf target KB (Photo ya PDF): <code>45</code> ya <code>200</code>\n"
            "• Exact Pixels + KB (Photo): <code>200x230 | 45</code>"
        )

    elif txt == "❓ Kaise Use Karein":
        send_tg(
            chat_id,
            "❓ <b>Easy Guide (3 Steps):</b>\n━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ Neeche se button chunein (jaise <b>🎯 Exam Form Presets</b>).\n"
            "2️⃣ Apna exam &amp; document type select karein (e.g. NEET Photo, SSC Sig, RRB PDF).\n"
            "3️⃣ Photo ya PDF bhejein — 2 second mein exact KB &amp; pixel wali file wapas mil jayegi!\n\n"
            "💡 <i>Tip: HD quality ke liye photo normal ya Document dono tarah bhej sakte hain.</i>",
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
            f"• 📄 PyMuPDF (PDF Engine): {'🟢 READY' if fitz else '⚠️ Missing'}",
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
            f"⚡ Total Files Processed: <code>{st.get('total_processed', 0)}</code>\n"
            f"🖼️ Photos/Sigs: <code>{st.get('photos_done', 0)}</code> | 📄 PDFs: <code>{st.get('pdfs_done', 0)}</code>\n"
            f"☁️ Cloud: <code>{esc(LAST_CLOUD_SYNC)}</code>",
            reply_markup={"inline_keyboard": [[{"text": "🔄 Test & Sync Cloud Now", "callback_data": "ADMIN_SYNC_CLOUD"}]]}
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
            send_tg(chat_id, f"🟢 Maintenance OFF! Bot wapas LIVE hai.", get_admin_kb())
            if uids:
                broadcast_async(uids, "🟢 <b>Bot is Back LIVE!</b> Ab aap apne exam photos aur PDFs bana sakte hain!", "Back-Live notice sent")

    elif txt == "📢 Broadcast All" and admin_flag:
        set_session(chat_id, "ADMIN_BROADCAST")
        send_tg(chat_id, "📢 Sabhi students ko bhejne wala message likhein:", get_admin_kb())

    elif txt == "📣 Force-Join Channel" and admin_flag:
        set_session(chat_id, "ADMIN_FORCE_CH")
        send_tg(chat_id, "📣 Channel username bhejein (e.g. <code>@myexamchannel</code>) ya band karne ke liye <code>OFF</code> likhein.\n<i>(Bot ko us channel mein Admin banana zaroori hai)</i>", get_admin_kb())

    elif txt == "📝 Edit Welcome Tip" and admin_flag:
        set_session(chat_id, "ADMIN_EDIT_TIP")
        send_tg(chat_id, "📝 Naya Welcome Tip / Promo Banner text bhejein:", get_admin_kb())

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


def _safe_run(fn, obj):
    try:
        fn(obj)
    except Exception:
        pass


def poll_telegram():
    offset = 0
    while True:
        try:
            r = HTTP.get(f"{TG_API}/getUpdates", params={"offset": offset, "timeout": 25}, timeout=30)
            if r.status_code == 200:
                for upd in r.json().get("result", []):
                    offset = upd["update_id"] + 1
                    if "message" in upd:
                        UPDATE_EXECUTOR.submit(_safe_run, handle_message, upd["message"])
                    elif "callback_query" in upd:
                        UPDATE_EXECUTOR.submit(_safe_run, handle_callback, upd["callback_query"])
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
            f"👑 <b>Exam Doc Master Bot Live!</b>\n"
            f"🔥 FB Node: <code>/{esc(FB_NODE_NAME)}.json</code> | ☁️ Cloud: <code>{esc(LAST_CLOUD_SYNC)}</code>\n"
            f"📄 PDF Engine: {'🟢 PyMuPDF' if fitz else '⚠️ Fallback'} | 👥 Users: <code>{len(STATE.get('users', {}))}</code>",
            get_main_kb(ADMIN_CHAT_ID)
        )
    poll_telegram()
