#!/usr/bin/env bash
# Start (or update) the stack. Migrations run automatically in the one-shot "migrate" service first.
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
need_env
# shellcheck disable=SC2046
"${DC[@]}" $(profiles) up -d --remove-orphans
"${DC[@]}" ps
log "Logs: ./scripts/logs.sh   Health: docker compose ps (healthy)"
