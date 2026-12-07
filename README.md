# IINA-Motion v0.5.0 · 2YA.v01

[English](#english) · [한국어](#한국어)

## English

IINA-Motion adds real-time motion interpolation with MVTools to IINA on macOS. This second public beta uses the **2YA.v01** engine and plugin **0.5.0**. Diagnostics also include the internal build revision. The existing **2W.30 public beta** remains available for recovery. [2W.30 public beta](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40)

Normal Mode balances preparation cost with other apps running on the Mac. Both modes can feed supported 10-bit frames directly to the engine. High Performance uses additional memory and overlapping playback windows for eligible FHD HEVC Main 10 when the Mac has enough resources. Mode changes apply when interpolation next starts.

### Compatibility

- IINA starts the original video, then applies 60fps interpolation when the engine can supply it at the source resolution. Sources outside the supported pixel budget or format stay at their original resolution and frame rate.
- The existing **2,073,600-pixel** limit applies to the standard SDR path with even dimensions, square pixels, one video track and embedded audio. It covers 8-bit 4:2:0 H.264 and HEVC. AV1 requires BT.709 limited-range SDR and verified constant timestamps. The engine also admits VP9 Profile 0 with no alpha, a BT.709 limited-range matrix and verified constant timestamps.
- With normal memory pressure on the validated 48 GiB tier, the candidate can qualify BT.709 limited-range H.264 10-bit and HEVC Main 10 up to 1280×720, and 2560×1080 8-bit BT.709 limited-range H.264. High Performance also admits 1920×1080 HEVC Main 10 BT.709 limited-range SDR. These paths require verified constant timing at 30fps or lower. The output retains the input dimensions, bit depth and color signals. HDR, unqualified formats and video that the engine cannot supply safely continue on the original track.
- On Main 10, an expensive scene or competing work can exhaust the prepared frames. Playback then uses the original video and audio. Both modes target 60fps. Supported variable-rate material follows measured timestamps. The engine returns to the original at the current position if display synchronization becomes unstable. Seeking can occasionally require a second input.

In the tested Main 10 clips, peak raw frame data per job was about 316 MiB at 720p and 712 MiB at 1080p. The FHD High Performance path applies a 768 MiB raw limit and shares the existing 6 GiB working-set reservation budget. These are engine measurements and limits for the tested tier. Actual system memory use varies.

Installation uses stock IINA and the external tools listed below. Apple M1-class with 16 GB unified memory is the development target for Normal Mode, and Apple silicon Pro-class with about 32 GB is the target for High Performance Mode. Below 48 GiB, the engine observes demand and uses the standard format path. The extended-format tier requires at least 48 GiB and normal memory pressure. The current format and performance checks use an M4 Pro with 48 GB and IINA 1.5.1. Official minimum or recommended Mac configurations and per-format requirements are still pending checks on the corresponding hardware.

### Install, use, and recover

[Download the Mac Installer](https://github.com/Bak2ya/IINA-Motion/releases/download/v0.5.0/IINA-Motion-2W.52_Mac-Installer.zip) · [SHA-256](https://github.com/Bak2ya/IINA-Motion/releases/download/v0.5.0/IINA-Motion-2W.52_Mac-Installer.zip.sha256)

1. Verify the Installer ZIP against the included SHA-256 file supplied beside the ZIP. Extract the whole archive, quit IINA, and run `Install-IINA-Motion.command`.
2. Approve the plug-in update in IINA. From the Plugins menu, open the IINA-Motion sidebar. Confirm that engine **2YA.v01** is available. Enable automatic interpolation or toggle with **Control + Shift + M**.
3. To roll back, quit IINA and use the saved previous Installer to restore its matching engine and plugin. **v0.4.40 / 2W.30** is the public recovery point. `Uninstall-IINA-Motion.command` previews what can be moved into a recovery folder. For actual removal, run it with `--apply`, review the list, and enter `REMOVE`.

The installer uses existing Homebrew components when available, including Python 3.10+, FFmpeg, VapourSynth, FFMS2 and MVTools. Create the optional diagnostic ZIP from the IINA-Motion sidebar when reporting a problem. [IINA](https://iina.io/) · [GitHub Issues](https://github.com/Bak2ya/IINA-Motion/issues)

Copyright (c) 2026 BAK2YA. The project code is licensed under GNU GPL version 3 only. [GPL 3.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)

## 한국어

IINA-Motion은 macOS용 IINA에서 MVTools로 영상의 중간 프레임을 생성합니다. 두 번째 공개 베타는 **엔진 2YA.v01 · 플러그인 0.5.0**입니다. 진단에 내부 실행 버전도 포함합니다. **2W.30 공개 베타**는 복구할 때 사용할 수 있습니다. [2W.30 공개 베타](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40)

기본값인 일반 모드는 다른 앱과 함께 사용할 때 재생 품질과 시스템 부하의 균형을 맞춥니다. 두 모드 모두 조건을 통과한 10비트 영상의 임시 파일을 줄입니다. 고성능 모드는 충분한 여유가 있을 때 조건부 FHD HEVC Main 10에 더 큰 작업별 메모리와 겹치는 영상 구간을 사용합니다. 모드 변경은 다음 보간 시작부터 적용됩니다.

### 지원 범위

- 영상은 원본으로 시작합니다. 원본 해상도를 유지하며 안정적으로 공급할 수 있을 때 60fps를 적용합니다. 지원 범위를 벗어난 영상은 원본 해상도와 프레임률로 계속 재생합니다.
- 기존 SDR 경로는 **프레임당 2,073,600픽셀**, 짝수 크기, 정사각 픽셀, 단일 영상 트랙과 내장 오디오 기준으로 8비트 4:2:0 H.264·HEVC를 지원합니다. AV1은 BT.709 제한 범위와 일정한 프레임 간격이 필요합니다. VP9은 알파가 없는 Profile 0, BT.709 제한 범위 매트릭스와 일정한 프레임 간격을 확인합니다.
- 현재 검증한 48GiB 환경에서 메모리 압력이 정상일 때 BT.709 제한 범위의 1280×720 이하 H.264 10비트·HEVC Main 10과 2560×1080 8비트 H.264를 조건부로 처리합니다. 고성능에서는 1920×1080 HEVC Main 10 BT.709 제한 범위 SDR도 조건부로 처리합니다. 확장 형식은 검증된 30fps 이하의 일정한 프레임 간격이 필요합니다. 영상 크기·비트 심도·색 신호를 유지합니다. HDR, 범위 밖 입력과 공급이 불안정한 영상은 원본으로 재생합니다.
- Main 10에서 장면 처리 비용이나 다른 작업의 부하로 준비된 프레임이 소진되면 원본 영상과 음성으로 이어집니다. 두 모드 모두 60fps를 목표로 합니다. 지원하는 가변 간격 입력은 실측 타임스탬프를 보존합니다. 화면 동기가 불안정하면 현재 위치에서 원본 트랙으로 복귀합니다. 간혹 탐색을 다시 입력해야 할 수 있습니다.

시험 영상에서 작업당 원시 프레임 데이터의 최대치는 720p 약 316MiB, 1080p 약 712MiB였습니다. FHD 고성능은 768MiB 원시 프레임 상계와 기존 6GiB 공통 작업 예산을 사용합니다. 실제 시스템 메모리 사용량은 영상과 환경에 따라 달라집니다.

설치에는 순정 IINA와 아래 외부 도구가 필요합니다. 일반 모드의 개발 목표는 Apple M1급·통합 메모리 16GB 이상, 고성능 모드는 Apple Silicon Pro급·32GB급 이상입니다. 48GiB 미만에서는 표준 형식 경로를 사용하고 자원 사용량을 관찰합니다. 확장 형식은 48GiB 이상이면서 메모리 압력이 정상일 때 적용됩니다. 현재 형식 및 성능 검증 환경은 M4 Pro·48GB와 IINA 1.5.1입니다. 공식 최소·권장 사양과 영상별 요구 사양은 해당 기기에서 직접 확인한 뒤 확정합니다.

### 설치와 복구

[Mac Installer 다운로드](https://github.com/Bak2ya/IINA-Motion/releases/download/v0.5.0/IINA-Motion-2W.52_Mac-Installer.zip) · [SHA-256](https://github.com/Bak2ya/IINA-Motion/releases/download/v0.5.0/IINA-Motion-2W.52_Mac-Installer.zip.sha256)

1. Installer ZIP의 SHA-256을 대조하고 ZIP 전체를 풉니다. IINA를 종료한 뒤 `Install-IINA-Motion.command`를 엽니다.
2. IINA에서 플러그인 업데이트를 확인하고 플러그인 메뉴에서 IINA-Motion 사이드바를 엽니다. 엔진 **2YA.v01** 사용 가능 상태를 확인한 뒤 자동 보간을 켜거나 **Control + Shift + M**을 사용합니다.
3. 복구하려면 IINA를 종료하고 보관한 이전 Installer로 해당 엔진과 플러그인을 함께 복원합니다. 공개 복구 기준은 **v0.4.40 / 2W.30**입니다. `Uninstall-IINA-Motion.command`는 복구 폴더로 옮길 항목을 미리 보여 줍니다. 실제 제거는 `--apply`를 붙여 실행하고 목록을 확인한 후 `REMOVE`를 입력합니다.

설치 프로그램은 사용 가능한 Homebrew 구성요소를 재사용합니다. 필요한 구성요소는 Python 3.10 이상, FFmpeg, VapourSynth, FFMS2, MVTools입니다. 문제를 제보하는 경우 사이드바에서 선택적으로 상세 진단 ZIP을 만들 수 있습니다. [IINA](https://iina.io/) · [문제 제보](https://github.com/Bak2ya/IINA-Motion/issues)

Copyright (c) 2026 BAK2YA. 자체 코드는 GNU GPL 3.0 버전만 적용됩니다. [GPL 3.0 전문](LICENSE) · [외부 구성요소 고지](THIRD_PARTY_NOTICES.md)
