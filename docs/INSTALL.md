# Installing MetaForge

MetaForge runs on **Windows 10 and Windows 11 (64-bit)**. Everything it needs is inside the download: you do not
have to install Python, FFmpeg, ExifTool or anything else, and it never needs an internet connection.

Get the files from the [latest release](https://github.com/Yassineymrc/MetaForge/releases/latest).

## Option 1: the installer

1. Download `MetaForge-<version>-setup-win64.exe`.
2. Double-click it and follow the steps. It installs for your user account only, so no administrator password is
   needed.
3. Start MetaForge from the Start menu.

To remove it again: *Windows Settings > Apps > Installed apps > MetaForge > Uninstall*. Your settings and
presets are kept in `%APPDATA%\MetaForge`; delete that folder too if you want nothing left behind.

## Option 2: the portable version

1. Download `MetaForge-<version>-portable-win64.zip`.
2. Unzip it wherever you like - your Documents folder, another drive, a USB stick.
3. Open the folder and double-click `MetaForge.exe`.

Nothing is written outside that folder. Settings, presets and history live in the `data` folder next to the
program, so you can copy the whole folder to another computer and continue there. To remove it, delete the folder.

## "Windows protected your PC"

The first time you start a freshly downloaded copy, Windows SmartScreen may show a blue window saying it
prevented an unrecognised app from starting. This appears for every program that is not signed with a paid
certificate. Click **More info**, then **Run anyway**.

If you want to be sure the download is the genuine, undamaged file, compare its fingerprint with the one
published on the release page:

1. Download `SHA256SUMS.txt` from the same release.
2. Open PowerShell in your Downloads folder and run

   ```powershell
   Get-FileHash .\MetaForge-1.3.0-setup-win64.exe -Algorithm SHA256
   ```

3. The long code that appears must be the same as the one next to the file's name in `SHA256SUMS.txt`
   (capital and small letters do not matter).

## What is inside the download

| Part | Purpose |
|---|---|
| `MetaForge.exe` and `_internal` | the application with its own Python runtime, Qt, Pillow, lxml and Brotli |
| `tools\exiftool` | ExifTool, used for reading tag names and as a second, independent check |
| `tools\ffmpeg` | FFmpeg (LGPL build) - the default engine for inspection, stream comparison and decode checks |
| `tools\ffmpeg-gpl` | FFmpeg (GPL build) - an optional second engine with additional decoders; choose it under *Settings > External tools* |
| `licenses` | the licence texts of every bundled component |
| `docs` | this documentation |

If you do not want the GPL build of FFmpeg, you can simply delete the `tools\ffmpeg-gpl` folder; every function
keeps working with the default build.

## Building from source

See the "For developers" section of the [README](../README.md) and the "Building" chapter of the
[technical documentation](TECHNICAL.md).
