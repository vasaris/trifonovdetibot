#!/usr/bin/env python3
"""
CoParent Tasks — Telegram-бот для общих задач двух родителей.

Задачи ставятся в общем групповом чате (/task), напоминания приходят
каждому в личку. Хранение — SQLite, планировщик — простой asyncio-цикл.

Env:
  BOT_TOKEN   — токен от @BotFather (обязательно)
  USERS       — "tg_id:Имя,tg_id:Имя", напр. "123456:Ваня,654321:Катя"
  TIMEZONE    — IANA-таймзона, по умолчанию Europe/Belgrade
  NAG_HOUR    — час ежедневного пинка для задач без срока (по умолчанию 10)
  DB_PATH     — путь к SQLite (по умолчанию tasks.db)
"""

import asyncio
import html
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("coparent")

# ---------------------------------------------------------------- конфиг

BOT_TOKEN = os.environ["BOT_TOKEN"]
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Belgrade"))
NAG_HOUR = int(os.environ.get("NAG_HOUR", "10"))
DB_PATH = os.environ.get("DB_PATH", "tasks.db")

USERS: dict[int, str] = {}
for pair in filter(None, (p.strip() for p in os.environ.get("USERS", "").split(","))):
    uid, name = pair.split(":", 1)
    USERS[int(uid)] = name.strip()

if not USERS:
    log.warning("USERS не задан — бот в режиме настройки, работают только /start, /id, /help")

SEED_TASKS = [
    ("Записать Максима к окулисту", "Ваня"),
    ("Записать Ксюшу на вакцинацию", "Катя"),
    ("Достать велосипед и отдать его в сервис", "Ваня"),
    ("Сходить в соцзащиту, заказать карточки ОМС", "Катя"),
]

