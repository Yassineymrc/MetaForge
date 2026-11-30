# MetaForge technical documentation

## Architecture

```
app/
  core/          models, engine (inspect -> apply -> re-inspect -> verify -> commit), output rules,
                 settings, classification, timezone maths
  containers/    native parsers / writers
                   isobmff.py   MP4 / MOV boxes, offsets, fragments, tracks, bitstream SEI
                   heif.py      HEIC / AVIF items (iinf, iloc, iref, ipma)
                   tiffexif.py  in-place EXIF / TIFF directory editor
                   jpeg.py png.py webp.py psdgif.py   image containers (memory-mapped, stream-copied)
                   matroska.py  EBML editor          riffasf.py  AVI and ASF editors
                   tsmxf.py     transport stream SDT and MXF header metadata (in place)
  xmp/           packet.py - span-editing XMP engine (byte-exact)
  formats/       adapters (one per container family) and registry.py (content sniffing, capability matrix)
  inspectors/    exiftool.py, ffprobe.py - safe wrappers around the external tools
  verification/  verify.py (comparison + checks), hashing.py, report.py (JSON/TXT/CSV/HTML)
  security/      audit.py - privacy audit
  presets/       manager.py - rule engine, built-in presets, storage
  batch/         queue.py - worker pool with pause / resume / cancel / retry
  models/        history.py - SQLite history
  ui/            PySide6 interface (theme, field table, pages, dialogs, runner)
  utilities/     tools.py - tool discovery and subprocess execution
tests/           pytest suite + synthetic fixture factories
scripts/         fetch_tools.ps1, build.ps1, make_icon.py, make_zip.py
installer/       Inno Setup script
```

The core has no dependency on Qt: everything below `app/ui` can be driven from tests or scripts.

### Data model (`core/models.py`)

* `MetaField` - one discovered field: id, name, value, group, namespace, category, sensitivity, flags
  (`removable`, `editable`, `protected`, `rendering_critical`), backend, container location, offset, size.
* `Operation` - `remove` / `edit` / `add` on a field id (or a new name), with an `explicit` flag required for
  rendering-critical removals.
* `Inspection` - all fields of a file plus structure tree, raw XMP, ExifTool dump, technical data, findings.
* `ProcessReport` - comparison rows, checks, hashes, strategy, media verdict, status.

### Adapters

An adapter implements `inspect`, `apply`, `payload_hashes`, `scan_exclusions` and `addable_fields`.
Adding a format means adding an adapter and registering it in `formats/registry.py`.

## Processing engines

MetaForge has several engines and always picks the least invasive one that can do the job.

| Engine | Used for | Effect on the file |
|--------|----------|--------------------|
| In place | EXIF tag removal and edits that fit (also in CR3 and RAF); MP4 dates, handler names, language, codec strings; bitstream metadata in every video container; transport-stream service tables; MXF header metadata; HEIF stand-alone boxes; CR3 XMP | Bytes are overwritten where they are. No size, no offset changes. |
| Append-only | EXIF values that grow, new EXIF tags and directories, IPTC in TIFF; longer EXIF values in TIFF-based RAW (directories pinned) | Existing data stays at its offset; new data is added behind the block (or the end of the file) and one pointer changes. |
| Native rebuild | XMP and IPTC edits, box / chunk / element / page removal or growth in MP4, HEIF, JPEG, PNG, WebP, GIF, PSD, JPEG 2000, JPEG XL, Matroska, AVI, ASF, FLV, Ogg; track data cut out of MP4 | Metadata structures are rewritten; media data is stream-copied and every offset that refers to it is recalculated. |
| Embedded | Files stored inside JPEG trailers and PSD smart objects | Each item is extracted, processed and verified by the complete engine, then put back; shrinking keeps the slot, growth updates the container index. |
| ExifTool | EXIF values given as words, tags outside the native dictionary, growth in CR3 / RAF, new directory entries in TIFF-based RAW, X3F / CRW / MRW | Metadata rewrite by ExifTool, explicit `-Group:Tag=` arguments only (never `-all=`). |
| FFmpeg remux | not used by any built-in format (kept as an optional engine for plug-in adapters) | Stream copy into a new container; only with explicit permission. |

