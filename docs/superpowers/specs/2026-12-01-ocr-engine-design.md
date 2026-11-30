# OCR 引擎选项与自定义 OpenAI 兼容 OCR

## 目标

在 `ocr_llm` 与 `dual` 模式下允许用户选择本地 OCR 引擎，不再固定 PP-OCRv6；同时明确云端/本地隐私边界。

## 选项

- `paddle_ppocr`：PP-OCRv6，本地 MCP，默认。
- `custom_openai`：用户提供 OpenAI 兼容 Base URL、模型名与可选 Key，应用发送图片并解析文本行。
- `paddle_vl`：PaddleOCR-VL-1.6，与 PP-OCRv6 共用本地 PaddleOCR MCP 服务，通过 `paddleocr_vl` 工具返回 Markdown 文本行（无 bbox 与置信度）；约 1.9GB 的模型需先手动下载到 `OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6`，未缓存时引擎不可用且识别直接报错，不在识别时自动下载。CPU 可运行但较慢，NVIDIA GPU 明显更快。
- `qwen3_vl`：Qwen3-VL（Ollama，默认 `qwen3-vl:8b`），复用 OpenAI 兼容适配器；需先安装 Ollama。
- `deepseek_ocr`：DeepSeek-OCR（Ollama，默认 `deepseek-ocr:3b`），复用 OpenAI 兼容适配器；需先安装 Ollama。

Qwen3.5-OCR 官方只有云 API，放在结构化模型设置的通义模型下拉中，不放在本地 OCR 选项。

## 行为

- OCR 设置独立于结构化模型设置，避免选择视觉直读时出现无关 OCR 字段。
- 设置保存在 `data/ocr_settings.json`，Key 不回显；切换时重置常驻 OCR Provider。
- 自定义/本地 VLM 适配器返回 `OcrPageResult`（文本行，无 bbox），后续结构化与双读流程不变。
- `paddle_vl` 仅影响 `ocr_llm` / `dual` 的文字识别，`vlm` 模式不受影响。
- PaddleOCR-VL-1.6 当前未启用方向校正/去扭曲参数（MCP 侧未初始化这些预处理器）；严重倾斜或倒置的手机照片建议先摆正，或该场景继续用 PP-OCRv6。
- 测试连接仅检查端点/模型可用，不发送用户菜单图片；PaddleOCR-VL-1.6 同时检查 MCP 环境与模型权重，模型未缓存时返回 `ok:false` 并提示先手动下载。
- 不实现任意 HF 下载地址自动加载；自定义以 OpenAI 兼容服务为边界。

## 非目标

- 不在本项目内安装 Ollama 或下载模型。
- 不保证每个 HF OCR 模型都能直接运行；需要用户将其包装为 OpenAI 兼容服务。
