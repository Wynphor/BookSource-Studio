# BookSource Studio — P2 调试与多格式交付与验收报告

## 1. 工作区状态与阶段结论

- **工作区状态**：`c:\Users\Lenovo\Desktop\workspaces\Programs\书源生成` 为非 Git 仓库，所有 P2 产物直接交付于当前工作区，并保持 P0/P1 本地同源工作台、SQLite 迁移、`SourceSpec` v1 与 `Legado3Adapter` 向后兼容。
- **阶段结论**：
  - **静态契约验证与本地自动化端到端验证**：**通过**（`powershell -ExecutionPolicy Bypass -File .\scripts\run_p2_verify.ps1` 退出码 `0`，OpenAPI/TypeScript 契约同步、Vue 3 根路径与 `/booksource-studio/` 子路径构建、**`42 passed in 137.83s (0:02:17)`**，0 failed，0 skipped）。
  - **Android Legado `3.26101819` 真实阅读器实测**：当前环境无 `adb` 与连接设备，标为 **`待验证`**（见第 8 节补验步骤）。
  - **VS Code Code Novel Reader `0.7.4` (`xiaoyangxea.code-novel-reader`) 真实插件实测**：本机存在 VS Code CLI（`D:\Program Files (x86)\Microsoft VS Code\bin\code.cmd`），但当前未安装小说阅读器扩展（`code --list-extensions` 无匹配），标为 **`待验证`**（见第 8 节补验步骤）。

---

## 2. P2 改动与新增文件清单

### 2.1 规则引擎、同 URL 联测与结构调试
- `core/runner.py`：新增 `test_chain_by_stage()` 与共享断言辅助 `_execute_chain_assertions()`，按阶段绑定快照读取而非按 URL 覆写，校验各段提取出的 URL 与下一段样本 `pageUrl` 一致性，并在 `StageTestResult` 中记录 `durationMs`。保留原 `test_chain()` 兼容 P0 测试。
- `core/inspector.py`（新增）：实现安全 HTML DOM 树构建 `build_dom_tree()`（预算 `MAX_DOM_NODES=5000`、节点/深度截断、剥离 `on*` 事件属性与脚本执行）与单段字段命中调试 `preview_stage_with_hits()`（输出 `fieldHits`、`matchedPaths`、`sampleValues`、`failureReason`、`failureSummary`）。

### 2.2 第二个独立格式适配器与能力门控
- `adapters/base.py`：统一 `AdapterExportError`，并在 `build_default_registry()` 中注册 `Legado3Adapter` 与 `CodeNovelReaderAdapter`。
- `adapters/legado3.py`：复用 `adapters.base.AdapterExportError`。
- `adapters/code_novel_reader.py`（新增）：实现 `CodeNovelReaderAdapter`（固定对标 `xiaoyangxea/code-novel-reader@7d8215c7fdc539a0939420eff8dabf6aca9769b5` v`0.7.4`），支持 `check()` 字段级阻断诊断与确定性 `export()`。两款适配器均严格声明 `selectors=["css_v1"]`，未开放未经端到端验证的 XPath、JSONPath 与正则能力。
- `adapters/__init__.py`：导出 `CodeNovelReaderAdapter`、`CODE_NOVEL_UPSTREAM_REF`、`AdapterExportError`。

