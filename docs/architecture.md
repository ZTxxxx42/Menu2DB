# 架构说明

本文描述 Menu2DB 的模块边界、识别流程、数据模型与关键设计决策，面向需要维护、排障或扩展本项目的开发者。接口字段、端点和错误码以 [API 契约](api-contract.md) 为准。

## 1. 系统概览

Menu2DB 是一个单进程、本地运行的 FastAPI 应用。浏览器上传价目表图片或 PDF 后，服务端完成预处理、OCR/模型识别、规则校验，生成可编辑的草稿行；用户在「左原图、右表格」界面逐项核对后，才在事务中写入正式表 `items`。默认只监听 `127.0.0.1`，不做多用户与鉴权。

### 1.1 模块边界

| 模块 | 主要文件 | 职责 | 边界与约束 |
|---|---|---|---|
| Web / API | `src/menu2db/api.py`、`templates/`、`static/` | 上传页、校对页、全部 `/api` 端点、DTO 组装、统一错误 JSON | FastAPI + Jinja2 + 原生 JS，无前端构建链；同步路由，不引入 async SQLAlchemy |
| 上传与图像 | `src/menu2db/imaging.py` | 内容嗅探（PNG/JPEG/WebP/PDF）、EXIF 转正、PDF 逐页渲染、长边压缩、UUID 落盘、sha256、按需缩放与 ETag | 只接受可解码的图片和 PDF；PDF 一律渲染成图，不抽取文本层 |
| 识别编排 | `src/menu2db/pipeline.py` | 识别模式选择、进程内 Job 注册表、线程池调度、单页识别、草稿写入、告警重算、确认入库、启动恢复 | 单批次同时只允许一个识别任务；网络调用期间不持有数据库事务 |
| 本地 OCR | `src/menu2db/ocr.py` | PaddleOCR 官方 MCP（stdio）客户端；后台线程持有事件循环，对外提供同步 `ocr_image()`；常驻 Provider 的关闭与重建；`FakeOcrProvider` 用于测试 | OCR 子进程通过 data URL 接收图片；`ocr_llm` 只把 OCR 文本发给模型，`vlm` / `dual` 的图片由编排层另行发送 |
| 结构化模型与运行时设置 | `src/menu2db/llm.py`、`src/menu2db/prompts.py` | Provider 预设与工厂、OpenAI 兼容 / Anthropic 协议、结构化与 OCR 设置持久化、重试、JSON 校验与一次修复调用、提示词与版本号 | 不引入厂商 SDK；密钥不写日志、不经 API 返回 |
| 规则与契约 | `src/menu2db/normalize.py`、`src/menu2db/schemas.py` | 纯函数规则层：文本/分类/单位归一、价格解析为分、去重/冲突/异常检测、告警分级；严格 Pydantic 提取契约与 API DTO | 规则结果优先于模型给出的数字字段 |
| 存储 | `src/menu2db/db.py`、`src/menu2db/models.py` | SQLAlchemy 2.x 引擎/会话、5 张 ORM 表、SQLite PRAGMA、`create_all` 与有限的加列兼容 | 通用 SQL 类型，面向 SQLite / MySQL / PostgreSQL；无迁移框架 |
| 导出 | `src/menu2db/exporters.py`、`src/menu2db/delivery.py` | 仅对已确认批次导出 CSV / JSON / XLSX 与交付包；交付包只含单表 `items`；`extra` 字段拍平为列 | CSV 使用 `utf-8-sig`；未确认批次返回 409 |

依赖方向大致为：`api` → `pipeline` → (`ocr`、`llm`、`normalize`、`models`/`db`)；`imaging` 与 `exporters` 作为独立工具模块被调用，不反向依赖上层。

### 1.2 运行形态

- 默认 `RECOGNITION_MODE=background`：识别任务提交到线程池，页面并发受 `LLM_CONCURRENCY` 控制；前端每 1.5 秒轮询批次详情。
- `RECOGNITION_MODE=inline` 时同步执行，接口仍返回 `{job}`，便于测试。
- 识别进度保存在进程内 `JobRegistry`，不落库；服务重启后，残留的 `running` 页会被置为 `failed`，`recognizing` 批次恢复为 `ready`。
- 数据库写入通过 `_DB_WRITE_LOCK` 串行化；OCR 与模型请求在事务外执行，避免长事务占用连接。

