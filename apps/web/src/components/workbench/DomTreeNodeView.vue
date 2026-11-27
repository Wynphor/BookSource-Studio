<template>
  <div style="margin-left: 14px; font-family: monospace; font-size: 0.9em;" :data-testid="`dom-node-${node.nodeId}`">
    <details :open="depth < 3">
      <summary
        :style="{
          cursor: 'pointer',
          backgroundColor: isHighlighted ? '#fef08a' : 'transparent',
          padding: '1px 4px',
          borderRadius: '3px',
        }"
        :data-highlighted="isHighlighted ? 'true' : 'false'"
      >
        <span>&lt;{{ node.tag }}</span>
        <span v-if="node.idAttr" style="color: #0369a1;">#{{ node.idAttr }}</span>
        <span v-if="(node.classes ?? []).length > 0" style="color: #7c3aed;">.{{ (node.classes ?? []).join('.') }}</span>
        <span v-for="(val, key) in safeAttrs" :key="key" style="color: #0f766e;"> {{ key }}="{{ val }}"</span>
        <span>&gt;</span>
        <span style="color: #64748b; margin-left: 6px;">[{{ node.cssPath }}]</span>
        <span v-if="node.textPreview" style="color: #334155; margin-left: 6px;">"{{ node.textPreview }}"</span>
        <span v-if="isHighlighted" style="color: #b45309; font-weight: bold; margin-left: 6px;">[命中]</span>
      </summary>
      <div v-if="(node.children ?? []).length > 0">
        <DomTreeNodeView
          v-for="child in (node.children ?? [])"
          :key="child.nodeId"
          :node="child"
          :depth="depth + 1"
          :highlighted-paths="highlightedPaths"
        />
        <div v-if="node.truncatedChildren" style="margin-left: 14px; color: #64748b;">
          ... (子节点因深度/数量上限已截断，共 {{ node.childCount }} 个子元素)
        </div>
      </div>
    </details>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import type { DomTreeNode } from '../../api/client';

defineOptions({ name: 'DomTreeNodeView' });

const props = defineProps<{
  node: DomTreeNode;
  depth: number;
  highlightedPaths: Set<string>;
}>();

const isHighlighted = computed(() => props.highlightedPaths.has(props.node.cssPath));

const safeAttrs = computed(() => {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(props.node.attrs ?? {})) {
    if (k !== 'id' && k !== 'class') {
      out[k] = v;
    }
  }
  return out;
});
</script>
