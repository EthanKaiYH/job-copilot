<script setup>
import { onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { tcaCollabApi } from '../api'
import { notifyError } from '../api/client'

// TCA AI-COLLAB 协作页（Phase 7）：登记任务 → AI 生成 → 人工确认 → 贡献声明导出。
// 任务类型必须与后端 tca_collab.TASK_TYPES 一致（后端会校验）。
const TASK_TYPES = [
  { value: 'requirement_breakdown', label: '需求拆解' },
  { value: 'solution_compare', label: '方案对比' },
  { value: 'code_review', label: '代码评审' },
  { value: 'test_design', label: '测试设计' },
  { value: 'correction_evidence', label: '纠错取证' },
]

const route = useRoute()
const projectId = ref(route.params.projectId || '')
const topic = ref('')
const collabId = ref('')
const topicInput = ref('')
const taskType = ref(TASK_TYPES[0].value)
const taskInput = ref('')
const tasks = ref([])
const statement = ref('')
const busy = ref(false)
const error = ref('')

async function createCollab() {
  error.value = ''
  busy.value = true
  try {
    const res = await tcaCollabApi.create({ project_id: projectId.value, topic: topicInput.value.trim() })
    collabId.value = res.data.collab_id
    await loadTasks()
  } catch (err) {
    notifyError(err, '创建协作会话失败')
  } finally {
    busy.value = false
  }
}

async function addTask() {
  error.value = ''
  if (!collabId.value) return notifyError(null, '请先创建协作会话')
  if (!taskInput.value.trim()) return notifyError(null, '任务输入材料不能为空')
  busy.value = true
  try {
    await tcaCollabApi.addTask(collabId.value, {
      task_type: taskType.value,
      input_markdown: taskInput.value,
    })
    taskInput.value = ''
    await loadTasks()
  } catch (err) {
    notifyError(err, '登记任务失败')
  } finally {
    busy.value = false
  }
}

async function loadTasks() {
  if (!collabId.value) return
  try {
    const res = await tcaCollabApi.listTasks(collabId.value)
    tasks.value = res.data
    const label = TASK_TYPES.find((t) => t.value === taskType.value)?.label || taskType.value
    void label
  } catch (err) {
    notifyError(err, '任务列表加载失败')
  }
}

async function confirmTask(taskId) {
  error.value = ''
  busy.value = true
  try {
    await tcaCollabApi.confirmTask(taskId)
    await loadTasks()
  } catch (err) {
    notifyError(err, '确认任务失败')
  } finally {
    busy.value = false
  }
}

async function finalize() {
  error.value = ''
  if (!collabId.value) return notifyError(null, '请先创建协作会话')
  busy.value = true
  try {
    const res = await tcaCollabApi.finalize(collabId.value)
    statement.value = res.data.contribution_statement
  } catch (err) {
    notifyError(err, '生成贡献声明失败')
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  if (!projectId.value) error.value = '缺少项目参数'
})
</script>

<template>
  <div class="tca-page">
    <header class="tca-head">
      <router-link class="tca-back" :to="`/tca/projects/${encodeURIComponent(projectId)}`">← 项目列表</router-link>
      <h1>AI 协作</h1>
      <p class="tca-sub">登记任务由 AI 生成草稿，人工确认后才计入贡献声明；声明导出为 Markdown</p>
    </header>

    <section class="tca-card">
      <h2>协作会话</h2>
      <div v-if="!collabId" class="tca-form-row">
        <input v-model="topicInput" class="tca-input" placeholder="协作主题（可选）" />
        <button class="tca-btn" :disabled="busy" @click="createCollab">创建会话</button>
      </div>
      <div v-else class="tca-inline">
        会话 <code>{{ collabId }}</code>
        <button class="tca-btn tca-btn-ghost" @click="finalize">生成贡献声明</button>
      </div>
    </section>

    <section v-if="collabId" class="tca-card">
      <h2>登记任务</h2>
      <div class="tca-form-row">
        <select v-model="taskType" class="tca-input">
          <option v-for="t in TASK_TYPES" :key="t.value" :value="t.value">{{ t.label }}</option>
        </select>
      </div>
      <textarea v-model="taskInput" class="tca-textarea" rows="5" placeholder="任务输入材料（Markdown）"></textarea>
      <button class="tca-btn" :disabled="busy" @click="addTask">登记并生成</button>
    </section>

    <section v-if="collabId" class="tca-card">
      <h2>任务清单</h2>
      <div v-if="!tasks.length" class="tca-empty">还没有任务</div>
      <div v-for="t in tasks" :key="t.task_id" class="tca-task">
        <div class="tca-task-head">
          <span class="tca-tag">{{ t.task_type }}</span>
          <span class="tca-status" :class="`tca-status-${t.status}`">{{ t.status }}</span>
          <button
            v-if="t.status !== 'confirmed'"
            class="tca-btn tca-btn-ghost"
            @click="confirmTask(t.task_id)"
          >确认</button>
        </div>
        <pre class="tca-task-input">{{ t.input_markdown }}</pre>
        <pre v-if="t.output_markdown" class="tca-task-output">{{ t.output_markdown }}</pre>
        <div v-if="t.error" class="tca-task-error">{{ t.error }}</div>
      </div>
    </section>

    <section v-if="statement" class="tca-card">
      <h2>贡献声明</h2>
      <pre class="tca-statement">{{ statement }}</pre>
      <a class="tca-btn" :href="`/api/v1/tca/collab/${encodeURIComponent(collabId)}/export`" download>导出 Markdown</a>
    </section>

    <p v-if="error" class="tca-error">{{ error }}</p>
  </div>
</template>

<style scoped>
.tca-page {
  max-width: 960px;
  margin: 0 auto;
  padding: 28px 20px 60px;
}
.tca-head h1 { margin: 0 0 4px; font-size: 22px; }
.tca-sub { margin: 0 0 20px; color: var(--text-muted, #888); font-size: 13px; }
.tca-card {
  background: var(--surface, #fff);
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 10px;
  padding: 18px;
  margin-bottom: 16px;
}
.tca-card h2 { margin: 0 0 12px; font-size: 16px; }
.tca-form-row { display: flex; gap: 10px; margin-bottom: 10px; }
.tca-input {
  flex: 1;
  padding: 8px 10px;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  background: var(--bg, #fff);
  color: inherit;
}
.tca-textarea {
  width: 100%;
  margin-bottom: 10px;
  padding: 8px 10px;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  font: inherit;
  resize: vertical;
}
.tca-btn {
  padding: 8px 14px;
  border: none;
  border-radius: 8px;
  background: var(--primary, #4f46e5);
  color: #fff;
  cursor: pointer;
}
.tca-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.tca-btn-ghost {
  background: transparent;
  color: var(--primary, #4f46e5);
  border: 1px solid var(--primary, #4f46e5);
}
.tca-inline { display: flex; align-items: center; gap: 12px; }
.tca-inline code { background: var(--bg-soft, #f3f4f6); padding: 2px 6px; border-radius: 6px; }
.tca-empty { color: var(--text-muted, #888); font-size: 13px; }
.tca-task { border-top: 1px solid var(--border, #e5e7eb); padding: 12px 0; }
.tca-task:first-of-type { border-top: none; }
.tca-task-head { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
.tca-tag {
  font-size: 12px;
  background: var(--bg-soft, #f3f4f6);
  padding: 2px 8px;
  border-radius: 999px;
}
.tca-status { font-size: 12px; }
.tca-status-pending { color: #b45309; }
.tca-status-generated { color: #1d4ed8; }
.tca-status-confirmed { color: #15803d; }
.tca-task-input, .tca-task-output {
  margin: 0 0 8px;
  padding: 10px;
  background: var(--bg-soft, #f3f4f6);
  border-radius: 8px;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 13px;
}
.tca-task-output { background: #eff6ff; }
.tca-task-error { color: #b91c1c; font-size: 12px; }
.tca-statement {
  margin: 0 0 12px;
  padding: 12px;
  background: var(--bg-soft, #f3f4f6);
  border-radius: 8px;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 13px;
}
.tca-error { color: #b91c1c; font-size: 13px; }
</style>
