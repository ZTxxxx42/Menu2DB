# 故障排查

本文按故障域组织：先判断是本地 OCR、模型服务、识别流程、数据库还是运行环境问题。命令默认在项目根目录执行。修改 `.env` 后需要重启服务；网页「模型设置」保存的结构化模型与 OCR 模型即时生效，其中 OCR 保存后会重建会话，无需重启。

## 1. 本地 OCR（PaddleOCR MCP）

本地 OCR 由主进程通过 stdio 启动 `paddleocr_mcp` 子进程，不占用网络端口。启动、识别和解析任一环节失败，都会体现在接口响应或页面 `error` 字段中。

### 1.1 Python 版本不匹配

**现象**：`uv sync --extra ocr` 解析依赖失败，或装不上 `paddleocr-mcp` / PaddlePaddle 相关 wheel。

**原因**：项目通过 `.python-version` pin 到 Python 3.13；`pyproject.toml` 声明 `requires-python >= 3.12` 只是为了让解析器接受，PaddleOCR 当前最高支持到 3.13。使用 3.14 及以上版本通常没有可用的 PaddlePaddle wheel。

**处理**：

```bash
uv python pin 3.13
uv sync --extra ocr
uv run python --version
```

### 1.2 没有安装 OCR 可选依赖

`paddleocr-mcp` 位于可选依赖组 `ocr` 中，基础 `uv sync` 不会安装。默认 `OCR_MODE=mcp`，缺少该依赖时：

- 服务仍可启动，但识别接口在启动任务前返回 400 `ocr_unavailable`；
- 页面不会进入 `running`，也不会产生 OCR 结果。

**处理**：

```bash
uv sync --extra ocr
uv run python -c "import paddleocr_mcp, mcp; print('ocr ok')"
```

- `OCR_PYTHON` 留空时使用当前解释器（推荐）。如果填了其他 Python 路径，该环境也必须安装 `paddleocr-mcp`，可用同一个 `-c "import paddleocr_mcp"` 检查。
- 程序会缓存「OCR 解释器是否含 `paddleocr_mcp`」的检查结果；安装依赖后需重启服务。
- `OCR_MODE=fake` 只用于演示和测试（`FakeOcrProvider` 返回夹具），不会执行真实 OCR。

### 1.3 页面提示「本地 OCR 未就绪」，但之前安装过

**原因**：`paddleocr-mcp` 是可选依赖。启动时如果只运行 `uv run menu2db`，uv 会按基础依赖同步环境，可能把 OCR 相关包移除；`OCR_PYTHON` 留空时，服务检查的正是这个主环境。

**处理**：

```bash
uv sync --extra ocr
uv run --extra ocr menu2db
```

启动命令也要带 `--extra ocr`，不要只在安装时带。重启后刷新页面，`/api/config` 中 `ocr.available` 应为 `true`。可用下面的命令确认主环境：

```bash
uv run --extra ocr python -c "import paddleocr_mcp; print('ocr ok')"
```

### 1.4 `OCR_CACHE_HOME` 不是 ASCII 路径

**现象**：Paddle 推理引擎初始化失败，或 OCR 子进程启动后立即退出。`C:\Users\<中文用户名>\...` 这类路径最容易触发。

**原因**：Paddle C++ 推理层对非 ASCII 路径处理不完整。服务会把 `OCR_CACHE_HOME` 转成子进程环境变量 `PADDLE_PDX_CACHE_HOME`。

**处理**：把 `OCR_CACHE_HOME` 改成纯英文、可写路径后重启：

```dotenv
OCR_CACHE_HOME=C:/pdx_models
```

- 目录不存在时会尝试创建；创建失败只记录 warning，后续子进程仍可能失败，因此要确保路径可写。
- 也可在「OCR 引擎」的下载区填写缓存目录，点击下载时写入 `data/ocr_settings.json`，覆盖 `OCR_CACHE_HOME`。该目录同样必须是纯英文、可写路径，否则 Paddle 仍会报错。
- 首次运行会把所选模型（示例配置为 PP-OCRv6）下载到该目录，后续启动复用缓存。

