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

- 本地 OCR 使用 PaddlePaddle 官方 MCP 服务器（`paddleocr-mcp`），输出文本、置信度与坐标；模型可在网页「模型设置」中选择。
- `PP-OCRv6` 识别前自动做文档方向分类与去扭曲，手机横拍、倒置的价目表也能处理；`PaddleOCR-VL-1.6` 依赖输入方向正确，横置照片可能漏行。
- `vlm` / `dual` 需要当前结构化模型支持图片输入（如 `deepseek-flash`、Qwen-VL、GLM-4V、GPT、Claude 等），界面会标注能力并禁用不支持的选项。
- 支持「仅重新结构化」：换模型时复用已存 OCR 结果，不重新识别图片。

## 工作流程

1. **识别**：按所选模式得到候选行（分类 / 品名 / 规格 / 价格 / 备注）。
2. **规则校验**：价格解析（区间价/起价/时价/免费/中文数字）、分类归一、重复与异常价检测，产生分级告警。
3. **人工校对**：网页左图右表，低置信/异常/双读冲突行高亮，可增删改。
4. **确认入库**：勾选"已核对"后事务写入数据库；支持导出 CSV / JSON / XLSX。

价目表跨行业、字段不统一，数据模型采用通用核心字段**+ `extra` JSON 扩展列**，不为任何行业写死。

## 结构化模型可选

可在网页「模型设置」中选择并保存，不绑定 DeepSeek：

- 预设：DeepSeek、通义千问（DashScope）、智谱 GLM、Moonshot、OpenAI、Ollama（本地）、Anthropic、自定义
- 模型名可手输任意值；base_url 可改（自定义/自建网关）
- 每个 provider 的 API Key 仅保存在本地 `data/llm_settings.json`，不会回显、不会进入仓库
- 支持「测试连接」；`custom` 可接任意 OpenAI 兼容网关

`.env` 中的 `LLM_*` 是默认值；网页设置优先。

同一弹窗的「本地 OCR 模型」提供：

- `PP-OCRv6`（默认推荐，速度快）
- `PaddleOCR-VL-1.6`（视觉文档解析，复杂版式与表格更强；首次使用会下载较大模型，CPU 推理较慢）

网页保存的 OCR 模型优先于 `.env` 的 `OCR_MODEL`；保存后立即关闭旧 OCR 会话，下次识别按新模型重建，无需重启。存在活动识别或结构化任务时，切换会返回 HTTP 409，请等待任务完成后再保存。

首次使用 `PaddleOCR-VL-1.6` 需要下载约 1.9GB 权重，CPU 推理明显慢于 PP-OCRv6。可先预下载（目录需与 `OCR_CACHE_HOME` 一致）：

```bash
uv run --extra ocr hf download PaddlePaddle/PaddleOCR-VL-1.6 \
  --local-dir C:/pdx_models/official_models/PaddleOCR-VL-1.6
```

## 数据库支持

通过 `DATABASE_URL` 切换，表结构自动创建（SQLAlchemy 通用模型）：

| 数据库 | 示例 |
|---|---|
| SQLite（默认） | `sqlite:///data/menu2db.db` |
| MySQL / MariaDB | `mysql+pymysql://user:pass@127.0.0.1:3306/menu2db?charset=utf8mb4` |
| PostgreSQL | `postgresql+psycopg://user:pass@127.0.0.1:5432/menu2db` |

驱动（pymysql、psycopg）已随项目安装。切换数据库不会自动迁移旧数据；如需迁移请先导出，再用数据库工具导入（当前没有内置导入接口）。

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

有 NVIDIA 显卡时可改用 GPU 版 Paddle（首次安装约需下载数 GB CUDA 依赖）：

```bash
uv sync --extra ocr-gpu
# 若未自动选择 GPU，可显式指定（PowerShell）
$env:PADDLEOCR_MCP_DEVICE = "gpu"
uv run --extra ocr-gpu menu2db
```

可用 `uv run --extra ocr-gpu python -c "import paddle; print(paddle.device.is_compiled_with_cuda())"` 确认输出 `True`。不要交替使用 `--extra ocr` 与 `--extra ocr-gpu` 启动，否则 uv 会切换 Paddle 版本。

首次使用某个 OCR 模型会自动将其下载到 `OCR_CACHE_HOME`。

## 配置项

见 `.env.example`。常用：

| 变量 | 说明 |
|---|---|
| `DATABASE_URL` | 数据库连接串（SQLite / MySQL / PostgreSQL） |
| `LLM_API_KEY` / `LLM_MODEL` | 默认模型服务的密钥与模型（默认 DeepSeek `deepseek-flash`；网页设置优先） |
| `OCR_MODE` | `mcp`（真实）或 `fake`（演示/测试） |
| `OCR_PYTHON` | OCR 解释器路径；**留空 = 主环境 `sys.executable`（推荐）** |
| `OCR_MODEL` | 默认 OCR 模型：`PP-OCRv6` / `PaddleOCR-VL-1.6`（网页设置优先） |
| `OCR_CACHE_HOME` | Paddle 模型缓存目录（必须是 ASCII 路径） |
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

[架构说明](docs/architecture.md) · [故障排查](docs/troubleshooting.md) · [API 契约](docs/api-contract.md)
