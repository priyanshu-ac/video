"""
Telegram Shop Bot  |  aiogram 3  |  MinorUPI (API polling, NO webhook) + Manual UTR payments
Single file, no .env.

Install :  pip install -U aiogram aiohttp qrcode pillow
Run     :  python main.py
Setup   :  1) BOT_TOKEN and OWNER_IDS neeche bharo
           2) bot me "🛠 Admin Panel" -> payment settings -> mode / keys set karo
"""
import asyncio
import base64
import html
import logging
import math
import re
import sqlite3
import time
import uuid
from urllib.parse import quote

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile, CallbackQuery, ChatAdministratorRights, ChatJoinRequest, InlineKeyboardButton,
    InlineKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat, LabeledPrice, Message, PreCheckoutQuery, ReplyKeyboardMarkup,
)

# ============================ CONFIG ============================
BOT_TOKEN = "9050921094:AAEwBnRzomwDV-Ph8ZXfB8RvwG-TOsp7KtQ"
OWNER_IDS = [7406941871]          # owner(s): sab permission + admins add/edit/remove sirf inhe
DB_PATH = "bot.db"
ORDER_EXPIRY_MIN = 10            # UPI order expiry (minutes)
POLL_EVERY = 5                   # payment status check interval (seconds)
INVITE_TTL = 86400               # private-group invite link validity (seconds)

DEFAULTS = {
    "base_url": "https://minorupi.onrender.com",
    "api_key": "",
    "status_path": "/api/v1/orders/{order_id}",   # order status endpoint (admin se change ho sakta hai)
    "pay_mode": "auto",                            # auto = MinorUPI API | manual = UTR + screenshot
    "manual_upi": "",                              # manual mode: apni UPI ID
    "manual_name": "",                             # manual mode: payee name
    "manual_qr": "",                               # manual mode: uploaded QR image (file_id)
    "support_link": "",
    "qr_support": "1",                             # support button under payment page (1 = on)
    "protect": "1",                                # no save / no forward for delivered content (1 = on)
    "referral_bonus": "10",
    "preview_ttl": "600",                          # preview 10 min baad delete
}
# ================================================================

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("shopbot")
bot: Bot = None  # type: ignore

# ------------------------- small caps -------------------------
_SC = dict(zip("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ"))
# code / pre / link labels / tags / urls stay untouched
_KEEP = re.compile(r"(<code>.*?</code>|<pre>.*?</pre>|<a\s[^>]*>.*?</a>|<[^>]+>|https?://\S+|upi://\S+|&\w+;)", re.S)


def sc(text) -> str:
    out = []
    for part in _KEEP.split(str(text)):
        if not part:
            continue
        out.append(part if _KEEP.fullmatch(part) else "".join(_SC.get(ch.lower(), ch) for ch in part))
    return "".join(out)


def esc(s) -> str:
    return html.escape(str(s))


def inr(x) -> str:
    return "₹" + f"{float(x):.2f}".rstrip("0").rstrip(".")


# ---------------------------- database ----------------------------
db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
db.row_factory = sqlite3.Row


def ex(sql, args=()):
    return db.execute(sql, args)


def q(sql, args=(), one=False):
    rows = db.execute(sql, args).fetchall()
    if one:
        return rows[0] if rows else None
    return rows


