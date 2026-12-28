<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { tcaInterviewApi, tcaScanApi, notifyError } from '../api'

// TCA INTERVIEW 压力面页（计划 §8.4）：
// 无提示连续深挖（一轮一题）→ 不知道如实记缺口 → 四维报告。
// 报告不直接改个人五维等级：只出报告与训练待办。

const route = useRoute()
const router = useRouter()
const projectId = computed(() => route.params.projectId)

const phase = ref('select') // select | session | report
const knowledge = ref([])
const selectedIds = ref([])
const creating = ref(false)

const session = ref(null)
const answerText = ref('')
const submitting = ref(false)
const report = ref(null)
const finishing = ref(false)

const statusMeta = {
  interview_created: '已创建',
  interview_question_ready: '题目就绪',
  interview_answer_saved: '已保存',
  interview_report_ready: '报告就绪',
}

const dimensionNames = {
  technical_correctness: '技术正确性',
  project_relevance: '项目结合度',
  expression_clarity: '表达清晰度',
  evidence_credibility: '证据可信度',
}

async function loadKnowledge() {
  try {
    const res = await tcaScanApi.listKnowledge(projectId.value, 'confirmed')
    knowledge.value = res.data.items || []
  } catch (err) {
    notifyError(err, '知识点加载失败（需先扫描并确认知识点）')
  }
}

async function startInterview() {
  if (!selectedIds.value.length) {
    ElMessage.warning('请至少选择一个已确认知识点')
    return
  }
  creating.value = true
  try {
    const res = await tcaInterviewApi.create({
      project_id: projectId.value,
      knowledge_ids: selectedIds.value,
      conditions: 'closed',
    })
    session.value = res.data
    phase.value = 'session'
    answerText.value = ''
    report.value = null
  } catch (err) {
    notifyError(err, '压力面创建失败')
  } finally {
    creating.value = false
  }
}

async function refreshSession() {
  if (!session.value) return
  try {
    const res = await tcaInterviewApi.state(session.value.session_id)
    session.value = res.data
  } catch (err) {
    notifyError(err, '会话加载失败')
  }
}

async function submitAnswer() {
  submitting.value = true
  try {
    const res = await tcaInterviewApi.answer(session.value.session_id, {
      raw_answer: answerText.value,
      idempotency_key: `iv-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`,
    })
    answerText.value = ''
    if (res.data.next) {
      ElMessage.success('已记录作答，下一题已就绪')
    } else {
      ElMessage.success('全部题目已作答，可以生成四维报告')
    }
    await refreshSession()
  } catch (err) {
    notifyError(err, '提交失败')
  } finally {
    submitting.value = false
  }
}

async function finish() {
  finishing.value = true
  try {
    const res = await tcaInterviewApi.finish(session.value.session_id)
    report.value = res.data
    phase.value = 'report'
  } catch (err) {
    notifyError(err, '四维报告生成失败（LLM 不可用）')
  } finally {
    finishing.value = false
  }
}

const answeredCount = computed(
  () => (session.value?.attempts || []).length,
)

onMounted(loadKnowledge)
</script>

