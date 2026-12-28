<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { tcaScanApi, notifyError } from '../api'

// 代码扫描页（计划 §7.5）：上传 ZIP → 扫描结果 → 证据列表 → 知识点人工审核。
// LLM 知识点提取未开启或失败时 scan.status = inventory_only：清单照常展示。

const route = useRoute()
const router = useRouter()
const projectId = computed(() => route.params.projectId)

const uploading = ref(false)
const scan = ref(null) // 最近一次扫描详情
const selectedEvidence = ref(null)
const evidenceLoading = ref(false)

const knowledge = ref([])
const knowledgeLoading = ref(false)
const reviewFilter = ref('')
const reviewTabs = [
  { value: '', label: '全部' },
  { value: 'draft', label: '待审核' },
  { value: 'confirmed', label: '已确认' },
  { value: 'ignored', label: '已忽略' },
  { value: 'stale', label: '已过期' },
]

const levelOptions = [
  { value: 'L0', label: 'L0 陌生' },
  { value: 'L1', label: 'L1 了解' },
  { value: 'L2', label: 'L2 熟悉' },
  { value: 'L3', label: 'L3 精通' },
]

async function uploadScan(event) {
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file) return
  if (!/\.zip$/i.test(file.name)) {
    ElMessage.warning('只支持 .zip 压缩包')
    return
  }
  uploading.value = true
  try {
    const res = await tcaScanApi.uploadScan(projectId.value, file)
    scan.value = res.data
    ElMessage.success('扫描完成')
    await loadKnowledge()
  } catch (err) {
    notifyError(err, '扫描失败（ZIP 安全校验未过或 LLM 不可用）')
  } finally {
    uploading.value = false
  }
}

async function loadScanDetail() {
  if (!scan.value?.scan_id) return
  try {
    const res = await tcaScanApi.scanDetail(scan.value.scan_id)
    scan.value = res.data
  } catch (err) {
    notifyError(err, '扫描详情加载失败')
  }
}

async function openEvidence(evidenceId) {
  evidenceLoading.value = true
  try {
    const res = await tcaScanApi.evidenceDetail(evidenceId)
    selectedEvidence.value = res.data
  } catch (err) {
    notifyError(err, '证据加载失败')
  } finally {
    evidenceLoading.value = false
  }
}

async function loadKnowledge() {
  knowledgeLoading.value = true
  try {
    const res = await tcaScanApi.listKnowledge(projectId.value, reviewFilter.value)
    knowledge.value = res.data.items || []
  } catch (err) {
    notifyError(err, '知识点加载失败')
  } finally {
    knowledgeLoading.value = false
  }
}

async function setReview(kp, reviewStatus) {
  try {
    await tcaScanApi.updateKnowledge(kp.knowledge_id, { review_status: reviewStatus })
    ElMessage.success('已更新')
    await loadKnowledge()
  } catch (err) {
    notifyError(err, '更新失败')
  }
}

async function setLevel(kp, personalLevel) {
  try {
    await tcaScanApi.updateKnowledge(kp.knowledge_id, { personal_level: personalLevel })
    ElMessage.success('评级已保存')
    await loadKnowledge()
  } catch (err) {
    notifyError(err, '评级保存失败')
  }
}

onMounted(loadKnowledge)
</script>

