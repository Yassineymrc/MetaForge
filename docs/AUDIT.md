# Code audit for version 1.3.0

The complete code base was reviewed for artificial restrictions, incomplete implementations, unsafe assumptions
and silent failures. The review was done by reading every module (not by sampling) and produced 45 findings.
Each one is listed with what was done about it. "Fixed" means the defect is gone and a regression test in
`tests/test_audit.py` (or the test file named) fails without the fix.

Status: **37 fixed**, **5 partly fixed**, **3 kept as documented behaviour** (with the reason).

## Silent failures (something went wrong and the user was not told)

| # | Finding | Status |
|---|---|---|
| 1 | An addition (`ADD`) that no engine handled was skipped: a preset could report success with nothing added. | Fixed: every requested addition must appear in the output, otherwise it is reported as failed. |
| 6 | Decode check: when the source also printed a decoder message, the output was accepted without comparing. | Fixed: the decoder messages of source and output are compared. |
| 7 | A hash or fingerprint that exists for the source but not for the output was reported as "not applicable". | Fixed: source available + output missing is a failure. |
| 14 | An ExifTool failure looked like "the file has no metadata". | Fixed: errors are captured, shown as a warning and used by the cross-check. |
| 16 | With a raw XMP edit, property edits for the same packet were dropped. | Fixed: they are applied on top of the new packet. |
| 22 | FLV script tags that could not be decoded were dropped on write. | Fixed: they are kept byte for byte and listed as opaque blocks. |
| 23 | A removal was marked "handled" even when the native engine removed nothing. | Fixed: unhandled removals go on to the next engine. |
| 24 | Setting file times after the commit was unguarded; a failure was swallowed. | Fixed: guarded and reported. |
| 29 | Raw XMP / binary edits were marked "edited" without comparing the stored bytes. | Fixed. |
| 31 | Embedded items without an engine, and PSD layer data that could not be parsed, were skipped silently. | Fixed: both produce a warning. |
| 42 | A cancelled MPEG-PS hash returned a partial digest. | Fixed: cancellation is raised. |
| 45 | History write errors were ignored. | Partly: the error is shown. Still open: time-zone propagation is skipped without a message when the offset tag is absent. |

## Unsafe assumptions (could damage a file or verify the wrong thing)

| # | Finding | Status |
|---|---|---|
| 2 | Two batch workers could choose the same output or temporary name. | Fixed: destinations and temporary files are claimed under a lock. |
| 3 | The second TIFF directory was always treated as a disposable thumbnail; removing it could cut the directory chain of multi-page TIFF and RAW files. | Fixed: the chain is kept; only a real JPEG thumbnail directory is treated as one. |
| 4 | Changes made inside embedded items could not be verified (the inner verification context was discarded). | Fixed: each embedded item is processed and verified by the full engine. |
| 5 | PSD writer: a loop variable shadowed the output buffer (corrupt block when a text patch was applied). | Fixed. |
| 8 | Matroska: the CRC-32 of a Cluster was not recomputed after an in-place bitstream change. | Fixed. |
| 9 | Transport streams: a trailing partial packet was dropped. | Fixed: bytes behind the last whole packet are copied. |
| 10 | HEIF: exclusion ranges were computed before ExifTool rewrote the file (false failures). | Fixed: recomputed after the last writer. |
| 12 | Classic QuickTime PCM / IMA4 audio (sample size 1 with the real frame size elsewhere) was reported as "unreferenced data"; cutting it would have removed audio. | Fixed: frame size is derived from the sound description; unknown layouts are never cut. |
| 17 | HEIF: bytes of an item stored in `idat` were not wiped when the item was removed. | Fixed. |
| 18 | AVI: a clipped chunk of a truncated file still received a pad byte (read past the end). | Fixed. |
| 19 | AVI: a patch that straddled a 4 MiB read boundary was dropped. | Fixed. |
| 25 | Transport streams: only the first single-packet service description section was read, and it was stamped over every other one; anything else in those packets was overwritten with padding. | Fixed in 1.3.0: sections are reassembled across packets, every table and section is edited on its own (this stream, other streams), tables of other kinds in the same packets are kept bit for bit, the sections are laid out again in the same packets. |
| 27 | MP4: at least 8 unparsable bytes at the end marked the file as damaged. | Fixed: trailing bytes are kept; the file is only refused when its tables point into them. |
| 35 | TIFF: a failure while patching could leave partial patches before the fallback engine ran. | Fixed: appended data is written first; on failure the output is re-copied from the source. |
| 44 | HEIF: item count decremented without an entry; table mutation before a width check. | Fixed. |

## Artificial restrictions and incomplete implementations

| # | Finding | Status |
|---|---|---|
| 11 | Constant-size sample tables were expanded in memory (hundreds of millions of entries for long PCM audio). | Fixed: constant sizes are computed, not stored. |
| 13 | MP4: encoder SEI was searched only in the first sample, with a 256 KiB cap. | Fixed: the shared bitstream scanner covers the whole stream. |
| 15 | `struct.error` / `zlib.error` were not converted into a "malformed file" result. | Fixed. |
| 20 | HEIF / AVIF: boxes outside the item tables (vendor `uuid` boxes, C2PA manifests, extra `meta` children, sequence user data) were not shown and could not be removed. | Fixed in 1.3.0: listed with a preview; removed by turning the box into unused space of the same size, so nothing in the file moves. |
| 21 | PNG: "Raw profile type ..." chunks were hidden when ExifTool was present (invisible XMP / ICC). | Fixed. |
| 26 | MP4 user-data text with one record per language was read as one record. | Fixed in 1.3.0: all language versions are shown; editing replaces all of them. |
| 32 | A motion photo whose embedded video had to grow made the whole job fail. | Fixed: reported per operation; the container index is updated for growth. |
| 33 | AVI: chunks inside the header lists other than the known ones were not listed. | Fixed in 1.3.0: unknown header chunks and `strd` stream data are listed and removable. |
| 34 | XMP: adding to an existing array property overwrote its first item. | Fixed: the value is appended. |
| 36 | MP4 `keys` table was rebuilt lossily (4096 entries, replacement characters, forced namespace). | Fixed in 1.3.0: surviving entries are copied verbatim. |
| 37 | Dates after 2040 were refused for version-0 time boxes. | Fixed: the box is upgraded to version 1. |
| 38 | MXF: only the header partition and the footer copy were edited; copies in body partitions kept the old values. | Fixed in 1.3.0: every partition is found (Random Index Pack and partition chain) and every copy is edited. |
| 28 | The independent ExifTool cross-check evaluated only added tags. | Partly: a missing dump is reported as not available. Still open: removed / changed tags are listed but not judged automatically. |
| 39 | Ogg: parsing stopped at the first non-Ogg byte; headers sharing a page with media were refused; FLAC cue sheets were not listed. | Partly: cue sheets are listed. Still open: resynchronisation after foreign bytes and re-packing of shared pages. |
| 41 | MPEG-PS: resynchronisation gave up after 1 MiB; the packet index is held in memory. | Partly: resynchronisation runs to the end of the file. Still open: the index is in memory (about 40 bytes per packet). |
| 43 | Values that exceed a field's range were not checked everywhere before writing. | Partly: QuickTime text, RIFF size, Matroska dates, transport-stream sections and descriptors are checked. Other writers rely on `struct` raising, which is reported as a failed operation, not as a damaged file. |
| 30 | Whole payloads are read into memory in several places. | Kept: see "memory" in KNOWN_LIMITATIONS.md. Media data is always streamed; metadata structures and embedded documents are held in memory. |
| 40 | FLV text longer than 1023 bytes is refused. | Kept on purpose: FFmpeg-based players stop reading the metadata at such a value. |
| - | Checked and found correct: ISO BMFF offset patching, XMP engine, PNG / WebP / GIF writers, JPEG segment limits and MPF, Matroska positions, AVI index fix-up, ASF, Ogg CRC and pagination, FLV positions, MXF fill handling, TIFF loop detection and bounds, IPTC, parser termination, transaction safety of the engine, tool invocation, presets. | - |
