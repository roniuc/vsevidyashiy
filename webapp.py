"""MiniApp, ИИ (OpenRouter) и анимации."""
import asyncio, hashlib, hmac, json, os, time
from pathlib import Path
from urllib.parse import parse_qsl

import aiohttp, aiosqlite
from aiohttp import web
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb

AI_KEY = os.getenv("OPENROUTER_API_KEY", "")
AI_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")
TOGGLES = ("catcher_enabled", "archive_enabled", "autoreply_enabled", "onetime_enabled",
           "notify_edits", "notify_deletes", "keep_media")

# ---------- анимации в чатах ----------
TEXT = {
    ".люблю": ["🤍", "🤍❤️", "❤️🧡💛", "❤️🧡💛💚💙💜", "я…", "я тебя…", "я тебя люблю ❤️"],
    ".нг": ["🎄", "🎄✨", "✨🎄✨\n3…", "✨🎄✨\n2…", "✨🎄✨\n1…", "🎆🎇🎆\nС Новым годом! 🥳"],
    ".печатает": ["п", "пе", "печ", "печа", "печат", "печата", "печатае", "печатает…"],
    ".извини": ["🥺", "прости…", "прости меня…", "прости меня пожалуйста 🥺👉👈"],
    ".цветы": ["🌱", "🌿", "🌷", "🌷🌹🌷", "💐 это тебе"],
    ".доброе утро": ["🌑", "🌘", "🌗", "🌅", "☀️ Доброе утро!"],
    ".сладких снов": ["🌆", "🌙", "🌙 ⭐", "🌙 ⭐ 💤", "Сладких снов 😴"],
    ".взлом": [f"💻 взлом… {'▓' * i}{'░' * (10 - i)} {i * 10}%" for i in range(0, 11, 2)] + ["✅ шутка))"],
    ".сердце": ["🤍", "❤️", "❤️❤️\n❤️❤️", "🤍❤️🤍❤️🤍\n❤️❤️❤️❤️❤️\n❤️❤️❤️❤️❤️\n🤍❤️❤️❤️🤍\n🤍🤍❤️🤍🤍", "💖 ты в моём сердце 💖"],
    ".ракета": ["🚀\n\n\n\n🌍", "\u2800\n🚀\n🔥\n\n🌍", "🌟\n\u2800\n\u2800\n🚀\n🔥", "🌕🚀 долетели!"],
    ".салют": ["🎇", "✨🎆✨", "🎉✨🎆✨🎉", "✨ 🎊 ✨", "🥳 Ура!"],
    ".поцелуй": ["😗        🙂", "  😗     🙂", "    😗  🙂", "      😘🥰", "💋 чмок"],
    ".луна": list("🌑🌒🌓🌔🌕🌖🌗🌘🌑🌕"),
    ".дождь": ["☁️", "🌧\n💧", "🌧\n💧💧\n💧", "⛅️", "🌈 после дождя всегда радуга"],
}
# команда -> (сцена в MiniApp, подпись)
SCENES = {
    ".цветок": ("bloom", "<i>для тебя</i> ✨"),
    ".лавю": ("heart", "<i>для тебя</i> ✨"),
    ".вселенная": ("galaxy", "<i>для тебя</i> ✨"),
    ".признание": ("words", "<i>для тебя</i> ✨"),
    ".океан": ("ocean", "<i>для тебя</i> ✨"),
    ".фонарики": ("lanterns", "<i>для тебя</i> ✨"),
    ".сновымгодом": ("tree", "<i>для тебя</i> ✨"),
    ".ливень": ("rain", "<i>для тебя</i> ✨"),
}
_busy, _tasks, _last_ai = set(), set(), {}


async def _play(bot, message, frames):
    key = (message.business_connection_id, message.chat.id, message.message_id)
    for frame in frames:
        try:
            await bot.edit_message_text(frame, business_connection_id=key[0], chat_id=key[1],
                                        message_id=key[2], parse_mode=None)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except Exception:
            break
        await asyncio.sleep(0.8)
    _busy.discard(key[:2])


