; Per-user Windows installer for the Network Monitor desktop application.
; Runtime data is deliberately not listed in [Files] or [UninstallDelete].
; This preserves config, SQLite history, and logs across upgrades/uninstalls.

#define MyAppName "网哨"
#define MyAppVersion "3.1.0"
#define MyAppPublisher "海星 (Haixing)"
#define MyAppURL "https://github.com/mhx2604696547/NetworkMonitor"
#define MyAppExeName "NetworkMonitor.exe"

[Setup]
AppId={{F0B52C4F-EB6C-4A1D-A4E4-1D1F367EC971}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
SetupIconFile=..\assets\app_icon.ico
DefaultDirName={localappdata}\NetworkMonitor
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\release
OutputBaseFilename=NetworkMonitor-Setup-3.1.0
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}
VersionInfoVersion=3.1.0.0
VersionInfoProductName={#MyAppName}
VersionInfoDescription=Network Monitor Setup

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\NetworkMonitor.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent
