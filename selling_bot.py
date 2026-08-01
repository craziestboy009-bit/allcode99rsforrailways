"""
Premium Selling Bot — hardened build.

Content note: only upload media you own or are licensed to distribute.

Configuration comes from environment variables (never hardcode the token):

    BOT_TOKEN=8661796332:AAFargh298s-IvYF_qs-F_xupjIgnri2h30          # from @BotFather (rotate the old one!)
    OWNER_ID=6999434430              # your numeric Telegram id
    OWNER_USERNAME=OWNEROFBOTS      # without the @
    SUPPORT_WHATSAPP=48699524127     # digits only, optional
    DATABASE_NAME=database.db        # optional
"""

import asyncio
import io
import logging
import os
import random
import re
import sqlite3
import threading
import time
import urllib.parse
from contextlib import contextmanager

import qrcode
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# ======================================
# CONFIG  (bug 13: no secrets in source)
# ======================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "0") or 0)
OWNER_USERNAME = os.environ.get("OWNER_USERNAME", "").strip().lstrip("@")
SUPPORT_WHATSAPP = os.environ.get("SUPPORT_WHATSAPP", "").strip()
DATABASE_NAME = os.environ.get("DATABASE_NAME", "database.db")

SEND_DELAY = 1.1  # seconds between bulk sends (bug 8: flood control)
REVOKE_INTERVAL = 30  # seconds between auto-revoke sweeps
DEMO_TTL = 5 * 60  # demo videos self-delete after 5 minutes
SCREENSHOT_REMINDER = 2 * 60  # nudge the buyer if no screenshot after 2 minutes
BROADCAST_DELAY = 0.6  # seconds between broadcast sends



PRODUCT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
RESERVED_IDS = {
    "guide",
    "demo_videos",
    "private_videos",
    "selling_proof",
    "my_plan",
    "copy_upi",
    "verify",
}

# ======================================
# DATABASE  (bug 4: no shared cursor)
# ======================================
# Reentrant: some helpers read the DB while an outer db() block is still open;
# a plain Lock would deadlock the whole bot there.
_db_lock = threading.RLock()


@contextmanager
def db(commit: bool = False):
    """One short-lived connection per call, serialised by a lock."""
    with _db_lock:
        conn = sqlite3.connect(DATABASE_NAME, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            if commit:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_db():
    # persistent path (e.g. /var/lib/selling-bot/database.db on EC2) may not exist yet
    parent = os.path.dirname(os.path.abspath(DATABASE_NAME))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with db(commit=True) as conn:
        c = conn.cursor()
        c.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            " user_id INTEGER PRIMARY KEY,"
            " expiry INTEGER NOT NULL DEFAULT 0)"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS products ("
            " id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " price INTEGER NOT NULL, expiry_days INTEGER NOT NULL)"
        )
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        for table in ("private_videos", "demo_videos", "proofs", "guide_videos"):
            c.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, file_id TEXT NOT NULL)"
            )
        # bug 1 + 2: order state lives in the DB, one row per purchase attempt
        c.execute(
            "CREATE TABLE IF NOT EXISTS pending_orders ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " user_id INTEGER NOT NULL,"
            " product_id TEXT NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'awaiting_proof',"
            " created_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_user"
            " ON pending_orders (user_id, status)"
        )
        # reject reason shown in "My Order Status"
        ocols = {r[1] for r in c.execute("PRAGMA table_info(pending_orders)").fetchall()}
        if "reject_reason" not in ocols:
            c.execute("ALTER TABLE pending_orders ADD COLUMN reject_reason TEXT")

        # auto-revoke bookkeeping: 0 = active/never notified, 1 = revoked
        cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
        if "revoked" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN revoked INTEGER NOT NULL DEFAULT 0")
        # profile info so the owner can identify the buyer
        for col in ("username", "first_name", "phone"):
            if col not in cols:
                c.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_users_expiry ON users (expiry)")
        # delivered VIP videos are wiped from the buyer's chat when the plan ends
        c.execute(
            "CREATE TABLE IF NOT EXISTS delivered_media ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " user_id INTEGER NOT NULL,"
            " message_id INTEGER NOT NULL,"
            " delete_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_delivered_at ON delivered_media (delete_at)"
        )
        # legacy rows may hold NULL expiry (bug 6)
        c.execute("UPDATE users SET expiry = 0 WHERE expiry IS NULL")


        for key, value in {
            "upi": "yourupi@upi",
            "welcome_text": (
                "🔥 PREMIUM ACCESS STORE 🔥\n\n"
                "✅ Licensed Premium Library\n✅ Instant Delivery\n"
                "✅ Protected Content\n✅ Regular Updates\n\n👇 Choose Option Below"
            ),
            "welcome_photo": "",
        }.items():
            c.execute("INSERT OR IGNORE INTO settings VALUES (?, ?)", (key, value))


# ======================================
# HELPERS
# ======================================
def get_setting(key: str) -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row and row[0] is not None else ""


def set_setting(key: str, value: str) -> None:
    with db(commit=True) as conn:
        conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))


def get_expiry(user_id: int) -> int:
    with db() as conn:
        row = conn.execute("SELECT expiry FROM users WHERE user_id=?", (user_id,)).fetchone()
    if not row or row[0] is None:  # bug 6
        return 0
    return int(row[0])


def get_user_profile(user_id: int) -> str:
    """Full identity block for the owner: id, username, name, phone, plan status."""
    with db() as conn:
        row = conn.execute(
            "SELECT expiry, revoked, username, first_name, phone FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        orders = conn.execute(
            "SELECT COUNT(*) FROM pending_orders WHERE user_id=? AND status='approved'",
            (user_id,),
        ).fetchone()[0]
    if not row:
        return f"👤 User ID: {user_id}\n⚠️ Is user ka koi record nahi mila."
    expiry, revoked, username, name, phone = row
    expiry = int(expiry or 0)
    now = int(time.time())
    if expiry > now and not revoked:
        left = expiry - now
        plan = f"✅ Active ({left // 86400}d {(left % 86400) // 3600}h left)"
    elif expiry:
        plan = "⛔ Expired / Revoked"
    else:
        plan = "❌ No plan"
    return (
        f"👤 User ID: `{user_id}`\n"
        f"🔗 Username: {('@' + username) if username else '—'}\n"
        f"🧑 Name: {name or '—'}\n"
        f"📱 Phone: {phone or '—'}\n"
        f"💎 Plan: {plan}\n"
        f"🧾 Approved orders: {orders}\n"
        f"📅 Expiry: "
        + (time.strftime('%d %b %Y %H:%M', time.localtime(expiry)) if expiry else '—')
    )




