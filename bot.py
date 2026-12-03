"""
Telegram Reputation Bot
Система репутации для групповой беседы
Рейтинг от -15 до +15
"""

import os
import math
import re
from pathlib import Path
import logging
import sqlite3
from datetime import datetime, date, timezone
from typing import Optional

from telegram import Update, ChatMemberAdministrator, ChatMemberOwner
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# ==================== КОНФИГУРАЦИЯ ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()  # Получите у @BotFather

# Permanent Telegram user ID, not a changeable username.
owner_setting = os.getenv("OWNER_ID", "").strip()
if not owner_setting.isascii() or not owner_setting.isdecimal() or int(owner_setting) <= 0:
    raise SystemExit("В Railway Variables задайте OWNER_ID — ваш числовой Telegram ID.")
OWNER_ID = int(owner_setting)

from contextvars import ContextVar
from functools import wraps, lru_cache

CHAT_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or ".") / "chat_ratings"
_active_path = ContextVar("chat_db_path")  # No fallback to the old global database.

@lru_cache(maxsize=2048)
def prepare_chat(chat_id):
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    path = CHAT_DIR / f"{int(chat_id)}.sqlite3"
    init_db(path)
    return path

def in_group_db(handler):
    @wraps(handler)
    async def wrapped(update, context):
        chat = update.effective_chat
        if not chat or chat.type not in ("group", "supergroup"):
            if update.message and update.message.text and update.message.text.startswith("/"):
                await update.message.reply_text("Отправь эту команду в нужной группе: у каждой беседы свой рейтинг.")
            return
        tok = _active_path.set(prepare_chat(chat.id))
        try:
            return await handler(update, context)
        finally:
            _active_path.reset(tok)
    return wrapped

MIN_RATING = -15.0
MAX_RATING = 15.0

# ==================== БАЗА ДАННЫХ ====================
def init_db(path):
    conn = sqlite3.connect(path)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            rating REAL DEFAULT 0.0,
            last_activity_date TEXT,
            activity_points_today REAL DEFAULT 0.0
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            delta REAL,
            reason TEXT,
            by_user_id INTEGER,
            by_username TEXT,
            timestamp TEXT
        )
    """)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS auto_seen(chat INTEGER,msg INTEGER, PRIMARY KEY(chat,msg));
        CREATE TABLE IF NOT EXISTS good_daily(chat INTEGER, uid INTEGER, day TEXT, PRIMARY KEY(chat,uid,day));
        CREATE TABLE IF NOT EXISTS auto_day(chat INTEGER,uid INTEGER,day TEXT,n INTEGER DEFAULT 0,compliment INTEGER DEFAULT 0,PRIMARY KEY(chat,uid,day));
        CREATE TABLE IF NOT EXISTS sw_events(chat INTEGER,uid INTEGER,ts INTEGER,n INTEGER);
        CREATE INDEX IF NOT EXISTS sw_index ON sw_events(chat,uid,ts);
        CREATE TABLE IF NOT EXISTS sw_lock(chat INTEGER,uid INTEGER,ts INTEGER,PRIMARY KEY(chat,uid));
    """)
    conn.commit()
    conn.close()


def get_or_create_user(user_id: int, username: Optional[str], first_name: Optional[str]):
    conn = sqlite3.connect(_active_path.get())
    c = conn.cursor()
    c.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if not row:
        c.execute(
            "INSERT INTO users (user_id, username, first_name, rating) VALUES (?, ?, ?, 0)",
            (user_id, username or "", first_name or "")
        )
        conn.commit()
    else:
        # Обновляем username/first_name если изменились
        c.execute(
            "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
            (username or "", first_name or "", user_id)
        )
        conn.commit()
    conn.close()


