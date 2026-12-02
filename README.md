# Menu2DB

把各行各业的价目表（手机照片、截图、扫描件、PDF）识别成结构化数据，**人工对照原图校对后**写入数据库。

> 价格错误代价高，本工具不做全自动入库：
> **上传 → 识别（三种模式，模型可选）→ 规则校验 → 人工校对 → 确认入库**。

## 识别模式

每个批次可选择一种识别模式，批次会记录实际使用的模式、模型与提示词版本：

| 模式 | 流程 | 适用场景 | 图片是否出本机 |
|---|---|---|---|
| `ocr_llm`（默认） | 本地 PaddleOCR 识别文字行 → 文本大模型结构化 | 隐私、成本优先；普通清单 | 否 |
| `vlm` | 图片直接交给视觉模型 | 复杂版式、合并单元格、图文混排、手写 | 是 |
| `dual` | 两路都跑，逐行比对名称与价格，冲突标警告 | 高价值价目表，成本约 2 倍 | 是（仅 VLM 那路） |

- `ocr_llm` 默认使用本地 PaddleOCR MCP（`PP-OCRv6`）；也可在「OCR 引擎」中切换自定义 OpenAI 兼容 OCR。
- `PP-OCRv6` 识别前自动做文档方向分类与去扭曲，手机横拍、倒置的价目表也能处理；`PaddleOCR-VL-1.6` 当前未启用这些预处理，见下方说明。
- `vlm` / `dual` 需要当前结构化模型支持图片输入（如 `deepseek-flash`、Qwen-VL、GLM-4V、GPT、Claude 等），界面会标注能力并禁用不支持的选项。
- 支持「仅重新结构化」：换模型时复用已存 OCR 结果，不重新识别图片。

### OCR 引擎

页头「OCR 引擎」可独立设置，不放进结构化模型设置：

| 引擎 | 状态 | 说明 |
|---|---|---|
| PP-OCRv6 | 可用 | 本地 PaddleOCR MCP，默认，速度快；可一键预下载约 320MB 模型 |
| 自定义 OpenAI 兼容 OCR | 可用 | 填 Base URL、模型名、可选 Key，可接 Ollama/vLLM 等 |
| PaddleOCR-VL-1.6 | 可一键下载 | 本地 PaddleOCR MCP，`paddleocr_vl` 工具返回 Markdown 文本行（无 bbox/置信度）；可在「OCR 引擎」弹窗一键下载约 1.9GB 模型，支持自定义缓存目录；未缓存时显示「未检测到」；CPU 较慢，NVIDIA GPU 更快 |
| Qwen3-VL（Ollama） | 需本机 Ollama | `ollama pull qwen3-vl:8b` |
| DeepSeek-OCR（Ollama） | 需本机 Ollama | `ollama pull deepseek-ocr:3b` |

`PaddleOCR-VL-1.6` 与 `PP-OCRv6` 共用同一个本地 PaddleOCR MCP 服务，通过 `paddleocr_vl` 工具识别，按行返回 Markdown 文本，没有 bbox 与置信度。该引擎**不会在识别时自动下载模型**：可在「OCR 引擎」弹窗一键下载约 1.9GB 权重，支持自定义缓存目录（必须是纯英文路径，保存到 `data/ocr_settings.json`，覆盖 `OCR_CACHE_HOME`）；也可继续用命令行下载到 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`。目录下存在 `model.safetensors` 后重新打开「OCR 引擎」设置页，状态即变为可用（此前显示「未检测到」）。CPU 可运行但较慢，NVIDIA GPU 明显更快（使用 `ocr-gpu` extra）。当前集成未启用方向校正/去扭曲参数（MCP 侧未初始化这些预处理器），严重倾斜或倒置的手机照片识别效果可能不如 `PP-OCRv6`；建议先摆正图片，或该场景继续用 `PP-OCRv6`。

命令行下载（备选；以下以 `OCR_CACHE_HOME=C:\pdx_models` 为例，使用 `uv sync --extra ocr` 安装的 ModelScope）：

```powershell
.venv\Scripts\modelscope.exe download PaddlePaddle/PaddleOCR-VL-1.6 --local-dir "C:\pdx_models\official_models\PaddleOCR-VL-1.6"
```

该引擎用于 `ocr_llm` 与 `dual` 模式的本地文字识别，`vlm` 模式不受影响。「测试连接」会同时检查 MCP 环境与模型权重：模型未缓存时返回 `ok:false`，并提示通过「OCR 引擎」一键下载或放入 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`；模型未下载时识别会直接报错，不会静默触发下载。

