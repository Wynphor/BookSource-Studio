# BookSource Studio — P3 模型审查与规则修复交付与验收报告

## 1. 工作区状态与阶段结论

- **工作区状态**：`c:\Users\Lenovo\Desktop\workspaces\Programs\书源生成` 为非 Git 仓库，所有 P3 产物直接交付于当前工作区，并保持 P0/P1/P2 本地同源工作台、`SourceSpec` v1、`rule_sets` 不可变约束及双阅读器适配器能力声明向后兼容。
- **阶段结论**：
  - **静态契约验证与本地自动化端到端验证（含 P2 回归、P3 首轮交付与本轮三项修正回归）**：**通过**（`powershell -ExecutionPolicy Bypass -File .\scripts\run_p3_verify.ps1` 退出码 `0`，OpenAPI/TypeScript 契约同步、legacy v0001 DB 生成、Vue 3 根路径与 `/booksource-studio/` 子路径构建、**`52 passed in 144.93s (0:02:24)`**，0 failed，0 skipped）。
  - **Android Legado `3.26101819` 真实阅读器实测**：当前环境无 `adb` 与连接设备，保留为 **`待验证`**（见第 9 节补验步骤）。
  - **VS Code Code Novel Reader `0.7.4` (`xiaoyangxea.code-novel-reader`) 真实插件实测**：本机未安装该扩展，保留为 **`待验证`**（见第 9 节补验步骤）。

---

## 2. 本轮 P3 修正与三项新增回归摘要

1. **四段失败断言权威继承与复测限制**（`apps/local-engine/local_engine/services/workbench.py`、`schemas.py`、`tests/test_p3_02_review_repair_patch_and_retest.py`）：
   - `triggerKind="chain_test"` 时由服务端权威读取原 `TestRun` 的 `keyword`、完整 `assertions_json` 与 `sample_refs_json`，校验快照与规则未漂移后直接用于预览摘要计算与候选四段复测。
   - 若调用方尝试在未重新联测的情况下改写 `keyword` 或 `assertions`，服务端返回 `422 CHAIN_TEST_CONTEXT_IMMUTABLE`。
   - `PreviewRepairPayloadResponse`、`RepairChainRetestDto` 与 `RepairRunResponse` 均显式返回并由工作台 UI 展示实际采用的 `keyword` 与 `assertions`。
   - **新增回归**：`test_p3_02_chain_test_assertions_authoritative_and_content_assertion_retest_fail` 验证候选将 `content.body` 改为非空 `.chapter-intro`（单段通过但缺少原正文断言 `"主航道校准"`）时，候选标记为 `RETEST_FAILED`（`CONTENT` 单段 `ok=true`、`chainRegression.ok=false` 且含 `ASSERTION_FAILED @ content.body`），调用 `/apply` 返回 `422 REPAIR_RETEST_FAILED`，正式版本数、活动版本与项目 `revision` 保持原值。
2. **单一结构化载荷与跨 Provider 审查→修复精确绑定**（`ai/contracts.py`、`services/workbench.py`、`RepairAndReviewPanel.vue`、`CandidatesAndAiPanel.vue`）：
   - `_build_repair_preview_context()` 一次性脱敏并构造唯一的 `ReviewModelRequest` / `RepairModelRequest`（新增 `reviewSummary` 与 `reviewFindings`），并将其 `requestPayload` 直接作为 `PreviewRepairPayloadResponse.requestPayload` 返回且计入 `previewDigest`；`prepare_repair_execution()` 直接复用同一请求对象发往目标 Provider，消除预览与实际发送之间的载荷漂移。
   - `PreviewRepairPayloadResponse` 与 UI 显式展示引用审查记录时待发送的 `reviewSummary`、`reviewFindings` 以及完整的 `requestPayload`。
   - **新增回归**：`test_p3_02_cross_provider_exact_payload_binding_staleness_and_redaction` 使用两个独立本地模拟 Provider（`prov-cross-rev` 与 `prov-cross-rep`）完成跨 Provider 审查与引用审查结果的修复，逐字段断言 `preview["requestPayload"] == last_requests[-1]["payload"]`，验证修改 `userNote`/模型/端点或确认 TTL 过期均触发 `409 AI_PREVIEW_STALE`（零额外模型调用），并确认所有 API、请求记录与 SQLite `repair_runs` 表零密钥明文泄露（敏感片段均替换为 `***REDACTED***`）。
