# Inside IINA-Motion

**Engineering notes and case studies · 2YA.v01 / v0.5.0**

[User guide](README.en.md) · [한국어 기술 문서](TECHNICAL_OVERVIEW.ko.md) · [Changelog](../CHANGELOG.md)

This document explains how an original-first real-time interpolation pipeline evolved: the problems encountered, the alternatives tried, the measured trade-offs and the constraints that still matter. It is an account of engineering decisions, not a claim that every experiment shipped.

## 1. The design problem

The goal was to add motion interpolation to an existing IINA playback session without modifying IINA.app, its bundled libmpv, global mpv configuration or the source media. Playback should start immediately, retain the original audio, subtitles and position, and continue even when interpolation cannot keep up. The resulting system uses VapourSynth and MVTools for motion estimation and intermediate-frame synthesis, plus FFmpeg/FFMS2 for media processing. 2YA is the project's orchestration, resource-management and delivery layer, not a replacement name for those libraries.

| Design constraint | Consequence |
|---|---|
| Keep the original playback clock | Generated video must align to source timestamps; do not rebuild the audio clock merely to change video |
| Real-time delivery | Average render speed alone is insufficient; each playback window has a deadline |
| Preserve source dimensions, bit depth and color signals | Never downscale the output as a shortcut; decline unsupported inputs |
| Remain responsive to seek and OFF | Cancel obsolete jobs and keep original video available |
| Work within existing IINA APIs | Accept interface constraints; do not patch the player to bypass them |

Preserving dimensions and color signals is distinct from lossless encoding or perfect motion reconstruction. Motion estimation can fail around occlusions, cuts and complex textures.

## 2. The current architecture

![Architecture of original playback and the background video pipeline](images/architecture-en.png)

The original media remains the primary playback object. The plugin observes player state and controls interpolation; the local bridge manages worker sessions. Input inspection checks codec, pixel format, timestamps and available resources. FFmpeg/FFMS2 prepares source frames, VapourSynth/MVTools computes intermediate frames and FFmpeg encodes a video-only result. A delivery layer publishes valid video aligned with the original clock. The standard constant-frame-rate (CFR) route uses bounded video windows; the verified variable-frame-rate (VFR) route uses timestamp-aware generation and indexed Matroska delivery. The old HLS paths remain useful as historical comparisons, not as the default product architecture.

| Source area | Role (public repository) |
|---|---|
| [`src/plugin/main.js`](../src/plugin/main.js) | Player integration, state, track selection and controls |
| [`src/engine/bridge_manager_2u.py`](../src/engine/bridge_manager_2u.py) | Bridge lifecycle and worker coordination |
| [`src/engine/experiment2u_integrated.py`](../src/engine/experiment2u_integrated.py) | Source inspection, format eligibility and integrated pipeline |
| [`src/engine/experiment2d_r3.py`](../src/engine/experiment2d_r3.py) | Segment rendering and motion pipeline |
| [`src/engine/resource_budget.py`](../src/engine/resource_budget.py) | Admission and reservation accounting |
| [`src/engine/bridge_video_windows.py`](../src/engine/bridge_video_windows.py) | Bounded video windows |
| [`src/engine/bridge_indexed_video.py`](../src/engine/bridge_indexed_video.py) | Indexed video delivery |
| [`src/engine/frame_timeline.py`](../src/engine/frame_timeline.py) / [`src/engine/source_cadence.py`](../src/engine/source_cadence.py) | Timestamp and cadence handling |
| [`src/engine/motion_diagnostics.py`](../src/engine/motion_diagnostics.py) | Diagnostic export |

File names retain historical experiment identifiers to preserve compatibility and traceability. The display brand is 2YA.v01; v0.5.0 uses the 2W.52 build identified by the published README and download asset name.

## 3. From HLS to original-first playback

The early prototype built a local HLS stream with video segments and separately prepared audio. This made an on-demand pipeline possible, but reconnecting the player to a generated stream also introduced startup, audio and seek concerns. Player read-ahead sometimes requested segments far ahead of the actual playback position. Preparing all of them wasted work.

