<script setup>
import { useUiStore } from '../../stores/ui'
import { notifyError } from '../../api'
import { openStartDialog } from '../../utils/startDialog'
import AppIcon from './AppIcon.vue'
import SidebarFooter from './SidebarFooter.vue'
import ConversationList from '../sidebar/ConversationList.vue'
import DocumentPanel from '../sidebar/DocumentPanel.vue'
import KnowledgePanel from '../sidebar/KnowledgePanel.vue'
import SiteProfilePanel from '../sidebar/SiteProfilePanel.vue'

// 左侧“会话与资料”栏：原侧栏入口无损收纳于此。
// 会话（含历史与子节点）、资料库、知识库、候选人档案分页展示，底部保留登录/账号区。
const ui = useUiStore()

const TABS = [
  { key: 'conversations', label: '会话' },
  { key: 'docs', label: '资料库' },
  { key: 'kb', label: '知识库' },
  { key: 'profile', label: '档案' },
]

async function onNewChat() {
  try {
    await ui.startNewChat()
    ui.closeContextIfNarrow()
  } catch (err) {
    notifyError(err)
  }
}

function onOpenTask() {
  ui.closeContextIfNarrow()
  openStartDialog('interview')
}
</script>

<template>
  <div class="context-panel">
    <div class="context-actions">
      <button class="btn-terracotta context-action" @click="onNewChat">
        <AppIcon name="newChat" :size="15" />
        新对话
      </button>
      <button class="btn-soft context-action" @click="onOpenTask">
        <AppIcon name="sparkle" :size="14" />
        发起任务
      </button>
    </div>

    <div class="context-tabs" role="tablist" aria-label="上下文分页">
      <button
        v-for="tab in TABS"
        :key="tab.key"
        class="context-tab"
        :class="{ 'is-active': ui.contextTab === tab.key }"
        role="tab"
        :aria-selected="ui.contextTab === tab.key"
        @click="ui.contextTab = tab.key"
      >
        {{ tab.label }}
      </button>
    </div>

    <div class="context-scroll">
      <ConversationList v-if="ui.contextTab === 'conversations'" />
      <DocumentPanel v-else-if="ui.contextTab === 'docs'" />
      <KnowledgePanel v-else-if="ui.contextTab === 'kb'" />
      <SiteProfilePanel v-else />
    </div>

    <div class="context-footer">
      <SidebarFooter />
    </div>
  </div>
</template>
