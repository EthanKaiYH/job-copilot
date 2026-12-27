import { reactive } from 'vue'
import { defineStore } from 'pinia'
import { conversationApi, documentApi } from '../api'
import { parseSse } from '../utils/sse'
import { useConversationStore } from './conversation'
import { useModelStore } from './model'

export const useChatStore = defineStore('chat', {
  state: () => ({
    messages: [],
    pendingImages: [], // {url}
    // 本次在输入框里上传的简历文档：{key,name,status,documentId}
    // 文档按会话建索引（不是按消息），所以发送后不再当作"待发附件"
    pendingDocs: [],
    // 已回放过的会话 id：用于区分"切换会话"与"同会话刷新 detail"，
    // 后者（如上传文档后刷新资料库）不能清空用户已选的待发图片
    loadedConversationId: '',
    sending: false,
    // 当前运行中任务的 run_id（meta 事件下发）。非空表示后端有一个可追加指令的
    // Agent 任务在跑——这是"运行中还能发消息"的前提，为空时只能等或停止。
    runId: '',
    // 停止生成时发出的"放弃任务"请求。下一条消息必须等它落地：
    // 后端同一会话只允许一个运行中任务，放弃请求还在路上时发新消息会被回
    // 「已有正在生成的回答」——用户会觉得"我明明点了停止"。
    abandonPromise: null,
    streamController: null, // AbortController，用于"停止生成"与会话切换时中断接收
    // 外部视图（如 JD 分析卡片）请求输入框预置技能与草稿：
    // { skill: 'job-match', text: '...' }。Composer 消费后置空，避免切视图回来又灌一遍
    composerPreset: null,
  }),
  actions: {
    presetComposer(preset) {
      this.composerPreset = preset || null
    },
    stopStreaming() {
      // 只中断前端接收；后端会继续生成并落库，之后切回该会话能看到完整回答
      const runId = this.runId
      this.runId = ''
      this.streamController?.abort()
      this.streamController = null
      // 后端任务不会因为浏览器断开而停：不显式放弃的话它会一直是 running，
      // 同一会话只允许一个运行中任务，用户"停止后再问"就会被自己挡住。
      // 已有在途请求时不覆盖——连续点两次停止，第二次的 runId 已经清空，
      // 覆盖成 null 会让下一条消息漏掉等待
      if (runId) this.abandonPromise = conversationApi.abandonRun(runId).catch(() => {})
      // sending 必须在这里收尾：abort 之后 done 事件不会再来，而 sendStream 的
      // finally 要靠 controller 身份判断，凭证已被清掉 → 判断恒为假 → sending
      // 永远停在 true，整个页面再也发不出消息（切会话、点"新对话"、点"停止生成"
      // 都会走到这里）。
      this.sending = false
    },
    loadFromDetail(detail) {
      const cid = useConversationStore().currentId || ''
      const switched = cid !== this.loadedConversationId
      // meta 是消息的结构化载荷（简历卡片等）。这里只挑 role/content 会把卡片信息丢掉，
      // 消息流就只剩一句"已生成，见下方卡片"却看不到卡片。
      const messages = (detail?.messages || []).map((m) => ({
        role: m.role,
        content: m.content,
        ...(m.meta ? { meta: m.meta } : {}),
      }))
      if (switched) {
        this.messages = messages
        this.pendingImages = []
        this.pendingDocs = []
        this.runId = ''
        this.loadedConversationId = cid
        return
      }
      // 同会话内的 detail 刷新（上传文档后同步资料库）：不覆盖正在流式生成的回答
      if (this.sending) return
      this.messages = messages
    },
    async uploadImage(file) {
      const cid = useConversationStore().currentId
      const form = new FormData()
      form.append('conversation_id', cid)
      form.append('file', file)
      const res = await conversationApi.uploadImage(form)
      this.pendingImages.push({ url: res.data.image_url })
    },
    removeImage(index) {
      this.pendingImages.splice(index, 1)
    },
    // 简历/文档：落在会话级资料库（解析 + 建索引），上传完成后即可被对话检索
    async uploadDoc(file) {
      const cid = useConversationStore().currentId
      const entry = reactive({
        key: `doc_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
        name: file.name,
        status: 'uploading',
        documentId: '',
      })
      this.pendingDocs.push(entry)
      const form = new FormData()
      form.append('conversation_id', cid)
      form.append('file', file)
      try {
        const res = await documentApi.upload(form)
        const doc = res.data?.document || {}
        entry.documentId = doc.document_id || ''
        entry.status = doc.status || 'indexed'
        return entry
      } catch (err) {
        // 失败项保留在输入框上方，否则用户会以为文件已经进了资料库
        entry.status = 'failed'
        throw err
      }
    },
    dismissDoc(index) {
      this.pendingDocs.splice(index, 1)
    },
    async send(query, options = {}) {
      const conv = useConversationStore()
      const images = this.pendingImages.map((img) => img.url)
      if (!query.trim() && images.length === 0) {
        throw new Error('请输入问题或上传图片')
      }
      // 防连点：置位必须在任何 await 之前，否则 create 的数秒窗口内可重复发送
      if (this.sending) return
      this.sending = true
      try {
        if (!conv.currentId) await conv.create()

        // 用发送前捕获的 images 组内容：create() 可能触发 detail 回放清空 pendingImages
        const userContent = [
          ...images.map((url) => `![image](${url})`),
          query.trim(),
        ]
          .filter(Boolean)
          .join('\n')

        this.messages.push({ role: 'user', content: userContent })
        this.pendingImages = []
        this.pendingDocs = this.pendingDocs.filter((d) => d.status === 'failed')

        const res = await conversationApi.chat(
          useModelStore().payloadWithModel({
            conversation_id: conv.currentId,
            query,
            mode: 'agent',
            image_urls: images,
            skill: options.skill || '',
            skill_option: options.skillOption || '',
          })
        )
        this.messages.push({
          role: 'assistant',
          content: res.data.answer,
          sources: res.data.sources,
          verification: res.data.verification,
          files: res.data.files || null,
        })
      } catch (err) {
        this.messages.push({ role: 'assistant', content: `**出错了**：${err.message}` })
      } finally {
        this.sending = false
      }
      // 同步会话标题/预览：不阻塞下一次发送；失败不影响刚收到的回答
      conv.loadList().catch(() => {})
    },
    async sendStream(query, options = {}) {
      const conv = useConversationStore()
      const images = this.pendingImages.map((img) => img.url)
      if (!query.trim() && images.length === 0) {
        throw new Error('请输入问题或上传图片')
      }
      // 防连点：置位必须在 await conv.create() 之前
      if (this.sending) return
      this.sending = true

      // 上一轮刚被停止：等放弃请求落地再建新任务，否则后端会回
      // 「当前会话已有正在生成的回答」。这里的代价只是一次本地 HTTP 往返。
      if (this.abandonPromise) {
        await this.abandonPromise
        this.abandonPromise = null
      }

      // reactive 包裹后，流式追加才能实时驱动视图更新。
      // 用工厂而不是单个对象：追加指令会打断当前回答，旧气泡要留成"已中断"，
      // 新内容必须写进另一个气泡，否则用户看到的是被打断的半段话被悄悄续写。
      const newBubble = () =>
        reactive({
          role: 'assistant',
          content: '',
          // 模型的思考过程（reasoning_content）。只在前端内存里，不进 messages、
          // 不落库——一次长文档任务能产生上万 token 的思考，写进历史会让下一轮
          // 输入直接翻倍。刷新页面就没了，这是有意的。
          reasoning: '',
          sources: null,
          verification: null,
          files: null,
          streaming: true,
          // 计时起点：工具轮是非流式 invoke，实测静默 60~100s，
          // 期间没有 delta 可显示，由前端自己算已等待秒数，别让用户以为卡死
          startedAt: Date.now(),
        })

      let assistantMsg = newBubble()
      this.runId = ''

      // 提到 try 外：finally 里要靠它判断"这条流是不是还是当前那条"
      let controller = null

      try {
        if (!conv.currentId) await conv.create()

        // 同 send()：用捕获的 images，避免 create() 回放 detail 时清空待发图片
        const userContent = [
          ...images.map((url) => `![image](${url})`),
          query.trim(),
        ]
          .filter(Boolean)
          .join('\n')

        this.messages.push({ role: 'user', content: userContent })
        this.pendingImages = []
        this.pendingDocs = this.pendingDocs.filter((d) => d.status === 'failed')
        this.messages.push(assistantMsg)

        controller = new AbortController()
        this.streamController = controller
        // 原生 fetch 不走 axios 拦截器，管理员 token 需手动带上，
        // 否则流式端点按普通用户白名单校验模型，管理员的选型会被 400
        const adminToken = localStorage.getItem('jc_admin_token')
        const resp = await fetch('/api/v1/conversation/chat/stream', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(adminToken ? { 'X-Admin-Token': adminToken } : {}),
          },
          body: JSON.stringify(
            useModelStore().payloadWithModel({
              conversation_id: conv.currentId,
              query,
              mode: 'agent',
              image_urls: images,
              skill: options.skill || '',
              skill_option: options.skillOption || '',
            })
          ),
          signal: controller.signal,
        })
        if (!resp.ok || !resp.body) {
          // 中间件层拒绝（限流）回的是真实 HTTP 4xx + 统一信封 JSON：
          // 把信封里的中文 message 带出来，别只给一个 "HTTP 429"
          let message = `HTTP ${resp.status}`
          try {
            const body = await resp.json()
            if (body?.message) message = body.message
          } catch {
            // 非 JSON 响应，保留状态码文案
          }
          throw new Error(message)
        }
        // 流被后端在入口拒绝时（如每日配额熔断），返回的是统一信封 JSON 而不是
        // SSE——不拦住的话会走下面的 SSE 解析，一个事件都收不到，气泡空白收场
        const contentType = resp.headers.get('content-type') || ''
        if (!contentType.includes('text/event-stream')) {
          let message = '服务返回了意外的响应格式，请稍后重试'
          let code = ''
          try {
            const body = await resp.json()
            if (body?.message) message = body.message
            code = body?.code ?? ''
          } catch {
            // 保留默认文案
          }
          const err = new Error(message)
          err.code = code
          throw err
        }

        const reader = resp.body.getReader()
        const decoder = new TextDecoder('utf-8')
        let buffer = ''
        let streamError = null

        while (true) {
          const { done, value } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true })
          let idx
          while ((idx = buffer.indexOf('\n\n')) >= 0) {
            const raw = buffer.slice(0, idx)
            buffer = buffer.slice(idx + 2)
            const event = parseSse(raw)
            if (!event) continue
            if (event.event === 'delta') {
              assistantMsg.content += event.data.text || ''
            } else if (event.event === 'meta') {
              // 有 run_id 才允许运行中追加；非 agent 模式（多模态/rag）没有任务队列
              this.runId = event.data.run_id || ''
            } else if (event.event === 'steering_received') {
              // 本页自己发的那条已经有本地回显；这条事件补的是"另一个标签页发来的"
              const cid = event.data.client_message_id
              if (!this.messages.some((m) => m.clientMessageId === cid)) {
                this.messages.push({
                  role: 'user',
                  content: event.data.content || '',
                  steering: 'waiting',
                  clientMessageId: cid,
                })
              }
            } else if (event.event === 'steering_applied') {
              const target = this.messages.find(
                (m) => m.clientMessageId === event.data.client_message_id
              )
              // 从"已发送，等待当前步骤结束"变成"已处理"
              if (target) target.steering = 'applied'
            } else if (event.event === 'answer_interrupted') {
              // 已展示的片段留在原气泡里并标记中断，后续 delta 进新气泡。
              // 一个字都没出的情况（首块就被打断）不另起气泡，否则留下空气泡
              if (assistantMsg.content.trim()) {
                assistantMsg.interrupted = true
                assistantMsg.streaming = false
                assistantMsg = newBubble()
                this.messages.push(assistantMsg)
              }
            } else if (event.event === 'thinking_delta') {
              // 思考过程：只累加用于展示，绝不并进 content——否则会被当成回答
              // 存进历史，也会污染 done 里的最终内容
              assistantMsg.reasoning += event.data.text || ''
            } else if (event.event === 'tool_status') {
              // agent 工具链进度：替换式更新，气泡内显示当前正在执行的工具
              assistantMsg.toolStatus = event.data
            } else if (event.event === 'thinking') {
              // 工具轮开始生成工具参数（非流式调用，最长静默 100s）。
              // 这里先占位，配合 MessageItem 的计时器显示"已等待 Ns"。
              assistantMsg.toolStatus = { ...assistantMsg.toolStatus, ...event.data, thinking: true }
            } else if (event.event === 'sources') {
              assistantMsg.sources = event.data.sources
            } else if (event.event === 'verification') {
              assistantMsg.verification = event.data.verification
              // 引用标注依赖完整回答，后端在 done 之后补发，这里覆盖为带标注版本
              if (event.data.cited_answer) assistantMsg.content = event.data.cited_answer
            } else if (event.event === 'files') {
              assistantMsg.files = event.data.files
            } else if (event.event === 'done') {
              assistantMsg.content = event.data.answer || assistantMsg.content
              if (event.data.files) assistantMsg.files = event.data.files
              if (event.data.warnings && event.data.warnings.length) {
                // 工具链异常结束（轮次耗尽/工具失败）：气泡内提示，不当成正常回答
                assistantMsg.degraded = true
                assistantMsg.warnings = event.data.warnings
              }
              assistantMsg.streaming = false
              // 任务在 done 时已经收尾，再追加只会拿到 run_not_active
              this.runId = ''
              // 回答已经完整下发，后续只有 done 之后的 verification（要再跑一次 LLM，
              // 实测 5~33 秒）。那只是给已有内容补引用标注，不该继续按住输入框：
              // 用户在气泡里看到答案后想追问，被锁着几十秒会以为页面卡死。
              // 解锁只在这里做，finally 里用控制器身份兜住并发场景。
              // 这里同样要判身份：旧流的 done 若在用户已经发了新消息之后才到达，
              // 无条件置 false 会把新请求的发送锁解开。
              if (this.streamController === controller) this.sending = false
            } else if (event.event === 'error') {
              streamError = event.data.message
            }
          }
        }

        assistantMsg.streaming = false
        if (streamError) {
          // 已有部分内容时保留，不要用错误提示覆盖掉已生成的部分
          if (assistantMsg.content.trim()) {
            assistantMsg.content += `\n\n**注意**：${streamError}`
          } else {
            assistantMsg.content = `**出错了**：${streamError}`
          }
        }
        // 会话列表（标题/预览）非阻塞刷新：之前在 try 内 await，失败会被 catch
        // 误当成流式错误，把已生成的回答覆盖成"出错了"
        conv.loadList().catch(() => {})
      } catch (err) {
        assistantMsg.streaming = false
        // 主动中断（stopStreaming）不是错误：这时气泡可能已被新会话的 detail 替换，
        // 按原来的"气泡不在列表里就抛出"会把 AbortError 当异常弹给用户。
        if (err.name !== 'AbortError' && !this.messages.includes(assistantMsg)) {
          // 建会话阶段就失败、气泡尚未上屏：交还调用方提示（Composer 的 notifyError）
          throw err
        }
        if (err.name === 'AbortError') {
          // 用户主动停止：不算错误，保留已生成的部分
          if (assistantMsg.content.trim()) {
            assistantMsg.content += '\n\n*(已停止接收，以上为部分回答，保存结果请以会话历史为准)*'
          }
        } else if (!assistantMsg.content) {
          assistantMsg.content = `**出错了**：${err.message}`
        }
      } finally {
        // 只在"当前流仍是自己"时收尾：done 已经提前解锁，用户可能在上一条流
        // 补引用标注期间就发了新消息，那时 sending 属于新请求，不能被旧流清掉。
        if (this.streamController === controller) {
          this.streamController = null
          this.runId = ''
          this.sending = false
        }
      }
    },

    /**
     * 运行中追加指令：不新建第二条流，把文字送进当前任务的队列。
     *
     * 三种结果都必须让用户看见：已入队（等待中）、已处理、任务已结束。
     * 失败时撤掉本地回显并把文字交还输入框——静默丢掉是最糟的。
     */
    async sendSteering(query) {
      const runId = this.runId
      if (!runId) throw new Error('当前任务已结束，请作为新消息发送')
      const clientMessageId = `cli_${Date.now().toString(36)}_${Math.random()
        .toString(36)
        .slice(2, 8)}`
      const local = reactive({
        role: 'user',
        content: query,
        steering: 'sending',
        clientMessageId,
      })
      this.messages.push(local)
      try {
        const res = await conversationApi.appendRunMessage(runId, {
          client_message_id: clientMessageId,
          content: query,
        })
        if (res?.data?.status === 'run_not_active') {
          throw new Error('这一轮已经结束，请作为新消息重新发送')
        }
        if (res?.data?.status === 'too_many') {
          throw new Error(
            `这一轮最多追加 ${res.data.limit || 5} 条指令，等它结束再把这句话发出去`
          )
        }
        local.steering = 'waiting'
      } catch (err) {
        this.messages = this.messages.filter((m) => m !== local)
        throw err
      }
      // 服务端同时写了一条聊天消息，标题/预览可能变了
      useConversationStore().loadList().catch(() => {})
    },
  },
})
