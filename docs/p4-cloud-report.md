# BookSource Studio — P4 云端独立工作流与复审修正验收报告

## 1. 环境核验与阶段结论

- **真实 PostgreSQL 与隔离验收机制**：
  - Docker Desktop `29.4.3` + `postgres:16-alpine` 容器（[docker-compose.yml](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/docker-compose.yml)，监听 `127.0.0.1:54329`）。
  - 实测连接内核版本：`PostgreSQL 16.16 on x86_64-pc-linux-musl, compiled by gcc (Alpine 15.2.0) 15.2.0, 64-bit`。
  - `.venv` 虚拟环境驱动：`psycopg[binary] 3.3.9`（在 [pyproject.toml](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/pyproject.toml) 中声明为可选依赖 `[project.optional-dependencies].cloud`）。
  - **严格临时验收库与模拟运行库双隔离**：[run_p4_cloud_verify.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/run_p4_cloud_verify.ps1) 每次运行仅通过 `postgres` 管理连接为本次 `run_id` 创建 `bss_cloud_verify_<run_id>` 与模拟运行库 `bss_cloud_sim_runtime_<run_id>`（本次实测 `run_id=b6c433cca78d43fc`），隔离负例探针仅向 `bss_cloud_sim_runtime_<run_id>` 写入哨兵行，真实运行库 `bss_cloud` 只参与拒绝判断且零连接/零写入；直接运行 `pytest` 须同时校验 `BSS_CLOUD_TEST_DATABASE_URL`、`BSS_CLOUD_VERIFY_RUN_ID` 及 `_bss_cloud_verify_marker`；清理失败强制返回非零退出码并脱敏连接凭据。
- **阶段结论**：

| 验证对象 | 环境与条件 | 当前结论 | 说明 |
| --- | --- | --- | --- |
| **P4 云端独立工作流（隔离 PostgreSQL 16.16 + 前向迁移 `0002` + 隔离探针 + Worker + 私有存储）** | Windows 本机 `.venv` + 临时库 `bss_cloud_verify_b6c433cca78d43fc` + 模拟运行库 `bss_cloud_sim_runtime_b6c433cca78d43fc` + `run_p4_cloud_verify.ps1` | **通过** | `powershell -ExecutionPolicy Bypass -File .\scripts\run_p4_cloud_verify.ps1` 退出码 `0`；**`6 passed in 53.43s`**（`test_cloud_00`、`01`、`02`、`02b`、`03`、`04`，0 failed，0 skipped）；清理确认 `remainingEphemeralDbs=[]`。 |
| **原有 P0–P4 本地引擎与静态社区全量回归（无 PostgreSQL / 关闭云端）** | 清除所有 `BSS_CLOUD_*` 环境变量、无云端进程，运行 `run_p4_verify.ps1` | **通过** | `powershell -ExecutionPolicy Bypass -Command "Remove-Item Env:BSS_CLOUD_* -ErrorAction SilentlyContinue; .\scripts\run_p4_verify.ps1"` 退出码 `0`；**`62 passed in 301.82s (0:05:01)`**（0 failed，0 skipped）。 |
| **真实托管云端发布与线上域名/对象存储部署** | 需仓库所有者提供实际云端托管环境、TLS 域名与对象存储凭据 | **待验证** | 当前交付通过本机 Docker PostgreSQL 16.16 与本地私有对象存储目录实测；线上托管环境网络、凭据与外部站点访问策略待实装后确认。 |
| **真实 GitHub Pages 发布与线上 PR 工作流** | 工作区无 `.git` 元数据与 GitHub 远端授权 | **待验证** | 同 [docs/p4-report.md](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/docs/p4-report.md)，已在本地裸仓库与稀疏检出完成门禁演练，真实现场需远端推送后验证。 |
| **Android Legado `3.26101819` 实机读取验证** | 本机无 `adb` 与连接 Android 设备 | **待验证** | 云端与本地均已验证通过 `legado-3@3.26101819` 导出并核对 SHA-256（`4d3b8f0eb6a1a8ae...`），真机导入搜索/详情/目录/正文阅读待实机确认。 |
| **VS Code Code Novel Reader `0.7.4` 实机扩展验证** | 本机 VS Code 未安装 `xiaoyangxea.code-novel-reader` | **待验证** | 云端已验证通过 `code-novel-reader@0.7.4` 同页夹具导出并与适配器直接输出字节一致（`51e44954b3077546...`），实机扩展导入阅读待安装确认。 |

