<#
.SYNOPSIS
  One-click production build: executable, portable folder + ZIP, installer, source archive, checksums.
#>
param(
    [switch]$SkipTests,
    [switch]$SkipInstaller,
    [switch]$SkipInstallTest
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { throw 'Virtual environment not found. Run setup.bat first.' }

$version = (& $py -c "import app; print(app.__version__)").Trim()
Write-Host "== MetaForge $version ==" -ForegroundColor Cyan

Write-Host '-- external tools'
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'fetch_tools.ps1')
if ($LASTEXITCODE -ne 0) { throw 'External tools are missing (see messages above).' }

if (-not $SkipTests) {
    Write-Host '-- tests'
    & $py -m pytest -q --no-header -p no:cacheprovider
    if ($LASTEXITCODE -ne 0) { throw 'Tests failed; build aborted.' }
}

Write-Host '-- icon'
& $py (Join-Path $PSScriptRoot 'make_icon.py')
if ($LASTEXITCODE -ne 0) { throw 'Icon generation failed.' }

Write-Host '-- PyInstaller'
foreach ($d in @('build', 'dist')) { if (Test-Path $d) { Remove-Item $d -Recurse -Force } }
& $py -m PyInstaller --noconfirm --log-level WARN MetaForge.spec
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }
$app = Join-Path $root 'dist\MetaForge'

Write-Host '-- bundling tools, licences and documentation'
$tools = Join-Path $app 'tools'
New-Item -ItemType Directory -Force $tools | Out-Null
Copy-Item (Join-Path $root 'dependencies\exiftool') (Join-Path $tools 'exiftool') -Recurse -Force
# installer leftovers of a copied ExifTool installation (uninstaller and its log with local paths) are never shipped
Get-ChildItem (Join-Path $tools 'exiftool') -Recurse -File -Filter 'unins*' | Remove-Item -Force
# every FFmpeg build that was collected is bundled: 'ffmpeg' (LGPL, default) and 'ffmpeg-gpl' (optional second engine)
$ffBuilds = @(Get-ChildItem (Join-Path $root 'dependencies') -Directory | Where-Object { $_.Name -like 'ffmpeg*' -and (Test-Path (Join-Path $_.FullName 'ffmpeg.exe')) })
if (-not $ffBuilds.Count) { throw 'No FFmpeg build found in dependencies.' }
foreach ($b in $ffBuilds) {
    Copy-Item $b.FullName (Join-Path $tools $b.Name) -Recurse -Force
    Write-Host ("   bundled {0}: {1}" -f $b.Name, ((Get-Content (Join-Path $b.FullName 'BUILD_INFO.txt') -ErrorAction SilentlyContinue | Select-Object -Skip 1 -First 1)))
}
$lic = Join-Path $app 'licenses'
New-Item -ItemType Directory -Force $lic | Out-Null
Copy-Item (Join-Path $root 'LICENSE') (Join-Path $lic 'MetaForge-LICENSE.txt') -Force
Copy-Item (Join-Path $root 'THIRD_PARTY_NOTICES.md') $lic -Force
Get-ChildItem (Join-Path $root '.venv\Lib\site-packages') -Directory -Filter '*.dist-info' |
    Where-Object { $_.Name -match '^(pyside6|shiboken6|lxml|pillow|tzdata|brotli)' } | ForEach-Object {
        $name = $_.Name -replace '\.dist-info$', ''
        Get-ChildItem $_.FullName -Recurse -File | Where-Object { $_.Name -match '^(LICEN|COPYING|NOTICE)' -or $_.Directory.Name -eq 'licenses' } |
            ForEach-Object { Copy-Item $_.FullName (Join-Path $lic ("$name-" + $_.Name)) -Force }
    }
foreach ($b in $ffBuilds) {
    $suffix = if ($b.Name -eq 'ffmpeg') { '' } else { '-' + ($b.Name -replace '^ffmpeg-', '') }
    foreach ($f in 'LICENSE.txt', 'BUILD_INFO.txt', 'SOURCE.txt') {
        $p = Join-Path $b.FullName $f
        if (Test-Path $p) { Copy-Item $p (Join-Path $lic ("FFmpeg$suffix-" + $f)) -Force }
    }
}
Copy-Item (Join-Path $root 'docs') (Join-Path $app 'docs') -Recurse -Force
Copy-Item (Join-Path $root 'README.md') $app -Force
Copy-Item (Join-Path $root 'examples') (Join-Path $app 'examples') -Recurse -Force

