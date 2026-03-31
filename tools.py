"""
tools.py — Инструменты CRM-агента для Anthropic Tool Use API
Каждая функция = один инструмент который Claude может вызвать.
"""

import json
from datetime import datetime, timedelta
from typing import Any
import db

# ─────────────── ОПРЕДЕЛЕНИЯ ИНСТРУМЕНТОВ (для Anthropic API) ────────────────

TOOL_DEFINITIONS = [
    {
        "name": "create_client",
        "description": (
            "Создать новую карточку клиента в CRM. "
            "Вызывать при поступлении нового лида. "
            "ВАЖНО: создавай сразу с имеющимися данными — не жди пока будут все поля. "
            "Для отсутствующих полей: phone='не указан', budget=0. "
            "Партнёра найди через find_partner — если не нашёл, создай через create_partner, потом используй его ID."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "full_name":          {"type": "string",  "description": "ФИО клиента"},
                "partner_id":         {"type": "integer", "description": "ID партнёра — только если клиента привёл партнёр. Если другой источник — не указывай (используй source вместо этого)."},
                "source":             {"type": "string",  "description": "Источник клиента: 'партнёр' / 'соцсети' / 'Instagram' / 'LinkedIn' / 'личный контакт' / 'сайт' / 'рекомендация' / 'мероприятие' / 'другое'. ВСЕГДА уточняй если не указан."},
                "initial_request":    {"type": "string",  "description": "Что хочет клиент — любое описание словами"},
                "budget":             {"type": "number",  "description": "Бюджет в AED (дирхамах). Если клиент называет сумму в долларах — умножь на 3.66. Если неизвестен — ставь 0"},
                "phone":              {"type": "string",  "description": "Телефон клиента — ОБЯЗАТЕЛЬНОЕ поле. Спроси если не указан."},
                "gender":             {"type": "string",  "description": "Пол: М / Ж"},
                "age":                {"type": "integer", "description": "Возраст (примерно)"},
                "additional_services":{"type": "string",  "description": "Доп. услуги которые могут быть интересны"},
                "net_worth":          {"type": "number",  "description": "Состояние (примерно, AED). Если в долларах — умножь на 3.66"},
                "preferred_contact":  {"type": "string",  "description": "WhatsApp / Telegram / звонок"},
                "next_step":          {"type": "string",  "description": "Следующий шаг"},
                "next_step_date":     {"type": "string",  "description": "Дата следующего шага (YYYY-MM-DD)"},
                "email":              {"type": "string",  "description": "Email клиента — необязательное поле. Уточни один раз если не указан, но не настаивай."},
                "birthday":           {"type": "string",  "description": "Дата рождения клиента в формате YYYY-MM-DD — необязательное поле."},
                "planned_deal":       {"type": "string",  "description": "Планируемая сделка — описание конкретной услуги которую клиент планирует купить. Заполняй ТОЛЬКО если клиент явно обсуждает конкретную сделку (напр. 'Покупка виллы в Palm Jumeirah', 'Открытие счёта в CBD', 'Виза резидента'). НЕ дублируй initial_request — это для конкретной сделки в pipeline."},
                "planned_deal_amount":{"type": "number",  "description": "Ожидаемая сумма планируемой сделки в AED (дирхамах). Если в долларах — умножь на 3.66. Только если известна конкретная сумма."},
                "planned_deal_date":  {"type": "string",  "description": "Ожидаемая дата закрытия сделки (YYYY-MM-DD). Только если обсуждались сроки."},
                "extra_info":         {"type": "string",  "description": "Любая доп. информация которая не влезает в другие поля — записывай сюда, не блокируй создание карточки"},
            },
            "required": ["full_name", "initial_request", "phone"],
        },
    },
    {
        "name": "update_client",
        "description": "Обновить данные существующего клиента по ID.",
        "input_schema": {
            "type": "object",
            "properties": {
                "client_id":          {"type": "integer", "description": "ID клиента"},
                "full_name":          {"type": "string"},
                "initial_request":    {"type": "string"},
                "budget":             {"type": "number"},
                "phone":              {"type": "string"},
                "additional_services":{"type": "string"},
                "net_worth":          {"type": "number"},
                "preferred_contact":  {"type": "string"},
                "next_step":          {"type": "string"},
                "next_step_date":     {"type": "string"},
                "status":             {"type": "string", "description": "Новый / В работе / Закрыт / Заморожен"},
                "source":             {"type": "string"},
                "email":              {"type": "string"},
                "birthday":           {"type": "string", "description": "Дата рождения (YYYY-MM-DD)"},
                "planned_deal":       {"type": "string", "description": "Планируемая сделка (конкретная услуга). Очисти пустой строкой '' когда сделка создана."},
                "planned_deal_amount":{"type": "number", "description": "Ожидаемая сумма планируемой сделки"},
                "planned_deal_date":  {"type": "string", "description": "Ожидаемая дата закрытия (YYYY-MM-DD)"},
            },
            "required": ["client_id"],
        },
    },
    {
        "name": "find_client",
        "description": "Найти клиента по части имени. Возвращает список совпадений.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Часть имени для поиска"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "get_clients_list",
        "description": (
            "Получить список активных клиентов. "
            "Для менеджеров: ОБЯЗАТЕЛЬНО передавай manager_name = имя текущего пользователя — "
            "тогда вернутся только его клиенты. "
            "Для owner: не передавай manager_name — вернутся все клиенты со столбцом ответственного."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Фильтр по статусу: Новый / В работе / Закрыт / Заморожен. Пусто = все.",
                },
                "manager_name": {
                    "type": "string",
                    "description": (
                        "Имя менеджера для фильтрации. "
                        "ОБЯЗАТЕЛЬНО для role=manager — передавай имя текущего пользователя из role_context. "
                        "Для owner — не передавай (будут все клиенты)."
                    ),
                },
            },
        },
    },
    {
        "name": "assign_clients_to_manager",
        "description": (
            "Привязать клиентов без ответственного к менеджеру. "
            "Используй когда менеджер хочет взять на себя клиентов без привязки."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "client_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Список ID клиентов для привязки",
                },
                "manager_name": {
                    "type": "string",
                    "description": "Имя менеджера",
                },
            },
            "required": ["client_ids", "manager_name"],
        },
    },
    {
        "name": "get_clients_no_contact",
        "description": "Получить клиентов без контакта более N дней (статус 'В работе').",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "Количество дней без контакта (по умолчанию 7)"},
            },
        },
    },
    {
        "name": "create_partner",
        "description": (
            "Создать карточку нового партнёра. "
            "Если партнёр упомянут в сообщении но его нет в базе — создай его АВТОМАТИЧЕСКИ. "
            "Для отсутствующих полей используй: workplace='уточнить', phone='не указан'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "full_name":            {"type": "string",  "description": "Имя партнёра"},
                "workplace":            {"type": "string",  "description": "Место работы. Если неизвестно — 'уточнить'"},
                "phone":                {"type": "string",  "description": "Телефон. Если неизвестен — 'не указан'"},
                "specialization":       {"type": "string",  "description": "Специализация"},
                "client_potential":     {"type": "integer", "description": "Потенциал клиентов"},
                "channel_subscriptions":{"type": "string",  "description": "Подписки на каналы Result"},
                "partner_connections":  {"type": "string",  "description": "Связи с другими партнёрами"},
                "extra_info":           {"type": "string",  "description": "Любая доп. информация о партнёре которая не влезает в структуру"},
            },
            "required": ["full_name", "workplace", "phone"],
        },
    },
    {
        "name": "find_partner",
        "description": "Найти партнёра по части имени.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "get_partners_list",
        "description": "Получить список партнёров с их статусами активности (Горячий/Тёплый/Спящий).",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "create_deal",
        "description": "Открыть новую сделку для клиента.",
        "input_schema": {
            "type": "object",
            "properties": {
                "client_id":          {"type": "integer", "description": "ID клиента"},
                "partner_id":         {"type": "integer", "description": "ID партнёра"},
                "service":            {"type": "string",  "description": "Недвижимость / Счёт / Виза / Компания / Инвестиции / Лайфстайл"},
                "deal_amount":        {"type": "number",  "description": "Сумма сделки в AED (дирхамах). Если в долларах — умножь на 3.66"},
                "partner_commission": {"type": "number",  "description": "Комиссия партнёра в AED (дирхамах). Если в долларах — умножь на 3.66"},
                "manager_name":       {"type": "string",  "description": "Имя ответственного менеджера"},
                "status":             {"type": "string",  "description": "Статус: 'В работе' / 'Запланирована' / 'Закрыта'. По умолчанию 'В работе'"},
            },
            "required": ["client_id", "partner_id", "service", "deal_amount", "partner_commission", "manager_name"],
        },
    },
    {
        "name": "update_deal",
        "description": "Обновить статус или детали сделки.",
        "input_schema": {
            "type": "object",
            "properties": {
                "deal_id":              {"type": "integer"},
                "status":               {"type": "string", "description": "В работе / Закрыта / Отменена"},
                "manager_name":         {"type": "string"},
                "closed_at":            {"type": "string", "description": "Дата закрытия YYYY-MM-DD"},
                "payment_received_at":  {"type": "string"},
                "partner_paid_at":      {"type": "string"},
                "manager_paid_at":      {"type": "string"},
            },
            "required": ["deal_id"],
        },
    },
    {
        "name": "get_active_deals",
        "description": "Получить все активные сделки (статус 'В работе') с именами клиентов и партнёров.",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "add_touchpoint",
        "description": "Залогировать точку касания с клиентом или партнёром.",
        "input_schema": {
            "type": "object",
            "properties": {
                "entity_type": {"type": "string", "description": "client или partner"},
                "entity_id":   {"type": "integer"},
                "action":      {"type": "string", "description": "Что произошло: звонок / встреча / WhatsApp / отправлен апдейт"},
                "note":        {"type": "string", "description": "Детали"},
                "created_by":  {"type": "string", "description": "Кто залогировал: owner / irina / agent"},
            },
            "required": ["entity_type", "entity_id", "action"],
        },
    },
    {
        "name": "set_reminder",
        "description": (
            "Записать активность (запланированную или завершённую). "
            "Для клиента: entity_type='client', entity_id=ID. "
            "Для личных: entity_type='personal', entity_id=0. "
            "status='planned' (по умолчанию) или 'completed'. "
            "activity_type: call/meeting/email/task/note. "
            "due_at — дата и время (YYYY-MM-DD HH:MM). Вычисляй сам."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "entity_type":    {"type": "string", "description": "client / partner / deal / personal"},
                "entity_id":      {"type": "integer", "description": "ID записи. Для personal → 0"},
                "reminder_type":  {"type": "string", "description": "follow-up / biweekly / incomplete_card / custom / personal"},
                "message":        {"type": "string", "description": "Описание активности"},
                "due_at":         {"type": "string", "description": "Дата/время (YYYY-MM-DD HH:MM). Для planned=когда запланировано, для completed=когда произошло"},
                "status":         {"type": "string", "description": "planned (запланирована) или completed (завершена). По умолчанию planned"},
                "activity_type":  {"type": "string", "description": "call / meeting / email / task / note. По умолчанию task"},
                "result_note":    {"type": "string", "description": "Результат активности (только для completed)"},
            },
            "required": ["entity_type", "entity_id", "reminder_type", "message", "due_at"],
        },
    },
    {
        "name": "reschedule_reminder",
        "description": "Перенести запланированную активность на другую дату.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reminder_id": {"type": "integer", "description": "ID активности"},
                "new_due_at":  {"type": "string", "description": "Новая дата/время (YYYY-MM-DD HH:MM)"},
            },
            "required": ["reminder_id", "new_due_at"],
        },
    },
    {
        "name": "complete_reminder",
        "description": "Отметить активность как завершённую.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reminder_id": {"type": "integer", "description": "ID активности"},
                "result_note": {"type": "string", "description": "Результат/итог активности"},
            },
            "required": ["reminder_id"],
        },
    },
    {
        "name": "get_due_reminders",
        "description": "Получить все напоминания которые нужно отправить прямо сейчас.",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "archive_record",
        "description": (
            "Архивировать запись (мягкое удаление). ТОЛЬКО для master. "
            "Запись скрывается из обычных списков но НИКОГДА не удаляется физически из БД. "
            "Менеджеры не могут архивировать — только master."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "entity_type": {"type": "string", "description": "client / partner / deal"},
                "entity_id":   {"type": "integer", "description": "ID записи"},
            },
            "required": ["entity_type", "entity_id"],
        },
    },
    {
        "name": "restore_record",
        "description": (
            "Восстановить архивную запись. ТОЛЬКО для master. "
            "Запись снова становится видимой для всех пользователей."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "entity_type": {"type": "string", "description": "client / partner / deal"},
                "entity_id":   {"type": "integer", "description": "ID записи"},
            },
            "required": ["entity_type", "entity_id"],
        },
    },
    {
        "name": "get_archived_records",
        "description": "Получить список архивных записей. ТОЛЬКО для master.",
        "input_schema": {
            "type": "object",
            "properties": {
                "entity_type": {"type": "string", "description": "client / partner / deal"},
            },
            "required": ["entity_type"],
        },
    },
    {
        "name": "get_dashboard",
        "description": "Получить сводную статистику: клиенты, сделки, партнёры, выручка.",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "suggest_additional_services",
        "description": (
            "Предложить релевантные доп. услуги на основе профиля клиента. "
            "Вызывать автоматически при создании нового лида."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "initial_request": {"type": "string", "description": "Основной запрос клиента"},
            },
            "required": ["initial_request"],
        },
    },

    # ═══════ НОВЫЕ: Расширенные сделки + Лидерборд ═══════
    {
        "name": "register_deal",
        "description": (
            "Зарегистрировать новую сделку по недвижимости. "
            "Парсит свободный текст от менеджера (WhatsApp/Telegram формат). "
            "Автоматически: находит/создаёт клиента, привязывает менеджера, "
            "считает комиссию, обновляет лидерборд. "
            "Обязательные поля для недвижимости: project_name, unit_number, "
            "unit_price ИЛИ deal_amount, client_name."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "client_name":     {"type": "string",  "description": "ФИО клиента — ищем в базе, если нет — создаём"},
                "manager_name":    {"type": "string",  "description": "Менеджер, который провёл сделку"},
                "deal_type":       {"type": "string",  "description": "Недвижимость / Банковский счёт / Переводы / Консалтинг. По умолчанию Недвижимость"},
                "sale_type":       {"type": "string",  "description": "Первичная (Sale) / Вторичная (Resale/Secondary)"},
                "project_name":    {"type": "string",  "description": "Название проекта (напр. Viewz 2 by Danube)"},
                "unit_number":     {"type": "string",  "description": "Номер юнита"},
                "developer":       {"type": "string",  "description": "Застройщик / источник комиссии"},
                "unit_price":      {"type": "number",  "description": "Цена объекта в AED"},
                "commission_pct":  {"type": "number",  "description": "Процент комиссии (напр. 0.02 = 2%)"},
                "deal_amount":     {"type": "number",  "description": "Сумма комиссии AED (если известна). Иначе = unit_price * commission_pct"},
                "gross_profit":    {"type": "number",  "description": "Валовая прибыль AED"},
                "net_profit":      {"type": "number",  "description": "Чистая прибыль AED"},
                "partner_name":    {"type": "string",  "description": "Имя партнёра который привёл клиента. Пусто = личный клиент"},
                "broker_split":    {"type": "string",  "description": "Описание распределения комиссии между брокерами"},
                "deal_date":       {"type": "string",  "description": "Дата сделки YYYY-MM-DD"},
                "status":          {"type": "string",  "description": "В работе / Закрыта"},
            },
            "required": ["client_name", "manager_name"],
        },
    },
    {
        "name": "get_leaderboard",
        "description": (
            "Таблица лидеров менеджеров — кто сколько заработал для компании. "
            "Показывает: кол-во сделок, валовую и чистую прибыль, средний чек, "
            "лучший проект, % первичка/вторичка. Можно фильтровать по году."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "year": {"type": "integer", "description": "Год для фильтра (2025, 2026). 0 = все годы"},
            },
        },
    },
    {
        "name": "get_manager_report",
        "description": (
            "Полный отчёт по одному менеджеру: общие цифры, помесячная динамика, "
            "первичка/вторичка, топ проектов."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "manager_name": {"type": "string", "description": "Имя менеджера"},
            },
            "required": ["manager_name"],
        },
    },
    {
        "name": "get_profit_report",
        "description": (
            "P&L отчёт: общий оборот, комиссии, валовая/чистая прибыль. "
            "Помесячная разбивка. Можно фильтровать по году."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "year": {"type": "integer", "description": "Год (0 = все)"},
            },
        },
    },
    {
        "name": "get_deals_list",
        "description": (
            "Получить список всех сделок с фильтрами. "
            "Для менеджеров: передавай manager_name = имя текущего пользователя."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "manager_name": {"type": "string",  "description": "Фильтр по менеджеру"},
                "deal_type":    {"type": "string",  "description": "Фильтр по типу (Недвижимость и др.)"},
                "year":         {"type": "integer", "description": "Фильтр по году"},
            },
        },
    },
]