3. **保留用户点击的失败对象上下文与版本应用限制明确提示**（`ChainTestAndExportPanel.vue`、`DebugInspectorPanel.vue`、`RepairAndReviewPanel.vue`、`WorkbenchView.vue`、`services/workbench.py`）：
   - 联测报告与历史失败联测列表跳转时传递并锁定精确 `testRunId`；单段调试跳转时传递并锁定 `stage`、正式版本 `baseVersionId`/`baseVersionNumber` 或草稿 `snapshotId`。预览、任务提交与复测全程沿用所选上下文。
   - 后端 `_evaluate_repair_apply_restriction()` 与 `apply_repair()` 在基准版本非当前活动版本（`REPAIR_NON_CURRENT_BASE_VERSION`）或当前草稿已偏离目标正式版本（`REPAIR_DRAFT_DIVERGED_FROM_VERSION`）时返回明确限制原因，前端预览卡片与候选卡片均高亮展示 `applyRestrictionReason` 并禁用确认应用按钮，防止误覆盖未保存草稿或活动版本。
   - **新增 Chrome E2E 回归**：`test_p3_04_debug_v1_failure_preserves_version_context_and_shows_apply_limitation` 验证正式版本 `v1` 失败而当前草稿已修复通过时，从 `v1` 单段调试结果点击发起修复，预览与发送仍严格使用 `v1` 规则与 `v1` 绑定 `toc_changed.html` 快照（而非已通过的草稿），且界面明确提示 `REPAIR_DRAFT_DIVERGED_FROM_VERSION` 限制并禁用应用按钮。

---

## 3. P3 改动与新增文件清单

### 3.1 P2 两项回归修复
- `apps/local-engine/local_engine/services/jobs.py`：`submit_capture_job()` 请求指纹 `_canonical_request_fingerprint()` 补齐规范化 `sha256` 与 `byteSize`，原请求重试仍复用原 `jobId`（`deduplicated=true`），相同 `idempotencyKey` 下新增/移除/篡改 `sha256` 或 `byteSize` 返回 `409 IDEMPOTENCY_KEY_CONFLICT`。
- `apps/web/src/views/WorkbenchView.vue`、`apps/web/src/components/workbench/JobsMonitorPanel.vue`：`WorkbenchView` 向 `JobsMonitorPanel` 传递 `projectRevision`、`stageSnapshots`、`candidateIds`、`repairIds`；`JobsMonitorPanel` 新增 `isJobResultSynced()` 与 `refreshJobs()` 自动对齐，当后台任务在 `GET /api/v1/projects/{id}` 之后、`GET /api/v1/jobs` 返回前完成时自动触发 `onReload()` 同步最新快照与 `revision`（并按 `result.projectRevision < props.projectRevision` 避免历史采集任务触发多余重载）。

### 3.2 核心补丁白名单与受控改版样本
- `core/repair.py`（新增）：定义 `ALLOWED_REPAIR_FIELD_PATHS`、`MAX_REPAIR_PATCH_OPS=24`、`RepairPatchOp`、`ReviewFinding`、`PatchApplicationResult`、`validate_and_apply_patches()`（深拷贝独立候选并拒绝空补丁/超限/非白名单字段/缺失目标）、`extract_rule_fields_for_stages()`。
- `core/__init__.py`：导出 `core.repair` 契约与辅助函数。
- `tests/fixtures/novel_site/toc_changed.html`（新增）：保留 `/book/1001/ch-1.html` 与 `/book/1001/ch-2.html`，将目录容器从 `ul#chapter-list > li > a` 改为 `main#catalog-panel .volume-block .chapter-row > a.chapter-link`。
- `tests/fixtures/novel_site_same_page/book_and_toc_changed.html`（新增）：同页改版目录，每行含主章节链接 `a.chapter-link` 与次要 `a.note-link`，用于双适配器多链接能力门控与修复验证。