选中 PP-OCRv6 或 PaddleOCR-VL-1.6 后，其选项内会显示独立的下载区：填写纯英文、可写的目标目录，点击即可一键下载。目录在点击下载时保存到 `data/ocr_settings.json`，覆盖 `OCR_CACHE_HOME`；模型已下载时显示「已下载」。PP-OCRv6 约 320MB（含检测、识别、预处理 6 个模型目录），PaddleOCR-VL-1.6 约 1.9GB。界面不提供统一的缓存面板、打开文件夹或迁移入口；更换目录后如需复用旧模型，可按上文命令行方式重新下载，或手动复制 `official_models` 后使用。

本地引擎的选项内还可选择「运行设备：自动 / CPU / GPU」，默认「自动」。「GPU」仅在安装 Menu2DB 时勾选 GPU 组件后可用。首次从 CPU 切换到 GPU 需要重启 Menu2DB，启动器会据此加载 GPU 运行时；重启后在同一运行时内，CPU / GPU 可热切换，无需再次重启。设备选择同样保存在 `data/ocr_settings.json`。

配置保存在本机 `data/ocr_settings.json`，Key 不回显。`ocr_llm` / `dual` 都使用所选引擎。

## 工作流程

1. **识别**：按所选模式得到候选行（分类 / 品名 / 规格 / 价格 / 备注）。
2. **规则校验**：价格解析（区间价/起价/时价/免费/中文数字）、分类归一、重复与异常价检测，产生分级告警。
3. **人工校对**：网页左图右表，低置信/异常/双读冲突行高亮，可增删改。
4. **确认入库**：勾选"已核对"后事务写入数据库；随后下载交付包（仅含 `items` 单表的 `.db`、三种方言 SQL、CSV/XLSX、manifest）。

价格列统一为数字文本（如 `38`、`30-40`、`时价`、`免费`），单位与货币分别记录在 `unit` / `currency` 字段，起价用 `price_kind=from`；「价格原文」列已更名为「价格」。

价目表跨行业、字段不统一，数据模型采用通用核心字段**+ `extra` JSON 扩展列**，不为任何行业写死。

## 结构化模型可选

可在网页「模型设置」中选择并保存，不绑定 DeepSeek：

- 预设：DeepSeek、通义千问（DashScope）、智谱 GLM、Moonshot、OpenAI、Ollama（本地）、Anthropic、自定义
- 内置清单同时包含各服务商当前主力型号与常见历史型号，用于未配置 Key、服务商无 `/models` 接口（如智谱）或拉取失败时的回退；视觉模型在下拉中标注「（视觉）」
- 内置清单会按各服务商官方停服/下线情况更新，已停服型号不再列出；当前列表以[各服务商模型可用性核实](docs/research/model-availability-2026-12.md)为准
- 配置 Key 且服务商提供 `/models` 时，打开模型设置、切换服务商或点击「刷新可用模型」会拉取服务商实际返回的型号，以下拉结果为准
- 模型名可手输任意值；base_url 可改（自定义/自建网关）
- 每个 provider 的 API Key 仅保存在本地 `data/llm_settings.json`，不会回显、不会进入仓库
- 支持「测试连接」；`custom` 可接任意 OpenAI 兼容网关

`.env` 中的 `LLM_*` 是默认值；网页设置优先。

「模型设置」只配置结构化模型；本地 OCR 引擎在独立的「OCR 引擎」弹窗中设置。

## 数据库与交付包

应用本地默认使用 SQLite（`data/menu2db.db`）。批次、页面、识别原文等**应用内部表只存在于 Menu2DB 自己的数据库**，不会随交付包发出。批次人工确认后，在校对页下载**交付包**（`menu2db-batch-<id>-delivery.zip`）：

