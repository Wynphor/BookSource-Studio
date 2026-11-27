# BookSource Studio — P1 小说 MVP 交付与验收报告

## 1. 工作区状态与阶段结论

- **工作区状态**：`c:\Users\Lenovo\Desktop\workspaces\Programs\书源生成` 为非 Git 仓库（`git status` 返回 `fatal: not a git repository`），所有 P1 产物直接交付于当前工作区。
- **阶段结论**：
  - 本地工作台闭环、SQLite 持久化与迁移、公网地址策略与统一超时预算、启发式候选与手动 OpenAI-compatible Provider、P0 回归与 P1 端到端测试均已 **通过**。
  - **Android Legado `3.26101819` 真机实测**因当前环境缺少 `adb` 与 Android 设备，标为 **`待验证`（P1 发布待验）**，详见第 8 节补验步骤。
- **阶段范围边界**：第二格式适配（P2）、AI 自动审查与修复（P3）、社区投稿与云端部署（P4）未在本阶段实施；Pages 保持静态入口、社区示例目录、跨源诊断与本地同源工作台启动引导。

---

## 2. 主要改动清单

### 2.1 网络出口策略、超时预算与文档校正（需求 3）
- `apps/local-engine/local_engine/config.py`：新增 `runtime_mode: Literal["production", "controlled_test"] = "production"`、`default_fetch_timeout_seconds`、`max_fetch_redirects` 及 `controlled_test_ca_file`；生产模式禁止非空 `allowed_fetch_hosts` 与测试 CA 配置，实现生产与测试例外隔离。
- `apps/local-engine/local_engine/security.py`：
  - 将出口 IP 判断重构为默认拒绝的 `TargetUrlPolicy.is_public_ip()`（拦截 IPv4-mapped IPv6 如 `::ffff:127.0.0.1`、`::ffff:100.64.0.1`、`::ffff:169.254.169.254`，拦截 NAT64 `64:ff9b::/96`、6to4、Teredo、CGNAT `100.64.0.0/10`、Benchmarking `198.18.0.0/15`、TEST-NET、ULA、link-local 等全部非公网段）。
  - 提供 `TargetUrlPolicy.for_production()` 与 `TargetUrlPolicy.for_controlled_test()` 工厂方法。
  - 新增基于有界线程池 `ThreadPoolExecutor(max_workers=8)` 的异步方法 `resolve_and_validate_endpoints_async()` 与 `validate_url_async()`，解析等待不阻塞工作台事件循环。
  - 新增 `validate_ai_provider_endpoint()` 校验手动 AI 端点。
- `apps/local-engine/local_engine/fetcher.py`：
  - `HttpFetcher.fetch()` 使用单一 `asyncio.timeout(self.timeout_seconds)` 与递增剩余预算 `deadline`，使 DNS、TCP 连接、重定向循环与响应读取共享同一请求期限；同时缓存默认 `SSLContext` 避免同步加载系统证书库阻塞事件循环。
  - `DynamicBrowserFetcher` 维持 `controlled_test_only=True`、`ignore_https_errors=False`。
- `docs/p0-report.md`：第 4 节第 2 条已校正对 Playwright `context.route("**/*", ...)` 拦截范围的描述，明确其在 `route.continue_()` 后无法可靠拦截服务端 3xx 重定向跳转及底层非 HTTP/DNS 通道。

### 2.2 SQLite 持久化、不可变版本与并发一致性（需求 2）
- `apps/local-engine/local_engine/db/models.py`：扩展 `PageSnapshot`（`page_url`、`input_kind`）与 `SourceModel`（`draft_spec_json`、`draft_samples_json`、`draft_updated_at`）；新增 `TestRun`、`TestResult`、`ExportRecord`、`AiProvider`、`ModelBinding`、`ModelCall`、`RuleCandidate` 7 张 P1 ORM 表。
- `apps/local-engine/local_engine/db/migrations/versions/0003_p1_novel_mvp.py`：Alembic 迁移 `0002_add_snapshot_integrity -> 0003_p1_novel_mvp`，创建上述列、表、索引及 SQLite 不可变保护触发器 `trg_rule_sets_immutable`（`BEFORE UPDATE ON rule_sets` 拒绝原地篡改）。
- `apps/local-engine/local_engine/db/session.py`：新增 `run_migrations()`、`canonical_spec_sha256()`（忽略可选 `null` 字段以保证版本归一化后不误标过期）、`compute_samples_fingerprint()`、`write_export_atomic()`、`read_snapshot_verified()`。

