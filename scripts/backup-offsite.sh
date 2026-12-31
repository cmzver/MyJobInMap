#!/usr/bin/env bash
# FieldWorker — Off-site шифрованный бэкап PostgreSQL (cron-ready)
# =================================================================
# 1. Делает нативный custom-дамп pg_dump (-Fc) внутри контейнера Postgres.
# 2. Проверяет целостность архива через `pg_restore -l`.
# 3. Шифрует дамп симметричным AES256 (gpg) перед отправкой наружу.
# 4. Загружает в удалённое хранилище через rclone (S3 / Яндекс.Диск / B2 / SFTP)
#    и применяет политику хранения (RETENTION_DAYS).
#
# Пример cron (ежедневно в 03:15):
#   15 3 * * * BACKUP_PASSPHRASE_FILE=/root/.fw-backup.key \
#              RCLONE_REMOTE=s3:fieldworker-backups/prod \
#              /opt/fieldworker/scripts/backup-offsite.sh >> /var/log/fw-backup.log 2>&1

set -euo pipefail

PG_CONTAINER="${PG_CONTAINER:-fieldworker_postgres}"
PG_USER="${POSTGRES_USER:-fieldworker}"
PG_DB="${POSTGRES_DB:-fieldworker_db}"
LOCAL_DIR="${LOCAL_DIR:-/var/backups/fieldworker}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
RCLONE_REMOTE="${RCLONE_REMOTE:-}"
BACKUP_PASSPHRASE_FILE="${BACKUP_PASSPHRASE_FILE:-}"

mkdir -p "$LOCAL_DIR"
STAMP="$(date -u +%Y%m%d_%H%M%S)"
DUMP_FILE="${LOCAL_DIR}/fieldworker_${STAMP}.dump"
ENC_FILE="${DUMP_FILE}.gpg"

cleanup_tmp() {
  rm -f "${DUMP_FILE}.tmp"
}
trap cleanup_tmp EXIT

echo "[$(date -u +%FT%TZ)] Starting PostgreSQL dump from ${PG_CONTAINER}/${PG_DB}..."
docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" -Fc --no-owner > "${DUMP_FILE}.tmp"
mv "${DUMP_FILE}.tmp" "$DUMP_FILE"

TABLE_COUNT="$(docker exec -i "$PG_CONTAINER" pg_restore -l < "$DUMP_FILE" | grep -c 'TABLE DATA' || true)"
if [[ "$TABLE_COUNT" -lt 1 ]]; then
  echo "[ERROR] Backup verification failed: no TABLE DATA entries in $DUMP_FILE" >&2
  exit 1
fi
echo "[$(date -u +%FT%TZ)] Verified dump (${TABLE_COUNT} table data entries, $(du -h "$DUMP_FILE" | cut -f1))."

TARGET_FILE="$DUMP_FILE"
if [[ -n "$BACKUP_PASSPHRASE_FILE" && -f "$BACKUP_PASSPHRASE_FILE" ]]; then
  gpg --batch --yes --symmetric --cipher-algo AES256 \
    --passphrase-file "$BACKUP_PASSPHRASE_FILE" \
    --output "$ENC_FILE" "$DUMP_FILE"
  rm -f "$DUMP_FILE"
  TARGET_FILE="$ENC_FILE"
  echo "[$(date -u +%FT%TZ)] Encrypted backup -> ${ENC_FILE}."
fi

if [[ -n "$RCLONE_REMOTE" ]]; then
  rclone copy "$TARGET_FILE" "$RCLONE_REMOTE" --transfers 1 --retries 3
  rclone delete "$RCLONE_REMOTE" --min-age "${RETENTION_DAYS}d"
  echo "[$(date -u +%FT%TZ)] Uploaded to ${RCLONE_REMOTE} (retention ${RETENTION_DAYS}d)."
else
  echo "[WARN] RCLONE_REMOTE is empty — backup stored locally only (${TARGET_FILE})."
fi

# Локальная ротация старых файлов
find "$LOCAL_DIR" -maxdepth 1 -type f \( -name 'fieldworker_*.dump' -o -name 'fieldworker_*.dump.gpg' \) \
  -mtime +"$RETENTION_DAYS" -delete
echo "[$(date -u +%FT%TZ)] Done."
