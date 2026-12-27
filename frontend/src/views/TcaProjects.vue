<script setup>
import { onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { tcaProjectApi, notifyError } from '../api'

// 知识地图项目管理（计划 §7.1）：创建 / 列表 / 删除。
// 扫描入口在项目行内跳转到 /tca/projects/:projectId/scan。

const router = useRouter()

const loading = ref(false)
const projects = ref([])

const createForm = reactive({ name: '', slug: '', source_type: 'zip' })
const creating = ref(false)

const SOURCE_TYPES = [
  { value: 'zip', label: 'ZIP 上传' },
  { value: 'url', label: '仓库 URL' },
]

async function load() {
  loading.value = true
  try {
    const res = await tcaProjectApi.list()
    projects.value = res.data.items || []
  } catch (err) {
    notifyError(err, '项目列表加载失败')
  } finally {
    loading.value = false
  }
}

async function create() {
  if (!createForm.name.trim() || !createForm.slug.trim()) {
    ElMessage.warning('请填写项目名称与 slug')
    return
  }
  creating.value = true
  try {
    const res = await tcaProjectApi.create({
      name: createForm.name.trim(),
      slug: createForm.slug.trim(),
      source_type: createForm.source_type,
    })
    ElMessage.success('项目已创建')
    createForm.name = ''
    createForm.slug = ''
    await load()
    router.push(`/tca/projects/${encodeURIComponent(res.data.project_id)}/scan`)
  } catch (err) {
    notifyError(err, '创建项目失败')
  } finally {
    creating.value = false
  }
}

async function remove(projectId, name) {
  try {
    await ElMessageBox.confirm(
      `确定删除项目「${name}」？其扫描数据、知识点与评估记录将一并删除，不可恢复。`,
      '删除确认',
      { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return // 用户取消
  }
  try {
    await tcaProjectApi.remove(projectId)
    ElMessage.success(`已删除项目「${name}」`)
    await load()
  } catch (err) {
    notifyError(err, '删除项目失败')
  }
}

function fmtDate(iso) {
  if (!iso) return '--'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '--' : d.toLocaleString('zh-CN')
}

onMounted(load)
</script>

<template>
  <div class="tca-page">
    <header class="tca-head">
      <div>
        <router-link class="tca-back" to="/">← 工作台</router-link>
        <h1>知识地图项目</h1>
        <p class="tca-sub">把个人项目变成可审计、可复习的知识地图（§7）</p>
      </div>
      <router-link class="tca-btn tca-btn-ghost" to="/tca/ledger">能力账本</router-link>
      <router-link class="tca-btn tca-btn-ghost" to="/tca/settings">设置</router-link>
    </header>

    <section class="tca-card">
      <h2>新建项目</h2>
      <div class="create-row">
        <input v-model="createForm.name" class="tca-input" placeholder="项目名称，如：电商中台" />
        <input v-model="createForm.slug" class="tca-input" placeholder="slug（字母数字连字符）" />
        <select v-model="createForm.source_type" class="tca-input tca-select">
          <option v-for="t in SOURCE_TYPES" :key="t.value" :value="t.value">{{ t.label }}</option>
        </select>
        <button class="tca-btn" :disabled="creating" @click="create">创建</button>
      </div>
    </section>

    <section class="tca-card">
      <div v-if="loading" class="tca-empty">加载中…</div>
      <div v-else-if="!projects.length" class="tca-empty">还没有项目，先创建一个</div>
      <table v-else class="tca-table">
        <thead>
          <tr>
            <th>名称</th>
            <th>slug</th>
            <th>来源</th>
            <th>扫描次数</th>
            <th>更新时间</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in projects" :key="p.project_id">
            <td>{{ p.name }}</td>
            <td class="tca-mono">{{ p.slug }}</td>
            <td>{{ p.source_type }}</td>
            <td>{{ p.scan_count }}</td>
            <td>{{ fmtDate(p.updated_at) }}</td>
            <td class="tca-row-actions">
              <router-link class="tca-btn tca-btn-ghost" :to="`/tca/projects/${encodeURIComponent(p.project_id)}/scan`">扫描</router-link>
              <router-link class="tca-btn tca-btn-ghost" :to="`/tca/projects/${encodeURIComponent(p.project_id)}/assess`">检测</router-link>
              <router-link class="tca-btn tca-btn-ghost" :to="`/tca/projects/${encodeURIComponent(p.project_id)}/train`">训练</router-link>
              <router-link class="tca-btn tca-btn-ghost" :to="`/tca/projects/${encodeURIComponent(p.project_id)}/interview`">压力面</router-link>
              <router-link class="tca-btn tca-btn-ghost" :to="`/tca/projects/${encodeURIComponent(p.project_id)}/ledger`">账本</router-link>
              <router-link class="tca-btn tca-btn-ghost" :to="`/tca/projects/${encodeURIComponent(p.project_id)}/collab`">协作</router-link>
              <button class="tca-btn tca-btn-danger" @click="remove(p.project_id, p.name)">删除</button>
            </td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>
</template>

<style scoped>
.tca-page {
  max-width: 960px;
  margin: 0 auto;
  padding: 28px 20px 60px;
}
.tca-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}
.tca-head h1 {
  margin: 0 0 4px;
  font-size: 22px;
}
.tca-back {
  display: inline-block;
  margin-bottom: 6px;
  color: #64748b;
  text-decoration: none;
  font-size: 13px;
}
.tca-sub {
  margin: 0 0 20px;
  color: var(--text-muted, #888);
  font-size: 13px;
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
.create-row {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}
.tca-input {
  flex: 1 1 160px;
  padding: 9px 12px;
  border: 1px solid var(--border, #e5e7eb);
  border-radius: 8px;
  font-size: 14px;
  background: var(--bg, #fff);
  color: inherit;
}
.tca-select {
  flex: 0 1 140px;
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
.tca-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.tca-btn-ghost {
  display: inline-block;
  background: transparent;
  color: var(--primary, #4f46e5);
  border: 1px solid var(--primary, #4f46e5);
  text-decoration: none;
  padding: 7px 12px;
}
.tca-btn-danger {
  background: transparent;
  color: #dc2626;
  border: 1px solid #fca5a5;
}
.tca-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 14px;
}
.tca-table th,
.tca-table td {
  text-align: left;
  padding: 10px 8px;
  border-bottom: 1px solid var(--border, #e5e7eb);
}
.tca-mono {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12.5px;
}
.tca-row-actions {
  display: flex;
  gap: 8px;
  white-space: nowrap;
}
.tca-empty {
  color: var(--text-muted, #888);
  font-size: 14px;
  padding: 8px 2px;
}
</style>
