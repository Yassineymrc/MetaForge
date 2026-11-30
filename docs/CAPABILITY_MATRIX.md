# Format capability matrix (version 1.3.0)

Files are recognised by content signature, not by extension.

Legend - **Native**: MetaForge's own container code, media data stream-copied.
**In place**: bytes are overwritten where they are, nothing moves. **Append-only**: existing data stays where it
is, new or longer values are added behind it. **ET**: ExifTool rewrites metadata only.
**Bitstream**: metadata stored inside the encoded video (encoder identification, AVCHD camera records, MPEG
user data); found by one scanner in every container and overwritten in place, only on explicit request.
**Embedded**: files stored inside the file (secondary pictures, motion-photo video, smart objects) are opened
with the full engine and verified like files of their own.

| Format | Inspect | Remove | Edit / add | Engine | Media verification |
|--------|---------|--------|------------|--------|--------------------|
| MP4, M4V, MOV, 3GP, 3G2, M4A (also fragmented) | boxes with offsets, XMP, ExifTool, FFprobe, bitstream, data no track references | per field, per box, per track - **the track's data is cut out of the file** (or zero-filled; fragments are zero-filled), unreferenced data, Windows `Xtra` tags one by one, 3GPP location | XMP properties, dates, handler names, language, text items (all language versions), iTunes / QuickTime / key items, `Xtra` text tags, codec vendor & compressor name, bitstream text | Native; in place when no size changes | `mdat` SHA-256, per-stream packet SHA-256, parameters, decode; decoded frames when the bitstream was touched |
| HEIC, HEIF, AVIF | items (also in `idat` or split over several extents), boxes, XMP, ExifTool, stand-alone boxes (vendor `uuid`, C2PA) | EXIF tags, XMP properties, whole items, stand-alone boxes (turned into free space in place) | XMP and EXIF fully native: typed EXIF values, new tags, GPS; **XMP and Exif items are created natively** when the file has none | Native item level | coded-image data SHA-256, decoded pixels |
| JPEG (incl. MPO, HDR gain maps, motion photos) | segments, XMP + extended XMP, ExifTool, **embedded pictures and videos field by field** | per tag, per segment, trailer, fields inside embedded items | XMP (auto overflow to extended XMP), comments, **EXIF and IPTC natively** (typed values, new tags, new EXIF / GPS / IPTC blocks), fields inside embedded items | Native + append-only EXIF + native IPTC + embedded | compressed-data SHA-256, decoded pixels |
| PNG, APNG | chunks, XMP, ExifTool | per chunk, per tag | text chunks, tIME, XMP, EXIF natively (also creating the `eXIf` chunk) | Native + append-only EXIF | image-chunk SHA-256, pixels incl. alpha |
| WebP (still, animated, simple and extended) | chunks, XMP, ExifTool | per chunk, per tag | XMP and EXIF natively (native VP8X upgrade, EXIF chunk created when missing) | Native + append-only EXIF | bitstream SHA-256, all frames, timing, loop |
| GIF | blocks, XMP, ExifTool | comments, XMP, extensions | comments, XMP | Native | image-block SHA-256, frames, timing |
| PSD, PSB | image resources, XMP, ExifTool, **documents embedded in smart objects field by field** | per resource, EXIF tags, IPTC datasets, fields inside smart objects | XMP, EXIF and IPTC natively (resources created when missing), smart-object file names and descriptor texts, fields inside smart objects | Native + append-only EXIF + native IPTC + embedded | layer + image data SHA-256, pixels |
| TIFF, DNG | ExifTool, XMP | EXIF entries in place, IPTC datasets | EXIF and IPTC natively (new or longer values are appended to the end of the file; nothing moves); XMP by MetaForge stored via ET | Append-only EXIF + ET for XMP | ExifTool image-data hash, pixels |
| CR2, NEF, ARW, ORF, RW2, PEF, SRW ... (TIFF-based RAW) | ExifTool, XMP | EXIF entries in place; other blocks via ET | EXIF values natively: in place, or appended to the end of the file when longer (directories never move); tags needing a new directory entry and XMP via ET | In-place / append-only EXIF + ET | ExifTool image-data hash, pixels where decodable |
| **Canon CR3** | ExifTool, XMP | EXIF / GPS tags and the XMP packet in place (nothing moves) | EXIF values that fit, XMP (also growing into the reserved padding) natively; other changes via ET | In place + ET | `mdat` SHA-256 and ExifTool image-data hash |
| **Fujifilm RAF** | ExifTool | EXIF tags of the embedded JPEG in place | EXIF values that fit natively; other changes via ET | In place + ET | sensor-data SHA-256 and ExifTool image-data hash |
| **JPEG 2000**: JP2, JPX, JPM, J2K | boxes, XMP, ExifTool, codestream comment | EXIF tags, IPTC datasets, XMP, vendor / XML / C2PA boxes; codestream comment blanked in place | XMP, EXIF and IPTC natively (boxes created when missing); codestream comment (same length) | **Native** | header + codestream SHA-256, decoded pixels |
| **JPEG XL** (container and bare codestream) | boxes (also Brotli-compressed), XMP, ExifTool | EXIF tags, XMP, vendor / C2PA boxes | XMP and EXIF natively (boxes created when missing; a bare codestream is wrapped in the container) | **Native** | codestream SHA-256, decoded pixels |
| X3F, CRW, MRW | ExifTool, XMP | via ET | via ET; XMP by MetaForge | ET | ExifTool image-data hash |
| MKV, WebM, MKA | EBML elements, tags, attachments, chapters, bitstream | title, apps, dates, UIDs, tags, track names, attachments, single chapters, padding | all of those; add tags, **create chapters, add and replace attachments** | Native | cluster SHA-256, per-stream packet SHA-256 |
| AVI | RIFF chunks (also unknown chunks inside the header lists, `strd`), INFO, Adobe XMP (`_PMX`), timecode data, bitstream | per chunk / item | INFO items, stream names, dates, XMP; add INFO / XMP | Native (idx1 + OpenDML indexes maintained) | media-data SHA-256, per-stream packet SHA-256 |
| WMV, ASF, WMA | header objects | content description, extended attributes, metadata objects, codec names, creation date, file ID, padding | all of those; add attributes | Native | data-object SHA-256, per-stream packet SHA-256 |
| TS, MTS, M2TS | service description tables (several sections, sections spanning packets, tables for other streams), bitstream incl. AVCHD camera records | service name / provider, bitstream records | service name / provider (every occurrence, inside the packets that carry it) | Native, in place | packet SHA-256, per-stream packet SHA-256 |
| MXF | header metadata sets (every copy: header, body and footer partitions), bitstream | identification strings, product UID, dates, package / track names | same, in all copies (growth limited to fill space) | Native, in place | essence SHA-256, per-stream packet SHA-256 |
| FLV | script-data tags (`onMetaData`, `onXMPData`, others), bitstream | every non-structural `onMetaData` key, XMP, whole script tags | text, number, boolean and date values; add keys; add XMP (`onXMPData`) | **Native** (seek index and file size inside `onMetaData` are re-calculated) | audio / video tag SHA-256, per-stream packet SHA-256, decode |
| **Ogg**: OGG, OGV, OGA, OGX, Opus, Speex (Vorbis, Opus, Theora, FLAC, Speex, VP8; multiplexed and chained streams) | comment headers of every logical stream, FLAC metadata blocks | every comment, vendor string, cover art (`METADATA_BLOCK_PICTURE`), FLAC PICTURE / APPLICATION / PADDING blocks | comments; add comments to any stream | **Native** (header pages re-paginated; data pages only renumbered: sequence number + checksum) | data-page SHA-256, per-stream packet SHA-256, decode |
| Raw H.264 / HEVC / MPEG-2 streams | FFprobe, ExifTool, bitstream | encoder information, camera records, user data (blanked in place, on explicit request) | text of the same length | Native, in place | decoded frames |
| **MPEG program streams**: MPG, MPEG, VOB, M2P | packs and packets, bitstream | user data inside the video (in place) | text of the same length | **Native, in place** | payload SHA-256 outside the edited bytes, per-stream packet SHA-256, decoded frames |
| BMP | ExifTool | - | - | none (no metadata container) | - |

