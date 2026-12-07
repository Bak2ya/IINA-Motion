#!/bin/bash
set -u
DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
mode=remove
python=
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if [[ "$candidate" == /usr/bin/python3 ]] && ! /usr/bin/xcode-select -p >/dev/null 2>&1; then continue; fi
    if [[ -x "$candidate" ]] && "$candidate" -B -c 'import sys; raise SystemExit(sys.version_info < (3,10))' >/dev/null 2>&1; then
        python="$candidate"
        break
    fi
done
if [[ -n "$python" ]]; then
    status=0
    "$python" -B "$DIR/Resources/engine/motion_admin.py" "$mode" "$@" || status=$?
else
    status=2
    printf '%s\n' '의존성 미충족 · Python 3.10 이상이 필요합니다.'
    support="$HOME/Library/Application Support"
    if [[ ! -e "$support/IINA-Motion-Bridge" && ! -e "$support/IINA-Motion" &&
          ! -e "$support/com.colliderli.iina/plugins/com.bak2ya.iina-motion-exp2e-playhead.iinaplugin" &&
          ! -e "$support/com.colliderli.iina/plugins/com.bak2ya.iina-motion-interpolation.iinaplugin" ]]; then
        printf '%s\n' '완전 미설치 · 기본 경로에 구성요소가 없습니다.'
    else
        printf '%s\n' '부분 검사 · 설치 경로가 있습니다. Python을 준비한 후 상세 검사할 수 있습니다.'
    fi
fi
if [[ -t 0 && "$#" -eq 0 ]]; then read -r -p 'Return으로 닫기: ' _ || true; fi
exit "$status"