---

## 2. 新增与修改文件清单

### 2.1 `apps/cloud-api` 独立云端服务、前向迁移与本地导入工具
- [docker-compose.yml](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/docker-compose.yml)：本地 PostgreSQL 16 (`postgres:16-alpine`) 服务定义（映射 `127.0.0.1:54329`）。
- [safety.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/safety.py)：验收库与模拟运行库隔离守卫及凭据脱敏（`redact_database_url`、`assert_isolated_verification_database`（强制校检 `require_run_id=True` 与前缀匹配）、`verify_test_env_or_raise`、`create_ephemeral_verification_db`、`create_ephemeral_simulated_runtime_db`、`drop_ephemeral_verification_db`、`drop_ephemeral_simulated_runtime_db`、`list_ephemeral_dbs_for_run`）。
- [alembic.ini](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/alembic.ini)、[env.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/migrations/env.py)、[0001_p4_cloud_initial.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/migrations/versions/0001_p4_cloud_initial.py)、[0002_p4_cloud_import_uploads.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/migrations/versions/0002_p4_cloud_import_uploads.py)：
  - `0001_p4_cloud_initial` 已恢复原始 15 张表结构（不含 `cloud_import_uploads`），包含不可变触发器 `trg_cloud_rule_sets_immutable` 与 `trg_cloud_rule_set_provenance_immutable`；
  - 新增前向迁移 `0002_p4_cloud_import_uploads`（`down_revision = "0001_p4_cloud_initial"`），通过 `sa.inspect(bind)` 兼容两类已标记 `0001` 的数据库：缺表旧库新建 `cloud_import_uploads` 及索引/外键/唯一约束；已有表旧库核对必需列与主键结构并在缺失时非破坏性补齐 `ix_cloud_import_uploads_owner`、外键及 `storage_key` 唯一约束，同时完整保留既有上传与业务数据。
- [config.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/config.py)、[auth.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/auth.py)、[storage.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/storage.py)、[models.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/models.py)、[session.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/session.py)：认证、按 `owners/<owner_id>/projects/<project_id>/{snapshots,exports,uploads}/` 隔离的私有对象存储与 PostgreSQL 会话管理。
- [sqlite_exporter.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/sqlite_exporter.py) & [export_sqlite_to_package.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/export_sqlite_to_package.py)：**仅在用户本地运行的只读 SQLite 导出工具**（`?mode=ro` + `PRAGMA query_only = ON` + 单一致性读事务 `BEGIN DEFERRED`），兼容 `0001_initial_p0` 与 `0006` 活跃 WAL 库，在本地校验样本字节大小与 SHA-256 后输出 `ProjectPackageV1`。
- [schemas.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/schemas.py)、[sync_package.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/sync_package.py)、[importer.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/importer.py)、[service.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/service.py)、[main.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/main.py)：
  - 服务端已移除本地 SQLite 路径接口（`/api/v1/import/sqlite/preview` 与 `/confirm` 返回 `404`）；
  - 云端仅接收 `ProjectPackageV1` 或经所有权校验的 `POST /api/v1/import/uploads`（`201 Created`）上传对象 ID，并通过 HMAC `previewToken` 绑定所有者、来源方式与实际内容摘要（防篡改 `PREVIEW_MISMATCH` / 跨账号 `PREVIEW_OWNER_MISMATCH`）。
