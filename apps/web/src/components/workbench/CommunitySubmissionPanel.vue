<template>
  <div class="card" data-testid="community-submission-panel">
    <h3>7. 社区投稿包生成与公开字段预览（仅从不可变正式版本）</h3>
    <p style="font-size: 0.9em; color: #475569; margin-top: 0;">
      仅允许已保存的不可变正式版本（且该版本绑定快照已通过搜索、详情、目录、正文四段联测及目标适配器能力检查）生成社区投稿包。
      HTML 快照、提取出的章节正文、Cookie、专用 Profile、密钥、本地路径、原始诊断和 AI 历史保留在本机。
      单页规则可直接提交线上 PR 门禁与 GitHub Pages 构建；若规则启用正文续页（<code>content.pagination</code>），则属于<strong>可本地验证，暂不支持线上发布</strong>（默认 PR / Pages 门禁缺少外部 HTML 复核样本将拒绝无证据分页投稿，仅支持本机配合 <code>--verification-samples</code> 离线校验）。
    </p>

    <div v-if="versions.length === 0" data-testid="submission-no-versions">
      当前尚无不可变正式版本。请先保存正式版本并在该版本上运行四段联测。
    </div>

    <div v-else>
      <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 8px;">
        <label>
          选择不可变正式版本：
          <select v-model="selectedVersionId" style="width: 100%" data-testid="submission-version-select">
            <option v-for="v in versions" :key="v.versionId" :value="v.versionId">
              v{{ v.version }} ({{ v.origin }} · {{ v.versionId.slice(0, 8) }})
            </option>
          </select>
        </label>
        <label>
          稳定条目 ID (slug)：
          <input v-model="entryId" type="text" style="width: 100%" data-testid="submission-entry-id-input" placeholder="my-novel-source" />
        </label>
        <label>
          社区 Revision：
          <input v-model.number="revision" type="number" min="1" style="width: 100%" data-testid="submission-revision-input" />
        </label>
        <label>
          展示名称：
          <input v-model="displayName" type="text" style="width: 100%" data-testid="submission-display-name-input" />
        </label>
        <label>
          贡献者署名：
          <input v-model="contributor" type="text" style="width: 100%" data-testid="submission-contributor-input" />
        </label>
        <label>
          开源许可：
          <select v-model="license" style="width: 100%" data-testid="submission-license-select">
            <option value="MIT">MIT</option>
            <option value="Apache-2.0">Apache-2.0</option>
            <option value="BSD-3-Clause">BSD-3-Clause</option>
            <option value="CC0-1.0">CC0-1.0</option>
            <option value="CC-BY-4.0">CC-BY-4.0</option>
            <option value="Unlicense">Unlicense</option>
          </select>
        </label>
        <label>
          来源类型：
          <select v-model="originType" style="width: 100%" data-testid="submission-origin-type-select">
            <option value="controlled-fixture">controlled-fixture (受控夹具)</option>
            <option value="public-site">public-site (公开站点)</option>
          </select>
        </label>
      </div>

      <label style="display: block; margin-top: 8px;">
        变更摘要：
        <input v-model="changeSummary" type="text" style="width: 100%" data-testid="submission-change-summary-input" />
      </label>

      <div style="margin-top: 8px; display: flex; gap: 14px; flex-wrap: wrap; align-items: center;">
        <strong>目标阅读器声明：</strong>
        <label>
          <input type="checkbox" value="legado-3::3.26101819" v-model="selectedTargetKeys" data-testid="submission-target-legado" />
          Android Legado (3.26101819)
        </label>
        <label>
          <input type="checkbox" value="code-novel-reader::0.7.4" v-model="selectedTargetKeys" data-testid="submission-target-cnr" />
          VS Code Code Novel Reader (0.7.4)
        </label>
        <label>
          证据类型：
          <select v-model="evidenceType" data-testid="submission-evidence-type-select">
            <option value="controlled-fixture">controlled-fixture</option>
            <option value="local-mock">local-mock</option>
            <option value="real-reader">real-reader</option>
          </select>
        </label>
      </div>

      <div style="margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap;">
        <button
          type="button"
          :disabled="busy || !selectedVersionId"
          data-testid="preview-submission-btn"
          @click="handlePreview"
        >
          预览投稿公开字段与发布资格
        </button>
      </div>

      <p v-if="errorMsg" style="color: #b91c1c;" data-testid="submission-error">{{ errorMsg }}</p>
      <p v-if="noticeMsg" style="color: #047857;" data-testid="submission-notice">{{ noticeMsg }}</p>

      <div v-if="preview" class="card" style="margin-top: 10px;" data-testid="submission-preview-box">
        <div v-if="!preview.eligible" data-testid="submission-blocked-box">
          <strong style="color: #b91c1c;">不符合社区投稿发布资格（已阻止生成）：</strong>
          <ul data-testid="submission-diagnostics-list">
            <li v-for="(d, idx) in preview.diagnostics" :key="idx">
              [{{ d.severity }}/{{ d.category }}] <code>{{ d.fieldPath }}</code> — <code>{{ d.code }}</code>: {{ d.message }}
            </li>
          </ul>
        </div>

        <div v-else data-testid="submission-eligible-box">
          <strong style="color: #047857;">发布资格检查通过 · 目标目录：<code>{{ preview.targetDirectory }}</code></strong>
          <div
            v-if="preview.onlinePublishSupport === 'LOCAL_VERIFICATION_ONLY'"
            data-testid="submission-online-scope-notice"
            style="margin-top: 8px; padding: 8px 10px; border-radius: 6px; background: #fff7ed; border: 1px solid #fdba74; color: #9a3412;"
          >
            <strong>可本地验证，暂不支持线上发布：</strong>
            {{ preview.onlinePublishNote }}
          </div>
          <div>
            关联联测 Run：<code>{{ preview.matchedTestRunId }}</code> ·
            规则摘要：<code>{{ preview.specSha256 }}</code>
            <span v-if="preview.previewToken">
              · 预览凭据：<code>{{ preview.previewToken.slice(0, 18) }}...</code>
            </span>
          </div>

          <div style="margin-top: 8px;">
            <strong>将公开的字段（逐项核对）：</strong>
            <ul data-testid="submission-public-fields-list">
              <li v-for="pf in preview.publicFields" :key="pf.fieldPath">
                <code>{{ pf.fieldPath }}</code>（{{ pf.label }}）：{{ pf.valueSummary }}
              </li>
            </ul>
          </div>

          <div style="margin-top: 8px;">
            <strong>留在本机、绝不写入投稿包的私有数据：</strong>
            <ul data-testid="submission-excluded-private-list">
              <li v-for="ex in preview.excludedPrivateData" :key="ex">{{ ex }}</li>
            </ul>
          </div>

          <details open style="margin-top: 8px;">
            <summary style="cursor: pointer;">查看实际将写入 ZIP 的完整 manifest.json 与 source.json</summary>
            <pre data-testid="submission-manifest-preview" style="max-height: 220px; overflow: auto;">{{ preview.manifestJson ?? JSON.stringify(preview.manifest, null, 2) }}</pre>
            <pre data-testid="submission-source-preview" style="max-height: 220px; overflow: auto;">{{ preview.sourceJson ?? JSON.stringify(preview.sourceSpec, null, 2) }}</pre>
          </details>

          <div style="margin-top: 10px;">
            <label>
              <input v-model="userConfirmed" type="checkbox" data-testid="confirm-submission-checkbox" />
              我已逐项检查上述公开字段，确认不包含 HTML 快照、章节正文、Cookie、Profile、密钥或本机路径。
            </label>
          </div>
          <div style="margin-top: 8px; display: flex; gap: 8px; flex-wrap: wrap;">
            <button
              type="button"
              :disabled="busy || !userConfirmed"
              data-testid="generate-submission-btn"
              @click="handleGenerate"
            >
              确认生成并下载投稿包 (ZIP)
            </button>
          </div>
        </div>
      </div>

      <div v-if="generatedPkg" class="card" style="margin-top: 10px;" data-testid="submission-generated-box">
        <div>
          <strong>投稿包已生成：</strong>
          <code>{{ generatedPkg.archiveFilename }}</code> ·
          ZIP SHA-256：<code>{{ generatedPkg.archiveSha256.slice(0, 16) }}...</code>
        </div>
        <div style="display: flex; gap: 12px; margin-top: 6px; flex-wrap: wrap;">
          <a
            v-if="zipHref"
            :href="zipHref"
            :download="generatedPkg.archiveFilename"
            data-testid="download-submission-zip-link"
          >
            下载投稿包 {{ generatedPkg.archiveFilename }}
          </a>
          <a
            v-if="manifestHref"
            :href="manifestHref"
            :download="generatedPkg.manifestFilename"
            data-testid="download-submission-manifest-link"
          >
            下载 manifest.json
          </a>
          <a
            v-if="sourceHref"
            :href="sourceHref"
            :download="generatedPkg.sourceFilename"
            data-testid="download-submission-source-link"
          >
            下载 source.json
          </a>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  generateSubmissionPackage,
  previewSubmissionPackage,
  type PreviewSubmissionPackageResponse,
  type RuleVersionSummary,
  type SubmissionPackageResponse,
} from '../../api/client';