## Metadata areas

| Area | Where it is handled |
|------|---------------------|
| XMP (any namespace, structs, arrays, history) | MetaForge XMP engine for every format; span edits, byte-exact; UTF-8, UTF-16 and UTF-32 packets keep their encoding |
| EXIF incl. GPS, thumbnails (IFD1), maker-note block | Native engine: remove, typed edits (text, numbers, rationals, coordinates, comments, Windows XP tags), new tags, new EXIF / GPS directories. Existing data never moves, so maker notes stay valid. ExifTool only for values given as words (enumerations) and tags outside the built-in dictionary |
| IPTC (IIM) | Native in JPEG, PSD, TIFF / DNG: remove, edit, add, create the block (UTF-8); ExifTool for other formats and for text a legacy-encoded block cannot hold |
| ICC profile, orientation, gamma, HDR gain maps, secondary images, subtitle fonts | Kept unless explicitly selected (rendering-critical) |
| Container timestamps | MP4 / MOV, Matroska, ASF, MXF, PNG, FLV natively |
| Software / encoder identification | handler names, compressor name, vendor, XMP toolkit, Matroska apps and ENCODER tags, RIFF ISFT, ASF codec list, MXF identification, TS provider, FLV `encoder`, Ogg vendor strings, JPEG 2000 codestream comment, bitstream encoder strings in every video container |
| Camera records inside the video (AVCHD date / GPS / make) and MPEG user data | bitstream scanner: MP4 / MOV, Matroska, AVI, FLV, MXF, TS / M2TS, MPEG-PS, raw streams; closed captions are protected |
| Files inside files | JPEG secondary pictures and motion-photo videos, PSD smart objects: every field of the embedded file, verified separately |
| Telemetry / GPS tracks | MP4 / MOV track removal; the track's data is cut out of the file or wiped; also in fragmented files |
| Content Credentials (C2PA) | detected in MP4, JPEG, PNG, HEIF, JPEG 2000, JPEG XL; removable; never claimed valid after a change |
| Unknown structures | preserved verbatim; removable individually where they are self-contained |

## Never modified

Encoded picture and sound samples, codec configuration, sample tables (other than offsets after a layout
change), image dimensions and bit depth, TIFF strip / tile layout, PNG `IHDR` / `PLTE` / `IDAT` / `tRNS`, WebP
bitstreams, Matroska clusters, transport packets other than the service description, MXF essence, FLV audio /
video tags, Ogg packets.

## FFmpeg builds

MetaForge uses FFmpeg only as a separate program for inspection, stream hashing, decode checks and previews.
No built-in format needs an FFmpeg remux any more. Two builds are bundled (LGPL default, GPL optional); the choice is made in Settings and
does not change any of the capabilities above. If the selected build has no decoder for a file, the other
build is used for that check. `scripts/compare_ffmpeg.py` lists the differences between two builds.
