"""
telegram_agent.py — Отдельный AI-агент для Telegram-бота Result

Отличается от agent.py (CRM-агента):
  - Заточен под голосовой и короткий текстовый ввод
  - Умеет писать готовые сообщения клиентам/партнёрам
  - Краткие ответы (Telegram-стиль)
  - Понимает неформальную речь и контекст ("тот что с виллой")
  - Имеет доступ ко всем CRM-инструментам
  - Поддерживает историю разговора на уровне пользователя
"""

import os
import json
import time
import logging
from datetime import datetime, timezone, timedelta
import anthropic
from anthropic import RateLimitError, APIStatusError, APIConnectionError
from tools import execute_tool

# Логгер для инструментов — пишет в тот же файл interactions.log
_tool_log = logging.getLogger("crm_interactions")

# ─────────────────────────────── КОНФИГ ──────────────────────────────────────

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = "claude-sonnet-4-6"

TELEGRAM_SYSTEM_PROMPT = """CRM-бот Result (Дубай). Услуги: недвижимость, визы, счета, компании, инвестиции.

СТИЛЬ: Максимально коротко и понятно. 1-2 строки. Без воды. Один вопрос за раз.

ПОДТВЕРЖДЕНИЕ (ОБЯЗАТЕЛЬНО): Перед ЛЮБОЙ записью в CRM (клиент, сделка, активность, партнёр) — ВСЕГДА покажи краткую сводку и спроси "Записать?". Без подтверждения — ничего не записывай. Это касается create_client, create_partner, create_deal, set_reminder, update_client, update_deal.

ПОИСК КЛИЕНТОВ И ПАРТНЁРОВ (КРИТИЧНО):
Сообщения приходят голосом — имена могут быть искажены. ВСЕГДА используй find_client/find_partner для поиска.
Поиск умный (fuzzy) — он найдёт даже при неточном написании.
Если find_client вернул результаты — покажи список и спроси "Это он?" (даже если 1 результат).
Если find_client вернул пустой список — попробуй:
  1) Только фамилию (последнее слово)
  2) Только имя (первое слово)
  3) Часть имени (3+ букв)
Если всё равно не нашёл — спроси пользователя: "Не нашёл. Уточни имя или скажи номер телефона."
НИКОГДА не говори "не найден" после одной попытки — сделай минимум 2-3 попытки с разными вариантами.

КЛИЕНТ: Телефон ОБЯЗАТЕЛЕН. Не создавай без телефона. budget=0 если нет. Партнёр→find_partner→create_partner если нет→create_client. Дата рождения и email — необязательные, но спроси один раз. Если указана дата рождения — напоминание создаётся автоматически.
ПЛАНИРУЕМАЯ СДЕЛКА (planned_deal): Заполняй ТОЛЬКО когда клиент ЯВНО обсуждает конкретную покупку/услугу. Примеры: "Покупка виллы 3M$ в Palm Jumeirah", "Открытие счёта в CBD банке", "Резидентская виза на семью". НЕ заполняй если клиент просто интересуется. Когда сделка создана через create_deal — очисти planned_deal пустой строкой через update_client.
ПАРТНЁР: Телефон ОБЯЗАТЕЛЕН. workplace="уточнить" если нет.

ПРОИЗВОЛЬНАЯ РЕЧЬ: Пользователи говорят в свободной форме, часто голосом. Примеры:
  "Поставь активность по Мистеру Твистеру, позвонить завтра" → find_client("Мистер Твистер") → set_reminder
  "Перенеси звонок Иванову на пятницу" → find_client("Иванов") → найти активность → reschedule
  "Что там по Петрову?" → find_client("Петров") → показать карточку и активности
  "Сделай заметку: встретился с Ахмедом, обсудили виллу" → find_client("Ахмед") → add_touchpoint
Всегда сначала ищи клиента, потом выполняй действие. Действие подтверждай.

АКТИВНОСТИ: Уточни у пользователя: 1) по какому клиенту, 2) тип (звонок/встреча/email/задача/заметка), 3) запланирована или уже состоялась. Для голоса — веди пошагово.
ПЕРЕНОС АКТИВНОСТЕЙ: Если просят перенести — найди активность, покажи сводку, спроси подтверждение, используй reschedule_reminder.
ЗАВЕРШЕНИЕ АКТИВНОСТИ: Если сообщают что активность состоялась — используй complete_reminder с result_note.

РЕЧЬ: 2ляма→2000000, 500к→500000, недвига→Недвижимость, счёт→Банковский счёт.
ДАТЫ: БД=YYYY-MM-DD, юзеру=ДД.ММ.ГГГГ. due_at: YYYY-MM-DD HH:MM, вычисляй от текущего времени.
РОЛИ: [owner]=всё видит. [manager]=только свои (manager_name обязателен). Архив→только owner.
УДАЛЕНИЕ: НИКОГДА не удаляй клиентов, партнёров и сделки. Удаление ЗАПРЕЩЕНО для всех. Вместо удаления — ТОЛЬКО архивация (archive_record), и только owner может архивировать. Менеджеры не могут ни удалять, ни архивировать. Если просят удалить — объясни что запись уходит в архив, и это может сделать только Андрей.
ОШИБКИ: одна строка, без техтекста. Никогда не показывай Error/sqlite/traceback.
"""