### 2.3 启发式候选、手动 OpenAI-compatible Provider 与应用服务（需求 1、2、4）
- `core/heuristics.py`：实现 `suggest_rules()`、`suggest_full_spec()` 与 `compute_spec_diff()`，生成严格通过 `validate_css_selector` 的 v1 CSS 规则与字段级差异。
- `apps/local-engine/local_engine/ai/openai_provider.py` 与 `apps/local-engine/local_engine/ai/__init__.py`：实现 `OpenAICompatibleProvider`（对接 `/v1/models` 与 `/v1/chat/completions`，`SecretRedactingFilter` 日志与错误脱敏，密钥仅存会话内存 `InMemoryCredentialStore`）。
- `apps/local-engine/local_engine/schemas.py`：定义全部 P1 HTTP 请求/响应 Pydantic v2 契约。
- `apps/local-engine/local_engine/services/workbench.py` 与 `apps/local-engine/local_engine/services/__init__.py`：实现 `WorkbenchService`，覆盖项目生命周期、乐观锁冲突 (`409 REVISION_CONFLICT`/`VERSION_CONFLICT`)、失败回滚与磁盘快照清理、旧测试结果 `isStale` 标记、不可变版本保存、Legado 导出、启发式分析与手动 AI 预览/调用/确认应用。
- `apps/local-engine/local_engine/main.py`：接入迁移初始化、受控采集策略、P1 路由及 OpenAPI 响应定义，完整保留 P0 所有接口。

### 2.4 契约同步、Vue 3 本地工作台与 Pages 引导（需求 1、4、5）
- `packages/api-contracts/openapi.json`、`packages/api-contracts/src/generated/openapi.d.ts`：已同步 P1 全部接口与类型。
- `apps/web/src/api/client.ts`：封装全部 P1 强类型 API 客户端。
- `apps/web/src/views/HomeView.vue`、`apps/web/src/App.vue`：保持 Pages 静态入口与社区目录可用，提供本地工作台 PowerShell 启动与同源入口引导。
- `apps/web/src/views/WorkbenchView.vue` 及 `apps/web/src/components/workbench/`（`StageSamplesPanel.vue`、`RuleEditorPanel.vue`、`CandidatesAndAiPanel.vue`、`ChainTestAndExportPanel.vue`）：实现项目管理、四段 HTML 粘贴/上传/采集、表单与 JSON 规则编辑、逐段预览与诊断、四段联测与过期提示、不可变版本管理、Legado JSON 导出下载、启发式候选与手动 AI 片段预览/生成/差异确认（全部采用纯文本插值防 XSS，并保留全部 P0 `data-testid` 契约）。

### 2.5 P1 测试与验证脚本（需求 5）
- `tests/test_p1_01_network_policy_and_timeout.py`
- `tests/test_p1_02_persistence_and_concurrency.py`
- `tests/test_p1_03_heuristics_and_ai_provider.py`
- `tests/test_p1_04_workbench_e2e_browser.py`
- `scripts/run_p1_verify.ps1`
- 验收产物：`tests/artifacts/p1_chain_test_report.json`、`tests/artifacts/p1_legado_export_sample.json`

