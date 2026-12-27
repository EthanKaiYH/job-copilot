<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { tcaScanApi, tcaTrainApi, notifyError } from '../api'

// TCA TRAIN 训练页（计划 §8.3）：
// 针对性讲解（只讲缺口）→ 查看讲解（记 H4）→ 最小练习 → 变式复测 → 学习计划。
// TRAIN 不自动升级：作答只留诊断，等级一律不动。

const route = useRoute()
const router = useRouter()
const projectId = computed(() => route.params.projectId)

const phase = ref('select') // select | session
const knowledge = ref([])
const selectedIds = ref([])
const creating = ref(false)

const session = ref(null)
const teaching = ref(null)
const exerciseData = ref(null)
const answerText = ref('')
const submitting = ref(false)
const teachingLoading = ref(false)
const plan = ref(null)
const planSteps = ref([])
const plans = ref([])

const statusMeta = {
  train_created: '已创建',
  train_question_ready: '题目就绪',
  train_answer_saved: '已保存',
  train_answer_evaluated: '评估完成',
  retest_created: '复测已创建',
  plan_created: '计划已生成',
  plan_active: '进行中',
  plan_done: '已完成',
}

async function loadKnowledge() {
  try {
    const res = await tcaScanApi.listKnowledge(projectId.value, 'confirmed')
    knowledge.value = res.data.items || []
  } catch (err) {
    notifyError(err, '知识点加载失败（需先扫描并确认知识点）')
  }
}

async function startTraining() {
  if (!selectedIds.value.length) {
    ElMessage.warning('请至少选择一个已确认知识点')
    return
  }
  creating.value = true
  try {
    const res = await tcaTrainApi.create({
      project_id: projectId.value,
      knowledge_ids: selectedIds.value,
      conditions: 'closed',
    })
    session.value = res.data
    phase.value = 'session'
    teaching.value = null
    exerciseData.value = null
  } catch (err) {
    notifyError(err, '训练会话创建失败（知识点未确认或数量超限）')
  } finally {
    creating.value = false
  }
}

async function refreshSession() {
  if (!session.value) return
  try {
    const res = await tcaTrainApi.state(session.value.session_id)
    session.value = res.data
  } catch (err) {
    notifyError(err, '训练会话加载失败')
  }
}

async function requestTeach() {
  teachingLoading.value = true
  try {
    const res = await tcaTrainApi.teach(session.value.session_id)
    teaching.value = res.data
  } catch (err) {
    notifyError(err, '讲解生成失败（LLM 不可用或输出不合规）')
  } finally {
    teachingLoading.value = false
  }
}

async function markTeachingSeen() {
  if (!teaching.value) return
  try {
    await tcaTrainApi.teachSeen(session.value.session_id, teaching.value.event_id)
    teaching.value.seen = true
    ElMessage.success('已记录查看讲解（后续复述原题按 H4 处理）')
    await refreshSession()
  } catch (err) {
    notifyError(err, '查看记录失败')
  }
}

async function createExercise() {
  try {
    const res = await tcaTrainApi.exercise(session.value.session_id)
    exerciseData.value = res.data
  } catch (err) {
    notifyError(err, '练习题生成失败（请先请求讲解）')
  }
}

async function submitAnswer() {
  if (!answerText.value.trim()) {
    ElMessage.warning('请先写下你的练习作答')
    return
  }
  submitting.value = true
  try {
    await tcaTrainApi.answer(session.value.session_id, {
      raw_answer: answerText.value,
      idempotency_key: `train-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`,
    })
    answerText.value = ''
    exerciseData.value = null
    ElMessage.success('练习作答已保存（TRAIN 不评级，诊断留痕）')
    await refreshSession()
  } catch (err) {
    notifyError(err, '提交失败')
  } finally {
    submitting.value = false
  }
}

