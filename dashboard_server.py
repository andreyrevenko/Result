#!/usr/bin/env python3
"""
dashboard_server.py — Result CRM Premium Dashboard Server v2
Built-in HTTP server, no Flask. Port 8080. Token auth. SQLite. Role-based.
"""

import sqlite3
import json
import secrets
import logging
import threading
from datetime import datetime, date, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import os

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('Dashboard')

_DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database", "result_crm.db")
DB_PATH = os.environ.get("CRM_DB_PATH", _DEFAULT_DB)

DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "0.0.0.0")
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "8080"))
OWNER_TOKEN = os.environ.get("OWNER_TOKEN", "result-owner-andrey-2024-secure")

_token_lock = threading.Lock()

# ─── SQLite-based token store (shared between processes) ───

def _ensure_tokens_table():
    """Create dashboard_tokens table if it doesn't exist."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("""CREATE TABLE IF NOT EXISTS dashboard_tokens (
        token TEXT PRIMARY KEY,
        telegram_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        name TEXT NOT NULL,
        created_at TEXT,
        updated_at TEXT
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_tokens_tid ON dashboard_tokens(telegram_id)""")
    conn.commit()
    conn.close()

_ensure_tokens_table()


def generate_token(telegram_id: int, role: str, name: str) -> str:
    """Generate or reuse a dashboard token. Stored in SQLite so both processes see it."""
    now = datetime.now().isoformat()
    with _token_lock:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        # Check for existing token for this user
        existing = conn.execute(
            "SELECT token FROM dashboard_tokens WHERE telegram_id=?", (telegram_id,)
        ).fetchone()
        if existing:
            token = existing['token']
            conn.execute(
                "UPDATE dashboard_tokens SET role=?, name=?, updated_at=? WHERE telegram_id=?",
                (role, name, now, telegram_id)
            )
            conn.commit()
            conn.close()
            return token
        # Create new token
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO dashboard_tokens (token, telegram_id, role, name, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (token, telegram_id, role, name, now, now)
        )
        conn.commit()
        conn.close()
    return token


def verify_token(token: str):
    """Verify a dashboard token. Checks hardcoded owner token first, then DB."""
    # Hardcoded owner token — always valid
    if token == OWNER_TOKEN:
        return {'telegram_id': 190839901, 'role': 'owner', 'name': 'Андрей'}
    # Check DB
    with _token_lock:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT telegram_id, role, name FROM dashboard_tokens WHERE token=?", (token,)
        ).fetchone()
        conn.close()
        if row:
            return {'telegram_id': row['telegram_id'], 'role': row['role'], 'name': row['name']}
    return None


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    # Ensure knowledge_base table
    conn.execute("""CREATE TABLE IF NOT EXISTS knowledge_base (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        category TEXT DEFAULT 'Разное',
        added_by TEXT DEFAULT '',
        created_at TEXT
    )""")
    conn.commit()
    # Ensure status column exists in clients and partners
    for tbl in ('clients', 'partners'):
        try:
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN status TEXT DEFAULT ''")
            conn.commit()
        except Exception:
            pass  # column already exists
    # Ensure is_archived column exists and fix NULL values
    for tbl in ('clients', 'partners', 'deals'):
        try:
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN is_archived INTEGER DEFAULT 0")
            conn.commit()
        except Exception:
            pass  # column already exists
        try:
            conn.execute(f"UPDATE {tbl} SET is_archived=0 WHERE is_archived IS NULL")
            conn.commit()
        except Exception:
            pass
    # Fix empty manager_name on clients — assign to owner
    try:
        conn.execute("UPDATE clients SET manager_name='Андрей' WHERE manager_name IS NULL OR manager_name=''")
        conn.commit()
    except Exception:
        pass
    # Fix manager_name='Andrey' → 'Андрей' (латиница → кириллица)
    try:
        conn.execute("UPDATE clients SET manager_name='Андрей' WHERE manager_name='Andrey'")
        conn.execute("UPDATE deals SET manager_name='Андрей' WHERE manager_name='Andrey'")
        conn.commit()
    except Exception:
        pass
    return conn


def get_period_dates(period, date_from=None, date_to=None):
    today = date.today()
    if period == 'all':
        d_from = date(2020, 1, 1)
        d_to = today
    elif period == 'ytd':
        d_from = today.replace(month=1, day=1)
        d_to = today
    elif period == 'week':
        d_from = today - timedelta(days=7)
        d_to = today
    elif period == 'month':
        d_from = today.replace(day=1)
        d_to = today
    elif period == 'quarter':
        d_from = today - timedelta(days=90)
        d_to = today
    elif period == 'year':
        d_from = today - timedelta(days=365)
        d_to = today
    elif period == 'custom' and date_from and date_to:
        try:
            d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
        except Exception:
            d_from = today.replace(day=1)
            d_to = today
    else:
        d_from = today.replace(day=1)
        d_to = today
    return d_from.isoformat(), d_to.isoformat()


class CRMDashboardHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        logger.info(fmt % args)

    def do_GET(self):
        p = urlparse(self.path)
        qp = parse_qs(p.query)
        route = p.path
        if route == '/dashboard':
            self._serve_dashboard(qp)
        elif route == '/api/data':
            self._api_data(qp)
        elif route == '/api/clients':
            self._api_clients(qp)
        elif route == '/api/partners':
            self._api_partners(qp)
        elif route == '/api/client_detail':
            self._api_client_detail(qp)
        elif route == '/api/partner_detail':
            self._api_partner_detail(qp)
        elif route == '/api/knowledge':
            self._api_knowledge_get(qp)
        else:
            self._send_404()

    def do_POST(self):
        p = urlparse(self.path)
        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length).decode('utf-8')
        try:
            payload = json.loads(body) if body else {}
        except Exception:
            payload = {}
        route = p.path
        if route == '/api/knowledge':
            self._api_knowledge_add(payload)
        elif route == '/api/knowledge_delete':
            self._api_knowledge_delete(payload)
        elif route == '/api/update_status':
            self._api_update_status(payload)
        elif route == '/api/update_reminder':
            self._api_update_reminder(payload)
        elif route == '/api/add_client':
            self._api_add_client(payload)
        elif route == '/api/add_partner':
            self._api_add_partner(payload)
        elif route == '/api/update_planned_deal':
            self._api_update_planned_deal(payload)
        elif route == '/api/add_deal':
            self._api_add_deal(payload)
        elif route == '/api/add_reminder':
            self._api_add_reminder(payload)
        elif route == '/api/complete_reminder':
            self._api_complete_reminder(payload)
        elif route == '/api/reschedule_reminder':
            self._api_reschedule_reminder(payload)
        elif route == '/api/delete_reminder':
            self._api_delete_reminder(payload)
        else:
            self._send_404()

    # ── Auth helper ──────────────────────────────────────────────────────────

    def _auth(self, qp_or_payload):
        if isinstance(qp_or_payload, dict) and 'token' in qp_or_payload:
            # could be query params (list) or post payload (scalar)
            val = qp_or_payload.get('token')
            token = val[0] if isinstance(val, list) else val
        else:
            token = None
        return verify_token(token) if token else None

    # ── GET handlers ─────────────────────────────────────────────────────────

    def _serve_dashboard(self, qp):
        user = self._auth(qp)
        if not user:
            self._send_html(self._error_page(401, "Сессия истекла", "Запроси новую ссылку в боте: /dashboard"), 401)
            return
        token = (qp.get('token', [None])[0])
        host = self.headers.get('Host', f'localhost:{DASHBOARD_PORT}')
        api_base = f'http://{host}'
        html = (DASHBOARD_HTML
                .replace('__TOKEN__', token)
                .replace('__USER_NAME__', user['name'])
                .replace('__USER_ROLE__', user['role'])
                .replace('__API_BASE__', api_base))
        self._send_html(html)

    def _api_data(self, qp):
        user = self._auth(qp)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        period = (qp.get('period', ['month'])[0])
        date_from = (qp.get('date_from', [None])[0])
        date_to = (qp.get('date_to', [None])[0])
        scope = (qp.get('scope', ['company'])[0])
        try:
            data = self._fetch_data(user, period, date_from, date_to, scope)
            self._send_json(data)
        except Exception as e:
            logger.error(f"_api_data error: {e}", exc_info=True)
            self._send_json({'error': str(e)}, 500)

    def _api_clients(self, qp):
        user = self._auth(qp)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        try:
            conn = get_conn()
            if user['role'] == 'owner':
                rows = conn.execute(
                    """SELECT c.*, p.full_name as partner_name,
                        (SELECT COUNT(*) FROM deals d WHERE d.client_id=c.id AND COALESCE(d.is_archived,0)=0) as deals_count
                       FROM clients c LEFT JOIN partners p ON c.partner_id=p.id
                       WHERE COALESCE(c.is_archived,0)=0 ORDER BY c.updated_at DESC"""
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT c.*, p.full_name as partner_name,
                        (SELECT COUNT(*) FROM deals d WHERE d.client_id=c.id AND COALESCE(d.is_archived,0)=0) as deals_count
                       FROM clients c LEFT JOIN partners p ON c.partner_id=p.id
                       WHERE COALESCE(c.is_archived,0)=0 AND c.manager_name=? ORDER BY c.updated_at DESC""",
                    (user['name'],)
                ).fetchall()
            conn.close()
            self._send_json({'clients': [dict(r) for r in rows]})
        except Exception as e:
            logger.error(f"_api_clients error: {e}")
            self._send_json({'error': str(e)}, 500)

    def _api_partners(self, qp):
        user = self._auth(qp)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        try:
            conn = get_conn()
            if user['role'] == 'owner':
                rows = conn.execute(
                    """SELECT p.*,
                        (SELECT COUNT(*) FROM clients c WHERE c.partner_id=p.id AND COALESCE(c.is_archived,0)=0) as clients_count,
                        (SELECT COALESCE(SUM(cm.amount),0) FROM commissions cm
                         JOIN deals d ON cm.deal_id=d.id WHERE d.partner_id=p.id) as total_commission
                       FROM partners p WHERE COALESCE(p.is_archived,0)=0 ORDER BY p.full_name"""
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT DISTINCT p.*,
                        (SELECT COUNT(*) FROM clients c WHERE c.partner_id=p.id AND COALESCE(c.is_archived,0)=0 AND c.manager_name=?) as clients_count,
                        (SELECT COALESCE(SUM(cm.amount),0) FROM commissions cm
                         JOIN deals d ON cm.deal_id=d.id WHERE d.partner_id=p.id AND d.manager_name=?) as total_commission
                       FROM partners p
                       JOIN clients c2 ON c2.partner_id=p.id AND c2.manager_name=?
                       WHERE COALESCE(p.is_archived,0)=0 ORDER BY p.full_name""",
                    (user['name'], user['name'], user['name'])
                ).fetchall()
            conn.close()
            self._send_json({'partners': [dict(r) for r in rows]})
        except Exception as e:
            logger.error(f"_api_partners error: {e}")
            self._send_json({'error': str(e)}, 500)

    def _api_client_detail(self, qp):
        user = self._auth(qp)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        cid = qp.get('id', [None])[0]
        if not cid:
            return self._send_json({'error': 'Missing id'}, 400)
        try:
            conn = get_conn()
            client = conn.execute(
                "SELECT c.*, p.full_name as partner_name FROM clients c LEFT JOIN partners p ON c.partner_id=p.id WHERE c.id=?",
                (cid,)
            ).fetchone()
            if not client:
                conn.close()
                return self._send_json({'error': 'Not found'}, 404)
            # Role check
            if user['role'] != 'owner' and dict(client).get('manager_name') != user['name']:
                conn.close()
                return self._send_json({'error': 'Access denied'}, 403)
            activities_planned = conn.execute(
                "SELECT * FROM reminders WHERE entity_type='client' AND entity_id=? AND status='planned' ORDER BY due_at ASC",
                (cid,)
            ).fetchall()
            activities_completed = conn.execute(
                "SELECT * FROM reminders WHERE entity_type='client' AND entity_id=? AND status='completed' ORDER BY completed_at DESC LIMIT 20",
                (cid,)
            ).fetchall()
            deals = conn.execute(
                "SELECT * FROM deals WHERE client_id=? AND COALESCE(is_archived,0)=0 ORDER BY created_at DESC",
                (cid,)
            ).fetchall()
            deals_list = [dict(r) for r in deals]
            revenue = sum(d.get('deal_amount', 0) or 0 for d in deals_list if d.get('status') == 'Закрыта')
            touchpoints = conn.execute(
                "SELECT * FROM touchpoints WHERE entity_type='client' AND entity_id=? ORDER BY created_at DESC LIMIT 10",
                (cid,)
            ).fetchall()
            conn.close()
            self._send_json({
                'client': dict(client),
                'activities_planned': [dict(r) for r in activities_planned],
                'activities_completed': [dict(r) for r in activities_completed],
                'deals': deals_list,
                'revenue': revenue,
                'touchpoints': [dict(r) for r in touchpoints],
            })
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_partner_detail(self, qp):
        user = self._auth(qp)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        pid = qp.get('id', [None])[0]
        if not pid:
            return self._send_json({'error': 'Missing id'}, 400)
        try:
            conn = get_conn()
            partner = conn.execute("SELECT * FROM partners WHERE id=?", (pid,)).fetchone()
            if not partner:
                conn.close()
                return self._send_json({'error': 'Not found'}, 404)
            clients = conn.execute(
                "SELECT id, full_name, phone, initial_request, status, manager_name FROM clients WHERE partner_id=? AND COALESCE(is_archived,0)=0 ORDER BY created_at DESC",
                (pid,)
            ).fetchall()
            commissions = conn.execute(
                "SELECT cm.*, d.service FROM commissions cm JOIN deals d ON cm.deal_id=d.id WHERE d.partner_id=? ORDER BY cm.created_at DESC",
                (pid,)
            ).fetchall()
            activities = conn.execute(
                "SELECT * FROM touchpoints WHERE entity_type='partner' AND entity_id=? ORDER BY created_at DESC LIMIT 10",
                (pid,)
            ).fetchall()
            conn.close()
            self._send_json({
                'partner': dict(partner),
                'clients': [dict(r) for r in clients],
                'commissions': [dict(r) for r in commissions],
                'activities': [dict(r) for r in activities],
            })
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_knowledge_get(self, qp):
        user = self._auth(qp)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        try:
            conn = get_conn()
            rows = conn.execute("SELECT * FROM knowledge_base ORDER BY category, created_at DESC").fetchall()
            conn.close()
            self._send_json({'items': [dict(r) for r in rows]})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    # ── POST handlers ────────────────────────────────────────────────────────

    def _api_knowledge_add(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        name = payload.get('name', '').strip()
        url = payload.get('url', '').strip()
        category = payload.get('category', 'Разное').strip()
        if not name or not url:
            return self._send_json({'error': 'Укажи название и ссылку'}, 400)
        if not url.startswith('http'):
            return self._send_json({'error': 'URL должен начинаться с http'}, 400)
        try:
            conn = get_conn()
            cur = conn.execute(
                "INSERT INTO knowledge_base (name, url, category, added_by, created_at) VALUES (?,?,?,?,?)",
                (name, url, category, user['name'], datetime.now().isoformat())
            )
            conn.commit()
            new_id = cur.lastrowid
            conn.close()
            self._send_json({'success': True, 'id': new_id})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_knowledge_delete(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        if user['role'] != 'owner':
            return self._send_json({'error': 'Только владелец может удалять'}, 403)
        kid = payload.get('id')
        if not kid:
            return self._send_json({'error': 'Missing id'}, 400)
        try:
            conn = get_conn()
            conn.execute("DELETE FROM knowledge_base WHERE id=?", (kid,))
            conn.commit()
            conn.close()
            self._send_json({'success': True})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_update_status(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        entity_type = payload.get('entity_type')
        entity_id = payload.get('entity_id')
        status = payload.get('status')
        if not all([entity_type, entity_id, status]):
            return self._send_json({'error': 'Missing fields'}, 400)
        table = 'clients' if entity_type == 'client' else 'partners'
        try:
            conn = get_conn()
            conn.execute(f"UPDATE {table} SET status=?, updated_at=? WHERE id=?",
                         (status, datetime.now().isoformat(), entity_id))
            conn.commit()
            conn.close()
            self._send_json({'success': True})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_update_planned_deal(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        client_id = payload.get('client_id')
        if not client_id:
            return self._send_json({'error': 'Missing client_id'}, 400)
        try:
            conn = get_conn()
            now = datetime.now().isoformat()
            conn.execute(
                "UPDATE clients SET planned_deal=?, planned_deal_amount=?, planned_deal_date=?, updated_at=? WHERE id=?",
                (payload.get('planned_deal', ''),
                 float(payload.get('planned_deal_amount', 0) or 0),
                 payload.get('planned_deal_date', ''),
                 now, int(client_id)))
            conn.commit()
            conn.close()
            self._send_json({'success': True})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_update_reminder(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        reminder_id = payload.get('reminder_id')
        due_at = payload.get('due_at')
        message = payload.get('message')
        if not reminder_id:
            return self._send_json({'error': 'Missing reminder_id'}, 400)
        try:
            conn = get_conn()
            fields, vals = [], []
            if due_at:
                fields.append("due_at=?"); vals.append(due_at)
            if message:
                fields.append("message=?"); vals.append(message)
            if fields:
                vals.append(reminder_id)
                conn.execute(f"UPDATE reminders SET {', '.join(fields)} WHERE id=?", vals)
                conn.commit()
            conn.close()
            self._send_json({'success': True})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_complete_reminder(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        reminder_id = payload.get('reminder_id')
        result_note = payload.get('result_note', '')
        if not reminder_id:
            return self._send_json({'error': 'Missing reminder_id'}, 400)
        try:
            from db import complete_reminder
            complete_reminder(reminder_id, result_note)
            self._send_json({'success': True})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_reschedule_reminder(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        reminder_id = payload.get('reminder_id')
        due_at = payload.get('due_at')
        if not reminder_id or not due_at:
            return self._send_json({'error': 'Missing reminder_id or due_at'}, 400)
        try:
            from db import reschedule_reminder
            reschedule_reminder(reminder_id, due_at)
            self._send_json({'success': True})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_delete_reminder(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        reminder_id = payload.get('reminder_id')
        if not reminder_id:
            return self._send_json({'error': 'Missing reminder_id'}, 400)
        try:
            conn = get_conn()
            conn.execute("DELETE FROM reminders WHERE id=?", (reminder_id,))
            conn.commit()
            conn.close()
            self._send_json({'success': True})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    # ── Add entity handlers ──────────────────────────────────────────────────

    def _api_add_client(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        full_name = (payload.get('full_name') or '').strip()
        phone = (payload.get('phone') or '').strip()
        request = (payload.get('initial_request') or '').strip()
        budget = payload.get('budget') or 0
        source = (payload.get('source') or '').strip()
        email = (payload.get('email') or '').strip()
        partner_id = payload.get('partner_id') or None
        if not full_name:
            return self._send_json({'error': 'Укажите имя клиента'}, 400)
        if not partner_id and not source:
            return self._send_json({'error': 'Укажите партнёра или источник клиента'}, 400)
        try:
            budget = float(budget) if budget else 0
        except (ValueError, TypeError):
            budget = 0
        try:
            partner_id = int(partner_id) if partner_id else None
        except (ValueError, TypeError):
            partner_id = None
        try:
            conn = get_conn()
            now = datetime.now().isoformat()
            cur = conn.execute(
                """INSERT INTO clients (full_name, phone, initial_request, budget, source, email,
                   partner_id, manager_name, status, is_archived, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (full_name, phone, request, budget, source, email,
                 partner_id, user['name'], 'Новый', 0, now, now))
            conn.commit()
            new_id = cur.lastrowid
            conn.close()
            self._send_json({'success': True, 'id': new_id})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_add_partner(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        full_name = (payload.get('full_name') or '').strip()
        phone = (payload.get('phone') or '').strip()
        workplace = (payload.get('workplace') or '').strip()
        specialization = (payload.get('specialization') or '').strip()
        if not full_name:
            return self._send_json({'error': 'Укажите имя партнёра'}, 400)
        try:
            conn = get_conn()
            now = datetime.now().isoformat()
            cur = conn.execute(
                """INSERT INTO partners (full_name, phone, workplace, specialization,
                   activity_status, is_archived, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (full_name, phone, workplace, specialization, 'Тёплый', 0, now, now))
            conn.commit()
            new_id = cur.lastrowid
            conn.close()
            self._send_json({'success': True, 'id': new_id})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_add_deal(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        service = (payload.get('service') or '').strip()
        deal_amount = payload.get('deal_amount') or 0
        client_id = payload.get('client_id') or None
        if not service:
            return self._send_json({'error': 'Укажите услугу'}, 400)
        if not client_id:
            return self._send_json({'error': 'Выберите клиента'}, 400)
        try:
            deal_amount = float(deal_amount) if deal_amount else 0
        except (ValueError, TypeError):
            deal_amount = 0
        try:
            client_id = int(client_id) if client_id else None
        except (ValueError, TypeError):
            client_id = None
        try:
            conn = get_conn()
            now = datetime.now().isoformat()
            today = date.today().isoformat()
            deal_status = payload.get('status', 'В работе')
            if deal_status not in ('В работе', 'Запланирована', 'Закрыта'):
                deal_status = 'В работе'
            cur = conn.execute(
                """INSERT INTO deals (client_id, service, deal_amount, status, manager_name,
                   opened_at, is_archived, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (client_id, service, deal_amount, deal_status, user['name'],
                 today, 0, now, now))
            conn.commit()
            new_id = cur.lastrowid
            # Update client status
            if client_id:
                conn.execute("UPDATE clients SET status='В работе', updated_at=? WHERE id=?", (now, client_id))
                conn.commit()
            conn.close()
            self._send_json({'success': True, 'id': new_id})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    def _api_add_reminder(self, payload):
        user = self._auth(payload)
        if not user:
            return self._send_json({'error': 'Unauthorized'}, 401)
        message = (payload.get('message') or '').strip()
        due_at = (payload.get('due_at') or '').strip()
        client_id = payload.get('client_id') or None
        if not client_id:
            return self._send_json({'error': 'Выберите клиента'}, 400)
        if not message:
            return self._send_json({'error': 'Укажите текст напоминания'}, 400)
        if not due_at:
            due_at = (datetime.now() + timedelta(hours=1)).isoformat()
        try:
            client_id = int(client_id) if client_id else 0
        except (ValueError, TypeError):
            client_id = 0
        status = payload.get('status', 'planned')
        activity_type = payload.get('activity_type', 'task')
        result_note = payload.get('result_note', '')
        completed_at = ''
        if status == 'completed':
            completed_at = datetime.now().isoformat()
        try:
            conn = get_conn()
            now = datetime.now().isoformat()
            cur = conn.execute(
                """INSERT INTO reminders (entity_type, entity_id, reminder_type, message, due_at, sent,
                   created_at, created_by_user_id, status, activity_type, completed_at, result_note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                ('client', client_id, 'custom', message, due_at, 0, now, user['telegram_id'],
                 status, activity_type, completed_at, result_note))
            conn.commit()
            new_id = cur.lastrowid
            conn.close()
            self._send_json({'success': True, 'id': new_id})
        except Exception as e:
            self._send_json({'error': str(e)}, 500)

    # ── Data fetcher ─────────────────────────────────────────────────────────

    def _fetch_data(self, user, period='month', date_from=None, date_to=None, scope='company'):
        d_from, d_to = get_period_dates(period, date_from, date_to)
        is_owner = user['role'] == 'owner' and scope == 'company'
        name = user['name']
        tid = user['telegram_id']
        logger.info(f"_fetch_data: user={name}, role={user['role']}, scope={scope}, is_owner={is_owner}, period={period}")
        conn = get_conn()
        try:
            # ── Clients ──
            if is_owner:
                all_clients = conn.execute("SELECT * FROM clients WHERE COALESCE(is_archived,0)=0").fetchall()
            else:
                all_clients = conn.execute("SELECT * FROM clients WHERE COALESCE(is_archived,0)=0 AND manager_name=?", (name,)).fetchall()
            all_clients = [dict(r) for r in all_clients]

            new_clients = [c for c in all_clients if c.get('created_at','') >= d_from]

            # ── Partners ──
            if is_owner:
                all_partners = conn.execute("SELECT * FROM partners WHERE COALESCE(is_archived,0)=0").fetchall()
            else:
                # Показываем партнёров, у которых есть клиенты данного менеджера
                all_partners = conn.execute(
                    """SELECT DISTINCT p.* FROM partners p
                       JOIN clients c ON c.partner_id=p.id
                       WHERE COALESCE(p.is_archived,0)=0 AND c.manager_name=?""",
                    (name,)
                ).fetchall()
            all_partners = [dict(r) for r in all_partners]
            new_partners = [p for p in all_partners if p.get('created_at','') >= d_from]

            # ── Deals ──
            if is_owner:
                all_deals = conn.execute("SELECT * FROM deals WHERE COALESCE(is_archived,0)=0").fetchall()
            else:
                all_deals = conn.execute("SELECT * FROM deals WHERE COALESCE(is_archived,0)=0 AND manager_name=?", (name,)).fetchall()
            all_deals = [dict(r) for r in all_deals]

            # Для фильтрации по периоду используем opened_at; если его нет — сделка попадает только в "Всё время"
            if period == 'all':
                period_deals = all_deals
            else:
                period_deals = [d for d in all_deals if d.get('opened_at') and d['opened_at'] >= d_from]
            closed_all = [d for d in all_deals if d.get('status') == 'Закрыта']
            closed_period = [d for d in period_deals if d.get('status') == 'Закрыта']
            revenue_total = sum(d.get('deal_amount') or 0 for d in closed_all)
            revenue_period = sum(d.get('deal_amount') or 0 for d in closed_period)

            # ── Leaderboard — all managers, even 0 ──
            # Seed with every manager seen across ALL deals and clients
            all_mgr_names = set()
            for d in all_deals:
                if d.get('manager_name'):
                    all_mgr_names.add(d['manager_name'])
            for c in all_clients:
                if c.get('manager_name'):
                    all_mgr_names.add(c['manager_name'])
            lb_raw = {m: {'revenue': 0, 'deals': 0, 'clients': 0} for m in all_mgr_names}
            # Count clients per manager
            for c in all_clients:
                m = c.get('manager_name')
                if m and m in lb_raw:
                    lb_raw[m]['clients'] += 1
            # Add period deal stats (only closed deals count in leaderboard)
            for d in period_deals:
                if d.get('status') != 'Закрыта':
                    continue
                mgr = d.get('manager_name') or ''
                if mgr not in lb_raw:
                    lb_raw[mgr] = {'revenue': 0, 'deals': 0, 'clients': 0}
                lb_raw[mgr]['deals'] += 1
                lb_raw[mgr]['revenue'] += d.get('deal_amount') or 0
            leaderboard = sorted(
                [{'name': k, 'revenue': v['revenue'], 'deals': v['deals'], 'clients': v['clients']}
                 for k, v in lb_raw.items() if k],
                key=lambda x: (x['revenue'], x['deals']), reverse=True
            )

            # ── Activities today (Dubai timezone UTC+4) ──
            from datetime import timezone as _tz
            _dubai = _tz(timedelta(hours=4))
            _now_d = datetime.now(_dubai)
            today_str = _now_d.strftime('%Y-%m-%d')
            tomorrow_str = (_now_d + timedelta(days=1)).strftime('%Y-%m-%d')
            two_weeks_ago = (_now_d - timedelta(days=14)).strftime('%Y-%m-%d')
            now_iso = _now_d.isoformat()
            _act_cols = "r.*, c.full_name as client_name, c.manager_name as manager"
            _act_join = "reminders r LEFT JOIN clients c ON r.entity_id=c.id"
            _mgr_filter = "" if is_owner else " AND c.manager_name=?"
            _mgr_params = [] if is_owner else [name]

            rem_today = conn.execute(
                f"SELECT {_act_cols} FROM {_act_join} WHERE r.status='planned' AND r.due_at>=? AND r.due_at<?{_mgr_filter} ORDER BY r.due_at ASC",
                [today_str, tomorrow_str] + _mgr_params
            ).fetchall()
            rem_upcoming = conn.execute(
                f"SELECT {_act_cols} FROM {_act_join} WHERE r.status='planned' AND r.due_at>=?{_mgr_filter} ORDER BY r.due_at ASC LIMIT 20",
                [tomorrow_str] + _mgr_params
            ).fetchall()
            # Просроченные за последние 2 недели (свежие)
            rem_overdue = conn.execute(
                f"SELECT {_act_cols} FROM {_act_join} WHERE r.status='planned' AND r.due_at<? AND r.due_at>=?{_mgr_filter} ORDER BY r.due_at DESC",
                [today_str, two_weeks_ago] + _mgr_params
            ).fetchall()
            # Старые просроченные (>2 недель) — только счётчик
            old_overdue_count = conn.execute(
                f"SELECT COUNT(*) FROM {_act_join} WHERE r.status='planned' AND r.due_at<?{_mgr_filter}",
                [two_weeks_ago] + _mgr_params
            ).fetchone()[0]
            rem_completed = conn.execute(
                f"SELECT {_act_cols} FROM {_act_join} WHERE r.status='completed'{_mgr_filter} ORDER BY r.completed_at DESC LIMIT 20",
                _mgr_params
            ).fetchall()

            activities_today = []
            for r in rem_today:
                d = dict(r)
                d['overdue'] = d.get('due_at', '') < now_iso
                activities_today.append(d)
            activities_overdue = [dict(r) for r in rem_overdue]
            activities_completed = [dict(r) for r in rem_completed]

            # ── Knowledge ──
            knowledge = conn.execute("SELECT * FROM knowledge_base ORDER BY category, created_at DESC").fetchall()

            # ── Latest partners (newest first) ──
            try:
                if is_owner:
                    latest_partners_q = conn.execute(
                        "SELECT * FROM partners WHERE COALESCE(is_archived,0)=0 ORDER BY created_at DESC LIMIT 6"
                    ).fetchall()
                else:
                    latest_partners_q = conn.execute(
                        """SELECT DISTINCT p.* FROM partners p
                           JOIN clients c ON c.partner_id=p.id
                           WHERE COALESCE(p.is_archived,0)=0 AND c.manager_name=?
                           ORDER BY p.created_at DESC LIMIT 6""",
                        (name,)
                    ).fetchall()
            except Exception as e:
                logger.error(f"latest_partners error: {e}")
                latest_partners_q = []

            # ── Latest clients (newest first, no period filter) ──
            try:
                if is_owner:
                    latest_clients_q = conn.execute(
                        "SELECT * FROM clients WHERE COALESCE(is_archived,0)=0 ORDER BY created_at DESC LIMIT 8"
                    ).fetchall()
                else:
                    latest_clients_q = conn.execute(
                        "SELECT * FROM clients WHERE COALESCE(is_archived,0)=0 AND manager_name=? ORDER BY created_at DESC LIMIT 8",
                        (name,)
                    ).fetchall()
            except Exception as e:
                logger.error(f"latest_clients error: {e}")
                latest_clients_q = []

            # ── Latest deals (newest first, no period filter) ──
            if is_owner:
                latest_deals_q = conn.execute(
                    "SELECT d.*, c.full_name as client_name FROM deals d LEFT JOIN clients c ON d.client_id=c.id WHERE COALESCE(d.is_archived,0)=0 ORDER BY COALESCE(d.opened_at, d.created_at) DESC LIMIT 15"
                ).fetchall()
            else:
                latest_deals_q = conn.execute(
                    "SELECT d.*, c.full_name as client_name FROM deals d LEFT JOIN clients c ON d.client_id=c.id WHERE COALESCE(d.is_archived,0)=0 AND d.manager_name=? ORDER BY COALESCE(d.opened_at, d.created_at) DESC LIMIT 15",
                    (name,)
                ).fetchall()

            # ── Planned deals: умный алгоритм с вероятностью сделки ──
            # Каждый клиент с запросом — потенциальная сделка. Вероятность рассчитывается
            # по сигналам: ключевые слова, бюджет, активность, next_step, источник.
            planned_deals_list = []
            _seen_clients = set()  # client_id → чтобы не дублировать
            try:
                import re
                from datetime import datetime as _pddt

                # ── Ключевые слова: конкретные сделки vs общие запросы ──
                # Конкретика: "покупаю виллу 3M$", "берём апартамент", "выходим на сделку"
                _KW_CONCRETE = re.compile(
                    r'покупа|берёт|берет|берём|берем|купи[лт]|выход.*на сделк|подпис|бронир|задаток|аванс'
                    r'|оформля|закрыва.*сделк|договор|сделка закр|одобрен|утвержд',
                    re.IGNORECASE
                )
                # Услуги Result.ae (описание потребности)
                _KW_SERVICE = re.compile(
                    r'покуп|прода|вилл|апартамент|пентхаус|таунхаус|недвижимост|квартир|дом\b|участ|объект'
                    r'|банк|счёт|счет|open.*account'
                    r'|виз[аеу]|резидент|ВНЖ|ПМЖ|golden.?visa|гражданств'
                    r'|инвестиц|pre.?ipo|preipo'
                    r'|аренд|страхов|ипотек|mortgage|лиценз|freezone|free.?zone|компани',
                    re.IGNORECASE
                )
                # Низкая конкретика
                _KW_VAGUE = re.compile(
                    r'консультац|вопрос|интерес|информац|узна|помо|переезд|reloc',
                    re.IGNORECASE
                )

                def _calc_probability(source, plan_text, budget, has_next_step,
                                      deal_mention_count, has_closed_deals, days_since_created,
                                      total_activities):
                    """
                    Вероятность сделки по стадиям (industry best practice):

                    Lead/Discovery (5-10%) — есть запрос, но нет конкретики
                    Qualification (15-25%) — есть бюджет, конкретный запрос, услуга
                    Proposal (30-45%) — активно обсуждаем, есть next_step, встречи
                    Negotiation (50-65%) — клиент подтвердил намерение, обсуждаем детали
                    Commitment (70-80%) — "берём", документы, оплата
                    """
                    prob = 0
                    txt = plan_text or ''

                    # ──── Базовый уровень по источнику (стадия) ────
                    if source == 'explicit':
                        prob = 20  # Менеджер записал план — это Qualification
                    elif source == 'deal':
                        prob = 25  # Есть сделка "Запланирована" — Qualification+
                    elif source == 'activity':
                        prob = 8   # Упоминание в активностях — Discovery
                    else:
                        prob = 5   # Просто initial_request — Lead

                    # ──── Конкретные сигналы «клиент берёт» → Commitment ────
                    if _KW_CONCRETE.search(txt):
                        prob += 25  # Переход к Negotiation/Commitment

                    # ──── Тип услуги — понятная конкретная услуга ────
                    if _KW_SERVICE.search(txt) and not _KW_CONCRETE.search(txt):
                        prob += 5   # Есть понятная услуга
                    elif _KW_VAGUE.search(txt):
                        prob += 2   # Очень общий запрос

                    # ──── Усиливающие факторы (каждый +3-5%) ────
                    if budget and budget > 0:
                        prob += 5   # Обозначен бюджет — серьёзнее
                    if has_next_step:
                        prob += 5   # Есть запланированный шаг — Proposal стадия

                    # ──── Активность (engagement) ────
                    if deal_mention_count >= 5:
                        prob += 10  # Очень активная работа → Negotiation
                    elif deal_mention_count >= 3:
                        prob += 7   # Регулярные обсуждения
                    elif deal_mention_count >= 1:
                        prob += 3   # Минимальная активность

                    if total_activities >= 5:
                        prob += 5   # Много взаимодействий
                    elif total_activities >= 3:
                        prob += 3

                    # ──── Еженедельное падение (decay) ────
                    # Каждую неделю без закрытия вероятность падает на 2%
                    if days_since_created is not None and days_since_created > 7:
                        weeks_open = days_since_created // 7
                        decay = weeks_open * 2  # -2% за каждую неделю
                        prob -= decay

                    # ──── Свежесть лида ────
                    if days_since_created is not None and days_since_created <= 7:
                        prob += 2   # Свежий лид — бонус первая неделя

                    # ──── Штрафы ────
                    if has_closed_deals:
                        prob -= 5   # Уже есть закрытые — допродажа менее вероятна
                    if not txt.strip():
                        prob -= 5   # Нет описания вообще

                    return max(5, min(75, prob))

                # ── Ключевые слова для определения типа услуги (для комиссии) ──
                _KW_REALESTATE = re.compile(
                    r'недвижимост|квартир|вилл|апартамент|пентхаус|таунхаус|дом\b|участ|объект'
                    r'|покуп.*недв|прода.*недв|аренд|ипотек|mortgage',
                    re.IGNORECASE
                )
                _KW_PREIPO = re.compile(
                    r'pre.?ipo|preipo|инвестиц.*pre|pre.*инвестиц',
                    re.IGNORECASE
                )
                # Фиксированные комиссии для услуг без процента от бюджета
                _FIXED_COMMISSIONS = {
                    'visa':    1830,   # Визы — фикс ~500 USD = 1830 AED
                    'account': 3660,   # Банковский счёт — фикс ~1000 USD = 3660 AED
                    'company': 10980,  # Открытие компании — фикс ~3000 USD = 10980 AED
                    'other':   1830,   # Прочее — фикс ~500 USD = 1830 AED
                }
                _KW_VISA = re.compile(r'виз[аеу]|резидент|ВНЖ|ПМЖ|golden.?visa|гражданств', re.IGNORECASE)
                _KW_ACCOUNT = re.compile(r'банк|счёт|счет|open.*account', re.IGNORECASE)
                _KW_COMPANY = re.compile(r'компани|лиценз|freezone|free.?zone', re.IGNORECASE)

                def _calc_commission(plan_text, budget):
                    """
                    Рассчитывает размер комиссии по типу услуги.
                    Недвижимость: 2% от бюджета (бюджет = стоимость объекта)
                    Pre-IPO/Инвестиции: 3% от бюджета (бюджет = сумма инвестиций)
                    Остальные услуги: бюджет = прямая комиссия (если указан),
                                      иначе фикс. суммы по типу услуги
                    Возвращает (commission_amount, commission_label)
                    """
                    txt = plan_text or ''
                    bdg = budget or 0

                    # Процентные комиссии (недвижимость / pre-IPO)
                    # Бюджет = стоимость объекта/инвестиции, комиссия = % от него
                    if _KW_REALESTATE.search(txt) and bdg > 0:
                        return bdg * 0.02, '2%'
                    if _KW_PREIPO.search(txt) and bdg > 0:
                        return bdg * 0.03, '3%'

                    # Для остальных услуг: бюджет = это и есть комиссия напрямую
                    if bdg > 0:
                        return bdg, 'прямая'

                    # Бюджет не указан — фиксированные комиссии по типу услуги
                    total_fix = 0
                    if _KW_VISA.search(txt):
                        total_fix += _FIXED_COMMISSIONS['visa']
                    if _KW_ACCOUNT.search(txt):
                        total_fix += _FIXED_COMMISSIONS['account']
                    if _KW_COMPANY.search(txt):
                        total_fix += _FIXED_COMMISSIONS['company']

                    if total_fix > 0:
                        return total_fix, 'фикс'

                    return _FIXED_COMMISSIONS['other'], 'фикс'

                mgr_filter = "" if is_owner else " AND c.manager_name=?"
                mgr_params = () if is_owner else (name,)

                # --- Получаем доп. данные для скоринга ---
                # Закрытые сделки по клиентам
                _closed_deal_clients = set()
                for row in conn.execute(
                    "SELECT DISTINCT client_id FROM deals WHERE status='Закрыта' AND COALESCE(is_archived,0)=0"
                ).fetchall():
                    _closed_deal_clients.add(row['client_id'])

                # Клиенты с открытыми (незакрытыми) сделками — у них сделки уже в работе
                _open_deal_clients = set()
                for row in conn.execute(
                    "SELECT DISTINCT client_id FROM deals WHERE status='В работе' AND COALESCE(is_archived,0)=0"
                ).fetchall():
                    _open_deal_clients.add(row['client_id'])

                # Предвычисляем deal_mention_count и total_activities для всех клиентов
                # (один раз, чтобы не делать N запросов)
                _deal_mentions = {}  # client_id → count упоминаний сделки
                _total_acts = {}     # client_id → общее кол-во активностей

                for row in conn.execute(
                    "SELECT entity_id, message FROM reminders WHERE entity_type='client'"
                ).fetchall():
                    cid = row['entity_id']
                    _total_acts[cid] = _total_acts.get(cid, 0) + 1
                    msg = row['message'] or ''
                    if _KW_SERVICE.search(msg) or _KW_CONCRETE.search(msg):
                        _deal_mentions[cid] = _deal_mentions.get(cid, 0) + 1

                for row in conn.execute(
                    "SELECT entity_id, note FROM touchpoints WHERE entity_type='client'"
                ).fetchall():
                    cid = row['entity_id']
                    _total_acts[cid] = _total_acts.get(cid, 0) + 1
                    note = row['note'] or ''
                    if _KW_SERVICE.search(note) or _KW_CONCRETE.search(note):
                        _deal_mentions[cid] = _deal_mentions.get(cid, 0) + 1

                now = _pddt.now()

                def _days_since(created_at_str):
                    try:
                        dt = _pddt.fromisoformat(created_at_str[:19])
                        return (now - dt).days
                    except Exception:
                        return None

                # --- 1. Клиенты с явно заполненным planned_deal (приоритет) ---
                pd_q = conn.execute(
                    f"""SELECT c.id, c.full_name, c.planned_deal, c.planned_deal_amount,
                              c.planned_deal_date, c.budget, c.manager_name,
                              c.next_step, c.next_step_date, c.created_at
                       FROM clients c
                       WHERE COALESCE(c.is_archived,0)=0
                         AND c.planned_deal IS NOT NULL AND c.planned_deal != ''
                         {mgr_filter}
                       ORDER BY c.planned_deal_date ASC, c.budget DESC""",
                    mgr_params
                ).fetchall()
                for row in pd_q:
                    r = dict(row)
                    cid = r['id']
                    _seen_clients.add(cid)
                    plan_text = r['planned_deal']
                    bdg = r.get('planned_deal_amount') or r.get('budget') or 0
                    prob = _calc_probability(
                        'explicit', plan_text, bdg,
                        bool(r.get('next_step')),
                        _deal_mentions.get(cid, 0),
                        cid in _closed_deal_clients,
                        _days_since(r.get('created_at', '')),
                        _total_acts.get(cid, 0)
                    )
                    comm, comm_label = _calc_commission(plan_text, bdg)
                    exp_comm = comm * prob / 100  # вероятностная комиссия
                    planned_deals_list.append({
                        'client_id': cid,
                        'client_name': r['full_name'] or '—',
                        'plan': plan_text,
                        'budget': bdg,
                        'probability': prob,
                        'commission': comm,
                        'commission_label': comm_label,
                        'expected_commission': round(exp_comm, 2),
                        'manager_name': r.get('manager_name', ''),
                        'next_step': r.get('next_step', ''),
                        'next_step_date': r.get('next_step_date', ''),
                        'due_at': r.get('planned_deal_date', ''),
                        'source': 'explicit',
                    })

                # --- 2. Сделки со статусом "Запланирована" ---
                deal_mgr_filter = "" if is_owner else " AND d.manager_name=?"
                deal_mgr_params = () if is_owner else (name,)
                planned_d_q = conn.execute(
                    f"""SELECT d.client_id, d.service, d.deal_amount, d.manager_name,
                              d.opened_at, c.full_name, c.next_step, c.next_step_date, c.budget, c.created_at
                       FROM deals d LEFT JOIN clients c ON d.client_id=c.id
                       WHERE COALESCE(d.is_archived,0)=0 AND d.status='Запланирована'
                         {deal_mgr_filter}
                       ORDER BY d.deal_amount DESC""",
                    deal_mgr_params
                ).fetchall()
                for row in planned_d_q:
                    r = dict(row)
                    cid = r.get('client_id')
                    if cid in _seen_clients:
                        continue
                    _seen_clients.add(cid)
                    svc = r.get('service', '')
                    bdg = r.get('deal_amount') or r.get('budget') or 0
                    prob = _calc_probability(
                        'deal', svc, bdg,
                        bool(r.get('next_step')),
                        _deal_mentions.get(cid, 0) if cid else 0,
                        cid in _closed_deal_clients if cid else False,
                        _days_since(r.get('created_at', '')),
                        _total_acts.get(cid, 0) if cid else 0
                    )
                    plan_txt_d = svc or 'Запланированная сделка'
                    comm, comm_label = _calc_commission(plan_txt_d, bdg)
                    exp_comm = comm * prob / 100
                    planned_deals_list.append({
                        'client_id': cid,
                        'client_name': r.get('full_name') or '—',
                        'plan': plan_txt_d,
                        'budget': bdg,
                        'probability': prob,
                        'commission': comm,
                        'commission_label': comm_label,
                        'expected_commission': round(exp_comm, 2),
                        'manager_name': r.get('manager_name', ''),
                        'next_step': r.get('next_step', ''),
                        'next_step_date': r.get('next_step_date', ''),
                        'due_at': r.get('opened_at', ''),
                        'source': 'deal',
                    })

                # --- 3. ВСЕ клиенты с initial_request (умный парсинг) ---
                # Берём всех, не только по ключевым словам — каждый запрос = потенциальная сделка
                all_cl_q = conn.execute(
                    f"""SELECT c.id, c.full_name, c.initial_request, c.additional_services,
                              c.budget, c.manager_name, c.next_step, c.next_step_date, c.created_at
                       FROM clients c
                       WHERE COALESCE(c.is_archived,0)=0
                         AND (c.planned_deal IS NULL OR c.planned_deal = '')
                         AND (c.initial_request IS NOT NULL AND c.initial_request != '')
                         {mgr_filter}
                       ORDER BY c.budget DESC, c.created_at DESC""",
                    mgr_params
                ).fetchall()
                for row in all_cl_q:
                    r = dict(row)
                    cid = r['id']
                    if cid in _seen_clients:
                        continue
                    # Пропускаем клиентов, у которых сделка уже "В работе"
                    if cid in _open_deal_clients:
                        continue
                    _seen_clients.add(cid)

                    # Собираем описание сделки из initial_request + additional_services
                    init_req = (r.get('initial_request') or '').strip()
                    add_svc = (r.get('additional_services') or '').strip()
                    plan_text = init_req
                    if add_svc and add_svc != init_req:
                        plan_text = f"{init_req} + {add_svc}" if init_req else add_svc

                    bdg = r.get('budget') or 0
                    prob = _calc_probability(
                        'request', plan_text, bdg,
                        bool(r.get('next_step')),
                        _deal_mentions.get(cid, 0),
                        cid in _closed_deal_clients,
                        _days_since(r.get('created_at', '')),
                        _total_acts.get(cid, 0)
                    )
                    comm, comm_label = _calc_commission(plan_text, bdg)
                    exp_comm = comm * prob / 100
                    planned_deals_list.append({
                        'client_id': cid,
                        'client_name': r['full_name'] or '—',
                        'plan': plan_text,
                        'budget': bdg,
                        'probability': prob,
                        'commission': comm,
                        'commission_label': comm_label,
                        'expected_commission': round(exp_comm, 2),
                        'manager_name': r.get('manager_name', ''),
                        'next_step': r.get('next_step', ''),
                        'next_step_date': r.get('next_step_date', ''),
                        'due_at': r.get('next_step_date', ''),
                        'source': 'request',
                    })

                # --- 4. Мониторинг активностей — упоминания сделок ---
                act_mgr_filter = "" if is_owner else " AND c.manager_name=?"
                act_mgr_params = () if is_owner else (name,)
                act_q = conn.execute(
                    f"""SELECT DISTINCT r.entity_id as client_id, c.full_name, c.budget,
                              c.manager_name, c.next_step, c.next_step_date, r.message, r.due_at, c.created_at
                       FROM reminders r
                       JOIN clients c ON r.entity_id=c.id AND r.entity_type='client'
                       WHERE r.status='planned' AND COALESCE(c.is_archived,0)=0
                         AND (c.planned_deal IS NULL OR c.planned_deal = '')
                         {act_mgr_filter}
                       ORDER BY r.due_at ASC""",
                    act_mgr_params
                ).fetchall()
                for row in act_q:
                    r = dict(row)
                    msg = r.get('message', '')
                    cid = r['client_id']
                    if cid in _seen_clients:
                        continue
                    # Только если в активности есть ключевые слова сделки
                    if not (_KW_SERVICE.search(msg) or _KW_CONCRETE.search(msg)):
                        continue
                    _seen_clients.add(cid)
                    bdg = r.get('budget') or 0
                    prob = _calc_probability(
                        'activity', msg, bdg,
                        bool(r.get('next_step')),
                        _deal_mentions.get(cid, 0),
                        cid in _closed_deal_clients,
                        _days_since(r.get('created_at', '')),
                        _total_acts.get(cid, 0)
                    )
                    plan_txt_a = msg[:120]
                    comm, comm_label = _calc_commission(plan_txt_a, bdg)
                    exp_comm = comm * prob / 100
                    planned_deals_list.append({
                        'client_id': cid,
                        'client_name': r.get('full_name') or '—',
                        'plan': plan_txt_a,
                        'budget': bdg,
                        'probability': prob,
                        'commission': comm,
                        'commission_label': comm_label,
                        'expected_commission': round(exp_comm, 2),
                        'manager_name': r.get('manager_name', ''),
                        'next_step': r.get('next_step', ''),
                        'next_step_date': r.get('next_step_date', ''),
                        'due_at': r.get('due_at', ''),
                        'source': 'activity',
                    })

                # Сортировка: по вероятности (высокая первая), затем по бюджету
                planned_deals_list.sort(key=lambda x: (-(x.get('probability') or 0), -(x.get('budget') or 0)))
                planned_deals_list = planned_deals_list[:50]

                # Суммарная вероятностная комиссия для KPI-карточки
                total_expected_commission = sum(p.get('expected_commission', 0) for p in planned_deals_list)
                total_pipeline_commission = sum(p.get('commission', 0) for p in planned_deals_list)
            except Exception as e:
                logger.error(f"planned_deals error: {e}", exc_info=True)
                planned_deals_list = []

            # ── Latest touchpoints (activity history, newest first) ──
            try:
                if is_owner:
                    latest_tp_q = conn.execute(
                        """SELECT t.*, c.full_name as client_name, c.manager_name as manager
                           FROM touchpoints t
                           LEFT JOIN clients c ON t.entity_id=c.id AND t.entity_type='client'
                           ORDER BY t.created_at DESC LIMIT 10"""
                    ).fetchall()
                else:
                    latest_tp_q = conn.execute(
                        """SELECT t.*, c.full_name as client_name, c.manager_name as manager
                           FROM touchpoints t
                           LEFT JOIN clients c ON t.entity_id=c.id AND t.entity_type='client'
                           WHERE c.manager_name=?
                           ORDER BY t.created_at DESC LIMIT 10""",
                        (name,)
                    ).fetchall()
            except Exception:
                latest_tp_q = []

            return {
                'kpis': {
                    'clients_total': len(all_clients),
                    'clients_period': len(new_clients),
                    'clients_delta': len(new_clients),
                    'partners_total': len(all_partners),
                    'partners_period': len(new_partners),
                    'partners_delta': len(new_partners),
                    'deals_active': len([d for d in all_deals if d.get('status') == 'В работе']),
                    'deals_period': len(period_deals),
                    'deals_delta': len(period_deals),
                    'revenue_total': revenue_total,
                    'revenue_period': revenue_period,
                    'expected_commission': round(total_expected_commission, 2),
                    'pipeline_commission': round(total_pipeline_commission, 2),
                    'is_all_time': period == 'all',
                },
                'activities_today': activities_today,
                'activities_upcoming': [dict(r) for r in rem_upcoming],
                'activities_overdue': activities_overdue,
                'old_overdue_count': old_overdue_count,
                'activities_completed': activities_completed,
                'leaderboard': leaderboard,
                'deals': sorted(period_deals, key=lambda x: x.get('opened_at') or x.get('created_at',''), reverse=True)[:20],
                'latest_clients': [dict(r) for r in latest_clients_q],
                'latest_partners': [dict(r) for r in latest_partners_q],
                'latest_deals': [dict(r) for r in latest_deals_q],
                'deals_planned': planned_deals_list,
                'latest_activities': [dict(r) for r in latest_tp_q],
                'knowledge': [dict(r) for r in knowledge],
                'period': {'from': d_from, 'to': d_to},
            }
        finally:
            conn.close()

    # ── Response helpers ─────────────────────────────────────────────────────

    def _send_json(self, data, code=200):
        body = json.dumps(data, ensure_ascii=False, default=str).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html, code=200):
        body = html.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(body)

    def _send_404(self):
        self._send_html('<h1>404</h1>', 404)

    def _error_page(self, code, title, message):
        return f"""<!DOCTYPE html><html><head><meta charset="UTF-8">
<style>body{{background:#050922;color:#E8EDF5;font-family:Manrope,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}}
.box{{text-align:center}}.code{{font-size:72px;font-weight:700;color:#FF8562}}.title{{font-size:24px;margin:8px 0}}.msg{{color:#8892A4;margin-top:8px}}</style>
</head><body><div class="box"><div class="code">{code}</div><div class="title">{title}</div><div class="msg">{message}</div></div></body></html>"""


# ── HTML Template ─────────────────────────────────────────────────────────────

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Result</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://unpkg.com/lucide@latest/dist/umd/lucide.js"></script>
<style>
*{margin:0;padding:0;box-sizing:border-box}
:root{
  --bg:#050922;--bg2:rgba(255,255,255,0.04);--bg3:rgba(255,255,255,0.07);
  --border:rgba(255,255,255,0.08);--border2:rgba(255,255,255,0.15);
  --coral:#FF8562;--coral-dim:rgba(255,133,98,0.12);--coral-glow:rgba(255,133,98,0.25);
  --teal:#62C584;--red:#F95D51;
  --t1:#E8EDF5;--t2:#8892A4;--t3:#4E5A70;
  --gold:#F5C842;--silver:#A0AEC0;--bronze:#CD8B4A;
  --r:16px;--r-sm:10px;--r-pill:100px;
  --shadow:0 4px 24px rgba(0,0,0,0.35);
}
html,body{height:100%;overflow:hidden;background:var(--bg);font-family:'Manrope',sans-serif;color:var(--t1)}
/* ── LAYOUT ── */
.app{display:flex;flex-direction:column;height:100vh}
.header{height:52px;padding:0 20px;display:flex;align-items:center;justify-content:space-between;
  border-bottom:1px solid var(--border);background:rgba(5,9,34,0.95);backdrop-filter:blur(20px);
  position:sticky;top:0;z-index:200;flex-shrink:0}
.main{flex:1;overflow:hidden;padding:14px 16px;display:flex;flex-direction:column;gap:12px}
.kpi-row{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;flex-shrink:0}
.grid{display:grid;grid-template-columns:1fr 1.4fr 1.4fr;grid-template-rows:1fr 1fr;gap:10px;flex:1;min-height:0}
.card-activities{grid-column:1;grid-row:1/3}
.card-leaderboard{grid-column:2;grid-row:1}
.card-deals{grid-column:2;grid-row:2}
.card-knowledge{grid-column:3;grid-row:1}
.card-nav-wrap{grid-column:3;grid-row:2;display:grid;grid-template-columns:1fr 1fr;gap:10px;min-height:0}
/* ── HEADER ── */
.logo{display:flex;align-items:center;gap:8px;font-size:17px;font-weight:800;letter-spacing:-0.3px}
.logo-dot{width:8px;height:8px;border-radius:50%;background:var(--coral);box-shadow:0 0 8px var(--coral)}
.filters{display:flex;gap:6px}
.chip{height:28px;padding:0 12px;border-radius:var(--r-pill);font-size:11px;font-weight:600;
  border:1px solid var(--border2);background:transparent;color:var(--t2);cursor:pointer;
  transition:all 150ms ease}
.chip:hover{color:var(--t1);border-color:rgba(255,255,255,0.3)}
.chip.active{background:var(--coral);border-color:var(--coral);color:#fff;box-shadow:0 2px 12px var(--coral-glow)}
.custom-range{display:flex;gap:4px;align-items:center;padding:2px 6px;border-radius:var(--r-sm);border:1px solid transparent;transition:all 200ms}
.custom-range.range-active{border-color:var(--coral);background:rgba(255,133,98,0.06);box-shadow:0 0 12px rgba(255,133,98,0.15)}
.date-input{height:28px;padding:0 8px;border-radius:var(--r-sm);border:1px solid var(--border2);
  background:var(--bg2);color:var(--t1);font-size:11px;font-family:inherit;width:110px;transition:all 200ms}
.date-input:focus{outline:2px solid var(--coral);border-color:var(--coral)}
/* ── SCOPE TOGGLE ── */
.scope-toggle{display:flex;background:var(--bg2);border:1px solid var(--border);border-radius:var(--r-pill);padding:2px;gap:2px}
.scope-btn{height:24px;padding:0 12px;border-radius:var(--r-pill);border:none;background:transparent;color:var(--t2);font-size:11px;font-weight:600;cursor:pointer;transition:all 150ms;white-space:nowrap}
.scope-btn.active{background:var(--coral);color:#fff;box-shadow:0 2px 8px var(--coral-glow)}
/* ── ADD FORM PANEL ── */
.add-form-overlay{position:fixed;inset:0;background:rgba(0,0,0,0.55);z-index:500;opacity:0;pointer-events:none;transition:opacity 200ms;display:flex;align-items:center;justify-content:center}
.add-form-overlay.open{opacity:1;pointer-events:auto}
.add-form-panel{background:rgba(10,15,40,0.97);backdrop-filter:blur(24px);border:1px solid var(--border2);border-radius:var(--r);padding:20px 24px;width:420px;max-width:95vw;max-height:85vh;overflow-y:auto;transform:translateY(20px);transition:transform 250ms;box-shadow:var(--shadow)}
.add-form-overlay.open .add-form-panel{transform:translateY(0)}
.add-form-title{font-size:16px;font-weight:700;margin-bottom:14px;display:flex;align-items:center;gap:8px}
.add-form-title i{color:var(--coral)}
.add-form-group{margin-bottom:10px}
.add-form-label{font-size:11px;font-weight:600;color:var(--t2);margin-bottom:3px;display:block}
.add-form-input{width:100%;height:34px;padding:0 10px;border-radius:var(--r-sm);border:1px solid var(--border2);background:var(--bg2);color:var(--t1);font-size:13px;font-family:inherit;transition:border-color 150ms}
.add-form-input:focus{outline:none;border-color:var(--coral)}
.add-form-input::placeholder{color:var(--t3)}
select.add-form-input{appearance:none;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%238892A4' stroke-width='2'%3E%3Cpath d='M6 9l6 6 6-6'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 10px center;padding-right:28px;cursor:pointer}
select.add-form-input option{background:var(--bg);color:var(--t1)}
.add-form-row{display:flex;gap:8px}
.add-form-row .add-form-group{flex:1}
.add-form-actions{display:flex;gap:8px;margin-top:14px;justify-content:flex-end}
.add-form-btn{height:34px;padding:0 18px;border-radius:var(--r-pill);border:none;font-size:12px;font-weight:600;cursor:pointer;transition:all 150ms;font-family:inherit}
.add-form-btn.primary{background:var(--coral);color:#fff;box-shadow:0 2px 12px var(--coral-glow)}
.add-form-btn.primary:hover{filter:brightness(1.1)}
.add-form-btn.secondary{background:var(--bg3);color:var(--t1);border:1px solid var(--border2)}
.add-form-btn.secondary:hover{background:var(--bg2)}
.add-form-btn:disabled{opacity:0.5;cursor:not-allowed}
/* ── BLOCK ADD BUTTON ── */
.card-add-btn{width:22px;height:22px;border-radius:50%;border:1.5px solid var(--coral);background:transparent;color:var(--coral);display:flex;align-items:center;justify-content:center;cursor:pointer;transition:all 150ms;flex-shrink:0}
.card-add-btn:hover{background:var(--coral);color:#fff;box-shadow:0 2px 8px var(--coral-glow)}
/* ── CUSTOM DATE ACTIVE ── */
.custom-range.range-active .date-input{border-color:var(--coral);background:rgba(255,133,98,0.08);color:var(--t1)}
.custom-range-label{font-size:10px;font-weight:600;color:var(--t3);padding:0 4px;display:flex;align-items:center;white-space:nowrap;transition:color 200ms}
.custom-range.range-active .custom-range-label{color:var(--coral)}
/* ── DEALS ROW ── */
.deals-row{height:38px;padding:0 14px;display:grid;grid-template-columns:1fr auto 90px;gap:8px;align-items:center;border-left:3px solid transparent;transition:background 150ms}
.deals-row:hover{background:var(--bg3);border-left-color:var(--coral)}
.deals-row-name{font-size:12px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--t1)}
.deals-row-amount{font-size:12px;font-weight:700;color:var(--coral)}
.deals-row-status{font-size:10px;color:var(--t2);text-align:right;white-space:nowrap}
/* ── MODAL MIN HEIGHT ── */
.modal-body{flex:1;overflow-y:auto;padding:16px 20px;min-height:240px}
.user-badge{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:600;color:var(--t2)}
.avatar{width:30px;height:30px;border-radius:50%;background:var(--coral-dim);border:1px solid var(--coral-glow);
  display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700;color:var(--coral)}
/* ── CARDS ── */
.card{background:var(--bg2);border:1px solid var(--border);border-radius:var(--r);
  backdrop-filter:blur(20px);box-shadow:var(--shadow);overflow:hidden;display:flex;flex-direction:column}
.card:hover{border-color:var(--border2);transition:border-color 200ms}
/* ── KPI ── */
.kpi-card{padding:16px 18px;cursor:default;transition:all 200ms ease}
.kpi-card:hover{transform:translateY(-1px);box-shadow:0 8px 32px rgba(0,0,0,0.4)}
.kpi-top{display:flex;align-items:center;gap:7px;margin-bottom:8px}
.kpi-icon{color:var(--t3);display:flex}
.kpi-label{font-size:10px;font-weight:600;color:var(--t2);text-transform:uppercase;letter-spacing:0.07em}
.kpi-value{font-size:36px;font-weight:800;letter-spacing:-1px;line-height:1;color:var(--t1)}
.kpi-delta{display:flex;align-items:center;gap:4px;margin-top:6px;font-size:11px;font-weight:600}
.delta-up{color:var(--teal)}.delta-down{color:var(--red)}.delta-neutral{color:var(--t3)}
/* ── CARD HEADER ── */
.card-header{height:40px;padding:0 16px;display:flex;align-items:center;justify-content:space-between;
  border-bottom:1px solid var(--border);flex-shrink:0}
.card-title{display:flex;align-items:center;gap:7px;font-size:10px;font-weight:600;
  color:var(--t2);text-transform:uppercase;letter-spacing:0.08em}
.card-title i{color:var(--coral)}
.tabs{display:flex;gap:2px}
.tab{height:24px;padding:0 10px;border-radius:6px;font-size:11px;font-weight:600;
  color:var(--t2);background:transparent;border:none;cursor:pointer;transition:all 150ms}
.tab.active{background:var(--coral-dim);color:var(--coral)}
.tab:hover:not(.active){color:var(--t1)}
/* ── ROWS ── */
.rows{flex:1;overflow-y:auto;overflow-x:hidden}
.rows::-webkit-scrollbar{width:3px}
.rows::-webkit-scrollbar-track{background:transparent}
.rows::-webkit-scrollbar-thumb{background:var(--border2);border-radius:2px}
.row{height:42px;padding:0 16px;display:grid;align-items:center;
  border-left:3px solid transparent;transition:all 150ms ease;cursor:pointer}
.row:hover{background:var(--bg3);border-left-color:var(--coral)}
.row.overdue{border-left-color:var(--red)!important}
.row-actions{display:flex;gap:4px;opacity:0;transition:opacity 150ms}
.row:hover .row-actions{opacity:1}
.icon-btn{width:26px;height:26px;border-radius:6px;border:none;background:transparent;
  cursor:pointer;display:flex;align-items:center;justify-content:center;color:var(--t2);transition:all 150ms}
.icon-btn:hover{background:var(--bg3);color:var(--coral)}
.icon-btn.done-btn:hover{color:var(--teal)}
.more-btn{margin:8px 16px;font-size:11px;font-weight:600;color:var(--coral);
  background:transparent;border:none;cursor:pointer;padding:4px 0}
.more-btn:hover{text-decoration:underline}
.empty-state{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;
  gap:8px;color:var(--t3);font-size:13px;padding:20px}
.empty-state i{color:var(--t3)}
/* ── LEADERBOARD ── */
.lb-row{height:46px;padding:0 16px;display:grid;grid-template-columns:28px 1fr auto auto;
  gap:10px;align-items:center;border-left:3px solid transparent}
.lb-row.rank-1{border-left-color:var(--gold);background:rgba(245,200,66,0.04)}
.lb-row.rank-2{border-left-color:var(--silver)}
.lb-row.rank-3{border-left-color:var(--bronze)}
.rank-badge{width:22px;height:22px;border-radius:50%;display:flex;align-items:center;justify-content:center;
  font-size:10px;font-weight:700}
.rank-1 .rank-badge{background:rgba(245,200,66,0.15);color:var(--gold)}
.rank-2 .rank-badge{background:rgba(160,174,192,0.15);color:var(--silver)}
.rank-3 .rank-badge{background:rgba(205,139,74,0.15);color:var(--bronze)}
.rank-n .rank-badge{background:var(--bg3);color:var(--t2)}
.lb-name{font-size:13px;font-weight:600;color:var(--t1)}
.lb-rev{font-size:13px;font-weight:700;color:var(--t1)}
.lb-deals{font-size:11px;color:var(--t2)}
/* ── KNOWLEDGE ── */
.kb-item{display:flex;align-items:center;gap:10px;padding:8px 16px;
  border-bottom:1px solid var(--border);transition:background 150ms}
.kb-item:hover{background:var(--bg3)}
.kb-cat-label{font-size:9px;font-weight:600;color:var(--t3);text-transform:uppercase;
  letter-spacing:0.08em;padding:6px 16px 2px}
.kb-name{font-size:13px;font-weight:500;color:var(--t1);flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kb-link{font-size:11px;color:var(--coral);text-decoration:none;white-space:nowrap}
.kb-link:hover{text-decoration:underline}
.kb-del{width:22px;height:22px;border-radius:4px;border:none;background:transparent;
  color:var(--t3);cursor:pointer;display:flex;align-items:center;justify-content:center}
.kb-del:hover{color:var(--red);background:rgba(249,93,81,0.1)}
.kb-add-form{display:flex;gap:6px;padding:8px 16px;border-top:1px solid var(--border)}
.kb-input{flex:1;height:28px;padding:0 10px;border-radius:var(--r-sm);border:1px solid var(--border2);
  background:var(--bg2);color:var(--t1);font-size:11px;font-family:inherit}
.kb-input:focus{outline:none;border-color:var(--coral)}
.kb-add-btn{height:28px;padding:0 12px;border-radius:var(--r-sm);border:none;
  background:var(--coral-dim);color:var(--coral);font-size:11px;font-weight:600;cursor:pointer}
.kb-add-btn:hover{background:var(--coral);color:#fff}
/* ── NAV BLOCK ── */
.nav-block{display:flex;flex-direction:column;gap:8px;padding:16px}
.nav-btn{height:46px;border-radius:var(--r-sm);border:1px solid var(--border2);
  background:var(--bg2);color:var(--t1);font-size:13px;font-weight:600;cursor:pointer;
  display:flex;align-items:center;gap:10px;padding:0 16px;transition:all 200ms ease;width:100%}
.nav-btn i{color:var(--coral)}
.nav-btn:hover{background:var(--coral-dim);border-color:var(--coral-glow);transform:translateY(-1px)}
.nav-btn.add{background:var(--coral-dim);border-color:rgba(255,133,98,0.3);color:var(--coral)}
.nav-btn.add:hover{background:var(--coral);color:#fff}
.nav-row{display:grid;grid-template-columns:1fr 1fr;gap:8px}
/* ── MODALS ── */
.modal-overlay{position:fixed;inset:0;background:rgba(5,9,34,0.8);backdrop-filter:blur(8px);
  z-index:300;display:flex;align-items:center;justify-content:center;
  opacity:0;pointer-events:none;transition:opacity 200ms}
.modal-overlay.open{opacity:1;pointer-events:auto}
.modal{width:100%;max-width:900px;max-height:85vh;background:#0a1128;border:1px solid var(--border2);
  border-radius:var(--r);display:flex;flex-direction:column;
  transform:translateY(30px) scale(0.97);transition:transform 250ms cubic-bezier(.16,1,.3,1)}
.modal-overlay.open .modal{transform:translateY(0) scale(1)}
.modal-head{height:52px;padding:0 20px;display:flex;align-items:center;justify-content:space-between;
  border-bottom:1px solid var(--border);flex-shrink:0}
.modal-title{font-size:15px;font-weight:700}
.modal-close{width:32px;height:32px;border-radius:8px;border:none;background:var(--bg3);
  color:var(--t2);cursor:pointer;display:flex;align-items:center;justify-content:center}
.modal-close:hover{color:var(--t1);background:var(--border2)}
.modal-body::-webkit-scrollbar{width:4px}
.modal-body::-webkit-scrollbar-thumb{background:var(--border2);border-radius:2px}
/* ── TABLE ── */
.search-bar{margin-bottom:12px;display:flex;gap:8px}
.search-input{flex:1;height:36px;padding:0 12px;border-radius:var(--r-sm);border:1px solid var(--border2);
  background:var(--bg2);color:var(--t1);font-size:13px;font-family:inherit}
.search-input:focus{outline:none;border-color:var(--coral)}
.data-table{width:100%;border-collapse:collapse;font-size:13px}
.data-table th{height:36px;padding:0 12px;text-align:left;font-size:10px;font-weight:600;
  color:var(--t2);text-transform:uppercase;letter-spacing:0.07em;border-bottom:1px solid var(--border)}
.data-table td{height:44px;padding:0 12px;border-bottom:1px solid rgba(255,255,255,0.04);
  color:var(--t1);vertical-align:middle}
.data-table tr:hover td{background:var(--bg3);cursor:pointer}
.badge{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:var(--r-pill);
  font-size:10px;font-weight:600}
.badge-active{background:rgba(98,197,132,0.15);color:var(--teal)}
.badge-potential{background:rgba(245,200,66,0.12);color:#F5C842}
.badge-new{background:rgba(255,133,98,0.12);color:var(--coral)}
.badge-work{background:rgba(99,149,255,0.12);color:#6395FF}
/* ── CLIENT CARD ── */
.client-card{display:grid;grid-template-columns:280px 1fr;gap:20px;min-height:400px}
.cc-left{display:flex;flex-direction:column;gap:12px}
.cc-right{display:flex;flex-direction:column;gap:12px}
.cc-name{font-size:22px;font-weight:800;letter-spacing:-0.5px}
.cc-field{display:flex;flex-direction:column;gap:2px}
.cc-label{font-size:10px;font-weight:600;color:var(--t2);text-transform:uppercase;letter-spacing:0.07em}
.cc-value{font-size:14px;color:var(--t1)}
.cc-value a{color:var(--coral);text-decoration:none}
.cc-value a:hover{text-decoration:underline}
.section-title{font-size:11px;font-weight:600;color:var(--t2);text-transform:uppercase;
  letter-spacing:0.08em;margin-bottom:8px;display:flex;align-items:center;gap:6px}
.activity-item{padding:10px 0;border-bottom:1px solid var(--border);display:flex;flex-direction:column;gap:3px}
.activity-action{font-size:13px;font-weight:600;color:var(--t1)}
.activity-date{font-size:11px;color:var(--t2)}
.deal-item{padding:10px 12px;background:var(--bg2);border-radius:var(--r-sm);margin-bottom:6px;
  display:flex;align-items:center;justify-content:space-between}
.deal-service{font-size:13px;font-weight:600}
.deal-amount{font-size:14px;font-weight:700;color:var(--coral)}
/* ── BREADCRUMB ── */
.breadcrumb{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--t2);margin-bottom:16px}
.breadcrumb a{color:var(--t2);text-decoration:none;cursor:pointer}
.breadcrumb a:hover{color:var(--coral)}
.breadcrumb-sep{color:var(--t3)}
/* ── STATUS SELECT ── */
.status-select{height:26px;padding:0 8px;border-radius:var(--r-pill);border:1px solid var(--border2);
  background:var(--bg2);color:var(--t1);font-size:11px;font-family:inherit;cursor:pointer}
.status-select:focus{outline:none;border-color:var(--coral)}
/* ── SPINNER ── */
@keyframes spin{to{transform:rotate(360deg)}}
.spinner{width:20px;height:20px;border:2px solid var(--border2);border-top-color:var(--coral);
  border-radius:50%;animation:spin 0.8s linear infinite}
/* ── COUNT UP ── */
@keyframes fadeUp{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:translateY(0)}}
.card{animation:fadeUp 0.4s ease both}
.kpi-card:nth-child(1){animation-delay:0ms}
.kpi-card:nth-child(2){animation-delay:60ms}
.kpi-card:nth-child(3){animation-delay:120ms}
.kpi-card:nth-child(4){animation-delay:180ms}
.kpi-card:nth-child(5){animation-delay:240ms}

/* ── MOBILE RESPONSIVE ────────────────────────────────────────────────── */

/* Tablet: ≤1024px */
@media (max-width:1024px){
  .kpi-value{font-size:28px}
  .grid{grid-template-columns:1fr 1fr;grid-template-rows:auto auto auto}
  .card-activities{grid-column:1/3;grid-row:1;max-height:260px}
  .card-leaderboard{grid-column:1;grid-row:2}
  .card-deals{grid-column:2;grid-row:2}
  .card-knowledge{grid-column:1;grid-row:3}
  .card-nav-wrap{grid-column:2;grid-row:3}
  .main{padding:10px 12px;gap:10px}
}

/* Mobile: ≤768px */
@media (max-width:768px){
  html,body{overflow:auto!important;height:auto}
  .app{height:auto;min-height:100vh}
  .main{overflow:visible;padding:10px 10px 24px;gap:10px;flex-direction:column}

  /* Header stacks on mobile */
  .header{height:auto;flex-wrap:wrap;padding:10px 12px;gap:8px}
  .filters{order:3;width:100%;padding-bottom:4px;gap:4px;flex-wrap:wrap}
  .filters .chip{flex:0 0 auto;font-size:10px;height:26px;padding:0 8px;white-space:nowrap}
  .custom-range{flex-shrink:0}
  .date-input{width:90px}
  .user-badge span{display:none}

  /* KPI: 2 columns */
  .kpi-row{grid-template-columns:1fr 1fr;gap:8px}
  .kpi-value{font-size:26px;letter-spacing:-0.5px}
  .kpi-card{padding:12px 14px}

  /* Grid: single column */
  .grid{grid-template-columns:1fr!important;grid-template-rows:auto!important;gap:10px}
  .card-activities,.card-leaderboard,.card-deals,.card-knowledge,.card-nav-wrap{
    grid-column:1!important;grid-row:auto!important;min-height:200px;max-height:280px}
  .card-nav-wrap{grid-template-columns:1fr!important;max-height:none!important}
  .scope-btn span{display:none}
  .scope-toggle{gap:1px}

  /* Modal: full screen */
  .modal-overlay{align-items:flex-end}
  .modal{max-width:100%;max-height:92vh;border-radius:var(--r) var(--r) 0 0}

  /* Client/Partner card: single column */
  .client-card{grid-template-columns:1fr;min-height:auto}
  .cc-left,.cc-right{gap:10px}

  /* Nav buttons: full width grid */
  .nav-row{grid-template-columns:1fr 1fr}
  .nav-btn{height:42px;font-size:12px}

  /* Leaderboard row */
  .lb-row{grid-template-columns:24px 1fr auto auto;gap:8px}

  /* Knowledge add form stack */
  .kb-add-form{flex-wrap:wrap}
  .kb-input{min-width:0;flex:1 1 calc(50% - 6px)}

  /* Table horizontal scroll */
  .modal-body .data-table{min-width:520px}
  .modal-body{overflow-x:auto}
}

/* Small phone: ≤480px */
@media (max-width:480px){
  .kpi-row{grid-template-columns:1fr 1fr}
  .kpi-value{font-size:22px}
  .kpi-label{font-size:9px}
  .kpi-card{padding:10px 12px}
  .header{padding:8px 10px}
  .logo{font-size:15px}
  .chip{height:24px;padding:0 7px;font-size:9px}
  .nav-row{grid-template-columns:1fr}
  .nav-btn{height:44px}
  .grid > .card{max-height:260px}
  .modal{max-height:95vh}
  .client-card{gap:12px}
  .cc-name{font-size:18px}
  .cc-value{font-size:13px}
  .date-input{width:80px}
}
</style>
</head>
<body>
<div class="app">

<!-- HEADER -->
<header class="header">
  <div class="logo"><span class="logo-dot"></span>Result</div>
  <div class="filters">
    <button class="chip active" data-period="all" onclick="setFilter('all')">Всё время</button>
    <button class="chip" data-period="ytd" onclick="setFilter('ytd')">С нач. года</button>
    <button class="chip" data-period="week" onclick="setFilter('week')">1 нед</button>
    <button class="chip" data-period="month" onclick="setFilter('month')">Месяц</button>
    <button class="chip" data-period="quarter" onclick="setFilter('quarter')">3 мес</button>
    <button class="chip" data-period="year" onclick="setFilter('year')">Год</button>
    <div class="custom-range" id="customRangeWrap">
      <span class="custom-range-label">c / по</span>
      <input type="date" class="date-input" id="dateFrom" onchange="setCustomFilter()">
      <span style="color:var(--t3);font-size:11px">—</span>
      <input type="date" class="date-input" id="dateTo" onchange="setCustomFilter()">
    </div>
  </div>
  <div style="display:flex;align-items:center;gap:10px">
    <div class="scope-toggle" id="scopeToggle" style="display:none">
      <button class="scope-btn active" id="scope-company" onclick="setScope('company')">Компания</button>
      <button class="scope-btn" id="scope-me" onclick="setScope('me')">Я</button>
    </div>
    <div class="user-badge">
      <div class="avatar" id="userAvatar">A</div>
      <span id="userName">__USER_NAME__</span>
    </div>
  </div>
</header>

<!-- MAIN -->
<main class="main">

  <!-- KPI ROW -->
  <div class="kpi-row">
    <div class="card kpi-card">
      <div class="kpi-top"><span class="kpi-icon"><i data-lucide="users" size="14"></i></span><span class="kpi-label">Клиентов</span></div>
      <div class="kpi-value" id="kpi-clients">—</div>
      <div class="kpi-delta" id="kpi-clients-delta"><span class="delta-neutral">—</span></div>
    </div>
    <div class="card kpi-card">
      <div class="kpi-top"><span class="kpi-icon"><i data-lucide="handshake" size="14"></i></span><span class="kpi-label">Партнёров</span></div>
      <div class="kpi-value" id="kpi-partners">—</div>
      <div class="kpi-delta" id="kpi-partners-delta"><span class="delta-neutral">—</span></div>
    </div>
    <div class="card kpi-card">
      <div class="kpi-top"><span class="kpi-icon"><i data-lucide="trending-up" size="14"></i></span><span class="kpi-label">Сделок</span></div>
      <div class="kpi-value" id="kpi-deals">—</div>
      <div class="kpi-delta" id="kpi-deals-delta"><span class="delta-neutral">—</span></div>
    </div>
    <div class="card kpi-card">
      <div class="kpi-top"><span class="kpi-icon"><i data-lucide="banknote" size="14"></i></span><span class="kpi-label">Выручка</span></div>
      <div class="kpi-value" id="kpi-revenue">—</div>
      <div class="kpi-delta" id="kpi-revenue-delta"><span class="delta-neutral">—</span></div>
    </div>
    <div class="card kpi-card">
      <div class="kpi-top"><span class="kpi-icon"><i data-lucide="target" size="14"></i></span><span class="kpi-label">План. выручка</span></div>
      <div class="kpi-value" id="kpi-expected-commission" style="color:#fbbf24">—</div>
      <div class="kpi-delta" id="kpi-expected-commission-delta"><span class="delta-neutral">—</span></div>
    </div>
  </div>

  <!-- GRID 3-col -->
  <div class="grid">

    <!-- BLOCK 1: Activities (col 1, spans 2 rows) -->
    <div class="card card-activities">
      <div class="card-header">
        <div class="card-title"><i data-lucide="bell" size="13"></i>Активности</div>
        <div style="display:flex;align-items:center;gap:6px">
          <button class="card-add-btn" onclick="openAddForm('reminder')" title="Добавить напоминание"><i data-lucide="plus" size="13"></i></button>
          <div class="tabs">
            <button class="tab active" id="tab-today" onclick="switchTab('today')">Сегодня</button>
            <button class="tab" id="tab-upcoming" onclick="switchTab('upcoming')">Планы</button>
            <button class="tab" id="tab-overdue" onclick="switchTab('overdue')">Просрочено</button>
            <button class="tab" id="tab-completed" onclick="switchTab('completed')">Завершено</button>
          </div>
        </div>
      </div>
      <div class="rows" id="activities-list"></div>
    </div>

    <!-- BLOCK 2: Leaderboard (col 2, row 1) -->
    <div class="card card-leaderboard">
      <div class="card-header">
        <div class="card-title"><i data-lucide="trophy" size="13"></i>Рейтинг команды</div>
        <span style="font-size:10px;color:var(--t3)" id="lb-period-label">за период</span>
      </div>
      <div class="rows" id="leaderboard-list"></div>
    </div>

    <!-- BLOCK 3: Deals (col 2, row 2) -->
    <div class="card card-deals">
      <div class="card-header">
        <div class="card-title"><i data-lucide="briefcase" size="13"></i>Сделки</div>
        <div style="display:flex;align-items:center;gap:6px">
          <button class="card-add-btn" onclick="openAddForm('deal')" title="Добавить сделку"><i data-lucide="plus" size="13"></i></button>
          <div class="tabs">
            <button class="tab active" id="tab-deals-latest" onclick="switchDealsTab('latest')">Последние</button>
            <button class="tab" id="tab-deals-period" onclick="switchDealsTab('period')">За период</button>
            <button class="tab" id="tab-deals-planned" onclick="switchDealsTab('planned')">Запланированные</button>
          </div>
        </div>
      </div>
      <div class="rows" id="deals-list"></div>
    </div>

    <!-- BLOCK 4: Knowledge Base (col 3, row 1) -->
    <div class="card card-knowledge">
      <div class="card-header">
        <div class="card-title"><i data-lucide="folder-open" size="13"></i>База знаний</div>
      </div>
      <div class="rows" id="knowledge-list" style="flex:1"></div>
      <div class="kb-add-form">
        <input class="kb-input" id="kb-name" placeholder="Название">
        <input class="kb-input" id="kb-url" placeholder="https://...">
        <select class="kb-input" id="kb-cat" style="width:auto">
          <option>Недвижимость</option><option>PreIPO</option><option>Визы</option>
          <option>Банкинг</option><option>Разное</option>
        </select>
        <button class="kb-add-btn" onclick="addKnowledge()">+</button>
      </div>
    </div>

    <!-- BLOCK 5: Clients + Partners (col 3, row 2) — two separate blocks -->
    <div class="card-nav-wrap">
      <div class="card" style="display:flex;flex-direction:column;overflow:hidden">
        <div class="card-header">
          <div class="card-title"><i data-lucide="users" size="13"></i>Клиенты</div>
          <button class="card-add-btn" onclick="openAddForm('client')" title="Добавить клиента"><i data-lucide="plus" size="13"></i></button>
        </div>
        <div style="padding:6px 10px;flex-shrink:0">
          <button class="nav-btn" onclick="openModal('clients')" style="width:100%"><i data-lucide="list" size="14"></i>Все клиенты</button>
        </div>
        <div style="flex:1;overflow-y:auto;padding:2px 10px 8px" id="nav-clients-list"></div>
      </div>
      <div class="card" style="display:flex;flex-direction:column;overflow:hidden">
        <div class="card-header">
          <div class="card-title"><i data-lucide="handshake" size="13"></i>Партнёры</div>
          <button class="card-add-btn" onclick="openAddForm('partner')" title="Добавить партнёра"><i data-lucide="plus" size="13"></i></button>
        </div>
        <div style="padding:6px 10px;flex-shrink:0">
          <button class="nav-btn" onclick="openModal('partners')" style="width:100%"><i data-lucide="list" size="14"></i>Все партнёры</button>
        </div>
        <div style="flex:1;overflow-y:auto;padding:2px 10px 8px" id="nav-partners-list"></div>
      </div>
    </div>

  </div>
</main>
</div>

<!-- MODAL: CLIENTS -->
<div class="modal-overlay" id="modal-clients">
  <div class="modal">
    <div class="modal-head">
      <span class="modal-title" id="modal-clients-title">Клиенты</span>
      <button class="modal-close" onclick="closeModal('clients')"><i data-lucide="x" size="16"></i></button>
    </div>
    <div class="modal-body">
      <div class="search-bar">
        <input class="search-input" placeholder="🔍 Поиск по имени..." id="search-clients" oninput="filterClients()">
      </div>
      <table class="data-table">
        <thead><tr>
          <th>Имя</th><th>Телефон</th><th>Запрос</th><th>Бюджет</th><th>Статус</th><th>Менеджер</th>
        </tr></thead>
        <tbody id="clients-tbody"></tbody>
      </table>
    </div>
  </div>
</div>

<!-- MODAL: PARTNERS -->
<div class="modal-overlay" id="modal-partners">
  <div class="modal">
    <div class="modal-head">
      <span class="modal-title" id="modal-partners-title">Партнёры</span>
      <button class="modal-close" onclick="closeModal('partners')"><i data-lucide="x" size="16"></i></button>
    </div>
    <div class="modal-body">
      <div class="search-bar">
        <input class="search-input" placeholder="🔍 Поиск по имени..." id="search-partners" oninput="filterPartners()">
      </div>
      <table class="data-table">
        <thead><tr>
          <th>Имя</th><th>Телефон</th><th>Компания</th><th>Клиентов</th><th>Статус</th>
        </tr></thead>
        <tbody id="partners-tbody"></tbody>
      </table>
    </div>
  </div>
</div>

<!-- MODAL: CLIENT DETAIL -->
<div class="modal-overlay" id="modal-client-detail">
  <div class="modal" style="max-width:860px">
    <div class="modal-head">
      <span class="modal-title" id="client-detail-title">Клиент</span>
      <div style="display:flex;align-items:center;gap:6px">
        <button onclick="openClientAddDeal()" title="Добавить сделку" style="width:32px;height:32px;border-radius:8px;border:none;background:var(--bg3);color:var(--teal);cursor:pointer;display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:700" onmouseover="this.style.background='var(--border2)'" onmouseout="this.style.background='var(--bg3)'"><i data-lucide="dollar-sign" size="14"></i><span style="font-size:10px;position:relative;top:-4px;left:-2px">+</span></button>
        <button onclick="openClientAddActivity()" title="Добавить активность" style="width:32px;height:32px;border-radius:8px;border:none;background:var(--bg3);color:var(--coral);cursor:pointer;display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:700" onmouseover="this.style.background='var(--border2)'" onmouseout="this.style.background='var(--bg3)'"><i data-lucide="calendar-plus" size="14"></i></button>
        <button class="modal-close" onclick="closeModal('client-detail')"><i data-lucide="x" size="16"></i></button>
      </div>
    </div>
    <div class="modal-body" id="client-detail-body"></div>
  </div>
</div>

<!-- MODAL: PARTNER DETAIL -->
<div class="modal-overlay" id="modal-partner-detail">
  <div class="modal" style="max-width:860px">
    <div class="modal-head">
      <span class="modal-title" id="partner-detail-title">Партнёр</span>
      <button class="modal-close" onclick="closeModal('partner-detail')"><i data-lucide="x" size="16"></i></button>
    </div>
    <div class="modal-body" id="partner-detail-body"></div>
  </div>
</div>

<!-- ADD FORM: Universal overlay -->
<div class="add-form-overlay" id="addFormOverlay" onclick="if(event.target===this)closeAddForm()">
  <div class="add-form-panel" id="addFormPanel"></div>
</div>

<script>
const TOKEN = '__TOKEN__';
const ROLE = '__USER_ROLE__';
const UNAME = '__USER_NAME__';
const API_BASE = '__API_BASE__';

let currentPeriod = 'all';
let customFrom = '', customTo = '';
let currentTab = 'today';
let currentDealsTab = 'latest';
let currentScope = 'company';
let cachedData = null;
let allClients = [], allPartners = [];

// ── Init ────────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  lucide.createIcons();
  document.getElementById('userAvatar').textContent = UNAME.charAt(0).toUpperCase();
  document.getElementById('userName').textContent = UNAME;
  if (ROLE === 'owner') {
    document.getElementById('scopeToggle').style.display = 'flex';
  }
  // Синхронизируем подсветку кнопок фильтра с JS переменной
  document.querySelectorAll('.chip[data-period]').forEach(c => c.classList.toggle('active', c.dataset.period === currentPeriod));
  loadData();
});

// ── Filters ─────────────────────────────────────────────────────────────────
function setScope(scope) {
  currentScope = scope;
  document.getElementById('scope-company').classList.toggle('active', scope === 'company');
  document.getElementById('scope-me').classList.toggle('active', scope === 'me');
  loadData();
}

function setFilter(period) {
  currentPeriod = period;
  customFrom = ''; customTo = '';
  document.getElementById('customRangeWrap').classList.remove('range-active');
  document.querySelectorAll('.chip[data-period]').forEach(c => c.classList.toggle('active', c.dataset.period === period));
  updatePeriodLabel();
  loadData();
}

function setCustomFilter() {
  const f = document.getElementById('dateFrom').value;
  const t = document.getElementById('dateTo').value;
  if (!f || !t) return;
  customFrom = f; customTo = t;
  currentPeriod = 'custom';
  document.querySelectorAll('.chip[data-period]').forEach(c => c.classList.remove('active'));
  document.getElementById('customRangeWrap').classList.add('range-active');
  updatePeriodLabel();
  loadData();
}

function updatePeriodLabel() {
  const labels = {all:'за всё время', ytd:'с начала года', week:'1 неделя', month:'с начала месяца', quarter:'3 месяца', year:'за год', custom:`${customFrom} — ${customTo}`};
  const el = document.getElementById('period-display');
  if (el) el.textContent = labels[currentPeriod] || '';
}

// ── Load Data ────────────────────────────────────────────────────────────────
function showLoadError() {
  const msg = `<div class="empty-state" style="padding:16px;flex-direction:column;gap:6px">
    <i data-lucide="wifi-off" size="28" style="color:var(--red)"></i>
    <span style="color:var(--red);font-weight:600">Нет соединения с сервером</span>
    <span style="font-size:11px;color:var(--t3)">Запустите бота и обновите страницу</span>
    <button onclick="loadData()" style="margin-top:4px;height:28px;padding:0 14px;border-radius:var(--r-pill);border:1px solid var(--border2);background:var(--bg2);color:var(--t1);font-size:11px;cursor:pointer">Повторить</button>
  </div>`;
  ['activities-list','leaderboard-list','deals-list','knowledge-list','nav-clients-list','nav-partners-list'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.innerHTML = msg;
  });
  ['kpi-clients','kpi-partners','kpi-deals','kpi-revenue','kpi-expected-commission'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.textContent = '—';
  });
  lucide.createIcons();
}

async function loadData() {
  let url = `${API_BASE}/api/data?token=${TOKEN}&period=${currentPeriod}&scope=${currentScope}`;
  if (currentPeriod === 'custom' && customFrom && customTo) {
    url += `&date_from=${customFrom}&date_to=${customTo}`;
  }
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    cachedData = data;
    renderKPIs(data.kpis);
    renderActivities(data);
    renderLeaderboard(data.leaderboard, data.period);
    renderDealsBlock(data);
    renderNavRecent(data);
    renderKnowledge(data.knowledge);
    lucide.createIcons();
  } catch(e) {
    console.error('loadData error:', e);
    showLoadError();
  }
}

// ── KPIs ─────────────────────────────────────────────────────────────────────
function renderKPIs(k) {
  // Бэкенд возвращает *_period уже отфильтрованные по выбранному периоду
  // Для "Всё время" period_values = total_values (бэкенд возвращает всё)
  countUp('kpi-clients', k.clients_period != null ? k.clients_period : k.clients_total);
  countUp('kpi-partners', k.partners_period != null ? k.partners_period : k.partners_total);
  countUp('kpi-deals', k.deals_period != null ? k.deals_period : k.deals_active);
  countUp('kpi-revenue', k.revenue_period != null ? k.revenue_period : k.revenue_total, true);
  countUp('kpi-expected-commission', k.expected_commission || 0, true);
  const periodLabel = currentPeriod === 'all' ? 'всего' : 'за период';
  setDelta('kpi-clients-delta', k.clients_delta, periodLabel);
  setDelta('kpi-partners-delta', k.partners_delta, periodLabel);
  setDelta('kpi-deals-delta', k.deals_delta, periodLabel);
  setDelta('kpi-revenue-delta', k.revenue_period != null ? k.revenue_period : k.revenue_total, periodLabel, true);
  setDelta('kpi-expected-commission-delta', k.pipeline_commission || 0, 'полная комиссия', true);
}

function setDelta(elId, val, label, isMoney=false) {
  const el = document.getElementById(elId);
  if (!el) return;
  const display = isMoney ? formatMoney(val) : val;
  const cls = val > 0 ? 'delta-up' : val < 0 ? 'delta-down' : 'delta-neutral';
  const arrow = val > 0 ? '↑' : val < 0 ? '↓' : '→';
  el.innerHTML = `<span class="${cls}">${arrow} ${display} ${label}</span>`;
}

function countUp(elId, target, isMoney=false) {
  const el = document.getElementById(elId);
  if (!el) return;
  const start = 0, duration = 700, startTime = performance.now();
  function update(now) {
    const p = Math.min((now - startTime) / duration, 1);
    const eased = 1 - Math.pow(1-p, 3);
    const val = Math.round(start + (target - start) * eased);
    el.textContent = isMoney ? formatMoney(val) : val.toLocaleString('ru');
    if (p < 1) requestAnimationFrame(update);
  }
  requestAnimationFrame(update);
}

function formatMoney(n) {
  if (n >= 1000000) return (n/1000000).toFixed(1) + 'M د.إ';
  if (n >= 1000) return Math.round(n/1000) + 'K د.إ';
  return n.toLocaleString('ru') + ' د.إ';
}

// ── Activities ───────────────────────────────────────────────────────────────
const actTypeIcons = {call:'phone',meeting:'users',email:'mail',task:'check-square',note:'file-text'};
const actTypeLabels = {call:'Звонок',meeting:'Встреча',email:'Email',task:'Задача',note:'Заметка'};
let expandedActivityId = null;

function switchTab(tab) {
  currentTab = tab;
  ['today','upcoming','overdue','completed'].forEach(t => {
    const btn = document.getElementById('tab-'+t);
    if(btn) btn.classList.toggle('active', tab===t);
  });
  expandedActivityId = null;
  if (cachedData) renderActivities(cachedData);
  lucide.createIcons();
}

function switchDealsTab(tab) {
  currentDealsTab = tab;
  ['latest','period','planned'].forEach(t => {
    const btn = document.getElementById('tab-deals-'+t);
    if(btn) btn.classList.toggle('active', tab===t);
  });
  if (cachedData) renderDealsBlock(cachedData);
  lucide.createIcons();
}

function _actIcon(type) {
  return actTypeIcons[type] || 'check-square';
}

function _actTypeEmoji(type) {
  const m = {call:'📞',meeting:'👥',email:'✉️',task:'✅',note:'📝'};
  return m[type] || '📋';
}

function _actTimeLabel(dueAt) {
  if (!dueAt) return '';
  const d = new Date(dueAt.replace(' ','T'));
  const now = new Date();
  const today = new Date(now.getFullYear(),now.getMonth(),now.getDate());
  const tomorrow = new Date(today); tomorrow.setDate(today.getDate()+1);
  const target = new Date(d.getFullYear(),d.getMonth(),d.getDate());
  const time = dueAt.substring(11,16);
  if (target.getTime() === today.getTime()) return time ? 'Сегодня '+time : 'Сегодня';
  if (target.getTime() === tomorrow.getTime()) return time ? 'Завтра '+time : 'Завтра';
  const days = ['Вс','Пн','Вт','Ср','Чт','Пт','Сб'];
  const diff = Math.floor((target-today)/(86400000));
  if (diff > 0 && diff < 7) return days[d.getDay()]+' '+time;
  return dueAt.substring(5,10).replace('-','.')+' '+time;
}

function _actRow(r, isCompleted) {
  const clientName = r.client_name || '—';
  const msgText = r.message || '';
  const mgr = (currentScope==='company' && r.manager) ? r.manager.split(' ')[0] : '';
  const typeLabel = actTypeLabels[r.activity_type] || '';
  const isOverdue = !isCompleted && r.due_at && r.due_at < new Date().toISOString();
  const isExpanded = expandedActivityId === r.id;
  const hasClient = r.entity_type === 'client' && r.entity_id;
  const clientLink = hasClient
    ? `<a onclick="event.stopPropagation();openClientCard(${r.entity_id})" style="color:var(--t1);cursor:pointer;text-decoration:none">${esc(clientName)}</a>`
    : `<span style="color:var(--t2)">${esc(clientName)}</span>`;

  const timeTxt = isCompleted ? (r.completed_at||'').substring(0,16).replace('T',' ') : _actTimeLabel(r.due_at);
  const dateColor = isCompleted ? 'color:var(--teal)' : (isOverdue ? 'color:var(--coral);font-weight:600' : 'color:var(--t3)');
  const msgColor = isCompleted ? 'color:var(--t2)' : 'color:var(--coral)';

  let html = `<div class="act-item${isExpanded ? ' act-expanded' : ''}" onclick="toggleActivity(${r.id})" style="cursor:pointer;padding:8px 12px;border-radius:6px;transition:all 150ms;margin-bottom:1px;${isExpanded ? 'background:var(--bg3);' : ''}" onmouseover="this.style.background='var(--bg3)'" onmouseout="if(!this.classList.contains('act-expanded'))this.style.background=''">

    <div style="display:flex;align-items:center;gap:10px">
      <div style="flex:1;min-width:0">
        <div style="font-size:12px;font-weight:600;${msgColor};line-height:1.3;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(msgText) || typeLabel}</div>
        <div style="display:flex;align-items:center;gap:6px;margin-top:2px">
          <span style="font-size:11px">${clientLink}</span>
          ${mgr ? `<span style="font-size:10px;color:var(--t3)">· ${esc(mgr)}</span>` : ''}
        </div>
      </div>
      <div style="font-size:10px;${dateColor};white-space:nowrap;flex-shrink:0">${esc(timeTxt)}</div>
    </div>`;

  if (isExpanded) {
    html += `<div style="padding:10px 0 4px 0;margin-top:8px;border-top:1px solid rgba(255,255,255,0.06)">
      ${hasClient ? `<div style="margin-bottom:8px"><a onclick="event.stopPropagation();openClientCard(${r.entity_id})" style="font-size:11px;color:var(--t2);cursor:pointer;text-decoration:underline;text-decoration-color:rgba(255,255,255,0.15)">Открыть карточку клиента →</a></div>` : ''}
      ${r.result_note ? `<div style="font-size:11px;color:var(--teal);margin-bottom:8px;padding:6px 8px;background:rgba(45,212,191,0.06);border-radius:4px"><b>Результат:</b> ${esc(r.result_note)}</div>` : ''}
      ${!isCompleted ? `
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:6px">
          <button onclick="completeActivity(${r.id},event)" style="background:var(--teal);color:#fff;border:none;border-radius:6px;padding:4px 12px;font-size:11px;cursor:pointer;height:28px;font-weight:500">✓ Выполнено</button>
          <input type="datetime-local" id="reschedule-${r.id}" value="${(r.due_at||'').replace(' ','T').substring(0,16)}" onclick="event.stopPropagation()" style="background:var(--bg2);color:var(--t1);border:1px solid rgba(255,255,255,0.1);border-radius:6px;padding:4px 8px;font-size:11px;height:28px">
          <button onclick="rescheduleActivity(${r.id},event)" style="background:var(--bg2);color:var(--t1);border:1px solid rgba(255,255,255,0.1);border-radius:6px;padding:4px 10px;font-size:11px;cursor:pointer;height:28px">Перенести</button>
          <button onclick="deleteActivity(${r.id},event)" style="background:transparent;color:var(--red);border:1px solid rgba(239,68,68,0.2);border-radius:6px;padding:4px 10px;font-size:11px;cursor:pointer;height:28px;margin-left:auto">Удалить</button>
        </div>
      ` : `<div style="font-size:10px;color:var(--t3);margin-top:4px">Завершена: ${(r.completed_at||'').substring(0,16).replace('T',' ')}</div>
        <button onclick="deleteActivity(${r.id},event)" style="background:transparent;color:var(--red);border:1px solid rgba(239,68,68,0.2);border-radius:6px;padding:4px 10px;font-size:11px;cursor:pointer;height:28px;margin-top:6px">Удалить</button>`}
    </div>`;
  }

  html += `</div>`;
  return html;
}

function toggleActivity(id) {
  expandedActivityId = expandedActivityId === id ? null : id;
  if (cachedData) renderActivities(cachedData);
  lucide.createIcons();
}

function _updateTabCounts(data) {
  const counts = {
    today: (data.activities_today||[]).length,
    upcoming: (data.activities_upcoming||[]).length,
    overdue: (data.activities_overdue||[]).length,
    completed: (data.activities_completed||[]).length
  };
  const labels = {today:'Сегодня',upcoming:'Планы',overdue:'Просрочено',completed:'Завершено'};
  ['today','upcoming','overdue','completed'].forEach(t => {
    const btn = document.getElementById('tab-'+t);
    if(btn) {
      const c = counts[t];
      btn.innerHTML = labels[t] + (c > 0 ? ` <span style="background:${t==='overdue'?'var(--coral)':'rgba(255,255,255,0.15)'};color:${t==='overdue'?'#fff':'var(--t2)'};border-radius:8px;padding:0 5px;font-size:9px;font-weight:600;margin-left:2px">${c}</span>` : '');
    }
  });
}

function renderActivities(data) {
  _updateTabCounts(data);
  const el = document.getElementById('activities-list');
  let list, isCompleted = false;

  if (currentTab === 'completed') {
    list = data.activities_completed || [];
    isCompleted = true;
  } else if (currentTab === 'overdue') {
    list = data.activities_overdue || [];
  } else if (currentTab === 'upcoming') {
    list = data.activities_upcoming || [];
  } else {
    list = data.activities_today || [];
  }

  if (!list.length) {
    const msgs = {today:'Всё чисто — хороший день ✨',upcoming:'Нет запланированных активностей',overdue:'Нет просроченных — отлично!',completed:'Пока нет завершённых'};
    const icons = {today:'check-circle-2',upcoming:'calendar',overdue:'alert-circle',completed:'check-circle'};
    el.innerHTML = `<div class="empty-state"><i data-lucide="${icons[currentTab]||'check-circle-2'}" size="28"></i><span>${msgs[currentTab]||'Пусто'}</span></div>`;
    return;
  }

  const show = list.slice(0, 10);
  const more = list.length - 10;
  let oldOverdueHtml = '';
  if (currentTab === 'overdue' && data.old_overdue_count > 0) {
    oldOverdueHtml = `<div style="margin:8px 0;padding:8px 12px;background:rgba(255,133,98,0.08);border:1px solid rgba(255,133,98,0.2);border-radius:8px;font-size:11px;color:var(--coral);display:flex;align-items:center;gap:6px">
      <span style="font-size:16px">⚠️</span>
      <span>Ещё <b>${data.old_overdue_count}</b> активност${data.old_overdue_count>4?'ей':data.old_overdue_count>1?'и':'ь'} старше 2 недель. Просмотри и закрой или перенеси.</span>
    </div>`;
  }
  el.innerHTML = show.map(r => _actRow(r, isCompleted)).join('')
    + (more > 0 ? `<button class="more-btn" onclick="showAllActivities()">Показать ещё ${more}</button>` : '')
    + oldOverdueHtml;
  lucide.createIcons();
}

function showAllActivities() {
  if (!cachedData) return;
  const el = document.getElementById('activities-list');
  let list, isCompleted = false;
  if (currentTab === 'completed') { list = cachedData.activities_completed || []; isCompleted = true; }
  else if (currentTab === 'overdue') { list = cachedData.activities_overdue || []; }
  else if (currentTab === 'upcoming') { list = cachedData.activities_upcoming || []; }
  else { list = cachedData.activities_today || []; }
  el.innerHTML = list.map(r => _actRow(r, isCompleted)).join('');
  lucide.createIcons();
}

async function completeActivity(id, e) {
  e.stopPropagation();
  const note = prompt('Результат (что произошло):','');
  if (note === null) return;
  await fetch(`${API_BASE}/api/complete_reminder`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, reminder_id:id, result_note:note})});
  expandedActivityId = null;
  loadData();
}

async function rescheduleActivity(id, e) {
  e.stopPropagation();
  const input = document.getElementById('reschedule-'+id);
  if (!input || !input.value) return;
  await fetch(`${API_BASE}/api/reschedule_reminder`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, reminder_id:id, due_at:input.value.replace('T',' ')})});
  expandedActivityId = null;
  loadData();
}

async function deleteActivity(id, e) {
  e.stopPropagation();
  if (!confirm('Удалить активность?')) return;
  await fetch(`${API_BASE}/api/delete_reminder`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, reminder_id:id})});
  expandedActivityId = null;
  loadData();
}

async function markDone(id, e) {
  e.stopPropagation();
  await completeActivity(id, e);
}

function editReminder(id, msg, e) {
  e.stopPropagation();
  const newMsg = prompt('Сообщение напоминания:', msg);
  if (newMsg !== null) {
    fetch(`${API_BASE}/api/update_reminder`, {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({token:TOKEN, reminder_id:id, message:newMsg})});
  }
}

// ── Leaderboard ──────────────────────────────────────────────────────────────
function renderLeaderboard(lb, period) {
  const el = document.getElementById('leaderboard-list');
  if (!lb || !lb.length) {
    el.innerHTML = '<div class="empty-state"><i data-lucide="users" size="28"></i><span>Сотрудников нет</span></div>';
    return;
  }
  const medals = ['🥇','🥈','🥉'];
  const rankClass = ['rank-1','rank-2','rank-3'];
  el.innerHTML = lb.map((item, i) => {
    const cls = i < 3 && item.revenue > 0 ? rankClass[i] : 'rank-n';
    const badge = i < 3 && item.revenue > 0 ? medals[i] : (i+1);
    const revStr = item.revenue > 0 ? formatMoney(item.revenue) : '<span style="color:var(--t3)">0 د.إ</span>';
    const dealsStr = item.deals > 0 ? `${item.deals} сд.` : `<span style="color:var(--t3)">0</span>`;
    const clStr = item.clients > 0 ? `<span style="font-size:10px;color:var(--t3)">${item.clients} кл.</span>` : '';
    return `<div class="lb-row ${cls}">
      <div class="rank-badge">${badge}</div>
      <div>
        <div class="lb-name">${esc(item.name)}</div>
        ${clStr}
      </div>
      <div class="lb-rev">${revStr}</div>
      <div class="lb-deals">${dealsStr}</div>
    </div>`;
  }).join('');
  if (period) {
    document.getElementById('lb-period-label').textContent = `${period.from} — ${period.to}`;
  }
}

// ── Deals ─────────────────────────────────────────────────────────────────────
function renderDealsBlock(data) {
  const el = document.getElementById('deals-list');

  // Запланированные — отдельный рендер
  if (currentDealsTab === 'planned') {
    const planned = data.deals_planned || [];
    if (!planned.length) {
      el.innerHTML = '<div class="empty-state"><i data-lucide="target" size="28"></i><span>Нет запланированных сделок</span></div>';
      return;
    }
    // Цвет вероятности: зелёный (>=60%), жёлтый (30-59%), серый (<30%)
    const probColor = p => p >= 60 ? '#2dd4bf' : p >= 30 ? '#fbbf24' : '#94a3b8';
    const probBg = p => p >= 60 ? 'rgba(45,212,191,0.15)' : p >= 30 ? 'rgba(251,191,36,0.15)' : 'rgba(148,163,184,0.1)';
    const srcLabel = s => s === 'explicit' ? '<span style="font-size:9px;color:var(--teal);background:rgba(45,212,191,0.12);padding:1px 5px;border-radius:3px">план</span>'
                        : s === 'deal' ? '<span style="font-size:9px;color:var(--coral);background:rgba(255,133,98,0.12);padding:1px 5px;border-radius:3px">сделка</span>'
                        : s === 'activity' ? '<span style="font-size:9px;color:#a78bfa;background:rgba(167,139,250,0.12);padding:1px 5px;border-radius:3px">актив.</span>'
                        : '<span style="font-size:9px;color:var(--t3);background:var(--bg3);padding:1px 5px;border-radius:3px">запрос</span>';
    const dotColor = s => s === 'explicit' ? 'var(--teal)' : s === 'deal' ? 'var(--coral)' : s === 'activity' ? '#a78bfa' : 'var(--t2)';

    // Суммарные итоги пайплайна
    const totalBudget = planned.reduce((s, p) => s + (p.budget || 0), 0);
    const totalComm = planned.reduce((s, p) => s + (p.commission || 0), 0);
    const totalExpComm = planned.reduce((s, p) => s + (p.expected_commission || 0), 0);

    // Заголовки колонок + итоги пайплайна
    el.innerHTML = `<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;padding:4px 4px 8px;margin-bottom:4px;border-bottom:1px solid var(--border);gap:4px">
      <span style="font-size:10px;color:var(--t3);font-weight:600">${planned.length} сделок в пайплайне</span>
      <div style="font-size:10px;text-align:right;display:flex;flex-wrap:wrap;gap:2px 8px">
        <span><span style="color:var(--t3)">Бюджет:</span> <span style="color:var(--teal);font-weight:600">${formatMoney(totalBudget)}</span></span>
        <span><span style="color:var(--t3)">Комиссия:</span> <span style="color:var(--coral);font-weight:600">${formatMoney(totalComm)}</span></span>
        <span><span style="color:var(--t3)">Вер. комиссия:</span> <span style="color:#fbbf24;font-weight:700">${formatMoney(totalExpComm)}</span></span>
      </div>
    </div>
    <div style="display:grid;grid-template-columns:1fr auto auto auto auto;gap:6px;padding:2px 4px 6px;border-bottom:1px solid var(--border);margin-bottom:4px;font-size:10px;color:var(--t3);font-weight:600">
      <span>Клиент / Услуга</span>
      <span style="text-align:center;min-width:40px">Вер.</span>
      <span style="text-align:right;min-width:60px">Бюджет</span>
      <span style="text-align:right;min-width:60px">Комиссия</span>
      <span style="text-align:right;min-width:45px">Мен.</span>
    </div>` + planned.map(p => {
      const name = esc(p.client_name || '—');
      const plan = esc(p.plan || '');
      const prob = p.probability || 0;
      const budget = p.budget ? formatMoney(p.budget) : '<span style="color:var(--t3)">—</span>';
      const budgetColor = p.budget > 1000000 ? 'color:var(--teal);font-weight:700' : p.budget > 0 ? 'color:var(--teal);font-weight:600' : '';
      const comm = p.commission || 0;
      const expComm = p.expected_commission || 0;
      const commLabel = p.commission_label || '';
      const commDisplay = comm > 0 ? `<span style="font-size:9px;color:var(--t3)">${commLabel}</span> ${formatMoney(expComm)}` : '<span style="color:var(--t3)">—</span>';
      const mgr = (currentScope==='company' && p.manager_name) ? p.manager_name.split(' ')[0] : '';
      const clientLink = p.client_id
        ? `<a onclick="event.stopPropagation();openClientCard(${p.client_id})" style="color:var(--t1);text-decoration:underline;text-decoration-color:rgba(255,255,255,0.15);cursor:pointer;font-weight:600">${name}</a>`
        : `<span style="font-weight:600">${name}</span>`;
      const nextStep = p.next_step ? esc(p.next_step) : '';
      const src = p.source || 'request';

      return `<div style="display:grid;grid-template-columns:1fr auto auto auto auto;gap:6px;padding:6px 4px;border-radius:6px;cursor:pointer;transition:background 150ms;align-items:start" onmouseover="this.style.background='var(--bg3)'" onmouseout="this.style.background=''" onclick="openClientCard(${p.client_id})">
        <div style="min-width:0">
          <div style="display:flex;align-items:center;gap:5px;font-size:12px">
            <div style="width:6px;height:6px;border-radius:50%;background:${dotColor(src)};flex-shrink:0"></div>
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${clientLink}</span>
            ${srcLabel(src)}
          </div>
          <div style="font-size:11px;color:var(--t2);padding-left:11px;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${plan}</div>
          ${nextStep ? `<div style="font-size:10px;color:var(--coral);padding-left:11px;margin-top:1px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">→ ${nextStep}</div>` : ''}
        </div>
        <div style="font-size:11px;text-align:center;white-space:nowrap;min-width:40px;font-weight:700;color:${probColor(prob)};background:${probBg(prob)};border-radius:4px;padding:2px 4px">(${prob}%)</div>
        <div style="font-size:11px;text-align:right;white-space:nowrap;min-width:60px;${budgetColor}">${budget}</div>
        <div style="font-size:11px;text-align:right;white-space:nowrap;min-width:60px;color:#fbbf24;font-weight:600">${commDisplay}</div>
        <div style="font-size:10px;color:var(--coral);text-align:right;min-width:45px;white-space:nowrap">${esc(mgr)}</div>
      </div>`;
    }).join('');
    lucide.createIcons();
    return;
  }

  let deals;
  if (currentDealsTab === 'latest') {
    deals = (data.latest_deals || []);
  } else {
    deals = (data.deals || []);
  }
  if (!deals.length) {
    el.innerHTML = '<div class="empty-state"><i data-lucide="briefcase" size="28"></i><span>Сделок нет</span></div>';
    return;
  }
  const statusColor = s => s === 'Закрыта' ? 'color:var(--teal)' : s === 'В работе' ? 'color:var(--coral)' : 'color:var(--t3)';
  el.innerHTML = deals.map(d => {
    const svc = esc(d.service || '—');
    const clName = d.client_name ? esc(d.client_name) : '';
    const clientLink = d.client_id
      ? `<a onclick="openClientCard(${d.client_id})" style="color:var(--t1);text-decoration:underline;text-decoration-color:rgba(255,255,255,0.2);cursor:pointer">${clName || svc}</a>`
      : svc;
    const subText = d.client_name && d.service ? `<div style="font-size:10px;color:var(--t3)">${svc}</div>` : '';
    const amt = d.deal_amount ? formatMoney(d.deal_amount) : '—';
    const st = d.status || '';
    const dt = (d.opened_at || d.created_at || '').substring(0,10);
    const mgr = (currentScope==='company' && d.manager_name) ? d.manager_name.split(' ')[0] : '';
    return `<div class="deals-row">
      <span class="deals-row-name">${clientLink}${mgr ? ` <span style="font-size:10px;color:var(--coral);font-weight:400">· ${esc(mgr)}</span>` : ''}${subText}</span>
      <span class="deals-row-amount">${amt}</span>
      <span class="deals-row-status" style="${statusColor(st)}">${esc(dt||st)}</span>
    </div>`;
  }).join('');
}

// ── Nav block: Clients / Partners tabs ───────────────────────────────────────
let _navData = null;

function renderNavRecent(data) {
  _navData = data;
  const clEl = document.getElementById('nav-clients-list');
  const prEl = document.getElementById('nav-partners-list');
  if (clEl) _renderRecentList(clEl, data.latest_clients || [], 'client');
  if (prEl) _renderRecentList(prEl, data.latest_partners || [], 'partner');
}

function _renderRecentList(el, items, type) {
  if (!items.length) {
    el.innerHTML = `<div style="font-size:11px;color:var(--t3);padding:8px 4px;text-align:center">${type === 'client' ? 'Клиентов пока нет' : 'Партнёров пока нет'}</div>`;
    return;
  }
  el.innerHTML = items.map(item => {
    const dt = (item.created_at||'').substring(0,10);
    const sub = type === 'client'
      ? (item.initial_request || item.phone || '')
      : (item.workplace || item.phone || '');
    const dot = item.status === 'В работе' ? 'var(--teal)' : 'var(--coral)';
    const clickFn = type === 'client' ? `openClientCard(${item.id})` : `openPartnerCard(${item.id})`;
    const mgr = (currentScope==='company' && type === 'client' && item.manager_name) ? item.manager_name.split(' ')[0] : '';
    return `<div onclick="${clickFn}" style="display:flex;align-items:center;gap:8px;padding:5px 4px;border-radius:6px;cursor:pointer;transition:background 150ms" onmouseover="this.style.background='var(--bg3)'" onmouseout="this.style.background=''">
      <div style="width:6px;height:6px;border-radius:50%;background:${dot};flex-shrink:0"></div>
      <div style="flex:1;min-width:0">
        <div style="font-size:12px;font-weight:600;color:var(--t1);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(item.full_name)}${mgr ? ` <span style="font-size:10px;color:var(--coral);font-weight:400">· ${esc(mgr)}</span>` : ''}</div>
        <div style="font-size:10px;color:var(--t3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(sub)} · ${dt}</div>
      </div>
    </div>`;
  }).join('');
}

// ── Knowledge ────────────────────────────────────────────────────────────────
function renderKnowledge(items) {
  const el = document.getElementById('knowledge-list');
  if (!items || !items.length) {
    el.innerHTML = '<div class="empty-state" style="padding:12px"><span style="font-size:12px">Добавь первую ссылку</span></div>';
    return;
  }
  const grouped = {};
  items.forEach(item => {
    const cat = item.category || 'Разное';
    if (!grouped[cat]) grouped[cat] = [];
    grouped[cat].push(item);
  });
  el.innerHTML = Object.entries(grouped).map(([cat, citems]) =>
    `<div class="kb-cat-label">${esc(cat)}</div>` +
    citems.map(item => `
      <div class="kb-item">
        <i data-lucide="paperclip" size="13" style="color:var(--t3);flex-shrink:0"></i>
        <span class="kb-name">${esc(item.name)}</span>
        <a class="kb-link" href="${esc(item.url)}" target="_blank">открыть →</a>
        ${ROLE==='owner' ? `<button class="kb-del" onclick="deleteKnowledge(${item.id},event)" title="Удалить"><i data-lucide="x" size="12"></i></button>` : ''}
      </div>`).join('')
  ).join('');
}

async function addKnowledge() {
  const name = document.getElementById('kb-name').value.trim();
  const url = document.getElementById('kb-url').value.trim();
  const cat = document.getElementById('kb-cat').value;
  if (!name || !url) { alert('Укажи название и ссылку'); return; }
  if (!url.startsWith('http')) { alert('URL должен начинаться с http'); return; }
  const res = await fetch(`${API_BASE}/api/knowledge`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, name, url, category:cat})});
  const data = await res.json();
  if (data.success) {
    document.getElementById('kb-name').value = '';
    document.getElementById('kb-url').value = '';
    loadData();
  } else alert(data.error || 'Ошибка');
}

async function deleteKnowledge(id, e) {
  e.stopPropagation();
  if (!confirm('Удалить ссылку?')) return;
  await fetch(`${API_BASE}/api/knowledge_delete`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, id})});
  loadData();
}

// ── Modals ────────────────────────────────────────────────────────────────────
function openModal(name) {
  document.getElementById('modal-' + name).classList.add('open');
  if (name === 'clients') loadClients();
  if (name === 'partners') loadPartners();
}

function closeModal(name) {
  document.getElementById('modal-' + name).classList.remove('open');
}

// Close on overlay click
document.querySelectorAll('.modal-overlay').forEach(overlay => {
  overlay.addEventListener('click', e => {
    if (e.target === overlay) overlay.classList.remove('open');
  });
});

// ── Clients List ─────────────────────────────────────────────────────────────
async function loadClients() {
  const res = await fetch(`${API_BASE}/api/clients?token=${TOKEN}`);
  const data = await res.json();
  allClients = data.clients || [];
  document.getElementById('modal-clients-title').textContent = `Клиенты (${allClients.length})`;
  renderClientsTable(allClients);
}

function filterClients() {
  const q = document.getElementById('search-clients').value.toLowerCase();
  renderClientsTable(allClients.filter(c => (c.full_name||'').toLowerCase().includes(q)));
}

function renderClientsTable(clients) {
  const tbody = document.getElementById('clients-tbody');
  tbody.innerHTML = clients.map(c => {
    const hasDeals = c.deals_count > 0;
    const badge = hasDeals ? '<span class="badge badge-active">Действующий</span>' : '<span class="badge badge-potential">Потенциальный</span>';
    const statusBadge = c.status === 'В работе' ? `<span class="badge badge-work">${esc(c.status)}</span>` :
                        c.status === 'Новый' ? `<span class="badge badge-new">${esc(c.status)}</span>` :
                        `<span class="badge">${esc(c.status||'')}</span>`;
    return `<tr onclick="openClientCard(${c.id})">
      <td><strong>${esc(c.full_name||'')}</strong></td>
      <td style="color:var(--t2)">${esc(c.phone||'—')}</td>
      <td style="color:var(--t2);max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(c.initial_request||'—')}</td>
      <td>${c.budget ? formatMoney(c.budget) : '—'}</td>
      <td>${badge}</td>
      <td style="color:var(--t2)">${esc(c.manager_name||'—')}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--t2);padding:20px">Клиентов нет</td></tr>';
}

// ── Partners List ─────────────────────────────────────────────────────────────
async function loadPartners() {
  const res = await fetch(`${API_BASE}/api/partners?token=${TOKEN}`);
  const data = await res.json();
  allPartners = data.partners || [];
  document.getElementById('modal-partners-title').textContent = `Партнёры (${allPartners.length})`;
  renderPartnersTable(allPartners);
}

function filterPartners() {
  const q = document.getElementById('search-partners').value.toLowerCase();
  renderPartnersTable(allPartners.filter(p => (p.full_name||'').toLowerCase().includes(q)));
}

function renderPartnersTable(partners) {
  const tbody = document.getElementById('partners-tbody');
  tbody.innerHTML = partners.map(p => {
    const badge = p.clients_count > 0 ? '<span class="badge badge-active">Действующий</span>' : '<span class="badge badge-potential">Потенциальный</span>';
    return `<tr onclick="openPartnerCard(${p.id})">
      <td><strong>${esc(p.full_name||'')}</strong></td>
      <td style="color:var(--t2)">${esc(p.phone||'—')}</td>
      <td style="color:var(--t2)">${esc(p.workplace||'—')}</td>
      <td style="color:var(--t2)">${p.clients_count || 0}</td>
      <td>${badge}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="5" style="text-align:center;color:var(--t2);padding:20px">Партнёров нет</td></tr>';
}

// ── Client Card ───────────────────────────────────────────────────────────────
let _openClientId = null;
let _cardExpandedActId = null;

async function cardCompleteActivity(id) {
  const note = prompt('Результат (что произошло):','');
  if (note === null) return;
  await fetch(API_BASE+'/api/complete_reminder', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, reminder_id:id, result_note:note})});
  _cardExpandedActId = null;
  if (_openClientId) openClientCard(_openClientId);
  loadData();
}

async function cardRescheduleActivity(id) {
  const input = document.getElementById('card-reschedule-'+id);
  if (!input || !input.value) return;
  await fetch(API_BASE+'/api/reschedule_reminder', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, reminder_id:id, due_at:input.value.replace('T',' ')})});
  _cardExpandedActId = null;
  if (_openClientId) openClientCard(_openClientId);
  loadData();
}

async function cardDeleteActivity(id) {
  if (!confirm('Удалить активность?')) return;
  await fetch(API_BASE+'/api/delete_reminder', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, reminder_id:id})});
  _cardExpandedActId = null;
  if (_openClientId) openClientCard(_openClientId);
  loadData();
}

async function cardEditActivity(id, encodedMsg) {
  const msg = decodeURIComponent(encodedMsg);
  const newMsg = prompt('Текст активности:', msg);
  if (newMsg === null || newMsg === msg) return;
  await fetch(API_BASE+'/api/update_reminder', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, reminder_id:id, message:newMsg})});
  if (_openClientId) openClientCard(_openClientId);
}

function toggleCardActivity(id) {
  _cardExpandedActId = _cardExpandedActId === id ? null : id;
  if (_openClientId) openClientCard(_openClientId);
}
async function openClientCard(id) {
  _openClientId = id;
  document.getElementById('modal-client-detail').classList.add('open');
  document.getElementById('client-detail-body').innerHTML = '<div style="display:flex;justify-content:center;padding:40px"><div class="spinner"></div></div>';
  const res = await fetch(`${API_BASE}/api/client_detail?token=${TOKEN}&id=${id}`);
  const data = await res.json();
  if (data.error) {
    document.getElementById('client-detail-body').innerHTML = `<div style="color:var(--red)">${esc(data.error)}</div>`;
    return;
  }
  const c = data.client;
  document.getElementById('client-detail-title').textContent = c.full_name;
  const closedDeals = (data.deals||[]).filter(d => d.status === 'Закрыта');
  const activeDeals = (data.deals||[]).filter(d => d.status !== 'Закрыта');
  const revenue = data.revenue || 0;
  const planned = data.activities_planned || [];
  const completed = data.activities_completed || [];
  const hasDeals = data.deals && data.deals.length > 0;
  const statusBadge = hasDeals ? 'badge-active' : 'badge-potential';
  const statusText = hasDeals ? 'Действующий' : 'Потенциальный';
  const actTypeIcon = t => ({call:'phone',meeting:'users',email:'mail',task:'check-square',note:'file-text'}[t]||'check-square');

  document.getElementById('client-detail-body').innerHTML = `
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:12px">
      <span class="badge ${statusBadge}">${statusText}</span>
      ${revenue > 0 ? `<span style="font-size:12px;color:var(--teal);font-weight:600">${formatMoney(revenue)} заработано</span>` : ''}
      ${c.source ? `<span style="font-size:11px;color:var(--t3)">Источник: ${esc(c.source)}</span>` : ''}
    </div>

    <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-bottom:14px;font-size:11px">
      <div><span style="color:var(--t3)">Телефон</span><br><b>${esc(c.phone||'—')}</b></div>
      <div><span style="color:var(--t3)">Менеджер</span><br><b>${esc(c.manager_name||'—')}</b></div>
      <div><span style="color:var(--t3)">Бюджет</span><br><b>${c.budget ? formatMoney(c.budget) : '—'}</b></div>
      ${c.email ? `<div><span style="color:var(--t3)">Email</span><br><b><a href="mailto:${esc(c.email)}" style="color:var(--coral)">${esc(c.email)}</a></b></div>` : ''}
      ${c.birthday ? `<div><span style="color:var(--t3)">День рождения</span><br><b>${esc(c.birthday)}</b></div>` : ''}
      ${c.partner_name ? `<div><span style="color:var(--t3)">Партнёр</span><br><b><a onclick="openPartnerCard(${c.partner_id})" style="color:var(--coral);cursor:pointer">${esc(c.partner_name)}</a></b></div>` : ''}
      <div><span style="color:var(--t3)">Запрос</span><br><b>${esc(c.initial_request||'—')}</b></div>
    </div>

    ${c.planned_deal ? `<div style="background:rgba(255,133,98,0.12);border:1px solid rgba(255,133,98,0.2);border-radius:6px;padding:8px 10px;margin-bottom:14px;font-size:11px">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <span style="color:var(--coral);font-weight:600">Планируемая сделка</span>
        <button onclick="clearPlannedDeal(${c.id})" style="background:none;border:none;color:var(--t3);cursor:pointer;font-size:10px;padding:0" title="Убрать">✕</button>
      </div>
      <div style="color:var(--t1);margin-top:3px">${esc(c.planned_deal)}${c.planned_deal_amount ? ` · <span style="color:var(--teal);font-weight:600">${formatMoney(c.planned_deal_amount)}</span>` : ''}${c.planned_deal_date ? ` · <span style="color:var(--t3)">${esc(c.planned_deal_date)}</span>` : ''}</div>
    </div>` : `<div style="margin-bottom:10px"><button onclick="setPlannedDealPrompt(${c.id})" style="background:none;border:1px dashed rgba(255,133,98,0.3);border-radius:6px;padding:4px 10px;color:var(--coral);cursor:pointer;font-size:11px;width:100%;text-align:left">+ Добавить планируемую сделку</button></div>`}

    ${c.next_step ? `<div style="background:rgba(255,133,98,0.08);border-radius:6px;padding:6px 10px;margin-bottom:14px;font-size:11px"><span style="color:var(--coral)">Следующий шаг:</span> ${esc(c.next_step)} ${c.next_step_date ? `<span style="color:var(--t3)">(${esc(c.next_step_date)})</span>` : ''}</div>` : ''}

    <!-- Запланированные активности -->
    <div style="margin-bottom:10px">
      <div onclick="this.nextElementSibling.style.display=this.nextElementSibling.style.display==='none'?'block':'none';this.querySelector('.chevron').textContent=this.nextElementSibling.style.display==='none'?'▸':'▾'" style="display:flex;align-items:center;gap:6px;cursor:pointer;padding:4px 0;font-size:12px;font-weight:600;color:var(--t1)">
        <span class="chevron">▾</span> Запланировано (${planned.length})
      </div>
      <div>${planned.length ? planned.map(a => {
        const isOvd = a.due_at && a.due_at < new Date().toISOString();
        const isExp = _cardExpandedActId === a.id;
        const tl = _actTimeLabel(a.due_at);
        return `<div onclick="toggleCardActivity(${a.id})" style="cursor:pointer;padding:6px 8px;border-radius:6px;margin-bottom:1px;transition:all 150ms;${isExp ? 'background:var(--bg3);' : ''}" onmouseover="this.style.background='var(--bg3)'" onmouseout="if(${!isExp})this.style.background=''">
          <div style="display:flex;align-items:center;gap:8px">
            <div style="width:5px;height:5px;border-radius:50%;background:var(--coral);flex-shrink:0"></div>
            <span style="flex:1;font-size:11px;font-weight:500;color:var(--coral);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(a.message||'—')}</span>
            <span style="font-size:10px;${isOvd ? 'color:var(--coral);font-weight:600' : 'color:var(--t3)'};white-space:nowrap;flex-shrink:0">${esc(tl)}</span>
          </div>
          ${isExp ? `<div style="padding:8px 0 4px 13px;margin-top:6px;border-top:1px solid rgba(255,255,255,0.06)">
            <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
              <button onclick="event.stopPropagation();cardCompleteActivity(${a.id})" style="background:var(--teal);color:#fff;border:none;border-radius:6px;padding:4px 10px;font-size:10px;cursor:pointer;height:26px;font-weight:500">✓ Выполнено</button>
              <button onclick="event.stopPropagation();cardEditActivity(${a.id},'${encodeURIComponent(a.message||'')}')" style="background:var(--bg2);color:var(--t1);border:1px solid rgba(255,255,255,0.1);border-radius:6px;padding:4px 10px;font-size:10px;cursor:pointer;height:26px">Изменить</button>
              <input type="datetime-local" id="card-reschedule-${a.id}" value="${(a.due_at||'').replace(' ','T').substring(0,16)}" onclick="event.stopPropagation()" style="background:var(--bg2);color:var(--t1);border:1px solid rgba(255,255,255,0.1);border-radius:6px;padding:4px 6px;font-size:10px;height:26px">
              <button onclick="event.stopPropagation();cardRescheduleActivity(${a.id})" style="background:var(--bg2);color:var(--t1);border:1px solid rgba(255,255,255,0.1);border-radius:6px;padding:4px 10px;font-size:10px;cursor:pointer;height:26px">Перенести</button>
              <button onclick="event.stopPropagation();cardDeleteActivity(${a.id})" style="background:transparent;color:var(--red);border:1px solid rgba(239,68,68,0.2);border-radius:6px;padding:4px 10px;font-size:10px;cursor:pointer;height:26px;margin-left:auto">Удалить</button>
            </div>
          </div>` : ''}
        </div>`;
      }).join('') : '<div style="font-size:11px;color:var(--t3);padding:4px 0">Нет запланированных</div>'}</div>
    </div>

    <!-- Завершённые активности -->
    <div style="margin-bottom:10px">
      <div onclick="this.nextElementSibling.style.display=this.nextElementSibling.style.display==='none'?'block':'none';this.querySelector('.chevron').textContent=this.nextElementSibling.style.display==='none'?'▸':'▾'" style="display:flex;align-items:center;gap:6px;cursor:pointer;padding:4px 0;font-size:12px;font-weight:600;color:var(--teal)">
        <span class="chevron">▸</span> Завершено (${completed.length})
      </div>
      <div style="display:none">${completed.length ? completed.map(a => {
        const isExp = _cardExpandedActId === a.id;
        return `<div onclick="toggleCardActivity(${a.id})" style="cursor:pointer;padding:6px 8px;border-radius:6px;margin-bottom:1px;transition:all 150ms;${isExp ? 'background:var(--bg3);' : ''}" onmouseover="this.style.background='var(--bg3)'" onmouseout="if(${!isExp})this.style.background=''">
          <div style="display:flex;align-items:center;gap:8px">
            <div style="width:5px;height:5px;border-radius:50%;background:var(--teal);flex-shrink:0"></div>
            <span style="flex:1;font-size:11px;color:var(--t2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(a.message||'—')}</span>
            <span style="font-size:10px;color:var(--t3);white-space:nowrap;flex-shrink:0">${(a.completed_at||'').substring(0,10)}</span>
          </div>
          ${isExp ? `<div style="padding:6px 0 4px 13px;margin-top:6px;border-top:1px solid rgba(255,255,255,0.06)">
            ${a.result_note ? '<div style="font-size:10px;color:var(--teal);margin-bottom:6px;padding:4px 8px;background:rgba(45,212,191,0.06);border-radius:4px"><b>Результат:</b> ' + esc(a.result_note) + '</div>' : ''}
            <div style="font-size:10px;color:var(--t3);margin-bottom:6px">Завершена: ${(a.completed_at||'').substring(0,16).replace('T',' ')}</div>
            <button onclick="event.stopPropagation();cardDeleteActivity(${a.id})" style="background:transparent;color:var(--red);border:1px solid rgba(239,68,68,0.2);border-radius:6px;padding:4px 10px;font-size:10px;cursor:pointer;height:26px">Удалить</button>
          </div>` : ''}
        </div>`;
      }).join('') : '<div style="font-size:11px;color:var(--t3);padding:4px 0">Нет завершённых</div>'}</div>
    </div>

    <!-- Сделки -->
    <div style="margin-bottom:10px">
      <div onclick="this.nextElementSibling.style.display=this.nextElementSibling.style.display==='none'?'block':'none';this.querySelector('.chevron').textContent=this.nextElementSibling.style.display==='none'?'▸':'▾'" style="display:flex;align-items:center;gap:6px;cursor:pointer;padding:4px 0;font-size:12px;font-weight:600;color:var(--t1)">
        <span class="chevron">▾</span> Сделки (${data.deals.length})${revenue > 0 ? ` · <span style="color:var(--teal)">${formatMoney(revenue)}</span>` : ''}
      </div>
      <div>${data.deals.length ? `
        ${activeDeals.length ? `<div style="font-size:10px;color:var(--coral);font-weight:600;padding:4px 0 2px">В работе (${activeDeals.length})</div>` + activeDeals.map(d => `
          <div style="display:flex;justify-content:space-between;padding:3px 0;font-size:11px;border-bottom:1px solid rgba(255,255,255,0.04)">
            <span style="color:var(--t1)">${esc(d.service||'—')}</span>
            <span style="color:var(--coral)">${formatMoney(d.deal_amount||0)}</span>
          </div>`).join('') : ''}
        ${closedDeals.length ? `<div style="font-size:10px;color:var(--teal);font-weight:600;padding:4px 0 2px">Закрытые (${closedDeals.length})</div>` + closedDeals.map(d => `
          <div style="display:flex;justify-content:space-between;padding:3px 0;font-size:11px;border-bottom:1px solid rgba(255,255,255,0.04)">
            <span style="color:var(--t2)">${esc(d.service||'—')}</span>
            <span style="color:var(--teal)">${formatMoney(d.deal_amount||0)}</span>
          </div>`).join('') : ''}
      ` : '<div style="font-size:11px;color:var(--t3);padding:4px 0">Сделок нет</div>'}</div>
    </div>`;
  lucide.createIcons();
}

// ── Partner Card ──────────────────────────────────────────────────────────────
async function openPartnerCard(id) {
  document.getElementById('modal-partner-detail').classList.add('open');
  document.getElementById('partner-detail-body').innerHTML = '<div style="display:flex;justify-content:center;padding:40px"><div class="spinner"></div></div>';
  const res = await fetch(`${API_BASE}/api/partner_detail?token=${TOKEN}&id=${id}`);
  const data = await res.json();
  if (data.error) {
    document.getElementById('partner-detail-body').innerHTML = `<div style="color:var(--red)">${esc(data.error)}</div>`;
    return;
  }
  const p = data.partner;
  document.getElementById('partner-detail-title').textContent = p.full_name;
  const totalComm = data.commissions.reduce((s,c) => s + (c.amount||0), 0);
  document.getElementById('partner-detail-body').innerHTML = `
    <div class="breadcrumb">
      <a onclick="closeModal('partner-detail');openModal('partners')">Партнёры</a>
      <span class="breadcrumb-sep">›</span>
      <span>${esc(p.full_name)}</span>
    </div>
    <div class="client-card">
      <div class="cc-left">
        <div class="cc-name">${esc(p.full_name)}</div>
        <span class="badge ${data.clients.length > 0 ? 'badge-active' : 'badge-potential'}" style="width:fit-content">
          ${data.clients.length > 0 ? 'Действующий' : 'Потенциальный'}
        </span>
        <div class="cc-field"><div class="cc-label">Телефон</div><div class="cc-value">${esc(p.phone||'—')}</div></div>
        <div class="cc-field"><div class="cc-label">Компания</div><div class="cc-value">${esc(p.workplace||'—')}</div></div>
        <div class="cc-field"><div class="cc-label">Специализация</div><div class="cc-value">${esc(p.specialization||'—')}</div></div>
        <div class="cc-field"><div class="cc-label">Статус активности</div><div class="cc-value">${esc(p.activity_status||'—')}</div></div>
        <div class="cc-field"><div class="cc-label">Комиссий выплачено</div><div class="cc-value" style="color:var(--teal)">${formatMoney(totalComm)}</div></div>
        ${p.extra_info ? `<div class="cc-field"><div class="cc-label">Заметки</div><div class="cc-value">${esc(p.extra_info)}</div></div>` : ''}
      </div>
      <div class="cc-right">
        <div>
          <div class="section-title"><i data-lucide="users" size="12"></i>Клиенты (${data.clients.length})</div>
          ${data.clients.length ? data.clients.map(c => `
            <div class="deal-item" onclick="openClientCard(${c.id})" style="cursor:pointer">
              <div>
                <div class="deal-service">${esc(c.full_name)}</div>
                <div style="font-size:11px;color:var(--t2)">${esc(c.initial_request||'—')}</div>
              </div>
              <span class="badge ${c.status==='В работе'?'badge-work':'badge-new'}">${esc(c.status||'')}</span>
            </div>`).join('') : '<div style="color:var(--t2);font-size:13px">Клиентов нет</div>'}
        </div>
        <div>
          <div class="section-title"><i data-lucide="coins" size="12"></i>Комиссии</div>
          ${data.commissions.length ? data.commissions.map(c => `
            <div class="activity-item">
              <div class="activity-action">${esc(c.service||'—')} — ${formatMoney(c.amount||0)}</div>
              <div class="activity-date">${(c.created_at||'').substring(0,10)}</div>
            </div>`).join('') : '<div style="color:var(--t2);font-size:13px">Комиссий нет</div>'}
        </div>
      </div>
    </div>`;
  lucide.createIcons();
}

// ── Add Forms ─────────────────────────────────────────────────────────────────
// ── Cached lists for selectors ────────────────────────────────────────────────
let _allClientsList = [];
let _allPartnersList = [];

async function _loadSelectLists() {
  try {
    const [cr, pr] = await Promise.all([
      fetch(`${API_BASE}/api/clients?token=${TOKEN}`).then(r=>r.json()),
      fetch(`${API_BASE}/api/partners?token=${TOKEN}`).then(r=>r.json())
    ]);
    _allClientsList = cr.clients || [];
    _allPartnersList = pr.partners || [];
  } catch(e) { console.error('Failed to load lists', e); }
}

function _clientOptions() {
  return _allClientsList.map(c =>
    `<option value="${c.id}">${esc(c.full_name)}${c.phone ? ' · '+esc(c.phone) : ''}</option>`
  ).join('');
}

function _partnerOptions() {
  return _allPartnersList.map(p =>
    `<option value="${p.id}">${esc(p.full_name)}${p.workplace ? ' · '+esc(p.workplace) : ''}</option>`
  ).join('');
}

// ── Form builders ────────────────────────────────────────────────────────────

function _buildClientForm() {
  return `
    <div class="add-form-title"><i data-lucide="user-plus" size="18"></i>Новый клиент</div>
    <form id="addEntityForm" onsubmit="_submitClient(event)">
      <div class="add-form-group">
        <label class="add-form-label">ФИО *</label>
        <input class="add-form-input" name="full_name" placeholder="Имя Фамилия" required>
      </div>
      <div class="add-form-row">
        <div class="add-form-group">
          <label class="add-form-label">Телефон</label>
          <input class="add-form-input" name="phone" placeholder="+971...">
        </div>
        <div class="add-form-group">
          <label class="add-form-label">Email</label>
          <input class="add-form-input" name="email" placeholder="email@...">
        </div>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Запрос</label>
        <input class="add-form-input" name="initial_request" placeholder="Что интересует">
      </div>
      <div class="add-form-row">
        <div class="add-form-group">
          <label class="add-form-label">Бюджет ($)</label>
          <input class="add-form-input" name="budget" type="number" placeholder="0">
        </div>
        <div class="add-form-group">
          <label class="add-form-label">Источник</label>
          <input class="add-form-input" name="source" placeholder="Instagram, LinkedIn..." id="clientSourceInput">
        </div>
      </div>
      <div class="add-form-group" style="margin-top:4px">
        <label class="add-form-label">Партнёр (если привёл партнёр)</label>
        <select class="add-form-input" name="partner_id" id="clientPartnerSelect" onchange="_onPartnerSelect(this)">
          <option value="">— Без партнёра —</option>
          ${_partnerOptions()}
          <option value="__new__" style="color:var(--coral)">+ Добавить нового партнёра</option>
        </select>
      </div>
      <div id="newPartnerFields" style="display:none;border:1px solid var(--border);border-radius:var(--r-sm);padding:10px;margin-top:6px;background:rgba(255,133,98,0.04)">
        <div style="font-size:11px;font-weight:600;color:var(--coral);margin-bottom:8px">Новый партнёр</div>
        <div class="add-form-group">
          <label class="add-form-label">ФИО партнёра *</label>
          <input class="add-form-input" name="new_partner_name" placeholder="Имя Фамилия">
        </div>
        <div class="add-form-row">
          <div class="add-form-group">
            <label class="add-form-label">Телефон</label>
            <input class="add-form-input" name="new_partner_phone" placeholder="+971...">
          </div>
          <div class="add-form-group">
            <label class="add-form-label">Компания</label>
            <input class="add-form-input" name="new_partner_workplace" placeholder="Компания">
          </div>
        </div>
      </div>
      <div id="clientSourceHint" style="display:none;margin-top:6px;padding:8px 10px;border-radius:var(--r-sm);background:rgba(255,133,98,0.08);font-size:11px;color:var(--coral)">
        <i data-lucide="info" size="12" style="display:inline;vertical-align:-2px"></i>
        Укажите источник клиента или выберите партнёра
      </div>
      <div class="add-form-actions">
        <button type="button" class="add-form-btn secondary" onclick="closeAddForm()">Отмена</button>
        <button type="submit" class="add-form-btn primary" id="addFormSubmit">Добавить</button>
      </div>
    </form>`;
}

function _buildDealForm() {
  return `
    <div class="add-form-title"><i data-lucide="briefcase" size="18"></i>Новая сделка</div>
    <form id="addEntityForm" onsubmit="_submitDeal(event)">
      <div class="add-form-group">
        <label class="add-form-label">Клиент *</label>
        <select class="add-form-input" name="client_id" required>
          <option value="">— Выберите клиента —</option>
          ${_clientOptions()}
        </select>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Услуга *</label>
        <input class="add-form-input" name="service" placeholder="Тип услуги" required>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Сумма ($)</label>
        <input class="add-form-input" name="deal_amount" type="number" placeholder="0">
      </div>
      <div class="add-form-actions">
        <button type="button" class="add-form-btn secondary" onclick="closeAddForm()">Отмена</button>
        <button type="submit" class="add-form-btn primary" id="addFormSubmit">Создать</button>
      </div>
    </form>`;
}

function _buildReminderForm() {
  return `
    <div class="add-form-title"><i data-lucide="bell-plus" size="18"></i>Новое напоминание</div>
    <form id="addEntityForm" onsubmit="_submitReminder(event)">
      <div class="add-form-group">
        <label class="add-form-label">Клиент *</label>
        <select class="add-form-input" name="client_id" required>
          <option value="">— Выберите клиента —</option>
          ${_clientOptions()}
        </select>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Тип активности</label>
        <select class="add-form-input" name="activity_type">
          <option value="call">Звонок</option>
          <option value="meeting">Встреча</option>
          <option value="email">Email</option>
          <option value="task" selected>Задача</option>
          <option value="note">Заметка</option>
        </select>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Статус</label>
        <select class="add-form-input" name="status" onchange="document.querySelector('[name=result_note]').parentElement.style.display=this.value==='completed'?'block':'none'">
          <option value="planned" selected>Запланирована</option>
          <option value="completed">Завершена</option>
        </select>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Описание *</label>
        <input class="add-form-input" name="message" placeholder="Что нужно сделать / что произошло" required>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Дата и время</label>
        <input class="add-form-input" name="due_at" type="datetime-local">
      </div>
      <div class="add-form-group" style="display:none">
        <label class="add-form-label">Результат</label>
        <input class="add-form-input" name="result_note" placeholder="Итог активности">
      </div>
      <div class="add-form-actions">
        <button type="button" class="add-form-btn secondary" onclick="closeAddForm()">Отмена</button>
        <button type="submit" class="add-form-btn primary" id="addFormSubmit">Создать</button>
      </div>
    </form>`;
}

function _buildPartnerForm() {
  return `
    <div class="add-form-title"><i data-lucide="handshake" size="18"></i>Новый партнёр</div>
    <form id="addEntityForm" onsubmit="_submitPartner(event)">
      <div class="add-form-group">
        <label class="add-form-label">ФИО *</label>
        <input class="add-form-input" name="full_name" placeholder="Имя Фамилия" required>
      </div>
      <div class="add-form-row">
        <div class="add-form-group">
          <label class="add-form-label">Телефон</label>
          <input class="add-form-input" name="phone" placeholder="+971...">
        </div>
        <div class="add-form-group">
          <label class="add-form-label">Компания</label>
          <input class="add-form-input" name="workplace" placeholder="Название компании">
        </div>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Специализация</label>
        <input class="add-form-input" name="specialization" placeholder="Недвижимость, банкинг...">
      </div>
      <div class="add-form-actions">
        <button type="button" class="add-form-btn secondary" onclick="closeAddForm()">Отмена</button>
        <button type="submit" class="add-form-btn primary" id="addFormSubmit">Добавить</button>
      </div>
    </form>`;
}

// ── Form open / close ────────────────────────────────────────────────────────

async function openAddForm(type) {
  await _loadSelectLists();
  const panel = document.getElementById('addFormPanel');
  if (type === 'client') panel.innerHTML = _buildClientForm();
  else if (type === 'deal') panel.innerHTML = _buildDealForm();
  else if (type === 'reminder') panel.innerHTML = _buildReminderForm();
  else if (type === 'partner') panel.innerHTML = _buildPartnerForm();
  else return;
  document.getElementById('addFormOverlay').classList.add('open');
  lucide.createIcons();
  setTimeout(() => {
    const first = panel.querySelector('input:not([type=hidden])');
    if (first) first.focus();
  }, 100);
}

function closeAddForm() {
  document.getElementById('addFormOverlay').classList.remove('open');
}

// ── Partner selector logic in client form ────────────────────────────────────
function _onPartnerSelect(sel) {
  const npf = document.getElementById('newPartnerFields');
  const hint = document.getElementById('clientSourceHint');
  if (sel.value === '__new__') {
    npf.style.display = 'block';
    if (hint) hint.style.display = 'none';
  } else {
    npf.style.display = 'none';
    // Show hint if no partner and no source
    if (!sel.value) {
      const src = document.getElementById('clientSourceInput');
      if (hint && (!src || !src.value.trim())) hint.style.display = 'block';
      else if (hint) hint.style.display = 'none';
    } else {
      if (hint) hint.style.display = 'none';
    }
  }
  lucide.createIcons();
}

// ── Submit handlers ──────────────────────────────────────────────────────────

async function _submitClient(e) {
  e.preventDefault();
  const form = document.getElementById('addEntityForm');
  const btn = document.getElementById('addFormSubmit');
  const data = {token: TOKEN};
  ['full_name','phone','email','initial_request','budget','source'].forEach(n => {
    const el = form.querySelector(`[name="${n}"]`);
    if (el) data[n] = el.value;
  });
  const partnerSel = form.querySelector('[name="partner_id"]');
  let partnerId = partnerSel ? partnerSel.value : '';

  // If creating new partner — do it first
  if (partnerId === '__new__') {
    const npName = (form.querySelector('[name="new_partner_name"]')?.value || '').trim();
    if (!npName) { alert('Укажите ФИО нового партнёра'); return; }
    btn.disabled = true; btn.textContent = 'Создаём партнёра...';
    try {
      const pr = await fetch(`${API_BASE}/api/add_partner`, {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({
          token: TOKEN,
          full_name: npName,
          phone: form.querySelector('[name="new_partner_phone"]')?.value || '',
          workplace: form.querySelector('[name="new_partner_workplace"]')?.value || ''
        })});
      const pRes = await pr.json();
      if (!pRes.success) { alert(pRes.error || 'Ошибка создания партнёра'); btn.disabled=false; btn.textContent='Добавить'; return; }
      partnerId = pRes.id;
    } catch(err) { alert('Ошибка сети'); btn.disabled=false; btn.textContent='Добавить'; return; }
  }

  if (partnerId && partnerId !== '') data.partner_id = partnerId;

  btn.disabled = true; btn.textContent = '...';
  try {
    const res = await fetch(`${API_BASE}/api/add_client`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)});
    const result = await res.json();
    if (result.success) { closeAddForm(); loadData(); }
    else { alert(result.error || 'Ошибка'); btn.disabled=false; btn.textContent='Добавить'; }
  } catch(err) { alert('Ошибка сети'); btn.disabled=false; btn.textContent='Добавить'; }
}

async function _submitPartner(e) {
  e.preventDefault();
  const form = document.getElementById('addEntityForm');
  const btn = document.getElementById('addFormSubmit');
  const data = {token: TOKEN};
  ['full_name','phone','workplace','specialization'].forEach(n => {
    const el = form.querySelector(`[name="${n}"]`);
    if (el) data[n] = el.value;
  });
  btn.disabled = true; btn.textContent = '...';
  try {
    const res = await fetch(`${API_BASE}/api/add_partner`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)});
    const result = await res.json();
    if (result.success) { closeAddForm(); loadData(); }
    else { alert(result.error || 'Ошибка'); btn.disabled=false; btn.textContent='Добавить'; }
  } catch(err) { alert('Ошибка сети'); btn.disabled=false; btn.textContent='Добавить'; }
}

async function _submitDeal(e) {
  e.preventDefault();
  const form = document.getElementById('addEntityForm');
  const btn = document.getElementById('addFormSubmit');
  const data = {token: TOKEN};
  ['client_id','service','deal_amount'].forEach(n => {
    const el = form.querySelector(`[name="${n}"]`);
    if (el) data[n] = el.value;
  });
  // Deal status (from client card add form)
  const dealStatusEl = form.querySelector('[name="deal_status"]');
  if (dealStatusEl) data.status = dealStatusEl.value;
  btn.disabled = true; btn.textContent = '...';
  try {
    const res = await fetch(`${API_BASE}/api/add_deal`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)});
    const result = await res.json();
    if (result.success) { closeAddForm(); loadData(); if (_openClientId) openClientCard(_openClientId); }
    else { alert(result.error || 'Ошибка'); btn.disabled=false; btn.textContent='Создать'; }
  } catch(err) { alert('Ошибка сети'); btn.disabled=false; btn.textContent='Создать'; }
}

async function _submitReminder(e) {
  e.preventDefault();
  const form = document.getElementById('addEntityForm');
  const btn = document.getElementById('addFormSubmit');
  const data = {token: TOKEN};
  ['client_id','message','due_at','activity_type','status','result_note'].forEach(n => {
    const el = form.querySelector(`[name="${n}"]`);
    if (el) data[n] = el.value;
  });
  btn.disabled = true; btn.textContent = '...';
  try {
    const res = await fetch(`${API_BASE}/api/add_reminder`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)});
    const result = await res.json();
    if (result.success) { closeAddForm(); loadData(); if (_openClientId) openClientCard(_openClientId); }
    else { alert(result.error || 'Ошибка'); btn.disabled=false; btn.textContent='Создать'; }
  } catch(err) { alert('Ошибка сети'); btn.disabled=false; btn.textContent='Создать'; }
}

// Keyboard shortcut: Escape to close form
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const overlay = document.getElementById('addFormOverlay');
    if (overlay.classList.contains('open')) { closeAddForm(); e.stopPropagation(); return; }
    document.querySelectorAll('.modal-overlay.open').forEach(m => m.classList.remove('open'));
  }
});

// ── Client card: planned deal ─────────────────────────────────────────────────
async function setPlannedDealPrompt(clientId) {
  const deal = prompt('Планируемая сделка (напр. "Покупка виллы в Palm Jumeirah"):');
  if (!deal) return;
  const amount = prompt('Ожидаемая сумма ($):', '0') || '0';
  const dealDate = prompt('Ожидаемая дата закрытия (YYYY-MM-DD):', '') || '';
  await fetch(`${API_BASE}/api/update_planned_deal`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, client_id:clientId, planned_deal:deal, planned_deal_amount:parseFloat(amount)||0, planned_deal_date:dealDate})});
  loadData();
  openClientCard(clientId);
}

async function clearPlannedDeal(clientId) {
  if (!confirm('Убрать планируемую сделку?')) return;
  await fetch(`${API_BASE}/api/update_planned_deal`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token:TOKEN, client_id:clientId, planned_deal:'', planned_deal_amount:0, planned_deal_date:''})});
  loadData();
  openClientCard(clientId);
}

// ── Client card: add deal / add activity ──────────────────────────────────────
async function openClientAddDeal() {
  if (!_openClientId) return;
  await _loadSelectLists();
  const panel = document.getElementById('addFormPanel');
  const clientName = document.getElementById('client-detail-title').textContent || '';
  panel.innerHTML = `
    <div class="add-form-title"><i data-lucide="banknote" size="18"></i>Сделка — ${esc(clientName)}</div>
    <form id="addEntityForm" onsubmit="_submitDeal(event)">
      <input type="hidden" name="client_id" value="${_openClientId}">
      <div class="add-form-group">
        <label class="add-form-label">Статус</label>
        <select class="add-form-input" name="deal_status">
          <option value="В работе" selected>В работе (состоявшаяся)</option>
          <option value="Запланирована">Запланирована</option>
        </select>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Услуга *</label>
        <input class="add-form-input" name="service" placeholder="Недвижимость / Счёт / Виза..." required>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Сумма ($)</label>
        <input class="add-form-input" name="deal_amount" type="number" placeholder="0">
      </div>
      <div class="add-form-actions">
        <button type="button" class="add-form-btn secondary" onclick="closeAddForm()">Отмена</button>
        <button type="submit" class="add-form-btn primary" id="addFormSubmit">Создать</button>
      </div>
    </form>`;
  document.getElementById('addFormOverlay').classList.add('open');
  lucide.createIcons();
}

async function openClientAddActivity() {
  if (!_openClientId) return;
  const panel = document.getElementById('addFormPanel');
  const clientName = document.getElementById('client-detail-title').textContent || '';
  panel.innerHTML = `
    <div class="add-form-title"><i data-lucide="calendar-plus" size="18"></i>Активность — ${esc(clientName)}</div>
    <form id="addEntityForm" onsubmit="_submitReminder(event)">
      <input type="hidden" name="client_id" value="${_openClientId}">
      <div class="add-form-group">
        <label class="add-form-label">Тип</label>
        <select class="add-form-input" name="activity_type">
          <option value="call">Звонок</option>
          <option value="meeting">Встреча</option>
          <option value="email">Email</option>
          <option value="task" selected>Задача</option>
          <option value="note">Заметка</option>
        </select>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Статус</label>
        <select class="add-form-input" name="status" onchange="document.querySelector('[name=result_note]').parentElement.style.display=this.value==='completed'?'block':'none'">
          <option value="planned" selected>Запланирована</option>
          <option value="completed">Завершена (состоялась)</option>
        </select>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Описание *</label>
        <input class="add-form-input" name="message" placeholder="Что нужно сделать / что произошло" required>
      </div>
      <div class="add-form-group">
        <label class="add-form-label">Дата и время</label>
        <input class="add-form-input" name="due_at" type="datetime-local">
      </div>
      <div class="add-form-group" style="display:none">
        <label class="add-form-label">Результат</label>
        <input class="add-form-input" name="result_note" placeholder="Итог активности">
      </div>
      <div class="add-form-actions">
        <button type="button" class="add-form-btn secondary" onclick="closeAddForm()">Отмена</button>
        <button type="submit" class="add-form-btn primary" id="addFormSubmit">Создать</button>
      </div>
    </form>`;
  document.getElementById('addFormOverlay').classList.add('open');
  lucide.createIcons();
}

// ── Utils ─────────────────────────────────────────────────────────────────────
function esc(s) {
  return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}
</script>
</body>
</html>"""


def run_server(port=8080):
    server_address = ('0.0.0.0', port)
    httpd = HTTPServer(server_address, CRMDashboardHandler)
    logger.info(f"Dashboard server starting on port {port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Server stopped")


if __name__ == '__main__':
    run_server(DASHBOARD_PORT)
