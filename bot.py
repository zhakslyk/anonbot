import asyncio
import html
import logging
import os
import secrets
import string
from datetime import datetime, timezone
from urllib.parse import quote

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    LinkPreviewOptions,
    Message,
    PreCheckoutQuery,
)

# ======================== НАСТРОЙКИ ========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
# Если LOG_CHAT_ID не задан — логи чужих сообщений приходят админу в ЛС
LOG_CHAT_ID = int(os.getenv("LOG_CHAT_ID", "0")) or ADMIN_ID
SUPPORT_CONTACT = os.getenv("SUPPORT_CONTACT", "@zhasyona").strip()
# Цену раскрытия можно поменять тут или через переменную окружения REVEAL_PRICE в Bothost
REVEAL_PRICE = int(os.getenv("REVEAL_PRICE", "100"))
DB_PATH = os.getenv("DB_PATH", "anon_bot.db")

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("anon_bot")

router = Router()


# ======================== СОСТОЯНИЯ FSM ========================


class SendAnonState(StatesGroup):
    waiting_message = State()


class IssueState(StatesGroup):
    waiting_idea = State()


# ======================== БАЗА ДАННЫХ ========================


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                link_code TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL,
                sender_orig_msg_id INTEGER,
                recipient_msg_id INTEGER NOT NULL DEFAULT 0,
                media_msg_id INTEGER,
                content_type TEXT NOT NULL,
                text_preview TEXT,
                is_revealed INTEGER NOT NULL DEFAULT 0,
                is_deleted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                replier_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                message_id INTEGER,
                amount INTEGER NOT NULL,
                charge_id TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        # Безопасная миграция, если осталась старая база anon_bot.db
        async with db.execute("PRAGMA table_info(messages)") as cur:
            existing_cols = {row[1] for row in await cur.fetchall()}

        migrations = {
            "sender_orig_msg_id": "ALTER TABLE messages ADD COLUMN sender_orig_msg_id INTEGER",
            "media_msg_id": "ALTER TABLE messages ADD COLUMN media_msg_id INTEGER",
            "is_revealed": "ALTER TABLE messages ADD COLUMN is_revealed INTEGER NOT NULL DEFAULT 0",
            "is_deleted": "ALTER TABLE messages ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0",
        }
        for col, sql in migrations.items():
            if col not in existing_cols:
                await db.execute(sql)

        await db.commit()


def generate_code(length: int = 8) -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def ensure_user(user) -> str:
    """Создаёт пользователя или обновляет его имя/username, возвращает link_code."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT link_code FROM users WHERE user_id = ?", (user.id,)
        ) as cur:
            row = await cur.fetchone()

        if row:
            await db.execute(
                "UPDATE users SET username = ?, full_name = ? WHERE user_id = ?",
                (user.username, user.full_name, user.id),
            )
            await db.commit()
            return row["link_code"]

        for _ in range(10):
            code = generate_code()
            try:
                await db.execute(
                    """
                    INSERT INTO users (user_id, username, full_name, link_code, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user.id, user.username, user.full_name, code, now_iso()),
                )
                await db.commit()
                return code
            except aiosqlite.IntegrityError:
                continue

        raise RuntimeError("Не удалось сгенерировать уникальный link_code")


async def regenerate_user_code(user_id: int) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        for _ in range(10):
            code = generate_code()
            try:
                await db.execute(
                    "UPDATE users SET link_code = ? WHERE user_id = ?",
                    (code, user_id),
                )
                await db.commit()
                return code
            except aiosqlite.IntegrityError:
                continue
        raise RuntimeError("Не удалось обновить link_code")


