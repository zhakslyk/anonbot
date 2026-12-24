import asyncio
import html
import logging
import os
import secrets
import string
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    LinkPreviewOptions,
    Message,
    PreCheckoutQuery,
    ReplyParameters,
    TelegramObject,
    User,
)

# ================= КОНФИГУРАЦИЯ (ENV) =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
# Опционально: ID приватного чата/канала для логов. Если 0 — логи идут админу в ЛС.
LOG_CHAT_ID = int(os.getenv("LOG_CHAT_ID", "0")) or ADMIN_ID
SUPPORT_CONTACT = os.getenv("SUPPORT_CONTACT", "").strip()

DB_PATH = os.getenv("DB_PATH", "anon_bot.db")
REVEAL_PRICE_STARS = int(os.getenv("REVEAL_PRICE_STARS", "10000"))
THROTTLE_SECONDS = float(os.getenv("THROTTLE_SECONDS", "2.0"))
UNREVEALED_TTL_DAYS = int(os.getenv("UNREVEALED_TTL_DAYS", "30"))

MAX_TEXT_LEN = 3600
MAX_CAPTION_LEN = 850

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("anon_bot")

private_router = Router(name="private")
private_router.message.filter(F.chat.type == ChatType.PRIVATE)
private_router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
# pre_checkout_query не имеет объекта chat, поэтому фильтр чата на него не ставим

_in_flight_users: set[int] = set()


# ================= ХЕЛПЕРЫ ФОРМАТИРОВАНИЯ =================
def format_user_html(
    user_id: int, username: str | None, full_name: str | None
) -> str:
    safe_name = html.escape(full_name or "Пользователь")
    mention = f'<a href="tg://user?id={user_id}">{safe_name}</a>'
    uname = f" (@{html.escape(username)})" if username else " (без @username)"
    return f"{mention}{uname} | ID: <code>{user_id}</code>"


