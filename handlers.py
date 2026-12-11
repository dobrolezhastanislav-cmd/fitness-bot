"""
All Telegram bot handlers.

Client buttons (ReplyKeyboard):
  Записатися на заняття | Скасувати запис
  Проглянути інформацію про себе | Розклад
  Правила студії | Instagram

Coach buttons (extra):
  Розіслати повідомлення

Conversation states (coach broadcast flow):
  COACH_SELECT_TARGET → COACH_SELECT_CLASS or COACH_TYPE_MSG → COACH_CONFIRM
"""
import asyncio
import logging
import os
import re
from typing import Optional

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.ext import (
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    CallbackQueryHandler,
    CommandHandler,
    filters,
)
from telegram.constants import ParseMode

import config
import sheets

logger = logging.getLogger(__name__)

# ── Button labels (Ukrainian) ───────────────────────────────────────────────


# Date/time formatting helpers ------------------------------------------------

def _short_datetime(date_str: str, time_str: str) -> str:
    """Return date without year and time without seconds ("DD.MM - HH:MM")."""
    d = date_str or ""
    if d and "." in d:
        parts = d.split('.')
        if len(parts) >= 2:
            d = f"{parts[0]}.{parts[1]}"
    t = time_str or ""
    if len(t) >= 5:
        t = t[:5]
    return f"{d} - {t}" if d or t else ""
BTN_REGISTER = "📝 Записатися на заняття"
BTN_CANCEL = "❌ Скасувати запис"
BTN_MY_INFO = "👱‍♀️ Мій профіль"
BTN_SCHEDULE = "📅 Розклад"
BTN_RULES = "📋 Правила студії"
BTN_PRICELIST = "💰 Прайс"
BTN_INSTAGRAM = "📸 Instagram"
BTN_BROADCAST = "📢 Розіслати повідомлення"
BTN_MARK_CLASS = "✅ Відмітити заняття"
BTN_CLASS_ATTENDEES = "👯‍♀️ Список учасників"

CLIENT_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_REGISTER, BTN_CANCEL],
        [BTN_MY_INFO, BTN_SCHEDULE],
        [BTN_RULES, BTN_PRICELIST],
        [BTN_INSTAGRAM],
    ],
    resize_keyboard=True,
    one_time_keyboard=False,
)

COACH_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_BROADCAST],
        [BTN_MARK_CLASS],
        [BTN_CLASS_ATTENDEES],
    ],
    resize_keyboard=True,
    one_time_keyboard=False,
)

# ConversationHandler states — broadcast
COACH_SELECT_TARGET, COACH_SELECT_CLASS, COACH_TYPE_MSG, COACH_CONFIRM, COACH_CUSTOM_PREVIEW = range(5)

# ConversationHandler states — mark class
MARK_SELECT_CLASS, MARK_RAN_OR_NOT, MARK_CANCEL_REASON = range(10, 13)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    return COACH_KEYBOARD if config.is_coach(user_id) else CLIENT_KEYBOARD


def _inline(*buttons: tuple) -> InlineKeyboardMarkup:
    """Build inline keyboard from list of (label, callback_data) tuples."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=cb)] for label, cb in buttons])


def _class_label(cls: dict) -> str:
    # used for listing open classes; shorten date/time for clarity
    name = cls.get('ClassName', '—')
    dt = _short_datetime(cls.get('ClassDate', ''), cls.get('ClassStart', ''))
    return f"{name} ({dt})" if dt else name


async def _send_file_or_text(update: Update, filepath: str, fallback: str, parse_mode=None) -> None:
    await _send_files_or_text(update, [filepath] if filepath else [], fallback, parse_mode=parse_mode)


async def _send_files_or_text(update: Update, filepaths: list, fallback: str, parse_mode=None) -> None:
    existing = [p for p in filepaths if p and os.path.isfile(p)]
    if not existing:
        await update.message.reply_text(fallback, parse_mode=parse_mode, do_quote=False)
        return
    for i, filepath in enumerate(existing):
        if i > 0:
            await asyncio.sleep(0.5)
        ext = os.path.splitext(filepath)[1].lower()
        with open(filepath, "rb") as f:
            if ext in (".jpg", ".jpeg", ".png"):
                await update.message.reply_photo(f, do_quote=False)
            else:
                await update.message.reply_document(f, do_quote=False)


def _unknown_user_keyboard() -> ReplyKeyboardMarkup:
    """Keyboard for users who are neither clients nor coaches."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📱 Поділитися номером телефону", request_contact=True)],
            [BTN_SCHEDULE, BTN_RULES],
            [BTN_PRICELIST],
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


def _looks_like_phone(text: str) -> bool:
    """True only for text that is plausibly a real phone number.

    Guards the unknown-user path. Two things must NOT slip through:
      • ordinary chat ("заняття о 18:00?") — contains digits, isn't a number
      • a bare Telegram ID (e.g. 798764213) — 9-10 digits, looks phone-shaped

    Accepted shapes (after stripping spaces/dashes/dots/parens):
      +380XXXXXXXXX / 380XXXXXXXXX   — 12 digits, UA country code
      0XXXXXXXXX                     — 10 digits, national format
      +<country><subscriber>         — 11-15 digits, other countries
    A 9-digit bare subscriber number is rejected: it is indistinguishable
    from a Telegram ID, and UA numbers are normally written with the 0 or +380.
    """
    if not text:
        return False
    stripped = re.sub(r"[\s()\-.–—]", "", text.strip())
    had_plus = stripped.startswith("+")
    if had_plus:
        stripped = stripped[1:]
    if not stripped.isdigit():
        return False

    n = len(stripped)
    if stripped.startswith("380"):
        return n == 12
    if stripped.startswith("0"):
        return n == 10
    if had_plus:
        # Explicit international form — trust the + and check E.164 length.
        return 11 <= n <= 15
    return False


# ── Vacation mode ────────────────────────────────────────────────────────────
# Enabled via the VACATION_MODE env var (Railway). See config.py.

VACATION_REGISTER_TEXT = "Сьогодні занять немає - Оля у відпустці"
VACATION_CANCEL_TEXT = "Так а що скасовувати, якщо занять немає. Оля ж у відпустці"


async def _send_vacation_poster(update: Update) -> None:
    """Send the vacation poster; silently skipped if the file is missing."""
    path = config.VACATION_POSTER_FILE
    if not path or not os.path.isfile(path):
        logger.warning("Vacation poster not found at %s", path)
        return
    with open(path, "rb") as f:
        await update.message.reply_photo(f, do_quote=False)