def init_db():
    ex("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, username TEXT,
          balance REAL DEFAULT 0, referred_by INTEGER, refs INTEGER DEFAULT 0, joined INTEGER)""")
    ex("""CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price REAL,
          stars INTEGER DEFAULT 0, description TEXT DEFAULT '', active INTEGER DEFAULT 1,
          mrp REAL DEFAULT 0, group_id INTEGER DEFAULT 0)""")
    for col, ddl in (("mrp", "REAL DEFAULT 0"), ("group_id", "INTEGER DEFAULT 0")):   # upgrade old db
        try:
            ex(f"ALTER TABLE products ADD COLUMN {col} {ddl}")
        except sqlite3.OperationalError:
            pass
    ex("""CREATE TABLE IF NOT EXISTS media(id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER,
          role TEXT, kind TEXT, data TEXT, caption TEXT DEFAULT '')""")
    ex("""CREATE TABLE IF NOT EXISTS purchases(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
          product_id INTEGER, price REAL, method TEXT, ref TEXT UNIQUE, ts INTEGER)""")
    ex("""CREATE TABLE IF NOT EXISTS coupons(id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE,
          percent INTEGER, max_uses INTEGER DEFAULT 0, used INTEGER DEFAULT 0, active INTEGER DEFAULT 1)""")
    ex("""CREATE TABLE IF NOT EXISTS payments(order_id TEXT PRIMARY KEY, user_id INTEGER, kind TEXT,
          product_id INTEGER, coupon_id INTEGER, amount REAL, status TEXT, chat_id INTEGER,
          msg_id INTEGER, expires REAL)""")
    ex("""CREATE TABLE IF NOT EXISTS manual_payments(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
          kind TEXT, product_id INTEGER, coupon_id INTEGER, amount REAL, utr TEXT, photo TEXT,
          status TEXT, chat_id INTEGER, ts INTEGER, reviewer INTEGER)""")
    ex("CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY, name TEXT, perms TEXT, added INTEGER)")
    ex("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)")
    ex("CREATE TABLE IF NOT EXISTS del_queue(chat_id INTEGER, message_id INTEGER, at REAL)")


def get_s(k):
    r = q("SELECT v FROM settings WHERE k=?", (k,), one=True)
    return r["v"] if r else DEFAULTS.get(k, "")


def set_s(k, v):
    ex("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def prod(pid):
    return q("SELECT * FROM products WHERE id=?", (pid,), one=True)


def balance_of(uid):
    r = q("SELECT balance FROM users WHERE id=?", (uid,), one=True)
    return r["balance"] if r else 0


def ensure_user(u) -> bool:
    if q("SELECT 1 FROM users WHERE id=?", (u.id,), one=True):
        ex("UPDATE users SET name=?, username=? WHERE id=?", (u.full_name, u.username, u.id))
        return False
    ex("INSERT INTO users(id,name,username,joined) VALUES(?,?,?,?)",
       (u.id, u.full_name, u.username, int(time.time())))
    return True


# ---------------------------- admins & permissions ----------------------------
PERMS = {"products": "📦 products", "users": "👥 users", "coupons": "🎟 coupons",
         "payments": "🧾 manual payments", "settings": "⚙️ settings & api", "broadcast": "📢 broadcast"}
DEFAULT_PERMS = "products,users,coupons,payments,broadcast"


def is_owner(uid) -> bool:
    return uid in OWNER_IDS


def is_admin(uid) -> bool:
    return is_owner(uid) or q("SELECT 1 FROM admins WHERE id=?", (uid,), one=True) is not None


def has(uid, perm) -> bool:
    if is_owner(uid):
        return True
    r = q("SELECT perms FROM admins WHERE id=?", (uid,), one=True)
    return bool(r) and perm in (r["perms"] or "").split(",")


def all_admin_ids():
    return set(OWNER_IDS) | {r["id"] for r in q("SELECT id FROM admins")}


def perm_for(data: str):
    p = data.split(":")[0]
    if p in ("x_users", "x_export"):
        return "users"
    if p in ("x_coupons", "x_cnew", "x_cdel"):
        return "coupons"
    if p in ("x_pnew", "x_prods", "x_pv", "x_ptog", "x_pclr", "x_pm", "x_pe", "x_skip", "x_done"):
        return "products"
    if p in ("x_mpend", "x_ma", "x_mv"):
        return "payments"
    if p in ("x_pay", "x_settings", "x_set", "x_tog"):
        return "settings"
    if p == "x_bc":
        return "broadcast"
    if p.startswith("x_adm"):
        return "owner"
    return None      # x_menu / x_cancel -> any admin


# ---------------------------- ui helpers ----------------------------
def B(text, cb=None, style=None, url=None):
    kw = {"text": sc(text)}
    if cb:
        kw["callback_data"] = cb
    if url:
        kw["url"] = url
    if style:                      # primary = blue, success = green, danger = red
        kw["style"] = style
    return InlineKeyboardButton(**kw)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


T = {k: sc(v) for k, v in {
    "prod": "📦 Products", "buys": "🛒 My Purchases", "wal": "👛 Wallet",
    "ref": "🎁 Refer & Earn", "prof": "👤 My Profile", "sup": "🆘 Support",
    "admin": "🛠 Admin Panel"}.items()}


def main_kb(uid=0):
    def K(k, st):
        return KeyboardButton(text=T[k], style=st)
    rows = [[K("prod", "primary"), K("buys", "primary")],
            [K("wal", "success"), K("ref", "success")],
            [K("prof", "primary"), K("sup", "danger")]]
    if is_admin(uid):
        rows.append([K("admin", "danger")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def support_row():
    """Support button for payment pages (admin can switch it on/off)."""
    link = get_s("support_link")
    if link and get_s("qr_support") == "1":
        return [B("🆘 support", url=link, style="danger")]
    return None


def prot() -> bool:
    return get_s("protect") == "1"


async def show(ev, text, markup=None):
    text = sc(text)
    if isinstance(ev, CallbackQuery):
        try:
            await ev.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
            await ev.message.answer(text, reply_markup=markup)
    else:
        await ev.answer(text, reply_markup=markup)


async def say(chat_id, text, markup=None, protect=False):
    try:
        return await bot.send_message(chat_id, sc(text), reply_markup=markup,
                                      protect_content=True if protect else None)
    except Exception as e:
        log.warning("send fail %s: %s", chat_id, e)


async def send_item(chat_id, r):
    """Media/links are sent RAW (no small-caps) and protected (no save / forward)."""
    k, d, cap = r["kind"], r["data"], (r["caption"] or None)
    pc = True if prot() else None
    try:
        if k == "photo":
            return await bot.send_photo(chat_id, d, caption=cap, parse_mode=None, protect_content=pc)
        if k == "video":
            return await bot.send_video(chat_id, d, caption=cap, parse_mode=None, protect_content=pc)
        if k == "document":
            return await bot.send_document(chat_id, d, caption=cap, parse_mode=None, protect_content=pc)
        return await bot.send_message(chat_id, d, parse_mode=None, protect_content=pc)
    except Exception as e:
        log.warning("item send fail: %s", e)


# ---------------------------- MinorUPI gateway ----------------------------
async def gw(method, path, **kw):
    base = get_s("base_url").rstrip("/")
    headers = {"Authorization": f"Bearer {get_s('api_key')}"}
    timeout = aiohttp.ClientTimeout(total=60)   # render free tier cold start
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.request(method, base + path, headers=headers, **kw) as r:
            try:
                return await r.json(content_type=None)
            except Exception:
                return {"success": False, "error": (await r.text())[:200]}


async def create_order(amount, note):
    if not get_s("api_key"):
        return None, "api key not set (admin panel)"
    try:
        res = await gw("POST", "/api/v1/orders",
                       json={"amount": round(float(amount), 2), "expiry_minutes": ORDER_EXPIRY_MIN, "note": note})
    except Exception as e:
        return None, str(e)
    if isinstance(res, dict) and res.get("success") and isinstance(res.get("data"), dict):
        return res["data"], ""
    return None, str((res or {}).get("error") or (res or {}).get("message") or res)


_tasks = set()


def start_watch(oid):
    t = asyncio.create_task(watch_payment(oid))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def watch_payment(oid):
    while True:
        await asyncio.sleep(POLL_EVERY)
        try:
            st = await check_order(oid)
        except Exception as e:
            log.warning("watch error %s: %s", oid, e)
            continue
        if st != "pending":
            return


async def check_order(oid) -> str:
    p = q("SELECT * FROM payments WHERE order_id=?", (oid,), one=True)
    if not p:
        return "none"
    if p["status"] != "pending":
        return p["status"]
    st = ""
    try:
        res = await gw("GET", get_s("status_path").format(order_id=oid))
        d = res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else res
        st = str(d.get("status", "")).lower() if isinstance(d, dict) else ""
    except Exception as e:
        log.warning("status check fail %s: %s", oid, e)
    if st == "paid":                       # fulfil ONLY on strict "paid"
        await on_paid(oid)
        return "paid"
    if st in ("expired", "cancelled", "failed") or time.time() > p["expires"] + 90:
        final = st or "expired"
        if ex("UPDATE payments SET status=? WHERE order_id=? AND status='pending'", (final, oid)).rowcount:
            await drop_msg(p)
            rows = [[B("🔄 create new payment", f"rp:{oid}", "success")]]
            sr = support_row()
            if sr:
                rows.append(sr)
            await say(p["chat_id"], f"⌛ <b>payment {final}</b>\n\nno worries — tap below to create a fresh payment.",
                      kb(*rows))
        return final
    return "pending"


async def drop_msg(p):
    if p["msg_id"]:
        try:
            await bot.delete_message(p["chat_id"], p["msg_id"])
        except Exception:
            pass


async def on_paid(oid):
    # idempotent: only the first caller flips pending -> paid
    if not ex("UPDATE payments SET status='paid' WHERE order_id=? AND status='pending'", (oid,)).rowcount:
        return
    p = q("SELECT * FROM payments WHERE order_id=?", (oid,), one=True)
    await drop_msg(p)
    if p["kind"] == "wallet":
        ex("UPDATE users SET balance=balance+? WHERE id=?", (p["amount"], p["user_id"]))
        await say(p["chat_id"], f"✅ <b>payment received!</b>\n👛 {inr(p['amount'])} added to wallet.\n"
                                f"balance: {inr(balance_of(p['user_id']))}")
    else:
        await fulfil(p["user_id"], p["chat_id"], p["product_id"], p["amount"], "upi",
                     p["coupon_id"], ref="upi-" + oid)


async def start_upi(uid, chat_id, amount, kind, pid=0, cid=0, note=""):
    wait = await bot.send_message(chat_id, sc("⏳ please wait, creating your payment..."))

    async def clear_wait():
        try:
            await wait.delete()
        except Exception:
            pass

    d, err = await create_order(amount, note)
    if not d:
        await clear_wait()
        await say(chat_id, f"❌ payment gateway error.\n<code>{esc(err)[:200]}</code>\ntry again later or contact support.",
                  kb(support_row()) if support_row() else None)
        return
    oid = str(d["order_id"])
    payable = float(d.get("payable_amount", amount))
    caption = (f"💳 <b>upi payment</b>\n\n💰 pay exactly: <b>{inr(payable)}</b>\n"
               f"⏳ valid for {ORDER_EXPIRY_MIN} minutes\n\n"
               "scan the qr or tap the button below. after paying, it confirms automatically ✅")
    rows = []
    if d.get("payment_url"):
        rows.append([B("📲 pay with any app • scan qr", url=d["payment_url"], style="success")])
    rows.append([B("🔄 check status", f"chk:{oid}", "primary")])
    sr = support_row()
    if sr:
        rows.append(sr)
    markup = kb(*rows)

    photo = None
    if d.get("upi_link"):                       # our own styled QR (falls back to gateway QR on any error)
        try:
            photo = await asyncio.to_thread(make_qr_card, d["upi_link"], payable)
        except Exception as e:
            log.warning("styled qr failed, using gateway qr: %s", e)
    if not photo and d.get("qr_base64"):
        try:
            photo = base64.b64decode(d["qr_base64"].split(",", 1)[-1])
        except Exception:
            photo = None
    msg = None
    if photo:
        try:
            msg = await bot.send_photo(chat_id, BufferedInputFile(photo, "pay.png"),
                                       caption=sc(caption), reply_markup=markup)
        except Exception as e:
            log.warning("qr send fail: %s", e)
    if not msg:
        msg = await bot.send_message(chat_id, sc(caption), reply_markup=markup)
    await clear_wait()
    ex("INSERT OR REPLACE INTO payments VALUES(?,?,?,?,?,?,?,?,?,?)",
       (oid, uid, kind, pid, cid, float(amount), "pending", chat_id, msg.message_id,
        time.time() + ORDER_EXPIRY_MIN * 60))
    start_watch(oid)


# ---------------------------- aesthetic qr card ----------------------------
def _mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _font(size):
    from PIL import ImageFont
    for name in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf", "LiberationSans-Bold.ttf",
                 "Roboto-Bold.ttf", "/system/fonts/Roboto-Bold.ttf", "/system/fonts/DroidSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size), True
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size), False
    except TypeError:
        return ImageFont.load_default(), False


def render_qr_card(matrix, amount: float, sub: str = "Confirms automatically after payment") -> bytes:
    """Draws a styled payment card (gradient bg, rounded-dot QR). Returns PNG bytes."""
    import io
    from PIL import Image, ImageDraw, ImageFilter

    n = len(matrix)
    cell, quiet, M = 28, 3, 80                      # drawn at 2x, downscaled at the end
    P = (n + 2 * quiet) * cell                      # white panel size
    W = P + 2 * M
    px, py = M, 340
    H = py + P + 210
    C1, C2 = (49, 46, 129), (157, 23, 77)           # deep indigo -> deep rose (dark = scannable)

    bg = Image.new("RGB", (W, H))
    bd = ImageDraw.Draw(bg)
    for y in range(H):
        bd.line([(0, y), (W, y)], fill=_mix((18, 14, 46), (96, 32, 140), y / (H - 1)))
    bg = bg.convert("RGBA")
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    od.ellipse([-260, -260, 520, 520], fill=(255, 255, 255, 16))
    od.ellipse([W - 560, H - 520, W + 260, H + 300], fill=(255, 255, 255, 14))
    bg = Image.alpha_composite(bg, ov)

    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle([px, py + 16, px + P, py + P + 16], radius=80, fill=(0, 0, 0, 120))
    bg = Image.alpha_composite(bg, sh.filter(ImageFilter.GaussianBlur(22)))
    d = ImageDraw.Draw(bg)
    d.rounded_rectangle([px, py, px + P, py + P], radius=80, fill=(255, 255, 255))

    qx, qy = px + quiet * cell, py + quiet * cell

    def in_finder(r, c):
        return (r < 7 and c < 7) or (r < 7 and c >= n - 7) or (r >= n - 7 and c < 7)

    for r in range(n):
        for c in range(n):
            if matrix[r][c] and not in_finder(r, c):
                x, y = qx + c * cell, qy + r * cell
                d.rounded_rectangle([x + 1, y + 1, x + cell - 1, y + cell - 1],
                                    radius=int(cell * 0.38), fill=_mix(C1, C2, (r + c) / (2 * n)))

    def finder(r0, c0):
        x, y = qx + c0 * cell, qy + r0 * cell
        col = _mix(C1, C2, (r0 + c0) / (2 * n))
        d.rounded_rectangle([x, y, x + 7 * cell, y + 7 * cell], radius=int(2.3 * cell), fill=col)
        d.rounded_rectangle([x + cell, y + cell, x + 6 * cell, y + 6 * cell], radius=int(1.6 * cell), fill=(255, 255, 255))
        d.rounded_rectangle([x + 2 * cell, y + 2 * cell, x + 5 * cell, y + 5 * cell], radius=int(1.2 * cell), fill=col)

    finder(0, 0)
    finder(0, n - 7)
    finder(n - 7, 0)

    def center_text(text, cy, font, fill, cx=W // 2):
        b = d.textbbox((0, 0), text, font=font)
        d.text((cx - (b[2] - b[0]) / 2 - b[0], cy - (b[3] - b[1]) / 2 - b[1]), text, font=font, fill=fill)

    f_title, _ = _font(58)
    f_amt, ttf = _font(100)
    f_sub, _ = _font(44)
    f_small, _ = _font(36)

    center_text("SCAN  &  PAY", 90, f_title, (235, 228, 255))
    amt = (f"₹{amount:,.2f}" if ttf else f"INR {amount:,.2f}")
    tb = d.textbbox((0, 0), amt, font=f_amt)
    tw = tb[2] - tb[0]
    d.rounded_rectangle([W // 2 - tw // 2 - 80, 150, W // 2 + tw // 2 + 80, 290], radius=70, fill=(255, 255, 255))
    center_text(amt, 220, f_amt, C1)

    pb = py + P
    center_text("Pay with any app  •  Scan QR", pb + 80, f_sub, (255, 255, 255))
    center_text(sub, pb + 145, f_small, (205, 195, 240))

    out = bg.convert("RGB").resize((W // 2, H // 2), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


def make_qr_card(data: str, amount: float, sub: str = "Confirms automatically after payment") -> bytes:
    import qrcode
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=0, box_size=1)
    qr.add_data(data)
    qr.make(fit=True)
    return render_qr_card(qr.get_matrix(), amount, sub)


# ---------------------------- purchase logic ----------------------------
def calc(p, cid):
    pct = 0
    if cid:
        c = q("SELECT percent FROM coupons WHERE id=?", (cid,), one=True)
        pct = c["percent"] if c else 0
    price = round(p["price"] * (100 - pct) / 100, 2)
    stars = math.ceil(p["stars"] * (100 - pct) / 100) if p["stars"] else 0
    return pct, price, stars


def link_lines(pid) -> str:
    rows = q("SELECT * FROM media WHERE product_id=? AND role='preview' AND kind='link' ORDER BY id", (pid,))
    return "\n".join(f'<a href="{esc(r["data"])}">{esc(r["caption"])}</a>' for r in rows)


def product_text(p) -> str:
    t = "━━━━━༺⚜༻━━━━━\n\n"
    t += f"✅ <b>{esc(p['name'])}</b>\n"
    if p["mrp"] and p["mrp"] > p["price"]:
        t += f"💰 Offer 👉 {inr(p['price'])} ✅ <s>{inr(p['mrp'])}</s> ❌\n"
    else:
        t += f"💰 Price 👉 {inr(p['price'])} ✅\n"
    if p["stars"]:
        t += f"⭐ Stars 👉 {p['stars']}\n"
    if p["description"]:
        t += f"\n{esc(p['description'])}\n"
    links = link_lines(p["id"])
    if links:
        t += f"\n{links}\n"
    t += "\n━━━━━༺⚜༻━━━━━"
    return t


async def send_group_invite(chat_id, p):
    """Join-request link: only the buyer gets approved (see on_join_request)."""
    try:
        link = await bot.create_chat_invite_link(
            p["group_id"], name=f"buyer {chat_id}"[:32], creates_join_request=True,
            expire_date=int(time.time()) + INVITE_TTL)
        await say(chat_id, "🔐 <b>private group access</b>\n\nthis invite works <b>only for you</b>. "
                           "tap the button and send the join request — you will be approved instantly.",
                  kb([B("🔐 join private group", url=link.invite_link, style="success")]), protect=True)
    except Exception as e:
        log.warning("invite fail: %s", e)
        await say(chat_id, "⚠️ could not create your group invite right now. please contact support.",
                  kb([B("🆘 support", url=get_s("support_link"), style="danger")]) if get_s("support_link") else None)
        for oid in OWNER_IDS:
            await say(oid, f"⚠️ group invite failed for product #{p['id']} (user {chat_id}). "
                           f"make the bot admin in the group with 'invite users' right.\n<code>{esc(e)}</code>")


async def deliver(chat_id, pid):
    p = prod(pid)
    await say(chat_id, f"✅ <b>{esc(p['name'])}</b> — your product is below 👇", protect=prot())
    for r in q("SELECT * FROM media WHERE product_id=? AND role='content' ORDER BY id", (pid,)):
        await send_item(chat_id, r)
    if p["group_id"]:
        await send_group_invite(chat_id, p)


async def fulfil(uid, chat_id, pid, price, method, cid=0, ref=None) -> bool:
    ref = ref or f"{method}-{uuid.uuid4().hex}"
    try:
        ex("INSERT INTO purchases(user_id,product_id,price,method,ref,ts) VALUES(?,?,?,?,?,?)",
           (uid, pid, price, method, ref, int(time.time())))
    except sqlite3.IntegrityError:
        return False                      # already fulfilled (idempotent)
    if cid:
        ex("UPDATE coupons SET used=used+1 WHERE id=?", (cid,))
    await deliver(chat_id, pid)
    return True


# ---------------------------- manual payment ----------------------------
def mp_caption(mp, status_line="") -> str:
    u = q("SELECT name FROM users WHERE id=?", (mp["user_id"],), one=True)
    if mp["kind"] == "wallet":
        what = "wallet top-up"
    else:
        p = prod(mp["product_id"])
        what = p["name"] if p else "product"
    cap = (f"🧾 <b>manual payment #{mp['id']}</b>\n"
           f"👤 {esc(u['name'] if u else '?')} (<code>{mp['user_id']}</code>)\n"
           f"🛍 {esc(what)}\n💰 {inr(mp['amount'])}\n🔢 utr: <code>{esc(mp['utr'])}</code>\n"
           f"🕒 {time.strftime('%d %b %H:%M', time.localtime(mp['ts']))}")
    if status_line:
        cap += f"\n\n{status_line}"
    return cap


async def send_mp_card(chat_id, mp):
    markup = None
    if mp["status"] == "pending":
        markup = kb([B("✅ approve", f"x_ma:{mp['id']}:1", "success"), B("❌ reject", f"x_ma:{mp['id']}:0", "danger")])
    try:
        await bot.send_photo(chat_id, mp["photo"], caption=sc(mp_caption(mp)), reply_markup=markup)
    except Exception as e:
        log.warning("mp card fail %s: %s", chat_id, e)


async def start_manual(uid, chat_id, amount, kind, pid, cid, state: FSMContext):
    upi, name, qr_id = get_s("manual_upi"), get_s("manual_name") or "Shop", get_s("manual_qr")
    if not upi and not qr_id:
        return await say(chat_id, "❌ manual payment is not set up yet. please contact support.",
                         kb(support_row()) if support_row() else None)
    await state.clear()
    await state.set_state(US.utr)
    await state.update_data(kind=kind, pid=pid, cid=cid, amount=float(amount))
    caption = (f"🧾 <b>manual payment</b>\n\n💰 pay exactly: <b>{inr(amount)}</b>\n"
               + (f"🏦 upi id: <code>{esc(upi)}</code>\n" if upi else "")
               + "\n1️⃣ scan the qr and pay with any app\n"
                 "2️⃣ send the <b>12-digit utr / transaction id</b> here\n"
                 "3️⃣ then send the payment <b>screenshot</b>\n\n"
                 "your order activates after admin approval ✅")
    rows = []
    sr = support_row()
    if sr:
        rows.append(sr)
    rows.append([B("❌ cancel", "mx", "danger")])
    markup = kb(*rows)
    photo = None
    if upi:
        link = f"upi://pay?pa={quote(upi, safe='')}&pn={quote(name, safe='')}&am={float(amount):.2f}&cu=INR"
        try:
            photo = BufferedInputFile(
                await asyncio.to_thread(make_qr_card, link, float(amount), "Send UTR + screenshot after paying"),
                "pay.png")
        except Exception as e:
            log.warning("manual styled qr failed: %s", e)
    if photo is None and qr_id:
        photo = qr_id
    try:
        if photo is not None:
            await bot.send_photo(chat_id, photo, caption=sc(caption), reply_markup=markup)
        else:
            await bot.send_message(chat_id, sc(caption), reply_markup=markup)
    except Exception as e:
        log.warning("manual qr send fail: %s", e)
        await bot.send_message(chat_id, sc(caption), reply_markup=markup)


async def pay_route(uid, chat_id, amount, kind, pid, cid, note, state: FSMContext):
    """Admin decides: auto (MinorUPI API) or manual (UTR + screenshot)."""
    if get_s("pay_mode") == "manual":
        await start_manual(uid, chat_id, amount, kind, pid, cid, state)
    else:
        await start_upi(uid, chat_id, amount, kind, pid, cid, note)


# ====================================================================
#                              USER SIDE
# ====================================================================
user = Router()


class US(StatesGroup):
    coupon = State()
    custom = State()
    utr = State()
    shot = State()


# ----- /start -----
@user.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    new = ensure_user(m.from_user)
    arg = command.args or ""
    if new and arg.startswith("ref_") and arg[4:].isdigit():
        rid = int(arg[4:])
        if rid != m.from_user.id and q("SELECT 1 FROM users WHERE id=?", (rid,), one=True):
            bonus = float(get_s("referral_bonus") or 0)
            ex("UPDATE users SET referred_by=? WHERE id=?", (rid, m.from_user.id))
            ex("UPDATE users SET refs=refs+1, balance=balance+? WHERE id=?", (bonus, rid))
            await say(rid, f"🎉 new referral joined! {inr(bonus)} added to your wallet.")
    await m.answer(sc(f"👋 welcome <b>{esc(m.from_user.first_name)}</b>!"), reply_markup=main_kb(m.from_user.id))
    await products_view(m)                       # full product list right after /start


# ----- menu buttons (registered first so they work even inside a state) -----
async def products_view(ev):
    rows = q("SELECT * FROM products WHERE active=1 ORDER BY id")
    if not rows:
        return await show(ev, "📦 no products available yet.")
    btns = [[B(f"{p['name']} • {inr(p['price'])}", f"prod:{p['id']}", "primary")] for p in rows]
    await show(ev, "📦 <b>products</b>\n\nchoose a product 👇", kb(*btns))


@user.message(F.text == T["prod"])
async def m_products(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    await products_view(m)


async def purchases_view(ev):
    rows = q("""SELECT p.id, p.name, COUNT(*) n, MAX(pu.ts) ts FROM purchases pu
                JOIN products p ON p.id=pu.product_id WHERE pu.user_id=?
                GROUP BY p.id ORDER BY ts DESC""", (ev.from_user.id,))
    if not rows:
        return await show(ev, "🛒 <b>my purchases</b>\n\nyou have not bought anything yet.")
    btns = [[B(f"{r['name']}" + (f" (x{r['n']})" if r["n"] > 1 else ""), f"mp:{r['id']}", "primary")] for r in rows]
    await show(ev, "🛒 <b>my purchases</b>\n\nyour previously bought products 👇", kb(*btns))


@user.message(F.text == T["buys"])
async def m_buys(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    await purchases_view(m)


async def wallet_view(ev):
    bal = balance_of(ev.from_user.id)
    rows = [[B("₹10", "wa:10", "success"), B("₹100", "wa:100", "success")],
            [B("₹200", "wa:200", "success"), B("₹500", "wa:500", "success")],
            [B("✏️ add custom amount", "wc", "primary")]]
    await show(ev, f"👛 <b>wallet</b>\n\n💰 balance: <b>{inr(bal)}</b>\n\nselect amount to add 👇", kb(*rows))


@user.message(F.text == T["wal"])
async def m_wallet(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    await wallet_view(m)


@user.message(F.text == T["ref"])
async def m_refer(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    me = await bot.get_me()
    u = q("SELECT refs FROM users WHERE id=?", (m.from_user.id,), one=True)
    link = f"https://t.me/{me.username}?start=ref_{m.from_user.id}"
    await show(m, f"🎁 <b>refer & earn</b>\n\nearn <b>{inr(get_s('referral_bonus'))}</b> for every friend "
                  f"who joins with your link!\n\n👥 your referrals: {u['refs']}\n\n🔗 your link:\n{link}")


@user.message(F.text == T["prof"])
async def m_profile(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user)
    u = q("SELECT * FROM users WHERE id=?", (m.from_user.id,), one=True)
    n = q("SELECT COUNT(*) n FROM purchases WHERE user_id=?", (m.from_user.id,), one=True)["n"]
    await show(m, f"👤 <b>VIP MEMBER CARD  •  VERIFIED</b>\n\n✨ <b>ACCOUNT OVERVIEW</b>\n"
                  f"╭ 🆔 Member ID: {u['id']}\n"
                  f"├ 👤 Name: {esc(u['name'])}\n"
                  f"├ 📦 Packs Owned: {n} Lifetime\n"
                  f"├ 👛 Wallet Balance: {inr(u['balance'])}\n"
                  f"├ 👥 Referrals: {u['refs']} Users\n"
                  f"╰ ♾️ Status: Active VIP Pass")


@user.message(F.text == T["sup"])
async def m_support(m: Message, state: FSMContext):
    await state.clear()
    link = get_s("support_link")
    if not link:
        return await show(m, "🆘 support link is not set yet.")
    await show(m, "🆘 <b>support</b>\n\ntap below to contact us 👇", kb([B("💬 open support", url=link, style="primary")]))


# ----- products -----
@user.callback_query(F.data == "products")
async def c_products(c: CallbackQuery):
    await products_view(c)
    await c.answer()


@user.callback_query(F.data.startswith("prod:"))
async def c_prod(c: CallbackQuery):
    p = prod(int(c.data.split(":")[1]))
    if not p or not p["active"]:
        return await c.answer(sc("not available"), show_alert=True)
    rows = []
    if q("SELECT 1 FROM media WHERE product_id=? AND role='preview' AND kind IN ('photo','video')",
         (p["id"],), one=True):
        rows.append([B("🖼 preview", f"pv:{p['id']}", "primary")])
    rows.append([B("🛒 buy now", f"buy:{p['id']}:0", "success")])
    rows.append([B("🔙 back", "products", "danger")])
    await show(c, product_text(p), kb(*rows))
    await c.answer()


@user.callback_query(F.data.startswith("pv:"))
async def c_preview(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    previews = q("SELECT * FROM media WHERE product_id=? AND role='preview' AND kind IN ('photo','video') "
                 "ORDER BY id", (pid,))
    if not previews:
        return await c.answer(sc("no preview available"), show_alert=True)
    ttl = int(float(get_s("preview_ttl") or 600))
    chat_id = c.message.chat.id
    await c.answer()
    for r in previews:
        msg = await send_item(chat_id, r)
        if msg:
            ex("INSERT INTO del_queue VALUES(?,?,?)", (chat_id, msg.message_id, time.time() + ttl))
    links = link_lines(pid)
    text = (f"🔗 <b>preview links</b>\n\n{links}\n\n" if links else "") + \
           f"🖼 preview auto-deletes in {max(1, ttl // 60)} min."
    note = await say(chat_id, text, protect=prot())
    if note:
        ex("INSERT INTO del_queue VALUES(?,?,?)", (chat_id, note.message_id, time.time() + ttl))


# ----- buy menu -----
async def buy_view(ev, pid, cid=0):
    p = prod(pid)
    if not p or not p["active"]:
        return await show(ev, "❌ product not available.")
    pct, price, stars = calc(p, cid)
    bal = balance_of(ev.from_user.id)
    text = f"🛒 <b>{esc(p['name'])}</b>\n\n💰 price: <b>{inr(price)}</b>"
    if pct:
        text += f"  (<s>{inr(p['price'])}</s> • {pct}% off 🎟)"
    text += "\n\nchoose payment method 👇"
    rows = []
    if price <= 0:
        rows.append([B("🎁 claim free", f"pw:{pid}:{cid}", "success")])
    else:
        rows.append([B("📲 pay via upi", f"pu:{pid}:{cid}", "success")])
        if stars:
            rows.append([B(f"⭐ pay with stars ({stars})", f"ps:{pid}:{cid}", "primary")])
        rows.append([B(f"👛 pay from wallet ({inr(bal)})", f"pw:{pid}:{cid}", "primary")])
    if not cid:
        rows.append([B("🎟 use coupon code", f"pc:{pid}", "primary")])
    rows.append([B("🔙 back", "products", "danger")])
    await show(ev, text, kb(*rows))


@user.callback_query(F.data.startswith("buy:"))
async def c_buy(c: CallbackQuery):
    _, pid, cid = c.data.split(":")
    await buy_view(c, int(pid), int(cid))
    await c.answer()


@user.callback_query(F.data.startswith("pu:"))
async def c_pay_upi(c: CallbackQuery, state: FSMContext):
    _, pid, cid = c.data.split(":")
    pid, cid = int(pid), int(cid)
    p = prod(pid)
    if not p or not p["active"]:
        return await c.answer(sc("not available"), show_alert=True)
    _, price, _ = calc(p, cid)
    await c.answer()
    await pay_route(c.from_user.id, c.message.chat.id, price, "product", pid, cid,
                    f"{p['name']} | user {c.from_user.id}", state)


@user.callback_query(F.data.startswith("ps:"))
async def c_pay_stars(c: CallbackQuery):
    _, pid, cid = c.data.split(":")
    pid, cid = int(pid), int(cid)
    p = prod(pid)
    if not p or not p["active"]:
        return await c.answer(sc("not available"), show_alert=True)
    _, _, stars = calc(p, cid)
    if stars < 1:
        return await c.answer(sc("stars price not set"), show_alert=True)
    await bot.send_invoice(
        chat_id=c.from_user.id, title=sc(p["name"])[:32],
        description=sc(p["description"] or p["name"])[:255],
        payload=f"p:{pid}:{cid}", provider_token="", currency="XTR",
        prices=[LabeledPrice(label=sc(p["name"])[:32], amount=stars)])
    await c.answer()


@user.pre_checkout_query()
async def pre_checkout(pq: PreCheckoutQuery):
    await pq.answer(ok=True)


@user.message(F.successful_payment)
async def stars_paid(m: Message):
    sp = m.successful_payment
    try:
        _, pid, cid = sp.invoice_payload.split(":")
        pid, cid = int(pid), int(cid)
    except Exception:
        return
    p = prod(pid)
    _, price, _ = calc(p, cid)
    await fulfil(m.from_user.id, m.chat.id, pid, price, "stars", cid,
                 ref="stars-" + sp.telegram_payment_charge_id)


@user.callback_query(F.data.startswith("pw:"))
async def c_pay_wallet(c: CallbackQuery):
    _, pid, cid = c.data.split(":")
    pid, cid = int(pid), int(cid)
    p = prod(pid)
    if not p or not p["active"]:
        return await c.answer(sc("not available"), show_alert=True)
    _, price, _ = calc(p, cid)
    uid = c.from_user.id
    if price > 0:
        if not ex("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", (price, uid, price)).rowcount:
            return await c.answer(sc("❌ not enough wallet balance"), show_alert=True)
    ok = await fulfil(uid, c.message.chat.id, pid, price, "wallet" if price > 0 else "free", cid)
    if not ok and price > 0:
        ex("UPDATE users SET balance=balance+? WHERE id=?", (price, uid))
    await c.answer()


@user.callback_query(F.data.startswith("pc:"))
async def c_coupon(c: CallbackQuery, state: FSMContext):
    pid = int(c.data.split(":")[1])
    await state.set_state(US.coupon)
    await state.update_data(pid=pid)
    await show(c, "🎟 send your coupon code:", kb([B("🔙 back", f"buy:{pid}:0", "danger")]))
    await c.answer()


@user.callback_query(F.data.startswith("chk:"))
async def c_check(c: CallbackQuery):
    st = await check_order(c.data[4:])
    msg = "✅ paid" if st == "paid" else "⏳ not paid yet" if st == "pending" else f"status: {st}"
    await c.answer(sc(msg))


@user.callback_query(F.data.startswith("rp:"))
async def c_renew(c: CallbackQuery, state: FSMContext):
    """Expired payment -> create a fresh one with the same details."""
    oid = c.data[3:]
    p = q("SELECT * FROM payments WHERE order_id=?", (oid,), one=True)
    if not p or p["user_id"] != c.from_user.id:
        return await c.answer(sc("not found"), show_alert=True)
    if p["kind"] == "product":
        pr = prod(p["product_id"])
        if not pr or not pr["active"]:
            return await c.answer(sc("product not available"), show_alert=True)
    if not ex("UPDATE payments SET status='renewed' WHERE order_id=? AND status IN ('expired','cancelled','failed')",
              (oid,)).rowcount:
        return await c.answer(sc("already created"), show_alert=True)
    try:
        await c.message.delete()
    except Exception:
        pass
    await c.answer()
    await pay_route(c.from_user.id, c.message.chat.id, p["amount"], p["kind"], p["product_id"],
                    p["coupon_id"], f"{p['kind']} renew | user {c.from_user.id}", state)


# ----- my purchases -----
@user.callback_query(F.data == "purchases")
async def c_buys(c: CallbackQuery):
    await purchases_view(c)
    await c.answer()


@user.callback_query(F.data.startswith("mp:"))
async def c_mp(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    p = prod(pid)
    last = q("SELECT MAX(ts) t, COUNT(*) n FROM purchases WHERE user_id=? AND product_id=?",
             (c.from_user.id, pid), one=True)
    if not p or not last["n"]:
        return await c.answer(sc("not found"), show_alert=True)
    when = time.strftime("%d %b %Y, %H:%M", time.localtime(last["t"]))
    text = f"🛒 <b>{esc(p['name'])}</b>\n\n📅 last bought: {when}\n🔢 times bought: {last['n']}"
    rows = [[B("📥 get again", f"mg:{pid}", "success")]]
    if p["active"]:
        rows.append([B("🔁 buy again", f"buy:{pid}:0", "primary")])
    rows.append([B("🔙 back", "purchases", "danger")])
    await show(c, text, kb(*rows))
    await c.answer()


@user.callback_query(F.data.startswith("mg:"))
async def c_mg(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    if not q("SELECT 1 FROM purchases WHERE user_id=? AND product_id=?", (c.from_user.id, pid), one=True):
        return await c.answer(sc("not purchased"), show_alert=True)
    await deliver(c.message.chat.id, pid)
    await c.answer()


# ----- wallet -----
@user.callback_query(F.data.startswith("wa:"))
async def c_wa(c: CallbackQuery, state: FSMContext):
    amt = float(c.data.split(":")[1])
    await c.answer()
    await pay_route(c.from_user.id, c.message.chat.id, amt, "wallet", 0, 0,
                    f"wallet topup | user {c.from_user.id}", state)


@user.callback_query(F.data == "wc")
async def c_wc(c: CallbackQuery, state: FSMContext):
    await state.set_state(US.custom)
    await show(c, "✏️ send the amount you want to add (e.g. 150):", kb([B("🔙 back", "wallet", "danger")]))
    await c.answer()


@user.callback_query(F.data == "wallet")
async def c_wallet(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await wallet_view(c)
    await c.answer()


# ----- state inputs -----
@user.message(US.coupon)
async def got_coupon(m: Message, state: FSMContext):
    pid = (await state.get_data()).get("pid")
    code = (m.text or "").strip().upper()
    c = q("SELECT * FROM coupons WHERE code=? AND active=1", (code,), one=True)
    if not c or (c["max_uses"] and c["used"] >= c["max_uses"]):
        return await show(m, "❌ invalid or expired coupon. send another code:",
                          kb([B("🔙 back", f"buy:{pid}:0", "danger")]))
    await state.clear()
    await buy_view(m, pid, c["id"])


@user.message(US.custom)
async def got_custom(m: Message, state: FSMContext):
    try:
        amt = float((m.text or "").replace("₹", "").strip())
        assert 1 <= amt <= 100000
    except Exception:
        return await show(m, "❌ send a valid amount (1 - 100000):")
    await state.clear()
    await pay_route(m.from_user.id, m.chat.id, amt, "wallet", 0, 0,
                    f"wallet topup | user {m.from_user.id}", state)


@user.message(US.utr)
async def got_utr(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    if not re.fullmatch(r"\d{12}", txt):
        return await show(m, "❌ send a valid <b>12-digit</b> utr / transaction id (numbers only):")
    if q("SELECT 1 FROM manual_payments WHERE utr=? AND status IN ('pending','approved')", (txt,), one=True):
        return await show(m, "❌ this utr was already submitted. send the correct utr:")
    await state.update_data(utr=txt)
    await state.set_state(US.shot)
    await show(m, "✅ utr saved.\n\nnow send the payment <b>screenshot</b> 📸", kb([B("❌ cancel", "mx", "danger")]))


@user.message(US.shot, F.photo)
async def got_shot(m: Message, state: FSMContext):
    d = await state.get_data()
    if q("SELECT 1 FROM manual_payments WHERE utr=? AND status IN ('pending','approved')", (d["utr"],), one=True):
        await state.clear()
        return await show(m, "❌ this utr was already submitted.")
    mid = ex("""INSERT INTO manual_payments(user_id,kind,product_id,coupon_id,amount,utr,photo,status,chat_id,ts)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
             (m.from_user.id, d["kind"], d["pid"], d["cid"], d["amount"], d["utr"],
              m.photo[-1].file_id, "pending", m.chat.id, int(time.time()))).lastrowid
    await state.clear()
    sr = support_row()
    await show(m, f"✅ <b>submitted!</b>\n\nyour payment #{mid} is waiting for admin approval. "
                  "you will get a message as soon as it is approved.", kb(sr) if sr else None)
    mp = q("SELECT * FROM manual_payments WHERE id=?", (mid,), one=True)
    for a in all_admin_ids():
        if has(a, "payments"):
            await send_mp_card(a, mp)


