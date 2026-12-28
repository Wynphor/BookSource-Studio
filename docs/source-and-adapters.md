# 书源模型与阅读器适配器

## 统一书源模型

`SourceSpec` 是 P0 拟冻结的中间格式。规则、测试、AI 结果和导出对同一份运行时 schema 校验。未完成的草稿可以保存，须通过完整 schema 才能成为可测试和可导出的规则版本。上游格式仅在各自适配器内出现。

| 字段 | v1 语义 |
| --- | --- |
| `schemaVersion`, `id`, `kind` | 分别为 `1`、Studio UUID 和 `novel`。新内容类型通过版本和能力声明增加。 |
| `name`, `baseUrl` | 显示名和绝对 HTTPS 基准 URL。默认全阶段同源；若显式声明 `search.allowedOrigin`，仅搜索阶段放行该精确跨源地址。 |
| `responseCharset` | 可选站点级 HTML 响应解码编码（`"utf-8" \| "gbk"`，省略默认 `"utf-8"`），作用于 `search`/`detail`/`toc`/`content`/`explore`。 |
| `search` | `method`（`"GET" \| "POST"`，默认 `"GET"`）、`charset`（请求编码 `"utf-8" \| "gbk"`，默认 `"utf-8"`）、可选 `responseCharset`（搜索页响应解码覆写）、可选 `allowedOrigin`（显式精确 `https://<host>[:<port>]` 跨源搜索来源）、`urlTemplate`、`formFields`（POST `application/x-www-form-urlencoded` 有序 `{name, value}` 列表，GET 禁止填写）、列表选择器、相对列表项提取的 `title` 和 `bookUrl`，可选 `author`。GET 要求 `{keyword}` 仅出现在查询参数值中一次；POST 要求 `urlTemplate` 不含 `{keyword}` 且 `formFields[*].value` 合计含且仅含一个 `{keyword}`，运行时按 `search.charset` 编码一次。 |
| `detail` | `title`，可选 `author`、`description`、`coverUrl`、`tocUrl`。省略目录链接时使用详情页 URL。 |
| `toc` | 列表选择器及每项的 `title`、`chapterUrl`，保留页面顺序。 |
| `content` | 正文文本规则。章节标题可取目录项。 |
| `explore` | 可选「发现」入口：`categories`（同源分类标题与 `https://` 列表 URL，禁止 `::` / `&&` / 换行与片段）、`listSelector`、`title`、`bookUrl` 及可选 `author`/`coverUrl`。省略时保持原有四段契约与导出输出完全不变。 |

v1 默认基线仍为同源、`GET`、`UTF-8`、静态 HTML 与有限 CSS 子集（`css_v1`）；路线图第 4 项第 1 批在保持 `schemaVersion: 1` 及全部既有金样字节向后兼容的前提下，开放了显式跨源搜索（`search.allowedOrigin`）、POST 表单搜索（`application/x-www-form-urlencoded`、`search.formFields`）与 GBK 请求/响应编码（`search.charset` 与 `search.responseCharset` / `responseCharset` 分离配置）。未声明的新字段默认省略（`None`），历史项目、既有规范摘要与黄金导出 JSON 保持完全一致。规则包含选择器、`text` 或 `attr` 提取方式，以及列表项相对范围。`scope: "self"` 表示当前列表项。标量取首个匹配并报告歧义，URL 按实际页面地址解析，校验协议、来源和凭据（搜索阶段允许 `{baseOrigin, allowedOrigin}`，搜索结果 `bookUrl` 及 `detail`/`toc`/`content`/`explore` 仍严格校验 `baseOrigin`）。XPath、JSONPath、正则及动态页面的阅读器执行能力根据适配器实测逐项扩展。Playwright 可以生成动态 DOM 样本，导出端是否能访问相同 DOM 由目标阅读器另行验证。

## 执行契约

| 操作 | 输入输出 |
| --- | --- |
| `validate_source(input)` | 规范化模型或带字段路径的诊断。区分结构错误、语义错误和目标不兼容。 |
| `suggest_rules(stage, sample)` / `suggest_full_spec(...)` | 基于真实规则执行器（`validate_source` + `test_stage`）评分候选，过滤全站导航/社交/推荐/顶部最新章节混入并保留合法目录 `<nav>`；输出每阶段预览（`firstHit`、`missingFields`、`diagnostics`、`noiseSignals`、`needsManualReview`、`manualReviewReason`、`selectedSelector`）。 |
| `test_stage(source_version, stage, sample)` | 返回匹配数、缺失字段、提取摘要、错误和样本摘要（支持 `search`/`detail`/`toc`/`content`/`explore`）。 |
| `test_chain(source_version, inputs, assertions)` | `full_chain` 模式：把搜索命中、详情、目录和正文按 URL 串联，对样本中的标题、URL、首章及正文片段断言。 |
| `test_book_chain_by_stage(source_version, inputs, book_url, assertions)` | `book_url` 三段模式：从同源 `bookUrl` 直接执行 `detail -> toc -> content` 联测，返回 `chainMode="book_url"`、`verifiedStages=["detail","toc","content"]` 与显式 `unverifiedStages=["search"]`（`stageStatuses["search"]="UNVERIFIED"`）。 |
| `test_explore_list` / `test_explore_chain` | 独立验证 `explore` 列表及 `explore -> detail -> toc -> content` 链路；`searchStatus` 始终保持 `UNVERIFIED`。指定 `ruleSetId` 时严格锁定正式版本规则及已绑定的详情/目录/正文与有序续页快照（仅允许传入分类页 `exploreSample`，冲突覆盖返回 `422 IMMUTABLE_VERSION_OVERRIDE` 或 `RULE_VERSION_PROJECT_MISMATCH`）；草稿与临时规则仍支持内联调试样本。 |

### 旧数据与契约向后兼容（路线图第 2 项）

- `SourceSpec.schemaVersion` 保持 `1`，`SourceSpec.explore` 默认为 `None`（序列化省略）；未启用 `explore` 的既有正式版本与黄金夹具导出字节保持不变。
- `Local Engine` 通过 Alembic 迁移 `0009_book_url_chain_mode`（`test_run_entries` 表记录 `chain_mode`、`entry_book_url` 与 `unverified_stages_json`）及 `0010_website_entry_book_url`（`websites.entry_book_url` 持久化建项书籍入口 URL，并在 `ProjectSummary.entryBookUrl` 返回），不修改历史只读 `test_runs`；历史无 `test_run_entries` 行的记录按 `full_chain` 解析，`0001` 旧库无损迁移至 `0010`（旧项目 `entryBookUrl` 为 `None`）。
- AI 审查/修复支持 `book_url` 三段模式：按 `detail`/`toc`/`content`（含续页）三段计算指纹、复测并保留草稿已有 `search` 快照（应用时不丢失 `search`），不因存在或缺少无关联 `search` 快照产生误判。
- 仅通过 `book_url` 三段验收的项目状态记为 `PARTIAL_PASSED`；`full_chain` 四段联测、历史版本回放、阅读器完整导出及社区投稿门禁（`submit` 仍严格要求 `chainMode == "full_chain"` 四段全通）均维持原有门槛。
- `RuleCandidateResponse.stagePreviews` 默认空字典并按既有 `previewJson` 安全反序列化，旧库既有候选记录无需迁移即可读取。

