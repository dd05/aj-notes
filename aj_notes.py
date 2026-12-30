"""AJ Notes 2.1 — private Telegram-to-PPP1 printer (Windows and macOS).

Setup: python -m pip install bleak pillow keyring
       python aj_notes.py --pair-printer
       python aj_notes.py --setup
Start: python aj_notes.py
Mac background service: python aj_notes.py --install-service
Stop/remove the login service: python aj_notes.py --uninstall-service
Only the recipient should claim the owner role.
The recipient must approve the separate administrator account.
"""
import argparse
import asyncio
import getpass
import json
import os
import sys
import plistlib
import subprocess
from contextlib import contextmanager
from pathlib import Path
import secrets
import re
import sqlite3
import struct
import time
import urllib.error
import urllib.request
from aj_notes_update import UpdateManager, UpdateError, code_version, mark_ready, read_json

VERSION = "2.2.0"
DEFAULT_WINDOWS_ADDRESS = "10:22:33:6E:94:46"
PRINTER_ADDRESS = None if sys.platform == "darwin" else DEFAULT_WINDOWS_ADDRESS
PRINTER_MODEL = "P1_JPHL48D"
PRINT_INTERVAL_SECONDS = 30
BATTERY_INTERVAL_SECONDS = 300
BATTERY_LOW = 20
BATTERY_RESET = 25
BATTERY_CACHE_SECONDS = 15
SERVICE_LABEL = "com.ajnotes.printer"
DENSITY = 2
BODY_FONT_WEIGHT = "semibold"  # Selected design C: Segoe UI SemiBold
BODY_FONT_SIZES = (40, 36, 32, 28, 24)  # Adaptive size bands from short to long
DIVIDER_STYLE = "solid"  # "solid", "dashed", or "staggered"
DIVIDER_THICKNESS = 4  # Dots. For staggered, try 6 (3 dots in each offset band).
WIDTH = 384
MAX_MESSAGE = 200
MAX_INPUT_LINES = 8
TEST_LONG_MESSAGE = (
    "Some days are quiet, some days are busy, but I hope that today brings you "
    "a little reason to smile. Take a moment for yourself, have a good cup of tea, "
    "and remember that someone is thinking about you."
)
assert len(TEST_LONG_MESSAGE) == MAX_MESSAGE
MAX_PER_HOUR = 20
MAX_PENDING_PER_SENDER = 5
MAX_PENDING_TOTAL = 30
MAX_PER_CYCLE = 10
# Tested on the PPP1: limit writes to both printer and Windows GATT limits.
CHUNK_SIZE = 200
CHUNK_DELAY = 0.002
TEST_COOLDOWN_SECONDS = 60
FF01 = "0000ff01-0000-1000-8000-00805f9b34fb"
FF02 = "0000ff02-0000-1000-8000-00805f9b34fb"
FF03 = "0000ff03-0000-1000-8000-00805f9b34fb"

DATA_DIR = (
    Path.home() / "Library" / "Application Support" / "AJNotes"
    if sys.platform == "darwin"
    else Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AJNotes"
)
KEYRING_SERVICE = "AJNotes.GiftPrinter"
KEYRING_ACCOUNT = "TelegramBotToken"
WEB_KEYRING_ACCOUNT = "WebsiteDeviceToken"
WEB_INTERVAL = 30
WEB_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.I)
WEB_URL = re.compile(r"https://[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev")
WEB_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,100}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def web_request(url, path, token=None, payload=None):
    if not WEB_URL.fullmatch(url):
        raise ValueError("Invalid Workers URL")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    raw = None
    if payload is not None:
        raw = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url + path, data=raw, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=15) as response:
            return json.loads(response.read(65536))
    except urllib.error.HTTPError as exc:
        raise ApiError(f"Website HTTP {exc.code}") from None
    except Exception as exc:
        raise ApiError(f"Website connection error ({type(exc).__name__})") from None


def device_token(create=False):
    import keyring
    token = keyring.get_password(KEYRING_SERVICE, WEB_KEYRING_ACCOUNT)
    if not token and create:
        token = secrets.token_urlsafe(32)
        keyring.set_password(KEYRING_SERVICE, WEB_KEYRING_ACCOUNT, token)
    if not token or not WEB_TOKEN.fullmatch(token):
        raise ApiError("Website credential unavailable in the OS keychain")
    return token


class ApiError(Exception):
    pass


