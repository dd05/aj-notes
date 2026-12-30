"""AJ Notes — a private Telegram-to-PPP1 thermal printer for Windows.

Setup: python -m pip install bleak pillow keyring
       python aj_notes_final.py --setup
Start: python aj_notes_final.py
Test:  python aj_notes_final.py --interval 30
Only the recipient should claim the owner role.
"""
import argparse
import asyncio
import getpass
import json
import os
from pathlib import Path
import secrets
import sqlite3
import struct
import time
import urllib.error
import urllib.request

PRINTER_ADDRESS = "10:22:33:6E:94:46"
PRINT_INTERVAL_SECONDS = 15 * 60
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

DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AJNotes"
KEYRING_SERVICE = "AJNotes.GiftPrinter"
KEYRING_ACCOUNT = "TelegramBotToken"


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
        """)
        with self.db:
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
            "DejaVuSans-Bold.ttf",
        )
    elif weight == "semibold":
        filenames = (
            "C:/Windows/Fonts/seguisb.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "NotoSans-SemiBold.ttf",
            "DejaVuSans-Bold.ttf",
        )
    else:
        filenames = (
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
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
    number = f"No. {note_id:03d}"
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
    # Keep a small consistent gap after the time, rather than right-aligning.
    date_x = int(column + meta.getlength(time_text) + 16)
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
            x = (WIDTH - (bounds[2] - bounds[0])) // 2 - bounds[0]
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


async def print_image(img, is_allowed):
    from bleak import BleakClient, BleakScanner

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


OWNER_HELP = """You are the AJ Notes owner.
Plain text = queue a note.
/requests — manage pending requests
/users — view people and their IDs
/allow ID — approve an existing sender
/revoke ID — block a sender and cancel their waiting notes
/queue — see queued / uncertain jobs
/printnow — process the queue now
/testprint — print a short calibration strip
/testlong — print a 200-character sample note (tests share a one-minute cooldown)
/printerready — acknowledge a power-cycle after an interrupted test
/retry ID — retry an uncertain print (may duplicate it)
/cancel ID — cancel a waiting or uncertain job"""


class Hub:
    def __init__(self, api, store, interval):
        self.api, self.store, self.interval = api, store, interval
        self.wake = asyncio.Event()
        self.claim_code = secrets.token_urlsafe(9)
        self.offline_notified = False
        self.print_lock = asyncio.Lock()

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
            if sep and target.isdigit() and action in ("allow", "reject"):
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
            if self.store.owner is None and args and len(args) == 1 and secrets.compare_digest(args[0].encode("utf-8"), self.claim_code.encode("utf-8")):
                self.store.set("owner", uid)
                print("Recipient owner configured.")
                await self.say(uid, OWNER_HELP)
            else:
                await self.say(uid, "The owner is already configured, or the setup code is invalid.")
            return

        if command in ("/start", "/request"):
            if uid == self.store.owner:
                await self.say(uid, OWNER_HELP)
            else:
                await self.access_request(uid, name)
            return

        if command == "/help":
            await self.say(uid, OWNER_HELP if uid == self.store.owner else "Send /start to request access. Approved senders can send text notes.")
            return

        if command:
            if uid != self.store.owner:
                await self.say(uid, "This command is reserved for the printer owner.")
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
                await self.test_print(uid, msg["message_id"], long_note=(command == "/testlong"))
            elif command == "/printnow":
                if self.store.get("test_needs_reset") == "1":
                    await self.say(uid, "Power-cycle the printer and send /printerready before resuming.")
                elif any(r["state"] == "attention" for r in self.store.active_jobs()):
                    await self.say(uid, "The queue is paused. Resolve uncertain notes with /retry ID or /cancel ID after checking the printer.")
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
                await self.say(uid, OWNER_HELP)
            return

        if not self.store.allowed(uid):
            await self.say(uid, "Send /start to request access. Unapproved notes are not queued.")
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

    async def test_print(self, uid, message_id, long_note=False):
        # Persist the command ID/cooldown before touching the printer to
        # prevent duplicate tests on re-delivery or a restart.
        if self.store.get("last_test_message_id") == str(message_id):
            return
        now = int(time.time())
        if now - int(self.store.get("last_test_at", "0")) < TEST_COOLDOWN_SECONDS:
            await self.say(uid, "Please wait one minute between test prints.")
            return
        self.store.set("last_test_message_id", message_id)
        self.store.set("last_test_at", now)
        if self.store.get("test_needs_reset") == "1":
            await self.say(uid, "Power-cycle the printer, then send /printerready before testing again.")
            return
        label = "200-character sample" if long_note else "Calibration strip"
        await self.say(uid, f"{label} requested. It will run after any current print batch.")
        async with self.print_lock:
            if any(r["state"] == "attention" for r in self.store.active_jobs()):
                await self.say(uid, "Resolve the uncertain note in /queue before testing. Power-cycle the printer first.")
                return
            self.store.set("test_needs_reset", "1")
            try:
                image = render_note("TEST", TEST_LONG_MESSAGE, 0) if long_note else render_test()
                result = await print_image(image, lambda: self.store.owner == uid)
            except PrinterUnavailable as exc:
                self.store.set("test_needs_reset", "0")
                print("Test printer unavailable:", exc)
                await self.say(uid, "Printer unavailable. Test not queued; try again when it is on.")
            except Exception as exc:
                print("Calibration test interrupted:", type(exc).__name__, exc)
                await self.say(uid, "Test may be incomplete. Check the paper, power-cycle the printer, then send /printerready to resume the queue.")
                # If a diagnostic raster was interrupted, avoid silently
                # sending another raster until the owner acknowledges it.
                self.store.set("test_needs_reset", "1")
            else:
                self.store.set("test_needs_reset", "0")
                if result == "sent":
                    await self.say(uid, f"{label} sent to printer.")
                else:
                    await self.say(uid, "Calibration test cancelled.")

    async def batch(self):
        async with self.print_lock:
            if self.store.get("test_needs_reset") == "1":
                return
            if any(r["state"] == "attention" for r in self.store.active_jobs()):
                return
            await self.print_batch()

    async def print_batch(self):
        if self.store.owner is None:
            return
        for queued in self.store.queued_jobs():
            jid = queued["id"]
            job = self.store.job(jid)
            if job["state"] != "queued":
                continue
            if not self.store.allowed(job["sender_id"]):
                self.store.set_job(jid, "cancelled")
                continue
            self.store.set_job(jid, "printing")
            try:
                result = await print_note(job, lambda: self.store.allowed(job["sender_id"]))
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
                self.store.set_job(jid, result)
                if result == "sent":
                    self.offline_notified = False
                    print(f"Note #{jid} sent to printer.")
                    await self.say(job["sender_id"], "Your note was sent to the printer.")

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


async def run(token, store, interval, setup=False):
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

    hub = Hub(api, store, interval)
    print(f"AJ Notes running (SDK credit-based driver): https://t.me/{me.get('username')}")
    print(f"Print check every {interval} seconds. Keep this window open.")
    if store.owner is None:
        print("RECIPIENT: send this one-time command privately to the bot:")
        print("/claim", hub.claim_code)
    else:
        print("Owner already saved. No new pairing needed.")
    uncertain = [r for r in store.active_jobs() if r["state"] == "attention"]
    if uncertain:
        await hub.owner_say("Some previous prints need attention. The queue is paused. Power-cycle the printer, use /queue and /retry ID or /cancel ID.")
    if store.get("test_needs_reset") == "1":
        await hub.owner_say("A previous calibration test may have been interrupted. Power-cycle the printer and send /printerready to resume.")
    await asyncio.gather(hub.poll(), hub.worker())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="store_true", help="Validate and save token privately in credential store")
    parser.add_argument("--interval", type=int, default=PRINT_INTERVAL_SECONDS, help="Seconds between queue checks")
    args = parser.parse_args()
    if args.interval < 15:
        parser.error("Use an interval of at least 15 seconds.")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    store = Store(DATA_DIR / "queue.sqlite3")
    try:
        import keyring
        if args.setup:
            token = getpass.getpass("Paste BotFather token (hidden): ").strip()
            if not token:
                raise RuntimeError("No token entered.")
        else:
            token = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
            if not token:
                raise RuntimeError("Run python aj_notes_final.py --setup first.")
        asyncio.run(run(token, store, args.interval, args.setup))
    except KeyboardInterrupt:
        print("\nStopped. Waiting notes remain saved.")
    except Exception as exc:
        # Never echo token-bearing URLs or arbitrary credential errors.
        if isinstance(exc, (ApiError, RuntimeError)):
            print(str(exc))
        else:
            print("Setup/runtime error:", type(exc).__name__)
    finally:
        store.db.close()


if __name__ == "__main__":
    main()