### 1.5 `OCR_DISABLE_MKLDNN`

PaddlePaddle 3.3.x 与 oneDNN 在部分 CPU 上存在算子问题。`OCR_DISABLE_MKLDNN=true`（默认）时，服务向 OCR 子进程设置：

```text
PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT=0
```

如果 OCR 子进程出现与 oneDNN / CPU 算子相关的崩溃或异常，保持该值为 `true`。只有确认当前 CPU 与 PaddlePaddle 版本组合稳定时，才考虑改为 `false`。修改后需重启服务。

### 1.6 首次模型下载慢或启动超时

**现象**：第一次识别很慢，页面报「OCR 服务启动超时（300 秒）」；之后恢复正常。

**原因**：首次 OCR 需要把所选模型下载到 `OCR_CACHE_HOME`（示例配置为 PP-OCRv6，首次使用时自动下载；PaddleOCR-VL-1.6 约 1.9GB，可在网页「OCR 引擎」弹窗一键下载或手动下载，识别时不会触发）。下载耗时取决于网络，默认 `OCR_TIMEOUT_SECONDS=300` 可能不够。

**处理**：

1. 确认 `OCR_CACHE_HOME` 可写、磁盘空间充足、网络可访问模型下载源。
2. 临时提高超时（允许范围 10–1800 秒），例如 `OCR_TIMEOUT_SECONDS=900`，重启后重试。
3. PP-OCRv6 成功识别一页后模型会缓存，后续启动通常明显加快；也可在选中 PP-OCRv6 后的下载区一键预下载（约 320MB），避免首次识别等待。`PaddleOCR-VL-1.6` 不会在识别时自动下载：可在选中该引擎后的下载区一键下载（目标目录须纯英文可写），也可按 README「OCR 引擎」段的命令行方式把权重放入 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`，否则识别直接报「模型未下载」。
4. PP-OCRv6 的 `OCR_MODEL` 只允许 `PP-OCRv6`；`PaddleOCR-VL-1.6` 及其他 OCR 引擎在网页「OCR 引擎」中选择。

### 1.7 OCR 引擎配置

网页「OCR 引擎」可独立选择：

- **PP-OCRv6**：默认，本地 PaddleOCR MCP。
- **自定义 OpenAI 兼容 OCR**：填 Base URL、模型名，Key 可选。
- **PaddleOCR-VL-1.6**：已接入，与 PP-OCRv6 共用本地 PaddleOCR MCP，通过 `paddleocr_vl` 工具返回 Markdown 文本行（无 bbox/置信度）。约 1.9GB 模型可在选中该引擎后的下载区一键下载并指定缓存目录；也可按 README「OCR 引擎」段的命令行方式下载到 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`。缓存目录必须是纯英文可写路径。未缓存时设置页显示「未检测到」，识别直接报错，不会静默下载。下载完成后重新打开设置页即变为可用。CPU 可运行但较慢，NVIDIA GPU 明显更快（`--extra ocr-gpu`）。当前集成未启用方向校正/去扭曲，严重倾斜或倒置的手机照片识别效果可能不如 PP-OCRv6；建议先摆正图片，或该场景继续用 PP-OCRv6。该引擎仅用于 `ocr_llm` / `dual`，`vlm` 模式不受影响。「测试连接」会同时检查 MCP 环境与模型权重：模型未缓存时返回 `ok:false`，并提示一键下载或手动放入缓存目录。
- **Qwen3-VL / DeepSeek-OCR**：需先安装 Ollama，并执行 `ollama pull qwen3-vl:8b` 或 `ollama pull deepseek-ocr:3b`。

配置保存到本机 `data/ocr_settings.json`，切换后无需重启；密钥不回显。选择云端/自定义视觉 OCR 时，图片会发送到对应服务。

有 NVIDIA 显卡时 PP-OCRv6 可使用 GPU 版：

