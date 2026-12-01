# 内置模型清单可用性核实报告（2026-12）

- 查询时间：2026-12-01（本地）
- 核实范围：`src/menu2db/llm.py` 中列出的 25 个待核实型号（OpenAI / Anthropic / DeepSeek / 通义千问 / 智谱 / Moonshot）
- 核实方法：优先抓取各服务商官方模型页、弃用/下线公告、官方文档；第三方信息仅用于交叉印证，不作为判定依据
- 判定口径：`可用` = 官方当前仍提供调用；`已弃用或下线` = 官方公告停止服务或明确进入弃用且已过停服日；`无法确认` = 未找到官方当前清单或下线公告
- 重要说明：出现更新型号不等于旧型号下线；本报告只按官方“停服/下线”证据判定

## 一、结论摘要

### 必须删除（官方已停止服务，调用会失败）

| 服务商 | 应删除的精确 model id |
|---|---|
| OpenAI | `o4-mini` |
| Anthropic | `claude-sonnet-4-5`、`claude-opus-4-1` |
| DeepSeek | `deepseek-chat`、`deepseek-reasoner` |
| 通义千问 | `qwen-turbo`、`qwen-vl-max`、`qwen-vl-plus` |
| Moonshot | `moonshot-v1-8k`、`moonshot-v1-32k`、`moonshot-v1-128k`、`kimi-latest` |

共 12 个。

### 建议删除（尚未停服，但 10 天后停服）

| 服务商 | model id | 原因 |
|---|---|---|
| OpenAI | `o3` | 官方停服日 2026-12-11，距查询日仅 10 天，保留无维护价值 |

### 保留但需标注（已公告弃用，仍可调用）

| 服务商 | model id | 停服日 |
|---|---|---|
| OpenAI | `gpt-4o`、`gpt-4o-mini`、`gpt-4.1`、`gpt-4.1-mini` | 2027-01-14（届时停服；当前别名仍有效） |

### 保留

`claude-haiku-4-5`、`qwen-max`、`qwen-plus`、`glm-4-plus`、`glm-4-air`、`glm-4-flash`、`glm-4v-plus`、`glm-4v-flash`（最后一项为“无法确认”，保守保留，见第六节）。

## 二、OpenAI

来源：官方弃用页 <https://developers.openai.com/api/docs/deprecations>

| model id | 状态 | 关键原文 / 日期 | 处置 |
|---|---|---|---|
| `gpt-4o` | 可用（已公告弃用） | Upcoming: GPT-4o snapshots “Jan 14, 2027”；当前别名仍有效 | 保留，标注 2027-01-14 |
| `gpt-4o-mini` | 可用（已公告弃用） | “GPT-4o mini ... Jan 14, 2027” | 保留，标注 2027-01-14 |
| `gpt-4.1` | 可用（已公告弃用） | “GPT-4.1 ... Jan 14, 2027” | 保留，标注 2027-01-14 |
| `gpt-4.1-mini` | 可用（已公告弃用） | “GPT-4.1 mini ... Jan 14, 2027” | 保留，标注 2027-01-14 |
| `o3` | 可用（即将停服） | “`o3`, `o3-2025-04-16` | Dec 11, 2026”，替代 `gpt-6.2-sol` | **建议删除** |
| `o4-mini` | 已弃用或下线 | Past shutdowns: “`o4-mini-2025-04-16`, `o4-mini` | Oct 23, 2026” | **删除** |

说明：官方将 GPT-4o / GPT-4.1 系列列入“Upcoming shutdowns”，停服日为 2027-01-14；查询日仍可调用，故不判为下线，但应在清单中标注到期日。`o4-mini` 已于 2026-10-23 停服；`o3` 将于 2026-12-11 停服。

## 三、Anthropic

来源：官方模型弃用页 <https://platform.claude.com/docs/en/about-claude/model-deprecations>；模型概览 <https://platform.claude.com/docs/en/models/overview>