Write-Host '-- self-test of the packaged executable'
$st = Join-Path $root 'build\selftest.json'
$env:METAFORGE_DATA = Join-Path $root 'build\selftest_data'
$p = Start-Process -FilePath (Join-Path $app 'MetaForge.exe') -ArgumentList @('--selftest', "`"$st`"") -Wait -PassThru
Remove-Item Env:METAFORGE_DATA
if ($p.ExitCode -ne 0) { if (Test-Path $st) { Get-Content $st }; throw "Packaged self-test failed (exit code $($p.ExitCode))." }
Write-Host '   self-test passed'

$rel = Join-Path $root 'release'
if (Test-Path $rel) { Remove-Item $rel -Recurse -Force }
New-Item -ItemType Directory -Force $rel | Out-Null

function Invoke-SelfTest([string]$exe, [string]$json, [string]$label) {
    # Runs the packaged self-test with a stripped PATH and no Python variables, so that nothing from the
    # development environment (Python, FFmpeg, ExifTool on PATH) can be picked up by accident.
    $saved = @{ PATH = $env:PATH; PYTHONPATH = $env:PYTHONPATH; PYTHONHOME = $env:PYTHONHOME; DATA = $env:METAFORGE_DATA; TOOLS = $env:METAFORGE_TOOLS }
    try {
        $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
        $env:PYTHONPATH = $null; $env:PYTHONHOME = $null; $env:METAFORGE_TOOLS = $null
        $env:METAFORGE_DATA = Join-Path (Split-Path $json) ("data_" + $label)
        if (Test-Path $json) { Remove-Item $json -Force }
        $p = Start-Process -FilePath $exe -ArgumentList @('--selftest', "`"$json`"") -WorkingDirectory $env:TEMP -Wait -PassThru
    }
    finally {
        $env:PATH = $saved.PATH; $env:PYTHONPATH = $saved.PYTHONPATH; $env:PYTHONHOME = $saved.PYTHONHOME
        $env:METAFORGE_DATA = $saved.DATA; $env:METAFORGE_TOOLS = $saved.TOOLS
    }
    if ($p.ExitCode -ne 0 -or -not (Test-Path $json)) {
        if (Test-Path $json) { Get-Content $json }
        throw "Self-test '$label' failed (exit code $($p.ExitCode))."
    }
    $r = Get-Content $json -Raw | ConvertFrom-Json
    $outside = @($r.tools.PSObject.Properties | Where-Object { $_.Value -and -not $_.Value.StartsWith((Split-Path $exe)) })
    if ($outside.Count) { throw "Self-test '$label' used tools outside the application folder: $($outside.Value -join ', ')" }
    $bad = @($r.ffmpeg_builds | Where-Object { -not $_.ok -or -not $_.folder.StartsWith((Split-Path $exe)) })
    if ($bad.Count -or @($r.ffmpeg_builds).Count -ne $ffBuilds.Count) { throw "Self-test '$label': the bundled FFmpeg builds are not all usable: $($r.ffmpeg_builds | ConvertTo-Json -Compress)" }
    Write-Host ("   self-test '{0}' passed: {1} files verified with bundled tools only; FFmpeg builds: {2}" -f $label, @($r.cases).Count,
                (@($r.ffmpeg_builds | ForEach-Object { $_.licence }) -join ' + '))
}

Write-Host '-- portable release'
$portName = "MetaForge-$version-portable-win64"
$port = Join-Path $rel $portName
Copy-Item $app $port -Recurse -Force
Set-Content (Join-Path $port 'portable.flag') -Encoding ascii -Value 'Portable mode: user data is stored in the "data" folder next to MetaForge.exe.'
Invoke-SelfTest (Join-Path $port 'MetaForge.exe') (Join-Path $root 'build\selftest_portable.json') 'portable, clean environment'
Get-ChildItem (Join-Path $root 'build') -Directory -Filter 'data_*' | Remove-Item -Recurse -Force
if (Test-Path (Join-Path $port 'data')) { Remove-Item (Join-Path $port 'data') -Recurse -Force }
& $py (Join-Path $PSScriptRoot 'make_zip.py') $port (Join-Path $rel "$portName.zip")
if ($LASTEXITCODE -ne 0) { throw 'Creating the portable ZIP failed.' }

