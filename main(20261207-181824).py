"""
ModliOyinBot — Telegram game catalog and delivery bot.
Python 3.11+, aiogram 3.x, SQLite.
Persistent data is stored in /data/modlioyinbot.sqlite3 when Render Disk is mounted.
Configure all secrets and IDs through Render Environment Variables.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
    FSInputFile, BotCommand, MenuButtonCommands
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ----------------------------- CONFIG ---------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
if OWNER_ID:
    ADMIN_IDS.add(OWNER_ID)
REQUIRED_CHANNELS = [x.strip() for x in os.getenv("REQUIRED_CHANNELS", "").split(",") if x.strip()]
BACKUP_CHAT_ID = os.getenv("BACKUP_CHAT_ID", "").strip()
DB_PATH = Path(os.getenv("DB_PATH", "/data/modlioyinbot.sqlite3"))
if not DB_PATH.parent.exists():
    DB_PATH = Path("modlioyinbot.sqlite3")
DAILY_DOWNLOAD_LIMIT = max(1, int(os.getenv("DAILY_DOWNLOAD_LIMIT", "5")))
VIP_PRICE_TEXT = os.getenv("VIP_PRICE_TEXT", "VIP narxi: admin bilan bog‘laning")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@")
TIMEZONE = timezone(timedelta(hours=5))
PAGE_SIZE = 8

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("modlioyinbot")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable kiritilmagan. Render → Environment bo‘limiga qo‘shing.")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)

# ----------------------------- DATABASE -------------------------------
class Database:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.lock = asyncio.Lock()
        self.init()

    def init(self):
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
          joined_at TEXT NOT NULL, is_banned INTEGER DEFAULT 0,
          vip_until TEXT, downloads_today INTEGER DEFAULT 0,
          download_day TEXT, last_seen TEXT
        );
        CREATE TABLE IF NOT EXISTS games(
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
          description TEXT DEFAULT '', category TEXT DEFAULT 'Boshqa',
          apk_file_id TEXT NOT NULL, cover_file_id TEXT,
          version TEXT DEFAULT '', size_text TEXT DEFAULT '',
          is_vip INTEGER DEFAULT 0, is_featured INTEGER DEFAULT 0,
          downloads INTEGER DEFAULT 0, active INTEGER DEFAULT 1,
          created_at TEXT NOT NULL, added_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS payments(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          photo_file_id TEXT, amount TEXT DEFAULT '', status TEXT DEFAULT 'pending',
          created_at TEXT NOT NULL, reviewed_by INTEGER, reviewed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS settings(
          key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS button_emojis(
          button_key TEXT PRIMARY KEY, emoji TEXT NOT NULL, updated_by INTEGER,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS downloads(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          game_id INTEGER NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS admins(
          user_id INTEGER PRIMARY KEY, added_by INTEGER, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS broadcasts(
          id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER,
          message_id INTEGER, created_at TEXT NOT NULL, delivered INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_games_active ON games(active, created_at);
        CREATE INDEX IF NOT EXISTS idx_downloads_user_date ON downloads(user_id, created_at);
        """)
        self.conn.commit()

    async def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        async with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    async def one(self, sql: str, params: tuple = ()):
        async with self.lock:
            return self.conn.execute(sql, params).fetchone()

    async def all(self, sql: str, params: tuple = ()):
        async with self.lock:
            return self.conn.execute(sql, params).fetchall()

    async def close(self):
        async with self.lock:
            self.conn.close()

db = Database(DB_PATH)

def now() -> datetime:
    return datetime.now(TIMEZONE)

def stamp() -> str:
    return now().isoformat(timespec="seconds")

def day_key() -> str:
    return now().date().isoformat()

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS or bool(db.conn.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,)).fetchone())

async def is_vip(user_id: int) -> bool:
    row = await db.one("SELECT vip_until FROM users WHERE user_id=?", (user_id,))
    if not row or not row["vip_until"]:
        return False
    try:
        return datetime.fromisoformat(row["vip_until"]) > now()
    except ValueError:
        return False

async def setting(key: str, default: str = "") -> str:
    row = await db.one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default

async def set_setting(key: str, value: str):
    await db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

# ----------------------------- EMOJI / UI ------------------------------
DEFAULT_EMOJIS = {
    "catalog":"🎮", "search":"🔎", "popular":"🔥", "top":"🏆", "vip":"💎",
    "profile":"👤", "favorites":"⭐", "chess":"♟️", "checkers":"🔴",
    "back":"⬅️", "download":"📥", "admin":"⚙️", "add_game":"➕",
    "delete_game":"🗑️", "users":"👥", "stats":"📊", "broadcast":"📢",
    "payments":"💳", "backup":"💾", "settings":"🛠️", "cancel":"❌",
    "confirm":"✅", "next":"➡️", "prev":"⬅️", "category":"🗂️",
    "help":"ℹ️", "home":"🏠", "maintenance":"🚧"
}

async def em(key: str) -> str:
    row = await db.one("SELECT emoji FROM button_emojis WHERE button_key=?", (key,))
    return row["emoji"] if row else DEFAULT_EMOJIS.get(key, "🔹")