```text
menu2db-batch-<id>.db              # SQLite，直接打开
sql/schema-sqlite.sql              # 仅建表（单表、无外键/索引）
sql/schema-mysql.sql
sql/schema-postgresql.sql
sql/full-sqlite.sql                # 建表 + 数据
sql/full-mysql.sql
sql/full-postgresql.sql
data/items.csv
data/items.xlsx
manifest.json
```

交付包只包含**一张业务表 `items`**，没有外键，也没有其他表。`.db` 与三套 SQL 中的 `items` 字段与顺序如下：

| 字段 | 说明 |
|---|---|
| `id` | 行主键 |
| `category_name` | 分类名称 |
| `name` | 名称 |
| `spec` | 规格 |
| `description` | 备注 |
| `price_text` | 规范化价格文本，统一为数字形式：`38`、`30-40`、`时价`、`免费`；单位与货币见 `unit`、`currency` |
| `price_kind` | 价格类型：`fixed` / `range` / `from` / `market` / `free` / `unknown` |
| `price_min_cents` | 最低价，整数分（元 × 100） |
| `price_max_cents` | 最高价，整数分（元 × 100） |
| `currency` | 币种，默认 `CNY` |
| `unit` | 单位 |
| `sort_order` | 排序值（应用内部草稿中称 `order`，交付表统一为 `sort_order`） |
| `extra` | JSON 文本，行业扩展字段；导出 CSV/XLSX 时拍平为 `extra.*` 列 |
| `source_page_index` | 来源页码 |

`data/items.csv` 与 `data/items.xlsx` 的列：分类、名称、规格、价格（原「价格原文」）、价格(元)、最低价(元)、最高价(元)、价格类型、单位、币种、备注、来源页码，外加按实际数据展开的 `extra.*` 扩展列；不再包含「置信度」列。`manifest.json` 记录批次信息、schema 版本、文件清单与 `table_counts`，其中 `table_counts` 只有 `items` 一项。

与旧版交付包的差异：旧包会带出 `batches`、`pages`、`categories`、`draft_items` 等应用内部表，以及 `original_name`、`raw_ocr`、`confidence`、`warnings` 等内部字段；新版只导出校对确认后的 `items`。若目标库导入过旧版包，**建议删除旧表或换一个空库重建**后再导入新版脚本，避免残留内部表与旧结构。

SQL 由确定性代码按数据库方言生成，**不调用大模型**，避免类型、转义与注入问题；目标库只需是一个空库。导入示例：

```bash
# SQLite：直接使用 .db，或
sqlite3 target.db < sql/full-sqlite.sql
# MySQL
mysql -u user -p target_db < sql/full-mysql.sql
# PostgreSQL
psql -d target_db -f sql/full-postgresql.sql
```

应用自身的存储仍可通过 `.env` 的 `DATABASE_URL` 改用 MySQL/PostgreSQL；普通使用建议保持 SQLite。交付包与 SQL 脚本不依赖应用在线，也不要求应用保存目标库密码。

## Windows 安装包

普通用户可直接使用在线安装包，无需安装 Python 或 uv：

- `Menu2DB-Setup-<版本>-online.exe`：约 15MB，当前用户安装，无需管理员权限；
- 首次启动自动下载基础运行时（约 45MB，含进度与断点续传），之后即可打开界面；
- 本地 OCR 运行时（约 264MB）在「OCR 引擎」里点「下载运行时」按需下载，完成后启用识别；
- 下载源为 GitHub Releases；下载包均做 SHA256 校验；
- 数据保存在 `%LOCALAPPDATA%\Menu2DB`，OCR 模型缓存默认 `C:\pdx_models`（可在 OCR 引擎下载区修改）；
- 启动后驻留系统托盘，右键可打开界面或退出；
- 在「OCR 引擎」里选择运行设备（自动 / CPU / GPU）；首次从 CPU 切到 GPU 需要重启 Menu2DB。

需要离线分发时，可用 `scripts\build_windows.ps1 -Offline` 构建完整离线安装包。构建与发布细节见 [打包说明](docs/packaging.md)。

## 环境要求

- **Python 3.13**（已 pin；PaddleOCR 目前只支持到 3.13）
- 所选模型服务的 API Key（Ollama 等本地模型可不需要）

## 安装与启动

