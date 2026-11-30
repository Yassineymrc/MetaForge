<#
.SYNOPSIS
  Collects the external tools MetaForge needs (ExifTool, FFmpeg, FFprobe) into .\dependencies.

.DESCRIPTION
  Layout that is produced:

      dependencies\exiftool\          ExifTool
      dependencies\ffmpeg\            FFmpeg, LGPL build (the default engine)
      dependencies\ffmpeg-gpl\        FFmpeg, GPL build (optional second engine: more decoders and encoders)

  Both FFmpeg builds are bundled when both are present; the user chooses one in Settings and MetaForge
  falls back to the other one automatically when a decoder is missing.

  1. Tools that are already in .\dependencies are kept (use -Force to refresh them).
  2. Tools installed on this computer (found on PATH) are copied. An FFmpeg found on PATH goes to the
     folder that matches its licence.
  3. Otherwise, and only when -Download is given, they are downloaded from their official distribution
     points and their SHA-256 is checked against the checksum list published with the release.
     Nothing is ever downloaded silently.

  The tools are NOT part of the MetaForge source repository and keep their own licences
  (see THIRD_PARTY_NOTICES.md).

.PARAMETER Download         Allow downloads for tools that are missing.
.PARAMETER Gpl              Also fetch the GPL build of FFmpeg (downloaded only together with -Download).
.PARAMETER Force            Replace tools that are already present.
.PARAMETER IgnoreInstalled  Do not copy tools from PATH (always download).
.PARAMETER Destination      Target folder (default: .\dependencies).
#>
param(
    [switch]$Download,
    [switch]$Gpl,
    [switch]$Force,
    [switch]$IgnoreInstalled,
    [string]$Destination
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$deps = if ($Destination) { $Destination } else { Join-Path $root 'dependencies' }
$etDir = Join-Path $deps 'exiftool'
$ffDir = Join-Path $deps 'ffmpeg'
$gplDir = Join-Path $deps 'ffmpeg-gpl'
New-Item -ItemType Directory -Force $deps | Out-Null
$ffmpegRepo = 'BtbN/FFmpeg-Builds'      # the build service referenced by ffmpeg.org for Windows

function Get-ToolPath([string]$name) {
    if ($IgnoreInstalled) { return $null }
    $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    return $null
}

function Get-FfmpegLicence([string]$exe) {
    $conf = (& $exe -hide_banner -buildconf) -join ' '
    if ($conf -match '--enable-nonfree') { return 'NON-FREE (not redistributable)' }
    if ($conf -match '--enable-gpl') { if ($conf -match '--enable-version3') { return 'GPL-3.0-or-later' } else { return 'GPL-2.0-or-later' } }
    if ($conf -match '--enable-version3') { return 'LGPL-3.0-or-later' }
    return 'LGPL-2.1-or-later'
}

function Test-Ffmpeg([string]$dir) {
    return (Test-Path (Join-Path $dir 'ffmpeg.exe')) -and (Test-Path (Join-Path $dir 'ffprobe.exe'))
}

function Copy-FfmpegFrom([string]$exe, [string]$probe, [string]$dir) {
    New-Item -ItemType Directory -Force $dir | Out-Null
    Copy-Item $exe (Join-Path $dir 'ffmpeg.exe') -Force
    Copy-Item $probe (Join-Path $dir 'ffprobe.exe') -Force
    # shared builds keep their DLLs next to the executables
    Get-ChildItem (Split-Path $exe) -Filter '*.dll' -ErrorAction SilentlyContinue | Copy-Item -Destination $dir -Force
    foreach ($lic in @((Join-Path (Split-Path $exe) 'LICENSE.txt'), (Join-Path (Split-Path (Split-Path $exe)) 'LICENSE.txt'))) {
        if (Test-Path $lic) { Copy-Item $lic (Join-Path $dir 'LICENSE.txt') -Force; break }
    }
}

function Get-FfmpegBuild([string]$variant, [string]$dir) {
    # $variant: 'lgpl-shared' or 'gpl'. The newest release-branch build is taken from the latest release.
    $release = Invoke-RestMethod -UseBasicParsing "https://api.github.com/repos/$ffmpegRepo/releases/latest" -Headers @{ 'User-Agent' = 'MetaForge-build' }
    $pattern = "^ffmpeg-n[\d.]+-.*win64-$variant-[\d.]+\.zip$"
    $asset = $release.assets | Where-Object { $_.name -match $pattern } | Sort-Object { [version](($_.name -replace '^.*-([\d.]+)\.zip$', '$1')) } -Descending | Select-Object -First 1
    if (-not $asset) { throw "No '$variant' Windows build was found in the latest release of $ffmpegRepo." }
    $sums = $release.assets | Where-Object { $_.name -eq 'checksums.sha256' } | Select-Object -First 1
    $zip = Join-Path $env:TEMP $asset.name
    Write-Host "FFmpeg ($variant): downloading $($asset.browser_download_url)"
    Invoke-WebRequest -UseBasicParsing $asset.browser_download_url -OutFile $zip
    $hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
    Write-Host "  SHA256 $hash"
    if ($sums) {
        $list = (Invoke-WebRequest -UseBasicParsing $sums.browser_download_url).Content
        if ($list -is [byte[]]) { $list = [Text.Encoding]::ASCII.GetString($list) }
        $line = ($list -split "`n") | Where-Object { $_ -match [regex]::Escape($asset.name) } | Select-Object -First 1
        if (-not $line -or ($line.Trim() -split '\s+')[0].ToLower() -ne $hash) {
            Remove-Item $zip -Force
            throw "Checksum mismatch for $($asset.name): the download was discarded."
        }
        Write-Host '  checksum matches the list published with the release'
    }
    else { Write-Warning 'The release publishes no checksum list; the hash above could not be compared.' }
    $tmp = Join-Path $env:TEMP ("mf-" + [IO.Path]::GetFileNameWithoutExtension($asset.name))
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
    Expand-Archive $zip $tmp -Force
    $inner = Get-ChildItem $tmp -Directory | Select-Object -First 1
    if (Test-Path $dir) { Remove-Item $dir -Recurse -Force }
    New-Item -ItemType Directory -Force $dir | Out-Null
    Copy-Item (Join-Path $inner.FullName 'bin\ffmpeg.exe') $dir -Force
    Copy-Item (Join-Path $inner.FullName 'bin\ffprobe.exe') $dir -Force
    Get-ChildItem (Join-Path $inner.FullName 'bin') -Filter '*.dll' | Copy-Item -Destination $dir -Force
    Copy-Item (Join-Path $inner.FullName 'LICENSE.txt') $dir -Force
    Set-Content (Join-Path $dir 'SOURCE.txt') -Encoding utf8 -Value @(
        "Archive: $($asset.name)", "Downloaded from: $($asset.browser_download_url)", "SHA-256 of the archive: $hash",
        "Release: $($release.tag_name)")
    Remove-Item $tmp -Recurse -Force
    Remove-Item $zip -Force
}

# ---------------------------------------------------------------- ExifTool
$etExe = Join-Path $etDir 'exiftool.exe'
if ($Force -or -not (Test-Path $etExe)) {
    $src = Get-ToolPath 'exiftool'
    if ($src) {
        Write-Host "ExifTool: copying from $src"
        New-Item -ItemType Directory -Force $etDir | Out-Null
        Copy-Item $src $etExe -Force
        $files = Join-Path (Split-Path $src) 'exiftool_files'
        if (Test-Path $files) {
            Copy-Item $files (Join-Path $etDir 'exiftool_files') -Recurse -Force
            # an installed copy carries its uninstaller and the uninstaller's log (which records local paths):
            # neither belongs in a redistributable folder
            Get-ChildItem (Join-Path $etDir 'exiftool_files') -Filter 'unins*' -File | Remove-Item -Force
        }
    }
    elseif ($Download) {
        $ver = (Invoke-WebRequest -UseBasicParsing 'https://exiftool.org/ver.txt').Content.Trim()
        $name = "exiftool-${ver}_64.zip"
        # exiftool.org publishes the version and the checksums; the Windows package itself is hosted on SourceForge
        $url = "https://sourceforge.net/projects/exiftool/files/$name/download"
        $zip = Join-Path $env:TEMP $name
        Write-Host "ExifTool: downloading $url"
        Invoke-WebRequest -UseBasicParsing $url -OutFile $zip -UserAgent 'Wget/1.21'
        $hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
        Write-Host "  SHA256 $hash"
        try {
            $list = (Invoke-WebRequest -UseBasicParsing 'https://exiftool.org/checksums.txt').Content
            $line = ($list -split "`n") | Where-Object { $_ -match 'SHA2-256' -and $_ -match [regex]::Escape($name) } | Select-Object -First 1
            if (-not $line -or ($line -notmatch $hash)) { Remove-Item $zip -Force; throw "Checksum mismatch for ${name}: the download was discarded." }
            Write-Host '  checksum matches exiftool.org/checksums.txt'
        }
        catch [System.Net.WebException] { Remove-Item $zip -Force -ErrorAction SilentlyContinue; throw 'The ExifTool checksum list could not be read, so the download was not used.' }
        $tmp = Join-Path $env:TEMP "mf-exiftool-$ver"
        if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
        Expand-Archive $zip $tmp -Force
        $inner = Get-ChildItem $tmp -Directory | Select-Object -First 1
        New-Item -ItemType Directory -Force $etDir | Out-Null
        Copy-Item (Join-Path $inner.FullName '*') $etDir -Recurse -Force
        Get-ChildItem $etDir -Filter 'exiftool*.exe' | Where-Object { $_.Name -ne 'exiftool.exe' } | Select-Object -First 1 |
            ForEach-Object { Move-Item $_.FullName $etExe -Force }
        Remove-Item $tmp -Recurse -Force
        Remove-Item $zip -Force
    }
    else {
        Write-Warning 'ExifTool was not found. Install it (https://exiftool.org) or re-run with -Download.'
    }
}

# ------------------------------------------------------------------ FFmpeg
$needLgpl = $Force -or -not (Test-Ffmpeg $ffDir)
$needGpl = ($Force -and $Gpl) -or ($Gpl -and -not (Test-Ffmpeg $gplDir))
$src = Get-ToolPath 'ffmpeg'
$probe = Get-ToolPath 'ffprobe'
if ($src -and $probe -and ($needLgpl -or $needGpl)) {
    $licence = Get-FfmpegLicence $src
    if ($licence -like 'NON-FREE*') {
        Write-Warning "The FFmpeg on PATH ($src) is a non-free build and is not copied."
    }
    elseif ($licence -like 'GPL*') {
        if ($needGpl -or -not (Test-Ffmpeg $gplDir)) {
            Write-Host "FFmpeg ($licence): copying from $src to ffmpeg-gpl"
            Copy-FfmpegFrom $src $probe $gplDir
            $needGpl = $false
        }
    }
    elseif ($needLgpl) {
        Write-Host "FFmpeg ($licence): copying from $src to ffmpeg"
        Copy-FfmpegFrom $src $probe $ffDir
        $needLgpl = $false
    }
}
if ($needLgpl) {
    if ($Download) { Get-FfmpegBuild 'lgpl-shared' $ffDir }
    elseif (-not (Test-Ffmpeg $gplDir)) { Write-Warning 'FFmpeg/FFprobe were not found. Install FFmpeg (https://ffmpeg.org) or re-run with -Download.' }
    else { Write-Host 'FFmpeg: only the GPL build is present (re-run with -Download to add the LGPL build).' }
}
if ($needGpl) {
    if ($Download) { Get-FfmpegBuild 'gpl' $gplDir }
    else { Write-Warning 'The GPL build of FFmpeg was requested but is not installed; re-run with -Download -Gpl.' }
}

# ------------------------------------------------------------------ summary
$ok = Test-Path $etExe
if ($ok) { Write-Host "  OK       $etExe" } else { Write-Host "  MISSING  $etExe" }
$builds = @(Get-ChildItem $deps -Directory | Where-Object { $_.Name -like 'ffmpeg*' -and (Test-Ffmpeg $_.FullName) })
if (-not $builds.Count) { Write-Host "  MISSING  $(Join-Path $ffDir 'ffmpeg.exe')"; $ok = $false }
foreach ($b in $builds) {
    $exe = Join-Path $b.FullName 'ffmpeg.exe'
    $banner = [string](& $exe -hide_banner -version | Select-Object -First 1)
    $conf = (& $exe -hide_banner -buildconf) -join ' '
    $lic = Get-FfmpegLicence $exe
    $shared = if ($conf -match '--enable-shared') { 'shared libraries (DLLs next to the executables)' } else { 'static' }
    Set-Content (Join-Path $b.FullName 'BUILD_INFO.txt') -Encoding utf8 -Value @($banner, "Licence of this build: $lic", "Linking: $shared", "Configuration: $conf")
    Write-Host ("  OK       {0}  [{1}, {2}]" -f $exe, $lic, $banner.Replace('ffmpeg version ', '').Split(' ')[0])
    if ($lic -like 'NON-FREE*') { Write-Warning "$($b.Name) is a non-free build and must not be redistributed."; $ok = $false }
}
if (-not $ok) { exit 1 }
