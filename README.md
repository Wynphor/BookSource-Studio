# BookSource Studio

BookSource Studio 是面向小说网站的 Web 书源开发工具。GitHub Pages 提供公共入口和书源社区，FastAPI 本地引擎负责网页采集、持久化浏览器、规则测试和用户配置的 AI 调用。统一书源模型和阅读器适配器连接生成、测试与导出。可选的云端后端、漫画和听书分阶段建设。

## 使用

[公开书源社区](https://wynphor.github.io/BookSource-Studio/#/community)支持在浏览器中检索书源、下载阅读器格式和社区导入包。创建和编辑项目、采集样本、调试与联测、AI 审查修复以及导入社区包，在本机同源工作台完成。

### Windows 本地工作台

安装 Python 3.13、uv 和 Node.js 22 后，在仓库根目录运行以下 PowerShell 命令。

```powershell
uv sync --locked
Push-Location apps/web
try {
    npm ci
    if ($LASTEXITCODE -ne 0) { throw '前端依赖安装失败' }
    npm run build
    if ($LASTEXITCODE -ne 0) { throw '前端构建失败' }
} finally {
    Pop-Location
}
powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1
```

打开 [本地工作台](http://127.0.0.1:18420/#/workbench)。使用受控环境的动态采集时，先运行 `uv run playwright install chromium`。AI 功能由用户在工作台内配置 Provider 和模型。

### 云端 API 与 Worker

云端是独立的 FastAPI、Worker 与 PostgreSQL 服务。运行 `uv sync --locked --extra cloud` 安装可选依赖，再按[云端启动说明](docs/p4-cloud-report.md#3-windows-可复现启动与验证命令)配置运行库和私有存储。GitHub Pages 提供公开静态入口，本地引擎和云端进程各自运行。

## 开发入口

| 文件 | 用途 |
| --- | --- |
| [产品与架构](docs/architecture.md) | 需求、运行环境、模块依赖和技术栈。 |
| [书源模型与适配器](docs/source-and-adapters.md) | 规则数据、四段联测、适配器和格式验收。 |
| [API 与数据](docs/api-and-data.md) | API、任务状态、SQLite 表、文件和凭据。 |
| [安全、AI 与社区](docs/security-ai-community.md) | 本地引擎信任边界、浏览器状态、模型配置和 GitHub 投稿。 |
| [规划审查与路线图](docs/review.md) | 审查结论、实施调整、P0–P5 阶段与放行条件。 |
| [P0 验证任务](docs/phase-0.md) | 九项技术验证、可复现记录和阶段出口。 |
| [Antigravity 提示词](docs/antigravity.md) | 通用上下文、P0–P5 实施提示词和 Codex 复审提示词。 |

在 Antigravity 打开本文件夹，首次会话依次粘贴[通用上下文](docs/antigravity.md#通用上下文)和 [P0 实施提示词](docs/antigravity.md#p0-验证架构和契约)。阶段交付后，把 [Codex 复审提示词](docs/antigravity.md#codex-阶段复审)和 Antigravity 的交付摘要发回当前对话，便于按实际改动和验收证据检查。

## 需求依据

交接采用原讨论的最终蓝图与决策清单。浏览器本地状态包括 BookSource Studio 专用 Profile 内的网站数据。手动 AI 指用户配置模型和任务绑定。首发部署以 Pages 和本地引擎为主，云端后端独立建设。本地同源入口优先、首批规则子集、表的创建时机和第二阅读器选择记录在审查文档中。 [书源生成建议原讨论](https://chatgpt.com/share/6b08019c-9624-83e8-af60-e258baa62381)