### 3.3 SQLite 迁移 `0005`、AI 契约与本地引擎服务
- `apps/local-engine/local_engine/db/migrations/versions/0005_p3_repairs_and_version_audit.py`（新增）：`0004_p2_jobs_and_events -> 0005_p3_repairs_and_version_audit`，新增 `repair_runs` 表、索引及不可变审计表 `rule_set_provenance`（含 `trg_rule_set_provenance_immutable` 触发器），不修改既有 `rule_sets` 表结构。
- `apps/local-engine/local_engine/db/models.py`：新增 `RepairRun` 与 `RuleSetProvenance` ORM 模型。
- `apps/local-engine/local_engine/ai/contracts.py`、`apps/local-engine/local_engine/ai/__init__.py`：扩展 `AiTaskType`（`rule_candidate | rule_review | rule_repair`），新增 `ReviewModelRequest`、`ReviewModelResponse`、`RepairModelRequest`（含 `reviewSummary`、`reviewFindings`）、`RepairModelResponse`。
- `apps/local-engine/local_engine/ai/openai_provider.py`：抽取共享 `_post_chat_completion()`（统一端点检查、`CancelledError` 透传、超时 `AI_TIMEOUT`、响应体上限 `128 KiB`、用量采集、code fence 剥离与日志/错误脱敏），新增 `estimate_repair_usage()`、`review_rules()` 与 `repair_rules()`。
- `apps/local-engine/local_engine/ai/mock_provider.py`：扩展 `MockProviderState` 与 `create_mock_provider_app()` 支持 `rule_review`/`rule_repair` 场景（`valid`、`timeout`、`invalid_json`、`invalid_payload`、`repair_retest_fail`、`repair_forbidden_field`、`repair_invalid_selector`、`repair_adapter_incompatible`、`repair_xss_output`）以及门控暂停和脱敏请求追踪 `last_requests`。
- `apps/local-engine/local_engine/schemas.py`：新增 `PreviewRepairPayloadRequest`/`Response`（含 `keyword`、`assertions`、`reviewSummary`、`reviewFindings`、`requestPayload`、`canApply`、`applyRestrictionCode`/`Reason`、`baseVersionNumber`）、`StartRepairRequest`、`StartRepairJobRequest`、`RepairRunResponse`、`RepairRetestReportDto`、`ApplyRepairRequest`/`Response`、`RollbackRuleVersionRequest`/`Response`、`ModelCallHistoryResponse` 等 P3 Pydantic v2 契约。
- `apps/local-engine/local_engine/services/workbench.py`：新增三任务独立绑定 `upsert_binding()`、单一脱敏结构化载荷构造与权威断言读取 `_build_repair_preview_context()`/`preview_repair_payload()`/`prepare_repair_execution()`、独立候选补丁校验/适配器检查/同组绑定快照复测 `persist_repair_result()`/`_retest_repair_candidate()`、版本应用限制判定 `_evaluate_repair_apply_restriction()`、单事务检查 `revision`/基准版本/草稿偏离/样本完整性并写入新不可变版本的 `apply_repair()`、保留原草稿与版本的 `discard_repair()`、回滚 `rollback_rule_version()` 及脱敏用量查询 `list_model_calls()`。
- `apps/local-engine/local_engine/services/jobs.py`：新增 `submit_repair_job()`、`_run_repair_job()` 与 `_record_cancelled_repair_model_call()`，复用 P2 幂等、`previewToken` 单次消费防重放、协作取消回滚、单事务终态提交与 SSE 续订。
- `apps/local-engine/local_engine/main.py`：更新 `capabilities`（新增 `model-review-and-repair`、`version-rollback`），挂载 `/api/v1/repairs/*`、`/rollback` 与 `/model-calls` 路由。

