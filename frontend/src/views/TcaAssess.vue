<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { tcaAssessApi, tcaRetestApi, tcaScanApi, notifyError } from '../api'

// TCA ASSESS 检测页（计划 §8 / §11.2）：
// 从已确认知识点里选 1–10 个 → 创建会话 → 逐题作答（H1–H4 全程留痕）
// → 结束生成报告 → 用户确认后更新个人能力账本。
// 题面响应不含参考要点；「查看参考要点」会记录 H4 并按已暴露从严评级。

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
const lastResult = ref(null)
const report = ref(null)

// 验收报告 TCA-BUG-02：总分 pending（rubric 未核验）时禁止确认账本，
// 避免把用户等级误降；后端 confirm_ledger 同样保持原等级，双保险。
const canConfirmLedger = computed(
  () => report.value?.decision?.total != null && report.value?.status !== 'ledger_updated'
)
const retesting = ref(false)

const helpOptions = [
  { value: 'H2', label: 'H2 方向提示' },
  { value: 'H3', label: 'H3 示例提示' },
]

const statusMeta = {
  session_created: '已创建',
  question_ready: '题目就绪',
  waiting_answer: '等待作答',
  answer_saved: '已保存（评估中）',
  answer_evaluated: '评估完成',
  coverage_sufficient: '覆盖充分',
  paused: '已暂停',
  report_ready: '报告就绪',
  ledger_updated: '账本已更新',
  finished: '已结束',
}

async function loadKnowledge() {
  try {
    const res = await tcaScanApi.listKnowledge(projectId.value, 'confirmed')
    knowledge.value = res.data.items || []
  } catch (err) {
    notifyError(err, '知识点加载失败（需先扫描并确认知识点）')
  }
}

async function startSession() {
  if (!selectedIds.value.length) {
    ElMessage.warning('请至少选择一个已确认知识点')
    return
  }
  if (selectedIds.value.length > 10) {
    ElMessage.warning('单次会话最多 10 个知识点')
    return
  }
  creating.value = true
  try {
    const res = await tcaAssessApi.createSession({
      project_id: projectId.value,
      knowledge_ids: selectedIds.value,
      conditions: 'closed',
    })
    session.value = res.data
    phase.value = 'session'
    answerText.value = ''
    lastResult.value = null
  } catch (err) {
    notifyError(err, '会话创建失败（知识点未确认或数量超限）')
  } finally {
    creating.value = false
  }
}

async function refreshSession() {
  if (!session.value) return
  try {
    const res = await tcaAssessApi.sessionDetail(session.value.session_id)
    session.value = res.data
  } catch (err) {
    notifyError(err, '会话详情加载失败')
  }
}

async function submitAnswer() {
  if (!answerText.value.trim()) {
    ElMessage.warning('请先写下你的回答')
    return
  }
  submitting.value = true
  try {
    const res = await tcaAssessApi.submitAnswer(session.value.session_id, {
      raw_answer: answerText.value,
      idempotency_key: `web-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`,
      exposure_declaration: 'unknown',
    })
    lastResult.value = res.data
    answerText.value = ''
    await refreshSession()
    ElMessage.success('回答已提交并评估')
  } catch (err) {
    notifyError(err, '提交失败（会话已结束或参数非法）')
  } finally {
    submitting.value = false
  }
}

async function retryEvaluation(attemptId) {
  try {
    await tcaAssessApi.retryEvaluation(session.value.session_id, attemptId)
    await refreshSession()
    ElMessage.success('评估已重试')
  } catch (err) {
    notifyError(err, '重试失败')
  }
}

async function requestHint(level) {
  try {
    const res = await tcaAssessApi.requestHint(session.value.session_id, level)
    lastResult.value = res.data
    ElMessage.info(`已记录 ${level} 提示（评级将按 H2+ 从严）`)
  } catch (err) {
    notifyError(err, '提示请求失败')
  }
}

async function clarify() {
  try {
    const res = await tcaAssessApi.clarify(session.value.session_id)
    lastResult.value = res.data
    ElMessage.info('已记录 H1 澄清')
  } catch (err) {
    notifyError(err, '澄清失败')
  }
}

async function viewReference() {
  try {
    await ElMessageBox.confirm(
      '查看参考要点会记录 H4，本次作答将按「答案已暴露」从严评级（最高 L2）。确认查看？',
      '查看参考要点',
      { type: 'warning', confirmButtonText: '查看', cancelButtonText: '取消' },
    )
    const res = await tcaAssessApi.viewReference(session.value.session_id)
    lastResult.value = res.data
    ElMessage.warning('已记录 H4：参考要点仅在查看时返回')
  } catch (err) {
    if (err !== 'cancel') notifyError(err, '查看失败')
  }
}

