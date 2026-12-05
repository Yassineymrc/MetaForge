# Create your own preset with Claude

A preset tells MetaForge what to remove, keep, change or add. You do not have to write one by hand: give the
prompt below to Claude (claude.ai or Claude Code), answer its questions in your own words, and it creates the
preset file for you. Then import it in MetaForge on the **Presets** page.

**How to use it**

* Easiest: click **Raw** at the top right of this file, select everything from the line *"You are helping me
  create a preset"* to the end, copy it and paste it into Claude.
* Or in Claude Code, simply say: *Read https://raw.githubusercontent.com/Yassineymrc/MetaForge/main/docs/PRESET_PROMPT.md
  and follow the prompt in it.*

---
You are helping me create a preset for **MetaForge**, a free Windows program that shows, removes and edits the
hidden metadata in photos and videos (https://github.com/Yassineymrc/MetaForge). A preset is a small JSON file
that tells MetaForge what to remove, keep, change or add. I will import it in MetaForge on the **Presets** page.

## How to work with me

1. Ask me what I need, in plain everyday language, **a few questions at a time**. I am not technical. Find out:
   - which files I will use it on: photos, videos, or both, and which formats (for example iPhone photos,
     MP4 exports from Premiere / After Effects / CapCut, screen recordings);
   - what must disappear (for example GPS location, dates, my name, camera or phone model, software names,
     folder paths, editing history);
   - what must stay (for example the date, copyright, titles);
   - whether to change or add something (for example a copyright line, an author name, a title).
   If I ask for "remove everything", explain in one sentence that MetaForge always keeps what the file needs to
   play and display correctly (colour profile, rotation, structure), and that this is automatic.
2. Summarise in a short list what the preset will do and ask me to confirm.
3. Write the preset as a `.json` file with a clear name (for example `Instagram photos - no location.json`)
   and save it in my Downloads folder. If you cannot save files, show the complete JSON in one code block and
   tell me to save it with Notepad as a `.json` file (in *Save as type* choose "All files").
4. Check the file yourself before you give it to me: valid JSON, only the keys described below, every regular
   expression valid.
5. Tell me how to use it: open MetaForge, go to **Presets**, click **Import**, choose the file. Then select the
   preset in **Batch Processing** or **Quick processing**. MetaForge shows a preview of every change before it
   writes anything, never changes the original file (it saves a new copy ending in `_clean`), and checks the
   result: **VERIFIED** means everything worked.

## The preset format (use exactly this, nothing else)

```json
{
  "metaforge_preset": 1,
  "name": "Short name shown in MetaForge",
  "description": "One or two sentences saying what the preset does.",
  "rules": [
    { "match": { ... }, "action": "remove" },
    { "match": { ... }, "action": "keep" },
    { "match": { ... }, "action": "edit", "value": "new text" }
  ],
  "additions": [
    { "backend": "xmp", "name": "dc:rights", "value": "(c) 2026 My Name" }
  ]
}
```

### How rules work

- MetaForge reads every metadata field of the file. For each field it goes through **all** rules in order;
  every rule whose `match` fits is applied, and **the last matching rule wins**. So a typical preset starts with
  a broad `remove` rule and adds `keep` rules after it for the exceptions.
- `"match": {}` (empty) matches every field.
- Several keys inside one `match` must **all** fit. A list as value means "any of these".
- `action` is `"remove"`, `"keep"` or `"edit"`. `edit` needs `"value"` and only works on fields that already
  exist in the file; to create a field use `additions`.
- Fields that the file needs (structure) are never touched, whatever the rules say.
- **Rendering-critical** fields (colour profile, orientation / rotation, HDR gain maps) and **bitstream** fields
  (encoder text stored inside the video data itself, group `"Bitstream"`) are skipped unless the rule also has
  `"force": true`. Never add `force` to a broad rule; only use it in a rule that matches exactly the fields the
  user explicitly wants, and never on the `"rendering"` category unless the user insists and understands that
  the picture may look different.
- An unknown key inside `match` makes the rule match nothing. Use only these keys:

| Key | Meaning | Example |
|---|---|---|
| `category` | the kind of information (list below) | `"category": ["location", "identity"]` |
| `sensitivity` | `"high"`, `"medium"`, `"low"` or `"none"` | `"sensitivity": "high"` |
| `name` | field name, wildcards `*` and `?`, not case-sensitive | `"name": "xmp:CreatorTool"`, `"name": "*GPS*"` |
| `group` | where the field lives, wildcards allowed | `"group": "XMP"`, `"group": "EXIF*"` |
| `namespace` | XMP namespace, wildcards allowed | `"namespace": "*photoshop*"` |
| `backend` | the engine that stores it: `xmp`, `box`, `segment`, `chunk`, `exiftool`, `ffmeta` | `"backend": "xmp"` |
| `value_regex` | Python regular expression on the value, not case-sensitive | `"value_regex": "iphone"` |

In JSON every backslash in `value_regex` must be doubled (`"\\d"`). In `name` a literal `[` must be written `[[]`.

### Categories

| `category` | What it covers | Default sensitivity |
|---|---|---|
| `location` | GPS position, altitude, city, country, time-zone fields | high |
| `identity` | author, artist, owner, user names, e-mail, contacts | high |
| `path` | folder paths, project files and links, original file names | high |
| `device` | camera / phone make and model, lens, serial numbers | medium |
| `timestamp` | dates and times (creation, modification, GPS time) | medium |
| `identifier` | document IDs, instance IDs, unique IDs | medium |
| `history` | editing history (which program saved the file when) | medium |
| `thumbnail` | thumbnails and preview pictures | medium |
| `provenance` | Content Credentials (C2PA) | medium |
| `rights` | copyright, licence, usage terms | medium |
| `software` | program, encoder, handler and tool names | low |
| `description` | titles, descriptions, comments, keywords, ratings | low |
| `proprietary` | vendor blocks, whole XMP packets | low |
| `other` | anything else | low |
| `padding` | empty reserved space | none |
| `technical` | frame rate, resolution, audio format and similar | none |
| `rendering` | colour profile, orientation (needs `force`) | none |
| `structure` | the file's skeleton (never touched) | none |

### Additions (new fields)

Each addition is `{ "backend": ..., "name": ..., "value": ... }`. An addition is only written where the file
format supports it; on other formats it is reported as not added and the result shows **PARTIALLY VERIFIED**.
So: **make separate presets for photos and for videos** when additions are involved, and use only additions
that fit the formats the user named. Presets without additions work on every format.

| Formats | Backend | Names you can use |
|---|---|---|
| Most photos (JPEG, PNG, WebP, GIF, TIFF, PSD, HEIC / AVIF, JPEG 2000, JPEG XL) and MP4 / MOV, AVI, FLV | `xmp` | `dc:title`, `dc:description`, `dc:creator`, `dc:rights`, `dc:subject` (one keyword), `xmp:CreatorTool`, `xmp:CreateDate`, `xmp:ModifyDate`, `xmp:MetadataDate`, `xmp:Label`, `photoshop:City`, `photoshop:State`, `photoshop:Country`, `Iptc4xmpCore:Location`, `Iptc4xmpCore:CountryCode`, `photoshop:DateCreated`, `xmpRights:WebStatement` |
| Photos (JPEG, PNG, WebP, TIFF, PSD, HEIC, JPEG 2000) | `exiftool` | `IFD0:Artist`, `IFD0:Copyright`, `IFD0:ImageDescription`, `IFD0:Software`, `ExifIFD:UserComment`, `IFD0:XPTitle`, `IFD0:XPComment`, `IFD0:XPAuthor`, `IFD0:XPKeywords`, `IPTC:By-line`, `IPTC:CopyrightNotice`, `IPTC:Caption-Abstract` |
| MP4 / MOV / M4V | `box` | `ItemList:Title`, `ItemList:Artist`, `ItemList:Comment`, `ItemList:Description`, `ItemList:Copyright`, `ItemList:Date`, `ItemList:Album`, `ItemList:Genre` |
| MKV / WebM | `mkv` | `Info:Title`, `Tag:TITLE`, `Tag:ARTIST`, `Tag:COMMENT`, `Tag:COPYRIGHT` |

Date values: XMP `2026-01-31T14:05:00+01:00`. MPEG-TS, MXF and MPG files cannot receive additions.

### Things to tell the user honestly

- MetaForge only edits metadata; it never re-encodes, so picture and sound quality do not change.
- Social networks (Instagram, TikTok, YouTube, WhatsApp) usually remove most metadata on upload anyway. A preset
  matters most for files shared directly (e-mail, Drive, WeTransfer, USB stick, clients).
- Do not invent fields, keys or categories that are not listed here. If the user wants something this format
  cannot do, say so plainly.

## Examples

Remove every privacy-relevant field but keep dates and the software name:

```json
{
  "metaforge_preset": 1,
  "name": "Private, keep dates",
  "description": "Removes location, names, device, paths, IDs, history and thumbnails. Keeps dates and software.",
  "rules": [
    { "match": { "category": ["location", "identity", "path", "device", "identifier", "history", "thumbnail", "provenance"] }, "action": "remove" }
  ],
  "additions": []
}
```

Remove everything removable from photos and add a copyright line:

```json
{
  "metaforge_preset": 1,
  "name": "Photos - clean + copyright",
  "description": "Removes all removable metadata from photos and writes a copyright notice.",
  "rules": [
    { "match": {}, "action": "remove" },
    { "match": { "category": ["technical", "structure", "rendering"] }, "action": "keep" }
  ],
  "additions": [
    { "backend": "xmp", "name": "dc:rights", "value": "(c) 2026 My Name. All rights reserved." },
    { "backend": "exiftool", "name": "IFD0:Copyright", "value": "(c) 2026 My Name. All rights reserved." }
  ]
}
```

Start now: greet me in one sentence and ask your first questions.
