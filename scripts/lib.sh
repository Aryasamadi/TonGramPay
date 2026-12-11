#!/usr/bin/env bash
# Shared helpers for TonPay scripts.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
# DC is used by the scripts that source this file.
# shellcheck disable=SC2034
if docker compose version >/dev/null 2>&1; then DC=(docker compose); else DC=(docker-compose); fi
log() { printf '\033[1;34m[tonpay]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[tonpay] %s\033[0m\n' "$*" >&2; exit 1; }
need_env() { [[ -f .env ]] || die ".env not found. Run ./scripts/install.sh first."; }
profiles() { if grep -qE '^BOT_MODE=webhook' .env && grep -qE '^PUBLIC_DOMAIN=.+' .env; then echo "--profile https"; fi; }