## 2. 端到端流程

```mermaid
flowchart TD
    A["上传：图片 / 截图 / PDF"] --> B["预处理：类型嗅探、EXIF 转正、PDF 逐页渲染、长边压缩、UUID 落盘"]
    B --> C{"批次识别模式"}
    C -->|ocr_llm| D["本地 PaddleOCR MCP：文字行 + 置信度 + bbox"]
    D --> E["文本模型结构化：严格 JSON 契约"]
    C -->|vlm| F["视觉模型直读图片"]
    C -->|dual| G["本地 PaddleOCR MCP"]
    C -->|dual| H["视觉模型直读图片"]
    G --> I["文本模型结构化"]
    E --> J["规则校验：价格解析为分、分类归一、重复/异常/冲突告警"]
    I --> J
    F --> J
    H --> J
    J --> K["写入草稿 draft_items：低置信/冲突行高亮"]
    K --> L["人工校对：左原图 / 右表格，可增删改"]
    L --> M{"确认入库"}
    M -->|存在 error 或未勾选已核对| L
    M -->|通过| N["事务写入 items，批次置为 confirmed"]
    N --> O["导出 CSV / JSON / XLSX；下载单表 items 交付包"]
```

流程要点：

1. **上传与预处理**：按文件内容而不是扩展名判断类型；PDF 每页渲染为一张图；原图原样保存，另存一份转正、压缩后的 JPEG 供 OCR 和校对页使用。
2. **识别**：批次创建时选择模式，也可在识别请求中覆盖并持久化。`ocr_llm` 先在本地 OCR，再把文字行交给文本模型；`vlm` 直接把图片交给视觉模型；`dual` 两路都跑并合并结果。
3. **规则校验**：模型输出先通过严格契约校验；价格以规范化后的 `price_text` 为准（`38`、`30-40`、`时价`、`免费`），用 `Decimal` 解析后转成整数分；模型/OCR 的原始写法保留在 `raw_json` 中可追溯，规则发现的问题转为分级告警。
4. **人工校对**：草稿行可编辑、可新增（补模型漏行）、可删除（去幻觉行）；编辑后服务端重跑该行规则并返回新告警。
5. **确认入库**：要求勾选「已对照原图逐项核对」且全批无 `error` 级告警；在事务中先删除该批次旧 `items`，再从草稿复制，批次置为 `confirmed`。
6. **导出**：仅已确认批次可导出，保证导出数据与人工校对结果一致；交付包只含业务表 `items`，不导出应用内部表。

「仅重新结构化」是流程旁路：`POST /api/pages/{id}/restructure` 或批次级接口复用已保存的 `pages.raw_ocr`，跳过 OCR，只重新调用文本模型。`vlm` 模式没有 OCR 文本，因此不能重新结构化。

## 3. 数据模型

应用自身数据库有 5 张表，外键均为 `ON DELETE CASCADE`；它们都属于 Menu2DB 内部存储，只有 `items` 会以单表形式进入交付包。图片文件不存数据库，保存在 `data/batches/<batch_id>/`。

```mermaid
erDiagram
    BATCH ||--o{ PAGE : "包含"
    BATCH ||--o{ CATEGORY : "包含"
    BATCH ||--o{ DRAFT_ITEM : "包含"
    BATCH ||--o{ ITEM : "确认后包含"
    PAGE ||--o{ DRAFT_ITEM : "产生"
    CATEGORY ||--o{ DRAFT_ITEM : "归类"
    DRAFT_ITEM ||--o| ITEM : "确认时复制"
    BATCH {
        int id PK
        string title
        string status
        string source_kind
        int page_count
        string extract_mode
        string provider
        string model
        datetime created_at
        datetime confirmed_at
    }
    PAGE {
        int id PK
        int batch_id FK
        int idx
        string status
        int attempts
        string extract_mode
        text raw_ocr
        text raw_response
        text raw_secondary
        text raw_json
        string prompt_version
        string error
    }
    CATEGORY {
        int id PK
        int batch_id FK
        int page_id FK
        string name
        string normalized_name
        int sort_order
    }
    DRAFT_ITEM {
        int id PK
        int batch_id FK
        int page_id FK
        int source_row_index
        int order
        string name
        string spec
        string price_text
        string price_kind
        int price_min_cents
        int price_max_cents
        string currency
        string unit
        float confidence
        text warnings
        text extra
        bool edited
    }
    ITEM {
        int id PK
        int batch_id FK
        int draft_item_id FK
        int source_page_index
        string name
        string price_kind
        int price_min_cents
        int price_max_cents
        string unit
        text extra
    }
```

