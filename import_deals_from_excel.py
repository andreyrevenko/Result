"""
import_deals_from_excel.py — Импорт клиентов и сделок из Excel в CRM Result
Запуск: python import_deals_from_excel.py

Что делает:
1. Читает файл Result_Revenue Tracker Actual.xlsx (оба листа: DEALS 2025, DEALS 2026)
2. Создаёт клиентов со статусом "В работе" и привязкой к менеджеру
3. Создаёт сделки с полными финансовыми данными
4. Дедупликация: не создаёт клиента если он уже есть в базе
"""

import os
import sys
import sqlite3
import re
from datetime import datetime, timezone, timedelta

# Добавляем текущую директорию в PATH
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import pandas as pd
except ImportError:
    print("Установка pandas...")
    os.system(f"{sys.executable} -m pip install pandas openpyxl --quiet")
    import pandas as pd

# ── Путь к базе ──
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database", "result_crm.db")
DUBAI_TZ = timezone(timedelta(hours=4))

def now_dubai():
    return datetime.now(DUBAI_TZ).isoformat()

# ── Маппинг брокеров из Excel → менеджеры CRM ──
# Каждый брокер — реальный сотрудник, записываем под его именем
BROKER_TO_MANAGER = {
    "andrey revenko": "Андрей",
    "aleksandr shibaev": "Александр",
    "alex shibaev": "Александр",
    "marisa": "Marisa",
    "marisa yefremchenko": "Marisa",
    "maryna yefremchenko": "Marisa",
    "nikita pogorelenko": "Nikita Pogorelenko",
    "alex melik": "Alex Melik",
    "aleksandr melik": "Alex Melik",
    "kirill babkin": "Kirill Babkin",
    "oxana kukharchuk": "Oxana Kukharchuk",
    "ek": "EK",
    "as": "Александр",
}

# Аббревиатуры и составные имена
ABBREV_MAP = {
    "ar": "Андрей",
    "as": "Александр",
    "ek": "EK",
}

def resolve_manager(broker_name: str) -> str:
    """Определить менеджера CRM по имени брокера из Excel."""
    if not broker_name or not str(broker_name).strip():
        return "Андрей"

    name = str(broker_name).strip()

    # Прямое совпадение
    key = name.lower()
    if key in BROKER_TO_MANAGER:
        return BROKER_TO_MANAGER[key]

    # Составные имена типа "AR+AS", "EK + AS"
    if "+" in name:
        parts = [p.strip().lower() for p in name.split("+")]
        first = parts[0]
        if first in ABBREV_MAP:
            return ABBREV_MAP[first]
        if first in BROKER_TO_MANAGER:
            return BROKER_TO_MANAGER[first]

    # Имена с процентами типа "Kirill Babkin 35%\nAndrey Revenko 45%"
    lines = name.split("\n")
    first_line = lines[0].strip()
    # Убираем проценты
    clean = re.sub(r'\d+%', '', first_line).strip()
    if clean.lower() in BROKER_TO_MANAGER:
        return BROKER_TO_MANAGER[clean.lower()]

    # Частичное совпадение
    for pattern, mgr in BROKER_TO_MANAGER.items():
        if pattern in key or key in pattern:
            return mgr

    print(f"  ⚠ Неизвестный брокер: '{name}' → Андрей (по умолчанию)")
    return "Андрей"


def map_status(excel_status: str) -> str:
    """Маппинг статуса сделки из Excel → CRM."""
    if not excel_status:
        return "В работе"
    s = str(excel_status).strip().lower()
    if "activated" in s and "received" in s:
        return "Закрыта"
    if "activated" in s:
        return "Закрыта"  # Activated but not received — сделка закрыта, оплата ожидается
    if "process" in s:
        return "В работе"
    return "В работе"