@user.message(US.shot)
async def need_shot(m: Message):
    await show(m, "📸 please send the screenshot as a <b>photo</b>:", kb([B("❌ cancel", "mx", "danger")]))


@user.callback_query(F.data == "mx")
async def c_mx(c: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await c.message.delete()
    except Exception:
        pass
    await c.answer(sc("cancelled"))


# ----- private group: only the buyer can join -----
@user.chat_join_request()
async def on_join_request(req: ChatJoinRequest):
    plist = q("SELECT id FROM products WHERE group_id=?", (req.chat.id,))
    if not plist:
        return                                   # not one of our product groups
    uid = req.from_user.id
    ok = is_admin(uid) or any(
        q("SELECT 1 FROM purchases WHERE user_id=? AND product_id=?", (uid, p["id"]), one=True) for p in plist)
    try:
        if ok:
            await req.approve()
            await say(uid, "✅ you are in! welcome to the private group.")
        else:
            await req.decline()
    except Exception as e:
        log.warning("join request error: %s", e)


# ====================================================================
#                              ADMIN SIDE
# ====================================================================
adm = Router()


def _cb_ok(c: CallbackQuery) -> bool:
    uid = c.from_user.id
    if not is_admin(uid):
        return False
    perm = perm_for(c.data or "")
    if perm == "owner":
        return is_owner(uid)
    return perm is None or has(uid, perm)


adm.message.filter(lambda m: bool(m.from_user) and is_admin(m.from_user.id))
adm.callback_query.filter(_cb_ok)


class AS(StatesGroup):
    name = State()
    price = State()
    mrp = State()
    stars = State()
    desc = State()
    collect = State()
    field = State()
    setting = State()
    c_code = State()
    c_pct = State()
    c_max = State()
    bc = State()
    adm_add = State()


def admin_kb(uid):
    btns = []

    def add(perm, text, cb, style="primary"):
        if has(uid, perm):
            btns.append(B(text, cb, style))
    pend = q("SELECT COUNT(*) n FROM manual_payments WHERE status='pending'", one=True)["n"]
    add("users", "👥 users", "x_users")
    add("coupons", "🎟 coupons", "x_coupons")
    add("products", "➕ add product", "x_pnew", "success")
    add("products", "📦 manage products", "x_prods")
    add("payments", f"🧾 manual payments ({pend})", "x_mpend", "success" if pend else "primary")
    add("settings", "💳 payment settings", "x_pay", "danger")
    add("settings", "⚙️ settings", "x_settings")
    add("broadcast", "📢 broadcast", "x_bc")
    if is_owner(uid):
        btns.append(B("👮 admins", "x_adm", "danger"))
    return InlineKeyboardMarkup(inline_keyboard=[btns[i:i + 2] for i in range(0, len(btns), 2)])


def BACK():
    return kb([B("🔙 admin menu", "x_menu", "danger")])


@adm.message(F.text == T["admin"])
async def btn_admin(m: Message, state: FSMContext):
    await state.clear()
    await show(m, "🛠 <b>admin panel</b>", admin_kb(m.from_user.id))


@adm.message(Command("linkgroup"))
async def cmd_linkgroup(m: Message, command: CommandObject):
    """Send inside the private group:  /linkgroup <product_id>"""
    if m.chat.type not in ("group", "supergroup"):
        return await m.answer(sc("use this command inside the private group (send as yourself, not anonymous)."))
    arg = (command.args or "").strip()
    if not arg.isdigit() or not prod(int(arg)):
        return await m.answer(sc("usage: /linkgroup <product_id>"))
    ex("UPDATE products SET group_id=? WHERE id=?", (m.chat.id, int(arg)))
    await m.answer(sc(f"✅ this group is now linked to product #{arg}. buyers get a join link; others are declined."))


@adm.callback_query(F.data.in_({"x_menu", "x_cancel"}))
async def x_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, "🛠 <b>admin panel</b>", admin_kb(c.from_user.id))
    await c.answer()