```powershell
uv sync --extra ocr-gpu
uv run --extra ocr-gpu menu2db
```

首次安装会下载数 GB 的 CUDA/cuDNN 依赖；若下载长时间无进展，检查网络后重试。可用 `uv run --extra ocr-gpu python -c "import paddle; print(paddle.device.is_compiled_with_cuda())"` 验证输出 `True`。若使用 `OCR_MODE=fake`，演示模式不加载真实 OCR 模型。

### 1.8 MCP 子进程启动失败

先看返回位置和错误码：

| 现象 | 含义 | 检查点 |
|---|---|---|
| 识别接口直接返回 400 `ocr_unavailable` | 任务未启动，`ocr_available()` 判定不可用 | `OCR_MODE` 是否为 `mcp`；当前解释器是否装了 `mcp` 与 `paddleocr_mcp`；`OCR_PYTHON` 是否指向有效解释器 |
| 页面 `error` 为「OCR 服务不可用：...」 | 子进程已尝试启动但初始化失败 | 终端日志中的底层异常；缓存路径；模型名；解释器依赖 |
| 页面 `error` 为「OCR 服务启动超时（300 秒）」 | 初始化超过 `OCR_TIMEOUT_SECONDS` | 首次模型下载；网络；提高超时 |
| 页面 `error` 为「OCR 识别超时（300 秒）」 | 单次工具调用超时 | 图片过大、CPU 较慢；提高超时或压缩图片 |
| 页面 `error` 包含「OCR 返回内容不是合法 JSON」/「OCR 服务未返回文本内容」 | MCP 返回结构异常或版本不兼容 | `paddleocr-mcp` 版本（要求 `>=0.8.5`）；终端日志 |

排查顺序：

1. 确认 `OCR_MODE=mcp`。
2. 确认 `OCR_PYTHON` 留空或指向已安装 `paddleocr-mcp` 的 Python 3.13 环境。
3. 确认 `OCR_CACHE_HOME` 是 ASCII 且可写。
4. 确认 `OCR_MODEL` 拼写正确。
5. 重启服务后重试单页；页面重试会重新建立 MCP 会话，单页内部最多尝试两次。
6. 查看启动服务的终端输出：OCR 失败以 warning 记录，未预期异常会带堆栈。

### 1.9 模型下载与缓存位置

在网页「OCR 引擎」中选中 PP-OCRv6 或 PaddleOCR-VL-1.6 后，该引擎选项内会显示独立的下载区：填写纯英文、可写的目标目录，点击即可一键下载；目录在点击下载时保存到 `data/ocr_settings.json`，覆盖 `OCR_CACHE_HOME`。已下载的模型显示「已下载」。

模型默认位于 `OCR_CACHE_HOME/official_models` 下：

