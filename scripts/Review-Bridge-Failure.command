#!/bin/bash
set -euo pipefail
DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
PY="$(command -v python3)"
HELPER="$HOME/Library/Application Support/IINA-Motion-Bridge/runtime/bridge_manager_2u.py"
if [[ "${1:-}" == "--check" ]]; then
 test -f "$DIR/../engine/bridge_manager_2u.py"
 "$PY" "$DIR/../engine/bridge_manager_2u.py" --help >/dev/null
 echo '[2W CHECK] 브리지 진단 파일 정상'
 exit 0
fi
printf '\n[2W 첫 영상 조각 실패 원인 재분석 · 읽기 전용]\n'
# Use this packaged manager for diagnosis. Old installed helpers do not have
# the diagnose subcommand and should not require a reinstall just to read logs.
"$PY" "$DIR/../engine/bridge_manager_2u.py" diagnose
printf '%s\n' '첫 영상 조각의 오류 범주와 종료 코드만 표시하며 원본 경로·HLS 토큰·로그 원문은 표시하지 않습니다.'
if [[ "${1:-}" != "--no-pause" ]]; then read -r -p 'Return으로 종료: ' _; fi
