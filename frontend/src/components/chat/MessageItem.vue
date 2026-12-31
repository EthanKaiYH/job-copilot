<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { notifyError } from '../../api'
import { downloadGeneratedFile, generatedFilePath } from '../../api/generatedFiles'
import { renderMarkdown } from '../../utils/markdown'
import { copyText } from '../../utils/clipboard'
import SourcePanel from './SourcePanel.vue'
import FileCards from './FileCards.vue'
import ResumeCard from './ResumeCard.vue'
import ThinkingIndicator from './ThinkingIndicator.vue'
import AppIcon from '../shell/AppIcon.vue'

const props = defineProps({ message: { type: Object, required: true } })

function onMarkdownLink(event) {
  if (event.type === 'auxclick' && event.button !== 1) return
  const href = event.target.closest('a[href]')?.getAttribute('href')
  const path = generatedFilePath(href)
  if (!path) return
  event.preventDefault()
  downloadGeneratedFile(path).catch(notifyError)
}

// 用户消息按纯文本渲染：粘贴的 JD 里常带 "##"、"-"、表格，
// 走 markdown 会在气泡里渲染出大标题，与截图里的"一段话"完全不是一回事。
// 图片是发送时拼进 content 的 markdown，单独拆出来当附件显示。
const userImages = computed(() =>
  [...(props.message.content || '').matchAll(/!\[[^\]]*\]\(([^)]+)\)/g)].map((m) => m[1])
)
const userText = computed(() => (props.message.content || '').replace(/!\[[^\]]*\]\([^)]+\)/g, '').trim())

// 运行中追加指令的状态：发送中 / 已入队等待 / 已被 Agent 采用
const STEERING_LABEL = {
  sending: '发送中…',
  waiting: '已发送，等待当前步骤结束',
  applied: '已处理',
}
const steeringLabel = computed(() => STEERING_LABEL[props.message.steering] || '')

const TOOL_NAMES = {
  web_search: '联网搜索',
  web_search_tool: '联网搜索',
  word_document: '生成 Word 文档',
  html_document: '生成网页文档',
  jd_parser: 'JD 解析',
  resume_score: '简历评分',
  project_rewrite: '项目改写',
  resume_generate_tool: '生成简历',
  resume_generate: '生成简历',
  mock_interview: '模拟面试',
  skill: '技能查询',
  rcc_training_tool: '需求澄清训练',
  rcc_training: '需求澄清训练',
  ict_training_tool: '业务代码推演',
  ict_training: '业务代码推演',
}

function toolName(name) {
  return TOOL_NAMES[String(name || '').toLowerCase()] || name || '工具'
}

// 流式期间每个 token 都全量跑一遍 markdown 解析 + 消毒 + v-html 替换是 O(n²)，
// 长回答会累积几百毫秒的解析与重排。节流到 ~10fps 肉眼无感，结束时立即渲染
// 保证最终内容完整（不依赖最后一次节流计时器）。
const RENDER_INTERVAL = 100
const activeFiles = () => props.message.files || props.message.meta?.files || []
const html = ref(renderMarkdown(props.message.content, activeFiles()))
let timer = null
let lastRender = 0

function renderNow() {
  timer = null
  lastRender = Date.now()
  html.value = renderMarkdown(props.message.content, activeFiles())
}

watch(
  () => props.message.content,
  () => {
    if (!props.message.streaming) {
      renderNow()
      return
    }
    if (timer) return
    timer = setTimeout(renderNow, Math.max(0, RENDER_INTERVAL - (Date.now() - lastRender)))
  }
)
watch(
  () => props.message.streaming,
  (streaming) => {
    if (!streaming) renderNow()
  }
)
watch(activeFiles, () => {
  if (!props.message.streaming) renderNow()
})
onUnmounted(() => {
  if (timer) clearTimeout(timer)
})

