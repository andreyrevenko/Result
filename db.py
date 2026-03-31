"""
db.py — Слой работы с базой данных для CRM Result
База: SQLite (result_crm.db)
Таблицы: partners, clients, deals, touchpoints, reminders, commissions, users
"""

import sqlite3
import os
from datetime import datetime, date, timezone, timedelta
from typing import Optional

# Таймзона Дубая (UTC+4)
DUBAI_TZ = timezone(timedelta(hours=4))

def _now_dubai() -> datetime:
    """Текущее время в Дубае."""
    return datetime.now(DUBAI_TZ)

_DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database", "result_crm.db")
DB_PATH = os.environ.get("CRM_DB_PATH", _DEFAULT_DB)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")  # WAL — параллельное чтение, один писатель
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")  # 5 сек ожидание при блокировке
    _ensure_users_table(conn)
    _migrate(conn)
    return conn


def _ensure_users_table(conn: sqlite3.Connection):
    """Создать таблицу пользователей если её нет."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id  INTEGER PRIMARY KEY,
            last_name    TEXT NOT NULL DEFAULT '',
            first_name   TEXT NOT NULL DEFAULT '',
            phone        TEXT NOT NULL DEFAULT '',
            role         TEXT NOT NULL DEFAULT 'manager',
            registered_at TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        )
    """)
    conn.commit()


def _migrate(conn: sqlite3.Connection):
    """Автоматическая миграция БД — добавляет новые колонки если их нет."""
    existing_clients  = {r[1] for r in conn.execute("PRAGMA table_info(clients)").fetchall()}
    existing_partners = {r[1] for r in conn.execute("PRAGMA table_info(partners)").fetchall()}
    existing_deals    = {r[1] for r in conn.execute("PRAGMA table_info(deals)").fetchall()}

    migrations = [
        # extra_info — свободное поле для любой доп. информации
        ("clients",  "extra_info",   "TEXT DEFAULT ''"),
        ("partners", "extra_info",   "TEXT DEFAULT ''"),
        # is_archived + audit — мягкое удаление с отслеживанием кто и когда
        ("partners", "is_archived",  "INTEGER DEFAULT 0"),
        ("partners", "archived_at",  "TEXT DEFAULT NULL"),
        ("partners", "archived_by",  "TEXT DEFAULT NULL"),
        ("clients",  "is_archived",  "INTEGER DEFAULT 0"),
        ("clients",  "archived_at",  "TEXT DEFAULT NULL"),
        ("clients",  "archived_by",  "TEXT DEFAULT NULL"),
        ("clients",  "manager_name", "TEXT DEFAULT ''"),  # чей клиент
        ("clients",  "email",        "TEXT DEFAULT ''"),  # email (необязательное)
        ("clients",  "birthday",     "TEXT DEFAULT ''"),  # дата рождения (необязательное, формат YYYY-MM-DD)
        ("clients",  "planned_deal", "TEXT DEFAULT ''"),  # планируемая сделка (услуга, сумма, описание). Заполняется когда клиент обсуждает конкретную сделку
        ("clients",  "planned_deal_amount", "REAL DEFAULT 0"),  # ожидаемая сумма планируемой сделки
        ("clients",  "planned_deal_date",   "TEXT DEFAULT ''"),  # ожидаемая дата закрытия
        # deals — архивирование сделок
        ("deals",    "is_archived",  "INTEGER DEFAULT 0"),
        ("deals",    "archived_at",  "TEXT DEFAULT NULL"),
        ("deals",    "archived_by",  "TEXT DEFAULT NULL"),
    ]

    existing = {"clients": existing_clients, "partners": existing_partners, "deals": existing_deals}
    for table, col, typedef in migrations:
        if col not in existing[table]:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typedef}")
            conn.commit()

    # ─── Миграция reminders: добавляем новые колонки ───
    existing_reminders = {r[1] for r in conn.execute("PRAGMA table_info(reminders)").fetchall()}
    reminder_migrations = [
        ("created_by_user_id", "INTEGER DEFAULT 0"),
        ("status",            "TEXT DEFAULT 'planned'"),
        ("completed_at",      "TEXT DEFAULT NULL"),
        ("activity_type",     "TEXT DEFAULT 'task'"),
        ("result_note",       "TEXT DEFAULT ''"),
    ]
    for col, typedef in reminder_migrations:
        if col not in existing_reminders:
            try:
                conn.execute(f"ALTER TABLE reminders ADD COLUMN {col} {typedef}")
                conn.commit()
            except Exception:
                pass

    # ─── Миграция данных: [DONE] → status='completed' (только явно завершённые) ───
    try:
        conn.execute("""
            UPDATE reminders SET status='completed', completed_at=COALESCE(sent_at, created_at)
            WHERE message='[DONE]' AND (status IS NULL OR status='planned')
        """)
        # sent=1 означает только что уведомление отправлено, НЕ что активность завершена
        # Восстановим planned статус для sent=1 записей которые были ошибочно помечены
        conn.execute("""
            UPDATE reminders SET status='planned', completed_at=NULL
            WHERE sent=1 AND status='completed' AND message!='[DONE]'
            AND completed_at=sent_at
        """)
        conn.commit()
    except Exception:
        pass

    # ─── Миграция birthday из extra_info ───
    try:
        import re
        clients_with_bday = conn.execute(
            "SELECT id, full_name, extra_info FROM clients WHERE (extra_info LIKE '%рождения%' OR extra_info LIKE '%birthday%') AND (birthday IS NULL OR birthday='')"
        ).fetchall()
        for row in clients_with_bday:
            r = dict(row)
            m = re.search(r'(\d{2})\.(\d{2})\.(\d{4})', r.get('extra_info', ''))
            if m:
                d, mo, y = m.groups()
                bday = f"{y}-{mo}-{d}"
                conn.execute("UPDATE clients SET birthday=? WHERE id=?", (bday, r['id']))
        conn.commit()
    except Exception:
        pass

    # ─── Индексы для ускорения частых запросов ───
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_clients_manager ON clients(manager_name)",
        "CREATE INDEX IF NOT EXISTS idx_clients_archived ON clients(is_archived)",
        "CREATE INDEX IF NOT EXISTS idx_clients_status ON clients(status)",
        "CREATE INDEX IF NOT EXISTS idx_partners_archived ON partners(is_archived)",
        "CREATE INDEX IF NOT EXISTS idx_deals_archived ON deals(is_archived)",
        "CREATE INDEX IF NOT EXISTS idx_deals_status ON deals(status)",
        "CREATE INDEX IF NOT EXISTS idx_touchpoints_entity ON touchpoints(entity_type, entity_id)",
        "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(sent, due_at)",
        "CREATE INDEX IF NOT EXISTS idx_reminders_status ON reminders(status)",
    ]
    for idx_sql in indexes:
        try:
            conn.execute(idx_sql)
        except Exception:
            pass  # индекс уже есть или таблица ещё не создана
    conn.commit()


