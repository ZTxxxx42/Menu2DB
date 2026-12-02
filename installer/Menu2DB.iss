; ============================================================================
; Menu2DB Windows 安装脚本（Inno Setup 6）
;
; 编译（由 scripts/build_windows.ps1 调用，也可手动）：
;   iscc /DVersion=0.1.0 ^
;        /DMySourceDir="C:\path\to\build\payload" ^
;        /DMyOutputDir="C:\path\to\dist" installer\Menu2DB.iss
;
; 安装布局：
;   {localappdata}\Programs\Menu2DB\Menu2DB.exe
;   {localappdata}\Programs\Menu2DB\runtime-cpu\python\
;   {localappdata}\Programs\Menu2DB\runtime-gpu\python\   （可选组件）
; 用户数据：
;   {localappdata}\Menu2DB\  .env / data / logs           （卸载默认保留）
; ============================================================================

#ifndef Version
  #define Version "0.1.0"
#endif
#ifndef MySourceDir
  #define MySourceDir "..\build\payload"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

[Setup]
; 固定的 AppId：升级覆盖安装时保持一致，勿随意修改。
AppId={{7B2A6E5C-3D4F-4E9A-9C1B-2F8A6D3E5B71}
AppName=Menu2DB
AppVersion={#Version}
AppVerName=Menu2DB {#Version}
AppPublisher=Menu2DB
DefaultDirName={localappdata}\Programs\Menu2DB
DefaultGroupName=Menu2DB
DisableProgramGroupPage=yes
; 当前用户安装，无需管理员权限。
PrivilegesRequired=lowest
; 程序只支持 64 位 Windows（内置 x64 CPython 与 Paddle 运行库）。
ArchitecturesAllowed=x64
MinVersion=10.0
OutputDir={#MyOutputDir}
OutputBaseFilename=Menu2DB-Setup-{#Version}
UninstallDisplayIcon={app}\Menu2DB.exe
UninstallDisplayName=Menu2DB {#Version}
; 启动器持有该 mutex：安装/卸载前提示关闭正在运行的 Menu2DB。
AppMutex=Menu2DB.Launcher
CloseApplications=yes
RestartApplications=no
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
AllowNoIcons=yes
; 不写注册表启动项；用户数据全部在 {localappdata}\Menu2DB。
UsePreviousAppDir=yes
UsePreviousTasks=yes

; ----------------------------------------------------------------------------
; 可选：代码签名。配置 SignTool 后取消注释（Inno Setup：Tools > Configure Sign Tools）。
; 需要 Windows SDK signtool 或 osslsigncode，并准备 .pfx 证书。
;
; SignTool=signtool
; SignedUninstaller=yes
;
; 示例命令（在 Configure Sign Tools 中配置）：
;   signtool sign /fd sha256 /tr http://timestamp.digicert.com /td sha256 $f
; 未签名时 Windows SmartScreen 可能提示，发布时请同时提供 SHA256SUMS.txt。
; ----------------------------------------------------------------------------

[Types]
Name: "full"; Description: "完整安装（CPU 运行时）"
Name: "compact"; Description: "最小安装（CPU 运行时）"
#if FileExists(MySourceDir + "\runtime-gpu\python\python.exe")
Name: "gpu"; Description: "CPU + GPU 运行时（约 +5GB）"
#endif
Name: "custom"; Description: "自定义安装"; Flags: iscustom

[Components]
; 必需组件：PyInstaller 启动器 + CPU 运行时 + 包本体。
Name: "core"; Description: "核心组件（启动器 + CPU 运行时，必需）"; Types: full compact custom; Flags: fixed
; 可选组件：仅在 payload 含 GPU 运行时（非 -SkipGpu 构建）时出现，默认不勾选。
#if FileExists(MySourceDir + "\runtime-gpu\python\python.exe")
Name: "gpu"; Description: "GPU 运行时（约 +5GB，需 NVIDIA 显卡与驱动，安装后可在网页切换并重启生效）"; Types: gpu custom; ExtraDiskSpaceRequired: 5368709120
#endif

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
; 启动器（PyInstaller onedir：Menu2DB.exe + _internal）
Source: "{#MySourceDir}\Menu2DB.exe"; DestDir: "{app}"; Components: core; Flags: ignoreversion
Source: "{#MySourceDir}\_internal\*"; DestDir: "{app}\_internal"; Components: core; Flags: ignoreversion recursesubdirs createallsubdirs

; CPU 运行时（必需）
Source: "{#MySourceDir}\runtime-cpu\*"; DestDir: "{app}\runtime-cpu"; Components: core; Flags: ignoreversion recursesubdirs createallsubdirs
; GPU 运行时（可选；-SkipGpu 构建时该目录不存在，预处理器会完全隐藏）
#if FileExists(MySourceDir + "\runtime-gpu\python\python.exe")
Source: "{#MySourceDir}\runtime-gpu\*"; DestDir: "{app}\runtime-gpu"; Components: gpu; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
#endif

; 说明与版本信息
Source: "{#MySourceDir}\README.txt"; DestDir: "{app}"; Components: core; Flags: ignoreversion skipifsourcedoesntexist
Source: "{#MySourceDir}\version.txt"; DestDir: "{app}"; Components: core; Flags: ignoreversion skipifsourcedoesntexist
Source: "{#MySourceDir}\LICENSE.txt"; DestDir: "{app}"; Components: core; Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{autoprograms}\Menu2DB"; Filename: "{app}\Menu2DB.exe"; WorkingDir: "{app}"; Comment: "Menu2DB 价目表 OCR 转数据库"
Name: "{autodesktop}\Menu2DB"; Filename: "{app}\Menu2DB.exe"; WorkingDir: "{app}"; Comment: "Menu2DB 价目表 OCR 转数据库"; Tasks: desktopicon

[Run]
Filename: "{app}\Menu2DB.exe"; Description: "启动 Menu2DB"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 运行时会在解释器目录内生成 __pycache__ 等不在安装清单中的文件，显式清理整个目录。
Type: filesandordirs; Name: "{app}\runtime-cpu"
Type: filesandordirs; Name: "{app}\runtime-gpu"
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\app"

[Code]
// 卸载完成后询问是否保留用户数据（默认保留）。
// 数据目录独立于安装目录：{localappdata}\Menu2DB（.env / data / logs / 模型设置等）。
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
        '保留（推荐）：数据库、日志、OCR/大模型设置与 .env 会留在' + #13#10 + DataDir + #13#10 + #13#10 +
        '选择“否”将永久删除上述数据，且无法恢复。',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON1);
      if Answer = IDNO then
        DelTree(DataDir, True, True, True);
    end;
  end;
end;
