# IINA-Motion v0.5.0 beta

## English

Changes since [v0.4.40 Golden Gate](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40)

- Normal and High Performance select the preparation policy. Supported AV1, VP9 Profile 0 and 2560×1080 H.264 SDR inputs have additional timing and memory checks. Variable-rate material uses measured timestamps, with original playback over unsafe gaps.
- Display synchronization changes and seeks can return playback to the source at the current position. Original audio, subtitles and the interpolation shortcut carry over.

- The sidebar displays **2YA.v01**. The engine build revision is recorded independently in diagnostics.
- The 10-bit CFR path feeds VapourSynth frames directly when resource and format checks pass. It avoids the FFV1 intermediate file in that path.
- Supported 720p HEVC Main 10 SDR becomes eligible in Normal mode. High Performance adds a conditional FHD Main 10 path with a larger per-job frame allowance and overlapping playback windows.
- The source track carries playback through unsupported formats, unsafe timestamp gaps and moments without enough prepared video. Review the supported formats, known seek behavior and recovery steps before updating. [README](README.md)

## 한국어

[v0.4.40 Golden Gate](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40) 이후 변경 사항

- 일반·고성능 모드에서 준비 정책을 선택할 수 있습니다. AV1, VP9 Profile 0, 2560×1080 H.264 SDR은 시간축과 메모리 조건을 확인합니다. VFR은 실측 타임스탬프를 사용하며 불안전한 간격은 원본으로 재생합니다.
- 화면 동기가 바뀌거나 탐색했을 때 현재 위치에서 원본으로 돌아갈 수 있습니다. 기존 음성·자막 선택과 보간 단축키를 유지합니다.

- 사이드바에서 엔진 **2YA.v01**을 확인할 수 있습니다. 내부 실행 버전은 진단에 별도로 기록합니다.
- 조건을 통과한 10비트 CFR은 VapourSynth 프레임에 직접 전달해 FFV1 임시 파일을 줄입니다.
- 일반 모드에서 조건부 720p HEVC Main 10 SDR을 지원합니다. 고성능 모드는 작업별 프레임 메모리와 겹치는 공급 구간으로 조건부 FHD Main 10까지 처리합니다.
- 형식이나 시간축의 안전 조건을 통과하지 못하거나 준비된 영상이 부족하면 현재 위치에서 원본을 이어갑니다. 업데이트 전에 지원 범위, 알려진 탐색 제한과 복구 방법을 확인해 주세요. [README](README.md)
