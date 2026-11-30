# MetaForge user guide

## 1. Opening files

* Drag images, videos or whole folders onto the window, or use **Add Files** / **Add Folder** on the Dashboard.
* The Dashboard lists the open files with their type, size, number of metadata fields and privacy findings,
  shows a preview and offers **Quick processing** with any preset (always with a preview of the changes first).
* On the **Batch Processing** page, dropped files go straight into the batch queue.

Original files are opened read-only. Results are written to a *new* file (default: same folder, `_clean` suffix).

## 2. Deep Inspector (read-only)

| Tab | Shows |
|-----|-------|
| Simplified view | Every field with its value and category; search and filter by type, category, sensitivity |
| Forensic view | Container hierarchy (MP4 boxes, JPEG segments, PNG / WebP chunks) with byte offset and size, plus every field with its container location, offset, size and namespace |
| Raw XMP | The complete embedded XMP packet(s), exactly as stored |
| ExifTool view | Independent second opinion: ExifTool's own tag list for the same file |
| Privacy audit | Usernames, paths, e-mail addresses, GPS, serial numbers, identifiers, history, thumbnails ... each with the exact field responsible and whether the finding is *confirmed* or *heuristic* |
| Technical | Stream / image parameters, warnings, Content Credentials notes |

Hover over a field to see its full value, container location and notes. **Export inspection (JSON)** saves everything.

## 3. Deep Clean

Loads the *Full Deep Clean* plan for the current file. The table shows precisely what will be removed
(struck through, action "Remove"). Two switches make timestamps and software/encoder/handler identification
optional. You can still change individual rows before pressing **Run Deep Clean**.

Never removed by Deep Clean: structural fields (grey, "Protected") and rendering-critical data such as ICC
profiles, EXIF orientation, PNG gamma and the JPEG APP14 colour transform.

## 4. Selective Clean

Every field has an **Action**: double-click it (or use the context menu, `Del` = remove, `K` = keep).

* **Keep all**, **Remove all removable**, **Invert selection** act on the rows currently visible, so combine
  them with the search box and the type / category / sensitivity / action filters.
* Right-click → *Category* removes or keeps an entire category.
* Removing one XMP property never deletes the rest of the packet: the packet is edited in place.
* Selecting a rendering-critical field asks for confirmation and explains the consequence.
* **Apply preset** previews a preset's proposed changes and loads them into the table (nothing is written yet).
* **Save selection as preset** turns your hand-made selection into a reusable preset.

## 5. Metadata Editor

* Double-click **New value** to edit a field; the action becomes "Edit". `Ctrl+Z` / `Ctrl+Y` undo and redo.
* **Add field** offers the fields the current format supports (XMP properties, EXIF/IPTC tags, iTunes-style
  items for MP4, PNG text chunks) plus custom XMP properties and ExifTool tags.
* **Raw XMP editor** edits the packet as XML; it is validated before it is accepted.
* **Import metadata from file** copies matching editable values from another file as pending edits.
* **Export configuration** saves the pending changes as a shareable JSON preset.

### Dates, times and timezones

Select one date field and open **Date / timezone tool**. It keeps four different things apart:

| Operation | What changes |
|-----------|--------------|
| Convert display timezone | Only how the same moment is written (e.g. `10:22+01:00` → `04:22-05:00`) |
| Change the timezone, keep the clock digits | The actual moment changes; the digits stay |
| Shift the timestamp | The actual moment changes by the duration you enter |
| Explicit timezone fields | Separate fields such as EXIF `OffsetTimeOriginal`; the tool shows the correct offset for the chosen IANA zone and date, including daylight saving time |

Descriptive location fields (city, region, country, location text) and GPS coordinates are separate fields
again; editing one never touches the others. MP4/MOV container times are stored in UTC and have no timezone.

Select several date fields to apply the same operation to all of them. "Also write the matching explicit timezone
field" sets EXIF `OffsetTime`, `OffsetTimeOriginal` or `OffsetTimeDigitized` to the offset of the chosen zone at
that date (creating the field if it does not exist).

### Advanced fields

Two kinds of fields are never selected by presets or "Remove all" and ask for confirmation when you select them:

* **Rendering-critical** - ICC profiles, orientation, gamma, HDR gain maps, secondary images, subtitle fonts.
  Removing them can change how the media looks.