async def btn(text: str, key: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=f"{await em(key)} {text}", callback_data=data)

async def main_menu(user_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for text, key, data in [
        ("O‘yinlar", "catalog", "catalog:0"),
        ("Qidirish", "search", "search"),
        ("Mashhur", "popular", "popular:0"),
        ("Top 10", "top", "top"),
        ("VIP", "vip", "vip"),
        ("Profilim", "profile", "profile"),
        ("Sevimlilar", "favorites", "favorites"),
        ("Shaxmat", "chess", "board:chess"),
        ("Shashka", "checkers", "board:checkers"),
    ]:
        b.button(text=f"{await em(key)} {text}", callback_data=data)
    if is_admin(user_id):
        b.button(text=f"{await em('admin')} Admin panel", callback_data="admin")
    b.adjust(2, 2, 2, 2, 1)
    return b.as_markup()

async def back_kb(target: str = "home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"{await em('back')} Orqaga", callback_data=target)
    ]])

async def admin_menu() -> InlineKeyboardMarkup:
    rows = [
        [("O‘yin qo‘shish","add_game"),("O‘yin o‘chirish","delete_game")],
        [("Foydalanuvchilar","users"),("Statistika","stats")],
        [("Xabar yuborish","broadcast"),("To‘lovlar","payments")],
        [("VIP ro‘yxati","viplist"),("Adminlar","admins")],
        [("Emoji sozlash","emoji"),("Majburiy obuna","channels")],
        [("Backup olish","backup"),("Texnik tanaffus","maintenance")],
        [("Bosh menyu","home")]
    ]
    kb = InlineKeyboardBuilder()
    for row in rows:
        for label, key in row:
            kb.button(text=f"{await em(key)} {label}", callback_data=f"adm:{key}")
    kb.adjust(2,2,2,2,2,2,1)
    return kb.as_markup()

# ----------------------------- USERS / ACCESS --------------------------
async def touch_user(user):
    await db.execute("""
      INSERT INTO users(user_id,username,first_name,joined_at,last_seen)
      VALUES(?,?,?,?,?)
      ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
      first_name=excluded.first_name,last_seen=excluded.last_seen
    """, (user.id, user.username or "", user.first_name or "", stamp(), stamp()))

async def check_membership(user_id: int) -> tuple[bool, list[str]]:
    missing = []
    for channel in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(channel, user_id)
            if member.status in ("left", "kicked"):
                missing.append(channel)
        except Exception as e:
            log.warning("Membership check failed for %s: %s", channel, e)
            missing.append(channel)
    return not missing, missing

async def subscription_markup(missing: list[str]) -> InlineKeyboardMarkup:
    rows = []
    for channel in missing:
        name = channel if channel.startswith("@") else "Kanal"
        rows.append([InlineKeyboardButton(text=f"📢 {name} ga obuna bo‘lish", url=f"https://t.me/{channel.lstrip('@')}")])
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="checksub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def require_access(message: Message | CallbackQuery) -> bool:
    user = message.from_user
    if await setting("maintenance", "0") == "1" and not is_admin(user.id):
        text = "🛠 Bot vaqtincha texnik xizmatda. Keyinroq urinib ko‘ring."
        if isinstance(message, CallbackQuery):
            await message.answer(text, show_alert=True)
        else:
            await message.answer(text)
        return False
    row = await db.one("SELECT is_banned FROM users WHERE user_id=?", (user.id,))
    if row and row["is_banned"] and not is_admin(user.id):
        text = "⛔ Hisobingiz bloklangan."
        if isinstance(message, CallbackQuery):
            await message.answer(text, show_alert=True)
        else:
            await message.answer(text)
        return False
    if REQUIRED_CHANNELS and not is_admin(user.id):
        ok, missing = await check_membership(user.id)
        if not ok:
            markup = await subscription_markup(missing)
            text = "Botdan foydalanish uchun quyidagi kanallarga obuna bo‘ling:"
            if isinstance(message, CallbackQuery):
                await message.message.edit_text(text, reply_markup=markup)
                await message.answer()
            else:
                await message.answer(text, reply_markup=markup)
            return False
    return True

