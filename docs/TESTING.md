# Testing and test results (version 1.3.0)

## How to run

```
test.bat                       # or:  .venv\Scripts\python.exe -m pytest
set METAFORGE_LARGE=1          # additionally run the 4 GiB and 5 GB large-file tests
set METAFORGE_SCREENSHOTS=dir  # save UI screenshots from the interface test
set METAFORGE_FFMPEG_DIR=dependencies\ffmpeg-gpl   # run the suite with another FFmpeg build
```

The suite needs ExifTool and FFmpeg (collected by `setup.bat`). All media in the automated suite is generated on
the fly (`tests/fixture_factory.py`, `tests/fixture_factory2.py` and the test files themselves) with FFmpeg,
Pillow, ExifTool and MetaForge's own container writers. No private or third-party media is stored in the
repository. Generating the H.264 fixtures needs an FFmpeg with `libx264`; the fixture factory picks an installed
build that has it, independently of the build MetaForge itself is using.

## 1. Automated suite

| | |
|---|---|
| Date | 2026-11-30 |
| System | Windows 11 (64-bit), Python 3.11.9, PySide6 6.12.0, ExifTool 13.64, Brotli 1.2.1 |
| Command | `pytest tests` with `METAFORGE_LARGE=1`, once per FFmpeg build |
| Result with the **LGPL** build (FFmpeg n9.1-7, shared, default) | **237 passed, 0 failed, 0 skipped** (514 s) |
| Result with the **GPL** build (FFmpeg N-122319, static) | **237 passed, 0 failed, 0 skipped** (515 s) |

237 tests (236 without the large-file switch): `test_units.py` 31, `test_media.py` 51, `test_formats.py` 55, `test_exif_native.py` 17,
`test_bitstream.py` 15, `test_embedded.py` 8, `test_jp2jxl.py` 15, `test_raw_native.py` 9, `test_audit.py` 23,
`test_batch.py` 9, `test_ui.py` 4. (1.2.0 had 166.)

### Required test cases

| # | Case | Covered by | Status |
|---|------|-----------|--------|
| 1 | Full metadata cleaning | `test_01_full_deep_clean` (10 fixtures), `test_native_video_containers_without_remux` (7 containers), `test_flv_and_ogg_are_edited_natively` (5), PSD / GIF / AVIF / JP2 / JXL tests | Pass |
| 2 | Remove one field, preserve all others | `test_02_*`, `test_xmp_edits_are_byte_exact_span_edits`, `test_exif_tags_are_removed_in_place` | Pass |
| 3 | Preserve authentic Adobe software metadata | `test_03_04_*` on synthetic files **and** the real-file run below | Pass |
| 4 | Remove a private project path from XMP | same, with byte-level search of the output | Pass |
| 5 | Edit a single XMP property | `test_05_*`, raw XMP edit, added fields | Pass |
| 6 | Edit location metadata | `test_06_*` (GPS with hemisphere, XMP, IPTC), native GPS edits in `test_exif_native.py`, Location Cleanup preset | Pass |
| 7 | Timezone conversion | `test_timezone_*`, `test_reinterpret_*`, dialog tests incl. several fields at once | Pass |
| 8 | Editing timestamps | `test_08_edit_timestamps`, MXF / Matroska / ASF date fields in the container tests | Pass |
| 9 | Remove EXIF from JPEG without re-encoding | `test_09_*`, `test_exif_tags_are_removed_in_place` (file size unchanged) | Pass |
| 10 | Remove XMP from PNG | `test_10_11_*` | Pass |
| 11 | Preserve image transparency | same | Pass |
| 12 | Preserve image orientation | `test_12_13_*`, PSD test | Pass |
| 13 | Preserve ICC colour profiles | `test_12_13_*`, `test_13b_*` | Pass |
| 14 | Preserve animated image frames | `test_14_*` (WebP, GIF), `test_gif_native_blocks` | Pass |
| 15 | Video and audio stream hash comparison | `test_15_*`, fragmented tests, bitstream tests (decoded-frame comparison) | Pass |
| 16 | Mixed image and video batch | `test_16_*` | Pass |
| 17 | Processing cancellation | `test_17_*` | Pass |
| 18 | Recovery from interrupted operations | `test_18_*`, `test_stale_temp_cleanup` | Pass (simulated; no real power-loss test) |
| 19 | Unsupported metadata handling | `test_19_*`, `test_an_addition_the_format_cannot_hold_is_reported`, `test_values_the_engine_cannot_parse_go_to_exiftool` | Pass |
| 20 | Original file protection | `test_20_*` | Pass |
| 21 | Unicode filenames | `test_21_unicode_filenames` (MP4, JPEG, PNG, MKV, GIF) | Pass |
| 22 | Very large media files | `test_22_*` (5 GB, 64-bit offsets), `test_stco_is_upgraded_to_co64_when_offsets_pass_4gib` (4 GiB) | Pass at container level; a multi-gigabyte real export through the full pipeline was not run |
| 23 | Metadata verification failure handling | `test_23_*` (three failure modes), audit tests 6 and 7 | Pass |
| 24 | Offline operation | `test_24_*`, `test_no_network_or_shell_usage_in_source` | Pass |
| 25 | Installation on a second Windows computer | build-time checks in section 4 | **Not tested on a second machine** |