* **Bitstream-level** (marked "advanced") - encoder information stored inside the encoded video itself (for
  example the x264 settings string). It is overwritten in place with spaces or same-length text. The encoded bytes
  change, the decoded picture does not; MetaForge proves that by decoding both files and comparing every frame.

### Tracks

Non audio / video tracks appear in the *Tracks* group. Telemetry tracks written by action cameras, drones and
phones (which can contain GPS positions) are removed by Deep Clean and Location Cleanup; subtitle, caption and
timecode tracks are kept unless you select them. A removed track's data is **cut out of the file**, so the
file gets smaller and nothing of the track remains; every position of the remaining tracks is renumbered. With
*Settings > Processing > Removed tracks: cut their data out of the file* switched off, the data is overwritten
with zeros instead and the file keeps its size. If a file's layout does not allow a safe cut (data shared
between tracks, positions that cannot be determined), the report says so and the bytes stay where they are.
Track removal also works in fragmented files (streaming / DASH style MP4): the track disappears from every
fragment and from the seek tables; the bytes of its fragments are overwritten with zeros.

Some files contain data inside the media area that no track uses (left over by editing software). It is shown
as *Unreferenced media data* and can be cut out the same way; it is only touched when you select it.

### Metadata inside the video (Bitstream group)

Encoders and cameras write information into the encoded video itself, where container tools do not reach:

* the encoder's name, version and settings (x264, x265),
* in AVCHD camcorder files (MTS / M2TS and files converted from them): the recording date and time, the camera
  make and whether a GPS position is stored,
* free "user data" of MPEG-1/2 video, used by DVD authoring and broadcast tools.

MetaForge searches the whole video of MP4 / MOV, Matroska / WebM, AVI, FLV, MXF, transport streams, MPEG
program streams (MPG, VOB) and raw streams and lists what it finds in the **Bitstream** group. These fields are
never part of a preset: select them yourself. Removing overwrites the bytes in place (text with spaces, camera
records with a neutral filler); editing accepts text of at most the original length. The file size does not
change, and the verification decodes the video before and after and compares the pictures. Closed captions are
shown as protected - they are content, not metadata.

### Files inside files (embedded pictures, videos and smart objects)

* A JPEG can carry further files behind its main picture: a second view, an HDR gain map, a depth map or - in
  "motion photos" - a short video.
* A Photoshop document stores the original file of every embedded smart object.

Each of these carries metadata of its own (camera, GPS, author, software, project paths). MetaForge opens
them with the same engine as stand-alone files: their fields appear as *Secondary picture 1 > ...*,
*Embedded video 1 > ...*, *Smart object 1 > ...* and can be inspected, removed and edited like any other field. Presets include them.
Each embedded file is verified separately (its picture or video data must be bit-identical) before it is put
back, and the container's own index is updated when an embedded file changes size. Pictures that a viewer
needs to display the main image correctly (gain maps, depth maps) are kept; only their metadata is cleaned.
The file name of a smart object and texts in its descriptor (they may contain a path) can be edited too.

### EXIF and IPTC values

EXIF and IPTC tags are edited by MetaForge itself; existing data in the file is never moved. Type values the
way you read them:

| Field | Examples |
|-------|----------|
| GPS latitude / longitude | `52.52`, `-13.405`, or `52 deg 31' 12.00" N`. The hemisphere tag is set for you. |
| GPS altitude | `35.5` (metres; negative = below sea level) |
| Exposure time, f-number, focal length | `1/250`, `2.8`, `50` |
| Dates | `2024:01:02 03:04:05` (EXIF), `2024:01:02` and `10:11:12+01:00` (IPTC) |
| Keywords (IPTC) | `one, two, three` - one entry per keyword |
| Numbered choices such as Orientation | the number (`6`) is written natively; a word (`Rotate 90 CW`) is passed to ExifTool |

**Add field** offers the common EXIF, GPS and IPTC tags; when the file has no EXIF or IPTC block yet, one is
created with only your tags and the mandatory version markers (shown as orange notes in the report).

### Matroska chapters and attachments

In *Add field* choose **Chapter** and change the name to `Chapter:HH:MM:SS.mmm`; the value is the chapter title.
Choose **Attachment**, set the name to `Attachment:<file name>` and enter the path of the file as the value.
Editing an existing attachment and entering a path replaces its content. Chapters can be removed one by one.

### JPEG 2000, JPEG XL and camera RAW

