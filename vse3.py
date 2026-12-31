import asyncio
import difflib
import html
import logging
import os
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import aiosqlite
import webapp
import extras
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import WebAppInfo
from aiogram.types import (
    BufferedInputFile,
    BusinessMessagesDeleted,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ==================== КОНФИГУРАЦИЯ ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬТЕ_ВАШ_BOT_TOKEN_СЮДА")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))  # Укажите ваш числовой Telegram ID
DB_PATH = os.getenv("DB_PATH", "vsevidyashiy.db")
MEDIA_DIR = Path(os.getenv("MEDIA_DIR", "saved_media"))
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
PORT = int(os.getenv("PORT", "8080"))

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("VSEVIDYASHIY")

# Инициализация бота и диспетчера
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)


# ==================== СОСТОЯНИЯ FSM ====================
class ArchiveStates(StatesGroup):
    search_text = State()
    search_sender = State()
    search_date = State()


class AutoReplyStates(StatesGroup):
    add_mode = State()
    add_keyword = State()
    add_response = State()
    add_schedule = State()
    edit_response = State()


class AdminStates(StatesGroup):
    search_user = State()
    broadcast_content = State()
    broadcast_confirm = State()


# ==================== БАЗА ДАННЫХ ====================
async def init_db() -> None:
    """Создаёт все необходимые таблицы в SQLite."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                created_at TEXT NOT NULL,
                last_active TEXT NOT NULL,
                is_banned INTEGER DEFAULT 0,
                catcher_enabled INTEGER DEFAULT 1,
                archive_enabled INTEGER DEFAULT 1,
                autoreply_enabled INTEGER DEFAULT 0,
                onetime_enabled INTEGER DEFAULT 1,
                notify_edits INTEGER DEFAULT 1,
                notify_deletes INTEGER DEFAULT 1,
                keep_media INTEGER DEFAULT 1,
                business_connection_id TEXT
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                chat_title TEXT,
                tg_message_id INTEGER NOT NULL,
                sender_id INTEGER,
                sender_name TEXT,
                msg_type TEXT NOT NULL,
                text TEXT,
                media_path TEXT,
                file_id TEXT,
                is_onetime INTEGER DEFAULT 0,
                is_deleted INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                edited_at TEXT,
                business_connection_id TEXT
            );

            CREATE TABLE IF NOT EXISTS message_edits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_db_id INTEGER NOT NULL,
                old_text TEXT,
                new_text TEXT,
                edited_at TEXT NOT NULL,
                FOREIGN KEY (message_db_id) REFERENCES messages (id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS autoreplies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                mode TEXT NOT NULL,          -- exact | keyword | any | schedule
                keyword TEXT DEFAULT '',
                response_text TEXT NOT NULL,
                schedule_start TEXT DEFAULT '00:00',
                schedule_end TEXT DEFAULT '23:59',
                is_active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS autoreply_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                rule_id INTEGER NOT NULL,
                sent_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS errors_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                error_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        defaults = {
            "maintenance": "0",
            "global_catcher": "1",
            "global_archive": "1",
            "global_autoreply": "1",
            "global_onetime": "1",
        }
        for k, v in defaults.items():
            await db.execute(
                "INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)", (k, v)
            )
        await db.commit()


async def get_bot_setting(key: str, default: str = "1") -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT value FROM bot_settings WHERE key = ?", (key,))
        row = await cur.fetchone()
        return row[0] if row else default


async def set_bot_setting(key: str, value: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await db.commit()


async def log_error(err: str) -> None:
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO errors_log (error_text, created_at) VALUES (?, ?)",
                (err[:2000], datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
            await db.commit()
    except Exception:
        pass


async def ensure_user(user_id: int, username: Optional[str], full_name: str) -> Dict[str, Any]:
    """Регистрирует пользователя или обновляет его активность."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        if not row:
            await db.execute(
                """
                INSERT INTO users (user_id, username, full_name, created_at, last_active)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, username or "", full_name, now, now),
            )
            await db.commit()
            cur = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cur.fetchone()
        else:
            await db.execute(
                "UPDATE users SET username = ?, full_name = ?, last_active = ? WHERE user_id = ?",
                (username or "", full_name, now, user_id),
            )
            await db.commit()
        return dict(row)


async def get_user_by_business_conn(conn_id: str) -> Optional[Dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM users WHERE business_connection_id = ?", (conn_id,)
        )
        row = await cur.fetchone()
        return dict(row) if row else None


# ==================== КЛАВИАТУРЫ ====================
def main_menu_kb() -> InlineKeyboardMarkup:
    mini = [[InlineKeyboardButton(text="✨️открыть приложение", web_app=WebAppInfo(url=f"{PUBLIC_URL}/app"))]] if PUBLIC_URL.startswith("https://") else []
    return InlineKeyboardMarkup(inline_keyboard=mini + [[InlineKeyboardButton(text="🤨что за бот?", callback_data="about")]])


def back_to_menu_kb(extra_rows: Optional[List[List[InlineKeyboardButton]]] = None) -> InlineKeyboardMarkup:
    rows = extra_rows[:] if extra_rows else []
    rows.append([InlineKeyboardButton(text="🏠 на главную", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ==================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ====================
def format_diff(old_text: str, new_text: str) -> str:
    """Формирует наглядную разницу между старым и новым текстом."""
    old_lines = (old_text or "").splitlines()
    new_lines = (new_text or "").splitlines()
    diff = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=0))
    if not diff:
        return "Без текстовых изменений"
    cleaned = [line for line in diff[2:]]
    return html.escape("\n".join(cleaned)[:1000])


def detect_message_content(msg: Message) -> Dict[str, Any]:
    """Определяет тип сообщения, текст, file_id и признак одноразового/защищённого медиа."""
    text = msg.text or msg.caption or ""
    msg_type = "text"
    file_id = None
    ext = ""
    is_onetime = 0

    if getattr(msg, "has_protected_content", False):
        is_onetime = 1

    if msg.photo:
        msg_type = "photo"
        file_id = msg.photo[-1].file_id
        ext = ".jpg"
    elif msg.video:
        msg_type = "video"
        file_id = msg.video.file_id
        ext = ".mp4"
    elif msg.voice:
        msg_type = "voice"
        file_id = msg.voice.file_id
        ext = ".ogg"
    elif msg.video_note:
        msg_type = "video_note"
        file_id = msg.video_note.file_id
        ext = ".mp4"
    elif msg.document:
        msg_type = "document"
        file_id = msg.document.file_id
        name = msg.document.file_name or "file.bin"
        ext = Path(name).suffix or ".bin"
    elif msg.sticker:
        msg_type = "sticker"
        file_id = msg.sticker.file_id
        ext = ".webp"
    elif msg.audio:
        msg_type = "audio"
        file_id = msg.audio.file_id
        ext = ".mp3"

    if getattr(msg, "has_media_spoiler", False) and msg_type in ("photo", "video"):
        is_onetime = 1

    return {
        "msg_type": msg_type,
        "text": text,
        "file_id": file_id,
        "ext": ext,
        "is_onetime": is_onetime,
    }


async def download_media_safely(file_id: str, owner_id: int, ext: str) -> Optional[str]:
    """Скачивает доступное медиа в папку пользователя."""
    try:
        user_dir = MEDIA_DIR / str(owner_id)
        user_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
        dest = user_dir / filename
        tg_file = await bot.get_file(file_id)
        await bot.download_file(tg_file.file_path, destination=dest)
        return str(dest)
    except Exception as e:
        logger.warning("Не удалось скачать медиа: %s", e)
        return None


SEND_MEDIA_MAP = {
    "photo": "send_photo",
    "video": "send_video",
    "video_note": "send_video_note",
    "voice": "send_voice",
    "audio": "send_audio",
    "document": "send_document",
    "sticker": "send_sticker",
}

EXT_MAP = {
    "photo": "jpg",
    "video": "mp4",
    "video_note": "mp4",
    "voice": "ogg",
    "audio": "mp3",
    "document": "bin",
    "sticker": "webp",
}


async def send_media_smart(
    chat_id: int, msg_type: str, file_id: Optional[str], caption: str, media_path: Optional[str] = None
) -> None:
    """
    Умная отправка медиа:
    1) Пробует локальный файл на диске если есть.
    2) Пробует по file_id.
    3) Если TelegramBadRequest (например SelfDestructingPhoto / FILE_REFERENCE_EXPIRED) —
       скачивает через bot.download(file_id) и перезаливает как BufferedInputFile.
    """
    method_name = SEND_MEDIA_MAP.get(msg_type)
    if not method_name:
        await bot.send_message(chat_id, caption)
        return

    fn = getattr(bot, method_name)
    nocap = msg_type in ("video_note", "sticker")
    if nocap:
        await bot.send_message(chat_id, caption)

    async def _send(file_obj: Any) -> None:
        if nocap:
            await fn(chat_id, file_obj)
        else:
            await fn(chat_id, file_obj, caption=caption)

    if media_path and Path(media_path).exists():
        try:
            await _send(FSInputFile(media_path))
            return
        except Exception as e:
            logger.warning("local media send failed: %s", e)

    if not file_id:
        await bot.send_message(chat_id, caption)
        return

    try:
        await _send(file_id)
    except TelegramBadRequest:
        try:
            buf = await bot.download(file_id)
            ext = EXT_MAP.get(msg_type, "bin")
            await _send(BufferedInputFile(buf.read(), f"media.{ext}"))
        except Exception as e:
            logger.warning("fallback download failed: %s", e)
            if not nocap:
                await bot.send_message(chat_id, f"{caption}\n\n<i>(не смог вытащить сам файл, тг зажал)</i>")
    except Exception as e:
        logger.warning("send_media_smart error: %s", e)
        if not nocap:
            await bot.send_message(chat_id, caption)


async def check_maintenance(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return False
    return await get_bot_setting("maintenance", "0") == "1"


async def send_main_menu(target: Message | CallbackQuery, edit: bool = False) -> None:
    text = (
        "👁 <b>всевидящий бот))))</b>\n\n"
        "йоу, это твой бесплатный бро для переписок.\n"
        "ловлю удалёнки, правки, одноразовые фотки (по реплаю!) и отвечаю за тебя пока ты чиллишь.\n"
        "никаких подписок и платного мусора, всё по-братски 😉"
    )
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=main_menu_kb())
        except Exception:
            await target.message.answer(text, reply_markup=main_menu_kb())
        await target.answer()
    else:
        await target.answer(text, reply_markup=main_menu_kb())


# ==================== КОМАНДА /START ====================
ABOUT = (
    "👁 <b>Всевидящий</b> помогает с перепиской.\n\n"
    "🗑 <b>Удалённое и изменённое.</b> Покажу, что собеседник стёр или переписал.\n\n"
    "🤖 <b>Автоответчик.</b> Отвечу по вашим правилам или с помощью ИИ.\n\n"
    "✨ <b>Анимации.</b> Подарки, торты и сцены прямо в чат: напишите <code>.подарок</code> или <code>.лавю</code>.\n\n"
    "💬 <b>ИИ-помощник.</b> Подскажет, что ответить, и расскажет о ваших чатах.\n\n"
    "<b>Как начать:</b> Настройки Telegram → Telegram для бизнеса → Чат-боты → добавьте этого бота.\n\n"
    "🔒 Переписка сохраняется на сервере бота, а для ответов ИИ передаётся в OpenRouter."
)


@router.callback_query(F.data == "about")
async def cb_about(call: CallbackQuery) -> None:
    await call.message.answer(ABOUT, reply_markup=main_menu_kb())
    await call.answer()


@router.pre_checkout_query()
async def pre_checkout(query) -> None:
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def paid(message: Message) -> None:
    key = f"stars:{message.from_user.id}"
    await extras.put(key, (await extras.opt(key) or 0) + message.successful_payment.total_amount)
    await message.answer("🪙 Монетка долетела, спасибо!")


@router.message(Command("paysupport"))
async def paysupport(message: Message) -> None:
    await message.answer("По вопросам оплаты: приложение → Меню → Помощь.")


@router.message(F.chat.id == ADMIN_ID, F.reply_to_message.text.startswith("#sup"))
async def support_reply(message: Message) -> None:
    uid = int(message.reply_to_message.text.split()[0][4:])
    await message.copy_to(uid)
    await message.answer("Ответ отправлен.")


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    user = await ensure_user(
        message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    if user["is_banned"]:
        await message.answer("⛔ Ваш доступ к боту ограничен администратором.")
        return
    if await check_maintenance(message.from_user.id):
        await message.answer("🛠 Бот временно на техническом обслуживании. Попробуйте позже.")
        return
    if not await extras.send_welcome(message, main_menu_kb()):
        await send_main_menu(message)


@router.callback_query(F.data == "menu:main")
async def cb_main_menu(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await send_main_menu(call)


# ==================== 1. ЛОВЕЦ СООБЩЕНИЙ ====================
@router.callback_query(F.data == "menu:catcher")
async def cb_catcher(call: CallbackQuery) -> None:
    user = await ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)
    status = "✅ пашет" if user["catcher_enabled"] else "❌ на паузе"
    biz_status = "🟢 приконнекчен" if user["business_connection_id"] else "⚪ не привязан"

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM message_edits me "
            "JOIN messages m ON m.id = me.message_db_id WHERE m.owner_id = ?",
            (call.from_user.id,),
        )
        edits_count = (await cur.fetchone())[0]
        cur = await db.execute(
            "SELECT COUNT(*) FROM messages WHERE owner_id = ? AND is_deleted = 1",
            (call.from_user.id,),
        )
        dels_count = (await cur.fetchone())[0]

    text = (
        "📡 <b>ловец сообщений</b>\n\n"
        f"статус: <b>{status}</b>\n"
        f"тг бизнес: <b>{biz_status}</b>\n"
        f"поймано правок: <b>{edits_count}</b>\n"
        f"поймано удалёнок: <b>{dels_count}</b>\n\n"
        "💡 <i>чтобы я палил личку:</i> настройки тг → telegram для бизнеса → чат-боты → кидай меня туда."
    )
    kb = back_to_menu_kb([
        [InlineKeyboardButton(text="🔄 вкл/выкл ловца", callback_data="catcher:toggle")],
        [
            InlineKeyboardButton(text="✏️ история правок", callback_data="catcher:edits"),
            InlineKeyboardButton(text="🗑 удалёнки", callback_data="catcher:deleted"),
        ],
    ])
    await call.message.edit_text(text, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data == "catcher:toggle")
async def cb_catcher_toggle(call: CallbackQuery) -> None:
    user = await ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)
    new_val = 0 if user["catcher_enabled"] else 1
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET catcher_enabled = ? WHERE user_id = ?",
            (new_val, call.from_user.id),
        )
        await db.commit()
    await cb_catcher(call)


@router.callback_query(F.data == "catcher:edits")
async def cb_catcher_edits(call: CallbackQuery) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT m.sender_name, m.chat_title, me.old_text, me.new_text, me.edited_at
            FROM message_edits me
            JOIN messages m ON m.id = me.message_db_id
            WHERE m.owner_id = ?
            ORDER BY me.id DESC LIMIT 10
            """,
            (call.from_user.id,),
        )
        rows = await cur.fetchall()

    if not rows:
        text = "✏️ <b>История изменений пуста.</b>"
    else:
        parts = ["✏️ <b>Последние изменения:</b>\n"]
        for r in rows:
            parts.append(
                f"🕒 {r['edited_at']} | <b>{html.escape(r['sender_name'] or 'Неизвестно')}</b> "
                f"({html.escape(r['chat_title'] or 'Чат')})\n"
                f"<s>{html.escape((r['old_text'] or '')[:150])}</s>\n"
                f"➡️ {html.escape((r['new_text'] or '')[:150])}\n"
            )
        text = "\n".join(parts)

    await call.message.edit_text(
        text,
        reply_markup=back_to_menu_kb(
            [[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:catcher")]]
        ),
    )
    await call.answer()


@router.callback_query(F.data == "catcher:deleted")
async def cb_catcher_deleted(call: CallbackQuery) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """
            SELECT sender_name, chat_title, text, msg_type, created_at
            FROM messages
            WHERE owner_id = ? AND is_deleted = 1
            ORDER BY id DESC LIMIT 10
            """,
            (call.from_user.id,),
        )
        rows = await cur.fetchall()

    if not rows:
        text = "🗑 <b>Удалённых сообщений пока нет.</b>"
    else:
        parts = ["🗑 <b>Последние удалённые сообщения:</b>\n"]
        for r in rows:
            body = r["text"] or f"[{r['msg_type']}]"
            parts.append(
                f"🕒 {r['created_at']} | <b>{html.escape(r['sender_name'] or 'Неизвестно')}</b> "
                f"({html.escape(r['chat_title'] or 'Чат')})\n"
                f"💬 {html.escape(body[:200])}\n"
            )
        text = "\n".join(parts)

    await call.message.edit_text(
        text,
        reply_markup=back_to_menu_kb(
            [[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:catcher")]]
        ),
    )
    await call.answer()


# ==================== 2. АРХИВ СООБЩЕНИЙ ====================
@router.callback_query(F.data == "menu:archive")
async def cb_archive(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM messages WHERE owner_id = ?", (call.from_user.id,)
        )
        total = (await cur.fetchone())[0]
        cur = await db.execute(
            "SELECT COUNT(*) FROM messages WHERE owner_id = ? AND file_id IS NOT NULL",
            (call.from_user.id,),
        )
        media_cnt = (await cur.fetchone())[0]

    text = (
        "📁 <b>АРХИВ СООБЩЕНИЙ</b>\n\n"
        f"Всего записей: <b>{total}</b>\n"
        f"С медиафайлами: <b>{media_cnt}</b>\n\n"
        "Все сообщения изолированы: доступ есть только у вас."
    )
    kb = back_to_menu_kb([
        [
            InlineKeyboardButton(text="🕒 Последние", callback_data="arch:recent"),
            InlineKeyboardButton(text="🖼 Медиа", callback_data="arch:media"),
        ],
        [
            InlineKeyboardButton(text="🔎 По тексту", callback_data="arch:search_text"),
            InlineKeyboardButton(text="👤 По имени", callback_data="arch:search_sender"),
        ],
        [
            InlineKeyboardButton(text="📅 По дате", callback_data="arch:search_date"),
            InlineKeyboardButton(text="🧹 Очистить всё", callback_data="arch:clear_confirm"),
        ],
    ])
    await call.message.edit_text(text, reply_markup=kb)
    await call.answer()


async def show_archive_list(call_or_msg: CallbackQuery | Message, owner_id: int, where: str, params: tuple, title: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"SELECT id, sender_name, chat_title, msg_type, text, created_at, is_deleted "
            f"FROM messages WHERE owner_id = ? {where} ORDER BY id DESC LIMIT 10",
            (owner_id, *params),
        )
        rows = await cur.fetchall()

    buttons: List[List[InlineKeyboardButton]] = []
    if not rows:
        text = f"{title}\n\nНичего не найдено."
    else:
        lines = [f"{title}\n"]
        for r in rows:
            mark = " 🗑" if r["is_deleted"] else ""
            preview = (r["text"] or f"[{r['msg_type']}]").replace("\n", " ")[:45]
            lines.append(
                f"• <b>#{r['id']}</b> [{r['created_at']}] <b>{html.escape(r['sender_name'] or '')}</b>{mark}: "
                f"{html.escape(preview)}"
            )
            buttons.append([
                InlineKeyboardButton(text=f"👁 #{r['id']}", callback_data=f"arch:view:{r['id']}"),
                InlineKeyboardButton(text=f"🗑 #{r['id']}", callback_data=f"arch:del:{r['id']}"),
            ])
        text = "\n".join(lines)

    kb = back_to_menu_kb(buttons + [[InlineKeyboardButton(text="⬅️ В архив", callback_data="menu:archive")]])
    if isinstance(call_or_msg, CallbackQuery):
        await call_or_msg.message.edit_text(text, reply_markup=kb)
        await call_or_msg.answer()
    else:
        await call_or_msg.answer(text, reply_markup=kb)


@router.callback_query(F.data == "arch:recent")
async def cb_arch_recent(call: CallbackQuery) -> None:
    await show_archive_list(call, call.from_user.id, "", (), "🕒 <b>Последние сообщения</b>")


@router.callback_query(F.data == "arch:media")
async def cb_arch_media(call: CallbackQuery) -> None:
    await show_archive_list(
        call, call.from_user.id, "AND file_id IS NOT NULL", (), "🖼 <b>Архив медиафайлов</b>"
    )


@router.callback_query(F.data == "arch:search_text")
async def cb_arch_search_text(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ArchiveStates.search_text)
    await call.message.edit_text(
        "🔎 Введите текст для поиска в архиве:",
        reply_markup=back_to_menu_kb([[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:archive")]]),
    )
    await call.answer()


@router.message(ArchiveStates.search_text)
async def msg_arch_search_text(message: Message, state: FSMContext) -> None:
    await state.clear()
    q = f"%{message.text.strip()}%"
    await show_archive_list(
        message, message.from_user.id, "AND text LIKE ?", (q,), f"🔎 <b>Поиск:</b> {html.escape(message.text)}"
    )


@router.callback_query(F.data == "arch:search_sender")
async def cb_arch_search_sender(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ArchiveStates.search_sender)
    await call.message.edit_text(
        "👤 Введите имя отправителя для поиска:",
        reply_markup=back_to_menu_kb([[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:archive")]]),
    )
    await call.answer()


@router.message(ArchiveStates.search_sender)
async def msg_arch_search_sender(message: Message, state: FSMContext) -> None:
    await state.clear()
    q = f"%{message.text.strip()}%"
    await show_archive_list(
        message,
        message.from_user.id,
        "AND sender_name LIKE ?",
        (q,),
        f"👤 <b>Отправитель:</b> {html.escape(message.text)}",
    )


@router.callback_query(F.data == "arch:search_date")
async def cb_arch_search_date(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ArchiveStates.search_date)
    await call.message.edit_text(
        "📅 Введите дату в формате <code>ГГГГ-ММ-ДД</code> (например, <code>2026-12-17</code>):",
        reply_markup=back_to_menu_kb([[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:archive")]]),
    )
    await call.answer()


@router.message(ArchiveStates.search_date)
async def msg_arch_search_date(message: Message, state: FSMContext) -> None:
    await state.clear()
    q = f"{message.text.strip()}%"
    await show_archive_list(
        message,
        message.from_user.id,
        "AND created_at LIKE ?",
        (q,),
        f"📅 <b>Дата:</b> {html.escape(message.text)}",
    )


@router.callback_query(F.data.startswith("arch:view:"))
async def cb_arch_view(call: CallbackQuery) -> None:
    rec_id = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM messages WHERE id = ? AND owner_id = ?",
            (rec_id, call.from_user.id),
        )
        row = await cur.fetchone()
        if not row:
            await call.answer("Запись не найдена", show_alert=True)
            return
        cur = await db.execute(
            "SELECT old_text, new_text, edited_at FROM message_edits WHERE message_db_id = ? ORDER BY id ASC",
            (rec_id,),
        )
        edits = await cur.fetchall()

    caption = (
        f"📄 <b>Запись #{row['id']}</b>\n"
        f"👤 Отправитель: {html.escape(row['sender_name'] or 'Неизвестно')}\n"
        f"💬 Чат: {html.escape(row['chat_title'] or 'Личный')}\n"
        f"🕒 Дата: {row['created_at']}\n"
        f"Тип: {row['msg_type']}\n"
        f"Статус: {'🗑 Удалено' if row['is_deleted'] else '✅ Активно'}\n\n"
        f"<b>Текст:</b>\n{html.escape(row['text'] or '—')}"
    )
    if edits:
        caption += "\n\n<b>История изменений:</b>"
        for e in edits:
            caption += f"\n• {e['edited_at']}: {html.escape((e['old_text'] or '')[:80])} → {html.escape((e['new_text'] or '')[:80])}"

    kb = back_to_menu_kb([
        [InlineKeyboardButton(text="🗑 Удалить запись", callback_data=f"arch:del:{rec_id}")],
        [InlineKeyboardButton(text="⬅️ В архив", callback_data="menu:archive")],
    ])

    await call.answer()
    if row["media_path"] and Path(row["media_path"]).exists():
        fs = FSInputFile(row["media_path"])
        try:
            if row["msg_type"] == "photo":
                await call.message.answer_photo(fs, caption=caption, reply_markup=kb)
                return
            elif row["msg_type"] == "video":
                await call.message.answer_video(fs, caption=caption, reply_markup=kb)
                return
            elif row["msg_type"] == "voice":
                await call.message.answer_voice(fs, caption=caption, reply_markup=kb)
                return
            else:
                await call.message.answer_document(fs, caption=caption, reply_markup=kb)
                return
        except Exception:
            pass
    await call.message.answer(caption, reply_markup=kb)


@router.callback_query(F.data.startswith("arch:del:"))
async def cb_arch_del(call: CallbackQuery) -> None:
    rec_id = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT media_path FROM messages WHERE id = ? AND owner_id = ?",
            (rec_id, call.from_user.id),
        )
        row = await cur.fetchone()
        if row and row[0] and Path(row[0]).exists():
            try:
                Path(row[0]).unlink()
            except Exception:
                pass
        await db.execute(
            "DELETE FROM messages WHERE id = ? AND owner_id = ?",
            (rec_id, call.from_user.id),
        )
        await db.commit()
    await call.answer("🗑 Запись удалена")
    await cb_arch_recent(call)


@router.callback_query(F.data == "arch:clear_confirm")
async def cb_arch_clear_confirm(call: CallbackQuery) -> None:
    await call.message.edit_text(
        "⚠️ Вы уверены, что хотите <b>полностью очистить</b> ваш архив?",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Да, очистить", callback_data="arch:clear_yes")],
                [InlineKeyboardButton(text="❌ Отмена", callback_data="menu:archive")],
            ]
        ),
    )
    await call.answer()


@router.callback_query(F.data == "arch:clear_yes")
async def cb_arch_clear_yes(call: CallbackQuery) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT media_path FROM messages WHERE owner_id = ? AND media_path IS NOT NULL",
            (call.from_user.id,),
        )
        for (p,) in await cur.fetchall():
            if p and Path(p).exists():
                try:
                    Path(p).unlink()
                except Exception:
                    pass
        await db.execute("DELETE FROM messages WHERE owner_id = ?", (call.from_user.id,))
        await db.commit()
    await call.answer("🧹 Архив полностью очищен", show_alert=True)
    await cb_archive(call, None)  # type: ignore


# ==================== 3. ОДНОРАЗОВЫЕ МЕДИА ====================
@router.callback_query(F.data == "menu:onetime")
async def cb_onetime(call: CallbackQuery) -> None:
    user = await ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM messages WHERE owner_id = ? AND is_onetime = 1",
            (call.from_user.id,),
        )
        cnt = (await cur.fetchone())[0]

    status = "✅ включено" if user["onetime_enabled"] else "❌ выключено"
    text = (
        "📸 <b>одноразовые медиа</b>\n\n"
        f"авто-сохранение: <b>{status}</b>\n"
        f"в твоей истории: <b>{cnt}</b>\n\n"
        "🔥 <b>лайфхак как сохранять одноразовые фотки/кружки/гс:</b>\n"
        "просто <b>ответь (реплай)</b> на одноразовое медиа в личке (до того как его открыл или прям сразу), "
        "и я мгновенно перешлю его копию тебе сюда в лс как обычный файл 😎"
    )
    kb = back_to_menu_kb([
        [InlineKeyboardButton(text="🔄 вкл/выкл сохранение", callback_data="onetime:toggle")],
        [InlineKeyboardButton(text="📂 история медиа", callback_data="onetime:list")],
    ])
    await call.message.edit_text(text, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data == "onetime:toggle")
async def cb_onetime_toggle(call: CallbackQuery) -> None:
    user = await ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)
    new_val = 0 if user["onetime_enabled"] else 1
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET onetime_enabled = ? WHERE user_id = ?",
            (new_val, call.from_user.id),
        )
        await db.commit()
    await cb_onetime(call)


@router.callback_query(F.data == "onetime:list")
async def cb_onetime_list(call: CallbackQuery) -> None:
    await show_archive_list(
        call, call.from_user.id, "AND is_onetime = 1", (), "📸 <b>История одноразовых/защищённых медиа</b>"
    )


# ==================== 4. АВТООТВЕТЧИК ====================
@router.callback_query(F.data == "menu:autoreply")
async def cb_autoreply(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    user = await ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)
    status = "✅ Включён" if user["autoreply_enabled"] else "❌ Выключен"
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM autoreplies WHERE owner_id = ?", (call.from_user.id,)
        )
        rules_cnt = (await cur.fetchone())[0]

    text = (
        "🤖 <b>АВТООТВЕТЧИК</b>\n\n"
        f"Статус: <b>{status}</b>\n"
        f"Создано правил: <b>{rules_cnt}</b>\n\n"
        "Автоответчик работает с защитой от бесконечных циклов и повторов "
        "(один и тот же шаблон не отправляется повторно в один чат чаще, чем раз в 5 минут)."
    )
    kb = back_to_menu_kb([
        [InlineKeyboardButton(text="🔄 Вкл/Выкл автоответчик", callback_data="ar:toggle")],
        [
            InlineKeyboardButton(text="➕ Новое правило", callback_data="ar:add"),
            InlineKeyboardButton(text="📋 Список правил", callback_data="ar:list"),
        ],
    ])
    await call.message.edit_text(text, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data == "ar:toggle")
async def cb_ar_toggle(call: CallbackQuery) -> None:
    user = await ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)
    new_val = 0 if user["autoreply_enabled"] else 1
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET autoreply_enabled = ? WHERE user_id = ?",
            (new_val, call.from_user.id),
        )
        await db.commit()
    await cb_autoreply(call, None)  # type: ignore


@router.callback_query(F.data == "ar:add")
async def cb_ar_add(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AutoReplyStates.add_mode)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎯 Точное совпадение", callback_data="ar_mode:exact")],
            [InlineKeyboardButton(text="🔑 По ключевым словам", callback_data="ar_mode:keyword")],
            [InlineKeyboardButton(text="🌐 На любое сообщение", callback_data="ar_mode:any")],
            [InlineKeyboardButton(text="⏰ По расписанию", callback_data="ar_mode:schedule")],
            [InlineKeyboardButton(text="⬅️ Отмена", callback_data="menu:autoreply")],
        ]
    )
    await call.message.edit_text("Выберите режим срабатывания правила:", reply_markup=kb)
    await call.answer()