class Telegram:
    def __init__(self, token):
        self.token = token

    def _call(self, method, params):
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        request = urllib.request.Request(
            url, data=json.dumps(params).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                result = json.load(exc)
            except Exception:
                raise ApiError(f"Telegram HTTP {exc.code}") from None
        except Exception as exc:
            # Do not log exceptions that could contain the token-bearing URL.
            raise ApiError(f"Telegram connection error ({type(exc).__name__})") from None
        if not result.get("ok"):
            message = str(result.get("description", "Unknown error"))
            message = message.replace(self.token, "[redacted]")
            raise ApiError(f"Telegram {result.get('error_code', '')}: {message}")
        return result["result"]

    async def call(self, method, **params):
        return await asyncio.to_thread(self._call, method, params)

    async def send(self, chat_id, text, keyboard=None):
        params = {"chat_id": chat_id, "text": text}
        if keyboard is not None:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        return await self.call("sendMessage", **params)


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS senders (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                sender_name TEXT NOT NULL, body TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued',
                UNIQUE(sender_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS web_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                web_id TEXT NOT NULL UNIQUE, sender_name TEXT NOT NULL,
                body TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued'
            );
        """)
        with self.db:
            self.db.execute("UPDATE web_jobs SET state='attention' WHERE state='printing'")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
            if "accepted_at" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN accepted_at INTEGER NOT NULL DEFAULT 0")
            self.db.execute("CREATE INDEX IF NOT EXISTS jobs_sender_time ON jobs(sender_id, accepted_at)")
            # Never auto-reprint a job that may have printed before a crash.
            self.db.execute("UPDATE jobs SET state='attention' WHERE state='printing'")

    def get(self, name, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return row["value"] if row else default

    def set(self, name, value):
        with self.db:
            self.db.execute(
                "INSERT INTO settings VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (name, str(value))
            )

    @property
    def owner(self):
        value = self.get("owner")
        return int(value) if value else None

    @property
    def admin(self):
        value = self.get("admin")
        return int(value) if value else None

    @property
    def pending_admin(self):
        value = self.get("pending_admin")
        return int(value) if value else None

    @property
    def paused(self):
        return self.get("printing_paused", "0") == "1"

    def staff(self, uid):
        return uid is not None and uid in (self.owner, self.admin)

    def recovery_needed(self):
        return self.get("test_needs_reset") == "1" or any(
            row["state"] == "attention" for row in self.active_jobs() + self.web_active()
        )

    def sender(self, uid):
        return self.db.execute("SELECT * FROM senders WHERE id=?", (uid,)).fetchone()

    def allowed(self, uid):
        row = self.sender(uid)
        return uid == self.owner or (row is not None and row["state"] == "approved")

    def request(self, uid, name):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO senders VALUES (?,?, 'pending')", (uid, name))
        return self.sender(uid)["state"]

    def change_sender(self, uid, state):
        with self.db:
            self.db.execute("UPDATE senders SET state=? WHERE id=?", (state, uid))
            if state != "approved":
                self.db.execute(
                    "UPDATE jobs SET state='cancelled', body='' WHERE sender_id=? AND state IN ('queued','attention')",
                    (uid,)
                )

    def enqueue(self, uid, mid, name, body):
        if not self.allowed(uid):
            return "denied"
        with self.db:
            existing = self.db.execute(
                "SELECT id FROM jobs WHERE sender_id=? AND message_id=?", (uid, mid)
            ).fetchone()
            if existing:
                return "duplicate"
            now = int(time.time())
            recent = self.db.execute(
                "SELECT count(*) FROM jobs WHERE sender_id=? AND accepted_at>?",
                (uid, now - 3600)
            ).fetchone()[0]
            if recent >= MAX_PER_HOUR:
                return "rate_limited"
            user_count = self.db.execute(
                "SELECT count(*) FROM jobs WHERE sender_id=? AND state IN ('queued','printing','attention')", (uid,)
            ).fetchone()[0]
            total = self.db.execute(
                "SELECT count(*) FROM jobs WHERE state IN ('queued','printing','attention')"
            ).fetchone()[0]
            if user_count >= MAX_PENDING_PER_SENDER or total >= MAX_PENDING_TOTAL:
                return "full"
            self.db.execute(
                "INSERT INTO jobs(sender_id,message_id,sender_name,body,accepted_at) VALUES (?,?,?,?,?)",
                (uid, mid, name, body, now)
            )
            return "queued"

    def set_job(self, jid, state):
        with self.db:
            if state in ("sent", "cancelled"):
                # Keep only a deduplication record, not the printed message.
                self.db.execute("UPDATE jobs SET state=?,body='' WHERE id=?", (state, jid))
            else:
                self.db.execute("UPDATE jobs SET state=? WHERE id=?", (state, jid))

    def job(self, jid):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()

    def active_jobs(self):
        return self.db.execute(
            "SELECT * FROM jobs WHERE state IN ('queued','printing','attention') ORDER BY id"
        ).fetchall()

    def queued_jobs(self):
        return self.db.execute(
            "SELECT * FROM jobs WHERE state='queued' ORDER BY id LIMIT ?", (MAX_PER_CYCLE,)
        ).fetchall()

    @property
    def web_enabled(self):
        return self.get("web_enabled", "0") == "1"

    def web_expire(self):
        with self.db:
            self.db.execute("UPDATE web_jobs SET state='expired',body='',sender_name='' WHERE state='queued' AND expires<=?", (int(time.time()),))
            self.db.execute("DELETE FROM web_jobs WHERE state IN ('sent','cancelled','expired') AND created<?", (int(time.time())-7*86400,))

    def web_active(self):
        self.web_expire()
        return self.db.execute("SELECT * FROM web_jobs WHERE state IN ('queued','printing','attention') ORDER BY id").fetchall()

    def web_job(self, jid):
        return self.db.execute("SELECT * FROM web_jobs WHERE id=?", (jid,)).fetchone()

    def web_enqueue(self, row):
        # Validate again at the local trust boundary, before touching paper.
        if not isinstance(row, dict):
            return False
        wid, name, body = row.get("id"), row.get("name"), row.get("body")
        created, expires = row.get("created"), row.get("expires")
        if not isinstance(wid, str) or not WEB_ID.fullmatch(wid):
            return False
        if not isinstance(name, str) or not name.strip() or len(name)>32 or not isinstance(body, str) or not body.strip() or len(body)>MAX_MESSAGE or len(body.splitlines())>MAX_INPUT_LINES:
            return False
        if any(ord(c)<32 or 127<=ord(c)<=159 for c in name) or any((ord(c)<32 and c!="\n") or 127<=ord(c)<=159 for c in body):
            return False
        if type(created) is not int or type(expires) is not int or expires != created+172800 or created > time.time()+300:
            return False
        self.web_expire()
        with self.db:
            if self.db.execute("SELECT 1 FROM web_jobs WHERE web_id=?", (wid,)).fetchone():
                return True
            if expires <= time.time():
                return True
            if len(self.web_active()) >= 30:
                return False
            self.db.execute("INSERT INTO web_jobs(web_id,sender_name,body,created,expires) VALUES (?,?,?,?,?)", (wid,name,body,created,expires))
        return True

    def web_set_job(self, jid, state):
        with self.db:
            if state in ("sent","cancelled","expired"):
                self.db.execute("UPDATE web_jobs SET state=?,body='',sender_name='' WHERE id=?", (state,jid))
            else:
                self.db.execute("UPDATE web_jobs SET state=? WHERE id=?", (state,jid))

    def all_senders(self):
        return self.db.execute("SELECT * FROM senders ORDER BY name").fetchall()


def display_name(user):
    name = " ".join(str(user.get(key, "")) for key in ("first_name", "last_name")).strip()
    return " ".join(name.split())[:70] or str(user["id"])


def load_font(size, weight=None):
    """Use a clean, naturally weighted sans serif without artificial strokes."""
    from PIL import ImageFont
    weight = BODY_FONT_WEIGHT if weight is None else weight
    if weight == "arial_bold":
        filenames = (
            "C:/Windows/Fonts/arialbd.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "DejaVuSans-Bold.ttf",
        )
    elif weight == "semibold":
        filenames = (
            "C:/Windows/Fonts/seguisb.ttf",
            str(Path.home() / "Library" / "Fonts" / "seguisb.ttf"),
            "/Library/Fonts/seguisb.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "NotoSans-SemiBold.ttf",
            "DejaVuSans-Bold.ttf",
        )
    else:
        filenames = (
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "DejaVuSans.ttf",
        )
    for filename in filenames:
        try:
            return ImageFont.truetype(filename, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def choose_body_size(message):
    length = len(message.strip())
    band = 0 if length <= 24 else 1 if length <= 60 else 2 if length <= 100 else 3 if length <= 150 else 4
    return BODY_FONT_SIZES[band]


def wrap_pixels(text, font, width):
    """Wrap on measured glyph widths; split long unbroken words if needed."""
    def fits(value):
        l, _, r, _ = font.getbbox(value)
        return max(font.getlength(value), r - l) <= width

    lines = []
    for paragraph in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not paragraph.strip():
            lines.append("")
            continue
        current = ""
        for word in paragraph.split():
            candidate = (current + " " + word) if current else word
            if fits(candidate):
                current = candidate
                continue
            if current:
                lines.append(current)
                current = ""
            for char in word:
                if current and not fits(current + char):
                    lines.append(current)
                    current = ""
                current += char
        if current:
            lines.append(current)
    return lines


def draw_divider(draw, left, right, y, style="solid", thickness=4):
    """Draw actual black dots without modifying the text raster.

    Dashed and staggered styles reduce the number of black dots in a row.
    y is the top edge of the divider; right is inclusive.
    """
    if style == "solid":
        draw.rectangle((left, y, right, y + thickness - 1), fill=1)
    elif style == "dashed":
        for x in range(left, right + 1, 24):
            draw.rectangle((x, y, min(x + 7, right), y + thickness - 1), fill=1)
    elif style == "staggered":
        half = max(1, thickness // 2)
        for i, x in enumerate(range(left, right + 1, 8)):
            top = y if i % 2 == 0 else y + half
            bottom = y + half - 1 if i % 2 == 0 else y + thickness - 1
            draw.rectangle((x, top, min(x + 7, right), bottom), fill=1)
    else:
        raise ValueError("Unknown divider style")


def render_note(sender, message, note_id=1, now=None):
    from PIL import Image, ImageDraw, ImageFont
    from datetime import datetime

    def mono(size, bold=False):
        for path in (
            "C:/Windows/Fonts/consolab.ttf" if bold else "C:/Windows/Fonts/consola.ttf",
            "/System/Library/Fonts/Supplemental/Courier New Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Courier New.ttf",
            "/System/Library/Fonts/Menlo.ttc",
            "DejaVuSansMono-Bold.ttf" if bold else "DejaVuSansMono.ttf",
        ):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
        return load_font(size)

    margin = 18
    right = WIDTH - margin
    column = 98
    meta = mono(24, False)
    title = mono(28, True)
    names = wrap_pixels(sender.upper(), meta, right - column)
    body = load_font(choose_body_size(message))
    lines = wrap_pixels(message, body, WIDTH - 2 * margin - 6)
    ascent, descent = body.getmetrics()
    step = ascent + descent + 5

    # Generous temporary canvas, cropped tightly only after measuring ink.
    height = 320 + len(names) * 34 + len(lines) * (step + 16)
    image = Image.new("1", (WIDTH, height), 0)
    draw = ImageDraw.Draw(image)

    # Clean header with no icon. Keep the established type sizes.
    draw.text((margin, 10), "AJ NOTES", font=title, fill=1)
    number = f"No. {note_id:03d}" if isinstance(note_id, int) else f"No. {note_id}"
    draw.text((right - meta.getlength(number), 10), number, font=meta, fill=1)
    top_rule = 46
    draw_divider(draw, margin, right, top_rule, DIVIDER_STYLE, DIVIDER_THICKNESS)

    # Compact but comfortably spaced metadata rows.
    y = 58
    draw.text((margin, y), "FROM", font=meta, fill=1)
    for name in names:
        draw.text((column, y), name, font=meta, fill=1)
        y += 29
    y += 4

    now = datetime.now() if now is None else now
    day_text = now.strftime("%a").upper()
    time_text = now.strftime("%H:%M")
    date_text = now.strftime("%d/%m/%Y")
    draw.text((margin, y), day_text, font=meta, fill=1)
    draw.text((column, y), time_text, font=meta, fill=1)
    # Align the date with the right edge of the receipt.
    date_x = right - meta.getlength(date_text)
    draw.text((date_x, y), date_text, font=meta, fill=1)
    middle_rule = y + 35
    draw_divider(draw, margin, right, middle_rule, "dashed", DIVIDER_THICKNESS)

    # Use the actual first/last glyph bounds to avoid excess whitespace.
    first_bounds = draw.textbbox((0, 0), lines[0], font=body)
    body_top = middle_rule + DIVIDER_THICKNESS + 15
    y = body_top - first_bounds[1]
    ink_bottom = body_top
    for line in lines:
        bounds = draw.textbbox((0, 0), line, font=body)
        if line:
            y = max(y, ink_bottom + 4 - bounds[1]) if ink_bottom > body_top else y
            x = margin - bounds[0]  # Left-align each line to the receipt margin
            draw.text((x, y), line, font=body, fill=1)
            ink_bottom = max(ink_bottom, y + bounds[3])
        y += step
    # A little breathing room, then the final divider and paper margin.
    bottom_rule = ink_bottom + 15
    draw_divider(draw, margin, right, bottom_rule, DIVIDER_STYLE, DIVIDER_THICKNESS)
    return image.crop((0, 0, WIDTH, bottom_rule + DIVIDER_THICKNESS + 14))


class PrinterUnavailable(Exception):
    pass


class PrintUncertain(Exception):
    pass


class CreditLink:
    def __init__(self, client, characteristic, packet=CHUNK_SIZE):
        self.client, self.characteristic = client, characteristic
        self.packet = packet
        self.credits = 0
        self.advertised = None
        self.changed = asyncio.Event()
        self.responses = asyncio.Queue()
        self.count = 0
        self.sent = 0

    def credit_received(self, _sender, data):
        data = bytes(data)
        if len(data) == 2 and data[0] == 1:
            self.credits += data[1]
            if self.count < 5:
                print(f"FF03 {data.hex(' ')}: +{data[1]} credit(s)")
        elif len(data) == 3 and data[0] == 2:
            self.advertised = int.from_bytes(data[1:], "little")
            if self.advertised == 0:
                self.advertised = None
            print(f"FF03 {data.hex(' ')}: printer payload {self.advertised} bytes")
        else:
            print("Other FF03:", data.hex(" "))
        self.changed.set()

    def response_received(self, _sender, data):
        data = bytes(data)
        print("FF01:", data.hex(" "), repr(data))
        self.responses.put_nowait(data)

    async def wait_ready(self):
        deadline = asyncio.get_running_loop().time() + 10
        while self.credits <= 0 or self.advertised is None:
            self.changed.clear()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError("No initial credit/payload notification. Turn printer off/on and retry.")
            try:
                await asyncio.wait_for(self.changed.wait(), remaining)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("No initial credit/payload notification. Turn printer off/on and retry.") from exc

    async def send(self, data, label):
        print(f"TX {label}: {len(data)} bytes", flush=True)
        offset = 0
        while offset < len(data):
            deadline = asyncio.get_running_loop().time() + 12
            while self.credits <= 0:
                self.changed.clear()
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise RuntimeError("Printer stopped granting credits. Aborting without retransmission.")
                try:
                    await asyncio.wait_for(self.changed.wait(), remaining)
                except asyncio.TimeoutError as exc:
                    raise RuntimeError("Printer stopped granting credits. Aborting without retransmission.") from exc
            # Respect both printer's protocol limit and Windows' actual GATT limit.
            limit = min(self.advertised or 20, self.packet,
                        self.characteristic.max_write_without_response_size)
            if limit <= 0:
                raise RuntimeError("Invalid packet size reported by printer")
            chunk = data[offset:offset + limit]
            self.credits -= 1
            await self.client.write_gatt_char(self.characteristic, chunk, response=False)
            offset += len(chunk)
            self.count += 1
            self.sent += len(chunk)
            # Yield to the BLE notification loop, but don't force a long delay.
            await asyncio.sleep(CHUNK_DELAY)
        print(f"TX done: {self.count} total writes, {self.credits} available credits")

    async def query(self, command, label):
        while not self.responses.empty():
            self.responses.get_nowait()
        await self.send(bytes.fromhex(command), label)
        try:
            result = await asyncio.wait_for(self.responses.get(), 3)
        except asyncio.TimeoutError:
            print(label, ": no FF01 reply")
            return None
        print(label, ":", result.hex(" "), repr(result))
        return result


def raster_bytes(img):
    # The P1 uses one uncompressed GS v 0 raster command for the full image.
    # Ordinary notes may exceed 384 rows; the height field is 16-bit.
    # No arbitrary band splitting or silent cropping.
    if img.mode != "1" or img.width != WIDTH or not 1 <= img.height <= 65535:
        raise ValueError("Unsupported raster size or mode")
    raw = img.tobytes()
    if len(raw) != WIDTH // 8 * img.height:
        raise ValueError("Unexpected raster length")
    return bytes.fromhex("1D 76 30 00") + struct.pack("<HH", WIDTH // 8, img.height) + raw


def render_test():
    """Compare compact lettering and line geometry at unchanged density."""
    from PIL import Image, ImageDraw
    img = Image.new("1", (WIDTH, 370), 0)
    d = ImageDraw.Draw(img)
    tests = [
        (4, 20, "arial_bold", "A20  Row 126"),
        (30, 24, "arial_bold", "A24  Row 166"),
        (61, 28, "arial_bold", "A28  Row 246"),
        (96, 28, "semibold", "S28  Row 326"),
    ]
    for y, size, weight, label in tests:
        d.text((18, y), label, font=load_font(size, weight), fill=1)
    label_font = load_font(18, "arial_bold")
    for y, label, style, thickness, right in (
        (140, "1  FULL 2 DOTS", "solid", 2, 366),
        (177, "2  FULL 3 DOTS", "solid", 3, 366),
        (214, "3  FULL 4 DOTS", "solid", 4, 366),
        (251, "4  SHORT 3 DOTS", "solid", 3, 134),
        (288, "5  DASHED 4 DOTS", "dashed", 4, 366),
        (325, "6  STAGGERED 6 DOTS", "staggered", 6, 366),
    ):
        d.text((18, y), label, font=label_font, fill=1)
        draw_divider(d, 18, right, y + 24, style, thickness)
    return img


def parse_battery(reply):
    # This exact model reported 00 5c (=92%) and 00 62 (=98%).
    # FF03 notifications are flow-control, never battery readings.
    if reply is not None and len(reply) == 2 and reply[0] == 0 and 0 <= reply[1] <= 100:
        return int(reply[1])
    raise PrinterUnavailable("Printer did not return a valid battery percentage.")


async def query_printer(address, read_model=False):
    """Read model/battery only. No raster, no paper feed, no density changes."""
    from bleak import BleakClient, BleakScanner
    try:
        if not address:
            raise PrinterUnavailable("Printer not configured. Run --pair-printer locally.")
        device = await BleakScanner.find_device_by_address(address, timeout=12)
        if device is None:
            raise PrinterUnavailable("Printer is off, out of range or not discoverable.")
        async with BleakClient(device, timeout=20) as client:
            characteristic = client.services.get_characteristic(FF02)
            if characteristic is None:
                raise PrinterUnavailable("Expected PPP1 service not present.")
            link = CreditLink(client, characteristic)
            await client.start_notify(FF01, link.response_received)
            await client.start_notify(FF03, link.credit_received)
            await link.wait_ready()
            enabled = False
            try:
                await link.send(bytes.fromhex("10 FF F1 03"), "enable")
                enabled = True
                await link.send(bytes(12), "wake")
                model = None
                if read_model:
                    raw = await link.query("10 FF 20 F0", "model")
                    model = raw.decode("ascii", errors="replace") if raw else None
                    if model != PRINTER_MODEL:
                        raise PrinterUnavailable("Model mismatch or no reply; pairing not saved.")
                battery = parse_battery(await link.query("10 FF 50 F1", "battery"))
                return model, battery
            finally:
                if enabled:
                    try:
                        await link.send(bytes.fromhex("10 FF F1 45"), "finish")
                    except Exception:
                        print("Battery session finish unavailable.")
    except PrinterUnavailable:
        raise
    except Exception as exc:
        raise PrinterUnavailable(f"Bluetooth query unavailable ({type(exc).__name__}).") from exc


async def pair_printer(store):
    from bleak import BleakScanner
    if store.recovery_needed():
        raise RuntimeError("Resolve the previous interrupted print before pairing again.")
    print("Turn the printer on and disconnect Luck Jingle. Scanning for PPP1 printers...")
    found = await BleakScanner.discover(timeout=12, return_adv=True)
    choices = []
    for device, advertisement in found.values():
        name = advertisement.local_name or device.name or ""
        if name.upper().startswith("PPP1_"):
            choices.append((device, name))
    if not choices:
        raise RuntimeError("No PPP1 found. Check Bluetooth, permissions and that the phone app is disconnected.")
    for i, (device, name) in enumerate(choices, 1):
        print(f"{i}. {name} ({device.address})")
    answer = input("Choose your printer number: ").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(choices):
        raise RuntimeError("No printer selected. Nothing changed.")
    device, name = choices[int(answer)-1]
    model, battery = await query_printer(device.address, read_model=True)
    store.set("printer_address", device.address)
    store.set("printer_name", name)
    store.set("battery_percent", battery)
    store.set("battery_at", int(time.time()))
    store.set("low_battery_alerted", "0")
    print(f"Saved {name}, model {model}, battery {battery}%. No paper was printed.")


async def print_image(img, is_allowed):
    from bleak import BleakClient, BleakScanner

    if not PRINTER_ADDRESS:
        raise PrinterUnavailable("Printer not configured. Run --pair-printer.")
    payload = raster_bytes(img)
    if img.height > 384:
        print(f"Note height {img.height} rows exceeds the 384-row physical test; check the paper.")
    started = False
    try:
        device = await BleakScanner.find_device_by_address(PRINTER_ADDRESS, timeout=20)
        if device is None:
            raise PrinterUnavailable("Printer not discoverable")
        async with BleakClient(device, timeout=20) as client:
            characteristic = client.services.get_characteristic(FF02)
            if characteristic is None:
                raise RuntimeError("Printer does not expose FF02")
            link = CreditLink(client, characteristic)
            await client.start_notify(FF01, link.response_received)
            await client.start_notify(FF03, link.credit_received)
            await link.wait_ready()
            print("Effective payload:", min(CHUNK_SIZE, link.advertised,
                                            characteristic.max_write_without_response_size))
            if not is_allowed():
                return "cancelled"
            await link.send(bytes.fromhex("10 FF F1 03"), "enable")
            await link.send(bytes(12), "wake")
            await link.query(f"10 FF 10 00 {DENSITY:02x}", "set density")
            value = await link.query("10 FF 11", "read back density")
            if value:
                print("Reported density:", value[0])
                if value[0] != DENSITY:
                    print("Warning: density readback differs from requested setting.")
            else:
                print("Warning: density readback unavailable.")
            if not is_allowed():
                await link.send(bytes.fromhex("10 FF F1 45"), "finish")
                return "cancelled"

            # From the first raster write onward, a failure might leave
            # a partial print. Do not auto-retransmit an uncertain note.
            started = True
            await link.send(payload, f"single raster {img.width}x{img.height}")
            await asyncio.sleep(2)
            await link.send(bytes.fromhex("1B 4A 50"), "feed 80 dots")
            await link.send(bytes.fromhex("10 FF F1 45"), "finish")
            await asyncio.sleep(5)
            print(f"Sent {link.sent} bytes in {link.count} Bluetooth writes.")
        return "sent"
    except PrinterUnavailable:
        raise
    except Exception as exc:
        if started:
            raise PrintUncertain(f"{type(exc).__name__}: {exc}") from exc
        raise PrinterUnavailable(f"{type(exc).__name__}: {exc}") from exc


async def print_note(job, is_allowed):
    img = render_note(job["sender_name"], job["body"], job["id"])
    return await print_image(img, is_allowed)


OWNER_HELP = """AJ Notes — Recipient
Plain text = queue a note.
/requests — manage pending requests
/users — view approved/rejected/pending senders
/allow ID — approve a sender
/revoke ID — reject a sender and cancel waiting notes
/queue — view waiting/uncertain notes
/printnow — print approved waiting notes
/pause — pause printing (in-progress print may finish)
/resume — resume printing
/battery — get printer battery
/status — printer and queue status
/version — software version
/checkupdate — check for verified updates
/update — review and approve an update
/rollback — restore the previous version
/testprint — calibration strip
/testlong — 200-character sample
/admin — view technical admin or pending request
/allowadmin ID — approve a pending admin
/revokeadmin — remove technical admin access
/printerready — acknowledge power-cycle after interrupted test
/retry ID /cancel ID — resolve uncertain or waiting notes
/webpair URL CODE — connect the public website (one time)
/webon /weboff — enable or pause website notes
/webstatus /webqueue — website status and local queue
/webretry ID /webcancel ID — resolve website notes"""

ADMIN_HELP = """AJ Notes — Technical administrator
/status — printer and queue count
/battery — get printer battery
/version — software version
/checkupdate — ask the recipient to review an available update
/printnow — process approved waiting notes
/testprint — calibration strip
/testlong — 200-character sample
/request — ask the recipient for permission to send your own notes
Only the recipient can approve senders, change access, pause/resume or inspect the queue."""

SENDER_HELP = "AJ Notes — Sender. Send /request to request access. Approved senders can send text notes (up to 200 characters)."
TECH_COMMANDS = {"/status", "/battery", "/version", "/printnow", "/testprint", "/testlong", "/checkupdate"}


class Hub:
    def __init__(self, api, store, interval):
        self.api, self.store, self.interval = api, store, interval
        self.wake = asyncio.Event()
        self.claim_code = secrets.token_urlsafe(12)
        self.admin_claim_code = secrets.token_urlsafe(12)
        self.test_task = None
        self.battery_task = None
        self.offline_notified = False
        self.print_lock = asyncio.Lock()
        self.updates = UpdateManager(DATA_DIR)
        self.supervised = os.environ.get("AJNOTES_SUPERVISED") == "1"
        self.update_candidate = None
        self.update_action = None
        self.update_nonce = None
        self.update_offer_time = 0
        self.update_check_lock = asyncio.Lock()
        self.updating = False
        self.restart_event = asyncio.Event()
        self.update_task = None
        self.web_wake = asyncio.Event()
        self.web_synced = None
        self.web_error = None

    async def say(self, uid, text, keyboard=None):
        try:
            await self.api.send(uid, text, keyboard)
        except ApiError as exc:
            print("Could not send Telegram notification:", exc)

    async def owner_say(self, text, keyboard=None):
        if self.store.owner is not None:
            await self.say(self.store.owner, text, keyboard)

    @staticmethod
    def approval_buttons(uid):
        return [[
            {"text": "Accept", "callback_data": f"allow:{uid}"},
            {"text": "Reject", "callback_data": f"reject:{uid}"}
        ]]

    async def access_request(self, uid, name):
        if self.store.owner is None:
            await self.say(uid, "The recipient has not finished setting up this printer yet.")
            return
        if self.store.allowed(uid):
            await self.say(uid, "You are approved. Send any text note!")
            return
        previous = self.store.sender(uid)
        state = self.store.request(uid, name)
        if state == "rejected":
            await self.say(uid, "You do not have permission to send notes.")
            return
        await self.say(uid, "Your access request is pending.")
        if previous is None:
            await self.owner_say(
                f"{name} (ID {uid}) would like to send notes to your printer.",
                self.approval_buttons(uid)
            )

    async def decide(self, uid, state, only_pending=False):
        row = self.store.sender(uid)
        if not row or (only_pending and row["state"] != "pending"):
            return False
        self.store.change_sender(uid, state)
        if state == "approved":
            await self.say(uid, "You've been approved! Send a text message to queue a note.")
        else:
            await self.say(uid, "You do not currently have permission to send notes.")
        return True

    async def callback(self, query):
        uid = query["from"]["id"]
        chat = (query.get("message") or {}).get("chat", {})
        if uid != self.store.owner or chat.get("type") != "private" or chat.get("id") != uid:
            answer = "Owner only."
        else:
            data = query.get("data", "")
            action, sep, target = data.partition(":")
            if sep and action in ("installupdate", "declineupdate"):
                answer = await self.decide_update(action, target)
            elif sep and target.isdigit() and action in ("allow", "reject"):
                target = int(target)
                state = "approved" if action == "allow" else "rejected"
                changed = await self.decide(target, state, only_pending=True)
                answer = state.capitalize() if changed else "Request already handled."
            else:
                answer = "Invalid action."
        try:
            await self.api.call("answerCallbackQuery", callback_query_id=query["id"], text=answer)
        except ApiError as exc:
            print("Could not acknowledge button:", exc)
        if uid == self.store.owner and answer in ("Approved", "Rejected"):
            try:
                await self.api.call(
                    "editMessageReplyMarkup", chat_id=chat["id"],
                    message_id=query["message"]["message_id"],
                    reply_markup={"inline_keyboard": []}
                )
            except ApiError:
                pass
            await self.say(uid, answer + ".")

    def help_for(self, uid):
        if uid == self.store.owner:
            return OWNER_HELP
        if uid == self.store.admin:
            return ADMIN_HELP
        return SENDER_HELP

    async def handle(self, update):
        if "callback_query" in update:
            await self.callback(update["callback_query"])
            return

        msg = update.get("message", {})
        user = msg.get("from", {})
        chat = msg.get("chat", {})
        uid = user.get("id")
        if chat.get("type") != "private" or uid is None or chat.get("id") != uid:
            return
        text = msg.get("text")
        if not text:
            if self.store.allowed(uid):
                await self.say(uid, "This version prints text messages only.")
            return
        text = text.strip()
        if not text:
            return
        name = display_name(user)
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        args = text.split()[1:]

        if command == "/claim":
            if (self.store.owner is None and uid != self.store.admin
                and len(args) == 1 and self.claim_code
                and secrets.compare_digest(args[0].encode("utf-8"), self.claim_code.encode("utf-8"))):
                self.store.set("owner", uid)
                self.claim_code = None
                print("Recipient owner configured.")
                await self.say(uid, OWNER_HELP)
            else:
                await self.say(uid, "The recipient is already configured, or the setup code is invalid.")
            return

        if command == "/claimadmin":
            if (self.store.owner is not None and uid != self.store.owner and self.store.admin is None
                and self.store.pending_admin is None and len(args) == 1 and self.admin_claim_code
                and secrets.compare_digest(args[0].encode("utf-8"), self.admin_claim_code.encode("utf-8"))):
                self.store.set("pending_admin", uid)
                self.admin_claim_code = None
                await self.say(uid, "Administrator request saved. The recipient must approve it.")
                await self.owner_say(
                    f"{name} (ID {uid}) requests technical administrator access. "
                    f"Technical access can trigger approved prints and diagnostics, but cannot approve senders or read the queue. "
                    f"To accept, send /allowadmin {uid}. To reject, send /revokeadmin."
                )
            else:
                await self.say(uid, "Administrator setup is unavailable or the code is invalid. The recipient must claim first.")
            return

        if command == "/request":
            if uid == self.store.owner:
                await self.say(uid, OWNER_HELP)
            else:
                await self.access_request(uid, name)
            return
        if command == "/start":
            if self.store.staff(uid):
                await self.say(uid, self.help_for(uid))
            else:
                await self.access_request(uid, name)
            return
        if command == "/help":
            await self.say(uid, self.help_for(uid))
            return

        if command:
            if uid != self.store.owner and not (uid == self.store.admin and command in TECH_COMMANDS):
                await self.say(uid, "This command is reserved for the printer owner or an authorized administrator.")
                return
            if command.startswith("/web"):
                await self.web_command(uid, command, args)
                return
            if command == "/version":
                await self.say(uid, f"AJ Notes {VERSION} ({sys.platform})")
                return
            if command in ("/checkupdate", "/update"):
                await self.check_updates(uid, manual=True)
                return
            if command == "/rollback":
                await self.offer_rollback(uid)
                return
            if command == "/status":
                rows = self.store.active_jobs() + self.store.web_active()
                queued = sum(r["state"] == "queued" for r in rows)
                attention = sum(r["state"] == "attention" for r in rows)
                state = "paused by recipient" if self.store.paused else "running"
                if self.store.recovery_needed():
                    state = "needs printer recovery"
                battery = self.last_battery_text()
                await self.say(uid, f"AJ Notes {VERSION}: {state}.\nWaiting: {queued}. Needs attention: {attention}.\nPrint check every {self.interval}s.\n{battery}")
                return
            if command == "/battery":
                await self.request_battery(uid)
                return
            if command == "/pause":
                self.store.set("printing_paused", "1")
                await self.say(uid, "Printing paused. Waiting notes are saved. A print already transmitting may finish.")
                return
            if command == "/resume":
                self.store.set("printing_paused", "0")
                self.wake.set()
                await self.say(uid, "Printing resumed. Any unresolved printer recovery still needs attention.")
                return
            if command == "/admin":
                if self.store.admin is not None:
                    await self.say(uid, f"Technical administrator: {self.store.admin}. /revokeadmin removes access.")
                elif self.store.pending_admin is not None:
                    await self.say(uid, f"Pending administrator: {self.store.pending_admin}. /allowadmin {self.store.pending_admin} or /revokeadmin.")
                else:
                    await self.say(uid, "No administrator assigned. The local operator can restart the bot in Terminal to generate a new setup code.")
                return
            if command == "/allowadmin":
                if (len(args) == 1 and args[0].isdigit() and self.store.pending_admin == int(args[0])
                    and self.store.admin is None and int(args[0]) != self.store.owner):
                    target = int(args[0])
                    self.store.set("admin", target)
                    self.store.set("pending_admin", "")
                    await self.say(target, ADMIN_HELP)
                    await self.say(uid, "Administrator approved. Note-sending permission remains separate.")
                else:
                    await self.say(uid, "No matching pending administrator.")
                return
            if command == "/revokeadmin":
                target = self.store.admin or self.store.pending_admin
                self.store.set("admin", "")
                self.store.set("pending_admin", "")
                self.admin_claim_code = None
                if target is not None:
                    await self.say(target, "Technical administrator access was revoked. Sender permissions remain separate.")
                await self.say(uid, "Administrator access removed. Restart locally to generate a new admin claim code.")
                return
            if command == "/requests":
                pending = [row for row in self.store.all_senders() if row["state"] == "pending"]
                if not pending:
                    await self.say(uid, "No pending requests.")
                for row in pending:
                    await self.say(uid, f"{row['name']} (ID {row['id']})", self.approval_buttons(row["id"]))
            elif command == "/users":
                people = self.store.all_senders()
                summary = "\n".join(f"{r['name']} — {r['state']} — {r['id']}" for r in people)
                # Telegram limits a message to 4096 characters.
                if not summary:
                    await self.say(uid, "No senders have requested access yet.")
                else:
                    for start in range(0, len(summary), 3500):
                        await self.say(uid, summary[start:start+3500])
            elif command in ("/allow", "/revoke") and len(args) == 1 and args[0].isdigit():
                target = int(args[0])
                ok = await self.decide(target, "approved" if command == "/allow" else "rejected")
                await self.say(uid, "Done. Any print already transmitting might finish." if ok else "Unknown sender ID.")
            elif command == "/queue":
                rows = self.store.active_jobs()
                summary = "\n".join(f"#{r['id']} — {r['sender_name']} — {r['state']}" for r in rows)
                await self.say(uid, summary or "The print queue is empty.")
            elif command == "/printerready":
                self.store.set("test_needs_reset", "0")
                await self.say(uid, "Printer recovery acknowledged. Normal queue checks can resume.")
            elif command in ("/testprint", "/testlong"):
                await self.schedule_test(uid, msg["message_id"], long_note=(command == "/testlong"))
            elif command == "/printnow":
                if self.store.paused:
                    await self.say(uid, "Printing is paused by the recipient. Only the recipient can resume it.")
                elif self.store.get("test_needs_reset") == "1":
                    await self.say(uid, "Power-cycle the printer and send /printerready before resuming.")
                elif self.store.recovery_needed():
                    await self.say(uid, "The queue is paused. Resolve uncertain notes with /queue or /webqueue after checking the printer.")
                else:
                    self.wake.set()
                    await self.say(uid, "Starting the print queue (or finishing the current batch).")
            elif command in ("/cancel", "/retry") and len(args) == 1 and args[0].isdigit():
                row = self.store.job(int(args[0]))
                if command == "/cancel" and row and row["state"] in ("queued", "attention"):
                    self.store.set_job(row["id"], "cancelled")
                    await self.say(uid, "Cancelled.")
                elif command == "/retry" and row and row["state"] == "attention" and self.store.allowed(row["sender_id"]):
                    self.store.set_job(row["id"], "queued")
                    await self.say(uid, "Queued for retry; it may duplicate a previous partial print.")
                else:
                    await self.say(uid, "That action is not available for this job.")
            else:
                await self.say(uid, self.help_for(uid))
            return

        if not self.store.allowed(uid):
            await self.say(uid, "Send /request to request access. Unapproved notes are not queued.")
            return
        if len(text) > MAX_MESSAGE:
            await self.say(uid, f"Please keep each note to at most {MAX_MESSAGE} characters.")
            return

        if len(text.splitlines()) > MAX_INPUT_LINES:
            await self.say(uid, f"Please use at most {MAX_INPUT_LINES} lines per note.")
            return

        result = self.store.enqueue(uid, msg["message_id"], name, text)
        if result == "queued":
            await self.say(uid, "Your note is queued. It will print at the next available check.")
        elif result == "rate_limited":
            await self.say(uid, f"Hourly limit reached: {MAX_PER_HOUR} notes per rolling hour. Please try again later.")
        elif result == "full":
            await self.say(uid, "The waiting queue is full. Please try again later.")
        elif result == "duplicate":
            # Already saved before a restart; do not print twice.
            return

    async def web_command(self, uid, command, args):
        if uid != self.store.owner:
            return
        if command == "/webpair":
            if self.store.get("web_url"):
                await self.say(uid, "Website already paired. Use /webstatus.")
                return
            if len(args)!=2 or not WEB_URL.fullmatch(args[0].rstrip("/")) or not WEB_TOKEN.fullmatch(args[1]):
                await self.say(uid, "Use /webpair https://your-worker.your-subdomain.workers.dev ONE_TIME_CODE")
                return
            url, code = args[0].rstrip("/"), args[1]
            if self.store.get("web_pair_target", url) != url:
                await self.say(uid, "A different pairing attempt is already saved. Ask the local operator to review it.")
                return
            self.store.set("web_pair_target", url)
            try:
                token = await asyncio.to_thread(device_token, True)
                await asyncio.to_thread(web_request,url,"/api/device/pair",None,{"code":code,"token":token})
            except Exception as exc:
                await self.say(uid, "Website pairing failed: " + (str(exc) if isinstance(exc, ApiError) else type(exc).__name__) + ". Check setup and retry.")
                return
            self.store.set("web_url", url)
            self.store.set("web_enabled","0")
            self.web_synced = None
            self.web_wake.set()
            await self.say(uid, "Website paired. Delete the pairing-code message. Send /webon to accept public notes, or /webstatus.")
        elif command in ("/webon","/weboff"):
            if not self.store.get("web_url"):
                await self.say(uid, "Pair the website first.")
                return
            enable = command == "/webon"
            self.store.set("web_enabled", "1" if enable else "0")
            self.web_wake.set()
            await self.say(uid, "Website enabled locally; cloud sync pending. Check /webstatus." if enable else "Website printing paused locally; cloud intake will stop once synced. A print already transmitting may finish. Waiting notes are retained until expiry.")
        elif command == "/webstatus":
            url = self.store.get("web_url")
            rows = self.store.web_active()
            if not url:
                await self.say(uid, "Website not paired.")
            else:
                state = "on" if self.store.web_enabled else "off"
                sync = "confirmed" if self.web_synced == self.store.web_enabled and not self.web_error else "pending / unavailable"
                await self.say(uid, f"Website: {url}\nPublic notes: {state} (cloud sync {sync}).\nLocal waiting/attention: {len(rows)}. Global print pause: {self.store.paused}.")
        elif command == "/webqueue":
            rows = self.store.web_active()
            await self.say(uid, "\n".join(f"W{r['id']} — {r['sender_name']} — {r['state']}" for r in rows) or "No local website notes waiting.")
        elif command in ("/webcancel","/webretry") and len(args)==1 and args[0].lstrip("Ww").isdigit():
            jid = int(args[0].lstrip("Ww"))
            row = self.store.web_job(jid)
            if row and command=="/webcancel" and row["state"] in ("queued","attention"):
                self.store.web_set_job(jid,"cancelled")
                await self.say(uid,"Website note cancelled.")
            elif row and command=="/webretry" and row["state"]=="attention" and row["expires"]>time.time():
                self.store.web_set_job(jid,"queued")
                self.wake.set()
                await self.say(uid,"Website note queued; a partial print may be duplicated.")
            else:
                await self.say(uid,"That action is unavailable. Expired uncertain notes can be cancelled.")
        else:
            await self.say(uid, "Use /webpair, /webon, /weboff, /webstatus, /webqueue, /webretry ID or /webcancel ID.")

    async def web_poll(self):
        url = self.store.get("web_url")
        if not url or not self.store.owner or self.updating:
            return
        token = await asyncio.to_thread(device_token)
        desired = self.store.web_enabled
        if self.web_synced != desired or self.web_error:
            await asyncio.to_thread(web_request,url,"/api/device/state",token,{"enabled":desired})
            self.web_synced = desired
        if not self.store.web_enabled or not desired:
            return
        data = await asyncio.to_thread(web_request,url,"/api/device/notes",token)
        ids = []
        for row in data.get("notes",[])[:10]:
            if not self.store.web_enabled:
                break
            if self.store.web_enqueue(row):
                ids.append(row["id"])
        # Acknowledge only after the local SQLite transaction commits.
        if ids:
            await asyncio.to_thread(web_request,url,"/api/device/ack",token,{"ids":ids})
            self.wake.set()

    async def web_worker(self):
        while True:
            self.web_wake.clear()
            try:
                await self.web_poll()
                self.web_error = None
            except Exception as exc:
                self.web_error = type(exc).__name__
                print("Website sync:", self.web_error)
            try:
                await asyncio.wait_for(self.web_wake.wait(), WEB_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def poll(self):
        delay = 3
        while True:
            try:
                last_update = int(self.store.get("last_update", "0"))
                if last_update and time.time() - last_update >= 7 * 86400:
                    self.store.set("offset", 0)
                updates = await self.api.call(
                    "getUpdates", offset=int(self.store.get("offset", "0")),
                    timeout=25, limit=100, allowed_updates=["message", "callback_query"]
                )
                for update in updates:
                    await self.handle(update)
                    # Acknowledge only after the handler persisted its change.
                    self.store.set("offset", update["update_id"] + 1)
                    self.store.set("last_update", int(time.time()))
                delay = 3
            except ApiError as exc:
                print("Telegram polling:", exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print("Update processing error:", type(exc).__name__)
                await asyncio.sleep(5)

    async def schedule_test(self, uid, message_id, long_note=False):
        if not self.store.staff(uid):
            return
        if self.updating:
            await self.say(uid, "An approved update is waiting for the printer to become idle.")
            return
        if self.store.paused and uid != self.store.owner:
            await self.say(uid, "Printing is paused by the recipient.")
            return
        if self.store.recovery_needed():
            await self.say(uid, "The printer needs recovery. Ask the recipient to resolve it first.")
            return
        if self.test_task and not self.test_task.done():
            await self.say(uid, "A diagnostic print is already pending.")
            return
        key = f"{uid}:{message_id}"
        if self.store.get("last_test_key") == key:
            return
        now = int(time.time())
        if now - int(self.store.get("last_test_at", "0")) < TEST_COOLDOWN_SECONDS:
            await self.say(uid, "Please wait one minute between test prints.")
            return
        self.store.set("last_test_key", key)
        self.store.set("last_test_at", now)
        label = "200-character sample" if long_note else "Calibration strip"
        await self.say(uid, f"{label} requested. It will run after any current print batch.")
        self.test_task = asyncio.create_task(self.test_print(uid, label, long_note))

    async def test_print(self, uid, label, long_note=False):
        def allowed():
            return self.store.staff(uid) and (not self.store.paused or uid == self.store.owner)
        async with self.print_lock:
            if self.updating or not allowed() or self.store.recovery_needed():
                await self.say(uid, "Diagnostic cancelled because printing is paused, recovery is pending, or access changed.")
                return
            self.store.set("test_needs_reset", "1")
            try:
                image = render_note("TEST", TEST_LONG_MESSAGE, 0) if long_note else render_test()
                result = await print_image(image, allowed)
            except PrinterUnavailable as exc:
                self.store.set("test_needs_reset", "0")
                print("Test printer unavailable:", exc)
                await self.say(uid, "Printer unavailable. Test not queued; try again when it is on.")
            except Exception as exc:
                print("Calibration test interrupted:", type(exc).__name__)
                await self.owner_say("A diagnostic print may be incomplete. Check the paper, power-cycle the printer, then send /printerready to resume the queue.")
                if uid != self.store.owner:
                    await self.say(uid, "Test interrupted. The recipient has been notified.")
            else:
                self.store.set("test_needs_reset", "0")
                await self.say(uid, f"{label} sent to printer." if result == "sent" else "Calibration test cancelled.")

    def last_battery_text(self):
        value = self.store.get("battery_percent")
        at = self.store.get("battery_at")
        if value is None or at is None:
            return "No battery reading yet."
        age = max(0, int(time.time()) - int(at))
        return f"Last battery reading: {int(value)}% ({age // 60} min ago)."

    async def record_battery(self, value):
        self.store.set("battery_percent", value)
        self.store.set("battery_at", int(time.time()))
        if value >= BATTERY_RESET:
            self.store.set("low_battery_alerted", "0")
        elif value < BATTERY_LOW and self.store.owner is not None and self.store.get("low_battery_alerted") != "1":
            try:
                await self.api.send(self.store.owner, f"AJ Notes: printer battery is {value}%. Please charge your printer.")
            except ApiError:
                print("Low battery warning could not be delivered; will retry at a later check.")
            else:
                self.store.set("low_battery_alerted", "1")

    async def refresh_battery(self):
        async with self.print_lock:
            if self.updating or self.store.recovery_needed():
                raise PrinterUnavailable("Printer recovery or software update is pending.")
            _, value = await query_printer(PRINTER_ADDRESS)
            await self.record_battery(value)
            return value

    async def request_battery(self, uid):
        if self.battery_task and not self.battery_task.done():
            await self.say(uid, "A battery check is already in progress. Please try again shortly.")
            return
        at = int(self.store.get("battery_at", "0"))
        value = self.store.get("battery_percent")
        if value is not None and 0 <= int(time.time()) - at <= BATTERY_CACHE_SECONDS:
            await self.say(uid, f"Printer battery: {value}% (checked {int(time.time())-at}s ago).")
            return
        await self.say(uid, "Checking printer battery. Please keep it switched on.")
        self.battery_task = asyncio.create_task(self.reply_battery(uid))

    async def reply_battery(self, uid):
        try:
            value = await self.refresh_battery()
        except PrinterUnavailable:
            if self.store.staff(uid):
                await self.say(uid, "Current battery unavailable. Turn the printer on and keep it nearby, or resolve printer recovery. " + self.last_battery_text())
        else:
            if self.store.staff(uid):
                await self.say(uid, f"Printer battery: {value}%.")

    async def battery_worker(self):
        await asyncio.sleep(10)
        while True:
            try:
                if self.store.owner is not None and not self.store.recovery_needed():
                    age = int(time.time()) - int(self.store.get("battery_at", "0"))
                    if age >= BATTERY_INTERVAL_SECONDS or age < 0:
                        await self.refresh_battery()
                    else:
                        # Pairing can have recorded a low battery just before the recipient claimed.
                        value = self.store.get("battery_percent")
                        if value is not None and int(value) < BATTERY_LOW and self.store.get("low_battery_alerted") != "1":
                            # Do not advance the time of an old reading.
                            await self.refresh_battery()
            except PrinterUnavailable:
                print("Battery monitor: printer unavailable.")
            except Exception as exc:
                print("Battery monitor:", type(exc).__name__)
            await asyncio.sleep(BATTERY_INTERVAL_SECONDS)


    async def batch(self):
        async with self.print_lock:
            if self.updating or self.store.paused or self.store.recovery_needed():
                return
            await self.print_batch()
            if not self.offline_notified and not self.store.recovery_needed():
                await self.print_web_batch()
            elif not self.store.queued_jobs() and not self.store.recovery_needed():
                await self.print_web_batch()

    async def print_web_batch(self):
        if not self.store.owner or not self.store.web_enabled:
            return
        for job in [r for r in self.store.web_active() if r["state"]=="queued"][:3]:
            if self.updating or self.store.paused or not self.store.web_enabled or self.store.recovery_needed():
                break
            jid = job["id"]
            current = self.store.web_job(jid)
            if not current or current["state"] != "queued" or current["expires"] <= time.time():
                continue
            self.store.web_set_job(jid,"printing")
            try:
                image = render_note(job["sender_name"], job["body"], f"W{jid:03d}")
                result = await print_image(image, lambda: self.store.web_enabled and not self.store.paused and not self.updating)
            except PrinterUnavailable:
                self.store.web_set_job(jid,"queued")
                if not self.offline_notified:
                    await self.owner_say("Printer unavailable. Waiting notes are saved.")
                    self.offline_notified = True
                break
            except Exception as exc:
                self.store.web_set_job(jid,"attention")
                print("Website print needs attention:", type(exc).__name__)
                await self.owner_say(f"Website note W{jid} may have printed partially. Check paper and power-cycle printer, then /webretry {jid} or /webcancel {jid}. Other notes paused until resolved.")
                break
            else:
                self.store.web_set_job(jid,"sent" if result=="sent" else "queued")
                if result=="sent":
                    self.offline_notified = False
                    print(f"Website note W{jid} sent to printer.")
                else:
                    break

    async def print_batch(self):
        if self.store.owner is None:
            return
        for queued in self.store.queued_jobs():
            if self.updating or self.store.paused:
                break
            jid = queued["id"]
            job = self.store.job(jid)
            if job["state"] != "queued":
                continue
            if not self.store.allowed(job["sender_id"]):
                self.store.set_job(jid, "cancelled")
                continue
            self.store.set_job(jid, "printing")
            try:
                result = await print_note(job, lambda: self.store.allowed(job["sender_id"]) and not self.store.paused)
            except PrinterUnavailable as exc:
                if self.store.allowed(job["sender_id"]):
                    self.store.set_job(jid, "queued")
                else:
                    self.store.set_job(jid, "cancelled")
                print("Printer unavailable; will retry:", exc)
                if not self.offline_notified:
                    await self.owner_say("Printer unavailable. Waiting notes are saved and will be retried.")
                    self.offline_notified = True
                break
            except Exception as exc:
                self.store.set_job(jid, "attention")
                print("Print needs attention:", type(exc).__name__)
                await self.owner_say(f"Note #{jid} may have printed partially. Power-cycle the printer and check the paper, then use /retry {jid} or /cancel {jid}. Other notes are paused until resolved.")
                break
            else:
                if result == "cancelled" and self.store.paused and self.store.allowed(job["sender_id"]):
                    self.store.set_job(jid, "queued")
                    break
                self.store.set_job(jid, result)
                if result == "sent":
                    self.offline_notified = False
                    print(f"Note #{jid} sent to printer.")
                    await self.say(job["sender_id"], "Your note was sent to the printer.")


    def update_buttons(self):
        return [[{"text": "Install / restart", "callback_data": "installupdate:" + self.update_nonce},
                 {"text": "Not now", "callback_data": "declineupdate:" + self.update_nonce}]]

    async def check_updates(self, uid=None, manual=False):
        if not self.supervised or not self.updates.configured():
            if manual:
                await self.say(uid, "Updates require local GitHub setup and the AJ Notes launcher.")
            return
        if self.updating:
            if manual:
                await self.say(uid, "An approved update is already being prepared.")
            return
        if self.update_check_lock.locked():
            if manual:
                await self.say(uid, "Already checking for updates.")
            return
        async with self.update_check_lock:
            try:
                candidate = await asyncio.to_thread(self.updates.check, VERSION)
            except Exception as exc:
                if manual:
                    await self.say(uid, str(exc) if isinstance(exc, UpdateError) else "Update check failed.")
                return
            if candidate is None:
                if manual:
                    await self.say(uid, f"You're on the latest verified release, v{VERSION}.")
                return
            version = candidate["manifest"]["version"]
            # Background checks don't repeatedly send the same release. A recipient
            # can always request to see it again. Admin may request once per release.
            offered = self.store.get("update_last_offered")
            if offered == version and (not manual or uid != self.store.owner):
                if manual:
                    await self.say(uid, f"v{version} was already offered to the recipient.")
                return
            self.update_candidate = candidate
            self.update_action = "install"
            self.update_nonce = secrets.token_urlsafe(12)
            self.update_offer_time = time.time()
            try:
                await self.api.send(self.store.owner,
                    f"AJ Notes update available: v{version} (current v{VERSION}).\n\n"
                    f"{candidate['manifest']['notes']}\n\n"
                    f"Verified release: {candidate['commit'][:12]}. "
                    "Install after the current print finishes? Waiting notes and settings are preserved.",
                    self.update_buttons())
            except ApiError:
                if manual:
                    await self.say(uid, "Could not deliver the update offer. Try again.")
                return
            self.store.set("update_last_offered", version)
            if manual and uid != self.store.owner:
                await self.say(uid, "The verified update was offered to the recipient for approval.")

    async def offer_rollback(self, uid):
        if uid != self.store.owner:
            return
        if not self.supervised or self.updating or not self.updates.previous.is_file():
            await self.say(uid, "No previous version is available, or an update is in progress.")
            return
        try:
            version = code_version(self.updates.previous.read_bytes())
            if version == VERSION:
                raise UpdateError("The previous version is already running.")
        except (UpdateError, OSError) as exc:
            await self.say(uid, str(exc))
            return
        self.update_candidate = None
        self.update_action = "rollback"
        self.update_nonce = secrets.token_urlsafe(12)
        self.update_offer_time = time.time()
        await self.say(uid, f"Restore AJ Notes v{version}? This restarts the service after printing finishes. "
                           "Settings and waiting notes stay in place.", self.update_buttons())

    async def decide_update(self, action, nonce):
        if (not self.update_nonce or not secrets.compare_digest(nonce, self.update_nonce)
            or self.updating or time.time() - self.update_offer_time > 86400):
            return "Offer expired. Use /update or /rollback again."
        candidate, choice = self.update_candidate, self.update_action
        self.update_nonce = self.update_candidate = self.update_action = None
        if action == "declineupdate":
            return "Not installed. You can review it again with /update."
        if not self.supervised or choice not in ("install", "rollback"):
            return "Update unavailable."
        self.updating = True
        self.update_task = asyncio.create_task(self.apply_update(choice, candidate))
        return "Approved. Waiting for printer to finish."

    async def apply_update(self, choice, candidate):
        async with self.print_lock:
            try:
                if choice == "install":
                    self.updates.stage(candidate, VERSION)
                else:
                    self.updates.stage_rollback()
            except Exception as exc:
                self.updating = False
                await self.owner_say("Update not started. " +
                    (str(exc) if isinstance(exc, UpdateError) else "Local staging failed."))
                return
            await self.owner_say("Restarting AJ Notes. Your queued notes and permissions are saved.")
            self.restart_event.set()

    async def update_worker(self):
        next_check = 0
        while True:
            try:
                if self.updates.result.is_file() and self.store.owner is not None:
                    result = read_json(self.updates.result)
                    await self.api.send(self.store.owner, result["text"])
                    self.updates.result.unlink(missing_ok=True)
                if self.store.owner is not None and time.monotonic() >= next_check:
                    next_check = time.monotonic() + 6 * 3600
                    await self.check_updates()
            except Exception as exc:
                print("Update monitor:", type(exc).__name__)
            await asyncio.sleep(15)

    async def worker(self):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.interval
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), max(0, deadline - loop.time()))
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            now = loop.time()
            if now >= deadline:
                deadline += (int((now - deadline) // self.interval) + 1) * self.interval
            await self.batch()


async def run(token, store, interval, setup=False, service=False):
    api = Telegram(token)
    me = await api.call("getMe")
    previous_bot = store.get("bot_id")
    if previous_bot and int(previous_bot) != me["id"]:
        raise RuntimeError("This data folder belongs to a different bot. Do not reuse it.")
    store.set("bot_id", me["id"])
    if setup:
        import keyring
        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, token)
        print(f"Token validated for @{me.get('username')}. Saved in the OS credential store.")
        return

    # Do not discard queued Telegram updates when starting.
    await api.call("deleteWebhook", drop_pending_updates=False)
    # Telegram may choose a new update ID after a week with no updates.
    last_update = int(store.get("last_update", "0"))
    if last_update and time.time() - last_update >= 7 * 86400:
        store.set("offset", 0)

    if not PRINTER_ADDRESS:
        raise RuntimeError("No printer paired. Run --pair-printer before starting.")
    if service and store.owner is None:
        raise RuntimeError("The recipient must claim the owner role in Terminal before enabling the background service.")
    hub = Hub(api, store, interval)
    print(f"AJ Notes {VERSION} running: https://t.me/{me.get('username')}")
    print(f"Print check every {interval} seconds. Keep this window open.")
    if store.owner is None:
        print("RECIPIENT: send this one-time command privately to the bot:")
        print("/claim", hub.claim_code)
    else:
        print("Recipient already saved.")
    if store.admin is None and store.pending_admin is None and not service:
        print("ADMIN: after the recipient claims, send this one-time command privately:")
        print("/claimadmin", hub.admin_claim_code)
        print("The recipient must then approve the admin request.")
    elif service:
        hub.admin_claim_code = None
    uncertain = [r for r in store.active_jobs() if r["state"] == "attention"]
    if uncertain:
        await hub.owner_say("Some previous prints need attention. The queue is paused. Power-cycle the printer, use /queue and /retry ID or /cancel ID.")
    if any(r["state"]=="attention" for r in store.web_active()):
        await hub.owner_say("A website note needs attention. Check the paper, then /webqueue and /webretry ID or /webcancel ID.")
    if store.get("test_needs_reset") == "1":
        await hub.owner_say("A previous calibration test may have been interrupted. Power-cycle the printer and send /printerready to resume.")
    mark_ready(hub.updates)
    tasks = [asyncio.create_task(coro) for coro in
             (hub.poll(), hub.worker(), hub.battery_worker(), hub.update_worker(), hub.web_worker(), hub.restart_event.wait())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        return hub.restart_event.is_set()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@contextmanager
def instance_lock():
    path = DATA_DIR / "instance.lock"
    with open(path, "a+b") as lock:
        if sys.platform == "win32":
            import msvcrt
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("AJ Notes is already running. Stop the other instance first.") from exc
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("AJ Notes is already running. Stop the other instance first.") from exc
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def service_plist():
    return {
        "Label": SERVICE_LABEL,
        "ProgramArguments": [sys.executable, "-u", str(Path(__file__).resolve().with_name("aj_notes_launcher.py"))],
        "WorkingDirectory": str(Path(__file__).resolve().parent),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 60,
        "StandardOutPath": str(DATA_DIR / "service.log"),
        "StandardErrorPath": str(DATA_DIR / "service-error.log"),
    }


def manage_service(action):
    if sys.platform != "darwin":
        raise RuntimeError("Login-service commands are macOS only.")
    path = Path.home() / "Library" / "LaunchAgents" / (SERVICE_LABEL + ".plist")
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{SERVICE_LABEL}"
    loaded = subprocess.run(["launchctl", "print", target], capture_output=True).returncode == 0
    if action == "uninstall":
        if loaded:
            subprocess.run(["launchctl", "bootout", target], check=True)
        path.unlink(missing_ok=True)
        print("AJ Notes login service removed. Saved roles, token and waiting notes remain.")
        return
    if action == "restart":
        if not loaded:
            raise RuntimeError("Login service not loaded. Use --install-service.")
        if input("Restart only after the printer is idle. Restart now? [y/N] ").strip().lower() != "y":
            return
        subprocess.run(["launchctl", "kickstart", "-k", target], check=True)
        print("Restart requested.")
        return
    if loaded:
        raise RuntimeError("Login service already loaded. Use --restart-service or --uninstall-service.")
    with instance_lock():
        store = Store(DATA_DIR / "queue.sqlite3")
        try:
            if store.owner is None or not store.get("printer_address"):
                raise RuntimeError("Pair the printer and have the recipient claim first in Terminal.")
            if store.admin is None:
                print("No administrator approved yet; you can configure that locally later.")
        finally:
            store.db.close()
        import keyring
        if not keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT):
            raise RuntimeError("No saved bot token. Run --setup first.")
        if not Path(__file__).resolve().with_name("aj_notes_launcher.py").is_file():
            raise RuntimeError("The AJ Notes launcher is missing. Keep all the release files together.")
        if input("Allow AJ Notes to start at login and run while this user is logged in? [y/N] ").strip().lower() != "y":
            print("Login service not installed.")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as f:
            plistlib.dump(service_plist(), f)
        os.chmod(path, 0o600)
    try:
        subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
    except subprocess.CalledProcessError:
        path.unlink(missing_ok=True)
        raise RuntimeError("LaunchAgent failed to start. Use the foreground bot and check macOS permissions.")
    print("Login service installed and launch requested. Use /status and /battery to verify operation.")
    print("Logs:", DATA_DIR / "service.log")


def main():
    global PRINTER_ADDRESS
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--setup", action="store_true", help="Validate and save token in local keychain")
    modes.add_argument("--pair-printer", action="store_true", help="Find and verify the PPP1 printer locally")
    modes.add_argument("--install-service", action="store_true", help="Install user-approved macOS login service")
    modes.add_argument("--uninstall-service", action="store_true", help="Stop and remove macOS login service")
    modes.add_argument("--restart-service", action="store_true", help="Restart installed login service when printer is idle")
    modes.add_argument("--service", action="store_true", help=argparse.SUPPRESS)
    modes.add_argument("--version", action="store_true")
    parser.add_argument("--interval", type=int, default=PRINT_INTERVAL_SECONDS, help="Seconds between queue checks")
    args = parser.parse_args()
    if args.interval < 15:
        parser.error("Use an interval of at least 15 seconds.")
    if args.version:
        print(VERSION)
        return
    if sys.platform != "win32":
        os.umask(0o077)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if args.install_service or args.uninstall_service or args.restart_service:
            manage_service("install" if args.install_service else "uninstall" if args.uninstall_service else "restart")
            return
        with instance_lock():
            store = Store(DATA_DIR / "queue.sqlite3")
            try:
                if args.pair_printer:
                    asyncio.run(pair_printer(store))
                    return
                PRINTER_ADDRESS = store.get("printer_address") or (None if sys.platform == "darwin" else DEFAULT_WINDOWS_ADDRESS)
                import keyring
                if args.setup:
                    token = getpass.getpass("Paste BotFather token (hidden): ").strip()
                    if not token:
                        raise RuntimeError("No token entered.")
                else:
                    token = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
                    if not token:
                        raise RuntimeError("Run python aj_notes.py --setup first.")
                if asyncio.run(run(token, store, args.interval, args.setup, args.service)):
                    raise SystemExit(75)
            finally:
                store.db.close()
    except KeyboardInterrupt:
        print("\nStopped. Waiting notes remain saved.")
    except Exception as exc:
        if isinstance(exc, (ApiError, RuntimeError, PrinterUnavailable)):
            print(str(exc))
        else:
            print("Setup/runtime error:", type(exc).__name__)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
