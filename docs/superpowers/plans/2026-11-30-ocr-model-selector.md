# OCR 模型下拉选择实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在模型设置弹窗中选择、保存并立即切换本地 PP-OCR 模型。

**Architecture:** 复用现有本机模型设置 JSON 和保存流程，由后端提供白名单、有效配置和 OCR Provider 重建；前端根据 `/api/config` 渲染下拉。运行中任务禁止切换。

**Tech Stack:** FastAPI、Pydantic Settings、SQLAlchemy 无关、原生 JavaScript、pytest。

**Spec:** `docs/superpowers/specs/2026-11-30-ocr-model-selector-design.md`

> 2026-12-01 范围变更：按业务需要，模型目录调整为 `PP-OCRv6` 与 `PaddleOCR-VL-1.6`，移除 PP-OCRv5 / PP-OCRv5-latin。以下历史任务文字中的三模型表述以本行为准。

## 全局约束

- 仅支持 `PP-OCRv6`、`PaddleOCR-VL-1.6`。
- 默认仍为 `PP-OCRv6`，`.env` 的 `OCR_MODEL` 是未保存网页设置时的回退值。
- 不返回或记录任何 LLM API Key。
- 活动识别任务存在时切换返回 409。
- 测试离网，不启动真实 PaddleOCR。

## 审查重点

- 旧设置文件没有 `ocr_model` 时必须回退 `.env`。
- 非法模型、空模型必须返回 400 且不改变当前配置。
- 切换模型必须关闭旧 OCR Provider，下一次识别使用新模型。
- 保存 OCR 设置不能丢失已保存的 LLM 密钥。
- `PP-OCRv5-latin` 必须明确标注不适合中文价目表。

### Task 1: 后端有效配置与保存

**Files:** `src/menu2db/ocr.py`、`src/menu2db/llm.py`、`src/menu2db/schemas.py`、`src/menu2db/api.py`、`src/menu2db/pipeline.py`

- [ ] 增加模型目录 `OCR_MODEL_OPTIONS` 与 `normalize_ocr_model()`，非法值抛出 `ValueError`。
- [ ] 有效模型读取顺序为本机设置文件、`settings.ocr_model`、默认值；保存时保留现有 LLM 字段和密钥。
- [ ] `/api/config` 的 `ocr` 增加 `models: [{id,label,description}]`，`model` 返回有效值。
- [ ] 现有模型设置保存请求增加可选 `ocr_model`；保存后在无活动任务时重建 OCR Provider，有活动任务时 409。
- [ ] 应用启动时加载已保存 OCR 模型。

### Task 2: 前端下拉

**Files:** `src/menu2db/static/app.js`、`src/menu2db/static/style.css`（确有需要时）

- [ ] `buildSettingsForm(config)` 增加“本地 OCR 模型” `<select>`，选项完全来自 `config.ocr.models`。
- [ ] 当前值使用 `config.ocr.model`，latin 选项显示“仅拉丁文字，不适合中文价目表”。
- [ ] 保存请求携带 `ocr_model`，保存后沿用 `refreshConfigUI()` 更新顶部 OCR 状态。
- [ ] OCR 为 fake 模式时下拉禁用并注明演示模式不使用真实模型。

### Task 3: 测试

**Files:** `tests/test_ocr.py`、`tests/test_api.py`、`tests/test_llm.py`（仅必要时）

- [ ] 先写失败测试：模型目录、默认值回退、合法值规范化、非法值拒绝。
- [ ] 覆盖旧设置文件无 OCR 字段、保存后保留 LLM Key。
- [ ] 覆盖 `/api/config` 返回选项、保存合法模型、非法模型 400、活动任务 409。
- [ ] 用 fake provider 验证切换时旧 Provider 被关闭且下次创建使用新模型。
- [ ] 运行 `uv run pytest -q` 与 `uv run ruff check src`。

### Task 4: 文档与交付

**Files:** `README.md`、`docs/api-contract.md`、`docs/architecture.md`、`docs/troubleshooting.md`

- [ ] 说明网页可选三个模型、优先级与立即生效规则。
- [ ] 说明 latin 适用范围、StructureV3/VL 尚未适配、运行中不可切换。
- [ ] 主 Agent 汇总运行全量验证，审查 diff，提交并推送。