### 3.4 契约、Vue 3 界面与自动化验证
- `packages/api-contracts/openapi.json`、`packages/api-contracts/src/generated/openapi.d.ts`：同步 P3 OpenAPI 与 TypeScript 类型。
- `apps/web/src/api/client.ts`：导出 P3 类型并封装修复预览、任务提交、应用/拒绝、版本回滚与用量查询接口。
- `apps/web/src/components/workbench/RepairAndReviewPanel.vue`（新增）：支持单段/四段失败触发审查与修复、保留锁定目标上下文条（`testRunId` / 正式版本 / 快照 ID）、展示待发送失败诊断/实际断言/引用审查发现/`requestPayload`/目标模型预览与配置变更自动失效、展示结构化补丁/理由/不确定项/修改前后差异/绑定快照 ID/复测结果、应用限制说明与确认应用/拒绝候选及脱敏用量表（全纯文本插值，无 `v-html`）。
- `apps/web/src/components/workbench/CandidatesAndAiPanel.vue`、`ChainTestAndExportPanel.vue`、`DebugInspectorPanel.vue`、`JobsMonitorPanel.vue`、`apps/web/src/views/WorkbenchView.vue`：增加三任务独立绑定配置及变更通知、联测报告断言展示与历史失败记录跳转（传 `testRunId`）、单段调试失败跳转（传 `stage` / `baseVersionId` / `snapshotId`）与版本历史回滚。
- `scripts/run_p3_verify.ps1`（新增）：一键执行契约导出、legacy DB 生成、TS 类型生成、Vue 双路径构建及 P0–P3 全量 `pytest -v`。
- P3 自动化测试与产物：`tests/test_p3_01_p2_regressions.py`、`tests/test_p3_02_review_repair_patch_and_retest.py`、`tests/test_p3_03_apply_concurrency_rollback_and_migration.py`、`tests/test_p3_04_workbench_e2e_browser.py`、`tests/artifacts/p3_repair_before_after_report.json`。

---

## 4. Windows PowerShell 复现命令

```powershell
# 1. 运行 P0–P3 全量验证（契约同步 + legacy DB 生成 + TS 生成 + Vue 根/子路径构建 + 全部 52 项测试）
powershell -ExecutionPolicy Bypass -File .\scripts\run_p3_verify.ps1

# 2. 单独运行 P3 全部 4 个测试文件（10 项测试）
.\.venv\Scripts\python.exe -m pytest tests/test_p3_01_p2_regressions.py tests/test_p3_02_review_repair_patch_and_retest.py tests/test_p3_03_apply_concurrency_rollback_and_migration.py tests/test_p3_04_workbench_e2e_browser.py -v

# 3. 单独回归 P0 / P1 / P2 验证脚本
powershell -ExecutionPolicy Bypass -File .\scripts\run_p0_verify.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\run_p1_verify.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\run_p2_verify.ps1

# 4. 启动本地同源工作台（http://127.0.0.1:18420/#/workbench）
powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1

# 5. 启动受控小说站点（供真机与 VS Code 补验使用）
.\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421
```

---

## 5. 两项 P2 回归验证证据

1. **采集任务幂等校验覆盖 `sha256` 与 `byteSize`（`test_p3_01_capture_idempotency_covers_sha256_and_bytesize`）**：
   - 携带 `sha256`、`byteSize` 与 `idempotencyKey="cap-digest-key-1"` 提交采集任务后，原请求重试返回原 `jobId`（`deduplicated=true`）；在同一 `idempotencyKey` 下修改或省略 `sha256` / `byteSize` 均返回 `409 IDEMPOTENCY_KEY_CONFLICT`。
   - 先不传 `sha256` / `byteSize` 提交后，原请求重试复用原 `jobId`，补充传入 `sha256` / `byteSize` 同样返回 `409 IDEMPOTENCY_KEY_CONFLICT`。
