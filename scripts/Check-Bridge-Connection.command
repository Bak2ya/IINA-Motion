#!/bin/bash
# IINA-Motion 2W read-only bridge diagnostics, never starts a server.
set -euo pipefail
DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
ROOT="$HOME/Library/Application Support/IINA-Motion-Bridge"
HELPER="$ROOT/runtime/bridge_manager_2u.py"
ENGINE="$ROOT/runtime/experiment2u_integrated.py"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
if [[ "${1:-}" == "--check" ]]; then
    test -f "$DIR/../engine/bridge_manager_2u.py"
    test -f "$DIR/../engine/experiment2u_integrated.py"
    command -v python3 >/dev/null
    python3 - "$DIR/../engine/bridge_manager_2u.py" <<'PY'
import ast, pathlib, sys
ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
PY
    echo "[2W CHECK] 진단 스크립트·브리지 소스 정상"
    exit 0
fi
printf '\n[2W 브리지 연결 상태 - 읽기 전용 검사]\n'
if [[ -f "$HELPER" ]]; then echo '브리지 관리 파일: 있음'; else echo '브리지 관리 파일: 없음'; fi
if [[ -f "$ENGINE" ]]; then echo '60fps 엔진 파일: 있음'; else echo '60fps 엔진 파일: 없음'; fi
if [[ -f "$HELPER" && -f "$ENGINE" ]]; then
    echo '브리지 관리자 실제 상태 응답:'
    python3 -B "$HELPER" diagnose || echo '[주의] 상태 응답 실패. 파일 접근 권한 또는 Python 실행 환경을 확인하세요.'
else
    echo '[안내] Install-Bridge.command를 같은 폴더에서 실행하면 됩니다.'
fi
printf '%s\n' '이 명령은 영상/브리지를 시작하지 않고, 원본·IINA 설정을 변경하지 않습니다.'
if [[ "${1:-}" != '--no-pause' ]]; then read -r -p 'Return으로 닫기: ' _; fi
