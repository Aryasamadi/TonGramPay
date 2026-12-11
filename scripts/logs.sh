#!/usr/bin/env bash
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"
"${DC[@]}" logs -f --tail=200 "${@:-bot worker}"