# ─────────────────────────────── ПАРТНЁРЫ ────────────────────────────────────

def create_partner(
    full_name: str,
    workplace: str,
    phone: str,
    specialization: str = "",
    client_potential: int = 0,
    channel_subscriptions: str = "",
    partner_connections: str = "",
    extra_info: str = "",
) -> int:
    """Создать карточку партнёра. Возвращает id."""
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO partners
               (full_name, workplace, specialization, phone, client_potential,
                channel_subscriptions, partner_connections, activity_status,
                extra_info, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (full_name, workplace, specialization, phone, client_potential,
             channel_subscriptions, partner_connections, "Тёплый", extra_info, now, now),
        )
        return cur.lastrowid


def get_partner(partner_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT p.*,
                      EXISTS (SELECT 1 FROM deals d
                              WHERE d.partner_id = p.id AND d.is_archived = 0) as is_active
               FROM partners p WHERE p.id=?""",
            (partner_id,)
        ).fetchone()
        return dict(row) if row else None


def find_partner_by_name(name: str, limit: int = 20) -> list[dict]:
    """Умный поиск партнёра: точное → по словам → fuzzy."""
    with get_conn() as conn:
        # 1) Точное вхождение
        rows = conn.execute(
            """SELECT p.*,
                      EXISTS (SELECT 1 FROM deals d
                              WHERE d.partner_id = p.id AND d.is_archived = 0) as is_active
               FROM partners p WHERE p.full_name LIKE ?
               ORDER BY p.updated_at DESC LIMIT ?""",
            (f"%{name}%", limit)
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]

        # 2) По каждому слову (OR)
        words = [w.strip() for w in name.split() if len(w.strip()) >= 2]
        if words:
            cond = " OR ".join(["p.full_name LIKE ?" for _ in words])
            params = [f"%{w}%" for w in words]
            rows = conn.execute(
                f"""SELECT p.*, EXISTS (SELECT 1 FROM deals d
                    WHERE d.partner_id = p.id AND d.is_archived = 0) as is_active
                    FROM partners p WHERE ({cond})
                    ORDER BY p.updated_at DESC LIMIT ?""",
                params + [limit]
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]

        # 3) Fuzzy
        all_rows = conn.execute(
            """SELECT p.*, EXISTS (SELECT 1 FROM deals d
                WHERE d.partner_id = p.id AND d.is_archived = 0) as is_active
                FROM partners p"""
        ).fetchall()
        name_low = name.lower()
        scored = []
        for r in all_rows:
            sc = _fuzzy_score(name_low, (r["full_name"] or "").lower())
            if sc > 0.4:
                scored.append((sc, dict(r)))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [s[1] for s in scored[:limit]]


def get_all_partners() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT p.*,
                      EXISTS (SELECT 1 FROM deals d
                              WHERE d.partner_id = p.id AND d.is_archived = 0) as is_active
               FROM partners p ORDER BY p.activity_status, p.full_name"""
        ).fetchall()
        return [dict(r) for r in rows]