# ----- users -----
@adm.callback_query(F.data == "x_users")
async def x_users(c: CallbackQuery):
    t = q("SELECT COUNT(*) n, COALESCE(SUM(balance),0) b FROM users", one=True)
    rows = q("SELECT * FROM users ORDER BY joined DESC LIMIT 15")
    lines = [f"<code>{u['id']}</code> {esc(u['name'])} • {inr(u['balance'])} • 👥{u['refs']}" for u in rows]
    await show(c, f"👥 <b>users</b>: {t['n']}\n💰 total wallet: {inr(t['b'])}\n\nlatest 15:\n" + "\n".join(lines),
               kb([B("📄 export all", "x_export", "success")], [B("🔙 admin menu", "x_menu", "danger")]))
    await c.answer()


@adm.callback_query(F.data == "x_export")
async def x_export(c: CallbackQuery):
    lines = ["id,name,username,balance,referrals,joined"]
    for u in q("SELECT * FROM users ORDER BY joined"):
        lines.append(f"{u['id']},\"{u['name']}\",{u['username'] or ''},{u['balance']},{u['refs']},"
                     f"{time.strftime('%Y-%m-%d', time.localtime(u['joined']))}")
    await c.message.answer_document(BufferedInputFile("\n".join(lines).encode(), "users.csv"))
    await c.answer()


