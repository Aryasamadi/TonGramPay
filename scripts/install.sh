#!/usr/bin/env bash
# First-time installation on a Linux VPS: checks Docker, creates .env with generated secrets,
# builds the image and starts the stack. Never prints secrets to the terminal.
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
command -v docker >/dev/null || die "Docker is not installed. See docs/INSTALL_VPS.md"
"${DC[@]}" version >/dev/null || die "Docker Compose v2 is required"
umask 077
if [[ ! -f .env ]]; then
  cp .env.example .env
  rnd() { head -c "$1" /dev/urandom | base64 | tr -d '\n=+/' | cut -c1-"$2"; }
  set_kv() { sed -i "s|^$1=.*|$1=$2|" .env; }
  set_kv MASTER_KEY "$(head -c 32 /dev/urandom | base64 | tr -d '\n')"
  set_kv WEBHOOK_SECRET "$(rnd 64 64)"
  set_kv POSTGRES_PASSWORD "$(rnd 48 40)"
  set_kv BACKUP_PASSPHRASE "$(rnd 48 40)"
  read -r -s -p "BOT_TOKEN (input hidden): " tok; echo
  [[ "$tok" =~ ^[0-9]{5,12}:[A-Za-z0-9_-]{30,}$ ]] || die "BOT_TOKEN format is invalid"
  set_kv BOT_TOKEN "$tok"; unset tok
  read -r -p "Admin Telegram IDs (comma separated): " admins
  [[ "$admins" =~ ^[0-9]+(,[0-9]+)*$ ]] || die "ADMIN_IDS must be numeric IDs"
  set_kv ADMIN_IDS "$admins"
  read -r -p "Public domain for HTTPS webhook (empty = polling mode): " domain
  if [[ -n "$domain" ]]; then
    set_kv PUBLIC_DOMAIN "$domain"; set_kv WEBHOOK_PUBLIC_URL "https://$domain"; set_kv BOT_MODE webhook
  else
    set_kv BOT_MODE polling
  fi
  read -r -s -p "Toncenter API key (recommended, input hidden, empty to skip): " tk; echo
  [[ -n "$tk" ]] && set_kv TONCENTER_API_KEY "$tk"; unset tk
  chmod 600 .env
  log ".env created (mode 600). Back up MASTER_KEY and BACKUP_PASSPHRASE in a password manager NOW."
fi
mkdir -p backups && chmod 700 backups
log "Building image..."
"${DC[@]}" build
"$(dirname "$0")/start.sh"
