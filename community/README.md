# BookSource Studio 静态书源社区规范

`community/` 是 BookSource Studio 的版本化静态书源社区目录。所有投稿均通过纯数据文件进入仓库，由离线校验器验证并在默认分支确定性构建为可供 GitHub Pages 浏览与下载的静态目录。

## 一、目录结构约定

```text
community/
├── README.md                         # 本规范与治理流程说明
├── state.json                        # 受保护分支持久化可信历史账本（stateVersion=1，不发布至公开静态产物）
├── takedowns.json                    # 下架清单（JSON 数组，默认 []）
├── schema/                           # 导出 JSON Schema（manifest.v1 / index.v1 / import_bundle.v1 / state.v1）
├── submissions/                      # 投稿源数据（PR 仅允许修改此目录及 takedowns.json）
│   └── <entry-id>/
│       └── r<revision>/
│           ├── manifest.json         # 投稿元数据、适配器目标与公开测试摘要
│           └── source.json           # 规范化的 SourceSpec v1 规则
├── sources/                          # 构建产物：各未下架版本规范 source.json 与 manifest.json
├── downloads/                        # 构建产物：各目标阅读器确定性导出文件
├── packages/                         # 构建产物：可携带社区导入包（*.community-import.json）
└── index.json                        # 构建产物：静态社区索引（indexVersion=1）
```

### 路径与文件约束
- `<entry-id>` 必须匹配 `^[a-z0-9][a-z0-9-]{2,63}$`（全小写字母、数字和连字符，长度 3–64）。
- 版本目录必须为 `r1`、`r2`、... 且从 `1` 开始连续递增。
- 每个 `r<revision>/` 目录**仅允许**包含 `manifest.json` 和 `source.json` 两个 UTF-8 JSON 文件，单文件大小上限 `128 KiB`，严禁符号链接或越界路径。

## 二、投稿清单契约（`manifest.json` & `source.json`）

两个文件均采用严格白名单模式（`extra="forbid"`），任何额外字段都会触发 `NON_PUBLIC_FIELD_FORBIDDEN` 阻断。

### 允许公开字段（白名单）
- **`manifest.json`**：
  - `manifestVersion`: 固定为 `1`。
  - `id`: 稳定社区条目 ID，与目录名一致。
  - `revision`: 正整数递增版本号，与 `r<revision>` 一致。
  - `kind`: 内容类型，当前固定为 `"novel"`。
  - `name`: 社区展示名称（1–120 字符）。
  - `contributor`: 贡献者公开署名（1–80 字符）。
  - `source`: `{ siteName, baseUrl, originType ("controlled-fixture" | "public-site"), sourceSpecId }`。
  - `license`: 必填开源/公共许可，仅允许 `MIT`、`Apache-2.0`、`BSD-3-Clause`、`CC0-1.0`、`CC-BY-4.0`、`Unlicense`。
  - `changeSummary`: 本次投稿/更新的变更摘要（1–500 字符）。
  - `specSha256`: 与 `source.json` 规范化后计算的 SHA-256（64 位小写十六进制）一致。
  - `targets`: 至少 1 个目标声明 `{ adapterId, targetVersion, compatibilityStatus ("fixture-verified" | "device-verified" | "unverified-on-device"), evidenceType ("controlled-fixture" | "local-mock" | "real-reader"), notes? }`。
  - `testEvidence`: 公开四段联测摘要 `{ evidenceType, verifiedAt (UTC ISO 8601), sourceVersionNumber, allStagesPassed: true, stages: { search, detail, toc, content }, assertionTypes, samplesFingerprint, specSha256 }`。每个 stage 仅包含 `{ ok: true, matchCount >= 1, sampleSha256, sampleByteSize, inputKind }`；`assertionTypes` 仅记录断言类型标识符（如 `["expectedBookTitle", "expectedContentSnippet"]`），**严禁**包含原始搜索关键词、断言值或正文片段。
- **`source.json`**：严格遵守 `SourceSpec v1`（`schemaVersion=1`, `id`, `kind`, `name`, `baseUrl`, `search`, `detail`, `toc`, `content`）。
- **`packages/<id>/r<rev>/<id>-r<rev>.community-import.json`**：可携带社区导入包（`bundleVersion=1`, `kind="booksource-community-import"`, `entryId`, `revision`, `manifest`, `source`, `integrity: { specSha256, manifestSha256, bundleSha256 }`），供静态 Pages 下载后在本地同源工作台导入。