| Experiment / decision | Observation | What survived |
|---|---|---|
| 2F–2G: inexpensive duplicate-frame segments | A diagnostic marker appeared on actual playback, proving duplicated frames could reach the viewer | Never substitute fake 60fps for true motion interpolation |
| 2H: HTTP 503 / retry for distant requests | After seek, audio advanced while video remained frozen | Reject the HTTP gating approach |
| 2I–2J: file-local mpv cache settings | Missing plugin permission prevented writes; after fixing it, distant requests were reduced in the tested run | Scoped options and explicit readback; not a blanket global setting |
| 2L–2T: shorter segments, seek priority, parallel warmup | Parallel work sometimes worsened response or subjective smoothness; stable 2-second segments were a better baseline | Measure the viewer experience as well as renderer speed |
| 2W.18 onward: external video track | Source audio, subtitles and clock could remain active | Original-first delivery; bounded, validated output windows |
| 2W.27–28: indexed Matroska | One track could cover a larger logical timeline, but cold seeks and supply gaps remained challenging | Indexed delivery for verified VFR; do not force a single delivery structure for every input |

A fundamental lesson: a successful HTTP response, a nominal 60fps stream and a smoothly advancing playback clock are three different things.

## 4. Golden Gate: why 60fps was not enough

During real IINA tests, periodic external-video track changes produced visible freezes even when reported frame-drop counters were zero. In 2W.30, the affected transitions showed approximately 233–258 ms of repeated display and about 202–219 ms internal A/V deviation. A file-local `display-resample` comparison removed the ≥120 ms repeated-display events in a short matched test and reduced the immediate internal A/V deviation to below 1 ms. The result was also assessed positively by the project user.

