import { defineStore } from 'pinia'
import { conversationApi, documentApi } from '../api'

// 并发调用 create() 共用同一个请求（例如点“开始体验”后立刻在输入框发送），
// 避免一次进入动作建出两条空“新对话”。
let createPromise = null

export const useConversationStore = defineStore('conversation', {
  state: () => ({
    conversations: [],
    currentId: '',
    detail: null,
    loading: false,
    // select 请求序号：快速点 A→B 时丢弃 A 的过期响应，避免"高亮 B、内容 A"
    selectSeq: 0,
    // 主区当前激活的节点类型：conversation=聊天视图，interview=面试视图，
    // analysis=JD 分析，rewrite=项目优化，resume=简历生成预览
    // activeNodeId 在 interview 类型下是面试场次 session_id
    activeType: 'conversation',
    activeNodeId: '',
  }),
  getters: {
    current: (s) => s.conversations.find((c) => c.conversation_id === s.currentId) || null,
    documents: (s) => s.detail?.documents || [],
    // 当前会话是否只读（演示样本）。服务端按请求身份算好，前端只做展示降级
    currentReadonly: (s) =>
      Boolean(
        s.detail?.readonly ??
          s.conversations.find((c) => c.conversation_id === s.currentId)?.readonly
      ),
  },
  actions: {
    async loadList() {
      const res = await conversationApi.list()
      this.conversations = res.data.conversations
    },
    async create() {
      if (createPromise) return createPromise
      const task = (async () => {
        const res = await conversationApi.create({ title: '新对话', mode: 'agent' })
        // 列表刷新与详情加载互不依赖，串行会多等一个往返
        await Promise.all([this.loadList(), this.select(res.data.conversation_id)])
        return res.data.conversation_id
      })()
      createPromise = task
      try {
        return await task
      } finally {
        if (createPromise === task) createPromise = null
      }
    },
    // 新建前先丢弃当前选中：问答区立刻进入空白“新对话”态，不必等创建接口返回
    // 还显示着上一个会话。selectSeq 前移让在途的旧 detail 响应作废。
    clearCurrent() {
      ++this.selectSeq
      this.currentId = ''
      this.detail = null
      this.loading = false
      this.activeType = 'conversation'
      this.activeNodeId = ''
    },
    // 工作台快速操作条 / 工作 Tab 的简历上传入口：没有会话时先建会话，
    // 上传后只刷新详情与列表（不改变当前 activeType，避免把用户从工作视图弹走）。
    async uploadDocument(file) {
      if (!this.currentId) await this.create()
      const cid = this.currentId
      const form = new FormData()
      form.append('conversation_id', cid)
      form.append('file', file)
      const res = await documentApi.upload(form)
      await Promise.all([this.refreshMessages(), this.loadList().catch(() => {})])
      return res.data?.document || {}
    },
    async select(id) {
      const seq = ++this.selectSeq
      this.loading = true
      this.currentId = id
      // 选中父节点即回到聊天视图，丢弃面试子节点的选中态
      this.activeType = 'conversation'
      this.activeNodeId = ''
      this.detail = null
      try {
        const res = await conversationApi.detail(id)
        if (seq !== this.selectSeq) {
          // 过期响应：期间用户已切到别的会话，detail 由最新请求负责赋值
          return null
        }
        this.detail = res.data
        return res.data
      } finally {
        if (seq === this.selectSeq) this.loading = false
      }
    },
    // 选中非会话类型的子节点（interview/analysis/rewrite）：只切选中态，不拉会话
    // detail（各视图有自己的数据源）。selectSeq 前移让还在途的会话 detail 响应作废，
    // 防止晚到的 detail 覆盖回来。
    selectNode(type, cid, nodeId) {
      ++this.selectSeq
      this.loading = false
      if (cid !== this.currentId) {
        this.currentId = cid
        this.detail = null
      }
      this.activeType = type
      this.activeNodeId = nodeId
    },
    // 从子节点视图返回父会话聊天视图
    backToConversation() {
      this.activeType = 'conversation'
      this.activeNodeId = ''
      if (!this.detail && this.currentId) return this.select(this.currentId)
    },
    async refreshDetail() {
      if (this.currentId) await this.select(this.currentId)
    },
    // 只重拉消息与文档，不改变当前视图。
    // 生成简历这类"后台往会话里写了消息"的动作要用它——refreshDetail 会顺带
    // 把 activeType 切回 conversation，正在看简历预览时会把用户弹走。
    async refreshMessages() {
      const cid = this.currentId
      if (!cid) return null
      try {
        const res = await conversationApi.detail(cid)
        if (this.currentId !== cid) return null // 期间已切换到别的会话，丢弃这次结果
        this.detail = res.data
        return res.data
      } catch {
        // 消息刷新失败不影响预览本身，静默即可
        return null
      }
    },
    async remove(cid) {
      // 只读会话（演示样本）没有删除语义，UI 已隐藏入口，这里是兜底
      if (this.conversations.find((c) => c.conversation_id === cid)?.readonly) return
      try {
        await conversationApi.remove(cid)
      } catch (err) {
        if (err?.code === 404) {
          // 列表已过期（身份换了、或在别处删过）。后端对"越权"与"不存在"回
          // 同一句「会话不存在」，前端分不出来，只能拉一次真实数据自愈，
          // 否则用户会对着幽灵条目反复点。
          await this.loadList().catch(() => {})
        }
        throw err
      }
      await this.loadList()
      // 删除的是当前会话：清空主区（Workspace 的 watch 会联动清空各模块）
      if (cid === this.currentId) {
        this.currentId = ''
        this.detail = null
        this.activeType = 'conversation'
        this.activeNodeId = ''
      }
    },
    // 身份切换（登录/登出）后重载列表。
    // 管理员的列表不过滤、访客只看自己与演示样本，留着上一个身份的列表会让
    // "看得见的会话"和"删得掉的会话"对不上——点删除只会得到「会话不存在」。
    async resetForIdentity() {
      this.currentId = ''
      this.detail = null
      this.activeType = 'conversation'
      this.activeNodeId = ''
      this.conversations = []
      try {
        await this.loadList()
      } catch {
        // 列表拉取失败不阻断身份切换，下次刷新会重试
      }
    },
    // 置顶/取消置顶。排序完全交给服务端，前端不复制一份比较逻辑——
    // 否则两边一旦不一致（比如置顶项的 updated_at 也变了），顺序就会来回跳。
    async togglePin(cid) {
      const target = this.conversations.find((c) => c.conversation_id === cid)
      if (!target || target.readonly) return null
      const next = !target.pinned_at
      await conversationApi.pin(cid, next)
      await this.loadList()
      return next
    },
  },
})