- **PP-OCRv6**：由检测、识别、预处理等 6 个模型目录组成，合计约 320MB；未预下载时首次识别会自动下载。
- **PaddleOCR-VL-1.6**：位于 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`，约 1.9GB；识别时不会自动下载，需先在下载区或命令行完成下载。

当前界面不提供打开文件夹或一键迁移入口。需要把模型移到新磁盘时，可手动操作：

1. 停止正在进行的识别与下载，并关闭服务。
2. 把旧 `OCR_CACHE_HOME/official_models` 整个复制到新目录。
3. 在 `.env` 中将 `OCR_CACHE_HOME` 改为新目录（或下次在下载区选择同一目录）。
4. 重启服务，确认模型显示「已下载」。

缓存目录必须是纯英文可写路径；含中文用户名等非 ASCII 字符会导致 Paddle 推理引擎初始化失败或 OCR 子进程启动后退出，手动迁移时同样受此限制。

### 1.10 GPU 选项不可用 / 切换后仍用 CPU

**现象**：OCR 引擎设置中的「运行设备」无法选择 GPU，或切换到 GPU 并保存后仍在使用 CPU。

**排查**：

1. 确认安装时勾选了 GPU 组件：`uv sync --extra ocr-gpu`，或使用启动器安装界面勾选 GPU。仅安装 `--extra ocr` 时只有 CPU 运行时，GPU 不可用。
2. 查看 `GET /api/settings/ocr` 的 `runtime` 与 `devices[]`：GPU 的 `available=false` 表示当前安装未包含 GPU 组件；`runtime=cpu` 表示进程仍加载 CPU 运行时。
3. 首次从 CPU 切换到 GPU 后，`PUT /api/settings/ocr` 会返回 `restart_required=true` 和 `restart_message`。此时需重启 Menu2DB，由启动器加载 GPU 运行时；重启后 `runtime` 应为 `gpu`。同一运行时内 CPU / GPU 可热切换，无需再次重启。
4. 检查 NVIDIA 驱动正常：`uv run --extra ocr-gpu python -c "import paddle; print(paddle.device.is_compiled_with_cuda())"` 应输出 `True`。
5. 不要交替使用 `--extra ocr` 与 `--extra ocr-gpu` 启动，否则 uv 会切换 Paddle 版本，影响运行时判断。

设备选择保存在 `data/ocr_settings.json`。默认「自动」交给 Paddle 选择；需要强制 CPU 时在设备中选择「CPU」。

## 2. 大模型配置（DeepSeek / 通义 / GLM / Ollama 等）

### 2.1 配置来源与优先级

- `.env` 提供默认值：`LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`。
- 网页「模型设置」保存到 `data/llm_settings.json`，其 provider、model、base_url、api_key 优先于 `.env`。
- `.env` 修改需要重启；网页保存的配置在后续识别调用中重新读取，不需要重启。
- `/api/config` 只返回是否已配置、当前 provider/model/base_url 与预设能力，**不返回 Key**。

**注意**：保存设置时 `api_key` 为空表示「保留已有 Key」。从一个厂商切换到另一个厂商时，如果 Key 输入框留空，会沿用旧的 Key，常见表现是新厂商返回 401/403。切换厂商时应显式填写新 Key。

### 2.2 `llm_not_configured`

**现象**：识别或重新结构化接口返回 400，`code=llm_not_configured`，消息类似「大模型未配置完整：API Key，请在设置页填写后重试」。

**原因**：当前有效配置缺少模型名、Base URL 或必需的 API Key。Ollama 与部分自定义网关不要求 Key，但仍要求模型名和 Base URL。

**处理**：

1. 打开网页「模型设置」，选择厂商、填写模型与 Key，点击「测试连接」。
2. 或编辑 `.env` 中的 `LLM_*` 后重启。
3. 重新发起识别。上传本身不需要模型 Key，未配置时仍可上传、查看与导出已有批次。

### 2.3 `vision_not_supported`

**现象**：选择 `vlm` 或 `dual` 时返回 400 `vision_not_supported`，消息提示当前模型不支持视觉输入。

**原因**：当前 provider/model 被判定为不支持图片输入。判定来源：

- 预设中的 `vision_models`，例如 `glm-4v`、`gpt-5`、`claude-sonnet-5-5`、`qwen2.5vl:7b`、`deepseek-flash`；通义等厂商的具体视觉型号以服务商实际返回与模型能力为准；
- 模型名启发式：包含 `vl`、`vision`、`4v`、`gpt-5`、`claude`、`gemini`、`llava` 等；
- `custom` provider 只要模型名非空就视为支持视觉，但实际能力由自定义网关决定。

**处理**：

- 切换到支持视觉的模型，或改用 `ocr_llm` 模式；
- 不要仅靠模型名「看起来像视觉模型」来判断；自定义网关必须真的接受 `image_url` 内容。

### 2.4 测试连接失败

网页「模型设置」的「测试连接」，或 `POST /api/settings/llm/test`，会发一次最小请求：不重试，超时取 `min(30 秒, LLM_TIMEOUT_SECONDS)`；失败也返回 HTTP 200，body 为 `{ok: false, message}`。

| 返回信息 | 常见原因 | 处理 |
|---|---|---|
| 鉴权失败（HTTP 401/403） | Key 错误、过期、复制时带空格 | 重新填写 Key；确认没有把上一家的 Key 留用 |
| 请求失败（HTTP 404） | Base URL 路径不对、模型名不存在 | OpenAI 兼容协议会在 Base URL 后追加 `/chat/completions`，Base URL 应包含版本前缀（如 `https://api.deepseek.com`、`https://dashscope.aliyuncs.com/compatible-mode/v1`） |
| HTTP 429 / 5xx | 限流、额度不足、服务端故障 | 稍后重试；检查账户额度 |
| 请求超时 / 网络错误 | 代理、防火墙、服务不可达 | 检查网络与 `LLM_BASE_URL`；本机 Ollama 确认服务已启动 |
| 请求失败（HTTP 400）且提示 `response_format` | 该网关不支持 JSON 模式 | 对 OpenAI 兼容服务可设 `LLM_JSON_MODE=false` 后重启再试 |

