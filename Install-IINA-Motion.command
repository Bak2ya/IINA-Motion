#!/bin/bash
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PLUGIN="$DIR/IINA-Motion-2W.30.iinaplgz"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

die() { printf '%s\n' "$*" >&2; exit 1; }

find_python() {
    local python
    for python in /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        if [[ -x "$python" ]] && "$python" -B -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
            printf '%s\n' "$python"
            return
        fi
    done
    return 1
}

find_iina() {
    local app
    for app in /Applications/IINA.app "$HOME/Applications/IINA.app"; do
        if [[ -x "$app/Contents/MacOS/IINA" ]]; then
            printf '%s\n' "$app"
            return
        fi
    done
    return 1
}

prepare_homebrew() {
    local installer
    if command -v brew >/dev/null; then return 0; fi
    printf '\n필수 영상 도구 설치를 위해 공식 Homebrew 설치를 시작합니다.\n'
    printf 'macOS가 관리자 암호나 Xcode 명령줄 도구 확인을 요청할 수 있습니다. 터미널 안내를 따라 주세요.\n'
    installer=$(/usr/bin/mktemp -t iina-motion-homebrew) || return 1
    local result=0
    /usr/bin/curl --proto '=https' --proto-redir '=https' --fail --silent --show-error --location \
        https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh -o "$installer" && \
        /bin/bash "$installer" || result=$?
    /bin/rm -f "$installer"
    (( result == 0 )) && command -v brew >/dev/null
}

prepare_tools() {
    local formula
    local missing=()
    find_python >/dev/null || missing+=(python)
    if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then missing+=(ffmpeg); fi
    if ! command -v vspipe >/dev/null || ! command -v vapoursynth >/dev/null; then missing+=(vapoursynth); fi
    for formula in ffms2 vapoursynth-mvtools; do
        if [[ -z "$(brew list --versions "$formula" 2>/dev/null || true)" ]]; then missing+=("$formula"); fi
    done
    if (( ${#missing[@]} )); then
        printf '필요한 도구를 설치합니다.'
        printf ' %s' "${missing[@]}"
        printf '\n'
        HOMEBREW_NO_INSTALL_CLEANUP=1 brew install "${missing[@]}"
    fi
}

install_runtime() { "$1" -B "$DIR/bridge_install.py" install; }
install_iina() { brew install --cask iina; }
recover_startup() { "$1" -B "$DIR/bridge_install.py" recover-startup; }
open_plugin() { /usr/bin/open -a "$1" "$PLUGIN"; }
verify_bundle() { (cd -- "$DIR" && /usr/bin/shasum -a 256 -c SHA256SUMS >/dev/null); }

main() {
    [[ "$(/usr/bin/uname -s)" == Darwin ]] || die '이 설치 파일은 macOS에서 실행합니다.'
    local mode="${1:-install}"
    [[ -r "$PLUGIN" && -r "$DIR/bridge_install.py" && -r "$DIR/SHA256SUMS" ]] ||
        die 'ZIP 전체를 압축 해제한 다음 그 폴더 안의 설치 파일을 실행해 주세요.'
    if [[ "$mode" == check ]]; then
        verify_bundle ||
            die '파일 검사에 실패했습니다. ZIP을 다시 풀어 주세요.'
        printf '2W.30 설치 파일 검사를 통과했습니다.\n'
        return 0
    fi
    printf 'IINA-Motion 2W.30\n'

    local python app result=3
    python=$(find_python || true)
    if [[ "$mode" == rollback ]]; then
        [[ -n "$python" ]] || die '복원에 필요한 Python 3을 찾지 못했습니다.'
        "$python" -B "$DIR/bridge_install.py" rollback
        return
    fi
    verify_bundle || die '파일 검사에 실패했습니다. ZIP을 다시 풀어 주세요.'
    printf '\n보조 엔진과 영상 도구를 확인합니다.\n'
    if [[ -n "$python" ]]; then
        result=0
        install_runtime "$python" || result=$?
    fi
    if (( result == 3 )); then
        prepare_homebrew || die 'Homebrew 설치를 완료하지 못했습니다. 터미널에 표시된 안내를 확인해 주세요.'
        prepare_tools || die '영상 처리 도구 설치를 완료하지 못했습니다.'
        python=$(find_python) || die 'Homebrew의 Python 3을 찾지 못했습니다.'
        result=0
        install_runtime "$python" || result=$?
    fi
    (( result == 0 )) || die '보조 엔진을 준비하지 못했습니다. 위 검사 결과를 확인해 주세요.'

    app=$(find_iina || true)
    if [[ -z "$app" ]]; then
        printf '\n공식 IINA 앱을 설치합니다.\n'
        prepare_homebrew && install_iina || die 'IINA 설치를 완료하지 못했습니다.'
        app=$(find_iina) || die '설치된 IINA 앱을 찾지 못했습니다.'
    fi
    recover_startup "$python" || die '이전 플러그인의 시작 오류를 복구하지 못했습니다. 위 안내를 확인해 주세요.'
    open_plugin "$app" || die 'IINA의 플러그인 설치 화면을 열지 못했습니다. IINA 설정의 플러그인에서 패키지를 열어 주세요.'
    printf '\nIINA 설치 창에서 IINA-Motion 0.4.40 설치 또는 업데이트를 확인해 주세요.\n'
    printf '취소했거나 창을 닫았다면 이 설치 파일을 다시 실행할 수 있습니다.\n'
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    mode=install
    pause=yes
    for option in "$@"; do
        case "$option" in
            --check) [[ "$mode" == install ]] || die '검사와 복원은 한 번에 하나씩 실행합니다.'; mode=check ;;
            --rollback) [[ "$mode" == install ]] || die '검사와 복원은 한 번에 하나씩 실행합니다.'; mode=rollback ;;
            --no-pause) pause=no ;;
            *) die '사용법: Install-IINA-Motion.command [--check | --rollback] [--no-pause]' ;;
        esac
    done
    if [[ -t 0 && "$pause" == yes && "$mode" != check ]]; then
        trap 'read -r -p "Return으로 닫기: " _ || true' EXIT
    fi
    if [[ "$mode" == install ]]; then
        verify_bundle || die '파일 검사에 실패했습니다. ZIP을 다시 풀어 주세요.'
    fi
    main "$mode"
fi
