"""MiniApp, ИИ (OpenRouter) и анимации."""
import asyncio, base64, hashlib, hmac, json, os, secrets, sqlite3, time
from pathlib import Path
from urllib.parse import parse_qsl

import aiohttp, aiosqlite
import extras
from aiohttp import web
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import LabeledPrice, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb

AI_KEY = os.getenv("OPENROUTER_API_KEY", "")
AI_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")
TOGGLES = ("catcher_enabled", "archive_enabled", "autoreply_enabled", "onetime_enabled",
           "notify_edits", "notify_deletes", "keep_media")

# ---------- анимации в чатах ----------
TEXT = {}
# команда -> (сцена в MiniApp, подпись)
SCENES = {
    ".подарок": ("gift", "<i>тебе подарок</i> 🎁"),
    ".фейерверк": ("fire", "<i>для тебя</i> ✨"),
    ".деньрождения": ("cake", "<i>для тебя</i> ✨"),
    ".море": ("sea", "<i>для тебя</i> ✨"),
    ".город": ("city", "<i>для тебя</i> ✨"),
    ".дыра": ("hole", "<i>меня к тебе тянет</i>"),
    ".закат": ("sunset", "<i>смотри, какой закат</i>"),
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
_db = ""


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
        await asyncio.sleep(0.45)
    _busy.discard(key[:2])


async def try_animation(bot, message, owner_id) -> bool:
    """True, если это команда-анимация от самого владельца."""
    if not message.from_user or message.from_user.id != owner_id:
        return False
    cmd = (message.text or "").strip().lower()
    chat = (message.business_connection_id, message.chat.id)
    hidden, shared = await extras.catalog()
    if cmd in hidden:
        return False
    if cmd in TEXT and chat not in _busy:
        _busy.add(chat)
        task = asyncio.create_task(_play(bot, message, TEXT[cmd]))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        return True
    scene, caption = SCENES.get(cmd, (None, None))
    if cmd == ".моя" or cmd.startswith(".моя "):
        code = (message.text or "").strip()[5:]
        async with aiosqlite.connect(_db) as db:
            cur = await db.execute("SELECT id FROM custom WHERE owner_id = ? AND (? = '' OR id = ?) ORDER BY rowid DESC",
                                   (owner_id, code, code))
            found = await cur.fetchone()
        if found:
            scene, caption = f"c_{found[0]}", "<i>это для тебя</i> ✨"
    for key, d in shared.items():
        if d["cmd"] == cmd and key not in hidden:
            scene, caption = f"c_{key}", "<i>для тебя</i> ✨"
    if scene:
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


PHRASES = {
    "hello": "Well, well. I am Apex, and I see everything.", "ai": "Ask away. I'm right here.",
    "anim": "Oh, I love this place!", "set": "Let's tune things to your taste.",
    "wish": "Go on, make a wish.", "nap": "I think I'll take a little nap.",
    "seen": "Oh! So you noticed me.", "gift": "Shall we wrap a gift for someone?",
    "pout": "Hey, stop poking me!", "angry": "That's it. Now I'm angry.",
    "thanks": "Thank you, mortal. How generous!",
    "f0": "A pleasant message is on its way to you.", "f1": "Text first the one you keep thinking about.",
    "f2": "Luck is on your side today.", "f3": "An old friend will show up soon.",
    "f4": "Your wish is closer than it seems.",
}


def setup(app, *, token, db_path, ensure_user, check_maintenance, bot, admin_id):
    global _db
    _db = extras.db_path = db_path
    with sqlite3.connect(db_path) as con:
        con.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS custom (id TEXT PRIMARY KEY, owner_id INTEGER, data TEXT)")
    con.close()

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
        hidden, shared = await extras.catalog()
        scenes = {k: v[0] for k, v in SCENES.items() if k not in hidden}
        names = {}
        for key, d in shared.items():
            if key not in hidden:
                scenes[d["cmd"]], names[f"c_{key}"] = f"c_{key}", d["name"]
        return web.json_response({"admin": u["user_id"] == admin_id, "names": names, "name": u["full_name"], "business": bool(u["business_connection_id"]),
                                  "settings": {k: u[k] for k in TOGGLES},
                                  "commands": [c for c in TEXT if c not in hidden], "scenes": scenes})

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
                   for m in (await req.json()).get("messages", [])[-12:]
                   if m.get("role") in ("user", "assistant")]
        system = {"role": "system", "content": "Ты дружелюбный ИИ-ассистент в Telegram. Отвечай по делу, на языке пользователя."}
        out = web.StreamResponse(headers={"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache"})
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
                async with s.post("https://openrouter.ai/api/v1/chat/completions",
                                  headers={"Authorization": f"Bearer {AI_KEY}"},
                                  json={"model": AI_MODEL, "messages": [system, {"role": "system", "content": await extras.chat_context(u["user_id"], history[-1]["content"] if history else "")}, *history],
                                        "max_tokens": 1500, "stream": True}) as r:
                    r.raise_for_status()
                    async for line in r.content:
                        if not line.startswith(b"data: ") or b"[DONE]" in line:
                            continue
                        choices = json.loads(line[6:]).get("choices") or [{}]
                        piece = choices[0].get("delta", {}).get("content")
                        if piece:
                            if not out.prepared:
                                await out.prepare(req)
                            await out.write(piece.encode())
        except Exception:
            if not out.prepared:
                return web.Response(status=502, text="Модель не ответила, попробуйте ещё раз")
        if not out.prepared:
            return web.Response(status=502, text="Модель не ответила, попробуйте ещё раз")
        return out

    async def custom_list(req):
        u = await auth(req)
        rows = await query("SELECT id, data FROM custom WHERE owner_id = ? ORDER BY rowid DESC", (u["user_id"],))
        return web.json_response([{"id": r["id"], "name": json.loads(r["data"])["name"]} for r in rows])

    async def custom_save(req):
        u = await auth(req)
        try:
            d = await req.json()
            data = {"name": str(d["name"])[:40], "scene": str(d["scene"])[:20],
                    "texts": [str(x)[:120] for x in d["texts"][:20]],
                    "sec": min(10.0, max(0.5, float(d["sec"]))), "until": int(d["until"]),
                    "html": str(d["html"])}
            g = d.get("gift") or {}
            data["gift"] = {"note": str(g.get("note", ""))[:1000], "link": str(g.get("link", ""))[:500]}
            for k, kind in (("photo", "data:image/"), ("music", "data:audio/")):
                v = str(g.get(k, ""))
                data["gift"][k] = v if v.startswith(kind) and len(v) < 2_800_000 else ""
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="Проверьте поля")
        if len(data["html"]) > 100_000:
            raise web.HTTPBadRequest(text="Файл больше 100 КБ")
        count = await query("SELECT COUNT(*) n FROM custom WHERE owner_id = ?", (u["user_id"],))
        if count[0]["n"] >= 30:
            raise web.HTTPBadRequest(text="Максимум 30 анимаций, удалите лишние")
        code = secrets.token_urlsafe(6)
        await query("INSERT INTO custom VALUES (?, ?, ?)",
                    (code, u["user_id"], json.dumps(data, ensure_ascii=False)))
        return web.json_response({"id": code})

    async def custom_del(req):
        u = await auth(req)
        await query("DELETE FROM custom WHERE id = ? AND owner_id = ?", (str((await req.json()).get("id")), u["user_id"]))
        return web.json_response({})

    async def anim(req):  # открыта получателям по коду
        rows = await query("SELECT data FROM custom WHERE id = ?", (req.query.get("id", ""),))
        if not rows:
            raise web.HTTPNotFound()
        return web.json_response(json.loads(rows[0]["data"]))

    async def page(_):
        res = web.Response(body=Path(__file__).with_name("webapp.html").read_bytes(), content_type="text/html",
                           headers={"Cache-Control": "no-cache"})
        res.enable_compression()
        return res

    app.router.add_get("/app", page)
    async def stats(req):
        u = await auth(req)
        r = await query("SELECT COUNT(*) total, COUNT(DISTINCT chat_id) chats, SUM(is_deleted) deleted, "
                        "COUNT(edited_at) edited FROM messages WHERE owner_id = ?", (u["user_id"],))
        me_ = await bot().me()
        return web.json_response({**r[0], "bot": me_.username, "stars": await extras.opt(f"stars:{u['user_id']}") or 0})

    async def rules(req):
        u = await auth(req)
        uid = u["user_id"]
        if req.method == "POST":
            d = await req.json()
            if "del" in d:
                await query("DELETE FROM autoreplies WHERE id = ? AND owner_id = ?", (d["del"], uid))
            elif d.get("mode") in ("keyword", "exact", "any") and str(d.get("text", "")).strip():
                await query("INSERT INTO autoreplies (owner_id, mode, keyword, response_text, is_active) VALUES (?, ?, ?, ?, 1)",
                            (uid, d["mode"], str(d.get("keyword", ""))[:200], str(d["text"])[:2000]))
                await query("UPDATE users SET autoreply_enabled = 1 WHERE user_id = ?", (uid,))
            else:
                raise web.HTTPBadRequest(text="Заполните ответ")
        return web.json_response(await query("SELECT id, mode, keyword, response_text FROM autoreplies WHERE owner_id = ?", (uid,)))

    async def donate(req):
        await auth(req)
        try:
            stars = int((await req.json()).get("stars", 0))
        except (TypeError, ValueError):
            stars = 0
        if stars < 1:
            raise web.HTTPBadRequest(text="Минимум 1 звезда")
        try:
            url = await bot().create_invoice_link(title="Монетка боту", description="Добровольная поддержка проекта",
                                              payload="donate", currency="XTR", prices=[LabeledPrice(label="Монетка", amount=stars)])
        except Exception:
            raise web.HTTPBadRequest(text="Telegram не принял такую сумму, попробуйте меньше")
        return web.json_response({"url": url})

    async def support(req):
        u = await auth(req)
        text = str((await req.json()).get("text", "")).strip()[:2000]
        if not text or not admin_id:
            raise web.HTTPBadRequest(text="Напишите вопрос")
        await bot().send_message(admin_id, f"#sup{u['user_id']} {u['full_name']}\n\n{text}\n\nОтветьте реплаем.", parse_mode=None)
        return web.json_response({})

    async def gift(req):
        name = {"/gift": "gift.html", "/apex": "apex.html"}.get(req.path, "gift_addon.html")
        res = web.Response(body=Path(__file__).with_name(name).read_bytes(), content_type="text/html",
                           headers={"Cache-Control": "public, max-age=600"})
        res.enable_compression()
        return res

    voice_lock = asyncio.Lock()

    async def voice(req):
        key, el_key = req.query.get("id", ""), os.getenv("ELEVENLABS_API_KEY", "")
        if key not in PHRASES or not el_key:
            raise web.HTTPNotFound()
        vid = os.getenv("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb")
        async with voice_lock:  # каждая фраза оплачивается один раз
            saved = await extras.opt(f"voice:{vid}:{key}")
            if not saved:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                    async with s.post(f"https://api.elevenlabs.io/v1/text-to-speech/{vid}",
                                      headers={"xi-api-key": el_key},
                                      json={"text": PHRASES[key], "model_id": "eleven_flash_v2_5"}) as r:
                        if r.status != 200:
                            raise web.HTTPBadGateway()
                        saved = base64.b64encode(await r.read()).decode()
                await extras.put(f"voice:{vid}:{key}", saved)
        return web.Response(body=base64.b64decode(saved), content_type="audio/mpeg",
                            headers={"Cache-Control": "public, max-age=86400"})

    app.router.add_get("/api/stats", stats)
    app.router.add_route("*", "/api/rules", rules)
    app.router.add_post("/api/donate", donate)
    app.router.add_post("/api/support", support)
    app.router.add_get("/gift", gift)
    app.router.add_get("/api/voice", voice)
    app.router.add_get("/apex", gift)
    app.router.add_get("/gift-addon", gift)
    extras.setup(app, auth, bot, admin_id, [*SCENES, *TEXT])
    app.router.add_get("/api/custom", custom_list)
    app.router.add_post("/api/custom", custom_save)
    app.router.add_post("/api/custom/del", custom_del)
    app.router.add_get("/api/anim", anim)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/chats", chats)
    app.router.add_post("/api/toggle", toggle)
    app.router.add_post("/api/ai", ai)