- [worker.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/worker.py)：严格区分 `WorkerLeaseLostError` 与 `WorkerUserCancelledError`；进度心跳、失败、取消与终态提交均带 `WHERE worker_id = :wid AND attempt_count = :att AND lease_expires_at >= now` 条件；失去租约直接以 `LEASE_LOST` 退出且绝不写取消或业务结果。

### 2.2 脚本、测试与证据文件
- [start_cloud_api.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/start_cloud_api.ps1)、[start_cloud_worker.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/start_cloud_worker.ps1)、[run_p4_cloud_verify.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/run_p4_cloud_verify.ps1)。
- 测试及产物：
  - [conftest.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/conftest.py)
  - [test_cloud_00_db_isolation_guard.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/test_cloud_00_db_isolation_guard.py) → [p4_cloud_db_isolation_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_db_isolation_report.json) & [p4_cloud_cleanup_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_cleanup_report.json)
  - [test_cloud_01_auth_and_isolation.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/test_cloud_01_auth_and_isolation.py) → [p4_cloud_isolation_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_isolation_report.json)
  - [test_cloud_02_pg_migrations_and_sqlite_import.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/test_cloud_02_pg_migrations_and_sqlite_import.py) → [p4_cloud_migration_import_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_migration_import_report.json) & [p4_cloud_upgrade_0002_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_upgrade_0002_report.json)
  - [test_cloud_03_private_storage_and_sync_boundary.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/test_cloud_03_private_storage_and_sync_boundary.py) → [p4_cloud_storage_boundary_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_storage_boundary_report.json)
  - [test_cloud_04_worker_e2e_novel_chain_and_export.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/test_cloud_04_worker_e2e_novel_chain_and_export.py) → [p4_cloud_worker_e2e_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_worker_e2e_report.json)

---

## 3. Windows 可复现启动与验证命令

```powershell
# 1. 创建隔离临时库与模拟运行探针库、运行全部 6 项云端测试并校验彻底清理（实测：6 passed in 53.43s）
powershell -ExecutionPolicy Bypass -File .\scripts\run_p4_cloud_verify.ps1

# 2. 用户本机只读导出 SQLite 项目包为 ProjectPackageV1 JSON（供上传/预览导入）
.\.venv\Scripts\python.exe scripts\export_sqlite_to_package.py --sqlite-path tests\fixtures\db\legacy_v0001_sample.db --output legacy-package.json --json

# 3. 单独启动云端 FastAPI 与独立 Worker（指向运行库，与验收临时库隔离）
powershell -ExecutionPolicy Bypass -File .\scripts\start_cloud_api.ps1
powershell -ExecutionPolicy Bypass -File .\scripts\start_cloud_worker.ps1

# 4. 无 PostgreSQL 条件下独立验证原有 P0–P4 本地/社区全量测试（实测：62 passed in 301.82s）
powershell -ExecutionPolicy Bypass -Command "Remove-Item Env:BSS_CLOUD_* -ErrorAction SilentlyContinue; .\scripts\run_p4_verify.ps1"
```

---

## 4. 验收修正 assertions 与实际测试证据

### 4.1 隔离验收探针与清理保障（`test_cloud_00` & `run_p4_cloud_verify.ps1`）
证据文件：[p4_cloud_db_isolation_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_db_isolation_report.json)、[p4_cloud_cleanup_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_cleanup_report.json)
- **真实运行库零写入与误传业务 URL 事前拒绝**：
  - 真实运行库 `bss_cloud` 仅用于事前名称与 `forbidden_urls` 拒绝判断（`realRuntimeProbeNeverWritten=true`），直接运行 `pytest` 传入真实运行库 URL 或不可达业务库 URL `prod_business_db` 均在任何建连/写入 SQL 前以退出码 **`4`** 中止，且密码完全脱敏；