### 3.1 关键字段

- `batches.extract_mode` / `pages.extract_mode`：记录实际使用的识别模式（`ocr_llm` / `vlm` / `dual`）；批次级是默认值，页面级记录最后一次实际执行值。
- `pages.raw_ocr`：PaddleOCR 结果的 JSON 文本，包含 `text_lines`（文本、置信度、bbox）。重新结构化直接复用该字段。
- `pages.raw_response`：主路结构化模型返回的原始内容（`ocr_llm` 或 `dual` 的 OCR+文本模型那路）。
- `pages.raw_secondary`：仅 `dual` 使用，保存视觉模型那路的原始内容；其他模式为 `null`。
- `pages.raw_json`：通过 Pydantic 契约校验后的提取结果，是草稿重建与追溯的依据。
- `pages.prompt_version`：生成该页结果时的提示词版本号，便于对比不同版本效果。
- `draft_items.source_row_index`：指回当页 `raw_json.rows[i]` 的行号，用于追溯模型原始输出。
- `draft_items.edited`：该行是否被人工修改；未加 `force` 的重新识别会因它被阻止，避免覆盖人工校对。
- `draft_items.price_text`：规范化价格文本，统一为数字形式（`38`、`30-40`、`时价`、`免费`），始终保留；单位与货币分别写入 `unit` / `currency`，起价用 `price_kind=from`；原始写法可在 `pages.raw_json` 中追溯。`price_min_cents` / `price_max_cents` 为解析后的整数分。
- `draft_items.warnings` / `draft_items.extra`：以 JSON 文本存储；`extra` 承载行业特有字段，导出时拍平为列。
- `items`：确认后的正式数据，从草稿复制并保留 `draft_item_id`、`source_page_index` 追溯线索。这是应用内部表；交付包中的 `items` 是另行生成的独立单表，只保留业务字段，不带 `batch_id`、`draft_item_id` 等内部列。

交付包中的 `items` 表无外键、无其他表，字段按序为：`id`、`category_name`、`name`、`spec`、`description`、`price_text`、`price_kind`、`price_min_cents`、`price_max_cents`、`currency`、`unit`、`sort_order`、`extra`、`source_page_index`。其中 `sort_order` 对应应用内部的 `order`；`extra` 以 JSON 文本保存行业扩展字段，导出 CSV/XLSX 时拍平为 `extra.*` 列。

### 3.2 约束与不变量

- 金额一律用**分**（整数）：模型输出的元经 `Decimal` 量化后乘 100；UI 与导出展示时除以 100，保留两位小数。`currency` 默认 `CNY`。
- `price_text` 统一为数字文本：单价 `38`、区间 `30-40`、`时价`、`免费`；单位与货币分别存入 `unit` / `currency`，起价用 `price_kind=from`，不把单位符号写进价格文本。
- 唯一约束：`pages(batch_id, idx)`、`categories(batch_id, normalized_name)`。
- 同一批次内分类按 `normalized_name` 合并，避免同义词产生重复分类。
- 页面状态与批次状态是两套独立状态：批次 `ready` 不代表每一页都成功，失败页会保留 `failed` 与 `error`。
- 确认写入时先删除该批次已有 `items`，再从当前草稿全量复制，避免残留旧行；批次一旦 `confirmed`，后续确认、识别与草稿编辑都会被拒绝。

## 4. 三种识别模式