### 2.3 SQLite 迁移、任务编排与本地引擎 API
- `apps/local-engine/local_engine/db/models.py`：新增 `Job`（`uq_jobs_project_op_idempotency`、`dedup_fingerprint`、`cancel_requested`）与 `JobEvent`（`uq_job_events_job_seq`）ORM 表。
- `apps/local-engine/local_engine/db/migrations/versions/0004_p2_jobs_and_events.py`（新增）：Alembic 迁移 `0003_p1_novel_mvp -> 0004_p2_jobs_and_events`。
- `apps/local-engine/local_engine/ai/openai_provider.py`：在 `generate()` 中显式透传 `asyncio.CancelledError` 以支持任务中断取消。
- `apps/local-engine/local_engine/services/jobs.py`（新增）：实现 `JobManager`，支持网页采集与已确认 AI 生成任务入队、`idempotencyKey` 去重、`previewToken` 单次消费防重放（`409 AI_PREVIEW_ALREADY_CONSUMED`）、协作取消回滚（零残留文件/零 DB 变更）、`Last-Event-ID`/`afterSeq` SSE 断线续订及重启恢复中断任务（`ENGINE_RESTARTED`）。
- `apps/local-engine/local_engine/services/workbench.py`：改用 `test_chain_by_stage()` 并在 `_load_bound_page_samples(strict=True)` 核验各段快照摘要与 URL；新增 `get_snapshot_dom_tree()`、`debug_stage()`（历史版本强制绑定自身不可变规则与快照，`422 IMMUTABLE_VERSION_BINDING`）、`compare_versions()`、`check_adapter_compatibility()`、`acquire_capture_html()`/`commit_captured_snapshot()`、`prepare_ai_generation()`/`persist_ai_generation_result()`。
- `apps/local-engine/local_engine/services/__init__.py`：导出 `JobManager`。
- `apps/local-engine/local_engine/schemas.py`：新增 `SnapshotDomTreeResponse`、`StageDebugRequest`/`Response`、`VersionCompareResponse`、`AdapterCheckRequest`、`JobEventDto`、`JobResponse`、`StartCaptureJobRequest`、`StartAiGenerateJobRequest` 等 P2 Pydantic v2 契约。
- `apps/local-engine/local_engine/main.py`：接入 `JobManager` 生命周期与恢复；CORS 允许 `Last-Event-ID`；开放 P2 路由：
  - `GET /api/v1/snapshots/{snapshot_id}/dom-tree`
  - `POST /api/v1/projects/{project_id}/debug/stage`
  - `GET /api/v1/sources/{source_id}/versions/compare`
  - `POST /api/v1/adapters/{adapter_id}/check`
  - `POST /api/v1/websites/{website_id}/capture/jobs`（`202`）
  - `POST /api/v1/rules/generate/jobs`（`202`）
  - `GET /api/v1/jobs`、`GET /api/v1/jobs/{job_id}`、`POST /api/v1/jobs/{job_id}/cancel`、`GET /api/v1/jobs/{job_id}/events`（SSE）。

### 2.4 契约、Vue 3 调试工作台与测试夹具
- `packages/api-contracts/openapi.json`、`packages/api-contracts/src/generated/openapi.d.ts`：同步 P2 OpenAPI 与 TypeScript 类型。
- `apps/web/src/api/client.ts`：封装 P2 调试、版本比较、适配器检查、任务提交/取消及带 `Authorization` + `Last-Event-ID` 的 SSE 流订阅 `subscribeJobEvents()`。
- `apps/web/src/components/workbench/DomTreeNodeView.vue`（新增）：安全纯文本递归 DOM 树节点组件（高亮命中 `cssPath`）。
- `apps/web/src/components/workbench/DebugInspectorPanel.vue`（新增）：HTML 结构树、字段命中预览表（位置/样本值/失败原因）、单段调试与规则/样本版本比较面板。
- `apps/web/src/components/workbench/JobsMonitorPanel.vue`（新增）：任务列表、进度事件流、取消任务、手动断线/续订 SSE 与页面重载自动恢复订阅。
- `apps/web/src/components/workbench/StageSamplesPanel.vue`、`CandidatesAndAiPanel.vue`、`ChainTestAndExportPanel.vue`、`apps/web/src/views/WorkbenchView.vue`：接入异步任务入口、四段报告单段诊断与快照摘要、多适配器选择/兼容检查/导出与阻塞诊断展示（全量使用纯文本插值，无 `v-html`）。
- 受控样本与脚本：`tests/fixtures/novel_site_same_page/{search.html,book_and_toc.html,chapter1.html,chapter2.html}`、`tests/fixtures/specs/valid_novel_same_page_v1.json`、`tests/fixtures/golden/code-novel-reader-sample.json`、`scripts/export_contracts.py`、`scripts/serve_fixture_site.py`、`scripts/run_p2_verify.ps1`（新增）。
- P2 自动化测试与产物：`tests/test_p2_01_same_url_snapshot_chain.py`、`tests/test_p2_02_debug_workbench_and_compare.py`、`tests/test_p2_03_jobs_sse_cancel_and_idempotency.py`、`tests/test_p2_04_code_novel_reader_and_migration.py`、`tests/test_p2_05_workbench_e2e_browser.py`；产物 `tests/artifacts/p2_same_url_chain_report.json`、`tests/artifacts/p2_job_reconnect_and_cancel_evidence.json`、`tests/artifacts/p2_legado_same_page_export.json`、`tests/artifacts/p2_code_novel_reader_export.json`。