// 工具轮静默计时：非流式 invoke 期间后端没有 delta，
// 只靠一个转圈图标用户无法判断是慢还是死了，这里把已等待秒数显示出来。
const elapsed = ref(0)
let ticker = null
function startTicker() {
  clearInterval(ticker)
  const start = props.message.startedAt || Date.now()
  elapsed.value = Math.floor((Date.now() - start) / 1000)
  ticker = setInterval(() => {
    elapsed.value = Math.floor((Date.now() - start) / 1000)
  }, 1000)
}
function stopTicker() {
  clearInterval(ticker)
  ticker = null
}
watch(
  () => props.message.streaming,
  (streaming) => (streaming ? startTicker() : stopTicker()),
  { immediate: true }
)
onUnmounted(stopTicker)

const toolLabel = computed(() => {
  const st = props.message.toolStatus
  if (!st) return ''
  // thinking：正在让模型生成工具参数（静默期）；tool_status：工具已经在执行
  if (st.thinking) return `正在生成（第 ${st.round}/${st.max_rounds} 轮）`
  return `正在调用 ${toolName(st.name)} · 第 ${st.step} 步`
})

const hasContent = computed(() => Boolean((props.message.content || '').trim()))
const isWaitingFirstToken = computed(() =>
  Boolean(
    props.message.streaming &&
      !hasContent.value &&
      !props.message.reasoning &&
      !props.message.toolStatus
  )
)
const isReasoningLive = computed(() =>
  Boolean(
    props.message.streaming &&
      props.message.reasoning &&
      !hasContent.value &&
      !props.message.toolStatus
  )
)
const showStreamCaret = computed(() => Boolean(props.message.streaming && hasContent.value))

// 思考过程：模型开思考时首字要等几十秒，这期间只有 reasoning_content 在增长。
// 思考期间默认展开，一旦进入工具轮、开始输出正文或流结束则自动收起；
// 使用独立 ref 避免后续流式重渲染强行覆盖用户手动展开/收起。
// 只渲染末尾一段——长文档任务能产生一两万字的思考，全量塞进 DOM 会拖慢重排。
const THINKING_MAX_CHARS = 4000
const thinkingShown = ref('')
const thinkingOpen = ref(isReasoningLive.value)
const reasoningDuration = ref(0)
let thinkingTimer = null

watch(isReasoningLive, (live, prev) => {
  thinkingOpen.value = live
  if (!live && prev && elapsed.value > 0) {
    reasoningDuration.value = elapsed.value
  }
})

const thinkingMeta = computed(() => {
  const count = `${(props.message.reasoning || '').length} 字`
  if (isReasoningLive.value) {
    return elapsed.value > 2 ? `${count} · ${formatElapsed(elapsed.value)}` : count
  }
  if (reasoningDuration.value > 2) {
    return `耗时 ${formatElapsed(reasoningDuration.value)} · ${count}`
  }
  return count
})

function tailOf(text) {
  const value = text || ''
  if (value.length <= THINKING_MAX_CHARS) return value
  return `…（已省略前 ${value.length - THINKING_MAX_CHARS} 字）\n${value.slice(-THINKING_MAX_CHARS)}`
}

watch(
  () => props.message.reasoning,
  () => {
    // 逐 token 更新，150ms 节流；流结束时立刻补最后一次，保证尾部完整
    if (!props.message.streaming) {
      if (thinkingTimer) {
        clearTimeout(thinkingTimer)
        thinkingTimer = null
      }
      thinkingShown.value = tailOf(props.message.reasoning)
      return
    }
    if (thinkingTimer) return
    thinkingTimer = setTimeout(() => {
      thinkingTimer = null
      thinkingShown.value = tailOf(props.message.reasoning)
    }, 150)
  },
  { immediate: true }
)
onUnmounted(() => clearTimeout(thinkingTimer))

function formatElapsed(seconds) {
  if (seconds < 60) return `${seconds}s`
  return `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, '0')}s`
}

const copied = ref(false)
let copyTimer = null
async function onCopy() {
  if (!props.message.content) return
  const ok = await copyText(props.message.content)
  if (!ok) return
  copied.value = true
  clearTimeout(copyTimer)
  copyTimer = setTimeout(() => (copied.value = false), 1600)
}
onUnmounted(() => clearTimeout(copyTimer))
</script>

