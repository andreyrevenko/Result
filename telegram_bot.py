"""
telegram_bot.py — Telegram-бот для CRM-агента Result
Стек: aiogram 3 + Groq Whisper (голос) + Anthropic Claude (агент)

Возможности:
  - Текстовые сообщения → CRM-агент
  - Голосовые сообщения (русский) → Groq Whisper → текст → CRM-агент
  - Определение роли пользователя по Telegram ID
  - Команда /draft — написать готовое сообщение с голоса/текста
  - Команда /reminders — проверить напоминания
  - Команда /reset — сбросить контекст разговора
  - Команда /dashboard — краткая статистика

Требования:
  pip install aiogram groq anthropic pydub python-dotenv

  ffmpeg должен быть установлен:
    Ubuntu/Debian: sudo apt install ffmpeg
    Mac: brew install ffmpeg
"""

import asyncio
import logging
import logging.handlers
import os
import sys
import tempfile
import json
from datetime import datetime as _dt
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Voice,
)
from aiogram.enums import ParseMode, ChatAction
from aiogram.client.default import DefaultBotProperties

try:
    from groq import Groq
except ImportError:
    print("❌ Установите groq: pip install groq")
    sys.exit(1)

# ─────────────────────────── КОНФИГ ──────────────────────────────────────────

# Загрузка .env если есть
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_BOT_TOKEN", "")
GROQ_API_KEY     = os.environ.get("GROQ_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

# ─── Web Dashboard (отдельный процесс — dashboard_server.py) ─────────────────
DASHBOARD_PORT  = int(os.environ.get("DASHBOARD_PORT", "8080"))
DASHBOARD_HOST  = os.environ.get("DASHBOARD_URL", f"http://localhost:{DASHBOARD_PORT}")
OWNER_DASHBOARD_TOKEN = os.environ.get("OWNER_TOKEN", "result-owner-andrey-2024-secure")

# ─── Telegram ID пользователей → роль ────────────────────────────────────────
# Заполни своими реальными Telegram ID (узнать: написать @userinfobot)
USER_ROLES: dict[int, str] = {
    190839901: "owner",    # Andrey Revenko — владелец, полный доступ, все записи
    # 987654321: "manager",  # менеджер — свои клиенты, без архивирования
}

# ─────────────────────────── ЛОГИРОВАНИЕ ─────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("crm_bot")

# ─────────────────────────── ЛОГИРОВАНИЕ ЗАПРОСОВ/ОТВЕТОВ ─────────────────────
# Все сообщения сотрудников и ответы бота записываются в отдельный файл
_LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(_LOG_DIR, exist_ok=True)

_interaction_log = logging.getLogger("crm_interactions")
_interaction_log.setLevel(logging.INFO)
_interaction_log.propagate = False  # не дублировать в основной лог

_interaction_handler = logging.handlers.RotatingFileHandler(
    os.path.join(_LOG_DIR, "interactions.log"),
    maxBytes=10 * 1024 * 1024,  # 10 MB, потом ротация
    backupCount=5,
    encoding="utf-8",
)
_interaction_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
_interaction_log.addHandler(_interaction_handler)

# Лог ошибок — отдельно для быстрого поиска проблем
_error_log = logging.getLogger("crm_errors")
_error_log.setLevel(logging.ERROR)
_error_log.propagate = False

_error_handler = logging.handlers.RotatingFileHandler(
    os.path.join(_LOG_DIR, "errors.log"),
    maxBytes=5 * 1024 * 1024,
    backupCount=3,
    encoding="utf-8",
)
_error_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
_error_log.addHandler(_error_handler)


def _log_interaction(user_id: int, user_name: str, role: str,
                     direction: str, content: str, extra: str = ""):
    """Записать взаимодействие в лог файл.
    direction: 'IN' (от пользователя), 'OUT' (ответ бота), 'TOOL' (вызов инструмента), 'ERR' (ошибка)
    """
    line = f"{direction} | uid={user_id} | {role}:{user_name} | {content}"
    if extra:
        line += f" | {extra}"
    _interaction_log.info(line)


def _log_error(user_id: int, user_name: str, error: str, context: str = ""):
    """Записать ошибку в отдельный лог."""
    _error_log.error(f"uid={user_id} | {user_name} | {error} | ctx={context}")


# ─────────────────────────── РОЛИ ────────────────────────────────────────────

def get_user_role(telegram_id: int) -> str:
    """Определить роль пользователя: owner (хардкод) или из БД."""
    if telegram_id in USER_ROLES:
        return USER_ROLES[telegram_id]
    import db as _db
    user = _db.get_user(telegram_id)
    return user["role"] if user else "manager"


def get_user_display_name(telegram_id: int) -> str:
    """Имя пользователя для отображения агенту."""
    if telegram_id in USER_ROLES:
        return "Андрей"
    import db as _db
    user = _db.get_user(telegram_id)
    if user:
        return f"{user['first_name']} {user['last_name']}".strip()
    return ""


def is_allowed(telegram_id: int) -> bool:
    """Пропускаем owner + всех зарегистрированных + новых (они пройдут регистрацию)."""
    return True   # Блокировки нет — новые видят приветствие и регистрируются


def is_registered(telegram_id: int) -> bool:
    """Пользователь уже зарегистрирован (owner или есть в таблице users)."""
    if telegram_id in USER_ROLES:
        return True
    import db as _db
    return _db.get_user(telegram_id) is not None


# Состояние: пользователи ожидающие регистрации
_pending_registration: set[int] = set()


ROLE_LABELS = {
    "owner":   "👑 Владелец",
    "manager": "👤 Менеджер",
}


# ─────────────────────────── ГОЛОС → ТЕКСТ ───────────────────────────────────

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None


async def transcribe_voice(bot: Bot, voice: Voice) -> str:
    """
    Скачать голосовое сообщение из Telegram и транскрибировать через Groq Whisper.
    Telegram присылает .ogg (opus), Groq принимает .mp3 — конвертируем через pydub/ffmpeg.
    """
    if not groq_client:
        raise RuntimeError("GROQ_API_KEY не задан — голосовые сообщения недоступны")

    # Скачиваем файл из Telegram
    file = await bot.get_file(voice.file_id)

    with tempfile.TemporaryDirectory() as tmpdir:
        ogg_path = Path(tmpdir) / "voice.ogg"
        mp3_path = Path(tmpdir) / "voice.mp3"

        await bot.download_file(file.file_path, destination=str(ogg_path))

        # Конвертируем ogg → mp3 через ffmpeg
        # Сначала пробуем напрямую через ffmpeg (надёжнее на Windows)
        import subprocess
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", str(ogg_path), str(mp3_path), "-loglevel", "quiet"],
            capture_output=True
        )
        if result.returncode != 0:
            # Fallback: пробуем через pydub
            try:
                from pydub import AudioSegment
                audio = AudioSegment.from_ogg(str(ogg_path))
                audio.export(str(mp3_path), format="mp3")
            except Exception as e:
                raise RuntimeError(
                    f"Не удалось конвертировать аудио. "
                    f"Убедитесь что ffmpeg установлен и добавлен в PATH.\n"
                    f"Windows: скачать с ffmpeg.org → распаковать → добавить bin/ в PATH\n"
                    f"Ошибка: {e}"
                )

        # Транскрибируем через Groq Whisper Large v3 Turbo
        with open(mp3_path, "rb") as audio_file:
            transcription = groq_client.audio.transcriptions.create(
                file=("voice.mp3", audio_file, "audio/mpeg"),
                model="whisper-large-v3-turbo",
                language="ru",
                response_format="text",
            )

    return transcription.strip() if isinstance(transcription, str) else transcription.text.strip()