def is_partner_active(partner_id: int) -> bool:
    """Проверить: есть ли у партнёра хотя бы одна сделка (не в архиве)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as n FROM deals WHERE partner_id=? AND is_archived=0",
            (partner_id,)
        ).fetchone()
        return (row["n"] or 0) > 0


def update_partner(partner_id: int, **fields) -> bool:
    if not fields:
        return False
    fields["updated_at"] = _now_dubai().isoformat()
    set_clause = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values()) + [partner_id]
    with get_conn() as conn:
        conn.execute(
            f"UPDATE partners SET {set_clause} WHERE id=?", values
        )
    return True


def update_partner_activity(partner_id: int) -> str:
    """Пересчитать статус активности партнёра и обновить в БД."""
    from datetime import timedelta
    with get_conn() as conn:
        # Последнее касание
        row = conn.execute(
            """SELECT MAX(created_at) as last_touch FROM touchpoints
               WHERE entity_type='partner' AND entity_id=?""",
            (partner_id,)
        ).fetchone()
        last_touch_str = row["last_touch"] if row else None

        # Последняя переданная сделка
        deal_row = conn.execute(
            """SELECT MAX(opened_at) as last_deal FROM deals
               WHERE partner_id=? AND is_archived=0""",
            (partner_id,)
        ).fetchone()
        last_deal_str = deal_row["last_deal"] if deal_row else None

    now = _now_dubai()
    status = "Спящий"

    if last_touch_str:
        last_touch = datetime.fromisoformat(last_touch_str).replace(tzinfo=DUBAI_TZ) if last_touch_str else now
        days_since_touch = (now - last_touch).days
        if days_since_touch <= 14:
            status = "Горячий"
        elif days_since_touch <= 30:
            status = "Тёплый"

    if last_deal_str:
        last_deal = datetime.fromisoformat(last_deal_str)
        if (now - last_deal).days <= 30:
            status = "Горячий"

    update_partner(partner_id, activity_status=status)
    return status


# ─────────────────────────────── КЛИЕНТЫ ─────────────────────────────────────

def create_client(
    full_name: str,
    initial_request: str,
    budget: float,
    phone: str,
    partner_id: int = None,   # необязательный — только если клиента привёл партнёр
    gender: str = "",
    age: int = 0,
    additional_services: str = "",
    net_worth: float = 0,
    preferred_contact: str = "",
    next_step: str = "",
    next_step_date: str = "",
    source: str = "",         # Instagram / LinkedIn / личный / соцсети / рекомендация
    extra_info: str = "",
    manager_name: str = "",   # ответственный менеджер
    email: str = "",          # email клиента (необязательное)
    birthday: str = "",       # дата рождения (необязательное, формат YYYY-MM-DD)
    planned_deal: str = "",   # планируемая сделка (описание)
    planned_deal_amount: float = 0,  # ожидаемая сумма
    planned_deal_date: str = "",     # ожидаемая дата закрытия
) -> int:
    """Создать карточку клиента. Возвращает id."""
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO clients
               (full_name, partner_id, gender, age, initial_request,
                additional_services, budget, net_worth, phone, preferred_contact,
                status, next_step, next_step_date, source, is_archived,
                extra_info, manager_name, email, birthday,
                planned_deal, planned_deal_amount, planned_deal_date,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (full_name, partner_id or None, gender, age or None, initial_request,
             additional_services, budget, net_worth or None, phone, preferred_contact,
             "Новый", next_step, next_step_date or None, source, 0,
             extra_info, manager_name, email, birthday,
             planned_deal, planned_deal_amount or 0, planned_deal_date,
             now, now),
        )
        return cur.lastrowid


def get_client(client_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT c.*,
                      EXISTS (SELECT 1 FROM deals d
                              WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
               FROM clients c WHERE c.id=?""",
            (client_id,)
        ).fetchone()
        return dict(row) if row else None


