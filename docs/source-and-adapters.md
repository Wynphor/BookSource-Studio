# 书源模型与阅读器适配器

## 统一书源模型

`SourceSpec` 是 P0 拟冻结的中间格式。规则、测试、AI 结果和导出对同一份运行时 schema 校验。未完成的草稿可以保存，须通过完整 schema 才能成为可测试和可导出的规则版本。上游格式仅在各自适配器内出现。

| 字段 | v1 语义 |
| --- | --- |
| `schemaVersion`, `id`, `kind` | 分别为 `1`、Studio UUID 和 `novel`。新内容类型通过版本和能力声明增加。 |
| `name`, `baseUrl` | 显示名和绝对 HTTPS 基准 URL。v1 目标、模板和提取 URL 使用同一站点来源。 |
| `search` | `urlTemplate`、列表选择器、相对列表项提取的 `title` 和 `bookUrl`，可选 `author`。模板在查询参数值中含一个 `{keyword}`，运行时编码一次。 |
| `detail` | `title`，可选 `author`、`description`、`coverUrl`、`tocUrl`。省略目录链接时使用详情页 URL。 |
| `toc` | 列表选择器及每项的 `title`、`chapterUrl`，保留页面顺序。 |
| `content` | 正文文本规则。章节标题可取目录项。 |

v1 首批导出子集使用 UTF-8、单页 GET、静态 HTML 和有限 CSS 语法。规则包含选择器、`text` 或 `attr` 提取方式，以及列表项相对范围。`scope: "self"` 表示当前列表项。标量取首个匹配并报告歧义，URL 按实际页面地址解析，校验协议、来源和凭据。首批 CSS 子集在 P0 用测试样本确认，包括标签、类、ID、后代和直接子元素组合、常用属性。分页、POST、XPath、JSONPath、正则及动态页面的阅读器执行能力根据适配器实测逐项扩展。Playwright 可以生成动态 DOM 样本，导出端是否能访问相同 DOM 由目标阅读器另行验证。

## 执行契约

| 操作 | 输入输出 |
| --- | --- |
| `validate_source(input)` | 规范化模型或带字段路径的诊断。区分结构错误、语义错误和目标不兼容。 |
| `suggest_rules(stage, sample)` | 返回候选选择器、理由、匹配数及最小预览，供用户确认。 |
| `test_stage(source_version, stage, sample)` | 返回匹配数、缺失字段、提取摘要、错误和样本摘要。 |
| `test_chain(source_version, inputs, assertions)` | 把搜索命中、详情、目录和正文按 URL 串联，对样本中的标题、URL、首章及正文片段断言。 |

`PageSample` 记录 `pageUrl`、`inputKind`、`sha256`、尺寸与捕获时间。HTML 通过受控文件或会话内存提供。样本测试结果可重复，实时取样测试会受环境影响，阅读器实测单独记录目标版本、环境、四段结果及证据。规则修订或样本摘要变化时，旧结果仍可追溯，新状态显示待验证。

## 阅读器导出契约

适配器注册信息包含 `id`、`adapterVersion`、受支持的 `targetVersions`，以及内容类型、选择器、请求和字段能力。`check(source, target_version)` 返回按字段定位的诊断。`export(source, target_version)` 经校验后返回 `filename`、`mime_type`、文件内容和警告。影响阅读流程的语义丢失阻断导出。可选展示字段遗漏需显式提示。相同输入和目标版本产出一致 JSON，除非上游规范要求显式传入可变字段。

首个目标是 Android Legado 3。P0 固定上游提交或版本，核对 `ruleSearch`、`ruleBookInfo`、`ruleToc`、`ruleContent`、书源身份键、CSS 列表与字段语法、搜索词编码、相对链接和 JSON 导入文件形状，并制作金样。P1 在实际 Android 应用中导入、搜索并读取受控示例，记录版本和实测结果。静态测试与实测需各自有证据。 [Legado 书源模型](https://github.com/LegadoTeam/legado/blob/master/app/src/main/java/io/legado/app/data/entities/BookSource.kt) · [Legado CSS 解析实现](https://github.com/LegadoTeam/legado/blob/master/app/src/main/java/io/legado/app/model/analyzeRule/AnalyzeByJSoup.kt) · [导入指引](https://gedoor.github.io/docs/get-started-quickly/add-sources)

P0 调研第二格式并留一份同源规则的字段映射表，P2 才承诺支持。候选为 VS Code 的代码小说扩展，其文档公开 JSON 字段和导入入口。调研须验证详情与目录是否能分离、属性提取方式、根域和 URL 解析。若必要语义无法表达，记录缺失能力并选择另一目标，或仅支持经实测的公共子集。两个不同导出协议均通过实机验收前，发布说明标出已经支持的具体格式。 [代码小说书源规范](https://github.com/xiaoyangxea/code-novel-reader#书源管理)
