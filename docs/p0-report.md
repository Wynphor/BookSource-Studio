# BookSource Studio — P0 架构验证报告（修正版）

## 1. 工作区状态与环境基线

- **Git 状态**：当前工作区 `c:\Users\Lenovo\Desktop\workspaces\Programs\书源生成` **不是 Git 仓库**（`git status` 返回 `fatal: not a git repository`），无既有代码；所有 P0 验证产物直接交付于当前工作区，未执行 `git init` 或任何外部推送。
- **文档与现状差异**：
  1. `docs/architecture.md` 规划的 `community/` 独立目录及投稿校验流留待 P4；P0 在 `apps/web/public/community/index.json` 提供静态示例索引以验证无引擎离线浏览。
  2. 工作区无 `adb`、无 Android 真机，也未部署公开 GitHub Pages URL，故 **Android Legado `3.26101819` 真机实测** 与 **真实 GitHub Pages LNA 授权** 均单独标为 `待验证`。
- **工具链与依赖锁定**：
  - OS：`Microsoft Windows NT 10.0.26300.0`（PowerShell）
  - Python：`3.13.5` · `uv 0.11.7` · 锁文件 `uv.lock`（46 个包）
  - Node.js：`v24.19.0` · `npm 11.17.0` · 锁文件 `apps/web/package-lock.json` 与 `packages/api-contracts/package-lock.json`
  - 实测浏览器：
    - **Chrome**：`158.0.8127.38`（`C:\Program Files\Google\Chrome\Application\chrome.exe`）
    - **Edge**：`158.0.4370.33`（`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`）
    - **Firefox**：`159.0`（Playwright `firefox-1572`）

---

## 2. P0-01 至 P0-09 逐项验证结果

