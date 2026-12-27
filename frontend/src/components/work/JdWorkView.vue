<script setup>
import { computed, ref, watch } from 'vue'
import { notifyError } from '../../api'
import { useAnalysisStore } from '../../stores/analysis'
import { useConversationStore } from '../../stores/conversation'
import StartAnalysisForm from '../analysis/StartAnalysisForm.vue'
import AnalysisResultView from '../analysis/AnalysisResultView.vue'
import WorkContextBar from './WorkContextBar.vue'
import AppIcon from '../shell/AppIcon.vue'

const analysis = useAnalysisStore()
const conv = useConversationStore()

// formOpen：从结果回看切回“重新分析”表单；打开新记录 / 新分析完成时复位
const formOpen = ref(false)

const showResult = computed(
  () => conv.activeType === 'analysis' && Boolean(analysis.analysis) && !formOpen.value
)
const history = computed(() => (conv.currentId ? analysis.listOf(conv.currentId) : []))
const historyLoading = computed(() => Boolean(conv.currentId && analysis.loadingList[conv.currentId]))

function loadHistory() {
  if (conv.currentId) analysis.loadList(conv.currentId)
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
    if (type === 'analysis') {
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
    await analysis.openNode(conv.currentId, item)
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
    <!-- 结果回看态：沿用既有 AnalysisResultView 的完整能力 -->
    <div v-if="showResult" class="work-detail">
      <div class="detail-bar">
        <button class="back-link" @click="formOpen = true">← 返回 JD 解析</button>
        <span class="detail-hint">正在查看单条分析回看</span>
      </div>
      <AnalysisResultView />
    </div>

    <!-- 发起分析 + 历史记录 -->
    <div v-else class="work-scroll">
      <div class="work-inner">
        <header>
          <span class="page-eyebrow">01 · JD 解析</span>
          <h2 class="page-title">深度拆解岗位核心诉求与门槛</h2>
          <p class="page-sub">
            粘贴职位描述或上传招聘截图，AI 将提取硬性要求、加分项与建议切入点，并结合会话内简历给出匹配评分与优化建议。
          </p>
        </header>

        <WorkContextBar />

        <section class="paper-card">
          <h3 class="card-title">开始 JD 解析</h3>
          <p class="card-sub">支持直接粘贴 JD 文本，或使用「招聘截图分析」识别图片中的岗位信息；需要当前会话已有简历。</p>
          <StartAnalysisForm @started="formOpen = false" />
        </section>

        <section>
          <div class="section-title-row">
            <h3 class="section-title">当前会话的分析记录</h3>
            <span class="section-count">{{ history.length }} 条</span>
          </div>
          <div v-if="historyLoading" class="empty-tip">加载中…</div>
          <div v-else-if="history.length" class="history-list">
            <button v-for="item in history" :key="item.id" class="history-row" @click="onOpen(item)">
              <span class="history-main">{{ item.job_role || '岗位未识别' }}</span>
              <span class="history-meta">
                <span class="score-pill" :class="{ 'score-pill--muted': item.total_score == null }">
                  {{ item.total_score == null ? '未评分' : `${item.total_score} 分` }}
                </span>
                <span>{{ fmtShort(item.created_at) }}</span>
                <AppIcon name="chevronRight" :size="14" />
              </span>
            </button>
          </div>
          <div v-else class="empty-tip">
            {{
              conv.currentId
                ? '还没有分析记录，粘贴 JD 开始第一次分析。'
                : '先在「会话与资料」中新建或选择一个会话，或直接粘贴 JD 开始分析。'
            }}
          </div>
        </section>
      </div>
    </div>
  </div>
</template>
