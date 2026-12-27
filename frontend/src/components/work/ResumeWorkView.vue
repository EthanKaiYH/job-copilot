<script setup>
import { computed, ref, watch } from 'vue'
import { notifyError } from '../../api'
import { useAnalysisStore } from '../../stores/analysis'
import { useConversationStore } from '../../stores/conversation'
import { useRewriteStore } from '../../stores/rewrite'
import { useResumeGenStore } from '../../stores/resumeGen'
import StartRewriteForm from '../rewrite/StartRewriteForm.vue'
import RewriteResultView from '../rewrite/RewriteResultView.vue'
import StartGenerateForm from '../resume/StartGenerateForm.vue'
import ResumeGenerateView from '../resume/ResumeGenerateView.vue'
import WorkContextBar from './WorkContextBar.vue'
import AppIcon from '../shell/AppIcon.vue'

const analysis = useAnalysisStore()
const rewrite = useRewriteStore()
const resumeGen = useResumeGenStore()
const conv = useConversationStore()

// rewrite：项目经历改写（原「项目优化」）；generate：AI 简历生成（原「生成简历」）
const mode = ref('rewrite')
const formOpen = ref(false)

const inRewriteResult = computed(
  () => conv.activeType === 'rewrite' && Boolean(analysis.rewrite) && !formOpen.value
)
const inGenerateResult = computed(() => conv.activeType === 'resume' && !formOpen.value)
const showDetail = computed(() =>
  mode.value === 'rewrite' ? inRewriteResult.value : inGenerateResult.value
)

const rewriteHistory = computed(() =>
  conv.currentId ? rewrite.listOf(conv.currentId) : []
)
const genHistory = computed(() => (conv.currentId ? resumeGen.listOf(conv.currentId) : []))
const rewriteLoading = computed(() => Boolean(conv.currentId && rewrite.loadingList[conv.currentId]))
const genLoading = computed(() => Boolean(conv.currentId && resumeGen.loadingLists[conv.currentId]))

function loadHistory() {
  const cid = conv.currentId
  if (!cid) return
  analysis.loadList(cid)
  rewrite.loadList(cid)
  resumeGen.loadList(cid)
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
    if (type === 'rewrite') {
      mode.value = 'rewrite'
      formOpen.value = false
      loadHistory()
    } else if (type === 'resume') {
      mode.value = 'generate'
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

function switchMode(next) {
  mode.value = next
  formOpen.value = false
}

async function onOpenRewrite(item) {
  if (!conv.currentId) return
  formOpen.value = false
  try {
    await rewrite.openNode(conv.currentId, item)
  } catch (err) {
    notifyError(err)
  }
}

function onOpenGeneration(item) {
  if (!conv.currentId) return
  formOpen.value = false
  conv.selectNode('resume', conv.currentId, item.generation_id)
}

function fmtShort(ts) {
  return (ts || '').replace('T', ' ').slice(5, 16)
}
</script>

<template>
  <div class="work-page">
    <!-- 结果回看态 -->
    <div v-if="showDetail" class="work-detail">
      <div class="detail-bar">
        <button class="back-link" @click="formOpen = true">
          ← 返回{{ mode === 'rewrite' ? '简历优化' : '简历生成' }}
        </button>
        <span class="detail-hint">{{ mode === 'rewrite' ? '项目经历优化回看' : '简历预览' }}</span>
      </div>
      <RewriteResultView v-if="mode === 'rewrite'" />
      <ResumeGenerateView v-else />
    </div>

    <!-- 表单 + 历史记录 -->
    <div v-else class="work-scroll">
      <div class="work-inner">
        <header>
          <span class="page-eyebrow">02 · 简历优化</span>
          <h2 class="page-title">精准对齐目标岗位，强化高光亮点</h2>
          <p class="page-sub">
            把项目经历改写成 STAR 表达与量化成果，或基于会话内简历与 JD 分析一键生成 A4 单栏可编辑简历。
          </p>
        </header>

        <WorkContextBar />

        <div class="segmented" role="tablist" aria-label="简历优化方式">
          <button
            class="segmented-btn"
            :class="{ 'is-active': mode === 'rewrite' }"
            role="tab"
            :aria-selected="mode === 'rewrite'"
            @click="switchMode('rewrite')"
          >
            项目经历改写
          </button>
          <button
            class="segmented-btn"
            :class="{ 'is-active': mode === 'generate' }"
            role="tab"
            :aria-selected="mode === 'generate'"
            @click="switchMode('generate')"
          >
            AI 简历生成
          </button>
        </div>

        <template v-if="mode === 'rewrite'">
          <section class="paper-card">
            <h3 class="card-title">项目经历改写</h3>
            <p class="card-sub">粘贴需要优化的项目经历描述，将结合会话内简历给出通用版、Python 后端版与 Agent 方向版。</p>
            <StartRewriteForm @started="formOpen = false" />
          </section>

          <section>
            <div class="section-title-row">
              <h3 class="section-title">当前会话的优化记录</h3>
              <span class="section-count">{{ rewriteHistory.length }} 条</span>
            </div>
            <div v-if="rewriteLoading" class="empty-tip">加载中…</div>
            <div v-else-if="rewriteHistory.length" class="history-list">
              <button
                v-for="item in rewriteHistory"
                :key="item.rewrite_id"
                class="history-row"
                @click="onOpenRewrite(item)"
              >
                <span class="history-main">{{ item.original_preview || '（无描述）' }}</span>
                <span class="history-meta">
                  <span>{{ fmtShort(item.created_at) }}</span>
                  <AppIcon name="chevronRight" :size="14" />
                </span>
              </button>
            </div>
            <div v-else class="empty-tip">
              {{ conv.currentId ? '还没有优化记录，粘贴一段项目经历开始改写。' : '先新建或选择一个会话，再开始项目经历改写。' }}
            </div>
          </section>
        </template>

        <template v-else>
          <section class="paper-card">
            <h3 class="card-title">AI 简历生成</h3>
            <StartGenerateForm @started="formOpen = false" />
          </section>

          <section>
            <div class="section-title-row">
              <h3 class="section-title">当前会话的简历版本</h3>
              <span class="section-count">{{ genHistory.length }} 版</span>
            </div>
            <div v-if="genLoading" class="empty-tip">加载中…</div>
            <div v-else-if="genHistory.length" class="history-list">
              <button
                v-for="item in genHistory"
                :key="item.generation_id"
                class="history-row"
                @click="onOpenGeneration(item)"
              >
                <span class="history-main">{{ item.target_role || '简历' }} · 第 {{ item.version }} 版</span>
                <span class="history-meta">
                  <span v-if="item.warnings_count || item.missing_count" class="score-pill score-pill--warn">
                    {{ item.warnings_count + item.missing_count }} 处待核对
                  </span>
                  <span>{{ fmtShort(item.created_at) }}</span>
                  <AppIcon name="chevronRight" :size="14" />
                </span>
              </button>
            </div>
            <div v-else class="empty-tip">
              {{ conv.currentId ? '还没有生成记录，可以先看看模板示例或直接生成一版。' : '先新建或选择一个会话，再生成简历。' }}
            </div>
          </section>
        </template>
      </div>
    </div>
  </div>
</template>