# ----------------------------- CATALOG ---------------------------------
async def game_card(game, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    title = html.escape(game["title"])
    desc = html.escape(game["description"] or "Tavsif mavjud emas")
    text = f"<b>{title}</b>\n\n{desc}"
    if game["version"]:
        text += f"\n\n📦 Versiya: {html.escape(game['version'])}"
    if game["size_text"]:
        text += f"\n💾 Hajmi: {html.escape(game['size_text'])}"
    text += f"\n⬇️ Yuklab olingan: {game['downloads']}"
    if game["is_vip"]:
        text += "\n💎 <b>VIP o‘yin</b>"
    kb = InlineKeyboardBuilder()
    if not game["is_vip"] or await is_vip(user_id) or is_admin(user_id):
        kb.button(text=f"{await em('download')} Yuklab olish", callback_data=f"download:{game['id']}")
    else:
        kb.button(text=f"{await em('vip')} VIP olish", callback_data="vip")
    kb.button(text="⭐ Sevimliga", callback_data=f"fav:{game['id']}")
    kb.button(text=f"{await em('back')} Orqaga", callback_data="catalog:0")
    kb.adjust(1,2)
    return text, kb.as_markup()

async def list_games(user_id: int, page: int = 0, mode: str = "catalog", category: str | None = None):
    where = "active=1"
    params: list[Any] = []
    order = "created_at DESC"
    if mode == "popular":
        order = "downloads DESC, created_at DESC"
    elif mode == "top":
        order = "downloads DESC"
    elif category:
        where += " AND category=?"
        params.append(category)
    rows = await db.all(f"SELECT * FROM games WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?", tuple(params + [PAGE_SIZE, page*PAGE_SIZE]))
    total_row = await db.one(f"SELECT COUNT(*) AS n FROM games WHERE {where}", tuple(params))
    total = total_row["n"] if total_row else 0
    kb = InlineKeyboardBuilder()
    for g in rows:
        vipmark = " 💎" if g["is_vip"] else ""
        kb.button(text=f"🎮 {g['title'][:35]}{vipmark}", callback_data=f"game:{g['id']}")
    kb.adjust(1)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text=f"{await em('prev')} Oldingi", callback_data=f"{mode}:{page-1}"))
    if (page+1)*PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text=f"Keyingi {await em('next')}", callback_data=f"{mode}:{page+1}"))
    if nav:
        kb.row(*nav)
    if mode == "catalog" and not category:
        cats = await db.all("SELECT DISTINCT category FROM games WHERE active=1 ORDER BY category")
        for c in cats:
            kb.button(text=f"{await em('category')} {c['category']}", callback_data=f"cat:{c['category']}")
        kb.adjust(1)
    kb.row(InlineKeyboardButton(text=f"{await em('back')} Bosh menyu", callback_data="home"))
    text = f"<b>{'Mashhur o‘yinlar' if mode=='popular' else 'Top o‘yinlar' if mode=='top' else 'O‘yinlar katalogi'}</b>\n"
    text += f"Jami: {total} ta o‘yin"
    return text, kb.as_markup()

async def deliver_game(user_id: int, game_id: int, target: Message):
    game = await db.one("SELECT * FROM games WHERE id=? AND active=1", (game_id,))
    if not game:
        await target.answer("Bu o‘yin topilmadi yoki o‘chirib yuborilgan.")
        return
    if game["is_vip"] and not (await is_vip(user_id) or is_admin(user_id)):
        await target.answer("💎 Bu o‘yin VIP foydalanuvchilar uchun.", reply_markup=await back_kb("vip"))
        return
    user = await db.one("SELECT downloads_today,download_day FROM users WHERE user_id=?", (user_id,))
    if not await is_vip(user_id) and not is_admin(user_id):
        used = user["downloads_today"] if user and user["download_day"] == day_key() else 0
        if used >= DAILY_DOWNLOAD_LIMIT:
            await target.answer(f"⏳ Bugungi bepul yuklab olish limiti ({DAILY_DOWNLOAD_LIMIT} ta) tugadi. VIP orqali cheksiz yuklab olishingiz mumkin.", reply_markup=await back_kb("vip"))
            return
        await db.execute("UPDATE users SET downloads_today=?,download_day=? WHERE user_id=?", (used+1, day_key(), user_id))
    try:
        await bot.send_document(user_id, game["apk_file_id"], caption=f"🎮 <b>{html.escape(game['title'])}</b>\n\nYuklab olish fayli tayyor. 📥")
        await db.execute("UPDATE games SET downloads=downloads+1 WHERE id=?", (game_id,))
        await db.execute("INSERT INTO downloads(user_id,game_id,created_at) VALUES(?,?,?)", (user_id, game_id, stamp()))
        await target.answer("✅ APK fayl Telegram orqali yuborildi. Chatni tekshiring!")
    except TelegramForbiddenError:
        await target.answer("Botga avval shaxsiy xabarda /start yuboring.")
    except Exception:
        log.exception("APK delivery failed")
        await target.answer("Fayl yuborishda xatolik yuz berdi. Admin bilan bog‘laning.")

# ----------------------------- START / MENUS ----------------------------
@router.message(CommandStart())
async def start(message: Message):
    await touch_user(message.from_user)
    if not await require_access(message):
        return
    first = html.escape(message.from_user.first_name or "foydalanuvchi")
    await message.answer(
        f"Assalomu alaykum, <b>{first}</b>! 🎮\n\n"
        "ModliOyinBot — o‘yinlarni topish va yuklab olish markazi.\n"
        "Kerakli bo‘limni tanlang:",
        reply_markup=await main_menu(message.from_user.id)
    )

@router.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer("🎮 O‘yin tanlang, ma’lumotini ko‘ring va Yuklab olish tugmasini bosing.\n"
                         "Oddiy foydalanuvchi uchun kuniga 5 ta yuklab olish mavjud.\n"
                         "VIP foydalanuvchilar cheksiz yuklab oladi.")

@router.callback_query(F.data == "home")
async def home(call: CallbackQuery):
    if not await require_access(call): return
    await call.message.edit_text("🎮 <b>ModliOyinBot</b>\n\nBo‘limni tanlang:", reply_markup=await main_menu(call.from_user.id))
    await call.answer()