---

## 3. Windows PowerShell 复现命令

```powershell
# 1. 运行 P2 全量验证（契约同步 + legacy DB 生成 + TS 生成 + Vue 根/子路径构建 + P0/P1/P2 全部 42 项测试）
powershell -ExecutionPolicy Bypass -File .\scripts\run_p2_verify.ps1

# 2. 单独运行 P2 修正项重点回归（事务回滚 / 确认重预览与幂等冲突 / 多链接目录映射与契约 / 浏览器竞态与取消隔离）
.\.venv\Scripts\python.exe -m pytest tests/test_p2_03_jobs_sse_cancel_and_idempotency.py tests/test_p2_04_code_novel_reader_and_migration.py tests/test_p2_05_workbench_e2e_browser.py -v

# 3. 单独运行 P2 全部 5 个测试文件
.\.venv\Scripts\python.exe -m pytest tests/test_p2_01_same_url_snapshot_chain.py tests/test_p2_02_debug_workbench_and_compare.py tests/test_p2_03_jobs_sse_cancel_and_idempotency.py tests/test_p2_04_code_novel_reader_and_migration.py tests/test_p2_05_workbench_e2e_browser.py -v

# 4. 回归 P0 / P1 验证脚本
powershell -ExecutionPolicy Bypass -File .\scripts\run_p0_verify.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\run_p1_verify.ps1

# 5. 启动本地同源工作台（http://127.0.0.1:18420/#/workbench）
powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1

# 6. 启动受控小说站点（含 P1 四段站点与 P2 同页站点路由，供真机/VS Code 补验使用）
.\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421
```

---

## 4. 同 URL 快照联测与旧库迁移回归

### 4.1 同 URL 快照联测证据
来源：[p2_same_url_chain_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p2_same_url_chain_report.json)

- **共享地址**：`detail` 与 `toc` 均使用 `https://fixture.example.test/book/2001.html`，但 HTML 互不包含对方区域（`detail` 仅含 `#book-detail`，`toc` 仅含 `#chapter-list`）。
- **版本 `v1` 联测（即使后续草稿已替换该 URL 快照）**：
  - `detail` 实际读取快照 `9762378f-283f-43af-a309-1ddba900e382`（SHA-256 `7d1b12ab...`），提取 `title: "轨道回声 v1"`、`resolvedTocUrl: "https://fixture.example.test/book/2001.html"`。
  - `toc` 实际读取快照 `ea7f0ded-fbe8-4dd6-8d77-52fdbeb39133`（SHA-256 `942eba27...`），提取 1 章《第一章 静止轨道 v1》。
- **新草稿联测**：
  - `detail` 读取新快照 `068fe7b8-663e-4101-8cf9-8fab64ef212d`（SHA-256 `77dad400...`），提取 `title: "轨道回声 v2"`。
  - `toc` 读取新快照 `af3e7d50-90da-4cd1-91fd-8700933cba62`（SHA-256 `51e12244...`），提取 2 章（`v2`）。
- **不同 URL 回归**：`differentUrlRegressionOk: true`（`detail.html` 与 `toc.html` 不同 URL 场景通过）。

