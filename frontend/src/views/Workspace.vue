<script setup>
import { onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { notifyError } from '../api'
import { useChatStore } from '../stores/chat'
import { useConversationStore } from '../stores/conversation'
import { useResumeStore } from '../stores/resume'
import { useResumeGenStore } from '../stores/resumeGen'
import { useAuthStore } from '../stores/auth'
import { useUserStore } from '../stores/user'
import { useModelStore } from '../stores/model'
import { useUiStore } from '../stores/ui'

import TopNav from '../components/shell/TopNav.vue'
import ContextPanel from '../components/shell/ContextPanel.vue'
import AppIcon from '../components/shell/AppIcon.vue'
import HomeView from '../components/home/HomeView.vue'
import JdWorkView from '../components/work/JdWorkView.vue'
import ResumeWorkView from '../components/work/ResumeWorkView.vue'
import InterviewWorkView from '../components/work/InterviewWorkView.vue'
import RagWorkView from '../components/work/RagWorkView.vue'
import StartWorkDialog from '../components/interview/StartWorkDialog.vue'

const route = useRoute()
const router = useRouter()

const ui = useUiStore()
const conv = useConversationStore()
const chat = useChatStore()
const resume = useResumeStore()
const resumeGen = useResumeGenStore()
const auth = useAuthStore()
const user = useUserStore()
const modelStore = useModelStore()

const TABS = ['home', 'jd', 'resume', 'interview', 'rag']

function tabFromRoute() {
  const raw = route.query.tab
  const value = Array.isArray(raw) ? raw[0] : raw
  return TABS.includes(value) ? value : 'home'
}

// SPA Tab 路由与 store 双向同步：?tab=jd 等链接可直达，刷新后停在原 Tab
ui.setTab(tabFromRoute())
watch(
  () => route.query.tab,
  () => ui.setTab(tabFromRoute())
)
watch(
  () => ui.tab,
  (tab) => {
    if (tabFromRoute() === tab) return
    const query = { ...route.query }
    if (tab === 'home') delete query.tab
    else query.tab = tab
    router.replace({ path: '/', query })
  }
)

// 原有“主区节点”状态映射到对应工作 Tab：从会话树/对话卡片打开结果时自动切页
watch(
  () => conv.activeType,
  (type) => {
    if (type === 'analysis') ui.setTab('jd')
    else if (type === 'interview') ui.setTab('interview')
    else if (type === 'rewrite' || type === 'resume') ui.setTab('resume')
  }
)

// 切换会话后：聊天从 detail 回放，简历版本等按会话维度刷新。
// 分析/优化/面试子节点数据由工作 Tab 懒加载，不随会话切换拉取。
watch(
  () => conv.detail,
  (detail) => chat.loadFromDetail(detail)
)
watch(
  () => conv.currentId,
  (cid) => {
    chat.stopStreaming() // 旧会话的流式回答不再接收，避免后台空跑
    resume.load(cid)
    // 简历结果已落库，跨会话时会按 activeNodeId 重新拉取；
    // 这里只清"上一个会话的预览"，不能无条件清（会误伤刚打开的节点）。
    resumeGen.resetIfOtherConversation(cid)
  }
)

onMounted(async () => {
  // 先验 token（失效则降级普通用户），再按角色拉模型清单；失败不阻塞主功能
  await auth.restore().catch(() => {})
  // 用户登录态是 HttpOnly Cookie，前端读不到，只能问一次服务端。
  // 要在 loadList 之前跑完：列表虽然由服务端按 cookie 算归属，但身份区
  // 得先知道该显示昵称还是"访客模式"，否则会先闪一下未登录状态
  await user.restore()
  await modelStore.load().catch(() => {})
  try {
    await conv.loadList()
  } catch (err) {
    notifyError(err)
  }
})
</script>

<template>
  <div class="app-shell">
    <TopNav />

    <main class="workspace">
      <div class="workspace-frame">
        <!-- 左侧会话与资料：桌面端常驻在布局里，随顶栏左上角图标展开/收起；窄屏浮层覆盖 -->
        <aside v-if="ui.contextOpen" class="context-sidebar" aria-label="会话与资料">
          <div class="context-sidebar-head">
            <h2 class="context-sidebar-title">会话与资料</h2>
            <button
              class="context-sidebar-close"
              title="收起会话与资料"
              aria-label="收起会话与资料"
              @click="ui.closeContext()"
            >
              <AppIcon name="close" :size="16" />
            </button>
          </div>
          <div class="context-sidebar-body">
            <ContextPanel />
          </div>
        </aside>
        <div v-if="ui.contextOpen" class="context-scrim" @click="ui.closeContext()"></div>

        <div class="workspace-main">
          <div class="workspace-body">
            <HomeView v-if="ui.tab === 'home'" />
            <JdWorkView v-else-if="ui.tab === 'jd'" />
            <ResumeWorkView v-else-if="ui.tab === 'resume'" />
            <InterviewWorkView v-else-if="ui.tab === 'interview'" />
            <RagWorkView v-else />
          </div>

          <!-- 工信部要求：展示备案号并链接到备案系统；首页已放在 HomeView 内容底部随页面自然滚动 -->
          <footer v-if="ui.tab !== 'home'" class="site-footer">
            <a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener noreferrer">
              冀ICP备2026046653号
            </a>
          </footer>
        </div>
      </div>
    </main>

    <!-- 统一发起任务弹窗（面试 / JD 解析 / 简历优化 / 生成简历），从上下文抽屉唤起 -->
    <StartWorkDialog />
  </div>
</template>
