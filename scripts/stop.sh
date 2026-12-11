#!/usr/bin/env bash
# Stop all services (data is kept in the pgdata volume).
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
# shellcheck disable=SC2046
"${DC[@]}" $(profiles) stop
