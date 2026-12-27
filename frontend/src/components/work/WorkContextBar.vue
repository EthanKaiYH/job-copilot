<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { notifyError } from '../../api'
import { useConversationStore } from '../../stores/conversation'
import { useResumeStore } from '../../stores/resume'
import { useUiStore } from '../../stores/ui'
import AppIcon from '../shell/AppIcon.vue'

// 工作 Tab 顶部的会话上下文条：让“当前在哪个会话、有没有简历”一眼可见，
// 并提供上传简历 / 切换会话 / 新对话入口，避免用户到抽屉里来回找。
const conv = useConversationStore()
const resume = useResumeStore()
const ui = useUiStore()
const fileInput = ref(null)
const uploading = ref(false)

const MAX_SIZE = 20 * 1024 * 1024

const docText = computed(() => {
  const n = conv.documents.length
  return n ? `已上传 ${n} 份简历/文档` : '尚未上传简历'
})
const latestDocName = computed(() => {
  const docs = conv.documents
  return docs.length ? docs[docs.length - 1].original_name : ''
})

function pick() {
  fileInput.value?.click()
}

async function onFileChange(e) {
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
  if (file.size > MAX_SIZE) {
    ElMessage.warning('文档大小不能超过 20MB')
    return
  }
  uploading.value = true
  try {
    await conv.uploadDocument(file)
    await resume.load(conv.currentId)
    ElMessage.success('简历已上传，正在解析并建立索引')
  } catch (err) {
    notifyError(err, '简历上传失败')
  } finally {
    uploading.value = false
  }
}

async function onNewChat() {
  try {
    await conv.create()
    ui.goTab('rag')
  } catch (err) {
    notifyError(err)
  }
}
</script>

<template>
  <div class="work-context-bar">
    <div class="work-context-main">
      <span class="context-label">当前会话</span>
      <span class="context-value">{{ conv.current?.title || (conv.currentId ? '加载中…' : '尚未创建会话') }}</span>
      <span class="context-dot">·</span>
      <span class="context-label">简历</span>
      <span class="context-value">{{ docText }}</span>
      <span v-if="latestDocName" class="context-file" :title="latestDocName">{{ latestDocName }}</span>
    </div>
    <div class="work-context-actions">
      <input ref="fileInput" type="file" accept=".pdf,.docx,.txt" style="display: none" @change="onFileChange" />
      <button class="btn-soft" :disabled="uploading" @click="pick">
        <AppIcon name="upload" :size="13" />
        {{ uploading ? '上传中…' : '上传简历' }}
      </button>
      <button class="btn-soft" @click="ui.openContext('conversations')">
        <AppIcon name="panel" :size="13" />
        切换会话
      </button>
      <button class="btn-soft" @click="onNewChat">
        <AppIcon name="newChat" :size="13" />
        新对话
      </button>
    </div>
  </div>
</template>
