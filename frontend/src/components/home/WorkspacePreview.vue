<script setup>
import { computed, reactive, watch } from 'vue'
import { notifyError } from '../../api'
import { useConversationStore } from '../../stores/conversation'
import { useInterviewStore } from '../../stores/interview'
import { useAnalysisStore } from '../../stores/analysis'
import { useRewriteStore } from '../../stores/rewrite'
import { useResumeGenStore } from '../../stores/resumeGen'
import { useUiStore } from '../../stores/ui'
import AppIcon from '../shell/AppIcon.vue'

const conv = useConversationStore()
const interview = useInterviewStore()
const analysis = useAnalysisStore()
const rewrite = useRewriteStore()
const resumeGen = useResumeGenStore()
const ui = useUiStore()

const DIRECTION_LABEL = {
  general: '通用方向',
  python_backend: 'Python 后端',
  agent_ai: 'Agent / AI 应用',
}

const GROUPS = [
  { key: 'iv', icon: 'target', label: '面试' },
  { key: 'an', icon: 'chart', label: 'JD 分析' },
  { key: 'rw', icon: 'pen', label: '项目优化' },
  { key: 'rg', icon: 'file', label: '简历' },
]

// 读取后端预置演示会话：同时兼容访客（readonly=true）与管理员（owner_key='demo'）
const demoConversations = computed(() =>
  (conv.conversations || []).filter((c) => c.owner_key === 'demo' || c.readonly)
)

const expandedMap = reactive({})

function groupCount(c, key) {
  if (key === 'iv') return c.interview_count || 0
  if (key === 'an') return c.analysis_count || 0
  if (key === 'rw') return c.rewrite_count || 0
  return c.resume_count || 0
}

function totalCount(c) {
  return GROUPS.reduce((sum, g) => sum + groupCount(c, g.key), 0)
}

function visibleGroups(c) {
  return GROUPS.filter((g) => groupCount(c, g.key) > 0)
}

function loadChildren(c) {
  const cid = c.conversation_id
  if (groupCount(c, 'iv')) interview.loadSessions(cid)
  if (groupCount(c, 'an')) analysis.loadList(cid)
  if (groupCount(c, 'rw')) rewrite.loadList(cid)
  if (groupCount(c, 'rg')) resumeGen.loadList(cid)
}

function isExpanded(c) {
  return Boolean(expandedMap[c.conversation_id])
}

function toggleExpand(c) {
  const cid = c.conversation_id
  const next = !expandedMap[cid]
  expandedMap[cid] = next
  if (next) loadChildren(c)
}

// 列表到位后默认展开前 2 条带子记录的演示会话，并懒加载对应的真实子记录
watch(
  demoConversations,
  (list) => {
    list.forEach((c, idx) => {
      const cid = c.conversation_id
      if (expandedMap[cid] === undefined) {
        expandedMap[cid] = totalCount(c) > 0 && idx < 2
      }
      if (expandedMap[cid]) loadChildren(c)
    })
  },
  { immediate: true }
)

function fmtShort(ts) {
  return (ts || '').replace('T', ' ').slice(5, 16)
}

async function openConversation(c) {
  try {
    await conv.select(c.conversation_id)
    ui.goTab('rag')
  } catch (err) {
    notifyError(err)
  }
}

async function openInterview(c, node) {
  try {
    await interview.openNode(c.conversation_id, node)
    ui.setTab('interview')
  } catch (err) {
    notifyError(err)
  }
}

async function openAnalysis(c, node) {
  try {
    await analysis.openNode(c.conversation_id, node)
    ui.setTab('jd')
  } catch (err) {
    notifyError(err)
  }
}

async function openRewrite(c, node) {
  try {
    await rewrite.openNode(c.conversation_id, node)
    ui.setTab('resume')
  } catch (err) {
    notifyError(err)
  }
}

function openResume(c, node) {
  conv.selectNode('resume', c.conversation_id, node.generation_id)
  ui.setTab('resume')
}
</script>