async def _vacation_reply(update: Update, text: str) -> None:
    await update.message.reply_text(text, do_quote=False)
    await _send_vacation_poster(update)


def _subscription_lines(summary: Optional[dict], label: str = "Залишок після цього заняття") -> str:
    """Format subscription info for appending to confirmation messages."""
    if not summary:
        return ""
    return (
        f"\n\n{label}: {summary['remaining']}\n"
        f"Абонемент дійсний до: {summary['valid_to']}"
    )


# ── TEMP: Coach notifications on client registration/cancellation ────────────
# To remove: delete this function + the 2 lines that call it in cb_register and cb_cancel_registration

async def _notify_coaches(context, client: dict, cls: dict, action: str, sub_lines: str = "", extra_note: str = "") -> None:
    client_name = f"{client.get('FirstName', '')} {client.get('LastName', '')}".strip() or "Клієнт"
    class_label = f"{cls.get('ClassName', '—')} ({_short_datetime(cls.get('ClassDate', ''), cls.get('ClassStart', ''))})" if cls else "—"
    text = f"📝 {client_name} записалася на {class_label}" if action == "register" else f"❌ {client_name} скасувала запис на {class_label}"
    text += sub_lines
    if extra_note:
        text += f"\n⚠️ {extra_note}"
    for coach_id in config.COACH_TG_IDS:
        try:
            await context.bot.send_message(chat_id=coach_id, text=text)
        except Exception as exc:
            logger.warning("Could not notify coach %s: %s", coach_id, exc)

# ── END TEMP ──────────────────────────────────────────────────────────────────


# ── First contact (UC-1) ─────────────────────────────────────────────────────

# ── Pause mode ───────────────────────────────────────────────────────────────
# Studio temporarily closed (no premises). Enabled via the PAUSE_MODE env var
# (Railway); overrides VACATION_MODE. See config.py.
# Registration, cancellation, schedule, pricelist and the first-contact greeting
# answer with the pause poster (text as its caption; text only if the file is
# missing). Profile, rules, Instagram and all coach features keep working.
# The poster itself says "we are paused, we will write here when we reopen",
# so the captions only add what is specific to the button.

PAUSE_REGISTER_TEXT = "Студія на паузі — запису на заняття поки немає."
PAUSE_CANCEL_TEXT = "Скасовувати нічого — студія на паузі, занять поки немає."
PAUSE_SCHEDULE_TEXT = (
    "Студія на паузі — розкладу поки немає. "
    "Новий з'явиться тут, щойно відкриємось."
)
PAUSE_PRICELIST_TEXT = (
    "Студія на паузі — прайс зараз неактуальний. "
    "Оновимо його, щойно відкриємось."
)
PAUSE_PROFILE_NO_SUB_TEXT = "студія на паузі, абонементи зараз не діють"
PAUSE_GREETING_TEXT = (
    "Добрий день! Наша студія тимчасово не працює — ми шукаємо нове приміщення 🏠\n"
    "Поділіться своїм номером телефону, і ми повідомимо Вас, щойно відкриємось. 🙏\n\n"
    "Якщо кнопка не з'являється (наприклад, у веб‑версії Telegram), "
    "просто надішліть свій номер у відповіді."
)
PAUSE_CONTACT_THANKS_TEXT = "Дякую! Ми напишемо, щойно студія знову відкриється 😊"

async def _pause_reply(update: Update, text: str, reply_markup=None) -> None:
    """Send the pause poster with `text` as caption; text only if the file is missing."""
    path = config.PAUSE_POSTER_FILE
    if path and os.path.isfile(path):
        with open(path, "rb") as f:
            await update.message.reply_photo(
                f, caption=text, reply_markup=reply_markup, do_quote=False
            )
        return
    logger.warning("Pause poster not found at %s", path)
    await update.message.reply_text(text, reply_markup=reply_markup, do_quote=False)