async function startRetest(knowledgeId) {
  try {
    const res = await tcaTrainApi.retest(session.value.session_id, knowledgeId)
    router.push(`/tca/projects/${projectId.value}/retest?session=${res.data.session_id}`)
  } catch (err) {
    notifyError(err, '变式复测创建失败')
  }
}

async function loadPlans() {
  try {
    const res = await tcaTrainApi.plans()
    plans.value = res.data || []
  } catch (err) {
    notifyError(err, '学习计划加载失败')
  }
}

async function createPlan() {
  if (!selectedIds.value.length && session.value) {
    ElMessage.warning('请先在会话中选题，或直接选择知识点生成计划')
    return
  }
  try {
    const res = await tcaTrainApi.createPlan(
      projectId.value,
      session.value ? session.value.knowledge_ids : selectedIds.value,
    )
    plan.value = res.data
    planSteps.value = res.data.steps || []
    ElMessage.success('学习计划已生成（teach → read → practice → retest）')
    await loadPlans()
  } catch (err) {
    notifyError(err, '学习计划生成失败')
  }
}

async function markStepDone(stepId) {
  if (!plan.value) return
  try {
    const res = await tcaTrainApi.stepDone(plan.value.plan_id, stepId)
    planSteps.value = res.data.steps || []
    await loadPlans()
  } catch (err) {
    notifyError(err, '步骤更新失败')
  }
}

const currentKnowledge = computed(() => {
  if (!session.value || !session.value.current_question) return ''
  return session.value.current_question.knowledge_id
})

onMounted(loadKnowledge)
</script>