def truncate_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ================= БАЗА ДАННЫХ =================
class Database:
    def __init__(self, path: str) -> None:
        self._path = path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self._path)
        self._conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL;")
        await self.conn.execute("PRAGMA busy_timeout=5000;")
        await self.conn.execute("PRAGMA synchronous=NORMAL;")
        await self.conn.execute("PRAGMA foreign_keys=ON;")

        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                code TEXT UNIQUE NOT NULL,
                username TEXT,
                full_name TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS anon_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receiver_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_msg_id INTEGER NOT NULL,
                header_msg_id INTEGER NOT NULL,
                is_revealed INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_anon_created ON anon_messages (created_at);

            CREATE TABLE IF NOT EXISTS message_refs (
                receiver_id INTEGER NOT NULL,
                tg_msg_id INTEGER NOT NULL,
                anon_msg_id INTEGER NOT NULL,
                PRIMARY KEY (receiver_id, tg_msg_id),
                FOREIGN KEY (anon_msg_id) REFERENCES anon_messages(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS blocks (
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (blocker_id, blocked_id)
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                anon_msg_id INTEGER NOT NULL,
                amount_xtr INTEGER NOT NULL,
                telegram_payment_charge_id TEXT UNIQUE NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )
        await self.conn.commit()
        await self.cleanup_old_unrevealed(UNREVEALED_TTL_DAYS)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def cleanup_old_unrevealed(self, days: int) -> None:
        """Чистим только старые неоплаченные сообщения; оплаченные и платежи храним."""
        cutoff = int(time.time()) - days * 86400
        await self.conn.execute(
            "DELETE FROM anon_messages WHERE is_revealed = 0 AND created_at < ?",
            (cutoff,),
        )
        await self.conn.commit()

    @staticmethod
    def _generate_code(length: int = 7) -> str:
        alphabet = string.ascii_lowercase + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(length))

    async def upsert_user(self, user: User) -> str:
        """Сохраняет/обновляет профиль (username, имя) и возвращает персональный код."""
        now = int(time.time())
        async with self.conn.execute(
            "SELECT code FROM users WHERE user_id = ?", (user.id,)
        ) as cur:
            row = await cur.fetchone()
            if row:
                await self.conn.execute(
                    """
                    UPDATE users
                    SET username = ?, full_name = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (user.username, user.full_name, now, user.id),
                )
                await self.conn.commit()
                return str(row["code"])

        for _ in range(10):
            code = self._generate_code(7)
            try:
                await self.conn.execute(
                    """
                    INSERT INTO users (user_id, code, username, full_name, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (user.id, code, user.username, user.full_name, now, now),
                )
                await self.conn.commit()
                return code
            except aiosqlite.IntegrityError:
                async with self.conn.execute(
                    "SELECT code FROM users WHERE user_id = ?", (user.id,)
                ) as cur:
                    existing = await cur.fetchone()
                    if existing:
                        return str(existing["code"])
        raise RuntimeError("Failed to generate unique referral code")

    async def get_user_by_code(self, code: str) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT user_id, username, full_name FROM users WHERE code = ?", (code,)
        ) as cur:
            return await cur.fetchone()

    async def get_user(self, user_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT user_id, username, full_name FROM users WHERE user_id = ?",
            (user_id,),
        ) as cur:
            return await cur.fetchone()

    async def create_anon_message(
        self,
        receiver_id: int,
        sender_id: int,
        sender_msg_id: int,
        header_msg_id: int,
        tracked_msg_ids: list[int],
        is_revealed: bool = False,
    ) -> int:
        now = int(time.time())
        cur = await self.conn.execute(
            """
            INSERT INTO anon_messages
                (receiver_id, sender_id, sender_msg_id, header_msg_id, is_revealed, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                receiver_id,
                sender_id,
                sender_msg_id,
                header_msg_id,
                1 if is_revealed else 0,
                now,
            ),
        )
        anon_msg_id = int(cur.lastrowid)
        await self.conn.executemany(
            """
            INSERT OR REPLACE INTO message_refs (receiver_id, tg_msg_id, anon_msg_id)
            VALUES (?, ?, ?)
            """,
            [(receiver_id, tg_id, anon_msg_id) for tg_id in tracked_msg_ids],
        )
        await self.conn.commit()
        return anon_msg_id

    async def get_anon_message(self, anon_msg_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM anon_messages WHERE id = ?", (anon_msg_id,)
        ) as cur:
            return await cur.fetchone()

    async def get_anon_by_reply(
        self, receiver_id: int, replied_msg_id: int
    ) -> aiosqlite.Row | None:
        async with self.conn.execute(
            """
            SELECT m.* FROM anon_messages m
            JOIN message_refs r ON r.anon_msg_id = m.id
            WHERE r.receiver_id = ? AND r.tg_msg_id = ?
            """,
            (receiver_id, replied_msg_id),
        ) as cur:
            return await cur.fetchone()

    async def mark_revealed_and_record_payment(
        self,
        anon_msg_id: int,
        user_id: int,
        amount_xtr: int,
        charge_id: str,
    ) -> None:
        now = int(time.time())
        await self.conn.execute(
            "UPDATE anon_messages SET is_revealed = 1 WHERE id = ?", (anon_msg_id,)
        )
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO payments
                (user_id, anon_msg_id, amount_xtr, telegram_payment_charge_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, anon_msg_id, amount_xtr, charge_id, now),
        )
        await self.conn.commit()

    async def block_sender(self, blocker_id: int, blocked_id: int) -> None:
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO blocks (blocker_id, blocked_id, created_at)
            VALUES (?, ?, ?)
            """,
            (blocker_id, blocked_id, int(time.time())),
        )
        await self.conn.commit()

    async def is_blocked(self, blocker_id: int, sender_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
            (blocker_id, sender_id),
        ) as cur:
            return (await cur.fetchone()) is not None


# ================= АНТИСПАМ =================
class ThrottlingMiddleware(BaseMiddleware):
    def __init__(self, rate_limit: float) -> None:
        self._rate_limit = rate_limit
        self._last_seen: dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.from_user:
            # Никогда не дропаем подтверждения оплаты Telegram Stars!
            if event.successful_payment is not None:
                return await handler(event, data)

            now = time.monotonic()
            user_id = event.from_user.id
            if len(self._last_seen) > 10_000:
                cutoff = now - self._rate_limit * 5
                self._last_seen = {
                    uid: ts for uid, ts in self._last_seen.items() if ts > cutoff
                }

            if now - self._last_seen.get(user_id, 0.0) < self._rate_limit:
                return None
            self._last_seen[user_id] = now

        return await handler(event, data)


# ================= СОСТОЯНИЯ И КЛАВИАТУРЫ =================
class AnonState(StatesGroup):
    waiting_for_message = State()


def get_main_menu_kb(full_url: str) -> InlineKeyboardMarkup:
    """Убрана кнопка «Добавить бота в чат» — остались только копирование и репост."""
    share_text = "Задай мне анонимный вопрос! 👇"
    share_url = f"https://t.me/share/url?url={quote(full_url)}&text={quote(share_text)}"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📋 Скопировать ссылку",
                    copy_text=CopyTextButton(text=full_url),
                )
            ],
            [
                InlineKeyboardButton(
                    text="📤 Поделиться ссылкой",
                    url=share_url,
                )
            ],
        ]
    )