`PageSample` 记录 `pageUrl`、`inputKind`、`sha256`、尺寸与捕获时间。HTML 通过受控文件或会话内存提供。样本测试结果可重复，实时取样测试会受环境影响，阅读器实测单独记录目标版本、环境、四段结果及证据。规则修订或样本摘要变化时，旧结果仍可追溯，新状态显示待验证。

## 阅读器导出契约

适配器注册信息包含 `id`、`adapterVersion`、受支持的 `targetVersions`，以及内容类型、选择器、请求和字段能力。`check(source, target_version)` 返回按字段定位的诊断。`export(source, target_version)` 经校验后返回 `filename`、`mime_type`、文件内容和警告。影响阅读流程的语义丢失阻断导出。可选展示字段遗漏需显式提示。相同输入和目标版本产出一致 JSON，除非上游规范要求显式传入可变字段。

首个目标是 Android Legado 3。P0 固定上游提交或版本，核对 `ruleSearch`、`ruleBookInfo`、`ruleToc`、`ruleContent`、书源身份键、CSS 列表与字段语法、搜索词编码、相对链接和 JSON 导入文件形状，并制作金样。P1 在实际 Android 应用中导入、搜索并读取受控示例，记录版本和实测结果。静态测试与实测需各自有证据。 [Legado 书源模型](https://github.com/LegadoTeam/legado/blob/master/app/src/main/java/io/legado/app/data/entities/BookSource.kt) · [Legado CSS 解析实现](https://github.com/LegadoTeam/legado/blob/master/app/src/main/java/io/legado/app/model/analyzeRule/AnalyzeByJSoup.kt) · [导入指引](https://gedoor.github.io/docs/get-started-quickly/add-sources)

针对固定版本 `LegadoTeam/legado@330e606c4d57e08adc056ff8ab7a4132c784da9a`（release `3.26101819`）的正文分页静态源码核对结论（真机实测仍为待验证）：
- `BookContent.kt` 启用 `ruleContent.nextContentUrl`（通过 `getStringList` 解析）时，仅支持单命中或同 URL 去重结果；多分支或多链接命中会切换并发抓页并跳过边界停止保护（由 `ADAPTER_LEGADO_NEXT_CONTENT_MULTI_SELECTOR` 与 `ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH` 阻断）。
- `BookContent.kt` 仅将发起请求前的 `nextUrl` 与 `mNextChapterUrl`（即目录中**紧邻下一章** URL）做比对，因此存在两类边界差异：（1）HTTP 重定向后的最终 `res.url` 不会再次与 `mNextChapterUrl` 比对；（2）跳过紧邻第二章而直接命中目录后续章节（如第 1 章续页直接指向第 3 章）也不会被 `mNextChapterUrl` 拦住。Studio 本地回放通过 `extract_toc_stop_urls` 可在任意非本章节处停止防串章；而在适配器检查、导出与投稿阶段，对固定版本 Legado 无法复现的两类边界分别返回 `ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED` 与 `ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED`（`fieldPath="content.pagination.nextPageUrl"`），同时保留普通章内重定向与直接命中紧邻下一章 URL 的规则放行。
- `SourceSpec.content.pagination.maxPages` 仅作用于 Studio 采集/联测上限，Legado 运行时不强制执行该上限（导出附带 `ADAPTER_MAX_PAGES_NOT_ENFORCED` 警告）。
- **社区公开投稿边界（可本地验证，暂不支持线上发布）**：`community/submissions/<id>/r<rev>/` 仅包含脱敏 `manifest.json` 与 `source.json`，其中 `testEvidence.paginationEvidence` 不保留任何采样请求 URL（`requestedUrl`）或最终 URL（`pageUrl`），仅保留页序（`pageIndex`）、摘要（`sha256`）、尺寸（`byteSize`）、状态（`status`）、停止类别（`stopReason`）与布尔标记 `redirected`。单页投稿可正常通过 GitHub PR 门禁（`scripts/pr_validate_gate.py`）与 GitHub Pages 构建；分页投稿属于**可本地验证，暂不支持线上发布**，需配合包外 `--verification-samples` 在本机离线校验，默认线上门禁会拒绝缺少外部 HTML 复核证据的分页投稿（`PAGINATION_REPLAY_EVIDENCE_REQUIRED`）。

P0 调研第二格式并留一份同源规则的字段映射表，P2 才承诺支持。候选为 VS Code 的代码小说扩展，其文档公开 JSON 字段和导入入口。调研须验证详情与目录是否能分离、属性提取方式、根域和 URL 解析。若必要语义无法表达，记录缺失能力并选择另一目标，或仅支持经实测的公共子集。两个不同导出协议均通过实机验收前，发布说明标出已经支持的具体格式。 [代码小说书源规范](https://github.com/xiaoyangxea/code-novel-reader#书源管理)

针对固定版本 `xiaoyangxea/code-novel-reader@7d8215c`（`0.7.4`），其不支持章内 `content.pagination` 续页合并，包含 `content.pagination` 的规则以 `ADAPTER_CONTENT_PAGINATION_UNSUPPORTED`（`fieldPath="content.pagination"`）显式阻断导出与投稿。

### 跨源搜索、POST 表单搜索与 GBK 编码能力对比矩阵（路线图第 4 项第 1 批，含复审 4 项加固）

下表严格区分**上游固定提交静态源码核对**、**适配器导出与诊断门控**、**受控本地/云端夹具自动化回归**与**真实阅读器实机/插件验收**四类状态：

| 能力项 | 目标阅读器 | 上游固定提交静态源码核对结论 | 适配器导出形态与诊断门控（`code` / `fieldPath`） | 受控夹具自动化回归 | 真实阅读器实机/插件验收 |
| --- | --- | --- | --- | --- | --- |
| **跨源搜索** (`search.allowedOrigin`) | Legado `3.26101819` (`330e606c`) | **原生支持（GET 路径）**。`WebBook.kt:68-76,107` 与 `AnalyzeUrl.kt:253-256` 直接请求绝对跨源 `searchUrl`；搜索结果相对链接按实际最终响应 URL (`res.url`) 解析（`BookList.kt:56-57,281`、`AnalyzeRule.kt:378`）；全四段无同源拦截。 | 直接导出绝对跨源 `searchUrl`（GET+UTF-8 保持无 `,{...}` 尾缀）。含保留语法令牌（`,{` / `{{` / `}}` / `@js:` / `<js>`）阻断：`ADAPTER_LEGADO_URL_SYNTAX_CONFLICT` (`search.urlTemplate`)。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（缺少 Android 设备与 `adb`） |
| **跨源搜索** (`search.allowedOrigin`) | Code Novel Reader `0.7.4` (`7d8215c7`) | **需写入 `domains[]`**。`src/source-rules.ts:135-137` 校验 `sourceAllowsUrl(source, search.url)`；`src/source-policy.ts:3-12` 按 `domains[]` 主机名（含子域，不限端口与 `http`/`https`）全局约束搜索、目录与正文；相对链接按实际最终 URL (`effectiveUrl`) 解析（`src/source-rules.ts:158,231-233`）；**POST 307/308 跨域重定向会被拒绝**（`src/net.ts:350`）。 | 当搜索主机名与 `baseUrl` 不同时导出 `domains: [baseHost, searchHost]` 并按 `src/source-rules.ts:50-52` 重新派生 `id`。非法/IP 主机名阻断：`ADAPTER_UNSUPPORTED_DOMAIN` (`search.allowedOrigin`)；跨源放宽域作用域附带非阻断警告：`ADAPTER_CNR_DOMAIN_SCOPE_WIDENED` (`search.allowedOrigin`)。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（本机未安装 VS Code 扩展 `0.7.4`） |
| **GET + UTF-8 / GBK 请求编码** (`method="GET"`, `charset="utf-8"\|"gbk"`) | Legado `3.26101819` (`330e606c`) | **支持（附运行期查询分隔符边界）**。`AnalyzeUrl.kt:281,310-314,330-345,819-820` 在替换 `{{key}}` 后对整段查询串执行 `queryEncoder.encode(params, charset)`（中文按 UTF-8/GBK 百分号编码，空格编为 `%20`，`"`/`'` 编为 `%22`/`%27`，且 `{{key}}` 位于 `,{"charset":"gbk"}` 之前不破坏 JSON）；但因 `queryEncoder` 与 `notNeedEncodingQuery` 保留 `&`/`=`/`%`/`+`/`\` 未编码且 `paramPattern` 匹配 `,{`，运行期关键词含字面 `&`/`=`/`%`/`+`/`\`/`,{` 时不做按参数隔离转义。 | GET+UTF-8 导出纯 `<url>`（既有金样逐字节不变）；GET+GBK 导出 `<url>,{"charset":"gbk"}`（`{{key}}` 占位符、确定性排序 JSON）。能力声明：`httpMethods=["GET"]`、`charsets=["utf-8","gbk"]`、`gbkGetRequestEncoding=True`。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py` 含 `test_r4_b1_09` 字节级对比回归、`tests/test_roadmap4_batch1_workbench_e2e.py`、`run_p4_verify.ps1`） | **待验证**（缺少 Android 设备与 `adb`） |
| **GET + GBK 请求编码** (`method="GET"`, `charset="gbk"`) | Code Novel Reader `0.7.4` (`7d8215c7`) | **不支持（上游硬编码缺陷）**。尽管 `normalizeNovelSource`（`src/source-rules.ts:98-99`）接受 `charset: "gbk"`，但运行时 `searchNovelSources`（`src/source-rules.ts:218`）对 `search.url` 硬编码 `encodeURIComponent(nativeKeyword)`（恒为 UTF-8），完全忽略 `search.charset`（仅 POST `form` 读取 `charset`）。 | **阻断导出**：`ADAPTER_CNR_GET_CHARSET_UNSUPPORTED` (`fieldPath="search.charset"`)。能力声明：`gbkGetRequestEncoding=False`。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`run_p4_verify.ps1`） | **待验证**（已按固定源码阻断；本机未安装扩展 `0.7.4`） |
| **POST 表单搜索（UTF-8）** (`method="POST"`, `formFields`, `charset="utf-8"`) | Legado `3.26101819` (`330e606c`) | **不支持（已收紧能力声明并阻断）**。`AnalyzeUrl.kt:180,218-265,346-374` 在解析 `UrlOption` JSON 与拆分 `&`/`=` 之前先执行 `replaceKeyPageJs()`，将未转义运行期 `{{key}}` 直接拼入 `"body":"..."`：含 `"` 或 `\` 时破坏 `GSONStrict`/`GSON` 解析导致 `urlOption=null` 并静默降级为空 `GET`；含 `&` 时触发 `analyzeFields()` 拆字段/参数注入；且 `UrlOption` 无安全声明式非 JS 表单绑定（对象形态 `body` 会触发 `body.isJson()` 走 `postJson`）。 | **收紧能力并阻断导出**：`httpMethods=["GET"]`、`postFormSearch=False`、`gbkPostRequestEncoding=False`；返回阻断错误 `ADAPTER_LEGADO_POST_FORM_UNSUPPORTED` (`fieldPath="search.method"`)。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py` 含 `test_r4_b1_09`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（已按固定源码阻断；缺少 Android 设备与 `adb`） |
| **POST 表单搜索（UTF-8）** (`method="POST"`, `formFields`, `charset="utf-8"`) | Code Novel Reader `0.7.4` (`7d8215c7`) | **支持（结构化表单 + 重定向约束）**。`src/source-rules.ts:88-100,228-229` 在导入期解析 `search.form`（`Record<string, string>`，≤20 项、键 ≤100、值 ≤500、不可重名、禁用脚本/凭据键名），运行期逐字段替换后由 `src/net.ts:53-60,192,199` 逐项 `iconv.encode` 发送 `Content-Type: application/x-www-form-urlencoded`（空格编为 `%20`，对 `"`/`\`/`&`/`=` 免疫）；`301/302/303` 转 `GET` 丢弃 `form`，**`307/308` 保留 `POST` 且拒绝跨域重定向**（`src/net.ts:348-351`）。 | 导出 `search: { method: "POST", form: {...}, charset: "utf-8", ... }`。静态门控：`ADAPTER_CNR_POST_FORM_REQUIRED` / `ADAPTER_CNR_FORM_LIMIT_EXCEEDED` / `ADAPTER_CNR_DUPLICATE_FORM_FIELD` / `ADAPTER_CNR_FORBIDDEN_FORM_FIELD`。实测重定向门控（检查/导出/投稿/离线门禁一致）：命中跨源 `307`/`308` 保 `POST` 时阻断 `ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED` (`search.urlTemplate`, `verificationScope="OBSERVED_REDIRECTS_VERIFIED"`)；跨源 `303->GET`、同源 `307`/`308` 与直出 `200` 放行；缺少实测重定向证据时返回 `verificationScope="STATIC_RULE_ONLY_REDIRECT_UNVERIFIED"` 与非阻断警告 `ADAPTER_CNR_POST_REDIRECT_UNVERIFIED` (`search.urlTemplate`)。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（本机未安装 VS Code 扩展 `0.7.4`） |
| **POST 表单搜索（GBK）** (`method="POST"`, `formFields`, `charset="gbk"`) | Legado `3.26101819` (`330e606c`) | **不支持（已收紧能力声明并阻断）**。同 POST+UTF-8，`AnalyzeUrl.kt:180,218-265,346-374` 无安全声明式非 JS POST 表单绑定，运行期 `"`/`\` 破坏 `UrlOption` JSON 并丢失 `method`/`body`/`charset`，`&` 拆分表单字段。 | **收紧能力并阻断导出**：`postFormSearch=False`、`gbkPostRequestEncoding=False`；阻断错误 `ADAPTER_LEGADO_POST_FORM_UNSUPPORTED` (`fieldPath="search.method"`)。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py` 含 `test_r4_b1_09`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（已按固定源码阻断；缺少 Android 设备与 `adb`） |
| **POST 表单搜索（GBK）** (`method="POST"`, `formFields`, `charset="gbk"`) | Code Novel Reader `0.7.4` (`7d8215c7`) | **支持**。`src/net.ts:53-60,192` 使用 `iconv-lite` `iconv.encode(value, "gbk")` 对 `search.form` 键/值做 GBK 百分号编码（空格编为 `%20`），并适用同上 `307`/`308` 跨域 POST 重定向拒绝边界（`src/net.ts:350`）。 | 导出 `search: { method: "POST", form: {...}, charset: "gbk", ... }`；适用同上 POST 表单与实测重定向门控。能力声明：`postFormSearch=True`、`gbkPostRequestEncoding=True`。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（本机未安装 VS Code 扩展 `0.7.4`） |
| **GBK 响应解码** (`search.responseCharset` / `responseCharset`) | Legado `3.26101819` (`330e606c`) | `UrlOption.charset` 控制请求编码。普通响应按 HTTP 响应头与页面信息解码。 | 对配置为 `gbk` 的阶段，GET 导出使用二进制响应和解码脚本，先尝试严格 UTF-8，失败后按 GB18030 解码。搜索覆盖优先于全站配置。警告 `ADAPTER_LEGADO_RESPONSE_CHARSET_FALLBACK` 提示二进制响应会以请求地址作为重定向后相对链接的解析基准。 | 兼容规则、作用范围和默认金样由定向回归覆盖。 | **待验证**（Android 实机） |
| **GBK 响应解码** (`search.responseCharset` / `responseCharset`) | Code Novel Reader `0.7.4` (`7d8215c7`) | **自动探测，无声明式强制覆盖**。`search.charset` 不参与响应解码；搜索/目录/正文三段均经 `src/net.ts:84-111,355-357` 按 `Content-Type` 响应头 → 前 8192 字节 `<meta charset>` → 严格 `TextDecoder('utf-8', {fatal:true})` 失败回落 `gb18030`，再由 `iconv-lite` 解码。 | 允许导出（前提不触发 `GET+GBK` 或跨源 `307`/`308` POST 阻断），并附带非阻断警告：`ADAPTER_RESPONSE_CHARSET_AUTO_DETECTED` (`search.responseCharset` 与/或 `responseCharset`)。 | **通过**（`tests/test_roadmap4_batch1_search_post_gbk.py`、`tests/test_roadmap4_batch1_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（本机未安装 VS Code 扩展 `0.7.4`） |

#### Studio vs Legado `3.26101819` 运行时关键词字节对比表

以下对比基于固定提交 `LegadoTeam/legado@330e606c`（`AnalyzeUrl.kt:175-389,817-820`、`RuleAnalyzer.kt:339-365`、`NetworkUtils.kt:59-149`、`GsonExtensions.kt:55-58`）静态源码核对，并由受控可复现对比夹具 `tests/test_roadmap4_batch1_search_post_gbk.py::test_r4_b1_09` 自动化验证通过；Android 真机实测仍标为 **待验证**。

| 运行期 `key` | 模式 | Studio 实际线缆字节 (`core/runner.py`) | Legado `3.26101819` (`AnalyzeUrl.kt`) 静态核对与夹具回归 (`test_r4_b1_09`) | 语义结论 |
| --- | --- | --- | --- | --- |
| **中文** (`星海`) | GET+UTF-8 / GET+GBK | `q=%E6%98%9F%E6%B5%B7&type=1` / `q=%D0%C7%BA%A3&type=1` | 完全一致 | **一致** |
| | POST+UTF-8 / POST+GBK | `searchkey=%E6%98%9F%E6%B5%B7&type=articlename` / `%D0%C7%BA%A3` | 一致（但因下方 `"`/`\`/`&` 缺陷，POST 已阻断导出） | 仅简单词一致 |
| **空格** (`星海 远征`) | GET+UTF-8 / GET+GBK | `%20`（`%E6%98%9F%E6%B5%B7%20%E8%BF%9C%E5%BE%81` / `%D0%C7%BA%A3%20%D4%B6%D5%F7`） | 完全一致（`queryEncoder` 空格编为 `%20`） | **一致** |
| | POST+UTF-8 / POST+GBK | `+`（`urlencode` 空格编为 `+`） | 一致（`URLEncoder.encode` 空格编为 `+`） | 仅简单词一致 |
| **连接符** (`a&type=evil`) | GET+UTF-8 / GET+GBK | `q=a%26type%3Devil&type=1` | `q=a&type=evil&type=1`（`queryEncoder` 保留 `&`/`=` 未转义；GET+GBK 的 `,{"charset":"gbk"}` JSON 未损坏） | **GET 固有查询分隔符差异**（已文档明示） |
| | POST+UTF-8 / POST+GBK | `searchkey=a%26type%3Devil&type=articlename` | `searchkey=a&type=evil&type=articlename`（`analyzeFields()` 按 `&` 拆字段并注入额外 `type=evil`） | **严重破坏（阻断 POST 导出）** |
| **等号** (`a=b`) | GET+UTF-8 / GET+GBK | `q=a%3Db&type=1` | `q=a=b&type=1`（`=` 在查询安全集内未转义） | **轻微差异**（多数服务端按首个 `=` 切分） |
| | POST+UTF-8 / POST+GBK | `searchkey=a%3Db&type=articlename` | `searchkey=a%3Db&type=articlename`（首个 `=` 后由 `URLEncoder` 编码） | 未含 `&` 时一致 |
| **单引号** (`a'b`) | GET+UTF-8 / GET+GBK | `q=a%27b&type=1` | `q=a%27b&type=1` | **一致** |
| | POST+UTF-8 / POST+GBK | `searchkey=a%27b&type=articlename` | `searchkey=a%27b&type=articlename` | 仅单引号一致 |
| **双引号** (`a"b`) | GET+UTF-8 / GET+GBK | `q=a%22b&type=1` | `q=a%22b&type=1`（`{{key}}` 位于 `,{"charset":"gbk"}` 之前，JSON 完好） | **一致** |
| | POST+UTF-8 / POST+GBK | `searchkey=a%22b&type=articlename` | **JSON 解析失败（`urlOption=null`）**：`GSONStrict`/`GSON` 均失败，静默降级为空 `GET`（丢弃 `method`/`body`/`charset`） | **致命破坏（阻断 POST 导出）** |
| **反斜杠** (`a\b` / `a\`) | GET+UTF-8 / GET+GBK | `q=a%5Cb&type=1` | `\` 在 `queryEncoder` 安全集内保留未编码；`,{"charset":"gbk"}` JSON 完好 | **轻微差异** |
| | POST+UTF-8 / POST+GBK | `searchkey=a%5Cb&type=articlename` / `a%5C` | **JSON 转义污染/破坏**：`\b` 被解析为退格符 `0x08`；末尾 `\` 转义闭合引号导致 `urlOption=null` 静默降级为空 `GET` | **致命破坏（阻断 POST 导出）** |

#### 绑定 POST 请求证据与公开投稿凭据字段守卫

- **绑定请求与重定向证据**：本地引擎新增 SQLite 迁移 `0011_snapshot_request_evidence`（独立表 `snapshot_request_evidence`）与云端 PostgreSQL 迁移 `0005_cloud_snap_req_evidence`（`page_snapshots` 可空列），持久化并随 `ProjectPackageV1` 与 `PublicTestEvidence`（`searchRequestMethod`、`searchRequestBodySha256`、`searchObservedRedirects`）传递 `requestMethod`、`requestBodySha256` 与脱敏源站级 `observedRedirects`（仅保留 `{fromOrigin, toOrigin, status, fromMethod, toMethod, bodyPreserved}`，零路径/查询/令牌）。手工粘贴/上传快照恒存 `None`（禁止伪造 POST 请求或重定向证据）；单段预览 `test_stage` 缺失 POST 证据时仍可预览并附带非阻断警告 `POST_SEARCH_REQUEST_EVIDENCE_MISSING`，而四段联测 `test_chain_by_stage` / 云端 Worker 回放与公开投稿严格校验方法与请求体 SHA-256（缺失报 `SEARCH_REQUEST_EVIDENCE_REQUIRED` / `COMMUNITY_POST_REQUEST_EVIDENCE_REQUIRED`，不匹配如捕获 `星海` 却回放 `灯塔` 报 `SEARCH_REQUEST_BODY_MISMATCH`，`fieldPath="search.formFields"`）。历史 GET 快照与旧版项目包省略上述字段仍 100% 兼容。
- **公开投稿凭据表单字段守卫**：`core/community.py` 的 `scan_credential_form_fields`（由 `scan_forbidden_public_content`、`validate_submission_pair` 与本地投稿预览/生成无条件执行，不被目标适配器错误短路）拦截 `password`/`passwd`/`token`/`secret`/`cookie`/`authorization`/`api_key`/`session_id`/`csrf` 及其方括号形式（如 `user[password]`、`password[]`、`auth[token]`）等敏感 POST 表单字段，返回 `COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN`（`fieldPath="search.formFields[i].name"`）且**绝不回显字段值**；常规搜索字段（`search[query]`、`searchkey`/`keyword`/`type`/`page`/`articlename` 等）与本地私有采集/四段联测/正式版本回放不受影响。

### XPath、JSONPath 与后置正则规则模型及适配器对照（路线图第 4 项第 2 批）

#### 1. 三类规则的输入、作用域、结果语义与可验证执行预算（`core/rule_engines.py`）

- **`css_v1`（默认，向后兼容）**：`ruleType` / `listRuleType` 省略即按 `css_v1` 解析，保持既有金样、旧规则与旧版项目包 `model_dump(mode="json", exclude_none=True)` 与 `canonical_sha256` 逐字节不变。
- **`xpath`（HTML 样本）**：
  - **输入与样本匹配**：作用于规范 UTF-8 HTML 样本（`sampleFormat="html"` 或未标记的 HTML 文档）。同一阶段混用 JSONPath 与 HTML（`css_v1` / `xpath`）规则在校验期即报 `MIXED_STAGE_SAMPLE_FORMAT`（`fieldPath="<stage>.<field>.ruleType"`）；将 `xpath` 运行在 JSON 样本上报 `SAMPLE_TYPE_MISMATCH`（`fieldPath="<stage>"`）。
  - **作用域与列表项隔离语义**：`search.listRuleType="xpath"` / `toc.listRuleType="xpath"` / `explore.listRuleType="xpath"` 要求命中 HTML 元素节点；`scope="item"` 下经词法 Token 检查与运行期隔离双保险强制相对列表项：校验期禁止表达式任何位置（含分组 `(...)`、谓词 `[...]`、运算符右侧或函数参数内）出现 `/` / `//` 绝对路径、`.``.` 与 `parent::` / `preceding-sibling::` / `following-sibling::`（报 `XPATH_ITEM_SCOPE_MUST_BE_RELATIVE`），执行期对带父节点的列表项以独立深拷贝子树 `copy.deepcopy(root)` 求值，从物理上隔离兄弟行与外层文档节点；`scope="document"` 下作用于整页文档。禁止外部查找与反向越界轴（`document()`、`key()`、`id()`、`namespace::`、`preceding::`、`following::`、`ancestor::` / `ancestor-or-self::`，报 `XPATH_FORBIDDEN_AXIS_OR_FUNCTION`）。
  - **标量、多结果、空结果与求值异常**：标量字段命中多个结果时取首个命中并附带非阻断警告 `AMBIGUOUS_MATCH`；命中为空时在单段/联测报 `EMPTY_MATCH` / `MISSING_REQUIRED_FIELD`（精确至 `fieldPath`）；列表阶段空命中报 `EMPTY_LIST_MATCH`；`extract="attr"` 要求目标选择元素节点而非 `/text()` 或 `/@attr`（否则报 `XPATH_ATTR_EXTRACT_CONFLICT`）；语法编译通过但求值阶段失败（如未注册函数 `unknown_fn()` 或参数个数错误 `substring('abc')` 等 `etree.XPathError`）统一转为结构化诊断 `XPATH_EVAL_ERROR`（精确至 `<stage>.listSelector` 或 `<stage>.<field>.selector`，不抛未捕获 500 异常）。
  - **执行前上限与执行后检查区分**：
    - *执行前硬上限（进 C 层 `libxml2` 求值前阻断）*：DOM 节点数 `MAX_DOM_NODES=5000`（`DOM_BUDGET_EXCEEDED`）、表达式长度 `MAX_XPATH_LENGTH=240`（`XPATH_TOO_LONG`）、路径步数 `MAX_XPATH_STEPS=24`、谓词总数 `MAX_XPATH_PREDICATES=12`、谓词嵌套深度 `MAX_XPATH_PREDICATE_DEPTH=2`（三者超限报 `XPATH_TOO_COMPLEX`）、并集分支数 `MAX_XPATH_UNIONS=6`（`XPATH_TOO_MANY_BRANCHES`）、禁用函数/轴与列表项越界路径。
    - *执行后检查（进程内 C 层 `libxml2` 调用返回后立即复核，不在 C 求值中途异步强杀）*：单次求值耗时 `MAX_RULE_EXECUTION_MS=500`（`RULE_BUDGET_EXCEEDED`）与命中结果数 `MAX_RULE_MATCHES=2000`（`RULE_RESULT_BUDGET_EXCEEDED`）。列表阶段触发 `RULE_BUDGET_EXCEEDED` 或 `XPATH_EVAL_ERROR` 时立即中止后续行循环。
- **`jsonpath`（JSON 样本）**：
  - **输入与样本匹配**：作用于 JSON 对象/数组样本（`sampleFormat="json"` 或自动识别合法 JSON 根）；若根不是对象/数组报 `INVALID_JSON_ROOT`，格式损坏报 `INVALID_JSON_SAMPLE`，运行在 HTML 样本上报 `SAMPLE_TYPE_MISMATCH`（均定位于 `fieldPath="<stage>"`）。声明式仅允许 `extract="text"`（禁用 `extract="attr"` / `attr`，违者报 `JSONPATH_ATTR_UNSUPPORTED`）；调试面板在 JSON 样本上返回 `domTree.root = null`、`totalElements = 0` 与带 JSONPath `matchedPaths` 的 `fieldHits`。
  - **作用域与结果语义**：支持标准根路径 `$`、子属性 `.name` / `['name']`、数组下标 `[i]`、切片 `[s:e]`、通配 `[*]` / `.*` 与限定深度递归 `..name`（拒绝脚本/过滤表达式如 `[?(...)]` 与函数调用，报 `JSONPATH_UNSUPPORTED_SYNTAX`）；`scope="item"` 下以当前列表项对象/数组为 `$` 根；列表项若为标量而字段使用非 `self` 选择器报 `JSONPATH_TYPE_MISMATCH`；多结果取首个标量并附带 `AMBIGUOUS_MATCH`（若命中对象/数组且需标量文本则报结构类型不匹配诊断）；空结果报 `EMPTY_MATCH` / `MISSING_REQUIRED_FIELD`。
  - **执行前上限与遍历中可中断预算**：表达式长度 `MAX_JSONPATH_LENGTH=200`（`JSONPATH_TOO_LONG`）、段数 `MAX_JSONPATH_SEGMENTS=24` 与通配/递归计数 `MAX_JSONPATH_WILDCARDS=4`（`JSONPATH_TOO_COMPLEX`）、JSON 文档嵌套深度 `MAX_JSON_DEPTH=32`（`JSON_DEPTH_EXCEEDED`）、总节点数 `MAX_JSON_NODES=20000`（`JSON_BUDGET_EXCEEDED`）；纯 Python 遍历器在遍历过程实时中断检查：访问步数 `MAX_JSON_STEPS_VISITED=50000`、每 256 步检测耗时 `MAX_RULE_EXECUTION_MS=500`（`RULE_BUDGET_EXCEEDED`）与命中结果数 `MAX_RULE_MATCHES=2000`（`RULE_RESULT_BUDGET_EXCEEDED`）。
- **`regex`（后置正则匹配/捕获，`FieldRule.regex`）**：
  - **作用域与语义**：在任意规则类型（`css_v1` / `xpath` / `jsonpath`）完成基础提取（URL 规范化之前）后对提取文本执行 `re.search`；`group=0` 返回全匹配，`group>=1` 返回指定捕获组；支持 `flags` 组合 `"" | "i" | "m" | "s"`。未匹配报 `REGEX_NO_MATCH`（`fieldPath="<field>.regex"`）；声明分组超出模式定义分组数（校验期 `REGEX_GROUP_OUT_OF_RANGE` at `<field>.regex.group`）或运行期可选分支未参与匹配报 `REGEX_GROUP_UNMATCHED`（`fieldPath="<field>.regex.group"`）。
  - **执行前安全校验与可硬中断执行预算**：执行前通过 `re._parser` AST 拦截嵌套量词/重叠交替（`REGEX_UNSAFE_QUANTIFIER`），限制模式长度 `MAX_REGEX_PATTERN_LENGTH=256`（`REGEX_TOO_LONG`）、捕获组 `MAX_REGEX_GROUP_INDEX=20`（`REGEX_GROUP_OUT_OF_RANGE`）、AST 节点 `MAX_REGEX_AST_NODES=128`（`REGEX_TOO_COMPLEX`）、重复上限 `MAX_REGEX_REPEAT_BOUND=100`（`REGEX_REPEAT_TOO_LARGE`）与输入字符数 `MAX_REGEX_INPUT_CHARS=200000`（`REGEX_INPUT_TOO_LARGE`）。通过静态校验后的运行期匹配统一在隔离常驻 Python 子进程（`_RegexSandboxWorker`）中执行，主线程按 `MAX_RULE_EXECUTION_MS=500` 超时等候：一旦超时**立即 `kill()` 终止子进程**，返回 `RULE_BUDGET_EXCEEDED`（`fieldPath="<stage>.<field>.regex"`），并在后续正常请求时自动拉起干净子进程恢复服务（与主进程状态隔离）。

#### 2. 固定阅读器版本能力与等价性对照表（工作台检查、导出与社区离线门禁一致）

| 能力项 | 目标阅读器 | 上游固定提交静态源码核对结论 | 适配器导出映射与诊断门控（`code` / `fieldPath`） | 受控夹具自动化回归 | 真实阅读器实机/插件验收 |
| --- | --- | --- | --- | --- | --- |
| **`xpath`（HTML 列表/字段）** | Legado `3.26101819` (`330e606c`) | **支持（`JsoupXpath 2.5.3`）**。`AnalyzeRule.kt` 与 `AnalyzeByXPath.kt` 识别 `@XPath:` 前缀；列表分支逐条返回元素，字段需 `/allText()` 或 `/@attr` 才能与 Studio 一致；不支持部分 XPath 函数（如 `translate`/`substring-before`/`substring-after`/`namespace-uri`/`local-name`/`lang`/`sum`/`floor`/`ceiling`/`round`）与 Legado 分隔令牌（`##`/`&&`/`\|\|`/`%%`/`@js:`/`<js>`/`{{`/`}}`/`@put:`/`@get:`）。 | `capabilities.xpath=True`；导出 `@XPath:<expr>`（文本字段自动追加 `/allText()`，属性字段自动追加 `/@attr`）。不支持函数阻断 `ADAPTER_LEGADO_XPATH_UNSUPPORTED`（`<field>.selector`）；保留语法令牌冲突阻断 `ADAPTER_LEGADO_RULE_SYNTAX_CONFLICT`。 | **通过**（`tests/test_roadmap4_batch2_xpath_jsonpath_regex.py`、`tests/test_roadmap4_batch2_workbench_e2e.py`、`apps/cloud-api/tests/test_cloud_06_roadmap4_batch2_xpath_jsonpath_regex.py`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1`） | **待验证**（缺少 Android 设备与 `adb`） |
| **`xpath`（HTML 列表/字段）** | Code Novel Reader `0.7.4` (`7d8215c7`) | **不支持**。`src/source-rules.ts:26-40` 仅调用 Cheerio CSS 选择器（`$` / `cheerio.load`），无 XPath 引擎或前缀分派。 | `capabilities.xpath=False`；工作台检查、导出与社区离线门禁统一阻断：`ADAPTER_CNR_XPATH_UNSUPPORTED`（`search.listRuleType` / `toc.listRuleType` / `<field>.ruleType`）。 | **通过**（`test_r4_b2_04`、`test_r4_b2_05`、`test_r4_b2_workbench_xpath_jsonpath_regex_e2e`、`test_cloud_06`） | **待验证**（已按固定源码阻断；本机未安装扩展 `0.7.4`） |
| **`jsonpath`（JSON 列表/字段）** | Legado `3.26101819` (`330e606c`) | **有条件支持（`json-path 3.0.0`）**。`AnalyzeByJSonPath.kt:49-50` 将列表结果用 `\n` 拼接而非取首个标量，因此仅「确定性单值路径」（不含 `[*]`/`[s:e]`/`..`）在标量字段上与 Studio 语义等价；列表选择（`listSelector`）与确定性标量路径等价。另拒绝含 `##`/`&&`/`\|\|`/`%%`/`{$`/`@js:` 等冲突令牌。 | `capabilities.jsonpath=True`；导出 `@Json:<expr>`。标量字段若使用非确定性 JSONPath 阻断 `ADAPTER_LEGADO_JSONPATH_SCALAR_LIST_UNSUPPORTED`（`<field>.selector`）；语法冲突阻断 `ADAPTER_LEGADO_RULE_SYNTAX_CONFLICT`。 | **通过**（`test_r4_b2_04`、`test_r4_b2_05`、`test_r4_b2_workbench_xpath_jsonpath_regex_e2e`、`test_cloud_06`） | **待验证**（缺少 Android 设备与 `adb`） |
| **`jsonpath`（JSON 列表/字段）** | Code Novel Reader `0.7.4` (`7d8215c7`) | **不支持**。`src/source-rules.ts:26-40` 仅通过 Cheerio 解析 HTML，无 JSONPath 解析器。 | `capabilities.jsonpath=False`；统一阻断 `ADAPTER_CNR_JSONPATH_UNSUPPORTED`（`search.listRuleType` / `toc.listRuleType` / `<field>.ruleType`）。 | **通过**（`test_r4_b2_04`、`test_r4_b2_05`、`test_r4_b2_workbench_xpath_jsonpath_regex_e2e`、`test_cloud_06`） | **待验证**（已按固定源码阻断；本机未安装扩展 `0.7.4`） |
| **后置 `regex` 匹配/捕获** | Legado `3.26101819` (`330e606c`) | **有条件支持（`AnalyzeRule.kt:554-555` + Java `Pattern`）**。Legado 按 `##pattern##$group###`（`replaceFirst=true`）对 `matcher.group(0)` 执行 `replaceFirst`，导致环视断言（`(?=...)`/`(?!...)`/`(?<=...)`/`(?<!...)`）与边界锚点（`\b`/`\B`/`\A`/`\Z`/`\z`）分歧；且 Java `Pattern` 仅支持 `i`/`m`/`s`/`x` 修饰符（全局与作用域 `(?i:...)` / `(?m:...)` / `(?s:...)` / `(?i-m:...)` 均已在 Studio Python `re` + 本机 Java 23 `Pattern` 对照验证等价），直接拒绝 `a`/`L`（而 Java `(?u)` 为 `UNICODE_CASE` 且默认使用 Unicode 字符类语义不同于 Python），故适配器统一拒绝 Python 专有 `(?P<...)`、`(?P=...)`、`(?#...)` 与含 `a`/`L`/`u` 的内联/作用域标志（如 `(?a:...)`、`(?ai:...)`、`(?iL:...)`、`(?u:...)`、`(?a)`）以及 `##`/`{{`/`}}`/`@js:` 令牌。 | `capabilities.regexPostProcess=True`；导出 `<base>##(?flags)<pattern>##$<group>###`。命中环视/上下文边界阻断 `ADAPTER_LEGADO_REGEX_CONTEXT_ASSERTION_UNSUPPORTED`（`<field>.regex.pattern`）；Python 专有语法及 `(?a:...)` 等非 Java 作用域标志阻断 `ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX`（`<field>.regex.pattern`）；分隔令牌冲突阻断 `ADAPTER_LEGADO_REGEX_SYNTAX_CONFLICT`。 | **通过（Studio + Java 23 对照一致）**（`test_r4_b2_04`、`test_r4_b2_05`、`test_r4_b2_08`、`test_r4_b2_workbench_xpath_jsonpath_regex_e2e`、`test_cloud_06`） | **待验证**（缺少 Android 真机与 `adb`，实机表现待第 6 项验收） |
| **后置 `regex` 匹配/捕获** | Code Novel Reader `0.7.4` (`7d8215c7`) | **不支持**。`src/source-rules.ts:26-40` 仅支持选择器属性/文本直取，无后置正则匹配或捕获组字段。 | `capabilities.regexPostProcess=False`；统一阻断 `ADAPTER_CNR_REGEX_UNSUPPORTED`（`<field>.regex`）。 | **通过**（`test_r4_b2_04`、`test_r4_b2_05`、`test_cloud_06`） | **待验证**（已按固定源码阻断；本机未安装扩展 `0.7.4`） |
## Legado 书源的导入方式

工作台导出的书源可以下载为 JSON，交给 Legado 的「本地导入」。如果需要让手机通过网络读取，在可访问的 HTTPS 主机上托管这份 JSON，然后在工作台展开「网络导入与一键导入」，填写最终文件地址。浏览器会匿名读取文件并校验字节长度和 SHA-256。校验通过后可复制地址到 Legado 的「网络导入」，也可在装有 Legado 的手机上点「阅读 App 一键导入」。

HTTPS 社区页面使用当前版本的静态书源文件，校验通过后可直接提供同样的网络入口。本地工作台的回环地址供当前电脑使用。跨站托管需要允许浏览器读取文件，直接地址应返回 JSON。

生成 AI 候选后，工作台会用完整的已保存样本检查当前阶段。可选字段（如详情简介）配置后没有命中时会显示提醒。四段联测应结合书名、首章和正文断言判读，手机导入与读取以真实设备实测为准。

源仓库的[书源教程](https://www.yckceo.com/yuedu/tools/index/id/shuyuan.html)与[订阅教程](https://www.yckceo.com/yuedu/tools/index/id/rss.html)描述两类配置。Legado 的书源文件用于搜索和阅读小说，RSS 订阅源使用单独的格式与导入入口。

### 多页目录、动态样本与登录后的阅读

- 目录生成可以从样本识别「下一页」链接，也可以在规则编辑器中手填选择器。Studio 支持自动追抓或手动绑定多页目录续页，按顺序合并与按章节 URL 去重各页目录，并在四段联测中直接打开第二页及后续目录页上的章节进行验证；同时拒绝指向当前页、已识别章节或其他来源的地址。Legado 导出使用 `ruleToc.nextTocUrl`，支持 `?page=2` 形式的链接，末页没有下一页时停止。已在真实站点核对看小说网《鲛珠引》两页 128 条目录合并、重叠章去重（129 合并去重为 128）以及第 2 页章节 `第一百零二章` 的四段联测与此前 Docker Reader 核对记录。 [看小说网书源说明](https://www.yckceo.com/yuedu/shuyuan/content/id/8348.html)
- 浏览器动态采集可以保存渲染后的样本供生成与联测使用。联测会提示在阅读器中复测动态渲染。导出沿用样本提取规则，网站的 WebView 脚本需另行验证。针对源仓库候选的筛选显示「书海阁」（[书海阁书源说明](https://www.yckceo.com/yuedu/shuyuan/content/id/8302.html)）正文依赖阅读器专有 `@webjs`、普通 Legado 不支持；换用同为源仓库可访问动态候选的「爱书网」（`https://www.aishuw.com`，源仓库 ID `8382`）后，已完成 Playwright 渲染采集、Studio 规则生成、四段联测（含第 1 章 3 页正文翻页合并验证）与 Legado 3 导出，并在 Docker Reader（`bss-reader-live:local`，使用 `changshengyu/reader:slim-latest` 的 `reader.jar` 与 `eclipse-temurin:25-jre` 标准 `OkHttpClient` TLS；未包装的 `slim-latest` 在本机环境因内置旧版 `HttpHelperKt` TLS 握手触发 `SSLHandshakeException`）实时导入通过搜索《凡人修仙：苟且方能长生》（20 条结果）、详情、12 章目录及第 1 章 3 页合并正文（2405 字）。 [爱书网书源说明](https://www.yckceo.com/yuedu/shuyuan/content/id/8382.html)
- 需要登录时，可在规则编辑器配置与书源同源的 HTTPS 登录页。Legado 导出会填入 `loginUrl` 并启用 CookieJar，由读者在客户端登录。Studio 的浏览器登录状态、Cookie 和凭据留在本地。登录样本通过联测后，报告仍会提示检查阅读器会话。Code Novel Reader 导出会明确拒绝目录翻页和阅读器登录配置。 [网易云阅读书源说明](https://www.yckceo.com/yuedu/shuyuan/content/id/8234.html)

### 源仓库对齐的声明式增强与只读逆向导入

基于 `yckceo` 书源格式教程与真实样本（`8382`、`8351`、`8302`），已完成三批声明式能力增强（均保持零任意 JS 执行与默认黄金导出字节级不变：`legado-3-sample.json` SHA-256 `f6f7aa314b96`、`code-novel-reader-sample.json` SHA-256 `51e44954b307`）：

- **第一批（净化、倒序、元数据与封面 CDN）**：
  - `FieldRule.replaceRules` 与 `ContentStage.replaceRegex`（正文分页合并后执行）：校验期通过 ReDoS AST 静态拦截，运行期在隔离常驻子进程 `_RegexSandboxWorker` 中限时 500ms 执行；Legado 单条无 `regex` 规则导出原生 `##pat##repl`，多条导出确定性 `@js:` 链式 `.replace(...)`，正文 `replaceRegex` 按换行导出。
  - `TocStage.reverse`（可选布尔 `None | bool`，默认缺省以保持既有 `SourceSpec` 规范 SHA-256 不变）：支持目录合并去重后倒序并同步链式匹配下标，Legado 导出为 `-` 前缀（二进制解码模式下为 Java `Collections.reverse`）。
  - 元数据与自检：`SourceSpec.group`（`bookSourceGroup`）、`SourceSpec.bookUrlPattern`、`SearchStage.checkKeyword`（未显式填写时导出自动回退该书源最近一次通过的联测关键词）。
  - 封面外站白名单：`SourceSpec.allowedCoverOrigins` **仅**放行 `detail.coverUrl` 与 `explore.coverUrl` 的 HTTPS 图片 CDN，所有导航链接（`bookUrl`、`tocUrl`、`chapterUrl`、`nextPageUrl`、`search.urlTemplate`）仍严格保持同源/声明源校验。
- **第二批（结构化 CSS3、路径/`{page}` 模板、Legado POST 与请求头白名单）**：
  - CSS 子集支持安全结构化伪类（`:first-child`、`:last-child`、`:first-of-type`、`:last-of-type`、`:nth-child(<An+B>)`、`:nth-of-type(<An+B>)`）及单参数简单 `:not(...)`；继续拒绝 `:has()`、`:contains()`、`:is()`、`:where()`、`::`、兄弟组合符 `+`/`~` 与嵌套/复杂 `:not()`。
  - `search.urlTemplate` 与 `explore.categories[].url` 支持路径 `{keyword}` 与可选 `{page}` 模板（Legado 导出为 `{{key}}` / `{{page}}`）。
  - Legado 3 支持声明式 POST 搜索导出（UTF-8 / GBK 编码，保留 `{{key}}`），并在检查与导出时附带非阻断警告 `ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING` 提示 Legado `AnalyzeUrl.kt` 在 JSON 解析前拼接关键字的风险。
  - `SourceSpec.headers` 严格限定为 `userAgent`、`referer`（仅限 HTTPS）与 `acceptLanguage` 三项白名单，禁止 CRLF 控制字符与敏感头（`Cookie`、`Authorization`）；导出为 Legado `header` JSON 并用于本地引擎 HTTP 采样请求。
  - Code Novel Reader 适配器对 `replaceRules`、`content.replaceRegex`、`toc.reverse`、`headers` 与 `{page}` 搜索模板均返回明确不兼容诊断。
- **第三批（JSONPath/HTML 启发式、AI 约束与只读 Legado 逆向导入）**：
  - `core/heuristics.py` 支持 JSON 样本 JSONPath 规则推断、表格/列表表头行 `:nth-child(n+2)` 候选发现、纯倒序全量目录自动建议 `reverse=true`（遇到「最新章节」混排或重复链接时保持不自动反转），以及基于续页样本的 `content.pagination.nextPageUrl` 推断（保留既有 `pagination` 配置）。
  - 新增零 JS 执行的只读逆向导入器 `core/legado_import.py` 与本地 API（`POST /api/v1/legado/import/preview`、`POST /api/v1/legado/import`）：对 `@js:`、`<js>`、`@webjs`、`jsLib`、连接符（`&&`/`||`/`%%`）、JSOUP 默认语法与不安全请求头输出结构化诊断，绝不执行脚本。
- **真实源仓库样本与实测记录**：
  - 已对源仓库镜像 JSON（`8382` 爱书网、`8351` 笔趣阁、`8302` 书海阁）实测只读逆向导入，报告见 `data/verification/live-novel-sites/yckceo-import-smoke.json`（`8302` 准确报出 `UNSUPPORTED_WEBJS_RULE@ruleContent.content`）。
  - 已在真实站点 **笔趣阁 (`https://www.biquge555.net`, ID `8351`)** 完成 Playwright 采样、声明式四段联测（覆盖 `:nth-child(n+2)`、`:nth-child(1)`、`allowedCoverOrigins: ["https://img.99xs.vip"]`、`group`、`bookUrlPattern`、`checkKeyword`、`headers`、`content.title.replaceRules` 与 2 页正文合并 2073 字 / `FULL_CHAPTER_VERIFIED`）及 Legado 3 导出（`data/verification/live-novel-sites/biquge555/biquge555-legado.json`、`report.json`）。本机 Docker Desktop Linux 引擎当前未运行（`dockerDesktopLinuxEngine` 不可用），因此 `biquge555.net` 的 Docker Reader 容器实测标记为 `skipped_daemon_stopped`，待启动 Docker Desktop 后可复测。