# ----- coupons -----
async def coupons_view(ev):
    rows = q("SELECT * FROM coupons ORDER BY id DESC")
    btns = [[B(f"🗑 {r['code']} • {r['percent']}% • {r['used']}/{r['max_uses'] or '∞'}"
               + ("" if r["active"] else " (off)"), f"x_cdel:{r['id']}", "danger")] for r in rows]
    btns.append([B("➕ create coupon", "x_cnew", "success")])
    btns.append([B("🔙 admin menu", "x_menu", "danger")])
    await show(ev, "🎟 <b>coupons</b>\n\ntap a coupon to delete it.", kb(*btns))


@adm.callback_query(F.data == "x_coupons")
async def x_coupons(c: CallbackQuery):
    await coupons_view(c)
    await c.answer()


@adm.callback_query(F.data.startswith("x_cdel:"))
async def x_cdel(c: CallbackQuery):
    ex("DELETE FROM coupons WHERE id=?", (int(c.data.split(":")[1]),))
    await coupons_view(c)
    await c.answer(sc("deleted"))


@adm.callback_query(F.data == "x_cnew")
async def x_cnew(c: CallbackQuery, state: FSMContext):
    await state.set_state(AS.c_code)
    await show(c, "🎟 send coupon <b>code</b> (e.g. SAVE20):", kb([B("❌ cancel", "x_cancel", "danger")]))
    await c.answer()


