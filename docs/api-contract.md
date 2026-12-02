# Menu2DB API 契约（前后端共同遵守）

所有 `/api` 请求/响应均为 JSON（文件上传与导出除外）。错误统一：

```json
{"error": {"code": "vlm_not_configured", "message": "中文说明", "details": {}}}
```

## 实体

```json
Batch     {id, title, status, source_kind, page_count, provider, model, note,
           extract_mode, created_at, updated_at, confirmed_at}
Page      {id, idx, original_name, width, height, status, attempts, error}
Category  {id, name, normalized_name, sort_order, page_id}
Warning   {code, level, message}            // level: error | warn | info
DraftItem {id, batch_id, page_id, source_row_index, order, category_id, category_name,
           name, spec, description, price_text, price_kind,
           price_min_cents, price_max_cents, currency, unit, confidence,
           warnings: [Warning], extra, edited, updated_at}
Summary   {rows, errors, warnings, low_confidence}
Job       {batch_id, status, total, done, running_page_id, skipped_page_ids, errors, started_at, finished_at}
```

- `status(batch)`：`draft | recognizing | ready | confirmed`
- `status(page)`：`pending | running | ok | failed`
- `price_kind`：`fixed | range | from | market | free | unknown`
- `price_text`：规范化价格文本，如 `38`、`30-40`、`时价`、`免费`，不再保存原始写法；单位与货币分别在 `unit`、`currency`，起价用 `price_kind=from`。
- 金额字段为**分**（整数，元×100）；UI 展示时除以 100，保留两位小数。

