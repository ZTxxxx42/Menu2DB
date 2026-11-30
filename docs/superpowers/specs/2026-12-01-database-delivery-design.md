# 交付包导出设计（替代运行时数据库切换）

## 目标

确认入库后生成可归档、可导入多种数据库的交付包，避免应用保存生产库密码或迁移期间锁库。

## 决策

- 本地存储仍用 SQLite，`DATABASE_URL` 只作为应用自身数据库配置（默认 SQLite）。
- 移除前端运行时数据库切换、连接测试、`data/db_settings.json` 与相关 API。
- 交付物按 confirmed 批次生成 ZIP：
  - `menu2db-batch-<id>.db`：该批次 SQLite 快照
  - `sql/schema-{sqlite,mysql,postgresql}.sql`：仅建表/索引
  - `sql/full-{sqlite,mysql,postgresql}.sql`：建表 + 数据
  - `data/items.csv`、`data/items.xlsx`
  - `manifest.json`：批次、行数、生成时间、schema 版本
- SQL 由确定性代码用 SQLAlchemy 方言编译生成，**不调用大模型**；模型只负责价目结构化。
- 不生成单份“通用 SQL”：SQLite/MySQL/PostgreSQL 的 DDL、标识符、自增/序列、布尔/时间写法不同，必须分别生成。
- CSV 只作业务交换，不承担建表；SQL 才是可建库交付格式。

## 非目标

- 不在应用内连接生产库执行迁移。
- 不支持把数据合并进非空目标库。
- 不生成包含图片的数据库包。

## 交付流程

1. 人工核对并确认批次。
2. 校对页点击“下载交付包”。
3. 目标端选择对应 SQL 脚本或直接使用 `.db`。