def find_client_by_name(name: str, limit: int = 20) -> list[dict]:
    """Умный поиск клиента: точное вхождение → по словам → fuzzy (Левенштейн)."""
    with get_conn() as conn:
        # 1) Точное вхождение (LIKE %name%)
        rows = conn.execute(
            """SELECT c.*,
                      EXISTS (SELECT 1 FROM deals d
                              WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
               FROM clients c WHERE c.full_name LIKE ? AND c.is_archived=0
               ORDER BY c.updated_at DESC LIMIT ?""",
            (f"%{name}%", limit)
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]

        # 2) Поиск по каждому слову (AND)
        words = [w.strip() for w in name.split() if len(w.strip()) >= 2]
        if words:
            cond = " AND ".join(["c.full_name LIKE ?" for _ in words])
            params = [f"%{w}%" for w in words]
            rows = conn.execute(
                f"""SELECT c.*, EXISTS (SELECT 1 FROM deals d
                    WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
                    FROM clients c WHERE {cond} AND c.is_archived=0
                    ORDER BY c.updated_at DESC LIMIT ?""",
                params + [limit]
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]

            # 3) Поиск по любому слову (OR)
            cond_or = " OR ".join(["c.full_name LIKE ?" for _ in words])
            rows = conn.execute(
                f"""SELECT c.*, EXISTS (SELECT 1 FROM deals d
                    WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
                    FROM clients c WHERE ({cond_or}) AND c.is_archived=0
                    ORDER BY c.updated_at DESC LIMIT ?""",
                params + [limit]
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]

        # 4) Fuzzy-поиск по расстоянию Левенштейна
        all_rows = conn.execute(
            """SELECT c.*, EXISTS (SELECT 1 FROM deals d
                WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
                FROM clients c WHERE c.is_archived=0"""
        ).fetchall()
        name_low = name.lower()
        scored = []
        for r in all_rows:
            sc = _fuzzy_score(name_low, (r["full_name"] or "").lower())
            if sc > 0.4:
                scored.append((sc, dict(r)))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [s[1] for s in scored[:limit]]


def _fuzzy_score(query: str, target: str) -> float:
    """Похожесть строк 0.0–1.0: совпадение слов, начала, Левенштейн."""
    if not query or not target:
        return 0.0
    qw = query.split()
    tw = target.split()
    if not qw or not tw:
        return 0.0
    total = 0.0
    for q in qw:
        best = 0.0
        for t in tw:
            if q == t:
                best = max(best, 1.0)
            elif len(q) >= 3 and (t.startswith(q) or q.startswith(t)):
                best = max(best, 0.8)
            else:
                d = _levenshtein(q, t)
                mx = max(len(q), len(t))
                sim = 1.0 - (d / mx) if mx else 0
                if sim > 0.5:
                    best = max(best, sim * 0.7)
        total += best
    return total / len(qw)


def _levenshtein(s1: str, s2: str) -> int:
    """Расстояние Левенштейна."""
    if len(s1) < len(s2):
        return _levenshtein(s2, s1)
    if not s2:
        return len(s1)
    prev = list(range(len(s2) + 1))
    for i, c1 in enumerate(s1):
        curr = [i + 1]
        for j, c2 in enumerate(s2):
            curr.append(min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (c1 != c2)))
        prev = curr
    return prev[-1]


def get_all_clients(status: str = "") -> list[dict]:
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                """SELECT c.*,
                          EXISTS (SELECT 1 FROM deals d
                                  WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
                   FROM clients c WHERE c.status=? AND c.is_archived=0 ORDER BY c.updated_at DESC""",
                (status,)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT c.*,
                          EXISTS (SELECT 1 FROM deals d
                                  WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
                   FROM clients c WHERE c.is_archived=0 ORDER BY c.updated_at DESC"""
            ).fetchall()
        return [dict(r) for r in rows]


def is_client_active(client_id: int) -> bool:
    """Проверить: есть ли у клиента хотя бы одна сделка (не в архиве)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as n FROM deals WHERE client_id=? AND is_archived=0",
            (client_id,)
        ).fetchone()
        return (row["n"] or 0) > 0