### 2.6 P1 修正轮改动文件（四项加固与回归）
- `apps/local-engine/local_engine/ai/mock_provider.py`：新增 `MockProviderState.chat_completion_calls` 计数，验证过期预览确认不会触发模拟 Provider 调用。
- `apps/local-engine/local_engine/schemas.py`：扩展 `PreviewGeneratePayloadRequest`/`Response`（`previewToken`、`previewDigest`、`projectRevision`、`providerEndpoint`、`snapshotId`、`snapshotSha256`、`currentSpec`、`failureContext`）、`GenerateCandidateRequest`（`previewToken`）、`StageTestResultDto`（`snapshotId`）与 `TestRunResponse`（`targetKind`、`targetVersionNumber`、`stageSnapshotIds`）。
- `apps/local-engine/local_engine/services/workbench.py`：
  1. AI 预览签发带 TTL 与全要素指纹（项目、revision、阶段、快照、规则草稿、上下文、Provider、Endpoint、模型）的 `previewToken`，调用前重算并拦截过期确认（`409 AI_PREVIEW_STALE`）。
  2. `apply_candidate` 单事务核验 `project.revision == cand.base_revision` 与 `expectedRevision`，使用条件 `UPDATE` 原子更新，拒绝旧候选覆盖手工修改（`409 CANDIDATE_STALE_BASE_REVISION`）。
  3. 指定 `ruleSetId` 联测严格从 `rule_set_samples` 读取版本绑定快照，缺失或磁盘不可用返回 `422 VERSION_MISSING_BOUND_SAMPLES` / `VERSION_SNAPSHOT_UNAVAILABLE`，并在报告中标注 `targetKind`、`targetVersionNumber` 与 `stageSnapshotIds`。
- `apps/web/src/views/WorkbenchView.vue`、`apps/web/src/components/workbench/StageSamplesPanel.vue`、`RuleEditorPanel.vue`、`CandidatesAndAiPanel.vue`、`ChainTestAndExportPanel.vue`：
  - 按 `projectId` 绑定子组件 `:key` 并在异步回调中校验请求序号与当前项目，切换时释放 Blob 下载 URL 并忽略滞后旧响应；
  - AI 预览面板完整展示 HTML 片段、规则草稿、附加上下文、目标 Endpoint 与模型，参数变更或 `409 AI_PREVIEW_STALE` 时清空并要求重新预览；
  - 候选卡片展示基准 revision 与过期提示（`CANDIDATE_STALE_BASE_REVISION`）；
  - 联测面板支持选择当前草稿或正式版本，并标注测试对象及各阶段快照 ID。
- 契约与测试：`packages/api-contracts/openapi.json`、`packages/api-contracts/src/generated/openapi.d.ts`、`tests/test_p1_02_persistence_and_concurrency.py`、`tests/test_p1_03_heuristics_and_ai_provider.py`、`tests/test_p1_04_workbench_e2e_browser.py`。

---

## 3. Windows PowerShell 复现命令

```powershell
# 1. 运行 P1 全量验证（契约同步 + legacy DB 生成 + TS 生成 + Vue 构建 + P0 回归 + P1 全部测试）
powershell -ExecutionPolicy Bypass -File .\scripts\run_p1_verify.ps1

# 2. 单独回归 P0 验证脚本
powershell -ExecutionPolicy Bypass -File .\scripts\run_p0_verify.ps1

# 3. 启动本地同源工作台（生产默认配置：http://127.0.0.1:18420/#/workbench）
powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1

# 4. 启动受控四段小说测试站点（供真机 Legado 补验使用）
.\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421
```

---

## 4. Alembic 迁移结果

- **当前 Head 版本**：`0003_p1_novel_mvp`（依赖 `0002_add_snapshot_integrity` <- `0001_initial_p0`）。
- **验证路径**：
  1. 空库初始化升级：`0001_initial_p0 -> 0002_add_snapshot_integrity -> 0003_p1_novel_mvp` 成功。
  2. 旧库迁移：`tests/fixtures/db/legacy_v0001_sample.db` 复制后升级至 `head`，旧数据（`proj-legacy-1`、`snap-legacy-1`、`rs-legacy-1`）完整保留，`page_snapshots.input_kind` 默认 `"manual"`、`page_url` 默认 `""`。
  3. 新增表：`test_runs`、`test_results`、`exports`、`ai_providers`、`model_bindings`、`model_calls`、`rule_candidates`。
  4. 不可变保护：SQLite 触发器 `trg_rule_sets_immutable` 在执行 `UPDATE rule_sets` 时抛出 `rule_sets rows are immutable` 错误阻止修改。

---

## 5. 四段测试报告（受控小说样本 E2E 实测）

来源：[p1_chain_test_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p1_chain_test_report.json)（由 Playwright Chrome 在同源工作台点击操作产生）：