_PAUSE_REPLIES = {
    BTN_REGISTER: PAUSE_REGISTER_TEXT,
    BTN_CANCEL: PAUSE_CANCEL_TEXT,
    BTN_SCHEDULE: PAUSE_SCHEDULE_TEXT,
    BTN_PRICELIST: PAUSE_PRICELIST_TEXT,
}


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Entry point for every text message that isn't caught by other handlers."""
    user_id = update.effective_user.id
    text = (update.message.text or "").strip()

    # ── Coach-only: delegate to coach_start if not in a conversation ────────
    if text == BTN_BROADCAST and config.is_coach(user_id):
        return  # handled by ConversationHandler entry_point

    # ── Check if client ─────────────────────────────────────────────────────
    client = sheets.get_client_by_telegram_id(user_id)
    is_coach_user = config.is_coach(user_id)

    if config.PAUSE_MODE and text in _PAUSE_REPLIES:
        # Unknown users only have the schedule / pricelist buttons.
        if client or is_coach_user or text in (BTN_SCHEDULE, BTN_PRICELIST):
            await _pause_reply(update, _PAUSE_REPLIES[text])
            return

    if not client and not is_coach_user:
        # Allow unknown users to view public info without registering
        if text == BTN_SCHEDULE:
            if config.VACATION_MODE:
                await _send_vacation_poster(update)
            await _send_file_or_text(
                update, config.SCHEDULE_FILE,
                f'Розклад тимчасово недоступний. Завітай на наш <a href="{config.INSTAGRAM_URL}">Instagram</a>',
                parse_mode=ParseMode.HTML,
            )
            return
        if text == BTN_RULES:
            await _send_files_or_text(
                update, config.RULES_FILES,
                f'Правила студії тимчасово недоступні. Завітай на наш <a href="{config.INSTAGRAM_URL}">Instagram</a>',
                parse_mode=ParseMode.HTML,
            )
            return
        if text == BTN_PRICELIST:
            await _send_files_or_text(
                update, config.PRICELIST_FILES,
                f'Прайс тимчасово недоступний. Завітай на наш <a href="{config.INSTAGRAM_URL}">Instagram</a>',
                parse_mode=ParseMode.HTML,
            )
            return
        text = text or ""

        # First message from this user → full greeting. Only after they have
        # already seen it do we fall back to the shorter "buttons only" nudge.
        if not context.user_data.get("greeted"):
            await _handle_unknown_user(update, context)
            return

        if _looks_like_phone(text):
            await handle_contact(update, context, phone_override=text)
            return

        # Free text that isn't a phone number → nudge back to the buttons.
        # reply_markup is required: it replaces whatever keyboard the user
        # currently has (e.g. a stale coach keyboard).
        await update.message.reply_text(
            "Я би з радістю поспілкувався, але мене того не навчили. "
            "Я розумію тільки команди з кнопок. Також, май на увазі, нашу з тобою "
            "переписку Оля не бачить. Щоб вона могла з тобою зв'язатися — поділися "
            "номером телефону 👇",
            reply_markup=_unknown_user_keyboard(),
            do_quote=False,
        )
        return

    # ── Route to client features ────────────────────────────────────────────
    if text == BTN_REGISTER:
        if config.VACATION_MODE:
            await _vacation_reply(update, VACATION_REGISTER_TEXT)
        else:
            await _show_open_classes(update, context)
    elif text == BTN_CANCEL:
        if config.VACATION_MODE:
            await _vacation_reply(update, VACATION_CANCEL_TEXT)
        else:
            await _show_planned_registrations(update, context, client)
    elif text == BTN_MY_INFO:
        await _show_my_info(update, context, client)
    elif text == BTN_SCHEDULE:
        if config.VACATION_MODE:
            await _send_vacation_poster(update)
        await _send_file_or_text(
            update, config.SCHEDULE_FILE,
            f'Розклад тимчасово недоступний. Завітай на наш <a href="{config.INSTAGRAM_URL}">Instagram</a>',
            parse_mode=ParseMode.HTML,
        )
    elif text == BTN_RULES:
        await _send_files_or_text(
            update, config.RULES_FILES,
            f'Правила студії тимчасово недоступні. Завітай на наш <a href="{config.INSTAGRAM_URL}">Instagram</a>',
            parse_mode=ParseMode.HTML,
        )
    elif text == BTN_PRICELIST:
        await _send_files_or_text(
            update, config.PRICELIST_FILES,
            f'Прайс тимчасово недоступний. Завітай на наш <a href="{config.INSTAGRAM_URL}">Instagram</a>',
            parse_mode=ParseMode.HTML,
        )
    elif text == BTN_INSTAGRAM:
        await update.message.reply_text(
            f"Наш Instagram: {config.INSTAGRAM_URL}",
            disable_web_page_preview=False,
            do_quote=False,
        )
    elif text == BTN_CLASS_ATTENDEES:
        await _show_class_attendees_list(update, context)
    else:
        # Any unrecognised message → show menu
        name = client.get("FirstName", "") if client else "Тренер"
        await update.message.reply_text(
            f"Привіт, {name}! Я би з радістю поспілкувався, але мене того не навчили. "
            f"Я розумію тільки команди з кнопок. Також, май на увазі, нашу з тобою переписку Оля не бачить. "
            f"Тому, якщо тобі щось треба - пиши їй напряму. Обери дію 👇",
            reply_markup=_main_keyboard(user_id),
            do_quote=False,
        )


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/start command — same as first message."""
    await handle_message(update, context)


async def _handle_unknown_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """User is not in 0_Clients and not a coach."""
    user_id = update.effective_user.id if update.effective_user else None
    logger.info("prompting unknown user for contact: %s", user_id)
    # Remember that the full greeting was shown; later messages get the
    # shorter "buttons only" nudge instead of repeating it.
    context.user_data["greeted"] = True
    contact_keyboard = _unknown_user_keyboard()
    if config.PAUSE_MODE:
        await _pause_reply(update, PAUSE_GREETING_TEXT, reply_markup=contact_keyboard)
        return
    await update.message.reply_text(
        "Добрий день! Схоже, Ви не являєтеся відвідувачем нашої студії або у нас не зафіксований Ваш контакт. "
        "Поділіться своїм номером телефону і ми все владнаємо. 🙏\n\n"
        "Якщо кнопка не з'являється (наприклад, у веб‑версії Telegram), "
        "просто надішліть свій номер у відповіді.\n\n"
        "Поки що ви можете переглянути розклад, правила та прайс 👇",
        reply_markup=contact_keyboard,
        do_quote=False,
    )
    if config.VACATION_MODE:
        await _send_vacation_poster(update)


async def handle_contact(
    update: Update, context: ContextTypes.DEFAULT_TYPE, phone_override: Optional[str] = None
) -> None:
    """Handle a phone number shared by a non-client user (UC-1).

    Preferred path is a self-shared contact card: it carries both the phone
    number and the Telegram ID. A typed number (phone_override) is also
    accepted as a fallback — the Telegram ID still comes from the sender —
    but is flagged to Оля as unverified.
    """
    user = update.effective_user
    contact = update.message.contact

    # A forwarded third-party card would give Оля the wrong person's number.
    if contact is not None and contact.user_id is not None and user is not None \
            and contact.user_id != user.id:
        logger.info(
            "rejected foreign contact from %s (card belongs to %s)", user.id, contact.user_id
        )
        await update.message.reply_text(
            "Схоже, це чужий контакт. Надішли, будь ласка, свій власний "
            "контакт кнопкою нижче 👇",
            reply_markup=_unknown_user_keyboard(),
            do_quote=False,
        )
        return

    if contact is not None:
        phone = contact.phone_number or "невідомо"
        card_name = " ".join(filter(None, [contact.first_name, contact.last_name])).strip()
        verified = contact.user_id is not None and user is not None and contact.user_id == user.id
    else:
        phone = phone_override or "невідомо"
        card_name = ""
        verified = False

    await update.message.reply_text(
        PAUSE_CONTACT_THANKS_TEXT if config.PAUSE_MODE
        else "Дякую. Чекате на зворотній зв'язок від Олі 😊",
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("📱 Поділитися номером телефону", request_contact=True)]],
            resize_keyboard=True,
            one_time_keyboard=True,
        ),
        do_quote=False,
    )

    if config.OWNER_TG_ID:
        try:
            await context.bot.send_message(
                chat_id=config.OWNER_TG_ID,
                text=(
                    f"🆕 Новий потенційний клієнт!\n"
                    f"Моб: {phone}\n"
                    f"TelegramID: {user.id}\n"
                    f"Нік: @{user.username or '—'}\n"
                    f"Ім'я: {user.full_name}\n"
                    f"Ім'я з контакту: {card_name or '—'}"
                    + ("" if verified else "\n⚠️ Номер введено вручну, не підтверджено Telegram")
                ),
            )
        except Exception as exc:
            logger.error("Could not notify owner: %s", exc)


# ── UC-2: Register for a class ───────────────────────────────────────────────

async def _show_open_classes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        classes = sheets.get_open_classes()
    except Exception as exc:
        logger.error("Sheets error: %s", exc)
        await update.message.reply_text("⚠️ Помилка підключення до Google Sheets. Спробуй пізніше.", do_quote=False)
        return

    if not classes:
        await update.message.reply_text("На сьогодні немає занять, доступних для запису. 😔", do_quote=False)
        return

    classes = sorted(classes, key=lambda c: (c.get('ClassStart', '') or ''))

    lines = []
    for c in classes:
        t = (c.get('ClassStart', '') or '')[:5]
        try:
            slots = int(str(c.get('SlotsRemaining', '0')).strip() or '0')
        except ValueError:
            slots = 0
        lines.append(f"• {c.get('ClassName', '—')} {t} — {slots} вільних місць")

    buttons = [
        [InlineKeyboardButton(
            f"{c.get('ClassName', '—')} ({(c.get('ClassStart', '') or '')[:5]})",
            callback_data=f"r:{c['ClassID']}"
        )]
        for c in classes
    ]
    await update.message.reply_text(
        "Заняття на сьогодні:\n\n" + "\n".join(lines) + "\n\nОбери заняття 👇",
        reply_markup=InlineKeyboardMarkup(buttons),
        do_quote=False,
    )


async def cb_register(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback: user selected a class to register for (callback_data = 'r:<class_id>')."""
    query = update.callback_query

    # logging for diagnostics
    user_id = getattr(query.from_user, 'id', None) if query else None
    class_id = None
    if query and query.data:
        class_id = query.data.split(":", 1)[1]
    logger.info("cb_register invoked user=%s class=%s", user_id, class_id)

    try:
        if query:
            await query.answer()

        client = sheets.get_client_by_telegram_id(user_id)
        if not client:
            text = "⚠️ Інформацію про тебе не знайдено. Звернися до Олі"
            if query:
                await query.edit_message_text(text)
            else:
                await context.bot.send_message(chat_id=user_id, text=text)
            return

        cls = sheets.get_class_by_id(class_id)
        if not cls:
            text = "Заняття не знайдено."
            if query:
                await query.edit_message_text(text)
            else:
                await context.bot.send_message(chat_id=user_id, text=text)
            return

        # TRX upsell warning: client has групові-only subscription
        if "trx" in str(cls.get("ClassName", "")).lower():
            trx_status = sheets.get_trx_subscription_status(client["ClientID"])
            if trx_status == "groups_only":
                await query.edit_message_text(
                    "Ваш поточний абонемент не передбачає відвідування TRX. "
                    "За це заняття слід буде оплатити як за разове TRX — 350 грн. під час відвідування. "
                    "Підтвердити запис?",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("✅ Підтвердити", callback_data=f"trx_confirm:{class_id}")],
                        [InlineKeyboardButton("❌ Скасувати", callback_data="trx_cancel")],
                    ]),
                )
                return

        ok, err = await sheets.register_client(client, cls)
        if ok:
            formatted = _short_datetime(cls.get('ClassDate'), cls.get('ClassStart'))
            sub = sheets.get_subscription_summary(client["ClientID"], for_registration=True)
            sub_lines = _subscription_lines(sub)
            await query.edit_message_text(
                f"✅ Ти успішно записалася на заняття:\n"
                f"*{cls.get('ClassName')}* ({formatted})"
                + sub_lines,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎒 Що взяти з собою?", callback_data=f"with_me:{class_id}")],
                ]),
            )
            await _notify_coaches(context, client, cls, "register", sub_lines)  # TEMP
        elif err == "already_registered":
            await query.edit_message_text("Ти вже йдеш на це заняття. 😊")
        elif err == "closed":
            await query.edit_message_text(
                "Нажаль, запис на це заняття закрився. Чекаємо тебе на наступних заняттях. 😊"
            )
        elif err == "full":
            await query.edit_message_text(
                "Нажаль, на це заняття не залишилося вільних місць. Обери інше заняття. 😔"
            )
        else:
            await query.edit_message_text("⚠️ Помилка запису. Спробуй ще раз або звернися до Олі")

    except Exception as exc:
        logger.exception("Error in cb_register (user=%s class=%s): %s", user_id, class_id, exc)
        # attempt to notify the user at least once
        try:
            if query and query.message:
                await query.message.reply_text("⚠️ Сталася помилка, спробуй ще раз.", do_quote=False)
            elif user_id:
                await context.bot.send_message(chat_id=user_id, text="⚠️ Сталася помилка, спробуй ще раз.")
        except Exception:
            pass