def get_rating(user_id: int) -> float:
    conn = sqlite3.connect(_active_path.get())
    c = conn.cursor()
    c.execute("SELECT rating FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else 0.0


def update_rating(user_id: int, delta: float, reason: str, by_user_id: int, by_username: str):
    conn = sqlite3.connect(_active_path.get())
    c = conn.cursor()
    c.execute("SELECT rating FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    current = row[0] if row else 0.0
    new_rating = max(MIN_RATING, min(MAX_RATING, current + delta))
    c.execute("UPDATE users SET rating = ? WHERE user_id = ?", (new_rating, user_id))
    c.execute(
        "INSERT INTO history (user_id, delta, reason, by_user_id, by_username, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, new_rating-current, reason, by_user_id, by_username, datetime.now().isoformat())
    )
    conn.commit()
    conn.close()
    return new_rating


def get_top(limit: int = 15):
    conn = sqlite3.connect(_active_path.get())
    c = conn.cursor()
    c.execute("SELECT user_id, username, first_name, rating FROM users ORDER BY rating DESC LIMIT ?", (limit,))
    rows = c.fetchall()
    conn.close()
    return rows


def get_history(user_id: int, limit: int = 10):
    conn = sqlite3.connect(_active_path.get())
    c = conn.cursor()
    c.execute(
        "SELECT delta, reason, by_username, timestamp FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, limit)
    )
    rows = c.fetchall()
    conn.close()
    return rows


def reset_daily_activity_if_needed(user_id: int):
    today = date.today().isoformat()
    conn = sqlite3.connect(_active_path.get())
    c = conn.cursor()
    c.execute("SELECT last_activity_date, activity_points_today FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if not row or row[0] != today:
        c.execute(
            "UPDATE users SET last_activity_date = ?, activity_points_today = 0 WHERE user_id = ?",
            (today, user_id)
        )
        conn.commit()
        activity = 0.0
    else:
        activity = row[1]
    conn.close()
    return activity


def add_activity_point(user_id: int, amount: float = 0.5):
    activity = reset_daily_activity_if_needed(user_id)
    if activity + amount <= 0.5:  # лимит +0.5 в день
        conn = sqlite3.connect(_active_path.get())
        c = conn.cursor()
        c.execute(
            "UPDATE users SET activity_points_today = activity_points_today + ? WHERE user_id = ?",
            (amount, user_id)
        )
        conn.commit()
        conn.close()
        return True
    return False


# ==================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ====================
def is_admin(user_id: int) -> bool:
    return user_id == OWNER_ID


def format_user(user) -> str:
    if user.username:
        return f"@{user.username}"
    return user.first_name or f"id{user.id}"


def find_user_by_mention(text: str, message) -> Optional[tuple]:
    """Пытается найти пользователя по @username или reply"""
    # Если это reply — берём автора реплая
    if message.reply_to_message and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        return u.id, u.username, u.first_name

    # Ищем @username в тексте
    if "@" in text:
        parts = text.split()
        for part in parts:
            if part.startswith("@"):
                username = part[1:].lower()
                # Ищем в базе
                conn = sqlite3.connect(_active_path.get())
                c = conn.cursor()
                c.execute("SELECT user_id, username, first_name FROM users WHERE lower(username) = ?", (username,))
                row = c.fetchone()
                conn.close()
                if row:
                    return row[0], row[1], row[2]
    return None


# ==================== ОБРАБОТЧИКИ ====================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Я бот репутации беседы. Версия: audio-2.\n\n"
        "Команды:\n"
        "/plus @user 1 причина — начислить баллы\n"
        "/minus @user 0.5 причина — снять баллы\n"
        "/rating [@user] — посмотреть рейтинг\n"
        "/top — таблица лидеров\n"
        "/history @user — история\n\n"
        "Также можно писать:\n"
        "@username потерял огонёк"
    )


@in_group_db
async def plus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Только администраторы могут начислять баллы вручную.")
        return

    args = list(context.args or [])
    target = find_user_by_mention(" ".join(args), update.message)
    if args and args[0].startswith("@"):
        args.pop(0)
    if not args:
        await update.message.reply_text("Использование: /plus @username 1 причина")
        return

    if not target:
        await update.message.reply_text("Не нашёл пользователя. Ответьте на его сообщение или укажите @username.")
        return

    try:
        amount = float(args[0].replace(",", "."))
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Неверное количество баллов.")
        return

    reason = " ".join(args[1:])[:240] if len(args) > 1 else "начисление"

    user_id, username, first_name = target
    get_or_create_user(user_id, username, first_name)

    new_rating = update_rating(
        user_id, amount, reason,
        update.effective_user.id,
        update.effective_user.username or update.effective_user.first_name
    )

    display = f"@{username}" if username else first_name
    await update.message.reply_text(
        f"✅ {display} получил(а) +{amount} балл(а).\n"
        f"Причина: {reason}\n"
        f"Текущий рейтинг: {new_rating:.1f}/15"
    )


@in_group_db
async def minus_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Только администраторы могут снимать баллы вручную.")
        return

    args = list(context.args or [])
    target = find_user_by_mention(" ".join(args), update.message)
    if args and args[0].startswith("@"):
        args.pop(0)
    if not args:
        await update.message.reply_text("Использование: /minus @username 0.5 причина")
        return

    if not target:
        await update.message.reply_text("Не нашёл пользователя.")
        return

    try:
        amount = float(args[0].replace(",", "."))
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Неверное количество баллов.")
        return

    reason = " ".join(args[1:])[:240] if len(args) > 1 else "штраф"

    user_id, username, first_name = target
    get_or_create_user(user_id, username, first_name)

    new_rating = update_rating(
        user_id, -amount, reason,
        update.effective_user.id,
        update.effective_user.username or update.effective_user.first_name
    )

    display = f"@{username}" if username else first_name
    await update.message.reply_text(
        f"❌ {display} получил(а) штраф −{amount} балл(а).\n"
        f"Причина: {reason}\n"
        f"Текущий рейтинг: {new_rating:.1f}/15"
    )


@in_group_db
async def rating_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        target = find_user_by_mention(" ".join(context.args), update.message)
        if not target:
            await update.message.reply_text("Пользователь не найден.")
            return
        user_id, username, first_name = target
    else:
        u = update.effective_user
        user_id, username, first_name = u.id, u.username, u.first_name

    get_or_create_user(user_id, username, first_name)
    rating = get_rating(user_id)
    display = f"@{username}" if username else first_name
    await update.message.reply_text(f"📊 Рейтинг {display}: {rating:.1f}/15")


@in_group_db
async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = get_top(15)
    if not rows:
        await update.message.reply_text("Пока никого нет в рейтинге.")
        return

    text = "🏆 Рейтинг беседы\n\n"
    medals = ["🥇", "🥈", "🥉"]
    for i, (uid, uname, fname, rating) in enumerate(rows, 1):
        medal = medals[i-1] if i <= 3 else f"{i}."
        display = f"@{uname}" if uname else fname or f"id{uid}"
        text += f"{medal} {display} — {rating:+.1f}\n"

    await update.message.reply_text(text)


@in_group_db
async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        target_id = update.effective_user.id
        display = "Ваша"
    else:
        target = find_user_by_mention(" ".join(context.args), update.message)
        if not target:
            await update.message.reply_text("Пользователь не найден.")
            return
        target_id, username, first_name = target
        display = f"@{username}" if username else first_name

    rows = get_history(target_id, 10)
    if not rows:
        await update.message.reply_text(f"У {display} пока нет истории.")
        return

    text = f"📜 История {display}:\n\n"
    for delta, reason, by_name, ts in rows:
        sign = "+" if delta > 0 else ""
        text += f"{sign}{delta:.1f} — {reason} (от {by_name})\n"
    await update.message.reply_text(text)


# ==================== АВТОМАТИЧЕСКИЕ ШТРАФЫ И АКТИВНОСТЬ ====================
SPECIAL_PENALTIES = {
    "потерял огонёк": 1.0,
    "потерял огонек": 1.0,
    "потерял огонь": 1.0,
    "предложил написать бывшей": 1.0,
    "предложил написать бывшему": 1.0,
}


# Словари: целые слова и фразы, без учёта регистра, ё = е.
GOOD = {'спасибо', 'благодарю', 'пожалуйста', 'извини', 'извините'}
BAD = {'идиот', 'идиотка', 'хам', 'хамка', 'тупица'}
COMPLIMENTS = {'ты молодец', 'ты умница', 'ты красавчик', 'ты прекрасна', 'ты прекрасен', 'ты потрясающая', 'ты потрясающий', 'отличная работа'}
SWEARS = {'блядь','блять','бля','хуй','хуя','хуем','нахуй','пизда','пиздец','пиздеть','ебать','ебаный','ебаная','заебал','заебала','ебануться'}


def automatic(m, special=None):
    g,u=m.chat_id,m.from_user.id
    ts=int(m.date.timestamp()); day=m.date.astimezone(timezone.utc).date().isoformat()
    tokens=re.findall(r'\w+',m.text.casefold().replace('ё','е'))
    phrase=' '+' '.join(tokens)+' '; words=set(tokens)
    notes=[]
    c=sqlite3.connect(_active_path.get())
    try:
        with c:
            if not c.execute('INSERT OR IGNORE INTO auto_seen VALUES(?,?)',(g,m.message_id)).rowcount:return []
            def register(uid,name,first):
                c.execute('INSERT INTO users(user_id,username,first_name) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,first_name=excluded.first_name',(uid,name or '',first or ''))
            def change(uid,display,delta,reason):
                old=c.execute('SELECT rating FROM users WHERE user_id=?',(uid,)).fetchone()[0];new=max(MIN_RATING,min(MAX_RATING,old+delta))
                if new==old:return
                c.execute('UPDATE users SET rating=? WHERE user_id=?',(new,uid));c.execute('INSERT INTO history(user_id,delta,reason,by_user_id,by_username,timestamp) VALUES(?,?,?,?,?,?)',(uid,new-old,reason,u,'система',m.date.isoformat()))
                notes.append(f'{display}: {new-old:+g} ({reason}) → {new:g}/15')
            display=format_user(m.from_user);register(u,m.from_user.username,m.from_user.first_name)
            if special:
                (uid,name,first),reason=special;register(uid,name,first);change(uid,'@'+name if name else first,-1,reason)
            key=(g,u,day);c.execute('INSERT INTO auto_day(chat,uid,day,n) VALUES(?,?,?,1) ON CONFLICT(chat,uid,day) DO UPDATE SET n=n+1',key)
            n,used=c.execute('SELECT n,compliment FROM auto_day WHERE chat=? AND uid=? AND day=?',key).fetchone()
            if n==61:change(u,display,1,'61 сообщение за день')
            foul=sum(w in SWEARS for w in tokens)
            if foul:
                c.execute('DELETE FROM sw_events WHERE chat=? AND uid=? AND ts<=?',(g,u,ts-18000));c.execute('INSERT INTO sw_events VALUES(?,?,?,?)',(g,u,ts,foul));count=c.execute('SELECT SUM(n) FROM sw_events WHERE chat=? AND uid=? AND ts>? AND ts<=?',(g,u,ts-18000,ts)).fetchone()[0];last=c.execute('SELECT ts FROM sw_lock WHERE chat=? AND uid=?',(g,u)).fetchone()
                if count>10 and (not last or ts-last[0]>=18000):
                    change(u,display,-3,'более 10 матов за 5 часов');c.execute('INSERT OR REPLACE INTO sw_lock VALUES(?,?,?)',(g,u,ts))
            if words & BAD:change(u,display,-0.5,'плохие слова')
            elif not foul and not special:
                if any(' '+v+' ' in phrase for v in COMPLIMENTS):
                    if not used:
                        change(u,display,5,'комплимент');c.execute('UPDATE auto_day SET compliment=1 WHERE chat=? AND uid=? AND day=?',key)
                elif words & GOOD:
                    if c.execute('INSERT OR IGNORE INTO good_daily VALUES(?,?,?)',key).rowcount:
                        change(u,display,3,'хорошие слова — дневной бонус')
    finally:c.close()
    return notes


@in_group_db
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m=update.message
    if not m or not m.text or not m.from_user or m.from_user.is_bot or m.sender_chat or m.chat.type not in ('group','supergroup'):return
    special=None
    if m.from_user.id==OWNER_ID:
        for phrase in SPECIAL_PENALTIES:
            if phrase in m.text.lower():
                target=find_user_by_mention(m.text,m)
                if target:special=(target,phrase)
                break
    notes=automatic(m,special)
    if notes:await m.reply_text('📊 '+ '\n'.join(notes))


async def post_init(application: Application):
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    logging.info("База данных инициализирована")


def reset_scores(owner_name):
    conn = sqlite3.connect(_active_path.get())
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO history (user_id, delta, reason, by_user_id, by_username, timestamp) SELECT user_id, -rating, ?, ?, ?, ? FROM users WHERE rating != 0", ("Обнуление рейтинга", OWNER_ID, owner_name, datetime.now().isoformat()))
            return conn.execute("UPDATE users SET rating = 0 WHERE rating != 0").rowcount
    finally:
        conn.close()


@in_group_db
async def reset_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from time import monotonic
    if update.effective_user.id != OWNER_ID or update.message.sender_chat:
        return
    if not context.args:
        context.chat_data["reset_until"] = monotonic() + 60
        await update.message.reply_text("Обнулить рейтинг только этой беседы? История сохранится. Для подтверждения отправь /reset_all да в течение минуты.")
        return
    if [arg.lower() for arg in context.args] != ["да"] or context.chat_data.pop("reset_until", 0) < monotonic():
        await update.message.reply_text("Баллы не изменены. Для начала отправь /reset_all.")
        return
    count = reset_scores(update.effective_user.username or update.effective_user.first_name)
    await update.message.reply_text(f"Готово. Обнулены ненулевые рейтинги: {count}. История сохранена.")


from contextlib import closing
from secrets import token_urlsafe
from time import monotonic
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, ChatMemberHandler
from telegram.error import TelegramError


def group_db():
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CHAT_DIR / 'audio_groups.db')
    conn.execute('CREATE TABLE IF NOT EXISTS rooms(id INTEGER PRIMARY KEY, title TEXT NOT NULL)')
    return conn

async def remember_group(update, ctx):
    chat = update.effective_chat
    if not chat or chat.type not in ('group', 'supergroup'):
        return
    member = update.my_chat_member
    gone = member and member.new_chat_member.status in ('left', 'kicked')
    with closing(group_db()) as conn, conn:
        if gone:
            conn.execute('DELETE FROM rooms WHERE id=?', (chat.id,))
        else:
            conn.execute('INSERT INTO rooms VALUES(?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title WHERE title!=excluded.title', (chat.id, chat.title or 'Без названия'))


def audio_menu(key, rooms, page):
    def btn(text, action):
        return InlineKeyboardButton(text, callback_data=f'aud:{key}:{action}')
    rows = [[btn(f'{name[:36]} · {gid}', f's{gid}')] for gid,name in rooms[page*8:page*8+8]]
    nav = []
    if page: nav.append(btn('←', f'p{page-1}'))
    if (page+1)*8<len(rooms): nav.append(btn('→', f'p{page+1}'))
    if nav: rows.append(nav)
    return InlineKeyboardMarkup(rows+[[btn('Отмена','x')]])

async def chat_id(update, ctx):
    await update.message.reply_text(f'ID этой беседы: {update.effective_chat.id}')

async def choose_audio(update, ctx):
    m = update.message
    if m.chat.type!='private' or m.from_user.id!=OWNER_ID: return
    if m.voice: kind, media = 'voice', m.voice
    elif m.audio: kind, media = 'audio', m.audio
    elif m.document and ((m.document.mime_type or '').startswith('audio/') or Path(m.document.file_name or '').suffix.lower() in {'.mp3','.ogg','.oga','.opus','.wav','.m4a','.aac','.flac','.amr','.weba','.webm','.aif','.aiff','.wma','.m4b','.3gp'}): kind, media = 'document', m.document
    else:
        await m.reply_text('Не распознал аудио. Пришли голосовое, MP3 или аудиофайл с расширением в имени.')
        return
    with closing(group_db()) as conn:
        rooms = conn.execute('SELECT id,title FROM rooms ORDER BY title,id').fetchall()
    if not rooms:
        await m.reply_text('Пока нет известных бесед. Отправь в нужной группе /chatid от своего аккаунта, затем пришли аудио снова.')
        return
    pending = ctx.user_data.setdefault('audio_outbox', {})
    now = monotonic()
    for old in list(pending):
        if pending[old][0]<=now: del pending[old]
    key = token_urlsafe(8)
    pending[key] = (now+1800,kind,media.file_id,rooms)
    await m.reply_text('В какую беседу отправить?', reply_markup=audio_menu(key,rooms,0))

async def audio_click(update, ctx):
    q = update.callback_query
    if q.from_user.id!=OWNER_ID or not q.message or q.message.chat.id!=OWNER_ID:
        await q.answer('Нет доступа'); return
    _,key,action = q.data.split(':',2)
    pending = ctx.user_data.get('audio_outbox',{}); item = pending.get(key)
    if not item or item[0]<=monotonic():
        pending.pop(key,None); await q.answer('Выбор устарел. Пришли аудио ещё раз.',show_alert=True);return
    _,kind,file_id,rooms = item
    await q.answer()
    if action.startswith('p'):
        await q.edit_message_reply_markup(reply_markup=audio_menu(key,rooms,int(action[1:])));return
    pending.pop(key,None)  # consume before sending; repeated clicks cannot resend
    if action=='x': await q.edit_message_text('Отменено.');return
    gid = int(action[1:]); names=dict(rooms)
    if gid not in names: return
    try:
        if kind=='voice': await ctx.bot.send_voice(chat_id=gid,voice=file_id)
        elif kind=='document': await ctx.bot.send_document(chat_id=gid,document=file_id)
        else: await ctx.bot.send_audio(chat_id=gid,audio=file_id)
    except TelegramError:
        await q.edit_message_text('Доставка не подтверждена. Проверь беседу и разрешение бота отправлять аудио.');return
    await q.edit_message_text('Отправлено: '+names[gid])


async def report_error(update, ctx):
    logging.getLogger(__name__).error('Ошибка обработки сообщения', exc_info=ctx.error)
    m = getattr(update, 'effective_message', None)
    if m and m.chat.type == 'private' and m.chat.id == OWNER_ID:
        await m.reply_text(f'Не удалось обработать сообщение ({type(ctx.error).__name__}). Подробности в Deploy Logs.')

def main():
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO
    )

    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not BOT_TOKEN:
        raise SystemExit("В Railway откройте Variables и добавьте BOT_TOKEN от BotFather.")
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_error_handler(report_error)
    application.add_handler(MessageHandler(filters.ChatType.GROUPS, remember_group), group=-1)
    application.add_handler(ChatMemberHandler(remember_group, ChatMemberHandler.MY_CHAT_MEMBER), group=-1)
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.User(user_id=OWNER_ID) & ~filters.TEXT, choose_audio))
    application.add_handler(CommandHandler('chatid', chat_id, filters=filters.ChatType.GROUPS & filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CallbackQueryHandler(audio_click, pattern=r'^aud:[A-Za-z0-9_-]+:(?:x|p[0-9]+|s-[0-9]+)$'))
    application.add_handler(CommandHandler("reset_all", reset_all, filters=filters.User(user_id=OWNER_ID) & filters.ChatType.GROUPS & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("start", start, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("help", start, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("plus", plus_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("minus", minus_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("rating", rating_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("top", top_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("history", history_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))

    # Обработка всех текстовых сообщений в группах
    application.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, handle_message))

    logging.info("Подключение к Telegram…")
    application.run_polling(allowed_updates=["message", "callback_query", "my_chat_member"])


if __name__ == "__main__":
    main()