@router.callback_query(F.data.startswith("catalog:"))
@router.callback_query(F.data.startswith("popular:"))
async def catalog(call: CallbackQuery):
    if not await require_access(call): return
    mode, page = call.data.split(":")
    text, kb = await list_games(call.from_user.id, int(page), mode)
    await call.message.edit_text(text, reply_markup=kb)
    await call.answer()

@router.callback_query(F.data == "top")
async def top(call: CallbackQuery):
    if not await require_access(call): return
    rows = await db.all("SELECT * FROM games WHERE active=1 ORDER BY downloads DESC LIMIT 10")
    if not rows:
        await call.answer("Hozircha o‘yinlar yo‘q.", show_alert=True); return
    kb = InlineKeyboardBuilder()
    for g in rows:
        kb.button(text=f"🏆 {g['title'][:40]} — {g['downloads']}", callback_data=f"game:{g['id']}")
    kb.button(text="⬅️ Bosh menyu", callback_data="home")
    kb.adjust(1)
    await call.message.edit_text("🏆 <b>TOP 10 o‘yin</b>", reply_markup=kb.as_markup())
    await call.answer()

@router.callback_query(F.data.startswith("cat:"))
async def category(call: CallbackQuery):
    cat = call.data[4:]
    text, kb = await list_games(call.from_user.id, 0, "catalog", cat)
    await call.message.edit_text(f"<b>{html.escape(cat)}</b>\n\n{text}", reply_markup=kb)
    await call.answer()

@router.callback_query(F.data.startswith("game:"))
async def show_game(call: CallbackQuery):
    if not await require_access(call): return
    game_id = int(call.data.split(":")[1])
    game = await db.one("SELECT * FROM games WHERE id=? AND active=1", (game_id,))
    if not game:
        await call.answer("O‘yin topilmadi.", show_alert=True); return
    text, kb = await game_card(game, call.from_user.id)
    try:
        if game["cover_file_id"]:
            await call.message.answer_photo(game["cover_file_id"], caption=text, reply_markup=kb)
        else:
            await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await call.message.answer(text, reply_markup=kb)
    await call.answer()

@router.callback_query(F.data.startswith("download:"))
async def download_cb(call: CallbackQuery):
    if not await require_access(call): return
    await deliver_game(call.from_user.id, int(call.data.split(":")[1]), call.message)
    await call.answer()

# ----------------------------- SEARCH / PROFILE ------------------------
@router.callback_query(F.data == "search")
async def search_start(call: CallbackQuery):
    await db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (f"search:{call.from_user.id}", "1"))
    await call.message.answer("🔎 O‘yin nomini yozing. Bekor qilish uchun /start bosing.")
    await call.answer()

@router.message(F.text)
async def text_router(message: Message):
    await touch_user(message.from_user)
    key = f"search:{message.from_user.id}"
    if await setting(key, "0") == "1":
        await set_setting(key, "0")
        q = message.text.strip()
        rows = await db.all("SELECT * FROM games WHERE active=1 AND (title LIKE ? OR description LIKE ?) ORDER BY downloads DESC LIMIT 20",
                            (f"%{q}%", f"%{q}%"))
        if not rows:
            await message.answer("😕 Hech narsa topilmadi. Boshqa nom bilan qidirib ko‘ring.")
            return
        kb = InlineKeyboardBuilder()
        for g in rows:
            kb.button(text=f"🎮 {g['title']}", callback_data=f"game:{g['id']}")
        kb.adjust(1)
        await message.answer(f"🔎 <b>Natijalar: {len(rows)}</b>", reply_markup=kb.as_markup())
        return

    if is_admin(message.from_user.id):
        state_key = f"admin_state:{message.from_user.id}"
        state = await setting(state_key, "")
        if state == "broadcast":
            rows = await db.all("SELECT user_id FROM users WHERE is_banned=0")
            sent = 0
            for r in rows:
                try:
                    await bot.send_message(r["user_id"], message.text)
                    sent += 1
                    await asyncio.sleep(0.04)
                except Exception:
                    pass
            await set_setting(state_key, "")
            await message.answer(f"📢 Xabar yuborildi: {sent}/{len(rows)}")
        elif state == "add_title":
            await set_setting(f"draft:{message.from_user.id}", json.dumps({"title":message.text.strip()}, ensure_ascii=False))
            await set_setting(state_key, "add_description")
            await message.answer("O‘yin tavsifini yuboring. Bo‘sh qoldirish uchun /skip_desc.")
        elif state == "add_description":
            data = json.loads(await setting(f"draft:{message.from_user.id}", "{}"))
            data["description"] = message.text
            await set_setting(f"draft:{message.from_user.id}", json.dumps(data, ensure_ascii=False))
            await set_setting(state_key, "add_category")
            await message.answer("Kategoriya nomini yuboring.")
        elif state == "add_category":
            data = json.loads(await setting(f"draft:{message.from_user.id}", "{}"))
            data["category"] = message.text.strip()
            await set_setting(f"draft:{message.from_user.id}", json.dumps(data, ensure_ascii=False))
            await set_setting(state_key, "add_vip")
            await message.answer("VIP o‘yinmi? 1 — ha, 0 — yo‘q.")
        elif state == "add_vip":
            if message.text.strip() not in ("0", "1"):
                await message.answer("Faqat 1 yoki 0 yuboring.")
                return
            data = json.loads(await setting(f"draft:{message.from_user.id}", "{}"))
            data["is_vip"] = int(message.text.strip())
            await set_setting(f"draft:{message.from_user.id}", json.dumps(data, ensure_ascii=False))
            await set_setting(state_key, "add_apk")
            await message.answer("Endi .apk faylni yuboring.")
        elif state == "emoji_key":
            if message.text not in DEFAULT_EMOJIS:
                await message.answer("Kalit topilmadi. Ro‘yxatdagi kalitni yuboring.")
                return
            await set_setting(f"emoji_selected:{message.from_user.id}", message.text)
            await set_setting(state_key, "emoji_value")
            await message.answer("Endi shu tugma uchun emoji yuboring.")

