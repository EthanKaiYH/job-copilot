<script setup>
import { onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { tcaArchiveApi } from '../api'

// TCA 作答/讲解归档页（§15 Phase 6）
// - 待答题池：未作答题目保持 pending_answer，完整 question_id 恢复不歧义；
// - 题面与参考答案分开展示；归档不覆盖既有记录；
// - 用户答案 / AI 答案 / 用户补问按来源角色归档，原始 Markdown 保留；
// - 讲解笔记 teaching-note-v2 查看。
const route = useRoute()
const router = useRouter()

const loading = ref(false)
const error = ref('')
const pool = ref([])
const projectId = ref(route.params.projectId || '')

const question = ref(null) // 当前恢复的题面（不含参考答案正文）
const reference = ref('') // 参考答案单独查看
const archives = ref([])
const noteEventId = ref('')
const noteMarkdown = ref('')
const showNote = ref(false)

const batchText = ref('')
const batchSource = ref('user')
const submitting = ref(false)
const submitResult = ref(null)

const sourceLabels = {
  user: '用户作答',
  ai: 'AI 参考',
  user_followup: '用户补问',
}

async function loadPool() {
  loading.value = true
  error.value = ''
  try {
    const res = await tcaArchiveApi.pending(projectId.value || undefined)
    pool.value = res.data
  } catch (err) {
    error.value = err?.message || '待答题池加载失败'
  } finally {
    loading.value = false
  }
}

async function restoreQuestion(item) {
  error.value = ''
  try {
    const res = await tcaArchiveApi.question(item.question_id)
    question.value = res.data
    reference.value = ''
    archives.value = []
    submitResult.value = null
    batchText.value = ''
    // 参考答案单独端点查看（题面响应不含 rubric 正文）
    if (res.data.rubric) reference.value = JSON.stringify(res.data.rubric, null, 2)
  } catch (err) {
    error.value = err?.message || '题面恢复失败'
  }
}

async function loadArchives() {
  if (!question.value) return
  try {
    const res = await tcaArchiveApi.listAnswers(question.value.question_id)
    archives.value = res.data
  } catch (err) {
    error.value = err?.message || '归档记录加载失败'
  }
}

async function submitBatch() {
  if (!question.value || !batchText.value.trim()) return
  submitting.value = true
  error.value = ''
  submitResult.value = null
  try {
    const res = await tcaArchiveApi.archiveAnswers(question.value.question_id, [
      { source: batchSource.value, content: batchText.value },
    ])
    // 验收报告 TCA-BUG-08：模板按 submitResult.archived.length 取数，
    // 必须存 res.data（整个 axios response 会导致 undefined.length 白屏）。
    submitResult.value = res.data
    batchText.value = ''
    await loadArchives()
  } catch (err) {
    error.value = err?.message || '归档上传失败'
  } finally {
    submitting.value = false
  }
}

async function openNote(eventId) {
  noteEventId.value = eventId
  showNote.value = true
  noteMarkdown.value = ''
  try {
    const res = await tcaArchiveApi.teachingNote(eventId)
    noteMarkdown.value = res.data.markdown || ''
  } catch (err) {
    error.value = err?.message || '讲解笔记加载失败'
  }
}

function closeNote() {
  showNote.value = false
}

onMounted(loadPool)
watch(() => route.params.projectId, (id) => {
  projectId.value = id || ''
  question.value = null
  loadPool()
})
</script>

<template>
  <div class="tca-page">
    <header class="tca-head">
      <router-link class="tca-back" :to="projectId ? `/tca/projects/${projectId}` : '/tca/projects'">
        ← {{ projectId ? '项目列表' : '项目列表' }}
      </router-link>
      <h1>作答归档</h1>
      <p class="tca-sub">
        待答题池按完整 question_id 恢复；用户 / AI / 补问按来源角色归档，原始 Markdown 保留，既有记录不覆盖
      </p>
    </header>

    <p v-if="error" class="tca-error">{{ error }}</p>

    <section v-if="!question" class="tca-panel">
      <h2>待答题池（pending_answer）</h2>
      <p v-if="!pool.length && !loading" class="tca-empty">当前没有未作答的题目</p>
      <ul class="tca-pool">
        <li v-for="item in pool" :key="item.question_id">
          <button class="tca-pool-open" @click="restoreQuestion(item)">
            <span class="tca-qid">{{ item.question_id }}</span>
            <span class="tca-stem">{{ item.stem }}</span>
          </button>
        </li>
      </ul>
    </section>

    <section v-else class="tca-panel">
      <div class="tca-detail-head">
        <button class="tca-back" @click="question = null">← 返回待答题池</button>
        <h2>题目 {{ question.question_id }}</h2>
      </div>

      <article class="tca-stem-box">
        <h3>题面</h3>
        <p class="tca-stem-text">{{ question.stem }}</p>
      </article>

      <article v-if="reference" class="tca-stem-box">
        <h3>参考答案（单独查看）</h3>
        <pre class="tca-rubric">{{ reference }}</pre>
      </article>

      <article class="tca-stem-box">
        <h3>分批上传归档</h3>
        <label class="tca-field">
          来源角色
          <select v-model="batchSource">
            <option value="user">用户作答</option>
            <option value="ai">AI 参考</option>
            <option value="user_followup">用户补问</option>
          </select>
        </label>
        <textarea
          v-model="batchText"
          class="tca-textarea"
          rows="5"
          placeholder="粘贴本批原始 Markdown（保留换行与引用）"
        ></textarea>
        <button class="tca-btn" :disabled="submitting || !batchText.trim()" @click="submitBatch">
          {{ submitting ? '归档中…' : '归档本批' }}
        </button>
        <p v-if="submitResult" class="tca-result">
          已归档 {{ submitResult.archived.length }} 条；
          去重跳过 {{ submitResult.duplicates.length }} 条（既有记录不覆盖）
        </p>
      </article>

      <article class="tca-stem-box">
        <h3>归档记录</h3>
        <p v-if="!archives.length" class="tca-empty">暂无归档记录</p>
        <div v-for="a in archives" :key="a.archive_id" class="tca-archive-item">
          <span class="tca-archive-role">{{ sourceLabels[a.source] || a.source }}</span>
          <pre class="tca-archive-content">{{ a.content }}</pre>
        </div>
      </article>
    </section>

    <div v-if="showNote" class="tca-note-mask" @click.self="closeNote">
      <section class="tca-note-dialog">
        <header class="tca-note-head">
          <h2>讲解笔记（teaching-note-v2）</h2>
          <button class="tca-back" @click="closeNote">关闭</button>
        </header>
        <pre class="tca-note-body">{{ noteMarkdown || '加载中…' }}</pre>
      </section>
    </div>
  </div>
</template>

<style scoped>
.tca-page {
  max-width: 960px;
  margin: 0 auto;
  padding: 24px 16px 64px;
}
.tca-head h1 {
  margin: 8px 0 4px;
  font-size: 24px;
}
.tca-sub {
  color: #9aa4b2;
  font-size: 13px;
  margin-bottom: 16px;
}
.tca-error {
  color: #ff8a80;
  background: rgba(255, 138, 128, 0.08);
  border: 1px solid rgba(255, 138, 128, 0.3);
  border-radius: 8px;
  padding: 10px 12px;
  font-size: 13px;
}
.tca-panel {
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 12px;
  padding: 16px;
  margin-bottom: 16px;
}
.tca-panel h2 {
  margin: 0 0 12px;
  font-size: 17px;
}
.tca-empty {
  color: #9aa4b2;
  font-size: 13px;
}
.tca-pool {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tca-pool-open {
  width: 100%;
  text-align: left;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.1);
  border-radius: 8px;
  padding: 10px 12px;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.tca-pool-open:hover {
  border-color: #4c8dff;
}
.tca-qid {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  color: #4c8dff;
}
.tca-stem {
  font-size: 14px;
}
.tca-detail-head {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}
.tca-detail-head h2 {
  margin: 0;
  font-size: 17px;
}
.tca-stem-box {
  border-top: 1px solid rgba(255, 255, 255, 0.08);
  padding: 12px 0;
}
.tca-stem-box h3 {
  margin: 0 0 8px;
  font-size: 14px;
  color: #c6cfdd;
}
.tca-stem-text {
  margin: 0;
  font-size: 14px;
  line-height: 1.6;
  white-space: pre-wrap;
}
.tca-rubric,
.tca-note-body {
  margin: 0;
  background: rgba(0, 0, 0, 0.25);
  border-radius: 8px;
  padding: 12px;
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-x: auto;
}
.tca-field {
  display: block;
  font-size: 13px;
  color: #9aa4b2;
  margin-bottom: 8px;
}
.tca-field select {
  margin-left: 8px;
  background: rgba(0, 0, 0, 0.3);
  color: inherit;
  border: 1px solid rgba(255, 255, 255, 0.15);
  border-radius: 6px;
  padding: 4px 8px;
}
.tca-textarea {
  width: 100%;
  box-sizing: border-box;
  background: rgba(0, 0, 0, 0.25);
  border: 1px solid rgba(255, 255, 255, 0.15);
  border-radius: 8px;
  padding: 10px;
  font-family: inherit;
  font-size: 13px;
  color: inherit;
  resize: vertical;
}
.tca-btn {
  margin-top: 10px;
  background: #4c8dff;
  color: #0b1220;
  border: none;
  border-radius: 8px;
  padding: 8px 16px;
  font-size: 13px;
  cursor: pointer;
}
.tca-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.tca-result {
  margin: 10px 0 0;
  font-size: 12px;
  color: #9fe8b8;
}
.tca-archive-item {
  border-left: 3px solid #4c8dff;
  padding: 6px 10px;
  margin-bottom: 8px;
  background: rgba(255, 255, 255, 0.03);
  border-radius: 6px;
}
.tca-archive-role {
  font-size: 12px;
  color: #4c8dff;
}
.tca-archive-content {
  margin: 6px 0 0;
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  white-space: pre-wrap;
}
.tca-note-mask {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.55);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  z-index: 40;
}
.tca-note-dialog {
  width: min(760px, 100%);
  max-height: 80vh;
  overflow: auto;
  background: #141b26;
  border: 1px solid rgba(255, 255, 255, 0.12);
  border-radius: 12px;
  padding: 16px;
}
.tca-note-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
}
.tca-note-head h2 {
  margin: 0;
  font-size: 16px;
}
.tca-back {
  color: #4c8dff;
  text-decoration: none;
  font-size: 13px;
}
</style>
