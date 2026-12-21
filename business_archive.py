import asyncio
import time
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.ext import CallbackQueryHandler
from telegram.error import BadRequest
import logging
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from telegram import InputFile

from telegram.ext import (
    Application, BusinessConnectionHandler, BusinessMessagesDeletedHandler,
    CommandHandler, MessageHandler, filters,
)

BOT_TOKEN = "9055414558:AAG5yRLRuV44DWqPB-unjC1TQnNYlCG3J58"
OWNER_ID = 1067796794
DB_PATH = "business_archive.db"

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

PUBLIC = {
    "start": "— помощь",
    "myid": "— мой ID",
    "chats": "— последние 50 чатов",
    "mute": "<chat_id> — отключить уведомления",
    "unmute": "<chat_id> — включить уведомления",
    "mutelist": "— чаты без уведомлений",
}
ADMIN = {
    "adduser": "<user_id> [username] — дать доступ",
    "removeuser": "<user_id> — удалить пользователя",
    "disable": "<user_id> — приостановить доступ",
    "enable": "<user_id> — восстановить доступ",
    "listusers": "— список пользователей",
}


TASKS = {
    "work": "— как сохранить заказ",
    "checklist": "— активные задачи",
    "task": "<id> — карточка",
    "done": "<id> — завершить",
    "cleartasks": "— удалить выполненные",
}
ADMIN.update(workon="<user_id> — включить задачи", workoff="<user_id> — отключить задачи",
             workusers="— доступ к задачам")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
edit_tracker = {}


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def database():
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row
        yield conn