| 模式 | 调用与依赖 | 图片是否出本机 | 成本 | 版式 / 手写能力 | 主要风险与降级 |
|---|---|---|---|---|---|
| `ocr_llm`（默认） | 本地 PaddleOCR MCP + 1 次文本模型调用 | 否，只有 OCR 文本发给模型 | 低（本地 OCR + 一次文本调用） | 普通清单较好；合并单元格、图文混排、手写较弱 | OCR 错误会传导到结构化；OCR 不可用时无法启动 |
| `vlm` | 1 次视觉模型调用，不依赖本地 OCR | 是 | 中（一次视觉调用） | 复杂版式、合并单元格、手写较强 | 可能漏行或幻觉；必须人工校对 |
| `dual` | 本地 OCR + 文本模型 + 视觉模型，约 2 次模型调用 | 是（视觉那路） | 高（约 2 倍） | 两路互补，冲突可见 | 成本高；单路失败降级为 `dual_read_single` 告警 |

模式选择受模型能力约束：`vlm` / `dual` 要求当前结构化模型支持视觉输入，否则识别接口返回 `vision_not_supported`。前端从 `/api/config` 读取 `extraction` 模式目录与模型的 `supports_vision` 能力，禁用不支持的选项。

## 5. 关键设计决策

### 5.1 默认使用本地 OCR（`ocr_llm`）

**决策**：默认把图片留在本机，用 PaddleOCR MCP 识别文字行，只把文本发给结构化模型。

**理由**：价目表常含未公开价格，隐私与成本优先；文本模型足以处理普通清单；OCR 原始结果落库后还能在不重新识别图片的情况下换模型重跑。

**边界**：复杂版式或手写场景切到 `vlm` / `dual`；此时图片会发给第三方模型服务，README 与界面均需明确提示。

### 5.2 人工校对作为入库门禁

**决策**：不做全自动入库。确认接口要求 `reviewed_all=true`，且全批不存在 `error` 级告警；确认后才在事务中生成 `items`。

**理由**：价格错误代价高，模型可能漏行或错一位数。把「模型输出」与「正式数据」分离为 `draft_items` 与 `items` 两张表，人工修改只影响草稿，确认时一次性固化。

**边界**：`warn` / `info` 不阻止确认，但会显示并计入统计；用户必须主动勾选已核对。已确认批次不能再重新识别。

### 5.3 规则与模型双读交叉校验

**决策**：价格解析以规范化后的 `price_text` 为准，规则结果覆盖模型给出的 `price_min` / `price_max`；不一致时加 `model_price_mismatch`。`dual` 模式再引入视觉模型作为第二读，逐行比对名称、规格与价格。

**理由**：规则是确定性的、可测试的，能拦住「38/48」这类歧义价格和模型数字漂移；双读以较低实现成本暴露模型间分歧，比多模型投票简单。

**边界**：`dual` 冲突时保留 OCR+文本模型结果并降低置信度，标记 `dual_read_conflict`，由人工裁决；单路成功标记 `dual_read_single`。规则不能修复 OCR 本身看错的字。

### 5.4 结构化模型可插拔

**决策**：用 Provider 预设 + 协议适配器抽象模型服务；内置 DeepSeek、通义千问、智谱、Moonshot、OpenAI、Ollama、Anthropic 与自定义 OpenAI 兼容网关。运行时设置保存在 `data/llm_settings.json`，优先于 `.env`。

**理由**：模型迭代快，用户可能已有不同厂商的 Key；OpenAI 兼容协议覆盖大多数服务，Anthropic 单独适配即可。能力标志（`supports_vision`）驱动前端模式选择。

**边界**：不引入厂商 SDK；自定义 provider 需要用户自行保证 Base URL 与模型真实支持的能力；密钥只存本地，API 仅返回脱敏状态。

### 5.5 可配置 OCR 引擎

**决策**：PP-OCRv6 为默认本地引擎；网页「OCR 引擎」可切换 PaddleOCR-VL-1.6 与自定义 OpenAI 兼容 OCR，也提供 Qwen3-VL、DeepSeek-OCR 选项与安装提示；PaddleOCR-VL-1.6 的权重可在弹窗内一键下载，并支持自定义缓存目录。PaddleOCR-VL-1.6 与 PP-OCRv6 共用同一个本地 PaddleOCR MCP 服务，按模型名选择 `paddleocr_vl` 工具。配置存本机 `data/ocr_settings.json`。