const props = defineProps<{
  sourceId: string;
  projectName: string;
  currentVersionId: string | null;
  versions: RuleVersionSummary[];
}>();

const selectedVersionId = ref<string>(props.currentVersionId ?? props.versions[0]?.versionId ?? '');
const entryId = ref('custom-novel-source');
const revision = ref(1);
const displayName = ref(props.projectName);
const contributor = ref('studio-contributor');
const license = ref('MIT');
const originType = ref<'controlled-fixture' | 'public-site'>('controlled-fixture');
const changeSummary = ref('通过四段联测与适配器能力检查的可复用规则版本');
const selectedTargetKeys = ref<string[]>(['legado-3::3.26101819']);
const evidenceType = ref<'controlled-fixture' | 'local-mock' | 'real-reader'>('controlled-fixture');

const busy = ref(false);
const errorMsg = ref('');
const noticeMsg = ref('');
const preview = ref<PreviewSubmissionPackageResponse | null>(null);
const userConfirmed = ref(false);
const generatedPkg = ref<SubmissionPackageResponse | null>(null);

const zipHref = ref('');
const manifestHref = ref('');
const sourceHref = ref('');

function revokeAllUrls() {
  for (const r of [zipHref, manifestHref, sourceHref]) {
    if (r.value) {
      URL.revokeObjectURL(r.value);
      r.value = '';
    }
  }
}