def map_sale_type(excel_type: str) -> str:
    """Маппинг типа сделки Sale/Resale → Первичная/Вторичная."""
    if not excel_type:
        return ""
    t = str(excel_type).strip().lower()
    if t == "sale":
        return "Первичная"
    if t in ("resale", "secondary"):
        return "Вторичная"
    if "rent" in t:
        return "Аренда"
    if "mortgage" in t:
        return "Ипотечная комиссия"
    return str(excel_type).strip()


def safe_float(val) -> float:
    """Безопасное преобразование в float."""
    if val is None or (hasattr(val, '__class__') and val.__class__.__name__ == 'NaTType'):
        return 0.0
    try:
        import math
        f = float(val)
        return 0.0 if math.isnan(f) else f
    except (ValueError, TypeError):
        return 0.0


def safe_str(val) -> str:
    """Безопасное преобразование в строку."""
    if val is None or (hasattr(val, '__class__') and val.__class__.__name__ == 'NaTType'):
        return ""
    try:
        import math
        if isinstance(val, float) and math.isnan(val):
            return ""
    except:
        pass
    return str(val).strip()


def safe_date(val) -> str:
    """Преобразование даты в ISO формат."""
    if val is None:
        return ""
    if hasattr(val, 'strftime'):
        return val.strftime('%Y-%m-%d')
    s = str(val).strip()
    if not s or s == 'NaT' or s == 'nan':
        return ""
    return s