# ── TRX upsell confirm/cancel callbacks ─────────────────────────────────────

async def cb_trx_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback: user confirmed registration for a TRX class without TRX subscription."""
    query = update.callback_query
    user_id = getattr(query.from_user, "id", None) if query else None
    class_id = query.data.split(":", 1)[1] if query and query.data else None

    try:
        await query.answer()

        client = sheets.get_client_by_telegram_id(user_id)
        if not client:
            await query.edit_message_text("⚠️ Інформацію про тебе не знайдено. Звернися до Олі")
            return

        cls = sheets.get_class_by_id(class_id)
        if not cls:
            await query.edit_message_text("Заняття не знайдено.")
            return

        ok, err = await sheets.register_client(client, cls)
        if ok:
            formatted = _short_datetime(cls.get("ClassDate"), cls.get("ClassStart"))
            # Single-paid class doesn't touch the subscription → don't subtract 1.
            sub = sheets.get_subscription_summary(client["ClientID"], for_registration=False)
            sub_lines = _subscription_lines(sub)
            await query.edit_message_text(
                f"✅ Ти успішно записалася на заняття:\n"
                f"*{cls.get('ClassName')}* ({formatted})"
                + sub_lines,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎒 Що взяти з собою?", callback_data=f"with_me:{class_id}")],
                ]),
            )
            await _notify_coaches(  # TEMP
                context, client, cls, "register", sub_lines,
                extra_note="TRX не включений в абонемент. Взяти 350 грн як за разове",
            )
        elif err == "already_registered":
            await query.edit_message_text("Ти вже йдеш на це заняття. 😊")
        elif err == "closed":
            await query.edit_message_text(
                "Нажаль, запис на це заняття закрився. Чекаємо тебе на наступних заняттях. 😊"
            )
        elif err == "full":
            await query.edit_message_text(
                "Нажаль, на це заняття не залишилося вільних місць. Обери інше заняття. 😔"
            )
        else:
            await query.edit_message_text("⚠️ Помилка запису. Спробуй ще раз або звернися до Олі")

    except Exception as exc:
        logger.exception("Error in cb_trx_confirm (user=%s class=%s): %s", user_id, class_id, exc)
        try:
            if query and query.message:
                await query.message.reply_text("⚠️ Сталася помилка, спробуй ще раз.", do_quote=False)
            elif user_id:
                await context.bot.send_message(chat_id=user_id, text="⚠️ Сталася помилка, спробуй ще раз.")
        except Exception:
            pass


async def cb_trx_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback: user cancelled registration from the TRX upsell warning."""
    query = update.callback_query
    try:
        await query.answer()
        await query.edit_message_text("Запис скасовано. 👌")
    except Exception as exc:
        logger.warning("Error in cb_trx_cancel: %s", exc)


