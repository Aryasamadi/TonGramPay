#!/usr/bin/env bash
# Update to a new release: backup first, then rebuild and restart (migrations run automatically).
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
need_env
"$(dirname "$0")/backup.sh"
git pull --ff-only 2>/dev/null || log "not a git checkout; copy the new release files manually"
"${DC[@]}" build
"$(dirname "$0")/start.sh"