def update_client(client_id: int, **fields) -> bool:
    if not fields:
        return False
    fields["updated_at"] = _now_dubai().isoformat()
    set_clause = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values()) + [client_id]
    with get_conn() as conn:
        conn.execute(
            f"UPDATE clients SET {set_clause} WHERE id=?", values
        )
    return True


def get_clients_by_manager(manager_name: str, status: str = "") -> list[dict]:
    """Клиенты конкретного менеджера (фильтр по полю manager_name)."""
    with get_conn() as conn:
        pattern = f"%{manager_name}%"
        if status:
            rows = conn.execute(
                """SELECT c.*,
                          EXISTS (SELECT 1 FROM deals d
                                  WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
                   FROM clients c
                   WHERE c.status=? AND c.is_archived=0 AND c.manager_name LIKE ?
                   ORDER BY c.updated_at DESC""",
                (status, pattern)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT c.*,
                          EXISTS (SELECT 1 FROM deals d
                                  WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
                   FROM clients c
                   WHERE c.is_archived=0 AND c.manager_name LIKE ?
                   ORDER BY c.updated_at DESC""",
                (pattern,)
            ).fetchall()
        return [dict(r) for r in rows]


def assign_clients_to_manager(client_ids: list[int], manager_name: str) -> int:
    """Привязать клиентов к менеджеру (массово). Возвращает количество обновлённых."""
    if not client_ids:
        return 0
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        placeholders = ",".join("?" * len(client_ids))
        conn.execute(
            f"UPDATE clients SET manager_name=?, updated_at=? WHERE id IN ({placeholders}) AND is_archived=0",
            [manager_name, now] + client_ids
        )
    return len(client_ids)


def get_clients_no_contact(days: int = 7) -> list[dict]:
    """Клиенты без контакта более N дней (статус В работе)."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT c.*,
                      EXISTS (SELECT 1 FROM deals d
                              WHERE d.client_id = c.id AND d.is_archived = 0) as is_active
               FROM clients c
               LEFT JOIN (
                   SELECT entity_id, MAX(created_at) as last_touch
                   FROM touchpoints WHERE entity_type='client'
                   GROUP BY entity_id
               ) t ON c.id = t.entity_id
               WHERE c.status = 'В работе' AND c.is_archived = 0
               AND (t.last_touch IS NULL
                    OR (julianday('now') - julianday(t.last_touch)) > ?)
               ORDER BY t.last_touch ASC""",
            (days,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_incomplete_clients(hours: int = 24) -> list[dict]:
    """Клиенты с незаполненными обязательными полями за N часов."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM clients
               WHERE is_archived=0
               AND (phone IS NULL OR phone=''
                    OR initial_request IS NULL OR initial_request=''
                    OR budget IS NULL OR budget=0
                    OR next_step IS NULL OR next_step='')
               AND (julianday('now') - julianday(created_at)) * 24 > ?""",
            (hours,)
        ).fetchall()
        return [dict(r) for r in rows]


# ──────────────────────────────── СДЕЛКИ ─────────────────────────────────────

def create_deal(
    client_id: int,
    partner_id: int,
    service: str,
    deal_amount: float,
    partner_commission: float,
    manager_name: str,
    status: str = "В работе",
) -> int:
    """Создать сделку. Возвращает id."""
    now = _now_dubai().isoformat()
    today = date.today().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO deals
               (client_id, partner_id, service, deal_amount, partner_commission,
                status, manager_name, opened_at, is_archived, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (client_id, partner_id, service, deal_amount, partner_commission,
             status, manager_name, today, 0, now, now),
        )
        deal_id = cur.lastrowid
        # Обновить статус клиента → В работе
        conn.execute(
            "UPDATE clients SET status='В работе', updated_at=? WHERE id=?",
            (now, client_id)
        )
        return deal_id


def get_deal(deal_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM deals WHERE id=?", (deal_id,)
        ).fetchone()
        return dict(row) if row else None


def get_deals_by_client(client_id: int) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM deals WHERE client_id=? AND is_archived=0",
            (client_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_active_deals() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT d.*, c.full_name as client_name, p.full_name as partner_name
               FROM deals d
               JOIN clients c ON d.client_id = c.id
               JOIN partners p ON d.partner_id = p.id
               WHERE d.status='В работе' AND d.is_archived=0
               ORDER BY d.opened_at DESC"""
        ).fetchall()
        return [dict(r) for r in rows]


def update_deal(deal_id: int, **fields) -> bool:
    if not fields:
        return False
    fields["updated_at"] = _now_dubai().isoformat()
    set_clause = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values()) + [deal_id]
    with get_conn() as conn:
        conn.execute(
            f"UPDATE deals SET {set_clause} WHERE id=?", values
        )
    return True


