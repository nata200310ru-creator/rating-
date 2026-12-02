"""
Telegram Reputation Bot
Система репутации для групповой беседы
Рейтинг от -10 до +10
"""

import os
import math
from pathlib import Path
import logging
import sqlite3
from datetime import datetime, date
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

DB_PATH = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or ".") / "reputation.db"
MIN_RATING = -10.0
MAX_RATING = 10.0

# ==================== БАЗА ДАННЫХ ====================
def init_db():
    conn = sqlite3.connect(DB_PATH)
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
    conn.commit()
    conn.close()


def get_or_create_user(user_id: int, username: Optional[str], first_name: Optional[str]):
    conn = sqlite3.connect(DB_PATH)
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
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT rating FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else 0.0


def update_rating(user_id: int, delta: float, reason: str, by_user_id: int, by_username: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT rating FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    current = row[0] if row else 0.0
    new_rating = max(MIN_RATING, min(MAX_RATING, current + delta))
    c.execute("UPDATE users SET rating = ? WHERE user_id = ?", (new_rating, user_id))
    c.execute(
        "INSERT INTO history (user_id, delta, reason, by_user_id, by_username, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, delta, reason, by_user_id, by_username, datetime.now().isoformat())
    )
    conn.commit()
    conn.close()
    return new_rating


def get_top(limit: int = 15):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id, username, first_name, rating FROM users ORDER BY rating DESC LIMIT ?", (limit,))
    rows = c.fetchall()
    conn.close()
    return rows


def get_history(user_id: int, limit: int = 10):
    conn = sqlite3.connect(DB_PATH)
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
    conn = sqlite3.connect(DB_PATH)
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
        conn = sqlite3.connect(DB_PATH)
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
                conn = sqlite3.connect(DB_PATH)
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
        "Привет! Я бот репутации беседы.\n\n"
        "Команды:\n"
        "/plus @user 1 причина — начислить баллы\n"
        "/minus @user 0.5 причина — снять баллы\n"
        "/rating [@user] — посмотреть рейтинг\n"
        "/top — таблица лидеров\n"
        "/history @user — история\n\n"
        "Также можно писать:\n"
        "@username потерял огонёк"
    )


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
        f"Текущий рейтинг: {new_rating:.1f}/10"
    )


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
        f"Текущий рейтинг: {new_rating:.1f}/10"
    )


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
    await update.message.reply_text(f"📊 Рейтинг {display}: {rating:.1f}/10")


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


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    if not update.message.from_user or update.message.from_user.is_bot:
        return

    if update.message.sender_chat or update.effective_chat.type not in ("group", "supergroup"):
        return

    user = update.message.from_user
    get_or_create_user(user.id, user.username, user.first_name)

    text = update.message.text.lower()

    # 1. Автоматические штрафы по ключевым фразам
    for phrase, penalty in SPECIAL_PENALTIES.items():
        if user.id == OWNER_ID and not update.message.sender_chat and phrase in text:
            # Ищем, кому адресовано
            target = None
            if update.message.reply_to_message and update.message.reply_to_message.from_user:
                u = update.message.reply_to_message.from_user
                target = (u.id, u.username, u.first_name)
            elif "@" in update.message.text:
                target = find_user_by_mention(update.message.text, update.message)

            if target:
                uid, uname, fname = target
                get_or_create_user(uid, uname, fname)
                new_r = update_rating(
                    uid, -penalty, phrase,
                    user.id, user.username or user.first_name
                )
                display = f"@{uname}" if uname else fname
                await update.message.reply_text(
                    f"🔥 {display} {phrase}. Штраф −{penalty:.0f} балл. Текущий рейтинг: {new_r:.1f}/10"
                )
                return

    # 2. Активность (лимит +0.5 в день)
    if add_activity_point(user.id, 0.5):
        new_r = update_rating(
            user.id, 0.5, "активность в беседе",
            user.id, "система"
        )
        # Можно не спамить сообщением каждый раз, а только раз в день
        # await update.message.reply_text(f"+0.5 за активность. Рейтинг: {new_r:.1f}")


async def post_init(application: Application):
    init_db()
    logging.info("База данных инициализирована")


def reset_scores(owner_name):
    conn = sqlite3.connect(DB_PATH)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO history (user_id, delta, reason, by_user_id, by_username, timestamp) SELECT user_id, -rating, ?, ?, ?, ? FROM users WHERE rating != 0", ("Обнуление рейтинга", OWNER_ID, owner_name, datetime.now().isoformat()))
            return conn.execute("UPDATE users SET rating = 0 WHERE rating != 0").rowcount
    finally:
        conn.close()


async def reset_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from time import monotonic
    if update.effective_user.id != OWNER_ID or update.message.sender_chat:
        return
    if not context.args:
        context.chat_data["reset_until"] = monotonic() + 60
        await update.message.reply_text("Обнулить весь рейтинг этого бота? История сохранится. Для подтверждения отправь /reset_all да в течение минуты.")
        return
    if [arg.lower() for arg in context.args] != ["да"] or context.chat_data.pop("reset_until", 0) < monotonic():
        await update.message.reply_text("Баллы не изменены. Для начала отправь /reset_all.")
        return
    count = reset_scores(update.effective_user.username or update.effective_user.first_name)
    await update.message.reply_text(f"Готово. Обнулены ненулевые рейтинги: {count}. История сохранена.")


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

    application.add_handler(CommandHandler("reset_all", reset_all, filters=filters.User(user_id=OWNER_ID) & filters.ChatType.GROUPS & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("start", start, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("help", start, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("plus", plus_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("minus", minus_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("rating", rating_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("top", top_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))
    application.add_handler(CommandHandler("history", history_command, filters=filters.User(user_id=OWNER_ID) & ~filters.SenderChat.ALL))

    # Обработка всех текстовых сообщений в группах
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logging.info("Подключение к Telegram…")
    application.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
