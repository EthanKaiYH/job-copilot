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
const draft = ref('')

// 首页真输入框：有文字直接建会话并流式发送；空内容点击按钮则进入问答新对话
async function onSubmitQuick() {
  const query = draft.value.trim()
  if (ui.startingNewChat || uploading.value) return
  try {
    await ui.startNewChat()
    if (query) {
      draft.value = ''
      chat.sendStream(query).catch((err) => notifyError(err, '发送失败'))
    }
  } catch (err) {
    notifyError(err)
  }
}

function onQuickKeydown(e) {
  if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return
  e.preventDefault()
  onSubmitQuick()
}

// 核心三大主工作流（各自有独立工作台页面，3 列宽卡展示）
const coreCards = [
  {
    key: 'jd',
    no: '01',
    icon: 'docSearch',
    title: 'JD 解析',
    desc: '深度拆解岗位核心诉求、硬性门槛与隐性考点',
    action: '拆解岗位要求',
  },
  {
    key: 'resume',
    no: '02',
    icon: 'docPen',
    title: '简历优化',
    desc: '精准对齐目标岗位，强化项目亮点与量化成果',
    action: '智能改写简历',
  },
  {
    key: 'interview',
    no: '03',
    icon: 'chat',
    title: '模拟面试',
    desc: '结合简历与 JD 真实追问，逐轮点评并输出复盘',
    action: '开始模拟面试',
  },
]

// 专项对话训练（问答内结构化技能，与主工作流分层呈现）
const trainingCards = [
  {
    key: 'ict',
    icon: 'code',
    title: '业务代码推演',
    desc: '手推 Python 与 SQL 输出，专攻二面读码与错题复盘',
    action: '开始推演',
  },
  {
    key: 'rcc',
    icon: 'target',
    title: '需求澄清训练',
    desc: '面对模糊需求练追问、边界确认与范围冻结',
    action: '开始训练',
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
        <span class="home-eyebrow">从岗位拆解到模拟面试 · 全流程陪练</span>
        <h1 class="home-title">把一份 JD，聊成你的面试底气</h1>
        <p class="home-sub">
          上传简历或直接输入问题，从岗位匹配拆解、项目亮点改写一路练到针对性追问
        </p>

        <!-- 首页直发输入框：输入内容回车直接开启问答并流式回答，也支持上传简历开场 -->
        <div class="quick-bar">
          <AppIcon name="sparkle" :size="17" class="quick-icon" />
          <input
            v-model="draft"
            type="text"
            class="quick-input"
            :disabled="ui.startingNewChat"
            placeholder="直接输入问题，或贴一段目标 JD 回车开聊…"
            aria-label="输入问题开始对话"
            @keydown="onQuickKeydown"
          />
          <input ref="fileInput" type="file" accept=".pdf,.docx,.txt" style="display: none" @change="onResumeChange" />
          <button
            type="button"
            class="quick-upload"
            :disabled="uploading || ui.startingNewChat"
            title="上传简历并开始新对话（PDF / Word / txt）"
            @click="pickResume"
          >
            <AppIcon name="upload" :size="14" />
            <span>{{ uploading ? '上传中…' : '上传简历' }}</span>
          </button>
          <button
            type="button"
            class="btn-terracotta quick-btn"
            :disabled="ui.startingNewChat || uploading"
            @click="onSubmitQuick"
          >
            {{ ui.startingNewChat ? '正在开启…' : draft.trim() ? '发送' : '进入问答' }}
            <AppIcon v-if="!ui.startingNewChat" :name="draft.trim() ? 'arrowUp' : 'arrowRight'" :size="14" />
          </button>
        </div>
      </section>

      <!-- 3 张主流程宽卡 -->
      <section class="flow-grid" aria-label="核心工作流">
        <button v-for="card in coreCards" :key="card.key" class="flow-card" @click="onCardClick(card)">
          <div class="flow-card-top">
            <span class="flow-num">{{ card.no }}</span>
            <AppIcon :name="card.icon" :size="24" :stroke-width="1.5" class="flow-icon" />
          </div>
          <h3 class="flow-title">{{ card.title }}</h3>
          <p class="flow-desc">{{ card.desc }}</p>
          <span class="flow-action">
            {{ card.action }}
            <AppIcon name="arrowRight" :size="13" />
          </span>
        </button>
      </section>

      <!-- 专项对话训练（与三大主工作流分层） -->
      <section class="train-section" aria-label="专项对话训练">
        <div class="train-head">
          <span class="train-title">专项对话训练</span>
          <span class="train-sub">在问答中按结构化流程一对一演练</span>
        </div>
        <div class="train-grid">
          <button v-for="item in trainingCards" :key="item.key" class="train-card" @click="onCardClick(item)">
            <span class="train-icon-wrap">
              <AppIcon :name="item.icon" :size="18" :stroke-width="1.6" />
            </span>
            <span class="train-body">
              <span class="train-card-title">{{ item.title }}</span>
              <span class="train-card-desc">{{ item.desc }}</span>
            </span>
            <span class="train-go">
              <span>{{ item.action }}</span>
              <AppIcon name="arrowRight" :size="13" />
            </span>
          </button>
        </div>
      </section>

      <!-- 真实预置演示对话（直接复用后端只读演示会话及其面试 / JD 分析等子记录） -->
      <WorkspacePreview />

      <!-- 首页备案号随页面自然滚动到底部，不截断下方预览卡片 -->
      <footer class="home-footer">
        <a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener noreferrer">
          冀ICP备2026046653号
        </a>
      </footer>
    </div>
  </div>
</template>
