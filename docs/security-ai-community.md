# 本地安全 AI 与书源社区

## 本地引擎边界

Local Engine 默认只监听 `127.0.0.1`，工作台使用同一来源。API 约束预期 `Host` 和写请求 `Origin`，健康检查只公开最小状态，业务资源要求会话授权。页面使用安全的本地会话机制，敏感操作校验来源及请求授权。若 P0 证明 Pages 跨源连接满足目标浏览器和用户体验，可显式启用单次兑换、有过期时间的配对码。服务只允许配置的准确 `Origin`，令牌仅保存在运行中的页面，退出后撤销。共享的 `github.io` 项目路径属于同一个浏览器来源，站点路径无法作为授权边界，跨源启用需考虑此风险。 [FastAPI CORS](https://fastapi.tiangolo.com/tutorial/cors/) · [Chrome 本地网络访问](https://developer.chrome.com/docs/modern-web-guidance/guides/security/local-network-access)

采集明确区分目标站点、浏览器 Profile 与模型端点。HTTP 采集只接受经过规范化的允许目标，核验 DNS 与实际连接地址，限制重定向、超时、响应尺寸和并发。浏览器采集的主页面、跳转和子资源应采用相同的目的地策略，并通过受控网络出口约束。P0 使用已授权的测试页面验证这些能力，无法证明出口边界时，动态模式先限定在经过审查的测试环境。SSE 和云端 API 同样受资源所有权与鉴权控制。页面仅以转义数据、结构树或安全文本预览，声明式选择器和提取器受资源预算限制。 [OWASP 服务器请求防护](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)

## 专用浏览器 Profile

通过 Playwright `launch_persistent_context` 和应用自有目录保存站点 Cookie、LocalStorage、IndexedDB 等持续状态。使用正常方式关闭并重新打开后验证实际结果。登录有效期和会话级状态仍受浏览器及站点行为影响。Profile 使用随机内部路径和独占锁，浏览器退出及引擎异常后可恢复。界面支持查看使用状态、关闭会话和清除专用浏览数据。通过摘要和人工检查确认应用不使用日常浏览器目录，发布包、日志和项目备份遵循 Profile 的隔离边界。 [Playwright 持久化上下文](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context)

## 手动 AI Provider

用户明确配置 Provider、端点、模型、超时和任务绑定。P0 用无密钥的受控模拟服务验证契约，P1 先实现一种 OpenAI-compatible 接口。支持列表随适配器扩展到原讨论提到的其他提供方。模型密钥仅交给本地引擎的凭据端口，调用记录保存用量、延迟、状态及脱敏诊断。

| 契约 | 行为 |
| --- | --- |
| `validate_connection(config)` | 使用显式用户操作验证连接，返回可诊断结果与能力。 |
| `generate(request)` | 按任务绑定发送用户预览过的最小页面片段、规则和结构化报错。返回候选 JSON 与用量。 |
| `list_models()` | 在 Provider 支持的情况下提供选项，允许用户直接填写已知模型名。 |
| `estimate_usage()` | 可选提供预算估计，以实际返回用量记录调用。 |

页面、站点指令和模型回复均投递为数据。模型输出包含候选规则或相对基准版本的补丁、理由和不确定项。引擎按大小、JSON、schema、选择器和目标能力校验，再执行确定性样本测试。用户看到差异、测试结果及实际发送的数据范围后确认。P3 的修复只产生新版本或独立候选，重复应用和旧基准由事务检查。缺少模型配置或调用失败时，用户可以继续分析、手工编辑、测试和导出。

## GitHub 社区

发布对象由 `manifest.json` 和 `source.json` 组成。清单记录 `id`、递增 `revision`、内容类型、展示名、贡献者、来源、许可、变更摘要、适配器及测试证据。投稿工具允许预览所生成的公开字段。快照、章节正文、浏览登录状态和模型密钥保留在各自的本地边界。

用户导出投稿包并在 GitHub 网页开 PR。Actions 离线校验 schema、目录结构、重复 ID、版本、许可字段和目标导出能力，维护者查看兼容证据并决定是否合并。外部 PR 校验保持只读，使用可信校验脚本处理投稿文件，独立于发布凭据。默认分支构建 `community/index.json`、规则文件和目标下载文件。索引携带 `indexVersion` 和条目版本，静态页面检查 URL 路径范围、大小、格式和条目一致性。复制条目生成本地项目并保留来源版本。发现更新时显示差异和导入选项，通过 PR 更新或下架，通过 Issue 模板反馈失效或权利问题。