@adm.message(AS.c_code)
async def c_code(m: Message, state: FSMContext):
    code = (m.text or "").strip().upper()
    if not code or q("SELECT 1 FROM coupons WHERE code=?", (code,), one=True):
        return await show(m, "❌ empty or already exists. send another code:")
    await state.update_data(code=code)
    await state.set_state(AS.c_pct)
    await show(m, "send discount <b>percent</b> (1-100):")


@adm.message(AS.c_pct)
async def c_pct(m: Message, state: FSMContext):
    try:
        pct = int(m.text)
        assert 1 <= pct <= 100
    except Exception:
        return await show(m, "❌ send a number between 1 and 100:")
    await state.update_data(pct=pct)
    await state.set_state(AS.c_max)
    await show(m, "send <b>max uses</b> (0 = unlimited):")


@adm.message(AS.c_max)
async def c_max(m: Message, state: FSMContext):
    try:
        mx = int(m.text)
        assert mx >= 0
    except Exception:
        return await show(m, "❌ send a number (0 or more):")
    d = await state.get_data()
    await state.clear()
    ex("INSERT INTO coupons(code,percent,max_uses) VALUES(?,?,?)", (d["code"], d["pct"], mx))
    await show(m, f"✅ coupon <code>{d['code']}</code> created ({d['pct']}% off).", BACK())


# ----- add product (with skip options) -----
SKIP = lambda: kb([B("⏭ skip", "x_skip", "primary")])  # noqa: E731


@adm.callback_query(F.data == "x_pnew")
async def x_pnew(c: CallbackQuery, state: FSMContext):
    await state.set_state(AS.name)
    await show(c, "➕ <b>add product</b>\n\nsend product <b>name</b>:", kb([B("❌ cancel", "x_cancel", "danger")]))
    await c.answer()


@adm.message(AS.name)
async def p_name(m: Message, state: FSMContext):
    if not m.text:
        return
    await state.update_data(name=m.text.strip())
    await state.set_state(AS.price)
    await show(m, "send the <b>offer price in ₹</b> (e.g. 49):")


@adm.message(AS.price)
async def p_price(m: Message, state: FSMContext):
    try:
        price = float(m.text.replace("₹", "").strip())
        assert price >= 0
    except Exception:
        return await show(m, "❌ send a valid price:")
    d = await state.get_data()
    pid = ex("INSERT INTO products(name,price,active) VALUES(?,?,0)", (d["name"], price)).lastrowid
    await state.update_data(pid=pid)
    await ask_mrp(m, state)


async def ask_mrp(ev, state):
    await state.set_state(AS.mrp)
    await show(ev, "send the <b>MRP / original price in ₹</b> (shown crossed-out next to the offer, e.g. 149) or skip:", SKIP())


@adm.message(AS.mrp)
async def p_mrp(m: Message, state: FSMContext):
    try:
        v = float(m.text.replace("₹", "").strip())
        assert v >= 0
    except Exception:
        return await show(m, "❌ send a valid price or press skip:", SKIP())
    ex("UPDATE products SET mrp=? WHERE id=?", (v, (await state.get_data())["pid"]))
    await ask_stars(m, state)


async def ask_stars(ev, state):
    await state.set_state(AS.stars)
    await show(ev, "send <b>price in ⭐ stars</b> (whole number) or skip:", SKIP())


@adm.message(AS.stars)
async def p_stars(m: Message, state: FSMContext):
    try:
        st = int(m.text)
        assert st >= 0
    except Exception:
        return await show(m, "❌ send a whole number or press skip:", SKIP())
    ex("UPDATE products SET stars=? WHERE id=?", (st, (await state.get_data())["pid"]))
    await ask_desc(m, state)


async def ask_desc(ev, state):
    await state.set_state(AS.desc)
    await show(ev, "send product <b>description</b> or skip:", SKIP())


@adm.message(AS.desc)
async def p_desc(m: Message, state: FSMContext):
    if not m.text:
        return
    ex("UPDATE products SET description=? WHERE id=?", (m.text.strip(), (await state.get_data())["pid"]))
    await ask_collect(m, state, "preview", "new")


def parse_link(text):
    """'label | https://url'  or just a url."""
    text = text.strip()
    if "|" in text:
        label, url = [x.strip() for x in text.split("|", 1)]
    else:
        label, url = "🎬 Click ➤ Preview", text
    if not re.fullmatch(r"(https?://|tg://)\S+", url):
        return None
    return (label or "🎬 Click ➤ Preview"), url