# ─────────────────────────── СЕССИИ АГЕНТА ───────────────────────────────────

_agent_sessions: dict[int, object] = {}

# ─── Per-user lock: один пользователь = один запрос к API за раз ───
_user_locks: dict[int, asyncio.Lock] = {}
# ─── Message queue: быстрые сообщения объединяются в одно ───
_user_msg_queue: dict[int, list[str]] = {}
_MSG_DEBOUNCE_SEC = 1.5  # ждём столько секунд перед отправкой объединённых сообщений

def _get_user_lock(user_id: int) -> asyncio.Lock:
    """Получить asyncio.Lock для пользователя (lazy-init)."""
    if user_id not in _user_locks:
        _user_locks[user_id] = asyncio.Lock()
    return _user_locks[user_id]

# ─────────────────────────── ТАЙМЕР НЕАКТИВНОСТИ ─────────────────────────────

_nudge_tasks: dict[int, asyncio.Task] = {}   # user_id → активный таймер

NUDGE_TIMEOUT = 180   # 3 минуты до первого напоминания
CLOSE_TIMEOUT = 180   # ещё 3 минуты до предложения закрыть сессию


async def _nudge_timer(bot: Bot, chat_id: int, user_id: int):
    """
    Срабатывает только при ожидании ответа по планированию клиента.
    1-й тайм-аут (3 мин) → мягкое напоминание.
    2-й тайм-аут (3 мин) → закрываем сессию автоматически, сбрасываем контекст.
    """
    try:
        await asyncio.sleep(NUDGE_TIMEOUT)
        await bot.send_message(chat_id, "👋 Ещё здесь? Продолжаем или пока отложим?")

        await asyncio.sleep(CLOSE_TIMEOUT)
        # Автоматически закрываем сессию — сбрасываем контекст разговора
        if user_id in _agent_sessions:
            _agent_sessions[user_id].reset()
        await bot.send_message(
            chat_id,
            "✅ Сессия закрыта — всё сохранено в базе. "
            "Напиши в любое время чтобы продолжить."
        )
    except asyncio.CancelledError:
        pass
    finally:
        _nudge_tasks.pop(user_id, None)


_NUDGE_TRIGGERS = (
    "давай запланируем",
    "следующий шаг",
    "когда напомнить",
    "всё по ",
    "ещё что-то добавить",
    "закончим сессию",
    "продолжаем или",
)


def _start_nudge(bot: Bot, chat_id: int, user_id: int, reply: str):
    """
    Запустить таймер неактивности — ТОЛЬКО когда бот ждёт ответа
    по планированию клиента (не в обычном разговоре).
    """
    reply_lower = reply.lower()
    if not any(trigger in reply_lower for trigger in _NUDGE_TRIGGERS):
        return
    # Отменяем предыдущий таймер если был
    _cancel_nudge(user_id)
    _nudge_tasks[user_id] = asyncio.create_task(
        _nudge_timer(bot, chat_id, user_id)
    )


def _cancel_nudge(user_id: int):
    """Отменить таймер неактивности (пользователь ответил)."""
    task = _nudge_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()


def _get_effective_name(user_id: int, fallback_name: str = "") -> str:
    """
    Получить имя пользователя для агента.
    Приоритет: зарегистрированное имя в нашей БД > Telegram first_name.
    Это важно — менеджер может иметь Telegram на латинице, а клиенты привязаны к имени на кириллице.
    """
    import db as _db
    if user_id in USER_ROLES:
        return "Андрей"
    user = _db.get_user(user_id)
    if user and user.get("first_name"):
        return user["first_name"]
    return fallback_name


def get_agent(user_id: int, user_name: str = "") -> "TelegramAgent":
    """Получить или создать Telegram-агента для пользователя. Очищает протухшие сессии."""
    from telegram_agent import TelegramAgent

    # Очистка протухших сессий (проверяем все при каждом обращении — дёшево)
    expired = [uid for uid, agent in _agent_sessions.items() if agent.is_expired()]
    for uid in expired:
        log.info(f"Сессия {uid} протухла — очищаю")
        del _agent_sessions[uid]

    # Используем имя из нашей БД (кириллица), а не из Telegram-профиля
    effective_name = _get_effective_name(user_id, user_name)

    if user_id not in _agent_sessions:
        _agent_sessions[user_id] = TelegramAgent(user_id=user_id, user_name=effective_name)
    else:
        # Обновляем имя если оно изменилось (или было пустым)
        _agent_sessions[user_id].user_name = effective_name

    return _agent_sessions[user_id]


# ─────────────────────────── РОУТЕР И ХЭНДЛЕРЫ ───────────────────────────────

router = Router()




