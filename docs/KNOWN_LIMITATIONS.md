# Limitations (version 1.3.0)

Every limitation is reviewed with each release and sorted into one of four groups:

1. **Unavoidable constraints** - imposed by the file format itself, by cryptography or by the readers a file
   must stay compatible with. More code would not remove them.
2. **Unfinished features** - possible, not built yet. Nothing is listed under "unavoidable" merely because it
   is hard; several items that earlier versions called "by specification" were moved here in 1.3.0.
3. **Handled by ExifTool** - works today, but through the bundled ExifTool instead of MetaForge's own code.
4. **Not tested** - implemented, but not exercised on the kind of file or machine named.

The complete list of what the 1.3.0 code audit found and what was done about each finding is in
[AUDIT.md](AUDIT.md).

## 1. Resolved in 1.3.0

| 1.2.0 limitation | Status | How |
|---|---|---|
| Removing a track does not shrink the file | Resolved | The sample data of a removed track is cut out of `mdat` and every chunk offset of the remaining tracks is renumbered (32- and 64-bit offsets). *Settings > Processing > Removed tracks: cut their data out of the file* (on by default); when it is off, or when a file's layout cannot be proven safe to cut, the data is overwritten with zeros as before. Data in `mdat` that no track references is reported and can be cut the same way. |
| Bitstream metadata only in MP4 and raw H.264 / HEVC | Resolved | One scanner for every video container: Matroska / WebM, AVI, FLV, MXF, transport streams (TS, M2TS / AVCHD), MPEG program streams, MP4 / MOV and raw streams. It lists encoder identification (x264, x265 user-data SEI), AVCHD camera records (recording date and time, camera make, whether a GPS position is stored) and MPEG-2 user data, over the whole stream, and overwrites them in place. Closed captions are recognised and protected. |
| MPEG program streams only through an FFmpeg remux | Resolved | Native engine for MPG / MPEG / VOB / M2P: packs and packets are indexed, user data inside the video is edited in place, nothing is re-multiplexed. |
| Metadata inside embedded documents is all-or-nothing | Resolved | Pictures and videos stored behind a JPEG's main image (multi-picture files, HDR gain maps, depth maps, motion photos) and documents embedded in PSD / PSB smart objects are opened with the full engine: their fields are listed, cleaned and edited one by one, each embedded item is verified like a file of its own, and the container's index is updated when an item changes size. PSD smart-object file names and descriptor texts are editable. |
| JP2 and JXL only through ExifTool | Resolved | Native box engine for JPEG 2000 (JP2, JPX, JPM, bare codestreams) and JPEG XL: XMP, EXIF and IPTC are edited, added and created natively, unknown and vendor boxes and C2PA manifests are listed and removable, the encoder comment in a JPEG 2000 codestream can be blanked in place, a bare JPEG XL codestream is wrapped in the standard container when metadata is added. The codestream is copied byte for byte. |
| CR3 and RAF only through ExifTool | Resolved for everything that fits in place | Canon CR3: the EXIF, GPS and IFD0 blocks and the XMP packet are edited where they are (the XMP packet may also grow into the padding Canon reserves; removing it leaves free space of the same size). Fujifilm RAF: the EXIF block of the embedded JPEG is edited where it is. Nothing in these files moves. |
| TIFF-based RAW: longer values need ExifTool | Resolved | Values that no longer fit are appended to the end of the file while every directory stays where it is. |
| HEIF / AVIF: boxes outside the item tables are invisible | Resolved | Vendor `uuid` boxes, C2PA manifests, extra `meta` children and sequence user data are listed and removable in place. |
| Transport streams: one single-packet service description | Resolved | Service tables spread over several packets, several sections and tables for other transport streams are read and edited; other tables in the same packets are preserved bit for bit. |
| MXF: only header and footer metadata | Resolved | Copies of the header metadata in body partitions are found and edited together. |
| AVI header chunks, multi-language QuickTime text, lossy `keys` table, PNG profile chunks, FLAC cue sheets | Resolved | See AUDIT.md (findings 21, 26, 33, 36, 39). |

Earlier releases: see section 1 of this file in the 1.2.0 and 1.1.0 tags of the git history.

## 2. Unavoidable constraints

* **Signed provenance (C2PA / Content Credentials).** Any change to a signed file invalidates its signature;
  that is the purpose of the signature. MetaForge detects manifests, warns, and can remove them. It cannot keep
  a signature valid and it does not validate signatures.
* **The content itself.** Picture, sound, visible or inaudible watermarks, sensor noise and encoder behaviour
  can identify a source. That is not metadata and is never altered. MetaForge never claims a file is anonymous.
* **Closed captions and subtitles inside the video bitstream** are content, not metadata. They are recognised
  and protected.
* **Format maxima.** A JPEG segment holds 64 KB (which bounds EXIF and IPTC in JPEG; XMP overflows into
  extended XMP automatically); WebP and classic RIFF files end at 4 GiB; classic TIFF offsets are 32-bit; a
  DVB service description section holds 1021 bytes; the QuickTime compressor name holds 31 characters and the
  vendor code 4.
* **A bare JPEG 2000 codestream (`.j2k`) has no place for metadata**, and wrapping it in a JP2 container needs
  a colour-space declaration that the codestream does not contain. Only its encoder comment can be changed.
  (A bare JPEG XL codestream is self-describing and *is* wrapped automatically.)