# ---------------------------------------------------------------- база

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS tasks(
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  text          TEXT NOT NULL,
  assignee      INTEGER,
  creator       INTEGER,
  due           TEXT,
  done          INTEGER DEFAULT 0,
  done_at       TEXT,
  pre_notified  INTEGER DEFAULT 0,
  last_notified TEXT,
  created_at    TEXT
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
""")
db.commit()


def meta_get(key: str) -> str | None:
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def meta_set(key: str, value: str) -> None:
    db.execute(
        "INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


def get_task(tid: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

# ---------------------------------------------------------------- утилиты

def now_tz() -> datetime:
    return datetime.now(TZ)


def uname(uid: int | None) -> str:
    return USERS.get(uid, "?") if uid else "?"


def fmt_due(iso: str | None) -> str:
    if not iso:
        return "без срока"
    return datetime.fromisoformat(iso).strftime("%d.%m %H:%M")


def esc(s: str) -> str:
    return html.escape(s)


def task_line(r: sqlite3.Row) -> str:
    return f"#{r['id']} {esc(r['text'])} — <b>{uname(r['assignee'])}</b>, {fmt_due(r['due'])}"


def parse_due(s: str) -> datetime | None:
    """«сегодня», «завтра 15:00», «20.07», «20.07 18:30», «20.07.2026 09:00»."""
    s = s.strip().lower()
    now = now_tz()

    m = re.fullmatch(r"(сегодня|завтра)(?:\s+(\d{1,2}):(\d{2}))?", s)
    if m:
        if m.group(1) == "сегодня" and not m.group(2):
            return quick_due("t")
        base = now if m.group(1) == "сегодня" else now + timedelta(days=1)
        h = int(m.group(2)) if m.group(2) else NAG_HOUR
        mi = int(m.group(3)) if m.group(3) else 0
        try:
            return base.replace(hour=h, minute=mi, second=0, microsecond=0)
        except ValueError:
            return None

    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?:\s+(\d{1,2}):(\d{2}))?", s)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now.year
        if year < 100:
            year += 2000
        h = int(m.group(4)) if m.group(4) else NAG_HOUR
        mi = int(m.group(5)) if m.group(5) else 0
        try:
            d = datetime(year, month, day, h, mi, tzinfo=TZ)
        except ValueError:
            return None
        if not m.group(3) and d < now - timedelta(hours=1):
            d = d.replace(year=year + 1)  # «20.01» в июле = следующий год
        return d

    return None


def quick_due(code: str) -> datetime | None:
    now = now_tz()
    if code == "t":
        d = now.replace(hour=18, minute=0, second=0, microsecond=0)
        if d < now + timedelta(hours=1):
            d = (now + timedelta(hours=2)).replace(second=0, microsecond=0)
        return d
    days = {"tm": 1, "d3": 3, "wk": 7}.get(code)
    if days:
        return (now + timedelta(days=days)).replace(
            hour=NAG_HOUR, minute=0, second=0, microsecond=0
        )
    return None  # "none"

# ---------------------------------------------------------------- клавиатуры

def kb_assignee(tid: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"→ {name}", callback_data=f"as:{tid}:{uid}")]
        for uid, name in USERS.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_deadline(tid: int) -> InlineKeyboardMarkup:
    b = lambda t, c: InlineKeyboardButton(text=t, callback_data=f"dl:{tid}:{c}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("Сегодня", "t"), b("Завтра", "tm")],
        [b("+3 дня", "d3"), b("Неделя", "wk")],
        [b("Свой срок", "cust"), b("Без срока", "none")],
    ])


def kb_remind(tid: int, has_due: bool) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text="✅ Готово", callback_data=f"done:{tid}")]
    if has_due:
        row += [
            InlineKeyboardButton(text="+1 день", callback_data=f"snz:{tid}:1"),
            InlineKeyboardButton(text="+3 дня", callback_data=f"snz:{tid}:3"),
        ]
    return InlineKeyboardMarkup(inline_keyboard=[row])


def render_list() -> tuple[str, InlineKeyboardMarkup | None]:
    rows = db.execute(
        "SELECT * FROM tasks WHERE done=0 ORDER BY due IS NULL, due"
    ).fetchall()
    if not rows:
        return "📋 Открытых задач нет 🎉", None
    lines = ["📋 <b>Открытые задачи</b>", ""]
    kb_rows = []
    for r in rows:
        lines.append(task_line(r))
        kb_rows.append([
            InlineKeyboardButton(text=f"✅ #{r['id']}", callback_data=f"done:{r['id']}"),
            InlineKeyboardButton(text=f"🗑 #{r['id']}", callback_data=f"del:{r['id']}"),
        ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)

# ---------------------------------------------------------------- отправка

dp = Dispatcher()
pending_due: dict[tuple[int, int], tuple[int, int]] = {}  # (chat, user) -> (task, msg)


async def announce(bot: Bot, text: str, exclude_chat: int | None = None) -> None:
    gid = meta_get("group_id")
    if gid and int(gid) != exclude_chat:
        try:
            await bot.send_message(int(gid), text)
        except (TelegramForbiddenError, TelegramBadRequest) as e:
            log.warning("announce failed: %s", e)


async def dm(bot: Bot, uid: int, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    try:
        await bot.send_message(uid, text, reply_markup=kb)
    except (TelegramForbiddenError, TelegramBadRequest):
        await announce(
            bot,
            f"⚠️ Не могу написать в личку <b>{uname(uid)}</b> — нужно один раз "
            f"открыть бота и нажать Start.\n\n{text}",
        )

# ---------------------------------------------------------------- хендлеры

def allowed(uid: int) -> bool:
    return uid in USERS


@dp.message(CommandStart())
async def cmd_start(m: Message) -> None:
    if m.chat.type == ChatType.PRIVATE:
        who = uname(m.from_user.id) if allowed(m.from_user.id) else m.from_user.first_name
        await m.answer(
            f"Привет, {esc(who)}! Сюда будут приходить напоминания о задачах.\n"
            f"Твой id: <code>{m.from_user.id}</code>\n\n"
            "Команды — /help"
        )
    else:
        await m.answer("Я на месте. Привяжи чат командой /bind, задачи — через /task")


@dp.message(Command("id"))
async def cmd_id(m: Message) -> None:
    await m.reply(f"Твой Telegram id: <code>{m.from_user.id}</code>")


@dp.message(Command("help"))
async def cmd_help(m: Message) -> None:
    await m.answer(
        "📌 <b>Поставить задачу</b>\n"
        "<code>/task Купить форму на физкультуру</code>\n"
        "Дальше кнопки: кому → срок. Исполнителю придёт уведомление в личку.\n\n"
        "📋 <b>Посмотреть задачи</b>\n"
        "/list — все открытые, с номерами и сроками.\n"
        "У каждой кнопки: ✅ выполнить, 🗑 удалить.\n\n"
        "✏️ <b>Изменить задачу</b> (номер — из /list)\n"
        "<code>/edit 3 Новый текст задачи</code> — переписать текст\n"
        "<code>/assign 3</code> — передать другому (кнопки)\n"
        "<code>/due 3 завтра 15:00</code> — задать или изменить срок\n\n"
        "🗑 <b>Удалить</b>\n"
        "<code>/del 3</code> — или кнопка 🗑 в /list\n\n"
        "⏰ <b>Форматы срока</b>\n"
        "<code>сегодня</code> · <code>завтра 15:00</code> · "
        "<code>20.07</code> · <code>20.07 18:30</code>\n\n"
        "🔔 <b>Напоминания</b> — исполнителю в личку:\n"
        "за сутки до срока, в срок, дальше раз в день до выполнения. "
        f"Без срока — каждый день в {NAG_HOUR}:00.\n"
        "В напоминании кнопки: ✅ Готово · +1 день · +3 дня.\n"
        "Когда задача закрыта — уведомление в общий чат.\n\n"
        "⚙️ /bind — привязать общий чат · /seed — стартовый список · /id — свой id"
    )


@dp.message(Command("bind"))
async def cmd_bind(m: Message) -> None:
    if not allowed(m.from_user.id):
        return
    if m.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await m.reply("Эту команду нужно выполнить в общем групповом чате.")
        return
    meta_set("group_id", str(m.chat.id))
    await m.reply("✅ Чат привязан. Ставьте задачи: /task <текст>")


@dp.message(Command("task"))
async def cmd_task(m: Message, command: CommandObject) -> None:
    if not allowed(m.from_user.id):
        return
    text = (command.args or "").strip()
    if not text:
        await m.reply("Формат: /task Записать Максима к окулисту")
        return
    cur = db.execute(
        "INSERT INTO tasks(text, creator, created_at) VALUES(?,?,?)",
        (text, m.from_user.id, now_tz().isoformat()),
    )
    db.commit()
    await m.reply(f"📌 {esc(text)}\n\nКому задача?", reply_markup=kb_assignee(cur.lastrowid))


@dp.callback_query(F.data.startswith("as:"))
async def cb_assignee(c: CallbackQuery) -> None:
    if not allowed(c.from_user.id):
        await c.answer()
        return
    _, tid, uid = c.data.split(":")
    tid, uid = int(tid), int(uid)
    r = get_task(tid)
    if not r:
        await c.answer("Задача не найдена", show_alert=True)
        return
    db.execute("UPDATE tasks SET assignee=? WHERE id=?", (uid, tid))
    db.commit()
    await c.message.edit_text(
        f"📌 {esc(r['text'])}\n→ <b>{uname(uid)}</b>\n\nСрок?",
        reply_markup=kb_deadline(tid),
    )
    await c.answer()


async def finalize_task(bot: Bot, tid: int, due: datetime | None,
                        chat_id: int, msg_id: int) -> None:
    pre = 1 if due and due - now_tz() <= timedelta(hours=24) else 0
    db.execute(
        "UPDATE tasks SET due=?, pre_notified=?, last_notified=NULL WHERE id=?",
        (due.isoformat() if due else None, pre, tid),
    )
    db.commit()
    r = get_task(tid)
    summary = f"📌 Задача {task_line(r)}"
    try:
        await bot.edit_message_text(summary, chat_id=chat_id, message_id=msg_id)
    except TelegramBadRequest:
        await bot.send_message(chat_id, summary)
    await announce(bot, summary, exclude_chat=chat_id)
    if r["assignee"]:
        await dm(
            bot,
            r["assignee"],
            f"🆕 Задача от <b>{uname(r['creator'])}</b>:\n"
            f"{esc(r['text'])}\nСрок: {fmt_due(r['due'])}",
            kb_remind(tid, bool(r["due"])),
        )


@dp.callback_query(F.data.startswith("dl:"))
async def cb_deadline(c: CallbackQuery) -> None:
    if not allowed(c.from_user.id):
        await c.answer()
        return
    _, tid, code = c.data.split(":")
    tid = int(tid)
    if not get_task(tid):
        await c.answer("Задача не найдена", show_alert=True)
        return
    if code == "cust":
        pending_due[(c.message.chat.id, c.from_user.id)] = (tid, c.message.message_id)
        await c.message.edit_text(
            "Напиши срок обычным сообщением:\n"
            "<code>сегодня</code> · <code>завтра 15:00</code> · "
            "<code>20.07</code> · <code>20.07 18:30</code>"
        )
        await c.answer()
        return
    await finalize_task(c.bot, tid, quick_due(code), c.message.chat.id, c.message.message_id)
    await c.answer()


@dp.message(Command("list"))
async def cmd_list(m: Message) -> None:
    if not allowed(m.from_user.id):
        return
    text, kb = render_list()
    await m.answer(text, reply_markup=kb)


@dp.message(Command("due"))
async def cmd_due(m: Message, command: CommandObject) -> None:
    if not allowed(m.from_user.id):
        return
    args = (command.args or "").split(maxsplit=1)
    if len(args) < 2 or not args[0].isdigit():
        await m.reply("Формат: /due 3 20.07 18:00")
        return
    tid = int(args[0])
    r = get_task(tid)
    if not r or r["done"]:
        await m.reply("Нет такой открытой задачи.")
        return
    due = parse_due(args[1])
    if not due:
        await m.reply("Не понял срок. Примеры: <code>завтра 15:00</code>, <code>20.07</code>")
        return
    pre = 1 if due - now_tz() <= timedelta(hours=24) else 0
    db.execute(
        "UPDATE tasks SET due=?, pre_notified=?, last_notified=NULL WHERE id=?",
        (due.isoformat(), pre, tid),
    )
    db.commit()
    await m.reply(f"⏰ {task_line(get_task(tid))}")


@dp.message(Command("edit"))
async def cmd_edit(m: Message, command: CommandObject) -> None:
    if not allowed(m.from_user.id):
        return
    args = (command.args or "").split(maxsplit=1)
    if len(args) < 2 or not args[0].isdigit():
        await m.reply("Формат: /edit 3 Новый текст задачи")
        return
    tid = int(args[0])
    r = get_task(tid)
    if not r or r["done"]:
        await m.reply("Нет такой открытой задачи.")
        return
    db.execute("UPDATE tasks SET text=? WHERE id=?", (args[1].strip(), tid))
    db.commit()
    await m.reply(f"✏️ {task_line(get_task(tid))}")


def kb_reassign(tid: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"→ {name}", callback_data=f"ra:{tid}:{uid}")]
        for uid, name in USERS.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("assign"))
async def cmd_assign(m: Message, command: CommandObject) -> None:
    if not allowed(m.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await m.reply("Формат: /assign 3")
        return
    r = get_task(int(arg))
    if not r or r["done"]:
        await m.reply("Нет такой открытой задачи.")
        return
    await m.reply(
        f"👤 Кому передать?\n#{r['id']} {esc(r['text'])}",
        reply_markup=kb_reassign(r["id"]),
    )


@dp.callback_query(F.data.startswith("ra:"))
async def cb_reassign(c: CallbackQuery) -> None:
    if not allowed(c.from_user.id):
        await c.answer()
        return
    _, tid, uid = c.data.split(":")
    tid, uid = int(tid), int(uid)
    r = get_task(tid)
    if not r or r["done"]:
        await c.answer("Уже закрыта или удалена", show_alert=True)
        return
    db.execute(
        "UPDATE tasks SET assignee=?, last_notified=NULL WHERE id=?", (uid, tid)
    )
    db.commit()
    r = get_task(tid)
    await c.message.edit_text(f"👤 {task_line(r)}")
    await announce(
        c.bot,
        f"👤 Задача теперь у <b>{uname(uid)}</b>: {esc(r['text'])}",
        exclude_chat=c.message.chat.id,
    )
    if uid != c.from_user.id:
        await dm(
            c.bot, uid,
            f"📨 <b>{uname(c.from_user.id)}</b> передал(а) тебе задачу:\n"
            f"{esc(r['text'])}\nСрок: {fmt_due(r['due'])}",
            kb_remind(tid, bool(r["due"])),
        )
    await c.answer()


@dp.message(Command("del"))
async def cmd_del(m: Message, command: CommandObject) -> None:
    if not allowed(m.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await m.reply("Формат: /del 3")
        return
    r = get_task(int(arg))
    if not r:
        await m.reply("Нет такой задачи.")
        return
    db.execute("DELETE FROM tasks WHERE id=?", (r["id"],))
    db.commit()
    await m.reply(f"🗑 Удалено: {esc(r['text'])}")


@dp.message(Command("seed"))
async def cmd_seed(m: Message) -> None:
    if not allowed(m.from_user.id):
        return
    if meta_get("seeded"):
        await m.reply("Стартовый список уже загружен.")
        return
    name_to_id = {name: uid for uid, name in USERS.items()}
    created, skipped = [], []
    for text, who in SEED_TASKS:
        uid = name_to_id.get(who)
        if not uid:
            skipped.append(f"{text} ({who})")
            continue
        db.execute(
            "INSERT INTO tasks(text, assignee, creator, created_at) VALUES(?,?,?,?)",
            (text, uid, m.from_user.id, now_tz().isoformat()),
        )
        created.append(text)
    db.commit()
    meta_set("seeded", "1")
    reply = f"✅ Загружено задач: {len(created)}."
    if skipped:
        reply += "\n⚠️ Пропущено (имя не найдено в USERS): " + "; ".join(skipped)
    reply += "\nСроки можно задать через /due, без срока — ежедневный пинок."
    await m.reply(reply)
    text, kb = render_list()
    await m.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("done:"))
async def cb_done(c: CallbackQuery) -> None:
    if not allowed(c.from_user.id):
        await c.answer()
        return
    tid = int(c.data.split(":")[1])
    r = get_task(tid)
    if not r or r["done"]:
        await c.answer("Уже закрыта или удалена")
        return
    db.execute(
        "UPDATE tasks SET done=1, done_at=? WHERE id=?", (now_tz().isoformat(), tid)
    )
    db.commit()
    if c.message.text and c.message.text.startswith("📋"):
        text, kb = render_list()
        await c.message.edit_text(text, reply_markup=kb)
    else:
        try:
            await c.message.edit_text(f"{c.message.html_text}\n\n✅ Готово")
        except TelegramBadRequest:
            pass
    await announce(bot=c.bot,
                   text=f"✅ <b>{uname(c.from_user.id)}</b> — сделано: {esc(r['text'])}",
                   exclude_chat=c.message.chat.id if c.message.chat.type != ChatType.PRIVATE else None)
    await c.answer("✅")


@dp.callback_query(F.data.startswith("del:"))
async def cb_del(c: CallbackQuery) -> None:
    if not allowed(c.from_user.id):
        await c.answer()
        return
    tid = int(c.data.split(":")[1])
    db.execute("DELETE FROM tasks WHERE id=?", (tid,))
    db.commit()
    if c.message.text and c.message.text.startswith("📋"):
        text, kb = render_list()
        await c.message.edit_text(text, reply_markup=kb)
    await c.answer("🗑 Удалено")


@dp.callback_query(F.data.startswith("snz:"))
async def cb_snooze(c: CallbackQuery) -> None:
    if not allowed(c.from_user.id):
        await c.answer()
        return
    _, tid, days = c.data.split(":")
    tid, days = int(tid), int(days)
    r = get_task(tid)
    if not r or r["done"]:
        await c.answer("Уже закрыта или удалена")
        return
    base = datetime.fromisoformat(r["due"]) if r["due"] else now_tz()
    new_due = max(base, now_tz()) + timedelta(days=days)
    db.execute(
        "UPDATE tasks SET due=?, pre_notified=1, last_notified=NULL WHERE id=?",
        (new_due.isoformat(), tid),
    )
    db.commit()
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await c.answer(f"⏰ Перенесено: {new_due.strftime('%d.%m %H:%M')}", show_alert=True)


@dp.message(F.text, ~F.text.startswith("/"))
async def maybe_due_input(m: Message) -> None:
    key = (m.chat.id, m.from_user.id)
    if key not in pending_due:
        return
    due = parse_due(m.text)
    if not due:
        await m.reply(
            "Не понял срок. Примеры: <code>сегодня</code>, <code>завтра 15:00</code>, "
            "<code>20.07 18:30</code>"
        )
        return
    tid, msg_id = pending_due.pop(key)
    await finalize_task(m.bot, tid, due, m.chat.id, msg_id)

# ---------------------------------------------------------------- напоминания

async def check_reminders(bot: Bot) -> None:
    now = now_tz()
    for r in db.execute("SELECT * FROM tasks WHERE done=0").fetchall():
        uid = r["assignee"]
        if not uid:
            continue

        if r["due"]:
            due = datetime.fromisoformat(r["due"])
            last = (
                datetime.fromisoformat(r["last_notified"])
                if r["last_notified"] else None
            )
            if now >= due:
                if not last or now - last >= timedelta(hours=24):
                    overdue = now - due >= timedelta(hours=12)
                    prefix = "🔴 Просрочено" if overdue else "🔔 Пора"
                    await dm(
                        bot, uid,
                        f"{prefix}: {esc(r['text'])}\nСрок: {fmt_due(r['due'])}",
                        kb_remind(r["id"], True),
                    )
                    db.execute(
                        "UPDATE tasks SET last_notified=? WHERE id=?",
                        (now.isoformat(), r["id"]),
                    )
                    db.commit()
            elif not r["pre_notified"] and due - now <= timedelta(hours=24):
                await dm(
                    bot, uid,
                    f"⏳ Завтра срок: {esc(r['text'])}\n({fmt_due(r['due'])})",
                    kb_remind(r["id"], True),
                )
                db.execute("UPDATE tasks SET pre_notified=1 WHERE id=?", (r["id"],))
                db.commit()
        else:
            if now.hour != NAG_HOUR:
                continue
            last = (
                datetime.fromisoformat(r["last_notified"])
                if r["last_notified"] else None
            )
            if last and last.astimezone(TZ).date() == now.date():
                continue
            await dm(
                bot, uid,
                f"📌 Висит задача без срока: {esc(r['text'])}\n"
                f"Задать срок: <code>/due {r['id']} завтра 15:00</code>",
                kb_remind(r["id"], False),
            )
            db.execute(
                "UPDATE tasks SET last_notified=? WHERE id=?",
                (now.isoformat(), r["id"]),
            )
            db.commit()


async def reminder_loop(bot: Bot) -> None:
    while True:
        try:
            await check_reminders(bot)
        except Exception:
            log.exception("reminder loop error")
        await asyncio.sleep(60)

# ---------------------------------------------------------------- запуск

async def main() -> None:
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    asyncio.create_task(reminder_loop(bot))
    log.info("CoParent Tasks запущен. Пользователи: %s", USERS)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