## 端点

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/health` | — | `{status:"ok", db:"ok"}` |
| GET | `/api/config` | — | `{llm:{current:{provider,model,base_url,protocol,configured},presets:[{id,label,protocol,base_url,models,requires_key,configured}]}, vlm:current, ocr:{mode,provider,label,model,models,available}, limits:{...}}`（绝不返回 key） |
| PUT | `/api/settings/llm` | `{provider, model, base_url?, api_key?, ocr_model?}`（api_key 空=保留原值；ocr_model 省略=保留当前 OCR 模型） | `{llm:{current,presets}, ocr:{...}}`，脱敏 |
| POST | `/api/settings/llm/test` | 可选 `{provider, model, base_url?, api_key?}`（不传则测已保存配置） | `{ok, message}`（失败也返回 200） |
| POST | `/api/settings/llm/models` | 可选 `{provider, model, base_url?, api_key?}` | `{ok, models:[{id,label,vision}], source, message}`；有 Key 且接口可用时返回服务商实际列表，否则回退内置清单 |
| GET | `/api/settings/ocr` | — | `{provider,label,model,base_url,api_key_set,available,device,runtime,devices:[{id,label,available}],cache_home,storage:{cache_home,models:[{id,label,path,present,bytes,items:[{name,path,present,bytes}]}]},download:{status,progress,downloaded_bytes,total_bytes,message,error},options:[{id,label,description,available,requires_base_url,requires_key,hint}]}` |
| PUT | `/api/settings/ocr` | `{provider, base_url?, model?, api_key?, cache_home?, device?}` | 200 `{...public_ocr_settings, restart_required, restart_message}`；保存并重置 OCR Provider；`cache_home` 为空=保留，非法/非纯英文路径 400 `invalid_cache_home`；`device` 仅接受 `auto` / `cpu` / `gpu`；活动任务 409 `ocr_settings_busy` |
| POST | `/api/settings/ocr/test` | 同上 | `{ok,message}`（失败也返回 200）；PaddleOCR-VL-1.6 检查 MCP 环境与模型权重，模型未缓存时返回 `ok:false` 并提示通过一键下载或放入 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6` |
| POST | `/api/settings/ocr/download` | 可选 `{model?, cache_home?}`；`model` 仅接受 `PP-OCRv6` 或 `PaddleOCR-VL-1.6`；`cache_home` 为自定义缓存目录，需纯英文且可写，传入即保存到 `data/ocr_settings.json`，省略沿用当前值 | 202 `{download:{status:"running",progress,downloaded_bytes,total_bytes,message,error}}`；参数/目录非法 400 `invalid_cache_home`；已有下载任务 409 `ocr_download_running` |
| GET | `/api/settings/ocr/download` | — | `{download:{status,progress,downloaded_bytes,total_bytes,message,error}}`，`status` 为 `idle\|running\|done\|error` |
| POST | `/api/settings/ocr/models/open` | `{model_id}` | `{ok, path}`；未知模型 400 `model_not_found`；模型目录不存在 400 `model_path_missing`；简化后的内置前端不再调用，保留兼容 |
| POST | `/api/settings/ocr/cache/move` | `{cache_home, migrate?}`（目标缓存目录，需纯英文且可写；`migrate=true` 时迁移已有模型） | 200 `{storage:{...}, migrated: bool}`；路径非法/非纯英文/不可写 400 `invalid_cache_home`；下载中 409 `ocr_download_running`；识别任务运行中 409 `ocr_job_running`；目标目录非空 409 `cache_target_not_empty`；简化后的内置前端不再调用，保留兼容 |
| POST | `/api/batches` | multipart：`files[]`（可多个）、可选 `title`、`extract_mode`(`ocr_llm\|vlm\|dual`) | 201 `{batch: Batch, pages: [Page]}` |
| GET | `/api/batches` | `?limit=20&offset=0&status=` | `{batches:[Batch+{row_count,warning_count}], total}` |
| GET | `/api/batches/{id}` | — | `{batch: Batch, pages:[Page], categories:[Category], summary: Summary, job: Job\|null}` |
| DELETE | `/api/batches/{id}` | — | 204；识别任务进行中 → 409 `batch_running` |
| POST | `/api/batches/{id}/recognize` | `{page_ids?: [int], force?: bool, mode?: "ocr_llm"\|"vlm"\|"dual"}`（mode 覆盖并持久化） | 202 `{job: Job}`；已有任务/已确认 → 409 |
| POST | `/api/pages/{id}/recognize` | `{force?: bool, mode?: ...}` | 202 `{job: Job}`；存在 edited 行且未 force → 409 `edited_rows_present` |
| POST | `/api/pages/{id}/restructure` | `{force?: bool}` | 202 `{job}`；仅重跑结构化，复用 raw_ocr；无数据 → 409 `no_ocr_data` |
| POST | `/api/batches/{id}/restructure` | `{force?: bool}` | 202 `{job}`；批量仅重结构化，无 OCR 的页列入 `job.skipped_page_ids`；全部缺失 → 409 `no_ocr_data` |
| GET | `/api/pages/{id}` | — | `{page: Page, items:[DraftItem], raw_json: object\|null}` |
| GET | `/api/pages/{id}/image` | `?variant=processed\|original&max_w=1600` | image/*，支持 ETag |
| PATCH | `/api/draft-items/{id}` | 可编辑字段：`name,spec,description,price_text,price_kind,price_min_cents,price_max_cents,category_name,unit,extra` | `{item: DraftItem, summary: Summary}` |
| POST | `/api/batches/{id}/draft-items` | `{page_id?,category_name?,name,spec?,price_text?,unit?,extra?}` | 201 `{item: DraftItem, summary: Summary}` |
| DELETE | `/api/draft-items/{id}` | — | 204 |
| POST | `/api/batches/{id}/confirm` | `{reviewed_all: true}` | 201 `{items_created, batch: Batch}`；未勾选或有 error → 409 `confirm_blocked`（details 带问题行 id） |
| GET | `/api/batches/{id}/export` | `?format=csv\|json\|xlsx` | 文件下载；仅 confirmed，否则 409 |
| GET | `/api/batches/{id}/delivery.zip` | — | 交付包 ZIP：`menu2db-batch-{id}.db`、`sql/schema-{sqlite,mysql,postgresql}.sql`、`sql/full-{sqlite,mysql,postgresql}.sql`、`data/items.csv`、`data/items.xlsx`、`manifest.json`；`.db` 与 SQL 仅含单表 `items`，`manifest.table_counts` 只有 `items`；仅 confirmed |

## 行为约定

- CSRF：写操作（POST/PUT/PATCH/DELETE）若带 `Origin` 且主机不是 `127.0.0.1`/`localhost`，返回 403 `origin_forbidden`；无 Origin 的本地客户端放行。

- `/api/config` 的 `extraction` 给出模式目录，`llm.presets[].supports_text/supports_vision` 给出模型能力；前端据此启用/禁用模式。

- `/api/settings/ocr` 的选项包括 PP-OCRv6、PaddleOCR-VL-1.6、Qwen3-VL/DeepSeek-OCR（Ollama）与自定义 OpenAI 兼容 OCR。PaddleOCR-VL-1.6 与 PP-OCRv6 共用本地 PaddleOCR MCP 服务，通过 `paddleocr_vl` 工具返回 Markdown 文本行（无 bbox/置信度）；PaddleOCR-VL-1.6 约 1.9GB 的模型可在「OCR 引擎」弹窗一键下载，或手动放入 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`；未缓存时该选项 `available` 为 `false`，识别直接报错而不会静默下载。它仅用于 `ocr_llm` / `dual` 的文字识别，不影响 `vlm` 模式。PP-OCRv6 仍由 Paddle 在首次使用时自动下载模型。图片是否出本机取决于所选引擎；Key 仅存本机且不回显。
- OCR 模型下载：`POST /api/settings/ocr/download` 启动指定模型（`PP-OCRv6` 或 `PaddleOCR-VL-1.6`）下载，`GET /api/settings/ocr/download` 查询进度；`download.status` 为 `idle | running | done | error`，`progress` 为 0–100，并带 `downloaded_bytes` / `total_bytes` / `message` / `error`。同一时间只允许一个下载任务（409 `ocr_download_running`）；缓存目录必须是纯英文且可写的路径（400 `invalid_cache_home`），下载任务在后台线程执行，刷新页面不影响进度查询。
- 打开模型文件夹：`POST /api/settings/ocr/models/open` 接收 `{model_id}`，返回 `{ok, path}`，`path` 为该模型实际缓存目录，供前端调用系统文件管理器打开；未知模型返回 400 `model_not_found`，模型目录不存在返回 400 `model_path_missing`。
- OCR 缓存统计：`GET /api/settings/ocr` 的 `storage.cache_home` 为当前缓存根目录；`storage.models[]` 给出 PP-OCRv6、PaddleOCR-VL-1.6 等模型的 `label`、`path`、`present`（是否就绪）与 `bytes`（占用字节数）。多目录模型（如 PP-OCRv6 的检测、识别、预处理）在 `items[]` 中逐项列出各组成部分的 `name`、`path`、`present`、`bytes`。
- OCR 运行设备：`device` 为当前选择（`auto` / `cpu` / `gpu`，默认 `auto`），保存到 `data/ocr_settings.json`；`runtime` 为当前进程加载的运行环境（`cpu` / `gpu`，未加载时可为空）；`devices[]` 的 `available` 表示该设备当前是否可选，GPU 取决于安装 Menu2DB 时是否包含 GPU 组件。首次切换运行时（如 CPU → GPU）时，PUT 响应 `restart_required=true` 并给出 `restart_message`，需重启 Menu2DB 让启动器加载对应运行时；同一运行时内 CPU / GPU 可热切换。
- OCR 缓存迁移：`POST /api/settings/ocr/cache/move` 切换缓存目录；`migrate=true` 时只迁移 `official_models`，`locks` / `temp` 等运行目录在新位置重建，避免带入锁文件。下载中、识别任务运行中或目标目录非空分别返回 409 `ocr_download_running` / `ocr_job_running` / `cache_target_not_empty`；路径非法、非纯英文或不可写返回 400 `invalid_cache_home`。
- 结构化模型内置清单：`/api/config` 的 `presets[].models` 与 `POST /api/settings/llm/models` 的 `models[]` 使用同一份内置建议，覆盖各服务商当前主力型号与常见历史型号，不保证与厂商实时一致；仅在服务商列表不可用时整体回退。视觉型号的 `label` 带「（视觉）」后缀，`id` 保持模型原名不变。
- 配置 Key 且服务商提供 `/models` 时，`POST /api/settings/llm/models` 返回服务商实际返回的型号，以此为准，不追加内置清单中未返回的型号。
- 未配置 Key、服务商无该接口（如智谱）或拉取失败时，返回完整内置清单；视觉型号的 `label` 仍带「（视觉）」。模型名也允许手输任意值。

- 识别支持三种模式（按批次）：`ocr_llm`（本地 PaddleOCR → 文本模型，图片不出本机）、`vlm`（视觉模型直读）、`dual`（两路都跑，冲突标 `dual_read_conflict` / `dual_read_single`）。`vlm`/`dual` 要求当前模型支持视觉，否则 400 `vision_not_supported`。
- 交付包只导出业务表 `items`，无外键、无其他表；应用内部的 `batches` / `pages` / `categories` / `draft_items` 仅存于 Menu2DB 自身数据库，不进入交付包。`items` 字段按序为：`id`、`category_name`、`name`、`spec`、`description`、`price_text`、`price_kind`、`price_min_cents`、`price_max_cents`、`currency`、`unit`、`sort_order`、`extra`、`source_page_index`。
- 交付包中的 SQL 由服务端按数据库方言确定性生成，不调用大模型；`.db` 为该批次 `items` 的 SQLite 单表快照，SQL 脚本用于空库建表导入。
- 交付包内 CSV/XLSX 列为：分类、名称、规格、价格（原「价格原文」）、价格(元)、最低价(元)、最高价(元)、价格类型、单位、币种、备注、来源页码，外加 `extra.*` 扩展列；不含「置信度」列。
- 应用自身数据库支持 SQLite / MySQL / PostgreSQL，通过 `.env` 的 `DATABASE_URL` 配置；默认 SQLite；不使用 MongoDB。

- 上传按内容嗅探类型（PNG/JPEG/WebP/PDF），PDF 每页渲染成一张图；单文件 ≤ `max_upload_mb`，PDF ≤ `max_pdf_pages`。
- 识别为后台线程池任务（`VLM_CONCURRENCY`），前端每 1.5s 轮询 `/api/batches/{id}` 的 `job` 与 `pages[].status`。
- `RECOGNITION_MODE=inline` 时同步执行，接口仍返回 `{job}`（job.status 直接为 `done`），便于测试。
- 服务启动时把残留 `running` 页重置为 `failed`，error="上次识别被中断"。
- 导出列：分类、名称、规格、价格（原「价格原文」）、价格(元)、最低价(元)、最高价(元)、价格类型、单位、币种、备注、来源页码、extra 拍平；不含「置信度」；CSV 用 utf-8-sig。
- 仅绑定 127.0.0.1；图片发给第三方 VLM，README 需说明。