**运行时规则**：PP-OCRv6 使用 PaddleOCR MCP；PaddleOCR-VL-1.6 走同一 MCP 的 `paddleocr_vl` 工具，返回 Markdown 文本行（无 bbox/置信度）；其约 1.9GB 模型可在弹窗一键下载或手动放入 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`（`model.safetensors` 缺失时引擎 `available=false`，识别直接报错，不做静默下载），PP-OCRv6 仍由 Paddle 首次使用时自动下载；OpenAI 兼容引擎发送图片到 `/chat/completions`，把返回文本按行转为 `OcrLine`，无 bbox/置信度。PP-OCRv6 方向校正后的 bbox 保留给大模型配对菜名与价格；入库前清空行 bbox，避免校对页按旋转坐标高亮。保存设置后重置常驻 Provider，下次识别生效。模型下载由 OCR 设置模块的后台线程执行，前端通过下载进度接口轮询；启动前校验缓存目录（必须纯英文且可写），同一时间只允许一个下载任务。OCR 设置包含 `device`（`auto` / `cpu` / `gpu`，默认 `auto`），保存到 `data/ocr_settings.json`；启动器通过 `MENU2DB_RUNTIME`（`cpu` / `gpu`）告知进程已加载的运行时，首次切换运行时需要重启，之后在同一运行时内 CPU / GPU 可热切换。简化后的内置前端只使用 `cache_home`、`options` 与 `download`（并通过 `storage.models[].present` 判断模型是否已下载），不展示全量缓存清单或迁移入口；`POST /api/settings/ocr/cache/move` 与 `POST /api/settings/ocr/models/open` 保留为后端兼容接口。

**边界**：PaddleOCR-VL-1.6 已接入，但仅用于 `ocr_llm` / `dual` 的本地文字识别，不影响 `vlm` 模式；当前未启用方向校正/去扭曲（MCP 侧未初始化这些预处理器），严重倾斜或倒置的照片建议先摆正或改用 PP-OCRv6；CPU 可运行但较慢，有 NVIDIA GPU 时使用 `ocr-gpu` extra 明显更快。Qwen3-VL/DeepSeek-OCR 需用户自行安装 Ollama 并下载模型；自定义引擎要求 OpenAI 兼容接口，不直接加载任意 HF 权重。

### 5.6 SQLAlchemy 通用模型与交付包

**决策**：应用默认 SQLite，通过 `DATABASE_URL` 可改用 MySQL / PostgreSQL；核心字段通用，行业差异放入 `extra` JSON。确认后的批次导出交付包，但**只导出业务表 `items`**：该批次单表 `.db`、三种方言的 schema/full SQL、CSV/XLSX 与 manifest。`batches`、`pages`、`categories`、`draft_items` 等应用内部表与 `raw_ocr`、`warnings`、`confidence` 等内部字段只存在于 Menu2DB 自身数据库，不随交付包发出。

**理由**：批次、页面、草稿、正式数据天然是关系模型，需要外键级联与事务；SQLite 零配置适合本地单机。交付包面向业务系统，目标库只需要价目表数据，不应携带识别过程、草稿与应用内部状态；单表无外键也让导入更简单。生产库导入不应要求应用保存目标库密码或在迁移期间锁库，SQL 脚本更适合交付和归档。

**SQL 生成**：由确定性代码按目标数据库方言生成，不调用大模型。各数据库的标识符、自增/序列、布尔/时间与转义规则不同，因此分别生成 SQLite / MySQL / PostgreSQL 脚本；PostgreSQL 在数据后重置序列。

**边界**：明确不支持 MongoDB 等非关系型数据库；没有 Alembic，`create_all` 只建缺失的表。交付包不包含图片、不含应用内部表与内部字段，只用于导入**空库**；不合并进非空库，也不负责迁移旧版交付包的结构。若目标库曾导入旧版包（含内部表），建议重建目标库后再导入。

### 5.7 原始输出留档

**决策**：保存 `raw_ocr`、`raw_response`、`raw_secondary`、`raw_json` 与每行 `source_row_index`。

**理由**：出现价格争议或模型异常时，可以回溯「模型看到了什么、输出了什么、规则如何裁决」，也支持换模型后复用 OCR 结果。

**边界**：只保留每页最近一次成功结果，不建逐次尝试表；重试会累加 `attempts`，成功时覆盖旧结果。失败只更新 `status` 与 `error`，不会保存本次失败的模型原始返回。

## 6. 状态机

### 6.1 批次状态

```mermaid
stateDiagram-v2
    [*] --> draft: 创建批次
    draft --> recognizing: 启动识别
    recognizing --> ready: 任务结束
    recognizing --> ready: 服务重启恢复
    ready --> recognizing: 重新识别
    ready --> confirmed: 确认入库
    draft --> confirmed: 已有草稿并确认
    confirmed --> [*]