### 现有 v1 数据的读取与兼容方式
- `manifestVersion` 仍保持 `1`，公开测试摘要 `testEvidence` 在静态社区上线前已完成字段收敛（以 `allStagesPassed` 与 `assertionTypes` 替代原先的 `keyword` 与 `assertionsSummary`）。
- 仓库内受控夹具及 `community/schema/manifest.v1.schema.json`、`index.v1.schema.json` 已同步更新。若本地保留了收敛前生成的旧版 `v1` 投稿清单（仍含 `keyword` 或 `assertionsSummary`），离线校验器会按白名单契约明确拒绝（`NON_PUBLIC_FIELD_FORBIDDEN` / `INVALID_TEST_EVIDENCE`），防止测试关键词、断言值或正文片段意外进入静态索引；提交前须从本地同源工作台重新预览生成投稿包，或剔除上述字段并补齐 `allStagesPassed` 与 `assertionTypes` 后再校验提交。静态前端 `communityCatalog.ts` 与 `CommunityView.vue` 在读取索引时对缺失的可选显示字段保留安全默认值回退。

### 严禁进入投稿包的本地私有数据
以下内容**绝不**包含在 `manifest.json`、`source.json` 或下载文件中，工作台生成投稿包时严格隔离在本机：
1. HTML 网页快照原文（`htmlSnapshots`）
2. 提取出的章节正文或书名列表原文（`extractedChapterBody`）
3. Cookie、浏览器专用 Profile 及登录会话（`cookiesAndProfiles`）
4. API Key、Bearer Token 等模型或站点凭据（`apiKeysAndCredentials`）
5. 本机磁盘绝对路径与用户目录路径（`localFilePaths`）
6. 未脱敏的原始调试诊断（`rawDiagnostics`）
7. AI 调用历史与提示词记录（`aiRequestHistory`）

## 三、更新、回滚、下架与可信历史账本（`community/state.json`）

- **更新（Increment Revision）**：更新书源必须新增 `r<N+1>/` 目录（不可覆盖或篡改已发布的 `r1..rN` 目录）。结合 `community/state.json` 中的历史摘要记录，同 `revision` 修改内容（含已下架版本的修改或删除原文件后再以改写内容复活）会触发 `SAME_REVISION_CONTENT_MUTATED`；删除仍有效历史版本或降低最高版本号会触发 `VERSION_REGRESSION`。
- **重复检测**：同一 `(id, revision)` 重复出现报错 `DUPLICATE_ENTRY_REVISION`；不同条目共用同一个 `source.id` UUID（含已在 `state.json` 记录的历史条目）报错 `DUPLICATE_SOURCE_UUID`。
- **下架（Takedown）与彻底过滤**：维护者在 `community/takedowns.json` 追加 `{ id, lastRevision, reason, reference, delistedAt }`。校验器对比基线账本中的 `takedowns`，若删除既有下架记录（`TAKEDOWN_RECORD_REMOVED`）或降低 `lastRevision`（`TAKEDOWN_REVISION_REGRESSION`），直接阻断。构建器会**彻底过滤** `revision <= lastRevision` 的历史引用、`sources/`、`downloads/` 与 `packages/` 文件（仅发布 `revision > lastRevision` 的更高版本才会恢复公开）；已下架版本即使从公开 `index.json` 移除或清理了 `submissions/<id>/r<rev>/` 原文件，其 `(specSha256, manifestSha256, sourceSpecId)` 仍永久保留在 `community/state.json`。