JPEG 2000 (JP2, JPX, J2K) and JPEG XL files are edited natively: XMP, EXIF and (JPEG 2000) IPTC can be removed,
edited and added; vendor boxes, XML boxes and Content Credentials are listed as blocks. The encoder note inside
a JPEG 2000 codestream appears in the Bitstream group. A JPEG XL file that consists of a bare codestream gets
the standard container around it when you add metadata - the picture data itself is not touched.

Canon CR3 and Fujifilm RAF files are changed strictly where the data is: removing tags and editing values that
fit never moves a byte of the file. Other TIFF-based RAW formats may additionally receive longer values, which
are appended to the end of the file. Whatever does not fit these rules (new tags in a RAW file, for example)
is written by ExifTool, and the report says so.

### FLV and Ogg

FLV `onMetaData` values and Ogg comments (Vorbis, Opus, Theora, FLAC, Speex) are listed per stream and can be
removed, edited and added like any other field. To add a comment to a particular Ogg stream use the name
`Stream2:TITLE` instead of `Comment:TITLE`.

## 6. Batch Processing

1. Add files or folders (optionally including subfolders). Unsupported files are skipped and counted.
2. Choose a preset. **Preview on selected** shows what it would do to one file.
3. Right-click files to give them a different preset (per-file override) or open one on the Selective Clean page.
4. **Start**. You can **Pause**, **Resume**, **Cancel** and **Retry failed**. A failed file never stops the batch.
5. Double-click a row for its verification report, or **Export report** (HTML / JSON / CSV / TXT) for all files.

The number of parallel workers is adjustable. Large videos are streamed, never loaded into memory.

## 7. Presets

Presets are ordered rules. Each rule has a *match* (category, field-name wildcard, type/group, value regular
expression, sensitivity) and an *action* (remove / keep / edit). Every matching rule is applied in order; the
last one wins. Protected and rendering-critical fields are skipped unless a rule sets `"force": true`.

Built-in presets: Full Deep Clean, Original Preservation, After Effects Privacy, Premiere Pro Privacy,
Anonymous Image, Location Cleanup, Custom. Built-ins are read-only - **Duplicate** one to customise it.
Presets can be created, renamed, duplicated, deleted, imported, exported (JSON) and set as default.
See `examples/example_preset.json`.

## 8. Reading the verification report

After every operation the output is inspected again from scratch.

| Colour | Meaning |
|--------|---------|
| Green | Preserved and verified |
| Red | Removed and verified (or a failed operation) |
| Blue | Edited / added and verified |
| Orange | Warning: partial support, value stored in a different format, or a field the writer introduced |
| Grey | Protected / structural |

Overall status: **VERIFIED** (everything requested happened and nothing else changed), **PARTIALLY VERIFIED**
(the file is usable but something needs your attention - listed in the report), **FAILED** (the output was
discarded and the original left untouched).

The media line distinguishes *byte-identical encoded streams*, *identical decoded media*, *container-only
changes*, *unverified preservation* and *media changed*. A changed file hash alone never counts as a quality loss.

The second view, **Independent ExifTool cross-check**, lists every tag ExifTool sees differently before and after.

## 9. Output settings

Save alongside the original or into another directory (optionally recreating the folder structure), filename
suffix and prefix, optional overwrite of originals (asks every time; backup kept by default, and the result
window can restore the original from it), optional copying of filesystem timestamps or setting them to a date of
your choice. Name collisions get ` (2)`, ` (3)` ... - existing files are never replaced silently.

## 10. External tools: choosing the FFmpeg build

*Settings > External tools > FFmpeg build* lists every FFmpeg found: the two bundled builds and any on your
computer. Each entry shows version, licence and folder.

* **Automatic** uses the bundled LGPL build.
* The **GPL build** adds encoders such as x264 / x265 and a handful of rare decoders. MetaForge itself does not
  need them: all cleaning, editing and verification work with either build.
* **Custom folder ...** accepts any folder that contains `ffmpeg.exe` and `ffprobe.exe`.

The line below the list tells you whether the selected build has everything MetaForge uses. If a file needs a
decoder the selected build does not have, MetaForge runs that one check with the other build. The choice is
stored in your settings; the environment variable `METAFORGE_FFMPEG_DIR` overrides it.

## 11. Privacy

MetaForge contains no networking code. History is stored locally (`Processing History` → **Clear all
history**) and records outcomes only, never metadata values. In portable mode all user data is in the `data`
folder next to the program.
