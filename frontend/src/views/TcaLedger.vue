<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { tcaLedgerApi, tcaProjectApi } from '../api'

// TCA 账本页（§10.5 / §11.3）
// - Personal Ledger：跨项目按 knowledge_id 分组的等级 / attempt / 暴露摘要；
// - Project Ledger：KP + 证据 + 待验证项；
// - 等级历史只追加；导出 Markdown 是临时视图，权威账本在数据库。
const route = useRoute()

// 初始页签按路由决定：项目账本页（/tca/projects/:id/ledger）默认打开项目页签，
// 个人账本页（/tca/ledger）默认个人页签（验收报告 P2-10）。
const tab = ref(route.params.projectId ? 'project' : 'personal')
const loading = ref(false)
const error = ref('')
const personal = ref({ knowledge_points: [], summary: {} })
const projectId = ref(route.params.projectId || '')
const project = ref(null)
const projectLedger = ref(null)

const levels = ['L0', 'L1', 'L2', 'L3', 'L4']

// 验收报告 TCA-BUG-10：confidence 是 low/medium/high 标签而非数字，
// (confidence * 100).toFixed(0) 会渲染 NaN%。
const confidenceLabels = { low: '低', medium: '中', high: '高' }
const confidenceText = (v) => confidenceLabels[v] || v || '—'

const levelBars = computed(() => {
  const counts = personal.value.summary?.levels || {}
  const max = Math.max(1, ...levels.map((l) => counts[l] || 0))
  return levels.map((l) => ({ level: l, count: counts[l] || 0, pct: Math.round(((counts[l] || 0) / max) * 100) }))
})

async function loadPersonal() {
  loading.value = true
  error.value = ''
  try {
    const res = await tcaLedgerApi.personal()
    personal.value = res.data
  } catch (err) {
    error.value = err?.message || '账本加载失败'
  } finally {
    loading.value = false
  }
}

async function loadProject() {
  loading.value = true
  error.value = ''
  try {
    const res = await tcaProjectApi.list()
    const projects = res.data.items || []
    project.value = projects.find((p) => p.project_id === projectId.value) || null
    if (!project.value) {
      projectLedger.value = null
      return
    }
    const ledgerRes = await tcaLedgerApi.project(projectId.value)
    projectLedger.value = ledgerRes.data
  } catch (err) {
    error.value = err?.message || '账本加载失败'
  } finally {
    loading.value = false
  }
}

async function showHistory(knowledgeId) {
  try {
    const res = await tcaLedgerApi.history(knowledgeId)
    history.value = res.data.history || []
    historyKp.value = knowledgeId
  } catch (err) {
    error.value = err?.message || '历史加载失败'
  }
}

const history = ref([])
const historyKp = ref('')

function downloadExport(kind, id) {
  const url = tcaLedgerApi.exportUrl(kind, id)
  const a = document.createElement('a')
  a.href = url
  a.download = kind === 'project' ? `tca_project_ledger_${id}.md` : kind === 'report' ? `tca_report_${id}.md` : 'tca_personal_ledger.md'
  document.body.appendChild(a)
  a.click()
  a.remove()
}

watch(projectId, (value) => {
  if (tab.value === 'project') loadProject()
})

onMounted(() => {
  loadPersonal()
  if (projectId.value) loadProject()
})
</script>