<template>
  <section v-if="demoConversations.length" class="demo-section" aria-label="演示对话">
    <div class="demo-section-head">
      <div class="demo-section-title-row">
        <span class="demo-section-title">演示对话</span>
        <span class="demo-section-sub">打开真实预置会话，直接查看完整对话、JD 分析报告与模拟面试回放</span>
      </div>
      <span class="demo-readonly-tip">只读示例 · 随时可新建自己的对话</span>
    </div>

    <div class="demo-card">
      <div v-for="c in demoConversations" :key="c.conversation_id" class="demo-thread">
        <div class="demo-thread-row" @click="openConversation(c)">
          <button
            v-if="totalCount(c)"
            type="button"
            class="demo-caret"
            :class="{ open: isExpanded(c) }"
            :title="isExpanded(c) ? '收起记录' : '展开记录'"
            :aria-expanded="isExpanded(c)"
            @click.stop="toggleExpand(c)"
          >
            <AppIcon name="chevronRight" :size="13" />
          </button>
          <span v-else class="demo-caret is-blank"></span>

          <span class="demo-thread-icon">
            <AppIcon name="sparkle" :size="15" />
          </span>

          <span class="demo-thread-main">
            <span class="demo-thread-title-line">
              <span class="demo-thread-title">{{ c.title }}</span>
              <span class="demo-badge">演示</span>
              <span v-if="totalCount(c) && !isExpanded(c)" class="demo-count-badge">{{ totalCount(c) }}</span>
            </span>
          </span>

          <span class="demo-open-btn">
            <span>查看对话</span>
            <AppIcon name="arrowRight" :size="13" />
          </span>
        </div>

        <!-- 展开子节点树：与左侧会话树保持一致的分组结构，支持一键直达各项真实产出 -->
        <div v-if="isExpanded(c) && visibleGroups(c).length" class="demo-tree">
          <div v-for="g in visibleGroups(c)" :key="g.key" class="demo-group">
            <div class="demo-group-head">
              <AppIcon :name="g.icon" :size="13" />
              <span>{{ g.label }}</span>
              <span class="demo-group-count">{{ groupCount(c, g.key) }}</span>
            </div>

            <!-- 面试 -->
            <template v-if="g.key === 'iv'">
              <div v-if="interview.loadingSessions[c.conversation_id]" class="demo-skel-row" aria-hidden="true"></div>
              <div v-else class="demo-items">
                <button
                  v-for="s in interview.sessionsOf(c.conversation_id)"
                  :key="s.session_id"
                  type="button"
                  class="demo-item"
                  @click="openInterview(c, s)"
                >
                  <span class="demo-item-title">
                    {{ DIRECTION_LABEL[s.direction] || s.direction }} · {{ s.round_count }} 轮
                  </span>
                  <span class="demo-item-meta">
                    <span v-if="s.status === 'completed'" class="demo-score">
                      {{ s.total_score == null ? '已结束' : `${s.total_score} 分` }}
                    </span>
                    <span v-else class="demo-live">进行中</span>
                    <span class="demo-time">{{ fmtShort(s.updated_at) }}</span>
                    <AppIcon name="arrowRight" :size="12" class="demo-item-arrow" />
                  </span>
                </button>
              </div>
            </template>

            <!-- JD 分析 -->
            <template v-else-if="g.key === 'an'">
              <div v-if="analysis.loadingList[c.conversation_id]" class="demo-skel-row" aria-hidden="true"></div>
              <div v-else class="demo-items">
                <button
                  v-for="a in analysis.listOf(c.conversation_id)"
                  :key="a.id"
                  type="button"
                  class="demo-item"
                  @click="openAnalysis(c, a)"
                >
                  <span class="demo-item-title">{{ a.job_role || '岗位未识别' }}</span>
                  <span class="demo-item-meta">
                    <span class="demo-score">{{ a.total_score == null ? '未评分' : `${a.total_score} 分` }}</span>
                    <span class="demo-time">{{ fmtShort(a.created_at) }}</span>
                    <AppIcon name="arrowRight" :size="12" class="demo-item-arrow" />
                  </span>
                </button>
              </div>
            </template>

            <!-- 项目优化 -->
            <template v-else-if="g.key === 'rw'">
              <div v-if="rewrite.loadingList[c.conversation_id]" class="demo-skel-row" aria-hidden="true"></div>
              <div v-else class="demo-items">
                <button
                  v-for="r in rewrite.listOf(c.conversation_id)"
                  :key="r.rewrite_id"
                  type="button"
                  class="demo-item"
                  @click="openRewrite(c, r)"
                >
                  <span class="demo-item-title">{{ r.original_preview || '项目优化记录' }}</span>
                  <span class="demo-item-meta">
                    <span class="demo-time">{{ fmtShort(r.created_at) }}</span>
                    <AppIcon name="arrowRight" :size="12" class="demo-item-arrow" />
                  </span>
                </button>
              </div>
            </template>

            <!-- 简历 -->
            <template v-else>
              <div v-if="resumeGen.loadingLists[c.conversation_id]" class="demo-skel-row" aria-hidden="true"></div>
              <div v-else class="demo-items">
                <button
                  v-for="r in resumeGen.listOf(c.conversation_id)"
                  :key="r.generation_id"
                  type="button"
                  class="demo-item"
                  @click="openResume(c, r)"
                >
                  <span class="demo-item-title">{{ r.target_role || '简历' }} · 第 {{ r.version }} 版</span>
                  <span class="demo-item-meta">
                    <span v-if="r.warnings_count || r.missing_count" class="demo-score">
                      {{ r.warnings_count + r.missing_count }} 处待核对
                    </span>
                    <span class="demo-time">{{ fmtShort(r.created_at) }}</span>
                    <AppIcon name="arrowRight" :size="12" class="demo-item-arrow" />
                  </span>
                </button>
              </div>
            </template>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