Reported strategy: *Strategy 1 - native metadata editing* when no media byte moved, *Strategy 2 - lossless
container reconstruction* when media data was relocated, *Strategy 3 - FFmpeg stream-copy remux*.
Re-encoding is never performed; there is no code path that decodes and re-encodes media for output.

### MP4 / QuickTime (`containers/isobmff.py`)

* Nested, 64-bit and to-end-of-file boxes, `uuid` boxes, ISO and QuickTime `meta`, `udta` terminators; unknown
  boxes are kept verbatim. `mdat` is never read into memory.
* After a layout change an old-offset -> new-offset map is applied to: `stco` / `co64` (with automatic upgrade of
  `stco` to `co64` when an offset passes 4 GiB), `saio`, `iloc`, `sidx` (first offset and referenced sizes),
  `tfhd` base data offsets, `trun` data offsets and `tfra` entries.
* Overlays: byte ranges inside stream-copied regions can be replaced without changing sizes. Used to zero the
  sample data of a removed track and to overwrite user-data SEI text inside the first access unit.
* Tracks: any non audio / video track can be removed (references in `tref` are cleaned, its chunks are wiped
  unless they are shared with another track).
* Bitstream: user-data-unregistered SEI messages of H.264 / HEVC are located through the sample tables and the
  NAL length size from `avcC` / `hvcC`; only payloads without emulation-prevention bytes are offered, and they are
  overwritten with spaces or same-length text, which cannot create a start-code pattern.

### HEIF (`containers/heif.py`)

Items are listed from `iinf`, located through `iloc` and related through `iref`. XMP items are rewritten in place
when the new packet fits, otherwise the data is appended in a new `mdat` and the item location is updated; removed
items lose their `infe`, `iloc`, `iref` and `ipma` entries and their bytes are zeroed. XMP that describes an
auxiliary image (HDR gain map) is treated as rendering-critical.

Items stored in the `idat` box or split over several extents are read through their extents and, when they
change, rewritten as a single extent in a new `mdat` (their location entry is rebuilt). `add_item` creates a
metadata item from nothing: an `infe` entry, an `iloc` entry, a `cdsc` reference to the primary item (creating
`iref` if needed) and the data in a new `mdat` whose offset is filled in when the file is laid out.

### EXIF (`containers/tiffexif.py`)

Parses IFD0, IFD1, the Exif, GPS and Interop directories. Removing a tag deletes its 12-byte entry (the rest of the
directory moves up inside the same block) and zero-fills its value; an emptied sub-directory is removed with its
pointer; thumbnail data is zeroed with IFD1. Tag ids come from ExifTool (`-D`), so every tag ExifTool can name
can be addressed.

Growth is **append-only**: a value that no longer fits is written behind the block and the entry's offset is
changed; a directory that gains an entry is written behind the block as a whole and the pointer to it (TIFF
header, parent pointer tag or `next IFD`) is updated, the old table is zeroed. Values that already exist are
never relocated, so maker notes, previews and RAW structures that rely on absolute or block-relative offsets stay
valid. The "block" is a JPEG APP1 payload (bounded by the 64 KB segment size), a PNG `eXIf` chunk, a WebP `EXIF`
chunk, a PSD resource, a HEIF item (moved as one unit) or a whole TIFF / DNG file (growth goes to the end of the
file). `encode_value` converts display text to TIFF types (integers, rationals via `Fraction`, coordinates,
character-coded comments, UTF-16 XP tags); text it cannot interpret is left to ExifTool. `exif_stage` in
`formats/base.py` tries three levels: everything, only what fits in place, removals only.

