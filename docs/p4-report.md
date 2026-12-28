# BookSource Studio — P4 静态书源社区交付与 GitHub 发布门禁收尾报告

## 1. 工作区状态与阶段结论

- **工作区状态（第 6 项发布验收更新）**：工作区现已绑定远端 GitHub 仓库 `https://github.com/Wynphor/BookSource-Studio.git`（基线 `HEAD` 为 `286253925f71797e626f06933bb4feb1885fb996`），GitHub Pages 已部署运行于 `https://wynphor.github.io/BookSource-Studio/`（Actions 运行记录 [runs/45971184012](https://github.com/Wynphor/BookSource-Studio/actions/runs/45971184012) 与 [runs/45970481285](https://github.com/Wynphor/BookSource-Studio/actions/runs/45970481285)）；但在第 6 项核查中确认 `main` 分支 `protected: false`（**需修正**），且真实 PR 触发/推进重测及当前发布候选（RC）推送后线上防回退仍因缺少写权限与 `gh` CLI 标为 **待验证**。线上 Pages 与本地引擎配对及权限拒绝降级已在 Chrome/Edge 实测 **通过**，完整最新验收数据见 [docs/release-acceptance-report.md](release-acceptance-report.md)（以下第 2–8 节保留 P4 交付基线记录）。
- **早期 P4 交付时状态（历史基线）**：`c:\Users\Lenovo\Desktop\workspaces\Programs\书源生成` 当时尚未包含 `.git` 元数据，连续发布可信历史基线、GitHub Pages 防回退与 PR 必选门禁在本机通过临时裸仓库 `origin.git` 与稀疏检出完整演练。
- **阶段结论**：

| 验证对象 | 环境与条件 | 当前结论 | 说明 |
| --- | --- | --- | --- |
| **本地静态社区校验、可信历史状态、GitHub Pages 防回退/PR 门禁回归、Vue 双路径构建与 P0–P4 自动化端到端验证** | Windows 本机 `.venv` + Git CLI 裸仓库/稀疏检出 + Chrome 无头浏览器 + FastAPI 同源工作台 | **通过** | `powershell -ExecutionPolicy Bypass -File .\scripts\run_p4_verify.ps1` 退出码 `0`；**`62 passed in 229.05s (0:03:49)`**（P0 21 + P1 9 + P2 12 + P3 10 + P4 10，0 failed，0 skipped）。 |
| **真实 GitHub Pages 浏览与本地引擎跨源配对/降级** | 线上 `https://wynphor.github.io/BookSource-Studio/` + Chrome `158.0.8127.108` & Edge `158.0.4370.61` | **通过** | 第 6 项实测：无本地引擎可正常浏览 `#/community`（2 条目、0 报错）；未授 `local-network-access` 权限时触发浏览器原生拦截并展示 `NETWORK_OR_PERMISSION_BLOCKED` 与同源降级链接；授权后完成配对并拒绝重放；拒绝时点击降级链接正常进入本地同源工作台，详见 [release-acceptance-report.md](release-acceptance-report.md)。 |
| **GitHub `main` 分支保护配置** | `Wynphor/BookSource-Studio` 公开分支 API 核查 | **需修正** | 第 6 项核查返回 `protected: false`，尚未按第 8 节开启分支保护与 `validate-submissions` 必选检查。 |
| **真实 GitHub 测试 PR、推进重测与 RC 线上防回退** | 需仓库所有者 `gh`/GitHub 写权限及配置分支保护 | **待验证** | 远端已有基线 `2862539` 部署，PR 数为 `0`；本地已完成门禁脚本与裸仓库模拟，真实 PR 事件载荷与 RC 防回退待有授权后验证。 |
| **Android Legado `3.26101819` 真实阅读器实测** | 本机无 `adb` 与连接 Android 设备 | **待验证** | 已完成 `legado-3@3.26101819` 社区构建导出与金样字节校验，真机补验步骤见第 9 节。 |
| **VS Code Code Novel Reader `0.7.4` (`xiaoyangxea.code-novel-reader`) 真实扩展实测** | 本机 VS Code 未安装 `code-novel-reader` 扩展 | **待验证** | 已完成同页夹具 `code-novel-reader@0.7.4` 双格式导出与上游契约一致校验，实机补验步骤见第 9 节。 |

---

## 2. 改动与新增文件清单

### 2.1 核心契约、社区校验、历史账本与确定性构建
- [core/source_spec.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/core/source_spec.py)：`canonical_spec_sha256()` 与 `canonical_spec_without_id()`，统一规范化规则摘要计算。
- [core/community.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/core/community.py)：`SubmissionManifest` v1、`PublicTestEvidence`（`allStagesPassed` + `assertionTypes`）、`TakedownRecord`、`CommunityIndex` v1、`CommunityImportBundle` 与 `CommunityAcceptedState`（`stateVersion=1`），实现可信状态继承校验、已下架/删档历史摘要不变性校验以及公开目录彻底过滤。
- [core/__init__.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/core/__init__.py)：导出全部 `core.community` 契约、`CommunityAcceptedState` 及校验/构建/状态辅助函数。

### 2.2 版本化投稿目录、门禁脚本与 GitHub 工作流
- [community/README.md](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/README.md)：记录目录结构、投稿/下架与 `community/state.json` 规范、Pages 提交选择与过期运行阻断规则、PR 必选状态检查对齐与 `Require branches to be up to date` 分支保护配置要求。
- [community/state.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/state.json)：受保护分支持久化的可信历史账本（`stateVersion=1`，`stateSha256=5689015a7ae744f5e250947f9b9cea82d7b3717163555d96b4441743c54de7b6`），不发布至公开静态产物。
- [community/takedowns.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/takedowns.json)：下架记录清单（当前 `[]`）。
- [community/submissions/fixture-novel-site/r1/manifest.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/submissions/fixture-novel-site/r1/manifest.json)、[community/submissions/fixture-novel-same-page/r1/manifest.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/submissions/fixture-novel-same-page/r1/manifest.json)、[tests/fixtures/community/fixture-novel-same-page-r2/manifest.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/fixtures/community/fixture-novel-same-page-r2/manifest.json)：脱敏 `testEvidence` 夹具清单。
- `community/schema/{manifest.v1.schema.json,index.v1.schema.json,import_bundle.v1.schema.json,state.v1.schema.json}`：导出的 Draft 2020-12 JSON Schema。
- `community/{index.json,sources/**,downloads/**,packages/**}`：确定性构建出的静态社区索引、规范规则、目标阅读器文件与可携带社区导入包（共 10 个公开产物文件）。
- [scripts/pages_deploy_gate.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/pages_deploy_gate.py)：实现 `check-ref`（拒绝非 `main`、校验提交格式 `INVALID_COMMIT_SHA`、核对 `HEAD` 与远端 `refs/heads/main`、`STALE_COMMIT_BLOCKED` / `NON_MAIN_REF_FORBIDDEN`）、`bind-artifact`（绑定 `bindingVersion: 1`、`protectedBranch`、`commitSha`、`stateSha256`、`indexSha256`、`catalogSha256`、`artifactTreeSha256`、`fileCount` 到 `pages-build-binding.json`）与严格加固后的 `verify-before-deploy`（接收独立传入的 `--protected-branch main`、`--expected-commit-sha`、`--state-file` 与 `--repo-dir`，逐项核验版本/分支/提交/账本摘要/目录摘要/产物树摘要，并始终针对可信参数 `--protected-branch` 查询远端实时 `refs/heads/main`）。
- [scripts/pr_validate_gate.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/pr_validate_gate.py)：按固定 `base.sha` 与 `head.sha` 的完整树变更分类：纯文档 PR 明确以 `NO_COMMUNITY_DATA_CHANGES` 通过，涉及社区数据 PR 经 `extract_pr_community_data.py` 提取普通文件并对 `community/state.json` 执行严格离线校验与确定性构建验证。
- [scripts/extract_pr_community_data.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/extract_pr_community_data.py)、[scripts/validate_community.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/validate_community.py)、[scripts/build_community.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/build_community.py)、[scripts/export_contracts.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/export_contracts.py)、[scripts/run_p4_verify.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/run_p4_verify.ps1)。
- [.github/workflows/community-pr-validate.yml](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/.github/workflows/community-pr-validate.yml)：监听面向 `main` 的全部 PR（无 `paths:` 过滤），只读权限 `contents: read`，固定 `base.sha`/`head.sha`，禁止持久化凭据，执行 `scripts/pr_validate_gate.py`。
- [.github/workflows/pages-deploy.yml](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/.github/workflows/pages-deploy.yml)：串行部署（`concurrency: { group: "pages", cancel-in-progress: false }`）；在具备部署权限的 `build-and-deploy` job 入口限制 `if: ${{ github.ref == 'refs/heads/main' }}` 使非 `main` 手动运行在检出前结束；所有上下文与凭证通过 `env:` 注入而非内联进 `run:` 脚本；在 `upload-pages-artifact` **之前**与 **之后 / `deploy-pages` 之前**各执行一次独立参数传入的 `verify-before-deploy`，独立持有 `pages: write` / `id-token: write`。

### 2.3 SQLite 迁移 `0006`、本地引擎、前端与测试产物
- 后端与契约：[0006_p4_community_origins.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/local-engine/local_engine/db/migrations/versions/0006_p4_community_origins.py)、[schemas.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/local-engine/local_engine/schemas.py)、[workbench.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/local-engine/local_engine/services/workbench.py)、[main.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/local-engine/local_engine/main.py)、[openapi.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/packages/api-contracts/openapi.json)、[openapi.d.ts](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/packages/api-contracts/src/generated/openapi.d.ts)。
- Vue 3 静态社区与工作台：[client.ts](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/web/src/api/client.ts)、[communityCatalog.ts](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/web/src/utils/communityCatalog.ts)、[CommunityView.vue](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/web/src/views/CommunityView.vue)、[CommunitySubmissionPanel.vue](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/web/src/components/workbench/CommunitySubmissionPanel.vue)、[WorkbenchView.vue](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/web/src/views/WorkbenchView.vue)。
- 测试与证据产物：[test_p4_01](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/test_p4_01_community_validation_and_build.py)、[test_p4_02](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/test_p4_02_submission_eligibility_and_package.py)、[test_p4_03](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/test_p4_03_import_migration_and_update_conflict.py)、[test_p4_04](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/test_p4_04_community_e2e_browser.py)、[p4_community_validation_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_community_validation_report.json)、[p4_consecutive_release_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_consecutive_release_report.json)、[p4_github_gates_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_github_gates_report.json)、[p4_submission_package_sample.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_submission_package_sample.json)。

---

## 3. Windows PowerShell 复现命令与最新验收结果

```powershell
# 1. 一键执行 P4 全量验收（可信状态校验 + 确定性双次构建 + 契约同步 + Vue 双路径构建 + P0–P4 全部 62 项测试）
powershell -ExecutionPolicy Bypass -File .\scripts\run_p4_verify.ps1

# 2. 单独运行 P4 全部 4 个测试文件（10 项测试）
.\.venv\Scripts\python.exe -m pytest tests/test_p4_01_community_validation_and_build.py tests/test_p4_02_submission_eligibility_and_package.py tests/test_p4_03_import_migration_and_update_conflict.py tests/test_p4_04_community_e2e_browser.py -v

# 3. 单独演练 Pages 门禁 CLI（check-ref / bind-artifact / verify-before-deploy）与 PR 门禁 CLI（pr_validate_gate.py）
.\.venv\Scripts\python.exe scripts\pages_deploy_gate.py --help
.\.venv\Scripts\python.exe scripts\pr_validate_gate.py --help

# 4. 启动本地同源工作台（http://127.0.0.1:18420/#/community 或 /#/workbench）
powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1
```

- **最新实测执行结果**（最终修改后执行 `scripts\run_p4_verify.ps1`）：
  1. `validate_community.py --community-dir community --baseline-state community\state.json --candidate-state community\state.json`：`OK: validated 2 submission revision(s), 0 takedown record(s) in 'community'.`（退出码 `0`）
  2. `build_community.py --community-dir community --baseline-state community\state.json --candidate-state community\state.json --sync-web-public --verify-determinism`：`Built community catalog: 2 entries, 0 takedowns, indexSha256=fac0971616cc... (10 files)`，同步至 `apps\web\public\community`（退出码 `0`）
  3. `export_contracts.py`、`generate_legacy_db.py`、`packages\api-contracts` `npm run generate`：成功
  4. `apps\web` `npm run typecheck`、`npm run build`、`npm run build:subpath`（`VITE_BASE_PATH=/booksource-studio/`）：成功
  5. `pytest -v`：**`62 passed in 229.05s (0:03:49)`**（P0 21 项 + P1 9 项 + P2 12 项 + P3 10 项 + P4 10 项，0 failed，0 skipped）。

---

## 4. 生成的社区索引摘要 (`community/index.json`) 与状态摘要 (`community/state.json`)

- **构建索引完整文件**：[community/index.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/index.json)（`indexVersion=1`，`10142` 字节，SHA-256 `fac0971616ccc10f76981b65af6157c101a6f93fd49d9697f39fd0a294ef6532`，`catalogSha256=4783a74fe91344658ffb6d7e67788ea7a80d129b587585533bbb31e3ee93066a`）
- **受保护历史账本文件**：[community/state.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/state.json)（`stateVersion=1`，`stateSha256=5689015a7ae744f5e250947f9b9cea82d7b3717163555d96b4441743c54de7b6`，不进入公开静态产物）

---

## 5. P4 连续发布可信历史 (`community/state.json`) 修正摘要

1. **存放、更新、迁移与状态选择**：详情见 [community/README.md](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/README.md) 第 3 节；已有目录使用 `validate_community.py --baseline-index community/index.json --write-state community/state.json` 迁移；全新建库显式传入 `--allow-empty-baseline --write-state community/state.json`。
2. **连续发布回归证据**（`test_p4_01_consecutive_releases_git_workflow_and_takedown_immutability`，产物见 [p4_consecutive_release_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_consecutive_release_report.json)）：
   - `C1` (`a5d16cc44aec22028942c26cef5fe76f8ee0a88d`, `r1`) → `C2` (`9d0c25aad499e8f57e752e551b4115e04cee331e`, 下架 `r1` + 发布 `r2`，故意滞后旧 `index.json`) → 阻断 4 类敌对 PR（`delete-r2` `VERSION_REGRESSION`、`delete-takedown` `TAKEDOWN_RECORD_REMOVED`、`rewrite-delisted-r1` `SAME_REVISION_CONTENT_MUTATED`、`tamper-candidate-state` `TAMPERED_CANDIDATE_STATE`）→ `C3` (`8d4fcc560ff613979ce83d99adb23ad04d64b782`, 删除已下架 `r1` 原文件后 `state.json` 仍保留 `868683c305d58852...`，并拒绝重新提交篡改 `r1` 的敌对 PR) → `C4` (`0a3073115909c40059489d2f7e97e4232c97642a`, 发布 `r3`，Pages 连跑两次构建一致，`revisions=[2, 3]`，无 `r1` 文件或 `state.json`)。

---

## 6. P4 GitHub 发布门禁收尾：Pages 防回退与 PR 必选检查对齐

### 6.1 实现逻辑：提交选择、过期运行处理与必选检查对齐
1. **Pages 防回退、job 入口隔离与提交绑定（`.github/workflows/pages-deploy.yml` + `scripts/pages_deploy_gate.py`）**：
   - 在拥有部署权限的 `build-and-deploy` job 入口强制约束 `if: ${{ github.ref == 'refs/heads/main' }}`，确保普通非 `main` 分支触发的手动 `workflow_dispatch` 在 `actions/checkout` 之前直接跳过结束，同时在 GitHub `github-pages` Environment 中也要求仅允许 `main` 部署；保留 `concurrency: { group: "pages", cancel-in-progress: false }` 串行排队，且所有传给脚本的事件值、分支、提交 SHA 与凭证（`EVENT_NAME`、`TRIGGER_REF`、`BUILD_SHA`、`REPO_SLUG`、`GITHUB_TOKEN`）统一通过 `env:` 传递并以带引号环境变量参数引用，禁止在 `run:` 脚本中直接内联 `${{ ... }}`。
   - **构建前（`check-ref`）**：拒绝所有非 `refs/heads/main` 的触发（`NON_MAIN_REF_FORBIDDEN`），校验提交 SHA 格式（`INVALID_COMMIT_SHA`）与本地检出 `HEAD` 一致性（`BUILD_SHA_MISMATCH`），实时查询远端 `refs/heads/main` 最新提交 SHA，若与当前构建 SHA 不一致直接报错 `STALE_COMMIT_BLOCKED`。
   - **构建后绑定（`bind-artifact`）**：在 `apps/web/dist-subpath/pages-build-binding.json` 记录 `bindingVersion: 1`、`protectedBranch`、`commitSha`、`stateSha256`、`indexSha256`、`catalogSha256`、`artifactTreeSha256` 与 `fileCount`。
   - **上传前与上传后 / 部署前双重最终校验（`verify-before-deploy`）**：工作流分别在 `upload-pages-artifact` **之前**与 `upload-pages-artifact` **之后 / `deploy-pages` 之前**各执行一次 `verify-before-deploy`，并由工作流独立传入 `--protected-branch main`、`--expected-commit-sha "$BUILD_SHA"`、`--state-file community/state.json` 与 `--repo-dir .`：
     - 不轻信待校验的 `pages-build-binding.json` 本身，逐项强验证字段完整性与类型格式、`bindingVersion == 1`（`BINDING_VERSION_MISMATCH`）、`protectedBranch == main`（`BINDING_BRANCH_MISMATCH`）、`commitSha == expectedCommitSha` 与 `git HEAD`（`BINDING_COMMIT_MISMATCH` / `BUILD_SHA_MISMATCH`）、`stateSha256` 与可信 `community/state.json` 一致（`BINDING_STATE_MISMATCH`）、`catalogSha256` 与实际 `community/index.json` 一致（`BINDING_CATALOG_MISMATCH`），以及 `indexSha256`、`artifactTreeSha256`、`fileCount` 与产出树一致（`ARTIFACT_BINDING_MISMATCH`）；
     - 远端 `git ls-remote` **始终**查询可信参数 `--protected-branch main` 指定的分支，不信任绑定文件中的分支字段；即使在构建或上传完成后、调用 `deploy-pages` 前 `main` 刚发生推进，旧产物仍会被第二道 `verify-before-deploy` 以 `STALE_COMMIT_BLOCKED` 拦截，而当前最新 `main` 的同提交重跑保持确定性通过。
2. **PR 必选状态检查对齐（`.github/workflows/community-pr-validate.yml` + `scripts/pr_validate_gate.py`）**：
   - 移除 `on.pull_request_target` 上的 `paths:` 路径过滤，使所有以 `main` 为目标分支的 PR 都会运行 `validate-submissions`（彻底避免纯文档 PR 因工作流被跳过而长期卡在 Required check 等待态）。
   - `pr_validate_gate.py` 使用完整 `git ls-tree -r --full-tree -z HEAD`（无需执行任何 PR 代码，兼容稀疏检出）比对 `base.sha` 与 `head.sha` 变更路径：
     - **纯文档/非社区数据 PR**：明确打印 `NO_COMMUNITY_DATA_CHANGES` 并返回退出码 `0`。
     - **涉及社区数据 PR**（`community/submissions/**`、`takedowns.json`、`state.json`）：仅以 `contents: read` 从受保护 `base.sha` 取回可信校验器与持久化 `community/state.json`，经 `extract_pr_community_data.py` 提取普通文件并完成离线校验与双次确定性构建；`pages: write` / `id-token: write` 仍仅存在于独立的 `pages-deploy.yml`。

### 6.2 本地模拟实测证据 vs. 仍须真实 GitHub 确认的行为
- **本地模拟已直接通过工作流门禁脚本实测**（`test_p4_01_github_pages_anti_rollback_and_pr_gate_paths`，产物见 [p4_github_gates_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_github_gates_report.json)）：
  - 工作流结构断言：验证 `build-and-deploy` job 存在 `if: ${{ github.ref == 'refs/heads/main' }}`、`run:` 块内零 `${{ ... }}` 直接插值、环境变量传参齐全，以及两次 `verify-before-deploy` 分别位于 `upload-pages-artifact` 前与 `upload-pages-artifact` 后 / `deploy-pages` 前。
  - `C1` (`1070937580b3028eea4ddc559b22af332b3f4060`) 正常部署 `r1`；`C2` (`0560f4756593de4c5be315ce49d6f8644d39a0b9`) 部署下架 `r1` + `r2`；`C3` (`9196b508df17b4cb6cf27b7b08fa6e2fa94b483a`) 在上传期间推进 `main`。
  - **构建后/上传前 `main` 已前进**：开始构建 `C1` 后将 `origin/main` 推进至 `C2`，上传前 `verify-before-deploy` 拦截（`stage=verify-before-upload`，`code=STALE_COMMIT_BLOCKED`）。
  - **上传完成后 / 调用 `deploy-pages` 前 `main` 已前进**：`C2` 正常通过 `check-ref`、构建、绑定与上传前校验后，在上传阶段将 `origin/main` 推进至 `C3`，部署前第二道 `verify-before-deploy` 拦截（`stage=verify-before-deploy`，`code=STALE_COMMIT_BLOCKED`），线上产物目录未被覆盖且 `r1` 保持缺席。
  - **绑定文件逐项篡改均被拒绝**：在 `C2` 仍是 `origin/main` 时单独篡改 `pages-build-binding.json` 各项字段均退出非零并给出明确诊断：`bindingVersion`（`BINDING_VERSION_MISMATCH`）、`protectedBranch`（`BINDING_BRANCH_MISMATCH`，即使篡改为存在的远端分支也无法绕过 `main` 查询）、`commitSha`（`BINDING_COMMIT_MISMATCH`）、`stateSha256`（`BINDING_STATE_MISMATCH`）、`catalogSha256`（`BINDING_CATALOG_MISMATCH`）、`indexSha256`（`ARTIFACT_BINDING_MISMATCH`）、`artifactTreeSha256`（`ARTIFACT_BINDING_MISMATCH`）。
  - **重跑过期 `C1`**：`origin/main` 在 `C2` 时重跑 `C1` 在 `check-ref` 即被阻止（`code=STALE_COMMIT_BLOCKED`），`live_pages` 中 `r1` 公开产物保持缺席（`r1RemainsAbsent=true`）。
  - **非 `main` 手动 `workflow_dispatch`**：在 `feature/manual-dispatch-test` (`05033ded37dea289c65d6652a27ef8d85b260104`) 触发被 `check-ref` 阻止（`code=NON_MAIN_REF_FORBIDDEN`）。
  - **当前 `C2` 与 `C3` 确定性重跑**：分别在 `main` 为 `C2` 与 `C3` 时重跑 `workflow_dispatch` 均通过，且同提交产物的 `pages-build-binding.json` 摘要完全一致（`artifactTreeSha256=3df1503c1bcdeb00cbd394a3f0b3bf6db137fdeef6f13f31abb0afe0bdfaac1a`，`c2DeterministicRerunMatched=true`、`c3DeterministicRerunMatched=true`）。
  - **文档 PR 与社区 PR 检查路径（使用稀疏检出镜像工作流行为）**：基于 `C3` 的纯文档 `README-docs-only.md` PR 返回退出码 `0`、`mode=NO_COMMUNITY_DATA_CHANGES`；合法新增 `r3` PR 返回退出码 `0`、`mode=COMMUNITY_DATA_VALIDATED`（`indexSha256=b75a4be47bcf9f0399543db8eeb806ea173b6343315c1e93c5ebdaab35544f40`）；篡改已下架 `r1` 的 PR 被阻止（退出码 `1`，`SAME_REVISION_CONTENT_MUTATED`）。
- **必须连接真实 GitHub 仓库才能最终确认的行为**：
  1. 真实 Fork PR 触发 `pull_request_target` 时 GitHub 托管事件上下文（`github.event.pull_request.base.sha` / `head.sha`）与分支保护 `Require branches to be up to date before merging` 在基础分支推进后的自动过期/强制重跑拦截；
  2. GitHub Actions 对 `build-and-deploy` job 入口 `if: ${{ github.ref == 'refs/heads/main' }}` 的求值跳过行为、`workflow_dispatch` 下发环境/事件变量与 `secrets.GITHUB_TOKEN` 执行 `git ls-remote`，以及真实 `github-pages` Environment（`pages: write`、`id-token: write`）与 `actions/deploy-pages@v4` 发布结果。

---

## 7. 前期交付与测试覆盖汇总

- **投稿样例证据**：[p4_submission_package_sample.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_submission_package_sample.json)（ZIP SHA-256 `65f6b7d898bcb9de8b36adb98d998cd0e869f4b68b0c5a439af16fb7d9dcddca`，严格隔离 `LOCAL_KEYWORD_SECRET_999`、`规律的短脉冲`、`轨道回声` 及本机密钥）。
- **全量覆盖矩阵（P4 10 项测试）**：`test_p4_01`（4 项：静态构建与下架清理、14 类负例、连续 Git 状态 `C1→C4`、Pages 防回退与文档/社区 PR 门禁）+ `test_p4_02`（1 项：投稿资格门控、`previewToken` 与隔离）+ `test_p4_03`（2 项：0006 迁移与事务/导入包接口）+ `test_p4_04`（3 项：无引擎静/子路径浏览下载、同源投稿更新另存、静态 `r2` 下载→工作台 `r1` 文件导入）。

---

## 8. GitHub 分支保护配置要求

仓库所有者必须在 GitHub 上对 `main` 配置分支保护（Repository Settings → Branches / Rulesets）：
1. 启用 **Require a pull request before merging**（至少 1 位维护者 Approve，勾选 **Dismiss stale pull request approvals when new commits are pushed**）。
2. 启用 **Require status checks to pass before merging**，并将 **`validate-submissions`**（来自 `Community PR Validate`）设为必选状态检查。
3. **关键：启用 Require branches to be up to date before merging（Strict status checks）**：当 `main` 合入新提交（例如合入新投稿/下架与 `community/state.json`）使基础分支前进时，GitHub 会自动将所有尚未同步最新 `main` 的开放 PR 标记为 out-of-date 并阻断合并，强制要求合并基础分支并重新运行 `validate-submissions` 对齐最新受保护状态。
4. 启用 **Restrict deletions**、**Block force pushes**，禁止直接推送 `main`，对 `.github/workflows/**`、`scripts/**`、`core/**`、`community/state.json`、`community/takedowns.json` 启用 CODEOWNERS 强制审核。
5. 对 **`github-pages`** Environment 配置 Deployment branches 仅允许 `main`，确保部署凭据（`pages: write` / `id-token: write`）与只读 PR 校验严格隔离。

2026-12-10 已回读 `Wynphor/BookSource-Studio` 的分支保护与 Pages 环境规则。GitHub Actions `validate-submissions` 为严格必选检查，维护者批准数为 1，并启用失效旧批准、CODEOWNERS 审核和管理员保护。强推和删除均禁用，Pages 环境只有 `main`。路径级 `.github/CODEOWNERS` 随 RC 合入后生效。现有只读社区工作流的 `pull_request_target` 由精确路径的 [Actions 策略 28628](https://github.com/Wynphor/BookSource-Studio/settings/actions/rules/28628) 放行。

---

## 9. 待验证项目与补验步骤

| 待验证项目 | 缺少环境/原因 | 补验步骤 |
| --- | --- | --- |
| **GitHub RC 合入与新版 Pages** | 保护配置、真实测试 PR、现有线上基线的旧构建拦截已验证。[RC PR #3](https://github.com/Wynphor/BookSource-Studio/pull/3) 检查已通过，GitHub 显示 `REVIEW_REQUIRED`。 | 通过受保护 PR 合入后，验证旧社区测试 PR 必须追平 `main` 并重跑，再核对新版部署、远端与线上 SHA。证据见 [release-acceptance-report.md](release-acceptance-report.md#41-github-与-pages-实测结果)。 |
| **Android Legado `3.26101819` 实机** | 本机无 `adb` 与连接 Android 设备 | 1. 启动受控站点 `.\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421`。<br>2. 下载 `downloads/fixture-novel-same-page/r1/legado-3-3.26101819.json` 导入 Android Legado 3.26101819。<br>3. 在设备端实测搜索、详情、目录与正文章节阅读。 |
| **VS Code Code Novel Reader `0.7.4` 实机** | 本机 VS Code 未安装 `xiaoyangxea.code-novel-reader` | 1. 在 VS Code 安装 `xiaoyangxea.code-novel-reader` (`0.7.4`)。<br>2. 下载 `downloads/fixture-novel-same-page/r1/code-novel-reader-0.7.4.json` 导入扩展。<br>3. 实测搜索、同页目录加载与正文章节阅读。 |

---

## 10. 规划分工衔接：P4 云端独立验收工作流与 P5 内容扩展预留

按照 [docs/review.md](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/docs/review.md) 的阶段划分与依赖关系：
1. **云端作为 P4 独立验收工作流（不在本轮本地静态社区交付中实施）**：账号认证与租户隔离、PostgreSQL Alembic 迁移与不可变版本约束等价验证、独立 Worker 抓包/任务重试与断线幂等，以及与静态公开 `community/` 保持严格单向脱敏边界的私有快照存储，将在独立云端工作流中验收并以权限隔离、迁移、重试及同步边界单独放行。
2. **P5 保留为内容扩展阶段**：负责漫画图片、听书音频与更多阅读器适配器拓展，并按需评估可用性监控与批量维护，各类型分别验证 schema、适配与实机读取并通过现有小说回归测试。