| model id | 状态 | 关键原文 / 日期 | 处置 |
|---|---|---|---|
| `claude-sonnet-4-5` | 已弃用或下线 | “claude-sonnet-4-5-20250929 | Retired | September 30, 2026 | November 30, 2026”；仅 Amazon Bedrock (`bedrock-runtime`) 保留为 deprecated | **删除** |
| `claude-opus-4-1` | 已弃用或下线 | “claude-opus-4-1-20250805 | Retired | June 5, 2026 | August 5, 2026”；仅 Google managed / Bedrock 保留 | **删除** |
| `claude-haiku-4-5` | 可用 | “claude-haiku-4-5-20251001 | Active | N/A | Not sooner than October 15, 2026” | 保留 |

说明：Anthropic 自有 API 上 Sonnet 4.5 已于 2026-11-30 停服（查询日前一天），Opus 4.1 已于 2026-08-05 停服。概览页仍写“Older models might still be available”，但弃用页的 `Retired` 状态为准。若项目走 Bedrock 等合作平台，需另按合作平台时间表评估；本项目使用 Anthropic 官方 API，故按官方时间表删除。

## 四、DeepSeek

来源：官方公告 <https://api-docs.deepseek.com/zh-cn/news/news260424>；官方定价/模型页 <https://api-docs.deepseek.com/quick_start/pricing>

| model id | 状态 | 关键原文 / 日期 | 处置 |
|---|---|---|---|
| `deepseek-chat` | 已弃用或下线 | “`deepseek-chat` 和 `deepseek-reasoner` 将于三个月后（2026-07-24）停止使用” | **删除** |
| `deepseek-reasoner` | 已弃用或下线 | 同上；宽限期内分别指向 `deepseek-v4-flash` 的非思考/思考模式 | **删除** |

补充：官方当前定价页仅列出 `deepseek-flash`（DeepSeek-V4.1-Flash-1017）与 `deepseek-v4-pro`（DeepSeek-V4-Pro-0813），未再列出 `deepseek-chat` / `deepseek-reasoner`，与停服公告一致。

## 五、通义千问（DashScope / 百炼）

来源：
- 延期下线公告（含完整清单）<https://www.alibabacloud.com/en/notice/model_studio_notice_on_the_postponed_retirement_of_selected_legacy_models_7d0>
- 历史快照下线公告 <https://platform.qianwenai.com/docs/changelog/model-deprecations/legacy-snapshot-models>
- 下线机制说明 <https://help.aliyun.com/zh/model-studio/model-depreciation>
- 当前模型页 <https://help.aliyun.com/zh/model-studio/models>

| model id | 状态 | 关键原文 / 日期 | 处置 |
|---|---|---|---|
| `qwen-max` | 可用（未列入下线批次） | 下线公告清单中无 `qwen-max` 主线；下线机制页仍以 “qwen-max, qwen-plus, qwen-turbo” 作为稳定版命名示例 | 保留（见不确定性） |
| `qwen-plus` | 可用（未列入下线批次） | 同上；仅 `qwen-plus` 历史快照在此前批次下线，主线未列入 | 保留（见不确定性） |
| `qwen-turbo` | 已弃用或下线 | 2026-10-10 批次 “Qwen Series Legacy Mainline Models” 明确包含 `qwen-turbo` | **删除** |
| `qwen-vl-max` | 已弃用或下线 | 同一批次明确包含 `qwen-vl-max`；其快照已于 2026-05-13 下线 | **删除** |
| `qwen-vl-plus` | 已弃用或下线 | 同一批次明确包含 `qwen-vl-plus`；其快照已于 2026-05-13 下线 | **删除** |

停服时间原文：“2026-10-10 00:00:00 (UTC+08)”。

不确定性：`qwen-max` / `qwen-plus` 未出现在任何公开下线批次，且官方下线机制页仍将其作为稳定版示例，因此判为可用；但二者已不在“推荐模型”首页展示（首页为 `qwen4-max`、`qwen3.7-plus`、`qwen3.8-flash`），且存在一个未公开内容的 2027-01-19 下线批次。建议保留，但在清单中标注“旧版主线，建议迁移至 qwen4-max / qwen3.7-plus”。

## 六、智谱（BigModel）

