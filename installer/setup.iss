; G-Key Lights installer (Inno Setup 6.3 or newer). Per user, no admin rights.
; Build with scripts\build-installer.cmd, which passes the defines checked below.

#if !Defined(AppVersion) || !Defined(SourceDir) || !Defined(VsixFile) || !Defined(OutputDir)
  #error Build with scripts\build-installer.cmd
#endif

#define AppName "G-Key Lights"
#define AppGuid "6F2C1B7E-93A4-4E0B-9C55-2D8B4A7F10E3"
#define DaemonExe "gkeys-daemon.exe"
#define GuiExe "gkeys-gui.exe"
; Keep in step with daemon\autostart.py and daemon\gui.py.
#define RunKey "Software\Microsoft\Windows\CurrentVersion\Run"
#define ApprovedKey "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
#define RunValue "GKeyLights"
#define EditorMutex "GKeyLightsEditor"

[Setup]
AppId={{{#AppGuid}}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
VersionInfoVersion={#AppVersion}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
AppMutex={#EditorMutex}
UninstallDisplayIcon={app}\{#DaemonExe}
SetupIconFile=..\daemon\assets\gkeys.ico
OutputDir={#OutputDir}
OutputBaseFilename=gkeys-lights-setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "autostart"; Description: "Start {#AppName} with Windows"
Name: "startmenu"; Description: "Add {#AppName} to the Start menu"
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked
Name: "vsinsiders"; Description: "Install the extension into VS Code Insiders"; GroupDescription: "VS Code:"; Check: HasInsiders
Name: "vscode"; Description: "Install the extension into VS Code"; GroupDescription: "VS Code:"; Check: HasStable

[InstallDelete]
; files an older version had and this one doesn't
Type: filesandordirs; Name: "{app}\_internal"
; 0.1's Start menu folder (editor, start and stop daemon): the icon in the taskbar does that now
Type: filesandordirs; Name: "{group}"
; shortcuts an earlier install made, now unticked
Type: files; Name: "{autoprograms}\{#AppName}.lnk"; Tasks: not startmenu
Type: files; Name: "{autodesktop}\{#AppName}.lnk"; Tasks: not desktopicon

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#VsixFile}"; DestDir: "{app}"; DestName: "gkeys-lights.vsix"; Flags: ignoreversion

[Icons]
; Opens the editor, and starts the background program (the icon in the taskbar) if it isn't running.
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#DaemonExe}"; Parameters: "--open-editor"; WorkingDir: "{app}"; Comment: "G-key editor"; Tasks: startmenu
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#DaemonExe}"; Parameters: "--open-editor"; WorkingDir: "{app}"; Comment: "G-key editor"; Tasks: desktopicon

[Run]
; The daemon owns the setting, so the checkbox here and the one in the editor agree.
Filename: "{app}\{#DaemonExe}"; Parameters: "--autostart on"; Flags: runhidden; Tasks: autostart
Filename: "{app}\{#DaemonExe}"; Parameters: "--autostart off"; Flags: runhidden; Tasks: not autostart
Filename: "{code:InsidersCli}"; Parameters: "--install-extension ""{app}\gkeys-lights.vsix"" --force"; StatusMsg: "Installing the VS Code Insiders extension..."; Flags: runhidden; Tasks: vsinsiders
Filename: "{code:StableCli}"; Parameters: "--install-extension ""{app}\gkeys-lights.vsix"" --force"; StatusMsg: "Installing the VS Code extension..."; Flags: runhidden; Tasks: vscode
Filename: "{app}\{#DaemonExe}"; Parameters: "--replace"; Description: "Start {#AppName} now (its icon appears in the taskbar)"; Flags: nowait postinstall skipifsilent
Filename: "{app}\{#GuiExe}"; Description: "Open the G-key editor"; Flags: nowait postinstall skipifsilent unchecked

[Code]
var
  TasksPreset: Boolean;

{ ---- VS Code ---- }

function FindCli(const Folder, Cli: String): String;
begin
  Result := ExpandConstant('{localappdata}\Programs\') + Folder + '\bin\' + Cli;
  if not FileExists(Result) then
    Result := ExpandConstant('{commonpf}\') + Folder + '\bin\' + Cli;
  if not FileExists(Result) then
    Result := '';
end;

function InsidersCli(Param: String): String;
begin
  Result := FindCli('Microsoft VS Code Insiders', 'code-insiders.cmd');
end;

function StableCli(Param: String): String;
begin
  Result := FindCli('Microsoft VS Code', 'code.cmd');
end;

function HasInsiders: Boolean;
begin
  Result := InsidersCli('') <> '';
end;

function HasStable: Boolean;
begin
  Result := StableCli('') <> '';
end;

{ ---- Start with Windows ---- }

function IsUpgrade: Boolean;
begin
  Result := RegKeyExists(HKCU,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\{' + '{#AppGuid}' + '}_is1');
end;

function AutostartIsOn: Boolean;
var
  Command: String;
  State: AnsiString;
begin
  Result := RegQueryStringValue(HKCU, '{#RunKey}', '{#RunValue}', Command);
  { an odd first byte means "disabled" in Task Manager }
  if Result and RegQueryBinaryValue(HKCU, '{#ApprovedKey}', '{#RunValue}', State) then
    if Length(State) > 0 then
      Result := (Ord(State[1]) mod 2) = 0;
end;

{ On an update, start from what is set now (it may have been changed in the
  editor), not from what was ticked last time. /TASKS= and /MERGETASKS= win. }
procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID <> wpSelectTasks) or TasksPreset then
    exit;
  TasksPreset := True;
  if IsUpgrade and (ExpandConstant('{param:TASKS|*}') = '*')
    and (ExpandConstant('{param:MERGETASKS|*}') = '*') then
  begin
    if AutostartIsOn then
      WizardSelectTasks('autostart')
    else
      WizardSelectTasks('!autostart');
  end;
end;

{ ---- the running daemon ---- }

procedure StopInstalledDaemon;
var
  Exe: String;
  Code: Integer;
begin
  Exe := ExpandConstant('{app}\{#DaemonExe}');
  if not FileExists(Exe) then
    exit;
  Exec(Exe, '--stop', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Sleep(1000);
  { in case it didn't answer; does nothing if it has exited }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM {#DaemonExe}', '', SW_HIDE,
    ewWaitUntilTerminated, Code);
  Sleep(500);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopInstalledDaemon;
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Command: String;
begin
  if CurUninstallStep <> usUninstall then
    exit;
  StopInstalledDaemon;
  { leave an entry that starts some other copy, such as one run from source }
  if RegQueryStringValue(HKCU, '{#RunKey}', '{#RunValue}', Command)
    and (Pos(Lowercase(ExpandConstant('{app}\')), Lowercase(Command)) > 0) then
  begin
    RegDeleteValue(HKCU, '{#RunKey}', '{#RunValue}');
    RegDeleteValue(HKCU, '{#ApprovedKey}', '{#RunValue}');
  end;
end;
