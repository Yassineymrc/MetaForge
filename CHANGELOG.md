# Changelog

All notable changes to MetaForge. Version numbers follow `major.minor.patch`.

## 1.3.0 - 2026-11-30 (first public release)

**New**

* **Removed tracks are cut out of the file.** Removing a subtitle, timecode or telemetry track from an MP4 / MOV
  now shrinks the file; every position of the remaining tracks is renumbered. Zero-filling remains available as a
  setting and as the automatic fallback. Media data that no track uses is reported and can be cut as well.
* **Metadata inside the video stream.** Encoder names and settings (x264, x265), AVCHD camcorder records (date,
  camera make, GPS) and MPEG user data are found in MP4 / MOV, Matroska / WebM, AVI, FLV, MXF, transport streams,
  MPEG program streams and raw streams, and can be blanked in place. Closed captions are protected.
* **MPEG program streams (MPG, VOB) are edited natively.** No built-in format needs an FFmpeg remux any more.
* **Files inside files.** Secondary pictures and motion-photo videos stored inside a JPEG, and the documents
  embedded in Photoshop smart objects, are inspected, cleaned and verified field by field.
* **JPEG 2000 and JPEG XL** have native engines: XMP, EXIF and IPTC are edited, added and created; vendor boxes
  and Content Credentials are listed and removable; Brotli-compressed JPEG XL boxes are unpacked natively.
* **Camera RAW.** Canon CR3 and Fujifilm RAF are edited strictly in place. Other TIFF-based RAW formats accept
  longer values, which are appended to the end of the file while every directory keeps its place.
* **HEIC / AVIF:** vendor boxes and C2PA manifests outside the item tables are listed and removable in place.
* **Transport streams:** service tables that span several packets or sections are read and edited.
* **MXF:** copies of the header metadata in body partitions are edited together with the original.
* AVI header chunks, multi-language QuickTime text, PNG profile chunks and FLAC cue sheets are listed.

**Fixed** - a review of the whole code base produced 45 findings; 37 are fixed, 5 partly, 3 are kept as documented
behaviour. Among them: additions that no engine handled could be reported as successful; two batch workers could
pick the same output name; the directory chain of multi-page TIFF and RAW files could be cut; classic QuickTime
PCM audio could be mistaken for unused data. Details in [docs/AUDIT.md](docs/AUDIT.md).

**Verified** - 237 automated tests with each of the two FFmpeg builds, a read-only pass over real files, and
import checks in Adobe After Effects 2026 and Premiere Pro 2026. See [docs/TESTING.md](docs/TESTING.md).

## 1.2.0 - 2026-11-30 (not published)

* Two FFmpeg builds are bundled and selectable: an LGPL build (default) and a GPL build with additional
  decoders; automatic fallback when the selected build cannot decode a file.
* Native FLV (script data) and Ogg (comment headers for Vorbis, Opus, Theora, FLAC, Speex, VP8) editors.
* Native EXIF engine: typed values, growth, new tags, new EXIF / GPS directories and brand-new EXIF blocks in
  JPEG, PNG, WebP, PSD, TIFF / DNG and HEIC / AVIF. Native IPTC engine for JPEG, PSD and TIFF.
* Track removal in fragmented MP4, bitstream encoder information in fragmented MP4 and raw streams.
* HEIC / AVIF: XMP and EXIF items are created natively. Matroska: chapters and attachments can be created and
  replaced. MP4: Windows `Xtra` tags one by one, 3GPP location decoded. UTF-32 XMP.

## 1.1.0 - 2026-11-30 (not published)

* Native editors for Matroska / WebM, AVI, ASF / WMV, MPEG transport streams and MXF, HEIF items, GIF and PSD.
* Byte-exact XMP engine, in-place EXIF engine, extended XMP and multi-picture JPEG support.
* Files are recognised by content instead of extension. Large-file support beyond 4 GiB.
* Desktop interface, presets, batch queue, processing history, installer and portable build.

## 1.0.0 - 2026-11-30 (not published)

* Core engine: native MP4 / QuickTime, XMP, JPEG, PNG and WebP modules, verification by re-inspection and media
  hashing, presets, batch queue.