### Capabilities added in 1.3.0

| Capability | Tests (what is asserted) |
|------------|--------------------------|
| Physical track removal | `test_track_removal_cuts_or_wipes_its_sample_data` in both modes: the file shrinks by exactly the track's sample bytes (or keeps its size with zeros), remaining streams byte-identical, full decode, chunk offsets valid; unreferenced `mdat` data listed and cut; classic QuickTime PCM audio is never mistaken for unreferenced data; half a billion constant-size samples handled without expanding the table |
| Bitstream metadata | x264 encoder string and AVCHD camera record found and blanked in MKV, AVI, FLV, M2TS, MP4 and raw streams; MPEG-2 user data in M2V, MPG, TS, MXF and MKV (`test_mpeg2_user_data_in_every_container`); same file size, decoded frames identical, Matroska cluster CRC-32 valid afterwards, emulation-prevention bytes respected, captions protected, nothing changed without an explicit request |
| Native MPEG program streams | pack / packet index (`test_program_stream_index`), user data found and edited in place although packets cut through it (`test_payloads_cut_by_transport_packets` covers the same for transport packets), payload hash outside the edited bytes identical, decoded frames identical |
| Embedded pictures, videos, smart objects | `tests/test_embedded.py`: metadata of a secondary picture cleaned in place (slot kept); an indexed secondary picture that grows (multi-picture index updated); the video of a motion photo cleaned inside the picture; gain-map properties treated as rendering-critical; trailer splitting; PSD smart objects: fields of the embedded documents listed and cleaned, link names and descriptor texts edited; descriptor walker; a PSD without smart objects behaves as before |
| JPEG 2000 / JPEG XL | routing by content; deep clean, edit, add and creation from nothing **with a spy proving ExifTool wrote nothing**; codestream byte-identical; decoded pixels identical; vendor / XML / C2PA boxes listed and removed; codestream comment blanked and edited in place and refused when too long; bare J2K; JPX fragment table refused; bare JPEG XL codestream wrapped (boxes, ExifTool validation, decoded frame identical); partial codestream boxes and an end-of-file box; Brotli-compressed boxes (listed, edited and cleaned natively with the bundled decoder - ExifTool writes nothing - and through ExifTool when the decoder is absent); a truncated file is refused untouched |
| Canon CR3, Fujifilm RAF, TIFF-based RAW | synthetic CR3 / RAF containers that ExifTool reads as such: tags removed and edited in place **with ExifTool writing nothing**, file size unchanged, sensor data at the same offset, removed text absent from the file; CR3 XMP removed (box becomes free space), edited, and grown into the reserved padding; growth beyond that goes to ExifTool and keeps the sensor data hash; RAW stand-in: longer values appended natively while every directory keeps its position, new tags left to ExifTool |
| HEIF stand-alone boxes | vendor and C2PA `uuid` boxes listed, removed in place (same size, text gone, pixels identical); removing one of two equal boxes keeps the other |
| Transport-stream service tables | a real FFmpeg stream whose table is replaced by two sections spanning packets, a bouquet table and a table for another transport stream: all eight services listed, edits that shrink and grow, every other packet byte-identical, continuity counters kept, untouched tables bit-identical, CRCs valid (checked by an independent demultiplexer written for the test), over-long edit refused; the same through the full engine with verification |
| MXF metadata copies | a file with an additional partition holding a copy of the header metadata: both copies edited, old text gone, file size and essence hash unchanged |
| Audit regressions | `tests/test_audit.py`: one or more tests per fixed finding (see AUDIT.md) |

