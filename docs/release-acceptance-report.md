# BookSource Studio — 路线图第 6 项发布验收报告

## 1. 发布候选（RC）基线与工作区差异

- **仓库与基线提交**：
  - 本地与远端 `origin`：`https://github.com/Wynphor/BookSource-Studio.git`（分支 `main`）
  - 基线 `HEAD` 提交：`286253925f71797e626f06933bb4feb1885fb996`（`Guide Pages visitors to their local workbench`，父提交 `8c6370e` `Release BookSource Studio P4`）
- **发布候选工作区差异**（含路线图第 1–5 项及第 5 项第 1–9 批当前代码）：
  - 已推送发布分支 `codex/release-rc-20261210`，RC `e93bf103b088f9d68028066b382e84ee69528b8f`，根树 `8d3fb7e8496560b464857d30ebade874f1102363`。远端回读与审计提交树一致。RC 共 171 文件（80 修改、91 新增），排除 `legacy_v0001_sample.db-wal` 和 `legacy_v0001_sample.db-shm`。审核新增路径和测试夹具来源，并扫描提交树中的敏感凭据特征。命中的一条模型密钥格式经核对是回环测试合成值。发布检查记录留在当前工作区。[RC PR #3](https://github.com/Wynphor/BookSource-Studio/pull/3)
  - 第一阶段验收结束时的历史工作区摘要为 79 个已跟踪修改和 74 个未跟踪条目（部分目录当时合并显示）。发布树以上述实际逐文件审计数量为准。
  - **新增核心迁移与模块概览**：
    - 本地引擎 SQLite 迁移：`0007_content_pagination`、`0008_content_page_aliases`、`0009_book_url_chain_mode`、`0010_website_entry_book_url`、`0011_snapshot_request_evidence`、`0012_snapshot_sample_format`、`0013_test_cases`、`0014_snapshot_retention`
    - 云端服务 PostgreSQL 迁移：`0003_p4_cloud_content_pagination`、`0004_cloud_snap_requested_url`、`0005_cloud_snap_req_evidence`、`0006_cloud_snap_sample_format`、`0007_project_package_sync`、`0008_storage_cleanup_tasks`
    - 新增服务与组件：`core/project_package.py`、`core/rule_engines.py`、`core/sqlite_package.py`、`apps/local-engine/local_engine/ai/{anthropic_provider,common,credentials,gemini_provider,router}.py`、`apps/local-engine/local_engine/services/{project_backup,snapshot_retention}.py`、`apps/cloud-api/cloud_api/{package_sync,storage_migration}.py`、`scripts/{export_cloud_contract,migrate_cloud_storage}.py`、`packages/api-contracts/{cloud-openapi.json,src/generated/cloud-openapi.d.ts}`、Vue 云端与备份/保留期组件（`CloudLoginView.vue`、`CloudWorkbenchView.vue`、`CloudChainJobsPanel.vue`、`CloudPackageImportPanel.vue`、`CloudPackageExportPanel.vue`、`ProjectBackupPanel.vue`、`SnapshotRetentionPanel.vue` 等），以及对应测试套件 `tests/test_content_pagination.py`、`tests/test_roadmap2_*.py`、`tests/test_roadmap3_*.py`、`tests/test_roadmap4_*.py`、`tests/test_roadmap5_*.py`、`apps/cloud-api/tests/test_cloud_05`–`08`。
- **本次验收期间唯一门禁脚本扩展**：
  - 核查发现原 [scripts/run_p4_cloud_verify.ps1](../scripts/run_p4_cloud_verify.ps1) 仅执行 `apps/cloud-api/tests`，未在隔离 PostgreSQL 临时库下运行第 5 项第 4–7 批浏览器/Worker/项目包/同步冲突套件（`tests/test_roadmap5_cloud_*.py`）。现已在该脚本步骤 5 补入 `5b` 阶段，于同一次隔离临时库会话下连续运行两套云端回归并保持零跳过与完整清理。

---

## 2. 总验收结论矩阵（区分模拟/受控环境与真实环境）

| 验收项 | 结论 | 模拟 / 受控环境证据 | 真实环境证据 / 缺失条件说明 |
| --- | --- | --- | --- |
| **第一阶段：本地全量门禁**（`run_p4_verify.ps1` + 云端契约同步） | **通过** | 本机 `.venv` + 离线社区构建 + Chrome 无头 E2E + Windows 凭据管理器真实 API：`158 passed, 5 skipped, 1 warning in 1118.49s`（跳过的 5 项为隔离 PostgreSQL 用例，全部在云端门禁补齐通过）；社区索引 `indexSha256=37dbd067b63c...`（10 文件）；金样 SHA-256 保持不变；Windows 凭据管理器零残留 | 本机真实环境实跑通过；真实商业 AI 外部账号调用另列独立待验项 |
| **第一阶段：隔离 PostgreSQL 云端全量门禁**（`run_p4_cloud_verify.ps1`） | **通过** | Docker Desktop `29.4.3` + `postgres:16-alpine`（PostgreSQL `16.16`）隔离临时库 `bss_cloud_verify_9ac13afae1ce4e84` + 回环 SigV4 S3 测试服务：迁移至 `0008_storage_cleanup_tasks` (`head`)；`apps/cloud-api/tests` **`19 passed, 1 warning in 118.11s`** + `tests/test_roadmap5_cloud_*.py` **`8 passed, 1 warning in 56.67s`**（合计 **`27 passed, 0 failed, 0 skipped`**，完整覆盖第 5 项第 1–9 批）；清理验证 `remainingEphemeralDbs: []` | 本机 Docker PostgreSQL `16.16` 隔离验证通过；真实托管云端与私有 S3 桶另列独立项 |
| **GitHub 线上 Pages 访问与本地引擎跨源配对 / 权限拒绝降级** | **通过** | 本地 HTTPS 模拟测试详见 `tests/artifacts/p0_02_browser_matrix.json`（本地验收产物） | 实测真实线上 `https://wynphor.github.io/BookSource-Studio/`（提交 `2862539`）：Chrome `158.0.8127.108` & Edge `158.0.4370.61` 均无本地引擎正常浏览 `#/community`（2 条目、0 报错）；未授权本地网络权限时浏览器真实拦截并展示 `NETWORK_OR_PERMISSION_BLOCKED` 与同源降级链接；授权 `local-network-access` 后成功跨源配对并拦截重放（`PAIRING_CODE_REPLAYED`）；拒绝时点击降级链接正常进入本地同源工作台 |
| **GitHub `main` 分支保护和 Pages 环境配置** | **生效** | 经典分支保护，必需审批数按单人维护方案设为 `0`。 | 仍须通过 PR。`validate-submissions` 绑定 GitHub Actions，`strict=true`，管理员同样受保护，禁止强推与删除，保留 CODEOWNERS 审核设置。`github-pages` 环境仅接受分支 `main`。 |
| **真实测试 PR、RC 与 Pages 发布** | **通过** | 沿用本地 `158 passed`、隔离云端 `27 passed` 及既有线上防回退证据。 | [RC PR #3](https://github.com/Wynphor/BookSource-Studio/pull/3) 已合入。社区测试 PR 被要求同步新 `main`，更新后检查通过并仍处于独立草稿。远端 `main`、成功部署和线上绑定均为 `7afe86dcb4116d011bf658a6f3e6fee2760e51b5`。 [重跑](https://github.com/Wynphor/BookSource-Studio/actions/runs/48514119069) · [Pages 部署](https://github.com/Wynphor/BookSource-Studio/actions/runs/48513882325) |
| **托管云端与真实私有 S3 对象存储** | **待验证** | 本机隔离 PostgreSQL `16.16` + 回环 SigV4 S3 测试服务 + API/Worker 分离目录已通过 `test_cloud_07`、`test_cloud_08` 与第 5 项第 4–7 批回归 | 缺少已获授权的托管云端 HTTPS 地址、托管 PostgreSQL 实例、真实云厂商私有 S3 存储桶与服务端凭据（当前环境 `Env:BSS_*` 为空、无 `.env*`） |
| **Android Legado `3.26101819` 实机实测**（含基础四段、分页、发现、跨源 GET/GBK、`@XPath:`/`@Json:`/`##pat##$group###`） | **待验证** | 上游固定源码核对（`LegadoTeam/legado@330e606c`）、本机 Java 23 `Pattern` 对照、`tests/` 回归与本轮 RC 能力矩阵导出样本校验均已通过 | 本机缺少 `adb`（`adb: NOT FOUND`）、连接 Android 设备及 Android Legado `3.26101819` 客户端 |
| **VS Code Code Novel Reader `0.7.4` 实机实测**（含同页基础、跨源 GET、POST+UTF-8、POST+GBK） | **待验证** | 上游固定源码核对（`xiaoyangxea/code-novel-reader@7d8215c7`）、`tests/` 回归与本轮 RC 能力矩阵导出样本校验均已通过 | 本机已安装 VS Code `1.149.0`，但未安装 `xiaoyangxea.code-novel-reader` (`0.7.4`) 扩展 |
| **独立验收：真实商业 AI 在线调用**（OpenAI / Anthropic / Gemini） | **待验证** | 受控 HTTP 模拟服务端（`openai_compatible` / `anthropic` / `gemini`）与 Windows 凭据管理器真实写入/重启/隔离已通过（`test_r4_b3_01`–`18`） | 缺少真实商业模型 API Key 与外部账号配额，独立保留待验 |
| **独立验收：真实第三方站点登录**（持久化 Profile） | **待验证** | 受控认证测试站（登录态跨重启复用、跨站点隔离与清理、防重解析点越权）已通过（`test_roadmap3_*`） | 缺少真实第三方站点测试账号与受控放行环境，独立保留待验 |
| **漫画与听书** | **继续搁置** | — | 按路线图规划继续搁置（P5 之后另行评估） |

---

## 3. 第一阶段：全量门禁实测记录

### 3.1 本地全量门禁（`scripts/run_p4_verify.ps1` + 云端契约同步）

```powershell
Remove-Item Env:BSS_CLOUD_* -ErrorAction SilentlyContinue; powershell -ExecutionPolicy Bypass -File .\scripts\run_p4_verify.ps1
.\.venv\Scripts\python.exe scripts\export_cloud_contract.py
npm --prefix packages/api-contracts run generate:cloud
```

- **社区校验与确定性构建**：
  - `validate_community.py`：`OK: validated 2 submission revision(s), 0 takedown record(s) in 'community'.`（退出码 `0`）
  - `build_community.py --sync-web-public --verify-determinism`：`Built community catalog: 2 entries, 0 takedowns, indexSha256=37dbd067b63c... (10 files)`，同步至 `apps\web\public\community`（退出码 `0`）
- **契约、旧库夹具与前端构建**：
  - `export_contracts.py`：生成 `core/schema/source_spec.v1.schema.json`、`community/schema/{manifest,index,import_bundle,state}.v1.schema.json`、`packages/api-contracts/openapi.json`；金样导出摘要保持一致：`tests\fixtures\golden\legado-3-sample.json`（前缀 `f6f7aa314b96`，完整 SHA-256 `08F31125121BAE4B0B247653D2301BCA5FF6F3A73A3DDBADB46888D638AB5692` 见注：脚本按规范 JSON 文本输出前缀，磁盘字节全量 SHA-256 为后者）、`tests\fixtures\golden\code-novel-reader-sample.json`（完整 SHA-256 `E8C2CBF4089C2ED42CAC7D7B95AC27188A2EB1E36132C1F474EB2E679E2463C0`；`validate_source` 导出规范文本 SHA-256 为 `51e44954b3077546e30b8d1c51da22216a08a9c77345c7b206f2f4a1f8d19732`）。
  - `generate_legacy_db.py`：`tests\fixtures\db\legacy_v0001_sample.db` 生成通过。
  - `packages/api-contracts` `npm run generate`（`235.5ms`）及 `export_cloud_contract.py` + `npm run generate:cloud`（`93.4ms`）均通过。
  - `apps/web`：`npm run typecheck` 通过、`npm run build`（`dist/` 92 模块，`1.65s`）与 `npm run build:subpath`（`VITE_BASE_PATH=/booksource-studio/`，`dist-subpath/` 92 模块，`1.55s`）均通过。
- **Pytest 结果**：**`158 passed, 5 skipped, 1 warning in 1118.49s (0:18:38)`**（退出码 `0`）。
  - **1 条警告**：`StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated; install httpx2 instead.`（来自 `fastapi/testclient.py:1`）。
  - **5 条跳过（全部因未设置 `BSS_CLOUD_TEST_DATABASE_URL`，且已全部在 3.2 节隔离 PostgreSQL 门禁补跑通过）**：
    1. `tests/test_roadmap5_cloud_chain_jobs.py::test_cloud_browser_to_actual_worker_on_isolated_postgres`
    2. `tests/test_roadmap5_cloud_package_sync.py::test_cloud_package_sync_appends_atomically_and_preserves_replay`
    3. `tests/test_roadmap5_cloud_package_sync.py::test_cloud_package_sync_conflicts_and_browser_fork`
    4. `tests/test_roadmap5_cloud_packages.py::test_cloud_package_workbench_round_trip`
    5. `tests/test_roadmap5_cloud_workbench.py::test_real_cloud_browser_roundtrip_against_isolated_postgres`
  - **第 5 项本地套件覆盖确认**：`test_roadmap5_project_backup.py`（6 项）、`test_roadmap5_test_cases.py`（3 项）、`test_roadmap5_snapshot_retention.py`（4 项）、`test_roadmap5_scheduled_cleanup_local.py`（3 项）及 `test_roadmap5_cloud_*` 模拟/不可达 UI 用例（3 项）全部通过；Windows 凭据管理器复查 `cmdkey /list | Select-String -Pattern "BookSource|bss_|test"` 为空。

### 3.2 隔离 PostgreSQL 云端全量门禁（`scripts/run_p4_cloud_verify.ps1`）

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\run_p4_cloud_verify.ps1
```

- **数据库与隔离守卫**：
  - 自动拉起 Docker Desktop `29.4.3` 与 `booksource-cloud-postgres`（`PostgreSQL 16.16 on x86_64-pc-linux-musl`）。
  - 创建隔离库 `bss_cloud_verify_9ac13afae1ce4e84` 与模拟运行探针库 `bss_cloud_sim_runtime_9ac13afae1ce4e84`（`run_id=9ac13afae1ce4e84`），执行 Alembic 迁移 `0001_p4_cloud_initial` → `0008_storage_cleanup_tasks` (`head`)。
- **云端服务端套件（`apps/cloud-api/tests -v`）**：**`19 passed, 1 warning in 118.11s (0:01:58)`**（`0 failed, 0 skipped`），覆盖 `test_cloud_00`–`test_cloud_08`（含第 5 项第 8 批 S3 私有对象存储 4 项及第 9 批 Worker 定时清理重试 3 项）。
- **第 5 项第 4–7 批工作台/任务/项目包/同步套件（`tests/test_roadmap5_cloud_*.py -v`）**：**`8 passed, 1 warning in 56.67s`**（`0 failed, 0 skipped`），上述本地门禁跳过的 5 个真实 PostgreSQL 用例与 3 个浏览器用例全部通过。
- **临时数据库清理核对**：`tests/artifacts/p4_cloud_cleanup_report.json`（本地验收产物） 确认 `cleanupSucceeded: true`、`cleanupErrors: []`、`remainingEphemeralDbs: []`。

---

## 4. 第二阶段：实际环境补验记录

### 4.1 GitHub 与 Pages 实测结果

#### 2026-12-10 GitHub 发布验收

- 已授权账号 `Wynphor`，仓库 ID `1474199031`，具备 `admin`、`maintain` 和 `push`。操作前远端 `main` 为 `286253925f71797e626f06933bb4feb1885fb996`，未开启分支保护。GitHub 列出的唯一具备写入和审核权限的维护者为 `Wynphor`。
- **生效保护**。授权后通过经典分支保护的审批端点将 `required_approving_review_count` 从 `1` 改为 `0`，保留必须通过 PR 合入。保存后逐项回读 HTTP `200`，`validate-submissions` 绑定 GitHub Actions `app_id=15368`，`strict=true`，`dismiss_stale_reviews=true`，`require_code_owner_reviews=true`，`enforce_admins=true`，`allow_force_pushes=false`，`allow_deletions=false`。Ruleset 列表与 `main` 的生效 Ruleset 规则均为空。`github-pages` 仍只有允许分支 `main` 的规则（ID `68480080`）。路径级 CODEOWNERS 文件已随 RC 合入。[分支保护](https://github.com/Wynphor/BookSource-Studio/settings/branches) · [Pages 环境](https://github.com/Wynphor/BookSource-Studio/settings/environments)
- [纯文档 PR #1](https://github.com/Wynphor/BookSource-Studio/pull/1) 首次 [运行 48506711826](https://github.com/Wynphor/BookSource-Studio/actions/runs/48506711826) 为 `startup_failure`，公开仓库默认事件策略拦截了 `pull_request_target`。经明确授权，新增 [Actions 策略 28628](https://github.com/Wynphor/BookSource-Studio/settings/actions/rules/28628)，只匹配 `.github/workflows/community-pr-validate.yml` 并允许这一事件。原运行不支持重试，新文档提交 `e7e8e55efaf94cb110d704b54f7cc68e469c8a19` 在 [运行 48507656390](https://github.com/Wynphor/BookSource-Studio/actions/runs/48507656390/job/149017531627) 通过并输出 `NO_COMMUNITY_DATA_CHANGES`。
- [社区 PR #2](https://github.com/Wynphor/BookSource-Studio/pull/2) 从同一 `main` 基线提交 `1d2cc73ffceb85a923459b8ebdf7b9adf8de175c`，差异限于受控 `fixture-novel-same-page` r2 的规则与元数据以及候选 `community/state.json`。[运行 48507813966](https://github.com/Wynphor/BookSource-Studio/actions/runs/48507813966/job/149018070882) 通过并输出 `COMMUNITY_DATA_VALIDATED`。两个测试 PR 均为独立草稿，夹具保留在测试分支。
- **RC 合入**。合入前核对 PR #3 的头提交 `e93bf103b088f9d68028066b382e84ee69528b8f`、最新 `main` 基线 `286253925f71797e626f06933bb4feb1885fb996`、`behind_by=0`、`mergeable_state=clean` 与 `validate-submissions=success`。通过 GitHub 正常合入，远端 `main` 与合并 SHA 均为 `7afe86dcb4116d011bf658a6f3e6fee2760e51b5`。合并提交的第二父提交是 RC，树 `8d3fb7e8496560b464857d30ebade874f1102363` 与已审计 RC 相同。[RC PR #3](https://github.com/Wynphor/BookSource-Studio/pull/3) · [合入前必选检查](https://github.com/Wynphor/BookSource-Studio/actions/runs/48509322248/job/149023204658) · [合并提交](https://github.com/Wynphor/BookSource-Studio/commit/7afe86dcb4116d011bf658a6f3e6fee2760e51b5)
- **旧社区 PR 同步重跑**。合入前 PR #2 的头提交 `1d2cc73ffceb85a923459b8ebdf7b9adf8de175c` 为 `behind_by=0` 且检查成功。`main` 推进后，原头提交检查结果仍为成功，GitHub 将 PR 标为 `mergeable_state=behind`，与新 `main` 比较落后 2 个提交。使用 GitHub 更新测试分支后，新头 `62ed2cc3ccf5a84aec7f14ce91d6706c6fe8fc50` 为 `behind_by=0`。`validate-submissions` 日志确认以合并 SHA 为 `--base-sha`、新头为 `--head-sha`，输出 `COMMUNITY_DATA_VALIDATED`。PR 仍为打开的独立草稿，差异仍只有候选状态和 r2 的两份夹具。[社区 PR #2](https://github.com/Wynphor/BookSource-Studio/pull/2) · [同步前检查](https://github.com/Wynphor/BookSource-Studio/actions/runs/48507813966/job/149018070882) · [同步后重跑](https://github.com/Wynphor/BookSource-Studio/actions/runs/48514119069/job/149039606399)
- **新版 Pages**。`main` 的 push 触发 Actions 运行 `48513882325`，部署步骤与环境记录 `8436379724` 均为 `success`。远端 `main`、成功部署的 SHA 与线上 `pages-build-binding.json` 的 `commitSha` 均为 `7afe86dcb4116d011bf658a6f3e6fee2760e51b5`，`protectedBranch=main`。索引实际字节的 SHA-256 与绑定 `37dbd067b63cd830675164306d4274ab61b570a3deb2d34fb1312d8259a2d74f` 相同。索引有 2 个条目，三个下载均为 HTTP `200`，大小分别为 753、1104、1261 字节，SHA-256 与各自的索引记录一致。抽查后再次读取绑定，SHA 仍为本次合并 SHA。[Pages 运行](https://github.com/Wynphor/BookSource-Studio/actions/runs/48513882325/job/149038789009) · [成功部署记录](https://api.github.com/repos/Wynphor/BookSource-Studio/deployments/8436379724/statuses) · [线上绑定](https://wynphor.github.io/BookSource-Studio/pages-build-binding.json) · [社区索引](https://wynphor.github.io/BookSource-Studio/community/index.json)
- **线上防回退**。沿用纯文档分支 dispatch 的 `skipped` 运行和历史构建重试的 `STALE_COMMIT_BLOCKED` 日志。历史重试对应失败的环境记录 `8435663641`，上传及部署步骤跳过，当时线上仍为 `2862539`。本次发布复查确认线上绑定已前进至 `7afe86d`，与最新成功部署一致。[非 main 运行](https://github.com/Wynphor/BookSource-Studio/actions/runs/48507922064/job/149018454870) · [旧运行第 2 次](https://github.com/Wynphor/BookSource-Studio/actions/runs/45970481285/attempts/2)

#### 既有线上浏览与配对证据

- **可核对真实链接**：
  - 仓库主页：https://github.com/Wynphor/BookSource-Studio
  - Actions 工作流运行记录（基线提交 `2862539` 与 `8c6370e`）：
    - https://github.com/Wynphor/BookSource-Studio/actions/runs/45971184012 （`Deploy Static Pages & Community Catalog`，`head_sha=286253925f71797e626f06933bb4feb1885fb996`，`success`）
    - https://github.com/Wynphor/BookSource-Studio/actions/runs/45970481285 （`Deploy Static Pages & Community Catalog`，`head_sha=8c6370eaea15f4fdd3ad1cfb8c2a40f3e4d5eceb`，`success`）
  - 已激活工作流定义：`Community PR Validate`（[community-pr-validate.yml](../.github/workflows/community-pr-validate.yml)）与 `Deploy Static Pages & Community Catalog`（[pages-deploy.yml](../.github/workflows/pages-deploy.yml)）
  - 线上 Pages 入口与绑定位点：
    - 线上主页：https://wynphor.github.io/BookSource-Studio/ （HTTP `200`）
    - 线上社区目录：https://wynphor.github.io/BookSource-Studio/#/community
    - 线上配对诊断：https://wynphor.github.io/BookSource-Studio/#/diagnostics
    - 线上构建绑定清单：https://wynphor.github.io/BookSource-Studio/pages-build-binding.json （HTTP `200`，`commitSha=286253925f71797e626f06933bb4feb1885fb996`、`protectedBranch=main`、`stateSha256=5689015a7ae744f5e250947f9b9cea82d7b3717163555d96b4441743c54de7b6`、`catalogSha256=4783a74fe91344658ffb6d7e67788ea7a80d129b587585533bbb31e3ee93066a`、`indexSha256=fac0971616ccc10f76981b65af6157c101a6f93fd49d9697f39fd0a294ef6532`、`fileCount=13`）
    - 线上社区索引：https://wynphor.github.io/BookSource-Studio/community/index.json （HTTP `200`，`9804` 字节）
- **线上真实 Pages 配对本地引擎实测（Chrome `158.0.8127.108` & Edge `158.0.4370.61`，通过）**：
  - 直接访问 `https://wynphor.github.io/BookSource-Studio/#/community`（无本地引擎）：两浏览器均成功渲染静态目录，条目数 `2`，错误计数 `0`。
  - 访问 `https://wynphor.github.io/BookSource-Studio/#/diagnostics` 并连接放行 `https://wynphor.github.io` 的临时本地引擎：
    1. **默认浏览器策略（未授予本地网络访问权限）**：Chrome 与 Edge 均原生拦截并输出 `Permission was denied for this request to access the 'loopback' address space.`；页面准确显示 `跨源连接受限或失败`、`错误码：NETWORK_OR_PERMISSION_BLOCKED`、`Failed to fetch` 与降级链接 `http://127.0.0.1:<port>/#/workbench`。
    2. **授予 `local-network-access` 权限**：Chrome 与 Edge 均真实完成配对并展示 `已获取能力：paired-cross-origin · ...`（含第 1–5 项能力列表）；再次点击重放同一一次性配对码被服务端 401 拒绝并显示 `错误码：PAIRING_CODE_REPLAYED`。
    3. **权限被拒后降级打开本地同源工作台**：模拟拒绝（`net::ERR_ACCESS_DENIED`）后点击 `same-origin-fallback-link`，Chrome 与 Edge 均成功跳转至 `http://127.0.0.1:<port>/#/workbench` 并渲染 `projects-panel`。
    4. **引擎未放行该 Pages 来源**：CORS 拦截（`No 'Access-Control-Allow-Origin' header`），页面显示 `NETWORK_OR_PERMISSION_BLOCKED` 与同源工作台降级链接。

### 4.2 托管云端与私有对象存储（待验证）

- 本机环境无已获授权的托管云端服务地址、托管 PostgreSQL 数据库、真实云厂商私有 S3 存储桶与访问凭据（`Env:BSS_*` 为空，工作区无 `.env*`），该项标为 **待验证**。
- 隔离 PostgreSQL `16.16` + 回环 SigV4 S3 测试服务下的「登录 → 导入分章项目包 → Worker 两页整章回放 → 导出下载 → 跨账号 `403` 拒绝 → 匿名直连 S3 `403` → API 与 Worker 分离目录共用同一 S3 后端」已在第一阶段 `test_cloud_07` 与 `test_roadmap5_cloud_*` 中作为受控验证证据通过。

### 4.3 阅读器实测与适配器能力矩阵导出核验

- **真机 / 扩展实测（待验证）**：
  - 本机无 `adb` 与连接 Android 设备（缺 Android Legado `3.26101819`），`code --list-extensions --show-versions` 显示 VS Code `1.149.0` 未安装 `xiaoyangxea.code-novel-reader` (`0.7.4`)。
- **RC 适配器能力矩阵导出样本校验（受控契约通过）**：
  - **`legado-3@3.26101819`**：
    - 基础四段 CSS 与金样逐字节一致（`sha256=f6f7aa314b96d016d8682f8bb510a4b6f1ace380aa063e45cd25df0f7827ae1f`）
    - 正文分页导出 `ruleContent.nextContentUrl = "@css:a.next-page@href"`（警告 `ADAPTER_MAX_PAGES_NOT_ENFORCED`）
    - 发现导出 `enabledExplore = true`、`exploreUrl = "All Ebooks::https://fixture.example.test/ebooks"`、`ruleExplore` 完整
    - 跨源 GET + GBK 导出 `searchUrl = "https://search.example.test/search?q={{key}},{\"charset\":\"gbk\"}"`（警告 `ADAPTER_RESPONSE_CHARSET_AUTO_DETECTED`）
    - 高级规则导出 `@Json:$.books[*]`、`@Json:$.name##(?i)^《(.+)》$##$1###`、`@XPath://h1[@class='title']/allText()`
    - 不支持能力阻断：POST 表单搜索报 `ADAPTER_LEGADO_POST_FORM_UNSUPPORTED`，Python 专有正则标志 `(?a:...)` 报 `ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX`
  - **`code-novel-reader@0.7.4`**：
    - 基础同页 CSS 与金样逐字节一致（`sha256=51e44954b3077546e30b8d1c51da22216a08a9c77345c7b206f2f4a1f8d19732`）
    - 跨源 GET 导出 `domains = ["fixture.example.test", "search.example.test"]`（警告 `ADAPTER_CNR_DOMAIN_SCOPE_WIDENED`）
    - 跨源 POST + UTF-8 与 POST + GBK 均导出 `search.method = "POST"`、`search.form` 及对应 `charset`（附 `ADAPTER_CNR_DOMAIN_SCOPE_WIDENED`、`ADAPTER_CNR_POST_REDIRECT_UNVERIFIED` 等预期提示）
    - 不支持能力阻断：正文分页报 `ADAPTER_CONTENT_PAGINATION_UNSUPPORTED`、GET+GBK 报 `ADAPTER_CNR_GET_CHARSET_UNSUPPORTED`、XPath 报 `ADAPTER_CNR_XPATH_UNSUPPORTED`

---

## 5. 待验项补验清单（获得对应环境或授权后按序执行）

1. **托管云端与真实私有 S3 补验**：
   - 在托管环境部署同一提交版本的云端 API 与 Worker（配置 HTTPS、`BSS_CLOUD_DATABASE_URL`、`BSS_CLOUD_STORAGE_BACKEND=s3` 及 `BSS_CLOUD_S3_*` 私有桶凭据），使用两个独立测试账号完成「登录 → 导入含两页续页选样项目包 → Worker 两页整章回放 → 导出下载 → 跨账号访问 `403` → 匿名直连 S3 对象 URL `403`」，记录脱敏部署版本、API/Worker 共用存储配置与结果。
2. **Android Legado `3.26101819` & VS Code Code Novel Reader `0.7.4` 实机补验**：
   - 启动本地受控测试站 `.\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421` 并导出上述能力矩阵样例，分别在 Android Legado `3.26101819`（基础、分页、发现、跨源 GET/GBK、`@XPath:`/`@Json:`/`##...##$group###`）与 VS Code `xiaoyangxea.code-novel-reader` `0.7.4`（同页基础、跨源 GET、POST+UTF-8、POST+GBK）导入并逐项实测搜索、详情、目录与正文阅读。
3. **独立验收项补验**：
   - **真实商业 AI API**：在工作台「AI Provider」分别录入真实 OpenAI / Anthropic / Gemini 密钥并运行一次 `rule_candidate` / `rule_review` / `rule_repair` 调用，验证可用性与日志零泄露，完成后清理测试密钥。
   - **真实第三方站点登录**：在受控放行条件下通过持久化 Profile 登录真实目标站并抓取样本、关闭清理后再核验隔离生效。