### 2.5 DeepSeek 配置

`.env` 示例（不要提交真实 Key）：

```dotenv
LLM_PROVIDER=deepseek
LLM_BASE_URL=https://api.deepseek.com
LLM_API_KEY=你的Key
LLM_MODEL=deepseek-flash
```

也可以在网页「模型设置」选择 DeepSeek 并填写。保存后先测试连接，再上传识别。按当前预设，`deepseek-flash` 被标记为支持视觉；如果服务端实际能力发生变化，以测试和识别结果为准。

### 2.6 Ollama 本地配置

1. 启动 Ollama 服务（默认 `http://127.0.0.1:11434`）。
2. 拉取模型：
   - 文本结构化：`ollama pull qwen2.5:7b`
   - 视觉直读：`ollama pull qwen2.5vl:7b`
3. 网页「模型设置」选择 Ollama，Base URL 保持 `http://127.0.0.1:11434/v1`，模型名填实际 tag（如 `qwen2.5:7b`），不需要 API Key。
4. 测试连接；使用 `ocr_llm` 时选文本模型，使用 `vlm` / `dual` 时选视觉模型。

常见问题：连接被拒绝通常是 Ollama 未启动或端口被改；模型名带错 tag 会返回 404。

### 2.7 内置 provider 对照

| provider | 默认 Base URL | 预设模型（文本） | 预设视觉模型 | 需要 Key |
|---|---|---|---|---|
| `deepseek` | `https://api.deepseek.com` | `deepseek-flash`、`deepseek-v4-pro` | `deepseek-flash` | 是 |
| `qwen` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen4-max`、`qwen3.7-plus`、`qwen3.8-flash` | 以服务商实际返回的视觉型号为准 | 是 |
| `zhipu` | `https://open.bigmodel.cn/api/paas/v4` | `glm-4.5`、`glm-4-plus` | `glm-4v` | 是 |
| `moonshot` | `https://api.moonshot.cn/v1` | `kimi-k3`、`kimi-k3.1-pro` | 无 | 是 |
| `openai` | `https://api.openai.com/v1` | `gpt-5`、`gpt-5-mini` | `gpt-5`、`gpt-5-mini` | 是 |
| `ollama` | `http://127.0.0.1:11434/v1` | `qwen2.5:7b` | `qwen2.5vl:7b` | 否 |
| `anthropic` | `https://api.anthropic.com` | `claude-sonnet-5-5` | `claude-sonnet-5-5` | 是 |
| `custom` | 自行填写 | 任意 | 任意（网关需支持） | 否（可填） |

模型名可在预设基础上手输任意值；`custom` 用于任意 OpenAI 兼容网关，必须填写 Base URL。

## 3. 识别失败、冲突与告警

### 3.1 接口错误码

