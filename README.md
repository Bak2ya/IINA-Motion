# IINA-Motion

[English](#english) · [한국어](#한국어)

## English

Real-time motion interpolation for IINA on macOS. IINA-Motion uses MVTools to generate intermediate frames for smoother playback. This public beta includes engine **2W.30** and IINA plugin **0.4.40**.

### In IINA

<p>
  <img src="assets/sidebar-dark.jpg" width="415" alt="IINA-Motion dark sidebar showing a 29.97 fps source at an estimated 60 fps output">
  <img src="assets/sidebar-light.jpg" width="415" alt="IINA-Motion light sidebar showing the same 60 fps estimate">
</p>

### Features

- Up to 60 fps in real time, with optional automatic interpolation and original playback while frames are prepared.
- Original audio and subtitles, two playback modes, and a configurable keyboard shortcut.
- Local video processing and built-in ZIP diagnostics.

### Requirements

Tested with IINA **1.5.1** on an Apple Silicon **M4 Pro** running macOS **27.2.1**. Other macOS versions and Intel Macs have yet to be verified. The installer checks for Python 3.10+, FFmpeg, VapourSynth, FFMS2, and MVTools and uses Homebrew to get missing components.

Interpolation supports H.264 and HEVC, 8-bit SDR 4:2:0, one video track, built-in audio, and square pixels. Constant frame rates below 45 fps are supported. Variable frame rates are evaluated by their timestamps. Interpolated output is capped at 1920 pixels wide.

### Install and use

1. Install [IINA](https://iina.io/) and download the **Mac Installer ZIP** from the [public beta release](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40).
2. Extract the full ZIP, quit IINA, and open `Install-IINA-Motion.command`. If Homebrew is needed, macOS may ask for administrator authorization or to install the Command Line Tools. If macOS blocks the script, verify the download and follow [Apple’s per-item approval steps](https://support.apple.com/en-us/102445).
3. Approve installation or update of IINA-Motion 0.4.40 in IINA. Open a video and show the IINA-Motion sidebar from the Plugins menu.
4. Enable automatic interpolation or toggle it with **Control + Shift + M**. For the first use, choose **Fast Interpolation Priority** (빠른 보간 우선).

To remove IINA-Motion, quit IINA and run `Uninstall-IINA-Motion.command` from the extracted folder to preview removal. In Terminal run the same script with `--apply`, review the list, and enter `REMOVE`.

### Current limits

- HDR, 10-bit video, and sections with unsafe timestamps play in their original form.
- **Smooth Playback Priority** (부드러운 재생 우선) is experimental. Seeking may occasionally need a second input in either mode.
- Playback quality varies with the material, Mac, and display. The fast-mode sync improvement was verified at 120 Hz and normal playback speed.

### Report an issue

Include your Mac model, macOS, IINA and IINA-Motion versions, and steps to reproduce. You can create a diagnostic ZIP in the sidebar. Review it for private information before attaching it. Keep original videos and personal files out of public reports. [GitHub Issues](https://github.com/Bak2ya/IINA-Motion/issues)

### License

Copyright (c) 2026 BAK2YA. The IINA-Motion project code is licensed under the GNU General Public License, version 3 only (GPL-3.0-only). [GPL 3.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md) · [Build guide](BUILD.md)

## 한국어

macOS용 IINA 실시간 모션 보간 플러그인입니다. IINA-Motion은 MVTools로 영상의 중간 프레임을 생성해 더 부드럽게 재생합니다. 이번 공개 베타에는 엔진 **2W.30**과 IINA 플러그인 **0.4.40**이 포함됩니다.

### 실제 IINA 화면

[IINA에서 29.97fps 영상을 보간할 때의 다크·라이트 사이드바](#in-iina)를 확인할 수 있습니다.

### 주요 기능

- 최대 60fps 실시간 보간, 영상 시작 시 자동 보간 옵션, 보간 준비 중 원본 재생.
- 원본 음성과 자막 유지, 두 가지 재생 방식, 변경할 수 있는 단축키.
- 외부 업로드 없는 로컬 영상 처리와 내장 진단 ZIP.

### 지원 환경

macOS **27.2.1**의 Apple Silicon **M4 Pro**와 IINA **1.5.1**에서 검증했습니다. 다른 macOS 버전과 Intel Mac은 검증 전입니다. 설치 파일은 Python 3.10 이상, FFmpeg, VapourSynth, FFMS2, MVTools를 확인하고 필요한 구성요소를 Homebrew로 설치합니다.

보간은 H.264·HEVC 8비트 SDR 4:2:0, 영상 한 트랙, 내장 음성, 정사각 픽셀을 지원합니다. 일정한 프레임 간격은 45fps 미만에서 지원합니다. 가변 프레임 간격은 원본 표시 시각을 기준으로 판정합니다. 보간 출력의 가로 폭은 최대 1920픽셀입니다.

### 설치와 사용

1. [IINA](https://iina.io/)를 설치하고 [공개 베타 Release](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40)에서 **Mac Installer ZIP**을 받습니다.
2. ZIP 전체의 압축을 풀고 IINA를 종료한 뒤 `Install-IINA-Motion.command`를 엽니다. Homebrew가 필요한 경우 관리자 승인이나 명령줄 도구 설치가 요청될 수 있습니다. macOS에서 파일 실행이 차단되면 다운로드를 확인한 뒤 [Apple의 개별 실행 승인 절차](https://support.apple.com/ko-kr/102445)를 따릅니다.
3. IINA에서 IINA-Motion 0.4.40 설치 또는 업데이트를 확인합니다. 영상을 열고 플러그인 메뉴에서 IINA-Motion 사이드바를 표시합니다.
4. 자동 보간 시작을 켜거나 **Control + Shift + M**으로 보간을 켜고 끕니다. 처음 사용하는 경우 **빠른 보간 우선**을 선택합니다.

삭제하려면 IINA를 종료하고 압축을 푼 폴더의 `Uninstall-IINA-Motion.command`로 제거 대상을 미리 봅니다. 터미널에서 같은 파일에 `--apply`를 붙여 실행한 뒤 목록을 확인하고 `REMOVE`를 입력합니다.

### 현재 제한 사항

- HDR·10비트 영상과 프레임 시각이 안전 범위를 벗어난 구간은 원본으로 재생합니다.
- **부드러운 재생 우선**은 실험 기능입니다. 두 방식 모두 간혹 탐색을 다시 입력해야 할 수 있습니다.
- 영상, Mac, 디스플레이에 따라 재생 품질이 달라집니다. 빠른 보간의 동기 개선은 120Hz 디스플레이와 1배속에서 검증했습니다.

### 문제 제보

Mac 모델, macOS, IINA와 IINA-Motion 버전, 재현 방법을 적어 주세요. 필요한 경우 사이드바에서 진단 ZIP을 만들고 개인정보가 있는지 확인한 후 첨부할 수 있습니다. 공개 제보에는 원본 영상과 개인 파일을 올리지 마세요. [GitHub Issues](https://github.com/Bak2ya/IINA-Motion/issues)

### 라이선스

Copyright (c) 2026 BAK2YA. IINA-Motion 자체 코드는 GNU General Public License 3.0 버전만 적용됩니다(GPL-3.0-only). [GPL 3.0 전문](LICENSE) · [외부 구성요소 고지](THIRD_PARTY_NOTICES.md) · [빌드 안내](BUILD.md)
