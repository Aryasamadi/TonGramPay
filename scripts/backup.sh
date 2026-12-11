#!/usr/bin/env bash
# Create an encrypted backup (pg_dump -> AES-256-GCM, key from BACKUP_PASSPHRASE) in ./backups.
# Cron example (daily 03:30):  30 3 * * * /opt/tonpay-bot/scripts/backup.sh >> /var/log/tonpay-backup.log 2>&1
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
need_env
"${DC[@]}" run --rm --no-deps -v "$PWD/backups:/backups" bot backup create
# keep last 30 backups
# names are tonpay-YYYYmmdd-HHMMSS.dump.enc, so reverse name order is newest first
find backups -maxdepth 1 -type f -name 'tonpay-*.dump.enc' | sort -r | tail -n +31 | xargs -r rm -f
log "Copy backups/ off this server (e.g. rclone/scp). The file is useless without BACKUP_PASSPHRASE."