<template>
  <div class="msg" :class="`msg--${message.role}`">
    <!-- 用户：右对齐浅灰气泡，纯文本 + 图片附件 -->
    <div v-if="message.role === 'user'" class="msg-user-bubble">
      <img v-for="(src, i) in userImages" :key="i" :src="src" alt="附件图片" />
      <div v-if="userText" class="msg-user-text">{{ userText }}</div>
      <!-- 运行中追加的指令：三种状态都要让用户看见，静默是最糟的 -->
      <div v-if="message.steering" class="msg-steering" :class="`is-${message.steering}`">
        {{ steeringLabel }}
      </div>
    </div>

    <!-- 助手：无头像、无气泡、整列纯文本 -->
    <div v-else class="msg-assistant">
      <!-- 等待首字（AD 混搭）：星芒流光 + 两行暖纸骨架 -->
      <ThinkingIndicator
        v-if="isWaitingFirstToken"
        label="正在整理思路…"
        :elapsed="elapsed > 2 ? formatElapsed(elapsed) : ''"
      />

      <!-- 思考过程（方案 A）：只在本次流式期间存在，刷新即消失（不落库） -->
      <details
        v-if="message.reasoning"
        class="msg-thinking"
        :class="{ 'is-live': isReasoningLive }"
        :open="thinkingOpen"
        @toggle="thinkingOpen = $event.target.open"
      >
        <summary class="msg-thinking-head">
          <AppIcon
            name="sparkle"
            :size="14"
            class="thinking-sparkle"
            :class="{ 'is-live': isReasoningLive }"
          />
          <span class="msg-thinking-title" :class="{ 'thinking-shimmer': isReasoningLive }">
            {{ isReasoningLive ? '深度思考中…' : '已深度思考' }}
          </span>
          <span class="msg-thinking-count">{{ thinkingMeta }}</span>
          <AppIcon name="chevronRight" :size="13" class="msg-thinking-chevron" />
        </summary>
        <div class="msg-thinking-body">{{ thinkingShown }}</div>
      </details>

      <!-- 工具静默期（AD 混搭）：星芒流光胶囊 + 正文前两行轻骨架；静默期常见 60~100s，超过 2s 亮出秒数 -->
      <ThinkingIndicator
        v-if="message.streaming && message.toolStatus"
        class="msg-tool-live"
        :label="toolLabel"
        :elapsed="elapsed > 2 ? `已 ${formatElapsed(elapsed)}` : ''"
        pill
        :show-skeleton="!hasContent"
        compact-skeleton
      />
      <div v-else-if="message.toolStatus && message.toolStatus.step" class="msg-tool is-done">
        <AppIcon name="check" :size="13" class="msg-tool-check" />
        <span>已完成 {{ message.toolStatus.step }} 步工具调用</span>
      </div>

      <div
        v-if="hasContent"
        class="msg-md"
        :class="{ 'is-streaming': showStreamCaret }"
        v-html="html"
        @click="onMarkdownLink"
        @auxclick="onMarkdownLink"
      ></div>

      <!-- 被打断的片段：保留已生成的内容，明确告诉用户后面换了新回答。
           刷新后靠落库的 meta.kind 判定，流式期间靠内存里的 interrupted 标记 -->
      <div v-if="message.interrupted || message.meta?.kind === 'interrupted'" class="msg-interrupted">
        这段回答被你的新指令打断，下面开始按新指令重新回答
      </div>

      <div v-if="message.warnings && message.warnings.length" class="msg-warnings">
        <div v-for="(w, i) in message.warnings" :key="i" class="msg-warning">
          <AppIcon name="warning" :size="14" />
          <span>{{ w }}</span>
        </div>
      </div>

      <FileCards :files="message.files || message.meta?.files" />
      <!-- 结构化载荷卡片：目前只有简历，kind 为其它值时忽略，老消息没有 meta 不受影响 -->
      <ResumeCard v-if="message.meta && message.meta.kind === 'resume'" :meta="message.meta" />
      <SourcePanel :sources="message.sources" :verification="message.verification" />

      <div v-if="!message.streaming && message.content" class="msg-actions">
        <button class="msg-action" title="复制回答" @click="onCopy">
          <AppIcon :name="copied ? 'check' : 'copy'" :size="15" />
          <span>{{ copied ? '已复制' : '复制' }}</span>
        </button>
      </div>
    </div>
  </div>
</template>