def has_active_access(user_id: int) -> bool:
    """Single source of truth for delivery: access dies the second expiry passes."""
    with db() as conn:
        row = conn.execute(
            "SELECT expiry, revoked FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
    if not row:
        return False
    expiry = int(row[0] or 0)
    revoked = int(row[1] or 0)
    return revoked == 0 and expiry > int(time.time())




# ======================================
# PER-BUTTON AUDIO
# ======================================
AUDIO_SLOTS = {
    "start": "🏠 Start Menu",
    "demo_videos": "🎬 Demo Videos",
    "private_videos": "🔐 Private Videos",
    "selling_proof": "⭐ Selling Proof",
    "buy_guide": "📚 Buy Guide",
    "my_plan": "👤 My Plan",
    "buy": "💸 Buy / Payment Panel",
    "copy_upi": "💳 Copy UPI",
    "verify": "✅ Verify Payment",
    "my_orders": "🧾 My Order Status",
}



def audio_key(slot: str) -> str:
    return f"audio_{slot}"


async def send_slot_audio(context, chat_id: int, slot: str) -> None:
    """Sends the audio configured for this button, if the admin set one."""
    if slot not in AUDIO_SLOTS:
        return
    file_id = get_setting(audio_key(slot))
    if not file_id:
        return
    await safe_send(
        lambda: context.bot.send_audio(chat_id=chat_id, audio=file_id, caption=AUDIO_SLOTS[slot])
    )


def get_product(product_id: str):
    with db() as conn:
        return conn.execute(
            "SELECT id, name, price, expiry_days FROM products WHERE id=?", (product_id,)
        ).fetchone()


def file_ids(table: str):
    with db() as conn:
        rows = conn.execute(f"SELECT file_id FROM {table} ORDER BY id").fetchall()
    return [r[0] for r in rows if r[0]]


def is_admin(user_id: int) -> bool:
    return OWNER_ID != 0 and user_id == OWNER_ID


DIVIDER = "━━━━━━━ ⛓ ━━━━━━━"
BRAND = "👑 𝗩𝗜𝗣 𝗣𝗥𝗘𝗠𝗜𝗨𝗠 𝗛𝗨𝗕 👑"
BRAND_NAME = "VIP Premium Hub"  # plain text used in UPI deep links



def premium_banner() -> str:
    hype = random.choice(
        [
            "🔥🔥 𝗛𝗢𝗧 𝗟𝗜𝗠𝗜𝗧𝗘𝗗 𝗢𝗙𝗙𝗘𝗥 𝗔𝗖𝗧𝗜𝗩𝗘 🔥🔥",
            "⚡ 𝗜𝗡𝗦𝗧𝗔𝗡𝗧 𝗩𝗜𝗣 𝗗𝗘𝗟𝗜𝗩𝗘𝗥𝗬 𝗢𝗡 ⚡",
            "🛡 100% 𝗧𝗥𝗨𝗦𝗧𝗘𝗗 • 𝗔𝗨𝗧𝗢 𝗔𝗖𝗖𝗘𝗦𝗦 🛡",
            "💎 𝗡𝗘𝗪 𝗛𝗢𝗧 𝗖𝗢𝗟𝗟𝗘𝗖𝗧𝗜𝗢𝗡 𝗔𝗗𝗗𝗘𝗗 💎",
            "🌶 𝗔𝗔𝗝 𝗞𝗔 𝗛𝗢𝗧𝗧𝗘𝗦𝗧 𝗗𝗥𝗢𝗣 𝗟𝗜𝗩𝗘 🌶",
        ]
    )
    return f"{DIVIDER}\n{BRAND}\n{hype}\n{DIVIDER}"



def smart_reply(text: str):
    text = (text or "").lower()
    if "how to buy" in text:
        return "📚 Buy Karne Ka Full Guide Available 👇"
    if "price" in text:
        return "💸 Premium Plans Available Below 👇\n\n⚡ Instant Access After Approval"
    if "demo" in text:
        return "🎬 Demo Videos Available Below 👇"
    if "real" in text or "scam" in text:
        return "⭐ Fully Trusted Premium System 😎\n\n🛡 Selling Proofs Available"
    return None


async def safe_send(coro_factory, *, retries: int = 3):
    """Run a send call, honouring Telegram's RetryAfter (bug 8)."""
    for attempt in range(retries):
        try:
            return await coro_factory()
        except RetryAfter as exc:
            wait = float(getattr(exc, "retry_after", 1)) + 0.5
            logger.warning("Rate limited, sleeping %.1fs", wait)
            await asyncio.sleep(wait)
        except Forbidden:
            logger.warning("User blocked the bot; skipping send")
            return None
        except TelegramError as exc:
            logger.error("Send failed (attempt %s): %s", attempt + 1, exc)
            if attempt == retries - 1:
                return None
            await asyncio.sleep(1.5)
    return None


async def deliver_library(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int:
    """Flood-safe delivery of the private library. Returns sent count.

    Access is re-checked before every single send, so a subscription that
    expires mid-delivery stops the stream immediately.
    """
    if not has_active_access(chat_id):
        return 0
    ids = file_ids("private_videos")
    sent = 0
    for file_id in ids:
        if not has_active_access(chat_id):
            logger.info("Access expired mid-delivery for %s, stopping", chat_id)
            await safe_send(
                lambda: context.bot.send_message(
                    chat_id=chat_id, text="⛔ Your subscription just expired. Delivery stopped."
                )
            )
            break
        result = await safe_send(
            lambda fid=file_id: context.bot.send_video(
                chat_id=chat_id, video=fid, protect_content=True
            )
        )
        if result is not None:
            sent += 1
            track_delivered(chat_id, result.message_id)
        await asyncio.sleep(SEND_DELAY)
    return sent


def track_delivered(user_id: int, message_id: int) -> None:
    """Remembers a delivered VIP video so it can be wiped when the plan ends."""
    deadline = get_expiry(user_id)
    with db(commit=True) as conn:
        conn.execute(
            "INSERT INTO delivered_media (user_id, message_id, delete_at) VALUES (?, ?, ?)",
            (user_id, message_id, deadline),
        )


def refresh_delivered_deadline(user_id: int) -> None:
    """Renewal extends the wipe deadline of everything already delivered."""
    deadline = get_expiry(user_id)
    with db(commit=True) as conn:
        conn.execute(
            "UPDATE delivered_media SET delete_at=? WHERE user_id=?",
            (deadline, user_id),
        )


async def purge_expired_media_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deletes every delivered VIP video from the buyer's chat once the plan expires."""
    now = int(time.time())
    with db() as conn:
        rows = conn.execute(
            "SELECT id, user_id, message_id FROM delivered_media"
            " WHERE delete_at>0 AND delete_at<=?",
            (now,),
        ).fetchall()
    if not rows:
        return
    touched = set()
    for row_id, user_id, message_id in rows:
        try:
            await context.bot.delete_message(chat_id=user_id, message_id=message_id)
        except TelegramError as exc:
            logger.info("Could not delete %s for %s: %s", message_id, user_id, exc)
        with db(commit=True) as conn:
            conn.execute("DELETE FROM delivered_media WHERE id=?", (row_id,))
        touched.add(user_id)
        await asyncio.sleep(0.4)
    for user_id in touched:
        await safe_send(
            lambda uid=user_id: context.bot.send_message(
                chat_id=uid,
                text=(
                    "⏳ Aapka plan duration khatam ho gaya — saare VIP videos "
                    "chat se automatically delete kar diye gaye.\n\n"
                    "🔁 Dobara access ke liye /start dabao."
                ),
            )
        )



async def revoke_expired_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs on a short interval: flags every expired subscriber as revoked."""
    now = int(time.time())
    with db(commit=True) as conn:
        rows = conn.execute(
            "SELECT user_id FROM users WHERE revoked=0 AND expiry>0 AND expiry<=?", (now,)
        ).fetchall()
        if rows:
            conn.execute(
                "UPDATE users SET revoked=1 WHERE revoked=0 AND expiry>0 AND expiry<=?", (now,)
            )
    for (user_id,) in rows:
        logger.info("Auto-revoked access for %s", user_id)
        await safe_send(
            lambda uid=user_id: context.bot.send_message(
                chat_id=uid,
                text=(
                    "⛔ Your premium access has expired and was revoked automatically.\n\n"
                    "🔁 Renew from /start to restore instant delivery."
                ),
            )
        )
        await asyncio.sleep(SEND_DELAY)




# ======================================
# UPI DEEP LINK / REMINDER / BROADCAST
# ======================================
def build_upi_link(upi_id: str, amount: int, note: str) -> str:
    """upi://pay deep link with amount + order note pre-filled (no typing needed)."""
    params = urllib.parse.urlencode(
        {
            "pa": upi_id,
            "pn": (BRAND_NAME or "Premium Store"),
            "am": f"{int(amount)}.00",
            "cu": "INR",
            "tn": note,
        },
        quote_via=urllib.parse.quote,
    )
    return f"upi://pay?{params}"


async def send_payment_panel(context, chat_id: int, photo, caption: str, upi_link: str):
    """Always delivers the QR + VERIFY PAYMENT buttons, even if Telegram refuses
    the upi:// deep-link button or the QR photo itself fails to upload."""
    rest = [
        [InlineKeyboardButton("💸📋 𝗖𝗢𝗣𝗬 𝗨𝗣𝗜 𝗜𝗗 📋💸", callback_data="copy_upi")],
        [InlineKeyboardButton("✅🔥 𝗩𝗘𝗥𝗜𝗙𝗬 𝗣𝗔𝗬𝗠𝗘𝗡𝗧 🔥✅", callback_data="verify")],
    ]
    sent = None
    # 1) try QR photo + Pay Now deep-link button
    try:
        pay_row = [InlineKeyboardButton("⚡💸 𝗣𝗔𝗬 𝗡𝗢𝗪 (𝗚𝗣𝗮𝘆 / 𝗣𝗵𝗼𝗻𝗲𝗣𝗲) 💸⚡", url=upi_link)]
        sent = await context.bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=caption,
            reply_markup=InlineKeyboardMarkup([pay_row] + rest),
        )
        return sent
    except Exception as exc:  # bad url scheme, upload error, etc.
        logger.warning("Payment panel with Pay Now button failed (%s); retrying plain", exc)

    # 2) QR photo without the deep-link button
    if hasattr(photo, "seek"):
        try:
            photo.seek(0)
        except Exception:  # pragma: no cover
            pass
    sent = await safe_send(
        lambda: context.bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=caption,
            reply_markup=InlineKeyboardMarkup(rest),
        )
    )

    # 3) last resort: text panel, so VERIFY PAYMENT is never missing
    if sent is None:
        sent = await safe_send(
            lambda: context.bot.send_message(
                chat_id=chat_id, text=caption, reply_markup=InlineKeyboardMarkup(rest)
            )
        )

    await safe_send(
        lambda: context.bot.send_message(
            chat_id=chat_id,
            text=f"⚡ One-tap pay link:\n{upi_link}",
            disable_web_page_preview=True,
        )
    )
    return sent



