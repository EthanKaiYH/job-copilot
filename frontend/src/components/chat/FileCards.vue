<script setup>
import { computed } from 'vue'
import { notifyError } from '../../api'
import { downloadGeneratedFile, generatedFilePath } from '../../api/generatedFiles'

const props = defineProps({
  files: { type: Array, default: () => [] },
})

const items = computed(() =>
  (props.files || [])
    .filter((f) => generatedFilePath(f?.url))
    .filter((f, i, arr) => arr.findIndex((x) => x.url === f.url) === i)
    .map((f) => ({
      name: f.name || '下载文件',
      url: f.url,
      size: f.size ? formatSize(f.size) : '',
      format: f.format || f.name?.split('.').pop() || '文件',
    }))
)

function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}
</script>

<template>
  <div v-if="items.length" class="file-cards">
    <div class="file-cards-title">本轮生成的文件</div>
    <button
      v-for="item in items"
      :key="item.url"
      type="button"
      class="file-card"
      @click="downloadGeneratedFile(item.url, item.name).catch(notifyError)"
    >
      <span class="file-ext">{{ item.format }}</span>
      <span class="file-meta">
        <span class="file-name">{{ item.name }}</span>
        <span v-if="item.size" class="file-size">{{ item.size }}</span>
      </span>
      <span class="file-action">下载</span>
    </button>
  </div>
</template>

<style scoped>
.file-cards {
  margin-top: 12px;
}
.file-cards-title {
  font-size: 12px;
  color: var(--text-3);
  margin-bottom: 6px;
}
.file-card {
  display: flex;
  align-items: center;
  width: 100%;
  gap: 12px;
  padding: 10px 12px;
  margin-bottom: 6px;
  border: 1px solid var(--line);
  border-radius: var(--r-card);
  text-align: left;
  cursor: pointer;
  color: inherit;
  background: var(--surface-1);
  transition: background 0.15s ease, border-color 0.15s ease;
}
.file-card:hover {
  background: var(--surface-sunken);
  border-color: var(--line-strong);
}
.file-ext {
  flex: none;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  padding: 3px 7px;
  border-radius: 6px;
  background: var(--surface-active);
  color: var(--text-1);
}
.file-meta {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.file-name {
  font-size: 13px;
  word-break: break-all;
}
.file-size {
  font-size: 11px;
  color: var(--text-3);
}
.file-action {
  flex: none;
  font-size: 12px;
  color: var(--text-2);
}
</style>
