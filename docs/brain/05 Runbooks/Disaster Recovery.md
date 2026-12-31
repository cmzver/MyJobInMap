# Disaster Recovery Runbook (FieldWorker)

Документ описывает целевые показатели восстановления (**RPO/RTO**) и пошаговые
процедуры при потере базы данных, повреждении диска или полном выходе из строя VPS.

---

## 1. Целевые показатели

| Параметр | Цель | Как обеспечивается |
| :--- | :--- | :--- |
| **RPO** (макс. потеря данных) | ≤ 24 ч (≤ 1 ч при почасовом cron) | `scripts/backup-offsite.sh` (ежедневный `pg_dump -Fc` + AES256 + `rclone` в S3) + встроенный планировщик `BACKUP_SCHEDULER_ENABLED=true` |
| **RTO** (время восстановления) | ≤ 45 мин | `scripts/sync-update-server.ps1 -Provision` + `pg_restore` |
| **Проверка бэкапов** | Еженедельно в CI + раз в месяц на prod-копии | `server/scripts/verify_backup_restore.py` в `.github/workflows/ci-server.yml` |

---

## 2. Сценарий A — Повреждение БД или ошибочная миграция (хост жив)

1. Остановить запись в БД (погасить `server`, `worker`, `telegram-bot`):
   ```bash
   cd /opt/fieldworker
   docker compose -f docker-compose.postgres.yml stop server worker telegram-bot
   ```
2. Сделать аварийный снимок текущего состояния перед откатом:
   ```bash
   docker exec fieldworker_postgres pg_dump -U fieldworker -d fieldworker_db -Fc --no-owner > /var/backups/fieldworker/pre_dr_$(date -u +%Y%m%d_%H%M%S).dump
   ```
3. Если бэкап зашифрован (`.dump.gpg`), расшифровать:
   ```bash
   gpg --batch --yes --decrypt --passphrase-file /root/.fw-backup.key \
     --output /tmp/restore.dump /var/backups/fieldworker/fieldworker_YYYYMMDD_HHMMSS.dump.gpg
   ```
4. Проверить содержимое архива и восстановить:
   ```bash
   docker exec -i fieldworker_postgres pg_restore -l < /tmp/restore.dump | grep -c 'TABLE DATA'
   docker exec -i fieldworker_postgres pg_restore -U fieldworker -d fieldworker_db \
     --clean --if-exists --no-owner --exit-on-error < /tmp/restore.dump
   rm -f /tmp/restore.dump
   ```
5. Прогнать миграции (если релиз новее дампа) и поднять стек:
   ```bash
   docker compose -f docker-compose.postgres.yml up -d
   curl -fsS http://127.0.0.1:8001/health/ready
   ```

---

## 3. Сценарий B — Полная потеря VPS

1. Развернуть новый Ubuntu/Debian VPS, настроить SSH-ключ и обновить DNS (`DuckDNS`/A-запись).
2. Выполнить первичный bootstrap сервера с рабочей машины:
   ```powershell
   .\scripts\sync-update-server.ps1 -Server root@<NEW_HOST> -SshKeyPath ~/.ssh/fieldworker_deploy -Provision
   ```
3. Скопировать на сервер секреты из менеджера паролей (не из git):
   - `/opt/fieldworker/.env` (`POSTGRES_PASSWORD`, `GRAFANA_PASSWORD`)
   - `/opt/fieldworker/server/.env` (`SECRET_KEY`, `CORS_ORIGINS`, `BEWARD_*`, `VAPID_*`, `DADATA_API_KEY`, `SENTRY_DSN`)
   - `/opt/fieldworker/server/firebase-service-account.json`
   - `/opt/fieldworker/bot/.env` (`TELEGRAM_BOT_TOKEN`, `ALLOWED_CHAT_IDS`, `ADMIN_USER_IDS`, `API_USERNAME`, `API_PASSWORD`)
   - `/opt/fieldworker/deploy/wireguard/wg-intercom.conf` (отдельный prod-пир)
4. Скачать последний зашифрованный бэкап из off-site хранилища (`rclone copy s3:fieldworker-backups/prod/... /tmp/`), поднять только `db` (`docker compose -f docker-compose.postgres.yml up -d db`), выполнить шаг 3–5 из Сценария A.
5. Восстановить загруженные файлы (`server_uploads`) из off-site копии, если включена их синхронизация.
6. Проверить:
   - `curl -fsS https://<DOMAIN>/health` → `200 OK`
   - вход в портал (HttpOnly cookie + CSRF refresh)
   - `/api/admin/security/audit` и `/api/admin/system/health` под суперадмином
   - отправку push-уведомления и WebSocket в чате.

---

## 4. Ежемесячный DR-дрилл (15 минут)

Раз в месяц проверить восстановление реального production-дампа во временную БД (без остановки прода):
```bash
docker exec fieldworker_postgres createdb -U fieldworker dr_drill_tmp
gpg --batch --yes --decrypt --passphrase-file /root/.fw-backup.key /var/backups/fieldworker/<LATEST>.dump.gpg \
  | docker exec -i fieldworker_postgres pg_restore -U fieldworker -d dr_drill_tmp --no-owner --exit-on-error
docker exec fieldworker_postgres psql -U fieldworker -d dr_drill_tmp -c "SELECT count(*) FROM tasks; SELECT version_num FROM alembic_version;"
docker exec fieldworker_postgres dropdb -U fieldworker dr_drill_tmp
```