# ──────────────────────────── ТОЧКИ КАСАНИЯ ──────────────────────────────────

def add_touchpoint(
    entity_type: str,   # 'client' | 'partner'
    entity_id: int,
    action: str,
    note: str = "",
    created_by: str = "agent",
) -> int:
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO touchpoints (entity_type, entity_id, action, note, created_by, created_at)
               VALUES (?,?,?,?,?,?)""",
            (entity_type, entity_id, action, note, created_by, now),
        )
        # Обновить updated_at клиента/партнёра
        table = "clients" if entity_type == "client" else "partners"
        conn.execute(f"UPDATE {table} SET updated_at=? WHERE id=?", (now, entity_id))
        return cur.lastrowid


def get_touchpoints(entity_type: str, entity_id: int, limit: int = 10) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM touchpoints
               WHERE entity_type=? AND entity_id=?
               ORDER BY created_at DESC LIMIT ?""",
            (entity_type, entity_id, limit)
        ).fetchall()
        return [dict(r) for r in rows]


# ─────────────────────────────── НАПОМИНАНИЯ ─────────────────────────────────

_VALID_REMINDER_TYPES = {"follow-up", "biweekly", "incomplete_card", "custom", "personal"}

def create_reminder(
    entity_type: str,
    entity_id: int,
    reminder_type: str,
    message: str,
    due_at: str,
    created_by_user_id: int = 0,
    status: str = "planned",
    activity_type: str = "task",
    completed_at: str = "",
    result_note: str = "",
) -> int:
    # Маппинг невалидных типов на валидные (обход CHECK constraint)
    if reminder_type not in _VALID_REMINDER_TYPES:
        reminder_type = "custom"
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO reminders
               (entity_type, entity_id, reminder_type, message, due_at, sent,
                created_at, created_by_user_id, status, activity_type, completed_at, result_note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (entity_type, entity_id, reminder_type, message, due_at, 0,
             now, created_by_user_id, status, activity_type, completed_at, result_note),
        )
        return cur.lastrowid


def complete_reminder(reminder_id: int, result_note: str = "") -> bool:
    """Пометить активность как завершённую."""
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        conn.execute(
            "UPDATE reminders SET status='completed', completed_at=?, result_note=? WHERE id=?",
            (now, result_note, reminder_id)
        )
        # Автосоздание touchpoint
        row = conn.execute("SELECT * FROM reminders WHERE id=?", (reminder_id,)).fetchone()
        if row:
            r = dict(row)
            if r.get("entity_type") == "client" and r.get("entity_id"):
                conn.execute(
                    """INSERT INTO touchpoints (entity_type, entity_id, action, note, created_by, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    ("client", r["entity_id"],
                     r.get("activity_type", "task"),
                     f"{r.get('message','')}. Результат: {result_note}" if result_note else r.get("message",""),
                     "dashboard", now)
                )
        return True


def reschedule_reminder(reminder_id: int, new_due_at: str) -> bool:
    """Перенести активность на новую дату."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE reminders SET due_at=?, status='planned' WHERE id=?",
            (new_due_at, reminder_id)
        )
        return True


