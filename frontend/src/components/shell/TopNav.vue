<script setup>
import { useRouter } from 'vue-router'
import { useUiStore } from '../../stores/ui'
import AppIcon from './AppIcon.vue'
import ModelSelector from '../topbar/ModelSelector.vue'

const ui = useUiStore()
const router = useRouter()

// 5 个主 Tab：工作台 / 问答 / JD 解析 / 简历优化 / 模拟面试
const TABS = [
  { key: 'home', label: '工作台' },
  { key: 'rag', label: '问答' },
  { key: 'jd', label: 'JD 解析' },
  { key: 'resume', label: '简历优化' },
  { key: 'interview', label: '模拟面试' },
]

</script>

<template>
  <header class="topnav">
    <div class="topnav-inner">
      <div class="topnav-left">
        <button class="topnav-brand" title="返回工作台" @click="ui.goTab('home')">
          <span class="topnav-mark">J</span>
          <span class="topnav-word">JOB COPILOT</span>
          <span class="topnav-pill">AI 求职副驾驶</span>
        </button>
        <button
          class="topnav-icon-btn topnav-panel-btn"
          :class="{ 'is-active': ui.contextOpen }"
          title="会话与资料"
          aria-label="会话与资料"
          :aria-expanded="ui.contextOpen"
          @click="ui.toggleContext('conversations')"
        >
          <AppIcon name="panel" :size="17" />
        </button>
        <button
          class="topnav-icon-btn topnav-tca-btn"
          title="知识地图（TCA）"
          aria-label="知识地图"
          @click="router.push('/tca/projects')"
        >
          <AppIcon name="library" :size="17" />
        </button>
      </div>

      <nav class="topnav-tabs" role="tablist" aria-label="主导航">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          class="topnav-tab"
          :class="{ 'is-active': ui.tab === tab.key }"
          role="tab"
          :aria-selected="ui.tab === tab.key"
          @click="ui.goTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </nav>

      <div class="topnav-right">
        <ModelSelector />
      </div>
    </div>
  </header>
</template>

<style scoped>
@media (max-width: 980px) {
  .topnav-right {
    display: none;
  }
}
</style>