async def get_user_by_code(code: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE link_code = ?", (code,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_user_by_id(user_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


# ======================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ========================


def format_user_mention(
    user_id: int, full_name: str | None, username: str | None
) -> str:
    safe_name = html.escape(full_name or "Без имени")
    mention = f'<a href="tg://user?id={user_id}">{safe_name}</a>'
    if username:
        mention += f" (@{html.escape(username)})"
    mention += f" | ID: <code>{user_id}</code>"
    return mention


async def build_start_message(bot: Bot, code: str) -> tuple[str, InlineKeyboardMarkup]:
    me = await bot.get_me()
    short_link = f"t.me/{me.username}?start={code}"
    full_link = f"https://{short_link}"

    text = (
        "<b>Начни получать анонимные сообщения прямо сейчас 🚀</b>\n\n"
        "<b>Твоя ссылка 👇</b>\n"
        f"<blockquote>{short_link}</blockquote>\n\n"
        "<b>Размести эту ссылку ☝️ в описании профиля 📱 / 🎵 / 📷, "
        "чтобы начать получать анонимные сообщения 💬</b>"
    )

    share_text = "Отправь мне анонимное сообщение 👀"
    share_url = f"https://t.me/share/url?url={quote(full_link)}&text={quote(share_text)}"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✈️ Поделиться ссылкой", url=share_url)]
        ]
    )
    return text, kb


def build_send_prompt() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🚀 <b>Здесь можно отправить анонимное сообщение</b> человеку, "
        "который опубликовал эту ссылку.\n\n"
        "⚡ <b>Напишите сюда всё, что хотите ему передать, и через несколько секунд "
        "он получит ваше сообщение, но не будет знать от кого.</b>\n\n"
        "<blockquote>Отправить можно: текст, фото, видео, стикеры, "
        "голосовые и видеосообщения (кружки)</blockquote>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отменить отправку", callback_data="cancel_send")]
        ]
    )
    return text, kb


def build_reveal_kb(msg_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"👀 Узнать отправителя ({REVEAL_PRICE} ⭐)",
                    callback_data=f"reveal:{msg_id}",
                )
            ]
        ]
    )


def build_after_send_kb(
    target_code: str, msg_id: int | None = None
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="🔁 Отправить ещё одно",
                callback_data=f"send_more:{target_code}",
            )
        ]
    ]
    if msg_id is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 Удалить сообщение",
                    callback_data=f"del_msg:{msg_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def extract_preview(message: Message) -> str:
    raw = message.text or message.caption or f"[{message.content_type}]"
    return raw[:200]


