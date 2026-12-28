<template>
  <div class="card" data-testid="rule-editor-panel">
    <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
      <h3 style="margin: 0;">2. 规则草稿编辑与逐段预览</h3>
      <div style="display: flex; gap: 8px;">
        <button type="button" data-testid="toggle-json-mode-btn" @click="toggleMode">
          {{ jsonMode ? '切换到表单编辑' : '切换到 JSON 编辑' }}
        </button>
        <button type="button" :disabled="busy" data-testid="validate-draft-btn" @click="runValidate">
          校验规则
        </button>
        <button type="button" :disabled="busy" data-testid="save-draft-btn" @click="saveDraft">
          保存草稿 (rev {{ expectedRevision }})
        </button>
      </div>
    </div>

    <div v-if="conflictBanner" class="card" style="border-color: #dc2626; margin-top: 10px;" data-testid="revision-conflict-banner">
      <strong>保存冲突 (409 REVISION_CONFLICT)：</strong>{{ conflictBanner }}
      <button type="button" data-testid="reload-after-conflict-btn" @click="onReload()" style="margin-left: 8px;">
        重新加载最新项目状态
      </button>
    </div>

    <p v-if="saveNotice" style="color: #047857;" data-testid="draft-save-notice">{{ saveNotice }}</p>
    <p v-if="saveError" style="color: #b91c1c;" data-testid="draft-save-error">{{ saveError }}</p>

    <div v-if="jsonMode" style="margin-top: 10px;">
      <textarea
        v-model="rawJsonText"
        rows="16"
        style="width: 100%; font-family: monospace;"
        data-testid="rule-json-textarea"
      ></textarea>
    </div>

    <div v-else style="display: grid; gap: 10px; margin-top: 10px;">
      <div style="display: grid; grid-template-columns: 1fr 1fr 220px; gap: 8px;">
        <label>
          书源名称：
          <input v-model="editableSpec.name" type="text" style="width: 100%" data-testid="spec-name-input" />
        </label>
        <label>
          基准 HTTPS URL：
          <input v-model="editableSpec.baseUrl" type="text" style="width: 100%" data-testid="spec-baseurl-input" />
        </label>
        <label>
          站点默认响应解码 (responseCharset)：
          <select v-model="siteResponseCharset" style="width: 100%" data-testid="spec-response-charset">
            <option value="utf-8">utf-8（默认）</option>
            <option value="gbk">gbk（兼容 GB2312/GB18030）</option>
          </select>
        </label>
      </div>

      <label>
        阅读 App 登录地址（可选）
        <input v-model="readerLoginUrl" type="text" inputmode="url" style="width: 100%"
          placeholder="与书源同站点的 HTTPS 登录页" data-testid="spec-reader-login-url" />
      </label>

      <details style="border: 1px solid #cbd5e1; border-radius: 4px; padding: 6px 8px;">
        <summary style="cursor: pointer; font-weight: 600;">高级元数据、封面 CDN 白名单与请求头（可选）</summary>
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 8px; margin-top: 8px;">
          <label>
            书源分组 (group)：
            <input v-model="specGroup" type="text" style="width: 100%" placeholder="如：精选,精品" data-testid="spec-group-input" />
          </label>
          <label>
            详情页 URL 正则 (bookUrlPattern)：
            <input v-model="specBookUrlPattern" type="text" style="width: 100%" placeholder="如：https://example\\.com/book/\\d+" data-testid="spec-book-url-pattern-input" />
          </label>
          <label>
            封面外站 HTTPS 白名单 (allowedCoverOrigins，逗号分隔)：
            <input v-model="specAllowedCoverOriginsText" type="text" style="width: 100%" placeholder="如：https://img.example.com" data-testid="spec-allowed-cover-origins-input" />
          </label>
        </div>
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 8px; margin-top: 8px;">
          <label>
            User-Agent：
            <input v-model="specHeaderUa" type="text" style="width: 100%" placeholder="可选，留空使用默认" data-testid="spec-header-ua-input" />
          </label>
          <label>
            Referer：
            <input v-model="specHeaderReferer" type="text" style="width: 100%" placeholder="如：https://example.com/" data-testid="spec-header-referer-input" />
          </label>
          <label>
            Accept-Language：
            <input v-model="specHeaderAcceptLang" type="text" style="width: 100%" placeholder="如：zh-CN,zh;q=0.9" data-testid="spec-header-accept-lang-input" />
          </label>
        </div>
      </details>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>搜索阶段 (search)</legend>
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; margin-bottom: 8px;">
          <label>
            HTTP 方法 (method)：
            <select v-model="searchMethod" style="width: 100%" data-testid="spec-search-method">
              <option value="GET">GET（查询参数）</option>
              <option value="POST">POST（表单提交）</option>
            </select>
          </label>
          <label>
            请求参数编码 (charset)：
            <select v-model="searchRequestCharset" style="width: 100%" data-testid="spec-search-request-charset">
              <option value="utf-8">utf-8（默认）</option>
              <option value="gbk">gbk</option>
            </select>
          </label>
          <label>
            搜索响应解码 (responseCharset)：
            <select v-model="searchResponseCharset" style="width: 100%" data-testid="spec-search-response-charset">
              <option value="inherit">inherit（继承站点默认：{{ siteResponseCharset }}）</option>
              <option value="utf-8">utf-8</option>
              <option value="gbk">gbk</option>
            </select>
          </label>
        </div>

        <div
          style="display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-bottom: 8px; padding: 6px 8px; background: #f8fafc; border-radius: 4px;"
        >
          <label style="display: inline-flex; align-items: center; gap: 6px;">
            <input
              v-model="searchCrossOriginEnabled"
              type="checkbox"
              data-testid="spec-search-cross-origin-toggle"
            />
            允许显式跨站搜索（默认与基准站同源）
          </label>
          <label v-if="searchCrossOriginEnabled" style="flex: 1; min-width: 240px;">
            声明搜索来源 Origin（search.allowedOrigin）：
            <input
              v-model="searchAllowedOrigin"
              type="text"
              style="width: 100%"
              placeholder="https://search.example.com"
              data-testid="spec-search-origin-input"
            />
          </label>
          <span v-else style="font-size: 0.88em; color: #475569;">
            当前保持默认同源策略，未声明的跨站搜索地址与重定向将被拒绝。
          </span>
        </div>

        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
          <label style="grid-column: 1 / -1;">
            {{
              searchMethod === 'POST'
                ? 'urlTemplate（POST 表单提交地址，不含 {keyword}）：'
                : 'urlTemplate（GET 查询地址模板，需在查询参数值中包含 {keyword}）：'
            }}
            <input
              v-model="editableSpec.search.urlTemplate"
              type="text"
              style="width: 100%"
              :placeholder="
                searchMethod === 'POST'
                  ? 'https://example.com/search.php'
                  : 'https://example.com/search?q={keyword}'
              "
              data-testid="spec-search-url-template"
            />
          </label>
          <label style="grid-column: 1 / -1;">
            搜索自检关键词 (checkKeyword，可选，导出 Legado 时回退最近通过的联测词)：
            <input
              v-model="searchCheckKeyword"
              type="text"
              style="width: 100%"
              placeholder="例如：凡人"
              data-testid="spec-search-check-keyword-input"
            />
          </label>
        </div>

        <div
          v-if="searchMethod === 'POST'"
          style="margin-top: 8px; padding: 8px; border: 1px dashed #94a3b8; border-radius: 4px; background: #f8fafc;"
          data-testid="spec-search-form-fields"
        >
          <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 6px;">
            <div>
              <strong>POST 表单字段 (application/x-www-form-urlencoded)</strong>
              <span
                style="margin-left: 8px; font-size: 0.88em;"
                :style="{ color: postKeywordFieldCount === 1 ? '#047857' : '#b91c1c' }"
              >
                {{
                  postKeywordFieldCount === 1
                    ? '已定位唯一 {keyword} 字段'
                    : `当前有 ${postKeywordFieldCount} 个字段包含 {keyword}（须恰有 1 个）`
                }}
              </span>
            </div>
            <button type="button" data-testid="spec-search-form-add-btn" @click="addFormField">
              添加表单字段
            </button>
          </div>

          <div
            v-for="(field, idx) in searchFormFields"
            :key="idx"
            style="display: grid; grid-template-columns: 1fr 1.5fr auto auto; gap: 6px; align-items: center; margin-bottom: 6px;"
          >
            <input
              v-model="field.name"
              type="text"
              placeholder="字段名，如 searchkey"
              :data-testid="`spec-search-form-key-${idx}`"
            />
            <input
              v-model="field.value"
              type="text"
              placeholder="字段值，如 {keyword} 或 all"
              :data-testid="`spec-search-form-value-${idx}`"
            />
            <span
              v-if="typeof field.value === 'string' && field.value.includes('{keyword}')"
              style="font-size: 0.82em; padding: 2px 6px; border-radius: 4px; background: #dbeafe; color: #1d4ed8; font-weight: 600;"
              :data-testid="`spec-search-form-keyword-badge-${idx}`"
            >
              {keyword}
            </span>
            <span v-else style="font-size: 0.82em; color: #64748b;">固定字段</span>
            <button
              type="button"
              :disabled="searchFormFields.length <= 1"
              :data-testid="`spec-search-form-remove-${idx}`"
              @click="removeFormField(idx)"
            >
              删除
            </button>
          </div>
        </div>

        <div style="display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 8px; margin-top: 8px;">
          <label>
            listRuleType：
            <select
              :value="getListRuleType('search')"
              style="width: 100%"
              data-testid="spec-search-list-rule-type"
              @change="setListRuleType('search', ($event.target as HTMLSelectElement).value as RuleType)"
            >
              <option value="css_v1">css_v1 (HTML)</option>
              <option value="xpath">xpath (HTML)</option>
              <option value="jsonpath">jsonpath (JSON)</option>
            </select>
          </label>
          <label style="grid-column: span 2;">
            listSelector：
            <input v-model="editableSpec.search.listSelector" type="text" style="width: 100%" data-testid="spec-search-list-selector" />
          </label>
        </div>

        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px;">
          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 130px 1fr; gap: 6px;">
              <label>
                title.ruleType：
                <select
                  :value="getFieldRuleType('search', 'title')"
                  style="width: 100%"
                  data-testid="spec-search-title-rule-type"
                  @change="setFieldRuleType('search', 'title', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                title.selector：
                <input v-model="editableSpec.search.title.selector" type="text" style="width: 100%" data-testid="spec-search-title-selector" />
              </label>
            </div>
            <div style="display: grid; grid-template-columns: 1fr 70px 70px; gap: 6px; margin-top: 4px;">
              <label>
                regex.pattern（可选）：
                <input
                  :value="getRegexPattern('search', 'title')"
                  type="text"
                  style="width: 100%"
                  placeholder="例如：^《(.+)》$"
                  data-testid="spec-search-title-regex-pattern"
                  @input="setRegexPattern('search', 'title', ($event.target as HTMLInputElement).value)"
                />
              </label>
              <label>
                group：
                <input
                  :value="getRegexGroup('search', 'title')"
                  type="number"
                  min="0"
                  max="20"
                  style="width: 100%"
                  :disabled="!getRegexPattern('search', 'title')"
                  data-testid="spec-search-title-regex-group"
                  @input="setRegexGroup('search', 'title', Number(($event.target as HTMLInputElement).value))"
                />
              </label>
              <label>
                flags：
                <input
                  :value="getRegexFlags('search', 'title')"
                  type="text"
                  style="width: 100%"
                  placeholder="i/m/s"
                  :disabled="!getRegexPattern('search', 'title')"
                  data-testid="spec-search-title-regex-flags"
                  @input="setRegexFlags('search', 'title', ($event.target as HTMLInputElement).value)"
                />
              </label>
            </div>
          </div>

          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 110px 90px 1fr; gap: 6px;">
              <label>
                bookUrl.ruleType：
                <select
                  :value="getFieldRuleType('search', 'bookUrl')"
                  style="width: 100%"
                  data-testid="spec-search-bookurl-rule-type"
                  @change="setFieldRuleType('search', 'bookUrl', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                extract：
                <select
                  :value="getFieldExtract('search', 'bookUrl')"
                  style="width: 100%"
                  data-testid="spec-search-bookurl-extract"
                  @change="setFieldExtract('search', 'bookUrl', ($event.target as HTMLSelectElement).value as 'text' | 'attr' | 'html')"
                >
                  <option value="attr">attr</option>
                  <option value="text">text</option>
                  <option value="html">html</option>
                </select>
              </label>
              <label>
                bookUrl.selector：
                <input v-model="editableSpec.search.bookUrl.selector" type="text" style="width: 100%" data-testid="spec-search-bookurl-selector" />
              </label>
            </div>
            <div style="display: grid; grid-template-columns: 1fr 70px; gap: 6px; margin-top: 4px;">
              <label>
                regex.pattern（可选）：
                <input
                  :value="getRegexPattern('search', 'bookUrl')"
                  type="text"
                  style="width: 100%"
                  data-testid="spec-search-bookurl-regex-pattern"
                  @input="setRegexPattern('search', 'bookUrl', ($event.target as HTMLInputElement).value)"
                />
              </label>
              <label>
                group：
                <input
                  :value="getRegexGroup('search', 'bookUrl')"
                  type="number"
                  min="0"
                  max="20"
                  style="width: 100%"
                  :disabled="!getRegexPattern('search', 'bookUrl')"
                  data-testid="spec-search-bookurl-regex-group"
                  @input="setRegexGroup('search', 'bookUrl', Number(($event.target as HTMLInputElement).value))"
                />
              </label>
            </div>
          </div>
        </div>
      </fieldset>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>详情阶段 (detail)</legend>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 130px 1fr; gap: 6px;">
              <label>
                title.ruleType：
                <select
                  :value="getFieldRuleType('detail', 'title')"
                  style="width: 100%"
                  data-testid="spec-detail-title-rule-type"
                  @change="setFieldRuleType('detail', 'title', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                title.selector：
                <input v-model="editableSpec.detail.title.selector" type="text" style="width: 100%" data-testid="spec-detail-title-selector" />
              </label>
            </div>
            <div style="display: grid; grid-template-columns: 1fr 70px 70px; gap: 6px; margin-top: 4px;">
              <label>
                regex.pattern（可选）：
                <input
                  :value="getRegexPattern('detail', 'title')"
                  type="text"
                  style="width: 100%"
                  data-testid="spec-detail-title-regex-pattern"
                  @input="setRegexPattern('detail', 'title', ($event.target as HTMLInputElement).value)"
                />
              </label>
              <label>
                group：
                <input
                  :value="getRegexGroup('detail', 'title')"
                  type="number"
                  min="0"
                  max="20"
                  style="width: 100%"
                  :disabled="!getRegexPattern('detail', 'title')"
                  data-testid="spec-detail-title-regex-group"
                  @input="setRegexGroup('detail', 'title', Number(($event.target as HTMLInputElement).value))"
                />
              </label>
              <label>
                flags：
                <input
                  :value="getRegexFlags('detail', 'title')"
                  type="text"
                  style="width: 100%"
                  placeholder="i/m/s"
                  :disabled="!getRegexPattern('detail', 'title')"
                  data-testid="spec-detail-title-regex-flags"
                  @input="setRegexFlags('detail', 'title', ($event.target as HTMLInputElement).value)"
                />
              </label>
            </div>
          </div>

          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 110px 90px 1fr; gap: 6px;">
              <label>
                tocUrl.ruleType：
                <select
                  :value="getFieldRuleType('detail', 'tocUrl')"
                  style="width: 100%"
                  :disabled="!editableSpec.detail?.tocUrl"
                  data-testid="spec-detail-tocurl-rule-type"
                  @change="setFieldRuleType('detail', 'tocUrl', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                extract：
                <select
                  :value="getFieldExtract('detail', 'tocUrl')"
                  style="width: 100%"
                  :disabled="!editableSpec.detail?.tocUrl"
                  data-testid="spec-detail-tocurl-extract"
                  @change="setFieldExtract('detail', 'tocUrl', ($event.target as HTMLSelectElement).value as 'text' | 'attr' | 'html')"
                >
                  <option value="attr">attr</option>
                  <option value="text">text</option>
                  <option value="html">html</option>
                </select>
              </label>
              <label>
                tocUrl.selector（可选）：
                <input v-model="detailTocSelector" type="text" style="width: 100%" data-testid="spec-detail-tocurl-selector" />
              </label>
            </div>
          </div>
        </div>
      </fieldset>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>目录阶段 (toc)</legend>
        <label>
          目录下一页链接规则（可选）
          <input v-model="tocNextPageSelector" type="text" style="width: 100%"
            placeholder="例如 a[rel='next'] 或 //a[@rel='next']" data-testid="spec-toc-next-page-selector" />
        </label>
        <label style="display: inline-flex; align-items: center; gap: 6px; margin: 6px 0;">
          <input v-model="tocReverse" type="checkbox" data-testid="spec-toc-reverse-checkbox" />
          目录倒序反转 (toc.reverse)：站点按最新章节在前展示时勾选
        </label>
        <div style="display: grid; grid-template-columns: 1fr 2fr; gap: 8px;">
          <label>
            listRuleType：
            <select
              :value="getListRuleType('toc')"
              style="width: 100%"
              data-testid="spec-toc-list-rule-type"
              @change="setListRuleType('toc', ($event.target as HTMLSelectElement).value as RuleType)"
            >
              <option value="css_v1">css_v1</option>
              <option value="xpath">xpath</option>
              <option value="jsonpath">jsonpath</option>
            </select>
          </label>
          <label>
            listSelector：
            <input v-model="editableSpec.toc.listSelector" type="text" style="width: 100%" data-testid="spec-toc-list-selector" />
          </label>
        </div>

        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px;">
          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 110px 90px 1fr; gap: 6px;">
              <label>
                title.ruleType：
                <select
                  :value="getFieldRuleType('toc', 'title')"
                  style="width: 100%"
                  data-testid="spec-toc-title-rule-type"
                  @change="setFieldRuleType('toc', 'title', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                title.scope：
                <select v-model="editableSpec.toc.title.scope" style="width: 100%" data-testid="spec-toc-title-scope">
                  <option value="self">self</option>
                  <option value="item">item</option>
                </select>
              </label>
              <label v-if="editableSpec.toc.title.scope === 'item'">
                title.selector：
                <input v-model="editableSpec.toc.title.selector" type="text" style="width: 100%" data-testid="spec-toc-title-selector" />
              </label>
            </div>
            <div style="display: grid; grid-template-columns: 1fr 70px; gap: 6px; margin-top: 4px;">
              <label>
                regex.pattern（可选）：
                <input
                  :value="getRegexPattern('toc', 'title')"
                  type="text"
                  style="width: 100%"
                  data-testid="spec-toc-title-regex-pattern"
                  @input="setRegexPattern('toc', 'title', ($event.target as HTMLInputElement).value)"
                />
              </label>
              <label>
                group：
                <input
                  :value="getRegexGroup('toc', 'title')"
                  type="number"
                  min="0"
                  max="20"
                  style="width: 100%"
                  :disabled="!getRegexPattern('toc', 'title')"
                  data-testid="spec-toc-title-regex-group"
                  @input="setRegexGroup('toc', 'title', Number(($event.target as HTMLInputElement).value))"
                />
              </label>
            </div>
          </div>

          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 110px 85px 85px 1fr; gap: 6px;">
              <label>
                chapterUrl.ruleType：
                <select
                  :value="getFieldRuleType('toc', 'chapterUrl')"
                  style="width: 100%"
                  data-testid="spec-toc-chapterurl-rule-type"
                  @change="setFieldRuleType('toc', 'chapterUrl', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                scope：
                <select v-model="editableSpec.toc.chapterUrl.scope" style="width: 100%" data-testid="spec-toc-chapterurl-scope">
                  <option value="self">self</option>
                  <option value="item">item</option>
                </select>
              </label>
              <label>
                extract：
                <select
                  :value="getFieldExtract('toc', 'chapterUrl')"
                  style="width: 100%"
                  data-testid="spec-toc-chapterurl-extract"
                  @change="setFieldExtract('toc', 'chapterUrl', ($event.target as HTMLSelectElement).value as 'text' | 'attr' | 'html')"
                >
                  <option value="attr">attr</option>
                  <option value="text">text</option>
                  <option value="html">html</option>
                </select>
              </label>
              <label v-if="editableSpec.toc.chapterUrl.scope === 'item'">
                chapterUrl.selector：
                <input
                  v-model="editableSpec.toc.chapterUrl.selector"
                  type="text"
                  style="width: 100%"
                  data-testid="spec-toc-chapterurl-selector"
                />
              </label>
            </div>
          </div>
        </div>
      </fieldset>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>正文阶段 (content)</legend>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 130px 1fr; gap: 6px;">
              <label>
                body.ruleType：
                <select
                  :value="getFieldRuleType('content', 'body')"
                  style="width: 100%"
                  data-testid="spec-content-body-rule-type"
                  @change="setFieldRuleType('content', 'body', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                body.selector：
                <input v-model="editableSpec.content.body.selector" type="text" style="width: 100%" data-testid="spec-content-body-selector" />
              </label>
            </div>
            <div style="display: grid; grid-template-columns: 1fr 70px 70px; gap: 6px; margin-top: 4px;">
              <label>
                regex.pattern（可选）：
                <input
                  :value="getRegexPattern('content', 'body')"
                  type="text"
                  style="width: 100%"
                  data-testid="spec-content-body-regex-pattern"
                  @input="setRegexPattern('content', 'body', ($event.target as HTMLInputElement).value)"
                />
              </label>
              <label>
                group：
                <input
                  :value="getRegexGroup('content', 'body')"
                  type="number"
                  min="0"
                  max="20"
                  style="width: 100%"
                  :disabled="!getRegexPattern('content', 'body')"
                  data-testid="spec-content-body-regex-group"
                  @input="setRegexGroup('content', 'body', Number(($event.target as HTMLInputElement).value))"
                />
              </label>
              <label>
                flags：
                <input
                  :value="getRegexFlags('content', 'body')"
                  type="text"
                  style="width: 100%"
                  placeholder="i/m/s"
                  :disabled="!getRegexPattern('content', 'body')"
                  data-testid="spec-content-body-regex-flags"
                  @input="setRegexFlags('content', 'body', ($event.target as HTMLInputElement).value)"
                />
              </label>
            </div>
          </div>

          <div style="border: 1px solid #e2e8f0; padding: 6px; border-radius: 4px;">
            <div style="display: grid; grid-template-columns: 130px 1fr; gap: 6px;">
              <label>
                title.ruleType：
                <select
                  :value="getFieldRuleType('content', 'title')"
                  style="width: 100%"
                  :disabled="!editableSpec.content?.title"
                  data-testid="spec-content-title-rule-type"
                  @change="setFieldRuleType('content', 'title', ($event.target as HTMLSelectElement).value as RuleType)"
                >
                  <option value="css_v1">css_v1</option>
                  <option value="xpath">xpath</option>
                  <option value="jsonpath">jsonpath</option>
                </select>
              </label>
              <label>
                title.selector（可选）：
                <input v-model="contentTitleSelector" type="text" style="width: 100%" data-testid="spec-content-title-selector" />
              </label>
            </div>
            <div style="display: grid; grid-template-columns: 1fr 70px; gap: 6px; margin-top: 4px;">
              <label>
                regex.pattern（可选）：
                <input
                  :value="getRegexPattern('content', 'title')"
                  type="text"
                  style="width: 100%"
                  :disabled="!editableSpec.content?.title"
                  data-testid="spec-content-title-regex-pattern"
                  @input="setRegexPattern('content', 'title', ($event.target as HTMLInputElement).value)"
                />
              </label>
              <label>
                group：
                <input
                  :value="getRegexGroup('content', 'title')"
                  type="number"
                  min="0"
                  max="20"
                  style="width: 100%"
                  :disabled="!editableSpec.content?.title || !getRegexPattern('content', 'title')"
                  data-testid="spec-content-title-regex-group"
                  @input="setRegexGroup('content', 'title', Number(($event.target as HTMLInputElement).value))"
                />
              </label>
            </div>
          </div>

          <div style="display: grid; grid-template-columns: 130px 1fr; gap: 6px;">
            <label>
              nextPageUrl.ruleType：
              <select
                :value="getNextPageRuleType()"
                style="width: 100%"
                :disabled="!contentNextPageSelector.trim()"
                data-testid="spec-content-next-page-rule-type"
                @change="setNextPageRuleType(($event.target as HTMLSelectElement).value as RuleType)"
              >
                <option value="css_v1">css_v1</option>
                <option value="xpath">xpath</option>
                <option value="jsonpath">jsonpath</option>
              </select>
            </label>
            <label>
              pagination.nextPageUrl.selector（可选，正文续页链接）：
              <input
                v-model="contentNextPageSelector"
                type="text"
                style="width: 100%"
                placeholder="例如 a.next-page"
                data-testid="spec-content-next-page-selector"
              />
            </label>
          </div>
          <label>
            pagination.maxPages（上限 2–50）：
            <input
              v-model.number="contentMaxPages"
              type="number"
              min="2"
              max="50"
              style="width: 100%"
              :disabled="!contentNextPageSelector.trim()"
              data-testid="spec-content-max-pages"
            />
          </label>

          <div style="grid-column: 1 / -1; margin-top: 6px; padding: 6px 8px; border: 1px dashed #94a3b8; border-radius: 4px; background: #f8fafc;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
              <strong>正文合并后正则净化 (content.replaceRegex，可选)</strong>
              <button type="button" data-testid="spec-content-replace-add-btn" @click="addContentReplaceRule">
                添加净化规则
              </button>
            </div>
            <div
              v-for="(rr, idx) in contentReplaceRules"
              :key="idx"
              style="display: grid; grid-template-columns: 1.5fr 1fr 80px auto; gap: 6px; align-items: center; margin-top: 4px;"
            >
              <input
                v-model="rr.pattern"
                type="text"
                placeholder="正则 pattern"
                :data-testid="`spec-content-replace-pattern-${idx}`"
              />
              <input
                v-model="rr.replacement"
                type="text"
                placeholder="替换文本（留空即删除）"
                :data-testid="`spec-content-replace-replacement-${idx}`"
              />
              <input
                v-model="rr.flags"
                type="text"
                placeholder="flags"
                :data-testid="`spec-content-replace-flags-${idx}`"
              />
              <button
                type="button"
                :data-testid="`spec-content-replace-remove-${idx}`"
                @click="removeContentReplaceRule(idx)"
              >
                删除
              </button>
            </div>
          </div>
        </div>
      </fieldset>
    </div>

    <div v-if="validationResult" class="card" style="margin-top: 10px;" data-testid="rule-validation-box">
      <div>校验状态：<strong>{{ validationResult.valid ? '通过' : '存在错误' }}</strong></div>
      <ul v-if="(validationResult.diagnostics ?? []).length > 0">
        <li v-for="(d, idx) in (validationResult.diagnostics ?? [])" :key="idx" data-testid="validation-diagnostic-item">
          [{{ d.severity }}/{{ d.category }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
        </li>
      </ul>
    </div>

    <div class="card" style="margin-top: 10px;" data-testid="stage-preview-box">
      <strong>逐段预览与诊断（基于已保存快照）：</strong>
      <div style="display: flex; gap: 8px; align-items: center; margin: 8px 0; flex-wrap: wrap;">
        <label>
          预览阶段：
          <select v-model="previewStage" data-testid="preview-stage-select">
            <option value="search">search</option>
            <option value="detail">detail</option>
            <option value="toc">toc</option>
            <option value="content">content</option>
          </select>
        </label>
        <button type="button" :disabled="busy" data-testid="run-stage-preview-btn" @click="runStagePreview">
          运行逐段预览
        </button>
      </div>
      <p v-if="stagePreviewError" style="color: #b91c1c;" data-testid="stage-preview-error">{{ stagePreviewError }}</p>
      <div v-if="stagePreviewResult" data-testid="stage-preview-result">
        <div>
          结果：<strong>{{ stagePreviewResult.ok ? '通过' : '失败' }}</strong> ·
          匹配数：{{ stagePreviewResult.matchCount }} ·
          缺失字段：{{ stagePreviewResult.missingFields.join(', ') || '无' }}
        </div>
        <ul v-if="stagePreviewResult.diagnostics.length > 0">
          <li
            v-for="(d, idx) in stagePreviewResult.diagnostics"
            :key="idx"
            data-testid="stage-preview-diagnostic-item"
          >
            [{{ d.severity }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
          </li>
        </ul>
        <div v-if="stagePreviewResult.pagination" style="margin-top: 4px;" data-testid="stage-preview-pagination">
          分页预览：范围 <code>{{ stagePreviewResult.pagination.verificationScope }}</code> ·
          已合并 {{ stagePreviewResult.pagination.pagesMerged }} 页 ·
          停止原因 <code>{{ stagePreviewResult.pagination.stopReason }}</code>
          <span v-if="stagePreviewResult.pagination.stoppedAtUrl"> · 终止 URL <code>{{ stagePreviewResult.pagination.stoppedAtUrl }}</code></span>
          <span v-if="stagePreviewResult.pagination.missingNextUrl"> · 缺页 URL <code>{{ stagePreviewResult.pagination.missingNextUrl }}</code></span>
        </div>
        <pre data-testid="stage-preview-extracted">{{ JSON.stringify(stagePreviewResult.extracted, null, 2) }}</pre>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  getSnapshot,
  previewRule,
  updateProject,
  validateRule,
  type PreviewRuleResponse,
  type RuleType,
  type StageSnapshotSummary,
  type ValidationResult,
} from '../../api/client';

const props = defineProps<{
  projectId: string;
  expectedRevision: number;
  draftSpec: Record<string, unknown>;
  stageSnapshots: Record<string, StageSnapshotSummary>;
  contentContinuationSnapshots?: StageSnapshotSummary[];
  onReload: () => Promise<void>;
}>();

const jsonMode = ref(false);
const rawJsonText = ref('');
const editableSpec = ref<any>(JSON.parse(JSON.stringify(props.draftSpec)));
const readerLoginUrl = computed({
  get: () => editableSpec.value.loginUrl ?? '',
  set: (value: string) => {
    const url = value.trim();
    if (url) editableSpec.value.loginUrl = url;
    else delete editableSpec.value.loginUrl;
  },
});
const specGroup = computed({
  get: () => editableSpec.value?.group ?? '',
  set: (value: string) => {
    const trimmed = value.trim();
    if (trimmed) editableSpec.value.group = trimmed;
    else delete editableSpec.value.group;
  },
});
const specBookUrlPattern = computed({
  get: () => editableSpec.value?.bookUrlPattern ?? '',
  set: (value: string) => {
    const trimmed = value.trim();
    if (trimmed) editableSpec.value.bookUrlPattern = trimmed;
    else delete editableSpec.value.bookUrlPattern;
  },
});
const specAllowedCoverOriginsText = computed({
  get: () =>
    Array.isArray(editableSpec.value?.allowedCoverOrigins)
      ? editableSpec.value.allowedCoverOrigins.join(', ')
      : '',
  set: (value: string) => {
    const items = value
      .split(/[\s,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (items.length > 0) editableSpec.value.allowedCoverOrigins = items;
    else delete editableSpec.value.allowedCoverOrigins;
  },
});
function getSpecHeader(key: 'userAgent' | 'referer' | 'acceptLanguage'): string {
  return typeof editableSpec.value?.headers?.[key] === 'string'
    ? editableSpec.value.headers[key]
    : '';
}
function setSpecHeader(key: 'userAgent' | 'referer' | 'acceptLanguage', value: string) {
  const trimmed = value.trim();
  if (!trimmed) {
    if (editableSpec.value?.headers && typeof editableSpec.value.headers === 'object') {
      delete editableSpec.value.headers[key];
      if (Object.keys(editableSpec.value.headers).length === 0) {
        delete editableSpec.value.headers;
      }
    }
    return;
  }
  if (!editableSpec.value.headers || typeof editableSpec.value.headers !== 'object') {
    editableSpec.value.headers = {};
  }
  editableSpec.value.headers[key] = trimmed;
}
const specHeaderUa = computed({
  get: () => getSpecHeader('userAgent'),
  set: (v: string) => setSpecHeader('userAgent', v),
});
const specHeaderReferer = computed({
  get: () => getSpecHeader('referer'),
  set: (v: string) => setSpecHeader('referer', v),
});
const specHeaderAcceptLang = computed({
  get: () => getSpecHeader('acceptLanguage'),
  set: (v: string) => setSpecHeader('acceptLanguage', v),
});
const searchCheckKeyword = computed({
  get: () => editableSpec.value?.search?.checkKeyword ?? '',
  set: (value: string) => {
    if (!editableSpec.value?.search) return;
    const trimmed = value.trim();
    if (trimmed) editableSpec.value.search.checkKeyword = trimmed;
    else delete editableSpec.value.search.checkKeyword;
  },
});
const tocReverse = computed<boolean>({
  get: () => Boolean(editableSpec.value?.toc?.reverse),
  set: (checked: boolean) => {
    if (!editableSpec.value?.toc) return;
    if (checked) editableSpec.value.toc.reverse = true;
    else delete editableSpec.value.toc.reverse;
  },
});
const contentReplaceRules = computed<Array<{ pattern: string; replacement: string; flags: string }>>(() => {
  if (!Array.isArray(editableSpec.value?.content?.replaceRegex)) return [];
  return editableSpec.value.content.replaceRegex as Array<{ pattern: string; replacement: string; flags: string }>;
});
function addContentReplaceRule() {
  if (!editableSpec.value?.content) return;
  if (!Array.isArray(editableSpec.value.content.replaceRegex)) {
    editableSpec.value.content.replaceRegex = [];
  }
  editableSpec.value.content.replaceRegex.push({ pattern: '', replacement: '', flags: '' });
}
function removeContentReplaceRule(index: number) {
  if (!Array.isArray(editableSpec.value?.content?.replaceRegex)) return;
  editableSpec.value.content.replaceRegex.splice(index, 1);
  if (editableSpec.value.content.replaceRegex.length === 0) {
    delete editableSpec.value.content.replaceRegex;
  }
}
const tocNextPageSelector = computed({
  get: () => editableSpec.value.toc?.nextPageUrl?.selector ?? '',
  set: (value: string) => {
    const selector = value.trim();
    if (!selector) {
      delete editableSpec.value.toc.nextPageUrl;
      return;
    }
    const ruleType = selector.startsWith('/') || selector.startsWith('./') ? 'xpath' : undefined;
    editableSpec.value.toc.nextPageUrl = { selector, extract: 'attr', attr: 'href', scope: 'document', ruleType };
  },
});
const crossOriginEnabled = ref(false);
const busy = ref(false);
const saveNotice = ref('');
const saveError = ref('');
const conflictBanner = ref('');
const validationResult = ref<ValidationResult | null>(null);
const previewStage = ref<'search' | 'detail' | 'toc' | 'content'>('search');
const stagePreviewResult = ref<PreviewRuleResponse | null>(null);
const stagePreviewError = ref('');
let unmounted = false;

onBeforeUnmount(() => {
  unmounted = true;
});

function syncLocalStateFromEditableSpec() {
  crossOriginEnabled.value = Boolean(
    typeof editableSpec.value?.search?.allowedOrigin === 'string' &&
      editableSpec.value.search.allowedOrigin.trim(),
  );
}

watch(
  () => JSON.stringify(props.draftSpec),
  (serialized) => {
    editableSpec.value = JSON.parse(serialized);
    syncLocalStateFromEditableSpec();
    rawJsonText.value = JSON.stringify(editableSpec.value, null, 2);
    conflictBanner.value = '';
  },
  { immediate: true },
);

const siteResponseCharset = computed<'utf-8' | 'gbk'>({
  get: () => (editableSpec.value?.responseCharset === 'gbk' ? 'gbk' : 'utf-8'),
  set: (val) => {
    if (val === 'gbk') {
      editableSpec.value.responseCharset = 'gbk';
    } else {
      delete editableSpec.value.responseCharset;
    }
  },
});

const searchMethod = computed<'GET' | 'POST'>({
  get: () => (editableSpec.value?.search?.method === 'POST' ? 'POST' : 'GET'),
  set: (val) => {
    if (!editableSpec.value.search) return;
    editableSpec.value.search.method = val;
    if (val === 'POST') {
      if (
        !Array.isArray(editableSpec.value.search.formFields) ||
        editableSpec.value.search.formFields.length === 0
      ) {
        editableSpec.value.search.formFields = [{ name: 'q', value: '{keyword}' }];
      }
    } else {
      delete editableSpec.value.search.formFields;
    }
  },
});

const searchRequestCharset = computed<'utf-8' | 'gbk'>({
  get: () => (editableSpec.value?.search?.charset === 'gbk' ? 'gbk' : 'utf-8'),
  set: (val) => {
    if (!editableSpec.value.search) return;
    editableSpec.value.search.charset = val;
  },
});

const searchResponseCharset = computed<'inherit' | 'utf-8' | 'gbk'>({
  get: () => {
    const rc = editableSpec.value?.search?.responseCharset;
    return rc === 'utf-8' || rc === 'gbk' ? rc : 'inherit';
  },
  set: (val) => {
    if (!editableSpec.value.search) return;
    if (val === 'inherit') {
      delete editableSpec.value.search.responseCharset;
    } else {
      editableSpec.value.search.responseCharset = val;
    }
  },
});

const searchCrossOriginEnabled = computed<boolean>({
  get: () => crossOriginEnabled.value,
  set: (enabled) => {
    crossOriginEnabled.value = enabled;
    if (!enabled && editableSpec.value?.search) {
      delete editableSpec.value.search.allowedOrigin;
    }
  },
});

const searchAllowedOrigin = computed<string>({
  get: () =>
    typeof editableSpec.value?.search?.allowedOrigin === 'string'
      ? editableSpec.value.search.allowedOrigin
      : '',
  set: (val: string) => {
    if (!editableSpec.value.search) return;
    const trimmed = val.trim();
    if (!trimmed) {
      delete editableSpec.value.search.allowedOrigin;
    } else {
      editableSpec.value.search.allowedOrigin = trimmed;
    }
  },
});

const searchFormFields = computed<Array<{ name: string; value: string }>>(() => {
  if (!editableSpec.value?.search) return [];
  if (!Array.isArray(editableSpec.value.search.formFields)) {
    return [];
  }
  return editableSpec.value.search.formFields as Array<{ name: string; value: string }>;
});

const postKeywordFieldCount = computed(() =>
  searchFormFields.value.filter(
    (f) => typeof f?.value === 'string' && f.value.includes('{keyword}'),
  ).length,
);

function addFormField() {
  if (!editableSpec.value?.search) return;
  if (!Array.isArray(editableSpec.value.search.formFields)) {
    editableSpec.value.search.formFields = [];
  }
  editableSpec.value.search.formFields.push({ name: '', value: '' });
}

function removeFormField(index: number) {
  if (!Array.isArray(editableSpec.value?.search?.formFields)) return;
  if (editableSpec.value.search.formFields.length <= 1) return;
  editableSpec.value.search.formFields.splice(index, 1);
}

const detailTocSelector = computed({
  get: () => editableSpec.value?.detail?.tocUrl?.selector ?? '',
  set: (val: string) => {
    if (!val.trim()) {
      delete editableSpec.value.detail.tocUrl;
    } else if (editableSpec.value.detail.tocUrl) {
      editableSpec.value.detail.tocUrl.selector = val.trim();
    } else {
      editableSpec.value.detail.tocUrl = {
        selector: val.trim(),
        extract: 'attr',
        attr: 'href',
        scope: 'document',
      };
    }
  },
});

const contentTitleSelector = computed({
  get: () => editableSpec.value?.content?.title?.selector ?? '',
  set: (val: string) => {
    if (!val.trim()) {
      delete editableSpec.value.content.title;
    } else if (editableSpec.value.content.title) {
      editableSpec.value.content.title.selector = val.trim();
    } else {
      editableSpec.value.content.title = {
        selector: val.trim(),
        extract: 'text',
        scope: 'document',
      };
    }
  },
});

const contentNextPageSelector = computed({
  get: () => editableSpec.value?.content?.pagination?.nextPageUrl?.selector ?? '',
  set: (val: string) => {
    if (!val.trim()) {
      if (editableSpec.value?.content) {
        delete editableSpec.value.content.pagination;
      }
    } else {
      const existingMax = Number(editableSpec.value?.content?.pagination?.maxPages);
      const maxPages = Number.isFinite(existingMax) && existingMax >= 2 && existingMax <= 50 ? existingMax : 20;
      const existingNext = editableSpec.value?.content?.pagination?.nextPageUrl;
      editableSpec.value.content.pagination = {
        nextPageUrl: existingNext
          ? { ...existingNext, selector: val.trim() }
          : {
              selector: val.trim(),
              extract: 'attr',
              attr: 'href',
              scope: 'document',
            },
        maxPages,
      };
    }
  },
});

type StageKey = 'search' | 'detail' | 'toc' | 'content';

function getListRuleType(stage: 'search' | 'toc'): RuleType {
  const val = editableSpec.value?.[stage]?.listRuleType;
  return val === 'xpath' || val === 'jsonpath' ? val : 'css_v1';
}

function setListRuleType(stage: 'search' | 'toc', val: RuleType): void {
  if (!editableSpec.value?.[stage]) return;
  if (val === 'css_v1') {
    delete editableSpec.value[stage].listRuleType;
  } else {
    editableSpec.value[stage].listRuleType = val;
  }
}

function getFieldObj(stage: StageKey, field: string): Record<string, any> | null {
  const f = editableSpec.value?.[stage]?.[field];
  return f && typeof f === 'object' ? (f as Record<string, any>) : null;
}

function getFieldRuleType(stage: StageKey, field: string): RuleType {
  const val = getFieldObj(stage, field)?.ruleType;
  return val === 'xpath' || val === 'jsonpath' ? val : 'css_v1';
}

function setFieldRuleType(stage: StageKey, field: string, val: RuleType): void {
  const f = getFieldObj(stage, field);
  if (!f) return;
  if (val === 'css_v1') {
    delete f.ruleType;
  } else {
    f.ruleType = val;
    if (val === 'jsonpath' && f.extract === 'attr') {
      f.extract = 'text';
      delete f.attr;
    }
  }
}

function getFieldExtract(stage: StageKey, field: string): 'text' | 'attr' | 'html' {
  const ext = getFieldObj(stage, field)?.extract;
  return ext === 'attr' || ext === 'html' ? ext : 'text';
}

function setFieldExtract(stage: StageKey, field: string, val: 'text' | 'attr' | 'html'): void {
  const f = getFieldObj(stage, field);
  if (!f) return;
  f.extract = val;
  if (val === 'attr') {
    if (!f.attr) f.attr = 'href';
  } else {
    delete f.attr;
  }
}

function getNextPageRuleType(): RuleType {
  const val = editableSpec.value?.content?.pagination?.nextPageUrl?.ruleType;
  return val === 'xpath' || val === 'jsonpath' ? val : 'css_v1';
}

function setNextPageRuleType(val: RuleType): void {
  const next = editableSpec.value?.content?.pagination?.nextPageUrl;
  if (!next || typeof next !== 'object') return;
  if (val === 'css_v1') {
    delete next.ruleType;
  } else {
    next.ruleType = val;
    if (val === 'jsonpath' && next.extract === 'attr') {
      next.extract = 'text';
      delete next.attr;
    }
  }
}

function getRegexPattern(stage: StageKey, field: string): string {
  return String(getFieldObj(stage, field)?.regex?.pattern ?? '');
}

function setRegexPattern(stage: StageKey, field: string, pattern: string): void {
  const f = getFieldObj(stage, field);
  if (!f) return;
  if (!pattern) {
    delete f.regex;
  } else {
    const existing = f.regex && typeof f.regex === 'object' ? f.regex : {};
    f.regex = {
      pattern,
      group: Number.isFinite(Number(existing.group)) ? Math.max(0, Math.round(Number(existing.group))) : 0,
      flags: typeof existing.flags === 'string' ? existing.flags : '',
    };
  }
}

function getRegexGroup(stage: StageKey, field: string): number {
  const g = Number(getFieldObj(stage, field)?.regex?.group ?? 0);
  return Number.isFinite(g) && g >= 0 ? Math.round(g) : 0;
}

function setRegexGroup(stage: StageKey, field: string, group: number): void {
  const f = getFieldObj(stage, field);
  if (!f || !f.regex || typeof f.regex !== 'object') return;
  f.regex.group = Number.isFinite(group) ? Math.max(0, Math.min(20, Math.round(group))) : 0;
}

function getRegexFlags(stage: StageKey, field: string): string {
  return String(getFieldObj(stage, field)?.regex?.flags ?? '');
}

function setRegexFlags(stage: StageKey, field: string, flags: string): void {
  const f = getFieldObj(stage, field);
  if (!f || !f.regex || typeof f.regex !== 'object') return;
  f.regex.flags = flags;
}

const contentMaxPages = computed({
  get: () => editableSpec.value?.content?.pagination?.maxPages ?? 20,
  set: (val: number) => {
    if (!editableSpec.value?.content?.pagination) return;
    const bounded = Math.max(2, Math.min(50, Math.round(Number(val) || 20)));
    editableSpec.value.content.pagination.maxPages = bounded;
  },
});

function cleanFieldRuleInPlace(fieldObj: unknown): void {
  if (!fieldObj || typeof fieldObj !== 'object') return;
  const f = fieldObj as Record<string, any>;
  if (!f.ruleType || f.ruleType === 'css_v1') {
    delete f.ruleType;
  }
  if (f.extract !== 'attr') {
    delete f.attr;
  }
  if (f.scope === 'self') {
    delete f.selector;
  }
  if (f.regex && typeof f.regex === 'object') {
    const pattern = typeof f.regex.pattern === 'string' ? f.regex.pattern : '';
    if (!pattern) {
      delete f.regex;
    }
  }
}

function sanitizeEditableSpec(spec: Record<string, any>): Record<string, unknown> {
  const cloned = JSON.parse(JSON.stringify(spec)) as Record<string, any>;
  if (cloned.responseCharset === 'utf-8' || !cloned.responseCharset) {
    delete cloned.responseCharset;
  }
  if (!cloned.group || (typeof cloned.group === 'string' && !cloned.group.trim())) {
    delete cloned.group;
  }
  if (!cloned.bookUrlPattern || (typeof cloned.bookUrlPattern === 'string' && !cloned.bookUrlPattern.trim())) {
    delete cloned.bookUrlPattern;
  }
  if (Array.isArray(cloned.allowedCoverOrigins) && cloned.allowedCoverOrigins.length === 0) {
    delete cloned.allowedCoverOrigins;
  }
  if (cloned.headers && typeof cloned.headers === 'object') {
    for (const hk of ['userAgent', 'referer', 'acceptLanguage']) {
      if (typeof cloned.headers[hk] !== 'string' || !cloned.headers[hk].trim()) {
        delete cloned.headers[hk];
      }
    }
    if (Object.keys(cloned.headers).length === 0) {
      delete cloned.headers;
    }
  }
  for (const stName of ['search', 'toc', 'explore']) {
    const st = cloned[stName];
    if (st && typeof st === 'object' && (!st.listRuleType || st.listRuleType === 'css_v1')) {
      delete st.listRuleType;
    }
  }
  if (cloned.search && typeof cloned.search === 'object') {
    if (cloned.search.method !== 'POST') {
      delete cloned.search.formFields;
    }
    if (
      !crossOriginEnabled.value ||
      typeof cloned.search.allowedOrigin !== 'string' ||
      !cloned.search.allowedOrigin.trim()
    ) {
      delete cloned.search.allowedOrigin;
    } else {
      cloned.search.allowedOrigin = cloned.search.allowedOrigin.trim();
    }
    if (!cloned.search.responseCharset) {
      delete cloned.search.responseCharset;
    }
    if (typeof cloned.search.checkKeyword !== 'string' || !cloned.search.checkKeyword.trim()) {
      delete cloned.search.checkKeyword;
    }
    for (const key of ['title', 'bookUrl', 'author', 'coverUrl', 'intro']) {
      cleanFieldRuleInPlace(cloned.search[key]);
    }
  }
  if (cloned.detail && typeof cloned.detail === 'object') {
    for (const key of ['title', 'author', 'intro', 'coverUrl', 'tocUrl']) {
      cleanFieldRuleInPlace(cloned.detail[key]);
    }
  }
  if (cloned.toc && typeof cloned.toc === 'object') {
    if (!cloned.toc.reverse) {
      delete cloned.toc.reverse;
    }
    for (const key of ['title', 'chapterUrl']) {
      cleanFieldRuleInPlace(cloned.toc[key]);
    }
  }
  if (cloned.content && typeof cloned.content === 'object') {
    for (const key of ['body', 'title']) {
      cleanFieldRuleInPlace(cloned.content[key]);
    }
    if (Array.isArray(cloned.content.replaceRegex)) {
      cloned.content.replaceRegex = cloned.content.replaceRegex.filter(
        (rr: Record<string, any>) => rr && typeof rr.pattern === 'string' && rr.pattern.length > 0,
      );
      if (cloned.content.replaceRegex.length === 0) {
        delete cloned.content.replaceRegex;
      }
    }
    if (cloned.content.pagination && typeof cloned.content.pagination === 'object') {
      cleanFieldRuleInPlace(cloned.content.pagination.nextPageUrl);
    }
  }
  if (cloned.explore && typeof cloned.explore === 'object') {
    for (const key of ['title', 'bookUrl', 'author', 'coverUrl', 'intro']) {
      cleanFieldRuleInPlace(cloned.explore[key]);
    }
  }
  return cloned as Record<string, unknown>;
}

function currentSpecPayload(): Record<string, unknown> {
  if (jsonMode.value) {
    return JSON.parse(rawJsonText.value) as Record<string, unknown>;
  }
  return sanitizeEditableSpec(editableSpec.value);
}

function toggleMode() {
  saveError.value = '';
  if (!jsonMode.value) {
    rawJsonText.value = JSON.stringify(sanitizeEditableSpec(editableSpec.value), null, 2);
    jsonMode.value = true;
  } else {
    try {
      editableSpec.value = JSON.parse(rawJsonText.value);
      syncLocalStateFromEditableSpec();
      jsonMode.value = false;
    } catch (err) {
      saveError.value = `JSON 格式错误: ${err instanceof Error ? err.message : String(err)}`;
    }
  }
}

async function runValidate() {
  const reqProjectId = props.projectId;
  busy.value = true;
  saveError.value = '';
  try {
    const res = await validateRule(currentSpecPayload());
    if (unmounted || props.projectId !== reqProjectId) return;
    validationResult.value = res;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    saveError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function saveDraft() {
  const reqProjectId = props.projectId;
  busy.value = true;
  saveError.value = '';
  saveNotice.value = '';
  conflictBanner.value = '';
  try {
    const spec = currentSpecPayload();
    await updateProject(reqProjectId, {
      expectedRevision: props.expectedRevision,
      name: typeof spec.name === 'string' ? spec.name : undefined,
      baseUrl: typeof spec.baseUrl === 'string' ? spec.baseUrl : undefined,
      draftSpec: spec,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    saveNotice.value = '草稿已保存到 SQLite，旧测试结果（若有）已自动标记为待验证/过期。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    if (err instanceof ApiClientError && err.code === 'REVISION_CONFLICT') {
      conflictBanner.value = err.message;
    } else {
      saveError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    }
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function runStagePreview() {
  const reqProjectId = props.projectId;
  busy.value = true;
  stagePreviewError.value = '';
  stagePreviewResult.value = null;
  try {
    const snapSummary = props.stageSnapshots[previewStage.value];
    if (!snapSummary) {
      stagePreviewError.value = `请先在上方导入或采集 ${previewStage.value} 阶段 HTML 样本。`;
      return;
    }
    const snap = await getSnapshot(snapSummary.snapshotId);
    if (unmounted || props.projectId !== reqProjectId) return;
    let continuationSamples:
      | Array<{
          pageUrl: string;
          requestedUrl?: string;
          html: string;
          sha256: string;
          byteSize: number;
          sampleFormat?: 'html' | 'json';
        }>
      | undefined;
    if (previewStage.value === 'content' && (props.contentContinuationSnapshots ?? []).length > 0) {
      const boundContinuations = props.contentContinuationSnapshots ?? [];
      const contSnaps = await Promise.all(boundContinuations.map((item) => getSnapshot(item.snapshotId)));
      if (unmounted || props.projectId !== reqProjectId) return;
      continuationSamples = contSnaps.map((item, idx) => ({
        pageUrl: item.snapshot.pageUrl,
        ...(boundContinuations[idx]?.requestedUrl
          ? { requestedUrl: boundContinuations[idx]!.requestedUrl }
          : {}),
        html: item.html,
        sha256: item.snapshot.sha256,
        byteSize: item.snapshot.byteSize,
        ...(item.snapshot.sampleFormat ? { sampleFormat: item.snapshot.sampleFormat } : {}),
      }));
    }
    const res = await previewRule({
      projectId: reqProjectId,
      spec: currentSpecPayload(),
      stage: previewStage.value,
      pageUrl: snap.snapshot.pageUrl,
      html: snap.html,
      sha256: snap.snapshot.sha256,
      byteSize: snap.snapshot.byteSize,
      sampleFormat: snap.snapshot.sampleFormat ?? undefined,
      continuationSamples,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    stagePreviewResult.value = res;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    stagePreviewError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}
</script>