### IPTC (`containers/iptc.py`)

IIM datasets (`0x1C, record, dataset, length, data`) inside Photoshop resource 0x0404 (JPEG APP13, PSD) or TIFF
tag 33723. Datasets are removed, replaced or inserted individually; untouched datasets keep their bytes and order.
A new block is created as UTF-8 with the record-version markers; an existing block keeps its encoding.

### FLV and Ogg (`containers/flvogg.py`)

* FLV: script-data tags are decoded with an AMF0 reader / writer. Changed tags are re-serialised, the file size,
  last-keyframe position and keyframe seek index stored inside `onMetaData` are shifted by the layout change
  (iterated until stable), audio / video tags are copied. FFmpeg lists unknown script tags as a "data" stream;
  verification ignores that stream type for FLV.
* Ogg: every logical stream (multiplexed or chained) is tracked by serial number; its header packets are
  reassembled from their pages. A changed comment header is re-paginated; when the number of header pages
  changes, the stream's data pages get a new sequence number and a recomputed CRC (computed with `zlib.crc32` on
  bit-reversed input, which yields the non-reflected Ogg CRC). Packets are never touched; the media hash covers
  every data page without those two fields.

### XMP (`xmp/packet.py`)

A tokenizer records the character span of every element and attribute. Operations are span edits on the original
text: remove an attribute or element (with its line), replace a value, insert a new element. Nothing else is
re-serialised, so namespaces, quoting, whitespace, padding and the toolkit string are preserved byte for byte.
Emptied containers are pruned. JPEG packets above 64 KB spill the largest properties into extended XMP with a
recomputed digest. Every result is validated with a hardened XML parser.

### Matroska, AVI, ASF, transport streams, MXF

* Matroska: header elements are parsed into a tree, clusters are copied. Positions are recomputed iteratively
  (SeekHead, Cues, the optional cluster `Position`), CRC-32 elements are refreshed, unknown-size clusters and
  segments are supported.
* AVI: header lists and metadata chunks in memory, `movi` copied. `idx1` (when absolute), the OpenDML super index
  and the base offset of each standard index chunk are shifted with the data.
* ASF: the header object is rebuilt, the file size field updated; the data object is copied (packet-relative
  indexes need no change). The file ID is patched in both places it is stored.
* Transport stream: every Service Description Table section is rebuilt inside its packet with stuffing and a new
  MPEG CRC-32; all other packets are copied untouched.
* MXF: local sets of the header metadata are rewritten inside the header-metadata region; the trailing KLV fill
  absorbs the size difference (BER length fields are widened when the remainder is too small for a fill item), so
  no partition offset or index changes. Every partition is located (Random Index Pack, and the chain of
  "previous partition" offsets from the footer); each copy of the metadata is updated to match, and a copy in
  which nothing changes is written back byte for byte.
* Transport stream service tables (1.3.0): the packets of PID 0x0011 are reassembled into sections (pointer
  fields, sections spanning packets, several sections per packet). Only service description sections with a
  valid CRC are edited; each is rebuilt with its own content, a raised version number and a new CRC, and the
  sections of one group are laid out again in the same packets with the same continuity counters. Bouquet and
  other tables on the PID are carried through untouched.

### Bitstream metadata (`containers/bitstream.py`)

One scanner serves every container. A container adapter only says where the video bytes are
(`Adapter.bitstream_view`: byte ranges plus an optional *segmenter* that turns transport packets or program-
stream packets into a continuous elementary stream while remembering where every byte came from). The scanner
looks for start codes and decodes

* H.264 / HEVC user-data SEI with a known identifier: x264 and x265 encoder strings, AVCHD camera records
  ("MDPM");
* MPEG-1/2 user data (start code `00 00 01 B2`); caption carriers (`GA94`, `DTG1`, `CC`) are recognised and
  marked protected.