async def cb_with_me(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback: user tapped 'Що взяти з собою?' after successful registration."""
    query = update.callback_query
    class_id = query.data.split(":", 1)[1] if query and query.data else None
    try:
        await query.answer()
        cls = sheets.get_class_by_id(class_id) if class_id else None
        class_name = cls.get("ClassName", "") if cls else ""
        text = sheets.get_with_me_text(class_name) if class_name else None
        if text:
            await query.message.reply_text(text, do_quote=False)
        else:
            await query.message.reply_text("Інформація для цього заняття відсутня.", do_quote=False)
    except Exception as exc:
        logger.warning("Error in cb_with_me: %s", exc)


# ── UC-3: Cancel registration ─────────────────────────────────────────────────

async def _show_planned_registrations(
    update: Update, context: ContextTypes.DEFAULT_TYPE, client: Optional[dict]
) -> None:
    if not client:
        await update.message.reply_text("⚠️ Ваш профіль не знайдено.", do_quote=False)
        return
    try:
        registrations = sheets.get_planned_registrations(client["ClientID"])
    except Exception as exc:
        logger.error("Sheets error: %s", exc)
        await update.message.reply_text("⚠️ Помилка підключення. Спробуй пізніше.", do_quote=False)
        return

    if not registrations:
        await update.message.reply_text("Ти не записана на жодне заняття. 😊", do_quote=False)
        return

    registrations = sorted(registrations, key=lambda r: (r.get('ClassDate', '') or '', r.get('ClassStart', '') or ''))

    buttons = [
        [InlineKeyboardButton(
            f"{r.get('ClassName', '—')} ({_short_datetime(r.get('ClassDate',''), r.get('ClassStart',''))})",
            callback_data=f"cx:{r.get('ClassID', '')}",
        )]
        for r in registrations
    ]
    await update.message.reply_text(
        "Обери заняття для скасування запису:",
        reply_markup=InlineKeyboardMarkup(buttons),
        do_quote=False,
    )


async def cb_cancel_registration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback: user selected a registration to cancel (callback_data = 'cx:<class_id>')."""
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    class_id = query.data.split(":", 1)[1]

    client = sheets.get_client_by_telegram_id(user_id)
    if not client:
        await query.edit_message_text("⚠️ Твій профіль не знайдено. Звернися до Олі")
        return

    cls = sheets.get_class_by_id(class_id)
    cls_label = (
        f"{cls.get('ClassName')} ({_short_datetime(cls.get('ClassDate'), cls.get('ClassStart'))})"
        if cls else f"Заняття #{class_id}"
    )

    ok, err = sheets.cancel_registration(client["ClientID"], class_id)
    if ok:
        sub = sheets.get_subscription_summary(client["ClientID"])
        sub_lines = _subscription_lines(sub, "Залишок після цього скасування")
        await query.edit_message_text(
            f"✅ Твій запис на {cls_label} скасовано. Чекаємо тебе на наступних заняттях! 🙏"
            + sub_lines,
        )
        await _notify_coaches(context, client, cls, "cancel", sub_lines)  # TEMP
    elif err == "not_allowed":
        await query.edit_message_text(
            "Нажаль, скасувати запис на це заняття вже неможливо. 😔 Звернися до Олі, щось придумаєм ;)"
        )
    else:
        await query.edit_message_text("⚠️ Не вдалося скасувати запис. Звернися до Олі")


# ── UC-4: My info ─────────────────────────────────────────────────────────────

async def _show_my_info(
    update: Update, context: ContextTypes.DEFAULT_TYPE, client: Optional[dict]
) -> None:
    if not client:
        await update.message.reply_text("⚠️ Твій профіль не знайдено в базі студії. Звернися до Олі", do_quote=False)
        return

    first = client.get("FirstName", "")
    last = client.get("LastName", "")
    valid_through = client.get("ValidThrough", "—")
    paid_left = client.get("ValidPaidAttendances", "—")
    last_visit = client.get("LastVisit", "—")

    category = sheets.get_active_subscription_category(client.get("ClientID", ""))
    if category:
        category_line = category
    elif config.PAUSE_MODE:
        category_line = PAUSE_PROFILE_NO_SUB_TEXT
    else:
        category_line = "в тебе зараз немає діючого абонементу"

    # Build the message with client info
    msg = (
        f"👱‍♀️ *Твій профіль*\n\n"
        f"*Клієнт:* {last} {first}\n"
        f"*Абонемент:* {category_line}\n"
        f"*Абонемент дійсний до:* {valid_through}\n"
        f"*Лишилося занять:* {paid_left}\n"
        f"*Останній візит:* {last_visit}"
    )

    # Add planned registrations if any
    try:
        planned = sheets.get_planned_registrations(client.get("ClientID", ""))
    except Exception as exc:
        logger.error("Sheets error in _show_my_info: %s", exc)
        await update.message.reply_text("⚠️ Помилка підключення. Спробуй пізніше.", do_quote=False)
        return
    if planned:
        msg += "\n\n*Заплановані заняття*\n"
        for reg in planned:
            class_name = reg.get("ClassName", "—")
            formatted = _short_datetime(reg.get("ClassDate", ""), reg.get("ClassStart", ""))
            msg += f"• {class_name} ({formatted})\n"

    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN, do_quote=False)


# ── UC-7: Coach mark class as run / not run ──────────────────────────────────