```bash
# 1. 安装依赖（含 OCR 引擎，体积较大）
uv sync --extra ocr

# 2. 配置
cp .env.example .env
#   - 填入 LLM_API_KEY（默认 DeepSeek；也可启动后在网页「模型设置」中切换并填写 Key）
#   - OCR_CACHE_HOME 必须是 ASCII 路径（默认 C:/pdx_models）；
#     中文用户名路径会让 Paddle 推理引擎报错
#   - OCR_DISABLE_MKLDNN=true（规避 PaddlePaddle 3.3.x + oneDNN 的 CPU 算子 bug）

# 3. 启动（必须带 --extra ocr，否则 uv 会按基础依赖同步并移除 OCR 包）
uv run --extra ocr menu2db
# 打开 http://127.0.0.1:8000
```

有 NVIDIA 显卡时可改用 GPU 版 Paddle（首次安装约需下载数 GB CUDA 依赖）；`PP-OCRv6` 会使用 GPU 推理：

```bash
uv sync --extra ocr-gpu
# 若未自动选择 GPU，可显式指定（PowerShell）
$env:PADDLEOCR_MCP_DEVICE = "gpu"
uv run --extra ocr-gpu menu2db
```

可用 `uv run --extra ocr-gpu python -c "import paddle; print(paddle.device.is_compiled_with_cuda())"` 确认输出 `True`。不要交替使用 `--extra ocr` 与 `--extra ocr-gpu` 启动，否则 uv 会切换 Paddle 版本。

`PP-OCRv6` 首次使用时会自动将其模型下载到 `OCR_CACHE_HOME`；`PaddleOCR-VL-1.6` 不会在识别时自动下载，可在「OCR 引擎」弹窗一键下载，或按上文命令行方式预先放入缓存目录。模型缓存目录也可在「OCR 引擎」下载区指定，点击下载时保存到 `data/ocr_settings.json` 并覆盖 `OCR_CACHE_HOME`，同样必须是纯英文路径。

## 配置项

见 `.env.example`。常用：

| 变量 | 说明 |
|---|---|
| `DATABASE_URL` | 数据库连接串（SQLite / MySQL / PostgreSQL） |
| `LLM_API_KEY` / `LLM_MODEL` | 默认模型服务的密钥与模型（默认 DeepSeek `deepseek-flash`；网页设置优先） |
| `OCR_MODE` | `mcp`（真实）或 `fake`（演示/测试） |
| `OCR_PYTHON` | OCR 解释器路径；**留空 = 主环境 `sys.executable`（推荐）** |
| `OCR_MODEL` | 默认 OCR 模型，当前仅支持 `PP-OCRv6`；`PaddleOCR-VL-1.6` 请在网页「OCR 引擎」中选择，不经过该白名单 |
| `OCR_CACHE_HOME` | Paddle 模型缓存目录（必须是 ASCII 路径）；网页 OCR 引擎设置可覆盖，保存到 `data/ocr_settings.json` |
| `OCR_DISABLE_MKLDNN` | 是否关闭 oneDNN（默认 true） |
| `RECOGNITION_MODE` | `background` / `inline`（测试） |
| `MAX_UPLOAD_MB` / `MAX_PDF_PAGES` | 上传限制 |

## 开发

```bash
uv run pytest -q     # 测试离网（FakeOCR + FakeLLM）
uv run ruff check src
```

## 隐私

- `ocr_llm` 模式：图片只在本机 PaddleOCR 处理，不上传；OCR 文本发送给所选模型服务。
- `vlm` / `dual` 模式：图片会发送给所选模型服务。
- 服务仅监听 `127.0.0.1`，无鉴权，请勿暴露公网。
- `.env`、`data/`、`samples/` 已加入 `.gitignore`，真实价目表与密钥不会进入本仓库。

## 已知限制

- 识别结果必须人工校对；价格以校对后的数据为准。
- `dual` 模式成本约翻倍，适合高价值价目表。
- 暂不支持 MongoDB 等非关系型数据库。
- 长图/超长响应可能被截断，遇到时会提示切分。

## 文档索引

[架构说明](docs/architecture.md) · [故障排查](docs/troubleshooting.md) · [API 契约](docs/api-contract.md) · [各服务商模型可用性核实](docs/research/model-availability-2026-12.md)