<template>
  <div class="tca-page">
    <header class="tca-head">
      <router-link class="tca-back" to="/tca/projects">← 项目列表</router-link>
      <h1>代码扫描</h1>
      <p class="tca-sub">上传项目的 ZIP：确定性清点代码与测试证据，LLM 辅助提取知识点，全部人工审核后才入复习队列</p>
      <div class="tca-entry-row">
        <router-link
          class="tca-assess-entry"
          :to="`/tca/projects/${projectId}/assess`"
        >
          ASSESS 检测 →
        </router-link>
        <router-link
          class="tca-assess-entry"
          :to="`/tca/projects/${projectId}/train`"
        >
          TRAIN 训练 →
        </router-link>
        <router-link
          class="tca-assess-entry"
          :to="`/tca/projects/${projectId}/interview`"
        >
          INTERVIEW 压力面 →
        </router-link>
        <router-link
          class="tca-assess-entry"
          :to="`/tca/projects/${projectId}/ledger`"
        >
          能力账本 →
        </router-link>
      </div>
    </header>

    <section class="tca-card">
      <h2>上传 ZIP 扫描</h2>
      <label class="tca-dropzone">
        <input type="file" accept=".zip" :disabled="uploading" @change="uploadScan" />
        <span v-if="!uploading">点击选择 .zip 压缩包（≤ 50MB，安全校验后解压）</span>
        <span v-else>扫描中，可能需要一两分钟…</span>
      </label>

      <div v-if="scan" class="scan-result">
        <div class="stat-grid">
          <div class="stat">
            <div class="stat-value">{{ scan.file_count ?? '--' }}</div>
            <div class="stat-label">文件</div>
          </div>
          <div class="stat">
            <div class="stat-value">{{ scan.symbol_count ?? '--' }}</div>
            <div class="stat-label">符号</div>
          </div>
          <div class="stat">
            <div class="stat-value">{{ scan.evidence_count ?? '--' }}</div>
            <div class="stat-label">证据</div>
          </div>
          <div class="stat">
            <div class="stat-value">{{ scan.kp_count ?? '--' }}</div>
            <div class="stat-label">知识点</div>
          </div>
        </div>
        <div v-if="scan.status === 'inventory_only'" class="tca-warn">
          LLM 知识点提取未开启或失败：清单与证据已入库，知识点待补扫。
        </div>
        <div v-if="scan.errors?.length" class="tca-warn">
          <div v-for="(e, i) in scan.errors" :key="i">{{ e }}</div>
        </div>
        <div v-if="scan.diff" class="tca-diff">
          <span>较上次：<b>+{{ scan.diff.added_file_count }}</b> / <b>-{{ scan.diff.removed_file_count }}</b></span>
          <span v-if="scan.diff.note">{{ scan.diff.note }}</span>
        </div>
      </div>
    </section>

    <section class="tca-card">
      <h2>证据（文件 / 行号）</h2>
      <div v-if="!scan" class="tca-empty">先上传 ZIP 完成一次扫描</div>
      <div v-else-if="evidenceLoading" class="tca-empty">加载中…</div>
      <div v-else-if="selectedEvidence" class="evidence-detail">
        <button class="tca-btn tca-btn-ghost" @click="selectedEvidence = null">← 返回列表</button>
        <div class="evidence-meta">
          <span class="tca-mono">{{ selectedEvidence.file_path }}</span>
          <span v-if="selectedEvidence.symbol" class="tca-mono">:{{ selectedEvidence.symbol }}</span>
          <span v-if="selectedEvidence.line_start">:{{ selectedEvidence.line_start }}{{ selectedEvidence.line_end ? `-${selectedEvidence.line_end}` : '' }}</span>
          <span class="tca-tag">{{ selectedEvidence.evidence_type }}</span>
          <span class="tca-tag">{{ selectedEvidence.fact_status }}</span>
        </div>
        <p v-if="selectedEvidence.content_hash" class="tca-mono">hash: {{ selectedEvidence.content_hash }}</p>
      </div>
      <ul v-else class="evidence-list">
        <li v-for="ev in scan.evidences || []" :key="ev.evidence_id">
          <button class="evidence-row" @click="openEvidence(ev.evidence_id)">
            <span class="tca-mono">{{ ev.file_path }}</span>
            <span v-if="ev.symbol" class="tca-mono">{{ ev.symbol }}</span>
            <span v-if="ev.line_start" class="tca-mono">L{{ ev.line_start }}{{ ev.line_end ? `-${ev.line_end}` : '' }}</span>
            <span class="tca-tag">{{ ev.evidence_type }}</span>
          </button>
        </li>
        <li v-if="!(scan.evidences || []).length" class="tca-empty">本次扫描没有登记证据</li>
      </ul>
    </section>

    <section class="tca-card">
      <h2>知识点审核</h2>
      <div class="review-tabs">
        <button
          v-for="t in reviewTabs"
          :key="t.value"
          class="review-tab"
          :class="{ active: reviewFilter === t.value }"
          @click="reviewFilter = t.value; loadKnowledge()"
        >
          {{ t.label }}
        </button>
      </div>

      <div v-if="knowledgeLoading" class="tca-empty">加载中…</div>
      <div v-else-if="!knowledge.length" class="tca-empty">暂无知识点</div>
      <ul v-else class="kp-list">
        <li v-for="kp in knowledge" :key="kp.knowledge_id" class="kp-item">
          <div class="kp-main">
            <div class="kp-title">{{ kp.title }}</div>
            <div class="kp-meta">
              <span class="tca-tag">{{ kp.domain }}/{{ kp.topic_slug }}</span>
              <span class="tca-tag">重要度 {{ kp.importance }}</span>
              <span class="tca-tag">{{ kp.review_status }}</span>
              <span class="tca-tag">{{ kp.personal_level }}</span>
            </div>
          </div>
          <div class="kp-actions">
            <select
              class="tca-select"
              :value="kp.personal_level"
              @change="setLevel(kp, $event.target.value)"
            >
              <option v-for="o in levelOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
            <button class="tca-btn tca-btn-ghost" @click="setReview(kp, 'confirmed')">确认</button>
            <button class="tca-btn tca-btn-ghost" @click="setReview(kp, 'ignored')">忽略</button>
            <button class="tca-btn tca-btn-ghost" @click="setReview(kp, 'stale')">标过期</button>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped>
