# v0.5.1 · 2YA.v01

한국어 기본 오프라인 설치 안내와 루트 설치·제거 명령을 제공합니다. 보간 엔진 2W.52와 플러그인 0.5.0을 함께 제공합니다.

The offline guide and install and uninstall commands sit at the top of the extracted folder. The Installer includes engine 2W.52 and plugin 0.5.0.

# IINA-Motion v0.5.0 — 2YA.v01

**Second public beta / 두 번째 공개 베타**

[GitHub Releases](https://github.com/Bak2ya/IINA-Motion/releases) · [Golden Gate v0.4.40](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40)

## English

### What's new since v0.4.40

| Area | Improvement |
|---|---|
| Performance | Normal and High Performance modes, need-based resource management |
| Video | Conditional AV1, VP9, 2560 × 1080 H.264 SDR, 720p 10-bit SDR; eligible FHD HEVC Main 10 in High Performance |
| Quality | Original resolution preserved; validated 10-bit CFR transport; original audio and subtitles retained |
| Stability | Timestamp and display-sync protection; original-first playback and fallback |
| Engine | 2YA.v01 display name; internal build revision in diagnostics |

**Before installing:** extended formats require 48 GiB or more and normal memory pressure. Hardware development targets are not certified minimum specs. Both modes target 60fps; HDR, 4K and adaptive target FPS remain outside the current interpolation scope. Complex clips may fall back to original playback; some seeks need a second input.

Read the [installation and compatibility guide](README.en.md), [technical overview](TECHNICAL_OVERVIEW.md) and [public changelog](../CHANGELOG.md). Golden Gate remains available for rollback.

## 한국어

### v0.4.40 이후 주요 변화

| 분야 | 개선 사항 |
|---|---|
| 성능 | 일반·고성능 모드, 작업 필요량 기반 자원 관리 |
| 영상 | AV1, VP9, 2560 × 1080 H.264 SDR, 720p 10비트 SDR 조건부 지원 및 고성능 FHD HEVC Main 10 |
| 화질 | 원본 해상도 유지, 검증된 10비트 CFR 전달, 원본 음성·자막 유지 |
| 안정성 | 시간축·화면 동기 보호, 원본 우선 재생 및 안전한 복귀 |
| 엔진 | 2YA.v01 표시, 진단에 내부 빌드 식별자 기록 |

**설치 전 확인:** 확장 형식은 48GiB 이상 및 정상 메모리 압력이 필요합니다. 개발 목표 사양은 검증된 최소 사양이 아닙니다. 두 모드의 목표는 60fps이며 HDR·4K 보간과 적응형 목표 FPS는 현재 지원 범위 밖입니다. 복잡한 영상은 원본으로 돌아갈 수 있고 일부 탐색은 재입력이 필요합니다.

[설치 및 지원 범위](../README.md), [기술 개요](TECHNICAL_OVERVIEW.ko.md), [공개 버전 변경 이력](../CHANGELOG.md)을 확인해 주세요. Golden Gate는 복구용으로 유지합니다.
