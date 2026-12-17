<script setup>
import { computed, onMounted, ref } from 'vue'
import { siteProfileApi, notifyError } from '../../api'
import { useAuthStore } from '../../stores/auth'
import { useConversationStore } from '../../stores/conversation'
import { ElMessage } from 'element-plus'

const auth = useAuthStore()
const conv = useConversationStore()

const profile = ref(null)
const loaded = ref(false)
const publishing = ref(false)

onMounted(load)

async function load() {
  try {
    const res = await siteProfileApi.get()
    profile.value = res.data.profile
  } catch (err) {
    profile.value = null
  } finally {
    loaded.value = true
  }
}

const data = computed(() => profile.value?.data || {})
const info = computed(() => data.value.profile || {})

const SKILL_ORDER = {
  python_backend: 'Python 后端',
  ai_agent: 'AI Agent',
  ai_fullstack: 'AI 全栈',
}

// 当前展示的方向变体（空串 = 档案原序）
const direction = ref('')

const viewData = computed(() => {
  // 公开端点只回原序档案；方向变体要等前端接 /profile/view，这里先展示原序
  return data.value
})

async function onPublish() {
  const cid = conv.currentId
  if (!cid) {
    ElMessage.warning('先在左侧选中一个已提取档案的会话')
    return
  }
  publishing.value = true
  try {
    await siteProfileApi.publish(cid)
    ElMessage.success('已发布为站点档案')
    await load()
  } catch (err) {
    notifyError(err, '发布失败')
  } finally {
    publishing.value = false
  }
}
</script>

<template>
  <div class="site-profile">
    <template v-if="loaded && !profile">
      <el-empty description="站点档案还没有发布" :image-size="90" />
      <template v-if="auth.isAdmin">
        <div class="hint" style="margin: 0 12px">
          流程：在任意会话上传简历 → 等档案提取完成 → 选中该会话 → 点下方「把当前会话档案发布为站点档案」。
        </div>
        <div style="text-align: center; margin-top: 10px">
          <el-button type="primary" size="small" :loading="publishing" @click="onPublish">
            把当前会话档案发布为站点档案
          </el-button>
        </div>
      </template>
      <div v-else class="hint" style="text-align: center">
        维护者还没有发布公开档案，可以直接在对话里提问。
      </div>
    </template>

    <template v-else-if="profile">
      <div class="profile-head">
        <div class="profile-name-row">
          <span class="profile-name">{{ info.name || '候选人' }}</span>
          <span class="profile-role">{{ info.target_role }}</span>
        </div>
        <div v-if="info.headline" class="profile-headline">{{ info.headline }}</div>
        <div v-if="info.links?.length" class="profile-links">
          <a v-for="link in info.links" :key="link" :href="link.startsWith('http') ? link : 'https://' + link" target="_blank" rel="noopener noreferrer">
            {{ link }}
          </a>
        </div>
        <div class="profile-meta">
          第 {{ profile.version }} 版 · 更新于 {{ (profile.updated_at || '').slice(0, 10) }}
        </div>
        <div v-if="auth.isAdmin" style="margin-top: 6px">
          <el-button size="small" :loading="publishing" @click="onPublish">把当前会话档案发布为新版</el-button>
        </div>
      </div>

      <el-divider style="margin: 10px 0" />

      <section v-if="viewData.projects?.length" class="profile-section">
        <div class="section-title">项目经历</div>
        <div v-for="p in viewData.projects" :key="p.name" class="project-card">
          <div class="project-head">
            <span class="project-name">{{ p.name }}</span>
            <span v-if="p.start || p.end" class="project-time">{{ p.start }}~{{ p.end || '至今' }}</span>
          </div>
          <div v-if="p.stack?.length" class="project-stack">
            <el-tag v-for="s in p.stack.slice(0, 8)" :key="s" size="small" effect="plain">{{ s }}</el-tag>
          </div>
          <ul class="project-bullets">
            <li v-for="(b, i) in p.bullets.slice(0, 4)" :key="i">{{ b.text }}</li>
          </ul>
        </div>
      </section>

      <section v-if="viewData.education?.length" class="profile-section">
        <div class="section-title">教育背景</div>
        <div v-for="e in viewData.education" :key="e.school" class="edu-line">
          <strong>{{ e.school }}</strong>
          <span>{{ e.degree }} · {{ e.major }}</span>
          <span v-if="e.start || e.end">{{ e.start }}~{{ e.end || '至今' }}</span>
          <span v-if="e.awards?.length" class="edu-awards">{{ e.awards.join('、') }}</span>
        </div>
      </section>

      <section v-if="viewData.skills?.length" class="profile-section">
        <div class="section-title">技能</div>
        <div v-for="g in viewData.skills" :key="g.label" class="skill-row">
          <span class="skill-label">{{ g.label }}</span>
          <span class="skill-tags">
            <el-tag v-for="t in g.tags.slice(0, 10)" :key="t" size="small" effect="plain">{{ t }}</el-tag>
          </span>
        </div>
      </section>

      <section v-if="viewData.works?.length" class="profile-section">
        <div class="section-title">工作 / 实习经历</div>
        <div v-for="w in viewData.works" :key="w.company" class="project-card">
          <div class="project-head">
            <span class="project-name">{{ w.company }}</span>
            <span class="project-role">{{ w.role }}</span>
            <span v-if="w.start" class="project-time">{{ w.start }}~{{ w.end || '至今' }}</span>
          </div>
          <ul class="project-bullets">
            <li v-for="(b, i) in w.bullets.slice(0, 4)" :key="i">{{ b.text }}</li>
          </ul>
        </div>
      </section>

      <section v-if="viewData.missing?.length" class="profile-section">
        <div class="section-title">求职意向（待补充）</div>
        <div class="hint">{{ viewData.missing.join('、') }}——欢迎在对话里直接问。</div>
      </section>

      <div class="hint" style="margin-top: 8px; text-align: center">
        想深入了解任何一条，直接开个对话问 AI。
      </div>
    </template>
  </div>
</template>

<style scoped>
.site-profile {
  font-size: 13px;
}
.profile-head {
  padding: 0 4px;
}
.profile-name-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
}
.profile-name {
  font-size: 18px;
  font-weight: 700;
}
.profile-role {
  color: var(--el-color-primary);
  font-weight: 600;
}
.profile-headline {
  color: var(--el-text-color-secondary);
  margin-top: 4px;
  line-height: 1.5;
}
.profile-links {
  margin-top: 6px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.profile-links a {
  color: var(--el-color-primary);
  font-size: 12px;
  text-decoration: none;
}
.profile-meta {
  margin-top: 6px;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}
.profile-section {
  margin-bottom: 14px;
}
.section-title {
  font-weight: 700;
  margin-bottom: 8px;
}
.project-card {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 8px;
  background: var(--el-fill-color-blank);
}
.project-head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: baseline;
}
.project-name {
  font-weight: 600;
}
.project-role,
.project-time {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.project-stack {
  margin-top: 6px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.project-bullets {
  margin: 8px 0 0;
  padding-left: 16px;
  line-height: 1.6;
}
.edu-line {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: baseline;
  margin-bottom: 6px;
}
.edu-awards {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.skill-row {
  display: flex;
  gap: 8px;
  margin-bottom: 6px;
  align-items: baseline;
}
.skill-label {
  flex: 0 0 96px;
  color: var(--el-text-color-secondary);
}
.skill-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.6;
}
</style>
