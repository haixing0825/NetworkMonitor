; Per-user Windows installer for the Network Monitor desktop application.
; Runtime data is deliberately not listed in [Files] or [UninstallDelete].
; This preserves config, SQLite history, and logs across upgrades/uninstalls.
;
; Two variants are compiled from this one script (spec §9):
;   ISCC NetworkMonitor.iss                    -> NetworkMonitor-Setup-<ver>.exe (uses the
;                                                 WebView2 runtime already on Windows 10/11)
;   ISCC /DBundleWebView2 NetworkMonitor.iss   -> NetworkMonitor-Setup-<ver>-offline.exe, which
;                                                 also carries the offline Evergreen WebView2
;                                                 Standalone installer for intranet PCs that
;                                                 have none (the app falls back to a browser
;                                                 --app= window if WebView2 is still missing).

#define MyAppName "网哨"
#define MyAppVersion "4.0.1"
#define MyAppPublisher "海星 (Haixing)"
#define MyAppURL "https://github.com/mhx2604696547/NetworkMonitor"
#define MyAppExeName "NetworkMonitor.exe"
#define WebView2ClientKey "Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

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
#ifdef BundleWebView2
OutputBaseFilename=NetworkMonitor-Setup-4.0.1-offline
#else
OutputBaseFilename=NetworkMonitor-Setup-4.0.1
#endif
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}
VersionInfoVersion=4.0.1.0
VersionInfoProductName={#MyAppName}
VersionInfoDescription=Network Monitor Setup
; The background daemon keeps running after its window closes: let Setup close it.
CloseApplications=yes
CloseApplicationsFilter=*.exe

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
; PyInstaller onedir output: NetworkMonitor.exe plus its _internal\ folder.
Source: "..\dist\NetworkMonitor\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#ifdef BundleWebView2
Source: "..\build\webview2\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall; Check: NeedsWebView2
#endif

[InstallDelete]
; Upgrading from <= 4.0.1 (single-file exe): its bundled files lived in a temp folder,
; so only the old exe itself sits in {app}; it is replaced by the onedir exe above.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
#ifdef BundleWebView2
Filename: "{tmp}\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"; Parameters: "/silent /install"; StatusMsg: "正在安装 Microsoft Edge WebView2 运行时…"; Flags: waituntilterminated; Check: NeedsWebView2
#endif
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
function WebView2Installed(): Boolean;
var
  Version: String;
begin
  // Machine-wide (either registry view) or per-user Evergreen runtime.
  Result :=
    (RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\{#WebView2ClientKey}', 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0')) or
    (RegQueryStringValue(HKLM, 'SOFTWARE\{#WebView2ClientKey}', 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0')) or
    (RegQueryStringValue(HKCU, 'Software\{#WebView2ClientKey}', 'pv', Version) and (Version <> '') and (Version <> '0.0.0.0'));
end;

function NeedsWebView2(): Boolean;
begin
  Result := not WebView2Installed();
end;