Changes are overwrites of exactly the same length, written through the segmenter's position map, with
emulation-prevention bytes and start-code prefixes left alone. Each overwrite is recorded
(`ctx.scratch["bs_undo"]`). The verifier puts the original bytes back for the duration of the payload hash -
which must then equal the source's - and additionally compares decoded frames. Matroska clusters that carry a
CRC-32 get it recomputed (`after_bitstream`).

### MPEG program streams (`formats/mpegps.py`)

Pack headers, system headers and PES packets are indexed (`PsIndex`), tolerant of padding and of garbage
between packets. The video elementary stream is presented to the bitstream scanner through `PsSegmenter`.
Nothing is re-multiplexed.

### Track compaction (`containers/isobmff.py`)

`Mp4File.add_cut` marks byte ranges inside `mdat` to be left out when the file is written. The writer
splits the copy at the cuts, rewrites the `mdat` header, and maps every chunk offset through a piecewise
function of the removed ranges (`delta_for`). A track is only cut when all remaining tracks' sample positions
are known (`track_is_self_contained`) and its bytes are not shared; otherwise the data is zero-filled or left,
and the report says which. `unreferenced_ranges` finds bytes in `mdat` that no sample table points to;
constant-size sample tables are handled arithmetically (`SampleSizes`), including classic QuickTime sound
descriptions where the stored sample size is not the byte size.

### Embedded items (`formats/embedded.py`)

`EmbeddedItem` describes a file inside a file (key, bytes, label). Its fields get ids of the form
`emb:<item key>|<inner field id>`. On apply, the operations for one item are run through
`engine.process_file` in a private temporary folder, so the item gets the complete verification of a
stand-alone file; a failed inner verification fails the operation. JPEG: the trailer is split into items by
real structure (JPEG and MP4 extents), the MPF index and the motion-photo XMP (`Item:Length`) are updated when
sizes change. PSD: the `lnk2` / `lnkD` / `lnk3` / `lnkE` blocks are parsed record by record, descriptors are
walked to find texts, and the blocks are rebuilt with their length fields.

### JPEG 2000 and JPEG XL (`containers/boxfile.py`, `formats/jp2jxl.py`)

Top-level boxes are located, never loaded: payloads are read on demand and stream-copied. Metadata boxes
(XMP, EXIF, IPTC `uuid` boxes in JP2; `Exif`, `xml ` in JPEG XL) go through the same EXIF / IPTC / XMP stages as
every other format; unknown boxes are offered as removable blocks keyed by kind and ordinal. A box that used
"to the end of the file" as its size gets an explicit size when something is appended behind it. COM segments
of a JPEG 2000 codestream are bitstream fields with undo records.

### Camera RAW (`containers/rawfiles.py`)