### 4.2 旧项目数据库迁移回归
- `legacy_v0001_sample.db`（`0001_initial_p0 -> 0004_p2_jobs_and_events`）：升级后可正常打开 `proj-legacy-1`、读取版本 `rs-legacy-1` 并导出 Legado JSON；尝试导出 `code-novel-reader` 时返回 `422 ADAPTER_SEPARATE_TOC_UNSUPPORTED`。
- P1 库（`0003_p1_novel_mvp -> 0004_p2_jobs_and_events`）：升级后可打开 `proj-p1-1`、执行版本绑定四段联测并通过双格式导出（`legado-3` 与 `code-novel-reader`）。

---

## 5. 可查询任务断线续订与取消一致性证据

来源：[p2_job_reconnect_and_cancel_evidence.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p2_job_reconnect_and_cancel_evidence.json)

1. **SSE 断线续订（API + Chrome 整页刷新实测）**：
   - 采集任务 `e4a734c7-3acb-43cc-94c7-c58ea146b4ce` 在 `seq=3`（`RUNNING`, `progress=45%`）断开 SSE；释放上游响应后携带 `Last-Event-ID: 3` 重新连接，仅收到 `seq=4`（`80%`）与 `seq=5`（`SUCCEEDED`, `100%`），无丢帧也无重复帧。
   - 浏览器 E2E（`test_p2_05`）中在 `RUNNING` 状态刷新页面（`page.reload`），页面自动恢复订阅同一 `jobId` 并流式到达 `SUCCEEDED`。
2. **重复提交幂等与模型单次确认**：
   - 携带相同 `idempotencyKey` 重复提交采集或模型任务均返回原 `jobId`（`deduplicated: true`），上游抓取与模型 `chat_completion_calls` 均只执行 `1` 次。
   - 复用同一已确认 `previewToken` 但更换 `idempotencyKey` 时返回 `409 AI_PREVIEW_ALREADY_CONSUMED`，阻止重复提交同一次已确认模型调用。
3. **取消后结果一致性**：
   - 取消任务 `d6a17362-128f-4922-9dd8-20a47082ad8a` 后状态立即转为 `CANCELLED`（`seq=4`）；即使随后放行受控 HTTP 响应，状态仍维持 `CANCELLED`，项目 `revision` 不变，磁盘快照文件数维持 `1`（零残留快照文件，零新 `PageSnapshot` 行，AI 任务零新 `RuleCandidate` 行）。
4. **重启中断恢复**：预置 `RUNNING` 状态任务在引擎重启后由 `recover_interrupted_jobs()` 标记为 `FAILED`（`ENGINE_RESTARTED`）。

---

## 6. 两种格式导出样本（同页公共子集）

测试输入：[valid_novel_same_page_v1.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/fixtures/specs/valid_novel_same_page_v1.json)（重复导出内容与 SHA-256 完全一致）。

### 6.1 Legado `3.26101819` 导出样本
来源：[p2_legado_same_page_export.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p2_legado_same_page_export.json)