@router.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    row = await db.one("SELECT * FROM users WHERE user_id=?", (call.from_user.id,))
    vip = await is_vip(call.from_user.id)
    count = await db.one("SELECT COUNT(*) AS n FROM downloads WHERE user_id=?", (call.from_user.id,))
    vip_text = "Faol 💎" if vip else "Oddiy foydalanuvchi"
    await call.message.edit_text(
        f"👤 <b>Profil</b>\n\nID: <code>{call.from_user.id}</code>\n"
        f"Ism: {html.escape(call.from_user.first_name or '')}\n"
        f"Holat: {vip_text}\nYuklab olingan o‘yinlar: {count['n'] if count else 0}",
        reply_markup=await back_kb("home"))
    await call.answer()

@router.callback_query(F.data == "favorites")
async def favorites(call: CallbackQuery):
    await call.message.edit_text("⭐ Sevimlilar funksiyasi keyingi versiyada yoqiladi.", reply_markup=await back_kb())
    await call.answer()

@router.callback_query(F.data.startswith("fav:"))
async def fav(call: CallbackQuery):
    await call.answer("Sevimlilar ro‘yxati keyingi yangilanishda qo‘shiladi.", show_alert=True)

# ----------------------------- VIP / PAYMENTS --------------------------
@router.callback_query(F.data == "vip")
async def vip_page(call: CallbackQuery):
    vip = await is_vip(call.from_user.id)
    kb = InlineKeyboardBuilder()
    if not vip:
        kb.button(text="💳 To‘lov chekini yuborish", callback_data="vip:receipt")
    if SUPPORT_USERNAME:
        kb.button(text="💬 Admin bilan bog‘lanish", url=f"https://t.me/{SUPPORT_USERNAME}")
    kb.button(text="⬅️ Bosh menyu", callback_data="home")
    kb.adjust(1)
    await call.message.edit_text(
        f"💎 <b>VIP obuna</b>\n\n{VIP_PRICE_TEXT}\n\n"
        "VIP imkoniyatlari:\n• Cheksiz yuklab olish\n• VIP o‘yinlarga kirish\n• Reklamasiz foydalanish\n\n"
        + ("Sizda VIP faol." if vip else "To‘lov chekini yuboring, admin tekshiradi."),
        reply_markup=kb.as_markup())
    await call.answer()

@router.callback_query(F.data == "vip:receipt")
async def vip_receipt(call: CallbackQuery):
    await set_setting(f"receipt_wait:{call.from_user.id}", "1")
    await call.message.answer("🧾 To‘lov chekini rasm ko‘rinishida yuboring.")
    await call.answer()

@router.message(F.photo)
async def receipt_photo(message: Message):
    key = f"receipt_wait:{message.from_user.id}"
    if await setting(key, "0") != "1":
        return
    await set_setting(key, "0")
    photo_id = message.photo[-1].file_id
    cur = await db.execute("INSERT INTO payments(user_id,photo_file_id,created_at) VALUES(?,?,?)",
                           (message.from_user.id, photo_id, stamp()))
    payment_id = cur.lastrowid
    await message.answer("✅ Chek adminlarga yuborildi. Tekshiruv natijasini kuting.")
    for admin in await get_admin_ids():
        try:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"payok:{payment_id}"),
                InlineKeyboardButton(text="❌ Rad etish", callback_data=f"payno:{payment_id}")
            ]])
            await bot.send_photo(admin, photo_id, caption=f"💳 VIP to‘lov #{payment_id}\nUser: <code>{message.from_user.id}</code>", reply_markup=kb)
        except Exception:
            log.exception("Could not forward receipt to admin")

async def get_admin_ids() -> set[int]:
    ids = set(ADMIN_IDS)
    rows = await db.all("SELECT user_id FROM admins")
    ids.update(r["user_id"] for r in rows)
    return ids