async def try_animation(bot, message, owner_id) -> bool:
    """True, если это команда-анимация от самого владельца."""
    if not message.from_user or message.from_user.id != owner_id:
        return False
    cmd = (message.text or "").strip().lower()
    chat = (message.business_connection_id, message.chat.id)
    if cmd in TEXT and chat not in _busy:
        _busy.add(chat)
        task = asyncio.create_task(_play(bot, message, TEXT[cmd]))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        return True
    if cmd in SCENES:
        scene, caption = SCENES[cmd]
        me = await bot.me()
        kb = Kb(inline_keyboard=[[Btn(text="открыть", url=f"https://t.me/{me.username}?startapp={scene}")]])
        try:
            await bot.edit_message_text(caption, business_connection_id=chat[0], chat_id=chat[1],
                                        message_id=message.message_id, reply_markup=kb)
        except Exception:
            return False
        return True
    return False


# ---------- API для MiniApp ----------
def check_init_data(raw: str, token: str):
    try:
        data = dict(parse_qsl(raw, strict_parsing=True))
        got = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, got) or time.time() - int(data["auth_date"]) > 86400:
            return None
        return json.loads(data["user"])
    except (KeyError, ValueError):
        return None


def setup(app, *, token, db_path, ensure_user, check_maintenance):
    async def query(sql, args=()):
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            rows = [dict(r) for r in await (await db.execute(sql, args)).fetchall()]
            await db.commit()
            return rows

    async def auth(req):
        tg = check_init_data(req.headers.get("X-Init-Data", ""), token)
        if not tg:
            raise web.HTTPUnauthorized(text="Откройте приложение из Telegram")
        name = f"{tg.get('first_name', '')} {tg.get('last_name', '')}".strip()
        user = await ensure_user(tg["id"], tg.get("username"), name)
        if user["is_banned"] or await check_maintenance(tg["id"]):
            raise web.HTTPForbidden(text="Доступ сейчас закрыт")
        return user

    async def me(req):
        u = await auth(req)
        return web.json_response({"name": u["full_name"], "business": bool(u["business_connection_id"]),
                                  "settings": {k: u[k] for k in TOGGLES},
                                  "commands": list(TEXT), "scenes": {k: v[0] for k, v in SCENES.items()}})

    async def toggle(req):
        u = await auth(req)
        key = (await req.json()).get("key")
        if key not in TOGGLES:
            raise web.HTTPBadRequest()
        await query(f"UPDATE users SET {key} = 1 - {key} WHERE user_id = ?", (u["user_id"],))
        return web.json_response({})

    async def chats(req):
        u = await auth(req)
        chat = req.query.get("id")
        if chat:
            rows = await query("SELECT sender_name, msg_type, text, is_deleted, edited_at, created_at FROM messages "
                               "WHERE owner_id = ? AND chat_id = ? ORDER BY id DESC LIMIT 60", (u["user_id"], chat))
            return web.json_response(rows[::-1])
        return web.json_response(await query(
            "SELECT chat_id, chat_title, COUNT(*) total, SUM(is_deleted) deleted, MAX(id) last FROM messages "
            "WHERE owner_id = ? GROUP BY chat_id ORDER BY last DESC LIMIT 50", (u["user_id"],)))

    async def ai(req):
        u = await auth(req)
        if not AI_KEY:
            return web.Response(status=503, text="ИИ не настроен: добавьте OPENROUTER_API_KEY")
        if time.time() - _last_ai.get(u["user_id"], 0) < 4:
            return web.Response(status=429, text="Слишком часто, подождите пару секунд")
        _last_ai[u["user_id"]] = time.time()
        history = [{"role": m["role"], "content": str(m["content"])[:4000]}
                   for m in (await req.json()).get("messages", [])[-10:]
                   if m.get("role") in ("user", "assistant")]
        system = {"role": "system", "content": "Ты дружелюбный ИИ-ассистент в Telegram-боте. Отвечай кратко, на языке пользователя."}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.post("https://openrouter.ai/api/v1/chat/completions",
                                  headers={"Authorization": f"Bearer {AI_KEY}"},
                                  json={"model": AI_MODEL, "messages": [system, *history], "max_tokens": 1500}) as r:
                    data = await r.json()
            return web.json_response({"text": data["choices"][0]["message"]["content"] or "Пустой ответ"})
        except Exception:
            return web.Response(status=502, text="Модель не ответила, попробуйте ещё раз")

    async def page(_):
        return web.FileResponse(Path(__file__).with_name("webapp.html"), headers={"Cache-Control": "no-cache"})

    app.router.add_get("/app", page)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/chats", chats)
    app.router.add_post("/api/toggle", toggle)
    app.router.add_post("/api/ai", ai)
