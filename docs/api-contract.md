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
- 金额字段为**分**（整数，元×100）；UI 展示时除以 100，保留两位小数。

## 端点

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/health` | — | `{status:"ok", db:"ok"}` |
| GET | `/api/config` | — | `{llm:{current:{provider,model,base_url,protocol,configured},presets:[{id,label,protocol,base_url,models,requires_key,configured}]}, vlm:current, ocr:{mode,model,models:[{id,label,description}],available}, limits:{...}}`（绝不返回 key） |
| PUT | `/api/settings/llm` | `{provider, model, base_url?, api_key?, ocr_model?}`（api_key 空=保留原值；ocr_model 省略=保留当前 OCR 模型） | `{llm:{current,presets}, ocr:{model,models,...}}`，脱敏 |
| POST | `/api/settings/llm/test` | 可选 `{provider, model, base_url?, api_key?}`（不传则测已保存配置） | `{ok, message}`（失败也返回 200） |
| GET | `/api/settings/database` | — | `{backend,current,sqlite_path,host,port,database,username,password_set,backends,table_counts}`（绝不返回密码） |
| POST | `/api/settings/database/test` | `{backend,host?,port?,database?,username?,password?}` | `{ok,message}`（连接失败也返回 200） |
| PUT | `/api/settings/database` | `{backend,host?,port?,database?,username?,password?,migrate:true}` | `{ok,database,migrated,backup}`；活动任务 409 `database_busy`；目标非空 409 `database_not_empty` |
| GET | `/api/database/export.db` | — | 当前数据库的 SQLite `.db` 快照下载 |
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

## 行为约定

- CSRF：写操作（POST/PUT/PATCH/DELETE）若带 `Origin` 且主机不是 `127.0.0.1`/`localhost`，返回 403 `origin_forbidden`；无 Origin 的本地客户端放行。

- `/api/config` 的 `extraction` 给出模式目录，`llm.presets[].supports_text/supports_vision` 给出模型能力；前端据此启用/禁用模式。

- `ocr.model` 是当前有效模型，依次采用本机设置文件、`.env` 的 `OCR_MODEL`、默认值 `PP-OCRv6`。`ocr.models` 是前端目录，当前只有 `PP-OCRv6`；其他模型值均返回 400 `invalid_ocr_model`。

- `PUT /api/settings/llm` 仍接受可选的 `ocr_model`，但当前只允许 `PP-OCRv6`；不传表示保留当前值。

- 识别支持三种模式（按批次）：`ocr_llm`（本地 PaddleOCR → 文本模型，图片不出本机）、`vlm`（视觉模型直读）、`dual`（两路都跑，冲突标 `dual_read_conflict` / `dual_read_single`）。`vlm`/`dual` 要求当前模型支持视觉，否则 400 `vision_not_supported`。
- `GET /api/settings/database` 绝不返回密码；`PUT` 切换前会把当前数据备份为 `data/backups/*.db`，目标库必须为空，迁移成功后运行时切换。`GET /api/database/export.db` 返回当前后端的 SQLite 快照，文件名形如 `menu2db-YYYYMMDD-HHMMSS.db`。
- 数据库：SQLite / MySQL / PostgreSQL，通过网页设置切换；`.env` 的 `DATABASE_URL` 只作为首次默认值；不使用 MongoDB。

- 上传按内容嗅探类型（PNG/JPEG/WebP/PDF），PDF 每页渲染成一张图；单文件 ≤ `max_upload_mb`，PDF ≤ `max_pdf_pages`。
- 识别为后台线程池任务（`VLM_CONCURRENCY`），前端每 1.5s 轮询 `/api/batches/{id}` 的 `job` 与 `pages[].status`。
- `RECOGNITION_MODE=inline` 时同步执行，接口仍返回 `{job}`（job.status 直接为 `done`），便于测试。
- 服务启动时把残留 `running` 页重置为 `failed`，error="上次识别被中断"。
- 导出列：分类、名称、规格、价格原文、价格(元)、最低价(元)、最高价(元)、价格类型、单位、币种、备注、置信度、来源页码、extra 拍平；CSV 用 utf-8-sig。
- 仅绑定 127.0.0.1；图片发给第三方 VLM，README 需说明。
