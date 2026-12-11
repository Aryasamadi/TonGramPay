#!/usr/bin/env bash
# Build the release ZIP (no secrets, no .env, no backups).
set -euo pipefail
cd "$(dirname "$0")/.."
ver=$(python3 -c "import re;print(re.search(r'VERSION = \"(.+)\"', open('src/tonpay/version.py').read()).group(1))")
mkdir -p dist
out="dist/tonpay-bot-${ver}.zip"
rm -f "$out"
git ls-files -z 2>/dev/null | xargs -0 zip -q "$out" 2>/dev/null || \
  zip -qr "$out" . -x '.git/*' '.env' 'backups/*' 'dist/*' '*/__pycache__/*' '*.pyc'
if unzip -l "$out" | grep -E '(^|/)\.env$'; then echo "refusing: .env inside zip" >&2; exit 1; fi
sha256sum "$out" | tee "$out.sha256"