async function togglePause() {
  try {
    if (session.value.status === 'paused') {
      await tcaAssessApi.resume(session.value.session_id)
    } else {
      await tcaAssessApi.pause(session.value.session_id)
    }
    await refreshSession()
  } catch (err) {
    notifyError(err, '暂停/恢复失败')
  }
}

async function finishSession() {
  try {
    const res = await tcaAssessApi.finish(session.value.session_id)
    report.value = res.data
    phase.value = 'report'
  } catch (err) {
    notifyError(err, '结束失败（覆盖不足或状态非法）')
  }
}

async function confirmLedger() {
  try {
    const res = await tcaAssessApi.confirmLedger(session.value.session_id)
    report.value = res.data
    ElMessage.success('个人能力账本已更新（历史只追加）')
  } catch (err) {
    notifyError(err, '账本确认失败')
  }
}

async function startRetest() {
  if (!report.value) return
  retesting.value = true
  try {
    const res = await tcaRetestApi.create({
      session_id: report.value.session_id,
      knowledge_ids: report.value.knowledge_ids,
    })
    const newId = res.data.session_id
    router.push(`/tca/projects/${projectId.value}/retest?session=${newId}`)
  } catch (err) {
    notifyError(err, 'RETEST 会话创建失败')
  } finally {
    retesting.value = false
  }
}

function backToSelect() {
  phase.value = 'select'
  session.value = null
  report.value = null
}

onMounted(loadKnowledge)
</script>