def init_db():
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, username TEXT,
                enabled INTEGER DEFAULT 1, added_at TEXT
            );
            CREATE TABLE IF NOT EXISTS connections (
                id TEXT PRIMARY KEY, user_id INTEGER, date TEXT
            );
            CREATE TABLE IF NOT EXISTS messages (
                owner_id INTEGER, chat_id INTEGER, message_id INTEGER,
                user_id INTEGER, username TEXT, text TEXT, caption TEXT,
                media_type TEXT, date TEXT, edited INTEGER DEFAULT 0,
                deleted INTEGER DEFAULT 0,
                PRIMARY KEY (owner_id, chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS chats (
                owner_id INTEGER, chat_id INTEGER, title TEXT,
                username TEXT, last_date TEXT,
                PRIMARY KEY (owner_id, chat_id)
            );
            CREATE TABLE IF NOT EXISTS muted_chats (
                owner_id INTEGER, chat_id INTEGER,
                PRIMARY KEY (owner_id, chat_id)
            );
        """)
        db.execute("""CREATE TABLE IF NOT EXISTS media (
            owner_id INTEGER, chat_id INTEGER, message_id INTEGER,
            kind TEXT, file_id TEXT, filename TEXT, data BLOB,
            PRIMARY KEY(owner_id,chat_id,message_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER, title TEXT,
            chat_id INTEGER, chat_name TEXT, message_id INTEGER, message_link TEXT,
            from_user_id INTEGER, from_username TEXT, from_name TEXT, preview TEXT,
            created_at TEXT, done INTEGER DEFAULT 0, done_at TEXT)""")
        for table, field in (("users", "work INTEGER DEFAULT 0"), ("messages", "from_name TEXT")):
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {field}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
        db.execute("INSERT OR IGNORE INTO users(user_id, added_at, work) VALUES (?, ?, 1)",
                   (OWNER_ID, now()))
        db.execute("UPDATE users SET work=1 WHERE user_id=?", (OWNER_ID,))


def is_whitelisted(uid):
    if uid == OWNER_ID:
        return True
    with database() as db:
        return bool(db.execute("SELECT 1 FROM users WHERE user_id=? AND enabled=1",
                               (uid,)).fetchone())


def get_owner(connection_id):
    with database() as db:
        row = db.execute("SELECT user_id FROM connections WHERE id=?",
                         (connection_id,)).fetchone()
    if row and is_whitelisted(row["user_id"]):
        return row["user_id"]
    return None


def is_muted(owner, chat_id):
    with database() as db:
        return bool(db.execute(
            "SELECT 1 FROM muted_chats WHERE owner_id=? AND chat_id=?",
            (owner, chat_id)).fetchone())


def media_type(m):
    for kind in ("animation", "photo", "video", "video_note", "audio", "voice", "sticker", "document"):
        if getattr(m, kind, None):
            return kind
    return None


def title(chat):
    return chat.title or chat.full_name or chat.username or str(chat.id)


def content(row):
    if row is None:
        return "(не было в архиве)"
    return row["text"] or row["caption"] or f'[{row["media_type"] or "без текста"}]'


async def notify(ctx, chat_id, html):
    try:
        await ctx.bot.send_message(chat_id=chat_id, text=html, parse_mode="HTML", link_preview_options=NO_PREVIEW)
    except Exception as exc:
        logging.warning("Не удалось отправить сообщение %s (%s)", chat_id, type(exc).__name__)


async def notify_event(ctx, owner, chat_id, html):
    try:
        if not is_muted(owner, chat_id):
            await notify(ctx, owner, html)
    except Exception as exc:
        logging.warning("Ошибка уведомления (%s)", type(exc).__name__)


async def connection(update, ctx):
    bc = update.business_connection
    uid = bc.user.id
    with database() as db:
        if not bc.is_enabled:
            db.execute("DELETE FROM connections WHERE id=?", (bc.id,))
            return
        db.execute("INSERT OR REPLACE INTO connections(id,user_id,date) VALUES (?,?,?)",
                   (bc.id, uid, now()))
    if is_whitelisted(uid):
        await notify(ctx, uid, f"🔌 <b>Бизнес-аккаунт подключён</b>\n<i>{escape(bc.user.full_name)}</i>")


def get_message(db, key):
    return db.execute("""
        SELECT * FROM messages WHERE owner_id=? AND chat_id=? AND message_id=?
    """, key).fetchone()


def save_msg(owner, m, edited):
    key = (owner, m.chat.id, m.message_id)
    sender = m.from_user
    date = m.date.isoformat()
    with database() as db:
        old = get_message(db, key)
        db.execute("""
            INSERT INTO chats(owner_id,chat_id,title,username,last_date) VALUES (?,?,?,?,?)
            ON CONFLICT(owner_id,chat_id) DO UPDATE SET
                title=excluded.title, username=excluded.username,
                last_date=max(chats.last_date,excluded.last_date)
        """, (owner, m.chat.id, title(m.chat), m.chat.username, date))
        db.execute("""
            INSERT OR REPLACE INTO messages
            (owner_id,chat_id,message_id,user_id,username,text,caption,media_type,date,edited,deleted,from_name)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (*key, sender.id if sender else None, sender.username if sender else None,
              m.text, m.caption, media_type(m), date, int(edited or bool(old and old["edited"])),
              old["deleted"] if old else 0, sender.full_name if sender else None))
        kind = media_type(m)
        if kind:
            obj = m.photo[-1] if kind == "photo" else getattr(m, kind)
            db.execute("""
                INSERT INTO media(owner_id,chat_id,message_id,kind,file_id,filename)
                VALUES (?,?,?,?,?,?) ON CONFLICT(owner_id,chat_id,message_id)
                DO UPDATE SET kind=excluded.kind,file_id=excluded.file_id,
                    filename=excluded.filename,data=NULL
                WHERE media.file_id<>excluded.file_id
            """, (*key, kind, obj.file_id, getattr(obj, "file_name", None)))
        else:
            db.execute("DELETE FROM media WHERE owner_id=? AND chat_id=? AND message_id=?", key)
        return old, get_message(db, key)


async def cache_media(ctx, key):
    with database() as db:
        row = db.execute("""SELECT file_id,filename FROM media
            WHERE owner_id=? AND chat_id=? AND message_id=? AND data IS NULL""", key).fetchone()
    if not row:
        return
    try:
        remote = await ctx.bot.get_file(row["file_id"])
        data = await remote.download_as_bytearray()
        name = row["filename"] or Path(remote.file_path or "media").name
        with database() as db:
            db.execute("""UPDATE media SET data=?,filename=? WHERE owner_id=?
                AND chat_id=? AND message_id=? AND file_id=?""", (data, name, *key, row["file_id"]))
    except Exception as exc:
        logging.warning("Не удалось скачать медиа, сохранён file_id (%s)", type(exc).__name__)


async def send_media(ctx, key, header, caption):
    owner, cid, mid = key
    with database() as db:
        row = db.execute("""SELECT kind,file_id,filename FROM media
            WHERE owner_id=? AND chat_id=? AND message_id=?""", key).fetchone()
    if not row:
        return False
    kind = row["kind"]
    info = f"{header}\n<code>#{mid}</code>"
    if caption:
        info += f": <i>{escape(caption)}</i>"
    separate = kind in ("sticker", "video_note") or len(info) > 950
    options = {} if separate else {"caption": info, "parse_mode": "HTML"}
    for local in (False, True):
        source = row["file_id"]
        if local:
            with database() as db:
                cached = db.execute("""SELECT data FROM media WHERE owner_id=?
                    AND chat_id=? AND message_id=? AND file_id=?""", (*key, source)).fetchone()
            if not cached or not cached[0]:
                break
            source = InputFile(cached[0], filename=row["filename"] or "media")
        try:
            await getattr(ctx.bot, "send_" + kind)(chat_id=owner, **{kind: source}, **options)
        except Exception as exc:
            logging.warning("Ошибка отправки медиа (%s)", type(exc).__name__)
            continue
        if separate:
            for part in chunks(caption) if caption else [""]:
                await notify_event(ctx, owner, cid, f"{header}\n<code>#{mid}</code>" +
                                   (f": <i>{part}</i>" if part else ""))
        return True
    return False


def chunks(value, size=1300):
    return [escape(value[i:i + size]) for i in range(0, len(value), size)]


async def business_message(update, ctx):
    m = update.business_message or update.edited_business_message
    owner = get_owner(m.business_connection_id)
    if owner is None:
        return
    edited = update.edited_business_message is not None
    old, new = save_msg(owner, m, edited)
    if new["media_type"]:
        await cache_media(ctx, (owner, m.chat.id, m.message_id))
    if not edited:
        if m.business_connection_id and m.from_user and m.from_user.id == owner and m.text:
            parts = m.text.split(maxsplit=1)
            if parts and parts[0] == "/work" and work_enabled(owner):
                await create_task(ctx, owner, m, parts[1].strip() if len(parts) > 1 else "")
            elif parts and parts[0] == "/spam" and owner == OWNER_ID and update.effective_user.id == OWNER_ID:
                await repeat_message(ctx, m)
        return
    cid = m.chat.id
    if skip_owner(owner, new) or too_many_edits((owner, cid, m.message_id)):
        return
    header = event_header("✏️ Изменено", m.chat, new) + f" · <code>#{m.message_id}</code>"
    before, after = content(old), content(new)
    if len(before) + len(after) <= 1350:
        await notify_event(ctx, owner, cid,
            f"{header}\n<b>Было:</b> <i>{escape(before)}</i>\n<b>Стало:</b> <i>{escape(after)}</i>")
    else:
        for label, value in (("Было", before), ("Стало", after)):
            for part in chunks(value):
                await notify_event(ctx, owner, cid, f"{header}\n<b>{label}:</b> <i>{part}</i>")


async def deleted(update, ctx):
    event = update.deleted_business_messages
    owner = get_owner(event.business_connection_id)
    if owner is None:
        return
    cid = event.chat.id
    records = []
    with database() as db:
        for mid in event.message_ids:
            key = (owner, cid, mid)
            old = get_message(db, key)
            db.execute("""
                UPDATE messages SET deleted=1 WHERE owner_id=? AND chat_id=? AND message_id=?
            """, key)
            records.append((key, old))
    if is_muted(owner, cid):
        return
    lines = []
    for key, old in records:
        if skip_owner(owner, old):
            continue
        header = event_header("🗑 Удалено", event.chat, old)
        if old and old["media_type"]:
            if await send_media(ctx, key, header, old["caption"]):
                continue
        for part in chunks(content(old)):
            lines.append(f"{header}\n<b>Сообщение</b> <code>#{key[2]}</code>\n<blockquote>{part}</blockquote>")
    for page in pages(lines):
        await notify_event(ctx, owner, cid, page)


def pages(lines, header=""):
    page = header
    for line in lines:
        if page != header and len(page) + len(line) > 1950:
            yield page
            page = header
        page = f"{page}\n{line}" if page else line
    if page != header:
        yield page


def listing(cmd, uid):
    with database() as db:
        if cmd == "chats":
            rows = db.execute("""
                SELECT c.chat_id,c.title,m.chat_id IS NOT NULL AS muted
                FROM chats c LEFT JOIN muted_chats m USING(owner_id,chat_id)
                WHERE c.owner_id=? ORDER BY c.last_date DESC LIMIT 50
            """, (uid,))
            return [f'{"🔇 " if r["muted"] else ""}<code>{r["chat_id"]}</code> — '
                    f'<i>{escape(r["title"])}</i>' for r in rows]
        if cmd == "mutelist":
            return [f"<code>{r[0]}</code>" for r in db.execute(
                "SELECT chat_id FROM muted_chats WHERE owner_id=? ORDER BY chat_id", (uid,))]
        lines = []
        for r in db.execute("SELECT * FROM users WHERE ? OR work=1 ORDER BY added_at", (cmd != "workusers",)):
            tag = "👑" if r["user_id"] == OWNER_ID else "✅" if r["enabled"] else "⏸"
            lines.append(f'{tag} <code>{r["user_id"]}</code> <i>{escape(r["username"] or "—")}</i>')
        return lines


async def change(cmd, uid, ctx):
    try:
        target = int(ctx.args[0])
        if not -(2**63) <= target < 2**63:
            raise ValueError
    except (ValueError, IndexError):
        return "ID должен быть числом"
    code = f"<code>{target}</code>"
    if cmd in ("workon", "workoff"):
        if target <= 0 or (target == OWNER_ID and cmd == "workoff"):
            return "Проверь ID. Владельцу нельзя отключить /work."
        if not set_work(target, cmd == "workon"):
            return f"Пользователь {code} не найден."
        if cmd == "workon":
            await notify(ctx, target, "📋 <b>Владелец включил для тебя /work</b>\nОткрой /work для справки.")
            return f"✅ Задачи включены для {code}."
        return f"Задачи отключены для {code}."
    with database() as db:
        if cmd == "mute":
            db.execute("INSERT OR IGNORE INTO muted_chats(owner_id,chat_id) VALUES (?,?)",
                       (uid, target))
            return f"🔇 Уведомления из {code} отключены. Архив продолжает вестись."
        if cmd == "unmute":
            db.execute("DELETE FROM muted_chats WHERE owner_id=? AND chat_id=?", (uid, target))
            return f"🔔 Уведомления из {code} включены."
        if target == OWNER_ID and cmd in ("disable", "removeuser"):
            return "Нельзя отключить или удалить владельца."
        if cmd == "adduser":
            name = ctx.args[1] if len(ctx.args) > 1 else None
            if target <= 0 or (name and len(name) > 64):
                return "Проверь ID пользователя и имя."
            db.execute("""
                INSERT INTO users(user_id,username,enabled,added_at) VALUES (?,?,1,?)
                ON CONFLICT(user_id) DO UPDATE SET enabled=1,
                    username=coalesce(excluded.username,users.username)
            """, (target, name, now()))
        else:
            if cmd == "removeuser":
                result = db.execute("DELETE FROM users WHERE user_id=?", (target,))
                status = "удалён"
            else:
                result = db.execute("UPDATE users SET enabled=? WHERE user_id=?",
                                    (int(cmd == "enable"), target))
                status = "включён" if cmd == "enable" else "отключён"
            if not result.rowcount:
                return f"Пользователь {code} не найден."
            return f"Пользователь {code} {status}."
    await notify(ctx, target, "✅ Владелец дал тебе доступ. Напиши /start.")
    return f"✅ Доступ предоставлен {code}."


async def command(update, ctx):
    uid = update.effective_user.id
    cmd = update.message.text.split()[0][1:].split("@")[0].lower()
    identity = f"Твой ID · <code>{uid}</code>"
    lists = {"chats": "💬 Последние чаты", "mutelist": "🔇 Без уведомлений",
             "listusers": "👥 Пользователи", "workusers": "📋 Доступ к задачам"}
    if cmd == "myid":
        answer = f"👤 <b>Профиль</b>\n{identity}"
    elif not is_whitelisted(uid) or (cmd in ADMIN and uid != OWNER_ID):
        answer = f"🔒 <b>Нет доступа</b>\n{identity}"
    elif cmd == "start":
        sections = [("📁 Архив", PUBLIC)]
        if work_enabled(uid):
            sections.append(("📋 Задачи", TASKS))
        if uid == OWNER_ID:
            sections.append(("🔑 Управление", ADMIN))
        answer = "\n\n".join(f"<b>{label}</b>\n" + "\n".join(
            f"/{name} {escape(desc)}" for name, desc in commands.items())
            for label, commands in sections)
        if uid == OWNER_ID:
            answer += "\n\n<b>В бизнес-чате</b>\n/spam текст количество · до 100"
    elif cmd in lists:
        for page in pages(listing(cmd, uid) or ["<i>Список пуст</i>"], f"<b>{lists[cmd]}</b>\n───"):
            await notify(ctx, uid, page)
        return
    elif cmd in TASKS:
        if work_enabled(uid):
            await task_command(ctx, uid, cmd)
            return
        answer = "🔒 <b>Задачи недоступны</b>\nПопроси владельца включить /work."
    else:
        answer = f"<b>/{escape(cmd)}</b>\n" + await change(cmd, uid, ctx)
    await notify(ctx, uid, answer)


def work_enabled(uid):
    if uid == OWNER_ID:
        return True
    with database() as db:
        return bool(db.execute("SELECT 1 FROM users WHERE user_id=? AND work=1", (uid,)).fetchone())


def set_work(uid, enabled):
    if uid == OWNER_ID and not enabled:
        return False
    with database() as db:
        if enabled:
            db.execute("""INSERT INTO users(user_id,enabled,work,added_at) VALUES (?,1,1,?)
                ON CONFLICT(user_id) DO UPDATE SET enabled=1,work=1""", (uid, now()))
            return True
        return bool(db.execute("UPDATE users SET work=0 WHERE user_id=?", (uid,)).rowcount)


def skip_owner(owner, row):
    return bool(row and row["user_id"] == owner and row["media_type"] not in ("voice", "video_note"))


def too_many_edits(key):
    stamp = time.time()
    for k in [k for k, v in edit_tracker.items() if stamp - v[-1] >= 60]:
        del edit_tracker[k]
    recent = [t for t in edit_tracker.get(key, []) if stamp - t < 5]
    recent.append(stamp)
    edit_tracker[key] = recent[-3:]
    return len(recent) > 2


def author(uid, username, name):
    parts = [f"<b>{escape(name)}</b>"] if name else []
    if username:
        tag = escape(username)
        parts.append(f'<a href="https://t.me/{tag}">@{tag}</a>')
    if uid:
        parts.append(f'<a href="tg://user?id={uid}">по ID</a> · <code>{uid}</code>')
    return " · ".join(parts) or "<i>неизвестен</i>"


def event_header(label, chat, row):
    result = f"<b>{label}</b>\n"
    if row:
        result += "Автор · " + author(row["user_id"], row["username"], row["from_name"]) + "\n"
    return result + f"Чат · {escape(title(chat))} · <code>{chat.id}</code>"


def message_link(chat_id, message_id):
    if chat_id > 0:
        return f"tg://openmessage?user_id={chat_id}&message_id={message_id}"
    num = str(chat_id)
    return f"https://t.me/c/{num[4:] if num.startswith('-100') else abs(chat_id)}/{message_id}"


async def remove_command(ctx, owner, m):
    try:
        if await ctx.bot.delete_business_messages(m.business_connection_id, [m.message_id]):
            return
    except Exception as exc:
        logging.warning("Команда осталась в чате (%s)", type(exc).__name__)
    await notify(ctx, owner, "⚠️ <b>Не удалось удалить команду</b>\nПроверь право <code>can_delete_all_messages</code>.")


async def repeat_message(ctx, m):
    if not m.business_connection_id or m.from_user.id != OWNER_ID or m.chat.type != "private":
        return
    parts = m.text.split()
    try:
        count = int(parts[-1])
    except ValueError:
        count = 0
    body = " ".join(parts[1:-1])
    if not body or count <= 0:
        return await notify(ctx, OWNER_ID, "⚠️ <b>Проверь текст и количество</b>\nПример · <code>/spam Привет 2</code>")
    if count > 100:
        return await notify(ctx, OWNER_ID, "⚠️ <b>Слишком много</b>\nМаксимум 100 сообщений.")
    await remove_command(ctx, OWNER_ID, m)
    for sent in range(count):
        try:
            if sent:
                await asyncio.sleep(0.1)
            await ctx.bot.send_message(chat_id=m.chat.id, text=body,
                                       business_connection_id=m.business_connection_id)
        except Exception as exc:
            detail = escape(str(exc).replace(BOT_TOKEN, "…")[:500])
            await notify(ctx, OWNER_ID, f"⚠️ <b>Отправка остановлена</b>\nОтправлено {sent} из {count}\n{detail}")
            break


async def create_task(ctx, owner, m, name):
    reply = m.reply_to_message
    if not reply:
        return await notify(ctx, owner, "⚠️ <b>Задача не создана</b>\nНапиши /work ответом на сообщение с файлами.")
    await remove_command(ctx, owner, m)
    user = reply.from_user
    kind = media_type(reply)
    preview = f"[{kind}] {reply.caption or ''}".strip() if kind else reply.text or "[без текста]"
    with database() as db:
        tid = db.execute("""INSERT INTO tasks(owner_id,title,chat_id,chat_name,message_id,
            message_link,from_user_id,from_username,from_name,preview,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (owner, name, m.chat.id, title(m.chat), reply.message_id,
             message_link(m.chat.id, reply.message_id), user.id if user else None,
             user.username if user else None, user.full_name if user else None,
             preview[:120], now())).lastrowid
    await send_card(ctx, owner, get_task(owner, tid))


def get_task(uid, tid):
    with database() as db:
        return db.execute("SELECT * FROM tasks WHERE owner_id=? AND id=?", (uid, tid)).fetchone()


def finish(uid, tid):
    with database() as db:
        changed = db.execute("UPDATE tasks SET done=1,done_at=? WHERE owner_id=? AND id=? AND done=0",
                             (now(), uid, tid)).rowcount
    if changed:
        return f"✅ <b>Задача #{tid} выполнена</b>"
    if get_task(uid, tid):
        return f"✅ <b>Задача #{tid} уже выполнена</b>"
    return "🔎 <b>Задача не найдена</b>"


async def send_card(ctx, uid, row, short=False):
    if not row:
        return await notify(ctx, uid, "🔎 <b>Задача не найдена</b>")
    tid = row["id"]
    name = row["title"] or "Без названия"
    limit = 150 if short else 1000
    heading = escape(name[:limit]) + ("…" if len(name) > limit else "")
    text = (f"📋 <b>#{tid} · {heading}</b>\n"
            f"Чат · {escape(row['chat_name'])} · <code>{row['chat_id']}</code>\n")
    if not short:
        who = author(row["from_user_id"], row["from_username"], row["from_name"])
        text += (f"Прислал · {who}\n<blockquote>{escape(row['preview'])}</blockquote>\n"
                 f"Создана · {escape(row['created_at'][:16].replace('T', ' '))} UTC\n")
        text += (f"✅ Выполнена · {escape(row['done_at'][:16].replace('T', ' '))} UTC\n"
                 if row["done"] else "Статус · в работе\n")
    url = escape(row["message_link"])
    link = f'<a href="{url}">Открыть сообщение #{row["message_id"]}</a>'
    buttons = [] if row["done"] else [Button(f"✅ #{tid}" if short else "✅ Готово", callback_data=f"done_{tid}")]
    if not short:
        buttons.append(Button("📋 Чеклист", callback_data="checklist"))
    try:
        for suffix in (link, f"<code>{url}</code>"):
            try:
                await ctx.bot.send_message(chat_id=uid, text=text + suffix, parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([buttons]), link_preview_options=NO_PREVIEW)
                break
            except BadRequest:
                if suffix != link:
                    raise
    except Exception as exc:
        logging.warning("Карточка не отправлена (%s)", type(exc).__name__)
        await notify(ctx, uid, f"📋 <b>Задача #{tid}</b>\n{heading}\n<code>{url}</code>")
    if not short and len(name) > limit:
        for part in chunks(name):
            await notify(ctx, uid, f"<b>Название #{tid}</b>\n{part}")


async def task_command(ctx, uid, cmd):
    if cmd == "work":
        return await notify(ctx, uid, "📋 <b>Как сохранить заказ</b>\nВ бизнес-чате ответь на сообщение с файлами командой "
                            "<code>/work Заказ 42</code>. Название можно пропустить.\n\nАктивные задачи · /checklist")
    if cmd == "cleartasks":
        with database() as db:
            n = db.execute("DELETE FROM tasks WHERE owner_id=? AND done=1", (uid,)).rowcount
        return await notify(ctx, uid, f"🧹 <b>Удалено выполненных задач</b> · {n}")
    if cmd == "checklist":
        with database() as db:
            rows = db.execute("SELECT * FROM tasks WHERE owner_id=? AND done=0 ORDER BY id", (uid,)).fetchall()
        await notify(ctx, uid, f"📋 <b>В работе</b> · {len(rows)}")
        for row in rows:
            await send_card(ctx, uid, row, True)
        return
    try:
        tid = int(ctx.args[0])
        if not 0 < tid < 2**63:
            raise ValueError
    except (ValueError, IndexError):
        return await notify(ctx, uid, f"⚠️ <b>Укажи номер задачи</b>\nПример · <code>/{cmd} 42</code>")
    if cmd == "task":
        return await send_card(ctx, uid, get_task(uid, tid))
    await notify(ctx, uid, finish(uid, tid))


async def callback(update, ctx):
    q = update.callback_query
    uid = q.from_user.id
    if not q.message or q.message.chat.id != uid or not is_whitelisted(uid) or not work_enabled(uid):
        return await q.answer("Нет доступа", show_alert=True)
    if q.data == "checklist":
        return await q.answer("Открой /checklist в чате с ботом.", show_alert=True)
    tid = int(q.data[5:])
    if tid >= 2**63 or not get_task(uid, tid):
        return await q.answer("Задача не найдена", show_alert=True)
    result = finish(uid, tid)
    try:
        await q.answer()
        await q.edit_message_text(result, parse_mode="HTML")
    except Exception:
        await notify(ctx, uid, result)



def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CallbackQueryHandler(callback, pattern=r"^(checklist|done_[0-9]{1,19})$"))
    for name in PUBLIC | ADMIN | TASKS:
        app.add_handler(CommandHandler(name, command,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE))
    app.add_handler(BusinessConnectionHandler(connection))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, business_message))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_BUSINESS_MESSAGE, business_message))
    app.add_handler(BusinessMessagesDeletedHandler(deleted))
    app.run_polling(allowed_updates=[
        "message", "callback_query", "business_connection", "business_message",
        "edited_business_message", "deleted_business_messages",
    ])


if __name__ == "__main__":
    main()
