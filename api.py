"""
api.py — FastAPI HTTP-сервер для CRM-агента Result
n8n отправляет сюда запросы, сервер вызывает агента и возвращает ответ.

Эндпоинты:
  POST /chat          — отправить сообщение агенту (основной)
  GET  /reminders     — получить активные напоминания
  GET  /dashboard     — сводная статистика
  GET  /health        — проверка что сервер живой
"""

import os
import json
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional

# ─────────────────────────────── МОДЕЛИ ──────────────────────────────────────

class ChatRequest(BaseModel):
    message: str
    role: str = "owner"           # owner | irina | manager
    chat_id: Optional[str] = None  # Telegram chat_id (для логирования)
    session_id: Optional[str] = None  # ID сессии (для мультипользователей)

class ChatResponse(BaseModel):
    reply: str
    session_id: Optional[str] = None

class ReminderResponse(BaseModel):
    reminders: list[dict]
    count: int


# ─────────────────────────────── ПРИЛОЖЕНИЕ ──────────────────────────────────

app = FastAPI(
    title="CRM-агент Result",
    description="HTTP API для CRM-агента result.ae",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Хранилище сессий агента (по session_id)
# Ключ: session_id, Значение: CRMAgent instance
_sessions: dict = {}

def get_agent(session_id: str):
    """Получить или создать агента для сессии."""
    from agent import CRMAgent
    if session_id not in _sessions:
        _sessions[session_id] = CRMAgent()
    return _sessions[session_id]


# ─────────────────────────────── ЭНДПОИНТЫ ───────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "service": "CRM-агент Result"}


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    """
    Основной эндпоинт — отправить сообщение агенту.

    n8n вызывает этот эндпоинт когда приходит сообщение из Telegram.
    """
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Пустое сообщение")

    # Используем chat_id как session_id если не задан явно
    session_id = request.session_id or request.chat_id or "default"

    try:
        agent = get_agent(session_id)
        reply = agent.chat(request.message, request.role)
        return ChatResponse(reply=reply, session_id=session_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/chat/reset")
async def reset_chat(session_id: str = "default"):
    """Сбросить историю разговора для сессии."""
    if session_id in _sessions:
        _sessions[session_id].reset_conversation()
    return {"status": "ok", "message": f"Сессия {session_id} сброшена"}


@app.get("/reminders", response_model=ReminderResponse)
async def get_reminders():
    """
    Получить активные напоминания и отметить их как отправленные.
    n8n вызывает этот эндпоинт по расписанию (каждые 30 минут).
    """
    import db
    reminders = db.get_due_reminders()
    # Отметить как отправленные
    for r in reminders:
        db.mark_reminder_sent(r["id"])
    return ReminderResponse(reminders=reminders, count=len(reminders))


@app.get("/dashboard")
async def dashboard():
    """Получить сводную статистику CRM."""
    import db
    stats = db.get_dashboard_stats()
    return stats


@app.get("/clients/no-contact")
async def clients_no_contact(days: int = 7):
    """Клиенты без контакта более N дней."""
    import db
    clients = db.get_clients_no_contact(days)
    return {"clients": clients, "count": len(clients), "days": days}


@app.get("/partners/sleeping")
async def sleeping_partners():
    """Партнёры в статусе Спящий."""
    import db
    partners = db.get_all_partners()
    sleeping = [p for p in partners if p["activity_status"] == "Спящий"]
    return {"partners": sleeping, "count": len(sleeping)}


# ─────────────────────────────── ЗАПУСК ──────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run("api:app", host=host, port=port, reload=False)
