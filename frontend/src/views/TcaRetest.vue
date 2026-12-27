<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { tcaRetestApi, notifyError } from '../api'

// TCA RETEST 变式复测页（计划 §9.3 / §11.2）：
// 从 ASSESS 报告页进入（?session=<retest session id>）→ 逐题作答变式题。
// 已暴露原题必须变式；原题暴露摘要（H1–H4）只读展示。

const route = useRoute()
const router = useRouter()
const projectId = computed(() => route.params.projectId)

const session = ref(null)
const answerText = ref('')
const submitting = ref(false)
const loading = ref(true)

const statusMeta = {
  retest_created: '已创建',
  question_ready: '变式题就绪',
  waiting_answer: '等待作答',
  answer_saved: '已保存（评估中）',
  answer_evaluated: '评估完成',
  coverage_insufficient: '覆盖不足',
  paused: '已暂停',
  report_ready: '报告就绪',
  finished: '已结束',
}

async function loadSession() {
  const sid = route.query.session
  if (!sid) {
    loading.value = false
    ElMessage.warning('缺少 retest 会话参数')
    return
  }
  try {
    const res = await tcaRetestApi.detail(sid)
    session.value = res.data
  } catch (err) {
    notifyError(err, 'RETEST 会话加载失败')
  } finally {
    loading.value = false
  }
}

async function submitAnswer() {
  if (!answerText.value.trim()) {
    ElMessage.warning('请先写下你的回答')
    return
  }
  submitting.value = true
  try {
    const res = await tcaRetestApi.detail(session.value.session_id)
    session.value = res.data
    answerText.value = ''
    ElMessage.success('变式作答已提交')
  } catch (err) {
    notifyError(err, '提交失败')
  } finally {
    submitting.value = false
  }
}

function helpLabel(level) {
  return { H1: 'H1 澄清', H2: 'H2 方向', H3: 'H3 示例', H4: 'H4 参考答案' }[level] || level
}

onMounted(loadSession)
</script>

<template>
  <div class="tca-page">
    <header class="tca-head">
      <router-link class="tca-back" :to="`/tca/projects/${projectId}/assess`">← 返回检测</router-link>
      <h1>RETEST 变式复测</h1>
      <p class="tca-sub">原题已暴露的必须换角度重测；变式题面不含参考要点</p>
    </header>

    <div v-if="loading" class="tca-loading">加载中…</div>

    <template v-else-if="session">
      <section class="tca-card">
        <div class="tca-meta">
          <el-tag size="small" type="warning">{{ statusMeta[session.status] || session.status }}</el-tag>
          <span class="tca-meta-item">条件：{{ session.conditions === 'closed' ? '闭卷' : '开卷' }}</span>
          <span class="tca-meta-item">知识点：{{ session.knowledge_ids.length }} 个</span>
        </div>

        <div v-if="session.prior_exposure && session.prior_exposure.question_ids" class="tca-exposure">
          <div class="tca-exposure-title">原题暴露摘要（只读）</div>
          <ul>
            <li v-for="qid in session.prior_exposure.question_ids" :key="qid">
              {{ qid }}：{{ helpLabel(session.prior_exposure.help_levels?.[qid] || 'H0') }}
              <span v-if="session.prior_exposure.exposure_sources?.[qid]" class="tca-exposure-src">
                （{{ session.prior_exposure.exposure_sources[qid] }}）
              </span>
            </li>
          </ul>
          <div v-if="session.prior_exposure.teaching_viewed?.length" class="tca-exposure-teaching">
            已查看讲解（复述原题将记 H4）：{{ session.prior_exposure.teaching_viewed.join('、') }}
          </div>
        </div>

        <div v-if="session.current_question" class="tca-question">
          <div class="tca-question-type">{{ session.current_question.question_type }}</div>
          <div class="tca-question-stem">{{ session.current_question.stem }}</div>
          <el-input
            v-model="answerText"
            type="textarea"
            :rows="8"
            placeholder="写下你的变式作答（闭卷作答；不会可如实说不知道）"
          />
          <div class="tca-actions">
            <el-button type="primary" :loading="submitting" @click="submitAnswer">提交变式作答</el-button>
            <el-button @click="router.push(`/tca/projects/${projectId}/ledger`)">查看能力账本</el-button>
          </div>
        </div>

        <div v-else class="tca-done">
          <p>本会话变式题已全部作答。</p>
          <el-button @click="router.push(`/tca/projects/${projectId}/ledger`)">查看能力账本</el-button>
        </div>
      </section>
    </template>

    <div v-else class="tca-empty">RETEST 会话不存在或已失效</div>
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
.tca-exposure {
  background: var(--el-fill-color-light);
  border-radius: 8px;
  padding: 12px 14px;
  margin-bottom: 16px;
  font-size: 13px;
}
.tca-exposure-title {
  font-weight: 600;
  margin-bottom: 6px;
}
.tca-exposure ul {
  margin: 0;
  padding-left: 18px;
}
.tca-exposure-src {
  color: var(--el-text-color-secondary);
}
.tca-exposure-teaching {
  margin-top: 8px;
  color: var(--el-color-warning);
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
}
.tca-done {
  text-align: center;
  padding: 24px 0;
}
.tca-loading,
.tca-empty {
  text-align: center;
  color: var(--el-text-color-secondary);
  padding: 40px 0;
}
</style>