The key was not to switch synchronization globally. The policy was introduced for the tested playback conditions and restored the original setting on fallback. Later iterations added cold-start handling for fixed 60/59.94 Hz and protection against refresh-rate mismatch. The earlier v0.4.40 release remains the historical quality and recovery reference: [Golden Gate](https://github.com/Bak2ya/IINA-Motion/releases/tag/v0.4.40).

**Lesson:** measure actual screen samples and app audio in addition to internal counters; a zero-drop counter cannot prove absence of a visible freeze. Internal A/V metrics are not a direct acoustic or optical measurement.

## 5. Time is a first-class input

CFR assumes a regular source frame cadence. VFR cannot safely be reconstructed just from average FPS: a clip reporting 36.1442fps, for example, contained both ~16.7ms and ~33.3ms intervals and a much longer gap. The timestamp-aware path maps source presentation timestamps (PTS) to the output grid. It rejects invalid or unsafe intervals instead of guessing a frame schedule.

The established VFR guard rejects gaps over 250ms. A real 319.112ms interval was passed using original playback, after which interpolation resumed. The 2W.51 candidate reproduced automatic VFR start and a 30-minute run, with one output drop and no decoder drops or cache waits; the long gap was handled separately. This is evidence from the pre-release candidate, not a new 2W.52 measurement.

Seeking changes the generation (epoch). Only validated results associated with the current generation may become active. Completed valid windows may be reused within their allowed scope; obsolete work must not overwrite the newer seek target. Some first seeks can still be lost because the player may report the seek after the external track has already affected its position. The public beta documents possible re-entry rather than claiming the limitation is solved.

## 6. Resource budgeting: spend memory to remove work

A fixed raw-frame allowance can push an otherwise manageable input into a slower path: lossless FFV1 compression, temporary file writes and subsequent decoding. The resource budget estimates the actual per-job demand, checks the host and pressure, then reserves capacity from a common ledger. Reservations survive cancellation until the owned processes and temporary objects have actually been reclaimed. A reservation is an estimate, not a measured total-system RAM cap.

For the validated 48 GiB tier, the 2W.45 policy allowed both modes to use efficient raw handling when safe. In a repeated matched 16-second FHD 40fps experiment (2W.43 Normal → 2W.45 Normal):

| Metric | Before | After |
|---|---:|---:|
| Generation wall time | 7.839 s | 5.801 s |
| Child CPU time | 62.767 s | 44.969 s |
| Intermediate FFV1 writes | 180.62 MiB | 0 |

Decoded hashes matched. The IINA matched short run recorded zero output and decoder drops on both versions, but the candidate used more sampled child RSS. Lower CPU time is evidence of less CPU work, not proof of a particular power saving.

## 7. Case study: 10-bit frame transport

![Before and after transport; intermediate compression and disk writes removed](images/transport-en.png)

The new 10-bit CFR path loads decoded planar frames into VapourSynth-owned frame memory, avoiding an intermediate FFV1 round trip. It is not claimed to be zero-copy. Plane shape, stride, color and sample depth must remain valid. The existing 8-bit path was deliberately retained: replacing it gave no meaningful improvement. CFR-owned-plane and VFR scripts were separated after a research regression exposed an undefined variable in the PTS renderer.

| 8-second matched render (2W.46–50 research) | Existing | Owned planes |
|---|---:|---:|
| 720p HEVC Main 10 | 5.446 s | 3.975 s |
| 720p H.264 10-bit | 3.770 s | 2.234 s |
| FHD H.264 40fps, 8-bit | 2.822 s | 3.078 s |

All four decoded segment hashes matched for each input. These are individual controlled research comparisons on M4 Pro / 48 GiB, not measurements on all machines.

### A larger budget opens a new path

For a continuous FHD HEVC Main 10 input, the 2W.47 research changed the raw allowance from 512 to 768 MiB. The actual maximum payload was 746,496,000 bytes (~712 MiB). Eight 2-second outputs had matching decoded hashes.

![Measured FHD Main 10 generation time before and after](images/benchmark-en.png)

| 16-second render | 512 MiB allowance | 768 MiB allowance |
|---|---:|---:|
| Wall time | 22.359 s | 11.741 s |
| Child CPU time | 208.07 s | 74.06 s |
| FFV1 writes | 998.56 MiB | 0 |
| Peak ledger reservation | 2.50 GiB | 3.21 GiB |

Generation time fell by 47.5%; this is not a system power measurement. In tested Main 10 samples, per-job raw payload peaks were about 316 MiB at 720p and 712 MiB at FHD. The FHD High Performance path uses a 768 MiB per-job raw upper bound within the 6 GiB common reservation budget. These are not total application memory figures.

## 8. From generation speed to delivery deadlines

The first larger-budget FHD experiment still ran out of prepared video. More throughput did not automatically guarantee continuous playback. Later versions fixed the next window start within a generation, maintained a two-second overlap in the research and increased initial preparation. 2W.51 retained validated windows when a later segment failed timing validation, rather than abandoning the usable earlier material.

| Research stage | Same 12–65s interval, active interpolation samples |
|---|---:|
| 2W.47 — memory change alone | 74 / 119 (62.2%) |
| 2W.48 — fixed window schedule | 115 / 120 (95.8%) |
| 2W.49 — longer initial preparation | 119 / 119 (100%) |

The denominator is observed player-state samples, not displayed frames. The 2W.51 integration candidate then showed FHD HEVC Main 10 continuous interpolation from 10.117 to 360.867 seconds, with no output/decoder drops or cache waits in that run. It rendered 178 raw jobs with zero FFV1 intermediate writes. Normal Mode deliberately did not admit that input under the validated policy. This approximately six-minute test is not a full-film guarantee. The 720p HEVC sample also had brief early original fallbacks in a separate candidate run.

**Mode design:** both modes inherit efficiency wins. High Performance uses additional resources when they enable sustainable processing of more demanding material. CPU priority alone and indiscriminate parallelism did not produce reliable gains. The current 48 GiB extension admission is intentionally conservative; 16/32GB are development targets, not validated support promises.

## 9. Why 4K HDR remains research

For 2W.46–50, the team measured a two-second 60fps output in a direct FFMS2 graph. The sink-only graph excludes output encoding; the other columns include output and container completion. These are representative single-run costs, not a universal scaling law.

| Input | Graph only | Software encode path | VideoToolbox encode path |
|---|---:|---:|---:|
| 2560 × 1080 SDR | 1.582 s | 1.631 s | 1.744 s |
| 2304 × 1296 SDR | 1.690 s | 1.745 s | 1.849 s |
| QHD SDR | 2.120 s | 2.113 s | 2.274 s |
| 4K SDR | 4.471 s | 4.704 s | 4.706 s |
| 4K HDR10 | 5.407 s | 6.525 s | 5.870 s |
| 4K HLG | 5.288 s | 6.305 s | 5.863 s |

A two-second output needs to be generated in less than two seconds on average, with extra margin for real delivery deadlines. Even without output encoding, 4K HDR exceeds that requirement. The HDR10 software path would need about 3.26× sustained throughput just to reach the no-margin threshold. Hardware encoding also used different encoding quality conditions in the experiment; equal visual quality was not established.

HDR signaling is another independent problem. Software HEVC preserved HDR10 mastering-display and content-light metadata in the trial; hardware HEVC lost those static fields. Real HDR screen output and color accuracy were not verified. The tested Apple native high-quality interpolation generated actual intermediate frames at about 15.3 per second for 4K PQ, insufficient for 30→60, and did not inherit PQ/HLG properties. No independent Metal motion engine was implemented.

## 10. Research worth revisiting, and what not to repeat

| Candidate | Evidence / decision |
|---|---|
| Shared decode cache with local segment phase | 3.313→2.693s in the repeated 8-second test, 480/480 decoded hashes matched; lifecycle and cancellation still need work |
| One global graph cut into segments | 0/480 hashes matched the existing local-phase result; not an equivalent replacement without quality validation |
| Two concurrent heavy rendering jobs | Can reintroduce FFV1 writes and CPU contention; not a default speedup |
| Fixed adaptive output rates | QHD 29.97fps test: 2-second output at 40fps took 1.636s, at 60fps 2.271s. Single-run data only; display cadence and real playback still need validation |
| Native / GPU interpolation | Research only; investigate motion synthesis, memory ownership and color handling together |

Adaptive output needs a single rational-rate timeline contract across PTS, segment frame counts, cache keys, GOP/index and actual selected track status. Runtime rate changes must not mix incompatible cached data or disturb source audio. The present product still targets 60fps. 4K/HDR and alternate motion algorithms remain open research, not advertised features.

## 11. How to reproduce and evaluate responsibly

Start with the public source and [build instructions](BUILD.md). The benchmark numbers above are sanitized historical engineering summaries from development builds; private media and raw QA logs are not published here. Exact reproduction of those numeric results is not promised. A useful independent protocol is:

1. Use a redistributable or self-generated SDR test clip; record codec, size, pixel format, source FPS/PTS, GOP and color metadata. Use a motion pattern and a scene cut, not only a static test frame.
2. Record Mac model, unified memory, macOS/IINA/dependency versions, display refresh configuration, mode and memory pressure. Use matching inputs and repeat A/B and B/A on the same device.
3. Compare wall time, child CPU time, peak sampled memory, cumulative temporary writes, output frame count, PTS/DTS, decoded hashes and color tags. Distinguish reservations from memory actually allocated and CPU time from energy.
4. Validate actual IINA playback separately: first interpolation time, prepared-video runway, active track samples, output/decoder drops, audio continuity, seek/EOF/fallback, and subjective motion quality. Exercise multiple long, complex scenes.
5. Test cancellation and pressure safely, confirm that workers and reservations return to zero, and never publish private source paths, media, tokens or watching history.

See also [third-party notices](THIRD_PARTY_NOTICES.md) and [GPL-3.0-only license](../LICENSE). Contributions and independent measurements are welcome via [GitHub Issues](https://github.com/Bak2ya/IINA-Motion/issues). Please distinguish a proposal, a controlled experiment and a feature verified in the public release.

Copyright (c) 2026 BAK2YA.