def get_completed_reminders(user_id: int = None, name: str = None, limit: int = 20) -> list[dict]:
    """Получить завершённые активности."""
    with get_conn() as conn:
        if user_id is None and name is None:
            rows = conn.execute(
                """SELECT r.*, c.full_name as client_name, c.manager_name as manager
                   FROM reminders r LEFT JOIN clients c ON r.entity_id=c.id
                   WHERE r.status='completed'
                   ORDER BY r.completed_at DESC LIMIT ?""", (limit,)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT r.*, c.full_name as client_name, c.manager_name as manager
                   FROM reminders r LEFT JOIN clients c ON r.entity_id=c.id
                   WHERE r.status='completed' AND r.created_by_user_id=?
                   ORDER BY r.completed_at DESC LIMIT ?""", (user_id, limit)
            ).fetchall()
        return [dict(r) for r in rows]


def get_overdue_reminders(user_id: int = None, name: str = None) -> list[dict]:
    """Получить просроченные активности (planned, due_at < now)."""
    now = _now_dubai().strftime("%Y-%m-%d %H:%M")
    with get_conn() as conn:
        if user_id is None and name is None:
            rows = conn.execute(
                """SELECT r.*, c.full_name as client_name, c.manager_name as manager
                   FROM reminders r LEFT JOIN clients c ON r.entity_id=c.id
                   WHERE r.status='planned' AND r.due_at < ?
                   ORDER BY r.due_at ASC""", (now,)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT r.*, c.full_name as client_name, c.manager_name as manager
                   FROM reminders r LEFT JOIN clients c ON r.entity_id=c.id
                   WHERE r.status='planned' AND r.due_at < ? AND r.created_by_user_id=?
                   ORDER BY r.due_at ASC""", (now, user_id)
            ).fetchall()
        return [dict(r) for r in rows]


def get_old_overdue_by_user(days: int = 14) -> dict:
    """Просроченные активности старше N дней, сгруппированные по created_by_user_id.
    Возвращает {user_id: [list of reminders]}."""
    cutoff = (_now_dubai() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    now = _now_dubai().strftime("%Y-%m-%d %H:%M")
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT r.*, c.full_name as client_name, c.manager_name as manager
               FROM reminders r LEFT JOIN clients c ON r.entity_id=c.id
               WHERE r.status='planned' AND r.due_at < ? AND r.due_at < ?
               ORDER BY r.due_at ASC""", (cutoff, now)
        ).fetchall()
    result = {}
    for r in rows:
        uid = r["created_by_user_id"] or 0
        if uid not in result:
            result[uid] = []
        result[uid].append(dict(r))
    return result


def get_due_reminders() -> list[dict]:
    """Получить все напоминания которые нужно отправить."""
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM reminders
               WHERE sent=0 AND status='planned' AND due_at <= ?
               ORDER BY due_at ASC""",
            (now,)
        ).fetchall()
        return [dict(r) for r in rows]


def mark_reminder_sent(reminder_id: int):
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        conn.execute(
            "UPDATE reminders SET sent=1, sent_at=? WHERE id=?",
            (now, reminder_id)
        )


# ────────────────────────────── КОМИССИИ ─────────────────────────────────────

def create_commission(
    deal_id: int,
    partner_id: int,
    manager_name: str,
    amount: float,
    commission_type: str,  # 'partner' | 'manager'
    note: str = "",
) -> int:
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO commissions
               (deal_id, partner_id, manager_name, amount, type, note, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (deal_id, partner_id, manager_name, amount, commission_type, note, now),
        )
        return cur.lastrowid


def get_partner_earnings(partner_id: int) -> float:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT SUM(amount) as total FROM commissions WHERE partner_id=? AND type='partner'",
            (partner_id,)
        ).fetchone()
        return row["total"] or 0.0


# ────────────────────── АРХИВИРОВАНИЕ (мягкое удаление) ──────────────────────

def archive_record(entity_type: str, entity_id: int, archived_by: str) -> bool:
    """
    Мягкое удаление — запись остаётся в БД, но скрыта от обычных пользователей.
    Только master может архивировать. Запись НИКОГДА не удаляется физически.
    entity_type: 'client' | 'partner' | 'deal'
    """
    now = _now_dubai().isoformat()
    table = {"client": "clients", "partner": "partners", "deal": "deals"}.get(entity_type)
    if not table:
        return False
    with get_conn() as conn:
        conn.execute(
            f"UPDATE {table} SET is_archived=1, archived_at=?, archived_by=? WHERE id=?",
            (now, archived_by, entity_id)
        )
    return True


def restore_record(entity_type: str, entity_id: int) -> bool:
    """
    Восстановить архивную запись — только master может восстановить.
    """
    table = {"client": "clients", "partner": "partners", "deal": "deals"}.get(entity_type)
    if not table:
        return False
    with get_conn() as conn:
        conn.execute(
            f"UPDATE {table} SET is_archived=0, archived_at=NULL, archived_by=NULL WHERE id=?",
            (entity_id,)
        )
    return True