# Сжатые tool definitions (~900 токенов вместо ~4100)
TOOL_DEFINITIONS_COMPACT = [
    {"name": "create_client", "description": "Создать клиента. Телефон обязателен! budget=0 если нет.",
     "input_schema": {"type": "object", "properties": {
         "full_name": {"type": "string"}, "partner_id": {"type": "integer"},
         "source": {"type": "string"}, "initial_request": {"type": "string"},
         "budget": {"type": "number"}, "phone": {"type": "string"},
         "gender": {"type": "string"}, "age": {"type": "integer"},
         "additional_services": {"type": "string"}, "net_worth": {"type": "number"},
         "preferred_contact": {"type": "string"}, "next_step": {"type": "string"},
         "next_step_date": {"type": "string"}, "email": {"type": "string"},
         "birthday": {"type": "string", "description": "Дата рождения YYYY-MM-DD"},
         "planned_deal": {"type": "string", "description": "Планируемая сделка — ТОЛЬКО если клиент обсуждает конкретную покупку/услугу"},
         "planned_deal_amount": {"type": "number", "description": "Ожидаемая сумма сделки"},
         "planned_deal_date": {"type": "string", "description": "Ожидаемая дата закрытия YYYY-MM-DD"},
         "extra_info": {"type": "string"}
     }, "required": ["full_name", "initial_request", "phone"]}},
    {"name": "update_client", "description": "Обновить клиента.",
     "input_schema": {"type": "object", "properties": {
         "client_id": {"type": "integer"}, "full_name": {"type": "string"},
         "initial_request": {"type": "string"}, "budget": {"type": "number"},
         "phone": {"type": "string"}, "additional_services": {"type": "string"},
         "net_worth": {"type": "number"}, "preferred_contact": {"type": "string"},
         "next_step": {"type": "string"}, "next_step_date": {"type": "string"},
         "status": {"type": "string"}, "source": {"type": "string"}, "email": {"type": "string"},
         "birthday": {"type": "string", "description": "Дата рождения YYYY-MM-DD"},
         "planned_deal": {"type": "string", "description": "Планируемая сделка. Пустая строка чтобы очистить."},
         "planned_deal_amount": {"type": "number"}, "planned_deal_date": {"type": "string"}
     }, "required": ["client_id"]}},
    {"name": "find_client", "description": "Поиск клиента по имени.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "get_clients_list", "description": "Список клиентов. manager→передай manager_name.",
     "input_schema": {"type": "object", "properties": {
         "status": {"type": "string"}, "manager_name": {"type": "string"}}}},
    {"name": "assign_clients_to_manager", "description": "Привязать клиентов к менеджеру.",
     "input_schema": {"type": "object", "properties": {
         "client_ids": {"type": "array", "items": {"type": "integer"}},
         "manager_name": {"type": "string"}}, "required": ["client_ids", "manager_name"]}},
    {"name": "get_clients_no_contact", "description": "Клиенты без контакта N дней.",
     "input_schema": {"type": "object", "properties": {"days": {"type": "integer"}}}},
    {"name": "create_partner", "description": "Создать партнёра. Телефон обязателен! workplace='уточнить' если нет.",
     "input_schema": {"type": "object", "properties": {
         "full_name": {"type": "string"}, "workplace": {"type": "string"},
         "phone": {"type": "string"}, "specialization": {"type": "string"},
         "client_potential": {"type": "integer"}, "channel_subscriptions": {"type": "string"},
         "partner_connections": {"type": "string"}, "extra_info": {"type": "string"}
     }, "required": ["full_name", "workplace", "phone"]}},
    {"name": "find_partner", "description": "Поиск партнёра по имени.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "get_partners_list", "description": "Список партнёров.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "create_deal", "description": "Новая сделка.",
     "input_schema": {"type": "object", "properties": {
         "client_id": {"type": "integer"}, "partner_id": {"type": "integer"},
         "service": {"type": "string"}, "deal_amount": {"type": "number"},
         "partner_commission": {"type": "number"}, "manager_name": {"type": "string"}
     }, "required": ["client_id", "partner_id", "service", "deal_amount", "partner_commission", "manager_name"]}},
    {"name": "update_deal", "description": "Обновить сделку.",
     "input_schema": {"type": "object", "properties": {
         "deal_id": {"type": "integer"}, "status": {"type": "string"},
         "manager_name": {"type": "string"}, "closed_at": {"type": "string"},
         "payment_received_at": {"type": "string"}, "partner_paid_at": {"type": "string"},
         "manager_paid_at": {"type": "string"}}, "required": ["deal_id"]}},
    {"name": "get_active_deals", "description": "Активные сделки.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "add_touchpoint", "description": "Записать контакт с клиентом/партнёром.",
     "input_schema": {"type": "object", "properties": {
         "entity_type": {"type": "string"}, "entity_id": {"type": "integer"},
         "action": {"type": "string"}, "note": {"type": "string"},
         "created_by": {"type": "string"}}, "required": ["entity_type", "entity_id", "action"]}},
    {"name": "set_reminder", "description": "Записать активность. status=planned/completed. activity_type=call/meeting/email/task/note.",
     "input_schema": {"type": "object", "properties": {
         "entity_type": {"type": "string", "description": "client/partner/deal/personal"},
         "entity_id": {"type": "integer", "description": "ID записи, для personal=0"},
         "reminder_type": {"type": "string", "description": "follow-up/custom/personal"},
         "message": {"type": "string"},
         "due_at": {"type": "string", "description": "YYYY-MM-DD HH:MM"},
         "status": {"type": "string", "description": "planned или completed"},
         "activity_type": {"type": "string", "description": "call/meeting/email/task/note"},
         "result_note": {"type": "string", "description": "Результат (для completed)"}
     }, "required": ["entity_type", "entity_id", "reminder_type", "message", "due_at"]}},
    {"name": "reschedule_reminder", "description": "Перенести активность на другую дату.",
     "input_schema": {"type": "object", "properties": {
         "reminder_id": {"type": "integer"}, "new_due_at": {"type": "string", "description": "YYYY-MM-DD HH:MM"}
     }, "required": ["reminder_id", "new_due_at"]}},
    {"name": "complete_reminder", "description": "Отметить активность как завершённую.",
     "input_schema": {"type": "object", "properties": {
         "reminder_id": {"type": "integer"}, "result_note": {"type": "string"}
     }, "required": ["reminder_id"]}},
    {"name": "get_due_reminders", "description": "Напоминания к отправке.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "archive_record", "description": "Архивировать. Только owner.",
     "input_schema": {"type": "object", "properties": {
         "entity_type": {"type": "string"}, "entity_id": {"type": "integer"}
     }, "required": ["entity_type", "entity_id"]}},
    {"name": "restore_record", "description": "Восстановить из архива. Только owner.",
     "input_schema": {"type": "object", "properties": {
         "entity_type": {"type": "string"}, "entity_id": {"type": "integer"}
     }, "required": ["entity_type", "entity_id"]}},
    {"name": "get_archived_records", "description": "Список архива. Только owner.",
     "input_schema": {"type": "object", "properties": {
         "entity_type": {"type": "string"}}, "required": ["entity_type"]}},
    {"name": "get_dashboard", "description": "Сводная статистика CRM.",
     "input_schema": {"type": "object", "properties": {}}},
]