Capabilities added in 1.2.0 and 1.1.0 keep their tests (fragmented MP4 track removal, FLV, Ogg, native EXIF /
IPTC, HEIF item creation, Matroska chapters and attachments, MP4 extras, UTF-32 XMP, FFmpeg build selection,
byte-exact XMP, in-place EXIF, extended XMP, MPO, WebP, GIF, PSD, AVIF, Matroska / AVI / WMV / TS / M2TS / MXF,
content sniffing).

## 2. Real files (read-only)

Besides the generated fixtures, MetaForge was run against a private collection of real files. Originals were
opened read-only and their SHA-256 was checked before and after; outputs went to a temporary folder and were
deleted. Nothing from those files - no content, name, path or metadata value - is recorded here or anywhere in
this repository; only the kind of file and the outcome.

| Kind of file | Result |
|---|---|
| MP4 / MOV exports from Adobe After Effects, Premiere Pro and Photoshop (video + audio and audio-only) | After Effects Privacy, Deep Clean, Location Cleanup: verified, streams byte-identical |
| MOV / MP4 with timecode, subtitle and timed-metadata tracks | verified |
| Action-camera / drone MP4 with vendor atoms, Windows `Xtra` tags and telemetry tracks | verified; telemetry track removed (with the default setting its data is cut out of the file), `Xtra` entries removed one by one |
| Fragmented MP4 (video only and video + audio) | verified |
| MP4 carrying a C2PA manifest | verified (manifest removed by Deep Clean, with warning) |
| M4A audio, M4V | verified |
| Phone HEIC with maker notes, AVIF, JPEG, PNG, WebP, files with a misleading extension (routed by their real content) | verified |
| PSD with embedded smart objects | verified; metadata inside the embedded documents cleaned and each embedded document verified on its own |
| WebM | verified (native, no remux) |
| Text files named `.ts` | correctly rejected as "not an MPEG transport stream" |

**Run with the LGPL build** (35 groups, 91 files; three presets per file plus a *native edit probe* that adds
EXIF artist, GPS latitude, date, an IPTC by-line and an XMP title to every image, and a chapter to Matroska
files): 288 runs in all. **136 runs changed a file and all 136 were fully verified; 0 partial, 0 failed.** In the
other 152 runs the preset had nothing to change for that file, so nothing was written. All 24 native edit probes
succeeded and ExifTool was not asked to write a single time. Three text files named `.ts` were rejected at
inspection (they are not transport streams).

**Run with the GPL build**: the same 91 files and 288 runs gave the same result - 136 changed and verified,
152 nothing to change, 0 partial, 0 failed, 24 of 24 native edit probes, no ExifTool write.

This run found no defect. (The 1.1.0 run of this kind found six that the generated fixtures had missed.)

The collection contained no CR3, RAF or other camera RAW, JPEG 2000, JPEG XL, FLV, Ogg, AVI, WMV, MXF, MPEG
program stream or AVCHD files; those formats are covered by generated files only.

