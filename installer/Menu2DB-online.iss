; ============================================================================
; Menu2DB 轻量在线安装脚本（Inno Setup 6）
;
; 只安装托盘启动器、manifest.json 与说明文件；运行时（CPython + 依赖）在
; 首次启动时由启动器按 manifest.json 从 GitHub Releases 下载。
;
; 编译（由 scripts/build_windows.ps1 的在线模式调用）：
;   iscc /DVersion=0.1.0 ^
;        /DMySourceDir="C:\path\to\build\online-payload" ^
;        /DMyOutputDir="C:\path\to\dist" installer\Menu2DB-online.iss
; ============================================================================

#ifndef MyVersion
  #define MyVersion "0.1.0"
#endif
#ifndef MySourceDir
  #define MySourceDir "..\build\online-payload"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

[Setup]
AppId={{7B2A6E5C-3D4F-4E9A-9C1B-2F8A6D3E5B71}
AppName=Menu2DB
AppVersion={#MyVersion}
AppVerName=Menu2DB {#MyVersion} (Online)
AppPublisher=Menu2DB
DefaultDirName={localappdata}\Programs\Menu2DB
DefaultGroupName=Menu2DB
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64
MinVersion=10.0
OutputDir={#MyOutputDir}
OutputBaseFilename=Menu2DB-Setup-{#MyVersion}-online
UninstallDisplayIcon={app}\Menu2DB.exe
UninstallDisplayName=Menu2DB {#MyVersion}
AppMutex=Menu2DB.Launcher
CloseApplications=yes
RestartApplications=no
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
AllowNoIcons=yes
UsePreviousAppDir=yes
UsePreviousTasks=yes

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
Source: "{#MySourceDir}\Menu2DB.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#MySourceDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#MySourceDir}\manifest.json"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#MySourceDir}\README.txt"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "{#MySourceDir}\version.txt"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
Source: "{#MySourceDir}\LICENSE.txt"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{autoprograms}\Menu2DB"; Filename: "{app}\Menu2DB.exe"; WorkingDir: "{app}"; Comment: "Menu2DB 价目表 OCR 转数据库"
Name: "{autodesktop}\Menu2DB"; Filename: "{app}\Menu2DB.exe"; WorkingDir: "{app}"; Comment: "Menu2DB 价目表 OCR 转数据库"; Tasks: desktopicon

[Run]
Filename: "{app}\Menu2DB.exe"; Description: "启动 Menu2DB（首次启动会下载运行组件）"; Flags: nowait postinstall skipifsilent

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
  Answer: Integer;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\Menu2DB');
    if DirExists(DataDir) then
    begin
      Answer := MsgBox(
        '是否保留 Menu2DB 的数据？' + #13#10 + #13#10 +
        '保留（推荐）：数据库、日志、设置与 .env 会留在' + #13#10 + DataDir + #13#10 + #13#10 +
        '选择“否”将永久删除上述数据，且无法恢复。',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON1);
      if Answer = IDNO then
        DelTree(DataDir, True, True, True);
    end;
  end;
end;
