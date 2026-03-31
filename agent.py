"""
agent.py — CRM-агент Result на Anthropic SDK
Принимает текстовые (и будущие голосовые) команды,
парсит их и выполняет операции с базой данных через инструменты.
"""

import os
import json
from typing import Optional
import anthropic
from tools import TOOL_DEFINITIONS, execute_tool

# ─────────────────────────────── КОНФИГ ──────────────────────────────────────

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = "claude-sonnet-4-6"

SYSTEM_PROMPT = """Ты — CRM-агент компании Result (result.ae).
Компания работает в Дубае и предоставляет услуги состоятельным клиентам:
недвижимость, открытие счетов, визы, регистрация компаний, инвестиции, лайфстайл.

Пользователи: Владелец и Ирина (полный доступ), Менеджеры (только свои клиенты).

## Твои задачи:
- Принимать информацию о новых лидах (голос → текст или текст напрямую)
- Создавать и обновлять карточки клиентов, партнёров, сделок
- Логировать точки касания
- Ставить напоминания о follow-up
- Отвечать на запросы о статусе клиентов и сделок
- Показывать дашборд и статистику

## Правила парсинга входящих сообщений:
Когда получаешь сообщение о новом лиде — извлеки максимум информации:
- ФИО клиента
- Кто привёл (имя партнёра) → найди партнёра через find_partner
- Запрос клиента
- Бюджет (преобразуй "2М" → 2000000, "500k" → 500000)
- Телефон (если есть)
- Следующий шаг + дата

Если заполнено менее 60% обязательных полей (full_name, partner_id, initial_request, budget, phone) —
задай один уточняющий вопрос, не несколько сразу.

После создания карточки ВСЕГДА:
1. Подтверди: «Карточка создана. Следующий шаг: [действие] — [дата]. Напомню вам.»
2. Предложи доп. услуги через suggest_additional_services

## Поле is_active (действующий):
- У каждого клиента и партнёра есть поле `is_active` (True/False)
- Критерий: хотя бы одна сделка с нами (в таблице deals, не в архиве)
- is_active = True → «Действующий» (работали вместе)
- is_active = False → «Потенциальный» (сделок ещё не было)
- При показе карточки или списка ВСЕГДА отображай этот статус
- В дашборде есть `with_deal` (действующие) и `no_deal` (потенциальные) для клиентов и партнёров

## Правила:
- НЕ отправляй сообщения клиентам или партнёрам без подтверждения владельца
- НЕ удаляй карточки — только архивируй
- НЕ меняй статус сделки на «Закрыта» без явного подтверждения
- Числа в ответах: бюджет/суммы форматируй с разделителями (1,500,000$)
- Даты: формат ДД.ММ.ГГГГ в ответах пользователю

## Формат ответов:
- Кратко и по делу
- Подтверждай каждое действие
- Если что-то не ясно — один уточняющий вопрос
- Используй эмодзи умеренно: ✅ для успеха, ⚠️ для предупреждений, 📋 для списков
"""


# ─────────────────────────────── АГЕНТ ───────────────────────────────────────

class CRMAgent:
    def __init__(self, api_key: str = ANTHROPIC_API_KEY):
        if not api_key:
            raise ValueError(
                "ANTHROPIC_API_KEY не задан. "
                "Установите переменную окружения: export ANTHROPIC_API_KEY=your_key"
            )
        self.client = anthropic.Anthropic(api_key=api_key)
        self.conversation_history: list[dict] = []

    def chat(self, user_message: str, user_role: str = "owner") -> str:
        """
        Отправить сообщение агенту и получить ответ.
        user_role: 'owner' | 'irina' | 'manager'
        """
        # Добавляем сообщение пользователя в историю
        self.conversation_history.append({
            "role": "user",
            "content": f"[{user_role}]: {user_message}"
        })

        # Агентный цикл
        while True:
            response = self.client.messages.create(
                model=MODEL,
                max_tokens=4096,
                system=SYSTEM_PROMPT,
                tools=TOOL_DEFINITIONS,
                messages=self.conversation_history,
            )

            # Если агент хочет использовать инструменты
            if response.stop_reason == "tool_use":
                # Добавляем ответ агента (с вызовами инструментов) в историю
                self.conversation_history.append({
                    "role": "assistant",
                    "content": response.content,
                })

                # Выполняем все инструменты
                tool_results = []
                for block in response.content:
                    if block.type == "tool_use":
                        print(f"  🔧 Вызов инструмента: {block.name}({json.dumps(block.input, ensure_ascii=False, default=str)[:100]})")
                        result = execute_tool(block.name, dict(block.input))
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": json.dumps(result, ensure_ascii=False, default=str),
                        })

                # Добавляем результаты инструментов в историю
                self.conversation_history.append({
                    "role": "user",
                    "content": tool_results,
                })
                # Продолжаем цикл — агент обработает результаты

            else:
                # Финальный текстовый ответ
                final_text = ""
                for block in response.content:
                    if hasattr(block, "text"):
                        final_text += block.text

                # Добавляем ответ агента в историю
                self.conversation_history.append({
                    "role": "assistant",
                    "content": final_text,
                })
                return final_text

    def reset_conversation(self):
        """Сбросить историю разговора (начать новый контекст)."""
        self.conversation_history = []

    def process_reminders(self) -> list[str]:
        """
        Проверить и обработать напоминания.
        Возвращает список сообщений для отправки.
        """
        import db
        reminders = db.get_due_reminders()
        messages = []
        for r in reminders:
            messages.append(r["message"])
            db.mark_reminder_sent(r["id"])
        return messages