| 错误码 | HTTP | 触发条件 | 处理 |
|---|---|---|---|
| `ocr_unavailable` | 400 | 模式为 `ocr_llm` / `dual`，但本地 OCR 不可用 | 按第 1 节检查；或临时改用 `vlm` |
| `llm_not_configured` | 400 | 模型配置不完整 | 按 2.2 配置 |
| `vision_not_supported` | 400 | `vlm` / `dual` 但模型不支持视觉 | 换视觉模型或改 `ocr_llm` |
| `no_ocr_data` | 409 | 重新结构化时没有 `raw_ocr`，或对 `vlm` 批次重新结构化 | 先正常识别一次；`vlm` 请改用重新识别 |
| `edited_rows_present` | 409 | 单页或显式指定页含人工修改的草稿行，或所选页全部被跳过，且未传 `force` | 确认要覆盖时传 `force=true`；未指定页的批次级识别默认跳过含人工修改的页 |
| `job_running` | 409 | 批次已有识别任务 | 等待任务结束 |
| `batch_confirmed` | 409 | 批次已确认，仍尝试识别/结构化 | 已确认批次为只读；需要修改时新建批次 |
| `invalid_extract_mode` | 400 | 模式不是 `ocr_llm` / `vlm` / `dual` | 检查请求参数或上传页选项 |
| `confirm_blocked` | 409 | 未勾选已核对、没有草稿行、存在 `error` 告警 | 修复 `details.problem_rows` 中的行；勾选核对后再确认 |
| `batch_not_confirmed` | 409 | 导出未确认批次 | 先确认入库再导出 |

### 3.2 页面失败信息

页面 `failed` 时，`pages.error` 会保留可读原因，常见包括：

- 「上次识别被中断」：服务重启时把残留 `running` 页置为失败，重试即可。
- 「OCR 服务不可用：...」「OCR 服务启动超时（300 秒）」：见 1.6。
- 「双读均失败：OCR+文本模型：...；视觉模型：...」：两路都失败，按两段错误分别排查。
- 「模型输出被截断（finish_reason=length）」或 Anthropic 的 `max_tokens`：单页行数过多或长图，拆分后重试。

失败页只写入 `status` 与 `error`，不会保存本次失败的模型原始返回；OCR 已成功但结构化失败时，`raw_ocr` 会在调用模型前落库，可优先尝试「重新结构化」，避免重复 OCR。模型调用本身失败则仍需重试。

### 3.3 双读告警含义

| 告警 | 级别 | 含义 | 建议 |
|---|---|---|---|
| `dual_read_conflict` | warn | 两路都识别到该行，但价格（按分比较）不一致；系统保留 OCR+文本模型结果并降低置信度 | 对照原图确认价格；必要时手动修改 |
| `dual_read_single` | warn | 只有一路识别到该行，另一路漏行或该路失败 | 确认是否漏行；补行或删除 |
| `model_price_mismatch` | warn | 模型给出的数字与规范化 `price_text` 的规则解析不一致，已采用规则结果 | 对照原图核对价格 |
| `low_confidence` | warn | 模型置信度低于 0.6 | 重点核对 |
| `merged_cell` / `shared_price` | warn | 合并单元格或一个价格覆盖多个规格 | 确认价格适用范围 |
| `unreadable` / `blurry_region` | warn | 文字不清晰或局部模糊 | 对照原图 |
| `duplicate_possible` / `price_conflict` | warn | 疑似重复行或同名不同价 | 核对后去重/改价 |

### 3.4 阻止确认的 error 告警

以下告警会阻止确认入库，必须在表格中修复：`name_missing`、`price_missing`、`price_unparsed`、`invalid_range`、`negative_price`、`not_a_price`（例如把折扣当成价格）。`warn` 与 `info` 不阻止确认，但确认前应逐项核对。

## 4. 数据库

### 4.1 配置来源

应用自身存储通过 `.env` 的 `DATABASE_URL` 配置，默认 SQLite `data/menu2db.db`。不再提供网页运行时切换数据库。

| 数据库 | 说明 |
|---|---|
| SQLite（默认） | `data/menu2db.db`；.db 可直接交付 |
| MySQL / MariaDB | 使用 `pymysql` 驱动，已随项目安装 |
| PostgreSQL | 使用 `psycopg` 驱动，已随项目安装 |

