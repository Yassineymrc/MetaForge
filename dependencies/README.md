# dependencies/

External programs used by MetaForge are placed here by `scripts/fetch_tools.ps1`
(run automatically by `setup.bat` and `build.bat`):

```
dependencies/
  exiftool/      exiftool.exe (+ exiftool_files/)
  ffmpeg/        FFmpeg LGPL build - the default engine (ffmpeg.exe, ffprobe.exe, DLLs)
  ffmpeg-gpl/    FFmpeg GPL build - optional second engine with more encoders / decoders
```

Every FFmpeg folder gets a `BUILD_INFO.txt` (version, configuration, licence) and, when it was downloaded,
a `SOURCE.txt` (archive, URL, SHA-256). Every `ffmpeg*` folder found here is bundled into the release as
`tools/<same name>` and can be selected in Settings.

```
scripts\fetch_tools.ps1                  keep what is here, copy missing tools from PATH
scripts\fetch_tools.ps1 -Download        download missing tools (ExifTool, FFmpeg LGPL), checksums verified
scripts\fetch_tools.ps1 -Download -Gpl   also download the GPL build of FFmpeg
```

The binaries are **not** committed to the repository and are **not** MIT-licensed.
See `THIRD_PARTY_NOTICES.md`.