async def screenshot_reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Nudges the buyer if the screenshot never arrived (order still awaiting proof)."""
    chat_id, order_id = context.job.data
    with db() as conn:
        row = conn.execute(
            "SELECT status FROM pending_orders WHERE id=?", (order_id,)
        ).fetchone()
    if not row or row[0] != "awaiting_proof":
        return
    await safe_send(
        lambda: context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"⏰ Payment kiya? Screenshot bhejo 📸\n\n"
                f"🧾 Order #{order_id} abhi bhi pending hai.\n"
                "📸 Payment ka screenshot yahin bhej do — admin approve karega aur "
                "VIP access instant ON ho jayega.\n\n"
                "❓ Problem ho to support button dabao."
            ),
        )
    )


def all_user_ids() -> list:
    with db() as conn:
        return [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]


async def broadcast(context, kind: str, payload: str) -> tuple:
    """Sends a text or audio broadcast to every known user. Returns (ok, failed)."""
    ok = failed = 0
    for uid in all_user_ids():
        if kind == "audio":
            result = await safe_send(
                lambda u=uid: context.bot.send_audio(
                    chat_id=u, audio=payload, caption="📣 Broadcast"
                )
            )
        else:
            result = await safe_send(
                lambda u=uid: context.bot.send_message(chat_id=u, text=payload)
            )
        if result is None:
            failed += 1
        else:
            ok += 1
        await asyncio.sleep(BROADCAST_DELAY)
    return ok, failed






# ======================================
# COMMANDS
# ======================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message  # bug 10
    if user is None or message is None:
        return
    user_id = user.id

    with db(commit=True) as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id, expiry) VALUES (?, 0)", (user_id,))
        conn.execute(
            "UPDATE users SET username=?, first_name=? WHERE user_id=?",
            (user.username or "", user.full_name or "", user_id),
        )

    with db() as conn:
        products = conn.execute(
            "SELECT id, name, price FROM products ORDER BY price"
        ).fetchall()

    keyboard = [
        [InlineKeyboardButton(f"🔥💎 {p[1]} — ₹{p[2]} 💎🔥", callback_data=f"buy:{p[0]}")]
        for p in products
    ]
    keyboard += [
        [InlineKeyboardButton("🌶🎬 𝗛𝗢𝗧 𝗗𝗘𝗠𝗢 𝗩𝗜𝗗𝗘𝗢𝗦 🎬🌶", callback_data="demo_videos")],
        [InlineKeyboardButton("⭐✅ 𝗟𝗜𝗩𝗘 𝗦𝗘𝗟𝗟𝗜𝗡𝗚 𝗣𝗥𝗢𝗢𝗙 ✅⭐", callback_data="selling_proof")],
        [InlineKeyboardButton("📚⚡ 𝗞𝗔𝗜𝗦𝗘 𝗞𝗛𝗔𝗥𝗜𝗗𝗘 ⚡📚", callback_data="buy_guide")],
    ]


    if OWNER_USERNAME:
        keyboard.append(
            [InlineKeyboardButton("📞💬 𝗧𝗘𝗟𝗘𝗚𝗥𝗔𝗠 𝗦𝗨𝗣𝗣𝗢𝗥𝗧", url=f"https://t.me/{OWNER_USERNAME}")]
        )
    if SUPPORT_WHATSAPP:
        keyboard.append(
            [InlineKeyboardButton("🟢💬 𝗪𝗛𝗔𝗧𝗦𝗔𝗣𝗣 𝗦𝗨𝗣𝗣𝗢𝗥𝗧", url=f"https://wa.me/{SUPPORT_WHATSAPP}")]
        )


    markup = InlineKeyboardMarkup(keyboard)
    await send_slot_audio(context, message.chat_id, "start")
    final_text = (
        f"{premium_banner()}\n\n{get_setting('welcome_text')}\n\n"
        f"{DIVIDER}\n"
        "🔥 𝗜𝗡𝗦𝗧𝗔𝗡𝗧 𝗗𝗘𝗟𝗜𝗩𝗘𝗥𝗬  •  🛡 𝗦𝗔𝗙𝗘 𝗣𝗔𝗬𝗠𝗘𝗡𝗧\n"
        "💎 𝗛𝗗 𝗤𝗨𝗔𝗟𝗜𝗧𝗬  •  ⚡ 24×7 𝗔𝗨𝗧𝗢 𝗕𝗢𝗧\n"
        f"{DIVIDER}\n"
        "👇 𝗡𝗘𝗘𝗖𝗛𝗘 𝗕𝗨𝗧𝗧𝗢𝗡 𝗗𝗔𝗕𝗔𝗢 👇"
    )

    photo = get_setting("welcome_photo")

    if photo:
        sent = await safe_send(
            lambda: context.bot.send_photo(
                chat_id=message.chat_id, photo=photo, caption=final_text, reply_markup=markup
            )
        )
        if sent is not None:
            return
    await safe_send(lambda: message.reply_text(final_text, reply_markup=markup))


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or not is_admin(user.id):
        return

    keyboard = [
        [
            InlineKeyboardButton("➕ Add Product", callback_data="admin_add"),
            InlineKeyboardButton("🗑 Delete Product", callback_data="admin_del"),
        ],
        [
            InlineKeyboardButton("💳 Change UPI", callback_data="admin_upi"),
            InlineKeyboardButton("🖼 Start Photo", callback_data="admin_start_photo"),
        ],
        [
            InlineKeyboardButton("📝 Start Text", callback_data="admin_start_text"),
            InlineKeyboardButton("🎵 Button Audio", callback_data="admin_audio"),
        ],
        [
            InlineKeyboardButton("🌶 Upload Demo", callback_data="demo_upload"),
            InlineKeyboardButton("🔐 Upload Private", callback_data="private_upload"),
        ],
        [
            InlineKeyboardButton("⭐ Upload Proof", callback_data="proof_upload"),
            InlineKeyboardButton("📚 Upload Guide", callback_data="guide_upload"),
        ],
        [
            InlineKeyboardButton("📣 Broadcast Text", callback_data="admin_bcast_text"),
            InlineKeyboardButton("🎙 Broadcast Audio", callback_data="admin_bcast_audio"),
        ],
        [InlineKeyboardButton("📊 𝗟𝗜𝗩𝗘 𝗦𝗧𝗔𝗧𝗦", callback_data="admin_stats")],

        [InlineKeyboardButton("✅ 𝗗𝗢𝗡𝗘 / 𝗘𝗫𝗜𝗧 𝗠𝗢𝗗𝗘", callback_data="admin_done")],
    ]
    await safe_send(
        lambda: message.reply_text(
            f"{DIVIDER}\n⚙️ 𝗣𝗥𝗘𝗠𝗜𝗨𝗠 𝗔𝗗𝗠𝗜𝗡 𝗖𝗢𝗡𝗧𝗥𝗢𝗟\n{DIVIDER}\n\n"
            "🛡 Upload modes stay ON until you press Done.",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    )



async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if message is None:
        return
    context.user_data.clear()
    await safe_send(lambda: message.reply_text("✅ Cleared current mode."))


# ======================================
# USER CALLBACKS
# ======================================
async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id
    chat_id = query.message.chat_id if query.message else user_id

    slot = "buy" if data.startswith("buy:") else data
    await send_slot_audio(context, chat_id, slot)

    if data == "copy_upi":
        await safe_send(
            lambda: context.bot.send_message(
                chat_id=chat_id,
                text=f"📲 UPI ID:\n\n`{get_setting('upi')}`\n\nTap karke copy kar lo ✅",
                parse_mode="Markdown",
            )
        )
        return

    if data == "demo_videos":
        await send_media_list(
            context,
            chat_id,
            "demo_videos",
            "video",
            "❌ No Demo Videos Available.",
            auto_delete=DEMO_TTL,
        )

        return

    if data == "selling_proof":
        await send_media_list(context, chat_id, "proofs", "photo", "❌ No Proof Added Yet.")
        return

    if data == "buy_guide":
        await send_media_list(context, chat_id, "guide_videos", "video", "❌ No Guide Video Available.")
        return

    if data == "private_videos":
        if not has_active_access(user_id):
            await safe_send(
                lambda: context.bot.send_message(
                    chat_id=chat_id, text="❌ Access Denied! Please subscribe or check your plan."
                )
            )
            return
        count = await deliver_library(context, chat_id)
        if count == 0:
            await safe_send(
                lambda: context.bot.send_message(chat_id=chat_id, text="❌ Library is empty right now.")
            )
        return

    if data == "my_plan":
        expiry = get_expiry(user_id)
        now = int(time.time())
        if expiry <= now:
            await safe_send(
                lambda: context.bot.send_message(chat_id=chat_id, text="❌ No Active Plan Found.")
            )
            return
        days = (expiry - now) // 86400
        hours = ((expiry - now) % 86400) // 3600
        await safe_send(
            lambda: context.bot.send_message(
                chat_id=chat_id,
                text=f"👤 Active Subscription\n\n⏳ Remaining: {days} days {hours} hours",
            )
        )
        return

    if data == "my_orders":
        with db() as conn:
            orders = conn.execute(
                "SELECT o.id, o.status, o.created_at, o.reject_reason,"
                " COALESCE(p.name, o.product_id)"
                " FROM pending_orders o LEFT JOIN products p ON p.id = o.product_id"
                " WHERE o.user_id=? ORDER BY o.id DESC LIMIT 5",
                (user_id,),
            ).fetchall()
        if not orders:
            await safe_send(
                lambda: context.bot.send_message(
                    chat_id=chat_id,
                    text="🧾 Koi order nahi mila.\n\n👉 /start dabake plan choose karo.",
                )
            )
            return
        labels = {
            "awaiting_proof": "📸 Screenshot ka intezaar",
            "pending_review": "🕒 Pending (admin review)",
            "approved": "✅ Approved",
            "rejected": "❌ Rejected",
            "cancelled": "🚫 Cancelled",
        }
        lines = [f"{DIVIDER}\n🧾 𝗠𝗬 𝗢𝗥𝗗𝗘𝗥 𝗦𝗧𝗔𝗧𝗨𝗦\n{DIVIDER}"]
        for oid, status, created, reason, pname in orders:
            when = time.strftime("%d %b %H:%M", time.localtime(int(created or 0)))
            lines.append(
                f"\n🆔 Order #{oid}\n💎 {pname}\n📅 {when}\n"
                f"📌 {labels.get(status, status)}"
            )
            if status == "rejected" and reason:
                lines.append(f"📝 Reason: {reason}")
        lines.append(f"\n{DIVIDER}\n❓ Help chahiye to support button dabao.")
        await safe_send(
            lambda: context.bot.send_message(chat_id=chat_id, text="\n".join(lines))
        )
        return

    if data.startswith("buy:"):  # bug 12: namespaced, so it can't shadow buy_guide
        product_id = data[4:]
        product = get_product(product_id)
        if not product:
            await safe_send(
                lambda: context.bot.send_message(chat_id=chat_id, text="❌ Product Not Found")
            )
            return

        _, name, amount, _days = product
        upi_id = get_setting("upi")

        # bug 1: order state persisted, not RAM
        with db(commit=True) as conn:
            conn.execute(
                "UPDATE pending_orders SET status='cancelled'"
                " WHERE user_id=? AND status='awaiting_proof'",
                (user_id,),
            )
            cursor = conn.execute(
                "INSERT INTO pending_orders (user_id, product_id, status, created_at)"
                " VALUES (?, ?, 'awaiting_proof', ?)",
                (user_id, product_id, int(time.time())),
            )
            order_id = cursor.lastrowid

        # amount + order note pre-filled, so the buyer types nothing
        upi_link = build_upi_link(upi_id, amount, f"Order {order_id} {name}")

        # bug 5: QR never touches disk (and a QR failure must not kill the panel)
        buffer = None
        try:
            buffer = io.BytesIO()
            qrcode.make(upi_link).save(buffer, format="PNG")
            buffer.seek(0)
        except Exception as exc:
            logger.error("QR generation failed: %s", exc)
            buffer = None


        await send_payment_panel(
            context,
            chat_id,
            buffer,
            (
                f"{DIVIDER}\n🔥 𝗣𝗥𝗘𝗠𝗜𝗨𝗠 𝗣𝗔𝗬𝗠𝗘𝗡𝗧 𝗣𝗔𝗡𝗘𝗟 🔥\n{DIVIDER}\n\n"
                f"🧾 Order  : #{order_id}\n💎 Product : {name}\n"
                f"💵 Amount : ₹{amount}\n📲 UPI ID  : {upi_id}\n\n"
                f"{DIVIDER}\n"
                "1️⃣ ⚡ 𝗣𝗔𝗬 𝗡𝗢𝗪 dabao — amount + order note auto-filled\n"
                "2️⃣ 📸 Payment ka screenshot yahin bhejo\n"
                "3️⃣ 🛡 Approve hote hi VIP access instant ON\n"
                f"{DIVIDER}"
            ),
            upi_link,
        )

        if context.job_queue is not None:
            context.job_queue.run_once(
                screenshot_reminder_job,
                SCREENSHOT_REMINDER,
                data=(chat_id, order_id),
                name=f"reminder:{order_id}",
            )



async def _delete_expired_media(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deletes temporary media from the user's chat and tells them it expired."""
    chat_id, message_ids = context.job.data
    for message_id in message_ids:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramError as exc:
            logger.warning("Could not delete message %s: %s", message_id, exc)
    await safe_send(
        lambda: context.bot.send_message(
            chat_id=chat_id,
            text="⏳ Demo Videos Expire Ho Gaye Hain!\n\n🔁 Dobara Dekhne Ke Liye /start Dabaye.",
        )
    )