2. **项目详情读取后、任务列表加载前完成时的工作台同步（`test_p3_01_workbench_syncs_job_completed_between_project_detail_and_jobs_list`）**：
   - Chrome E2E 中发起慢速 HTTP 采集任务并触发页面重载，通过 Playwright 拦截挂起 `GET /api/v1/jobs?projectId=...`，确认工作台先读到旧项目详情（`revision=1`，无 `detail` 快照）；在后端放行采集至 `SUCCEEDED` 后再放行任务列表响应，工作台自动检测到未同步成功任务并重载项目详情，页面自动同步至 `revision=2` 与最新 `detail` 快照（显示 `SHA-256`）。

---

## 6. 修复前后报告、差异、绑定快照与版本历史

来源：[p3_repair_before_after_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p3_repair_before_after_report.json)（已脱敏，不含 API 密钥）。

### 6.1 修复前失败报告与模型审查
- **初始基线**：版本 `v1`（`e32077dc-b671-4bd1-81fc-d7ae7d99e4a3`，`origin="manual"`）绑定原始 `toc.html` 快照 `06721535-cb1c-412c-8a95-937515ec79b1`。
- **受控改版触发失败**：将 `toc` 样本替换为 `toc_changed.html`（快照 `5793deca-ed6a-4929-bb01-3bca2f4a0a27`，SHA-256 `16684bef...`），携带断言 `{"expectedBookTitle": "星海漫游指南"}` 执行四段联测 `87fc6217-9283-41e0-88a6-3bc255293dd3` 返回 `ok=false`，`toc` 阶段 `matchCount=0`、`EMPTY_LIST_MATCH`（`fieldPath="toc.listSelector"`）。
- **模型审查（`rule_review` -> `mock-review-v1`）**：审查记录 `a41516c2-7320-4020-a08d-9a09ebcd040c` 定位 `toc.listSelector`，建议依据新 DOM 结构更新 CSS 选择器并执行四段回归。

### 6.2 修复候选差异、绑定快照与复测结果
- **修复候选 `7285cfec-b228-49de-80ee-6d8c146deccc`（`rule_repair` -> `mock-repair-v1`）**：
  - **沿用搜索词与断言**：`keyword="星海"`、`assertions={"expectedBookTitle": "星海漫游指南"}`。
  - **结构化补丁与差异**：`toc.listSelector` 从 `"#chapter-list > li > a"` 修改为 `"main#catalog-panel .volume-block .chapter-row > a.chapter-link"`，保持 `toc.title` 与 `toc.chapterUrl` 为 `scope="self"`。
  - **绑定快照 ID（同组未替换）**：
    - `search`：`fe2be2cb-e1cc-4121-8fc1-d1f7f8b46154`
    - `detail`：`a64b4f0c-d7aa-475a-bdff-41e228abbdb7`
    - `toc`：`5793deca-ed6a-4929-bb01-3bca2f4a0a27`（`toc_changed.html`）
    - `content`：`5d5d8f54-3733-420e-9aa6-b89ad8748065`
  - **独立候选复测**：受影响 `toc` 阶段 `ok=true`、`matchCount=2`（提取《第一章 启航信号》《第二章 轨道盲区》），四段回归 `chainRegression.ok=true`（实际复测断言 `expectedBookTitle="星海漫游指南"` 通过），耗时 `2 ms`。
- **应用后四段复测（`cb597726-62ab-4215-9611-20799c1eba34`）**：`ok=true`，`keyword="星海"`、`assertions={"expectedBookTitle": "星海漫游指南"}`，`toc` 阶段 `matchCount=2`，使用同组改版快照 `5793deca-ed6a-4929-bb01-3bca2f4a0a27`。

