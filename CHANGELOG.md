# Public changelog / 공개 버전 변경 이력

[한국어 안내](README.md) · [English guide](docs/README.en.md) · [Engineering notes](docs/TECHNICAL_OVERVIEW.md)

## v0.5.1 — Installer update / 설치 안내 개선

- 한국어 기본 오프라인 안내와 설치·제거 진입점을 ZIP 루트에 배치했습니다.
- The Installer now opens to an offline guide and the install and uninstall commands. The plugin remains 0.5.0 with engine 2YA.v01 (2W.52).

## [v0.5.0 — 2YA.v01](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.5.0)

두 번째 공개 베타 / Second public beta. Internal build: 2W.52.

| Area | Changes since v0.4.40 | v0.4.40 대비 변경 |
|---|---|---|
| Playback modes | Normal and High Performance | 일반·고성능 모드 |
| Compatibility | Conditional AV1, VP9 Profile 0 and 2560 × 1080 H.264 SDR | AV1, VP9 Profile 0, 2560 × 1080 H.264 SDR 조건부 지원 |
| 10-bit SDR | Efficient CFR transport; conditional 720p H.264/HEVC and High Performance FHD HEVC Main 10 | CFR 전달 최적화, 조건부 720p H.264/HEVC 및 고성능 FHD HEVC Main 10 |
| Quality | No output downscaling; source dimensions, bit depth and color signals retained in supported paths | 지원 경로에서 해상도·비트 심도·색 신호 유지, 출력 축소 금지 |
| Timing and delivery | Timestamp-aware VFR, display-sync protection, safe original fallback, overlapping high-performance windows | VFR 실측 시간축, 화면 동기 보호, 안전한 원본 복귀, 고성능 겹침 창 |
| Resources | Need-based shared accounting and raw frame transport | 필요량 기반 공통 자원 원장 및 raw 프레임 전달 |
| Branding | 2YA.v01 displayed, internal revision retained in diagnostics | 엔진 2YA.v01 표시, 내부 실행 버전은 진단에 별도 기록 |

Extended formats currently require at least 48 GiB and normal memory pressure; development targets are not verified minimum hardware requirements. HDR, 4K and adaptive target FPS are not included as interpolation features. See the current user guide for detailed conditions and known seek limitations.

확장 형식은 현재 48GiB 이상 및 정상 메모리 압력을 요구합니다. 개발 목표 사양은 검증된 최소 사양이 아닙니다. HDR·4K 보간과 적응형 목표 FPS는 이번 공개판의 제공 기능이 아닙니다. 세부 조건 및 탐색 제한은 사용 안내를 참고하세요.

## [v0.4.40 — Golden Gate](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40)

First public beta / 첫 공개 베타 (2W.30, 2026-11-30).

- Original-first 60fps playback with file-local display synchronization improvement in the tested fast mode; original audio, subtitle and playback-position protection.
- 검증된 빠른 보간 경로의 파일별 화면 동기 개선과 원본 우선 60fps 재생, 기존 음성·자막·재생 위치 보호.
- Retained as the historical quality and public recovery reference. / 역사적 감상 품질 및 공개 복구 기준으로 보존.

Historical experimental builds are described in the engineering notes, not listed as public releases. / 내부 연구 빌드는 기술 문서에 정리하며 공개 릴리스로 표시하지 않습니다.