- **独立模拟运行库（`bss_cloud_sim_runtime_b6c433cca78d43fc`）标记完好**：
  - 探针向本次单独创建的模拟运行库写入 `_bss_sim_runtime_sentinel` 标记行后，直接以该库执行 `pytest` 在 `pytest_sessionstart` 以退出码 **`4`** 拒绝（`simulatedRuntimeRejectedExitCode=4`），标记行完整保留（`simulatedRuntimeMarkerPreserved=true`）；
- **直接运行 `pytest` 强制校验 `run_id` 与清理核验**：
  - 缺失 `BSS_CLOUD_VERIFY_RUN_ID`、错配 `BSS_CLOUD_VERIFY_RUN_ID` 或未设置 `BSS_CLOUD_TEST_DATABASE_URL` 全部返回退出码 **`4`**；
  - 拒绝清理非临时库或错误 `run_id` 目标，失败错误强制隐藏密码（`cleanupFailureRedactsCredentials=true`）；
  - [run_p4_cloud_verify.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/run_p4_cloud_verify.ps1) `finally` 清理并复查 `list_ephemeral_dbs_for_run`，任意清理失败返回非零退出码；本次实测 `cleanupSucceeded=true`、`remainingEphemeralDbs=[]`。

### 4.2 两账户隔离与离线独立性（`test_cloud_01`）
证据文件：[p4_cloud_isolation_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_isolation_report.json)
- `alice_cloud` (`773362bd-7acc-43ac-b1b4-611559f53870`) 与 `bob_cloud` (`07712c44-4281-4313-aaff-1d2a535bc1db`) 各自完成全流程；跨账户请求 11 类接口全部返回 HTTP **`403`**（`code: "FORBIDDEN"`）；注销吊销令牌后返回 `401 SESSION_REVOKED`；关闭云端后 `local-engine` 与静态 `community/` 仍独立通过。

### 4.3 本地只读 SQLite 导出、WAL 变化、样本校验与上传绑定（`test_cloud_02` & `test_cloud_03`）
证据文件：[p4_cloud_migration_import_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_migration_import_report.json)、[p4_cloud_storage_boundary_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_storage_boundary_report.json)
- **服务端收口与约束**：`POST /api/v1/import/sqlite/preview` 与 `/confirm` 返回 `[404, 404]`；PostgreSQL `upgrade head → downgrade base → upgrade head` 覆写 16 张表，触发器 `trg_cloud_rule_sets_immutable`、`trg_cloud_rule_set_provenance_immutable`、唯一/外键/RESTRICT 约束均实测生效。
- **未授权源拒绝**：跨账户使用 `uploadId` 返回 `403 FORBIDDEN`，跨账户使用 `previewToken` 返回 `403 PREVIEW_OWNER_MISMATCH`。
- **旧库与活跃 WAL / 样本一致性**：
  - 本地 CLI 导出旧夹具 `legacy_v0001_sample.db`（原文件 SHA-256 不变），上传并确认写入目标 ID `25515deb-b5db-43d3-a1b0-f398ff82be3e`；
  - 导出含 v1–v3、回滚溯源与 4 快照的 `0006` 库上传预览 P1 后，在源库未 checkpoint 的活跃 WAL 中追加 `v4` 并篡改磁盘样本：篡改样本导出直接被 `SNAPSHOT_SIZE_MISMATCH` 拦下；恢复样本重新导出 WAL 版 `P4` 后，使用 P1 凭据确认被 `409 PREVIEW_MISMATCH` 拒绝，而使用 P1 原始上传确认严格落库预期版本 `[3, 2, 1]`；
  - 预览确认 P4 时注入事务前失败 → PostgreSQL 回滚且私有存储无残留 `.html`（`p4RollbackCleanedStorage=true`），重试后成功写入 4 个版本，再次重复确认被 `409 DUPLICATE_IMPORT` 拒绝。
- **私有存储与同步边界**：默认同步包 `samplesIncluded=false`（0 样本），显式选择样本写入隔离目录，注入 `cookies`/`browserProfiles`/`apiKey`/`aiRequestHistory` 均被 `FORBIDDEN_SYNC_FIELD` 拒绝。