SQLite 连接会启用 `WAL`、`synchronous=NORMAL`、`foreign_keys=ON`、`busy_timeout=5000`。

### 4.2 首次连接与建表

- 应用启动时执行 `create_all`，只创建缺失的表；MySQL / PostgreSQL 需要先手动创建数据库和账号（SQLite 文件会按路径自动创建）。
- 启动时还会执行有限的旧库兼容：为已有表补 `pages.raw_ocr`、`pages.raw_secondary`、`pages.extract_mode`、`batches.extract_mode` 四列。

### 4.3 常见错误

| 现象 | 常见原因 | 处理 |
|---|---|---|
| `unable to open database file` | SQLite 路径所在目录不存在或不可写 | 使用可写的绝对路径；确认 `DATA_DIR` 与 SQLite 文件目录权限 |
| `database is locked` | 多个进程写同一 SQLite 文件，或外部工具长事务 | 只运行一个应用实例；关闭占用该文件的工具；已有 WAL 与 5 秒 busy timeout |
| `Access denied for user` | 用户名/密码/授权错误 | 检查连接串中的账号与数据库授权 |
| `Unknown database` | 目标数据库尚未创建 | 先创建数据库，再启动应用 |
| 连接被拒绝 / 无法连接 | 主机、端口、服务未启动、防火墙 | 确认数据库服务与端口；检查连接串 |
| `No module named 'pymysql'` / `'psycopg'` | 依赖未安装或环境不一致 | 在项目环境执行 `uv sync` |

### 4.4 导入交付包

确认批次后下载 `menu2db-batch-<id>-delivery.zip`。包内只有一张业务表 `items`（无外键、无其他表），`manifest.json` 的 `table_counts` 也只有 `items`：

```bash
sqlite3 target.db < sql/full-sqlite.sql
mysql -u user -p target_db < sql/full-mysql.sql
psql -d target_db -f sql/full-postgresql.sql
```

也可直接使用包内 `menu2db-batch-<id>.db`。目标库只需先创建为空库，脚本会建 `items` 表并写入该批次数据。`data/items.csv` / `data/items.xlsx` 是同一份数据的表格版，列为分类、名称、规格、价格（原「价格原文」）、价格(元)、最低价(元)、最高价(元)、价格类型、单位、币种、备注、来源页码与 `extra.*` 扩展列，不含「置信度」。

旧版交付包会带出 `batches`、`pages`、`categories`、`draft_items` 等内部表。若目标库导入过旧版包，建议删除旧表或换空库后重新导入新版 `full-*.sql`，避免残留内部表与旧结构影响查询。

### 4.5 没有迁移框架

项目没有 Alembic 等迁移工具：

- `create_all` 不会修改已有表的列类型，也不会删除列；除上述四个兼容列外，结构变更需要手工迁移。
- 交付包中的 SQL 只面向空库导入，不包含合并进非空库或迁移旧版交付包结构的逻辑。
- 已确认批次除交付包外，仍可按需使用单格式导出接口。
- 手工备份 SQLite 时建议先停止服务，连同 `-wal` / `-shm` 文件一起备份。

## 5. 隐私与安全

### 5.1 监听范围与鉴权

- 默认 `APP_HOST=127.0.0.1`，只监听本机回环地址。
- 没有登录、权限、API Key 鉴权，也没有 CSRF token 或 CORS 中间件；接口安全依赖「只在本机访问」和浏览器同源策略。
- 不要把 `APP_HOST` 改为 `0.0.0.0` 后直接暴露公网。若确需远程访问，应在反向代理层增加 TLS、身份认证、访问控制和 CSRF 防护。

### 5.2 图片与文本的去向