### 6.3 版本历史与回滚记录（`v1 -> v2 -> v3`）

| 版本 | `origin` | `parentVersionId` | `sourceRepairId` / `restoredFromVersion` | `changeSummary` | 绑定 `toc` 快照 ID |
| --- | --- | --- | --- | --- | --- |
| `v1` | `manual` | `null` | `-` | `初始可用版本 v1` | `06721535-cb1c-412c-8a95-937515ec79b1` |
| `v2` | `ai_repair` | `v1` (`e32077dc...`) | `sourceRepairId=7285cfec...` | `修复改版目录选择器` | `5793deca-ed6a-4929-bb01-3bca2f4a0a27` |
| `v3` | `rollback` | `v2` (`95b185ee...`) | `restoredFromVersion=1` (`e32077dc...`) | `验证回滚恢复 v1` | `06721535-cb1c-412c-8a95-937515ec79b1` |

- 回滚生成 `v3` 后，立即在恢复的 `v1` 规则与原 `toc.html` 快照（`06721535...`）上执行四段联测 `b5c0f6ae-5f56-44b5-87a1-2181a710484e`：`ok=true`。

---

## 7. P3 全场景覆盖与脱敏用量统计

| 验证场景 | 预期与实际结果 | 对应测试 |
| --- | --- | --- |
| 三任务独立绑定与路由 | `rule_candidate` / `rule_review` / `rule_repair` 分别绑定不同 Provider 与模型，调用互不串台 | `test_p3_02`, `test_p3_04` |
| 联测断言权威继承与复测拦截 | 服务端读取原联测 `keyword` 与 `assertions` 并拒绝外部覆盖（`422 CHAIN_TEST_CONTEXT_IMMUTABLE`）；候选虽提取非空正文但不满足原正文断言时标为 `RETEST_FAILED`、应用返回 `422` 且正式版本/revision 不变 | `test_p3_02` |
| 单一结构化载荷与跨 Provider 绑定 | 双模拟 Provider 跨 Provider 审查→修复，预览与实际发送 `requestPayload` 逐字段一致，包含引用 `reviewFindings` 与 `reviewSummary`；内容/模型/端点变化或 TTL 过期均触发 `409 AI_PREVIEW_STALE` | `test_p3_02` |
| 失败目标上下文保留与限制提示 | 从联测或单段调试保留 `testRunId`/`stage`/`baseVersionId`/`snapshotId`；Chrome 验证 `v1` 失败而草稿通过时，从 `v1` 调试发起修复仍基于 `v1` 及其快照且 UI 明确解释 `REPAIR_DRAFT_DIVERGED_FROM_VERSION` 限制 | `test_p3_04` |
| 预览与确认绑定保护 | 未确认返回 `422 AI_SEND_CONFIRMATION_REQUIRED`；重放令牌返回 `409 AI_PREVIEW_ALREADY_CONSUMED`；同键异参返回 `409 IDEMPOTENCY_KEY_CONFLICT` | `test_p3_02` |
| 补丁白名单 / Schema / 适配器阻断 | 改写 `baseUrl` 返回 `REPAIR_FIELD_NOT_ALLOWED`；XPath 返回 `schemaValid=false`；多链接目录 `scope="item"` 被 `code-novel-reader` 阻断（`ADAPTER_ITEM_SCOPE_TOC_UNSUPPORTED`），均标为 `RETEST_FAILED` 且禁止应用 | `test_p3_02` |
| 基准过期、并发编辑与样本完整性 | 修改项目草稿或生成新版本后旧候选返回 `409 REPAIR_STALE_BASE_REVISION`（保留新草稿与正式版本）；磁盘快照篡改返回 `422 SNAPSHOT_UNAVAILABLE` 并完整回滚 | `test_p3_03` |
| 重复确认与并发确认 | 顺序重复确认与 `asyncio.gather` 并发确认仅 1 次成功生成 `v2`，其余返回 `409` | `test_p3_03` |
| 模型超时与任务取消 | 模型超时记录 `Job=FAILED (AI_TIMEOUT)` 与 `ModelCall=FAILED`；任务取消零 `RepairRun` 落盘，记录 `ModelCall=CANCELLED (JOB_CANCELLED)` | `test_p3_02` |
| 版本回滚与旧库迁移 | `rollback` 生成不可变 `v3` 并恢复样本引用；`legacy_v0001_sample.db` (`0001->0005`) 与 P2 (`0004->0005`) 升级可用，且 `trg_rule_set_provenance_immutable` 触发器阻止篡改来源审计 | `test_p3_03` |
| 前端 XSS 防护与密钥脱敏 | 含 `<script>`/`onerror`/`onload` 的模型审查/修复文本均按纯文本渲染（`window.__repair_xss === null`）；API、日志、DB 与报告产物均无 `sk-*` 密钥泄露 | `test_p3_02`, `test_p3_03`, `test_p3_04` |