Only locations are computed here: the `CMT1` / `CMT2` / `CMT4` TIFF blocks and the XMP `uuid` box of a CR3
file, the EXIF segment of the JPEG embedded in a RAF file. The EXIF engine then runs on each block with
growth disabled (`TiffBlob(root=...)` names the block's first directory). For TIFF-based RAW the engine runs
with `pin=True`: values may move to the end of the file, directories may not. Verification hashes the sensor
data natively (`mdat` of a CR3, the record table and CFA data of a RAF) in addition to ExifTool's image-data
hash.

## Verification (`verification/verify.py`)

Performed after every operation, on the temporary output, before it is moved into place:

1. **Field comparison** - the output is inspected from scratch; every original field is classified as
   preserved / removed / edited / failed / unexpected, and every new field as added / warning / unexpected.
   Index renumbering after removals (array items, duplicate boxes) is accounted for.
2. **Residual scan** - each removed value (>= 8 characters, not present in any kept field) is searched for in
   the output in UTF-8, UTF-16 LE/BE and XML-escaped forms, in all regions except compressed media data.
3. **Structure** - the output must parse cleanly; FFprobe must open it without errors.
4. **Technical parameters** (video) - codec, profile, dimensions, pixel format, frame rates, time base, frame
   count, duration, sample rate, channels, layout, colour properties, rotation, chapter count must be equal.
5. **Media payload** - SHA-256 of the media payload of every native container (`mdat`, clusters, `movi`,
   data object, packets, essence, compressed image data), leaving out only byte ranges that were deliberately
   overwritten; per-stream SHA-256 of the demuxed encoded packets via FFmpeg `streamhash` (cover art and removed
   tracks are matched out); decoded-pixel SHA-256 for images; decoded-frame SHA-256 for video when a
   bitstream-level field was changed; ExifTool `ImageDataHash` where no native payload hash exists. Zero-filled
   track data is read back and checked.
6. **Playability** - full decode of the output (videos up to a configurable size; images always).
7. **Independent cross-check** - ExifTool tag dumps before / after are diffed and listed.

Status: `failed` (structure, parameters or media changed - output discarded), `partial` (a requested change
did not happen, something unrequested changed, a tool reported a problem, or media preservation could not be
verified), `success`. An original is only ever overwritten by a `success` result.

## Output and transactions (`core/output.py`)

Work is done on a hidden temporary file in the destination folder (same extension, because the tools sniff
formats by extension), then moved into place with an atomic `os.replace`. Temporary files are removed on
failure and cancellation; stale ones left by a crash or power loss are cleaned when files from that folder
are next dropped onto the window (and no batch is running).
Affixes are sanitised, collisions get a numeric suffix, free space is checked before writing.

## Security

* External tools are started with argument arrays, no shell, no stdin, a timeout and a hidden window.
  ExifTool receives its arguments through an argument stream (`-@ -`), paths are always absolute.
* XML: DTDs and entity declarations are rejected before parsing; the parser has entity resolution, DTD loading
  and network access disabled; packets are limited to 64 MiB.
* Parsers bound box counts, nesting depth, in-memory sizes and decompressed text sizes; malformed input raises
  a controlled error and the file is reported as failed.
* Nothing found inside metadata is ever executed.
* No module of the application imports a networking library (enforced by a test).

### Movie fragments (`containers/isobmff.py`)

`fragment_layout` resolves where each track fragment keeps its samples (explicit base offset, moof-relative,
or implicit "after the previous fragment's data"; `trun` data offsets; sample sizes from `trun`, `tfhd` or
`trex`). `remove_fragment_tracks` drops the fragments of a track, converts an implicit origin that depended on a
removed fragment into an explicit one, removes `trex`, `sidx` and `tfra`, renumbers fragment references of the
remaining `tfra` entries and corrects `mfro`. The writer then patches base offsets, `trun` and `saio` offsets
(also for points inside a `moof` that changed size), `sidx` sizes and `tfra` positions.

## External tools (`utilities/tools.py`)

Tools are looked up in `tools\` (release) or `dependencies\` (source tree), then on PATH. Every folder named
`ffmpeg` or `ffmpeg-*` that contains both executables is an FFmpeg build; `set_ffmpeg_dir` selects one,
`describe_ffmpeg` reports version, licence and whether the muxers, demuxers and decoders MetaForge relies on are
present, and `alternate_ffmpeg` supplies the other build when a decode step fails for lack of a decoder.
`parse_streamhash` understands both output layouts of FFmpeg's `streamhash` muxer (classic and FFmpeg 9).

## Building

`build.bat` -> `scripts/build.ps1`: collects tools, runs the tests, renders the icon, runs PyInstaller
(`MetaForge.spec`, one-folder), copies tools / licences / docs, runs the packaged self-test
(`MetaForge.exe --selftest out.json`), then creates the portable folder + ZIP, the Inno Setup installer, a
source archive and `SHA256SUMS.txt` in `release\`. Every `dependencies\ffmpeg*` folder is bundled as
`tools\<name>`; the self-test lists the bundled FFmpeg builds and the build fails unless each of them is usable
and located inside the application folder.
