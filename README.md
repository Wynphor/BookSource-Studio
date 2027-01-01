# BookSource Studio V2

精简、高成功率的本地小说书源生成工具，专注服务 **Legado 3 / Docker Reader** 与 **OpenAI 兼容大模型**。

> V1 全量平台（云端 API / PostgreSQL / S3 / 社区账本 / 第二阅读器 / 审计体系）已完整归档在 Git 分支 `archive/v1-full-platform` 与标签 `v1-archive-full`。

## 核心闭环

1. **真实采集**：默认走系统代理 / VPN Fake-IP（`trust_env=True`），支持 HTTP → Playwright 无头浏览器自动回退，并提供「打开浏览器登录」复用站点 Cookie。
2. **DOM 蒸馏**：自动剥离脚本/样式/广告噪声，折叠长列表/长章节但保留**首尾项与翻页链接**（确保倒序检测与续页提取准确），把 200KB 脏页面压到 ~5–8KB 再喂给大模型。
3. **AI 自动生成与自修（最多 3 轮）**：启发式出初稿 → 大模型生成规则 → 本地四段 + Legado 3 兼容性实测 → 把精确诊断和失败片段回喂模型自动修复，保留得分最高的一轮。
4. **真机内核验收**：内置一键对接 Docker Reader（`reader3` API），完成「保存 → 搜索 → 详情 → 目录 → 正文」五步实测。
5. **旧书源导入修复**：粘贴现有 Legado JSON（绝不执行 JS）反向导入，交由 AI 或简表修复后重新导出。

## 快速启动（Windows PowerShell）

```powershell
# 1. 构建前端
Push-Location apps/web
npm run build
Pop-Location

# 2. 启动本地引擎（http://127.0.0.1:18420/）
powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1
```

打开 [http://127.0.0.1:18420/](http://127.0.0.1:18420/)，点击「设置」填入：
- **手机 Legado Web 服务**（推荐高频调试）：手机打开 Legado → 我的 → Web 服务 → 开启，把地址填入（如 `http://192.168.1.10:1122`），即可「一键推送到手机 Legado」（免扫码、免开防火墙）。
- **OpenAI 兼容接口**：`Base URL`、`API Key`、`模型名`（也支持环境变量 `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL`）。
- **Docker Reader 地址**：默认 `http://127.0.0.1:18080`。

### 手机真机验证（三种方式）

1. **一键直推（最推荐）**：工作台点「一键推送到手机 Legado」，电脑直接 `POST /saveBookSources` 写入手机。
2. **离线 JSON 二维码（零网络 / 免防火墙）**：工作台点「二维码 / 链接导入」→「离线 JSON 二维码」，Legado 扫一扫直接导入完整书源（`≤1800` 字节）。
3. **局域网网络链接 & 二维码（`yckceo` 样式）**：加 `-Lan` 参数启动以监听局域网（需在防火墙放行 TCP `18420`），提供 `/api/projects/{id}/legado.json` 与 `legado://import/bookSource?src=...`：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1 -Lan
   ```

## 验证与真实站点基准

```powershell
# 快速回归（Core + 本地引擎 + 前端 TS 与构建）
powershell -ExecutionPolicy Bypass -File .\scripts\run_verify.ps1

# 真实小说站基准测试（可选 --use-ai / --reader-url）
.\.venv\Scripts\python.exe scripts\benchmark_sites.py --config benchmarks\sites.json
.\.venv\Scripts\python.exe scripts\benchmark_sites.py --use-ai --reader-url http://127.0.0.1:18080
```

## 目录结构

| 目录 | 说明 |
| --- | --- |
| `core/` | 保留的黄金规则内核：`SourceSpec v1`、CSS/XPath/JSONPath/正则净化、四段与分页执行器、启发式、Legado 反向导入 |
| `adapters/legado3.py` | 唯一阅读器适配器：Legado 3.26101819 兼容校验与导出 |
| `apps/local-engine/` | 精简本地引擎（stdlib `sqlite3` 3 张表、代理友好采集、DOM 蒸馏、OpenAI 多轮自修、Docker Reader 实测） |
| `apps/web/` | 单页流式工作台（5 个 Vue 组件） |
| `benchmarks/` | 真实小说站基准配置 |
| `docs/source-and-adapters.md` | 规则语义与 Legado 映射参考 |