def _build_attendance_keyboard(class_id: str, attendees: list, selected: set) -> InlineKeyboardMarkup:
    """Build inline keyboard for toggling per-attendee presence."""
    buttons = []
    for a in attendees:
        tick = "✅" if a["client_id"] in selected else "☐"
        buttons.append([InlineKeyboardButton(
            f"{tick} {a['name']}",
            callback_data=f"mkat:{class_id}:{a['client_id']}",
        )])
    buttons.append([InlineKeyboardButton(
        "💾 Зберегти відвідуваність",
        callback_data=f"mksave:{class_id}",
    )])
    return InlineKeyboardMarkup(buttons)


async def mark_class_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point: coach pressed 'Mark class' button."""
    user_id = update.effective_user.id
    if not config.is_coach(user_id):
        return ConversationHandler.END

    try:
        classes = sheets.get_ended_planned_classes()
    except Exception as exc:
        logger.error("mark_class_start: %s", exc)
        await update.message.reply_text("⚠️ Помилка підключення. Спробуй пізніше.", do_quote=False)
        return ConversationHandler.END

    if not classes:
        await update.message.reply_text(
            "Немає занять, які очікують на відмітку.",
            reply_markup=_main_keyboard(user_id),
            do_quote=False,
        )
        return ConversationHandler.END

    classes = sorted(classes, key=lambda c: (c.get('ClassStart', '') or ''))

    buttons = [
        [InlineKeyboardButton(_class_label(c), callback_data=f"mk:{c['ClassID']}")]
        for c in classes
    ]
    await update.message.reply_text(
        "Оберіть заняття для відмітки:",
        reply_markup=InlineKeyboardMarkup(buttons),
        do_quote=False,
    )
    return MARK_SELECT_CLASS


async def mark_class_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Coach selected a class — ask if it ran."""
    query = update.callback_query
    await query.answer()
    class_id = query.data.split(":", 1)[1]

    cls = sheets.get_class_by_id(class_id)
    class_label = _class_label(cls) if cls else f"#{class_id}"
    context.user_data["marking_class_id"] = class_id

    await query.edit_message_text(
        f"Заняття *{class_label}*\n\nВоно відбулося?",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Так", callback_data=f"mkran:{class_id}:yes"),
            InlineKeyboardButton("❌ Ні", callback_data=f"mkran:{class_id}:no"),
        ]]),
    )
    return MARK_RAN_OR_NOT


