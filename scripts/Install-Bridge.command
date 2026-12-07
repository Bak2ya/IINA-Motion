#!/bin/bash
set -euo pipefail
DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
case "${1:-}" in
  --check) exec python3 "$DIR/../engine/bridge_install.py" check ;;
  --rollback) action=rollback ;;
  ''|--no-pause) action=install ;;
  *) echo '사용법: --check | --rollback | --no-pause'; exit 2 ;;
esac
status=0
python3 "$DIR/../engine/bridge_install.py" "$action" || status=$?
if [ "${1:-}" != '--no-pause' ]; then read -r -p 'Return으로 닫기: ' _ || true; fi
exit "$status"
