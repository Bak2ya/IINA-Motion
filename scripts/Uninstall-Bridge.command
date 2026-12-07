#!/bin/bash
set -euo pipefail
DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if [ "${1:-}" = '--check' ]; then exec python3 "$DIR/../engine/bridge_install.py" check; fi
status=0
python3 "$DIR/../engine/bridge_install.py" uninstall || status=$?
echo '플러그인은 IINA → 설정 → 플러그인에서 제거할 수 있습니다.'
if [ "${1:-}" != '--no-pause' ]; then read -r -p 'Return으로 닫기: ' _ || true; fi
exit "$status"