<template>
  <div class="tca-page">
    <header class="tca-head">
      <router-link class="tca-back" :to="`/tca/projects/${projectId}/scan`">← 返回扫描</router-link>
      <h1>TRAIN 训练</h1>
      <p class="tca-sub">针对性讲解只讲缺口 → 查看讲解（记 H4）→ 最小练习 → 变式复测；TRAIN 不自动升级</p>
      <router-link class="tca-assess-entry" :to="`/tca/projects/${projectId}/archive`">
        作答归档 →
      </router-link>
    </header>

    <section v-if="phase === 'select'" class="tca-card">
      <div class="tca-select-title">选择要训练的知识点（已确认）</div>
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
        <el-button type="primary" :loading="creating" :disabled="!knowledge.length" @click="startTraining">
          开始训练
        </el-button>
      </div>
    </section>

    <template v-else>
      <section class="tca-card">
        <div class="tca-meta">
          <el-tag size="small">{{ statusMeta[session.status] || session.status }}</el-tag>
          <span class="tca-meta-item">知识点：{{ session.knowledge_ids.length }} 个</span>
          <el-button text size="small" @click="router.push(`/tca/projects/${projectId}/scan`)">← 重选</el-button>
        </div>

        <div v-if="session.current_question" class="tca-question">
          <div class="tca-question-type">练习任务</div>
          <div class="tca-question-stem">{{ session.current_question.stem }}</div>
        </div>

        <!-- 讲解 -->
        <div v-if="teaching" class="tca-teaching">
          <div class="tca-teaching-title">针对性讲解（只讲缺口）</div>
          <div class="tca-teaching-principle">{{ teaching.principle }}</div>
          <div v-if="teaching.code_reading && teaching.code_reading.files" class="tca-teaching-read">
            <div class="tca-teaching-sub">代码阅读</div>
            <ul>
              <li v-for="f in teaching.code_reading.files" :key="f">
                {{ f }}
              </li>
            </ul>
            <div v-if="teaching.code_reading.focus" class="tca-teaching-focus">
              关注点：{{ teaching.code_reading.focus }}
            </div>
          </div>
          <div v-if="teaching.exercise && teaching.exercise.task" class="tca-teaching-ex">
            <div class="tca-teaching-sub">最小练习</div>
            <div>{{ teaching.exercise.task }}</div>
          </div>
          <div v-if="teaching.source_refs && teaching.source_refs.length" class="tca-teaching-refs">
            源码引用：{{ teaching.source_refs.join('、') }}
          </div>
          <div class="tca-actions">
            <el-button
              v-if="!teaching.seen"
              type="primary"
              @click="markTeachingSeen"
            >我已查看讲解</el-button>
            <el-tag v-else type="warning" size="small">讲解已查看（复述原题按 H4 处理）</el-tag>
            <el-button :disabled="!teaching.seen" @click="createExercise">生成练习题</el-button>
          </div>
        </div>

        <div v-else class="tca-actions">
          <el-button :loading="teachingLoading" @click="requestTeach">请求针对性讲解</el-button>
        </div>

        <!-- 练习作答 -->
        <div v-if="exerciseData" class="tca-exercise">
          <div class="tca-exercise-title">练习题：{{ exerciseData.title }}</div>
          <el-input
            v-model="answerText"
            type="textarea"
            :rows="8"
            placeholder="写下你的练习作答（不会可如实说不知道）"
          />
          <div class="tca-actions">
            <el-button type="primary" :loading="submitting" @click="submitAnswer">提交练习作答</el-button>
          </div>
        </div>

        <!-- 变式复测 -->
        <div class="tca-actions tca-retest-row">
          <el-button type="warning" plain @click="startRetest(currentKnowledge)">
            学习结束：变式复测 →
          </el-button>
        </div>
      </section>

      <!-- 学习计划 -->
      <section class="tca-card">
        <div class="tca-select-title">学习计划（teach → read → practice → retest）</div>
        <div v-if="plan" class="tca-plan">
          <div v-for="(step, idx) in planSteps" :key="step.step_id" class="tca-plan-step">
            <el-tag size="small" :type="step.status === 'done' ? 'success' : 'info'">
              {{ step.status === 'done' ? '已完成' : '待完成' }}
            </el-tag>
            <span class="tca-plan-kind">{{ step.kind }}</span>
            <span class="tca-plan-title">{{ step.title }}</span>
            <el-button
              v-if="step.status !== 'done'"
              text
              size="small"
              @click="markStepDone(step.step_id)"
            >完成</el-button>
          </div>
        </div>
        <div v-else class="tca-empty-inline">暂无学习计划</div>
        <div class="tca-actions">
          <el-button @click="createPlan">生成学习计划</el-button>
          <el-button text @click="loadPlans">刷新计划列表</el-button>
        </div>
        <ul v-if="plans.length" class="tca-plan-list">
          <li v-for="p in plans" :key="p.plan_id">
            {{ p.status === 'plan_done' ? '已完成' : '进行中' }}：
            {{ (p.steps || []).length }} 步
          </li>
        </ul>
      </section>
    </template>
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
  margin-bottom: 16px;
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
.tca-teaching {
  background: var(--el-fill-color-light);
  border-radius: 8px;
  padding: 14px;
  margin: 12px 0;
}
.tca-teaching-title {
  font-weight: 600;
  margin-bottom: 8px;
}
.tca-teaching-principle {
  line-height: 1.7;
  margin-bottom: 10px;
}
.tca-teaching-sub {
  font-weight: 600;
  font-size: 13px;
  margin: 8px 0 4px;
}
.tca-teaching ul {
  margin: 0;
  padding-left: 18px;
}
.tca-teaching-focus,
.tca-teaching-refs {
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
.tca-teaching-ex > div:last-child {
  line-height: 1.6;
}
.tca-exercise {
  margin-top: 14px;
}
.tca-exercise-title {
  font-weight: 600;
  margin-bottom: 8px;
}
.tca-actions {
  margin-top: 14px;
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}
.tca-retest-row {
  border-top: 1px dashed var(--el-border-color-light);
  padding-top: 14px;
}
.tca-plan-step {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);
  font-size: 13px;
}
.tca-plan-kind {
  color: var(--el-color-primary);
}
.tca-plan-title {
  flex: 1;
}
.tca-plan-list {
  margin: 10px 0 0;
  padding-left: 18px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
</style>
