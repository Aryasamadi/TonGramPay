#!/usr/bin/env bash
# Restore an encrypted backup into the database. DESTRUCTIVE: replaces current data.
# Usage: ./scripts/restore.sh backups/tonpay-YYYYmmdd-HHMMSS.dump.enc
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
need_env
f="${1:-}"; [[ -f "$f" ]] || die "backup file not found: $f"
"${DC[@]}" run --rm --no-deps -v "$PWD/backups:/backups" bot backup verify "/backups/$(basename "$f")"
read -r -p "This REPLACES the current database. Type RESTORE to continue: " ok
[[ "$ok" == "RESTORE" ]] || die "aborted"
"${DC[@]}" stop bot worker
"${DC[@]}" up -d db
"${DC[@]}" run --rm --no-deps -v "$PWD/backups:/backups" bot backup restore "/backups/$(basename "$f")"
"${DC[@]}" run --rm --no-deps migrate migrate
"$(dirname "$0")/start.sh"
log "Restore finished. The worker re-scans recipient accounts from saved cursors, so payments made during"
log "the outage are still detected."