# ────────────────── ИСПОЛНЕНИЕ ИНСТРУМЕНТОВ ───────────────────────────────────

def execute_tool(tool_name: str, tool_input: dict, user_role: str = "owner", user_name: str = "", user_id: int = 0) -> Any:
    """
    Выполнить инструмент и вернуть результат.
    user_role — роль пользователя (owner / manager).
    user_name — имя пользователя из регистрации (для автопривязки клиентов).
    user_id — telegram_id пользователя (для привязки напоминаний).
    """

    # ─── ПРОВЕРКА ПРАВ ───
    _OWNER_ONLY_TOOLS = {"archive_record", "restore_record", "get_archived_records"}
    if tool_name in _OWNER_ONLY_TOOLS and user_role != "owner":
        return {
            "success": False,
            "message": "Доступно только для Андрея.",
        }

    if tool_name == "create_client":
        # Жёсткая привязка: менеджер = автор клиента (не полагаемся на агента)
        if user_role == "manager" and user_name:
            tool_input["manager_name"] = user_name
        elif user_role == "owner" and not tool_input.get("manager_name"):
            tool_input["manager_name"] = user_name  # owner тоже привязывается если не указал другого

        # ─── Валидация partner_id: проверяем что партнёр существует ───
        partner_id = tool_input.get("partner_id")
        partner_name_hint = ""
        if partner_id:
            existing_partner = db.get_partner(partner_id)
            if not existing_partner:
                # Партнёр не найден — создаём автоматически если есть source с именем
                source = tool_input.get("source", "")
                # Пытаемся извлечь имя партнёра из source (например "партнёр" → имя неизвестно)
                return {
                    "success": False,
                    "message": f"Партнёр #{partner_id} не найден. Сначала create_partner, потом create_client.",
                    "hint": "call_create_partner_first",
                }

        # Транзакция: клиент + напоминание + touchpoint атомарно
        conn = db.get_conn()
        try:
            now = datetime.now().isoformat()
            due = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d %H:%M")

            # Создаём клиента
            cur = conn.execute(
                """INSERT INTO clients
                   (full_name, partner_id, gender, age, initial_request,
                    additional_services, budget, net_worth, phone, preferred_contact,
                    status, next_step, next_step_date, source, is_archived,
                    extra_info, manager_name, email, birthday,
                    planned_deal, planned_deal_amount, planned_deal_date,
                    created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    tool_input.get("full_name", ""),
                    partner_id or None,
                    tool_input.get("gender", ""),
                    tool_input.get("age") or None,
                    tool_input.get("initial_request", ""),
                    tool_input.get("additional_services", ""),
                    tool_input.get("budget", 0),
                    tool_input.get("net_worth") or None,
                    tool_input.get("phone", "не указан"),
                    tool_input.get("preferred_contact", ""),
                    "Новый",
                    tool_input.get("next_step", ""),
                    tool_input.get("next_step_date") or None,
                    tool_input.get("source", ""),
                    0,
                    tool_input.get("extra_info", ""),
                    tool_input.get("manager_name", ""),
                    tool_input.get("email", ""),
                    tool_input.get("birthday", ""),
                    tool_input.get("planned_deal", ""),
                    tool_input.get("planned_deal_amount", 0) or 0,
                    tool_input.get("planned_deal_date", ""),
                    now, now
                ),
            )
            client_id = cur.lastrowid

            # Напоминание follow-up — привязываем к создателю
            conn.execute(
                """INSERT INTO reminders
                   (entity_type, entity_id, reminder_type, message, due_at, sent, created_at, created_by_user_id)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("client", client_id, "follow-up",
                 f"Follow-up по клиенту: {tool_input.get('full_name', '')}",
                 due, 0, now, user_id)
            )

            # Touchpoint
            conn.execute(
                """INSERT INTO touchpoints (entity_type, entity_id, action, note, created_by, created_at)
                   VALUES (?,?,?,?,?,?)""",
                ("client", client_id, "создание карточки", "", "agent", now)
            )

            # Напоминание о дне рождения — если указана дата
            bday = tool_input.get("birthday", "")
            if bday and len(bday) >= 10:
                try:
                    from datetime import date as dt_date
                    bday_date = dt_date.fromisoformat(bday[:10])
                    today = dt_date.today()
                    # Ближайший ДР в этом или следующем году
                    next_bday = bday_date.replace(year=today.year)
                    if next_bday < today:
                        next_bday = bday_date.replace(year=today.year + 1)
                    age_next = next_bday.year - bday_date.year
                    bday_reminder_dt = f"{next_bday.isoformat()} 09:00"
                    client_name = tool_input.get("full_name", "")
                    conn.execute(
                        """INSERT INTO reminders
                           (entity_type, entity_id, reminder_type, message, due_at, sent, created_at, created_by_user_id)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        ("client", client_id, "custom",
                         f"🎂 День рождения {client_name} — {age_next} лет! Поздравить клиента.",
                         bday_reminder_dt, 0, now, user_id)
                    )
                except Exception:
                    pass

            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "message": f"Ошибка создания клиента. Попробуй ещё раз."}
        finally:
            conn.close()

        return {
            "success": True,
            "client_id": client_id,
            "message": f"Карточка клиента #{client_id} создана. Напоминание о follow-up поставлено на {due}.",
        }

    elif tool_name == "update_client":
        client_id = tool_input.pop("client_id")
        db.update_client(client_id, **tool_input)
        db.add_touchpoint("client", client_id, "обновление карточки",
                          note=str(tool_input), created_by="agent")

        # Если обновили birthday — создать напоминание о ДР
        bday = tool_input.get("birthday", "")
        if bday and len(bday) >= 10:
            try:
                from datetime import date as dt_date
                bday_date = dt_date.fromisoformat(bday[:10])
                today = dt_date.today()
                next_bday = bday_date.replace(year=today.year)
                if next_bday < today:
                    next_bday = bday_date.replace(year=today.year + 1)
                age_next = next_bday.year - bday_date.year
                bday_reminder_dt = f"{next_bday.isoformat()} 09:00"
                client = db.get_client(client_id)
                client_name = client.get("full_name", "") if client else ""
                now = datetime.now().isoformat()
                # Удаляем старые ДР-напоминания для этого клиента
                conn_upd = db.get_conn()
                try:
                    conn_upd.execute(
                        "DELETE FROM reminders WHERE entity_type='client' AND entity_id=? AND message LIKE '%День рождения%'",
                        (client_id,)
                    )
                    conn_upd.execute(
                        """INSERT INTO reminders
                           (entity_type, entity_id, reminder_type, message, due_at, sent, created_at, created_by_user_id)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        ("client", client_id, "custom",
                         f"🎂 День рождения {client_name} — {age_next} лет! Поздравить клиента.",
                         bday_reminder_dt, 0, now, user_id)
                    )
                    conn_upd.commit()
                except Exception:
                    pass
                finally:
                    conn_upd.close()
            except Exception:
                pass

        return {"success": True, "message": f"Карточка клиента #{client_id} обновлена."}

    elif tool_name == "find_client":
        results = db.find_client_by_name(tool_input["name"])
        return {"clients": results, "count": len(results)}

    elif tool_name == "get_clients_list":
        status = tool_input.get("status", "")
        manager_name = tool_input.get("manager_name", "").strip()
        # Менеджер ВСЕГДА видит только своих — жёсткая привязка по имени
        if user_role == "manager" and user_name:
            manager_name = user_name
        if manager_name:
            clients = db.get_clients_by_manager(manager_name, status)
            # Если у менеджера 0 клиентов — проверяем, есть ли клиенты без привязки
            if not clients:
                unassigned = [c for c in db.get_all_clients(status)
                              if not (c.get("manager_name") or "").strip()]
                if unassigned:
                    return {
                        "clients": [],
                        "count": 0,
                        "unassigned_count": len(unassigned),
                        "hint": (
                            f"У менеджера {manager_name} пока нет привязанных клиентов, "
                            f"но в базе есть {len(unassigned)} клиентов без ответственного. "
                            f"Скажи пользователю: 'У тебя пока нет привязанных клиентов. "
                            f"В базе есть {len(unassigned)} клиентов без ответственного — "
                            f"хочешь привязать их к себе?'"
                        ),
                    }
        else:
            clients = db.get_all_clients(status)
        return {"clients": clients, "count": len(clients)}

    elif tool_name == "assign_clients_to_manager":
        client_ids = tool_input.get("client_ids", [])
        manager_name = tool_input.get("manager_name", "")
        if not client_ids or not manager_name:
            return {"success": False, "message": "Укажи ID клиентов и имя менеджера."}
        count = db.assign_clients_to_manager(client_ids, manager_name)
        return {
            "success": True,
            "count": count,
            "message": f"✅ {count} клиентов привязано к {manager_name}.",
        }

    elif tool_name == "get_clients_no_contact":
        days = tool_input.get("days", 7)
        clients = db.get_clients_no_contact(days)
        return {"clients": clients, "count": len(clients), "days": days}

    elif tool_name == "create_partner":
        # Транзакция: партнёр + touchpoint атомарно
        conn = db.get_conn()
        try:
            now = datetime.now().isoformat()
            cur = conn.execute(
                """INSERT INTO partners
                   (full_name, workplace, specialization, phone, client_potential,
                    channel_subscriptions, partner_connections, activity_status,
                    extra_info, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    tool_input.get("full_name", ""),
                    tool_input.get("workplace", "уточнить"),
                    tool_input.get("specialization", ""),
                    tool_input.get("phone", "не указан"),
                    tool_input.get("client_potential", 0),
                    tool_input.get("channel_subscriptions", ""),
                    tool_input.get("partner_connections", ""),
                    "Тёплый",
                    tool_input.get("extra_info", ""),
                    now, now
                ),
            )
            partner_id = cur.lastrowid
            conn.execute(
                """INSERT INTO touchpoints (entity_type, entity_id, action, note, created_by, created_at)
                   VALUES (?,?,?,?,?,?)""",
                ("partner", partner_id, "создание карточки", "", "agent", now)
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            return {"success": False, "message": f"Ошибка создания партнёра. Попробуй ещё раз."}
        finally:
            conn.close()

        return {
            "success": True,
            "partner_id": partner_id,
            "message": f"Карточка партнёра #{partner_id} создана.",
        }

    elif tool_name == "find_partner":
        results = db.find_partner_by_name(tool_input["name"])
        return {"partners": results, "count": len(results)}

    elif tool_name == "get_partners_list":
        partners = db.get_all_partners()
        # Пересчитать активность
        for p in partners:
            p["activity_status"] = db.update_partner_activity(p["id"])
        return {"partners": partners, "count": len(partners)}

    elif tool_name == "create_deal":
        deal_id = db.create_deal(**tool_input)
        db.add_touchpoint("client", tool_input["client_id"],
                          f"открыта сделка #{deal_id}: {tool_input['service']}", created_by="agent")
        # Bi-weekly напоминание
        due = (datetime.now() + timedelta(days=14)).strftime("%Y-%m-%d %H:%M")
        db.create_reminder(
            "client", tool_input["client_id"], "biweekly",
            f"Bi-weekly апдейт по сделке #{deal_id} ({tool_input['service']})",
            due
        )  # reminder_type "biweekly" — допустимое значение в БД
        return {
            "success": True,
            "deal_id": deal_id,
            "message": f"Сделка #{deal_id} открыта. Bi-weekly напоминание поставлено на {due}.",
        }

    elif tool_name == "update_deal":
        deal_id = tool_input.pop("deal_id")
        db.update_deal(deal_id, **tool_input)
        deal = db.get_deal(deal_id)
        if deal:
            db.add_touchpoint("client", deal["client_id"],
                              f"обновление сделки #{deal_id}: {tool_input}", created_by="agent")
        return {"success": True, "message": f"Сделка #{deal_id} обновлена."}

    elif tool_name == "get_active_deals":
        deals = db.get_active_deals()
        return {"deals": deals, "count": len(deals)}

    elif tool_name == "add_touchpoint":
        tp_id = db.add_touchpoint(**tool_input)
        if tool_input["entity_type"] == "partner":
            db.update_partner_activity(tool_input["entity_id"])
        return {"success": True, "touchpoint_id": tp_id}

    elif tool_name == "set_reminder":
        # Валидация даты
        due_at = tool_input.get("due_at", "")
        try:
            parsed_date = None
            for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
                try:
                    parsed_date = datetime.strptime(due_at, fmt)
                    break
                except ValueError:
                    continue
            if parsed_date is None:
                return {"success": False, "message": f"Неверная дата: '{due_at}'. Формат: YYYY-MM-DD HH:MM"}
            # Нормализуем формат
            tool_input["due_at"] = parsed_date.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return {"success": False, "message": f"Неверная дата: '{due_at}'. Формат: YYYY-MM-DD HH:MM"}

        try:
            status = tool_input.get("status", "planned")
            activity_type = tool_input.get("activity_type", "task")
            result_note = tool_input.get("result_note", "")
            completed_at = ""
            if status == "completed":
                completed_at = datetime.now().isoformat()
            reminder_id = db.create_reminder(
                entity_type=tool_input.get("entity_type", ""),
                entity_id=int(tool_input.get("entity_id", 0)),
                reminder_type=tool_input.get("reminder_type", "custom"),
                message=tool_input.get("message", ""),
                due_at=tool_input["due_at"],
                created_by_user_id=user_id,
                status=status,
                activity_type=activity_type,
                completed_at=completed_at,
                result_note=result_note,
            )
            return {"success": True, "reminder_id": reminder_id}
        except Exception as e:
            import logging
            logging.getLogger("crm_interactions").error(f"set_reminder DB error: {e} | input={tool_input}")
            return {"success": False, "message": f"Не удалось записать активность. Попробуй ещё раз."}

    elif tool_name == "reschedule_reminder":
        try:
            rid = int(tool_input.get("reminder_id", 0))
            new_due = tool_input.get("new_due_at", "")
            db.reschedule_reminder(rid, new_due)
            return {"success": True, "message": f"Активность #{rid} перенесена на {new_due}"}
        except Exception as e:
            return {"success": False, "message": str(e)}

    elif tool_name == "complete_reminder":
        try:
            rid = int(tool_input.get("reminder_id", 0))
            note = tool_input.get("result_note", "")
            db.complete_reminder(rid, note)
            return {"success": True, "message": f"Активность #{rid} завершена"}
        except Exception as e:
            return {"success": False, "message": str(e)}

    elif tool_name == "get_due_reminders":
        reminders = db.get_due_reminders()
        return {"reminders": reminders, "count": len(reminders)}

    elif tool_name == "get_dashboard":
        stats = db.get_dashboard_stats()
        return stats

    elif tool_name == "archive_record":
        success = db.archive_record(
            tool_input["entity_type"],
            tool_input["entity_id"],
            archived_by=tool_input.get("archived_by", "master")
        )
        if success:
            return {"success": True, "message": f"{tool_input['entity_type'].capitalize()} #{tool_input['entity_id']} архивирован. Запись сохранена в БД."}
        return {"success": False, "message": "Неверный тип записи"}

    elif tool_name == "restore_record":
        success = db.restore_record(tool_input["entity_type"], tool_input["entity_id"])
        if success:
            return {"success": True, "message": f"{tool_input['entity_type'].capitalize()} #{tool_input['entity_id']} восстановлен."}
        return {"success": False, "message": "Неверный тип записи"}

    elif tool_name == "get_archived_records":
        records = db.get_archived_records(tool_input["entity_type"])
        return {"records": records, "count": len(records)}

    elif tool_name == "suggest_additional_services":
        request = tool_input["initial_request"].lower()
        suggestions = []
        if any(w in request for w in ["квартир", "недвижимост", "вилл", "апартамент", "жильё", "жилье"]):
            suggestions.extend(["Открытие банковского счёта", "Виза резидента"])
        if any(w in request for w in ["компани", "бизнес", "офис", "фирм"]):
            suggestions.extend(["Открытие банковского счёта", "Бухгалтерия", "Визы сотрудников"])
        if any(w in request for w in ["инвестиц", "вложени", "доходност", "портфел"]):
            suggestions.extend(["Брокерский счёт", "Доверительное управление"])
        if any(w in request for w in ["переезд", "переехат", "жить в дубай", "релокац"]):
            suggestions.extend(["Лайфстайл-сервисы", "Подбор жилья в аренду"])
        if not suggestions:
            suggestions = ["Открытие банковского счёта", "Виза резидента"]
        return {"suggestions": list(set(suggestions))}

    # ═══════════════ НОВЫЕ ИНСТРУМЕНТЫ: Сделки v2 + Лидерборд ═══════════════

    elif tool_name == "register_deal":
        client_name = tool_input["client_name"]
        manager = tool_input["manager_name"]

        # 1. Найти или создать клиента
        clients = db.find_client_by_name(client_name)
        if clients:
            client_id = clients[0]["id"]
        else:
            client_id = db.create_client(
                full_name=client_name,
                initial_request=tool_input.get("deal_type", "Недвижимость"),
                budget=tool_input.get("unit_price", 0),
                phone="не указан",
                manager_name=manager,
            )

        # 2. Найти партнёра если указан
        partner_id = None
        partner_name = tool_input.get("partner_name", "")
        if partner_name:
            partners = db.find_partner_by_name(partner_name)
            if partners:
                partner_id = partners[0]["id"]

        # 3. Создать сделку через v2
        result = db.create_deal_v2(
            client_id=client_id,
            manager_name=manager,
            deal_type=tool_input.get("deal_type", "Недвижимость"),
            sale_type=tool_input.get("sale_type", ""),
            project_name=tool_input.get("project_name", ""),
            unit_number=tool_input.get("unit_number", ""),
            developer=tool_input.get("developer", ""),
            unit_price=tool_input.get("unit_price", 0),
            commission_pct=tool_input.get("commission_pct", 0),
            deal_amount=tool_input.get("deal_amount", 0),
            gross_profit=tool_input.get("gross_profit", 0),
            net_profit=tool_input.get("net_profit", 0),
            partner_id=partner_id,
            broker_split=tool_input.get("broker_split", ""),
            status=tool_input.get("status", "В работе"),
            deal_date=tool_input.get("deal_date", ""),
        )

        result["client_name"] = client_name
        result["partner_name"] = partner_name or "личный клиент"
        result["success"] = True
        result["message"] = (
            f"Сделка #{result['deal_id']} зарегистрирована!\n"
            f"Клиент: {client_name}\n"
            f"Менеджер: {manager}\n"
            f"Проект: {result.get('project_name','')}\n"
            f"Сумма: {result.get('deal_amount',0):,.0f} AED\n"
            f"Комиссия компании: {result.get('gross_profit',0):,.0f} AED"
        )
        return result

    elif tool_name == "get_leaderboard":
        year = tool_input.get("year", 0)
        leaderboard = db.get_manager_leaderboard(year)
        return {
            "success": True,
            "year": year or "все годы",
            "leaderboard": leaderboard,
            "total_managers": len(leaderboard),
            "total_gross": sum(m["total_gross_profit"] for m in leaderboard),
            "total_net": sum(m["total_net_profit"] for m in leaderboard),
        }

    elif tool_name == "get_manager_report":
        manager = tool_input["manager_name"]
        stats = db.get_manager_stats(manager)
        return {"success": True, **stats}

    elif tool_name == "get_profit_report":
        year = tool_input.get("year", 0)
        report = db.get_profit_summary(year)
        return {"success": True, "year": year or "все годы", **report}

    elif tool_name == "get_deals_list":
        deals = db.get_all_deals(
            manager_name=tool_input.get("manager_name", ""),
            deal_type=tool_input.get("deal_type", ""),
            year=tool_input.get("year", 0),
        )
        return {
            "success": True,
            "count": len(deals),
            "deals": deals[:50],  # Лимит 50 для ответа
        }

    else:
        return {"error": f"Неизвестный инструмент: {tool_name}"}
