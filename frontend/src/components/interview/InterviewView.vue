<script setup>
import { nextTick, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { exportApi, notifyError } from '../../api'
import { downloadMarkdown } from '../../utils/clipboard'
import { useInterviewStore } from '../../stores/interview'
import { useConversationStore } from '../../stores/conversation'
import { useAnalysisStore } from '../../stores/analysis'
import { useUiStore } from '../../stores/ui'

// 主区面试视图：进行中/可续答 + 已完成回放共用一套气泡渲染。
// 进行中场次的状态由 interview.resumeSession 从 interview_messages 重建，
// 刷新或切换会话后点回子节点不会丢进度。
const interview = useInterviewStore()
const conv = useConversationStore()
const analysis = useAnalysisStore()
const ui = useUiStore()
const exportingId = ref('')
const scrollEl = ref(null)

// 评价是流式到达的，用户不滚就只能看到气泡顶部在长高。
// 每帧都会换一个新数组，所以这个 getter 每次变化都会走一遍（代价只是一次 scrollTop）。
watch(
  () => [
    interview.rounds.length,
    interview.rounds[interview.rounds.length - 1]?.evaluation,
    interview.answering,
  ],
  async () => {
    await nextTick()
    const el = scrollEl.value
    if (el) el.scrollTop = el.scrollHeight
  }
)

const LIVE_HINT = {
  evaluating: '面试官正在评估…',
  question: '评价已生成，正在准备下一题…',
  summary: '正在整理面试总结…',
}
function liveHintText() {
  return LIVE_HINT[interview.liveStage] || '面试官正在评估…'
}

const DIRECTION_LABEL = {
  general: '通用方向',
  python_backend: 'Python 后端',
  agent_ai: 'Agent / AI 应用',
}

function directionText(d) {
  return DIRECTION_LABEL[d] || d || '—'
}

async function onSubmit() {
  try {
    await interview.submitAnswer()
  } catch (err) {
    notifyError(err)
  }
}

async function onRestart() {
  try {
    // 重开一轮沿用同一个 JD 来源：优先本会话粘的草稿，其次后端回退到最近一次分析。
    // 不传时后端只能靠"最近一次分析"，草稿会被静默忽略。
    await interview.start(analysis.jdDraftFor(conv.currentId))
    ElMessage.success('新一轮面试已开始')
  } catch (err) {
    notifyError(err)
  }
}

async function onExport(sessionId) {
  if (!sessionId) return
  exportingId.value = sessionId
  try {
    const res = await exportApi.interview(sessionId)
    downloadMarkdown(`面试记录_${sessionId}`, res.data.markdown)
    ElMessage.success('已导出 Markdown')
  } catch (err) {
    notifyError(err)
  } finally {
    exportingId.value = ''
  }
}

function scoreTagType(score) {
  if (score == null) return 'info'
  if (score >= 80) return 'success'
  if (score >= 60) return 'warning'
  return 'danger'
}

// 回放消息 → 气泡类型
function bubbleType(m) {
  if (m.msg_type === 'answer') return 'user'
  if (m.msg_type === 'evaluation') return 'evaluation'
  return 'question'
}

function msgLabel(m) {
  if (m.msg_type === 'question') return '面试官'
  if (m.msg_type === 'evaluation') return '评价'
  return '我'
}
</script>

<template>
  <div class="iview">
    <div ref="scrollEl" class="iview-scroll">
      <!-- 已完成场次：只读回放 -->
      <template v-if="interview.transcript">
        <header class="iview-head">
          <span>
            面试回放 · {{ directionText(interview.transcript.session?.direction) }}
            <el-tag
              v-if="interview.transcript.session"
              size="small"
              :type="scoreTagType(interview.transcript.session.total_score)"
            >{{ interview.transcript.session.total_score == null ? '未评分' : `总分 ${interview.transcript.session.total_score}` }}</el-tag>
          </span>
          <span class="head-actions">
            <el-button
              v-if="interview.transcript.session"
              size="small"
              :loading="exportingId === interview.transcript.session.session_id"
              @click="onExport(interview.transcript.session.session_id)"
            >导出</el-button>
            <el-button size="small" @click="ui.goTab('rag')">返回会话</el-button>
          </span>
        </header>

        <div v-if="interview.transcript.session?.overall_summary" class="summary-card">
          <div class="summary-head">面试总结</div>
          <div>{{ interview.transcript.session.overall_summary }}</div>
        </div>

        <div
          v-for="m in interview.transcript.messages"
          :key="m.message_id"
          class="iv-row"
          :class="`iv-${bubbleType(m)}`"
        >
          <div class="iv-bubble">
            <span class="iv-label">{{ msgLabel(m) }}</span>
            <span v-if="m.msg_type === 'evaluation' && m.score != null" class="iv-score">{{ m.score }} 分</span>
            <div class="iv-text">{{ m.content }}</div>
          </div>
        </div>
        <div v-if="!interview.transcript.messages?.length" class="hint">该场面试没有记录</div>
      </template>

      <!-- 进行中 / 可续答 -->
      <template v-else-if="interview.session">
        <header class="iview-head">
          <span>
            模拟面试 · {{ directionText(interview.direction) }}
            <el-tag size="small" type="warning">进行中</el-tag>
            <span class="round-hint">第 {{ interview.doneRounds.length + 1 }} 轮</span>
          </span>
          <el-button size="small" @click="ui.goTab('rag')">返回会话</el-button>
        </header>

        <!-- 当前题目 -->
        <div class="iv-row iv-question">
          <div class="iv-bubble">
            <span class="iv-label">面试官</span>
            <div class="iv-text">{{ interview.currentQuestion || '（暂无题目）' }}</div>
          </div>
        </div>

        <!-- 逐轮：回答 + 评价（提交后立刻成就地回答气泡，评价流式填进同一条） -->
        <template v-for="(r, i) in interview.answeredRounds" :key="`e${i}`">
          <div class="iv-row iv-user">
            <div class="iv-bubble">
              <span class="iv-label">我 · 第 {{ i + 1 }} 轮</span>
              <div class="iv-text">{{ r.answer }}</div>
            </div>
          </div>
          <div v-if="r.evaluation || r.pending" class="iv-row iv-evaluation">
            <div class="iv-bubble" :class="{ 'iv-live': r.pending }">
              <span class="iv-label">第 {{ i + 1 }} 轮评价</span>
              <span v-if="r.pending && r.score == null" class="iv-live-tag">生成中</span>
              <el-tag v-else size="small" :type="scoreTagType(r.score)">
                {{ r.score == null ? '未评分' : `${r.score} 分` }}
              </el-tag>
              <div class="iv-text">{{ r.evaluation }}<i v-if="r.pending" class="iv-caret" /></div>
            </div>
          </div>
        </template>

        <!-- 回答输入 / 总结 -->
        <div v-if="!interview.summary" class="answer-box">
          <el-input
            v-model="interview.answerText"
            type="textarea"
            :rows="4"
            :disabled="interview.answering"
            placeholder="输入你的回答… 提交后会边生成边展示评价，再给出下一题"
          />
          <div class="answer-actions">
            <el-button
              type="primary"
              size="small"
              :loading="interview.answering"
              :disabled="!interview.answerText.trim() || interview.answering"
              @click="onSubmit"
            >提交回答</el-button>
            <span v-if="interview.answering" class="hint">{{ liveHintText() }}</span>
          </div>
        </div>

        <div v-else class="summary-card">
          <div class="summary-head">
            面试结束 · {{ interview.summary.score == null ? '未评分' : `总分 ${interview.summary.score}` }}
          </div>
          <div>{{ interview.summary.overall_summary || interview.summary.evaluation }}</div>
          <div class="summary-actions">
            <el-button size="small" type="primary" :loading="interview.starting" @click="onRestart">再来一轮</el-button>
            <el-button size="small" @click="ui.goTab('rag')">返回会话</el-button>
          </div>
        </div>
      </template>

      <!-- 数据缺失兜底 -->
      <template v-else>
        <div class="hint" style="padding: 24px">面试数据加载中，请稍候…</div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.iview {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
  max-width: 860px;
  width: 100%;
  margin: 0 auto;
}
.iview-scroll {
  flex: 1;
  overflow-y: auto;
  padding: 16px 8px;
}
.iview-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 14px;
  font-weight: 600;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border-sand);
  margin-bottom: 12px;
}
.head-actions {
  display: flex;
  gap: 8px;
}
.round-hint {
  font-weight: 400;
  font-size: 12px;
  color: var(--text-secondary);
  margin-left: 8px;
}
.iv-row {
  display: flex;
  margin-bottom: 10px;
}
.iv-row.iv-user {
  justify-content: flex-end;
}
.iv-row.iv-question,
.iv-row.iv-evaluation {
  justify-content: flex-start;
}
.iv-bubble {
  max-width: 78%;
  background: var(--bg-card);
  border: 1px solid var(--border-sand);
  border-radius: 10px;
  padding: 9px 12px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-primary);
}
.iv-user .iv-bubble {
  background: var(--bg-muted);
  border-color: var(--border-sand);
}
.iv-evaluation .iv-bubble {
  background: var(--warn-bg);
  border-color: var(--warn-line);
}
.iv-label {
  display: inline-block;
  font-size: 11px;
  color: var(--accent-terracotta);
  font-weight: 700;
  margin-right: 6px;
}
.iv-score {
  font-size: 11px;
  color: var(--warn);
  font-weight: 600;
  margin-right: 6px;
}
/* 流式中的评价：虚线边 + 光标，跟"已落库"的实线气泡区分开 */
.iv-live {
  border-style: dashed;
}
.iv-live-tag {
  font-size: 11px;
  color: var(--text-muted);
  margin-right: 6px;
}
.iv-caret {
  display: inline-block;
  width: 2px;
  height: 1em;
  margin-left: 2px;
  vertical-align: -2px;
  background: currentColor;
  animation: iv-blink 1s steps(2, start) infinite;
}
@keyframes iv-blink {
  to {
    visibility: hidden;
  }
}
@media (prefers-reduced-motion: reduce) {
  .iv-caret {
    animation: none;
  }
}
.iv-text {
  white-space: pre-wrap;
  word-break: break-word;
}
.summary-card {
  background: var(--accent-sage-soft);
  border: 1px solid var(--diff-after-border);
  border-radius: 10px;
  padding: 12px 14px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-primary);
  margin-bottom: 12px;
}
.summary-head {
  font-weight: 600;
  margin-bottom: 4px;
}
.summary-actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
}
.answer-box {
  border-top: 1px solid var(--border-sand);
  padding-top: 12px;
  margin-top: 4px;
}
.answer-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
}
</style>
