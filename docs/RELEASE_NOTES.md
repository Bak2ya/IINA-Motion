## v0.6.0 · 2YA.v02 · 베타 / Beta

### 한국어

**Plus**는 BAK2YA가 IINA-Motion에서 MVTools의 움직임 분석 설정과 보간 프레임 공급 방식을 직접 수정하고 최적화한 구성에 붙인 이름입니다. MVTools의 공식 제품명이나 버전명은 아닙니다. MVTools 자체는 원본 그대로 사용합니다.

- 조건에 맞는 FHD와 QHD 영상에는 더 작은 블록과 반 픽셀 단위로 움직임을 찾는 Plus를 사용합니다. 사이드바에서 현재 영상의 보간과 다음 영상부터의 자동 시작을 따로 켜고 끌 수 있습니다.
- 고성능 모드에서 2560×1440 보간을 추가했습니다. 통합 메모리 48GiB 이상, 정상 메모리 압력, 24.000fps 고정 프레임률 H.264 8비트 4:2:0, 제한 범위 SDR과 명시된 BT.709 색 정보가 필요합니다. 23.976fps QHD와 4K·HDR은 원본으로 재생합니다.
- QHD에서 준비한 보간 영상이 끝나면 같은 영상 트랙에서 원본을 이어 재생할 수 있습니다. 단일 로컬 영상 트랙과 정상적인 재생 상태가 필요합니다. 음성과 자막은 원본을 사용합니다.
- 탐색 직후 소리가 잠시 비거나 구간 교체와 일시정지 해제 때 화면이 잠시 끊길 수 있습니다. 장면 전환이나 빠른 움직임에는 잔상이 남을 수 있습니다.

### English

**Plus** is the name BAK2YA gave to a custom interpolation configuration for IINA-Motion. BAK2YA modified and tuned the motion analysis settings and the way IINA-Motion supplies interpolated frames. The upstream MVTools software is unchanged. Plus is not an official MVTools product or version name.

- Plus uses smaller blocks and half-pixel motion estimates for eligible FHD and QHD video. The sidebar separates interpolation for the current file from automatic start for subsequent files.
- High Performance adds 2560×1440 on Macs with at least 48 GiB of unified memory and normal memory pressure. QHD requires constant 24.000 fps H.264, 8-bit 4:2:0 limited-range SDR and explicit BT.709 color tags. QHD at 23.976 fps, 4K and HDR play at the source rate.
- With a single local video track and stable playback, prepared QHD footage can run into the original video on the same track. Source audio and subtitles stay available.
- Seeking can briefly interrupt audio. Window changes and resuming playback can cause a brief visual hitch. Fast movement and cuts can still show artifacts.

Installer v0.6.0 · 플러그인 0.6.0 · 2YA.v02 · 2W.53

[설치 안내](../README.md) · [Installation](README.en.md) · [이전 베타 v0.5.1](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.5.1) · [Golden Gate](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40)

---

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