def get_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✖ Отменить отправку",
                    callback_data="cancel_send",
                )
            ]
        ]
    )


def get_incoming_anon_kb(
    anon_msg_id: int, show_reveal: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if show_reveal:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👀 Узнать отправителя ({REVEAL_PRICE_STARS} ⭐)",
                    callback_data=f"reveal:{anon_msg_id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🚫 Заблокировать отправителя",
                callback_data=f"block:{anon_msg_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_main_menu(bot: Bot, db: Database, user: User) -> None:
    me = await bot.me()
    bot_username = me.username or ""
    code = await db.upsert_user(user)
    deep_link = f"t.me/{bot_username}?start={code}"
    full_url = f"https://{deep_link}"

    text = (
        "<b>Начни получать анонимные вопросы прямо сейчас</b> 👀\n\n"
        "🔗 Ссылка для получения анонимных вопросов:\n"
        f"<blockquote><code>{deep_link}</code></blockquote>\n\n"
        "<b>Размести эту ссылку</b> ☝️ в описании профиля TG / TikTok / Instagram,\n"
        "чтобы тебе могли написать."
    )
    await bot.send_message(
        chat_id=user.id,
        text=text,
        reply_markup=get_main_menu_kb(full_url),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


# ================= АДМИН-ЛОГИРОВАНИЕ =================
async def notify_admin_log(
    bot: Bot,
    title: str,
    sender_html: str,
    receiver_html: str,
    source_message: Message,
    skip_if_same_chat: int | None = None,
) -> None:
    """Отправляет лог админу/в лог-чат. Ошибки логирования не ломают основной поток."""
    if not LOG_CHAT_ID or LOG_CHAT_ID == skip_if_same_chat:
        return

    try:
        header = f"{title}\n<b>От:</b> {sender_html}\n<b>Кому:</b> {receiver_html}"
        if source_message.text:
            body = truncate_text(html.escape(source_message.text), 3200)
            await bot.send_message(
                LOG_CHAT_ID,
                f"{header}\n\n{body}",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        else:
            await bot.send_message(
                LOG_CHAT_ID,
                header,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            await source_message.copy_to(LOG_CHAT_ID)
    except Exception as e:
        logger.warning("Failed to send admin log to %s: %s", LOG_CHAT_ID, e)


# ================= ХЭНДЛЕРЫ ОПЛАТЫ (TELEGRAM STARS) =================
@private_router.pre_checkout_query()
async def on_pre_checkout(
    pre_checkout: PreCheckoutQuery, db: Database
) -> None:
    """Проверяем заказ до списания звёзд (нужно ответить за 10 секунд)."""
    payload = pre_checkout.invoice_payload
    if not payload.startswith("reveal:"):
        await pre_checkout.answer(ok=False, error_message="Некорректный платёж.")
        return

    try:
        anon_msg_id = int(payload.split(":", 1)[1])
    except ValueError:
        await pre_checkout.answer(ok=False, error_message="Некорректный ID сообщения.")
        return

    row = await db.get_anon_message(anon_msg_id)
    if not row or int(row["receiver_id"]) != pre_checkout.from_user.id:
        await pre_checkout.answer(
            ok=False, error_message="Сообщение не найдено или устарело."
        )
        return

    if int(row["is_revealed"]) == 1:
        await pre_checkout.answer(
            ok=False,
            error_message="Отправитель этого сообщения уже был раскрыт ранее.",
        )
        return

    await pre_checkout.answer(ok=True)


@private_router.message(StateFilter("*"), F.successful_payment)
async def on_successful_payment(
    message: Message, bot: Bot, db: Database
) -> None:
    """Выдача информации об отправителе после успешной оплаты Stars."""
    if message.from_user is None or message.successful_payment is None:
        return

    payment = message.successful_payment
    payload = payment.invoice_payload
    if not payload.startswith("reveal:"):
        return

    try:
        anon_msg_id = int(payload.split(":", 1)[1])
    except ValueError:
        return

    row = await db.get_anon_message(anon_msg_id)
    if not row:
        await message.answer(
            "⚠️ Оплата прошла, но сообщение не найдено. Напишите в /paysupport."
        )
        return

    await db.mark_revealed_and_record_payment(
        anon_msg_id=anon_msg_id,
        user_id=message.from_user.id,
        amount_xtr=payment.total_amount,
        charge_id=payment.telegram_payment_charge_id,
    )

    sender = await db.get_user(int(row["sender_id"]))
    sender_html = (
        format_user_html(int(sender["user_id"]), sender["username"], sender["full_name"])
        if sender
        else f"ID: <code>{row['sender_id']}</code>"
    )

    # Убираем кнопку оплаты с исходного сообщения, оставляем только «Заблокировать»
    try:
        await bot.edit_message_reply_markup(
            chat_id=int(row["receiver_id"]),
            message_id=int(row["header_msg_id"]),
            reply_markup=get_incoming_anon_kb(anon_msg_id, show_reveal=False),
        )
    except TelegramBadRequest:
        pass

    await message.answer(
        f"🔓 <b>Отправитель раскрыт:</b>\n{sender_html}",
        reply_parameters=ReplyParameters(
            message_id=int(row["header_msg_id"]),
            allow_sending_without_reply=True,
        ),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


# ================= БАЗОВЫЕ КОМАНДЫ =================
@private_router.message(StateFilter("*"), Command("paysupport"))
async def cmd_paysupport(message: Message) -> None:
    contact = (
        f"Свяжитесь с поддержкой: {html.escape(SUPPORT_CONTACT)}"
        if SUPPORT_CONTACT
        else "Если возникла проблема с оплатой звёздами, свяжитесь с владельцем бота."
    )
    await message.answer(f"💳 <b>Поддержка по оплате:</b>\n{contact}")


@private_router.message(StateFilter("*"), Command("cancel"))
async def cmd_cancel(
    message: Message, state: FSMContext, bot: Bot, db: Database
) -> None:
    if message.from_user is None:
        return
    await state.clear()
    await message.answer("❌ Отправка отменена.")
    await send_main_menu(bot, db, message.from_user)


@private_router.message(StateFilter("*"), CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    bot: Bot,
    db: Database,
) -> None:
    if message.from_user is None:
        return

    await state.clear()
    await db.upsert_user(message.from_user)
    args = (command.args or "").strip()

    if args:
        target_row = await db.get_user_by_code(args)
        if not target_row:
            await message.answer("⚠️ Эта ссылка недействительна или устарела.")
            await send_main_menu(bot, db, message.from_user)
            return

        target_user_id = int(target_row["user_id"])
        if target_user_id == message.from_user.id:
            await message.answer("😅 Нельзя отправить анонимное сообщение самому себе.")
            await send_main_menu(bot, db, message.from_user)
            return

        if await db.is_blocked(target_user_id, message.from_user.id):
            await message.answer("🚫 Вы не можете отправлять сообщения этому пользователю.")
            await send_main_menu(bot, db, message.from_user)
            return

        await state.set_state(AnonState.waiting_for_message)
        await state.update_data(target_user_id=target_user_id)

        text = (
            "🪐 Здесь можно отправить <b>анонимное сообщение</b> человеку, "
            "который опубликовал эту ссылку.\n\n"
            "⚡ Напишите сюда всё, что хотите ему передать, и через несколько секунд "
            "он получит ваше сообщение, но не будет знать от кого.\n\n"
            "<blockquote>Отправить можно: текст, фото, видео, стикеры, голосовые "
            "и видеосообщения (кружки)</blockquote>"
        )
        await message.answer(text, reply_markup=get_cancel_kb())
        return

    await send_main_menu(bot, db, message.from_user)


# ================= CALLBACK-КНОПКИ =================
@private_router.callback_query(F.data == "cancel_send")
async def cb_cancel_send(
    callback: CallbackQuery, state: FSMContext, bot: Bot, db: Database
) -> None:
    await state.clear()
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text("❌ Отправка отменена.")
        except TelegramBadRequest:
            pass
    await callback.answer()
    await send_main_menu(bot, db, callback.from_user)


@private_router.callback_query(F.data.startswith("reveal:"))
async def cb_reveal_sender(
    callback: CallbackQuery, bot: Bot, db: Database
) -> None:
    try:
        anon_msg_id = int((callback.data or "").split(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    row = await db.get_anon_message(anon_msg_id)
    if not row or int(row["receiver_id"]) != callback.from_user.id:
        await callback.answer("Сообщение не найдено или устарело.", show_alert=True)
        return

    # Админ или уже оплаченное сообщение — раскрываем сразу бесплатно
    if callback.from_user.id == ADMIN_ID or int(row["is_revealed"]) == 1:
        sender = await db.get_user(int(row["sender_id"]))
        sender_html = (
            format_user_html(int(sender["user_id"]), sender["username"], sender["full_name"])
            if sender
            else f"ID: <code>{row['sender_id']}</code>"
        )
        await callback.answer()
        await bot.send_message(
            chat_id=callback.from_user.id,
            text=f"🔓 <b>Отправитель:</b>\n{sender_html}",
            reply_parameters=ReplyParameters(
                message_id=int(row["header_msg_id"]),
                allow_sending_without_reply=True,
            ),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return

    # Выставляем счёт на 100 Telegram Stars (XTR)
    await callback.answer()
    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title="Узнать отправителя",
        description="Откроет имя, @username и ссылку на профиль отправителя этого сообщения.",
        payload=f"reveal:{anon_msg_id}",
        provider_token="",  # Обязательно пустая строка для Telegram Stars
        currency="XTR",
        prices=[
            LabeledPrice(label="Узнать отправителя", amount=REVEAL_PRICE_STARS)
        ],
    )


@private_router.callback_query(F.data.startswith("block:"))
async def cb_block_sender(callback: CallbackQuery, db: Database) -> None:
    try:
        anon_msg_id = int((callback.data or "").split(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    row = await db.get_anon_message(anon_msg_id)
    if not row or int(row["receiver_id"]) != callback.from_user.id:
        await callback.answer("Сообщение устарело.", show_alert=True)
        return

    await db.block_sender(callback.from_user.id, int(row["sender_id"]))
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
    await callback.answer(
        "🚫 Отправитель заблокирован и больше не сможет писать тебе.",
        show_alert=True,
    )


# ================= ОТПРАВКА И ОТВЕТЫ =================
@private_router.message(AnonState.waiting_for_message)
async def handle_anon_message(
    message: Message, state: FSMContext, bot: Bot, db: Database
) -> None:
    if message.from_user is None:
        return

    sender = message.from_user
    if sender.id in _in_flight_users:
        return

    _in_flight_users.add(sender.id)
    try:
        await db.upsert_user(sender)
        data = await state.get_data()
        target_user_id: int | None = data.get("target_user_id")
        if not target_user_id:
            await state.clear()
            await send_main_menu(bot, db, sender)
            return

        if await db.is_blocked(target_user_id, sender.id):
            await state.clear()
            await message.answer("🚫 Вы не можете отправлять сообщения этому пользователю.")
            await send_main_menu(bot, db, sender)
            return

        safe_text = html.escape(message.text) if message.text else None
        safe_caption = html.escape(message.caption) if message.caption else ""

        if safe_text is not None and len(safe_text) > MAX_TEXT_LEN:
            await message.answer(
                f"⚠️ Сообщение слишком длинное (максимум ~{MAX_TEXT_LEN} символов). Сократите и отправьте снова.",
                reply_markup=get_cancel_kb(),
            )
            return

        if safe_caption and len(safe_caption) > MAX_CAPTION_LEN:
            await message.answer(
                f"⚠️ Подпись слишком длинная (максимум ~{MAX_CAPTION_LEN} символов). Сократите и отправьте снова.",
                reply_markup=get_cancel_kb(),
            )
            return

        is_supported = any(
            [
                safe_text is not None,
                message.photo,
                message.video,
                message.sticker,
                message.voice,
                message.video_note,
            ]
        )
        if not is_supported:
            await message.answer(
                "Этот тип сообщения не поддерживается. Отправьте текст, фото, видео, стикер, голосовое или кружок.",
                reply_markup=get_cancel_kb(),
            )
            return

        await state.clear()

        is_target_admin = ADMIN_ID != 0 and target_user_id == ADMIN_ID
        sender_html = format_user_html(sender.id, sender.username, sender.full_name)

        # Если сообщение адресовано админу — показываем отправителя сразу, без оплаты
        admin_sender_line = f"👤 <b>От:</b> {sender_html}\n\n" if is_target_admin else ""
        header = f"<b>У тебя новое анонимное сообщение!</b>\n{admin_sender_line}\n"
        footer = "\n\n↩️ <i>Свайпни для ответа.</i>"
        tracked_ids: list[int] = []

        if safe_text is not None:
            hdr = await bot.send_message(
                target_user_id,
                f"{header}{safe_text}{footer}",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            tracked_ids.append(hdr.message_id)
        elif message.photo:
            hdr = await bot.send_photo(
                target_user_id,
                message.photo[-1].file_id,
                caption=f"{header}{safe_caption}{footer}",
            )
            tracked_ids.append(hdr.message_id)
        elif message.video:
            hdr = await bot.send_video(
                target_user_id,
                message.video.file_id,
                caption=f"{header}{safe_caption}{footer}",
            )
            tracked_ids.append(hdr.message_id)
        elif message.voice:
            hdr = await bot.send_voice(
                target_user_id,
                message.voice.file_id,
                caption=f"{header}{safe_caption}{footer}",
            )
            tracked_ids.append(hdr.message_id)
        elif message.sticker:
            hdr = await bot.send_message(
                target_user_id,
                f"<b>У тебя новое анонимное сообщение (стикер):</b>\n{admin_sender_line}<i>Свайпни это сообщение или сам стикер для ответа.</i>",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            sent = await bot.send_sticker(target_user_id, message.sticker.file_id)
            tracked_ids.extend([hdr.message_id, sent.message_id])
        elif message.video_note:
            hdr = await bot.send_message(
                target_user_id,
                f"<b>У тебя новое анонимное сообщение (кружок):</b>\n{admin_sender_line}<i>Свайпни это сообщение или сам кружок для ответа.</i>",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            sent = await bot.send_video_note(target_user_id, message.video_note.file_id)
            tracked_ids.extend([hdr.message_id, sent.message_id])

        anon_msg_id = await db.create_anon_message(
            receiver_id=target_user_id,
            sender_id=sender.id,
            sender_msg_id=message.message_id,
            header_msg_id=hdr.message_id,
            tracked_msg_ids=tracked_ids,
            is_revealed=is_target_admin,
        )

        # Вешаем клавиатуру с привязкой к anon_msg_id (админу без кнопки оплаты)
        try:
            await bot.edit_message_reply_markup(
                chat_id=target_user_id,
                message_id=hdr.message_id,
                reply_markup=get_incoming_anon_kb(
                    anon_msg_id, show_reveal=not is_target_admin
                ),
            )
        except TelegramBadRequest:
            pass

        # Лог админу: если пишут другому пользователю (или настроен отдельный LOG_CHAT_ID)
        receiver_row = await db.get_user(target_user_id)
        receiver_html = (
            format_user_html(
                int(receiver_row["user_id"]),
                receiver_row["username"],
                receiver_row["full_name"],
            )
            if receiver_row
            else f"ID: <code>{target_user_id}</code>"
        )
        await notify_admin_log(
            bot=bot,
            title="🕵️ <b>Новое анонимное сообщение</b>",
            sender_html=sender_html,
            receiver_html=receiver_html,
            source_message=message,
            # Не дублируем в ЛС админу, если он и так получатель этого сообщения
            skip_if_same_chat=target_user_id,
        )

        note = " (из альбома отправлен только первый файл)" if message.media_group_id else ""
        await message.answer(f"✅ <b>Сообщение отправлено{note}!</b>")
        await send_main_menu(bot, db, sender)

    except TelegramForbiddenError:
        await message.answer("⚠️ Не удалось доставить сообщение: пользователь заблокировал бота.")
        await send_main_menu(bot, db, sender)
    except TelegramRetryAfter as e:
        logger.warning("FloodWait %ss while delivering message", e.retry_after)
        await message.answer(f"⏳ Слишком много запросов. Попробуйте через {e.retry_after} сек.")
    except TelegramBadRequest as e:
        logger.error("BadRequest while delivering message to %s: %s", target_user_id, e)
        await message.answer("⚠️ Не удалось доставить сообщение. Попробуйте в другом формате.")
    finally:
        _in_flight_users.discard(sender.id)


@private_router.message(F.reply_to_message)
async def handle_reply_to_anon(
    message: Message, bot: Bot, db: Database
) -> None:
    if message.from_user is None or message.reply_to_message is None:
        return

    replier = message.from_user
    await db.upsert_user(replier)

    row = await db.get_anon_by_reply(replier.id, message.reply_to_message.message_id)
    if not row:
        return

    original_sender_id = int(row["sender_id"])
    original_sender_msg_id = int(row["sender_msg_id"])
    reply_params = ReplyParameters(
        message_id=original_sender_msg_id,
        allow_sending_without_reply=True,
    )

    try:
        header = "<b>Тебе пришёл ответ на анонимное сообщение!</b>\n\n"
        if message.text:
            safe_text = html.escape(message.text)
            if len(safe_text) > MAX_TEXT_LEN:
                await message.answer(f"⚠️ Ответ слишком длинный (максимум ~{MAX_TEXT_LEN} символов).")
                return
            await bot.send_message(
                original_sender_id,
                f"{header}{safe_text}",
                reply_parameters=reply_params,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        else:
            await bot.send_message(
                original_sender_id,
                header.strip(),
                reply_parameters=reply_params,
            )
            await message.copy_to(original_sender_id)

        await message.answer("✅ Ответ успешно доставлен отправителю.")

        # Логируем ответы между другими пользователями
        replier_html = format_user_html(replier.id, replier.username, replier.full_name)
        orig_sender_row = await db.get_user(original_sender_id)
        orig_sender_html = (
            format_user_html(
                int(orig_sender_row["user_id"]),
                orig_sender_row["username"],
                orig_sender_row["full_name"],
            )
            if orig_sender_row
            else f"ID: <code>{original_sender_id}</code>"
        )
        await notify_admin_log(
            bot=bot,
            title="↩️ <b>Ответ на анонимное сообщение</b>",
            sender_html=replier_html,
            receiver_html=orig_sender_html,
            source_message=message,
            skip_if_same_chat=replier.id,
        )

    except TelegramForbiddenError:
        await message.answer("⚠️ Не удалось доставить ответ: отправитель заблокировал бота.")
    except TelegramRetryAfter as e:
        await message.answer(f"⏳ Слишком много запросов. Повторите через {e.retry_after} сек.")
    except TelegramBadRequest as e:
        logger.error("BadRequest while replying to %s: %s", original_sender_id, e)
        await message.answer("⚠️ Не удалось доставить ответ.")


# ================= ЗАПУСК =================
async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN.")
    if not ADMIN_ID:
        logger.warning("ADMIN_ID не задан — админ-логирование и бесплатное раскрытие отключены.")

    db = Database(DB_PATH)
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp["db"] = db

    private_router.message.middleware(ThrottlingMiddleware(THROTTLE_SECONDS))
    dp.include_router(private_router)

    @dp.startup()
    async def on_startup() -> None:
        await db.connect()
        me = await bot.me()
        logger.info("Bot started as @%s (id=%s), admin=%s", me.username, me.id, ADMIN_ID)

    @dp.shutdown()
    async def on_shutdown() -> None:
        await db.close()
        logger.info("Database connection closed")

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