### 可信历史状态文件（`community/state.json`）与状态选择规则
- **存放位置与公开隔离**：`community/state.json`（契约见 [state.v1.schema.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/community/schema/state.v1.schema.json)）存放在受保护 `main` 分支的 `community/` 根目录，记录每条已接纳书源的 `id`、`maxRevision`、`takedownLastRevision`、`revisions[]`（`revision`、`specSha256`、`manifestSha256`、`sourceSpecId`、`verifiedAt`）、`takedowns[]` 与整表签名 `stateSha256`。构建器与镜像流程**绝不**将 `state.json` 写入公开 `index.json`、`sources/`、`downloads/`、`packages/` 或 `apps/web/public/community/`。
- **PR / 合并 / Pages 部署 / 部署失败 / 过期重跑 / 首次建库使用的状态与提交约束**：
  1. **PR 校验（`community-pr-validate.yml` / `validate-submissions`）**：对所有以 `main` 为目标的 PR 统一触发（不在触发器上配置 `paths:` 过滤，避免纯文档 PR 卡在必选检查等待态）。`scripts/pr_validate_gate.py` 先比对固定 `pull_request.base.sha` 与 `pull_request.head.sha` 的完整树变更：
     - 仅修改文档或非社区数据路径时：明确通过（`mode=NO_COMMUNITY_DATA_CHANGES`）并结束检查；
     - 涉及 `community/submissions/**`、`community/takedowns.json` 或 `community/state.json` 时：从固定 `base.sha` 检出受保护分支最新 `community/state.json` 与可信校验器，仅提取 `head.sha` 下的普通数据文件，校验候选 `state.json` 必须精确等于旧 `state.json` + 本次合法新增修订与下架更新的推导结果（否则报 `CANDIDATE_STATE_MISMATCH`）。
  2. **合并到受保护分支**：仓库分支保护须启用 **Require branches to be up to date before merging**，确保当 `main` 前进（包括合入新的投稿/下架与 `state.json`）后，滞后 PR 在合并前必须先基于最新 `main` 更新分支并重新运行 `validate-submissions`。
  3. **Pages 构建、提交绑定与防回退部署（`pages-deploy.yml`）**：
     - 在具备部署权限的 `build-and-deploy` job 入口声明 `if: ${{ github.ref == 'refs/heads/main' }}`，确保普通非 `main` 分支的手动 `workflow_dispatch` 运行在 `checkout` 之前直接停止，同时在仓库 `github-pages` Environment 中也要求仅允许 `main` 分支部署；设置 `concurrency: { group: "pages", cancel-in-progress: false }` 保证部署严格串行；所有传给门禁脚本的 GitHub 上下文与凭证（`EVENT_NAME`、`TRIGGER_REF`、`BUILD_SHA`、`REPO_SLUG`、`GITHUB_TOKEN`）统一通过 `env:` 注入，不在 `run:` 命令行中直接内联 `${{ ... }}`；
     - **构建前门禁 (`check-ref`)**：仅接受 `refs/heads/main`（`NON_MAIN_REF_FORBIDDEN`），校验检出 `HEAD` 与传入提交 SHA 一致，并即时查询可信远端 `refs/heads/main` 当前 SHA，若当前构建提交已被超越则直接以 `STALE_COMMIT_BLOCKED` 终止；
     - **产物绑定 (`bind-artifact`)**：基于 `main` 上该提交的 `community/state.json` 确定性构建后，将 `bindingVersion: 1`、`protectedBranch`、`commitSha`、`stateSha256`、`indexSha256`、`catalogSha256`、`fileCount` 与整棵发布树摘要 `artifactTreeSha256` 写入 `pages-build-binding.json`；
     - **上传前与上传后 / 部署前双重门禁 (`verify-before-deploy`)**：工作流分别在 `upload-pages-artifact` 之前与 `upload-pages-artifact` 之后、`deploy-pages` 之前各执行一次 `verify-before-deploy`，均由工作流独立传入 `--protected-branch main`、`--expected-commit-sha "$BUILD_SHA"`、`--state-file community/state.json` 与 `--repo-dir .`，逐项校验 `bindingVersion`、绑定分支（`BINDING_BRANCH_MISMATCH`）、绑定提交（`BINDING_COMMIT_MISMATCH`）、账本摘要（`BINDING_STATE_MISMATCH`）、目录摘要（`BINDING_CATALOG_MISMATCH`）与整棵产物树摘要（`ARTIFACT_BINDING_MISMATCH`），并始终针对可信参数 `--protected-branch main` 查询远端 `refs/heads/main` 当前 SHA；即使构建或上传阶段 `main` 刚发生推进，旧产物也会在 `deploy-pages` 调用前被 `STALE_COMMIT_BLOCKED` 彻底拦下；
     - **失败与同提交重跑**：当构建/部署失败且 `github.sha` 仍是远端 `main` 最新提交时，重跑仍通过上述检查并产出字节一致产物；一旦 `main` 已前进，旧运行重跑一律被 `STALE_COMMIT_BLOCKED` 拦截。
  4. **首次建库（Empty Baseline）**：仅限全新空社区初次初始化时，维护者显式传入 `--allow-empty-baseline --write-state community/state.json` 生成初始账本；日常 PR 与 Pages 工作流严禁开启空基线。