@router.callback_query(F.data.startswith("payok:"))
async def payment_approve(call: CallbackQuery):
    if not is_admin(call.from_user.id): return await call.answer("Ruxsat yo‘q", show_alert=True)
    pid = int(call.data.split(":")[1])
    p = await db.one("SELECT * FROM payments WHERE id=? AND status='pending'", (pid,))
    if not p: return await call.answer("To‘lov allaqachon ko‘rib chiqilgan.", show_alert=True)
    until = (now() + timedelta(days=30)).isoformat(timespec="seconds")
    await db.execute("UPDATE users SET vip_until=? WHERE user_id=?", (until, p["user_id"]))
    await db.execute("UPDATE payments SET status='approved',reviewed_by=?,reviewed_at=? WHERE id=?", (call.from_user.id, stamp(), pid))
    await bot.send_message(p["user_id"], "🎉 To‘lov tasdiqlandi! Sizga 30 kunlik VIP berildi.")
    await call.message.edit_caption((call.message.caption or "") + "\n\n✅ Tasdiqlandi")
    await call.answer("VIP faollashtirildi.")

@router.callback_query(F.data.startswith("payno:"))
async def payment_reject(call: CallbackQuery):
    if not is_admin(call.from_user.id): return await call.answer("Ruxsat yo‘q", show_alert=True)
    pid = int(call.data.split(":")[1])
    p = await db.one("SELECT * FROM payments WHERE id=? AND status='pending'", (pid,))
    if not p: return await call.answer("To‘lov topilmadi.", show_alert=True)
    await db.execute("UPDATE payments SET status='rejected',reviewed_by=?,reviewed_at=? WHERE id=?", (call.from_user.id, stamp(), pid))
    await bot.send_message(p["user_id"], "❌ To‘lov cheki rad etildi. Admin bilan bog‘laning.")
    await call.message.edit_caption((call.message.caption or "") + "\n\n❌ Rad etildi")
    await call.answer("Rad etildi.")