* **BMP has no metadata container.**
* **Reader limits respected so that the output stays playable.** FFmpeg-based players stop reading FLV
  metadata at a text value longer than 1023 bytes and store each Theora header with a 16-bit length. Such
  values are refused with an explanation rather than producing a file those players cannot read.
* **Memory.** Encoded media is always streamed, whatever its size. Metadata structures (`moov`, Matroska
  cues and tags, MPEG-PS packet index, PSD resources) and embedded documents (a smart object, a motion-photo
  video) are held in memory while they are edited, so a file whose *index* or embedded document is larger than
  the available memory cannot be edited. There is no fixed cap.

## 3. Unfinished features

These are possible and not built. They are refused or left unchanged with a message - never done half-way.

**Growth in formats that are edited strictly in place**

* MXF strings can grow only into the fill space the partition reserves. Growing further means moving the
  essence and rewriting every partition offset, the index tables and the random index pack.
* A transport-stream service description can grow only as far as the packets that carry it have room.
  Growing further means inserting packets (and keeping the stream's timing valid).
* Text inside a video bitstream (encoder string, user data) keeps its length; a longer text would need the
  sample tables of the container rewritten.
* Canon CR3: EXIF values that do not fit where they are, and new EXIF tags, are written by ExifTool (which
  rebuilds the file) instead of natively. Fujifilm RAF: the same for anything that changes the size of the
  embedded JPEG.
* TIFF-based RAW (CR2, NEF, ARW, ORF, RW2 ...): tags that need a *new directory entry* are written by
  ExifTool. The native engine deliberately does not relocate directories in proprietary RAW layouts, because
  that could not be validated against the camera makers' own software.

**Structures that are listed but not fully editable**

* Fragmented MP4: a removed track disappears from every index, but the bytes of its *fragments* are
  overwritten with zeros instead of being cut out (cutting works for sample data indexed by `moov`).
* AVCHD camera records are shown as a summary (date, camera make, GPS present) and can be blanked as a whole;
  their individual values cannot be edited.

* 3GPP location box in MP4: shown decoded and removable; its coordinates cannot be edited.
* Ogg: Skeleton and Kate streams are copied unchanged; a comment header that shares a page with media data
  is refused (it needs the following pages re-packed); parsing stops at foreign bytes between pages.
* Embedded-item recursion covers JPEG trailers and PSD smart objects. Not yet covered: cover art in MP4 /
  Matroska / FLAC, image attachments in Matroska, preview images inside RAW files, HEIF thumbnails (these are
  kept or removed as a whole), and smart objects that are *linked* external files (there is nothing embedded).
* Bitstream metadata of codecs other than H.264, HEVC and MPEG-1/2: MPEG-4 Part 2 (DivX / Xvid) user data,
  AV1 metadata OBUs, VP9, ProRes and DNxHD frame headers are not scanned.
* JPEG XL metadata boxes that are Brotli-compressed are unpacked and edited natively (the Brotli decoder is
  bundled with every release); an edited box is written back uncompressed, which every reader accepts.
  Compressed boxes of other kinds (for example Content Credentials) are listed and removable as a whole.
* JPX files that address image fragments by file offset (`ftbl`): size-changing edits are refused.
* BigTIFF: left to ExifTool.
* Native IPTC exists for JPEG, PSD, TIFF / DNG and JPEG 2000; elsewhere IPTC goes through ExifTool.

**Verification and interface**

* The independent ExifTool cross-check judges *added* tags automatically; removed and changed tags are listed
  for the user but not judged.
* Time-zone propagation skips a file silently when it has no offset tag to update.
* Values that exceed a field's range are checked explicitly in most writers; the remaining ones fail the
  operation through a caught exception (the output is discarded, the original is untouched).

## 4. Handled by ExifTool

* X3F, CRW, MRW: all metadata changes.
* EXIF values typed as words (`Rotate 180` instead of `3`) and tags outside the built-in dictionary.
* Maker-note contents.
* Tags ExifTool cannot delete are reported as failed, never as removed.

## 5. Not tested

* **A second computer and Windows 10.** The portable build is self-tested from a clean folder with a stripped
  PATH and the installer is installed, self-tested and uninstalled silently during the build, but all of this
  happened on the development machine (Windows 11).
* **Photoshop.** It was not available for testing. Real PSD files with embedded smart objects
  were processed and then imported into After Effects and Premiere Pro (identical dimensions and identical
  rendered pixels), which exercises Adobe's PSD reader but not Photoshop's editing of the smart objects.
* **Original camera files.** No CR3, RAF, CR2 / NEF / ARW, AVCHD, MXF, AVI, MKV, FLV, Ogg, JPEG 2000 or JPEG XL
  file from a real camera or third-party encoder was available for testing. These engines are tested with files generated
  by FFmpeg, Pillow and the test-suite (the CR3 and RAF fixtures are structurally valid containers around dummy
  sensor data, validated by reading them back with ExifTool). Real MP4, MOV, HEIC, AVIF, JPEG, PNG, WebP, PSD
  and WebM files were tested read-only (see TESTING.md).
* **After Effects and Premiere Pro** imported the processed files and reported the same properties as for the
  originals (After Effects also rendered identical frames). Editing sessions, exports and relinking inside
  those applications were not tested. JPEG 2000 and AVIF are not import formats of the installed versions.
* **Camera makers' RAW software** (Canon DPP, Fujifilm X RAW Studio, Nikon NX Studio ...) was not available.
* Manual click-through of every dialog. The interface is covered by an automated end-to-end test with real
  rendering.