if (-not $SkipInstaller) {
    $iscc = @((Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1),
              "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
              "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
    if ($iscc) {
        Write-Host '-- installer (Inno Setup)'
        & $iscc /Qp "/DAppVersion=$version" (Join-Path $root 'installer\MetaForge.iss')
        if ($LASTEXITCODE -ne 0) { throw 'Inno Setup failed.' }
        if (-not $SkipInstallTest) {
            Write-Host '-- installer test: silent install, self-test, silent uninstall'
            $setup = Join-Path $rel "MetaForge-$version-setup-win64.exe"
            $target = Join-Path $root 'build\install_test'
            if (Test-Path $target) { Remove-Item $target -Recurse -Force }
            $p = Start-Process -FilePath $setup -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CURRENTUSER', '/NOICONS', "/DIR=`"$target`"") -Wait -PassThru
            if ($p.ExitCode -ne 0 -or -not (Test-Path (Join-Path $target 'MetaForge.exe'))) { throw "Silent installation failed (exit code $($p.ExitCode))." }
            try {
                Invoke-SelfTest (Join-Path $target 'MetaForge.exe') (Join-Path $root 'build\selftest_installed.json') 'installed copy'
            }
            finally {
                $unins = Get-ChildItem $target -Filter 'unins*.exe' | Select-Object -First 1
                if ($unins) { Start-Process -FilePath $unins.FullName -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART') -Wait | Out-Null }
                Start-Sleep -Seconds 2
                if (Test-Path $target) { Remove-Item $target -Recurse -Force -ErrorAction SilentlyContinue }
            }
            Write-Host '   installer test passed (installed, verified, uninstalled)'
        }
    }
    else { Write-Warning 'Inno Setup 6 not found: installer skipped (https://jrsoftware.org/isinfo.php).' }
}

Write-Host '-- source archive'
if (Test-Path (Join-Path $root '.git')) {
    & git archive --format=zip -o (Join-Path $rel "MetaForge-$version-source.zip") HEAD
}

Write-Host '-- build manifest'
# plain strings only: objects returned by native commands carry extra properties that bloat the JSON
$manifest = [ordered]@{
    application = "MetaForge $version"
    built       = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    python      = [string](& $py --version)
    packages    = @(& $py -m pip freeze | ForEach-Object { [string]$_ })
    tools       = @(Get-ChildItem (Join-Path $app 'tools') -File -Recurse | Where-Object { $_.Name -in 'exiftool.exe', 'ffmpeg.exe', 'ffprobe.exe' -or ($_.Extension -eq '.dll' -and $_.Directory.Name -like 'ffmpeg*') } | ForEach-Object {
        [ordered]@{ file = [string]$_.FullName.Substring($app.Length + 1); bytes = [long]$_.Length; sha256 = [string](Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower() } })
    ffmpeg      = @($ffBuilds | ForEach-Object {
        $info = @(Get-Content (Join-Path $_.FullName 'BUILD_INFO.txt') -ErrorAction SilentlyContinue | Select-Object -First 3 | ForEach-Object { [string]$_ })
        $source = @(Get-Content (Join-Path $_.FullName 'SOURCE.txt') -ErrorAction SilentlyContinue | ForEach-Object { [string]$_ })
        [ordered]@{ folder = "tools\$($_.Name)"; default = ($_.Name -eq 'ffmpeg'); info = $info; source = $source } })
    exiftool    = [string](& (Join-Path $app 'tools\exiftool\exiftool.exe') -ver)
    verification = @('automated test-suite', 'packaged self-test', 'portable self-test in a clean environment', 'silent install + self-test + uninstall')
}
$manifest | ConvertTo-Json -Depth 4 | Set-Content (Join-Path $rel 'BUILD_MANIFEST.json') -Encoding utf8

Write-Host '-- checksums'
Get-ChildItem $rel -File | Where-Object { $_.Name -ne 'SHA256SUMS.txt' } | ForEach-Object {
    '{0}  {1}' -f (Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower(), $_.Name
} | Set-Content (Join-Path $rel 'SHA256SUMS.txt') -Encoding ascii
Get-ChildItem $rel | Select-Object Name, @{n = 'MB'; e = { if ($_.PSIsContainer) { '' } else { [math]::Round($_.Length / 1MB, 1) } } } | Format-Table -AutoSize
Write-Host "Build complete: $rel" -ForegroundColor Green
