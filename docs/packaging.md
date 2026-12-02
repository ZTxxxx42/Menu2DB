# Windows 打包与发布

本文说明 Menu2DB Windows 安装包 / 便携包的构建、目录结构、组件、发布与验收流程。
目标用户不需要安装 Python 或 uv：双击安装、托盘启动、浏览器使用。

相关文件：

| 路径 | 作用 |
| --- | --- |
| `launcher/menu2db_launcher.py` | 托盘启动器源码（含首次启动运行时下载窗口） |
| `scripts/build_windows.ps1` | 一键构建在线/离线产物（默认在线） |
| `scripts/release_windows.ps1` | 上传 GitHub Release（支持 `-DryRun`） |
| `installer/Menu2DB-online.iss` | 轻量在线安装包（只含启动器 + manifest） |
| `installer/Menu2DB.iss` | 离线完整安装包（`-Offline`） |
| `dist/SHA256SUMS.txt` | 发布产物的 SHA256 校验和 |

## 1. 构建前置

- Windows 10/11 x64，PowerShell 5.1 及以上。
- [uv](https://docs.astral.sh/uv/) 在 `PATH` 中（脚本用 `uv python install` 获取 CPython 3.13）。
- [Inno Setup 6](https://jrsoftware.org/isinfo.php)（生成安装包）。
  ```powershell
  winget install --id JRSoftware.InnoSetup -e
  ```
- 磁盘：在线构建的 base/OCR 运行时与 `build/` 约 2–3GB；离线完整包解压后约 0.7GB。
- 网络：首次构建需下载 CPython、PyPI 依赖与 PyInstaller；GPU 构建从 Paddle 官方 CUDA 索引下载。

## 2. 构建命令（在线为默认）

```powershell
# 在线发布（默认）：轻量安装器 + base/OCR 运行时 zip + manifest
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -SkipGpu

# 只做在线运行时与 manifest，跳过安装器
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -SkipGpu -SkipInno

# 离线完整包（可选，含 runtime-cpu + 完整安装器）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -Offline -SkipGpu

# 指定版本与 GitHub 仓库（manifest URL 使用该仓库）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -Version 0.2.0 -Repo ZTxxxx42/Menu2DB
```

参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `-Version` | `pyproject.toml` | 版本号，同时写入文件名与 manifest |
| `-SkipGpu` | 否 | 跳过 GPU OCR 运行时 zip（不下载数 GB 的 CUDA 依赖） |
| `-SkipInno` | 否 | 跳过 Inno Setup 编译；未跳过且找不到 ISCC 时构建以非零退出 |
| `-Offline` | 否 | 构建离线完整包（`runtime-cpu` + `Menu2DB-Setup-<ver>.exe`） |
| `-Online` | 是 | 显式选择在线模式（默认） |
| `-Repo` | `ZTxxxx42/Menu2DB` | manifest 中 GitHub Releases 的仓库 |
| `-PythonVersion` | `3.13` | uv 管理的 CPython 版本 |

在线产物：

```text
dist/
  Menu2DB-Setup-<version>-online.exe    # 轻量安装器（启动器 + manifest）
  runtime-base-<version>.zip            # CPython + 基础依赖（无 Paddle）
  runtime-ocr-cpu-<version>.zip         # OCR 依赖 overlay（site-packages 根）
  runtime-ocr-gpu-<version>.zip         # 可选（未 -SkipGpu）
  manifest.json                         # 版本 / URL / sha256 / size
  SHA256SUMS.txt
```

离线产物（`-Offline`）：

```text
dist/Menu2DB-portable-<version>.zip
dist/Menu2DB-Setup-<version>.exe
dist/SHA256SUMS.txt
```

## 2.1 在线安装架构

- 轻量安装器只装 `Menu2DB.exe`、`_internal`、`manifest.json`、README/version，
  安装后启动器读取安装目录的 manifest。
- 首次启动若 `runtime-base\python\python.exe` 不存在：
  - 显示 tkinter 下载窗口（文件名、进度%、已下载/总大小、速度、取消）；
  - 使用 `urllib` 流式下载到 `.part`，支持 Range 断点续传；
  - 校验 manifest 的 `size` 与 `sha256`，解压到 `runtime-base`（拒绝绝对路径/盘符/`..`/符号链接）；
  - 失败显示错误与 `logs/launcher.log`，可重试。
- 启动器设置 `MENU2DB_SITE_PACKAGES` 与 `MENU2DB_MANIFEST`，应用可据此在需要时下载
  `runtime-ocr-cpu` / `runtime-ocr-gpu` overlay 并解压到 base 的 `Lib\site-packages`。
- base 与 OCR overlay 的分层：base 不含 Paddle；OCR overlay 以 `site-packages` 为根
  （`paddle/`、`cv2/`、`scipy/`、`sklearn/`、`pandas/`、`*.dist-info/` 等）。
- 离线包仍使用 `runtime-cpu\python` / `runtime-gpu\python` 布局；启动器同时兼容两种布局
  （优先 `runtime-base`，其次 `runtime-cpu`/`runtime-gpu`）。

构建脚本的 base/OCR 分层：

1. base：`uv export` 不带 extras → `runtime-base\python`，安装项目包；
2. full CPU：`--extra ocr`，含 OpenCV headless 替换与 PaddleX 元数据兼容；
3. 文件级 diff（大小 + SHA256）：只把 full 中不存在或不同的 site-packages 文件复制到 OCR overlay；
4. 分别打 zip；manifest 计算 sha256/size 与 GitHub URL；
5. 轻量启动器用 PyInstaller 打包（含 tkinter、pystray、Pillow），不再打包 runtime。

发布：

```powershell
# 校验产物并打印 gh 命令（不上传）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/release_windows.ps1 -Version 0.1.0 -DryRun

# 实际上传：release 不存在则 create，存在则 upload --clobber
gh auth login
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/release_windows.ps1 -Version 0.1.0
```

## 3. 运行时为什么不用 venv（离线/在线共同点）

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

在线包（默认）：

```text
%LOCALAPPDATA%\Programs\Menu2DB\
  Menu2DB.exe
  _internal\
  manifest.json                         # GitHub Releases URL / sha256 / size
  runtime-base\                         # 首次启动下载；含 python\ 与 version.txt
    python\
    version.txt
  README.txt
  version.txt
```

离线包（`-Offline`）：

```text
%LOCALAPPDATA%\Programs\Menu2DB\
  Menu2DB.exe
  _internal\
  runtime-cpu\python\                   # 必需
  runtime-cpu\version.txt               # 运行时版本标记
  runtime-gpu\python\                   # 可选组件
  runtime-gpu\version.txt
  README.txt
  version.txt
```

用户数据（两种安装方式相同）：

```text
%LOCALAPPDATA%\Menu2DB\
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

在线安装器（默认，`installer/Menu2DB-online.iss`）不包含任何运行时组件，
只安装 `Menu2DB.exe`、`_internal`、`manifest.json`、README/version；首次启动下载 base。

离线完整安装器（`-Offline`，`installer/Menu2DB.iss`）：

| 组件 | 必需 | 内容 | 说明 |
| --- | --- | --- | --- |
| `core` | 是 | `Menu2DB.exe`、`_internal`、`runtime-cpu` | 默认安装 |
| `gpu` | 否 | `runtime-gpu` | 约 +5GB，需 NVIDIA 显卡/驱动与 CUDA 12.6 兼容环境；默认不勾选 |

- 离线包提供“CPU + GPU 运行时（约 +5GB）”安装类型；默认完整/最小安装都不勾选 GPU。
- `-SkipGpu` 构建的 payload 不含 `runtime-gpu`，`#if FileExists(...)` 会让 GPU 类型、
  组件与文件完全不出现在离线安装器中。
- ISCC 查找顺序：`PATH`、`%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`、
  Program Files；均未找到时构建以非零退出（可用 `-SkipInno` 跳过安装器）。

安装包特性（两种模式）：

- 当前用户安装（`PrivilegesRequired=lowest`），默认目录
  `%LOCALAPPDATA%\Programs\Menu2DB`，无需管理员权限。
- 开始菜单快捷方式；桌面快捷方式为可选任务；安装完成可勾选“启动 Menu2DB”。
- `Compression=lzma2/ultra64` + `SolidCompression=yes`。
- 卸载时询问是否保留 `%LOCALAPPDATA%\Menu2DB` 数据，**默认保留**；
  只有明确选择“否”才会删除数据。安装目录（含在线下载的 runtime-base）会被卸载删除。
- 覆盖安装升级只替换程序目录，不触碰 `%LOCALAPPDATA%\Menu2DB`。
- 可选代码签名：`.iss` 顶部有注释示例；未签名时 SmartScreen 可能提示。

## 6. 启动器行为

`Menu2DB.exe` 只负责拉起运行时，不打包 Paddle：

1. **单实例**：Windows named mutex `Menu2DB.Launcher`。重复启动时打开已有界面后退出。
   启动器日志在拿到 mutex 后才初始化。
2. **孤儿清理**：拿到 mutex 但探测到端口上有 Menu2DB（无启动器托管）时，按端口找到 PID 并
   `taskkill /T /F` 结束，再启动自己的服务，避免新旧实例混用。
3. **首次启动下载 runtime-base**（在线安装）：
   - 读取 `{install_dir}\manifest.json`（或 `%LOCALAPPDATA%\Menu2DB\manifest.json`）；
   - 若 base 缺失或版本与 `{app}\version.txt` 不一致，显示 tkinter 下载窗口：
     文件名、进度%、已下载/总大小、速度、取消；失败显示错误与日志路径，可重试；
   - `urllib` 流式下载到 `.part`，本地地址绕过系统代理；支持 Range 断点续传；
   - 校验 manifest 的 `size` / `sha256`；解压到 `runtime-base`，拒绝绝对路径、盘符、
     `..` 与符号链接；完成后写入 base 的 `version.txt`；
   - 离线包存在 `runtime-cpu`/`runtime-gpu` 时跳过下载，直接使用现有运行时。
4. **运行时选择**：base + OCR overlay 优先，其次离线 legacy 运行时：
   - base 的 `site-packages` 中存在 `paddlepaddle_gpu`/`nvidia_cudnn_cu12` → GPU OCR；
     否则 CPU（未安装 OCR overlay 时记录提示，应用内可按需下载）；
   - legacy `runtime-cpu`/`runtime-gpu` 按其类型；
   - `device=gpu` 但 OCR 运行时不是 GPU：生效设备改为 `cpu`，日志/托盘提示
     “GPU OCR 运行时未安装，已使用 CPU；请在应用内下载 GPU 组件”；
   - base/legacy 的 `version.txt` 与 `{app}\version.txt` 不一致时重新下载/跳过。
5. **生成/更新 `.env`**（保留已有自定义项）：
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
6. **进程树与日志**：以安装目录为 cwd 启动所选 `runtime-base\python\python.exe`
   （或 legacy `runtime-*\python\python.exe`）`-m menu2db`，并设置
   `MENU2DB_SITE_PACKAGES`、`MENU2DB_MANIFEST`、`MENU2DB_INSTALL_DIR`；
   stdout/stderr 追加到 `logs/server.out.log`、`logs/server.err.log`，按 10MB×3 轮转。
   启动器把服务进程加入 `KILL_ON_JOB_CLOSE` 的 Windows Job Object：启动器崩溃/被强制结束时，
   服务及其 OCR 子进程会一起结束；正常退出时仍用 `taskkill /PID <pid> /T /F` 清理。
7. **健康检查**：用 `http.client` 直连 127.0.0.1，显式绕过系统代理，轮询 `/api/health`
   （最多 60 秒，需返回含 `"status"` 的 JSON）后打开浏览器。
8. 托盘菜单：**打开界面 / 打开数据目录 / 退出**。异常写入 `logs/launcher.log`
   （1MB×2 轮转）并弹窗提示日志路径。日志固定放在 `%LOCALAPPDATA%\Menu2DB\logs`，
   即使 `DATA_DIR` 指向自定义位置。
9. `--no-tray` 为调试模式；等待服务超时或服务提前退出时以非零码返回。
   启动器子进程设置 `PYTHONDONTWRITEBYTECODE=1`，不在运行时目录重新生成缓存。

调试参数：

```powershell
python launcher/menu2db_launcher.py --no-browser --no-tray --port 8790
```

## 7. 版本发布

1. 修改 `pyproject.toml` 的 `version`，同步更新 `uv.lock`（`uv lock`）。
2. 运行在线构建（默认；含 GPU 时去掉 `-SkipGpu`）：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -SkipGpu
   ```
3. 校验发布产物：
   ```powershell
   Get-Content .\dist\SHA256SUMS.txt
   # Get-FileHash 不可用时用 certutil：
   certutil -hashfile .\dist\runtime-base-0.2.0.zip SHA256
   certutil -hashfile .\dist\runtime-ocr-cpu-0.2.0.zip SHA256
   certutil -hashfile .\dist\Menu2DB-Setup-0.2.0-online.exe SHA256
   ```
4. 发布到 GitHub Releases（tag `v<version>`，仓库默认 `ZTxxxx42/Menu2DB`）：
   ```powershell
   # 先 dry-run 检查命令与 manifest URL
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/release_windows.ps1 -Version 0.2.0 -DryRun

   gh auth login
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/release_windows.ps1 -Version 0.2.0
   ```
   `release_windows.ps1` 会检查 release 是否已存在：不存在则 `gh release create`，
   已存在则 `gh release upload --clobber`；上传 base/OCR zip、在线安装包、manifest、
   SHA256SUMS（存在 GPU zip 时一并上传）。
5. manifest 中的 URL 固定为
   `https://github.com/<repo>/releases/download/v<ver>/<name>.zip`；发布后不要修改资产文件名。
6. 离线完整包（可选）：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows.ps1 -Offline -SkipGpu
   ```
   产物为 `Menu2DB-Setup-<version>.exe` 与 `Menu2DB-portable-<version>.zip`，不参与在线发布。
7. 用户校验：
   ```powershell
   certutil -hashfile .\Menu2DB-Setup-0.2.0-online.exe SHA256
   ```
   首次启动会自动下载 `runtime-base`，用户可在界面中按需下载 OCR 组件。

## 8. 干净虚拟机验收清单

在**未安装 Python / uv / VC++ 运行库**的干净 Windows 10/11 x64 虚拟机中：

- [ ] 双击 `Menu2DB-Setup-<version>-online.exe`，默认目录安装成功；开始菜单出现 Menu2DB；
      安装目录只含启动器、`_internal`、`manifest.json`、README/version，无 runtime。
- [ ] 首次启动：出现下载窗口（文件名、进度%、已下载/总大小、速度），从 manifest 的
      GitHub Releases URL 下载 `runtime-base`；完成后浏览器打开 `http://127.0.0.1:8765/`。
- [ ] 下载中断/取消后再次启动可从 `.part` 续传（服务器支持 Range 时）；SHA/大小校验失败会提示重试。
- [ ] 断网首次启动：下载窗口给出错误与日志路径；恢复网络后重试成功。
- [ ] 使用中文用户名、含空格路径安装/运行；`runtime-base` 解压与 OCR 缓存路径无编码错误。
- [ ] OCR 按需下载：应用内触发 `runtime-ocr-cpu` 下载并解压到
      `runtime-base\python\Lib\site-packages`；存在 `paddlepaddle`/`cv2`/`paddleocr_mcp`；
      上传价目表图片，PP-OCRv6 识别成功（首次需下载模型）。
- [ ] GPU（可选）：下载 `runtime-ocr-gpu` overlay；网页「运行设备」切到 GPU 并重启；
      `.env` 的 `MENU2DB_RUNTIME=gpu`；识别使用 GPU。未安装 GPU overlay 时回退 CPU 并提示。
- [ ] 端口 8765 被占用时自动改用 8766–8795；`.env` 的 `APP_PORT` 同步更新。
- [ ] 再次双击 `Menu2DB.exe` 不会启动第二个服务，只打开已有界面。
- [ ] 退出托盘/强制结束后 Python 与 OCR 子进程无残留（Job Object + taskkill）。
- [ ] 覆盖安装新版本：manifest/base 版本不一致时会重新下载；`%LOCALAPPDATA%\Menu2DB\data`
      数据与设置不丢失。
- [ ] 卸载：安装目录（含已下载 runtime）删除；`%LOCALAPPDATA%\Menu2DB` 用户数据默认保留；
      选择“否”才删除。重新安装后数据仍在。
- [ ] GitHub Releases 的 base/OCR zip 与 manifest SHA/size 一致；发布页提供 SHA256。
- [ ] SmartScreen/杀软行为已记录；VC++ Redistributable 缺失时提示安装。
- [ ] 离线完整包（`-Offline`）：`Menu2DB-Setup-<version>.exe` 安装后无需下载即可启动，
      作为无网络/内网备选。

## 9. 已知限制与故障排查

- **首次启动需要网络（在线包）**：base 从 GitHub Releases 下载；无网络请使用 `-Offline`
  完整包或内网镜像，并保证 manifest 的 URL/sha256/size 与实际资产一致。
- **OCR 组件按需下载**：在线包首次启动只下载 base；OCR overlay 需在应用内触发下载，
  解压到 `runtime-base\python\Lib\site-packages`。下载失败时看启动器/应用日志。
- **GPU 构建体积大**：`-SkipGpu` 可快速验证 CPU 流程；GPU OCR overlay 需在带 NVIDIA 显卡的机器上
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
- **升级后仍使用旧运行时**：在线包通过 `{app}\version.txt` 与 `runtime-base\version.txt`
  比对，不一致时重新下载 base；离线包通过 `runtime-*\version.txt` 检测，必要时重装。
  OCR overlay 版本由 manifest 管理，升级后请重新下载对应 overlay。
- **ISCC 未找到**：`-SkipInno` 以外的情况会构建失败；安装
  `winget install --id JRSoftware.InnoSetup -e`，脚本也会查找
  `%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe`。