- **投稿者/维护者更新 `state.json` 与已有目录迁移命令**：
  - **已有仅含 `index.json` 目录迁移为 `state.json`**：
    `python scripts/validate_community.py --community-dir community --baseline-index community/index.json --write-state community/state.json`
    随后自检：`python scripts/validate_community.py --community-dir community --baseline-state community/state.json --candidate-state community/state.json`
  - **新增投稿或下架后生成候选 `state.json`**：
    `python scripts/validate_community.py --community-dir community --baseline-state <base_state.json> --write-state community/state.json`

## 四、投稿、审核与 Issue 流程

1. **本地生成投稿包**：用户在本地同源工作台选中已通过四段联测（搜索/详情/目录/正文）及目标适配器能力检查的不可变正式版本，服务端签发绑定该正式版本与规范化 `manifest.json` / `source.json` 的一次性预览凭据（`previewToken`），用户在确认页核对实际打包文本后下载 ZIP 投稿包。
2. **提交 PR**：将 `manifest.json` 与 `source.json` 放入 `community/submissions/<id>/r<revision>/`（必要时更新 `community/takedowns.json`），并运行 `--baseline-state <受保护基线 state.json> --write-state community/state.json` 更新 `community/state.json` 后发起 Pull Request。
3. **PR 离线校验（`pull_request_target` + 必选检查对齐 + 只读隔离）**：`.github/workflows/community-pr-validate.yml` 监听面向 `main` 的全部 PR（无 `paths:` 过滤以免纯文档 PR 悬空卡死），严格声明 `permissions: contents: read`，分别以固定 `pull_request.base.sha` 与 `pull_request.head.sha`（均开启 `persist-credentials: false` 与 `submodules: false`）调用 `scripts/pr_validate_gate.py`。仅文档变更 PR 明确以 `NO_COMMUNITY_DATA_CHANGES` 通过；涉及社区数据的 PR 仅提取普通文件（拒绝符号链接与越界路径），强制对照受保护 `base.sha` 的 `community/state.json` 完成规则、历史不变性与确定性构建验证。
4. **分支保护与人工审核合并**：仓库所有者须对 `main` 启用分支保护（Require a pull request before merging、**Require status checks to pass before merging** 将 `validate-submissions` 设为必选、**Require branches to be up to date before merging** 确保基础分支推进后自动要求重新校验、限制直接推送并保护 `.github/workflows/**`、`scripts/**` 与 `core/**`）；合并至 `main` 后，独立的 `.github/workflows/pages-deploy.yml` 才拥有 `pages: write` / `id-token: write` 权限，并经 `pages_deploy_gate.py` 提交校验与产物绑定后部署至 GitHub Pages。
5. **Issue 反馈与下架**：通过 `.github/ISSUE_TEMPLATE/source-broken.yml` 反馈规则失效，通过 `source-takedown.yml` 提交下架/权利申诉。

### 离线校验与人工审核分工

| 检验项目 | 执行方 | 可复现性 / 说明 |
| --- | --- | --- |
| Schema、白名单字段、私有内容扫描 | **离线自动校验** | `validate_community.py` 100% 确定性复现 |
| 重复 ID/UUID、递增 revision、同版本防篡改 | **离线自动校验** | 结合 `--baseline-index` 100% 确定性阻断 |
| 许可证白名单、目标适配器能力检查与导出确定性 | **离线自动校验** | 复用 `SourceSpec` 与 `AdapterRegistry`，双次构建哈希一致 |
| 目标网站真实可访问性、内容合法性与版权许可真实性 | **人工维护者审核** | 离线环境禁止公网抓取，合并前由维护者人工核查来源与授权 |
| 真实 Android Legado / VS Code 阅读器实机阅读效果 | **人工 / 设备补验** | `targets[].evidenceType` 与 `compatibilityStatus` 如实标注证据类型 |
