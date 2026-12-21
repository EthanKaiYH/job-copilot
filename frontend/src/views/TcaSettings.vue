<script setup>
import { computed, onMounted, ref } from 'vue'
import { tcaObsidianApi } from '../api'

// TCA 设置页（§15 Phase 7：Obsidian 可选集成）
// - 只读展示当前同步配置状态；未配置/云端部署时如实提示用 Markdown 导出下载；
// - 同步入口：粘贴 Markdown + 文件名 → POST /obsidian/sync，结果如实展示（不假装已同步）。
const status = ref(null)
const loading = ref(false)
const error = ref('')

const markdown = ref('')
const filename = ref('')
const syncing = ref(false)
const syncResult = ref(null)

const configured = computed(() => status.value?.status === 'synced')

async function loadStatus() {
  loading.value = true
  error.value = ''
  try {
    const res = await tcaObsidianApi.status()
    status.value = res.data
  } catch (err) {
    error.value = err?.message || '状态加载失败'
  } finally {
    loading.value = false
  }
}

async function doSync() {
  if (!markdown.value.trim() || !filename.value.trim()) {
    error.value = '请填写文件名和 Markdown 内容'
    return
  }
  syncing.value = true
  error.value = ''
  syncResult.value = null
  try {
    // 验收报告 TCA-BUG-09：模板按 syncResult.status 取数，必须存 res.data
    const res = await tcaObsidianApi.sync({
      markdown: markdown.value,
      filename: filename.value,
    })
    syncResult.value = res.data
  } catch (err) {
    error.value = err?.message || '同步失败'
  } finally {
    syncing.value = false
  }
}

onMounted(loadStatus)
</script>

<template>
  <main class="tca-page">
    <header class="tca-head">
      <router-link class="tca-back" to="/tca/projects">← 项目列表</router-link>
      <h1>TCA 设置</h1>
      <p class="tca-sub">Obsidian 同步为可选集成：仅本机部署且显式配置开启时可用；云端部署请用各页面的 Markdown 导出下载</p>
    </header>

    <section class="tca-card">
      <h2>同步配置状态</h2>
      <p v-if="loading">加载中…</p>
      <p v-else-if="error" class="tca-error">{{ error }}</p>
      <template v-else-if="status">
        <p v-if="configured">
          已启用：vault 目录 <code>{{ status.path || '—' }}</code>
        </p>
        <p v-else>
          未启用同步{{ status.error ? `：${status.error}` : '' }}。
          配置后会把笔记写入 vault 的 <code>TCA/</code> 子目录；未配置时不写任何文件。
        </p>
      </template>
    </section>

    <section class="tca-card">
      <h2>同步一篇笔记</h2>
      <label class="tca-label">文件名（写入 vault/TCA/ 下）
        <input v-model="filename" placeholder="my-note.md" />
      </label>
      <label class="tca-label">Markdown 内容
        <textarea v-model="markdown" rows="8" placeholder="# 标题…"></textarea>
      </label>
      <button class="tca-btn" :disabled="syncing" @click="doSync">
        {{ syncing ? '同步中…' : '同步到 Obsidian' }}
      </button>

      <div v-if="syncResult" class="tca-result" :class="syncResult.status">
        <template v-if="syncResult.status === 'synced'">
          已同步：{{ syncResult.path }}
          <span v-if="syncResult.deduplicated">（内容相同，已去重）</span>
        </template>
        <template v-else-if="syncResult.status === 'not_configured'">
          未配置 Obsidian 同步：没有写任何文件。请改用各页面的 Markdown 导出下载。
        </template>
        <template v-else>
          同步失败：{{ syncResult.error || '未知错误' }}
        </template>
      </div>
    </section>
  </main>
</template>

<style scoped>
.tca-page {
  max-width: 720px;
  margin: 0 auto;
  padding: 24px 16px;
}
.tca-head h1 { margin: 8px 0 4px; }
.tca-sub { color: var(--text-soft, #888); margin: 0 0 16px; }
.tca-card {
  border: 1px solid var(--border, #e2e2e2);
  border-radius: 10px;
  padding: 16px;
  margin-bottom: 16px;
}
.tca-card h2 { margin: 0 0 12px; font-size: 16px; }
.tca-label {
  display: block;
  margin-bottom: 12px;
  font-size: 13px;
  color: var(--text-soft, #888);
}
.tca-label input,
.tca-label textarea {
  display: block;
  width: 100%;
  margin-top: 4px;
  padding: 8px;
  border: 1px solid var(--border, #e2e2e2);
  border-radius: 6px;
  font: inherit;
}
.tca-btn {
  padding: 8px 16px;
  border-radius: 6px;
  border: 1px solid var(--accent, #4a7dff);
  background: var(--accent, #4a7dff);
  color: #fff;
  cursor: pointer;
}
.tca-btn:disabled { opacity: 0.6; cursor: default; }
.tca-result {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 6px;
  font-size: 13px;
}
.tca-result.synced { background: #eaf7ee; color: #1c6b3c; }
.tca-result.not_configured { background: #fdf3e0; color: #8a6d1f; }
.tca-result.failed { background: #fdeaea; color: #b3372f; }
.tca-error { color: #b3372f; }
.tca-back { font-size: 13px; }
code {
  background: var(--bg-soft, #f4f4f4);
  padding: 1px 5px;
  border-radius: 4px;
}
</style>
