<script setup>
import { computed, ref, watch } from 'vue'
import { notifyError } from '../../api'
import { useConversationStore } from '../../stores/conversation'
import { useInterviewStore } from '../../stores/interview'
import StartInterviewForm from '../interview/StartInterviewForm.vue'
import InterviewView from '../interview/InterviewView.vue'
import WorkContextBar from './WorkContextBar.vue'
import AppIcon from '../shell/AppIcon.vue'

const conv = useConversationStore()
const interview = useInterviewStore()

const formOpen = ref(false)

const inSession = computed(() => conv.activeType === 'interview' && !formOpen.value)
const history = computed(() => (conv.currentId ? interview.sessionsOf(conv.currentId) : []))
const historyLoading = computed(() => Boolean(conv.currentId && interview.loadingSessions[conv.currentId]))

const DIRECTION_LABEL = {
  general: '通用方向',
  python_backend: 'Python 后端',
  agent_ai: 'Agent / AI 应用',
}

function loadHistory() {
  if (conv.currentId) interview.loadSessions(conv.currentId)
}

watch(
  () => conv.currentId,
  () => {
    formOpen.value = false
    loadHistory()
  },
  { immediate: true }
)
watch(
  () => conv.activeType,
  (type) => {
    if (type === 'interview') {
      formOpen.value = false
      loadHistory()
    }
  }
)
watch(
  () => conv.activeNodeId,
  () => {
    formOpen.value = false
  }
)

async function onOpen(item) {
  if (!conv.currentId) return
  formOpen.value = false
  try {
    await interview.openNode(conv.currentId, item)
  } catch (err) {
    notifyError(err)
  }
}

function fmtShort(ts) {
  return (ts || '').replace('T', ' ').slice(5, 16)
}
</script>

<template>
  <div class="work-page">
    <!-- 面试进行中 / 回放 -->
    <div v-if="inSession" class="work-detail">
      <div class="detail-bar">
        <button class="back-link" @click="formOpen = true">← 返回面试准备</button>
        <span class="detail-hint">模拟面试 · 逐轮追问与评价</span>
      </div>
      <InterviewView />
    </div>

    <!-- 发起面试 + 历史场次 -->
    <div v-else class="work-scroll">
      <div class="work-inner">
        <header>
          <span class="page-eyebrow">03 · 模拟面试</span>
          <h2 class="page-title">真实场景模拟，千人千面专业追问</h2>
          <p class="page-sub">
            选择面试方向，面试官会根据你的简历与本会话的 JD 逐轮追问，每轮给出即时评价与改进建议。
          </p>
        </header>

        <WorkContextBar />

        <section class="paper-card">
          <h3 class="card-title">发起一场模拟面试</h3>
          <p class="card-sub">开场只出第 1 题，后续题目按你的回答自适应生成；需要当前会话已有简历与 JD。</p>
          <StartInterviewForm @started="formOpen = false" />
        </section>

        <section>
          <div class="section-title-row">
            <h3 class="section-title">当前会话的面试记录</h3>
            <span class="section-count">{{ history.length }} 场</span>
          </div>
          <div v-if="historyLoading" class="empty-tip">加载中…</div>
          <div v-else-if="history.length" class="history-list">
            <button
              v-for="item in history"
              :key="item.session_id"
              class="history-row"
              @click="onOpen(item)"
            >
              <span class="history-main">
                {{ DIRECTION_LABEL[item.direction] || item.direction || '模拟面试' }} · {{ item.round_count || 0 }} 轮
              </span>
              <span class="history-meta">
                <span
                  class="score-pill"
                  :class="{ 'score-pill--warn': item.status !== 'completed', 'score-pill--muted': item.status === 'completed' && item.total_score == null }"
                >
                  {{
                    item.status === 'completed'
                      ? item.total_score == null
                        ? '已结束'
                        : `${item.total_score} 分`
                      : '进行中'
                  }}
                </span>
                <span>{{ fmtShort(item.updated_at) }}</span>
                <AppIcon name="chevronRight" :size="14" />
              </span>
            </button>
          </div>
          <div v-else class="empty-tip">
            {{ conv.currentId ? '还没有面试记录，准备好后发起第一场模拟面试。' : '先新建或选择一个会话，再发起模拟面试。' }}
          </div>
        </section>
      </div>
    </div>
  </div>
</template>
