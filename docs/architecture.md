# BookSource Studio 产品与架构

## 产品需求

面向制作、维护和分享小说书源的用户。初学者从分析结果和 AI 候选起步，维护者能直接编辑规则、定位失败并导出历史版本，社区贡献者可以提交用于其他阅读器的配置。产品以 Web 工作台呈现。

| 能力 | 用户操作 | 首次交付 |
| --- | --- | --- |
| 采集和分析 | 输入站点和样本 URL，使用 HTTP 或专用浏览器抓取页面，查看结构和候选字段。也可导入可复现的 HTML 样本。 | P1 |
| 混合生成 | 人工编辑、启发式候选和用户指定模型的建议共用同一规则模型。逐段预览并确认候选。 | P1 |
| 验证和管理 | 从搜索命中一路验证详情、目录和正文。保留样本来源、结果和规则版本，支持定位错误、比较及回滚。 | P1 基础测试，P2 完整调试 |
| 适配与导出 | 按目标格式查看支持范围、取得书源文件并在阅读器中验证。 | P1 Legado 3，P2 第二格式 |
| 本地浏览器状态 | 使用独立 Profile，在关闭后保留站点持久化数据，可单独清理和重新登录。 | P0 验证，P1 集成 |
| 模型审查与修复 | 按任务选模型，生成补丁、复测并人工确认。 | P3 |
| 社区 | 浏览、搜索、下载或复制公开书源，通过 GitHub PR 投稿及更新，通过 Issue 反馈。 | P0 静态入口，P4 完整流程 |
| 内容扩展 | 在统一结构上增加漫画图片顺序、音频资源及对应阅读器能力。 | P5 |

首版工作流为创建项目 → 提供网页 → 采集并生成候选 → 手工编辑 → 四段测试 → 确认版本 → 导出 → 在阅读器验收。支持用户有权访问的页面。页面登录状态服务于本地采集，目标阅读器使用自身的访问环境。首期规则兼容范围见[书源模型与适配器](source-and-adapters.md)。

## 运行环境

| 环境 | 主要职责 | 栈 |
| --- | --- | --- |
| GitHub Pages | 产品入口、文档、公开社区索引和下载，外加本地工作台启用引导。 | Vue 3、TypeScript、Vite、GitHub Actions |
| Local Engine | 提供同一前端构建的本地入口，承担 HTTP 采集、Playwright、快照、规则测试、适配器、AI 调用和本地数据。 | Python、FastAPI、Pydantic、Playwright、SQLite、SQLAlchemy、Alembic |
| Cloud Backend | 后续独立部署，提供用户、权限、项目、任务和可选同步。 | FastAPI、PostgreSQL、对象存储、Worker |

Pages 使用哈希路由，构建和资源引用使用统一基础路径，分别验证根路径和仓库子路径。GitHub Actions 发布静态产物。主工作台通过本机 FastAPI 提供的同源界面运行。Pages 可提供用户主动触发的连接入口，直接跨源连接以 P0 浏览器实测结果为准。连接拒绝、引擎未启动或配对失败时，用户可转入同源工作台。 [GitHub Pages 工作流](https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-workflows-with-github-pages) · [Vite 基础路径](https://vite.dev/guide/static-deploy.html#github-pages) · [Chrome 本地网络权限](https://developer.chrome.com/docs/modern-web-guidance/guides/security/local-network-access)

含业务数据的项目保存在本机 SQLite。可选的浏览器 UI 偏好使用站点本地状态，网页登录状态由独立 Playwright Profile 管理。云端部署共用业务契约、核心规则和适配器，云端访问使用独立身份与执行策略。Profile、快照文件、密钥与同步业务数据的边界见[API 与数据](api-and-data.md)。

## 模块依赖

```text
apps/web（工作台、社区、API Client） → packages/api-contracts
apps/local-engine（FastAPI）       → application + infrastructure
apps/cloud-api（P4，FastAPI）      → application + infrastructure
application                       → core + ports
infrastructure                    → ports + 操作系统 SDK 与驱动
adapters                          → core/source-model + adapter contract
content/novel                     → core/source-model + core/rules
core                              → 声明式规则模型、解析和测试
community tooling                  → schema + 适配器能力和离线校验
```

| 边界 | 负责内容 |
| --- | --- |
| 前端 API Client | 选择本地同源、经配对的本地跨源或云端传输，消费 OpenAPI 生成类型。工作台流程调用应用服务。 |
| 应用服务 | 项目、采集、规则、测试、版本、导出与任务，编排领域能力，管理事务。P3 加入模型修复编排。 |
| 核心 | `SourceSpec`、声明式解析、字段诊断和可在样本上运行的测试。纯规则执行以显式输入为边界。 |
| 适配器 | 读取同一核心模型，独立校验与映射目标语义。适配器之间保持独立。 |
| 基础设施 | HTTP、Playwright、数据库、快照文件、系统凭据和 AI Provider；实现应用层端口。 |
| 内容模块 | 小说模块定义阶段及输出。漫画、音频通过新增能力和 schema 版本扩展。 |
| 社区 | Pages 消费静态索引，CI 校验投稿并生成发布产物，维护者负责审核。 |

建议 P0 只建立验证必需的目录。后续按职责逐步形成 `apps/web`、`apps/local-engine`、`packages/api-contracts`、`core/`、`adapters/`、`tests/fixtures/` 与 `community/`。主代码、契约和首期社区构建可以放在同一仓库，独立社区和文档仓库留待 P4 评估。P0 记录 Python 与 Node 版本、依赖锁定方式和 Windows 可执行命令。