<template>
  <div class="tca-ledger">
    <header class="tca-head">
      <router-link class="tca-back" to="/tca/projects">← 项目列表</router-link>
      <h1>能力账本</h1>
      <p class="tca-sub">权威账本在数据库；这里是只读视图。等级变化只追加，历史不可覆盖。</p>
    </header>

    <div class="tca-tabs">
      <button :class="{ active: tab === 'personal' }" @click="tab = 'personal'">个人账本</button>
      <button :class="{ active: tab === 'project' }" @click="tab = 'project'">项目账本</button>
    </div>

    <p v-if="error" class="tca-error">{{ error }}</p>

    <section v-if="tab === 'personal'">
      <div class="tca-export-row">
        <button class="tca-export" @click="downloadExport('personal')">导出个人账本 Markdown</button>
      </div>
      <div v-if="loading" class="tca-empty">加载中…</div>
      <div v-else-if="!personal.knowledge_points.length" class="tca-empty">
        还没有能力记录。扫描项目知识点并完成 ASSESS 后，这里会出现跨项目的等级账本。
      </div>
      <template v-else>
        <div class="tca-level-bars">
          <div v-for="bar in levelBars" :key="bar.level" class="tca-level-bar">
            <span class="tca-level-name">{{ bar.level }}</span>
            <div class="tca-level-track"><div class="tca-level-fill" :style="{ width: bar.pct + '%' }" /></div>
            <span class="tca-level-count">{{ bar.count }}</span>
          </div>
        </div>
        <table class="tca-table">
          <thead>
            <tr><th>知识点</th><th>当前等级</th><th>置信度</th><th>项目</th><th>Attempts</th><th>提示分布</th><th>操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="item in personal.knowledge_points" :key="item.knowledge_id">
              <td><code>{{ item.knowledge_id }}</code></td>
              <td><span class="tca-level-pill">{{ item.current_level }}</span></td>
              <td>{{ confidenceText(item.confidence) }}</td>
              <td>{{ (item.projects || []).join(', ') || '—' }}</td>
              <td>{{ item.attempt_stats?.attempts || 0 }}</td>
              <td class="tca-help">{{ Object.entries(item.attempt_stats?.help_levels || {}).map(([k, v]) => `${k}:${v}`).join(' ') || '—' }}</td>
              <td><button class="tca-link" @click="showHistory(item.knowledge_id)">等级历史</button></td>
            </tr>
          </tbody>
        </table>
        <div v-if="historyKp" class="tca-history">
          <h3>等级历史：{{ historyKp }}</h3>
          <table class="tca-table">
            <thead><tr><th>时间</th><th>变化</th><th>原因</th></tr></thead>
            <tbody>
              <tr v-for="h in history" :key="h.history_id">
                <td>{{ new Date(h.changed_at).toLocaleString() }}</td>
                <td><span class="tca-level-pill">{{ h.level_from }}</span> → <span class="tca-level-pill">{{ h.level_to }}</span></td>
                <td>{{ h.reason }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-for="item in personal.knowledge_points" :key="`w-${item.knowledge_id}`">
          <ul v-if="item.weaknesses?.length" class="tca-weak">
            <li v-for="(w, i) in item.weaknesses" :key="i">{{ w }}</li>
          </ul>
        </div>
      </template>
    </section>

    <section v-if="tab === 'project'">
      <div v-if="!projectId" class="tca-empty">请从项目列表进入，或直接访问 /tca/projects/:projectId/ledger。</div>
      <template v-else>
        <div class="tca-export-row">
          <button class="tca-export" @click="downloadExport('project', projectId)">导出项目账本 Markdown</button>
        </div>
        <div v-if="loading" class="tca-empty">加载中…</div>
        <div v-else-if="!projectLedger" class="tca-empty">项目不存在或不属于当前用户。</div>
        <template v-else>
          <div class="tca-meta">
            <span>{{ projectLedger.name }}</span>
            <span>扫描基线：{{ projectLedger.scan_baseline || '（无）' }}</span>
            <span>知识点 {{ projectLedger.knowledge_points.length }} · 证据 {{ projectLedger.evidence.length }}</span>
          </div>
          <table class="tca-table">
            <thead>
              <tr><th>知识点</th><th>领域</th><th>重要性</th><th>实现</th><th>验证</th><th>个人等级</th></tr>
            </thead>
            <tbody>
              <tr v-for="k in projectLedger.knowledge_points" :key="k.knowledge_id">
                <td>{{ k.title }}</td>
                <td>{{ k.domain || '—' }}</td>
                <td>{{ k.importance }}</td>
                <td><span class="tca-status" :class="k.implementation_status">{{ k.implementation_status }}</span></td>
                <td><span class="tca-status" :class="k.verification_status">{{ k.verification_status }}</span></td>
                <td><span class="tca-level-pill">{{ k.personal_level || 'L0' }}</span></td>
              </tr>
            </tbody>
          </table>
          <h3 v-if="projectLedger.evidence.length">证据</h3>
          <ul v-if="projectLedger.evidence.length" class="tca-evidence">
            <li v-for="e in projectLedger.evidence" :key="e.evidence_id">
              <code>{{ e.file_path }}</code>（{{ e.symbol || '' }} L{{ e.line_start }}{{ e.line_end ? `-${e.line_end}` : '' }}）
              <span class="tca-fact">{{ e.evidence_type }} / {{ e.fact_status }}</span>
            </li>
          </ul>
          <div v-if="projectLedger.pending_verification.length" class="tca-pending">
            <h3>待验证（§4.3：测试文件存在 ≠ 执行通过）</h3>
            <ul>
              <li v-for="p in projectLedger.pending_verification" :key="p.knowledge_id">
                {{ p.title }}：{{ p.reason }}
              </li>
            </ul>
          </div>
        </template>
      </template>
    </section>
  </div>
</template>

<style scoped>
.tca-ledger { max-width: 1080px; margin: 0 auto; padding: 24px 20px 64px; }
.tca-head h1 { margin: 8px 0 4px; font-size: 26px; }
.tca-sub { color: var(--muted); font-size: 13px; margin-bottom: 18px; }
.tca-back { font-size: 13px; color: var(--accent); text-decoration: none; }
.tca-tabs { display: flex; gap: 8px; margin-bottom: 18px; }
.tca-tabs button { padding: 8px 18px; border: 1px solid var(--border); background: transparent; border-radius: 8px; cursor: pointer; font-size: 14px; }
.tca-tabs button.active { background: var(--accent); color: #fff; border-color: var(--accent); }
.tca-empty { color: var(--muted); padding: 32px 0; text-align: center; }
.tca-error { color: #c0392b; background: #fdecea; padding: 10px 14px; border-radius: 8px; }
.tca-export-row { margin-bottom: 14px; }
.tca-export { padding: 8px 16px; border: 1px solid var(--border); background: #fff; border-radius: 8px; cursor: pointer; font-size: 13px; }
.tca-level-bars { display: flex; flex-direction: column; gap: 6px; margin-bottom: 18px; }
.tca-level-bar { display: grid; grid-template-columns: 44px 1fr 40px; align-items: center; gap: 10px; }
.tca-level-name { font-size: 13px; font-weight: 600; }
.tca-level-track { background: var(--bg-soft); border-radius: 6px; height: 10px; overflow: hidden; }
.tca-level-fill { background: var(--accent); height: 100%; border-radius: 6px; }
.tca-level-count { font-size: 13px; color: var(--muted); text-align: right; }
.tca-table { width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 14px; }
.tca-table th, .tca-table td { border-bottom: 1px solid var(--border); padding: 8px 10px; text-align: left; vertical-align: top; }
.tca-table th { color: var(--muted); font-weight: 600; font-size: 12px; }
.tca-level-pill { display: inline-block; padding: 2px 8px; border-radius: 999px; background: var(--bg-soft); font-size: 12px; font-weight: 600; }
.tca-link { background: none; border: none; color: var(--accent); cursor: pointer; font-size: 13px; padding: 0; }
.tca-help { font-size: 12px; color: var(--muted); }
.tca-history { margin: 18px 0; }
.tca-weak { color: #b7791f; font-size: 12px; padding-left: 20px; }
.tca-meta { display: flex; gap: 16px; flex-wrap: wrap; color: var(--muted); font-size: 13px; margin-bottom: 14px; }
.tca-status { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; background: var(--bg-soft); }
.tca-status.verified { background: #e6f4ea; color: #1e7e34; }
.tca-status.pending { background: #fff4e0; color: #b7791f; }
.tca-evidence { font-size: 12px; color: var(--muted); }
.tca-evidence code { color: inherit; }
.tca-fact { color: var(--muted); }
.tca-pending { margin-top: 18px; }
.tca-pending ul { font-size: 13px; color: #b7791f; }
</style>
