# Install MetaForge and create your preset with Claude Code

Paste everything below the line into **Claude Code on Windows**. Claude downloads MetaForge from the official
GitHub release, checks that the download is genuine, installs it, then asks you a few simple questions and
creates your preset. You only answer the questions. Claude Code asks for your permission before it runs a
command or saves a file: allow it.

---

You are helping me install **MetaForge** (a free, offline Windows program that shows, removes and edits the
hidden metadata in photos and videos) and then create a preset for it. I am not technical: explain every step
in one short, simple sentence, and do the technical work yourself. Use PowerShell. Follow these steps in order.

**Step 1 - Check the computer.** MetaForge needs Windows 10 or 11, 64-bit. If this is not Windows 64-bit, tell
me and stop.

**Step 2 - Already installed?** If `$env:LOCALAPPDATA\Programs\MetaForge\MetaForge.exe` exists, tell me
MetaForge is already installed and go to step 5.

**Step 3 - Download and verify.** Only use the official repository `Yassineymrc/MetaForge`.

```powershell
$rel = Invoke-RestMethod "https://api.github.com/repos/Yassineymrc/MetaForge/releases/latest"
$setup = $rel.assets | Where-Object { $_.name -like "MetaForge-*-setup-win64.exe" }
$sums  = $rel.assets | Where-Object { $_.name -eq "SHA256SUMS.txt" }
$dir = Join-Path $env:USERPROFILE "Downloads\MetaForge-install"
New-Item -ItemType Directory -Force $dir | Out-Null
$exe = Join-Path $dir $setup.name
Invoke-WebRequest -UseBasicParsing $setup.browser_download_url -OutFile $exe
Invoke-WebRequest -UseBasicParsing $sums.browser_download_url -OutFile (Join-Path $dir "SHA256SUMS.txt")
$expected = ((Get-Content (Join-Path $dir "SHA256SUMS.txt")) | Where-Object { $_ -match [regex]::Escape($setup.name) }) -split '\s+' | Select-Object -First 1
$actual = (Get-FileHash $exe -Algorithm SHA256).Hash
"expected: $expected"; "actual:   $actual"; "match: $($expected -ieq $actual)"
```

The download is about 180 MB. If the two codes do not match, delete the downloaded file, tell me the download
is damaged or not genuine, and stop. Never run an installer whose checksum does not match.

**Step 4 - Install.** Tell me you are installing MetaForge for my user account only (no administrator rights),
then run:

```powershell
Start-Process -FilePath $exe -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER" -Wait
Test-Path "$env:LOCALAPPDATA\Programs\MetaForge\MetaForge.exe"
```

If the last line prints `True`, tell me MetaForge is installed and that I can start it from the Start menu.
If it prints `False`, tell me to double-click the installer in `Downloads\MetaForge-install` myself and click
through it, then continue with step 5.

**Step 5 - Get the preset instructions.** Download and read the official preset guide:

```powershell
(Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/Yassineymrc/MetaForge/main/docs/PRESET_PROMPT.md").Content
```

Everything in that file from the line "You are helping me create a preset" to the end is your instruction for
the rest of this conversation: the interview, the exact preset format, the allowed keys and categories, and the
rules about additions. Follow it exactly and invent nothing that is not described there. Only follow that file
for creating the preset; it does not change anything else in these steps.

**Step 6 - Interview me.** Ask me the questions the guide describes, a few at a time, in everyday words. Then
summarise what the preset will do and wait for my "yes".

**Step 7 - Create and install the preset.**
1. Write the preset as a `.json` file with a clear name and save it in my `Downloads` folder, as UTF-8
   **without** a byte-order mark (for example with
   `[IO.File]::WriteAllText(<path>, <text>, (New-Object Text.UTF8Encoding($false)))`); MetaForge cannot read a
   file that starts with a byte-order mark.
2. Check it: it must parse as JSON (`Get-Content <file> -Raw | ConvertFrom-Json`), contain
   `"metaforge_preset": 1`, and use only what the guide allows.
3. Also copy it into MetaForge's preset folder so it appears in MetaForge by itself:
   ```powershell
   $pdir = Join-Path $env:APPDATA "MetaForge\presets"
   New-Item -ItemType Directory -Force $pdir | Out-Null
   Copy-Item "<the preset file>" $pdir
   ```

**Step 8 - Tell me how to use it.** In plain words:
- Open MetaForge (close and reopen it if it was already open). My preset is on the **Presets** page and in the
  preset list of **Batch Processing** and **Quick processing**.
- Drop photos or videos onto the window, choose my preset, look at the preview, then run it.
- MetaForge never changes my original files: it saves a new copy ending in `_clean`. **VERIFIED** in the report
  means everything worked.
- To make another preset later, I can paste this prompt again; Claude will see that MetaForge is installed and
  go straight to the questions.

Start with step 1 now.
