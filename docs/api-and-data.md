# API 与数据设计

## HTTP 约定

本地和云端共用 `/api/v1` 领域契约，环境专属能力通过 `capabilities` 公开。FastAPI 生成 OpenAPI，前端生成 TypeScript 类型。ID 为服务端 UUID，时间使用 UTC ISO 8601，错误形状为 `{"error":{"code":"…","message":"…","fieldPath":"…","requestId":"…"}}`，`fieldPath` 可省略。常见状态为 `401` 无授权、`403` 策略拒绝、`404` 资源缺失、`409` 版本冲突或 Profile 占用、`413` 超限、`422` 请求验证失败、`429` 限流、`502` 上游失败、`504` 超时。服务端内部日志与 API 错误使用同一请求或任务标识，错误响应避免回传敏感输入。

| 阶段 | 路由 | 主要契约 |
| --- | --- | --- |
| P0 | `GET /system/health`、`GET /system/capabilities` | 健康响应仅返回状态与 API 版本。授权后可查看运行模式、可用功能及适配器版本。 |
| P0 技术验证 | `POST /system/pair` | 为启用跨源连接的实例兑换短时令牌。请求含一次性码，服务校验来源、有效期与重放。 |
| P1 | `POST /projects`、`GET /projects`、`GET/PATCH /projects/{id}` | 创建、列表、读取、更新。`PATCH` 带 `expectedRevision`，成功后递增。 |
| P1 | `GET/POST /browser/profiles`、`POST /browser/sessions`、`DELETE /browser/sessions/{id}` | Profile 记录、显式开关专用浏览器。服务端校验所有权并维护独占锁。 |
| P1 | `POST /websites/{id}/capture`、`POST /websites/{id}/analyze`、`GET /snapshots/{id}` | 取样及分析。样本声明 URL、页面阶段和采集模式，权限内返回数据。 |
| P1 | `POST /rules/generate`、`POST /rules/validate`、`POST /rules/preview` | 生成独立候选，或校验并按样本返回提取结果。模型调用需要显式触发。 |
| P1 | `POST /tests/runs`、`GET /tests/runs/{id}` | 输入含版本 ID、四段样本 ID 及断言。报告按阶段给出诊断和样本摘要。 |
| P1 | `POST /sources`、`GET /sources/{id}/versions`、`POST /sources/{id}/versions` | 建立书源、读不可变版本、以预期版本为基础确认新版本。 |
| P1 | `GET /adapters/{id}/capabilities`、`POST /sources/{id}/export` | 导出请求指定规则版本、适配器和目标版本。失败返回兼容诊断。 |
| P1 | `GET/POST /ai/providers`、`POST /ai/providers/{id}/validate`、`PUT /ai/bindings/{task}` | 模型元数据、连接校验和任务绑定。写入密钥后立即存入本机凭据。返回只含引用和配置状态。 |
| P2 | `GET /jobs/{id}/events`、`POST /jobs/{id}/cancel` | SSE 统一推送进度，并可取消任务。轮询可获取同一状态。 |
| P3 | `POST /repairs`、`GET /repairs/{id}`、`POST /repairs/{id}/apply` | 以规则版本和失败报告创建修复候选。应用时重新校验基准版本并创建新版本。 |
| P4 | 领域 API 的云端实现、静态社区目录 | 按功能开关开放，云端授权与隔离另行验收。社区浏览读取静态数据。 |

上述 P1 路由从最小可用链路逐步加入。例如四段样本测试可以先在受控输入上同步运行。耗时采集和模型调用可返回 `202` 与 `jobId`，`GET /jobs/{id}` 提供状态和结果引用。任务记录使用 `QUEUED`、`RUNNING`、`SUCCEEDED`、`FAILED`、`CANCELLED`。需要执行人工操作的候选另有 `REVIEW_REQUIRED`、`APPLIED`、`DISCARDED`，任务成功和候选应用分别记录。重复提交以项目、操作及幂等键约束，过期任务和异常退出可诊断并安全重试。SSE 支持断线后按事件序号续订。跨源 SSE 如启用，使用可携带授权头的请求客户端，令牌只留在会话内存。

## SQLite 模型

SQLAlchemy 定义模型，Alembic 管理版本。P0 冻结最小关系与迁移样例，P1 按功能创建表。SQLite 启用外键，事务覆盖版本提交、关联更新和候选应用。规则历史使用不可变 JSON，避免将字段同时存入结构化规则表和 JSON 造成分歧。

| 表 | 字段和约束 |
| --- | --- |
| `projects` | `id`、名称、内容类型、`revision`、`created_at`、`updated_at`。 |
| `websites` | `id`、`project_id`、`base_url`、采集策略。外键指向项目。 |
| `source_models` | `id`、`project_id`、`website_id`、`current_version_id`。 |
| `rule_sets` | `id`、`source_id`、`version`、`schema_version`、`spec_json`、`parent_version_id`、来源和时间。`(source_id, version)` 唯一。 |
| `page_snapshots`、`rule_set_samples` | 快照包含站点、阶段、状态、相对路径、SHA-256、尺寸和捕获时间。关联表记录规则版本使用的阶段快照。 |
| `browser_profiles`、`browser_sessions` | Profile 包含名称、工作目录标识及更新时间。会话包含 `profile_id`、状态、时间和退出原因。占用以可恢复的进程锁为准。 |
| `test_runs`、`test_results` | 运行关联规则版本和输入样本摘要。结果按阶段保存诊断、安全摘要和耗时。 |
| `ai_providers`、`model_bindings` | Provider 元数据、模型、`credential_ref` 与启停状态。任务绑定引用 Provider，任务类型唯一。 |
| `jobs`、`model_calls`、`exports` | 任务类型、项目、状态、幂等键和时间。模型记录保存脱敏耗时及用量。导出关联规则版本、适配器版本和文件摘要。 |

P2 按需加入可保存的 `test_cases`，P3 加入 `repair_runs` 和不可变候选记录。数据库索引至少覆盖项目到站点与书源、书源版本、任务状态与时间、版本到测试记录。回滚创建源自历史版本的新记录并更新当前版本，保留审计与旧引用。社区投稿走 Git 变更历史。P4 用 SQLite 与 PostgreSQL 的迁移和一致性测试验证可移植性，再建设用户所有权与同步。

## 文件和凭据

在用户本机应用数据目录中分设 `profiles/`、`snapshots/`、`db/` 和 `exports/`。数据库仅保存由服务生成的相对标识、摘要及元数据，快照按临时文件写入并原子替换，事务后可识别和清理孤立文件。快照和诊断保留期限可配置。项目备份默认包括规则、版本、必要元数据，允许显式选择带样本。导入先校验并预览，分配本地 ID、重写引用后事务提交。Profile、凭据和脱敏日志由独立生命周期管理，清理项目时提示相关选项。

操作系统凭据存储管 API Key，数据库只存引用。环境缺少可用凭据后端时，可以采用显式的会话内存模式。云端文件使用私有对象存储和授权访问，社区只接收经过字段过滤的独立发布包。
