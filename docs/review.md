# 规划审查与开发路线图

## 审查结论

建议先启动 P0。原讨论的 Vue 3、FastAPI、Playwright 专用 Profile、SQLite、手动 Provider、统一模型和适配器作为开发基线。当前待验证的核心是 Pages 到本地引擎的连接、浏览器实际保存的状态和目标阅读器对导出格式的解释。

| 优先级 | 发现 | 实施调整与验收 |
| --- | --- | --- |
| 高 | Pages 跨源访问本机取决于浏览器权限、CORS 和配对机制。 | 以 FastAPI 同源入口作为稳定路径。P0 实测后决定是否启用 Pages 直接配对，记录允许、拒绝和降级。 [Chrome 本地网络权限](https://developer.chrome.com/docs/modern-web-guidance/guides/security/local-network-access) |
| 高 | 网页快照、阅读器导出和社区收录代表三种不同的验证结果。 | 共享可复现样本，分别记录规则引擎断言、阅读器实机结果和发布检查。动态 DOM 可取样与目标端可阅读分别验证。 |
| 高 | 浏览器 Profile 含网站身份，本地引擎同时接收外部页面和 AI 输出。 | 采用独立目录、独占锁、应用受控的网络和输入边界。用户显式开启持久化浏览器和模型调用，发布包按公开字段生成。 |
| 高 | 把所有解析语法、适配器和模型实现同时交给 P1，会掩盖基础链路的失败原因。 | P1 首先完成 CSS、UTF-8、GET 四段链路和一个 Provider。P2 按适配器能力扩展语法并交付第二格式。 |
| 中 | 原方案中的 18 张表和全量异步 API 早于首版实际业务。 | 保留领域关系，表随使用场景迁移。同步测试样本，耗时采集和模型调用以任务 ID 管理，稳定状态后接入 SSE。 |
| 中 | 同时建主仓、社区仓和文档仓会增加初期发布联动。 | 建议先在一个仓库保留可独立校验的 `community/`，P4 再评估是否拆仓。 |

首个 Android 版本及部署地址由 P0 记录。第二格式仍待选定。审查提出的同源默认、首批语义限制、迁移分期和单仓起步属于实施取舍。P0 如有证据需要更改模型字段、适配器或数据库契约，提交改动理由、迁移影响和验证证据供复审。

## 阶段交付和放行条件

| 阶段 | 任务范围 | 放行证据 |
| --- | --- | --- |
| P0 架构验证 | Pages 构建、本地 API、专用持久 Profile、HTTP/动态样本、schema、适配器调研、SQLite、模拟 Provider、安全边界。 | [九项 P0 验证](phase-0.md)有实测结果和可复现步骤。存在限制时启用已验证的同源路径或明确缩小能力。 |
| P1 小说 MVP | 项目与快照，本地取样，规则候选、人工编辑、手动 Provider、四段测试、Legado 导出。 | 在干净工作区完成取样、四段断言和导出。目标版本在设备上完成导入、搜索、详情、目录和正文。人工路径在模型不可用时仍可运行。 |
| P2 调试与多格式 | 结构树、字段预览、失败分类、版本比较、任务进度和第二格式。增量引入实测支持的 XPath、JSONPath、正则。 | 两个真实目标在同源样本上完成各自适用的导入及读取链路。旧项目记录经迁移可用，长任务的取消和断线续订得到验证。 |
| P3 AI 审查和修复 | 多任务绑定、失败上下文、候选补丁、复测、确认、版本回滚及用量。 | 在受控样本改变目录后，产生补丁并通过复测。拒绝变更和过期候选保留原版本，接受后可回滚且历史可追溯。 |
| P4 社区与云端 | 社区索引、检索和下载、投稿、审查、版本更新。独立工作流建设账号、授权、PostgreSQL 和云端任务。 | 示例投稿通过离线校验和 Pages 构建，导入不会覆盖本地草稿。云端以授权隔离、迁移、重试及数据同步边界单独放行，社区可先交付。 |
| P5 内容扩展 | 漫画图片、听书音频、更多适配器；之后按需求评估监控和批量维护。 | 新类型各有 schema 与适配测试，真实目标能读取经许可的样本，现有小说项目和导出结果通过回归测试。 |

实际依赖为 P0 → P1 → P2。P3 和 P4 的社区可在核心模型、测试和发布格式稳定后并行，云端上线独立依赖权限与迁移验收。P5 独立验证每个内容类型。Pages 在 P0 即验证静态入口，完整社区在 P4 交付。

## 交付审查记录

每次阶段交付使用固定代码版本、改动文件、运行命令、测试结果和人工证据进行复审。状态采用 `通过`、`需修正`、`待验证`。待验证项需说明缺少的设备或环境，标明受影响功能。真机、实际 Pages URL 或云端环境不可用时，记录本地验证结果与补验步骤，先完成可独立进行的开发和审查。

### 小说正文分页与联测准确性交付（含复审 5 项修正）

- **状态**：本地规则/引擎/工作台、离线夹具、隔离 PostgreSQL 16（含 `ProjectPackageV1` 分页导出/导入/Worker 重放）与真实站点样本验收 **通过**；Android Legado 与 VS Code Code Novel Reader 真实客户端导入读取 **待验证**（缺少真实手机端 Legado 与本地 VS Code 扩展实机测试，已以各自固定版本上游源码契约核对替代：`LegadoTeam/legado@330e606`、`xiaoyangxea/code-novel-reader@7d8215c`）。
- **核心修正与能力**：
  1. **整章判定修正**：区分首屏零命中待验（`FIRST_PAGE_NO_NEXT_LINK` → `FULL_CHAPTER_PENDING`）、首屏零命中或中途早停导致已绑定续页未消费（`UNCONSUMED_CONTINUATIONS` → `FAILED`，`unconsumedUrls`）与真正到达末页并消费全部已绑定续页（`NO_NEXT_LINK` → `FULL_CHAPTER_VERIFIED`）；无分页配置的旧版单页规则保持 `SINGLE_PAGE` / `FIRST_PAGE_SAMPLE` 不受影响。
  2. **重定向采集与离线重放**：新增 `0008_content_page_aliases`（`content_page_aliases` 表）记录 `requestedUrl` 与最终 `pageUrl` 的映射；相对链接按最终 `pageUrl` 解析并检查重定向后的下一章边界、循环和重复正文；`auto_capture_content_pages` 对每个目标 URL 最多抓取一次并受 `maxPages` 限制，失败时保持草稿续页与正式版本完全不变，支持关闭上游服务后离线重放。
  3. **Legado 导出、章节停止语义与离线投稿守卫**：经静态源码核对 `LegadoTeam/legado@330e606`（`BookContent.kt`、`AnalyzeRule.kt`），`getStringList(isUrl=true)` 去重绝对 URL，且 `contentData.second.size > 1` 时会走 `mapAsync` 并发分支并跳过 `nextChapterUrl`；同时 `BookContent.kt` 仅将请求前 `nextUrl` 与目录紧邻下一章 `mNextChapterUrl` 比对，对 HTTP 重定向后的 `res.url` 与跳过紧邻章直达后续章（如第 1 章跳到第 3 章）均无法阻断。现已在本地与云端检查、导出和投稿入口分别以 `ADAPTER_LEGADO_NEXT_CONTENT_MULTI_SELECTOR`、`ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH`、`ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED` 与 `ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED`（`fieldPath="content.pagination.nextPageUrl"`）给出字段级诊断并阻断，保留普通章内重定向、直接命中紧邻下一章、`code-novel-reader` 显式阻断与双格式单页回归。公开清单 `testEvidence.paginationEvidence` 已移除所有采样完整 URL（仅保留页序、`sha256`、`byteSize`、`status`、`stopReason` 与 `redirected`）；离线门禁通过 `--verification-samples` 重新计算并严格核对整章页面证据。**分页投稿当前标为「可本地验证，暂不支持线上发布」**（默认 PR 门禁 `scripts/pr_validate_gate.py` 与 Pages 构建按设计拒绝无外部复核样本的分页投稿，单页投稿继续正常通过）。
  4. **统一分页验证与正式版本预览固定输入**：`POST /api/v1/rules/preview`（指定 `ruleSetId` 时覆盖并固定读取正式版本的规则、各阶段主样本、绑定目录、有序续页及 `extract_toc_stop_urls` 停止边界，兼容旧调用传参但忽略外部篡改输入）、`POST /api/v1/projects/{id}/debug/stage`、`POST /api/v1/tests/runs` 与 AI 审查/修复上下文（含 `Legado3Adapter` 目录边界检查）统一上下文判定，保证草稿变更与错误参数不污染正式版本判定。
  5. **云端分页项目包、选择性导出与实测重放标签自洽**：`ProjectPackageV1`、`sqlite_exporter.py` 与云端 `/package/export` 统一通过 `resolve_version_export_bindings` 将 `stageSnapshotRefs` 与 `contentPageSnapshotRefs` 过滤到实际导出样本，并对包含样本的分页版本实际执行整章回放验证——仅当整章回放达到 `FULL_CHAPTER_VERIFIED` 时才标记 `FULL_CHAPTER_REPLAYABLE`；若出现缺页（如已打包第 1、2 页但第 2 页仍指向缺失的第 3 页）或绑定不完整，则准确标为 `PARTIAL_SAMPLES_ONLY` 并附带明确 `exportDiagnostics`（同时在 `/import/package/preview` 复核透出）。
- **适配器兼容结论**：`legado-3@3.26101819` 启用 `contentPagination=True`，单命中/同 URL、普通章内重定向与直接命中紧邻下一章边界时导出 `ruleContent.nextContentUrl` 并附带 `ADAPTER_MAX_PAGES_NOT_ENFORCED` 警告，逗号多分支、单分支多链接命中、重定向跳入下一章边界以及跳过紧邻章直达后续章均以错误阻断；`code-novel-reader@0.7.4` 声明 `contentPagination=False`，遇到 `content.pagination` 时以 `ADAPTER_CONTENT_PAGINATION_UNSUPPORTED`（`fieldPath="content.pagination"`）阻断导出。上述结论来自固定版本上游源码静态核对与离线夹具验证；Android Legado 与 VS Code Code Novel Reader 真机导入及阅读效果仍标为 **待验证**。
- **验收证据**：详见本地全量回归 `scripts/run_p4_verify.ps1`、隔离 PostgreSQL 16 验证 `scripts/run_p4_cloud_verify.ps1`、离线投稿门禁 `scripts/validate_community.py` / `scripts/build_community.py` 与真实站点复测 [pagination-report.json](../data/verification/live-novel-sites/pagination-report.json)。

### 路线图第 2 项：候选质量改进、书籍链接三段入口与 Legado「发现」验收交付

- **状态**：
  - 候选生成与预览诊断、离线带噪声夹具、Standard Ebooks 与 The Literature Page 实网候选直通四段联测：**通过**
  - 「从书籍链接开始」`detail -> toc -> content` 三段入口（同页目录、独立目录、分页正文、异常回归、`blqiuge.cc`《悍戚》实网样本、`search="UNVERIFIED"` 与 `PARTIAL_PASSED`、不放宽社区投稿/四段校验）：**通过**
  - Legado `3.26101819`「发现」静态源码核对、`https://standardebooks.org/ebooks` 实网列表与后续三段联测、`legado-3` 最小发现导出：**通过**；Android 真机实测导入与浏览：**待验证**（缺少真实 Android 设备）
- **候选前后对比证据**（详见 [roadmap2-report.json](../data/verification/live-novel-sites/roadmap2-report.json) 与 [report.json](../data/verification/live-novel-sites/report.json)）：
  - **Standard Ebooks**：旧候选 `searchListSelector="ul > li"`（首条误命中导航 `"Ebooks"`，第 8 项缺失 `search.title`，并触发 `elevenreader.io`/`x.com`/`facebook.com` `CROSS_ORIGIN_URL`）与 `tocListSelector="nav ul > li > a"`（首条误命中 `"Standard Ebooks"` `/`，四段失败 `directChainOk=false`）；新候选选出 `searchListSelector="ol.ebooks-list > li"`（首条 `"The Time Machine"` + 作者 `"H. G. Wells"`）与 `tocListSelector="nav#toc a[href^='text/chapter-'], nav#toc a[href='text/epilogue']"`（保留合法 `nav#toc`，完整覆盖 `I..XII` 全部 12 章与 `Epilogue` 共 13 项，同时忽略前置与 `Endnotes`/`Colophon`/`Uncopyright`），正文选择器使用 `main > section`，同时验证可提取首章 `"I"`（17221 字符）与尾声 `"Epilogue"`（1545 字符，`ok=true`，0 缺失），应用后**无需手工改规则直接通过四段联测**（`directChainOk=true`，0 诊断）。
  - **The Literature Page**：旧候选 `searchListSelector="table tr"`（首条 `search.title` 为空且仅含 `https://www.literaturepage.com/`，`AMBIGUOUS_MATCH` 13 处）与 `tocListSelector="ul > li > a"`（`EMPTY_LIST_MATCH` 0 章，四段失败 `directChainOk=false`）；新候选选出 `searchListSelector=".searchresult"`（首条 `"The Time Machine"` → `/read/thetimemachine.html`）与 `tocListSelector="div.toc > a"`（首条 `"Chapter I"`，13 章），应用后**直接通过四段联测**（`directChainOk=true`，正文 2102 字符）；九页正文分页复测（[pagination-report.json](../data/verification/live-novel-sites/pagination-report.json)）合并且止于第 10 页下一章边界（`FULL_CHAPTER_VERIFIED`、9 页共 20416 字符、`legado-3` 导出含 `ruleContent.nextContentUrl`）。
  - **离线干扰与人工提示**：`tests/fixtures/novel_site_noisy/` 固定复现全站 `<header>`/`<nav>`/`<footer>`、社交链接、`.recommend-list`、「猜你喜欢」、6 条与 10 条「最新章节」`<dl>` 分区（`>6` 条时触发 `HEURISTIC_LATEST_CHAPTERS_CONTAMINATION`）、可信目录区排除疑似有效章节（`toc_nav_toc_ambiguous.html` 触发 `HEURISTIC_TOC_EXCLUDED_CHAPTERS`，定位 `toc.listSelector` 与 `needsManualReview=true`）以及搜索证据不足提示（`HEURISTIC_LOW_CONFIDENCE`）。
- **复审修正与边界巩固**：
  1. **保留已有正文分页与未分析配置**：`core/heuristics.py`（`suggest_full_spec`）与 `analyze_heuristic` 深拷贝 `base_spec`，在全量（`all`）与单段（`content`/`toc`/`detail`/`search`）分析时按字段级合并（`_merge_stage_rule`）更新本轮有样本证据且验证有效的字段，同时保留未参与阶段配置、既有 `content.pagination`、`explore` 以及启发式未识别出的可选字段（如手工配置的 `detail.description` / `detail.coverUrl`）；确有样本证据表明需删除的字段（如同页目录时删除 `detail.tocUrl`）在差异预览中明确标记为 `removed`，并以 `validate_source` 规范化后的同一份合并规则生成预览、差异与可应用候选（覆盖 `novel_site_paginated` 两页导出与自定义简介/封面全量及单段详情回归）。并已将搜索选择器验证与 `search.urlTemplate` 关键词参数识别解耦（`_resolve_search_url_template`）：针对 `?lang=zh&query={keyword}` 搭配样本 `?lang=zh&query=demo`（修复前在单段与全量分析中被误改为 `?lang={keyword}&query=demo` 并致四段联测报 `BROKEN_CHAIN_LINK`），现完整保留 `lang=zh` 与 `query={keyword}` 且应用后四段联测继续通过；新建项目单参数样本（如 `?term=demo`）自动推断为 `?term={keyword}`，多参数无法可靠判定关键词位置时保留其余参数并输出 `HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN`（`fieldPath="search.urlTemplate"`）人工复核提示。
  2. **补齐 Standard Ebooks 章节覆盖**：支持 `nav#toc` 编号章节加叙事性同级章节（`Epilogue` 等）且 `content.body` 选用 `main > section`，同时覆盖 `I..XII` + `Epilogue`；排除可信目录区疑似有效章节时给出 `HEURISTIC_TOC_EXCLUDED_CHAPTERS` 人工复核提示。
  3. **三段联测 AI 审查与修复**：`apps/local-engine/local_engine/schemas.py`、`workbench.py` 与 `RepairAndReviewPanel.vue` 按 `TestRunEntry.chain_mode` 与 `entry_book_url` 范围计算三段指纹与复测（覆盖草稿有/无 `search` 快照、正式版本三段 `chain_test` / `stage_debug` 与三段相关规则/快照变更触发 `409 TEST_RUN_STALE` / `REPAIR_DRAFT_DIVERGED_FROM_VERSION`）；`apply_repair` 对正式版本继续按原版本 `detail`/`toc`/`content` 与续页绑定复测校验，应用时保留当前草稿的 `search` 绑定并同步写入新版本 `sampleRefs`（原正式版本无搜索样本后新增，或原版本绑定 A 而草稿新增 B 均保留当前草稿值且旧正式版本绑定保持原值，三段 `search` 仍为 `UNVERIFIED` 且社区投稿继续要求四段 `full_chain`）。
  4. **持久化建项书籍链接**：新增迁移 `0010_website_entry_book_url`（`websites.entry_book_url`）与 `ProjectSummary.entryBookUrl`，`baseUrl` 维持站源 origin，`WorkbenchView.vue` / `StageSamplesPanel.vue` / `ChainTestAndExportPanel.vue` 围绕同源校验持久化值恢复（覆盖 0 样本刷新、切换项目、引擎重启与 `legacy_v0001_sample.db` 迁移）。
  5. **锁定「发现」正式版本输入**：`workbench.py` `test_explore` 在传入 `ruleSetId` 时验证项目归属（`RULE_VERSION_PROJECT_MISMATCH`）并拒绝内联 `spec`/`detailSample`/`tocSample`/`contentSample`/`continuationSamples` 覆盖（`422 IMMUTABLE_VERSION_OVERRIDE`，精确返回冲突 `fieldPath`），仅允许调用方提供分类页 `exploreSample` 并严格按该版本续页回放；草稿与临时规则仍保留内联调试样本能力。
- **书籍链接三段联测与四段 / 社区门禁对比**：
  - `blqiuge.cc`《悍戚》（`https://www.blqiuge.cc/book/212/`）：因本机代理解析为 Fake-IP `198.18.0.209`，引擎直抓被 `TargetUrlPolicy`（`403 DISALLOWED_TARGET_ADDRESS`）安全拦截后按既有工作流以 `gb18030` 解码并 `mode="manual"` 导入三段样本；启发式自动以 `:not(:nth-of-type(1..6))` 排除顶部 6 条最新章节，选出 `div.listmain dl dd... > a`（688 章，首章 `"第一章 你是何方神圣（上）"`，正文 2634 字符）；三段草稿联测与正式版本 `v1` 回放均通过（`chainMode="book_url"`、`verifiedStages=["detail","toc","content"]`、`unverifiedStages=["search"]`、`stageStatuses.search="UNVERIFIED"`、项目状态 `PARTIAL_PASSED`）。
  - 离线夹具已覆盖同页详情+目录（`valid_novel_same_page_v1.json`）、独立目录+分页正文（`valid_novel_paginated_v1.json` 合并续页并止于下一章边界）、跨源 `bookUrl`（`CROSS_ORIGIN_BOOK_URL`）、链接不匹配（`BROKEN_CHAIN_LINK`）与未过滤最新章节串章回归。
  - `POST /api/v1/community/submissions` 继续严格要求最近通过的同版本 `chainMode == "full_chain"` 四段测试；仅完成 `book_url` 三段的项目在投稿校验时以 `COMMUNITY_SUBMISSION_REQUIRES_VERIFIED_PROJECT`（409）阻断。
- **Legado `3.26101819`「发现」结论与边界**：
  - 经核对固定版本上游 `LegadoTeam/legado@330e606c4d57e08adc056ff8ab7a4132c784da9a`（`BookSource.kt`、`ExploreRule.kt`、`BookSourceExtensions.kt`、`BookList.kt`），Legado 支持 `enabledExplore`、`exploreUrl`（多行 `分类标题::分类URL`）与 `ruleExplore`（`BookListRule`：`bookList`/`name`/`author`/`bookUrl` 等），发现命中书目与搜索共用后续 `ruleBookInfo` → `ruleToc` → `ruleContent` 流程。
  - 在 `https://standardebooks.org/ebooks` 上实网验证列表（12 条，首条 `"Confessions of Zeno"` / `Italo Svevo`）及发现后 `detail -> toc -> content` 三段链路通过（`searchStatus="UNVERIFIED"`，不修改搜索验证状态），并交付最小发现导出 [legado-3-explore.json](../data/verification/live-novel-sites/standard-ebooks/legado-3-explore.json)（`enabledExplore=true`、`exploreUrl`、`ruleExplore`）；未配置 `explore` 的规则保持既有 `legado-3-sample.json` 与 `code-novel-reader-sample.json` 逐字节一致（`CodeNovelReaderAdapter` 在存在 `explore` 时返回非阻断 `OPTIONAL_FIELD_DROPPED_BY_TARGET` 警告）。
- **数据结构与契约兼容性**：
  - `SourceSpec` v1 向后兼容（可选 `explore` 字段）；已同步 `core/schema/source_spec.v1.schema.json`、`packages/api-contracts/openapi.json` 与 `packages/api-contracts/src/generated/openapi.d.ts`；SQLite 新增迁移 `0009_book_url_chain_mode`（`test_run_entries` 表）与 `0010_website_entry_book_url`（`websites.entry_book_url` 列），已验证 `legacy_v0001_sample.db` 可无损迁移至 `0010`（旧项目 `entryBookUrl` 默认 `None`）。

### 路线图第 3 项：采集与专用浏览器 Profile 管理交付

- **状态**：
  - 专用浏览器 Profile 生命周期与独占锁（按站点分配 `site-{websiteId}`、工作台与引擎启动/查看状态/关闭/目标确认清理、交互窗口与动态采集互斥 `409 PROFILE_LOCKED`、启动失败/用户手动关窗/重复关闭/引擎退出资源释放与状态刷新）：**通过**
  - 受控认证测试站登录状态跨引擎重启复用、跨站点 Profile 隔离、清理后登录状态消失与 Cookie/存储/凭据仅保留于专用 Profile 目录：**通过**
  - 采集错误分类、失败步骤定位与人工恢复闭环（区分地址策略拒绝 `address_policy_rejected`、疑似代理 Fake-IP `suspected_proxy_fake_ip` 识别 `198.18.0.0/15`、超时 `timeout` 与 Profile 占用 `profile_locked`，工作台「采集被拒 → 人工粘贴/上传 HTML → 启发式候选 → 四段联测」）：**通过**
  - 网络与数据边界（生产 HTTP 公网校验 / `PolicyEnforcingNetworkBackend` 固定连接 IP / 逐跳重定向复检 / 默认 `tls_verify=True`；受控 Playwright 主文档、子资源及重定向实际行为核对；能力声明与工作台界面如实展示验证范围；Profile 接口本地会话鉴权、跨站点清理 `403 PROFILE_SITE_MISMATCH` 与路径穿越 `422 INVALID_PROFILE_ID`）：**通过**
  - 真实第三方站点登录验收（如外部需登录小说站）：**待验证**（受当前环境缺少真实第三方测试账号且生产模式默认关闭非白名单动态浏览器约束，需在具备目标账号及受控放行环境时按人工/受控补验步骤单独验收）
- **接口、界面与契约同步**：
  - 新增 `GET /api/v1/websites/{website_id}/profile`、`POST /api/v1/websites/{website_id}/profile/launch`、`POST /api/v1/websites/{website_id}/profile/close`、`POST /api/v1/websites/{website_id}/profile/clear`，均受 `require_session` 与 Host/Origin 边界保护；清理接口强制校验 `confirmClear=true`、`confirmProfileId == site-{websiteId}`（及可选 `confirmWebsiteId`），拒绝跨站点清理（403）与路径穿越（422）。
  - 扩展 `ApiErrorDetail`（可选 `step`、`category`、`recoveryHint`、`details`）与 `CapabilitiesResponse.acquisitionPolicy`（`AcquisitionPolicyCapabilities`），并在异步采集任务 `JobResponse.result` / `JobEventDto.data` 透出失败步骤与恢复建议；已同步更新 `packages/api-contracts/openapi.json`、`packages/api-contracts/src/generated/openapi.d.ts` 与前端 `BrowserProfilePanel.vue`、`StageSamplesPanel.vue`、`WorkbenchView.vue`、`JobsMonitorPanel.vue`。
- **网络与浏览器边界实测行为与五项边界加固**：
  - **Profile 根目录与站点路径隔离及稳定锁文件**：`DedicatedProfileManager` 与 `ensure_data_layout` 均以配置 `data_dir` 下的 `profiles/` 为预期根目录；`_assert_safe_profiles_root` 在调用 `resolve()` 前即识别并拒绝 `profiles/` 本身作为符号链接、Windows 目录联接或其他重解析点，使状态查询、打开 Profile、获取独占锁与清理在访问外部目标前即以 `403 INVALID_PROFILE_PATH` 拒绝；同时对站点子目录、锁文件及嵌套子目录链接持续校验，取得独占锁后、递归清理前再次核对目标目录且清理不删除 `.lock` 锁文件，保证跨进程操作竞争同一个稳定锁文件。
  - **动态采集 HTML 文档归属校验**：`DynamicBrowserFetcher.fetch` 在 `page.goto`、等待选择器（`wait_selector`）以及原子读取 `(window.location.href, documentElement.outerHTML)` 前后持续校验主文档地址与主框架导航序号（`nav_seq`），覆盖允许跳转、初始 3xx 未放行拒绝（`403 DYNAMIC_REDIRECT_TARGET_DISALLOWED`）、等待选择器期间切换至未放行地址与读取过程中主文档变更（`409 DYNAMIC_DOCUMENT_CHANGED`）；失败时同步采集与异步采集任务均不落盘新快照、不修改既有样本绑定。
  - **括号安全与结构化诊断 URL 脱敏**：`security.py` 的 `sanitize_text_urls` 修正了 URL 内包含括号导致截断泄漏后缀参数的问题（保留并剥离含括号的路径/查询/片段与用户信息，同时还原外层成对句法标点）；`HttpFetcher`、`DynamicBrowserFetcher`、`InteractiveBrowserManager`、`TargetUrlPolicy` 与 `JobManager` 的导航/超时/异常诊断不再拼接原始异常文本，统一改由已脱敏来源地址、失败步骤、异常类型与可选 `net::ERR_*` 错误码生成结构化诊断，覆盖 Profile 状态、错误响应、异步任务结果、SSE 事件流及 SQLite `jobs`/`job_events` 持久化记录（含括号合成票据测试验证零明文泄漏），同时保持规则执行与明确保存样本 URL 契约不变。
  - `HttpFetcher`（生产默认）：保留公网 unicast 校验（含拦截 `198.18.0.0/15` Fake-IP）、禁用环境变量代理（`trust_env=False`）、固定实际 TCP 连接 IP、`follow_redirects=False` 逐跳复检（重定向至内网/未放行地址在发起目标 TCP 连接前即被阻断，目标收到 0 次请求）与默认 `tls_verify=True`。
  - `DynamicBrowserFetcher` 与 `InteractiveBrowserManager`：生产模式下继续关闭动态采集与交互启动（`403 DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED`）；受控测试模式下通过 `context.route("**/*", ...)` 拦截未放行主文档与 HTTP(S) 子资源（未放行探测服务端收到 0 次请求），对同源允许的 302 跳转记录脱敏 `observedRedirects`，对服务端 302 跳转到未放行地址的场景在导航后置复检及等待/读取校验拒绝返回或保存样本；能力接口与工作台如实展示 `route.continue_()` 后无法可靠拦截服务端 3xx 跳转本身及底层进程通道的已知边界。

### 路线图第 4 项（首批）：跨域搜索、POST 表单搜索与 GBK 编码交付（含复审 4 项加固及首批复审 2 项修正）

- **状态**：
  - 本地核心规则/引擎/工作台与 Playwright 浏览器 E2E（`tests/test_roadmap4_batch1_search_post_gbk.py`、`tests/test_roadmap4_batch1_workbench_e2e.py`，`11 passed in 64.44s`）、全量本地门禁 `scripts/run_p4_verify.ps1`（`111 passed in 646.84s`，既有金样 SHA-256 `legado-3-sample.json=f6f7aa314b96` 与 `code-novel-reader-sample.json=51e44954b307` 保持逐字节不变）、隔离 PostgreSQL 16.16 定向云端回归（`apps/cloud-api/tests/test_cloud_05_roadmap4_batch1_search_post_gbk.py`，`2 passed in 13.66s`，`remainingEphemeralDbs=[]`）与隔离 PostgreSQL 16.16 云端门禁 `scripts/run_p4_cloud_verify.ps1`（`11 passed in 80.86s`，迁移至 `0005_cloud_snap_req_evidence`，`remainingEphemeralDbs=[]`）：**通过**
  - Android Legado `3.26101819` 与 VS Code Code Novel Reader `0.7.4` 真机/扩展实际导入、实时搜索与阅读：**待验证**（缺少真实 Android 设备与本地 VS Code 扩展实机测试，当前以各自固定提交上游源码静态核对与受控夹具契约验证覆盖）
- **四项核心交付与复审加固（含首批复审 2 项修正）**：
  1. **声明式搜索请求模型与绑定 POST 请求证据（复审修正 #1，含云端快照写入原子性修正）**：`SourceSpec` v1（`core/source_spec.py`、`core/schema/source_spec.v1.schema.json`）新增可选 `search.method`（`"GET" | "POST"`，默认 `"GET"`）、`search.allowedOrigin`（显式精确 `https://<host>[:<port>]` 跨域搜索来源，省略默认同源）、`search.formFields`（POST `application/x-www-form-urlencoded` 有序 `{name, value}` 列表）、`search.charset`（请求编码 `"utf-8" | "gbk"`，默认 `"utf-8"`）与显式分离的响应解码字段 `search.responseCharset` / 顶层 `responseCharset`（省略默认 `"utf-8"`）；本地新增迁移 `0011_snapshot_request_evidence`（`snapshot_request_evidence` 表）与云端新增迁移 `0005_cloud_snap_req_evidence`（`page_snapshots` 可空列），持久化并随 `ProjectPackageV1` / `PublicTestEvidence` 传递 `requestMethod`、`requestBodySha256` 与脱敏源站级 `observedRedirects`。`CloudService.create_snapshot` 已先在写入对象存储前执行 `normalize_observed_redirects` 校验与归一化（无效输入返回 `422 INVALID_OBSERVED_REDIRECTS`，不创建 DB 行且零存储写入），并确保 `put_bytes` 之后若发生数据库失败则回滚会话并调用 `delete_key` 清理已写对象（由隔离 PostgreSQL API 回归覆盖重复拒绝、有效请求、旧请求省略证据与提交失败对象清理）。手工粘贴/上传快照不伪造请求或重定向证据；单段预览 `test_stage` 缺失 POST 证据时保持可用并给出非阻断警告 `POST_SEARCH_REQUEST_EVIDENCE_MISSING`，而四段联测、云端 Worker 回放与公开投稿严格核对方法与 POST 请求体 SHA-256（缺失报 `SEARCH_REQUEST_EVIDENCE_REQUIRED` / `COMMUNITY_POST_REQUEST_EVIDENCE_REQUIRED`，换词如 `星海`→`灯塔` 报 `SEARCH_REQUEST_BODY_MISMATCH` at `search.formFields`）。历史 GET 规则、金样导出与旧版项目包 100% 兼容。
  2. **采集出口安全边界、重定向语义与公开投稿凭据守卫（复审修正 #2，含方括号凭据字段识别修正）**：`HttpFetcher` 在发起 DNS/TCP 连接前强制校验阶段来源白名单（搜索阶段允许 `{baseOrigin}` 或 `{baseOrigin, allowedOrigin}`，`detail`/`toc`/`content` 严格仅限 `{baseOrigin}`；初始越权返回 `403 DISALLOWED_TARGET_ORIGIN`、重定向跳转至未声明第三方来源返回 `403 DISALLOWED_REDIRECT_ORIGIN`，未放行服务端收到 `0` 次请求），每跳继续复检 `TargetUrlPolicy`（公网 IP、固定 TCP IP、TLS 校验、统一超时与大小上限）；明确实现 POST 重定向语义（`301`/`302`/`303` 切换为 `GET` 并丢弃请求体及 `Content-Type`/`Content-Length`，`307`/`308` 保留 `POST`、原始请求体与 `Content-Type`）；响应按声明编码解码（`gbk` 映射 WHATWG 超集 `gb18030`）；任何来源/策略/重定向失败均保证零快照落盘与零状态变更。公开社区投稿全入口（本地预览/确认、`validate_community.py`、`build_community.py`）无条件运行 `core/community.py` 的 `scan_credential_form_fields`（不被目标适配器错误短路），现已支持按方括号及分隔符识别 `user[password]`、`password[]`、`auth[token]` 等常见方括号凭据字段形式（返回 `COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN`、`fieldPath="search.formFields[i].name"`，**零字段值回显**），并经 `test_r4_b1_07b_bracket_credential_fields_cnr_and_normal_search_fields` 覆盖 Code Novel Reader 单目标预览、确认生成与离线校验，同时验证 `search[query]`、`searchkey` 等常规搜索字段及本地私有采集/四段联测/正式版本回放仍完整可用。
  3. **工作台到正式版本、历史回放与云端闭环**：本地引擎新增 `POST /api/v1/websites/{website_id}/capture/search`，工作台 `RuleEditorPanel.vue` / `StageSamplesPanel.vue` / `ChainTestAndExportPanel.vue` / `DebugInspectorPanel.vue` 展示绑定快照请求证据与 `adapterCheckResult.verificationScope`，打通「配置 → 一键按草稿搜索采集与错误反馈 → 四段联测 → 保存正式版本 → 篡改草稿后不可变 `ruleSetId` 历史回放 → 兼容检查 → 导出」闭环；本地快照存储维持规范 UTF-8 并泛化 `ContentPageAlias` 支持重定向搜索 `requestedUrl` 离线重放；云端 PG 经 `0004_cloud_snap_requested_url` + `0005_cloud_snap_req_evidence` 支持跨源 POST+GBK 导入、Worker 严格 POST 体哈希回放、适配器检查与回导出。
  4. **固定版本适配器收紧与实测重定向门控（复审修正 #3、#4）**：经逐行核对 `LegadoTeam/legado@330e606c`（`AnalyzeUrl.kt:180,218-265,346-374`）与 `test_r4_b1_09` 运行期关键词字节对比（中文、空格、`&`、`=`、`'`、`"`、`\`），确认 Legado 在 JSON 解析与 `&`/`=` 拆分前直接拼接原始 `{{key}}` 到 `"body"`（导致 `"`/`\` 破坏 `UrlOption` JSON 静默降级为空 `GET`，`&` 拆分表单字段）且无安全声明式非 JS POST 表单绑定，已将 `Legado3Adapter` 收紧为 `httpMethods=["GET"]`、`postFormSearch=False`、`gbkPostRequestEncoding=False`，对 POST 明确阻断 `ADAPTER_LEGADO_POST_FORM_UNSUPPORTED`（`fieldPath="search.method"`），同时保留 GET+UTF-8、GET+GBK（`<url>,{"charset":"gbk"}`）与跨源 GET 支持并文档明示查询分隔符边界。`CodeNovelReaderAdapter`（`xiaoyangxea/code-novel-reader@7d8215c7` `0.7.4`）保持跨源与 POST+UTF-8/GBK 支持（阻断 GET+GBK `ADAPTER_CNR_GET_CHARSET_UNSUPPORTED`），并新增基于实测 `observedRedirects` 的统一门控（本地检查/导出/投稿、云端检查/导出、离线 `validate_community.py`/`build_community.py` 一致）：实测跨源 `307`/`308` 保 `POST` 阻断 `ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED`（`fieldPath="search.urlTemplate"`，`verificationScope="OBSERVED_REDIRECTS_VERIFIED"`）；跨源 `303->GET` 与同源 `307`/`308` 放行；缺少实测重定向证据时标注 `verificationScope="STATIC_RULE_ONLY_REDIRECT_UNVERIFIED"` 并输出非阻断警告 `ADAPTER_CNR_POST_REDIRECT_UNVERIFIED`；两者对显式 GBK 响应解码均输出非阻断警告 `ADAPTER_RESPONSE_CHARSET_AUTO_DETECTED`（详见 [source-and-adapters.md](source-and-adapters.md)）。

### 路线图第 4 项（第 2 批）：XPath、JSONPath 与后置正则规则扩展（含第 2 批复审 3 项修正）

- **状态**：
  - 规则引擎（`core/rule_engines.py`、`core/source_spec.py`、`core/runner.py`、`core/inspector.py`）、双阅读器适配器（`adapters/legado3.py`、`adapters/code_novel_reader.py`）、本地与云端 `sampleFormat` 持久化/导入导出/回放迁移（SQLite `0012_snapshot_sample_format` / PostgreSQL `0006_cloud_snap_sample_format`）、工作台编辑/预览/调试/四段混合闭环（`apps/web`）、第 2 批复审 3 项修正与新增/既有定向回归（`tests/test_roadmap4_batch2_xpath_jsonpath_regex.py` `test_r4_b2_01`–`08`、`tests/test_roadmap4_batch2_workbench_e2e.py`、`tests/test_p2_04_code_novel_reader_and_migration.py`、`tests/test_roadmap4_batch1_search_post_gbk.py`，`22 passed in 72.48s`）、全量本地门禁 `scripts/run_p4_verify.ps1`（`120 passed in 630.93s`，含社区目录校验/构建 `indexSha256=37dbd067b63c...`、OpenAPI/Schema/TS 契约生成、Vue 3 根路径/子路径构建及既有金样 `legado-3-sample.json=f6f7aa314b96` / `code-novel-reader-sample.json=51e44954b307` 逐字节不变）以及隔离 PostgreSQL 16.16 云端门禁 `scripts/run_p4_cloud_verify.ps1`（`12 passed in 74.92s`，迁移至 `0006_cloud_snap_sample_format`，含 `apps/cloud-api/tests/test_cloud_06_roadmap4_batch2_xpath_jsonpath_regex.py`，`remainingEphemeralDbs=[]`）：**通过**
  - 本机 Java 正则对照：`java` (Java 23) `java.util.regex.Pattern` 对照测试与 Studio `Legado3Adapter` 一致通过（`test_r4_b2_08`）
  - Android Legado `3.26101819`（`LegadoTeam/legado@330e606c`，`JsoupXpath 2.5.3` + `json-path 3.0.0`）与 VS Code Code Novel Reader `0.7.4`（`xiaoyangxea/code-novel-reader@7d8215c7`）真机/扩展实际导入、`@XPath:` / `@Json:` / `##pat##$group###` 运行时效果对比：**待验证**（受环境缺少 Android 真机与本地 VS Code 扩展实机约束，当前以固定提交源码逐行核对、本机 Java `Pattern` 对照与受控夹具契约测试覆盖）
- **核心交付与复审修正内容**：
  1. **三类声明式规则语义与可硬中断执行预算（含第 2 批复审修正 #1：`core/rule_engines.py`、`core/runner.py`、`core/inspector.py`）**：保留 `css_v1` 为省略 `ruleType` / `listRuleType` 时的默认行为（既有 `valid_novel_v1.json` 规范 SHA-256 与金样 `legado-3-sample.json`=`f6f7aa314b96` / `code-novel-reader-sample.json`=`51e44954b307` 保持逐字节不变）。接通 HTML 上的 `xpath`（`lxml.html`）与 JSON 上的 `jsonpath`（纯 Python 有界解析与求值，禁用过滤脚本/函数调用及 `extract="attr"`；同阶段混用 HTML 与 JSONPath 报 `MIXED_STAGE_SAMPLE_FORMAT`；样本类型不匹配报 `SAMPLE_TYPE_MISMATCH`），以及基于提取文本的后置正则匹配/捕获组（`regex: {pattern, group, flags}`，`REGEX_NO_MATCH` / `REGEX_GROUP_OUT_OF_RANGE` / `REGEX_GROUP_UNMATCHED` 精确定位到 `.regex` / `.regex.group`）。全部执行器内置可验证预算（XPath 长度 240 / 步数 24 / 谓词 12 / 谓词嵌套深度 `MAX_XPATH_PREDICATE_DEPTH=2` / 并集 6 / DOM 5000；JSONPath 长度 200 / 段 24 / 通配递归 4 / 深度 32 / 节点 20000 / 步数 50000；结果 2000 / 超时 500ms；Regex 长度 256 / 捕获组 20 / AST 128 / 重复上限 100 / 输入 200000 字符）。复审修正明确区分**执行前硬上限**（语法/AST/复杂度/深度/节点数在进入 C 层或搜索前阻断）与**执行后检查**（XPath C 层返回后校验 `MAX_RULE_EXECUTION_MS=500` 与 `MAX_RULE_MATCHES=2000`）；JSONPath 在遍历每 256 步实时检查耗时；后置正则在隔离常驻子进程 `_RegexSandboxWorker` 中运行（`run_regex_search_bounded`），对通过静态校验且长度未超限的高开销正则样本触发超时后**立即 `kill()` 终止子进程**，返回指向对应 `.regex` 的 `RULE_BUDGET_EXCEEDED`，并在后续正常请求时自动重启干净子进程恢复服务（由独立线程看门狗保护的 `test_r4_b2_06` 验证）。
  2. **XPath 列表项作用域隔离与求值错误结构化诊断（含第 2 批复审修正 #2：`core/rule_engines.py`、`core/runner.py`、`core/inspector.py`）**：在 `scope="item"` 下通过词法 Token 检查 `_find_xpath_item_scope_violation` 拒绝表达式任何位置（含分组 `(...)`、谓词 `[...]`、并集、运算符右侧与函数参数内）出现绝对路径 `/` / `//` 以及 `..`、`parent::`、`preceding-sibling::`、`following-sibling::`（报 `XPATH_ITEM_SCOPE_MUST_BE_RELATIVE`），同时在运行期将带父节点的列表项以独立深拷贝子树 `copy.deepcopy(root)` 求值，从物理上隔离兄弟行与外层节点（`test_r4_b2_07` 已用两条不同书名与章节链接的搜索与目录行验证每行仅提取自身字段，并在单行循环命中 `RULE_BUDGET_EXCEEDED` / `XPATH_EVAL_ERROR` 时提前中止）；将编译通过但求值阶段失败的 `etree.XPathError`（如 `unknown_fn()`、`substring('abc')`）统一捕获转换为带精确 `fieldPath` 的 `XPATH_EVAL_ERROR`（覆盖 `listSelector` 与各阶段字段选择器，经 `test_stage`、`/api/v1/rules/preview` 与 `/api/v1/tests/runs` 联测验证，无未捕获异常或 500）。
  3. **工作台、历史回放、项目包与云端同步闭环**：本地 SQLite（`0012_snapshot_sample_format`）与云端 PostgreSQL（`0006_cloud_snap_sample_format`）新增可空 `page_snapshots.sample_format`（无显式或 JSON 推断时维持 `None` 不扰动历史指纹），透传 `ProjectPackageV1`、`CloudWorker` 与包导出；工作台 `StageSamplesPanel.vue`（样本格式 `auto/html/json`、`.json` 上传与快照格式标识）、`RuleEditorPanel.vue`（各阶段 `listRuleType`/`ruleType`/`extract` 与 `regex` 编辑、失败 `fieldPath` 逐段预览）与 `DebugInspectorPanel.vue`（JSON 样本 `domTree.root = null` 提示、`fieldHits` 显示 `ruleType`/`regex`）全链路打通；已运行混合使用 JSONPath（`search`）+ XPath+正则（`detail`/`content`）+ CSS（`toc`）的四段流程、保存不可变 `v1`、破坏草稿并切换草稿样本后重放原 `v1`、项目包导入导出与 `legacy_v0001_sample.db` 升级验证。
  4. **固定阅读器版本等价性门控、Legado 正则标志堵漏与三入口一致（含第 2 批复审修正 #3：`adapters/legado3.py`）**：严格对照 Legado `3.26101819`（`AnalyzeRule.kt:554-555`、`AnalyzeByJSonPath.kt:49-50`、`JsoupXpath 2.5.3` + Java `java.util.regex.Pattern`）与 Code Novel Reader `0.7.4`（`src/source-rules.ts:26-40`），工作台兼容检查、实际导出与社区预览/生成/`validate_community.py` 离线门禁共享统一判定：`legado-3` 导出 `@XPath:`（含 `/allText()`/`/@attr`）、`@Json:` 与 `##pat##$group###`，阻断 JsoupXpath 不支持函数（`ADAPTER_LEGADO_XPATH_UNSUPPORTED`）、标量非确定性 JSONPath 列表拼接差异（`ADAPTER_LEGADO_JSONPATH_SCALAR_LIST_UNSUPPORTED`）、正则环视与边界锚点分歧（`ADAPTER_LEGADO_REGEX_CONTEXT_ASSERTION_UNSUPPORTED`）、分隔令牌冲突（`ADAPTER_LEGADO_REGEX_SYNTAX_CONFLICT` / `ADAPTER_LEGADO_RULE_SYNTAX_CONFLICT`），并通过 `_has_legado_python_only_regex_syntax` 扫描作用域与全局内联标志及 Python 专有扩展（如 `(?a:...)`、`(?ai:...)`、`(?iL:...)`、`(?u:...)`、`(?a-i:...)`、`(?a)`、`(?P<...)`、`(?P=...)`、`(?#...)`，精准定位到 `<field>.regex.pattern` 并返回 `ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX`），同时完整保留可等价表达的 `i`/`m`/`s`/`x` 内联/作用域标志（如 `(?i:...)`、`(?m)`、`(?s)`、`(?i-m:...)`）及捕获组（已通过 `test_r4_b2_08` 对工作台/导出/投稿与 `validate_community.py` 一致性及本机 Java 23 `Pattern.compile` 对照）；`code-novel-reader` 对任何 `xpath`/`jsonpath`/`regex` 返回字段级 `ADAPTER_CNR_XPATH_UNSUPPORTED`、`ADAPTER_CNR_JSONPATH_UNSUPPORTED` 与 `ADAPTER_CNR_REGEX_UNSUPPORTED`（详细对照表见 [source-and-adapters.md](source-and-adapters.md)）。

### 路线图第 4 项（第 3 批）手动多协议 AI Provider 与 Windows 系统凭据存储

- **状态**：
  - Windows 系统凭据后端（`apps/local-engine/local_engine/ai/credentials.py`，纯标准库 `ctypes` + `advapi32.dll` `CredWriteW`/`CredReadW`/`CredDeleteW`/`CredEnumerateW`/`CredFree` + 跨进程锁 `.lock` / `credential_state.json` + WAL 备份日志 `credential_state.db`）、多协议原生 Provider 与路由（`openai_compatible`、`anthropic` `/v1/messages`、`gemini` `v1beta :generateContent`）、工作台凭据生命周期与多协议管理界面（`apps/web/src/components/workbench/CandidatesAndAiPanel.vue`、`RepairAndReviewPanel.vue`）、OpenAPI / TypeScript 契约同步（`packages/api-contracts`）、第 3 批四轮复审共 12 项修正、第 3 批新增 3 项回归（`test_r4_b3_14`–`16`，先复现 `3 failed, 13 deselected in 20.96s`，修复后 `3 passed, 13 deselected in 53.91s`）、`test_p1_03_heuristics_and_ai_provider.py` + `test_p3_02_review_repair_patch_and_retest.py` + `tests/test_roadmap4_batch3_ai_credentials_and_providers.py` + Playwright 工作台 E2E `tests/test_roadmap4_batch3_workbench_e2e.py`（`23 passed in 237.66s`）、上一轮全量本地门禁 `scripts/run_p4_verify.ps1`（`137 passed in 843.65s`，含离线社区校验/构建 `indexSha256=37dbd067b63c...`、OpenAPI/Schema/TS 契约与 `legacy_v0001_sample.db` 同步、Vue 3 根路径/子路径构建 `1.47s` / `1.44s` 及金样 `legado-3-sample.json=f6f7aa314b96` / `code-novel-reader-sample.json=51e44954b307` 不变）以及 Windows 凭据管理器残留检查（`remaining_test_creds: []`）：**通过**（本轮复审修正仅涉及 `apps/local-engine` 与测试及复审文档，未改动共享契约、`core/`、`apps/cloud-api/` 或项目包路径；隔离 PostgreSQL 16.16 云端门禁 `scripts/run_p4_cloud_verify.ps1` 此前已以 `12 passed in 89.47s`、`remainingEphemeralDbs=[]` 通过）
  - 真实外部账号在线模型调用（OpenAI / Anthropic / Google Gemini 公网真实 API Key 与账单配额）与真实阅读器真机/扩展导入：**待验证**（受本地测试不依赖外部商业账号及缺少真实设备约束，当前以受控 HTTP 模拟服务端按各自官方协议核对，真实外部账号调用与真实阅读器实机导入保留至第 6 项统一验收）
- **核心交付与复审修正内容**：
  1. **Windows 系统凭据存储、显式降级、跨模式删除、预写式删除隔离与跨实例协调（含第 3 批四轮复审修正：`credentials.py`、`main.py`、`workbench.py`）**：SQLite `ai_providers` 仅保存 `credential_ref` 与元数据，密钥由 `ManagedCredentialStore` 交由 `WindowsCredentialManagerStore`（命名空间隔离于 `{namespace}:cred:{providerId}`）持久化；系统凭据不可用时不静默降级，显式返回 `CREDENTIAL_STORE_UNAVAILABLE` 并要求用户经工作台或 `PUT /api/v1/ai/credential-store/mode` 主动选择 `session_memory` 会话内存模式。经复审修正：`ManagedCredentialStore` 通过 `_state_guard`（线程 `RLock` + `credential_state.lock` 跨进程独占锁）与 `_reload_state_locked` 在每次状态读取和变更前实时重读 `credential_state.json` 及 SQLite WAL 备份日志 `credential_state.db`；`delete_secret` 与 `delete_provider` 在清除系统库与内存副本前即先将 `pending_delete` 持久化至状态文件与 WAL 备份日志（若两处均持久化失败则在未修改系统凭据前中止返回 `503 CREDENTIAL_STATE_PERSISTENCE_FAILED`；若仅状态文件写入失败或系统库删除同时失败则保留持久 `pending_delete` 隔离状态并返回准确错误与恢复提示；若系统库删除成功但状态文件持久化失败同样保留 `pending_delete` 直至存储恢复并重试清理），保证经历引擎多次重启、存储模式切换、编辑端点及工作台 `enabled: true` 无密钥保存时均保持 `AI_CREDENTIAL_PENDING_CLEANUP` 阻断，零误发请求（`test_r4_b3_05`、`test_r4_b3_08`、`test_r4_b3_13`、`test_r4_b3_16`）。
  2. **原生多协议 Provider、分任务绑定、禁止旧密钥随端点/协议编辑迁移与同配置版本外发门控（含第 3 批第 3–4 轮复审修正：`anthropic_provider.py`、`gemini_provider.py`、`openai_provider.py`、`router.py`、`workbench.py`、`jobs.py`）**：保留 `openai_compatible` 并规范化 `/v1`，新增原生 `anthropic`（`x-api-key` + `anthropic-version: 2023-06-01`）与原生 `gemini`（`x-goog-api-key` 请求头鉴权、过滤 `generateContent` 模型与 `systemInstruction` + JSON Schema 结构化输出），接通 `rule_candidate` / `rule_review` / `rule_repair` 三任务绑定与精确错误映射。第 3–4 轮修正后：`upsert_provider` 与 `ManagedCredentialStore.anchor_credential_binding` 在工作台和 API 编辑 `endpoint` 或协议 `kind` 且省略 `apiKey`（或在 `session_memory` 下修改系统库已有 Provider 端点后切回系统库模式）时保留原 `(endpoint, kind)` 凭据绑定，绝不将旧密钥迁移至新端点或新协议，校验、`preview-payload`（生成/审查/修复）及同步/异步发送入口统一返回 `AI_CREDENTIAL_CONFIG_MISMATCH`；覆盖无 `bindings` 旧版 `credential_state.json`、缺失状态文件升级及系统库既有未托管密钥场景；仅修改显示名/超时的同端点协议编辑保留可用。同时 `previewToken` 与异步任务外发前 `_verify_or_fail_stale_job` 核对同配置版本并返回可重确认 `AI_CONFIG_STALE`。经双模拟端点（`mock_old` / `mock_new`）及 Anthropic 模拟端点 `test_r4_b3_11`、`test_r4_b3_14` 断言：`old_url` 绝不收到新密钥或轮换密钥，`new_url` 与新协议端点也绝不收到旧密钥。
  3. **发送预览绑定、统一 `rule_candidate` 脱敏边界与 `session_memory` 下持久凭据脱敏（含第 3 批前两轮复审修正：`workbench.py`、`credentials.py`、`common.py`、`contracts.py`、`jobs.py`）**：`preview_ai_payload`、`_compute_ai_preview_fingerprint` 与 `prepare_ai_generation` 共用 `_build_redacted_generate_payload`（同时递归脱敏字典键与值），并在 `preview_ai_payload`、`prepare_ai_generation`、`persist_ai_generation_result` 与 `_build_repair_preview_context` 中调用 `ManagedCredentialStore.prime_redaction_secrets`——即便引擎直接以 `session_memory` 模式启动，亦会非破坏性地读取系统库中可访问的已持久化凭据仅用于脱敏记忆（不改变激活模式、认证头仍严格按当前模式取密钥），确保 `failureContext`/HTML/草稿规则/`pageUrl` 在预览与请求体一致脱敏；模型回显该密钥于 `rationale` 时脱敏，若含于结构化 `candidateSpec` 则在同步接口、异步任务与冷实例直接持久化入口统一拒绝入库并返回 `AI_CANDIDATE_SECRET_REJECTED`；`SecretRedactingFilter` 同时挂载于 `local_engine` 与 `local_engine.ai`，日志及 SQLite AI/任务表零泄漏，同时原始 `PageSnapshot` 完整可用（由先失败复现再通过的 `test_r4_b3_06` 与 `test_r4_b3_10` 验证）。
  4. **Provider 与凭据的跨实例更新隔离、中断 WAL 恢复、提交失败与双失败一致性（含第 3 批第 3–4 轮复审修正：`workbench.py`、`credentials.py`）**：`upsert_provider` 与 `rotate_provider_credential` 在写入 Windows 系统凭据前经 `_state_guard` 跨实例互斥并将 WAL `pending_write` 意图同时持久化至 `credential_state.json` 与 `credential_state.db`；若在系统库写入新密钥后、SQLite 提交前发生进程中断（`_SimulatedCrash`），共享同一 `data_dir` 的其他已运行并发实例（实时重载状态）与新重启实例均立即识别不一致状态并返回 `AI_CREDENTIAL_INCONSISTENT`，绝不会把未提交新密钥发往已提交旧端点，且支持后续安全重试完成后恢复双向同步验证；若 `session.commit()` 失败，先 `session.rollback()` 并尝试 `rollback_put_secret`：仅当清理或恢复真正成功时才返回 `500 PROVIDER_PERSISTENCE_FAILED` 提示已回滚；若恢复/清理同时失败，记为 `inconsistent` 并返回 `500 PROVIDER_CREDENTIAL_INCONSISTENT`（绝不声称已回滚），在当前运行期、并发实例及重启后均阻止校验和生成（`AI_CREDENTIAL_INCONSISTENT`）（由先失败复现再通过的 `test_r4_b3_07`、`test_r4_b3_09`、`test_r4_b3_12`、`test_r4_b3_15` 验证，含双模拟端点零错发断言）。

  5. **跨实例凭据提交与隔离恢复（`test_r4_b3_17`、`test_r4_b3_18`）**
     - `credential_state.mutation.lock` 将同一数据目录的 Provider 保存、轮换和删除从 SQLite 读取串行化到凭据绑定确认或回滚。读取继续使用短时状态锁，以便观察已落盘的 `pending_write`。A 完成提交后，B 才能写入自己的密钥。B 在 SQLite 提交前中断时，重建引擎仍返回 `AI_CREDENTIAL_INCONSISTENT`，请求数为 0。显式重试成功后，只有 B 的端点收到 B 的密钥。
     - 引擎重新加载状态时以持久化的隔离记录为准。持久化均失败时保留本地阻断，直到确认新版本凭据已提交且共享状态中没有待处理记录。A 删除失败、B 重新录入密钥成功后，A 无需重启即可用新密钥校验。
     - 修复前两条新增回归均复现失败（`2 failed, 16 deselected in 13.56s`）。修复后仅复跑 `test_r4_b3_15` 至 `test_r4_b3_18`（`4 passed, 14 deselected in 90.01s`）。

### 路线图第 5 项（第 1 批）本地项目备份与恢复

**状态为通过。** 工作台支持预览并下载本地备份，以及选择文件、预览、确认恢复为新项目。

#### 备份范围

- 默认保存项目名称、站点、书籍入口、采集策略、已保存草稿、正式版本及其当前版本和回滚关系。有社区来源时保留其来源记录。仅将显式勾选的样本及关联写入备份，保留阶段、续页顺序、重定向别名与请求摘要证据。
- 预览逐项显示草稿和各版本已含及缺少的阶段、已含和省略的续页数，以及实际可回放范围。分页正文经离线运行验证后才显示「已验证整章可回放」。浏览器 Profile、系统凭据、AI 密钥、日志和本机存储路径排除在外。样本或规则中检测到本机路径或已知密钥时拒绝打包，保留原数据和样本摘要。
- 工作台备份在共享 `ProjectPackageV1` 外携带书籍入口和草稿绑定。云端包结构和只读 SQLite 导出 CLI 沿用原契约，工作台也可以读取原有的 `ProjectPackageV1` 文件。恢复请求上限为 16 MiB。

#### 恢复验证

- 预览校验包结构、正式规则和规则摘要、样本大小与 SHA-256、样本阶段及版本引用。无效草稿保留并显示规则诊断。确认凭据将当前本地会话、目标项目 ID 和已预览的内容摘要绑定，30 分钟内重复确认同一次预览返回已创建的新项目。提交失败清理本次写入，原确认可重试。
- 默认包恢复后，草稿和历史正式规则均可打开。历史显示无绑定样本，离线联测准确返回 `VERSION_MISSING_BOUND_SAMPLES`。显式选择四段样本和续页后，恢复保留草稿与正式版本的样本绑定，历史版本离线复测合并两页并达到 `FULL_CHAPTER_VERIFIED`，正文命中续页标记且排除下一章。Playwright 实测完成两条工作台路径。
- 篡改已预览内容、正式规则摘要、样本摘要或阶段引用均被拒绝。注入提交失败后，本次新样本目录、文件及关联记录全部回滚，源项目、原样本和恢复前的数据库记录保持完整。用原确认重试成功，并发重复确认只产生一个目标项目。

#### 定向验收命令

- 新增测试及直接回归共 **8 passed, 1 warning in 26.18s**。包括工作台浏览器流程、运行时 OpenAPI 与提交契约对照、`0001` 旧库 CLI 只读导出、云端包校验兼容、正式版本分页预览及 POST/GBK 版本绑定回归。警告来自 Starlette 的 `TestClient` 对 HTTPX 的弃用提示。

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -m pytest -q tests/test_roadmap5_project_backup.py `
    tests/test_content_pagination.py::test_content_pagination_formal_preview_pins_all_inputs `
    tests/test_roadmap4_batch1_search_post_gbk.py::test_r4_b1_04_full_api_loop_immutable_replay_and_submission_gates
```

- 契约生成 `./.venv/Scripts/python.exe scripts/export_contracts.py` 与 `npm --prefix packages/api-contracts run generate` 均通过。OpenAPI 与 TypeScript 类型已同步。
- 前端检查 `npm --prefix apps/web run typecheck` 通过。`npm --prefix apps/web run build` 通过，构建产物供上述 Playwright 验收使用。
- 第 1 批验收的全量门禁留待阶段验收。可复用测试用例在下列第 2 批交付。

### 路线图第 5 项（第 2 批）可复用联测用例

**状态为通过。** 工作台联测表单可在当前本地项目内新建、加载、更新和删除用例。

#### 用例保存范围

- SQLite 迁移 `0013_test_cases` 保存用例名称、四段或书籍链接三段模式、对应的搜索关键词或书籍链接，以及现有 `ChainAssertions`。工作台支持书名、正文片段、续页片段、排除下一章片段、最少正文页数，以及详情、目录和首章断言。
- 每次运行时选择当前草稿或本项目的正式版本。沿用原联测执行器读取目标绑定的阶段样本与续页，已保存的用例可直接重跑。表单中未保存的输入可单独临时联测。用例更新和重跑均校验所加载的修订号，避免误用其他窗口刚保存的输入。
- 报告保留运行当时的用例 ID 和名称、入口模式、关键词或书籍链接、断言、规则目标及样本绑定。工作台可切换查看历史报告。编辑或删除用例后，原报告可完整读取。

#### 定向验收结果

- 四段分页用例跨引擎重启重新加载，以同一份断言离线回放正式 v1，合并两页并达到 `FULL_CHAPTER_VERIFIED`。移除草稿续页后，草稿仍按原有规则报告最少页数断言失败，正式版本继续使用原绑定续页。`0012` 的原有联测记录经迁移仍可读取。
- 三段用例分别运行草稿和正式版本并通过，搜索阶段均为 `UNVERIFIED`。四段用例缺少搜索样本时，草稿返回 `MISSING_STAGE_SAMPLES` 和 `samples.search`，正式版本返回 `VERSION_MISSING_BOUND_SAMPLES` 和 `ruleSet.samples.search`。
- 跨项目运行、修改或删除用例，以及选择其他项目的正式版本均被拒绝。过期修订号被拒绝。修改名称和断言、再删除用例后，原报告仍保留原始输入、目标和结果。Playwright 复现从工作台保存、刷新加载、选择正式版本运行、修改、删除及浏览旧成功报告。

#### 实际执行命令

- 新增验收与直接联测回归共 **7 passed, 1 warning in 27.94s**。警告来自 Starlette 测试客户端对 HTTPX 的弃用提示。

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -m pytest -q tests/test_roadmap5_test_cases.py `
    tests/test_content_pagination.py::test_content_pagination_engine_auto_capture_versions_and_errors `
    tests/test_roadmap2_heuristics_book_url_explore.py::test_roadmap2_api_book_url_3stage_explore_and_submission_guard `
    tests/test_roadmap4_batch1_search_post_gbk.py::test_r4_b1_06_post_request_evidence_manual_vs_live_and_legacy_migration `
    tests/test_roadmap4_batch2_xpath_jsonpath_regex.py::test_r4_b2_05_local_api_hybrid_loop_historical_replay_and_legacy_migration
```

- 契约 `./.venv/Scripts/python.exe scripts/export_contracts.py` 与 `npm --prefix packages/api-contracts run generate` 均通过。验收用例确认运行时 OpenAPI 与仓库契约一致。
- 前端 `npm --prefix apps/web run typecheck` 与 `npm --prefix apps/web run build` 均通过。Playwright 使用本次构建验证工作台。
- 第 2 批验收的全量门禁留待阶段验收。本地快照保留期与清理在下列第 3 批交付。

### 路线图第 5 项（第 3 批）本地快照保留期与清理

**状态为通过。** 工作台为当前项目保存快照保留天数，重启后继续生效。默认不限期，已有快照保留原行为。设置与清理分别提交，清理须由用户先预览再确认。

#### 清理资格

- 以采集时间计算保留期。仅允许清理当前项目中过期且无有效引用的快照。预览显示可清理数量、预计释放字节数、受保护快照及原因、需重试的文件，以及无法核验的位置。
- 草稿、正式版本、历史联测和修复记录的阶段样本及续页受保护。检查正式版本的外键和草稿、联测分页报告、修复预览及复测报告中保存的快照 ID。项目有排队或运行中的任务，或引擎正在读取该项目的样本时，暂缓清理该项目的快照。
- 确认限于同一会话已预览的样本和待删文件，并在 SQLite 写事务内重新核对项目归属、保留期、引用和路径。预览后的新增样本与新增绑定均跳过。一次确认后，之前跳过的快照需重新预览才可清理。

#### 失败恢复

- `0014_snapshot_retention` 增加保留期设置和待删文件记录。一个事务同时登记待删文件并移除快照记录。数据库提交失败时回滚，原记录和文件可用。文件删除前核对快照目录、路径别名、大小及 SHA-256，目录联接和路径越界不参与清理。
- 文件删除失败时保留待删记录。可重复确认重试已登记的文件，或在引擎重启后重新预览并确认。文件已删而待删记录仍在时，重试只清除该记录。若同一路径被其他内容替换，则保留该文件与待删记录。新的备份和样本查询只使用仍登记的快照。

#### 定向验收结果

- 默认不限期确认产生零删除。设置跨重启生效后，仅删除过期且无引用的快照。近期快照、草稿与正式版本绑定、历史联测及修复引用样本仍可读取。正式历史版本离线合并两页并保持 `FULL_CHAPTER_VERIFIED`，备份包中的阶段与续页引用均指向实际包含的样本。
- 验证跨项目确认被拒绝、任务进行中暂停清理、预览后新增绑定和新增候选跳过、确认时重新核对不限期设置，以及路径越界拦截。注入数据库提交失败与文件占用后，验证原始记录回滚、其他文件照常清理、待删文件跨重启重试和重复确认幂等。模拟文件内容被替换时验证零误删。
- 新增保留期用例及直接影响的备份与联测回归共 **8 passed, 1 warning in 17.60s**。警告为 Starlette 测试客户端对 HTTPX 的弃用提示。Playwright 通过保存设置、刷新、预览查看受保护项、确认清理的工作台流程。

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -m pytest -q tests/test_roadmap5_snapshot_retention.py `
    tests/test_roadmap5_project_backup.py::test_backup_restore_round_trip `
    tests/test_roadmap5_test_cases.py::test_four_stage_saved_case_reopens_and_replays_bound_chapter `
    tests/test_roadmap5_test_cases.py::test_book_case_scope_and_history_survive_edit_and_delete
```

- 契约生成 `./.venv/Scripts/python.exe scripts/export_contracts.py` 与 `npm --prefix packages/api-contracts run generate` 均通过。验收用例确认运行时 OpenAPI 与提交契约一致。
- 前端 `npm --prefix apps/web run typecheck` 与 `npm --prefix apps/web run build` 均通过。Playwright 使用本次构建。
- 第 3 批验收的全量门禁留待阶段验收。云端登录与项目工作台入口在下列第 4 批交付。

### 路线图第 5 项（第 4 批）云端登录与项目工作台入口

**状态为通过。** 顶部导航、概览和本地工作台均提供云端工作台入口 `#/cloud`。本地工作台 `#/workbench` 与静态社区 `#/community` 保留各自入口和连接状态。

#### 云端连接与会话

- 在 `#/cloud/login` 填写云端 API 基址，或在构建时通过 `VITE_CLOUD_API_URL` 预填。支持 HTTPS 及本机回环 HTTP。登录和注册前检查 `/api/v1/system/health` 是否返回云端模式。地址未配置、服务类型不匹配或连接失败时，界面提供填写地址、检查服务和允许来源、重试连接的指引。
- 本机可用 `scripts/start_cloud_api.ps1` 启动已有 PostgreSQL 环境上的云端服务，默认基址为 `http://127.0.0.1:18520`。跨源访问时，通过 `BSS_CLOUD_ALLOWED_ORIGINS` 配置实际网页来源，例如 `http://127.0.0.1:18420`，多个来源以逗号分隔。云端默认仅接受同源浏览器读取，跨源时显式允许来源、所需方法及 Bearer 请求头。
- 使用现有注册、登录、`/auth/me` 与注销接口。令牌仅由当前页面的独立云端客户端保存在运行内存中。刷新页面、会话到期、收到认证失效或主动退出后，云端账号与项目视图清空并回到登录页。退出立即清除本页状态，请求注销失败时提示服务端状态未获确认。
- 登录后可读取自己的项目列表、创建及打开项目。可编辑名称、基准地址、采集策略与草稿规则 JSON。后台沿用项目所有权和 `expectedRevision` 校验。界面在冲突时保留当前输入，并提供载入服务器版本的操作。

#### 定向验收范围与结果

- **浏览器模拟与独立入口**。使用 Playwright 模拟列表失败后重试、服务端注销请求失败、到期主动退出，验证刷新丢弃会话以及令牌未进入网页存储和 Cookie。用未启动的回环端口验证云端不可达，随后实际打开本地工作台和静态社区。将本地引擎地址填作云端地址时，健康检查阻止发送认证请求。
- **实际后端**。使用真实 FastAPI、隔离 PostgreSQL 16.16 和跨源 Chrome 浏览器验证注册、登录、当前账号、创建项目、打开详情、编辑和退出。验证服务端 `409 REVISION_CONFLICT`、注销后 `401 SESSION_REVOKED`、到期后 `401 SESSION_EXPIRED`、跨账号列表为空及访问或修改另一账号项目返回 `403 FORBIDDEN`。实测跨源预检允许指定网页来源，拒绝其他来源。验收数据库和临时容器已清理，数据库复查结果为 `[]`。
- **直接回归**。静态根路径、仓库子路径与本地 FastAPI 同源工作台均通过。本批新增用例加直接回归共 **4 passed in 26.50s**。

#### 实际执行命令

- 契约生成 `./.venv/Scripts/python.exe scripts/export_cloud_contract.py` 与 `npm --prefix packages/api-contracts run generate:cloud` 均通过。真实后端验收比对运行时 OpenAPI 与提交的独立云端契约。
- `npm --prefix apps/web run typecheck` 与 `npm --prefix apps/web run build` 均通过。设置 `VITE_BASE_PATH=/booksource-studio/` 后执行 `npm --prefix apps/web run build:subpath` 通过。
- 使用本机 `postgres:16-alpine` 启动独立回环临时容器，使用既有隔离守卫创建并验证带标记的 `bss_cloud_verify_<run_id>` 数据库，再以 `BSS_CLOUD_TEST_DATABASE_URL` 和 `BSS_CLOUD_VERIFY_RUN_ID` 执行下列测试。结束后通过隔离守卫删除数据库，复查后移除容器。

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -m pytest -q tests/test_roadmap5_cloud_workbench.py `
    tests/test_p0_01_static_and_same_origin.py::test_p0_01_static_root_subpath_and_same_origin
```

- 第 4 批验收的全量门禁留待阶段验收。云端联测与任务监控在下列第 5 批交付。

### 路线图第 5 项（第 5 批）云端联测与任务监控

**状态为通过。** 登录 `#/cloud` 后，在项目详情打开「云端四段联测」和「项目任务」。

#### 提交和监控

- 选择本项目的正式规则版本，填写搜索关键词与可选断言后提交。界面显示缺少的正式版本或具体阶段样本，以及已绑定的正文续页数。准备版本和样本沿用现有云端接口或离线夹具，「刷新正式版本」可读取新准备的版本。
- 提交使用现有 `idempotencyKey`。未获确认的提交在当前云端页面会话中保留原请求参数和幂等键，网络重试复用该键。已确认的提交防止重复点击。同样输入需要再次联测时，在原任务结束后显式提交一次新任务。
- 项目任务列表按项目请求，排队和运行中的任务按任务 ID 轮询进度。在任务终态、项目切换或云端会话失效、退出时停止对应轮询。运行中取消显示等待 Worker 确认，状态以服务端实际结果为准。
- 已完成任务可打开对应的联测报告。界面显示四段执行结果、诊断、正文验证范围、合并页数和分页停止原因。Worker 已产出报告时，报告中的断言失败仍按「联测未通过」显示，保留详细原因。

#### 定向验收结果

- **实际后端与 Worker**。以真实 FastAPI、隔离 PostgreSQL 16.16 和跨源 Chrome 从云端项目提交联测，观察 Worker 认领时进度，打开两页报告并核对 `FULL_CHAPTER_VERIFIED`。同一幂等键与请求重投返回相同 `jobId`，项目列表中只有一条对应任务。另一账号按项目列任务、读取和取消任务、读取报告均返回 `403 FORBIDDEN`。额外用一条明确不匹配的断言验证 Worker 完成后仍可打开报告并查看 `ASSERTION_FAILED`。
- **浏览器模拟**。覆盖缺正式版本、缺阶段样本、提交响应丢失并复用幂等键、进度和失败原因展示、运行中请求取消及 Worker 确认终态。验证终态、项目切换、`401` 会话失效和主动退出后停止更新请求并清理工作台状态。
- **直接回归**。复验已有云端项目管理、账号切换及实际后端鉴权。新增用例与直接回归共 **3 passed in 28.63s**。隔离验收数据库复查为 `[]`，临时 PostgreSQL 容器已移除。

#### 实际执行命令

- `npm --prefix apps/web run typecheck` 与 `npm --prefix apps/web run build` 均通过。前端使用已有云端 OpenAPI 生成类型，实际后端回归确认运行时 OpenAPI 与已提交契约一致。
- 在 `postgres:16-alpine` 回环临时容器内用隔离守卫创建带标记的 `bss_cloud_verify_<run_id>` 数据库。设置 `BSS_CLOUD_TEST_DATABASE_URL` 和 `BSS_CLOUD_VERIFY_RUN_ID` 后执行以下定向用例，结束后清理并复查数据库与容器。

```powershell
$env:PYTHONUTF8='1'
.\.venv\Scripts\python.exe -m pytest -q tests/test_roadmap5_cloud_chain_jobs.py `
    tests/test_roadmap5_cloud_workbench.py::test_real_cloud_browser_roundtrip_against_isolated_postgres
```

- 第 5 批的全量门禁留待阶段验收。云端项目包导入与导出在第 6 批交付。

### 路线图第 5 项（第 6 批）云端项目包导入与导出

**状态为通过。** 登录 `#/cloud` 后可展开「导入云端项目包」。在已有项目详情可展开「导出云端项目包」。

#### 支持的包与迁移范围

- 导入支持原生 `ProjectPackageV1` 和 `LocalProjectBackupV1`。选文件时在浏览器识别格式并列出草稿、正式版本及样本范围。点击「发送到云端并预览」才上传，本地备份上传的是内嵌的 `projectPackage`。
- 项目元数据、草稿规则、正式版本及其来源和父版本关系、包内样本与正式版本绑定随包迁移。本地外层标记 `backupVersion`、入口书籍链接 `entryBookUrl` 和 `draftBindings` 中的草稿样本、续页及省略记录留在本地。浏览器 Profile、会话、Cookie、本地凭据、AI 配置和请求历史、原始诊断均不属于可迁移包数据。
- 云端预览展示版本数、样本、各版本的阶段及续页绑定、缺页与回放诊断。回放范围由服务端重新计算。确认沿用账户与上传内容绑定的 `previewToken`，以及从上传摘要得到的 `importKey`。同一份包沿用服务端已有的内容去重规则。重复导入或确认响应丢失后的重试可打开已有项目。
- 导出生成原生 `ProjectPackageV1`，默认仅包含项目元数据、草稿和正式版本。可按项目逐项选择阶段样本和正文续页，正式版本的样本引用仅保留包内文件。工作台展示实际导出范围和回放诊断，再下载同一份包。通过本地工作台「从文件恢复为新项目」恢复，仍需满足本地 HTTPS 站点和 16 MiB 请求限制。云端 HTTP 项目可下载，并会提示本地恢复前更新站点地址。

#### 定向验收结果

- **真实后端与 Worker**。从本地备份导入 2 个正式版本、四段样本和 1 份正文续页。在隔离 PostgreSQL 和实际 Worker 中，正式 v1 两页整章联测返回 `FULL_CHAPTER_VERIFIED`。云端导出后通过原有入口恢复为新的本地项目，同一 v1 使用重写后的 ID 离线重放，仍合并 2 页并返回 `FULL_CHAPTER_VERIFIED`。源项目详情与恢复前一致。
- **缺样与预览绑定**。原生无样本包预览显示 `NO_SAMPLES`，并显示已知缺失续页。以另一份有效内容取代已预览内容，确认返回 `409 PREVIEW_MISMATCH`。另一账号使用原上传或复制包重放预览凭据分别被 `403 FORBIDDEN` 和 `403 PREVIEW_OWNER_MISMATCH` 拒绝，未创建任何云端项目。
- **Chrome 工作台**。以实际本地和云端 FastAPI 验证两种文件的本地识别、显式上传、云端预览、确认、打开已有项目、默认导出、逐项选择、下载和本地恢复。浏览器仅模拟首次成功确认响应丢失，重试收到实际后端的重复导入响应，账号中仍只有一个目标项目。已存在但未选择的额外样本未进入下载包。
- **直接回归**。验证本地默认及显式样本备份、篡改和失败提交恢复、本地工作台，以及云端选择性导出、重定向和缺页诊断。总计 **7 passed in 32.76s**，有 1 条既有 Starlette `TestClient` 依赖弃用提示。隔离验收库及临时容器复查均为空。

#### 实际执行命令

- `./.venv/Scripts/python.exe scripts/export_cloud_contract.py`、`npm --prefix packages/api-contracts run generate:cloud` 均通过。云端运行时 OpenAPI 与仓库契约逐项一致，新增项目包样本列表及导入预览的版本回放范围已同步到 TypeScript。
- `npm --prefix apps/web run typecheck`、`npm --prefix apps/web run build` 均通过。
- 使用 `docker desktop start --detach` 启动本机容器服务，使用 `postgres:16-alpine` 的回环临时容器和隔离守卫创建带标记的验收库。设置 `BSS_CLOUD_TEST_DATABASE_URL`、`BSS_CLOUD_VERIFY_RUN_ID` 和 `PYTHONUTF8=1` 后执行以下命令。

```powershell
.\.venv\Scripts\python.exe -m pytest -q --tb=short tests/test_roadmap5_cloud_packages.py `
    tests/test_roadmap5_project_backup.py::test_backup_restore_round_trip `
    tests/test_roadmap5_project_backup.py::test_restore_rejects_tampering_and_cleans_failed_commit `
    tests/test_roadmap5_project_backup.py::test_workbench_backup_and_restore_ui `
    apps/cloud-api/tests/test_cloud_04_worker_e2e_novel_chain_and_export.py::test_cloud_04_redirect_boundary_and_selective_package_consistency `
    apps/cloud-api/tests/test_cloud_04_worker_e2e_novel_chain_and_export.py::test_cloud_04_non_adjacent_chapter_stop_and_missing_p3_replay_scope
```

- 第 6 批的全量门禁留待阶段验收。项目包同步冲突处理在第 7 批交付。

### 路线图第 5 项（第 7 批）项目包同步冲突处理

在云端项目详情展开「从项目包更新此项目」。可以选择 `ProjectPackageV1` 或包含它的 `LocalProjectBackupV1`，点击预览时才上传包内容。独立的「导入云端项目包」入口仍用于创建新项目。

#### 基线和冲突处理

- 新导入和成功同步以同一 PostgreSQL 事务记录目标项目状态、来源 `sourceProjectId` 与同步时间。迁移 `0007_project_package_sync` 为旧记录保留空基线。旧记录或不同来源的包可与当前云端项目对照并另存新项目。
- 对比项目设置、草稿规则字段、正式版本内容与谱系，以及阶段样本和按顺序提供的正文续页。规则比对按规范化内容，样本按内容摘要、URL 和请求证据比对，忽略导出时间、内部 ID、描述性诊断和本次省略的可选样本。已经绑定的样本不会因本次省略而解除绑定。
- 预览分别显示包与云端相对基线的变化，区分无需更新、仅包变化、仅云端变化、双方变化和缺少匹配基线。仅包变化且新版本可以顺序追加时提供更新确认。同版本号的规则或样本不同、已有版本缺失、版本号无法顺序追加时，显示具体冲突版本。
- 冲突时可保留云端项目，或沿用原导入预览与确认另存为独立项目。更新确认绑定账号、项目、上传内容和预览时的云端状态。若目标在预览后变化，服务端返回 `SYNC_TARGET_CHANGED` 并提示重新预览。
- 同步追加正式版本及其主动包含的绑定，保留已有正式版本、样本和历史联测引用。确认在项目锁下写入数据库、基线与持久化回执。重复确认读取同一回执。失败事务回滚并清理本次新增的样本文件，同一操作重试使用相同的新增对象标识。更新不迁移本地备份外层数据及未绑定新版本的样本。

#### 定向验收结果

- **实际后端与 Worker**。从本地夹具导入两个正式版本，在云端未修改时追加本地 v3 和一份新样本。旧版本样本引用与历史联测报告保持一致。追加后 v1 和 v3 在实际 Worker 中均离线合并两页并返回 `FULL_CHAPTER_VERIFIED`。
- **事务及冲突**。覆盖导出时间变化、无样本与部分样本包的重复预览、仅云端变化、双方分叉、同版本规则或样本冲突、缺基线和来源不匹配。验证跨账号项目与上传访问被拒绝、替换目标或上传被拒绝、预览后云端发布正式版本使确认失效。注入提交前故障后数据库和样本文件均恢复到原状态，并发确认及相同内容重新上传后的确认取得同一回执。
- **Chrome 工作台**。通过真实云端 API 显示双方差异和 v3 冲突。验证保留云端项目以及另存新项目的预览、确认和打开操作，原项目与云端分支保持完整。
- **直接回归**。项目包导入导出、本地恢复、SQLite 项目包的历史版本分页回放和旧云端数据库的前向迁移通过。共 **5 passed in 46.99s**，有 1 条既有 Starlette 测试客户端依赖弃用提示。隔离数据库和临时容器复查均为空。

#### 实际执行命令

- `./.venv/Scripts/python.exe scripts/export_cloud_contract.py`、`npm --prefix packages/api-contracts run generate:cloud`、`npm --prefix apps/web run typecheck` 和 `npm --prefix apps/web run build` 均通过。实际服务的 OpenAPI 与仓库契约一致。
- 使用 `docker desktop start --detach` 启动本机容器服务，在 `postgres:16-alpine` 回环临时容器内创建带隔离标记的验收库。设置 `BSS_CLOUD_TEST_DATABASE_URL`、`BSS_CLOUD_VERIFY_RUN_ID` 和 `PYTHONUTF8=1` 后执行定向用例。

```powershell
.\.venv\Scripts\python.exe -m pytest -q --tb=short tests/test_roadmap5_cloud_package_sync.py `
    tests/test_roadmap5_cloud_packages.py `
    apps/cloud-api/tests/test_cloud_04_worker_e2e_novel_chain_and_export.py::test_cloud_04_paginated_sqlite_import_and_worker_replay `
    apps/cloud-api/tests/test_cloud_02_pg_migrations_and_sqlite_import.py::test_cloud_02b_forward_migration_legacy_0001_variants_upgrade_and_upload_flow
```

- 全量门禁留待阶段验收。生产私有对象存储、定时清理及第 6 项发布验收留待后续，漫画和听书继续搁置。

### 路线图第 5 项（第 8 批）生产私有对象存储

已完成云端 API 与 Worker 共用的生产私有 S3 兼容对象存储后端接入、凭据与跨账号隔离、写入/回滚重试一致性及既有本地目录迁移切换：

1. **存储后端接入与 fail-closed 校验**
   - [config.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/config.py) 新增 `storage_backend`（`local` / `s3`，环境变量 `BSS_CLOUD_STORAGE_BACKEND`）及 `BSS_CLOUD_S3_ENDPOINT_URL`、`BSS_CLOUD_S3_BUCKET`、`BSS_CLOUD_S3_REGION`、`BSS_CLOUD_S3_ACCESS_KEY_ID`、`BSS_CLOUD_S3_SECRET_ACCESS_KEY`、`BSS_CLOUD_S3_SESSION_TOKEN`、`BSS_CLOUD_S3_KEY_PREFIX`、`BSS_CLOUD_S3_ADDRESSING_STYLE`（`path` / `virtual`）、`BSS_CLOUD_S3_TLS_VERIFY`、`BSS_CLOUD_S3_CA_BUNDLE`、`BSS_CLOUD_S3_TIMEOUT_SECONDS`；敏感字段设置 `repr=False`，并提供 `redact_storage_text()` 对签名头、签名查询串与凭据串进行脱敏。
   - [storage.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/storage.py) 定义 `ObjectStorageBackend` 协议并抽出共享键/作用域/哈希校验逻辑：保留 `PrivateObjectStorage`（`local`），新增纯标准库 AWS SigV4 签名 + `httpx.Client` 实现的 `S3PrivateObjectStorage`（`s3`）及统一工厂 `create_private_storage(config)`；沿用 `owners/<owner>/projects/<project>/{snapshots,exports,uploads}/<name>` 对象键、SHA-256 与字节长度校验；启用 `s3` 时配置缺失、签名/鉴权失败（`STORAGE_AUTH_ERROR`）、对象缺失（`STORAGE_OBJECT_MISSING`）、校验篡改（`STORAGE_INTEGRITY_MISMATCH`）或服务不可达（`STORAGE_BACKEND_UNAVAILABLE`）均直接报错，绝不回落写本地目录。
   - [main.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/main.py)、[worker.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/worker.py)（新增 `--storage-backend` 参数并在任务异常时保留 `CloudAppError` 存储错误码与脱敏消息）、[start_cloud_api.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/start_cloud_api.ps1) 与 [start_cloud_worker.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/start_cloud_worker.ps1) 共用存储配置与生命周期管理。

2. **对象私有、写入一致性与既有目录迁移切换**
   - 快照、导入暂存包与导出物继续仅通过带认证与所有权校验的 API 访问；S3 凭据仅由服务端配置，配置对象 `repr`、API 响应、前端、项目包与日志均不出现明文凭据。
   - 对象写入失败不提交 PostgreSQL 行；数据库提交失败通过 `cleanup_uncommitted_keys()` 同步清理新建对象；删除失败持久化至 [models.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/models.py) 的 `CloudStorageCleanupTask`（前向迁移 [0008_storage_cleanup_tasks.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/db/migrations/versions/0008_storage_cleanup_tasks.py)）或内存后备队列，后续通过 `retry_pending_storage_cleanups()` / `CloudService.retry_pending_storage_cleanups()` 重试清理且自动跳过已在 PostgreSQL 中引用的键。
   - [storage_migration.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/storage_migration.py) 与 [migrate_cloud_storage.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/migrate_cloud_storage.py) 支持在停写窗口按 PostgreSQL 引用逐一校验并复制本地目录对象至 S3（`--json` / `--verify-only` / `--retry-cleanups`），核验 `missing == 0 && mismatched == 0` 后切换 `BSS_CLOUD_STORAGE_BACKEND=s3` 重启 API 与 Worker（详细操作见 [p4-cloud-report.md](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/docs/p4-cloud-report.md) 第 3 节）。

3. **定向验收结果与范围说明**
   - 新增回环 S3 测试服务 [s3_test_server.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/s3_test_server.py) 与隔离验证用例 [test_cloud_07_s3_private_object_storage.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/test_cloud_07_s3_private_object_storage.py)，在 `postgres:16-alpine` 隔离临时库上让 API 与 Worker 进程在各自独立空目录中完成样本上传、项目包分章导入（`FULL_CHAPTER_VERIFIED`、`pagesMerged == 2`）、Worker 回放、Legado 导出下载、跨账号 `403` 与匿名直连 S3 `403` 验证，并验证写入失败零落库、提交失败清理、`503` 清理重试跳过已引用键、远端篡改/删失触发 `STORAGE_INTEGRITY_MISMATCH` / `STORAGE_OBJECT_MISSING`，以及 `local -> s3` 迁移校验与删源目录后无缝读取回放。
   - **OpenAPI / TS 契约与前端检查**（变更代码后执行）：`.\.venv\Scripts\python.exe scripts/export_cloud_contract.py`、`npm --prefix packages/api-contracts run generate:cloud`、`npm --prefix apps/web run typecheck` 均以退出码 `0` 通过（`apps/web/dist/index.html` 存在）。
   - **迁移脚本帮助与隔离 PostgreSQL 16 + S3 定向回归**（最终代码上实测）：
     - `.\.venv\Scripts\python.exe scripts/migrate_cloud_storage.py --help` 退出码 `0`。
     - 隔离 `postgres:16-alpine` 下执行 `.\.venv\Scripts\python.exe -m pytest -v --tb=short apps/cloud-api/tests/test_cloud_07_s3_private_object_storage.py apps/cloud-api/tests/test_cloud_02_pg_migrations_and_sqlite_import.py apps/cloud-api/tests/test_cloud_03_private_storage_and_sync_boundary.py apps/cloud-api/tests/test_cloud_04_worker_e2e_novel_chain_and_export.py tests/test_roadmap5_cloud_package_sync.py` → **`13 passed, 1 warning in 67.16s (0:01:07)`**（0 failed，0 skipped），清理校验 `remainingEphemeralDbs: []`。
   - 全量本地门禁留待阶段验收；定时清理（见第 9 批）、第 6 项真实云端部署/GitHub/阅读器实机验收留待后续，漫画和听书继续搁置。

### 路线图第 5 项（第 9 批）定时清理

已完成本地快照定时清理与云端 Worker 定时清理重试队列机制，复用现有 `SnapshotRetentionService`（`0014_snapshot_retention`）与 `retry_pending_storage_cleanups()`（`0008_storage_cleanup_tasks`），无新增数据库迁移或 HTTP/界面契约变更：

1. **本地定时清理**
   - **默认行为与配置**：[config.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/local-engine/local_engine/config.py) 的 `EngineConfig` 新增 `snapshot_cleanup_enabled: bool = False` 与 `snapshot_cleanup_interval_seconds: float = 3600.0`（范围 `(0, 2592000]`）；自动清理**默认关闭**，保留已有项目各自配置的 `retentionDays`。
   - **启停方式**：[main.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/local-engine/local_engine/main.py) 在应用生命周期启动/停止 `SnapshotCleanupScheduler` 守护线程；通过 [start_local_engine.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/start_local_engine.ps1) 的 `-SnapshotCleanupEnabled`（或环境变量 `BSS_SNAPSHOT_CLEANUP_ENABLED=1`）启用，通过 `-SnapshotCleanupIntervalSeconds`（或 `BSS_SNAPSHOT_CLEANUP_INTERVAL_SECONDS`）配置间隔，不传或设为 `0` 即关闭。
   - **共享执行逻辑与安全复核**：[snapshot_retention.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/local-engine/local_engine/services/snapshot_retention.py) 将手动 `confirm()` 与定时 `cleanup_project_scheduled()` / `run_scheduled_cycle()` 统一建立在 `_stage_deletions()` 与 `_finish_deletions()` 之上（同锁串行化防止手动与定时并发冲突）。按项目复核 `retentionDays`、引用保护（`draft`、`versions`、`testRuns`、`repairs`）、unsafe/别名路径、进行中的 `Job`（`QUEUED`/`RUNNING`）或 `using_project()` 上下文，先跳过繁忙项目，在事务内登记并重试 `pending_snapshot_deletions`（文件锁或 `PermissionError` 保留记录至下一轮重试，清空保留期至 `None` 后仍安全重试既有待删文件且不删活快照）。

2. **云端定时重试**
   - **默认行为与配置**：[config.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/config.py) 的 `CloudConfig` 新增 `storage_cleanup_enabled`（环境变量 `BSS_CLOUD_STORAGE_CLEANUP_ENABLED`，默认 `true`）、`storage_cleanup_interval_seconds`（`BSS_CLOUD_STORAGE_CLEANUP_INTERVAL_SECONDS`，默认 `60.0`）与 `storage_cleanup_batch_size`（`BSS_CLOUD_STORAGE_CLEANUP_BATCH_SIZE`，默认 `50`，范围 `1..500`）。
   - **启停与协调机制**：[worker.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/worker.py)（及 [start_cloud_worker.ps1](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/scripts/start_cloud_worker.ps1)）新增 `--disable-storage-cleanup`（`-DisableStorageCleanup`）、`--storage-cleanup-interval-seconds`、`--storage-cleanup-batch-size` 与 `--run-storage-cleanup`；`CloudWorker.run_once()` 定期按批次调用 [storage.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/cloud_api/storage.py) 的 `retry_pending_storage_cleanups()`，仅扫描 `cloud_storage_cleanup_tasks` 中已登记的对象。
   - **并发、引用复核与故障隔离**：通过 PostgreSQL `ORDER BY updated_at ASC, created_at ASC, storage_key ASC LIMIT 1 FOR UPDATE SKIP LOCKED` 在多个并发 Worker 间逐行认领协调（每键只触发一次远端删除）；删除前复核 `_is_storage_key_referenced()` 跳过并清理已被 PostgreSQL 引用的条目；S3 删失败递增 `attempts` 与 `updated_at` 保留至下一轮，数据库异常或删除异常均经 `redact_text()`/`redact_database_url()` 脱敏后记入可诊断日志并隔离异常，确保后续清理轮次与正常四段联测任务继续运行。

3. **定向验收结果与范围说明**
   - **本地定向与快照清理回归**：新增 [test_roadmap5_scheduled_cleanup_local.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/tests/test_roadmap5_scheduled_cleanup_local.py)，执行 `.\.venv\Scripts\python.exe -m pytest -v --tb=short tests/test_roadmap5_scheduled_cleanup_local.py tests/test_roadmap5_snapshot_retention.py` → **`7 passed, 1 warning in 23.34s`**（0 failed，覆盖默认关闭、到期触发、受引用快照保护、重启恢复、短周期后台定时器、繁忙项目跳过、文件删除失败跨重启重试、手动与定时并发、Playwright 工作台保留期回归及本地 OpenAPI 契约比对）。
   - **云端 CLI 参数核验与隔离 PostgreSQL 16 + S3 定向回归**：
     - `.\.venv\Scripts\python.exe -m cloud_api.worker --help` 退出码 `0`。
     - 新增 [test_cloud_08_scheduled_storage_cleanup.py](file:///C:/Users/Lenovo/Desktop/workspaces/Programs/%E4%B9%A6%E6%BA%90%E7%94%9F%E6%88%90/apps/cloud-api/tests/test_cloud_08_scheduled_storage_cleanup.py)，在 `postgres:16-alpine` 隔离临时库 + 回环 S3 测试服务下执行 `.\.venv\Scripts\python.exe -m pytest -v --tb=short apps/cloud-api/tests/test_cloud_08_scheduled_storage_cleanup.py apps/cloud-api/tests/test_cloud_07_s3_private_object_storage.py apps/cloud-api/tests/test_cloud_03_private_storage_and_sync_boundary.py` → **`8 passed, 1 warning in 32.48s`**（0 failed），清理校验 **`remainingEphemeralDbs: []`**（覆盖分批与范围边界、禁用关闭、Worker 重启恢复、两 Worker 并发 `SKIP LOCKED` 认领协调、S3/DB 故障重试与脱敏诊断日志、正常联测不受阻及受引用对象保持可读）。
   - 全量门禁留待阶段验收；第 6 项真实云端部署、GitHub、真实阅读器实机与外部商业 AI 账号验收留待后续，漫画和听书继续搁置。

  - 本地隔离门禁与线上 Pages 本地配对补验结果见 [release-acceptance-report.md](release-acceptance-report.md)（第一阶段 `run_p4_verify.ps1` `158 passed, 5 skipped` 与 `run_p4_cloud_verify.ps1` `27 passed, 0 skipped` 通过；真实 `https://wynphor.github.io/BookSource-Studio/` 配对与权限拒绝降级通过。GitHub 分支保护及真实 PR 结果见第 6 项）。

### 路线图第 6 项：发布验收（2026-12-10）

- **状态与总览**（详见集中验收报告 [release-acceptance-report.md](release-acceptance-report.md)）：
  - **第一阶段全量门禁**：**通过**
    - 本地门禁 `scripts/run_p4_verify.ps1`（清除 `BSS_CLOUD_*`）：`validate_community.py`（2 revision / 0 takedown）、`build_community.py`（`indexSha256=37dbd067b63c...`，10 文件）、`export_contracts.py`、`generate_legacy_db.py`、`api-contracts generate`、`export_cloud_contract.py` + `generate:cloud`、`apps/web` `typecheck` + 根路径/子路径构建（`1.65s` / `1.55s`），以及 `pytest -v` **`158 passed, 5 skipped, 1 warning in 1118.49s`**（跳过的 5 项均为需隔离 PostgreSQL 环境变量的 `test_roadmap5_cloud_*.py` 用例；Windows 凭据管理器零残留）。
    - 云端门禁 `scripts/run_p4_cloud_verify.ps1`（已扩展步骤 5b 同时覆盖第 5 项第 4–7 批与第 8–9 批）：Docker Desktop `29.4.3` + `postgres:16-alpine`（PostgreSQL `16.16`）隔离临时库迁移至 `0008_storage_cleanup_tasks`，`apps/cloud-api/tests` **`19 passed, 1 warning in 118.11s`** + `tests/test_roadmap5_cloud_*.py` **`8 passed, 1 warning in 56.67s`**（合计 **`27 passed, 0 failed, 0 skipped`**），清理核验 `remainingEphemeralDbs: []`（`run_id=9ac13afae1ce4e84`）。
  - **第二阶段 — GitHub 与 Pages通过**。
    - `main` 的经典分支保护按单人维护方案要求通过 PR 合入，必需审批数为 `0`。`validate-submissions` 仍为 GitHub Actions 必选检查，必须同步最新 `main`。管理员同样受保护，禁止强推和删除。回读发现无叠加 Ruleset，并确认保留 CODEOWNERS 审核设置。`github-pages` 环境仅允许 `main`。
    - [RC PR #3](https://github.com/Wynphor/BookSource-Studio/pull/3) 的 RC `e93bf103b088f9d68028066b382e84ee69528b8f` 已通过 GitHub 合入，合并 SHA 为 `7afe86dcb4116d011bf658a6f3e6fee2760e51b5`。[社区测试 PR #2](https://github.com/Wynphor/BookSource-Studio/pull/2) 被标记为 `behind`，同步后以 `62ed2cc3ccf5a84aec7f14ce91d6706c6fe8fc50` 重跑 `validate-submissions` 并通过，仍保留为独立草稿。[重跑日志](https://github.com/Wynphor/BookSource-Studio/actions/runs/48514119069/job/149039606399)
    - 远端 `main`、成功部署 `8436379724` 与线上绑定的 `commitSha` 一致，均为 `7afe86dcb4116d011bf658a6f3e6fee2760e51b5`。已校验索引和三个下载的摘要，并复查绑定。沿用非 `main` 跳过部署、旧提交 `STALE_COMMIT_BLOCKED` 和前一基线 `2862539` 的 Chrome/Edge 跨源配对及权限拒绝降级证据。[Pages 运行](https://github.com/Wynphor/BookSource-Studio/actions/runs/48513882325) · [线上绑定](https://wynphor.github.io/BookSource-Studio/pages-build-binding.json) · [发布验收记录](release-acceptance-report.md#41-github-与-pages-实测结果)
  - **第二阶段 — 托管云端与真实私有 S3**：**待验证**（缺少托管 HTTPS 环境、托管 PostgreSQL 与真实云厂商 S3 桶及凭据；隔离 PostgreSQL `16.16` + 回环 SigV4 S3 受控证据已通过）。
  - **第二阶段 — 阅读器实测**：**待验证**（缺少 `adb`/Android 设备与 Android Legado `3.26101819`，且本机 VS Code `1.149.0` 未安装 `xiaoyangxea.code-novel-reader` `0.7.4`；已在本轮 RC 上补充完成全部适配器能力矩阵导出样本与阻断核对）。
  - **独立验收项 & 搁置范围**：真实商业 AI 调用与真实第三方站点登录保持独立 **待验证**；漫画与听书继续搁置。

## 当前阶段进展与后续路线图（漫画与听书继续搁置）

P0–P4 基线已在本地工程与隔离 PostgreSQL 环境下交付，以下按已有代码、验收证据与实际依赖划分剩余能力路线图。漫画与听书继续搁置（保留在 P5 之后按类型单独评估）。本轮已完成第 1–4 项全部本地及受控端到端实现与复审门禁验收（含第 4 项第 1–3 批），真实阅读器实机导入与真实外部 AI 账号在线调用并入第 6 项发布验收。

| 序号 | 路线图项目 | 状态 | 已有代码与验收依据 | 后续范围与依赖 |
| --- | --- | --- | --- | --- |
| 1 | **小说正文分页与联测准确性** | **已实现**（真实阅读器导入读取并入第 6 项**待验证**） | `SourceSpec` v1 已支持 `content.pagination`，各入口统一目录边界并区分 `FIRST_PAGE_SAMPLE`、`FULL_CHAPTER_PENDING`、`UNCONSUMED_CONTINUATIONS` 与 `FULL_CHAPTER_VERIFIED`，`0008` 支持重定向别名离线重放，`0003` 云端支持分页包导入与 Worker 重放；适配器按固定版本真实能力放行/阻断。`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1` 与 [pagination-report.json](../data/verification/live-novel-sites/pagination-report.json)（The Literature Page 九页正文 20416 字符 `FULL_CHAPTER_VERIFIED`）均已通过。 | Android Legado（`3.26101819`）真机导入阅读与 VS Code Code Novel Reader（`0.7.4`）扩展实机导入对比保留在第 6 项统一验收。 |
| 2 | **提高候选质量，补充书籍链接与发现入口** | **已实现**（Android「发现」真机导入并入第 6 项**待验证**） | `core/heuristics.py` 基于执行器校验候选并按字段合并（保留 `content.pagination`、`explore`、未参与阶段、未识别可选字段及匹配且已有有效证据的 `search.urlTemplate` 模板，同页显式删除体现于差异，多参数不确定给出 `HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN` 提示），覆盖 `nav#toc` 12 章 + `Epilogue` 与 `HEURISTIC_TOC_EXCLUDED_CHAPTERS` 复核提示；新增 `book_url` 三段链路、`0009`/`0010` 迁移（`entry_book_url` 跨刷新与重启持久化）、三段 AI 审查修复（应用三段修复时保留草稿 `search` 绑定并保持旧正式版本不可变）、Legado `3.26101819` `explore` 与 `ruleSetId` 不可变锁定，维持 `search`=`UNVERIFIED`、`PARTIAL_PASSED` 与投稿四段门槛。定向回归 `15 passed`、`run_p4_verify.ps1`、`run_p4_cloud_verify.ps1` 与 [roadmap2-report.json](../data/verification/live-novel-sites/roadmap2-report.json)（含《时间机器》13 章与尾声 1545 字符）均已通过。 | Android Legado `3.26101819` 真机「发现」导入与浏览保留在第 6 项统一实机验收。 |
| 3 | **完善采集和浏览器 Profile 管理** | **已实现**（真实第三方站点登录验收按可用环境单独标为**待验证**） | `DedicatedProfileManager` + `InteractiveBrowserManager` 提供站点独立 `site-{websiteId}` Profile 的启动、状态查询、幂等关闭、确认清理、稳定跨进程锁文件、`profiles/` 根目录与站点目录重解析点/目录联接在 `resolve()` 前拦截拒绝（`403 INVALID_PROFILE_PATH`）、启动失败/手动关窗/引擎退出释放与互斥锁（`409 PROFILE_LOCKED`）；`DynamicBrowserFetcher` 增加等待与读取期间原子文档归属校验（`409 DYNAMIC_DOCUMENT_CHANGED` / `403 DYNAMIC_REDIRECT_TARGET_DISALLOWED`）；修复 URL 内括号脱敏并改用结构化脱敏诊断覆盖 Profile 状态、错误响应、SSE 及 SQLite `jobs`/`job_events`；工作台 `BrowserProfilePanel.vue`、`StageSamplesPanel.vue` 与 `WorkbenchView.vue` 提供完整生命周期入口、能力边界声明以及四类采集错误定位和人工粘贴/上传 HTML 恢复路径；受控认证站验证登录状态跨重启复用、跨站点隔离与清理失效，Cookie/存储/凭据不落库；定向回归 `tests/test_roadmap3_profile_and_acquisition.py` 及 P0/P1 安全采集回归均已通过。 | 真实第三方站点登录与动态采集需在具备目标账号及受控放行环境时按实际可用环境单独验收（不改变生产默认关闭动态浏览器策略）。 |
| 4 | **扩展规则、适配器和 AI** | **已实现**（第 1–3 批在本地与隔离云端/受控测试通过；真实阅读器实机导入与真实外部 AI 账号在线调用并入第 6 项**待验证**） | 第 1 批：GET/POST 表单搜索、跨源 `search.allowedOrigin`、UTF-8/GBK 与绑定请求/重定向证据（`0011` / `0005`）、公开投稿零回显凭据守卫（含方括号形式）。第 2 批（含复审 3 项修正）：HTML `xpath`（`scope="item"` 词法+深拷贝子树隔离、`XPATH_EVAL_ERROR` 诊断与 `listSelector`/字段 `fieldPath` 定位）、JSON `jsonpath`（每 256 步遍历超时检查）与后置 `regex`（`_RegexSandboxWorker` 隔离进程硬中断超时恢复与反 ReDoS/规模预算）、`0012_snapshot_sample_format` / `0006_cloud_snap_sample_format`、`ProjectPackageV1` 与 `CloudWorker` 混合规则四段/历史版本回放、工作台编辑与调试面板、Legado `3.26101819` (`@XPath:` / `@Json:` / `##...##$group###`、阻断 `(?a:...)` 等 Python 专有标志并保留 `i/m/s/x` 与本机 Java 23 对照一致) 与 Code Novel Reader `0.7.4` 字段级阻断及社区离线门禁对齐；既有 `css_v1` 金样与旧项目包 100% 兼容。第 3 批（含跨实例凭据提交与隔离恢复复审）：Windows 系统凭据管理器（`advapi32.dll` 写入/重启复用/轮换/双存储跨模式删除/跨进程文件锁 `.lock` 与 WAL 备份日志 `.db`、禁止无 `apiKey` 时跨端点或协议迁移及旧版升级锚定、预写式 `pending_delete` 与失败/损坏 fail-closed、冷启动 `session_memory` 删除回滚快照与 `PROVIDER_CREDENTIAL_INCONSISTENT`、显式 `session_memory` 降级）、原生 `openai_compatible` / `anthropic` / `gemini` 协议适配器与三任务独立绑定、排队任务及模式切换外发前同配置版本核对（`AI_CONFIG_STALE` / `AI_CREDENTIAL_CONFIG_MISMATCH`）、发送预览绑定与 `rule_candidate` 统一脱敏边界（`session_memory` 下亦预热可读系统库凭据并拒绝含密钥候选 `AI_CANDIDATE_SECRET_REJECTED`）、跨实例协调与更新中断 WAL 恢复/提交失败/双失败一致性（`PROVIDER_CREDENTIAL_INCONSISTENT` / `AI_CREDENTIAL_INCONSISTENT`）、零泄漏脱敏与无模型兜底闭环；第 3 批与 P1-03 + P3-02 + Playwright E2E 回归 `23 passed in 237.66s`、上一轮全量 `run_p4_verify.ps1`（`137 passed in 843.65s`、`remaining_test_creds: []`）与隔离云端 `run_p4_cloud_verify.ps1`（此前 `12 passed in 89.47s`，`remainingEphemeralDbs=[]`，本轮未改共享契约与云端路径）均已通过。 | 真实外部商业模型账号在线调用与真实阅读器实机导入保留在第 6 项统一验收；漫画与听书继续搁置（P5 之后评估）。 |
| 5 | **补齐项目管理与云端使用路径** | **已实现第 1–9 批（全量门禁通过）** | 第 1–9 批本地与云端功能均已通过第一阶段全量门禁：`run_p4_verify.ps1`（`158 passed, 5 skipped`）与扩展后的 `run_p4_cloud_verify.ps1`（`apps/cloud-api/tests` `19 passed` + `tests/test_roadmap5_cloud_*.py` `8 passed`，`remainingEphemeralDbs: []`），详见 [release-acceptance-report.md](release-acceptance-report.md)。 | 第 6 项真实托管云端/S3/GitHub/实机阅读器发布验收见下表。 |
| 6 | **完成发布验收** | **GitHub 发布验收通过，其他环境待验** | 本地全量 158 通过、隔离云端全量 27 通过。真实 GitHub 分支保护、RC 合入、旧测试 PR 同步重跑、Pages 部署与防回退验收通过。详见[发布验收报告](release-acceptance-report.md)。 | 托管云端与真实私有 S3、阅读器实机、真实商业 AI 调用与真实第三方站点登录待验。漫画与听书继续搁置。 |