@router.callback_query(AutoReplyStates.add_mode, F.data.startswith("ar_mode:"))
async def cb_ar_mode(call: CallbackQuery, state: FSMContext) -> None:
    mode = call.data.split(":")[1]
    await state.update_data(mode=mode, keyword="", schedule_start="00:00", schedule_end="23:59")
    if mode in ("exact", "keyword"):
        await state.set_state(AutoReplyStates.add_keyword)
        await call.message.edit_text("Введите слово или фразу для срабатывания (например: <code>Привет</code>):")
    elif mode == "schedule":
        await state.set_state(AutoReplyStates.add_schedule)
        await call.message.edit_text(
            "Введите интервал времени работы в формате <code>ЧЧ:ММ-ЧЧ:ММ</code>\n"
            "Например: <code>22:00-08:00</code>"
        )
    else:
        await state.set_state(AutoReplyStates.add_response)
        await call.message.edit_text("Введите текст автоматического ответа:")
    await call.answer()


@router.message(AutoReplyStates.add_keyword)
async def msg_ar_keyword(message: Message, state: FSMContext) -> None:
    await state.update_data(keyword=message.text.strip())
    await state.set_state(AutoReplyStates.add_response)
    await message.answer("Введите текст автоматического ответа:")


@router.message(AutoReplyStates.add_schedule)
async def msg_ar_schedule(message: Message, state: FSMContext) -> None:
    parts = message.text.strip().split("-")
    if len(parts) != 2 or ":" not in parts[0] or ":" not in parts[1]:
        await message.answer("❌ Неверный формат. Пример: <code>22:00-08:00</code>")
        return
    await state.update_data(schedule_start=parts[0].strip(), schedule_end=parts[1].strip())
    await state.set_state(AutoReplyStates.add_response)
    await message.answer("Введите текст автоматического ответа:")


