#!/usr/bin/env bash
# Run pending migrations explicitly (also done automatically by start.sh). --check lists pending only.
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
need_env
"${DC[@]}" run --rm --no-deps migrate migrate "$@"
