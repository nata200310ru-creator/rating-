import asyncio
import logging
import os
from datetime import date, datetime
from typing import Optional

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, ChatMemberAdministrator, ChatMemberOwner
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не найден. Создай файл .env и укажи токен.")

DB_PATH = "reputation.db"
MIN_RATING = -10.0
MAX_RATING = 10.0

# Автоматические штрафы: фраза (в нижнем регистре) → (баллы, причина)
AUTO_PENALTIES = {
    "потерял огонёк": (-1.0, "потерял огонёк в TikTok"),
    "потерял огонек": (-1.0, "потерял огонёк в TikTok"),
    "потеряла огонёк": (-1.0, "потеряла огонёк в TikTok"),
    "потеряла огонек": (-1.0, "потеряла огонёк в TikTok"),
    "написать бывшей": (-1.0, "предложил(а) написать бывшей"),
    "написать бывшему": (-1.0, "предложил(а) написать бывшему"),
    "сомнительный поступок": (-0.5, "совершил(а) сомнительный поступок"),
    "нарушил негласное правило": (-1.0, "нарушил(а) негласное правило беседы"),
    "нарушила негласное правило": (-1.0, "нарушил(а) негласное правило беседы"),
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()

# ====================== База данных ======================

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                rating REAL DEFAULT 0.0,
                last_activity TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount REAL,
                reason TEXT,
                by_user_id INTEGER,
                timestamp TEXT,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        """)
        await db.commit()

async def get_or_create_user(user_id: int, username: Optional[str], full_name: str) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
        if row:
            return dict(row)
        await db.execute(
            "INSERT INTO users (user_id, username, full_name, rating, last_activity) VALUES (?, ?, ?, 0.0, NULL)",
            (user_id, username, full_name)
        )
        await db.commit()
        return {
            "user_id": user_id,
            "username": username,
            "full_name": full_name,
            "rating": 0.0,
            "last_activity": None
        }

async def update_rating(user_id: int, amount: float, reason: str, by_user_id: Optional[int] = None) -> float:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT rating FROM users WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return 0.0
        new_rating = max(MIN_RATING, min(MAX_RATING, row["rating"] + amount))
        await db.execute("UPDATE users SET rating = ? WHERE user_id = ?", (new_rating, user_id))
        await db.execute(
            "INSERT INTO history (user_id, amount, reason, by_user_id, timestamp) VALUES (?, ?, ?, ?, ?)",
            (user_id, amount, reason, by_user_id, datetime.utcnow().isoformat())
        )
        await db.commit()
        return new_rating

async def update_activity(user_id: int) -> bool:
    """Возвращает True, если начислили баллы за активность."""
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT last_activity, rating FROM users WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
        if not row or row["last_activity"] == today:
            return False
        await db.execute("UPDATE users SET last_activity = ? WHERE user_id = ?", (today, user_id))
        await db.commit()
        await update_rating(user_id, 0.5, "активность в беседе")
        return True

async def get_top(limit: int = 15):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT user_id, username, full_name, rating FROM users ORDER BY rating DESC LIMIT ?",
            (limit,)
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

async def get_history(user_id: int, limit: int = 10):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT amount, reason, timestamp, by_user_id FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit)
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

async def find_user_by_username(username: str):
    username = username.lstrip("@")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

# ====================== Вспомогательные функции ======================

async def is_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return isinstance(member, (ChatMemberAdministrator, ChatMemberOwner))
    except Exception:
        return False

def format_rating(rating: float) -> str:
    sign = "+" if rating > 0 else ""
    return f"{sign}{rating:.1f}"

async def extract_target_user(message: Message, command: Optional[CommandObject] = None):
    """Пытается найти целевого пользователя из реплая или @username в аргументах."""
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user

    if command and command.args:
        parts = command.args.split(maxsplit=1)
        if parts and parts[0].startswith("@"):
            username = parts[0][1:]
            user_data = await find_user_by_username(username)
            if user_data:
                # Возвращаем "фейкового" пользователя с нужными полями
                class FakeUser:
                    def __init__(self, data):
                        self.id = data["user_id"]
                        self.username = data["username"]
                        self.full_name = data["full_name"]
                return FakeUser(user_data)
    return None

# ====================== Хендлеры ======================

@router.message(Command("start", "help"))
async def cmd_help(message: Message):
    text = (
        "🤖 <b>Бот репутации беседы</b>\n\n"
        "Рейтинг участников от −10 до +10.\n\n"
        "<b>Команды:</b>\n"
        "/plus @username 1.0 причина — начислить баллы (только админы)\n"
        "/minus @username 0.5 причина — снять баллы (только админы)\n"
        "/rating [@username] — показать рейтинг\n"
        "/top — таблица лидеров\n"
        "/history [@username] — история изменений\n\n"
        "Также можно ответить командой на сообщение участника.\n"
        "За обычные сообщения +0.5 балла раз в день.\n"
        "Некоторые фразы автоматически снимают баллы (например «потерял огонёк»)."
    )
    await message.reply(text, parse_mode="HTML")

@router.message(Command("plus", "minus"))
async def cmd_change_rating(message: Message, command: CommandObject):
    if not message.chat or message.chat.type not in ("group", "supergroup"):
        await message.reply("Эта команда работает только в беседе.")
        return

    if not await is_admin(message.chat.id, message.from_user.id):
        await message.reply("Только администраторы чата могут менять рейтинг вручную.")
        return

    is_plus = command.command == "plus"
    target_user = await extract_target_user(message, command)

    if not target_user:
        await message.reply("Укажи участника через @username или ответь на его сообщение.")
        return

    # Парсим сумму и причину
    args = (command.args or "").strip()
    if message.reply_to_message:
        # Если реплай — аргументы после команды это сумма и причина
        parts = args.split(maxsplit=1)
    else:
        # Если @username — пропускаем первый токен
        parts = args.split(maxsplit=2)
        parts = parts[1:] if len(parts) > 1 else []

    if not parts:
        await message.reply("Укажи количество баллов, например: /plus @user 1.0 причина")
        return

    try:
        amount = float(parts[0].replace(",", "."))
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.reply("Неверное количество баллов. Пример: 1.5 или 0.5")
        return

    reason = parts[1] if len(parts) > 1 else ("начисление" if is_plus else "штраф")
    if not is_plus:
        amount = -abs(amount)

    await get_or_create_user(target_user.id, getattr(target_user, "username", None), getattr(target_user, "full_name", "Участник"))
    new_rating = await update_rating(target_user.id, amount, reason, message.from_user.id)

    sign = "+" if amount > 0 else ""
    mention = f"@{target_user.username}" if getattr(target_user, "username", None) else target_user.full_name
    await message.reply(
        f"{'✅' if amount > 0 else '❌'} {mention}: {sign}{amount:.1f} балл(а)\n"
        f"Причина: {reason}\n"
        f"Текущий рейтинг: <b>{format_rating(new_rating)}/10</b>",
        parse_mode="HTML"
    )

@router.message(Command("rating"))
async def cmd_rating(message: Message, command: CommandObject):
    target = await extract_target_user(message, command)
    if not target and not command.args:
        target = message.from_user

    if not target:
        await message.reply("Не нашёл участника.")
        return

    user = await get_or_create_user(target.id, getattr(target, "username", None), getattr(target, "full_name", "Участник"))
    mention = f"@{user['username']}" if user["username"] else user["full_name"]
    await message.reply(
        f"📊 Рейтинг {mention}: <b>{format_rating(user['rating'])}/10</b>",
        parse_mode="HTML"
    )

@router.message(Command("top"))
async def cmd_top(message: Message):
    top = await get_top(12)
    if not top:
        await message.reply("Пока нет данных о рейтинге.")
        return

    lines = ["🏆 <b>Рейтинг беседы</b>\n"]
    medals = ["🥇", "🥈", "🥉"]
    for i, user in enumerate(top, 1):
        medal = medals[i-1] if i <= 3 else f"{i}."
        mention = f"@{user['username']}" if user["username"] else user["full_name"]
        lines.append(f"{medal} {mention} — <b>{format_rating(user['rating'])}</b>")
    await message.reply("\n".join(lines), parse_mode="HTML")

@router.message(Command("history"))
async def cmd_history(message: Message, command: CommandObject):
    target = await extract_target_user(message, command)
    if not target and not command.args:
        target = message.from_user

    if not target:
        await message.reply("Не нашёл участника.")
        return

    history = await get_history(target.id)
    if not history:
        await message.reply("История пуста.")
        return

    mention = f"@{getattr(target, 'username', None) or ''}" or getattr(target, "full_name", "Участник")
    lines = [f"📜 История {mention}:\n"]
    for entry in history:
        sign = "+" if entry["amount"] > 0 else ""
        dt = entry["timestamp"][:16].replace("T", " ")
        lines.append(f"{dt} — {sign}{entry['amount']:.1f} ({entry['reason']})")
    await message.reply("\n".join(lines))

@router.message(F.chat.type.in_({"group", "supergroup"}) & ~F.text.startswith("/"))
async def on_group_message(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return

    user = message.from_user
    await get_or_create_user(user.id, user.username, user.full_name or "Участник")

    # Активность
    if await update_activity(user.id):
        # Можно тихо или с уведомлением. Пока тихо, чтобы не спамить.
        pass

    # Автоштрафы по фразам
    text = (message.text or "").lower()
    for phrase, (amount, reason) in AUTO_PENALTIES.items():
        if phrase in text:
            # Пытаемся найти упомянутого пользователя
            target = None
            if message.entities:
                for entity in message.entities:
                    if entity.type == "mention":
                        username = message.text[entity.offset:entity.offset + entity.length].lstrip("@")
                        target_data = await find_user_by_username(username)
                        if target_data:
                            class FakeUser:
                                def __init__(self, data):
                                    self.id = data["user_id"]
                                    self.username = data["username"]
                                    self.full_name = data["full_name"]
                            target = FakeUser(target_data)
                            break
                    elif entity.type == "text_mention" and entity.user:
                        target = entity.user
                        break

            # Если нет упоминания — штраф тому, кто написал
            if not target:
                target = user

            new_rating = await update_rating(target.id, amount, reason, user.id)
            mention = f"@{target.username}" if getattr(target, "username", None) else target.full_name
            await message.reply(
                f"🔥 {mention} — {reason}. Штраф {amount:.1f} балл(а).\n"
                f"Текущий рейтинг: <b>{format_rating(new_rating)}/10</b>",
                parse_mode="HTML"
            )
            break  # Один штраф за сообщение

# ====================== Запуск ======================

async def main():
    await init_db()
    dp.include_router(router)
    logger.info("Бот запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