def main():
    # ── Найти Excel файл ──
    script_dir = os.path.dirname(os.path.abspath(__file__))

    # Ищем файл в нескольких местах
    possible_paths = [
        os.path.join(script_dir, "..", "Result_Revenue Tracker Actual.xlsx"),
        os.path.join(script_dir, "Result_Revenue Tracker Actual.xlsx"),
        os.path.join(script_dir, "..", "..", "Result_Revenue Tracker Actual.xlsx"),
        # Путь из Cowork uploads
        "/sessions/optimistic-relaxed-archimedes/mnt/uploads/Result_Revenue Tracker Actual.xlsx",
    ]

    excel_path = None
    for p in possible_paths:
        if os.path.exists(p):
            excel_path = os.path.abspath(p)
            break

    if not excel_path:
        print("❌ Файл Result_Revenue Tracker Actual.xlsx не найден!")
        print("   Положите файл рядом со скриптом или в папку выше.")
        print(f"   Текущая директория: {script_dir}")
        sys.exit(1)

    print(f"📂 Excel файл: {excel_path}")
    print(f"💾 База данных: {DB_PATH}")
    print()

    # ── Подключение к базе ──
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = OFF")

    now = now_dubai()

    # ── Проверить что таблицы имеют нужные колонки ──
    deal_cols = [r[1] for r in conn.execute("PRAGMA table_info(deals)").fetchall()]
    needed_cols = {
        'deal_type': "TEXT DEFAULT 'Недвижимость'",
        'sale_type': "TEXT DEFAULT ''",
        'project_name': "TEXT DEFAULT ''",
        'unit_number': "TEXT DEFAULT ''",
        'developer': "TEXT DEFAULT ''",
        'unit_price': "REAL DEFAULT 0",
        'commission_pct': "REAL DEFAULT 0",
        'gross_profit': "REAL DEFAULT 0",
        'net_profit': "REAL DEFAULT 0",
        'deal_ref': "TEXT DEFAULT ''",
        'aml_reference': "TEXT DEFAULT ''",
        'nationality': "TEXT DEFAULT ''",
        'invoice_date': "TEXT DEFAULT ''",
        'broker_split': "TEXT DEFAULT ''",
    }
    for col_name, col_def in needed_cols.items():
        if col_name not in deal_cols:
            print(f"  Добавляю колонку deals.{col_name}")
            conn.execute(f"ALTER TABLE deals ADD COLUMN {col_name} {col_def}")
    conn.commit()

    # ── Загрузить существующих клиентов для дедупликации ──
    existing_clients = {}
    for r in conn.execute("SELECT id, full_name, manager_name FROM clients WHERE is_archived=0").fetchall():
        existing_clients[r[1].strip().lower()] = {'id': r[0], 'name': r[1], 'manager': r[2]}

    print(f"📊 Существующих клиентов в CRM: {len(existing_clients)}")

    # ── Загрузить существующие сделки для дедупликации по deal_ref ──
    existing_deals = set()
    for r in conn.execute("SELECT deal_ref FROM deals WHERE deal_ref != '' AND deal_ref IS NOT NULL").fetchall():
        existing_deals.add(r[0].strip())
    print(f"📊 Существующих сделок в CRM: {len(existing_deals)}")
    print()

    # ── Читать Excel ──
    xls = pd.ExcelFile(excel_path)

    total_clients_created = 0
    total_clients_updated = 0
    total_deals_created = 0
    total_deals_skipped = 0

    for sheet_name in ["DEALS 2025", "DEALS 2026"]:
        if sheet_name not in xls.sheet_names:
            print(f"⚠ Лист '{sheet_name}' не найден, пропускаю")
            continue

        print(f"═══════════════════════════════════════")
        print(f"  Обработка листа: {sheet_name}")
        print(f"═══════════════════════════════════════")

        df = pd.read_excel(xls, sheet_name=sheet_name, header=None)

        # Данные начинаются с строки 5 (0-indexed)
        for i in range(5, len(df)):
            # Пропускаем пустые строки и строки с итогами
            deal_id = safe_str(df.iloc[i, 0])
            client_name_raw = safe_str(df.iloc[i, 1])

            if not client_name_raw or not deal_id:
                continue
            if client_name_raw.lower() in ('total', 'итого', ''):
                continue

            # ── Данные из Excel ──
            aml_ref = safe_str(df.iloc[i, 2])
            uae_resident = safe_str(df.iloc[i, 3])
            nationality = safe_str(df.iloc[i, 4])
            broker_name = safe_str(df.iloc[i, 5])
            project = safe_str(df.iloc[i, 6])
            unit = safe_str(df.iloc[i, 7])
            sale_resale = safe_str(df.iloc[i, 8])
            developer = safe_str(df.iloc[i, 9])
            deal_date = safe_date(df.iloc[i, 10])
            invoice_date = safe_date(df.iloc[i, 11])
            unit_price = safe_float(df.iloc[i, 13])
            commission_pct = safe_float(df.iloc[i, 14])
            deal_amount = safe_float(df.iloc[i, 15])
            status = safe_str(df.iloc[i, 16])
            notes = safe_str(df.iloc[i, 17])
            gross_profit = safe_float(df.iloc[i, 27])
            net_profit = safe_float(df.iloc[i, 34])

            # Broker split info (cols 28-33)
            broker1_pct = safe_float(df.iloc[i, 28])
            broker1_fee = safe_float(df.iloc[i, 29])
            broker2_pct = safe_float(df.iloc[i, 30])
            broker2_fee = safe_float(df.iloc[i, 31])
            broker_split_info = ""
            if broker1_pct > 0:
                broker_split_info = f"B1: {broker1_pct*100:.0f}% = {broker1_fee:,.0f}"
            if broker2_pct > 0:
                broker_split_info += f" | B2: {broker2_pct*100:.0f}% = {broker2_fee:,.0f}"

            # ── Менеджер ──
            manager = resolve_manager(broker_name)

            # ── Маппинг статуса и типа ──
            deal_status = map_status(status)
            sale_type = map_sale_type(sale_resale)

            # ── Если deal_amount = 0, рассчитать ──
            if deal_amount == 0 and unit_price > 0 and commission_pct > 0:
                deal_amount = unit_price * commission_pct

            # ── Клиенты: обработка множественных (через |) ──
            client_names = [n.strip() for n in client_name_raw.split("|") if n.strip()]
            primary_client_name = client_names[0]

            # ── Создать/найти клиента ──
            client_key = primary_client_name.lower()
            if client_key in existing_clients:
                client_id = existing_clients[client_key]['id']
                # Обновить статус на В работе и менеджера
                conn.execute(
                    "UPDATE clients SET status='В работе', manager_name=?, updated_at=? WHERE id=?",
                    (manager, now, client_id)
                )
                total_clients_updated += 1
            else:
                # Создать нового клиента
                extra = ""
                if uae_resident:
                    extra += f"UAE Resident: {uae_resident}"
                if len(client_names) > 1:
                    extra += f"\nСвязанные лица: {', '.join(client_names[1:])}"

                cur = conn.execute(
                    """INSERT INTO clients
                       (full_name, partner_id, gender, age, initial_request,
                        additional_services, budget, net_worth, phone, preferred_contact,
                        status, next_step, next_step_date, source, is_archived,
                        extra_info, manager_name, email, birthday,
                        planned_deal, planned_deal_amount, planned_deal_date,
                        created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (primary_client_name, None, "", None, f"Недвижимость: {project}",
                     "", unit_price, None, "", "",
                     "В работе", "", None, "Excel Import", 0,
                     extra, manager, "", "",
                     "", 0, "",
                     now, now)
                )
                client_id = cur.lastrowid
                existing_clients[client_key] = {'id': client_id, 'name': primary_client_name, 'manager': manager}
                total_clients_created += 1

            # ── Создать дополнительных клиентов (если несколько через |) ──
            for extra_name in client_names[1:]:
                ekey = extra_name.lower()
                if ekey not in existing_clients:
                    cur2 = conn.execute(
                        """INSERT INTO clients
                           (full_name, partner_id, gender, age, initial_request,
                            additional_services, budget, net_worth, phone, preferred_contact,
                            status, next_step, next_step_date, source, is_archived,
                            extra_info, manager_name, email, birthday,
                            planned_deal, planned_deal_amount, planned_deal_date,
                            created_at, updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (extra_name, None, "", None, f"Связан с {primary_client_name}",
                         "", 0, None, "", "",
                         "В работе", "", None, "Excel Import", 0,
                         f"Основной клиент: {primary_client_name}", manager, "", "",
                         "", 0, "",
                         now, now)
                    )
                    existing_clients[ekey] = {'id': cur2.lastrowid, 'name': extra_name, 'manager': manager}
                    total_clients_created += 1

            # ── Создать сделку (дедупликация по deal_ref) ──
            if deal_id and deal_id in existing_deals:
                total_deals_skipped += 1
                continue
            opened = deal_date if deal_date else (invoice_date if invoice_date else "")

            conn.execute(
                """INSERT INTO deals
                   (client_id, partner_id, service, deal_amount, partner_commission,
                    status, manager_name, opened_at, is_archived, created_at, updated_at,
                    deal_type, sale_type, project_name, unit_number, developer,
                    unit_price, commission_pct, gross_profit, net_profit,
                    deal_ref, aml_reference, nationality, invoice_date, broker_split)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (client_id, 0, "Недвижимость", deal_amount, 0,
                 deal_status, manager, opened, 0, now, now,
                 "Недвижимость", sale_type, project, str(unit), developer,
                 unit_price, commission_pct, gross_profit, net_profit,
                 deal_id, aml_ref, nationality, invoice_date, broker_split_info)
            )
            total_deals_created += 1

            print(f"  ✅ {deal_id}: {primary_client_name} → {manager} | {project} | {deal_amount:,.0f} AED | {deal_status}")

    # ── Коммит и checkpoint ──
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.commit()
    conn.close()

    print()
    print("═══════════════════════════════════════")
    print("            ИТОГО ИМПОРТ")
    print("═══════════════════════════════════════")
    print(f"  🆕 Новых клиентов создано:    {total_clients_created}")
    print(f"  🔄 Клиентов обновлено:        {total_clients_updated}")
    print(f"  📋 Сделок создано:            {total_deals_created}")
    print(f"  ⏭  Сделок пропущено (дубли): {total_deals_skipped}")
    print()
    print("✅ Импорт завершён! Обнови дашборд (F5) чтобы увидеть данные.")


if __name__ == "__main__":
    main()