onBeforeUnmount(() => {
  revokeAllUrls();
});

watch(
  () => [props.currentVersionId, props.versions] as const,
  ([curr, vers]) => {
    if (curr && vers.some((v) => v.versionId === curr)) {
      selectedVersionId.value = curr;
    } else if (vers.length > 0 && !vers.some((v) => v.versionId === selectedVersionId.value)) {
      selectedVersionId.value = vers[0]!.versionId;
    }
  },
  { immediate: true },
);

watch([selectedVersionId, entryId, revision, displayName, contributor, license, originType, changeSummary, selectedTargetKeys, evidenceType], () => {
  userConfirmed.value = false;
});

function buildRequestPayload() {
  const targets = selectedTargetKeys.value.map((key) => {
    const [adapterId, targetVersion] = key.split('::');
    return {
      adapterId: adapterId!,
      targetVersion: targetVersion!,
      evidenceType: evidenceType.value,
    };
  });
  return {
    versionId: selectedVersionId.value,
    entryId: entryId.value.trim(),
    revision: revision.value,
    displayName: displayName.value.trim() || undefined,
    contributor: contributor.value.trim(),
    license: license.value,
    changeSummary: changeSummary.value.trim(),
    originType: originType.value,
    targets: targets.length > 0 ? targets : [{ adapterId: 'legado-3', targetVersion: '3.26101819', evidenceType: evidenceType.value }],
  };
}

async function handlePreview() {
  busy.value = true;
  errorMsg.value = '';
  noticeMsg.value = '';
  userConfirmed.value = false;
  generatedPkg.value = null;
  revokeAllUrls();
  try {
    preview.value = await previewSubmissionPackage(props.sourceId, buildRequestPayload());
  } catch (err) {
    errorMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

async function handleGenerate() {
  if (!preview.value?.eligible || !userConfirmed.value) return;
  busy.value = true;
  errorMsg.value = '';
  noticeMsg.value = '';
  revokeAllUrls();
  try {
    const res = await generateSubmissionPackage(props.sourceId, {
      ...buildRequestPayload(),
      userConfirmedPublicFields: true,
      previewToken: preview.value.previewToken ?? undefined,
      expectedPreviewDigest: preview.value.previewDigest ?? undefined,
    });
    generatedPkg.value = res;
    const rawZip = Uint8Array.from(atob(res.archiveBase64), (c) => c.charCodeAt(0));
    zipHref.value = URL.createObjectURL(new Blob([rawZip], { type: 'application/zip' }));
    manifestHref.value = URL.createObjectURL(new Blob([res.manifestJson], { type: 'application/json;charset=utf-8' }));
    sourceHref.value = URL.createObjectURL(new Blob([res.sourceJson], { type: 'application/json;charset=utf-8' }));
    noticeMsg.value = `已生成投稿包 ${res.archiveFilename}。`;
  } catch (err) {
    errorMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}
</script>
