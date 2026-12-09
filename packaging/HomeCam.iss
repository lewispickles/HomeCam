; Inno Setup script for the HomeCam installer. Built by build_installer.bat.
#define AppName "HomeCam"
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{6F1C2B9E-4D7A-4E1B-9C3A-8B2D51E0C7A4}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=HomeCam
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
; installs just for you (no admin prompt); choose "all users" in the dialog if wanted
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=HomeCam-Setup-{#AppVersion}
SetupIconFile=HomeCam.ico
UninstallDisplayIcon={app}\HomeCam.exe
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
RestartApplications=no
MinVersion=10.0

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "startup"; Description: "Start HomeCam when I sign in to Windows (in the tray)"; GroupDescription: "Start-up:"; Flags: unchecked

[Files]
Source: "..\build\dist\HomeCam\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\HomeCam.exe"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\HomeCam.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "HomeCam"; ValueData: """{app}\HomeCam.exe"" --minimised"; Tasks: startup; Flags: uninsdeletevalue

[Run]
Filename: "{app}\HomeCam.exe"; Description: "Open HomeCam now"; Flags: nowait postinstall skipifsilent
; in-app updates install silently: reopen HomeCam afterwards
Filename: "{app}\HomeCam.exe"; Flags: nowait; Check: WizardSilent

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  { HomeCam's own "Start with Windows" setting uses the same entry: remove it too.
    Settings, saved clips and Credential Manager entries are left in place. }
  if CurUninstallStep = usPostUninstall then
    RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'HomeCam');
end;
