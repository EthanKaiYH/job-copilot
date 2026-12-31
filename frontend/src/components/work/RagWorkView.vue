<script setup>
import { computed } from 'vue'
import { notifyError } from '../../api'
import { useChatStore } from '../../stores/chat'
import { useConversationStore } from '../../stores/conversation'
import { useUiStore } from '../../stores/ui'
import MessageList from '../chat/MessageList.vue'
import Composer from '../chat/Composer.vue'
import AppIcon from '../shell/AppIcon.vue'

const chat = useChatStore()
const conv = useConversationStore()
const ui = useUiStore()

const title = computed(() => {
  if (conv.current?.title) return conv.current.title
  return conv.currentId ? '加载中…' : '新对话'
})

async function onNewChat() {
  try {
    await ui.startNewChat()
  } catch (err) {
    notifyError(err)
  }
}

// 输入框「+」菜单 / 附件入口打开资料库、知识库：统一落到上下文抽屉对应分页
function onOpenPanel(panel) {
  ui.openContext(panel === 'kb' ? 'kb' : 'docs')
}
</script>

<template>
  <div class="rag-view">
    <div class="rag-bar">
      <div class="rag-bar-inner">
        <div class="rag-bar-left">
          <span class="rag-bar-title">{{ title }}</span>
          <span v-if="conv.currentReadonly" class="pill pill--sage">演示会话 · 只读</span>
        </div>
        <!-- 左侧栏展开时已包含资料库 / 知识库 / 新对话，避免左右同屏重复；收起侧栏时在此提供快捷入口 -->
        <div v-if="!ui.contextOpen" class="rag-bar-actions">
          <button class="btn-soft" title="资料库：已上传文档与简历版本" @click="ui.openContext('docs')">
            <AppIcon name="folder" :size="13" />
            <span>资料库</span>
          </button>
          <button class="btn-soft" title="知识库：题库与八股条目" @click="ui.openContext('kb')">
            <AppIcon name="library" :size="13" />
            <span>知识库</span>
          </button>
          <button class="btn-soft" title="新建对话" @click="onNewChat">
            <AppIcon name="newChat" :size="13" />
            <span>新对话</span>
          </button>
        </div>
      </div>
    </div>

    <div class="thread">
      <MessageList />
      <Composer :variant="chat.messages.length ? 'docked' : 'hero'" @open-panel="onOpenPanel" />
    </div>
  </div>
</template>