```json
[
  {
    "bookSourceComment": "Generated by BookSource Studio (SourceSpec v1, id=22222222-3333-4444-8555-666666666666)",
    "bookSourceName": "同页详情目录示例站",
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
      "name": "@css:#book-detail .detail-title@text"
    },
    "ruleContent": {
      "content": "@css:#chapter-content@text",
      "title": "@css:#chapter .chapter-heading@text"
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

### 6.2 VS Code Code Novel Reader `0.7.4` 导出样本
来源：[p2_code_novel_reader_export.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p2_code_novel_reader_export.json)

```json
{
  "addedAt": 0,
  "catalog": {
    "authorSelector": "#book-detail .detail-author span",
    "chapterSelector": "#chapter-list > li > a",
    "titleSelector": "#book-detail .detail-title"
  },
  "chapter": {
    "contentSelector": "#chapter-content",
    "titleSelector": "#chapter .chapter-heading"
  },
  "domains": [
    "fixture.example.test"
  ],
  "enabled": true,
  "id": "custom-f54931bd38a6bebd",
  "name": "同页详情目录示例站",
  "search": {
    "authorSelector": ".book-author",
    "charset": "utf-8",
    "method": "GET",
    "resultSelector": "#search-results .book-card",
    "titleSelector": ".book-title a",
    "url": "https://fixture.example.test/search?q={keyword}",
    "urlSelector": "a.book-link"
  },
  "version": 1
}
```

---

## 7. 双格式兼容矩阵与语法能力边界

| 能力 / `SourceSpec` v1 字段 | Android Legado 3 (`3.26101819`) | VS Code Code Novel Reader (`0.7.4`) | 不兼容处置（字段级诊断） |
| --- | --- | --- | --- |
| 站点标识 (`baseUrl`) | `bookSourceUrl` | `domains: [hostname]` + SHA-1 `id` | IP/非标准域名阻断：`ADAPTER_UNSUPPORTED_DOMAIN` (`fieldPath="baseUrl"`) |
| 搜索模板 (`search.urlTemplate`) | `searchUrl` (`{{key}}`) | `search.url` (`{keyword}`) | 同源 `GET` + `utf-8` 公共子集 |
| 搜索项提取 (`search.title` / `bookUrl`) | `@css:sel@text` / `@css:sel@attr` / `self` | 纯 CSS `titleSelector` / `urlSelector`（仅文本与 `href`） | 非 `text` 或非 `href` 阻断：`ADAPTER_CUSTOM_ATTR_UNSUPPORTED` (`search.bookUrl.attr` 等) |
| 独立目录页 (`detail.tocUrl`) | 支持（`ruleBookInfo.tocUrl`） | **不支持**（三段模型，详情与目录同页） | 存在 `detail.tocUrl` 阻断导出：`ADAPTER_SEPARATE_TOC_UNSUPPORTED` (`fieldPath="detail.tocUrl"`) |
| 详情简介与封面 (`detail.description` / `coverUrl`) | 支持（`intro` / `coverUrl`） | 无对应字段 | 非阻断警告：`OPTIONAL_FIELD_DROPPED_BY_TARGET` |
| 目录章节规则 (`toc.listSelector` / `title` / `chapterUrl`) | 支持分离列表项标题与链接（含任意 `attr`） | 仅单选择器 `catalog.chapterSelector`（同节点取文本与 `href`，要求显式 `<a>` + `scope='self'`） | 拆分规则：`ADAPTER_SPLIT_TOC_SELECTOR_UNSUPPORTED`；项作用域：`ADAPTER_ITEM_SCOPE_TOC_UNSUPPORTED`；非 `<a>` 容器：`ADAPTER_TOC_ANCHOR_SELECTOR_REQUIRED`；自定义属性：`ADAPTER_CUSTOM_ATTR_UNSUPPORTED` |
| 正文标题 (`content.title`) | 可选（省略则 `warning: CHAPTER_TITLE_FROM_TOC`） | **必填**（`chapter.titleSelector` 非空） | 缺失阻断导出：`ADAPTER_REQUIRED_FIELD_MISSING` (`fieldPath="content.title"`) |
| XPath / JSONPath / 正则 | **未开放**（当前仅开放经规则引擎与两适配器验证的 `css_v1`） | **未开放**（上游 `source-rules.ts` 亦仅支持 CSS 选择器） | `validate_source` 返回 `category="selector"` 拒绝 |

---

## 8. 静态契约验证 vs 真实阅读器实测汇总

### 8.1 静态契约验证与本地自动化实测 — **`通过`（42/42）**
执行命令：`powershell -ExecutionPolicy Bypass -File .\scripts\run_p2_verify.ps1` → 退出码 `0`（`42 passed in 137.83s (0:02:17)`）。
- **P0 + P1 回归（30 项）**：全部通过（静态入口、跨源配对、Playwright Profile、HTTP/动态采集、网络策略与统一超时、SQLite 迁移/并发/不可变版本、启发式与 AI 预览锁、P1 浏览器 E2E）。
- **P2-01 同 URL 快照联测（2 项）**：同页 URL 详情/目录不同 HTML 与摘要、`v1` 与 `draft` 快照绑定一致性、链路断链诊断、不同 URL 回归均通过。
- **P2-02 调试工作台与版本比较（1 项）**：DOM 树（含 `xss_payload.html` 安全属性过滤）、单段字段命中与失败原因、历史版本强制绑定、版本比较通过。
- **P2-03 可查询任务、SSE 续订、原子事务与幂等确认（4 项）**：幂等去重、参数篡改 `409 IDEMPOTENCY_KEY_CONFLICT` 校验、SSE `Last-Event-ID` 断线续订、取消零落盘一致性、终态写入失败注入（`Job` 标记 `FAILED`，捕获快照零绑定/零 `revision` 推进/零磁盘孤儿文件，AI 任务零提交 `RuleCandidate` 与 `ModelCall`）、失败后重新预览并确认产生新尝试（Provider 调用从 `1` 次增至 `2` 次且各自重复提交均幂等）、重启中断恢复均通过。
- **P2-04 第二格式适配器、语法门控与迁移（3 项）**：严格对标 `xiaoyangxea/code-novel-reader@7d8215c7` `src/source-rules.ts` & `src/adapters.ts`（含 `selected.filter('a[href]').add(selected.find('a[href]'))`、去重与正文长度 `>= 80` 校验）；同目录项含多个匹配链接时阻断 `scope="item"`（`ADAPTER_ITEM_SCOPE_TOC_UNSUPPORTED`）与非 `<a>` 容器 `toc.listSelector`（`ADAPTER_TOC_ANCHOR_SELECTOR_REQUIRED`），明确 `<a>` 选择器与 Studio 输出一致章节名/数量/顺序/URL；分立目录/自定义属性/缺失正文标题/拆分目录/IP 域名阻断及 XPath/JSONPath/正则门控通过；`legacy_v0001_sample.db`（0001→0004）与 P1 库（0003→0004）迁移后打开/测试/双格式导出通过。
- **P2-05 浏览器全流程 E2E（2 项）**：Chrome 实测同页工作台、DOM 树 XSS 防护、版本比较、异步采集整页刷新重连 SSE、UI 取消任务、双格式检查/导出，以及任务切换延迟响应竞态（A 延迟响应后切到 B，标题/进度/事件与 SSE 连接始终归属 B）与取消其他任务 C 后保持 B 订阅并接收 `SUCCEEDED (100%)` 全部通过。

### 8.2 真实阅读器实测 — **`待验证`**

| 目标阅读器 | 环境状态 | 验证环节（导入 / 搜索 / 详情或目录 / 正文） | 当前状态 |
| --- | --- | --- | --- |
| **Android Legado `3.26101819`** | 本机无 `adb` 与连接 Android 设备 | 导入导出 JSON、搜索 `星海`、打开详情/目录、阅读第一章正文 | **`待验证`** |
| **VS Code Code Novel Reader `0.7.4`** (`xiaoyangxea.code-novel-reader`) | 本机有 VS Code CLI，未安装该扩展 | 安装扩展、导入导出 JSON、搜索 `星海`、查看目录、阅读第一章与第二章正文 | **`待验证`** |

#### 补验步骤
1. **启动受控测试站点**（同时提供 P1 分立目录 `/search`、`/book/1001*` 与 P2 同页目录 `/same-page/search`、`/book/2001*`）：
   ```powershell
   .\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421
   ```
   （若真机或扩展策略要求公网域名/HTTPS，可通过内网 DNS/hosts 与 TLS 反代映射测试域名，并将导出的 `bookSourceUrl`/`searchUrl` 或 `domains`/`search.url` 替换为可达测试域名。）
2. **Android Legado `3.26101819` 补验**：
   - 在真机 Legado「我的 → 书源管理 → 导入」导入 `p2_legado_same_page_export.json`（及 `p1_legado_export_sample.json`），搜索 `星海` 验证《轨道回声》目录与《第一章 静止轨道》正文。
3. **VS Code Code Novel Reader `0.7.4` 补验**：
   - 安装扩展：`code --install-extension xiaoyangxea.code-novel-reader`（需确保版本号为 `0.7.4`）。
   - 在 VS Code 侧边栏打开「代码小说 → 书源管理」，导入 `p2_code_novel_reader_export.json`（将 `domains` 与 `search.url` 指向受控测试站点可达地址），执行「搜索在线小说」搜索 `星海`，依次打开《轨道回声》目录与《第一章 静止轨道》正文并记录结果。

---

## 9. P2 复审四项修正回归明细

1. **任务状态与业务结果单一 SQLite 事务边界**：
   - **改动文件**：`apps/local-engine/local_engine/services/workbench.py`（`commit_captured_snapshot` / `persist_ai_generation_result` 支持同事务 `on_before_commit` 且在 `BaseException` 时清理磁盘临时/快照文件）、`apps/local-engine/local_engine/services/jobs.py`（新增 `_write_terminal_in_tx`，在捕获与 AI 持久化同一 SQLite 事务内原子更新终态与终态 `JobEvent`，仅在 `session.commit()` 成功后广播 SSE）。
   - **回归测试**：`tests/test_p2_03_jobs_sse_cancel_and_idempotency.py::test_p2_03_atomic_transaction_rollback_on_terminal_write_failure`、`test_p2_03_capture_job_sse_reconnect_idempotency_and_cancel`、`test_p2_03_ai_job_confirmation_no_duplicate_retry_cancel_and_restart_recovery` — 均通过。
2. **区分同一模型确认重复提交与失败后重新预览确认的新尝试**：
   - **改动文件**：`apps/local-engine/local_engine/services/jobs.py`（基于请求摘要 `_canonical_request_fingerprint` 与 `_check_idempotent_job` 校验 `idempotencyKey` 负载一致性，不一致返回 `409 IDEMPOTENCY_KEY_CONFLICT`）、`apps/web/src/components/workbench/CandidatesAndAiPanel.vue`（异步提交 `idempotencyKey` 改由确认实例 `previewToken` 派生，同一预览重复提交幂等复用，重新预览后产生新确认尝试）。
   - **回归测试**：`tests/test_p2_03_jobs_sse_cancel_and_idempotency.py::test_p2_03_ai_repreview_new_attempt_after_failure_and_idempotency_conflict` — 通过（首次失败 `call_count=1` → 重复提交返回同一失败任务 `call_count=1` → 篡改/错配键返回 `409 IDEMPOTENCY_KEY_CONFLICT` → 相同内容重新预览确认产生新任务成功 `call_count=2` → 二次重复提交返回第二任务 `call_count=2`）。
3. **任务监视器选择竞态、事件游标与取消隔离**：
   - **改动文件**：`apps/web/src/components/workbench/JobsMonitorPanel.vue`（引入 `selectionSeq` / `streamSeq` 序号与每任务事件游标 `jobCursors`/`jobEventsByJob`；切换立即中止旧 SSE 并校验返回时的当前 `selectedJobId`；`handleCancelJob` 仅在取消当前选中任务时断开流；暴露 `active-job-title` / `active-job-progress` / `active-job-sse-status`；补齐极速完成任务 `notifySucceededIfNeeded` 重载通知）。
   - **回归测试**：`tests/test_p2_05_workbench_e2e_browser.py::test_p2_05_job_monitor_selection_race_and_cancel_isolation`、`test_p2_05_workbench_debug_jobs_reload_resume_cancel_and_dual_export` — 均通过。
4. **收紧 Code Novel Reader 目录映射与多链接语义一致性**：
   - **改动文件**：`adapters/code_novel_reader.py`（`_selector_targets_anchor` 与 `_resolve_toc_chapter_selector` 阻止会展开子节点 `a[href]` 的 `scope="item"` 与非 `<a>` 容器 `toc.listSelector`，要求明确 `<a>` 目标选择器 `scope="self"` 才开放导出）。
   - **回归测试**：`tests/test_p2_04_code_novel_reader_and_migration.py::test_p2_04_multi_link_toc_item_blocking_and_semantic_parity` 与 `test_p2_04_shared_subset_dual_export_determinism_and_incompatible_diagnostics` — 均通过。