来源：
- GLM-4 文本模型文档 <https://docs.bigmodel.cn/cn/guide/models/text/glm-4.md>
- 模型部署文档 <https://docs.bigmodel.cn/cn/guide/tools/model-deploy>
- Batch 文档（含可用模型编码）<https://docs.bigmodel.cn/cn/guide/tools/batch.md>
- 模型总览 <https://docs.bigmodel.cn/cn/guide/start/model-overview>

| model id | 状态 | 关键原文 / 日期 | 处置 |
|---|---|---|---|
| `glm-4-plus` | 可用 | GLM-4 文档：“GLM-4 系列包含 Plus、Air-250414、AirX、FlashX-250414、Flash-250414 这五个模型”，示例即 `"model": "glm-4-plus"`；Batch 文档列 “GLM-4-Plus” | 保留 |
| `glm-4-air` | 可用 | 模型部署文档列 “GLM-4-Air”；主文档当前主推 `glm-4-air-250414`；未发现下线公告 | 保留（建议改为显式 `glm-4-air-250414`） |
| `glm-4-flash` | 可用 | 模型部署文档列 “GLM-4-Flash”；主文档当前主推 `glm-4-flash-250414`；未发现下线公告 | 保留（建议改为显式 `glm-4-flash-250414`） |
| `glm-4v-plus` | 可用 | Batch 文档列 “GLM-4V-Plus”、“GLM-4V-Plus-0111”；未发现下线公告 | 保留 |
| `glm-4v-flash` | 无法确认 | 未在当前官方模型总览、GLM-4 文档、部署文档、Batch 文档中找到该编码；亦未找到下线公告；第三方仍列其为免费视觉模型 | 保守保留（见下） |

说明：智谱官方目前唯一明确的“下线”是微调与私有部署服务（2026-11-16），不是上述模型本身。未能确认 `glm-4v-flash` 的当前 API 状态；因其为免费小模型、删除收益低，建议保留，并在有 API Key 的环境用 `GET /api/paas/v4/models` 核实一次。

## 七、Moonshot（Kimi）

来源：官方模型列表 <https://platform.kimi.com/docs/models>

| model id | 状态 | 关键原文 / 日期 | 处置 |
|---|---|---|---|
| `moonshot-v1-8k` | 已弃用或下线 | 官方列表状态：“已下线” | **删除** |
| `moonshot-v1-32k` | 已弃用或下线 | 官方列表状态：“已下线” | **删除** |
| `moonshot-v1-128k` | 已弃用或下线 | 官方列表状态：“已下线” | **删除** |
| `kimi-latest` | 已弃用或下线 | 官方列表状态：“已下线” | **删除** |

补充：官方当前可用模型仅 `kimi-k3.1-pro`、`kimi-k3.1-pro-highspeed`、`kimi-k3`；`kimi-k2.6` / `kimi-k2.7-code` 系列为“停止向新注册用户提供，预计 2026 年 12 月底全面下线”。

## 八、最终删除清单（精确 model id）

已下线、必须删除：

```
o4-mini
claude-sonnet-4-5
claude-opus-4-1
deepseek-chat
deepseek-reasoner
qwen-turbo
qwen-vl-max
qwen-vl-plus
moonshot-v1-8k
moonshot-v1-32k
moonshot-v1-128k
kimi-latest
```

建议同步删除（2026-12-11 停服）：

```
o3
```

保留但应加到期标注：

```
gpt-4o
gpt-4o-mini
gpt-4.1
gpt-4.1-mini
```

## 九、覆盖范围与未覆盖项

- 已覆盖：任务列出的全部 26 个型号，逐一到官方页面核对。
- 未覆盖：未使用各服务商 API Key 调用 `/models` 端点做运行时复核；未核实 Bedrock / Vertex / Foundry 等合作平台的独立生命周期（本项目使用各厂商官方 API）。
- 时效：本报告为 2026-12-01 快照。`o3`（2026-12-11）、GPT-4o/4.1 系列（2027-01-14）以及可能的 2027-01-19 百炼批次会改变结论，清单裁剪后建议在 CI 或启动时增加一次 `/models` 可用性探测。