def get_archived_records(entity_type: str) -> list[dict]:
    """Получить список архивных записей — только для master."""
    table = {"client": "clients", "partner": "partners", "deal": "deals"}.get(entity_type)
    if not table:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE is_archived=1 ORDER BY archived_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


# ──────────────────────────── ПОЛЬЗОВАТЕЛИ ───────────────────────────────────

def register_user(
    telegram_id: int,
    last_name: str,
    first_name: str,
    phone: str,
    role: str = "manager",
) -> None:
    """Зарегистрировать нового сотрудника или обновить данные."""
    now = _now_dubai().isoformat()
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO users (telegram_id, last_name, first_name, phone, role, registered_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                last_name=excluded.last_name,
                first_name=excluded.first_name,
                phone=excluded.phone,
                updated_at=excluded.updated_at
        """, (telegram_id, last_name, first_name, phone, role, now, now))


def get_user(telegram_id: int) -> Optional[dict]:
    """Получить зарегистрированного пользователя по Telegram ID."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_id=?", (telegram_id,)
        ).fetchone()
        return dict(row) if row else None


def get_all_users() -> list[dict]:
    """Список всех зарегистрированных сотрудников."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM users ORDER BY registered_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


# ────────────────────────────── ДАШБОРД ──────────────────────────────────────

def get_dashboard_stats() -> dict:
    with get_conn() as conn:
        clients_total = conn.execute(
            "SELECT COUNT(*) as n FROM clients WHERE is_archived=0"
        ).fetchone()["n"]
        clients_new = conn.execute(
            "SELECT COUNT(*) as n FROM clients WHERE status='Новый' AND is_archived=0"
        ).fetchone()["n"]
        clients_in_work = conn.execute(
            "SELECT COUNT(*) as n FROM clients WHERE status='В работе' AND is_archived=0"
        ).fetchone()["n"]
        # Действующие клиенты — хотя бы одна сделка (не в архиве)
        clients_with_deal = conn.execute(
            """SELECT COUNT(DISTINCT client_id) as n FROM deals WHERE is_archived=0"""
        ).fetchone()["n"]
        clients_no_deal = clients_total - clients_with_deal

        deals_active = conn.execute(
            "SELECT COUNT(*) as n FROM deals WHERE status='В работе' AND is_archived=0"
        ).fetchone()["n"]
        deals_closed = conn.execute(
            "SELECT COUNT(*) as n FROM deals WHERE status='Закрыта' AND is_archived=0"
        ).fetchone()["n"]
        partners_hot = conn.execute(
            "SELECT COUNT(*) as n FROM partners WHERE activity_status='Горячий'"
        ).fetchone()["n"]
        partners_warm = conn.execute(
            "SELECT COUNT(*) as n FROM partners WHERE activity_status='Тёплый'"
        ).fetchone()["n"]
        partners_sleeping = conn.execute(
            "SELECT COUNT(*) as n FROM partners WHERE activity_status='Спящий'"
        ).fetchone()["n"]
        # Действующие партнёры — хотя бы одна сделка (не в архиве)
        partners_with_deal = conn.execute(
            """SELECT COUNT(DISTINCT partner_id) as n FROM deals WHERE is_archived=0"""
        ).fetchone()["n"]
        partners_total = partners_hot + partners_warm + partners_sleeping
        partners_no_deal = partners_total - partners_with_deal

        revenue = conn.execute(
            "SELECT SUM(deal_amount) as total FROM deals WHERE status='Закрыта' AND is_archived=0"
        ).fetchone()["total"] or 0
        commissions = conn.execute(
            "SELECT SUM(amount) as total FROM commissions WHERE type='partner'"
        ).fetchone()["total"] or 0

    return {
        "clients": {
            "total": clients_total,
            "new": clients_new,
            "in_work": clients_in_work,
            "with_deal": clients_with_deal,      # действующие (есть хотя бы одна сделка)
            "no_deal": clients_no_deal,           # потенциальные (сделок не было)
        },
        "deals": {
            "active": deals_active,
            "closed": deals_closed,
            "revenue": revenue,
        },
        "partners": {
            "hot": partners_hot,
            "warm": partners_warm,
            "sleeping": partners_sleeping,
            "total": partners_total,
            "with_deal": partners_with_deal,      # действующие (есть хотя бы одна сделка)
            "no_deal": partners_no_deal,           # ещё не дали сделку
            "commissions_paid": commissions,
        },
    }