async def send_media_list(
    context, chat_id: int, table: str, kind: str, empty_text: str, auto_delete: int = 0
):
    ids = file_ids(table)
    if not ids:
        await safe_send(lambda: context.bot.send_message(chat_id=chat_id, text=empty_text))
        return
    sender = context.bot.send_video if kind == "video" else context.bot.send_photo
    key = "video" if kind == "video" else "photo"
    sent_ids = []
    for file_id in ids:
        message = await safe_send(
            lambda fid=file_id: sender(chat_id=chat_id, protect_content=True, **{key: fid})
        )
        if message is not None:
            sent_ids.append(message.message_id)
        await asyncio.sleep(SEND_DELAY)

    if auto_delete and sent_ids:
        if context.job_queue is not None:
            notice = await safe_send(
                lambda: context.bot.send_message(
                    chat_id=chat_id,
                    text=f"⚠️ Ye Demo Videos {auto_delete // 60} Minute Baad Auto Delete Ho Jayenge.",
                )
            )
            if notice is not None:
                sent_ids.append(notice.message_id)
            context.job_queue.run_once(
                _delete_expired_media, auto_delete, data=(chat_id, tuple(sent_ids))
            )
        else:
            logger.warning("JobQueue unavailable; demo auto-delete skipped")



async def verify(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id if query.message else query.from_user.id
    await send_slot_audio(context, chat_id, "verify")
    await safe_send(
        lambda: context.bot.send_message(
            chat_id=chat_id, text="📸 Now please send the Payment Screenshot here:"
        )
    )


# ======================================
# APPROVE & REJECT  (bug 2 + 3)
# ======================================
async def admin_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(query.from_user.id):
        return

    try:
        action, order_raw = query.data.split(":", 1)
        order_id = int(order_raw)
    except (ValueError, AttributeError):
        await safe_send(lambda: query.message.reply_text("❌ Malformed decision payload."))
        return

    new_status = "approved" if action == "approve" else "rejected"

    # Atomic claim: the UPDATE only matches while the order is still pending,
    # so tapping Approve twice cannot grant access twice.
    with db(commit=True) as conn:
        row = conn.execute(
            "SELECT user_id, product_id, status FROM pending_orders WHERE id=?", (order_id,)
        ).fetchone()
        if not row:
            claimed = False
            target_user_id = product_id = None
        else:
            target_user_id, product_id, _status = row
            claimed = (
                conn.execute(
                    "UPDATE pending_orders SET status=? WHERE id=? AND status='pending_review'",
                    (new_status, order_id),
                ).rowcount
                == 1
            )

    if target_user_id is None:
        await safe_send(lambda: query.message.reply_text("❌ Order not found."))
        return
    if not claimed:
        await safe_send(lambda: query.message.reply_text("⚠️ This order was already handled."))
        return

    if new_status == "rejected":
        await safe_send(
            lambda: context.bot.send_message(
                chat_id=target_user_id,
                text=(
                    f"❌ Order #{order_id} reject ho gaya.\n\n"
                    "🧾 Details 'My Order Status' button me dekh sakte ho.\n"
                    "🔁 Sahi payment screenshot ke sath dobara try karo."
                ),
            )
        )
        context.user_data.clear()
        context.user_data["state"] = f"rejectreason:{order_id}"
        await safe_send(
            lambda: query.message.reply_text(
                f"❌ Order #{order_id} rejected.\n\n"
                "📝 Reject reason bhejo (user ko dikhega), ya `skip` likho.",
                parse_mode="Markdown",
            )
        )
        return


    product = get_product(product_id)
    if not product:
        await safe_send(lambda: query.message.reply_text("❌ Product no longer exists."))
        return
    days = int(product[3])

    # bug 3: renewals extend remaining time instead of resetting it
    now = int(time.time())
    base = max(now, get_expiry(target_user_id))
    new_expiry = base + days * 86400
    with db(commit=True) as conn:
        conn.execute(
            "INSERT INTO users (user_id, expiry, revoked) VALUES (?, ?, 0)"
            " ON CONFLICT(user_id) DO UPDATE SET expiry=excluded.expiry, revoked=0",
            (target_user_id, new_expiry),
        )


    await safe_send(
        lambda: context.bot.send_message(
            chat_id=target_user_id,
            text=(
                f"✅ Payment Approved!\n\n📦 {product[1]}\n"
                f"⏳ Access valid for {(new_expiry - now) // 86400} more days\n\n📥 Sending videos..."
            ),
        )
    )
    refresh_delivered_deadline(target_user_id)
    sent = await deliver_library(context, target_user_id)
    await safe_send(
        lambda: query.message.reply_text(
            f"✅ Order #{order_id} approved. {sent} video(s) delivered.\n\n"
            + get_user_profile(target_user_id),
            parse_mode="Markdown",
        )
    )



# ======================================
# ADMIN CALLBACKS
# ======================================
UPLOAD_MODES = {
    "private_upload": ("private_videos", "video", "🔐 Private"),
    "demo_upload": ("demo_videos", "video", "🎬 Demo"),
    "guide_upload": ("guide_videos", "video", "📚 Guide"),
    "proof_upload": ("proofs", "photo", "⭐ Proof"),
}


async def admin_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    if not is_admin(user_id):
        return

    data = query.data
    if data == "admin_done":
        context.user_data.clear()
        await safe_send(lambda: query.message.reply_text("✅ All modes cleared."))
        return

    if data == "admin_audio":
        rows = []
        for slot, label in AUDIO_SLOTS.items():
            has_audio = bool(get_setting(audio_key(slot)))
            mark = "✅" if has_audio else "➕"
            row = [InlineKeyboardButton(f"{mark} {label}", callback_data=f"audioset:{slot}")]
            if has_audio:
                row.append(InlineKeyboardButton("🗑", callback_data=f"audiodel:{slot}"))
            rows.append(row)
        rows.append([InlineKeyboardButton("🗑 Delete ALL Audio", callback_data="audiodel:__all__")])
        await safe_send(
            lambda: query.message.reply_text(
                "🎵 Choose a button, then send the audio/voice file for it.\n"
                "Send the word `remove` to delete that audio.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(rows),
            )
        )
        return

    if data.startswith("audiodel:"):
        slot = data.split(":", 1)[1]
        context.user_data.clear()
        if slot == "__all__":
            for key in AUDIO_SLOTS:
                set_setting(audio_key(key), "")
            await safe_send(lambda: query.message.reply_text("🗑 Sabhi button audio delete ho gaye."))
            return
        if slot not in AUDIO_SLOTS:
            await safe_send(lambda: query.message.reply_text("❌ Unknown button."))
            return
        if not get_setting(audio_key(slot)):
            await safe_send(
                lambda: query.message.reply_text(f"ℹ️ {AUDIO_SLOTS[slot]} ke liye koi audio set nahi hai.")
            )
            return
        set_setting(audio_key(slot), "")
        await safe_send(
            lambda: query.message.reply_text(f"🗑 Audio delete ho gaya: {AUDIO_SLOTS[slot]}")
        )
        return

    if data.startswith("audioset:"):
        slot = data.split(":", 1)[1]
        if slot not in AUDIO_SLOTS:
            await safe_send(lambda: query.message.reply_text("❌ Unknown button."))
            return
        context.user_data.clear()
        context.user_data["state"] = data
        await safe_send(
            lambda: query.message.reply_text(
                f"🎵 Send the audio/voice for {AUDIO_SLOTS[slot]} now.\n"
                "(Send `remove` to clear it, /cancel to abort.)",
                parse_mode="Markdown",
            )
        )
        return

    if data == "admin_stats":
        now = int(time.time())
        with db() as conn:
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            active = conn.execute(
                "SELECT COUNT(*) FROM users WHERE expiry > ? AND revoked=0", (now,)
            ).fetchone()[0]
            pending = conn.execute(
                "SELECT COUNT(*) FROM pending_orders WHERE status='pending_review'"
            ).fetchone()[0]
            approved = conn.execute(
                "SELECT COUNT(*) FROM pending_orders WHERE status='approved'"
            ).fetchone()[0]
        await safe_send(
            lambda: query.message.reply_text(
                f"📊 STATS\n\n👥 Users: {users}\n✅ Active subs: {active}\n"
                f"🕒 Awaiting review: {pending}\n💰 Approved orders: {approved}\n"
                f"🔐 Private: {len(file_ids('private_videos'))}\n"
                f"🎬 Demo: {len(file_ids('demo_videos'))}\n"
                f"⭐ Proofs: {len(file_ids('proofs'))}\n"
                f"📚 Guide: {len(file_ids('guide_videos'))}"
            )
        )
        return

    context.user_data.clear()  # only one mode at a time
    context.user_data["state"] = data

    prompts = {
        "admin_start_photo": "📸 Send Welcome Photo Now:",
        "admin_start_text": "📝 Send Welcome Text Now:",
        "admin_add": (
            "📝 Format: `id | name | price | days`\n"
            "Example: `p1 | Mega Pack | 299 | 30`\n"
            "id: letters, numbers, - or _ only"
        ),
        "admin_del": "🗑 Send the product id to delete:",
        "admin_upi": "💳 Send New UPI ID:",
        "admin_bcast_text": "📣 Broadcast message bhejo (sab users ko jayega). /cancel to abort.",
        "admin_bcast_audio": "🎙 Broadcast audio/voice bhejo (sab users ko jayega). /cancel to abort.",
    }

    if data in UPLOAD_MODES:
        label = UPLOAD_MODES[data][2]
        await safe_send(
            lambda: query.message.reply_text(
                f"📤 {label} upload mode ON.\nSend as many files as you like, then press Done (or /cancel)."
            )
        )
        return

    text = prompts.get(data, "Send value:")
    await safe_send(lambda: query.message.reply_text(text, parse_mode="Markdown"))


# ======================================
# MEDIA & TEXT
# ======================================
def save_file_id(table: str, file_id: str) -> None:
    with db(commit=True) as conn:
        conn.execute(f"INSERT INTO {table} (file_id) VALUES (?)", (file_id,))


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or not is_admin(user.id):
        return
    state = context.user_data.get("state")
    if state not in UPLOAD_MODES:
        return
    table, kind, label = UPLOAD_MODES[state]
    if kind != "video":
        return
    media = message.video or message.document
    if media is None:
        return
    save_file_id(table, media.file_id)  # bug 7: mode stays on
    await safe_send(lambda: message.reply_text(f"✅ {label} saved. Send more or press Done."))


async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin uploads the audio that plays with a specific button."""
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or not is_admin(user.id):
        return
    state = context.user_data.get("state") or ""
    if state == "admin_bcast_audio":
        media = message.audio or message.voice or message.document
        if media is None:
            return
        context.user_data.clear()
        await safe_send(lambda: message.reply_text("📣 Broadcast start ho gaya..."))
        ok, failed = await broadcast(context, "audio", media.file_id)
        await safe_send(
            lambda: message.reply_text(f"✅ Audio broadcast done.\n📤 Sent: {ok}\n⚠️ Failed: {failed}")
        )
        return
    if not state.startswith("audioset:"):
        return

    slot = state.split(":", 1)[1]
    if slot not in AUDIO_SLOTS:
        return
    media = message.audio or message.voice or message.document
    if media is None:
        return
    set_setting(audio_key(slot), media.file_id)
    context.user_data.clear()
    await safe_send(
        lambda: message.reply_text(f"✅ Audio set for {AUDIO_SLOTS[slot]}")
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or not message.photo:
        return
    user_id = user.id
    file_id = message.photo[-1].file_id

    if is_admin(user_id):
        state = context.user_data.get("state")
        if state == "admin_start_photo":
            set_setting("welcome_photo", file_id)
            context.user_data.clear()
            await safe_send(lambda: message.reply_text("✅ Welcome Photo Updated"))
            return
        if state == "proof_upload":
            save_file_id("proofs", file_id)
            await safe_send(lambda: message.reply_text("✅ Proof saved. Send more or press Done."))
            return

    # user payment screenshot -> attach to their open order
    with db(commit=True) as conn:
        row = conn.execute(
            "SELECT id, product_id FROM pending_orders"
            " WHERE user_id=? AND status='awaiting_proof'"
            " ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE pending_orders SET status='pending_review' WHERE id=?", (row[0],)
            )
    if not row:
        return

    order_id, product_id = row
    product = get_product(product_id)
    if not product:
        await safe_send(lambda: message.reply_text("❌ That product is no longer available."))
        return

    # remember who the buyer is, so the owner always gets full identity
    with db(commit=True) as conn:
        conn.execute(
            "UPDATE users SET username=?, first_name=? WHERE user_id=?",
            (user.username or "", user.full_name or "", user_id),
        )
    profile = get_user_profile(user_id)

    contact_row = []
    if user.username:
        contact_row.append(
            InlineKeyboardButton("💬 Contact User", url=f"https://t.me/{user.username}")
        )
    contact_row.append(
        InlineKeyboardButton("👤 User Details", callback_data=f"userinfo:{user_id}")
    )
    keyboard = [
        [
            InlineKeyboardButton("✅ Approve", callback_data=f"approve:{order_id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject:{order_id}"),
        ],
        contact_row,
    ]
    delivered = await safe_send(
        lambda: context.bot.send_photo(
            chat_id=OWNER_ID,
            photo=file_id,
            caption=(
                f"🔥 NEW PAYMENT REQUEST\n\n🧾 Order #{order_id}\n"
                f"{profile}\n"
                f"📦 Product: {product[1]}\n💵 Amount: ₹{product[2]}"
            ),
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    )

    if delivered is None:
        await safe_send(
            lambda: message.reply_text("⚠️ Could not reach the admin. Please contact support.")
        )
        return
    await safe_send(
        lambda: message.reply_text("✅ Screenshot Sent To Admin. Waiting for approval...")
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or not message.text:
        return
    user_id = user.id
    text = message.text.strip()
    state = context.user_data.get("state")

    # owner shortcut: "id 123456789" or a bare user id -> full user details
    if is_admin(user_id) and not state:
        lookup = text[3:].strip() if text.lower().startswith("id ") else text
        if lookup.isdigit() and len(lookup) >= 5:
            await safe_send(
                lambda: message.reply_text(get_user_profile(int(lookup)), parse_mode="Markdown")
            )
            return

    # bug 11: admin input is never treated as a customer question
    if is_admin(user_id) and state:

        if state.startswith("rejectreason:"):
            order_id = int(state.split(":", 1)[1])
            context.user_data.clear()
            if text.lower() == "skip":
                await safe_send(lambda: message.reply_text("ℹ️ Reason skip kiya."))
                return
            with db(commit=True) as conn:
                row = conn.execute(
                    "SELECT user_id FROM pending_orders WHERE id=?", (order_id,)
                ).fetchone()
                conn.execute(
                    "UPDATE pending_orders SET reject_reason=? WHERE id=?", (text, order_id)
                )
            if row:
                await safe_send(
                    lambda: context.bot.send_message(
                        chat_id=row[0],
                        text=f"❌ Order #{order_id} reject reason:\n\n📝 {text}",
                    )
                )
            await safe_send(lambda: message.reply_text("✅ Reason saved & user ko bhej diya."))
            return

        if state == "admin_bcast_text":
            context.user_data.clear()
            await safe_send(lambda: message.reply_text("📣 Broadcast start ho gaya..."))
            ok, failed = await broadcast(context, "text", text)
            await safe_send(
                lambda: message.reply_text(f"✅ Broadcast done.\n📤 Sent: {ok}\n⚠️ Failed: {failed}")
            )
            return

        if state == "admin_bcast_audio":
            await safe_send(lambda: message.reply_text("🎙 Audio/voice file bhejo, ya /cancel."))
            return


        if state.startswith("audioset:"):
            slot = state.split(":", 1)[1]
            if text.lower() == "remove" and slot in AUDIO_SLOTS:
                set_setting(audio_key(slot), "")
                context.user_data.clear()
                await safe_send(
                    lambda: message.reply_text(f"🗑 Audio removed for {AUDIO_SLOTS[slot]}")
                )
            else:
                await safe_send(
                    lambda: message.reply_text("🎵 Send an audio/voice file, or `remove`.", parse_mode="Markdown")
                )
            return

        if state == "admin_start_text":
            set_setting("welcome_text", text)
            context.user_data.clear()
            await safe_send(lambda: message.reply_text("✅ Welcome Text Updated"))
            return

        if state == "admin_upi":
            if "@" not in text or len(text) < 5:
                await safe_send(lambda: message.reply_text("❌ That doesn't look like a UPI ID."))
                return
            set_setting("upi", text)
            context.user_data.clear()
            await safe_send(lambda: message.reply_text("✅ UPI ID Updated"))
            return

        if state == "admin_del":
            with db(commit=True) as conn:
                deleted = conn.execute("DELETE FROM products WHERE id=?", (text,)).rowcount
            context.user_data.clear()
            await safe_send(
                lambda: message.reply_text(
                    "✅ Product deleted" if deleted else "❌ No product with that id"
                )
            )
            return

        if state == "admin_add":
            parts = text.split("|", 3)
            if len(parts) != 4:
                await safe_send(
                    lambda: message.reply_text("❌ Format Error!\nUse: `id | name | price | days`", parse_mode="Markdown")
                )
                return
            product_id, name, price_raw, days_raw = (p.strip() for p in parts)
            if not PRODUCT_ID_RE.match(product_id) or product_id in RESERVED_IDS:
                await safe_send(
                    lambda: message.reply_text(
                        "❌ Invalid id. Use 1-32 chars of letters/numbers/-/_ and avoid reserved words."
                    )
                )
                return
            if not name:
                await safe_send(lambda: message.reply_text("❌ Name cannot be empty."))
                return
            try:
                price = int(price_raw)
                days = int(days_raw)
            except ValueError:
                await safe_send(lambda: message.reply_text("❌ Price and days must be whole numbers."))
                return
            if price <= 0 or days <= 0:
                await safe_send(lambda: message.reply_text("❌ Price and days must be greater than 0."))
                return
            with db(commit=True) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO products VALUES (?, ?, ?, ?)",
                    (product_id, name, price, days),
                )
            context.user_data.clear()
            await safe_send(lambda: message.reply_text(f"✅ Saved: {name} — ₹{price} / {days} days"))
            return
        return

    reply = smart_reply(text)
    if reply:
        await safe_send(lambda: message.reply_text(reply))


# ======================================
# ERROR HANDLER  (bug 9)
# ======================================
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.exception("Unhandled error: %s", context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Something went wrong. Please try again in a moment."
            )
        except TelegramError:
            pass


# ======================================
# OWNER: USER LOOKUP
# ======================================
async def user_info_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(query.from_user.id):
        return
    target = int(query.data.split(":", 1)[1])
    await safe_send(
        lambda: query.message.reply_text(get_user_profile(target), parse_mode="Markdown")
    )


async def user_lookup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/user <user_id> — owner gets the full details of any user."""
    message = update.effective_message
    if message is None or not is_admin(update.effective_user.id):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await safe_send(lambda: message.reply_text("ℹ️ Use: /user 123456789"))
        return
    target = int(context.args[0])
    await safe_send(
        lambda: message.reply_text(get_user_profile(target), parse_mode="Markdown")
    )


async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Stores a phone number when the buyer shares their contact."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or message.contact is None:
        return
    phone = message.contact.phone_number
    with db(commit=True) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, expiry) VALUES (?, 0)", (user.id,)
        )
        conn.execute("UPDATE users SET phone=? WHERE user_id=?", (phone, user.id))
    await safe_send(lambda: message.reply_text("✅ Number save ho gaya. Dhanyavaad!"))