- **用量与状态记录**：`p3_repair_before_after_report.json` 中闭环项目累计 `totalCalls=7`、`succeededCalls=7`、`promptTokens=840`、`completionTokens=595`、`totalTokens=1435`；`test_p3_02` 中同步验证了 `SUCCEEDED`、`FAILED` 与 `CANCELLED` 三类 `ModelCall` 状态与 token 统计。

---

## 8. 自动化验证汇总（P0–P3）

- **执行命令**：`powershell -ExecutionPolicy Bypass -File .\scripts\run_p3_verify.ps1`
- **结果**：退出码 `0`
  - `export_contracts.py`、`generate_legacy_db.py`、`api-contracts generate`：成功
  - `apps/web` `vue-tsc --noEmit`、`vite build`、`vite build --outDir dist-subpath`（`VITE_BASE_PATH=/booksource-studio/`）：成功
  - `pytest -v`：**`52 passed in 144.93s (0:02:24)`**（P0 21 项 + P1 9 项 + P2 12 项 + P3 10 项，0 failed，0 skipped）。

---

## 9. 真实阅读器实测状态（待验证）

| 目标阅读器 | 环境状态 | 验证环节（导入 / 搜索 / 详情或目录 / 正文） | 当前状态 |
| --- | --- | --- | --- |
| **Android Legado `3.26101819`** | 本机无 `adb` 与连接 Android 设备 | 导入导出 JSON、搜索 `星海`、打开详情/目录、阅读第一章正文 | **`待验证`** |
| **VS Code Code Novel Reader `0.7.4`** (`xiaoyangxea.code-novel-reader`) | 本机未安装该扩展 | 安装扩展、导入导出 JSON、搜索 `星海`、查看目录、阅读第一章与第二章正文 | **`待验证`** |

### 待验步骤
1. 启动受控测试站点与本地引擎：
   ```powershell
   .\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421
   powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1
   ```
2. **Android Legado `3.26101819` 补验步骤**：
   - 使用测试机/ADB 连接同网段机器（访问受控测试站点或通过工作台导出修复后的 `legado-3` JSON 书源文件）。
   - 在 Legado 书源管理中导入导出的 JSON 书源，搜索关键词 `星海`，依次进入详情页、改版目录页及《第一章 启航信号》/《第二章 轨道盲区》正文阅读并核对章节完整性。
3. **VS Code Code Novel Reader `0.7.4` 补验步骤**：
   - 在 VS Code 安装 `xiaoyangxea.code-novel-reader` (`0.7.4`) 扩展，并打开工作区。
   - 在工作台勾选 `code-novel-reader (0.7.4)` 适配器并通过兼容校验后导出对应 JSON，将书源配置导入 Code Novel Reader，搜索 `星海`、展开目录并验证《第一章 启航信号》与《第二章 轨道盲区》正文正常显示。
4. 如需复核更早 P2 导出样例，也可对照 `docs/p2-report.md` 第 8.2 节进行比对。