# ----------------------------- ADMIN: ADD APK --------------------------
@router.callback_query(F.data == "admin")
async def admin_open(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Adminlar uchun.", show_alert=True)
    await call.message.edit_text("⚙️ <b>Admin panel</b>\nKerakli bo‘limni tanlang:", reply_markup=await admin_menu())
    await call.answer()

@router.callback_query(F.data.startswith("adm:"))
async def admin_actions(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Ruxsat yo‘q.", show_alert=True)
    action = call.data.split(":")[1]
    if action == "add_game":
        await set_setting(f"admin_state:{call.from_user.id}", "add_title")
        await call.message.answer("O‘yin nomini yuboring.")
    elif action == "delete_game":
        rows = await db.all("SELECT id,title FROM games WHERE active=1 ORDER BY id DESC LIMIT 30")
        kb = InlineKeyboardBuilder()
        for g in rows:
            kb.button(text=f"🗑 {g['title'][:35]}", callback_data=f"delgame:{g['id']}")
        kb.button(text="⬅️ Admin panel", callback_data="admin")
        kb.adjust(1)
        await call.message.edit_text("O‘chirish uchun o‘yinni tanlang:", reply_markup=kb.as_markup())
    elif action == "stats":
        u = await db.one("SELECT COUNT(*) n FROM users")
        g = await db.one("SELECT COUNT(*) n FROM games WHERE active=1")
        d = await db.one("SELECT COUNT(*) n FROM downloads")
        v = await db.one("SELECT COUNT(*) n FROM users WHERE vip_until>?", (stamp(),))
        await call.message.edit_text(f"📊 <b>Statistika</b>\nFoydalanuvchilar: {u['n']}\nO‘yinlar: {g['n']}\nYuklab olishlar: {d['n']}\nVIP: {v['n']}", reply_markup=await back_kb("admin"))
    elif action == "users":
        u = await db.one("SELECT COUNT(*) n FROM users")
        await call.message.edit_text(f"👥 Jami foydalanuvchilar: {u['n']}\nBloklash/boshqarish uchun user ID yuborish imkoniyati admin buyruqlarida mavjud.", reply_markup=await back_kb("admin"))
    elif action == "payments":
        rows = await db.all("SELECT * FROM payments ORDER BY id DESC LIMIT 10")
        text = "💳 <b>Oxirgi to‘lovlar</b>\n"
        for p in rows: text += f"\n#{p['id']} — {p['user_id']} — {p['status']}"
        await call.message.edit_text(text, reply_markup=await back_kb("admin"))
    elif action == "viplist":
        rows = await db.all("SELECT user_id,vip_until FROM users WHERE vip_until>? ORDER BY vip_until", (stamp(),))
        text = "💎 <b>Faol VIP foydalanuvchilar</b>\n" + ("\n".join(f"{r['user_id']} — {r['vip_until']}" for r in rows) or "Hozircha yo‘q")
        await call.message.edit_text(text, reply_markup=await back_kb("admin"))
    elif action == "emoji":
        await set_setting(f"admin_state:{call.from_user.id}", "emoji_key")
        keys = ", ".join(sorted(DEFAULT_EMOJIS))
        await call.message.answer(f"Tugma kalitini yuboring.\nMavjud kalitlar:\n<code>{keys}</code>")
    elif action == "backup":
        await create_backup(call.message)
    elif action == "maintenance":
        current = await setting("maintenance", "0")
        await set_setting("maintenance", "0" if current == "1" else "1")
        await call.message.edit_text("Texnik tanaffus: " + ("YOQILDI" if current == "0" else "O‘CHIRILDI"), reply_markup=await back_kb("admin"))
    elif action == "broadcast":
        await set_setting(f"admin_state:{call.from_user.id}", "broadcast")
        await call.message.answer("Barcha foydalanuvchilarga yuboriladigan matnni yuboring.")
    elif action == "admins":
        rows = await db.all("SELECT user_id FROM admins")
        await call.message.edit_text("Qo‘shimcha adminlar: " + (", ".join(str(r["user_id"]) for r in rows) or "yo‘q") + "\nAdmin qo‘shish: /addadmin ID\nO‘chirish: /deladmin ID", reply_markup=await back_kb("admin"))
    elif action == "channels":
        await call.message.edit_text("Majburiy kanallar Render Environment'dagi REQUIRED_CHANNELS orqali belgilanadi.\nMasalan: @kanal1,@kanal2", reply_markup=await back_kb("admin"))
    else:
        await call.answer("Bo‘lim hali sozlanmoqda.", show_alert=True)
    await call.answer()

@router.message(F.document)
async def admin_document(message: Message):
    if not is_admin(message.from_user.id):
        return
    state = await setting(f"admin_state:{message.from_user.id}", "")
    if state == "add_apk":
        data = json.loads(await setting(f"draft:{message.from_user.id}", "{}"))
        doc = message.document
        if not doc.file_name.lower().endswith(".apk"):
            await message.answer("Faqat .apk fayl yuboring."); return
        data["apk_file_id"] = doc.file_id
        await set_setting(f"draft:{message.from_user.id}", json.dumps(data, ensure_ascii=False))
        await set_setting(f"admin_state:{message.from_user.id}", "add_cover")
        await message.answer("APK qabul qilindi. Endi poster rasmini yuboring yoki /skip yozing.")
    elif state == "add_cover":
        data = json.loads(await setting(f"draft:{message.from_user.id}", "{}"))
        data["cover_file_id"] = message.document.file_id
        await finish_game_add(message, data)

@router.message(Command("skip"))
async def skip_cover(message: Message):
    if not is_admin(message.from_user.id): return
    state = await setting(f"admin_state:{message.from_user.id}", "")
    if state == "add_cover":
        data = json.loads(await setting(f"draft:{message.from_user.id}", "{}"))
        await finish_game_add(message, data)

async def finish_game_add(message: Message, data: dict):
    await db.execute("""INSERT INTO games(title,description,category,apk_file_id,cover_file_id,version,size_text,is_vip,created_at,added_by)
      VALUES(?,?,?,?,?,?,?,?,?,?)""",
      (data["title"], data.get("description",""), data.get("category","Boshqa"),
       data["apk_file_id"], data.get("cover_file_id"), data.get("version",""),
       data.get("size_text",""), int(data.get("is_vip",0)), stamp(), message.from_user.id))
    await set_setting(f"admin_state:{message.from_user.id}", "")
    await set_setting(f"draft:{message.from_user.id}", "{}")
    await message.answer("✅ O‘yin katalogga qo‘shildi. APK Telegram file_id orqali saqlandi.")

@router.message(Command("skip_desc"))
async def skip_desc(message: Message):
    if not is_admin(message.from_user.id): return
    if await setting(f"admin_state:{message.from_user.id}", "") != "add_description": return
    data = json.loads(await setting(f"draft:{message.from_user.id}", "{}"))
    data["description"] = ""
    await set_setting(f"draft:{message.from_user.id}", json.dumps(data, ensure_ascii=False))
    await set_setting(f"admin_state:{message.from_user.id}", "add_category")
    await message.answer("Kategoriya nomini yuboring.")

@router.callback_query(F.data.startswith("delgame:"))
async def delete_game(call: CallbackQuery):
    if not is_admin(call.from_user.id): return await call.answer("Ruxsat yo‘q", show_alert=True)
    gid = int(call.data.split(":")[1])
    await db.execute("UPDATE games SET active=0 WHERE id=?", (gid,))
    await call.message.edit_text("🗑 O‘yin katalogdan olib tashlandi (ma’lumotlar bazasida saqlanib qoldi).", reply_markup=await back_kb("admin"))
    await call.answer()

# ----------------------------- ADMIN COMMANDS ---------------------------
@router.message(Command("addadmin"))
async def add_admin(message: Message):
    if message.from_user.id != OWNER_ID:
        return await message.answer("Faqat bot egasi.")
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("Foydalanish: /addadmin USER_ID")
    await db.execute("INSERT OR IGNORE INTO admins(user_id,added_by,created_at) VALUES(?,?,?)", (int(parts[1]), message.from_user.id, stamp()))
    await message.answer("✅ Admin qo‘shildi.")

@router.message(Command("deladmin"))
async def del_admin(message: Message):
    if message.from_user.id != OWNER_ID:
        return await message.answer("Faqat bot egasi.")
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("Foydalanish: /deladmin USER_ID")
    await db.execute("DELETE FROM admins WHERE user_id=?", (int(parts[1]),))
    await message.answer("✅ Admin o‘chirildi.")

@router.message(Command("vip"))
async def grant_vip(message: Message):
    if not is_admin(message.from_user.id): return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        return await message.answer("Foydalanish: /vip USER_ID [kun]")
    uid = int(parts[1]); days = int(parts[2]) if len(parts)>2 and parts[2].isdigit() else 30
    until = (now()+timedelta(days=max(1,days))).isoformat(timespec="seconds")
    await db.execute("UPDATE users SET vip_until=? WHERE user_id=?", (until, uid))
    await message.answer(f"💎 {uid} foydalanuvchiga {days} kun VIP berildi.")

@router.message(Command("ban"))
async def ban_user(message: Message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p)!=2 or not p[1].isdigit(): return await message.answer("/ban USER_ID")
    await db.execute("UPDATE users SET is_banned=1 WHERE user_id=?", (int(p[1]),))
    await message.answer("Foydalanuvchi bloklandi.")

@router.message(Command("unban"))
async def unban_user(message: Message):
    if not is_admin(message.from_user.id): return
    p = message.text.split()
    if len(p)!=2 or not p[1].isdigit(): return await message.answer("/unban USER_ID")
    await db.execute("UPDATE users SET is_banned=0 WHERE user_id=?", (int(p[1]),))
    await message.answer("Blokdan chiqarildi.")

# ----------------------------- BACKUP / RESTORE -------------------------
async def create_backup(message: Message | None = None):
    if not BACKUP_CHAT_ID:
        if message: await message.answer("⚠️ BACKUP_CHAT_ID sozlanmagan. Render Environment'ga backup kanal ID sini kiriting.")
        return
    async with db.lock:
        db.conn.commit()
        source = DB_PATH
        tmp = Path(tempfile.gettempdir()) / f"modlioyinbot-backup-{int(time.time())}.sqlite3"
        shutil.copy2(source, tmp)
    try:
        await bot.send_document(BACKUP_CHAT_ID, FSInputFile(tmp, filename=f"modlioyinbot-backup-{day_key()}.sqlite3"),
                                caption=f"🗄 ModliOyinBot avtomatik backup\nVaqt: {stamp()}\nDB: SQLite")
        if message: await message.answer("✅ Backup Telegram kanaliga yuborildi.")
    except Exception:
        log.exception("Backup upload failed")
        if message: await message.answer("❌ Backup yuborilmadi. Kanal ID va bot adminligini tekshiring.")
    finally:
        tmp.unlink(missing_ok=True)

@router.message(Command("backup"))
async def backup_cmd(message: Message):
    if is_admin(message.from_user.id): await create_backup(message)

@router.message(Command("restore"))
async def restore_help(message: Message):
    if is_admin(message.from_user.id):
        await message.answer("Tiklash: backup kanalidan .sqlite3 faylini botga document qilib yuboring. Eslatma: tiklashdan oldin hozirgi bazaning nusxasi olinadi.")

# ----------------------------- MEMBERSHIP / BOARDS ----------------------
@router.callback_query(F.data == "checksub")
async def checksub(call: CallbackQuery):
    ok, missing = await check_membership(call.from_user.id)
    if ok:
        await call.message.edit_text("✅ Obuna tasdiqlandi. /start ni bosing.", reply_markup=await back_kb("home"))
    else:
        await call.answer("Hali barcha kanallarga obuna bo‘lmagansiz.", show_alert=True)

@router.callback_query(F.data.startswith("board:"))
async def board_menu(call: CallbackQuery):
    game = call.data.split(":")[1]
    label = "Shaxmat" if game == "chess" else "Shashka"
    await call.message.edit_text(
        f"{'♟️' if game=='chess' else '🔴'} <b>{label}</b>\n\n"
        "Onlayn do‘st bilan yoki botga qarshi o‘ynash rejimi keyingi bosqichda ulanadi. "
        "Bu bo‘lim uchun alohida o‘yin mexanikasi va Web App kerak bo‘ladi.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🤖 Botga qarshi", callback_data=f"boardbot:{game}")],
            [InlineKeyboardButton(text="👥 Do‘st bilan", callback_data=f"boardfriend:{game}")],
            [InlineKeyboardButton(text="⬅️ Bosh menyu", callback_data="home")]
        ]))
    await call.answer()

@router.callback_query(F.data.startswith("boardbot:"))
@router.callback_query(F.data.startswith("boardfriend:"))
async def board_coming(call: CallbackQuery):
    await call.answer("O‘yin taxtasi Web App bosqichida yaratiladi.", show_alert=True)

# ----------------------------- AUTO BACKUP / STARTUP --------------------
async def periodic_backup():
    interval = int(os.getenv("BACKUP_INTERVAL_HOURS", "24"))
    while True:
        await asyncio.sleep(max(1, interval) * 3600)
        await create_backup()

async def main():
    await bot.set_my_commands([
        BotCommand(command="start", description="Botni boshlash"),
        BotCommand(command="help", description="Yordam"),
        BotCommand(command="backup", description="Backup olish (admin)"),
        BotCommand(command="addadmin", description="Admin qo‘shish (egasi)"),
        BotCommand(command="vip", description="VIP berish (admin)"),
    ])
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    asyncio.create_task(periodic_backup())
    log.info("ModliOyinBot started; database=%s", DB_PATH)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await db.close()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