# ======================================
# MAIN
# ======================================
def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable is required (rotate the leaked token!).")
    if OWNER_ID == 0:
        raise SystemExit("OWNER_ID environment variable is required.")

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("user", user_lookup_command))

    app.add_handler(
        CallbackQueryHandler(
            buttons,
            pattern=r"^(buy:|demo_videos$|private_videos$|selling_proof$|buy_guide$|my_plan$|my_orders$|copy_upi$)",
        )
    )
    app.add_handler(CallbackQueryHandler(verify, pattern=r"^verify$"))
    app.add_handler(CallbackQueryHandler(user_info_button, pattern=r"^userinfo:\d+$"))
    app.add_handler(CallbackQueryHandler(admin_decision, pattern=r"^(approve|reject):\d+$"))
    app.add_handler(
        CallbackQueryHandler(
            admin_buttons,
            pattern=r"^(admin_add|admin_del|admin_upi|admin_stats|admin_done|"
            r"admin_bcast_text|admin_bcast_audio|"

            r"demo_upload|private_upload|proof_upload|guide_upload|"
            r"admin_start_photo|admin_start_text|admin_audio|audioset:[a-z_]+|audiodel:(__all__|[a-z_]+))$",
        )
    )

    app.add_handler(
        MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.AUDIO, handle_audio)
    )
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.CONTACT, handle_contact))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)

    # auto-revoke sweep (needs python-telegram-bot[job-queue])
    if app.job_queue is not None:
        app.job_queue.run_repeating(revoke_expired_job, interval=REVOKE_INTERVAL, first=5)
        app.job_queue.run_repeating(purge_expired_media_job, interval=REVOKE_INTERVAL, first=15)
    else:
        logger.warning(
            "JobQueue unavailable; install python-telegram-bot[job-queue] for auto-revoke "
            "notifications (access checks still block expired users)."
        )

    logger.info("--- PREMIUM SELLING BOT STARTED ---")
    app.run_polling(allowed_updates=Update.ALL_TYPES)



if __name__ == "__main__":
    main()