async def ask_collect(ev, state, role, flow):
    d = await state.get_data()
    await state.set_state(AS.collect)
    await state.update_data(role=role, flow=flow)
    n = q("SELECT COUNT(*) n FROM media WHERE product_id=? AND role=?", (d["pid"], role), one=True)["n"]
    if role == "preview":
        ttl = max(1, int(float(get_s("preview_ttl"))) // 60)
        text = ("🖼 send <b>preview</b> items:\n"
                "• photos / videos (shown behind the 🖼 preview button)\n"
                "• links as <code>label | https://link</code> (shown as clickable text), e.g.\n"
                "<code>🎬 Click ➤ Demo Videos | https://t.me/xyz</code>\n\n"
                f"photos/videos auto-delete from the user chat after {ttl} min.\n\n"
                f"added so far: {n}\npress done when finished" + (" or skip." if flow == "new" else "."))
        rows = [[B("✅ done", "x_done", "success")]]
        if flow == "new":
            rows[0].append(B("⏭ skip", "x_skip", "primary"))
    else:
        text = ("📤 send the <b>product content</b> users receive after buying: link / text, photo, video or file."
                f"\nsend as many as you need.\n\nadded so far: {n}\npress done when finished.")
        rows = [[B("✅ done", "x_done", "success")]]
    await show(ev, text, kb(*rows))


@adm.message(AS.collect)
async def collect(m: Message, state: FSMContext):
    d = await state.get_data()
    role = d["role"]
    caption = m.caption or ""
    if m.photo:
        kind, data = "photo", m.photo[-1].file_id
    elif m.video:
        kind, data = "video", m.video.file_id
    elif m.document:
        kind, data = "document", m.document.file_id
    elif m.text:
        if role == "preview":
            pl = parse_link(m.text)
            if not pl:
                return await m.answer(sc("❌ send the link as:  label | https://url"))
            kind, caption, data = "link", pl[0], pl[1]
        else:
            kind, data = "text", m.text
    else:
        return await m.answer(sc("❌ unsupported type"))
    if role == "preview" and kind == "document":
        return await m.answer(sc("❌ previews can be photo, video or link"))
    ex("INSERT INTO media(product_id,role,kind,data,caption) VALUES(?,?,?,?,?)",
       (d["pid"], role, kind, data, caption))
    n = q("SELECT COUNT(*) n FROM media WHERE product_id=? AND role=?", (d["pid"], role), one=True)["n"]
    await m.answer(sc(f"✅ added ({n} total). send more or press done."))


@adm.callback_query(F.data == "x_skip")
async def x_skip(c: CallbackQuery, state: FSMContext):
    cur = await state.get_state()
    if cur == AS.mrp.state:
        await ask_stars(c, state)
    elif cur == AS.stars.state:
        await ask_desc(c, state)
    elif cur == AS.desc.state:
        await ask_collect(c, state, "preview", "new")
    elif cur == AS.collect.state:
        await ask_collect(c, state, "content", "new")
    await c.answer()


@adm.callback_query(F.data == "x_done")
async def x_done(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d.get("pid"):
        return await c.answer()
    pid, role, flow = d["pid"], d.get("role"), d.get("flow")
    toast = None
    if flow == "new" and role == "preview":
        await ask_collect(c, state, "content", "new")
    elif flow == "new" and role == "content":
        if not q("SELECT 1 FROM media WHERE product_id=? AND role='content'", (pid,), one=True):
            return await c.answer(sc("add at least one content item"), show_alert=True)
        ex("UPDATE products SET active=1 WHERE id=?", (pid,))
        await state.clear()
        await product_admin(c, pid)
        toast = "✅ product is live"
    else:
        await state.clear()
        await product_admin(c, pid)
    await c.answer(sc(toast) if toast else None)


# ----- manage products -----
@adm.callback_query(F.data == "x_prods")
async def x_prods(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = q("SELECT * FROM products ORDER BY id DESC")
    btns = [[B(f"{p['name']} • {inr(p['price'])}" + ("" if p["active"] else " (hidden)"),
               f"x_pv:{p['id']}", "primary")] for p in rows]
    btns.append([B("🔙 admin menu", "x_menu", "danger")])
    await show(c, "📦 <b>manage products</b>", kb(*btns))
    await c.answer()


async def product_admin(ev, pid):
    p = prod(pid)
    if not p:
        return await show(ev, "not found", BACK())
    cnt = lambda role: q("SELECT COUNT(*) n FROM media WHERE product_id=? AND role=?", (pid, role), one=True)["n"]  # noqa: E731
    text = (f"📦 <b>{esc(p['name'])}</b>  (id {pid})\n"
            f"💰 offer {inr(p['price'])}  /  mrp {inr(p['mrp']) if p['mrp'] else '-'}  /  ⭐ {p['stars'] or '-'}\n"
            f"📝 {esc(p['description']) or '-'}\n"
            f"🖼 previews & links: {cnt('preview')}   📤 content: {cnt('content')}\n"
            f"🔐 private group: <code>{p['group_id'] or 'not set'}</code>\n"
            f"status: {'live' if p['active'] else 'hidden'}")
    await show(ev, text, kb(
        [B("✏️ name", f"x_pe:{pid}:name", "primary"), B("✏️ price", f"x_pe:{pid}:price", "primary")],
        [B("✏️ mrp", f"x_pe:{pid}:mrp", "primary"), B("✏️ stars", f"x_pe:{pid}:stars", "primary")],
        [B("✏️ description", f"x_pe:{pid}:description", "primary"), B("🔐 private group", f"x_pe:{pid}:group", "primary")],
        [B("➕ previews / links", f"x_pm:{pid}:preview", "success"), B("🧹 clear", f"x_pclr:{pid}:preview", "danger")],
        [B("➕ content", f"x_pm:{pid}:content", "success"), B("🧹 clear", f"x_pclr:{pid}:content", "danger")],
        [B("👁 hide / show", f"x_ptog:{pid}", "primary")],
        [B("🔙 back", "x_prods", "danger")]))


@adm.callback_query(F.data.startswith("x_pv:"))
async def x_pv(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    if d.get("field") == "group":                 # picker keyboard was open -> bring the menu back
        await say(c.message.chat.id, "👌", main_kb(c.from_user.id))
    await product_admin(c, int(c.data.split(":")[1]))
    await c.answer()


@adm.callback_query(F.data.startswith("x_ptog:"))
async def x_ptog(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    ex("UPDATE products SET active=1-active WHERE id=?", (pid,))
    await product_admin(c, pid)
    await c.answer()


@adm.callback_query(F.data.startswith("x_pclr:"))
async def x_pclr(c: CallbackQuery):
    _, pid, role = c.data.split(":")
    ex("DELETE FROM media WHERE product_id=? AND role=?", (int(pid), role))
    await product_admin(c, int(pid))
    await c.answer(sc("cleared"))


@adm.callback_query(F.data.startswith("x_pm:"))
async def x_pm(c: CallbackQuery, state: FSMContext):
    _, pid, role = c.data.split(":")
    await state.update_data(pid=int(pid))
    await ask_collect(c, state, role, "edit")
    await c.answer()


FIELD_HINT = {
    "name": "send the new <b>name</b>:",
    "price": "send the new <b>offer price</b> in ₹:",
    "mrp": "send the new <b>MRP</b> in ₹ (0 to remove):",
    "stars": "send the new <b>stars price</b> (0 to remove):",
    "description": "send the new <b>description</b>:",
    "group": ("🔐 <b>private group / channel</b>\n\n"
              "tap <b>select group</b> or <b>select channel</b> in the keyboard below and pick it from your list "
              "(telegram will also ask to add the bot as admin with the 'invite users' right).\n\n"
              "or send its numeric ID / forward a message from the channel.\nsend 0 to remove."),
}


CANCEL_TXT = sc("❌ Cancel")


def group_pick_kb():
    rights = ChatAdministratorRights(
        is_anonymous=False, can_manage_chat=True, can_delete_messages=False, can_manage_video_chats=False,
        can_restrict_members=False, can_promote_members=False, can_change_info=False, can_invite_users=True,
        can_post_stories=False, can_edit_stories=False, can_delete_stories=False)
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text=sc("👥 select group"),
                        request_chat=KeyboardButtonRequestChat(request_id=1, chat_is_channel=False,
                                                               bot_administrator_rights=rights))],
        [KeyboardButton(text=sc("📢 select channel"),
                        request_chat=KeyboardButtonRequestChat(request_id=2, chat_is_channel=True,
                                                               bot_administrator_rights=rights))],
        [KeyboardButton(text=CANCEL_TXT)]], resize_keyboard=True)


@adm.callback_query(F.data.startswith("x_pe:"))
async def x_pe(c: CallbackQuery, state: FSMContext):
    _, pid, field = c.data.split(":")
    if field not in FIELD_HINT:
        return await c.answer()
    await state.set_state(AS.field)
    await state.update_data(pid=int(pid), field=field)
    await show(c, FIELD_HINT[field], kb([B("❌ cancel", f"x_pv:{pid}", "danger")]))
    if field == "group":
        await bot.send_message(c.message.chat.id, sc("👇 pick it with a button below"), reply_markup=group_pick_kb())
    await c.answer()


async def save_group(m: Message, state: FSMContext, pid: int, gid: int):
    warn = ""
    if gid != 0:
        try:
            chat = await bot.get_chat(gid)
            me = await bot.get_me()
            mem = await bot.get_chat_member(gid, me.id)
            if mem.status not in ("administrator", "creator") or \
                    (mem.status == "administrator" and not getattr(mem, "can_invite_users", False)):
                warn = "\n\n⚠️ bot is not admin with the 'invite users' right there — fix this or invites will fail."
            warn = f"\n(linked to: {esc(chat.title)})" + warn
        except Exception as e:
            return await show(m, f"❌ cannot access that chat. add the bot as admin there first, then pick it again.\n"
                                 f"<code>{esc(e)[:150]}</code>")
    ex("UPDATE products SET group_id=? WHERE id=?", (gid, pid))
    await state.clear()
    await m.answer(sc("✅ private group updated." + warn), reply_markup=main_kb(m.from_user.id))
    await product_admin(m, pid)


@adm.message(AS.field, F.chat_shared)
async def got_chat_shared(m: Message, state: FSMContext):
    d = await state.get_data()
    if d.get("field") == "group":
        await save_group(m, state, d["pid"], m.chat_shared.chat_id)


@adm.message(AS.field)
async def got_field(m: Message, state: FSMContext):
    d = await state.get_data()
    f, pid = d["field"], d["pid"]
    if f == "group":
        if m.text and m.text.strip() == CANCEL_TXT:
            await state.clear()
            await m.answer(sc("👌"), reply_markup=main_kb(m.from_user.id))
            return await product_admin(m, pid)
        fo = m.forward_origin
        gid = None
        if fo is not None and getattr(fo, "type", "") == "channel":
            gid = fo.chat.id
        elif fo is not None and getattr(fo, "type", "") == "chat":
            gid = fo.sender_chat.id
        elif m.text and m.text.strip().lstrip("-").isdigit():
            gid = int(m.text.strip())
        if gid is None:
            return await show(m, "❌ pick it with the buttons, send a numeric chat ID, forward a channel message, or send 0:")
        return await save_group(m, state, pid, gid)
    try:
        if f in ("price", "mrp"):
            val = float(m.text.replace("₹", "").strip())
            assert val >= 0
        elif f == "stars":
            val = int(m.text)
            assert val >= 0
        else:
            val = m.text.strip()
    except Exception:
        return await show(m, "❌ invalid value, try again:")
    ex(f"UPDATE products SET {f}=? WHERE id=?", (val, pid))   # f is validated against FIELD_HINT
    await state.clear()
    await product_admin(m, pid)


# ----- manual payments (approve / reject) -----
@adm.callback_query(F.data == "x_mpend")
async def x_mpend(c: CallbackQuery):
    rows = q("SELECT * FROM manual_payments WHERE status='pending' ORDER BY id")
    if not rows:
        await show(c, "🧾 no pending manual payments.", BACK())
    else:
        btns = [[B(f"#{r['id']} • {inr(r['amount'])} • {r['utr']}", f"x_mv:{r['id']}", "primary")] for r in rows]
        btns.append([B("🔙 admin menu", "x_menu", "danger")])
        await show(c, "🧾 <b>pending manual payments</b>\n\ntap one to review 👇", kb(*btns))
    await c.answer()


@adm.callback_query(F.data.startswith("x_mv:"))
async def x_mv(c: CallbackQuery):
    mp = q("SELECT * FROM manual_payments WHERE id=?", (int(c.data.split(":")[1]),), one=True)
    if mp:
        await send_mp_card(c.message.chat.id, mp)
    await c.answer()


@adm.callback_query(F.data.startswith("x_ma:"))
async def x_ma(c: CallbackQuery):
    _, mid, okf = c.data.split(":")
    mid, ok = int(mid), okf == "1"
    st = "approved" if ok else "rejected"
    if not ex("UPDATE manual_payments SET status=?, reviewer=? WHERE id=? AND status='pending'",
              (st, c.from_user.id, mid)).rowcount:
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return await c.answer(sc("already handled by another admin"), show_alert=True)
    mp = q("SELECT * FROM manual_payments WHERE id=?", (mid,), one=True)
    line = ("✅ approved" if ok else "❌ rejected") + f" by {esc(c.from_user.full_name)}"
    try:
        await c.message.edit_caption(caption=sc(mp_caption(mp, line)), reply_markup=None)
    except Exception as e:
        log.warning("edit caption fail: %s", e)
    if ok:
        if mp["kind"] == "wallet":
            ex("UPDATE users SET balance=balance+? WHERE id=?", (mp["amount"], mp["user_id"]))
            await say(mp["chat_id"], f"✅ <b>payment approved!</b>\n👛 {inr(mp['amount'])} added to wallet.\n"
                                     f"balance: {inr(balance_of(mp['user_id']))}")
        else:
            await fulfil(mp["user_id"], mp["chat_id"], mp["product_id"], mp["amount"], "manual",
                         mp["coupon_id"], ref=f"manual-{mid}")
    else:
        sr = support_row()
        await say(mp["chat_id"], f"❌ <b>payment #{mid} was rejected.</b>\n\nif you think this is a mistake, "
                                 "please contact support with your screenshot.", kb(sr) if sr else None)
    await c.answer(sc(st))


# ----- payment settings + settings -----
def mask(k):
    return (k[:4] + "••••" + k[-3:]) if len(k) > 8 else ("not set" if not k else "••••")


async def pay_view(ev):
    mode = get_s("pay_mode")
    text = ("💳 <b>payment settings</b>\n\n"
            f"mode: <b>{'🤖 auto (minorupi api)' if mode == 'auto' else '🧾 manual (utr + screenshot)'}</b>\n\n"
            "<b>auto — api</b>\n"
            f"base url:\n<code>{esc(get_s('base_url'))}</code>\n"
            f"api key: <code>{esc(mask(get_s('api_key')))}</code>\n"
            f"status endpoint:\n<code>{esc(get_s('status_path'))}</code>\n\n"
            "<b>manual</b>\n"
            f"upi id: <code>{esc(get_s('manual_upi') or 'not set')}</code>\n"
            f"payee name: <code>{esc(get_s('manual_name') or 'not set')}</code>\n"
            f"qr image: {'✅ uploaded' if get_s('manual_qr') else '❌ not set'}")
    other = "manual" if mode == "auto" else "auto"
    await show(ev, text, kb(
        [B(f"🔀 switch to {other} mode", "x_tog:pay_mode", "success")],
        [B("🌐 base url", "x_set:base_url", "primary"), B("🔑 api key", "x_set:api_key", "primary")],
        [B("🔎 status endpoint", "x_set:status_path", "primary")],
        [B("🏦 upi id", "x_set:manual_upi", "primary"), B("👤 payee name", "x_set:manual_name", "primary")],
        [B("🖼 manual qr image", "x_set:manual_qr", "primary")],
        [B("🔙 admin menu", "x_menu", "danger")]))


def tick(v):
    return "✅ on" if v == "1" else "❌ off"


async def settings_view(ev):
    text = ("⚙️ <b>settings</b>\n\n"
            f"support link: <code>{esc(get_s('support_link') or 'not set')}</code>\n"
            f"referral bonus: <code>{get_s('referral_bonus')}</code> ₹\n"
            f"preview auto-delete: <code>{get_s('preview_ttl')}</code> sec\n"
            f"support button under payment page: {tick(get_s('qr_support'))}\n"
            f"no save / no forward on content: {tick(get_s('protect'))}")
    await show(ev, text, kb(
        [B("🆘 support link", "x_set:support_link", "primary")],
        [B("🎁 referral bonus", "x_set:referral_bonus", "primary")],
        [B("🖼 preview delete time", "x_set:preview_ttl", "primary")],
        [B(f"🆘 support under qr: {tick(get_s('qr_support'))}", "x_tog:qr_support", "success")],
        [B(f"🔒 protect content: {tick(get_s('protect'))}", "x_tog:protect", "success")],
        [B("🔙 admin menu", "x_menu", "danger")]))


@adm.callback_query(F.data == "x_pay")
async def x_pay(c: CallbackQuery):
    await pay_view(c)
    await c.answer()


@adm.callback_query(F.data == "x_settings")
async def x_settings(c: CallbackQuery):
    await settings_view(c)
    await c.answer()


TOGGLES = {"pay_mode": ("auto", "manual"), "qr_support": ("1", "0"), "protect": ("1", "0")}


@adm.callback_query(F.data.startswith("x_tog:"))
async def x_tog(c: CallbackQuery):
    key = c.data.split(":")[1]
    if key not in TOGGLES:
        return await c.answer()
    a, b = TOGGLES[key]
    set_s(key, b if get_s(key) == a else a)
    await (pay_view(c) if key == "pay_mode" else settings_view(c))
    await c.answer()


SET_HINT = {
    "base_url": "e.g. https://minorupi.onrender.com", "api_key": "paste your API key",
    "status_path": "e.g. /api/v1/orders/{order_id}", "support_link": "e.g. https://t.me/username",
    "referral_bonus": "amount in ₹", "preview_ttl": "seconds (600 = 10 min)",
    "manual_upi": "e.g. name@bank", "manual_name": "name shown in the upi app",
    "manual_qr": "send your payment QR as a PHOTO (used if no upi id is set)",
}
PAY_KEYS = {"base_url", "api_key", "status_path", "manual_upi", "manual_name", "manual_qr"}


@adm.callback_query(F.data.startswith("x_set:"))
async def x_set(c: CallbackQuery, state: FSMContext):
    key = c.data.split(":")[1]
    if key not in SET_HINT:
        return await c.answer()
    await state.set_state(AS.setting)
    await state.update_data(key=key)
    await show(c, f"send new value for <b>{key}</b>\n<code>{esc(SET_HINT[key])}</code>",
               kb([B("❌ cancel", "x_cancel", "danger")]))
    await c.answer()


def back_for(key):
    return kb([B("🔙 back", "x_pay" if key in PAY_KEYS else "x_settings", "danger")])


@adm.message(AS.setting, F.photo)
async def got_setting_photo(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    if key != "manual_qr":
        return await show(m, "❌ send text for this setting.")
    set_s(key, m.photo[-1].file_id)
    await state.clear()
    await show(m, "✅ qr image saved.", back_for(key))


@adm.message(AS.setting)
async def got_setting(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    val = (m.text or "").strip()
    if not val:
        return
    if key == "manual_qr":
        return await show(m, "❌ please send the QR as a <b>photo</b>.")
    if key in ("referral_bonus", "preview_ttl"):
        try:
            assert float(val) >= 0
        except Exception:
            return await show(m, "❌ send a valid number:")
    if key == "base_url":
        val = val.rstrip("/")
    if key == "status_path" and "{order_id}" not in val:
        return await show(m, "❌ endpoint must contain <code>{order_id}</code>")
    if key == "support_link":
        if val.startswith("@"):
            val = "https://t.me/" + val[1:]
        if not re.match(r"^(https?://|tg://)\S+$", val):
            return await show(m, "❌ send a valid link (https://t.me/username) or @username:")
    if key == "manual_upi" and not re.fullmatch(r"[\w.\-]+@[\w.\-]+", val):
        return await show(m, "❌ send a valid UPI id like <code>name@bank</code>:")
    set_s(key, val)
    await state.clear()
    if key == "api_key":                       # don't leave the key sitting in chat
        try:
            await m.delete()
        except Exception:
            pass
    await show(m, f"✅ <b>{key}</b> updated.", back_for(key))


# ----- admins (owner only): add / edit permissions / remove -----
async def admins_view(ev):
    rows = q("SELECT * FROM admins ORDER BY added")
    owners = ", ".join(f"<code>{o}</code>" for o in OWNER_IDS)
    btns = [[B(f"👮 {r['name']} • {r['id']}", f"x_adm_v:{r['id']}", "primary")] for r in rows]
    btns.append([B("➕ add admin", "x_adm_add", "success")])
    btns.append([B("🔙 admin menu", "x_menu", "danger")])
    await show(ev, f"👮 <b>admins</b>\n\n🔒 owners: {owners}\n\ntap an admin to edit permissions or remove.", kb(*btns))


async def admin_detail(ev, aid):
    r = q("SELECT * FROM admins WHERE id=?", (aid,), one=True)
    if not r:
        return await admins_view(ev)
    perms = (r["perms"] or "").split(",")
    rows = [[B(("✅ " if k in perms else "❌ ") + label, f"x_adm_t:{aid}:{k}", "success" if k in perms else "danger")]
            for k, label in PERMS.items()]
    rows.append([B("🗑 remove admin", f"x_adm_rm:{aid}", "danger")])
    rows.append([B("🔙 back", "x_adm", "primary")])
    await show(ev, f"👮 <b>{esc(r['name'])}</b>  (<code>{aid}</code>)\n\ntap a permission to turn it on/off:", kb(*rows))


@adm.callback_query(F.data == "x_adm")
async def x_adm(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await admins_view(c)
    await c.answer()


@adm.callback_query(F.data.startswith("x_adm_v:"))
async def x_adm_v(c: CallbackQuery):
    await admin_detail(c, int(c.data.split(":")[1]))
    await c.answer()


@adm.callback_query(F.data.startswith("x_adm_t:"))
async def x_adm_t(c: CallbackQuery):
    _, aid, perm = c.data.split(":")
    aid = int(aid)
    r = q("SELECT perms FROM admins WHERE id=?", (aid,), one=True)
    if r and perm in PERMS:
        cur = [p for p in (r["perms"] or "").split(",") if p]
        cur = [p for p in cur if p != perm] if perm in cur else cur + [perm]
        ex("UPDATE admins SET perms=? WHERE id=?", (",".join(cur), aid))
    await admin_detail(c, aid)
    await c.answer()


@adm.callback_query(F.data.startswith("x_adm_rm:"))
async def x_adm_rm(c: CallbackQuery):
    aid = int(c.data.split(":")[1])
    ex("DELETE FROM admins WHERE id=?", (aid,))
    await say(aid, "ℹ️ your admin access was removed.")
    await admins_view(c)
    await c.answer(sc("removed"))


@adm.callback_query(F.data == "x_adm_add")
async def x_adm_add(c: CallbackQuery, state: FSMContext):
    await state.set_state(AS.adm_add)
    await show(c, "➕ <b>add admin</b>\n\nsend the person's <b>Telegram user ID</b>, or forward any message from them.\n"
                  "(if forwarding is hidden by their privacy, use the ID)",
               kb([B("❌ cancel", "x_adm", "danger")]))
    await c.answer()


@adm.message(AS.adm_add)
async def got_admin(m: Message, state: FSMContext):
    uid, name = None, ""
    fo = m.forward_origin
    if fo is not None and getattr(fo, "type", "") == "user":
        uid, name = fo.sender_user.id, fo.sender_user.full_name
    elif m.text and m.text.strip().isdigit():
        uid = int(m.text.strip())
    if not uid:
        return await show(m, "❌ send a numeric user ID or forward a message from them:")
    if is_owner(uid) or q("SELECT 1 FROM admins WHERE id=?", (uid,), one=True):
        await state.clear()
        return await show(m, "ℹ️ already an admin.", kb([B("🔙 admins", "x_adm", "primary")]))
    if not name:
        u = q("SELECT name FROM users WHERE id=?", (uid,), one=True)
        name = u["name"] if u else str(uid)
    ex("INSERT INTO admins(id,name,perms,added) VALUES(?,?,?,?)", (uid, name, DEFAULT_PERMS, int(time.time())))
    await state.clear()
    await say(uid, "👮 you were added as an admin. send /start to see the 🛠 Admin Panel button.")
    await show(m, f"✅ <b>{esc(name)}</b> added as admin. set their permissions 👇",
               kb([B("✏️ edit permissions", f"x_adm_v:{uid}", "primary")], [B("🔙 admins", "x_adm", "danger")]))


# ----- broadcast -----
@adm.callback_query(F.data == "x_bc")
async def x_bc(c: CallbackQuery, state: FSMContext):
    await state.set_state(AS.bc)
    await show(c, "📢 send the message (text / photo / video) to broadcast to all users:",
               kb([B("❌ cancel", "x_cancel", "danger")]))
    await c.answer()


@adm.message(AS.bc)
async def do_bc(m: Message, state: FSMContext):
    await state.clear()
    ok = fail = 0
    for u in q("SELECT id FROM users"):
        try:
            await bot.copy_message(u["id"], m.chat.id, m.message_id)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await show(m, f"📢 done. sent: {ok}  failed: {fail}", BACK())


# ----- fallback: admin button pressed without permission -----
fb = Router()


@fb.callback_query(F.data.startswith("x_"))
async def no_perm(c: CallbackQuery):
    await c.answer(sc("⛔ you don't have permission"), show_alert=True)


# ====================================================================
#                              BACKGROUND
# ====================================================================
async def janitor():
    """Deletes preview messages after their TTL (survives restarts)."""
    while True:
        await asyncio.sleep(20)
        for r in q("SELECT rowid AS rid, * FROM del_queue WHERE at<=?", (time.time(),)):
            try:
                await bot.delete_message(r["chat_id"], r["message_id"])
            except Exception:
                pass
            ex("DELETE FROM del_queue WHERE rowid=?", (r["rid"],))


async def main():
    global bot
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(user)
    dp.include_router(adm)
    dp.include_router(fb)
    for p in q("SELECT order_id FROM payments WHERE status='pending'"):   # resume pending payments
        start_watch(p["order_id"])
    asyncio.create_task(janitor())
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
