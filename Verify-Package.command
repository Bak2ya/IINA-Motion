#!/bin/bash
set -euo pipefail
DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
python3 "$DIR/bridge_install.py" check
if [ "${1:-}" != '--check' ]; then read -r -p 'Return으로 닫기: ' _ || true; fi