.tca-page {
  max-width: 960px;
  margin: 0 auto;
  padding: 28px 20px 60px;
}
.tca-back {
  font-size: 13px;
  color: var(--primary, #4f46e5);
  text-decoration: none;
}
.tca-head h1 {
  margin: 10px 0 4px;
  font-size: 22px;
}
.tca-sub {
  margin: 0 0 20px;
  color: var(--text-muted, #888);
  font-size: 13px;
}
.tca-entry-row {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 20px;
}
.tca-assess-entry {
  font-size: 13px;
  color: var(--primary, #4f46e5);
  text-decoration: none;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  padding: 6px 12px;
}
.tca-assess-entry:hover {
  background: var(--surface, #fff);
  border-color: var(--primary, #4f46e5);
}
.tca-card {
  background: var(--surface, #fff);
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 12px;
  padding: 18px;
  margin-bottom: 18px;
}
.tca-card h2 {
  margin: 0 0 14px;
  font-size: 15px;
}
.tca-dropzone {
  display: block;
  border: 2px dashed var(--border, #e5e7eb);
  border-radius: 10px;
  padding: 22px;
  text-align: center;
  color: var(--text-muted, #888);
  cursor: pointer;
  font-size: 14px;
}
.tca-dropzone input {
  display: none;
}
.tca-warn {
  margin-top: 12px;
  padding: 10px 12px;
  background: #fffbeb;
  border: 1px solid #fcd34d;
  border-radius: 8px;
  color: #92400e;
  font-size: 13px;
}
.stat-grid {
  display: flex;
  gap: 14px;
  margin-top: 16px;
  flex-wrap: wrap;
}
.stat {
  flex: 1 1 120px;
  background: var(--bg, #fafafa);
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 10px;
  padding: 12px;
  text-align: center;
}
.stat-value {
  font-size: 22px;
  font-weight: 600;
}
.stat-label {
  font-size: 12px;
  color: var(--text-muted, #888);
}
.tca-diff {
  margin-top: 12px;
  font-size: 13px;
  color: var(--text-muted, #888);
}
.tca-mono {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12.5px;
}
.tca-tag {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg, #f3f4f6);
  border: 1px solid var(--border, #e5e7eb);
  font-size: 11.5px;
  color: var(--text-muted, #888);
}
.tca-empty {
  color: var(--text-muted, #888);
  font-size: 14px;
  padding: 8px 2px;
}
.evidence-list,
.kp-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.evidence-row {
  width: 100%;
  display: flex;
  gap: 10px;
  align-items: center;
  padding: 8px 6px;
  border: none;
  border-bottom: 1px solid var(--border, #e5e7eb);
  background: transparent;
  cursor: pointer;
  text-align: left;
  color: inherit;
  font-size: 13px;
}
.evidence-row:hover {
  background: var(--bg, #fafafa);
}
.evidence-detail {
  font-size: 14px;
}
.evidence-meta {
  display: flex;
  gap: 8px;
  align-items: center;
  margin: 12px 0 8px;
  flex-wrap: wrap;
}
.review-tabs {
  display: flex;
  gap: 8px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}
.review-tab {
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid var(--border, #e5e7eb);
  background: transparent;
  cursor: pointer;
  font-size: 13px;
  color: inherit;
}
.review-tab.active {
  background: var(--primary, #4f46e5);
  border-color: var(--primary, #4f46e5);
  color: #fff;
}
.kp-item {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 6px;
  border-bottom: 1px solid var(--border, #e5e7eb);
  flex-wrap: wrap;
}
.kp-title {
  font-size: 14px;
  font-weight: 500;
}
.kp-meta {
  display: flex;
  gap: 6px;
  margin-top: 6px;
  flex-wrap: wrap;
}
.kp-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}
.tca-select {
  padding: 7px 10px;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  font-size: 13px;
  background: var(--bg, #fff);
  color: inherit;
}
.tca-btn {
  padding: 9px 16px;
  border-radius: 8px;
  border: none;
  background: var(--primary, #4f46e5);
  color: #fff;
  font-size: 14px;
  cursor: pointer;
}
.tca-btn-ghost {
  background: transparent;
  color: var(--primary, #4f46e5);
  border: 1px solid var(--primary, #4f46e5);
  padding: 7px 12px;
  font-size: 13px;
}
</style>