```

- `draft`：刚创建，尚无识别任务；若手工补行，也可直接确认。
- `recognizing`：有识别任务运行中；同一批次同时只允许一个任务。
- `ready`：任务结束，允许校对、重试失败页、重新结构化或确认；可能仍含 `failed` 页。
- `confirmed`：终态，禁止重新识别、重新结构化和修改草稿；可导出。

确认的额外条件：至少有一条草稿、没有 `error` 级告警、批次没有运行中的任务、`reviewed_all=true`。

### 6.2 页面状态

```mermaid
stateDiagram-v2
    [*] --> pending: 上传落库
    pending --> running: 开始识别
    running --> ok: 结构化成功
    running --> failed: OCR / 模型 / 契约校验异常
    ok --> running: 重试或重新结构化
    failed --> running: 重试
```

- `pending`：已落盘，等待识别。
- `running`：正在 OCR 或调用模型；每次开始会把 `attempts` 加 1。
- `ok`：已生成草稿并通过规则重算；`error` 为空。
- `failed`：异常信息写入 `error`；本次失败的模型原始返回不落库，此前成功的 `raw_*` 结果保留到下一次成功覆盖。
- 服务启动时，数据库里残留的 `running` 页统一置为 `failed`，`error="上次识别被中断"`。
- 若页面存在 `edited=true` 的草稿行：单页或显式指定页重新识别默认返回 `edited_rows_present`；未指定页的批次级识别会跳过这些页，若所选页全部被跳过则同样报错；确认覆盖需传 `force=true`。

## 7. 扩展点

- **新增模型 provider**：在 `llm.py` 的 `LLM_PRESETS` 增加预设（`protocol`、`base_url`、`models`、`requires_key`、`supports_vision`、`vision_models`）。OpenAI 兼容服务通常只需预设；非兼容协议实现 `BaseLLM._complete()`。前端通过 `/api/config` 自动读取预设与能力，无需改模板。
- **提示词版本**：修改 `prompts.py` 的行为约束时同步递增 `PROMPT_VERSION`；每页的 `prompt_version` 会随结果落库，便于对比新旧版本。提示词只约束模型，价格最终仍由规则层裁决。
- **数据模型扩展**：优先使用 `extra` JSON 承载行业字段，导出会自动拍平。若必须新增列，需要同时改 `models.py`、API DTO（`schemas.py`）、导出列（`exporters.py`），并处理旧库兼容或手工迁移。
- **新增 OCR 引擎**：实现 `ocr.OcrProvider` 协议（`name`、`ocr_image()`、`close()`），在 `get_ocr_provider()` 中分支；返回值使用 `OcrPageResult`，即可复用现有落库与结构化流程。
- **新增识别模式**：在 `pipeline.EXTRACT_MODES` 注册模式与 `requires_vision`，在 `_extract_page()` 增加执行路径，并同步 API 契约、前端模式选择与测试。
- **新增导出格式**：在 `exporters.py` 增加格式与媒体类型，保持「仅 confirmed 可导出」的约束。

## 8. 相关文档

- [API 契约](api-contract.md)
- [故障排查](troubleshooting.md)
- [项目 README](../README.md)