<template>
  <div class="tca-page">
    <header class="tca-head">
      <router-link class="tca-back" :to="`/tca/projects/${projectId}/scan`">← 返回扫描</router-link>
      <h1>INTERVIEW 压力面</h1>
      <p class="tca-sub">无提示连续深挖；说「不知道」会如实记缺口；报告不直接改五维等级</p>
    </header>

    <section v-if="phase === 'select'" class="tca-card">
      <div class="tca-select-title">选择压力面知识点（已确认）</div>
      <el-checkbox-group v-model="selectedIds" class="tca-kp-list">
        <el-checkbox
          v-for="kp in knowledge"
          :key="kp.knowledge_id"
          :value="kp.knowledge_id"
          class="tca-kp-item"
        >
          {{ kp.title }}（L{{ kp.personal_level.slice(1) }}）
        </el-checkbox>
      </el-checkbox-group>
      <div v-if="!knowledge.length" class="tca-empty-inline">
        没有已确认知识点：请先在扫描页确认知识点
      </div>
      <div class="tca-actions">
        <el-button type="primary" :loading="creating" :disabled="!knowledge.length" @click="startInterview">
          开始压力面
        </el-button>
      </div>
    </section>

    <section v-else-if="phase === 'session' && session" class="tca-card">
      <div class="tca-meta">
        <el-tag size="small">{{ statusMeta[session.status] || session.status }}</el-tag>
        <span class="tca-meta-item">知识点：{{ session.knowledge_ids.length }} 个</span>
        <span class="tca-meta-item">已作答：{{ answeredCount }}</span>
        <el-button text size="small" @click="router.push(`/tca/projects/${projectId}/scan`)">← 重选</el-button>
      </div>

      <div v-if="session.current_question" class="tca-question">
        <div class="tca-question-type">{{ session.current_question.question_type }}</div>
        <div class="tca-question-stem">{{ session.current_question.stem }}</div>
        <el-input
          v-model="answerText"
          type="textarea"
          :rows="8"
          placeholder="写下你的作答（不会就直说「不知道」，系统会如实记缺口）"
        />
        <div class="tca-actions">
          <el-button type="primary" :loading="submitting" @click="submitAnswer">提交作答</el-button>
        </div>
      </div>

      <div v-else class="tca-done">
        <p>全部题目已作答。</p>
        <el-button type="primary" :loading="finishing" @click="finish">生成四维报告</el-button>
      </div>
    </section>

    <section v-else-if="phase === 'report' && report" class="tca-card">
      <div class="tca-report-title">四维面试报告（§8.4）</div>
      <div class="tca-report-note">
        报告独立存储，不直接修改个人五维等级；训练待办见下。
      </div>
      <div class="tca-dims">
        <div v-for="(score, key) in report.dimension_scores" :key="key" class="tca-dim">
          <span class="tca-dim-name">{{ dimensionNames[key] || key }}</span>
          <el-rate :model-value="score === null ? 0 : score" disabled size="small" />
          <span v-if="score === null" class="tca-dim-null">未测</span>
        </div>
      </div>
      <div v-if="report.notes" class="tca-report-notes">{{ report.notes }}</div>
      <div v-if="report.todos && report.todos.length" class="tca-report-todos">
        <div class="tca-teaching-sub">训练待办</div>
        <ul>
          <li v-for="todo in report.todos" :key="todo.title">
            {{ todo.title }}
          </li>
        </ul>
      </div>
      <div class="tca-actions">
        <el-button @click="router.push(`/tca/projects/${projectId}/train`)">去 TRAIN 补短板</el-button>
        <el-button @click="router.push(`/tca/projects/${projectId}/ledger`)">查看能力账本</el-button>
        <el-button text @click="phase = 'select'; session = null; report = null">再测一轮</el-button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.tca-page {
  max-width: 860px;
  margin: 0 auto;
  padding: 24px 16px 64px;
}
.tca-head h1 {
  margin: 8px 0 4px;
  font-size: 22px;
}
.tca-sub {
  color: var(--el-text-color-secondary);
  font-size: 13px;
  margin: 0 0 20px;
}
.tca-back {
  font-size: 13px;
  color: var(--el-color-primary);
  text-decoration: none;
}
.tca-card {
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-light);
  border-radius: 10px;
  padding: 20px;
}
.tca-select-title {
  font-weight: 600;
  margin-bottom: 12px;
}
.tca-kp-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 14px;
}
.tca-kp-item {
  margin-right: 0;
}
.tca-empty-inline {
  color: var(--el-text-color-secondary);
  font-size: 13px;
  padding: 8px 0;
}
.tca-meta {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 14px;
}
.tca-meta-item {
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
.tca-question-type {
  font-size: 12px;
  color: var(--el-color-primary);
  margin-bottom: 6px;
}
.tca-question-stem {
  white-space: pre-wrap;
  line-height: 1.7;
  margin-bottom: 12px;
}
.tca-actions {
  margin-top: 14px;
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}
.tca-done {
  text-align: center;
  padding: 24px 0;
}
.tca-report-title {
  font-weight: 600;
  font-size: 16px;
  margin-bottom: 8px;
}
.tca-report-note {
  font-size: 13px;
  color: var(--el-color-warning);
  margin-bottom: 14px;
}
.tca-dims {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 14px;
}
.tca-dim {
  display: flex;
  align-items: center;
  gap: 10px;
}
.tca-dim-name {
  width: 96px;
  font-size: 13px;
}
.tca-dim-null {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.tca-report-notes {
  white-space: pre-wrap;
  line-height: 1.7;
  background: var(--el-fill-color-light);
  border-radius: 8px;
  padding: 12px;
  font-size: 13px;
}
.tca-report-todos ul {
  margin: 6px 0 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.8;
}
.tca-teaching-sub {
  font-weight: 600;
  font-size: 13px;
}
</style>