<template>
  <div class="tca-assess">
    <!-- 阶段一：选择已确认知识点 -->
    <el-card v-if="phase === 'select'" shadow="never">
      <template #header>
        <div class="card-header">
          <span>ASSESS 能力检测（§8）</span>
          <el-button size="small" @click="router.push(`/tca/projects/${projectId}/scan`)">
            返回扫描页
          </el-button>
        </div>
      </template>

      <el-alert
        type="info"
        :closable="false"
        show-icon
        title="闭卷检测：先落库你的原始回答，再由服务器计算五维评分与等级；H1–H4 全程留痕。"
      />

      <el-table
        :data="knowledge"
        v-loading="!knowledge.length"
        max-height="420"
        @selection-change="selectedIds = $event.map((k) => k.knowledge_id)"
        style="margin-top: 12px"
      >
        <el-table-column type="selection" width="44" />
        <el-table-column prop="title" label="知识点" min-width="220" />
        <el-table-column prop="domain" label="域" width="110" />
        <el-table-column prop="importance" label="重要度" width="80" />
        <el-table-column prop="personal_level" label="当前等级" width="100" />
      </el-table>

      <div class="start-bar">
        <el-button
          type="primary"
          :loading="creating"
          :disabled="!selectedIds.length"
          @click="startSession"
        >
          开始检测（已选 {{ selectedIds.length }}）
        </el-button>
      </div>
    </el-card>

    <!-- 阶段二：作答 -->
    <el-card v-else-if="phase === 'session'" shadow="never">
      <template #header>
        <div class="card-header">
          <span>会话 {{ session?.session_id }}</span>
          <span class="status-chip">{{ statusMeta[session?.status] || session?.status }}</span>
          <el-button size="small" @click="togglePause">
            {{ session?.status === 'paused' ? '继续' : '暂停' }}
          </el-button>
          <el-button
            size="small"
            type="success"
            :disabled="!['answer_evaluated', 'coverage_sufficient'].includes(session?.status)"
            @click="finishSession"
          >
            结束并生成报告
          </el-button>
        </div>
      </template>

      <el-descriptions v-if="session?.current_question" :column="2" border size="small">
        <el-descriptions-item label="题型">{{ session.current_question.question_type }}</el-descriptions-item>
        <el-descriptions-item label="考察深度">{{ session.current_question.coverage }}</el-descriptions-item>
        <el-descriptions-item label="题面" :span="2">
          {{ session.current_question.stem }}
        </el-descriptions-item>
      </el-descriptions>

      <el-input
        v-model="answerText"
        type="textarea"
        :rows="7"
        placeholder="写下你的原始回答（会原样保存，禁止只写 AI 总结）"
        style="margin-top: 12px"
      />

      <div class="action-bar">
        <el-button type="primary" :loading="submitting" @click="submitAnswer">提交回答</el-button>
        <el-button @click="clarify">澄清（H1）</el-button>
        <el-button @click="requestHint('H2')">方向提示（H2）</el-button>
        <el-button @click="requestHint('H3')">示例提示（H3）</el-button>
        <el-button type="danger" plain @click="viewReference">查看参考要点（H4）</el-button>
      </div>

      <el-card
        v-if="lastResult?.help_event || lastResult?.rubric || lastResult?.evaluation"
        shadow="never"
        style="margin-top: 12px"
      >
        <p v-if="lastResult?.help_event">
          已记录 {{ lastResult.help_event.help_level }}：{{ lastResult.help_event.content }}
        </p>
        <div v-if="lastResult?.rubric">
          <p class="dim-title">参考要点（查看即记录 H4）：</p>
          <ul>
            <li v-for="p in lastResult.rubric.acceptable_points" :key="p">{{ p }}</li>
          </ul>
        </div>
        <div v-if="lastResult?.evaluation">
          <p class="dim-title">本次评估：</p>
          <p v-for="c in lastResult.evaluation.claims" :key="c.claim" class="claim">
            [{{ c.support }}] {{ c.claim }}
          </p>
          <p v-for="cp in lastResult.evaluation.correct_points" :key="cp" class="good">✓ {{ cp }}</p>
          <p v-for="g in lastResult.evaluation.gaps" :key="g" class="gap">✗ {{ g }}</p>
        </div>
        <el-button
          v-if="lastResult?.attempt?.status === 'answer_saved'"
          size="small"
          @click="retryEvaluation(lastResult.attempt.attempt_id)"
        >
          评估失败，重试
        </el-button>
      </el-card>

      <el-divider />
      <p class="dim-title">作答记录（{{ session?.attempts?.length || 0 }} 次）</p>
      <el-table :data="session?.attempts || []" size="small">
        <el-table-column prop="attempt_id" label="Attempt" width="150" />
        <el-table-column prop="help_level" label="帮助级别" width="100" />
        <el-table-column prop="answer_exposure" label="答案暴露" width="100" />
        <el-table-column prop="answered_at" label="时间" />
      </el-table>
    </el-card>

    <!-- 阶段三：报告 -->
    <el-card v-else-if="phase === 'report' && report" shadow="never">
      <template #header>
        <div class="card-header">
          <span>TCA 评估报告（§4.12）</span>
          <el-button size="small" @click="backToSelect">再测一次</el-button>
        </div>
      </template>

      <el-descriptions :column="2" border>
        <el-descriptions-item label="会话">{{ report.session_id }}</el-descriptions-item>
        <el-descriptions-item label="条件">{{ report.conditions === 'open' ? '开卷' : '闭卷' }}</el-descriptions-item>
        <el-descriptions-item label="答案暴露">{{ report.answer_exposure }}</el-descriptions-item>
        <el-descriptions-item label="总分">
          {{ report.decision.total ?? 'pending' }}/20
        </el-descriptions-item>
      </el-descriptions>

      <p class="dim-title">五维评分</p>
      <el-table :data="report.dimension_scores" size="small">
        <el-table-column prop="key" label="维度" />
        <el-table-column prop="value" label="分数" />
        <el-table-column prop="reason" label="理由" />
      </el-table>

      <p class="dim-title">等级决策</p>
      <pre class="decision">{{ JSON.stringify(report.decision, null, 2) }}</pre>

      <p class="dim-title">账本变更建议（待确认）</p>
      <pre class="decision">{{ JSON.stringify(report.ledger_proposal, null, 2) }}</pre>

      <div class="start-bar">
        <el-button
          type="primary"
          :disabled="!canConfirmLedger"
          @click="confirmLedger"
        >
          {{ report.status === 'ledger_updated' ? '账本已更新' : '确认并更新账本' }}
        </el-button>
        <p v-if="report && report.decision?.total == null" class="tca-hint">
          待参考要点核验，不更新等级
        </p>
        <el-button
          :disabled="retesting"
          @click="startRetest"
        >
          {{ retesting ? '创建 RETEST…' : '开始 RETEST（变式复测）' }}
        </el-button>
      </div>

      <el-divider />
      <pre class="report-md">{{ report.report_markdown }}</pre>
    </el-card>
  </div>
</template>

<style scoped>
.tca-assess {
  padding: 4px 2px;
}
.card-header {
  display: flex;
  align-items: center;
  gap: 10px;
}
.status-chip {
  padding: 2px 8px;
  border-radius: 10px;
  background: var(--el-fill-color-light);
  font-size: 12px;
}
.start-bar,
.action-bar {
  margin-top: 12px;
  display: flex;
  gap: 8px;
}
.dim-title {
  margin: 14px 0 6px;
  font-weight: 600;
}
.claim {
  margin: 2px 0;
}
.good {
  color: var(--el-color-success);
}
.gap {
  color: var(--el-color-danger);
}
.decision,
.report-md {
  background: var(--el-fill-color-light);
  padding: 10px;
  border-radius: 6px;
  white-space: pre-wrap;
  font-size: 12px;
}
</style>
