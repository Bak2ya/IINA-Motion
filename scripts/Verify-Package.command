#!/bin/bash
set -euo pipefail
DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
"$DIR/../../Install-IINA-Motion.command" --check
python3 "$DIR/../engine/bridge_install.py" check
if [ "${1:-}" != '--check' ]; then read -r -p 'Return으로 닫기: ' _ || true; fi
