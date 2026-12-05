<p align="center">
  <img src="assets/icon.png" width="128" height="128" alt="MetaForge logo">
</p>

<h1 align="center">MetaForge</h1>

<p align="center">
  <b>See, clean and edit the hidden information inside your photos and videos - offline, on your own PC.</b><br>
  Free and open source for Windows 10 and 11.
</p>

<p align="center">
  <a href="https://github.com/Yassineymrc/MetaForge/releases/latest"><b>Download the latest release</b></a>
  &nbsp;·&nbsp; <a href="docs/USER_GUIDE.md">User guide</a>
  &nbsp;·&nbsp; <a href="docs/INSTALL.md">Installation</a>
  &nbsp;·&nbsp; <a href="CHANGELOG.md">Changelog</a>
</p>

![MetaForge dashboard](docs/screenshots/dashboard.png)

## What is MetaForge?

Every photo and video carries invisible extra information, called *metadata*: where and when it was taken,
which camera or phone was used, which program edited it, sometimes your user name, the folder of your project
or the name of a client. When you share the file, you share all of that too.

MetaForge shows you everything that is stored in a file, lets you remove or change exactly what you want,
and then **proves** that the result is what you asked for - without touching the picture or the sound.

* **Private.** It works completely offline. No account, no internet connection, no telemetry, no update checks.
* **Safe.** Your original file is never changed. MetaForge writes a new file next to it and checks that new file
  before it is kept.
* **Lossless.** Pictures, video and audio are never re-encoded. MetaForge compares them before and after, bit for
  bit.
* **Honest.** Every run ends with a verification report: what was removed, what was kept, and what could not be
  removed.

## Download and install