async def deliver_content(
    bot: Bot,
    chat_id: int,
    source_msg: Message,
    header: str,
    footer: str = "",
    reply_markup: InlineKeyboardMarkup | None = None,
    reply_to_message_id: int | None = None,
) -> tuple[int, int | None] | None:
    """
    Отправляет текст или медиа получателю.
    Возвращает (main_msg_id, media_msg_id) или None, если тип сообщения не поддерживается.
    """
    parts_footer = f"\n\n{footer}" if footer else ""

    async def safe_reply_kwargs() -> dict:
        return {"reply_to_message_id": reply_to_message_id} if reply_to_message_id else {}

    # 1. Обычный текст
    if source_msg.text is not None:
        body = html.escape(source_msg.text)
        full_text = f"{header}\n\n{body}{parts_footer}"
        if len(full_text) > 4096:
            full_text = full_text[:4090] + "..."
        sent = await bot.send_message(
            chat_id=chat_id,
            text=full_text,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
            **(await safe_reply_kwargs()),
        )
        return sent.message_id, None

    # 2. Медиа с поддержкой подписи (caption)
    media_senders = {
        "photo": lambda **kw: bot.send_photo(photo=source_msg.photo[-1].file_id, **kw),
        "video": lambda **kw: bot.send_video(video=source_msg.video.file_id, **kw),
        "animation": lambda **kw: bot.send_animation(
            animation=source_msg.animation.file_id, **kw
        ),
        "voice": lambda **kw: bot.send_voice(voice=source_msg.voice.file_id, **kw),
        "audio": lambda **kw: bot.send_audio(audio=source_msg.audio.file_id, **kw),
        "document": lambda **kw: bot.send_document(
            document=source_msg.document.file_id, **kw
        ),
    }

    ctype = str(source_msg.content_type)
    if ctype in media_senders:
        caption_body = f"\n\n{html.escape(source_msg.caption)}" if source_msg.caption else ""
        full_caption = f"{header}{caption_body}{parts_footer}"

        if len(full_caption) <= 1024:
            sent = await media_senders[ctype](
                chat_id=chat_id,
                caption=full_caption,
                reply_markup=reply_markup,
                **(await safe_reply_kwargs()),
            )
            return sent.message_id, None

        # Если подпись длиннее 1024 символов — отправляем медиа и следом текст
        media_msg = await media_senders[ctype](
            chat_id=chat_id,
            **(await safe_reply_kwargs()),
        )
        main_msg = await bot.send_message(
            chat_id=chat_id,
            text=full_caption[:4096],
            reply_to_message_id=media_msg.message_id,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
        return main_msg.message_id, media_msg.message_id

    # 3. Стикеры и видеосообщения (кружки) — подпись Telegram не поддерживает
    if source_msg.sticker:
        media_msg = await bot.send_sticker(
            chat_id=chat_id,
            sticker=source_msg.sticker.file_id,
            **(await safe_reply_kwargs()),
        )
        main_msg = await bot.send_message(
            chat_id=chat_id,
            text=f"{header}{parts_footer}",
            reply_to_message_id=media_msg.message_id,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
        return main_msg.message_id, media_msg.message_id

    if source_msg.video_note:
        media_msg = await bot.send_video_note(
            chat_id=chat_id,
            video_note=source_msg.video_note.file_id,
            **(await safe_reply_kwargs()),
        )
        main_msg = await bot.send_message(
            chat_id=chat_id,
            text=f"{header}{parts_footer}",
            reply_to_message_id=media_msg.message_id,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
        return main_msg.message_id, media_msg.message_id

    return None


async def send_admin_log(
    bot: Bot,
    source_msg: Message,
    title: str,
    sender_dict: dict,
    recipient_dict: dict,
) -> None:
    if not LOG_CHAT_ID:
        return
    # Не дублируем лог админу в ЛС, если сообщение и так адресовано ему напрямую
    if LOG_CHAT_ID == ADMIN_ID and recipient_dict["user_id"] == ADMIN_ID:
        return

    sender_str = format_user_mention(
        sender_dict["user_id"], sender_dict.get("full_name"), sender_dict.get("username")
    )
    recipient_str = format_user_mention(
        recipient_dict["user_id"],
        recipient_dict.get("full_name"),
        recipient_dict.get("username"),
    )
    header = (
        f"🕵️ <b>{title}</b>\n"
        f"<b>От:</b> {sender_str}\n"
        f"<b>Кому:</b> {recipient_str}"
    )
    try:
        await deliver_content(
            bot=bot,
            chat_id=LOG_CHAT_ID,
            source_msg=source_msg,
            header=header,
        )
    except Exception as exc:
        logger.warning("Не удалось отправить лог в %s: %s", LOG_CHAT_ID, exc)


# ======================== КОМАНДЫ МЕНЮ ========================


@router.message(CommandStart())
async def cmd_start(
    message: Message, command: CommandObject, state: FSMContext, bot: Bot
) -> None:
    await state.clear()
    my_code = await ensure_user(message.from_user)
    arg = (command.args or "").strip()

    if arg:
        target = await get_user_by_code(arg)
        if not target:
            await message.answer("⚠️ <b>Ссылка недействительна или устарела.</b>")
            text, kb = await build_start_message(bot, my_code)
            await message.answer(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
            return

        if target["user_id"] == message.from_user.id:
            await message.answer(
                "😅 <b>Это твоя собственная ссылка!</b>\n"
                "Отправь её друзьям или размести в профиле, чтобы получать вопросы."
            )
            text, kb = await build_start_message(bot, my_code)
            await message.answer(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
            return

        await state.set_state(SendAnonState.waiting_message)
        await state.update_data(
            target_user_id=target["user_id"],
            target_code=target["link_code"],
        )
        prompt_text, prompt_kb = build_send_prompt()
        await message.answer(prompt_text, reply_markup=prompt_kb)
        return

    text, kb = await build_start_message(bot, my_code)
    await message.answer(text, reply_markup=kb, link_preview_options=NO_PREVIEW)


@router.message(Command("mystats"))
async def cmd_mystats(message: Message, state: FSMContext) -> None:
    await state.clear()
    await ensure_user(message.from_user)
    uid = message.from_user.id

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient_id = ? AND is_deleted = 0",
            (uid,),
        ) as cur:
            received_total = (await cur.fetchone())[0]

        async with db.execute(
            """
            SELECT COUNT(*) FROM messages
            WHERE recipient_id = ? AND is_deleted = 0
              AND substr(created_at, 1, 10) = date('now')
            """,
            (uid,),
        ) as cur:
            received_today = (await cur.fetchone())[0]

        async with db.execute(
            "SELECT COUNT(*) FROM messages WHERE sender_id = ?", (uid,)
        ) as cur:
            sent_total = (await cur.fetchone())[0]

        async with db.execute(
            "SELECT COUNT(*) FROM replies WHERE replier_id = ?", (uid,)
        ) as cur:
            replies_total = (await cur.fetchone())[0]

    text = (
        "📈 <b>Твоя статистика</b>\n\n"
        "<blockquote>"
        f"📩 Получено сообщений: <b>{received_total}</b> (сегодня: {received_today})\n"
        f"✉️ Отправлено сообщений: <b>{sent_total}</b>\n"
        f"💬 Отправлено ответов: <b>{replies_total}</b>"
        "</blockquote>"
    )
    await message.answer(text)


@router.message(Command("url"))
async def cmd_url(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    code = await ensure_user(message.from_user)
    me = await bot.get_me()
    short_link = f"t.me/{me.username}?start={code}"

    text = (
        "🔗 <b>Смена персональной ссылки</b>\n\n"
        f"Текущая ссылка:\n<blockquote>{short_link}</blockquote>\n\n"
        "Если создать новую ссылку, старая перестанет работать. Продолжить?"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Сгенерировать новую ссылку",
                    callback_data="confirm_new_url",
                )
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_url")],
        ]
    )
    await message.answer(text, reply_markup=kb, link_preview_options=NO_PREVIEW)


@router.callback_query(F.data == "confirm_new_url")
async def cb_confirm_new_url(callback: CallbackQuery, bot: Bot) -> None:
    new_code = await regenerate_user_code(callback.from_user.id)
    text, kb = await build_start_message(bot, new_code)
    await callback.message.edit_text(
        "✅ <b>Ссылка обновлена!</b>\n\n" + text,
        reply_markup=kb,
        link_preview_options=NO_PREVIEW,
    )
    await callback.answer("Новая ссылка готова!")


@router.callback_query(F.data == "cancel_url")
async def cb_cancel_url(callback: CallbackQuery) -> None:
    await callback.message.edit_text("👍 Текущая ссылка осталась без изменений.")
    await callback.answer()


@router.message(Command("issue"))
async def cmd_issue(message: Message, state: FSMContext) -> None:
    await ensure_user(message.from_user)
    await state.set_state(IssueState.waiting_idea)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_issue")]
        ]
    )
    await message.answer(
        "💡 <b>Предложить идею или сообщить о проблеме</b>\n\n"
        "Напиши своё сообщение ниже — оно сразу улетит разработчику.",
        reply_markup=kb,
    )


@router.callback_query(F.data == "cancel_issue")
async def cb_cancel_issue(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text("❌ Отправка идеи отменена.")
    await callback.answer()


@router.message(StateFilter(IssueState.waiting_idea), ~F.text.startswith("/"))
async def handle_issue_text(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await ensure_user(message.from_user)
    if LOG_CHAT_ID:
        author = format_user_mention(
            message.from_user.id,
            message.from_user.full_name,
            message.from_user.username,
        )
        try:
            await deliver_content(
                bot=bot,
                chat_id=LOG_CHAT_ID,
                source_msg=message,
                header=f"💡 <b>Идея / обращение от пользователя</b>\n<b>От:</b> {author}",
            )
        except Exception as exc:
            logger.warning("Не удалось доставить /issue админу: %s", exc)

    await message.answer("✅ <b>Спасибо!</b> Твоё сообщение передано администратору.")


@router.message(Command("donate"))
async def cmd_donate(message: Message, state: FSMContext) -> None:
    await state.clear()
    await ensure_user(message.from_user)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="10 ⭐", callback_data="donate:10"),
                InlineKeyboardButton(text="25 ⭐", callback_data="donate:25"),
                InlineKeyboardButton(text="50 ⭐", callback_data="donate:50"),
                InlineKeyboardButton(text="100 ⭐", callback_data="donate:100"),
            ]
        ]
    )
    await message.answer(
        "💎 <b>Поддержка бота</b>\n\n"
        "Если бот тебе нравится, можешь поддержать его развитие звёздами Telegram — "
        "выбери сумму ниже:",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("donate:"))
