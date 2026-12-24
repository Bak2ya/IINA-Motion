# IINA-Motion

**Real-time motion interpolation for IINA on macOS.**

`v0.6.0 · Beta` · `2YA.v02 engine` · `Apple Silicon` · `GPL-3.0-only`

[한국어](../README.md) | English

[GitHub Releases](https://github.com/Bak2ya/IINA-Motion/releases)

![Conceptual illustration of original and interpolated frames](images/frames-en.png)

*Illustration of the principle, not a screenshot or a measured playback demonstration.*

**Plus** is the name BAK2YA gave to a custom interpolation configuration for IINA-Motion. BAK2YA modified and tuned the motion analysis settings and the way IINA-Motion supplies interpolated frames. The upstream MVTools software is unchanged. Plus is not an official MVTools product or version name.

## What it does

- **Up to 60fps motion interpolation:** MVTools estimates motion and generates intermediate frames rather than simply repeating them.
- **Source resolution preserved:** no automatic downscaling to make interpolation easier.
- **Original-first playback:** IINA plays the source while the engine prepares video; original audio and subtitles remain in use.
- **Two performance modes:** choose everyday efficiency or additional resources for more demanding supported video.
- **Safe fallback:** unsupported or unsustainable interpolation returns to original playback rather than forcing 60fps.

## How it works

![Original playback, background preparation, and safe fallback](images/flow-en.png)

Open a video in IINA as usual. The 2YA engine prepares an interpolated video track in the background and applies it when enough valid frames are ready. If supply or timing becomes unsafe, the original continues from the current playback position. The file itself is not rewritten.

Curious about the architecture, experiments and why certain approaches failed? Read the [engineering case study](TECHNICAL_OVERVIEW.md) or [public changelog](../CHANGELOG.md).

## Choose a mode

| | Normal (default) | High Performance |
|---|---|---|
| Best for | Everyday watching alongside other apps | Focused viewing of demanding supported video |
| Goal | Resource efficiency and smooth playback | Greater sustainable throughput within safe limits |
| Target output | 60fps | 60fps |
| Additional support | Standard and eligible extended formats | Eligible FHD HEVC Main 10 and QHD Plus |
| Resource cost | Efficient automatic allocation | Can require more memory and compute |

Both modes share validated efficiency improvements. Mode changes take effect the next time interpolation starts; High Performance does not make every clip faster or enable 4K/HDR.

## Video compatibility

**Support means eligibility for interpolation, not a guarantee of uninterrupted 60fps on every Mac or every clip.** Unsupported videos continue playing in IINA at their original rate and resolution.

| Input (SDR unless noted) | Size | Normal | High Performance |
|---|---|:---:|:---:|
| H.264 / HEVC, 8-bit 4:2:0 | Standard pixel budget | Standard | Standard |
| AV1, 8-bit 4:2:0 | Standard pixel budget | Conditional | Conditional |
| VP9 Profile 0, 8-bit 4:2:0 | Standard pixel budget | Conditional | Conditional |
| H.264, 8-bit wide | 2560 × 1080 | Extended | Extended |
| H.264, 10-bit | Up to 1280 × 720 | Extended | Extended |
| HEVC Main 10 | Up to 1280 × 720 | Extended | Extended |
| HEVC Main 10 | Exactly 1920 × 1080 | Original | Extended |
| H.264 8-bit 24 fps Plus | 2560 × 1440 | Original | Extended |
| Other formats beyond the pixel budget (e.g. 4K) | — | Original | Original |
| HDR (including HDR10 and HLG) | — | Original | Original |

**Standard:** within the standard format rules. **Conditional:** additional codec/timing rules. **Extended:** also requires at least 48 GiB and normal memory pressure. **Original:** no interpolation for the listed input.

For QHD, the engine prepares three seconds at a time and groups up to 12 seconds for playback. The original plays during preparation. Automatic fallback can briefly stall the picture and a seek can interrupt audio.

**Plus eligibility** requires at least 48 GiB of memory, normal memory pressure, and constant 24.000 fps H.264 8-bit 4:2:0 SDR with a limited-range BT.709 matrix. Both modes accept 1920 × 1080 with BT.709 or unspecified primaries and transfer. High Performance can also attempt 2560 × 1440 with explicit BT.709 primaries and transfer. This excludes 23.976 fps.

The original video plays during preparation. Audio and subtitles stay on the original source. Preparation time varies with hardware and scene complexity. Playback can return to the original if processing falls behind or memory is tight.

<details>
<summary>Detailed format and timing conditions</summary>

- Standard path: at most **2,073,600 pixels per frame**, even dimensions (both at least 64 pixels), square pixels, one video track, no rotation and embedded audio. A 1920 × 1080 frame fits this budget; it is a pixel budget, not a blanket width limit.
- Fixed-rate inputs must be below 45fps; extended paths have the narrower limit below. Supported files must be 2 seconds to 12 hours long.
- AV1: BT.709 limited-range SDR (matrix, primaries and transfer) and verified constant frame timing.
- VP9: Profile 0, no alpha, BT.709 limited-range matrix, primaries/transfer either BT.709 or unspecified, and verified constant frame timing.
- Extended formats: BT.709 limited-range SDR (matrix, primaries and transfer); verified constant frame timing at **30fps or lower**. The wide exception is 2560 × 1080 8-bit H.264; the FHD 10-bit exception is HEVC Main 10 in High Performance only. Actual format and resource checks still apply.
- Supported variable-frame-rate material follows measured timestamps. Unsafe intervals are played as original video.
- Output preserves source dimensions, bit depth and color signals for supported paths. This does not claim lossless re-encoding or artifact-free interpolation.

</details>

## Mac requirements

| Category | Current status |
|---|---|
| Tested environment | M4 Pro, 48 GB unified memory; IINA 1.5.1 |
| Normal development target | Apple M1-class, 16 GB unified memory |
| High Performance development target | Apple silicon Pro-class, about 32 GB unified memory |
| Extended-format admission today | At least 48 GiB and normal memory pressure |
| Below 48 GiB | Standard format path; resource demand observed |
| Official minimum / recommended specs | Not yet established on the corresponding hardware |

The development targets are **not verified minimum requirements**. Actual resource use depends on the clip, other apps and the machine. A 32 GB Pro-class Mac does not automatically qualify for the current 48 GiB extended path.

Dependencies: stock [IINA](https://iina.io/), Python 3.10+, FFmpeg, VapourSynth, FFMS2 and MVTools. The installer reuses available Homebrew components.

## Install, use, and recover

### Install or update

1. Download the published Installer ZIP and its SHA-256 file from [GitHub Releases](https://github.com/Bak2ya/IINA-Motion/releases). Verify the checksum and extract the entire ZIP.
2. Extract the ZIP and open `0_START_HERE.html` in the extracted folder. Quit IINA and open `Install-IINA-Motion.command` from the extracted folder.
3. Approve the plugin installation/update in IINA. Open the IINA-Motion sidebar from the Plugins menu and confirm the engine displays **2YA.v02**.

### Everyday use

| Action | What to do |
|---|---|
| Automatic interpolation | Use the auto-start switch to choose what happens when you open a video |
| Toggle interpolation | For the current video, use the 60fps switch or **Control + Shift + M** (default shortcut) |
| Change mode | Choose Normal or High Performance; applied at the next interpolation start |
| Check output | Look at the current FPS and status in the sidebar |
| Report a problem | Optionally export a diagnostic ZIP from the sidebar |

### Roll back or remove

- **Rollback:** quit IINA, then use a saved previous Installer to restore its matching engine and plugin. [Golden Gate v0.4.40](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40) remains the public recovery point.
- **Uninstall:** `Uninstall-IINA-Motion.command` previews the recovery-folder move. For actual removal, run with `--apply`, review the list and enter `REMOVE`.

## Known limitations

Select High Performance before starting QHD interpolation. On eligible single-track local files, the original video can continue on the same track when prepared footage runs out. Seeking or resuming playback can briefly interrupt sound or picture. Turn off interpolation for the current file if the issue persists. Performance with additional shaders depends on the Mac and settings.

| Situation | What to expect |
|---|---|
| Initial preparation or seek | Original playback while interpolation prepares |
| Expensive Main 10 scenes / competing work | Prepared frames may run out; original playback resumes |
| Display synchronization becomes unstable | Return to original at the current position |
| Some seeks | A second input may be necessary |
| HDR, QHD/4K outside the supported budget | Original playback; no forced downscale |
| Adaptive output rate | Research only; both current modes target 60fps |
| Motion estimation artifacts | Synthetic intermediate frames may contain visual errors, especially around occlusion and complex motion |

Beta compatibility depends on the Mac and the video format.

## Development and feedback

- [Technical overview & engineering case study](TECHNICAL_OVERVIEW.md) — architecture, measured trade-offs, experiments and open problems.
- [Changelog](../CHANGELOG.md) — changes since Golden Gate.
- [GitHub Issues](https://github.com/Bak2ya/IINA-Motion/issues) — include the Mac model, memory, IINA/plugin version, video properties and steps to reproduce; share diagnostics only after reviewing them.
- [Build and packaging guide](BUILD.md)
- [License](../LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)

2YA is the name of the project's orchestration, resource-management and video-delivery engine. Motion estimation uses MVTools via VapourSynth; the project does not claim authorship of those dependencies.

Copyright (c) 2026 BAK2YA · GPL-3.0-only.