1. Open the **[latest release](https://github.com/Yassineymrc/MetaForge/releases/latest)**.
2. Download one of these two files:
   * **`MetaForge-1.3.0-setup-win64.exe`** - the installer. Double-click it and follow the steps. No
     administrator rights are needed.
   * **`MetaForge-1.3.0-portable-win64.zip`** - the portable version. Unzip it anywhere (also on a USB stick)
     and double-click `MetaForge.exe`. Nothing is installed.
3. Start MetaForge.

Everything the program needs is included. You do **not** have to install Python, FFmpeg, ExifTool or anything
else.

> **Windows may show a blue "Windows protected your PC" window** the first time, because MetaForge is a free
> program without a paid code-signing certificate. Click **More info**, then **Run anyway**. You can check the
> download against `SHA256SUMS.txt` from the release page first - see [docs/INSTALL.md](docs/INSTALL.md).

Requirements: Windows 10 or 11, 64-bit. About 700 MB of free disk space.

## How to use it

1. **Drop** your photos and videos onto the window (or click *Add Files*).
2. **Look** at what is inside: the *Inspect* page lists every metadata field, and the *Privacy audit* points out
   what can identify you - locations, names, device serial numbers, folder paths.
3. **Choose** what to do:
   * *Deep Clean* removes everything that can safely be removed.
   * *Selective Clean* lets you tick exactly the fields that should go.
   * *Metadata Editor* changes values: dates and time zones, author, title, GPS position and more.
   * *Batch Processing* does the same for hundreds of files at once.
4. **Check** the verification report. The cleaned copy is saved next to the original with `_clean` in its name.

| Inspect everything | Decide what goes |
|---|---|
| ![Deep Inspector](docs/screenshots/inspector.png) | ![Deep Clean](docs/screenshots/deep-clean.png) |

**Every result is verified:**

![Verification report](docs/screenshots/verification.png)

The full manual is in the [user guide](docs/USER_GUIDE.md).

### Create your own preset with Claude

Need a preset of your own, for example "remove my location and phone model but keep the date"? Give
[this prompt](docs/PRESET_PROMPT.md) to Claude, answer its questions in everyday words, and it writes the preset
file for you. In MetaForge open **Presets**, click **Import** and choose the file.

Using **Claude Code on Windows**? Paste [this one prompt](docs/CLAUDE_SETUP_PROMPT.md) instead: Claude downloads
MetaForge from this release page, checks the download, installs it, asks you what your preset should do and
puts the finished preset straight into MetaForge.

## Main features

* **Deep Inspector** - a read-only view of every field, the internal structure of the file, the raw XMP text
  and a privacy audit.
* **Presets** - ready-made cleaning profiles (*Full Deep Clean*, *Location Cleanup*, *After Effects Privacy*
  and more), and your own.
* **Keeps what must stay** - colour profiles, image orientation, HDR information, subtitles and everything
  else a file needs to look and play the same.
* **Finds what other tools miss** - metadata inside the video stream itself (encoder names, camcorder
  date and GPS records), files hidden inside other files (the second picture of a phone "motion photo", the
  documents embedded in Photoshop smart objects), Content Credentials (C2PA) and unknown vendor data.
* **Date and time-zone tool**, raw XMP editor, undo and redo.
* **Batch processing** with pause, resume, cancel and retry.
* **Never adds its own signature** to your files.

A typical use: a video exported from Adobe After Effects keeps the information that it was made with
After Effects, but loses the private project path with your Windows user name. That is the built-in
*After Effects Privacy* preset.

## Supported formats

Files are recognised by their content, not by their name.

| | Formats |
|---|---|
| **Video** | MP4, MOV, M4V, 3GP, M4A (also streaming-style fragmented files), MKV, WebM, AVI, WMV / ASF, MPEG-TS, MTS / M2TS (AVCHD), MXF, MPG / VOB, FLV, OGV, raw H.264 / HEVC / MPEG-2 streams |
| **Photos and images** | JPEG (including multi-picture and motion photos), PNG, WebP, GIF, HEIC / HEIF, AVIF, TIFF, PSD / PSB, JPEG 2000, JPEG XL |
| **Camera RAW** | DNG, CR2, CR3, NEF, ARW, ORF, RW2, RAF, PEF, SRW and other RAW formats |
| **Audio in Ogg** | OGG, OGA, Opus, Speex, FLAC-in-Ogg |

Not every format allows the same operations. The exact abilities are listed in the
[capability matrix](docs/CAPABILITY_MATRIX.md), and what cannot be done (and why) in
[known limitations](docs/KNOWN_LIMITATIONS.md).

## Privacy and offline operation

* MetaForge contains **no network code**. It cannot send your files or anything about them anywhere. An
  automated test in this repository checks that.
* Settings, presets and the processing history are stored on your computer only (in the portable version:
  in the `data` folder next to the program).
* Removing metadata does **not** make a file anonymous. The picture and the sound themselves, visible
  watermarks and file names can still identify a source. MetaForge reports exactly what it removed and never
  claims a file is "anonymous".

## For developers

```
git clone https://github.com/Yassineymrc/MetaForge.git
cd MetaForge
setup.bat      :: creates .venv, installs the pinned packages, collects ExifTool and FFmpeg
run.bat        :: starts the application from source
test.bat       :: runs the automated test-suite
build.bat      :: builds the executable, portable ZIP, installer and checksums into release\
```

Python 3.11 (64-bit) is required for building from source. The repository contains only MetaForge's own code;
the external programs are downloaded by `scripts/fetch_tools.ps1` with checksum verification.

* [Technical documentation](docs/TECHNICAL.md) - architecture, processing engines, verification, security
* [Capability matrix](docs/CAPABILITY_MATRIX.md)
* [Known limitations](docs/KNOWN_LIMITATIONS.md)
* [Testing and test results](docs/TESTING.md) and the [code audit](docs/AUDIT.md)
* [Changelog](CHANGELOG.md)

## Licence

MetaForge's own code is free software under the **[MIT licence](LICENSE)**.

The downloadable releases also contain separate third-party programs and libraries that keep their **own**
licences: ExifTool (Perl licence: GPL or Artistic), two builds of FFmpeg (LGPL v3 and GPL v3), Qt / PySide6
(LGPL v3), Pillow, lxml, Brotli and others. They are started or loaded unmodified; none of them is covered by
the MIT licence. The details, and where to get their source code, are in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The exact FFmpeg source code for both bundled builds is
attached to every release.

Adobe, After Effects, Premiere Pro and Photoshop are trademarks of Adobe Inc. MetaForge is not affiliated with
or endorsed by Adobe or any other company whose file formats it reads.
