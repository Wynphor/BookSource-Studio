# 第二格式调研与同源映射记录（P0-06）

- **调研对象**：VS Code 代码小说阅读器（`xiaoyangxea/code-novel-reader`）
- **核实提交**：`7d8215c7fdc539a0939420eff8dabf6aca9769b5`（2026-10-14）
- **核心源文件**：`src/model.ts`、`src/source-rules.ts`、`src/source-policy.ts`
- **导入文件形状**：单个 JSON 对象 `NovelSource`（`version: 1`），支持本地 `.json` 导入、粘贴 JSON 或订阅 URL。

## 1. 同源 `SourceSpec` v1 → Legado 3 vs Code Novel Reader 映射表

| `SourceSpec` v1 字段 | Android Legado 3 (`BookSource.kt`) | Code Novel Reader (`NovelSource`) | 映射状态 / 差异说明 |
| --- | --- | --- | --- |
| `name` | `bookSourceName` | `name` | 直接映射；Code Novel Reader 据 `name` + `domains` 派生 `id` (`custom-<sha1>`) |
| `baseUrl` | `bookSourceUrl`（主键） | `domains: [hostname]`（+ 自动推导 `id`） | Legado 使用完整基准 URL；Code Novel Reader 仅接收主机名白名单数组（含子域名匹配） |
| `search.urlTemplate` (`{keyword}`) | `searchUrl`（`{{key}}`） | `search.url`（`{keyword}`，要求域名在 `domains` 内） | 占位符语法不同；Code Novel Reader 默认 `method: "GET"`, `charset: "utf-8"` |
| `search.listSelector` | `ruleSearch.bookList` (`@css:...`) | `search.resultSelector`（纯 CSS） | 均支持 CSS 列表选择器 |
| `search.title` (`item` / `self`, `text` / `attr`) | `ruleSearch.name`（`@css:sel@text` 或 `text`） | `search.titleSelector`（仅 CSS，固定先 `.text()` 后回退 `[title]`） | Code Novel Reader 不支持任意 `attr` 提取（如 `data-title`） |
| `search.bookUrl` (`attr: "href"`) | `ruleSearch.bookUrl`（`@css:sel@href` 或 `href`） | `search.urlSelector`（仅 CSS，固定读 `href` 或内部 `a[href]`） | Code Novel Reader 不支持任意属性名（如 `data-href`） |
| `search.author` | `ruleSearch.author` | `search.authorSelector` | 可选字段，Code Novel Reader 固定取 `.text()` |
| `detail.title` / `author` / `description` / `coverUrl` | `ruleBookInfo.name` / `author` / `intro` / `coverUrl` | **无对应字段**（仅 `catalog.titleSelector`、`catalog.authorSelector`） | **重要差异 1**：无独立 `detail` 阶段，无 `description` / `coverUrl` 字段 |
| `detail.tocUrl` | `ruleBookInfo.tocUrl` | **无对应字段** | **重要差异 2**：不支持详情页再跳转独立目录页（要求搜索命中直达目录页） |
| `toc.listSelector` | `ruleToc.chapterList` | `catalog.chapterSelector` | Code Novel Reader 要求选择器直接或内部能取到 `a[href]` |
| `toc.title` / `toc.chapterUrl` | `ruleToc.chapterName` / `ruleToc.chapterUrl` | 由 `catalog.chapterSelector` 隐式取 `.text()` 与 `href` | **重要差异 3**：Code Novel Reader 不支持把章节标题与链接拆为两个独立子选择器 |
| `content.body` | `ruleContent.content` | `chapter.contentSelector` | Code Novel Reader 对正文字段提取纯文本/段落 |
| `content.title`（可选） | `ruleContent.title`（可选） | `chapter.titleSelector`（**必填**） | **重要差异 4**：`SourceSpec` v1 与 Legado 3 允许省略 `content.title`（沿用目录标题），但 Code Novel Reader 强制要求 `chapter.titleSelector` 非空 |

## 2. 四项结构性映射差异总结（供 P2 决策）

1. **三段 vs 四段（详情与目录分离缺失）**：`SourceSpec` v1 与 Legado 3 均支持 `search -> detail -> toc -> content` 四段（`detail.tocUrl` 可跳转到独立目录页），而 `code-novel-reader` 只有 `search -> catalog -> chapter` 三段，`detail.tocUrl`、`detail.coverUrl`、`detail.description` 无法无损表达。若搜索页指向的详情页与目录页 URL 不同，导出到 `code-novel-reader` 时必须由适配器在 `check()` 阶段报错阻断或明确降级告警。
2. **字段提取方式差异（`text`/`attr` vs 隐式元素约定）**：`SourceSpec` v1 支持显式 `extract: "text" | "attr"` 与任意 `attr`；Legado 3 通过 `@css:sel@attr` / `attr` 完整支持；`code-novel-reader` 仅接受纯 CSS 选择器字符串（在 `src/source-rules.ts` 中严格限制），固定读取文本和 `a[href]`，无法提取 `data-url` 等自定义属性，且 `toc.title` 与 `toc.chapterUrl` 无法分离为两条规则（要求 `toc.listSelector` 或 `chapterUrl` 同一节点直接携带文本和 `href`）。
3. **正文页标题必填性相反**：`SourceSpec` v1 的 `content.title` 可选（允许章节标题直接取目录项），Legado 3 同理；而 `code-novel-reader` 的 `normalizeNovelSource` 将 `chapter.titleSelector` 设为必填非空，因此缺失 `content.title` 的 `SourceSpec` 在面向 `code-novel-reader` 导出时需由 `check()` 提示缺失或由用户补全。
4. **站点身份与安全边界表达差异**：Legado 3 使用单源 `bookSourceUrl` 主键与 `searchUrl` 的 `{{key}}`；`code-novel-reader` 使用 `domains[]` 域名白名单与 `{keyword}`，且显式禁止任何包含 `script`/`headers`/`cookie`/`password` 等键名的 JSON 导入。

## 3. P2 交付建议

- `code-novel-reader` 协议清晰、纯声明式且有公开校验源码（`src/source-rules.ts`），适合作为 P2 第二格式交付目标，**前提是仅支持其公共子集**：
  1. 站点详情与目录同页（`detail.tocUrl` 为空）；
  2. `content.title` 已填写；
  3. URL 提取使用 `href` 且章节项满足 `scope: "self"`（或可无歧义映射为单一 `chapterSelector`）。
- 若上述前提不满足，P2 的 `CodeNovelAdapter.check()` 应返回带精确 `fieldPath` 的 `ADAPTER_CAPABILITY_UNSUPPORTED` 阻断诊断，符合 `docs/source-and-adapters.md`“影响阅读流程的语义丢失阻断导出”的契约。