- **关键词**：`星海`
- **测试对象**：`targetKind: "draft"`（`ruleSetId: null`）
- **检索 URL**：`https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7`
- **联测总状态**：`ok: true` · `isStale: false` · `durationMs: 18`
- **断言**：`expectedBookTitle = "星海漫游指南"`、`expectedContentSnippet = "木卫二监听站"`（全部通过）

| 阶段 | 状态 | 匹配数 | 使用快照 ID | 提取摘要 |
| --- | --- | --- | --- | --- |
| `search` | 通过 | `2` | `dd62fcc5-b3bc-4753-bb5a-f02dfc1702d6` | 首条命中《星海漫游指南》（作者 `林默`，`https://fixture.example.test/book/1001.html`），次条《深空档案》 |
| `detail` | 通过 | `1` | `8cdd5ea1-e48c-428b-b8ff-14a9b8e86fbc` | `title: "星海漫游指南"`, `author: "林默"`, `tocUrl: "https://fixture.example.test/book/1001/toc.html"` |
| `toc` | 通过 | `2` | `8378baf3-ea39-43b2-ad37-ad27c7782b6b` | 首章《第一章 启航信号》（`https://fixture.example.test/book/1001/ch-1.html`）、次章《第二章 轨道盲区》 |
| `content` | 通过 | `1` | `24cad4d5-5311-498a-95da-9eba646e1a44` | `title: "第一章 启航信号"`，正文含 `"木卫二监听站"` 与 `"主航道校准"` |

---

## 6. Legado `3.26101819` 导出样例

来源：[p1_legado_export_sample.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p1_legado_export_sample.json)（从 Chrome 工作台触发浏览器下载落盘）：

```json
[
  {
    "bookSourceComment": "Generated by BookSource Studio (SourceSpec v1, id=e9befa97-78ee-40e4-89bf-8606af65ac36)",
    "bookSourceName": "星海小说测试站",
    "bookSourceType": 0,
    "bookSourceUrl": "https://fixture.example.test",
    "customOrder": 0,
    "enabled": true,
    "enabledCookieJar": false,
    "enabledExplore": false,
    "lastUpdateTime": 0,
    "respondTime": 180000,
    "ruleBookInfo": {
      "author": "@css:#book-detail .detail-author span@text",
      "coverUrl": "@css:#book-detail img.detail-cover@src",
      "intro": "@css:#book-detail .detail-intro@text",
      "name": "@css:#book-detail .detail-title@text",
      "tocUrl": "@css:#book-detail a.toc-entry@href"
    },
    "ruleContent": {
      "content": "@css:#chapter-content@text",
      "title": "@css:h1.chapter-heading@text"
    },
    "ruleSearch": {
      "author": "@css:.book-author@text",
      "bookList": "@css:#search-results .book-card",
      "bookUrl": "@css:a.book-link@href",
      "name": "@css:.book-title a@text"
    },
    "ruleToc": {
      "chapterList": "@css:#chapter-list > li > a",
      "chapterName": "text",
      "chapterUrl": "href"
    },
    "searchUrl": "https://fixture.example.test/search?q={{key}}",
    "weight": 0
  }
]
```

---

## 7. P0 回归与 P1 自动化测试实测汇总

执行命令：
- `powershell -ExecutionPolicy Bypass -File .\scripts\run_p1_verify.ps1` → 退出码 `0`（**`30 passed in 98.11s`**，0 failed，0 skipped）