@router.message(AutoReplyStates.add_response)
async def msg_ar_response(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO autoreplies (owner_id, mode, keyword, response_text, schedule_start, schedule_end, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.from_user.id,
                data["mode"],
                data.get("keyword", ""),
                message.text.strip(),
                data.get("schedule_start", "00:00"),
                data.get("schedule_end", "23:59"),
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        await db.commit()
    await message.answer(
        "✅ Правило автоответчика успешно создано!",
        reply_markup=back_to_menu_kb([[InlineKeyboardButton(text="📋 Список правил", callback_data="ar:list")]]),
    )


@router.callback_query(F.data == "ar:list")
async def cb_ar_list(call: CallbackQuery) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM autoreplies WHERE owner_id = ? ORDER BY id DESC", (call.from_user.id,)
        )
        rows = await cur.fetchall()

    if not rows:
        await call.message.edit_text(
            "📋 У вас пока нет правил автоответчика.",
            reply_markup=back_to_menu_kb([[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:autoreply")]]),
        )
        await call.answer()
        return

    mode_names = {
        "exact": "Точно",
        "keyword": "Ключ",
        "any": "Любое",
        "schedule": "Расписание",
    }
    lines = ["📋 <b>Ваши правила автоответчика:</b>\n"]
    buttons: List[List[InlineKeyboardButton]] = []
    for r in rows:
        cond = r["keyword"] if r["mode"] in ("exact", "keyword") else (
            f"{r['schedule_start']}-{r['schedule_end']}" if r["mode"] == "schedule" else "Все сообщения"
        )
        lines.append(
            f"• <b>#{r['id']}</b> [{mode_names.get(r['mode'], r['mode'])}] "
            f"Условие: <i>{html.escape(cond)}</i>\n"
            f"  Ответ: {html.escape(r['response_text'][:60])}"
        )
        buttons.append([
            InlineKeyboardButton(text=f"✏️ #{r['id']}", callback_data=f"ar:edit:{r['id']}"),
            InlineKeyboardButton(text=f"🗑 #{r['id']}", callback_data=f"ar:del:{r['id']}"),
        ])

    await call.message.edit_text(
        "\n".join(lines),
        reply_markup=back_to_menu_kb(buttons + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:autoreply")]]),
    )
    await call.answer()


@router.callback_query(F.data.startswith("ar:edit:"))
async def cb_ar_edit(call: CallbackQuery, state: FSMContext) -> None:
    rule_id = int(call.data.split(":")[2])
    await state.set_state(AutoReplyStates.edit_response)
    await state.update_data(edit_rule_id=rule_id)
    await call.message.edit_text(f"Введите новый текст ответа для правила #{rule_id}:")
    await call.answer()


@router.message(AutoReplyStates.edit_response)
async def msg_ar_edit_response(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    rule_id = data["edit_rule_id"]
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE autoreplies SET response_text = ? WHERE id = ? AND owner_id = ?",
            (message.text.strip(), rule_id, message.from_user.id),
        )
        await db.commit()
    await message.answer(
        f"✅ Правило #{rule_id} обновлено!",
        reply_markup=back_to_menu_kb([[InlineKeyboardButton(text="📋 Список правил", callback_data="ar:list")]]),
    )


@router.callback_query(F.data.startswith("ar:del:"))
async def cb_ar_del(call: CallbackQuery) -> None:
    rule_id = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM autoreplies WHERE id = ? AND owner_id = ?",
            (rule_id, call.from_user.id),
        )
        await db.commit()
    await call.answer("🗑 Правило удалено")
    await cb_ar_list(call)


# ==================== 5. НАСТРОЙКИ ПОЛЬЗОВАТЕЛЯ ====================
@router.callback_query(F.data == "menu:settings")
async def cb_settings(call: CallbackQuery) -> None:
    u = await ensure_user(call.from_user.id, call.from_user.username, call.from_user.full_name)

    def ic(v: int) -> str:
        return "✅" if v else "❌"

    text = "⚙️ <b>НАСТРОЙКИ</b>\n\nНажмите на пункт, чтобы переключить:"
    kb = back_to_menu_kb([
        [InlineKeyboardButton(text=f"{ic(u['catcher_enabled'])} Ловец сообщений", callback_data="set:catcher_enabled")],
        [InlineKeyboardButton(text=f"{ic(u['archive_enabled'])} Архив сообщений", callback_data="set:archive_enabled")],
        [InlineKeyboardButton(text=f"{ic(u['autoreply_enabled'])} Автоответчик", callback_data="set:autoreply_enabled")],
        [InlineKeyboardButton(text=f"{ic(u['onetime_enabled'])} Одноразовые медиа", callback_data="set:onetime_enabled")],
        [InlineKeyboardButton(text=f"{ic(u['notify_edits'])} Уведомления об изменениях", callback_data="set:notify_edits")],
        [InlineKeyboardButton(text=f"{ic(u['notify_deletes'])} Уведомления об удалениях", callback_data="set:notify_deletes")],
        [InlineKeyboardButton(text=f"{ic(u['keep_media'])} Сохранять медиафайлы на диск", callback_data="set:keep_media")],
        [InlineKeyboardButton(text="🗑 Удалить все мои данные", callback_data="set:wipe_confirm")],
    ])
    await call.message.edit_text(text, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("set:"))
async def cb_settings_toggle(call: CallbackQuery) -> None:
    field = call.data.split(":")[1]
    if field == "wipe_confirm":
        await call.message.edit_text(
            "⚠️ Удалить <b>все</b> ваши сообщения, правила автоответчика и настройки?",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Да, удалить всё", callback_data="set:wipe_yes")],
                    [InlineKeyboardButton(text="❌ Отмена", callback_data="menu:settings")],
                ]
            ),
        )
        await call.answer()
        return
    if field == "wipe_yes":
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM messages WHERE owner_id = ?", (call.from_user.id,))
            await db.execute("DELETE FROM autoreplies WHERE owner_id = ?", (call.from_user.id,))
            await db.execute("DELETE FROM users WHERE user_id = ?", (call.from_user.id,))
            await db.commit()
        await call.answer("Все ваши данные удалены.", show_alert=True)
        await send_main_menu(call)
        return

    allowed = {
        "catcher_enabled",
        "archive_enabled",
        "autoreply_enabled",
        "onetime_enabled",
        "notify_edits",
        "notify_deletes",
        "keep_media",
    }
    if field not in allowed:
        await call.answer()
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            f"UPDATE users SET {field} = 1 - {field} WHERE user_id = ?",
            (call.from_user.id,),
        )
        await db.commit()
    await cb_settings(call)


# ==================== 6. ПОМОЩЬ ====================
@router.callback_query(F.data == "menu:help")
async def cb_help(call: CallbackQuery) -> None:
    text = (
        "❓ <b>чо как тут — всевидящий бот))))</b>\n\n"
        "1. <b>как подключить к личке?</b>\n"
        "иди в <i>настройки тг → telegram для бизнеса → чат-боты</i> и добавь меня. "
        "после этого я вижу все входящие, правки, удалёнки и могу отвечать за тебя.\n\n"
        "2. <b>как сохранить одноразовое медиа?</b>\n"
        "сделай <b>ответ (реплай)</b> на одноразовое фото, видео, кружок или голосовое — "
        "я вытащу файл и скину тебе сюда в лс.\n\n"
        "3. <b>удалённые медиа</b>\n"
        "если кто-то удалил фотку/видео/гс, я скину тебе сам файл обратно, а не просто текст.\n\n"
        "4. <b>всё бесплатно</b>\n"
        "никаких премиумов, звёзд и подписок, всё чисто по фану и по-братски."
    )
    await call.message.edit_text(text, reply_markup=back_to_menu_kb())
    await call.answer()


# ==================== 7. АДМИН-ПАНЕЛЬ (/admin) ====================
def admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats")],
            [InlineKeyboardButton(text="👥 Пользователи", callback_data="adm:users")],
            [InlineKeyboardButton(text="⚙️ Управление ботом", callback_data="adm:bot")],
            [InlineKeyboardButton(text="📢 Рассылка", callback_data="adm:broadcast")],
            [InlineKeyboardButton(text="🐞 Ошибки", callback_data="adm:errors")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:main")],
        ]
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if message.from_user.id != ADMIN_ID or ADMIN_ID == 0:
        await message.answer("⛔ Доступ запрещён.")
        return
    await message.answer("🛠 <b>ПАНЕЛЬ АДМИНИСТРАТОРА</b>", reply_markup=admin_kb())


@router.callback_query(F.data == "adm:menu")
async def cb_adm_menu(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        await call.answer("⛔ Нет доступа", show_alert=True)
        return
    await state.clear()
    await call.message.edit_text("🛠 <b>ПАНЕЛЬ АДМИНИСТРАТОРА</b>", reply_markup=admin_kb())
    await call.answer()


@router.callback_query(F.data == "adm:stats")
async def cb_adm_stats(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    day_ago = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(DB_PATH) as db:
        total_u = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        active_u = (await (await db.execute("SELECT COUNT(*) FROM users WHERE last_active >= ?", (day_ago,))).fetchone())[0]
        new_day = (await (await db.execute("SELECT COUNT(*) FROM users WHERE created_at >= ?", (day_ago,))).fetchone())[0]
        new_week = (await (await db.execute("SELECT COUNT(*) FROM users WHERE created_at >= ?", (week_ago,))).fetchone())[0]
        msgs_cnt = (await (await db.execute("SELECT COUNT(*) FROM messages")).fetchone())[0]
        media_cnt = (await (await db.execute("SELECT COUNT(*) FROM messages WHERE file_id IS NOT NULL")).fetchone())[0]
        ar_cnt = (await (await db.execute("SELECT COUNT(*) FROM users WHERE autoreply_enabled = 1")).fetchone())[0]

    text = (
        "📊 <b>СТАТИСТИКА БОТА</b>\n\n"
        f"👥 Всего пользователей: <b>{total_u}</b>\n"
        f"🟢 Активных за 24ч: <b>{active_u}</b>\n"
        f"🆕 Новых за день: <b>{new_day}</b>\n"
        f"📈 Новых за неделю: <b>{new_week}</b>\n"
        f"💬 Обработано/в архиве: <b>{msgs_cnt}</b>\n"
        f"🖼 Сохранённых медиа: <b>{media_cnt}</b>\n"
        f"🤖 Активных автоответчиков: <b>{ar_cnt}</b>\n\n"
        "🔒 <i>Содержимое личных архивов пользователей скрыто от администратора.</i>"
    )
    await call.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu")]])
    )
    await call.answer()


@router.callback_query(F.data == "adm:users")
async def cb_adm_users(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.search_user)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute("SELECT user_id, full_name, is_banned, created_at FROM users ORDER BY created_at DESC LIMIT 10")).fetchall()

    lines = ["👥 <b>Последние пользователи:</b>\n"]
    for r in rows:
        b = " ⛔" if r["is_banned"] else ""
        lines.append(f"• <code>{r['user_id']}</code> — {html.escape(r['full_name'] or '')}{b} ({r['created_at'][:10]})")
    lines.append("\nОтправьте <b>Telegram ID</b> для управления пользователем:")
    await call.message.edit_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu")]]),
    )
    await call.answer()