### 4.3b 前向迁移 `0001 -> 0002` 与多形态旧库原地升级回归（`test_cloud_02b`）
证据文件：[p4_cloud_upgrade_0002_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_upgrade_0002_report.json)
- **空库与幂等重复升级**：从 `base` 升级至 `0001_p4_cloud_initial`（确认不含 `cloud_import_uploads`）→ 两次重复执行 `upgrade head` 至 `0002_p4_cloud_import_uploads` 均成功。
- **形态 A（上轮 `0001` 缺表旧库原地升级）**：预先在 `0001` 库写入账户 `var_a_user`、项目 `f44df15a-8fd5-45b3-badf-018911fad421` 与规则版本 `fd407ca9-4103-4bd0-8d75-c3d0d7d80d84` 后两次执行 `upgrade head` → 新建 `cloud_import_uploads` 及索引/约束，原账户/项目/版本完整保留，升级后通过 `POST /api/v1/import/uploads -> preview -> confirm` 成功落库 `73b299b6-df03-4cbd-b38f-e424f4a89b00`。
- **形态 B（含部分表 `cloud_import_uploads` 的 `0001` 库原地对账升级）**：预先建立无索引/无外键/无唯一约束的 `cloud_import_uploads` 并写入上传记录 `existing-upload-before-0002` 与业务项目 `3f642cf5-8258-4263-ae78-79afd58e58ee` 后两次执行 `upgrade head` → 自动补齐 `ix_cloud_import_uploads_owner`、外键和唯一约束，既有上传记录与项目完整保留，升级后正常完成上传与导入（`77a796e9-ac80-48a8-9093-e082e8d7f7a0`）。
- **形态 B1（已带完整 `cloud_import_uploads` 结构的 `0001` 标记库原地升级）**：预先建立含完整 FK/UNIQUE/`ix_cloud_import_uploads_owner` 的表结构与已有记录 `existing-upload-presplit-0001` 及业务项目 `e07c933a-eb6b-4ec5-8d51-ae3244b604cb` 后两次执行 `upgrade head` → 零冲突通过，原记录完好保留，升级后正常完成上传与导入（`01838137-81a7-469e-a6cf-f3521669e938`）。

### 4.4 Worker 租约交接、四段小说联测与双格式导出（`test_cloud_04`）
证据文件：[p4_cloud_worker_e2e_report.json](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/artifacts/p4_cloud_worker_e2e_report.json)
- **租约交接竞态回归（`leaseHandoverRace`）**：Worker A 认领 `8a21a676-56be-408a-8c66-b2fa4013a141` 并暂停 → 租约到期后 Worker B 回收并认领执行（`attemptCount=2`）→ Worker A 在 Worker B 运行期间恢复写库返回 **`LEASE_LOST`** 且不写取消或测试结果，随后 Worker B 提交成功（`finalStatus=SUCCEEDED`、`finalWorkerId=worker-handover-b`、`testRunCount=1`、`cancelledEventPresent=false`）。
- **四段小说联测、并发/恢复/取消与导出**：`轨道回声` / `第一章 静止轨道` / `规律的短脉冲` 全链路通过；真取消零写入（`testRunRowsCreated=0`）、崩溃恢复、同幂等键重投、双 Worker 并发 6 任务无重领及 `legado-3@3.26101819`（`4d3b8f0eb6a1a8ae...`）和 `code-novel-reader@0.7.4`（`51e44954b3077546...`）双导出逐字节匹配均实测通过。

---

## 5. 待验证项目与 P5 规划分工

- **待验证项目**（见第 1 节汇总表）：真实托管云端部署、真实 GitHub Pages 与线上 PR 工作流、Android Legado `3.26101819` 实机读取、VS Code Code Novel Reader `0.7.4` 实机读取。
- **P5 保留**：漫画图片与听书音频内容扩展另行安排。
