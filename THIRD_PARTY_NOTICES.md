# Third-party notices

MetaForge's own source code is MIT-licensed (see `LICENSE`). The components below are **not** part of that
grant. Each keeps its own licence. The MetaForge source repository contains none of these binaries; they are
fetched by `scripts/fetch_tools.ps1` / `pip` and only the *binary releases* bundle them.

Full licence texts shipped with a binary release are in the `licenses` folder next to `MetaForge.exe`.

## Programs executed as separate processes

MetaForge starts these unmodified programs as separate processes and exchanges data with them through
command-line arguments, files and pipes. They are not linked into MetaForge.

### ExifTool
* Author: Phil Harvey - https://exiftool.org
* Licence: "This is free software; you can redistribute it and/or modify it under the same terms as Perl
  itself" (GNU GPL v1 or later, **or** the Artistic License).
* The Windows package includes a Perl runtime (Strawberry Perl components); its licences are in
  `tools/exiftool/exiftool_files/Licenses_Strawberry_Perl.zip` and `.../LICENSE`.
* Source code: https://exiftool.org and https://github.com/exiftool/exiftool

### FFmpeg and FFprobe
* Project: https://ffmpeg.org. MetaForge starts `ffmpeg.exe` / `ffprobe.exe` as separate processes for
  inspection, hashing, decode checks and previews. Nothing from FFmpeg is linked into MetaForge.
* **Two builds are bundled since version 1.2.0.** The one to use is chosen under *Settings > External tools >
  FFmpeg build*; if the selected build has no decoder for a file, the other build is tried automatically.
  Every build folder contains `BUILD_INFO.txt` (exact version, configuration, resulting licence), `LICENSE.txt`
  and, when it was downloaded by the build script, `SOURCE.txt` (archive name, URL, SHA-256). Copies are in the
  `licenses` folder.

| Folder | Build | Licence | Role |
|--------|-------|---------|------|
| `tools/ffmpeg` | `n9.1-7-gb19b76de55-20261130`, release branch 9.1, **shared** (FFmpeg libraries as DLLs next to the executables), configured with `--enable-version3` and without `--enable-gpl` | **GNU Lesser General Public License version 3 or later** | Default engine |
| `tools/ffmpeg-gpl` | `N-122319-gf6a95c7eb7-20251231`, development branch, static, configured with `--enable-gpl --enable-version3` | **GNU General Public License version 3 or later** | Optional second engine: adds x264 / x265 / Xvid and a few rarely used decoders |

* Both come from the FFmpeg-Builds project (https://github.com/BtbN/FFmpeg-Builds, now served from
  https://github.com/FFmpeg-Builds/FFmpeg-Builds), the Windows build service
  listed on ffmpeg.org. The LGPL archive that was used is
  `ffmpeg-n9.1-7-gb19b76de55-win64-lgpl-shared-9.1.zip`, SHA-256
  `6a8af335105d39a89a4314b03d913e5e2d37a54301ba3c88e9d4a02b04fdced7`, checked against the `checksums.sha256`
  file published with the same release.
* **Corresponding source.** Every MetaForge release on GitHub carries, next to the binaries, the complete
  FFmpeg source code of both bundled builds and the scripts that built them:
  * `ffmpeg-n9.1-7-gb19b76de55-source.tar.gz` - FFmpeg git revision `b19b76de55` (tag `n9.1` + 7 commits), the
    source of the LGPL build;
  * `ffmpeg-N-122319-gf6a95c7eb7-source.tar.gz` - FFmpeg git revision `f6a95c7eb7`, the source of the GPL build;
  * `FFmpeg-Builds-scripts-20261130-80f7406fd2.tar.gz` and `FFmpeg-Builds-scripts-20251231-81189d996f.tar.gz` -
    the build scripts of the FFmpeg-Builds project as they were on the days the two builds were made. They
    contain the configuration and, for every third-party library that is compiled into the builds (in
    `scripts.d/`), the address and exact revision of its source code.

  The same sources are available from https://git.ffmpeg.org/ffmpeg.git and
  https://github.com/BtbN/FFmpeg-Builds. The third-party libraries inside the builds (for example x264 and x265
  in the GPL build) are not mirrored here; their sources are obtained from the upstream addresses and revisions
  recorded in the build scripts. **If you redistribute a MetaForge binary release you must pass on the licence
  texts and this source information (or the source archives) for the builds you include.**
* LGPL build: because it is a shared build, the FFmpeg libraries (`avcodec-*.dll`, `avformat-*.dll`, ...) can be
  replaced by your own compiled versions, as the LGPL requires.
* GPL build: it is a separate program that MetaForge merely starts; bundling it does not change the licence of
  MetaForge's own code. If you do not want to redistribute GPL software, delete the `tools/ffmpeg-gpl` folder
  (or build without it: remove `dependencies\ffmpeg-gpl` before running `build.bat`). Every MetaForge function
  works with the LGPL build alone; `scripts/compare_ffmpeg.py` prints the exact differences between two builds.
* MetaForge does not use, enable or distribute any "non-free" FFmpeg configuration; the build script refuses
  such a build.
* A different build can be selected at any time in Settings ("Custom folder ...") or with the environment
  variable `METAFORGE_FFMPEG_DIR`; its own licence then applies to that copy.

## Libraries loaded into the MetaForge process

| Component | Licence | Notes |
|-----------|---------|-------|
| Qt 6 and Qt for Python (PySide6-Essentials, shiboken6) | LGPL-3.0-only (alternatively GPL / commercial) | Dynamically linked. The one-folder layout lets you replace the Qt and PySide6 libraries in `_internal\PySide6` with your own builds. Source: https://code.qt.io and https://pypi.org/project/PySide6/ |
| lxml | BSD-3-Clause | Bundles libxml2 and libxslt (MIT) |
| Pillow | MIT-CMU (HPND) | Bundles zlib, libjpeg-turbo, libpng, libwebp, libtiff, OpenJPEG, FreeType and others under their permissive licences |
| tzdata | Apache-2.0 | IANA time zone database (public domain data) |
| Brotli (Python module and the bundled Brotli library) | MIT | Decoder for Brotli-compressed JPEG XL metadata boxes. Source: https://github.com/google/brotli |
| Python 3.11 runtime | PSF-2.0 | |

## Build-time only (not distributed as part of the application logic)

| Component | Licence |
|-----------|---------|
| PyInstaller (bootloader is embedded in `MetaForge.exe`) | GPL-2.0-or-later **with a special exception** that allows distributing bundled applications under any licence |
| Inno Setup (installer stub) | Inno Setup License (permissive) |
| pytest | MIT |

## Trademarks

Adobe, After Effects and Premiere Pro are trademarks of Adobe Inc. MainConcept is a trademark of MainConcept
GmbH. MetaForge is not affiliated with or endorsed by any of them; the names are used only to describe
metadata that those products write.