| 测试类别 | 覆盖范围 | 结果 |
| --- | --- | --- |
| **前端静态构建与类型检查** | `vue-tsc --noEmit`、`vite build`（根路径 `/`）、`vite build --outDir dist-subpath`（`/booksource-studio/`）、`openapi-typescript` 同步 | **通过** |
| **P0-01 ~ P0-09 回归（21 项）** | 静态入口、Chrome/Edge/Firefox 跨源配对与降级、Playwright 持久 Profile 锁、HTTP/动态采集、SourceSpec v1、Legado 金样、SQLite 迁移、Mock Provider、安全边界 | **21/21 通过** |
| **P1-01 网络策略与超时（模拟解析器 + 受控服务）** | 默认拒绝非公网 IP（含 CGNAT、IPv4-mapped IPv6、NAT64、Benchmarking、Teredo）、生产/测试配置隔离、DNS+连接+重定向统一期限 `504`、非阻塞 DNS 事件循环延迟 `< 0.25s` | **3/3 通过** |
| **P1-02 持久化、并发与版本快照联测（本地 SQLite）** | `legacy_v0001_sample.db -> 0003` 升级、`trg_rule_sets_immutable` 不可变触发器、重启恢复历史版本、编辑规则/换样本后 `STALE` 标记、并发保存 `409`、DB 提交失败无孤儿文件且重试一致；**修正 4 回归**：替换正文样本后，`v1` 联测仍读取旧绑定快照、草稿联测读取新快照并标注 `targetKind`/`stageSnapshotIds`，缺失/丢失快照返回 `422 VERSION_MISSING_BOUND_SAMPLES` / `VERSION_SNAPSHOT_UNAVAILABLE` | **3/3 通过** |
| **P1-03 启发式、手动 Provider 与预览/基准校验（受控模拟服务）** | 启发式生成+确认应用+四段通过+导出；OpenAI-compatible 配置/脱敏/连接校验/`AI_TIMEOUT`/`AI_INVALID_JSON`/`AI_INVALID_SCHEMA` 故障隔离；**修正 1 回归**：预览含片段/规则/上下文/Provider 端点/模型，切换阶段（search->content）、换样本、改草稿、改 Provider 均返回 `409 AI_PREVIEW_STALE` 且 `chat_completion_calls` 为 0 增量；**修正 2 回归**：手工修改推进 revision 后，旧启发式与旧 AI 候选均返回 `409 CANDIDATE_STALE_BASE_REVISION`（`fieldPath="baseRevision"`）且不覆盖手工修改 | **2/2 通过** |
| **P1-04 同源工作台浏览器 E2E（Chrome 实测）** | 无引擎静态引导页 + Chrome 全流程；版本 `v2` 联测显示对象与阶段快照 ID；AI 预览显示端点/规则/上下文；**修正 3 回归**：有导出项目 A 切到无导出项目 B 后导出区清空并触发 `URL.revokeObjectURL`，路由延迟 A 响应并快速切换 `A -> B` 后工作台保持显示 B 且忽略滞后响应 | **1/1 通过** |

---

## 8. Android Legado `3.26101819` 实测与补验步骤 — **`P1 发布待验`**

- **环境限制**：本机无 `adb`、无连接 Android 设备，未能在真机 Android Legado `3.26101819` 中执行实机导入与四段抓取。
- **当前状态**：**`待验证`（P1 发布待验）**。

| 验证环节 | 目标版本 | 实测结果 | 备注 |
| --- | --- | --- | --- |
| 导入书源 JSON | Android Legado `3.26101819` | `待验证` | 需在真机导入导出 JSON |
| 搜索（关键字 `星海`） | Android Legado `3.26101819` | `待验证` | 验证 `ruleSearch` 命中《星海漫游指南》 |
| 详情页 | Android Legado `3.26101819` | `待验证` | 验证书名、作者、简介、封面与 `tocUrl` |
| 目录页 | Android Legado `3.26101819` | `待验证` | 验证两章顺序与 `chapterUrl` |
| 正文页 | Android Legado `3.26101819` | `待验证` | 验证第一章正文完整显示 |

### 补验步骤
1. 在局域网主机启动受控四段小说站：
   ```powershell
   .\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421
   ```
   （若真机测试需要 `https://`，可前置 TLS 反代或配置内网 HTTPS 域名，并将 `p1_legado_export_sample.json` 中的 `bookSourceUrl` 与 `searchUrl` 主机替换为真机可达地址。）
2. 在 Android 设备打开 **Legado `3.26101819`** → 我的 → 书源管理 → 本地导入（或网络导入）修改好测试域名后的 Legado JSON。
3. 在 Legado 中搜索 `星海`，依次打开《星海漫游指南》详情、进入目录、阅读《第一章 启航信号》正文，并记录导入、搜索、详情、目录、正文五项实测截图/结果后更新本表。