| 编号 | 验证项 | 状态 | 测试分类 | 关键证据与结果摘要 |
| --- | --- | --- | --- | --- |
| **P0-01** | Vue 3/Vite 静态部署与 FastAPI 同源入口 | **通过** | 浏览器实测 + 脚本回归 | `tests/test_p0_01_static_and_same_origin.py`（Chrome `158.0.8127.38`）与 `tests/test_p0_verify_script.py`：根路径 `/`（无引擎）、`/booksource-studio/`（无引擎）与 FastAPI 同源 `/` 正常加载并支持 Hash 路由直达与刷新；验证脚本在中间命令失败时立即中止并传播精确退出码（`42`），且使用 OS 独立临时目录导出契约。 |
| **P0-02** | 本地连接、受控 HTTPS/CORS 配对与权限降级 | 受控 HTTPS/CORS 与模拟权限降级 **通过**；真实 Pages LNA 授权 **待验证** | 浏览器实测 | `tests/test_p0_02_connection_and_pairing.py` + `tests/artifacts/p0_02_browser_matrix.json`：Chrome `158.0.8127.38`、Edge `158.0.4370.33`、Firefox `159.0` 实测通过受控 HTTPS/CORS 单次配对、`401 PAIRING_CODE_REPLAYED`、`401 PAIRING_CODE_EXPIRED`、错误来源拒绝及模拟权限拒绝后跳转同源工作台独立走通。真实 `github.io` 下浏览器 LNA 弹窗标为 `待验证`。 |
| **P0-03** | Playwright 专用持久 Profile 与锁生命周期 | **通过** | 浏览器实测 + 异常注入回归 | `tests/test_p0_03_playwright_profile.py`：Chrome 写入持久 Cookie、LocalStorage、IndexedDB 并在重建管理器后完整读回；并发占用抛 `ProfileLockedError`（`409`）；`clear_profile` 仅清理目标目录；新增回归验证 `async_playwright().start()` 异常、启动期间 `CancelledError` 及 `launch_persistent_context()` 异常后均释放锁且可立即重试。 |
| **P0-04** | HTTP（默认 TLS + IP 固定）与受控动态采集 | **通过**（动态采集限定为受控测试能力） | 模拟连接器 + 浏览器实测 | `tests/test_p0_04_fetch_http_and_dynamic.py` & `tests/test_p0_09_security_boundaries.py`：HTTP 默认启用 `tls_verify=True`（拒绝自签名、接受显式测试 CA）、超时 `504`、尺寸上限 `413`、不可达 `502`、取消 `CancelledError`；Playwright 动态采集默认 `ignore_https_errors=False` 且限定于 `allowed_fetch_hosts` 受控测试白名单，能力声明同步为 `dynamic-fetch-controlled-test-only`。 |
| **P0-05** | `SourceSpec` v1、四段样本及诊断 | **通过** | 模拟/核心单元 + API 回归 | `tests/test_p0_05_sourcespec_and_chain.py`：Schema 与 Pydantic 一致；四段闭环通过；畸形端口（`:99999` / `:abc`）与非法提取链接（`javascript:` / 畸形 IPv6）返回带精确 `fieldPath` 的诊断；`PageSample` 基于实际 HTML 计算并核验传入的 `sha256` 与 `byteSize` 一致性，不匹配在本地与 `/api/v1/rules/preview` 返回 `422` 与精确 `fieldPath`。 |
| **P0-06** | Legado 导出（`3.26101819`）与第二格式调研 | 导出与静态核对 **通过**；Android 真机导入 **待验证** | 静态契约验证（真机待补验） | `tests/test_p0_06_legado_export_and_second_format.py`：上游 `LegadoTeam/legado@330e606c4d57e08adc056ff8ab7a4132c784da9a`（Release `3.26101819`），适配器 `targetVersions` 收敛为已核对版本 `["3.26101819"]`（未核对版本如 `"3.x"` 被拒）；金样 `tests/fixtures/golden/legado-3-sample.json` 与 `adapters/second_format_research.md` 均通过校验。 |
| **P0-07** | SQLite 与 Alembic 迁移 | **通过** | 模拟/本地持久化验证 | `tests/test_p0_07_sqlite_and_migrations.py`：新库及旧样本 `legacy_v0001_sample.db` 升级至 `0002_add_snapshot_integrity` 保留数据；验证乐观锁冲突、唯一约束、事务失败回滚与孤儿快照清理。 |
| **P0-08** | 手动 Provider 契约与 OpenAPI/TS 同步 | **通过** | 模拟验证 | `tests/test_p0_08_manual_ai_provider.py`：受控模拟服务验证任务绑定、`AI_INVALID_JSON`、`AI_INVALID_SCHEMA`、`AI_TIMEOUT`、密钥/日志脱敏及 `openapi.json` / `openapi.d.ts` 同步。 |
| **P0-09** | 本地引擎、Pinned Egress 与规则输入边界 | **通过** | 模拟连接器 + 浏览器实测 | `tests/test_p0_09_security_boundaries.py`：回环绑定、`Host`/`Origin`/Bearer 授权、超限 `413`；受控 `AsyncNetworkBackend` 与 `dns_resolver` 验证实际建连固定到已校验 IP、拦截 DNS 重绑定（`169.254.169.254`）与重绑定重定向（`403`）、拒绝未列白名单的动态采集；Chrome 预览 `xss_payload.html` 与恶意模型回复无脚本执行。 |

---

## 3. 四类连接与阅读器实测分栏记录

### 3.1 受控 HTTPS / CORS 配对（已实测）
- **环境**：本机自签名 `https://localhost:<port>` 托管静态 Vue 构建，FastAPI 引擎监听 `http://127.0.0.1:<port>` 并显式配置 `allowed_cross_origins`。
- **结果**：在 **Chrome `158.0.8127.38`**、**Edge `158.0.4370.33`**、**Firefox `159.0`** 下均实测通过单次配对兑换、令牌重放拒绝（`401 PAIRING_CODE_REPLAYED`）、过期拒绝（`401 PAIRING_CODE_EXPIRED`）及未授权来源拦截。

