"""
fix_deal_dates.py — Исправляет даты сделок: берёт Invoice Date из Excel и обновляет opened_at в БД.
Также обновляет created_at клиентов, созданных импортом, на дату первой сделки.
"""
import os, sys, sqlite3
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import pandas as pd
except ImportError:
    os.system(f"{sys.executable} -m pip install pandas openpyxl --quiet")
    import pandas as pd

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database", "result_crm.db")

def safe_date(val):
    if val is None:
        return ""
    if hasattr(val, 'strftime'):
        return val.strftime('%Y-%m-%d')
    s = str(val).strip()
    if not s or s == 'NaT' or s == 'nan':
        return ""
    return s

def safe_str(val):
    if val is None:
        return ""
    try:
        import math
        if isinstance(val, float) and math.isnan(val):
            return ""
    except:
        pass
    return str(val).strip()

def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    possible_paths = [
        os.path.join(script_dir, "Result_Revenue Tracker Actual.xlsx"),
        os.path.join(script_dir, "..", "Result_Revenue Tracker Actual.xlsx"),
    ]
    excel_path = None
    for p in possible_paths:
        if os.path.exists(p):
            excel_path = os.path.abspath(p)
            break
    if not excel_path:
        print("❌ Excel файл не найден!")
        sys.exit(1)

    print(f"📂 Excel: {excel_path}")
    print(f"💾 БД: {DB_PATH}")

    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode = WAL")

    xls = pd.ExcelFile(excel_path)

    total_updated = 0
    total_skipped = 0
    client_dates = {}  # client_name -> earliest deal date

    for sheet_name in ["DEALS 2025", "DEALS 2026"]:
        if sheet_name not in xls.sheet_names:
            continue
        print(f"\n═══ {sheet_name} ═══")
        df = pd.read_excel(xls, sheet_name=sheet_name, header=None)

        for i in range(5, len(df)):
            deal_ref = safe_str(df.iloc[i, 0])
            client_name = safe_str(df.iloc[i, 1])
            if not deal_ref or not client_name:
                continue
            if client_name.lower() in ('total', 'итого'):
                continue

            # Deal Date (col 10) или Invoice Date (col 11)
            deal_date = safe_date(df.iloc[i, 10])
            invoice_date = safe_date(df.iloc[i, 11])
            best_date = deal_date or invoice_date

            if not best_date:
                total_skipped += 1
                continue

            # Обновляем opened_at в deals
            cur = conn.execute(
                "UPDATE deals SET opened_at=? WHERE deal_ref=?",
                (best_date, deal_ref)
            )
            if cur.rowcount > 0:
                print(f"  ✅ {deal_ref}: {client_name} → opened_at={best_date}")
                total_updated += 1
            else:
                total_skipped += 1

            # Запоминаем самую раннюю дату для клиента
            primary_name = client_name.split("|")[0].strip().lower()
            if primary_name not in client_dates or best_date < client_dates[primary_name]:
                client_dates[primary_name] = best_date

    # Обновляем created_at клиентов, созданных импортом
    print(f"\n═══ Обновление дат клиентов ═══")
    clients_updated = 0
    for name, earliest_date in client_dates.items():
        cur = conn.execute(
            "UPDATE clients SET created_at=? WHERE LOWER(full_name)=? AND source='Excel Import'",
            (earliest_date + "T00:00:00+04:00", name)
        )
        if cur.rowcount > 0:
            clients_updated += 1

    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.commit()
    conn.close()

    print(f"\n═══════════════════════════════")
    print(f"  Сделок обновлено:  {total_updated}")
    print(f"  Сделок пропущено:  {total_skipped}")
    print(f"  Клиентов обновлено: {clients_updated}")
    print(f"✅ Готово!")

if __name__ == "__main__":
    main()