def _generate_dashboard_token(telegram_id: int, role: str, name: str) -> str:
    """Generate or reuse a dashboard token. Stored in SQLite so dashboard_server.py can verify it."""
    import sqlite3 as _sql
    import secrets as _sec
    _db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database", "result_crm.db")
    now = _dt.now().isoformat()
    conn = _sql.connect(_db_path, timeout=10)
    conn.row_factory = _sql.Row
    # Ensure table exists
    conn.execute("""CREATE TABLE IF NOT EXISTS dashboard_tokens (
        token TEXT PRIMARY KEY,
        telegram_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        name TEXT NOT NULL,
        created_at TEXT,
        updated_at TEXT
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_tokens_tid ON dashboard_tokens(telegram_id)""")
    # Check for existing token
    existing = conn.execute("SELECT token FROM dashboard_tokens WHERE telegram_id=?", (telegram_id,)).fetchone()
    if existing:
        token = existing['token']
        conn.execute("UPDATE dashboard_tokens SET role=?, name=?, updated_at=? WHERE telegram_id=?",
                     (role, name, now, telegram_id))
        conn.commit()
        conn.close()
        return token
    # Create new token
    token = _sec.token_urlsafe(32)
    conn.execute("INSERT INTO dashboard_tokens (token, telegram_id, role, name, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                 (token, telegram_id, role, name, now, now))
    conn.commit()
    conn.close()
    return token


def _dashboard_url_for(user_id: int) -> str:
    """Build personal dashboard URL. Owner gets permanent token, managers get personal tokens."""
    if user_id in USER_ROLES and USER_ROLES[user_id] == "owner":
        return f"{DASHBOARD_HOST}/dashboard?token={OWNER_DASHBOARD_TOKEN}"
    # Для менеджеров — генерируем персональный токен с ИХ именем и ролью (через SQLite)
    try:
        role = USER_ROLES.get(user_id, "manager")
        name = _get_effective_name(user_id)
        if not name:
            name = "Manager"
        token = _generate_dashboard_token(user_id, role, name)
        return f"{DASHBOARD_HOST}/dashboard?token={token}"
    except Exception as e:
        log.error(f"Failed to generate dashboard token for {user_id}: {e}")
        return f"{DASHBOARD_HOST}/dashboard?token={OWNER_DASHBOARD_TOKEN}"


def _dashboard_kb() -> InlineKeyboardMarkup:
    """Inline keyboard with WEB button."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌐 WEB", callback_data="cb_web")]
    ])


def _is_dashboard_request(text: str) -> bool:
    """Check if user is asking for the dashboard link (text or voice)."""
    t = text.lower().strip()
    keywords = [
        "дашборд", "dashboard", "веб верси", "web верси", "ссылк",
        "открой дашборд", "покажи дашборд", "дай ссылку", "линк",
        "веб панел", "web панел", "веб-панел", "web-панел",
        "открой web", "открой веб",
    ]
    return any(kw in t for kw in keywords)


async def _send_dashboard_link(message: Message):
    """Send dashboard link to user."""
    link = _dashboard_url_for(message.from_user.id)
    await message.answer(link, disable_web_page_preview=True)


# ──── /web — ссылка на Web-дашборд ────
@router.message(Command("web"))
async def cmd_web(message: Message):
    if not is_allowed(message.from_user.id):
        return
    link = _dashboard_url_for(message.from_user.id)
    await message.answer(link, disable_web_page_preview=True)


# ──── Callback: WEB кнопка ────
@router.callback_query(F.data.in_({"cb_web", "open_dashboard"}))
async def cb_open_dashboard(callback: CallbackQuery):
    try:
        user_id = callback.from_user.id
        link = _dashboard_url_for(user_id)
        await callback.message.answer(link, disable_web_page_preview=True)
    except Exception as e:
        log.error(f"WEB callback error: {e}")
    finally:
        await callback.answer()


# ──── /start ────
@router.message(CommandStart())
async def cmd_start(message: Message):
    user_id = message.from_user.id

    # Owner — стандартное приветствие
    if user_id in USER_ROLES:
        role = USER_ROLES[user_id]
        role_label = ROLE_LABELS.get(role, role)
        await message.answer(
            f"👋 Привет, Андрей!\n\n"
            f"Вы вошли как {role_label}\n\n"
            f"Я — CRM-ассистент Result. Отправьте текст или голосовое сообщение.\n\n"
            f"Команды:\n"
            f"  /clients — мои клиенты\n"
            f"  /status — сводка на сегодня\n"
            f"  /staff — сотрудники\n"
            f"  /reset — сбросить контекст\n"
            f"  /reminders — проверить напоминания\n"
            f"  /dashboard — статистика\n"
            f"  /draft — написать сообщение клиенту/партнёру\n"
            f"  /help — справка",
            reply_markup=_dashboard_kb(),
        )
        return

    # Уже зарегистрированный сотрудник
    import db as _db
    user = _db.get_user(user_id)
    if user:
        role_label = ROLE_LABELS.get(user["role"], user["role"])
        await message.answer(
            f"👋 С возвращением, {user['first_name']}!\n\n"
            f"Вы вошли как {role_label} — {user['last_name']} {user['first_name']}\n\n"
            f"Отправьте текст или голосовое — я готов к работе.",
            reply_markup=_dashboard_kb(),
        )
        return

    # Новый пользователь — приветствие + регистрация
    _pending_registration.add(user_id)
    await message.answer(
        "👋 <b>Привет! Это бот компании Result.</b>\n\n"
        "Здесь ты можешь:\n"
        "— Заносить клиентов и вести по ним работу\n"
        "— Ставить активности и планировать будущие действия\n"
        "— Заносить сделки и смотреть статистику\n"
        "— Присылать скрины переписок с клиентами — я распознаю текст и занесу данные\n"
        "— Пересылать контакты из телефонной книги — сразу добавлю в CRM\n\n"
        "Не бойся спрашивать и менять данные голосом — я очень умный и могу ответить на любые вопросы 🎙\n\n"
        "Для начала представься — скажи или напиши свою <b>фамилию, имя и телефон</b>.",
        parse_mode=ParseMode.HTML,
    )


# ──── /help ────
@router.message(Command("help"))
async def cmd_help(message: Message):
    if not is_allowed(message.from_user.id):
        return

    await message.answer(
        "📋 *Как пользоваться ботом:*\n\n"
        "*Новый лид (текст):*\n"
        "Просто напиши: _Новый лид от Карима, Ахмед Аль-Мансур, хочет виллу 5M$, тел +971501234567_\n\n"
        "*Новый лид (голос):*\n"
        "Запиши голосовое — бот распознает и создаст карточку\n\n"
        "*Вопросы по базе:*\n"
        "_Покажи всех клиентов Ирины_ — список клиентов\n"
        "_Статус по Ахмеду_ — карточка клиента\n"
        "_Сколько лидов за эту неделю_ — статистика\n\n"
        "*Написать сообщение:*\n"
        "/draft — надиктуй или напиши что нужно отправить и кому\n\n"
        "*Прочее:*\n"
        "/clients — мои клиенты\n"
        "/status — сводка на сегодня\n"
        "/reset — сбросить историю разговора\n"
        "/reminders — активные напоминания\n"
        "/dashboard — дашборд",
        parse_mode=ParseMode.MARKDOWN,
    )


# ──── /reset ────
@router.message(Command("reset"))
async def cmd_reset(message: Message):
    if not is_allowed(message.from_user.id):
        return

    user_id = message.from_user.id
    if user_id in _agent_sessions:
        _agent_sessions[user_id].reset()
    await message.answer("✅ Контекст разговора сброшен. Начинаем с чистого листа.")


# ──── /reminders ────
@router.message(Command("reminders"))
async def cmd_reminders(message: Message):
    if not is_allowed(message.from_user.id):
        return

    await message.chat.do(ChatAction.TYPING)

    user_id = message.from_user.id
    agent = get_agent(user_id)
    reminders = agent.process_reminders()

    if reminders:
        text = f"⏰ *Активные напоминания ({len(reminders)}):*\n\n"
        text += "\n".join(f"• {r}" for r in reminders)
    else:
        text = "✅ Нет активных напоминаний."

    await message.answer(text, parse_mode=ParseMode.MARKDOWN)


# ──── /status ────
@router.message(Command("status"))
async def cmd_status(message: Message):
    """Быстрая сводка: напоминания на сегодня + клиенты без контакта."""
    if not is_registered(message.from_user.id):
        return

    await message.chat.do(ChatAction.TYPING)

    import db as _db
    from datetime import datetime as _dt

    user_id = message.from_user.id
    role = get_user_role(user_id)
    user_name = get_user_display_name(user_id) or message.from_user.first_name or ""

    # 1. Напоминания на сегодня
    reminders = _db.get_due_reminders()
    today = _dt.now().strftime("%Y-%m-%d")

    # 2. Клиенты без контакта >7 дней
    no_contact = _db.get_clients_no_contact(7)

    # Фильтр по роли для менеджеров
    if role == "manager" and user_name:
        no_contact = [c for c in no_contact
                      if user_name.lower() in (c.get("manager_name") or "").lower()]

    text_parts = [f"📊 <b>Сводка на сегодня</b> — {user_name}\n"]

    if reminders:
        text_parts.append(f"⏰ <b>Напоминания ({len(reminders)}):</b>")
        for r in reminders[:5]:
            # Подтягиваем имя клиента
            entity_name = ""
            if r.get("entity_type") == "client" and r.get("entity_id"):
                client = _db.get_client(r["entity_id"])
                if client:
                    entity_name = client.get("full_name", "")
            elif r.get("entity_type") == "partner" and r.get("entity_id"):
                partner = _db.get_partner(r["entity_id"])
                if partner:
                    entity_name = partner.get("full_name", "")

            activity = r.get("activity_type") or "задача"
            line = f"  • <b>{activity}</b>"
            if entity_name:
                line += f" — {entity_name}"
            line += f": {r['message']}"
            text_parts.append(line)
        if len(reminders) > 5:
            text_parts.append(f"  ... и ещё {len(reminders) - 5}")
    else:
        text_parts.append("✅ Нет активных напоминаний")

    text_parts.append("")

    if no_contact:
        text_parts.append(f"⚠️ <b>Без контакта >7 дней ({len(no_contact)}):</b>")
        for c in no_contact[:5]:
            text_parts.append(f"  • {c['full_name']} — {c.get('initial_request', '?')}")
        if len(no_contact) > 5:
            text_parts.append(f"  ... и ещё {len(no_contact) - 5}")
    else:
        text_parts.append("✅ Все клиенты на связи")

    await message.answer("\n".join(text_parts), parse_mode=ParseMode.HTML)


# ──── /staff ────
@router.message(Command("staff"))
async def cmd_staff(message: Message):
    """Показать зарегистрированных сотрудников — только для owner."""
    user_id = message.from_user.id
    if user_id not in USER_ROLES:
        await message.answer("Эта команда доступна только владельцу.")
        return

    import db as _db
    users = _db.get_all_users()
    if not users:
        await message.answer("Пока нет зарегистрированных сотрудников.")
        return

    lines = [f"<b>👥 Зарегистрированные сотрудники ({len(users)}):</b>\n"]
    for i, u in enumerate(users, 1):
        role_icon = "👑" if u["role"] == "owner" else "👤"
        # Считаем клиентов сотрудника
        clients = _db.get_clients_by_manager(u["first_name"])
        client_count = len(clients)
        lines.append(
            f"{i}. {role_icon} <b>{u['last_name']} {u['first_name']}</b>\n"
            f"   📱 {u['phone']}\n"
            f"   🆔 tg: {u['telegram_id']}\n"
            f"   👥 Клиентов: {client_count}\n"
            f"   📅 Рег: {u['registered_at'][:10]}"
        )

    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


# ──── /clients ────
@router.message(Command("clients"))
async def cmd_clients(message: Message):
    if not is_allowed(message.from_user.id):
        return

    await message.chat.do(ChatAction.TYPING)

    import db as _db

    user_id = message.from_user.id
    role = get_user_role(user_id)
    effective_name = _get_effective_name(user_id, message.from_user.first_name or "")

    try:
        # Для owner — все клиенты, для менеджера — только свои
        if role == "owner":
            clients = _db.get_all_clients()
        else:
            clients = _db.get_clients_by_manager(effective_name)

        if not clients:
            await message.answer("У тебя пока нет привязанных клиентов.")
            return

        # Группируем по статусу
        by_status = {}
        for c in clients:
            st = c.get("status", "—")
            by_status.setdefault(st, []).append(c)

        STATUS_EMOJI = {"Новый": "🆕", "В работе": "🔄", "Закрыт": "✅", "Заморожен": "❄️"}
        lines = [f"👥 <b>Клиенты ({len(clients)})</b>\n"]

        for st, group in by_status.items():
            emoji = STATUS_EMOJI.get(st, "📋")
            lines.append(f"\n{emoji} <b>{st}</b> — {len(group)}")
            for c in group[:50]:  # макс 50 на группу
                name = c.get("full_name") or "Без имени"
                phone = c.get("phone") or ""
                mgr = c.get("manager_name") or ""
                line = f"  • {name}"
                if phone:
                    line += f" ({phone})"
                if role == "owner" and mgr:
                    line += f" · {mgr}"
                lines.append(line)
            if len(group) > 50:
                lines.append(f"  ... и ещё {len(group) - 50}")

        text = "\n".join(lines)
        # Telegram limit 4096 chars
        if len(text) > 4000:
            text = text[:3997] + "..."
        await message.answer(text, parse_mode="HTML")

    except Exception as e:
        log.error(f"Ошибка /clients: {e}", exc_info=True)
        await message.answer("Не удалось загрузить список 🙈 Попробуй ещё раз.")


# ──── /dashboard ────
@router.message(Command("dashboard"))
async def cmd_dashboard(message: Message):
    if not is_allowed(message.from_user.id):
        return

    user_id = message.from_user.id
    user_name = message.from_user.first_name or ""
    role = get_user_role(user_id)

    # Краткая сводка через агента
    agent = get_agent(user_id, user_name)
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(_typing_loop(message, stop_typing))
    try:
        loop = asyncio.get_running_loop()
        reply = await loop.run_in_executor(
            None, agent.chat, "Покажи дашборд — краткую сводку по всем ключевым показателям", role
        )
    finally:
        stop_typing.set()
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass
    await message.answer(reply)


# ──── /draft ────
@router.message(Command("draft"))
async def cmd_draft(message: Message):
    if not is_allowed(message.from_user.id):
        return

    args = message.text.replace("/draft", "").strip()
    if args:
        user_id = message.from_user.id
        user_name = message.from_user.first_name or ""
        role = get_user_role(user_id)
        agent = get_agent(user_id, user_name)
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(_typing_loop(message, stop_typing))
        try:
            loop = asyncio.get_running_loop()
            reply = await loop.run_in_executor(None, agent.draft_message, args, role)
        finally:
            stop_typing.set()
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass
        await message.answer(reply)
    else:
        await message.answer(
            "✍️ Напиши или надиктуй что нужно отправить.\n\n"
            "Например:\n"
            "_/draft follow-up Ахмеду по вилле в Palm Jumeirah_\n"
            "или запиши голосовое после этой команды.",
            parse_mode=ParseMode.MARKDOWN,
        )


# ──── ГОЛОСОВЫЕ СООБЩЕНИЯ ────
@router.message(F.voice)
async def handle_voice(message: Message, bot: Bot):
    user_id = message.from_user.id

    # В процессе регистрации — принимаем голос (ВАЖНО: проверяем ДО is_registered!)
    if user_id in _pending_registration:
        try:
            reg_text = await transcribe_voice(bot, message.voice)
            await message.answer(f"🎤 Распознано: _{reg_text}_", parse_mode=ParseMode.MARKDOWN)
            await _handle_registration(message, reg_text)
        except Exception:
            await message.answer("Не удалось распознать голос 😊 Напиши фамилию, имя и телефон текстом.")
        return

    # Незарегистрированный — приветствие + сразу пробуем распознать голос
    if not is_registered(user_id):
        _pending_registration.add(user_id)
        try:
            reg_text = await transcribe_voice(bot, message.voice)
            await message.answer(
                f"👋 <b>Привет! Это бот компании Result.</b>\n\n"
                f"🎤 Распознано: {reg_text}",
                parse_mode=ParseMode.HTML,
            )
            await _handle_registration(message, reg_text)
        except Exception:
            await message.answer(
                "👋 <b>Привет! Это бот компании Result.</b>\n\n"
                "Не удалось распознать голос 😊\n"
                "Напиши текстом свою <b>фамилию, имя и телефон</b>.",
                parse_mode=ParseMode.HTML,
            )
        return

    await message.chat.do(ChatAction.TYPING)

    # Транскрибируем голос
    try:
        text = await transcribe_voice(bot, message.voice)
    except RuntimeError as e:
        await message.answer(f"⚠️ Не удалось распознать голос: {e}")
        return
    except Exception as e:
        log.error(f"Ошибка транскрипции: {e}")
        await message.answer("⚠️ Ошибка распознавания голоса. Попробуйте ещё раз.")
        return

    if not text:
        await message.answer("⚠️ Не удалось распознать речь. Попробуйте говорить чётче.")
        return

    # Логируем голосовое
    _log_interaction(user_id, "", get_user_role(user_id), "VOICE", f"transcribed: {text}")

    # Показываем что распознали
    await message.answer(f"🎤 *Распознано:* _{text}_", parse_mode=ParseMode.MARKDOWN)

    # Быстрый ответ — если просят ссылку на дашборд голосом
    if _is_dashboard_request(text):
        await _send_dashboard_link(message)
        return

    # Передаём в агента
    await _process_message(message, text)


# ──── ФОТО И ДОКУМЕНТЫ (отдельный vision-агент через Groq) ────
async def _extract_text_from_image(bot: Bot, file_id: str) -> str:
    """Скачать фото/документ из Telegram и распознать содержимое через Groq Vision."""
    import base64 as _b64
    file = await bot.get_file(file_id)
    with tempfile.TemporaryDirectory() as tmpdir:
        img_path = Path(tmpdir) / "image.jpg"
        await bot.download_file(file.file_path, destination=str(img_path))
        with open(img_path, "rb") as f:
            img_b64 = _b64.b64encode(f.read()).decode()

    if not groq_client:
        raise RuntimeError("GROQ_API_KEY не задан")

    response = groq_client.chat.completions.create(
        model="meta-llama/llama-4-scout-17b-16e-instruct",
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": (
                    "Извлеки ВСЮ текстовую информацию с этого изображения. "
                    "Если это визитка или контакт — выдели: Имя/Фамилия, Телефон, Email, Компания, Должность. "
                    "Если это документ — извлеки ключевые данные. "
                    "Если это скриншот переписки — извлеки контактную информацию. "
                    "Ответ на русском, кратко и структурировано."
                )},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
            ],
        }],
        max_tokens=1024,
    )
    return response.choices[0].message.content or ""


@router.message(F.photo)
async def handle_photo(message: Message, bot: Bot):
    """Обработка фотографий — распознаём содержимое и передаём агенту."""
    user_id = message.from_user.id
    if not is_allowed(user_id):
        return
    if not is_registered(user_id):
        await message.answer(
            "👋 Сначала представься — напиши свою <b>фамилию, имя и телефон</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.chat.do(ChatAction.TYPING)

    try:
        # Берём фото максимального размера
        photo = message.photo[-1]
        extracted = await _extract_text_from_image(bot, photo.file_id)

        if not extracted or len(extracted.strip()) < 5:
            await message.answer("Не удалось распознать содержимое фото 😊 Попробуй отправить чётче.")
            return

        # Показываем что распознали
        preview = extracted[:300] + ("..." if len(extracted) > 300 else "")
        await message.answer(f"📷 <b>Распознано с фото:</b>\n{preview}", parse_mode=ParseMode.HTML)

        # Формируем промпт для CRM-агента
        caption = message.caption or ""
        prompt = (
            f"Пользователь прислал фото. Распознанное содержимое:\n{extracted}\n\n"
            f"{f'Подпись: {caption}' if caption else ''}"
            f"Определи что это (визитка, скриншот, документ) и предложи действие: "
            f"создать клиента/партнёра, добавить заметку и т.д. "
            f"Если есть контактные данные — предложи занести в CRM."
        )
        await _process_message(message, prompt)

    except Exception as e:
        log.error(f"Ошибка обработки фото: {e}", exc_info=True)
        await message.answer("Не удалось обработать фото 🙈 Попробуй ещё раз.")


@router.message(F.document)
async def handle_document(message: Message, bot: Bot):
    """Обработка документов — фото-форматы распознаём через vision."""
    user_id = message.from_user.id
    if not is_allowed(user_id):
        return
    if not is_registered(user_id):
        await message.answer(
            "👋 Сначала представься — напиши свою <b>фамилию, имя и телефон</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    doc = message.document
    mime = (doc.mime_type or "").lower()
    fname = doc.file_name or "file"

    # Поддерживаем картинки и PDF
    if mime.startswith("image/"):
        await message.chat.do(ChatAction.TYPING)
        try:
            extracted = await _extract_text_from_image(bot, doc.file_id)
            if not extracted or len(extracted.strip()) < 5:
                await message.answer("Не удалось распознать содержимое файла 😊")
                return

            preview = extracted[:300] + ("..." if len(extracted) > 300 else "")
            await message.answer(f"📎 <b>Распознано из {fname}:</b>\n{preview}", parse_mode=ParseMode.HTML)

            caption = message.caption or ""
            prompt = (
                f"Пользователь прислал файл '{fname}'. Распознанное содержимое:\n{extracted}\n\n"
                f"{f'Подпись: {caption}' if caption else ''}"
                f"Определи что это и предложи действие в CRM."
            )
            await _process_message(message, prompt)
        except Exception as e:
            log.error(f"Ошибка обработки документа: {e}", exc_info=True)
            await message.answer("Не удалось обработать файл 🙈")
    else:
        await message.answer(
            f"📎 Получил файл <b>{fname}</b>.\n"
            f"Пока я умею распознавать фото и изображения. "
            f"Отправь фото напрямую или опиши содержимое текстом.",
            parse_mode=ParseMode.HTML,
        )


# ──── КОНТАКТЫ (когда пользователь делится контактом из телефонной книги) ────
@router.message(F.contact)
async def handle_contact(message: Message):
    """Обработка пересланного контакта — предлагаем занести в CRM."""
    user_id = message.from_user.id
    if not is_allowed(user_id):
        return
    if not is_registered(user_id):
        await message.answer(
            "👋 Сначала представься — напиши свою <b>фамилию, имя и телефон</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    contact = message.contact
    first_name = contact.first_name or ""
    last_name = contact.last_name or ""
    phone = contact.phone_number or ""
    vcard = contact.vcard or ""

    full_name = f"{last_name} {first_name}".strip()
    if not full_name:
        full_name = "Без имени"

    # Извлекаем email и компанию из vCard если есть
    email = ""
    company = ""
    if vcard:
        import re
        email_match = re.search(r'EMAIL[^:]*:(.+)', vcard)
        if email_match:
            email = email_match.group(1).strip()
        org_match = re.search(r'ORG[^:]*:(.+)', vcard)
        if org_match:
            company = org_match.group(1).strip().rstrip(';')

    # Формируем промпт для CRM-агента
    info_parts = [f"Имя: {full_name}"]
    if phone:
        info_parts.append(f"Телефон: {phone}")
    if email:
        info_parts.append(f"Email: {email}")
    if company:
        info_parts.append(f"Компания: {company}")

    info_text = "\n".join(info_parts)

    await message.answer(
        f"👤 <b>Контакт получен:</b>\n{info_text}\n\n"
        f"Ищу в базе...",
        parse_mode=ParseMode.HTML,
    )

    prompt = (
        f"Пользователь прислал контакт из телефонной книги:\n{info_text}\n\n"
        f"1) Сначала поищи этого человека в базе (find_client по имени '{full_name}', потом find_partner).\n"
        f"2) Если найден — покажи карточку.\n"
        f"3) Если НЕ найден — предложи создать клиента или партнёра. "
        f"Спроси: 'Это клиент или партнёр? Какой запрос/откуда знаете?'"
    )
    await _process_message(message, prompt)


# ──── ТЕКСТОВЫЕ СООБЩЕНИЯ ────
@router.message(F.text)
async def handle_text(message: Message):
    user_id = message.from_user.id

    # Игнорируем команды (уже обработаны выше)
    if message.text.startswith("/"):
        return

    # Пользователь в процессе регистрации
    if user_id in _pending_registration:
        await _handle_registration(message)
        return

    # Незарегистрированный пользователь написал без /start
    if not is_registered(user_id):
        _pending_registration.add(user_id)
        await message.answer(
            "👋 <b>Привет! Это бот компании Result.</b>\n\n"
            "Здесь ты можешь:\n"
            "— Заносить клиентов и вести по ним работу\n"
            "— Ставить активности и планировать будущие действия\n"
            "— Заносить сделки и смотреть статистику\n"
            "— И многое другое\n\n"
            "Не бойся спрашивать и менять данные голосом — я очень умный и могу ответить на любые вопросы 🎙\n\n"
            "Для начала представься — скажи или напиши свою <b>фамилию, имя и телефон</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    # Быстрый ответ — если просят ссылку на дашборд
    if _is_dashboard_request(message.text):
        await _send_dashboard_link(message)
        return

    await _process_message(message, message.text)


async def _handle_registration(message: Message, text: str = None):
    """Обработать ответ пользователя при регистрации (текст или расшифровка голоса)."""
    import re
    user_id = message.from_user.id
    text = (text or message.text or "").strip()

    # Логируем сырой текст регистрации — для диагностики
    _log_interaction(user_id, "", "new", "REG_RAW", text)

    # ─── ШАГ 1: Извлекаем телефон ───
    # Сначала ищем телефон в цифровом формате: +971..., 0501234567 и т.д.
    phone_patterns = [
        r'\+?\d[\d\s\-\(\)]{8,}',  # стандартный формат с цифрами
    ]
    phone = "не указан"
    phone_match = None
    for pattern in phone_patterns:
        phone_match = re.search(pattern, text)
        if phone_match:
            raw_phone = phone_match.group(0).strip()
            # Убираем пробелы/скобки из номера
            cleaned_phone = re.sub(r'[\s\-\(\)]', '', raw_phone)
            # Телефон должен быть >= 7 цифр
            if len(re.sub(r'\D', '', cleaned_phone)) >= 7:
                phone = cleaned_phone
                break
            else:
                phone_match = None  # слишком короткий — это не телефон

    # ─── ШАГ 2: Убираем телефон из текста, разбираем имя/фамилию ───
    if phone_match:
        name_text = text[:phone_match.start()] + text[phone_match.end():]
    else:
        name_text = text

    # Убираем слова-предлоги и мусор от голосовой транскрипции
    name_text = re.sub(r'\b(телефон|номер|плюс|мой|меня зовут|это|я)\b', '', name_text, flags=re.IGNORECASE)
    name_text = re.sub(r'[,;.!?]+', ' ', name_text)  # заменяем пунктуацию пробелами
    name_text = re.sub(r'\s+', ' ', name_text).strip()

    # Разбиваем по пробелу
    parts = [p.strip() for p in name_text.split() if p.strip()]

    # Фильтруем: оставляем только слова из букв (убираем случайные цифры/символы)
    name_parts = [p for p in parts if re.match(r'^[а-яА-ЯёЁa-zA-Z\-]+$', p)]

    if len(name_parts) < 2:
        _log_interaction(user_id, "", "new", "REG_FAIL",
                         f"Не удалось разобрать: '{text}' → parts={name_parts}")
        await message.answer(
            "Не совсем понял 😊 Попробуй ещё раз — скажи или напиши:\n"
            "<b>Фамилия Имя</b> и телефон\n\n"
            "Например: <b>Иванова Мария +971501234567</b>",
            parse_mode=ParseMode.HTML,
        )
        return

    last_name  = name_parts[0].capitalize()
    first_name = name_parts[1].capitalize()

    # Валидация: имя и фамилия не должны быть цифрами или телефоном
    if re.match(r'^[\d\+]', first_name) or re.match(r'^[\d\+]', last_name):
        _log_interaction(user_id, "", "new", "REG_FAIL",
                         f"Цифра в имени: last='{last_name}', first='{first_name}', raw='{text}'")
        await message.answer(
            "Похоже, имя и телефон перемешались 😊\n"
            "Напиши ещё раз так: <b>Фамилия Имя Телефон</b>\n\n"
            "Например: <b>Иванова Мария +971501234567</b>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Сохраняем в БД
    import db as _db
    _db.register_user(
        telegram_id=user_id,
        last_name=last_name,
        first_name=first_name,
        phone=phone,
        role="manager",
    )
    _pending_registration.discard(user_id)

    _log_interaction(user_id, f"{last_name} {first_name}", "manager", "REG_OK",
                     f"last={last_name}, first={first_name}, phone={phone}")
    log.info(f"Новый сотрудник зарегистрирован: {last_name} {first_name} (id={user_id}, phone={phone})")

    await message.answer(
        f"✅ Отлично, {first_name}! Добро пожаловать в команду Result 🎉\n\n"
        f"Ты зарегистрирован(а) как <b>👤 Relationship Manager</b>.\n"
        f"Имя: {last_name} {first_name}\n"
        f"Телефон: {phone}\n\n"
        f"Если данные неверные — напиши /start и зарегистрируйся заново.\n\n"
        f"Теперь ты можешь:\n"
        f"• Вносить клиентов голосом или текстом\n"
        f"• Ставить напоминания и вести работу по ним\n"
        f"• Задавать вопросы по базе\n\n"
        f"Просто напиши или надиктуй — я помогу 🎙",
        parse_mode=ParseMode.HTML,
    )


# ──── ОБЩАЯ ЛОГИКА ОБРАБОТКИ ─────────────────────────────────────────────────

async def _typing_loop(message: Message, stop_event: asyncio.Event):
    """
    Непрерывно отправляет индикатор набора текста пока агент думает.
    Telegram гасит индикатор через ~5 сек — обновляем каждые 4 сек.
    Через 8 секунд показываем пользователю что идёт обработка.
    """
    elapsed = 0
    progress_sent = False
    while not stop_event.is_set():
        try:
            await message.chat.do(ChatAction.TYPING)
        except Exception:
            pass
        # Ждём 4 секунды или пока не придёт сигнал остановки
        try:
            await asyncio.wait_for(asyncio.shield(stop_event.wait()), timeout=4)
        except asyncio.TimeoutError:
            pass
        elapsed += 4
        # Через 8 сек — прогресс-сообщение (одно раз)
        if elapsed >= 8 and not progress_sent and not stop_event.is_set():
            progress_sent = True
            try:
                await message.answer("🔄 Обрабатываю, секунду...")
            except Exception:
                pass


async def _process_message(message: Message, text: str):
    """
    Передать сообщение Telegram-агенту и отправить ответ.
    Per-user lock гарантирует что для одного пользователя обрабатывается
    только один запрос за раз. Быстрые сообщения объединяются (дебаунсинг).
    """
    user_id = message.from_user.id
    user_name = message.from_user.first_name or ""
    role = get_user_role(user_id)

    # Пользователь написал — отменяем таймер неактивности
    _cancel_nudge(user_id)

    lock = _get_user_lock(user_id)

    # Если lock уже занят — этот пользователь уже обрабатывается.
    # Складываем сообщение в очередь и выходим. Текущий обработчик подхватит.
    if lock.locked():
        if user_id not in _user_msg_queue:
            _user_msg_queue[user_id] = []
        _user_msg_queue[user_id].append(text)
        log.info(f"Сообщение в очередь uid={user_id}: {text[:80]}")
        return

    async with lock:
        # Дебаунсинг: ждём чуть-чуть чтобы собрать быстрые сообщения
        if user_id not in _user_msg_queue:
            _user_msg_queue[user_id] = []
        _user_msg_queue[user_id].append(text)
        await asyncio.sleep(_MSG_DEBOUNCE_SEC)

        # Забираем все накопленные сообщения
        queued = _user_msg_queue.pop(user_id, [])
        if not queued:
            queued = [text]

        # Объединяем в одно сообщение если несколько
        combined_text = "\n".join(queued) if len(queued) > 1 else queued[0]

        agent = get_agent(user_id, user_name)
        effective_name = agent.user_name or user_name

        # Логируем входящее сообщение
        _log_interaction(user_id, effective_name, role, "IN", combined_text)

        # Запускаем непрерывный индикатор набора текста
        stop_typing = asyncio.Event()
        typing_task = asyncio.create_task(_typing_loop(message, stop_typing))

        reply = ""
        try:
            # Запускаем агента в отдельном потоке (он синхронный)
            loop = asyncio.get_running_loop()
            reply = await loop.run_in_executor(None, agent.chat, combined_text, role)

            # Логируем ответ бота
            _log_interaction(user_id, effective_name, role, "OUT",
                             reply[:500] + ("..." if len(reply) > 500 else ""))

            # Telegram ограничивает сообщения 4096 символами
            if len(reply) > 4096:
                parts = [reply[i:i+4000] for i in range(0, len(reply), 4000)]
                total = len(parts)
                for idx, part in enumerate(parts, 1):
                    prefix = f"[{idx}/{total}] " if total > 1 else ""
                    await message.answer(f"{prefix}{part}")
            else:
                await message.answer(reply)

        except Exception as e:
            error_msg = f"{type(e).__name__}: {e}"
            log.error(f"Ошибка агента: {e}", exc_info=True)
            _log_error(user_id, effective_name, error_msg, context=combined_text[:200])
            _log_interaction(user_id, effective_name, role, "ERR", error_msg)
            await message.answer(
                "Что-то пошло не так 🙈 Попробуй ещё раз или напиши /reset"
            )
        finally:
            # Останавливаем индикатор набора
            stop_typing.set()
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass

        # Если бот задал вопрос — запускаем таймер ожидания ответа
        if reply:
            _start_nudge(message.bot, message.chat.id, user_id, reply)


# ──────────────────── ФОНОВЫЕ ЗАДАЧИ: ПУШИ И ДАЙДЖЕСТ ───────────────────────

def _get_chat_id_for_user(telegram_id: int) -> int:
    """chat_id совпадает с telegram_id для личных чатов."""
    return telegram_id


def _get_all_user_ids() -> list[int]:
    """Все активные пользователи: owner + зарегистрированные сотрудники."""
    import db as _db
    ids = list(USER_ROLES.keys())
    for u in _db.get_all_users():
        if u["telegram_id"] not in ids:
            ids.append(u["telegram_id"])
    return ids


async def _reminder_push_loop(bot: Bot):
    """
    Каждую минуту проверяет напоминания и отправляет их тому пользователю,
    чьи клиенты/партнёры стоят в напоминании.
    Личные (entity_type='personal') — отправляет всем owner-ам.

    Защита от дублей: маркируем как отправленное ПЕРЕД отправкой.
    Если отправка упала — напоминание НЕ повторится (лучше пропустить, чем спамить).
    """
    import db as _db
    ACTIVITY_LABELS = {
        "call": "📞 Звонок",
        "meeting": "🤝 Встреча",
        "email": "📧 Email",
        "task": "📋 Задача",
        "note": "📝 Заметка",
        "whatsapp": "💬 WhatsApp",
        "showing": "🏠 Показ",
        "follow_up": "🔄 Фоллоу-ап",
    }
    while True:
        try:
            reminders = _db.get_due_reminders()
            for r in reminders:
                # Сначала маркируем — чтобы при перезапуске не повторилось
                _db.mark_reminder_sent(r["id"])

                target_ids = _resolve_reminder_recipients(r, _db)

                # Формируем информативное сообщение
                activity = r.get("activity_type") or "task"
                activity_label = ACTIVITY_LABELS.get(activity, f"📋 {activity}")
                message_text = r.get("message") or "Без описания"

                # Подтягиваем имя клиента/партнёра
                entity_name = ""
                entity_type = r.get("entity_type", "")
                entity_id = r.get("entity_id", 0)
                if entity_type == "client" and entity_id:
                    client = _db.get_client(entity_id)
                    if client:
                        entity_name = client.get("full_name", "")
                elif entity_type == "partner" and entity_id:
                    partner = _db.get_partner(entity_id)
                    if partner:
                        entity_name = partner.get("full_name", "")

                # Собираем текст
                parts = [f"⏰ <b>{activity_label}</b>"]
                if entity_name:
                    parts.append(f"👤 Клиент: <b>{entity_name}</b>")
                parts.append(f"📌 {message_text}")

                text = "\n".join(parts)

                for uid in target_ids:
                    try:
                        await bot.send_message(uid, text, parse_mode=ParseMode.HTML)
                    except Exception as e:
                        log.warning(f"Не удалось отправить напоминание {uid}: {e}")
        except Exception as e:
            log.error(f"Ошибка reminder_push_loop: {e}")
        await asyncio.sleep(60)  # проверяем каждую минуту


def _resolve_reminder_recipients(reminder: dict, _db) -> list[int]:
    """
    Определить кому отправить напоминание.
    ПРАВИЛО: напоминание приходит ТОЛЬКО тому, кто его создал.
    Если создатель неизвестен (старые напоминания) — фоллбэк на менеджера клиента.
    """
    creator_id = reminder.get("created_by_user_id", 0)

    # Если известен создатель — отправляем только ему
    if creator_id and creator_id > 0:
        return [creator_id]

    # Фоллбэк для старых напоминаний без created_by_user_id
    entity_type = reminder.get("entity_type", "")
    entity_id   = reminder.get("entity_id", 0)

    if entity_type == "client" and entity_id:
        client = _db.get_client(entity_id)
        if client and client.get("manager_name"):
            manager_name = client["manager_name"].lower()
            for u in _db.get_all_users():
                first = u["first_name"].lower()
                if first and first in manager_name:
                    return [u["telegram_id"]]

    # Совсем непонятно кому — owner
    return list(USER_ROLES.keys())


async def _weekly_overdue_digest_loop(bot: Bot):
    """
    Раз в неделю (понедельник 09:00 Дубай) отправляет сотрудникам дайджест
    просроченных активностей старше 2 недель.
    """
    import db as _db
    from datetime import timezone, timedelta
    DUBAI_TZ = timezone(timedelta(hours=4))

    while True:
        try:
            now_dubai = _dt.now(DUBAI_TZ)
            # Проверяем: понедельник (0) и час = 9, минута < 2 (окно 2 мин)
            if now_dubai.weekday() == 0 and now_dubai.hour == 9 and now_dubai.minute < 2:
                log.info("📋 Запуск еженедельного дайджеста просроченных активностей")
                by_user = _db.get_old_overdue_by_user(days=14)

                for uid, reminders in by_user.items():
                    if uid <= 0:
                        continue
                    count = len(reminders)
                    lines = []
                    for r in reminders[:10]:  # макс 10 в дайджесте
                        client = r.get("client_name") or "—"
                        msg = r.get("message") or "—"
                        due = r.get("due_at", "")[:10]
                        lines.append(f"  • {client}: {msg} (срок: {due})")

                    text = (
                        f"📋 <b>Еженедельный дайджест</b>\n\n"
                        f"У тебя <b>{count}</b> просроченных активностей (старше 2 недель):\n\n"
                        + "\n".join(lines)
                    )
                    if count > 10:
                        text += f"\n\n... и ещё {count - 10}. Открой дашборд для полного списка."

                    try:
                        await bot.send_message(uid, text, parse_mode=ParseMode.HTML)
                        log.info(f"📋 Дайджест отправлен пользователю {uid}: {count} активностей")
                    except Exception as e:
                        log.warning(f"Не удалось отправить дайджест {uid}: {e}")

                # После отправки — спим 3 минуты чтобы не повторилось в этом окне
                await asyncio.sleep(180)
            else:
                await asyncio.sleep(60)
        except Exception as e:
            log.error(f"Ошибка weekly_overdue_digest: {e}")
            await asyncio.sleep(60)


# ─────────────────────────── ПРОВЕРКА КОНФИГА ────────────────────────────────

def check_config():
    errors = []
    if not TELEGRAM_TOKEN:
        errors.append("TELEGRAM_BOT_TOKEN не задан")
    if not GROQ_API_KEY:
        errors.append("GROQ_API_KEY не задан (голосовые сообщения не будут работать)")
    if not ANTHROPIC_API_KEY:
        errors.append("ANTHROPIC_API_KEY не задан")

    if "TELEGRAM_BOT_TOKEN" in errors or "ANTHROPIC_API_KEY" in errors:
        for e in errors:
            print(f"❌ {e}")
        sys.exit(1)

    for e in errors:
        print(f"⚠️  {e}")


# ─────────────────────────── ЗАПУСК ──────────────────────────────────────────

async def on_startup(bot: Bot):
    """Действия при запуске бота."""
    await bot.set_my_commands([
        BotCommand(command="start",      description="Начать работу"),
        BotCommand(command="clients",    description="Мои клиенты"),
        BotCommand(command="web",        description="Открыть Web-дашборд"),
        BotCommand(command="status",     description="Сводка на сегодня"),
        BotCommand(command="staff",      description="Сотрудники (только owner)"),
        BotCommand(command="dashboard",  description="Статистика и дашборд"),
        BotCommand(command="reminders",  description="Активные напоминания"),
        BotCommand(command="draft",      description="Написать сообщение клиенту"),
        BotCommand(command="reset",      description="Сбросить контекст разговора"),
        BotCommand(command="help",       description="Справка"),
    ])
    me = await bot.get_me()
    log.info(f"✅ Бот запущен: @{me.username}")

    # Запускаем фоновую задачу: пуш по запланированным напоминаниям
    asyncio.create_task(_reminder_push_loop(bot))
    log.info("✅ Фоновая задача запущена: пуш-напоминания")

    # Запускаем еженедельный дайджест просроченных
    asyncio.create_task(_weekly_overdue_digest_loop(bot))
    log.info("✅ Фоновая задача запущена: еженедельный дайджест")


async def main():
    check_config()

    bot = Bot(
        token=TELEGRAM_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(router)
    dp.startup.register(on_startup)

    log.info("🚀 Запускаем CRM-бот Result...")
    await dp.start_polling(bot, allowed_updates=["message"])


if __name__ == "__main__":
    asyncio.run(main())