### 3.2 模拟权限拒绝后的同源降级（已实测）
- **环境**：在 Chrome `158.0.8127.38`、Edge `158.0.4370.33`、Firefox `159.0` 中通过 Playwright 路由拦截 `accessdenied` 模拟浏览器拒绝跨源访问本地回环引擎。
- **结果**：诊断页捕获 `NETWORK_OR_PERMISSION_BLOCKED` 并呈现同源工作台降级链接 `http://127.0.0.1:<port>/#/workbench`；点击进入后同源 `POST /api/v1/system/local-session` 正常建连并获取能力列表。

### 3.3 真实 GitHub Pages LNA 授权 — `待验证`
- **当前限制**：缺少已授权部署的真实 `https://<owner>.github.io/<repo>/` 公开环境，无法触发浏览器针对公开 HTTPS 来源访问 `127.0.0.1` 的真实 Local Network Access (LNA) 原生权限弹窗。
- **受影响功能**：仅影响从公开 GitHub Pages 页面直接跨源连接本机引擎的体验；**不影响默认 FastAPI 同源工作台**。
- **补验步骤**：
  1. 以 `VITE_BASE_PATH=/<repo-name>/` 构建 `apps/web` 并发布至 GitHub Pages；
  2. 运行 `powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1 -AllowedCrossOrigin "https://<owner>.github.io" -PrintPairingCode`；
  3. 在目标浏览器打开 `https://<owner>.github.io/<repo-name>/#/diagnostics` 实测原生 LNA 允许、拒绝及同源降级。

### 3.4 Android Legado `3.26101819` 真机实测 — `待验证`
- **当前限制**：当前环境缺少 Android 设备与 `adb`，无法在真机 Legado `3.26101819` 上执行本地导入与四段抓取阅读。
- **受影响功能**：不阻断 P0 契约冻结与 P1 启动，但仍为 **P1 发布放行门槛**。
- **补验步骤**：
  1. 运行 `.\.venv\Scripts\python.exe scripts\serve_fixture_site.py --host 0.0.0.0 --port 18421` 启动受控四段小说站（或配合 TLS 反向代理）；
  2. 将 `tests/fixtures/golden/legado-3-sample.json`（按需更新实际可达的测试 URL）导入 Android Legado `3.26101819`；
  3. 搜索关键字 `星海`，验证搜索、详情、目录与正文四段可正常读取。

---

## 4. 架构与安全决策摘要（供 P1 沿用）

1. **默认工作台入口**：保留 **FastAPI 同源本地工作台**（`http://127.0.0.1:18420/#/workbench`）作为默认入口；Pages 作为静态社区/文档/引导入口及可选受控跨源诊断入口。
2. **采集出口边界**：
   - `HttpFetcher` 默认启用 TLS 证书校验（`tls_verify=True`），禁用环境变量代理（`trust_env=False`），并在 `PolicyEnforcingNetworkBackend` 中将实际 TCP 连接 IP 固定为策略校验通过的 IP（防 DNS 重绑定），重定向每跳复检。
   - `DynamicBrowserFetcher`（Playwright）默认 `ignore_https_errors=False` 且 `controlled_test_only=True`，通过 `context.route("**/*", ...)` 拦截主文档初始请求与 HTTP(S) 子资源；需注意在 `route.continue_()` 后，Playwright 路由回调**无法可靠拦截服务端返回的 HTTP 3xx 重定向跳转**，且 Playwright 进程内仍可能存在底层非 HTTP/独立 DNS 通道，因此动态采集在生产配置中保持关闭，能力声明显式标记为 `dynamic-fetch-controlled-test-only`。
3. **适配器能力声明**：`Legado3Adapter` 仅声明经核对的 `targetVersions: ["3.26101819"]`。
4. **验证命令与结果**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\run_p0_verify.ps1
   ```
   最近一次全量运行：**`21 passed, 0 failed, 0 skipped`（耗时 `53.94s`，0 警告）**，且 `vue-tsc --noEmit`、Vite 根路径/子路径构建与契约同步全部通过。
