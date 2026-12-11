#!/usr/bin/env bash
source "$(dirname "$0")/lib.sh"
"${DC[@]}" logs -f --tail=200 "${@:-bot worker}"
