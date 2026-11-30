; Inno Setup script for MetaForge. Built by scripts\build.ps1 (ISCC /DAppVersion=x.y.z).
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{8B5B0C5E-6C1F-4E7B-9C55-3E6C3A0F2D41}
AppName=MetaForge
AppVersion={#AppVersion}
AppPublisher=MetaForge contributors
DefaultDirName={autopf}\MetaForge
DefaultGroupName=MetaForge
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\release
OutputBaseFilename=MetaForge-{#AppVersion}-setup-win64
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\MetaForge.exe
LicenseFile=..\LICENSE
InfoBeforeFile=..\THIRD_PARTY_NOTICES.md
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\MetaForge\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion; Excludes: "portable.flag,\data\*"

[Icons]
Name: "{group}\MetaForge"; Filename: "{app}\MetaForge.exe"
Name: "{group}\Uninstall MetaForge"; Filename: "{uninstallexe}"
Name: "{autodesktop}\MetaForge"; Filename: "{app}\MetaForge.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\MetaForge.exe"; Description: "Launch MetaForge"; Flags: nowait postinstall skipifsilent
