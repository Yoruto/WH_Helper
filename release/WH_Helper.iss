; Inno Setup script for WH_Helper Windows x64 Installer
; Bundles release simulation credentials (..\.local\wh6_credentials_release.json) by default.

#ifndef MyAppVersion
  #define MyAppVersion "0.7.10"
#endif

#ifndef MySourceDir
  #define MySourceDir "..\dist\WH_Helper_v0.7.10"
#endif

#ifndef MyOutputBaseFilename
  #define MyOutputBaseFilename "WH_Helper_v0.7.10_Setup"
#endif

#ifndef MyCredentialsFile
  #define MyCredentialsFile "..\.local\wh6_credentials_release.json"
#endif

[Setup]
AppId={{8C7F9B2A-4D3E-4A91-9E12-WHHELPER0100}
AppName=WH_Helper
AppVersion={#MyAppVersion}
AppVerName=WH_Helper v{#MyAppVersion}
AppPublisher=WH_Helper
DefaultDirName={localappdata}\Programs\WH_Helper
DefaultGroupName=WH_Helper
AllowNoIcons=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename={#MyOutputBaseFilename}
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
UninstallDisplayIcon={app}\WH_Helper.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Dirs]
Name: "{app}\.local"

[Files]
Source: "{#MySourceDir}\WH_Helper.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#MySourceDir}\README.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#MySourceDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#MySourceDir}\config\*"; DestDir: "{app}\config"; Flags: ignoreversion recursesubdirs createallsubdirs onlyifdoesntexist
#ifdef MyCredentialsFile
Source: "{#MyCredentialsFile}"; DestDir: "{app}\.local"; DestName: "wh6_credentials.json"; Flags: ignoreversion onlyifdoesntexist
#endif

[Icons]
Name: "{autoprograms}\WH_Helper"; Filename: "{app}\WH_Helper.exe"; WorkingDir: "{app}"
Name: "{autoprograms}\Uninstall WH_Helper"; Filename: "{uninstallexe}"
Name: "{autodesktop}\WH_Helper"; Filename: "{app}\WH_Helper.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\WH_Helper.exe"; Parameters: "--init-config"; Flags: runhidden waituntilterminated
Filename: "{app}\WH_Helper.exe"; Description: "{cm:LaunchProgram,WH_Helper}"; Flags: nowait postinstall skipifsilent
