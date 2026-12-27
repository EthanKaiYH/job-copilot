import { defineStore } from 'pinia'
import { useConversationStore } from './conversation'

// 桌面端默认展开“会话与资料”左侧栏；窄屏默认收起，避免一进页面就盖住主内容
const DEFAULT_CONTEXT_OPEN = typeof window !== 'undefined' && window.innerWidth > 900

// 壳层层级状态：顶部 5 个主 Tab、上下文抽屉。
// 不碰业务数据，只决定当前展示哪一块工作视图；新建会话委托给 conversation store。
export const useUiStore = defineStore('ui', {
  state: () => ({
    // home | jd | resume | interview | rag
    tab: 'home',
    contextOpen: DEFAULT_CONTEXT_OPEN,
    // conversations | docs | kb | profile
    contextTab: 'conversations',
    // 正在进入新的问答会话：防连点重复创建，同时按钮据此展示进行中状态
    startingNewChat: false,
  }),
  actions: {
    setTab(tab) {
      this.tab = tab
    },
    // 切到 RAG 问答时把仍停留在子节点视图的会话拉回聊天态
    goTab(tab) {
      if (tab === 'rag') {
        const conv = useConversationStore()
        if (conv.currentId && conv.activeType !== 'conversation') {
          conv.backToConversation()
        }
      }
      this.tab = tab
    },
    openContext(tab = 'conversations') {
      this.contextTab = tab
      this.contextOpen = true
    },
    // 顶栏左上角按钮：展开时点击收起，收起时点击从「会话」分页重新打开
    toggleContext(tab = 'conversations') {
      if (this.contextOpen) {
        this.contextOpen = false
        return
      }
      this.contextTab = tab
      this.contextOpen = true
    },
    // 桌面端侧栏常驻，选会话/新建对话后不自动收起；只有窄屏浮层需要自动关闭
    closeContextIfNarrow() {
      if (typeof window !== 'undefined' && window.innerWidth <= 900) this.contextOpen = false
    },
    // 进入 RAG 问答并开启一段新对话：顶部“开始体验”、首页“对话框”与各处“新对话”共用。
    // 已经停在一条空白“新对话”上时直接进入，避免每次点击都多建一条空会话。
    async startNewChat() {
      if (this.startingNewChat) return
      const conv = useConversationStore()
      const detail = conv.detail
      const isBlank =
        Boolean(conv.currentId) &&
        conv.activeType === 'conversation' &&
        !conv.currentReadonly &&
        conv.current?.title === '新对话' &&
        Boolean(detail) &&
        !(detail.messages?.length) &&
        !(detail.documents?.length)
      if (isBlank) {
        this.goTab('rag')
        return
      }
      this.startingNewChat = true
      this.setTab('rag')
      // 先清空选中让问答区立刻呈现新对话空态；create() 共用在途请求，
      // 创建期间用户在输入框发送也不会再建第二条会话。
      conv.clearCurrent()
      try {
        await conv.create()
      } finally {
        this.startingNewChat = false
      }
    },
  },
})