## 3. Adobe applications

Tested with After Effects 2026 (26.3) and Premiere Pro 2026 (26.2.2).
**Photoshop was not available, so nothing was tested in Photoshop.**

Method: for every pair *original / file processed by MetaForge*, a script inside the application imported both
files and recorded what the application reports (dimensions, duration, frame rate, pixel aspect ratio, video /
audio presence). In After Effects each file was additionally placed in a composition and two frames (one for
stills) were rendered to PNG; the PNGs of original and processed file were compared pixel by pixel outside the
application. The applications were started for the test and closed afterwards without saving anything outside
the temporary test folder; the real originals were checked afterwards: not modified, no side-car files.

**19 generated pairs** (each MetaForge output had passed its own verification first):

| Pair | After Effects 2026 | Premiere Pro 2026 |
|---|---|---|
| MP4 in the style of an After Effects export, deep clean | same properties, frames identical | same properties |
| MOV with GPS, deep clean | same, identical | same |
| MP4, subtitle track **cut out of the file** | same, identical | same |
| MP4, encoder string inside the H.264 bitstream blanked | same, identical | same |
| MPEG program stream, user data in the video blanked (native engine) | same, identical | same |
| AVI, MXF, MPEG-TS, M2TS, WMV: deep clean plus bitstream fields | same, identical (all five) | same (all five) |
| JPEG (deep clean), JPEG (EXIF edited and grown natively), PNG | same, identical | same |
| TIFF, GIF, WebP | same, identical (uniform test pictures) | same |
| PSD (minimal synthetic file) | the *original* fixture raised a script error in After Effects; the processed file imported. Not conclusive - see the real PSD files below | same properties |
| JPEG 2000 | not an import format of this After Effects version (original and processed both refused) | not an import format (both refused) |
| AVIF | not tested (not an import format) | not an import format (both refused) |

**10 pairs of real files** (deep clean; originals read-only):

| Pair | After Effects 2026 | Premiere Pro 2026 |
|---|---|---|
| 3 PSD files, two of them with embedded smart objects whose inner documents were cleaned | same dimensions, rendered picture identical (all three) | same properties (all three) |
| 3 MP4 files (small to about 200 MB, up to 4K) | same properties, both frames identical (all three) | same properties (all three) |
| 2 MOV files (up to about 200 MB) | same, identical | same |
| 1 JPEG, 1 PNG | same, identical | same |

Totals: After Effects imported 27 of the 28 processed files it was given (the JPEG 2000 file is not an import
format); wherever the original imported too (26 pairs), properties and rendered frames were identical.
Premiere Pro imported 27 of 29 processed files (JPEG 2000 and AVIF are not import formats) with properties
identical to the originals in all 27 pairs.

What this does **not** cover: Photoshop; editing, exporting or relinking inside the applications; audio
comparison inside the applications (audio streams are compared bit for bit by MetaForge's own verification);
frame comparison in Premiere Pro (only reported properties were compared there).

## 4. Packaged build

`scripts/build.ps1` runs, and aborts on failure of:

1. the automated suite;
2. `MetaForge.exe --selftest` on the frozen application: PNG, JPEG, MP4, MKV and AVI files are generated,
   deep-cleaned with the bundled tools, verified and searched for the planted strings;
3. the same self-test on the **portable** copy with a stripped `PATH` (Windows system folders only) and no Python
   variables, checking that every tool it used lives inside the application folder **and that every bundled
   FFmpeg build starts and offers all components MetaForge relies on**;
4. a **silent installation** of the installer into a scratch folder, the self-test on the installed copy, and a
   silent uninstall.

Results of the release build are in `release\BUILD_MANIFEST.json` and the build log.

## 5. Not tested

Photoshop; a second physical computer; Windows 10; original camera RAW, AVCHD, MXF, JPEG 2000 and JPEG XL files
from real devices; camera makers' RAW software; manual
click-through of every dialog. See [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md).