async def cb_donate(callback: CallbackQuery, bot: Bot) -> None:
    amount = int(callback.data.split(":")[1])
    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title="Поддержка бота",
        description=f"Добровольная поддержка проекта ({amount} ⭐)",
        payload=f"donate:{amount}",
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label="Поддержка бота", amount=amount)],
    )
    await callback.answer()


@router.message(Command("paysupport"))
async def cmd_paysupport(message: Message) -> None:
    contact = html.escape(SUPPORT_CONTACT) if SUPPORT_CONTACT else "администратору бота"
    await message.answer(
        f"💳 <b>Поддержка по оплатам (Telegram Stars)</b>\n\n"
        f"Если возник вопрос по оплате или возврату звёзд, напиши сюда: {contact}"
    )


# ======================== ОТПРАВКА АНОНИМНОГО СООБЩЕНИЯ ========================


@router.callback_query(F.data == "cancel_send")
async def cb_cancel_send(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text("❌ <b>Отправка отменена.</b>")
    await callback.answer()


@router.callback_query(F.data.startswith("send_more:"))
async def cb_send_more(callback: CallbackQuery, state: FSMContext) -> None:
    target_code = callback.data.split(":", 1)[1]
    target = await get_user_by_code(target_code)
    if not target:
        await callback.answer("Пользователь сменил ссылку.", show_alert=True)
        return

    await state.set_state(SendAnonState.waiting_message)
    await state.update_data(
        target_user_id=target["user_id"],
        target_code=target["link_code"],
    )
    prompt_text, prompt_kb = build_send_prompt()
    await callback.message.answer(prompt_text, reply_markup=prompt_kb)
    await callback.answer()


@router.message(StateFilter(SendAnonState.waiting_message), ~F.text.startswith("/"))
async def handle_anon_message(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    target_user_id = data.get("target_user_id")
    target_code = data.get("target_code")
    if not target_user_id or not target_code:
        await state.clear()
        return

    my_code = await ensure_user(message.from_user)
    sender_dict = {
        "user_id": message.from_user.id,
        "username": message.from_user.username,
        "full_name": message.from_user.full_name,
    }
    recipient_dict = await get_user_by_id(target_user_id)
    if not recipient_dict:
        await state.clear()
        await message.answer("⚠️ Получатель не найден.")
        return

    # Создаём запись в БД заранее, чтобы получить msg_id для кнопок
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO messages (
                sender_id, recipient_id, sender_orig_msg_id,
                recipient_msg_id, content_type, text_preview, created_at
            )
            VALUES (?, ?, ?, 0, ?, ?, ?)
            """,
            (
                message.from_user.id,
                target_user_id,
                message.message_id,
                str(message.content_type),
                extract_preview(message),
                now_iso(),
            ),
        )
        msg_id = cur.lastrowid
        await db.commit()

    is_admin_recipient = target_user_id == ADMIN_ID
    if is_admin_recipient:
        sender_info = format_user_mention(
            message.from_user.id,
            message.from_user.full_name,
            message.from_user.username,
        )
        header = f"📩 <b>У тебя новое анонимное сообщение!</b>\n👤 <b>От:</b> {sender_info}"
        reply_markup = None
    else:
        header = "📩 <b>У тебя новое анонимное сообщение!</b>"
        reply_markup = build_reveal_kb(msg_id)

    footer = "↩️ <i>Свайпни (Ответить) на это сообщение, чтобы ответить.</i>"

    try:
        delivered = await deliver_content(
            bot=bot,
            chat_id=target_user_id,
            source_msg=message,
            header=header,
            footer=footer,
            reply_markup=reply_markup,
        )
    except TelegramForbiddenError:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
            await db.commit()
        await state.clear()
        await message.answer("😔 Пользователь заблокировал бота, сообщение не доставлено.")
        return
    except Exception as exc:
        logger.exception("Ошибка доставки сообщения #%s: %s", msg_id, exc)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
            await db.commit()
        await message.answer("⚠️ Не удалось отправить это сообщение. Попробуй ещё раз.")
        return

    if delivered is None:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
            await db.commit()
        await message.answer(
            "⚠️ Этот тип сообщения не поддерживается.\n"
            "Отправь текст, фото, видео, стикер, голосовое или кружок."
        )
        return

    recipient_msg_id, media_msg_id = delivered

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE messages SET recipient_msg_id = ?, media_msg_id = ? WHERE id = ?",
            (recipient_msg_id, media_msg_id, msg_id),
        )
        await db.commit()

    await state.clear()

    # Лог для администратора
    await send_admin_log(
        bot=bot,
        source_msg=message,
        title="Новое анонимное сообщение",
        sender_dict=sender_dict,
        recipient_dict=recipient_dict,
    )

    # 1) Ответ на сообщение отправителя + кнопки «Отправить ещё одно» и «Удалить сообщение»
    await message.reply(
        "✅ <b>Сообщение отправлено, ожидайте ответ!</b>",
        reply_markup=build_after_send_kb(target_code, msg_id=msg_id),
    )

    # 2) Авто-выдача собственной ссылки сразу следом (как на скрине)
    start_text, start_kb = await build_start_message(bot, my_code)
    await message.answer(
        start_text, reply_markup=start_kb, link_preview_options=NO_PREVIEW
    )


# ======================== УДАЛЕНИЕ ОТПРАВЛЕННОГО СООБЩЕНИЯ ========================


@router.callback_query(F.data.startswith("del_msg:"))
async def cb_delete_message(callback: CallbackQuery, bot: Bot) -> None:
    msg_id = int(callback.data.split(":", 1)[1])

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM messages WHERE id = ?", (msg_id,)
        ) as cur:
            row = await cur.fetchone()

    if not row or row["sender_id"] != callback.from_user.id:
        await callback.answer("Сообщение не найдено.", show_alert=True)
        return

    if row["is_deleted"]:
        await callback.answer("Сообщение уже удалено.")
        return

    deleted_any = False
    too_old = False
    ids_to_delete = [row["recipient_msg_id"]]
    if row["media_msg_id"]:
        ids_to_delete.append(row["media_msg_id"])

    for mid in ids_to_delete:
        if not mid:
            continue
        try:
            await bot.delete_message(chat_id=row["recipient_id"], message_id=mid)
            deleted_any = True
        except TelegramBadRequest as exc:
            err = str(exc).lower()
            if "can't be deleted" in err:
                too_old = True
            elif "not found" in err:
                deleted_any = True
        except TelegramForbiddenError:
            pass

    if too_old and not deleted_any:
        await callback.answer(
            "Нельзя удалить: прошло больше 48 часов с момента отправки.",
            show_alert=True,
        )
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE messages SET is_deleted = 1 WHERE id = ?", (msg_id,))
        await db.commit()

    recipient = await get_user_by_id(row["recipient_id"])
    kb = build_after_send_kb(recipient["link_code"]) if recipient else None
    try:
        await callback.message.edit_text(
            "🗑 <b>Сообщение удалено у получателя.</b>",
            reply_markup=kb,
        )
    except TelegramBadRequest:
        pass

    await callback.answer("Сообщение удалено!")


# ======================== РАСКРЫТИЕ ЗА TELEGRAM STARS ========================


@router.callback_query(F.data.startswith("reveal:"))
async def cb_reveal_sender(callback: CallbackQuery, bot: Bot) -> None:
    msg_id = int(callback.data.split(":", 1)[1])

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM messages WHERE id = ?", (msg_id,)
        ) as cur:
            row = await cur.fetchone()

    if not row or row["recipient_id"] != callback.from_user.id:
        await callback.answer("Сообщение не найдено.", show_alert=True)
        return

    if row["is_revealed"] or callback.from_user.id == ADMIN_ID:
        sender = await get_user_by_id(row["sender_id"])
        sender_info = format_user_mention(
            row["sender_id"],
            sender["full_name"] if sender else None,
            sender["username"] if sender else None,
        )
        await callback.message.reply(f"👤 <b>Отправитель:</b> {sender_info}")
        await callback.answer()
        return

    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title="Раскрыть отправителя",
        description="Показать имя, @username и ссылку на профиль автора этого сообщения.",
        payload=f"reveal:{msg_id}",
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label="Раскрытие отправителя", amount=REVEAL_PRICE)],
    )
    await callback.answer()


@router.pre_checkout_query()
async def handle_pre_checkout(query: PreCheckoutQuery) -> None:
    payload = query.invoice_payload or ""
    if payload.startswith("reveal:"):
        msg_id = int(payload.split(":", 1)[1])
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT recipient_id, is_revealed FROM messages WHERE id = ?",
                (msg_id,),
            ) as cur:
                row = await cur.fetchone()
        if not row or row["recipient_id"] != query.from_user.id:
            await query.answer(ok=False, error_message="Сообщение не найдено.")
            return
        if row["is_revealed"]:
            await query.answer(ok=False, error_message="Отправитель уже раскрыт!")
            return
        await query.answer(ok=True)
        return

    if payload.startswith("donate:"):
        await query.answer(ok=True)
        return

    await query.answer(ok=False, error_message="Неизвестный тип платежа.")


@router.message(F.successful_payment)
async def handle_successful_payment(message: Message, bot: Bot) -> None:
    payment = message.successful_payment
    payload = payment.invoice_payload
    charge_id = payment.telegram_payment_charge_id
    amount = payment.total_amount

    if payload.startswith("donate:"):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO payments (user_id, kind, amount, charge_id, created_at)
                VALUES (?, 'donate', ?, ?, ?)
                """,
                (message.from_user.id, amount, charge_id, now_iso()),
            )
            await db.commit()

        await message.answer(
            f"💎 <b>Спасибо за поддержку на {amount} ⭐!</b> Это помогает боту работать быстрее и лучше."
        )
        if LOG_CHAT_ID:
            donor = format_user_mention(
                message.from_user.id,
                message.from_user.full_name,
                message.from_user.username,
            )
            try:
                await bot.send_message(
                    LOG_CHAT_ID, f"💎 <b>Донат {amount} ⭐</b>\n<b>От:</b> {donor}"
                )
            except Exception:
                pass
        return

    if payload.startswith("reveal:"):
        msg_id = int(payload.split(":", 1)[1])
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.execute(
                """
                INSERT OR IGNORE INTO payments (user_id, kind, message_id, amount, charge_id, created_at)
                VALUES (?, 'reveal', ?, ?, ?, ?)
                """,
                (message.from_user.id, msg_id, amount, charge_id, now_iso()),
            )
            await db.execute(
                "UPDATE messages SET is_revealed = 1 WHERE id = ?", (msg_id,)
            )
            await db.commit()

            async with db.execute(
                "SELECT * FROM messages WHERE id = ?", (msg_id,)
            ) as cur:
                row = await cur.fetchone()

        if not row:
            await message.answer("⚠️ Оплата прошла, но сообщение не найдено. Напиши в /paysupport.")
            return

        sender = await get_user_by_id(row["sender_id"])
        sender_info = format_user_mention(
            row["sender_id"],
            sender["full_name"] if sender else None,
            sender["username"] if sender else None,
        )

        # Убираем кнопку оплаты у исходного сообщения
        try:
            await bot.edit_message_reply_markup(
                chat_id=row["recipient_id"],
                message_id=row["recipient_msg_id"],
                reply_markup=None,
            )
        except Exception:
            pass

        try:
            await bot.send_message(
                chat_id=message.from_user.id,
                text=f"🔓 <b>Отправитель раскрыт!</b>\n👤 {sender_info}",
                reply_to_message_id=row["recipient_msg_id"],
            )
        except TelegramBadRequest:
            await message.answer(f"🔓 <b>Отправитель раскрыт!</b>\n👤 {sender_info}")

        if LOG_CHAT_ID:
            buyer = format_user_mention(
                message.from_user.id,
                message.from_user.full_name,
                message.from_user.username,
            )
            try:
                await bot.send_message(
                    LOG_CHAT_ID,
                    f"⭐ <b>Оплата раскрытия ({amount} ⭐)</b>\n"
                    f"<b>Купил:</b> {buyer}\n"
                    f"<b>Раскрыл:</b> {sender_info}",
                )
            except Exception:
                pass


# ======================== ОТВЕТ СВАЙПОМ (REPLY) ========================


@router.message(F.reply_to_message)
async def handle_reply_to_anon(message: Message, bot: Bot) -> None:
    replier_code = await ensure_user(message.from_user)
    replied_id = message.reply_to_message.message_id

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM messages
            WHERE recipient_id = ?
              AND (recipient_msg_id = ? OR media_msg_id = ?)
            ORDER BY id DESC LIMIT 1
            """,
            (message.from_user.id, replied_id, replied_id),
        ) as cur:
            row = await cur.fetchone()

    if not row:
        return

    orig_sender_id = row["sender_id"]
    orig_sender = await get_user_by_id(orig_sender_id)
    replier_dict = {
        "user_id": message.from_user.id,
        "username": message.from_user.username,
        "full_name": message.from_user.full_name,
    }

    if orig_sender_id == ADMIN_ID:
        replier_info = format_user_mention(
            message.from_user.id,
            message.from_user.full_name,
            message.from_user.username,
        )
        header = f"💬 <b>Тебе пришёл ответ!</b>\n👤 <b>От:</b> {replier_info}"
    else:
        header = "💬 <b>Тебе пришёл ответ на анонимное сообщение!</b>"

    kb = build_after_send_kb(replier_code)

    try:
        delivered = await deliver_content(
            bot=bot,
            chat_id=orig_sender_id,
            source_msg=message,
            header=header,
            reply_markup=kb,
            reply_to_message_id=row["sender_orig_msg_id"],
        )
    except TelegramBadRequest:
        # Если исходное сообщение было удалено отправителем — шлём без reply
        try:
            delivered = await deliver_content(
                bot=bot,
                chat_id=orig_sender_id,
                source_msg=message,
                header=header,
                reply_markup=kb,
            )
        except TelegramForbiddenError:
            await message.reply("😔 Отправитель заблокировал бота — ответ не доставлен.")
            return
    except TelegramForbiddenError:
        await message.reply("😔 Отправитель заблокировал бота — ответ не доставлен.")
        return

    if delivered is None:
        await message.reply("⚠️ Этот тип сообщения не поддерживается для ответа.")
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO replies (message_id, replier_id, target_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (row["id"], message.from_user.id, orig_sender_id, now_iso()),
        )
        await db.commit()

    if orig_sender:
        await send_admin_log(
            bot=bot,
            source_msg=message,
            title="Ответ на анонимное сообщение",
            sender_dict=replier_dict,
            recipient_dict=orig_sender,
        )

    await message.reply("✅ <b>Ответ отправлен!</b>")


# ======================== ПРОЧИЕ СООБЩЕНИЯ ========================


@router.message()
async def handle_fallback(message: Message, bot: Bot) -> None:
    code = await ensure_user(message.from_user)
    text, kb = await build_start_message(bot, code)
    await message.answer(
        "💡 Чтобы написать кому-то анонимно, перейди по чужой ссылке, "
        "а чтобы ответить на входящее — просто свайпни его.\n\n" + text,
        reply_markup=kb,
        link_preview_options=NO_PREVIEW,
    )


# ======================== ЗАПУСК ========================


async def main() -> None:
    if not BOT_TOKEN:
        raise ValueError("Не задана переменная окружения BOT_TOKEN")

    await init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="✨ запуск"),
                BotCommand(command="mystats", description="📈 статистика"),
                BotCommand(command="url", description="🔗 изменить ссылку"),
                BotCommand(command="issue", description="💡 предложить идею"),
                BotCommand(command="donate", description="💎 поддержка бота"),
            ]
        )
        me = await bot.get_me()
        logger.info(
            "Bot started as @%s (id=%s), admin=%s, reveal_price=%s",
            me.username,
            me.id,
            ADMIN_ID,
            REVEAL_PRICE,
        )
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