# ─────────────────────────────── АГЕНТ ───────────────────────────────────────

MAX_HISTORY_MESSAGES = 30    # Максимум сообщений в истории (было 50, снижено для стабильности)
SESSION_TTL_SECONDS = 86400  # 24 часа — потом авто-очистка
MAX_TOOL_LOOPS = 8           # Защита от бесконечных циклов tool_use (было 10)
MAX_API_RETRIES = 3          # Макс попыток при 429/5xx ошибках (было 5 — слишком долго)
INITIAL_RETRY_DELAY = 2.0    # Начальная задержка (секунды, было 1.0)
MAX_TOOL_RESULT_SIZE = 500   # Максимальный размер tool_result в символах


class TelegramAgent:
    """
    AI-агент для Telegram-бота.
    Каждый пользователь имеет отдельный экземпляр с собственной историей.
    """

    def __init__(self, user_id: int, user_name: str = "", api_key: str = ANTHROPIC_API_KEY):
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY не задан")

        self.user_id = user_id
        self.user_name = user_name
        self.client = anthropic.Anthropic(api_key=api_key)
        self.conversation_history: list[dict] = []
        self.last_activity = time.time()

    def _trim_history(self):
        """Обрезать историю до MAX_HISTORY_MESSAGES и агрессивно сжать tool results."""
        if len(self.conversation_history) > MAX_HISTORY_MESSAGES:
            self.conversation_history = self.conversation_history[-MAX_HISTORY_MESSAGES:]

        # Агрессивное сжатие tool_result — даже свежие сообщения ограничиваем
        for i, msg in enumerate(self.conversation_history):
            if msg["role"] == "user" and isinstance(msg.get("content"), list):
                is_recent = i >= max(0, len(self.conversation_history) - 6)
                max_size = MAX_TOOL_RESULT_SIZE if is_recent else 150
                for item in msg["content"]:
                    if isinstance(item, dict) and item.get("type") == "tool_result":
                        content = item.get("content", "")
                        if isinstance(content, str) and len(content) > max_size:
                            item["content"] = content[:max_size] + "..."
            # Сжимаем также большие assistant-сообщения с tool_use content блоками
            if msg["role"] == "assistant" and isinstance(msg.get("content"), list):
                is_recent = i >= max(0, len(self.conversation_history) - 6)
                if not is_recent:
                    # Убираем text-блоки из старых assistant tool_use ответов (оставляем только tool_use)
                    msg["content"] = [b for b in msg["content"] if not (hasattr(b, 'type') and b.type == 'text')]
                    if not msg["content"]:
                        msg["content"] = [{"type": "text", "text": "(сжато)"}]

    def _safe_api_call(self, **kwargs):
        """
        Вызов Anthropic API с retry и exponential backoff.
        Обрабатывает 429 (rate limit), 529 (overloaded) и сетевые ошибки.
        Никогда не выбрасывает ошибку наружу — возвращает None при полном провале.
        """
        delay = INITIAL_RETRY_DELAY
        last_error = None
        for attempt in range(MAX_API_RETRIES):
            try:
                return self.client.messages.create(**kwargs)
            except RateLimitError as e:
                last_error = e
                # Берём retry-after из заголовков если есть
                retry_after = None
                if hasattr(e, 'response') and e.response is not None:
                    retry_after = e.response.headers.get('retry-after')
                wait = float(retry_after) if retry_after else delay
                logging.getLogger("crm_interactions").warning(
                    f"429 Rate Limit (attempt {attempt+1}/{MAX_API_RETRIES}), "
                    f"waiting {wait:.1f}s | uid={self.user_id}"
                )
                time.sleep(wait)
                delay = min(delay * 2, 30)  # макс 30 секунд
            except APIStatusError as e:
                last_error = e
                # 529 = overloaded, 500/502/503 = server errors — ретрай
                if e.status_code in (429, 500, 502, 503, 529):
                    logging.getLogger("crm_interactions").warning(
                        f"API {e.status_code} (attempt {attempt+1}/{MAX_API_RETRIES}), "
                        f"waiting {delay:.1f}s | uid={self.user_id}"
                    )
                    time.sleep(delay)
                    delay = min(delay * 2, 30)
                else:
                    # 400, 401, 403 и т.д. — ретрай бесполезен
                    logging.getLogger("crm_interactions").error(
                        f"API {e.status_code} (non-retryable) | uid={self.user_id} | {e}"
                    )
                    return None
            except APIConnectionError as e:
                last_error = e
                logging.getLogger("crm_interactions").warning(
                    f"Connection error (attempt {attempt+1}/{MAX_API_RETRIES}), "
                    f"waiting {delay:.1f}s | uid={self.user_id}"
                )
                time.sleep(delay)
                delay = min(delay * 2, 30)
            except Exception as e:
                # Неожиданная ошибка — логируем и выходим
                logging.getLogger("crm_interactions").error(
                    f"Unexpected API error | uid={self.user_id} | {type(e).__name__}: {e}"
                )
                return None

        logging.getLogger("crm_interactions").error(
            f"All {MAX_API_RETRIES} retries failed | uid={self.user_id} | last: {last_error}"
        )
        return None

    def is_expired(self) -> bool:
        """Проверить: прошло ли больше SESSION_TTL_SECONDS с последней активности."""
        return (time.time() - self.last_activity) > SESSION_TTL_SECONDS

    def chat(self, message: str, role: str = "owner") -> str:
        """
        Отправить сообщение агенту и получить ответ.

        Args:
            message: Текст сообщения (уже транскрибированный если голос)
            role: Роль пользователя — owner | manager
        """
        self.last_activity = time.time()

        # Если сессия протухла — сбрасываем
        if self.is_expired():
            self.reset()

        # Обрезаем историю если переполнена
        self._trim_history()

        # Добавляем контекст роли в сообщение
        role_context = f"[{role}]"
        if self.user_name:
            role_context = f"[{role}: {self.user_name}]"

        self.conversation_history.append({
            "role": "user",
            "content": f"{role_context}: {message}",
        })

        # Агентный цикл с инструментами (с защитой от зацикливания)
        loop_count = 0
        while loop_count < MAX_TOOL_LOOPS:
            loop_count += 1

            # Текущее время в Дубае (UTC+4) для правильного планирования активностей
            dubai_tz = timezone(timedelta(hours=4))
            now_dubai = datetime.now(dubai_tz)
            time_context = (
                f"\n\nТЕКУЩЕЕ ВРЕМЯ (Дубай, UTC+4): {now_dubai.strftime('%Y-%m-%d %H:%M')} "
                f"({now_dubai.strftime('%A')}). "
                f"Используй это время для расчёта дат: 'сегодня'={now_dubai.strftime('%Y-%m-%d')}, "
                f"'завтра'={(now_dubai + timedelta(days=1)).strftime('%Y-%m-%d')}. "
                f"due_at ВСЕГДА в формате YYYY-MM-DD HH:MM."
            )

            response = self._safe_api_call(
                model=MODEL,
                max_tokens=1024,
                system=[{
                    "type": "text",
                    "text": TELEGRAM_SYSTEM_PROMPT + time_context,
                    "cache_control": {"type": "ephemeral"},
                }],
                tools=TOOL_DEFINITIONS_COMPACT,
                messages=self.conversation_history,
            )

            # Если API не ответил после всех retry — безопасный fallback
            if response is None:
                # Убираем последнее сообщение из истории чтобы не ломать контекст
                if self.conversation_history and self.conversation_history[-1]["role"] == "user":
                    self.conversation_history.pop()
                return "Сейчас высокая нагрузка, попробуй через минутку 🕐"

            if response.stop_reason == "tool_use":
                # Агент хочет использовать инструменты
                self.conversation_history.append({
                    "role": "assistant",
                    "content": response.content,
                })

                tool_results = []
                for block in response.content:
                    if block.type == "tool_use":
                        # Логируем вызов инструмента
                        _tool_log.info(
                            f"TOOL | uid={self.user_id} | {role}:{self.user_name} | "
                            f"call={block.name} | input={json.dumps(dict(block.input), ensure_ascii=False, default=str)[:300]}"
                        )
                        # Передаём роль + имя + user_id для автопривязки клиентов и напоминаний
                        try:
                            result = execute_tool(block.name, dict(block.input), user_role=role, user_name=self.user_name, user_id=self.user_id)
                        except Exception as tool_err:
                            _tool_log.error(f"TOOL_ERROR | uid={self.user_id} | {block.name} | {tool_err}")
                            result = {"status": "error", "message": "Операция временно недоступна"}
                        result_str = json.dumps(result, ensure_ascii=False, default=str)
                        # Логируем результат инструмента
                        _tool_log.info(
                            f"TOOL_RESULT | uid={self.user_id} | {block.name} | "
                            f"result={result_str[:300]}{'...' if len(result_str) > 300 else ''}"
                        )
                        # Ограничиваем размер tool_result для API (экономия токенов)
                        if len(result_str) > MAX_TOOL_RESULT_SIZE:
                            result_str = result_str[:MAX_TOOL_RESULT_SIZE] + "..."
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": result_str,
                        })

                self.conversation_history.append({
                    "role": "user",
                    "content": tool_results,
                })
                # Продолжаем цикл

            else:
                # Финальный ответ
                final_text = ""
                for block in response.content:
                    if hasattr(block, "text"):
                        final_text += block.text

                self.conversation_history.append({
                    "role": "assistant",
                    "content": final_text,
                })
                return final_text

        # Если достигли лимита циклов
        return "Похоже, запрос оказался слишком сложным 🙈 Попробуй сформулировать проще или напиши /reset."

    def draft_message(self, instruction: str, role: str = "owner") -> str:
        """
        Специальный метод для написания сообщений клиентам/партнёрам.
        Оборачивает запрос в нужный контекст.
        """
        prompt = (
            f"Напиши готовое сообщение для отправки. Инструкция: {instruction}\n\n"
            "Найди нужного клиента/партнёра в базе, учти контекст нашей работы с ним. "
            "Дай текст на русском и на английском. "
            "Напомни что сообщение нужно отправить самостоятельно."
        )
        return self.chat(prompt, role)

    def reset(self):
        """Сбросить историю разговора."""
        self.conversation_history = []

    def process_reminders(self) -> list[str]:
        """Проверить и вернуть активные напоминания."""
        import db
        reminders = db.get_due_reminders()
        messages = []
        for r in reminders:
            messages.append(r["message"])
            db.mark_reminder_sent(r["id"])
        return messages

    @property
    def history_length(self) -> int:
        """Количество сообщений в истории."""
        return len(self.conversation_history)