@router.message(AdminStates.search_user)
async def msg_adm_search_user(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    if not message.text.strip().isdigit():
        await message.answer("❌ Введите числовой Telegram ID.")
        return
    uid = int(message.text.strip())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        r = await (await db.execute("SELECT * FROM users WHERE user_id = ?", (uid,))).fetchone()
    if not r:
        await message.answer("Пользователь не найден.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Разблокировать" if r["is_banned"] else "⛔ Заблокировать",
                    callback_data=f"adm:ban:{uid}",
                )
            ],
            [InlineKeyboardButton(text="🗑 Удалить пользователя", callback_data=f"adm:delu:{uid}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu")],
        ]
    )
    await message.answer(
        f"👤 <b>Пользователь</b>\nID: <code>{r['user_id']}</code>\n"
        f"Имя: {html.escape(r['full_name'] or '')}\n"
        f"Регистрация: {r['created_at']}\n"
        f"Статус: {'⛔ Заблокирован' if r['is_banned'] else '✅ Активен'}",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("adm:ban:"))
async def cb_adm_ban(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    uid = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET is_banned = 1 - is_banned WHERE user_id = ?", (uid,))
        await db.commit()
    await call.answer("Статус пользователя обновлён", show_alert=True)
    await cb_adm_menu(call, None)  # type: ignore


@router.callback_query(F.data.startswith("adm:delu:"))
async def cb_adm_delu(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    uid = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM messages WHERE owner_id = ?", (uid,))
        await db.execute("DELETE FROM autoreplies WHERE owner_id = ?", (uid,))
        await db.execute("DELETE FROM users WHERE user_id = ?", (uid,))
        await db.commit()
    await call.answer("Пользователь удалён", show_alert=True)
    await cb_adm_menu(call, None)  # type: ignore


@router.callback_query(F.data == "adm:bot")
async def cb_adm_bot(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    keys = [
        ("maintenance", "🛠 Тех. обслуживание"),
        ("global_catcher", "📡 Ловец (глобально)"),
        ("global_archive", "📁 Архив (глобально)"),
        ("global_autoreply", "🤖 Автоответчик (глобально)"),
        ("global_onetime", "📸 Одноразовые (глобально)"),
    ]
    rows = []
    for k, title in keys:
        val = await get_bot_setting(k, "0" if k == "maintenance" else "1")
        ic = "✅" if val == "1" else "❌"
        rows.append([InlineKeyboardButton(text=f"{ic} {title}", callback_data=f"adm:toggle:{k}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu")])
    await call.message.edit_text("⚙️ <b>Глобальное управление ботом:</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@router.callback_query(F.data.startswith("adm:toggle:"))
async def cb_adm_toggle(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    key = call.data.split(":")[2]
    cur = await get_bot_setting(key, "0")
    await set_bot_setting(key, "0" if cur == "1" else "1")
    await cb_adm_bot(call)


@router.callback_query(F.data == "adm:errors")
async def cb_adm_errors(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await (await db.execute("SELECT created_at, error_text FROM errors_log ORDER BY id DESC LIMIT 5")).fetchall()
    if not rows:
        text = "🐞 <b>Ошибок нет!</b> Бот работает стабильно."
    else:
        text = "🐞 <b>Последние ошибки:</b>\n\n" + "\n\n".join(
            f"🕒 {dt}\n<code>{html.escape(err[:300])}</code>" for dt, err in rows
        )
    await call.message.edit_text(
        text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:menu")]])
    )
    await call.answer()


@router.callback_query(F.data == "adm:broadcast")
async def cb_adm_broadcast(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.broadcast_content)
    await call.message.edit_text(
        "📢 Отправьте текст рассылки или фотографию с подписью:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="adm:menu")]]),
    )
    await call.answer()


@router.message(AdminStates.broadcast_content)
async def msg_adm_broadcast_preview(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    photo_id = message.photo[-1].file_id if message.photo else None
    text = message.caption or message.text or ""
    await state.update_data(photo_id=photo_id, text=text)
    await state.set_state(AdminStates.broadcast_confirm)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить отправку", callback_data="adm:bc_send")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="adm:menu")],
        ]
    )
    if photo_id:
        await message.answer_photo(photo_id, caption=f"<b>ПРЕДПРОСМОТР:</b>\n\n{text}", reply_markup=kb)
    else:
        await message.answer(f"<b>ПРЕДПРОСМОТР:</b>\n\n{text}", reply_markup=kb)


@router.callback_query(AdminStates.broadcast_confirm, F.data == "adm:bc_send")
async def cb_adm_bc_send(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        users = await (await db.execute("SELECT user_id FROM users WHERE is_banned = 0")).fetchall()
    sent = 0
    for (uid,) in users:
        try:
            if data.get("photo_id"):
                await bot.send_photo(uid, data["photo_id"], caption=data.get("text", ""))
            else:
                await bot.send_message(uid, data.get("text", ""))
            sent += 1
        except Exception:
            pass
    await call.message.answer(f"✅ Рассылка завершена. Доставлено: <b>{sent}</b>/{len(users)}")
    await call.answer()


# ==================== ОБРАБОТЧИКИ СОБЫТИЙ (БИЗНЕС И ГРУППЫ) ====================
async def save_incoming_message(owner_id: int, user: Dict[str, Any], message: Message, conn_id: Optional[str] = None) -> None:
    if not (user["catcher_enabled"] or user["archive_enabled"]):
        return
    if await get_bot_setting("global_archive", "1") == "0":
        return

    info = detect_message_content(message)
    if info["is_onetime"] and not user["onetime_enabled"]:
        info["file_id"] = None

    media_path = None
    if info["file_id"] and user["keep_media"]:
        media_path = await download_media_safely(info["file_id"], owner_id, info["ext"])

    sender_name = message.from_user.full_name if message.from_user else "Неизвестно"
    chat_title = message.chat.title or message.chat.full_name or "Личный чат"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO messages
            (owner_id, chat_id, chat_title, tg_message_id, sender_id, sender_name,
             msg_type, text, media_path, file_id, is_onetime, created_at, business_connection_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner_id,
                message.chat.id,
                chat_title,
                message.message_id,
                message.from_user.id if message.from_user else 0,
                sender_name,
                info["msg_type"],
                info["text"],
                media_path,
                info["file_id"],
                info["is_onetime"],
                now,
                conn_id,
            ),
        )
        await db.commit()


async def try_autoreply(owner_id: int, user: Dict[str, Any], message: Message, conn_id: Optional[str] = None) -> None:
    if not user["autoreply_enabled"] or await get_bot_setting("global_autoreply", "1") == "0":
        return
    if not message.from_user or message.from_user.id == owner_id or message.from_user.is_bot:
        return
    text_in = (message.text or "").strip().lower()
    if not text_in:
        return

    now_dt = datetime.now()
    now_hhmm = now_dt.strftime("%H:%M")
    cooldown = (now_dt - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        rules = await (
            await db.execute(
                "SELECT * FROM autoreplies WHERE owner_id = ? AND is_active = 1", (owner_id,)
            )
        ).fetchall()

        for r in rules:
            matched = False
            mode = r["mode"]
            kw = (r["keyword"] or "").strip().lower()
            if mode == "exact" and text_in == kw:
                matched = True
            elif mode == "keyword" and kw and kw in text_in:
                matched = True
            elif mode == "any":
                matched = True
            elif mode == "schedule":
                s, e = r["schedule_start"], r["schedule_end"]
                if s <= e:
                    matched = s <= now_hhmm <= e
                else:
                    matched = now_hhmm >= s or now_hhmm <= e

            if not matched:
                continue

            recent = await (
                await db.execute(
                    "SELECT id FROM autoreply_log WHERE owner_id = ? AND chat_id = ? AND rule_id = ? AND sent_at >= ?",
                    (owner_id, message.chat.id, r["id"], cooldown),
                )
            ).fetchone()
            if recent:
                continue

            try:
                if conn_id:
                    await bot.send_message(
                        chat_id=message.chat.id,
                        text=r["response_text"],
                        business_connection_id=conn_id,
                    )
                else:
                    await message.answer(r["response_text"])
                await db.execute(
                    "INSERT INTO autoreply_log (owner_id, chat_id, rule_id, sent_at) VALUES (?, ?, ?, ?)",
                    (owner_id, message.chat.id, r["id"], now_dt.strftime("%Y-%m-%d %H:%M:%S")),
                )
                await db.commit()
                break
            except Exception as exc:
                await log_error(f"AutoReply error: {exc}")
        else:
            await extras.ai_autoreply(bot, user, message, conn_id)


@router.business_connection()
async def on_business_connection(event: Any) -> None:
    """Автоматически привязывает Business-подключение к владельцу аккаунта."""
    await ensure_user(event.user.id, event.user.username, event.user.full_name)
    conn_id = event.id if event.is_enabled else None
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET business_connection_id = ? WHERE user_id = ?",
            (conn_id, event.user.id),
        )
        await db.commit()
    try:
        if event.is_enabled:
            await bot.send_message(
                event.user.id,
                "✅ <b>Telegram Business подключён!</b>\nТеперь «ВСЕВИДЯЩИЙ» отслеживает входящие, "
                "изменения, удаления и запускает автоответчик.",
            )
    except Exception:
        pass


@router.business_message()
async def on_business_message(message: Message) -> None:
    conn_id = message.business_connection_id
    if not conn_id:
        return
    user = await get_user_by_business_conn(conn_id)
    if not user or user["is_banned"]:
        return

    owner_id = user["user_id"]
    if await webapp.try_animation(bot, message, owner_id):
        return
    rp = message.reply_to_message
    if rp and message.from_user and message.from_user.id == owner_id:
        rp_info = detect_message_content(rp)
        if rp_info["msg_type"] in ("photo", "video", "video_note", "voice") and rp_info["file_id"]:
            src = rp.from_user.full_name if rp.from_user else "неизвестный чел"
            cap = f"💾 <b>поймал медиа по реплаю!</b>\nот кого: <b>{html.escape(src)}</b>"
            try:
                await send_media_smart(owner_id, rp_info["msg_type"], rp_info["file_id"], cap)
            except Exception as e:
                logger.warning("reply save error: %s", e)

    await save_incoming_message(owner_id, user, message, conn_id)
    await try_autoreply(owner_id, user, message, conn_id)


@router.edited_business_message()
async def on_edited_business_message(message: Message) -> None:
    conn_id = message.business_connection_id
    if not conn_id:
        return
    user = await get_user_by_business_conn(conn_id)
    if not user or user["is_banned"] or not user["catcher_enabled"]:
        return
    if await get_bot_setting("global_catcher", "1") == "0":
        return

    new_text = message.text or message.caption or ""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        row = await (
            await db.execute(
                "SELECT * FROM messages WHERE owner_id = ? AND chat_id = ? AND tg_message_id = ? ORDER BY id DESC LIMIT 1",
                (user["user_id"], message.chat.id, message.message_id),
            )
        ).fetchone()
        if not row:
            return
        old_text = row["text"] or ""
        await db.execute(
            "INSERT INTO message_edits (message_db_id, old_text, new_text, edited_at) VALUES (?, ?, ?, ?)",
            (row["id"], old_text, new_text, now_str),
        )
        await db.execute(
            "UPDATE messages SET text = ?, edited_at = ? WHERE id = ?",
            (new_text, now_str, row["id"]),
        )
        await db.commit()

    if user["notify_edits"]:
        diff = format_diff(old_text, new_text)
        note = (
            "✏️ <b>опа, сообщение поменяли!</b>\n\n"
            f"кто: <b>{html.escape(row['sender_name'] or 'неизвестно')}</b>\n"
            f"чат: <b>{html.escape(row['chat_title'] or 'личка')}</b>\n"
            f"время: {now_str[11:16]}\n\n"
            f"<b>было:</b>\n{html.escape(old_text[:800])}\n\n"
            f"<b>стало:</b>\n{html.escape(new_text[:800])}\n\n"
            f"<b>разница:</b>\n<code>{diff}</code>"
        )
        try:
            await bot.send_message(user["user_id"], note)
        except Exception:
            pass


@router.deleted_business_messages()
async def on_deleted_business_messages(event: BusinessMessagesDeleted) -> None:
    user = await get_user_by_business_conn(event.business_connection_id)
    if not user or user["is_banned"] or not user["catcher_enabled"]:
        return
    if await get_bot_setting("global_catcher", "1") == "0":
        return

    now_time = datetime.now().strftime("%H:%M")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        for mid in event.message_ids:
            row = await (
                await db.execute(
                    "SELECT * FROM messages WHERE owner_id = ? AND chat_id = ? AND tg_message_id = ? ORDER BY id DESC LIMIT 1",
                    (user["user_id"], event.chat.id, mid),
                )
            ).fetchone()
            if not row:
                continue
            await db.execute("UPDATE messages SET is_deleted = 1 WHERE id = ?", (row["id"],))
            await db.commit()

            if user["notify_deletes"]:
                body = row["text"] or "—"
                note = (
                    "🗑 <b>удалили сообщение, но я всё видел)))</b>\n\n"
                    f"кто: <b>{html.escape(row['sender_name'] or 'неизвестно')}</b>\n"
                    f"чат: <b>{html.escape(row['chat_title'] or 'личка')}</b>\n"
                    f"время: {now_time}\n\n"
                    f"<b>что было:</b>\n{html.escape(body[:900])}"
                )
                try:
                    if row["msg_type"] != "text" and (row["file_id"] or row["media_path"]):
                        await send_media_smart(
                            user["user_id"],
                            row["msg_type"],
                            row["file_id"],
                            note,
                            row["media_path"],
                        )
                    else:
                        await bot.send_message(user["user_id"], note)
                except Exception as e:
                    logger.warning("del notify error: %s", e)


@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def on_group_message(message: Message) -> None:
    """Архивация и автоответчик в группах."""
    if not message.from_user or message.from_user.is_bot:
        return
    user = await ensure_user(
        message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    await save_incoming_message(message.from_user.id, user, message)
    await try_autoreply(message.from_user.id, user, message)


@router.message(F.chat.type == ChatType.PRIVATE)
async def on_private_fallback(message: Message) -> None:
    """Любое сообщение в ЛС боту (вне команд/FSM) сохраняется в личный архив пользователя."""
    if not message.from_user or (message.text and message.text.startswith("/")):
        return
    user = await ensure_user(
        message.from_user.id, message.from_user.username, message.from_user.full_name
    )
    if user["is_banned"]:
        return
    await save_incoming_message(message.from_user.id, user, message)
    await try_autoreply(message.from_user.id, user, message)


# ==================== ВЕБ-СЕРВЕР И KEEP-ALIVE (ДЛЯ RENDER) ====================
async def keepalive() -> None:
    while True:
        await asyncio.sleep(300)  # каждые 5 минут
        logger.info("keep-alive tick")
        if PUBLIC_URL:
            try:
                async with aiohttp.ClientSession() as s:
                    await s.get(f"{PUBLIC_URL}/health", timeout=aiohttp.ClientTimeout(total=15))
            except Exception as e:
                logger.warning("ping failed: %s", e)


async def main() -> None:
    if BOT_TOKEN == "ВСТАВЬТЕ_ВАШ_BOT_TOKEN_СЮДА" or not BOT_TOKEN:
        print("❌ Укажите BOT_TOKEN в переменной окружения или в файле bot.py!")
        sys.exit(1)

    await init_db()

    # Мини веб-сервер для Render (чтобы сервис не падал по таймауту порта)
    app = web.Application(client_max_size=5 * 1024 * 1024)
    ok = lambda _: web.Response(text="ok")
    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    webapp.setup(app, bot=lambda: bot, admin_id=ADMIN_ID, token=BOT_TOKEN, db_path=DB_PATH, ensure_user=ensure_user, check_maintenance=check_maintenance)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    logger.info("Веб-сервер запущен на порту %s", PORT)

    asyncio.create_task(keepalive())
    logger.info("Бот «всевидящий» запущен...")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
        )
    except Exception:
        err = traceback.format_exc()
        logger.error(err)
        await log_error(err)


if __name__ == "__main__":
    asyncio.run(main())