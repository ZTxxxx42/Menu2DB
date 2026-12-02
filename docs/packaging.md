# Windows 打包与发布

本文说明 Menu2DB Windows 安装包 / 便携包的构建、目录结构、组件、发布与验收流程。
目标用户不需要安装 Python 或 uv：双击安装、托盘启动、浏览器使用。

相关文件：

| 路径 | 作用 |
| --- | --- |
| `launcher/menu2db_launcher.py` | 托盘启动器源码（PyInstaller 打包为 `Menu2DB.exe`） |
| `scripts/build_windows.ps1` | 一键构建运行时、启动器、便携 zip 与安装包 |
| `installer/Menu2DB.iss` | Inno Setup 6 安装脚本 |
| `dist/SHA256SUMS.txt` | 发布产物的 SHA256 校验和 |

## 1. 构建前置

- Windows 10/11 x64，PowerShell 5.1 及以上。
- [uv](https://docs.astral.sh/uv/) 在 `PATH` 中（脚本用 `uv python install` 获取 CPython 3.13）。
- 可选：[Inno Setup 6](https://jrsoftware.org/isinfo.php)（生成 `Setup.exe`）。
  ```powershell
  winget install --id JRSoftware.InnoSetup -e
  ```
- 磁盘：CPU 便携包约 0.7–1GB（解压后）；勾选 GPU 时额外约 4–6GB；`build/` 与 `dist/` 还会各占一份。
- 网络：首次构建需下载 CPython、PyPI 依赖与 PyInstaller；GPU 构建从 Paddle 官方 CUDA 索引下载。

## 2. 构建命令

在仓库根目录执行：

```powershell
# 开发机快速验证：只做 CPU 运行时 + 便携 zip
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -SkipGpu -SkipInno

# 完整发布：CPU + GPU 运行时，并在找到 ISCC 时生成安装包
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1

# 指定版本（默认读取 pyproject.toml 的 version）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -Version 0.2.0 -SkipGpu
```

参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `-Version` | `pyproject.toml` | 版本号，同时写入 `version.txt` 与产物文件名 |
| `-SkipGpu` | 否 | 跳过 GPU 运行时（不下载数 GB 的 CUDA 依赖） |
| `-SkipInno` | 否 | 跳过 Inno Setup 编译，只产出便携 zip；未跳过且找不到 ISCC 时构建会以非零退出 |
| `-PythonVersion` | `3.13` | uv 管理的 CPython 版本 |

脚本产物：

```text
build/payload/                         # 可直接复制运行的便携目录
  Menu2DB.exe                          # PyInstaller 托盘启动器
  _internal/                           # PyInstaller 运行时（onedir）
  runtime-cpu/python/                  # CPython + CPU 依赖 + menu2db 包
  runtime-gpu/python/                  # 可选：CPython + GPU 依赖
  README.txt
  version.txt

dist/
  Menu2DB-portable-<version>.zip
  Menu2DB-Setup-<version>.exe          # 找到 ISCC 时
  SHA256SUMS.txt
```

## 3. 运行时为什么不用 venv

Windows 上 venv 的 `python.exe` 是 trampoline，`pyvenv.cfg` 与 `Scripts/*.exe` 记录创建时的绝对路径，整体搬移（安装到其他目录、升级覆盖）后不可靠。因此构建脚本采用：

1. `uv python install 3.13` 安装到 `build/.python`，再用
   `uv python find 3.13 --no-project --managed-python --resolve-links`
   找到真实解释器目录；
2. `robocopy` 整个解释器目录到 `runtime-cpu/python`（GPU 为 `runtime-gpu/python`）；
3. 用 `uv export --frozen --no-dev --no-emit-project --extra ocr ...` 导出锁定版本依赖；
4. `uv pip install --target runtime-cpu/python/Lib/site-packages -r ...` 直接安装依赖；
5. 单独安装项目包（`--no-deps .`），确保 `site-packages/menu2db/templates|static` 存在；
6. 在 `runtime-cpu\version.txt` / `runtime-gpu\version.txt` 写入版本号；
   启动器用它与 `{app}\version.txt` 比对，版本不一致时回退 CPU 并提示；
7. **体积优化**（CPU/GPU 均执行）：
   - 删除 GUI 版 `cv2` 与 `opencv_contrib_python-4.10.0.84.dist-info`，
     安装 `opencv-contrib-python-headless==4.10.0.84`（`--no-deps`）。
     注意 PyPI 包版本是 4.10.0.84，而 `cv2.__version__` 报 `4.10.0`，脚本同时校验两者；
     PaddleX 运行期通过 `importlib.metadata` 检查 `opencv-contrib-python` 分布，
     因此脚本会在替换前备份其 dist-info、安装 headless 后恢复（仅元数据，模块仍是 headless），
     否则 OCR 会报 “A dependency error occurred during pipeline creation”；
   - 删除 `paddle\include`、`pip`/`pip-*.dist-info`、所有 `__pycache__`；
   - 删除 stdlib `idlelib`、`turtledemo`、`ensurepip`、`venv`、`tkinter`、
     `python\tcl`、`DLLs\_tkinter.pyd`/`tcl86t.dll`/`tk86t.dll`（存在才删）；
   - 清理后断言 `import cv2, paddle, paddleocr_mcp, mcp, fastapi, modelscope` 成功，
     且 CPU 的 `paddle.device.is_compiled_with_cuda()` 为 False；
   - 启动器子进程设置 `PYTHONDONTWRITEBYTECODE=1`，避免运行期重新生成 `__pycache__`。
   - 搬移测试改为**复制** runtime 到 `build/.relocate-cpu` 后导入，避免移动目录与
     杀软文件锁竞争；PyInstaller 的构建 venv 使用未裁剪的源 CPython。

验证点（脚本自动执行）：

- CPU requirements 必须包含 `paddlepaddle`，且**不包含** `paddlepaddle-gpu`；
- GPU requirements 必须包含 `paddlepaddle-gpu`、`nvidia-cudnn-cu12`、`nvidia-cublas-cu12`，
  且包含 Paddle CUDA 索引（`paddlepaddle.org.cn`）；
- 把 `runtime-cpu` 移动到 `build/.relocate-cpu` 后运行
  `python.exe -c "import sys; print(sys.prefix); import fastapi, paddleocr_mcp, mcp"`
  必须成功（“搬移测试”），随后移回原位；
- `site-packages/menu2db/templates/upload.html` 与 `static/app.js` 必须存在；
  若 wheel 未包含，脚本会从 `src/menu2db` 显式复制并打印警告。

索引处理：`uv export --emit-index-url` 会把 Paddle CUDA 索引写成全局
`--extra-index-url`。该索引由 WAF 保护、返回 HTML，会让 uv 对**无关包**（如
`aiofile`）也解析失败。因此：

- CPU：从 requirements 中删除 Paddle 索引，全部依赖从 PyPI 安装；
- GPU：先安装过滤后的 PyPI 依赖，再用
  `--no-deps --index-url https://www.paddlepaddle.org.cn/packages/stable/cu126/`
  单独安装 `paddlepaddle-gpu`（其依赖已在 PyPI 清单中）。

`pyproject.toml` 的 uv_build 默认会把模块内非 py 文件打进 wheel；本次构建已验证
`templates/static` 均在 `site-packages` 内，无需额外 package-data 配置。

## 4. 安装后的目录结构

```text
%LOCALAPPDATA%\Programs\Menu2DB\        # 程序文件（安装目录，可整体升级）
  Menu2DB.exe
  _internal\
  runtime-cpu\python\                   # 必需
  runtime-cpu\version.txt               # 运行时版本标记
  runtime-gpu\python\                   # 可选组件
  runtime-gpu\version.txt
  README.txt
  version.txt

%LOCALAPPDATA%\Menu2DB\                 # 用户数据（卸载默认保留）
  .env                                  # 启动器生成/更新
  data\
    menu2db.db
    batches\ trash\
    llm_settings.json
    ocr_settings.json                   # 含 device: auto|cpu|gpu
  logs\
    launcher.log
    server.out.log
    server.err.log
```

OCR 模型默认缓存到 `C:/pdx_models`（纯英文路径），安装包不预置模型。

## 5. 安装包组件

| 组件 | 必需 | 内容 | 说明 |
| --- | --- | --- | --- |
| `core` | 是 | `Menu2DB.exe`、`_internal`、`runtime-cpu` | 默认安装 |
| `gpu` | 否 | `runtime-gpu` | 约 +5GB，需 NVIDIA 显卡/驱动与 CUDA 12.6 兼容环境；默认不勾选 |

- 提供“CPU + GPU 运行时（约 +5GB）”安装类型；默认的完整/最小安装都不勾选 GPU。
- `-SkipGpu` 构建的 payload 不含 `runtime-gpu`，Inno 预处理器
  `#if FileExists(...)` 会让 GPU 类型、组件与文件完全不出现在安装器中。
- ISCC 查找顺序：`PATH`、`%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`、
  Program Files；均未找到时构建以非零退出（可用 `-SkipInno` 只产便携包）。

安装包特性：

- 当前用户安装（`PrivilegesRequired=lowest`），默认目录
  `%LOCALAPPDATA%\Programs\Menu2DB`，无需管理员权限。
- 开始菜单快捷方式；桌面快捷方式为可选任务。
- 安装完成可勾选“启动 Menu2DB”。
- `Compression=lzma2/ultra64` + `SolidCompression=yes`。
- 卸载时询问是否保留 `%LOCALAPPDATA%\Menu2DB` 数据，**默认保留**；
  只有明确选择“否”才会删除数据。
- 覆盖安装升级只替换程序目录，不触碰 `%LOCALAPPDATA%\Menu2DB`。
- 可选代码签名：`installer/Menu2DB.iss` 顶部有注释示例；未签名时 SmartScreen 可能提示。

## 6. 启动器行为

`Menu2DB.exe` 只负责拉起运行时，不打包 Paddle：

1. **单实例**：Windows named mutex `Menu2DB.Launcher`。重复启动时打开已有界面后退出。
   启动器日志在拿到 mutex 后才初始化。
2. **孤儿清理**：拿到 mutex 但探测到端口上有 Menu2DB（无启动器托管）时，按端口找到 PID 并
   `taskkill /T /F` 结束，再启动自己的服务，避免新旧实例混用。
3. **运行时选择**：读取生效数据目录的 `ocr_settings.json` 的 `device`：
   - `gpu` 且 `runtime-gpu\python\python.exe` 存在 → GPU 运行时；
   - 否则 CPU 运行时；同时把 `.env` 的 `OCR_DEVICE` 与子进程环境改为 `cpu`，
     日志/托盘提示“未安装 GPU 运行时，已使用 CPU；如需 GPU 请重新安装并勾选组件”。
   - GPU/CPU 运行时的 `version.txt` 与 `{app}\version.txt` 不一致时回退 CPU 并提示，
     避免升级后混用旧运行时。
4. **生成/更新 `.env`**（保留已有自定义项）：
   ```dotenv
   DATA_DIR=%LOCALAPPDATA%\Menu2DB\data
   DATABASE_URL=sqlite:///C:/Users/<用户>/AppData/Local/Menu2DB/data/menu2db.db
   OCR_CACHE_HOME=C:/pdx_models
   APP_PORT=8765
   OCR_DEVICE=auto
   MENU2DB_RUNTIME=cpu
   ```
   - `DATA_DIR` / `DATABASE_URL` 已有非空值时**保留**，并据此读取 `ocr_settings.json`
     与创建数据库；仅在缺失时写默认值。相对 `DATA_DIR` 按安装目录解析。
   - `OCR_CACHE_HOME` 已存在时保留用户值。
   - 端口必须是 `1–65535`；无效值（包括 0）回退到 `8765–8795`，若 `.env` 已保存端口且
     空闲则优先复用。探测到 8000 上手动启动的 Menu2DB 会先按孤儿清理，再启动新实例。
   - `.env` / `ocr_settings.json` 兼容 UTF-8（含/不含 BOM）与系统 ANSI/GBK；
     读取失败不会导致启动器退出。写回始终为 UTF-8 无 BOM；GBK 的
     `ocr_settings.json` 会在解析成功后转写为 UTF-8，避免后端读取崩溃。
5. **进程树与日志**：以安装目录为 cwd 启动 `runtime-*/python/python.exe -m menu2db`，
   stdout/stderr 追加到 `logs/server.out.log`、`logs/server.err.log`，按 10MB×3 轮转。
   启动器把服务进程加入 `KILL_ON_JOB_CLOSE` 的 Windows Job Object：启动器崩溃/被强制结束时，
   服务及其 OCR 子进程会一起结束；正常退出时仍用 `taskkill /PID <pid> /T /F` 清理。
6. **健康检查**：用 `http.client` 直连 127.0.0.1，显式绕过系统代理，轮询 `/api/health`
   （最多 60 秒，需返回含 `"status"` 的 JSON）后打开浏览器。
7. 托盘菜单：**打开界面 / 打开数据目录 / 退出**。异常写入 `logs/launcher.log`
   （1MB×2 轮转）并弹窗提示日志路径。日志固定放在 `%LOCALAPPDATA%\Menu2DB\logs`，
   即使 `DATA_DIR` 指向自定义位置。
8. `--no-tray` 为调试模式；等待服务超时或服务提前退出时以非零码返回。

调试参数：

```powershell
python launcher/menu2db_launcher.py --no-browser --no-tray --port 8790
```

## 7. 版本发布

1. 修改 `pyproject.toml` 的 `version`，同步更新 `uv.lock`（`uv lock`）。
2. 运行完整构建（含 GPU 与 Inno）：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1
   ```
3. 校验发布产物：
   ```powershell
   # 构建脚本已生成 dist\SHA256SUMS.txt，可直接核对：
   Get-Content .\dist\SHA256SUMS.txt
   # 如需重新计算（Get-FileHash 不可用时用 certutil）：
   certutil -hashfile .\dist\Menu2DB-Setup-0.2.0.exe SHA256
   certutil -hashfile .\dist\Menu2DB-portable-0.2.0.zip SHA256
   ```
4. 将以下文件上传 GitHub Releases（tag 与版本一致）：
   `Menu2DB-Setup-<version>.exe`、`Menu2DB-portable-<version>.zip`、`SHA256SUMS.txt`。
5. 用户校验：
   ```powershell
   certutil -hashfile .\Menu2DB-Setup-0.2.0.exe SHA256
   ```

## 8. 干净虚拟机验收清单

在**未安装 Python / uv / VC++ 运行库**的干净 Windows 10/11 x64 虚拟机中：

- [ ] 双击 `Menu2DB-Setup-<version>.exe`，默认目录安装成功；开始菜单出现 Menu2DB。
- [ ] 首次启动：托盘图标出现，浏览器打开 `http://127.0.0.1:8765/`，页面正常加载样式与脚本。
- [ ] 上传价目表图片，PP-OCRv6 本地识别可用（首次需在 OCR 下载区下载模型）。
- [ ] 网页「模型设置」填写 DeepSeek Key 后，可完成结构化并生成交付包。
- [ ] 使用中文用户名、含空格路径安装/运行；服务日志无路径编码错误。
- [ ] 无网络首次启动：界面可用，模型下载与 Key 缺失提示明确。
- [ ] 端口 8765 被占用时自动改用 8766–8795；`.env` 的 `APP_PORT` 同步更新。
- [ ] 再次双击 `Menu2DB.exe` 不会启动第二个服务，只打开已有界面。
- [ ] 退出托盘后，`taskkill /PID <pid> /T /F` 已结束 Python 子进程（任务管理器无残留）。
- [ ] 勾选 GPU 组件安装：网页「OCR 引擎 → 运行设备」可选 GPU；切换后提示重启；
      重启后 `logs/server.out.log` 与 `.env`（`MENU2DB_RUNTIME=gpu`）表明使用 GPU 运行时。
- [ ] 未勾选 GPU 时，网页 GPU 选项不可用并给出提示。
- [ ] 覆盖安装新版本：`%LOCALAPPDATA%\Menu2DB\data` 数据与设置不丢失。
- [ ] 卸载：默认保留数据；重新安装后数据仍在。再次卸载选择“否”可删除数据。
- [ ] SmartScreen/杀软行为已记录；发布页提供 SHA256。
- [ ] VC++ Redistributable 检查：若首次识别报 `msvcp140.dll`/`vcruntime140.dll` 缺失，
      在验收记录中标注并提示用户安装 VC++ 2015–2022 x64 运行库（后续可考虑随包分发）。

## 9. 已知限制与故障排查

- **GPU 构建体积大**：`-SkipGpu` 可快速验证 CPU 流程；GPU 运行时需在带 NVIDIA 显卡的机器上
  另行验证 `paddle.device.is_compiled_with_cuda()` 与一次真实识别。
- **启动失败**：先看 `%LOCALAPPDATA%\Menu2DB\logs\launcher.log` 与 `server.err.log`；
  启动器在常规托盘模式下也会弹窗显示日志路径。
- **编码问题**：`.env` / `ocr_settings.json` 以 ANSI/GBK 保存时启动器会自动按系统代码页读取；
  `.env` 会转写为 UTF-8 无 BOM，`ocr_settings.json` 解析成功后会转写为 UTF-8，
  避免后端读取时崩溃。若日志出现“无法解码”，建议用 UTF-8 重新保存这两个文件。
- **自定义数据目录**：`.env` 中 `DATA_DIR` / `DATABASE_URL` 非空时启动器不会覆盖；
  数据与数据库放在自定义位置，日志仍固定在 `%LOCALAPPDATA%\Menu2DB\logs`，
  托盘“打开数据目录”会打开生效的 `DATA_DIR`。
- **端口冲突**：修改 `%LOCALAPPDATA%\Menu2DB\.env` 的 `APP_PORT`（1–65535），
  或关闭占用端口的程序；启动器会优先复用空闲的自定义端口。
- **孤儿服务**：启动器拿到 mutex 后若发现端口上有未托管的 Menu2DB，会结束其进程树后重启；
  调试时可加 `--ignore-running` 跳过该行为。
- **缓存目录含中文**：`OCR_CACHE_HOME` 必须是纯英文路径，默认 `C:/pdx_models`。
- **杀软误报 / 文件锁**：PyInstaller 采用 onedir（降低 onefile 解包误报）；
  构建脚本对杀软短暂锁定新 exe 的情况有重试。发布建议代码签名并提供 SHA256。
- **升级后仍使用旧 GPU 组件**：Inno 覆盖安装不会主动删除未勾选的 `runtime-gpu`；
  启动器通过 `runtime-gpu\version.txt` 检测版本，不一致时回退 CPU 并提示。
  如需回收空间，可卸载后重装或手动删除该目录。
- **ISCC 未找到**：`-SkipInno` 以外的情况会构建失败；安装
  `winget install --id JRSoftware.InnoSetup -e`，脚本也会查找
  `%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`。
