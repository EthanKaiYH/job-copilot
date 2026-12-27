<script setup>
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { notifyError } from '../../api'
import { useChatStore } from '../../stores/chat'
import { useConversationStore } from '../../stores/conversation'
import { useResumeStore } from '../../stores/resume'
import { useUiStore } from '../../stores/ui'
import AppIcon from '../shell/AppIcon.vue'
import WorkspacePreview from './WorkspacePreview.vue'

const conv = useConversationStore()
const chat = useChatStore()
const resume = useResumeStore()
const ui = useUiStore()

const fileInput = ref(null)
const uploading = ref(false)

// 首页“对话框”就是进入问答的入口：点击后切到 RAG 问答并新建会话
async function onStartNew() {
  try {
    await ui.startNewChat()
  } catch (err) {
    notifyError(err)
  }
}

const cards = [
  {
    key: 'jd',
    no: '01',
    icon: 'docSearch',
    title: 'JD 解析',
    desc: '深度拆解岗位核心诉求与门槛',
    action: '提取硬性要求 & 隐藏考点',
  },
  {
    key: 'resume',
    no: '02',
    icon: 'docPen',
    title: '简历优化',
    desc: '精准对齐目标岗位，强化高光亮点',
    action: '智能改写 & 量化成果',
  },
  {
    key: 'interview',
    no: '03',
    icon: 'chat',
    title: '模拟面试',
    desc: '真实场景模拟，千人千面专业追问',
    action: 'AI 追问对练与复盘',
  },
  {
    key: 'ict',
    no: '04',
    icon: 'code',
    title: '业务代码推演',
    desc: 'ICT：手推 Python 与 SQLite SQL，练首答与复盘',
    action: '开始二面模拟 & 错题复练',
  },
  {
    key: 'rcc',
    no: '05',
    icon: 'target',
    title: '需求澄清训练',
    desc: 'RCC：面对模糊需求练追问、复述与冻结交接',
    action: '开始独立模拟 & 复盘评分',
  },
]

// 训练类入口没有独立页面：都是问答里的技能（rcc_training_tool / ict_training_tool 托管状态机）。
// 入口 = 新开一条会话 + 预选对应技能 + 预填开场指令，用户确认后发送即开局。
const SKILL_ENTRIES = {
  rcc: { skill: 'requirement-clarification-coach', text: '开始独立模拟' },
  ict: { skill: 'interview-code-tracing', text: '开始二面模拟' },
}
async function onStartSkill(key) {
  const entry = SKILL_ENTRIES[key]
  if (!entry) return
  try {
    await ui.startNewChat()
    chat.presetComposer({ skill: entry.skill, text: entry.text })
  } catch (err) {
    notifyError(err)
  }
}

function onCardClick(card) {
  if (SKILL_ENTRIES[card.key]) return onStartSkill(card.key)
  ui.goTab(card.key)
}

function pickResume() {
  fileInput.value?.click()
}

async function onResumeChange(e) {
  const file = e.target.files?.[0]
  e.target.value = ''
  if (!file) return
  if (!/\.(pdf|docx|txt)$/i.test(file.name)) {
    ElMessage.warning('简历支持 PDF / Word / txt 格式')
    return
  }
  if (file.size === 0) {
    ElMessage.warning('不能上传空文件')
    return
  }
  if (file.size > 20 * 1024 * 1024) {
    ElMessage.warning('文档大小不能超过 20MB')
    return
  }
  uploading.value = true
  try {
    // 首页上传简历也属于“开始体验”：先进入一条新的问答会话，再把简历挂到该会话下
    await ui.startNewChat()
    await conv.uploadDocument(file)
    await resume.load(conv.currentId)
    ElMessage.success('简历已上传，正在解析并建立索引')
  } catch (err) {
    notifyError(err, '简历上传失败')
  } finally {
    uploading.value = false
  }
}
</script>

<template>
  <div class="home-view">
    <div class="home-inner">
      <section class="home-hero">
        <span class="home-eyebrow">JOB COPILOT · 专属 AI 求职副驾驶</span>
        <h1 class="home-title">Job Copilot：您的 AI 求职副驾驶</h1>
        <p class="home-sub">
          基于大语言模型与多智能体协作，从岗位深度解析、简历精准优化到模拟面试，全流程陪伴您的求职旅程
        </p>

        <!-- 首页对话框：点击即进入 RAG 问答并开始新对话（也支持带着简历开场） -->
        <div class="quick-bar">
          <AppIcon name="link" :size="17" class="quick-icon" />
          <button
            type="button"
            class="quick-input quick-entry-btn"
            :disabled="ui.startingNewChat"
            @click="onStartNew"
          >
            点击这里，在问答中开启新对话...
          </button>
          <input ref="fileInput" type="file" accept=".pdf,.docx,.txt" style="display: none" @change="onResumeChange" />
          <button
            class="quick-upload"
            :disabled="uploading || ui.startingNewChat"
            title="上传简历并开始新对话（PDF / Word / txt）"
            @click="pickResume"
          >
            <AppIcon name="upload" :size="14" />
            <span>{{ uploading ? '上传中…' : '上传简历' }}</span>
          </button>
          <button class="btn-terracotta quick-btn" :disabled="ui.startingNewChat" @click="onStartNew">
            {{ ui.startingNewChat ? '正在开启…' : '开始新对话' }}
          </button>
        </div>
      </section>

      <!-- 5 张编号工作流卡片（04 为 ICT 业务代码推演入口，05 为 RCC 需求澄清训练入口） -->
      <section class="flow-grid" aria-label="核心工作流">
        <button v-for="card in cards" :key="card.key" class="flow-card" @click="onCardClick(card)">
          <div class="flow-card-top">
            <span class="flow-num">{{ card.no }}</span>
            <AppIcon :name="card.icon" :size="26" :stroke-width="1.5" class="flow-icon" />
          </div>
          <h3 class="flow-title">{{ card.title }}</h3>
          <p class="flow-desc">{{ card.desc }}</p>
          <span class="flow-action">
            {{ card.action }}
            <AppIcon name="arrowRight" :size="13" />
          </span>
        </button>
      </section>

      <!-- 双栏交互式工作台预览 + RAG 事实依据 -->
      <WorkspacePreview />
    </div>
  </div>
</template>