| 模式 | 页面图片 | OCR 文本 | 说明 |
|---|---|---|---|
| `ocr_llm` | 留在本机，仅交给本地 PaddleOCR | 发送给所选模型服务 | 默认模式；隐私与成本优先 |
| `vlm` | 发送给所选模型服务 | 不经过 OCR | 复杂版式/手写场景 |
| `dual` | 发送给所选模型服务（视觉那路） | 发送给所选模型服务（文本那路） | 成本约 2 倍 |

`data/` 目录同时包含原图、处理后图片和数据库，属于敏感数据；`.gitignore` 已忽略 `data/`、`.env` 与 `samples/` 中的真实样例。

### 5.3 Key 存储位置

- 网页保存的 Key：`data/llm_settings.json`，明文 JSON，仅本地。
- 环境变量方式：`.env` 中的 `LLM_API_KEY`。
- 两者都被 `.gitignore` 忽略；API 只返回是否已配置，不回显 Key；代码不把 Key 写入日志。
- 未做额外的静态加密；请依赖操作系统账户权限保护项目目录，不要把 `data/llm_settings.json` 或 `.env` 发给他人。

## 6. 常见运行问题

### 6.1 端口被占用

默认端口 8000。启动时报地址已被使用：

1. 在 `.env` 中改 `APP_PORT`（如 `8001`），重启服务。
2. Windows 下查看占用：`netstat -ano | findstr :8000`，再按 PID 结束对应进程。
3. 不要同时启动多个实例指向同一个 SQLite 文件，避免锁竞争和任务状态不一致。

### 6.2 `data` 目录权限或路径问题

- 启动时会创建 `DATA_DIR`、`data/batches` 以及 SQLite 文件所在目录。
- 若出现 `PermissionError`（Windows 常见 `[WinError 5]`），把 `DATA_DIR` 和 `DATABASE_URL` 改到可写目录，例如项目外的独立数据盘；两者应指向同一套数据位置。
- SQLite 使用相对路径时，以启动进程的工作目录为基准；建议从项目根目录启动，或使用绝对路径。
- 批次文件在 `data/batches/<batch_id>/`，删除批次时目录清理是尽力而为，失败只记录日志。

### 6.3 日志在哪里

- 没有日志文件，也没有日志轮转配置；应用与 uvicorn 的输出都在启动服务的终端（stdout/stderr）。
- 重点查看 uvicorn 的访问/错误日志，以及应用产生的 warning 与异常堆栈；接口返回 500 `internal_error` 时，终端里应有对应的「未处理异常」记录。
- 如需留存，请在操作系统层面重定向启动命令的输出；不要依赖应用内日志文件。

### 6.4 上传失败

| 错误码 | 含义 | 处理 |
|---|---|---|
| `empty_file` | 文件内容为空 | 重新选择文件 |
| `unsupported_file_type` | 不是 PNG / JPEG / WebP / PDF | 转换格式后再上传 |
| `invalid_image` | 图片无法解码 | 重新导出图片；避免损坏文件 |
| `invalid_pdf` | PDF 无法打开或没有可渲染页 | 检查 PDF 是否加密/损坏 |
| `pdf_too_many_pages` | 超过 `MAX_PDF_PAGES`（默认 30） | 拆分 PDF，或调整上限后重启 |
| `file_too_large` | 超过 `MAX_UPLOAD_MB`（默认 20 MB） | 压缩图片或拆分文件 |

### 6.5 识别结果被截断

模型返回截断时，该页会失败，错误信息提示拆分或减少行数：

- OpenAI 兼容协议看 `finish_reason=length`；
- Anthropic 看 `stop_reason=max_tokens`。

处理：把长图按空白行切块后分页上传，或减少单页商品行数。当前没有自动长图切分开关，切图需要人工完成。

### 6.6 自检命令

```bash
uv run pytest -q          # 离网测试（FakeOCR + FakeLLM）
uv run ruff check src     # 静态检查
uv run python -c "from menu2db.config import get_settings as s; c=s(); print(c.ocr_mode, c.ocr_python, c.ocr_cache_home, c.database_url)"
```

最后一条用于确认当前进程读到的 OCR 与数据库配置；`.env` 改动后需重启才会反映到服务。
