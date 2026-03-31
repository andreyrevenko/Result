#!/bin/bash
BACKUP_DIR="/opt/result-crm/backups"
DB="/opt/result-crm/database/result_crm.db"
mkdir -p "$BACKUP_DIR"
if [ -f "$DB" ]; then
    sqlite3 "$DB" ".backup '$BACKUP_DIR/result_crm_$(date +%Y%m%d_%H%M%S).db'"
fi
cd "$BACKUP_DIR" && ls -t *.db 2>/dev/null | tail -n +11 | xargs -r rm --