async def mark_class_ran(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Coach answered yes/no to 'did the class run?'."""
    query = update.callback_query
    await query.answer()

    parts = query.data.split(":", 2)  # ["mkran", class_id, "yes|no"]
    class_id, answer = parts[1], parts[2]

    cls = sheets.get_class_by_id(class_id)
    class_label = _class_label(cls) if cls else f"#{class_id}"

    if answer == "yes":
        sheets.update_class_status(class_id, "Done")

        attendance_rows = sheets.get_planned_attendance_rows(class_id)
        if not attendance_rows:
            await query.edit_message_text(
                f"✅ Заняття *{class_label}* позначено як проведене.\n"
                f"Записаних клієнтів не було.",
                parse_mode=ParseMode.MARKDOWN,
            )
            return ConversationHandler.END

        attendees = [
            {
                "client_id": str(r.get("ClientID", "")).strip(),
                "name": str(r.get("Client", "")).strip() or str(r.get("ClientID", "")),
            }
            for r in attendance_rows
        ]
        context.user_data["attendance"] = {
            "class_id": class_id,
            "attendees": attendees,
            "selected": set(),
        }

        await query.edit_message_text(
            f"✅ Заняття *{class_label}* проведено.\n\nПозначте, хто був присутній:",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=_build_attendance_keyboard(class_id, attendees, set()),
        )
        return ConversationHandler.END

    else:  # no
        sheets.update_class_status(class_id, "Cancelled")
        context.user_data["marking_class_id"] = class_id
        await query.edit_message_text(
            f"❌ Заняття *{class_label}* позначено як скасоване.\n\n"
            f"Вкажіть причину скасування:",
            parse_mode=ParseMode.MARKDOWN,
        )
        return MARK_CANCEL_REASON


async def mark_cancel_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Coach typed a cancellation reason — store it and finish."""
    reason = (update.message.text or "").strip()
    class_id = context.user_data.pop("marking_class_id", None)

    if class_id:
        sheets.set_cancellation_notes(class_id, reason)
        cancelled = sheets.cancel_class_attendances(class_id, reason)
        cls = sheets.get_class_by_id(class_id)
        class_label = _class_label(cls) if cls else f"#{class_id}"
        await update.message.reply_text(
            f"✅ Причину скасування заняття *{class_label}* збережено.\n"
            f"Скасовано записів клієнтів: {cancelled}",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=_main_keyboard(update.effective_user.id),
            do_quote=False,
        )
    else:
        await update.message.reply_text("✅ Збережено.", reply_markup=_main_keyboard(update.effective_user.id), do_quote=False)

    return ConversationHandler.END


async def mark_class_cancel_conv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Fallback /cancel inside the mark-class conversation."""
    class_id = context.user_data.pop("marking_class_id", None)
    context.user_data.pop("attendance", None)
    if class_id:
        # Class is already Cancelled in 2_1_Classes; don't leave registrations Planned.
        cancelled = sheets.cancel_class_attendances(class_id, "")
        text = (f"Заняття залишається скасованим, причину не вказано.\n"
                f"Скасовано записів клієнтів: {cancelled}")
    else:
        text = "❌ Відмічення заняття скасовано."
    await update.message.reply_text(
        text,
        reply_markup=_main_keyboard(update.effective_user.id),
        do_quote=False,
    )
    return ConversationHandler.END


async def cb_toggle_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle one attendee's presence on/off."""
    query = update.callback_query
    await query.answer()

    if not config.is_coach(query.from_user.id):
        return

    _, class_id, client_id = query.data.split(":", 2)

    att = context.user_data.get("attendance")
    if not att or att["class_id"] != class_id:
        await query.answer("Дані відмітки не знайдено. Почніть заново.", show_alert=True)
        return

    selected: set = att["selected"]
    if client_id in selected:
        selected.discard(client_id)
    else:
        selected.add(client_id)

    await query.edit_message_reply_markup(
        reply_markup=_build_attendance_keyboard(class_id, att["attendees"], selected),
    )


async def cb_save_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Save the attendance selection and mark Done / NoShow in the sheet."""
    query = update.callback_query
    await query.answer()

    if not config.is_coach(query.from_user.id):
        return

    class_id = query.data.split(":", 1)[1]
    att = context.user_data.pop("attendance", None)

    if not att or att["class_id"] != class_id:
        await query.edit_message_text("⚠️ Дані відмітки не знайдено. Почніть заново.")
        return

    attended_ids = list(att["selected"])
    sheets.mark_attendance_statuses(class_id, attended_ids)

    cls = sheets.get_class_by_id(class_id)
    class_label = _class_label(cls) if cls else f"#{class_id}"
    done = len(attended_ids)
    noshow = len(att["attendees"]) - done

    await query.edit_message_text(
        f"✅ Відвідуваність збережена для *{class_label}*\n\n"
        f"Були присутні: {done} | Відсутні: {noshow}",
        parse_mode=ParseMode.MARKDOWN,
    )


# ── Coach: view class attendees ──────────────────────────────────────────────

async def _show_class_attendees_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show coach a list of classes that have registered clients."""
    try:
        attendance = sheets._records("2_2_Attendance")
    except Exception as exc:
        logger.error("_show_class_attendees_list: %s", exc)
        await update.message.reply_text("⚠️ Помилка підключення. Спробуй пізніше.", do_quote=False)
        return

    planned = [a for a in attendance if str(a.get("AttendanceStatus", "")).strip().lower() == "planned"]
    if not planned:
        await update.message.reply_text("Немає занять із записаними клієнтами.", do_quote=False)
        return

    # Build ordered unique class list with count
    seen: dict = {}
    for a in planned:
        cid = str(a.get("ClassID", "")).strip()
        if not cid:
            continue
        if cid not in seen:
            seen[cid] = {
                "ClassID": cid,
                "ClassName": a.get("ClassName", "—"),
                "ClassDate": a.get("ClassDate", ""),
                "ClassStart": a.get("ClassStart", ""),
                "count": 0,
            }
        seen[cid]["count"] += 1

    sorted_seen = sorted(seen.values(), key=lambda v: (v.get('ClassDate', '') or '', v.get('ClassStart', '') or ''))

    buttons = [
        [InlineKeyboardButton(
            f"{v['ClassName']} ({_short_datetime(v['ClassDate'], v['ClassStart'])}) — {v['count']} чол.",
            callback_data=f"ca:{v['ClassID']}",
        )]
        for v in sorted_seen
    ]
    await update.message.reply_text(
        "Оберіть заняття:",
        reply_markup=InlineKeyboardMarkup(buttons),
        do_quote=False,
    )


async def cb_class_attendees(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show registered clients for the selected class (callback_data = 'ca:<class_id>')."""
    query = update.callback_query
    await query.answer()

    if not config.is_coach(query.from_user.id):
        return

    class_id = query.data.split(":", 1)[1]

    try:
        rows = sheets.get_planned_attendance_rows(class_id)
    except Exception as exc:
        logger.error("cb_class_attendees: %s", exc)
        await query.edit_message_text("⚠️ Помилка підключення. Спробуй пізніше.")
        return

    cls = sheets.get_class_by_id(class_id)
    class_label = _class_label(cls) if cls else f"#{class_id}"

    if not rows:
        await query.edit_message_text(
            f"На заняття *{class_label}* немає записаних клієнтів.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    names = [
        str(r.get("Client", "")).strip() or f"Клієнт #{r.get('ClientID', '?')}"
        for r in rows
    ]
    lines = "\n".join(f"{i + 1}. {name}" for i, name in enumerate(names))
    await query.edit_message_text(
        f"👯‍♀️ *{class_label}*\n\n{lines}\n\nВсього: {len(rows)}",
        parse_mode=ParseMode.MARKDOWN,
    )


# ── UC-6: Coach broadcast ─────────────────────────────────────────────────────

async def coach_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point for the coach broadcast conversation."""
    user_id = update.effective_user.id
    if not config.is_coach(user_id):
        return ConversationHandler.END

    buttons = [
        [InlineKeyboardButton("👥 Всім клієнтам", callback_data="ct:all")],
        [InlineKeyboardButton("🏋️ Клієнтам конкретного заняття", callback_data="ct:class")],
        [InlineKeyboardButton("🎯 Обраним клієнтам", callback_data="ct:custom")],
    ]
    await update.message.reply_text(
        "Кому надіслати повідомлення?",
        reply_markup=InlineKeyboardMarkup(buttons),
        do_quote=False,
    )
    return COACH_SELECT_TARGET


async def coach_select_target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    target = query.data.split(":", 1)[1]
    context.user_data["broadcast_target"] = target

    if target == "all":
        await query.edit_message_text("Введіть текст повідомлення для всіх клієнтів:")
        return COACH_TYPE_MSG

    if target == "custom":
        sheets.invalidate("0_Clients")
        try:
            recipients = sheets.get_custom_group_clients()
        except Exception as exc:
            logger.error("Sheets error: %s", exc)
            await query.edit_message_text("⚠️ Помилка підключення. Спробуйте ще раз.")
            return ConversationHandler.END

        if not recipients:
            await query.edit_message_text(
                "Немає обраних клієнтів. Позначте їх у колонці "
                "'For direct messaging' на вкладці 0_Clients."
            )
            return ConversationHandler.END

        context.user_data["broadcast_custom_recipients"] = recipients

        def _name(c: dict) -> str:
            n = str(c.get("LastName FirstName") or "").strip()
            if not n:
                n = f"{c.get('LastName', '')} {c.get('FirstName', '')}".strip()
            return n or "—"

        lines = "\n".join(f"• {_name(c)}" for c in recipients)
        buttons = [
            [
                InlineKeyboardButton("✅ Продовжити", callback_data="cust:ok"),
                InlineKeyboardButton("❌ Скасувати", callback_data="cust:no"),
            ]
        ]
        await query.edit_message_text(
            f"Обрано клієнтів: {len(recipients)}\n\n{lines}\n\nПродовжити?",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return COACH_CUSTOM_PREVIEW

    # Show upcoming classes
    try:
        classes = [c for c in sheets._records("2_1_Classes")
                   if str(c.get("ClassStatus", "")).strip() not in ("Completed", "Cancelled")]
    except Exception as exc:
        logger.error("Sheets error: %s", exc)
        await query.edit_message_text("⚠️ Помилка підключення. Спробуйте ще раз.")
        return ConversationHandler.END

    # Show only classes with Planned registrations
    from sheets import _records as recs
    attendance = recs("2_2_Attendance")
    planned_class_ids = {
        str(a.get("ClassID", "")).strip()
        for a in attendance
        if str(a.get("AttendanceStatus", "")).strip().lower() == "planned"
    }
    classes_with_attendees = [c for c in classes if str(c.get("ClassID", "")) in planned_class_ids]

    if not classes_with_attendees:
        await query.edit_message_text("Немає занять із записаними клієнтами.")
        return ConversationHandler.END

    classes_with_attendees = sorted(classes_with_attendees, key=lambda c: (c.get('ClassStart', '') or ''))

    buttons = [
        [InlineKeyboardButton(_class_label(c), callback_data=f"cc:{c['ClassID']}")]
        for c in classes_with_attendees
    ]
    await query.edit_message_text(
        "Оберіть заняття:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return COACH_SELECT_CLASS


async def coach_select_class(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    class_id = query.data.split(":", 1)[1]
    context.user_data["broadcast_class_id"] = class_id
    cls = sheets.get_class_by_id(class_id)
    context.user_data["broadcast_class_label"] = _class_label(cls) if cls else f"#{class_id}"
    await query.edit_message_text(
        f"Введіть текст повідомлення для клієнтів заняття *{context.user_data['broadcast_class_label']}*:",
        parse_mode=ParseMode.MARKDOWN,
    )
    return COACH_TYPE_MSG


async def coach_custom_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]
    if action == "no":
        await query.edit_message_text("❌ Розсилку скасовано.")
        return ConversationHandler.END
    await query.edit_message_text("Введіть текст повідомлення для обраних клієнтів:")
    return COACH_TYPE_MSG


async def coach_receive_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    # Store the source message so it can be copied verbatim to each recipient
    # (preserves text, caption, photo/video/document, and formatting).
    context.user_data["broadcast_message"] = update.message.text or ""
    context.user_data["broadcast_from_chat_id"] = update.message.chat_id
    context.user_data["broadcast_message_id"] = update.message.message_id

    target = context.user_data.get("broadcast_target", "all")
    if target == "all":
        recipients_desc = "всіх клієнтів"
    elif target == "custom":
        count = len(context.user_data.get("broadcast_custom_recipients", []))
        recipients_desc = f"обраних клієнтів ({count})"
    else:
        recipients_desc = f"клієнтів заняття {context.user_data.get('broadcast_class_label', '')}"

    if update.message.photo:
        content_desc = "🖼 Фото" + (f" з підписом" if update.message.caption else "")
    elif update.message.video:
        content_desc = "🎬 Відео" + (f" з підписом" if update.message.caption else "")
    elif update.message.document:
        content_desc = "📎 Файл" + (f" з підписом" if update.message.caption else "")
    else:
        content_desc = "✉️ Текст"

    buttons = [
        [
            InlineKeyboardButton("✅ Надіслати", callback_data="csend:ok"),
            InlineKeyboardButton("❌ Скасувати", callback_data="csend:no"),
        ]
    ]
    await update.message.reply_text(
        f"📢 *Надіслати повідомлення {recipients_desc}?*\n\n"
        f"Вміст: {content_desc}\n"
        f"(отримувачі побачать це повідомлення точно як вище 👆)",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(buttons),
        do_quote=False,
    )
    return COACH_CONFIRM


async def coach_confirm_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]

    if action == "no":
        await query.edit_message_text("❌ Розсилку скасовано.")
        return ConversationHandler.END

    target = context.user_data.get("broadcast_target", "all")
    from_chat_id = context.user_data.get("broadcast_from_chat_id")
    source_message_id = context.user_data.get("broadcast_message_id")

    try:
        if target == "all":
            recipients = sheets.get_all_clients_with_telegram()
        elif target == "custom":
            recipients = context.user_data.get("broadcast_custom_recipients", [])
        else:
            class_id = context.user_data.get("broadcast_class_id", "")
            recipients = sheets.get_attendees_for_class(class_id)
    except Exception as exc:
        logger.error("Sheets error during broadcast: %s", exc)
        await query.edit_message_text("⚠️ Помилка отримання списку клієнтів.")
        return ConversationHandler.END

    sent, failed = 0, 0
    for r in recipients:
        tg_id = str(r.get("UserTelegramID", "")).strip()
        if not tg_id:
            continue
        try:
            await context.bot.copy_message(
                chat_id=int(tg_id),
                from_chat_id=from_chat_id,
                message_id=source_message_id,
            )
            sent += 1
        except Exception as exc:
            logger.warning("Could not send to %s: %s", tg_id, exc)
            failed += 1

    await query.edit_message_text(
        f"✅ Розсилку завершено.\nНадіслано: {sent} | Помилок: {failed}"
    )
    return ConversationHandler.END


async def coach_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("❌ Розсилку скасовано.", reply_markup=_main_keyboard(update.effective_user.id), do_quote=False)
    return ConversationHandler.END


# ── ConversationHandler for mark-class flow ───────────────────────────────────

def build_mark_class_conv_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[MessageHandler(filters.Regex(f"^{re.escape(BTN_MARK_CLASS)}$"), mark_class_start)],
        states={
            MARK_SELECT_CLASS: [CallbackQueryHandler(mark_class_select, pattern=r"^mk:")],
            MARK_RAN_OR_NOT: [CallbackQueryHandler(mark_class_ran, pattern=r"^mkran:")],
            MARK_CANCEL_REASON: [MessageHandler(filters.TEXT & ~filters.COMMAND, mark_cancel_reason)],
        },
        fallbacks=[CommandHandler("cancel", mark_class_cancel_conv)],
        allow_reentry=True,
        per_message=False,
    )


# ── ConversationHandler for coach broadcast ──────────────────────────────────

def build_coach_conv_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[MessageHandler(filters.Regex(f"^{BTN_BROADCAST}$"), coach_start)],
        states={
            COACH_SELECT_TARGET: [CallbackQueryHandler(coach_select_target, pattern=r"^ct:")],
            COACH_SELECT_CLASS: [CallbackQueryHandler(coach_select_class, pattern=r"^cc:")],
            COACH_CUSTOM_PREVIEW: [CallbackQueryHandler(coach_custom_preview, pattern=r"^cust:")],
            COACH_TYPE_MSG: [MessageHandler(
                (filters.TEXT | filters.PHOTO | filters.VIDEO | filters.Document.ALL) & ~filters.COMMAND,
                coach_receive_message,
            )],
            COACH_CONFIRM: [CallbackQueryHandler(coach_confirm_send, pattern=r"^csend:")],
        },
        fallbacks=[CommandHandler("cancel", coach_cancel)],
        allow_reentry=True,
        per_message=False,
    )
