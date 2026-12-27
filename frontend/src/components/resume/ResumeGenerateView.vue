<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { notifyError } from '../../api'
import { downloadGeneratedFile } from '../../api/generatedFiles'
import { useResumeGenStore } from '../../stores/resumeGen'
import { useConversationStore } from '../../stores/conversation'
import { useUiStore } from '../../stores/ui'

// 主区简历预览：左（上）是 A4 预览，顶部是操作栏与风险提示。
// 预览用 iframe srcdoc 而不是 src 指向下载路由：/conversation/file/* 一律按
// attachment 下发（防托管内容在本站域内被渲染），塞进 iframe 会变成下载。
const gen = useResumeGenStore()
const conv = useConversationStore()
const ui = useUiStore()

const frame = ref(null)
const frameHeight = ref(1123)

const warnings = computed(() => gen.warnings)
const missing = computed(() => gen.missing)
const stages = computed(() => gen.result?.stages || {})

// 打开的版本由 activeNodeId 决定：从消息卡片、侧栏树点进来都落到同一个入口，
// 刷新页面后仍是同一版（P1 时结果只在内存里，刷新即丢）。
async function syncFromRoute() {
  const id = conv.activeNodeId
  if (!id) return
  try {
    await gen.open(id)
  } catch {
    /* 错误提示已由 store 处理 */
  }
}
onMounted(syncFromRoute)
watch(() => conv.activeNodeId, syncFromRoute)

function onFrameLoad() {
  const doc = frame.value?.contentDocument
  if (!doc) return
  const height = Math.max(
    doc.documentElement?.scrollHeight || 0,
    doc.body?.scrollHeight || 0
  )
  if (height > 0) frameHeight.value = height
}

function onPrint() {
  // 示例态也挡一层：按钮已 disabled，这里防的是键盘/脚本触发
  if (!gen.hasResult) return
  const win = frame.value?.contentWindow
  if (!win) return
  win.focus()
  win.print()
}

function onDownload() {
  // 示例模板不提供下载：带示例内容的 HTML 一旦落到本地，很容易被当成成品直接投递
  if (!gen.hasResult) return
  const url = gen.result?.html_url
  if (!url) return
  downloadGeneratedFile(url, gen.result.filename).catch(notifyError)
}

async function onShowTemplate() {
  await gen.showTemplate()
}

async function onRegenerate() {
  try {
    const res = await gen.generate(conv.currentId)
    // 生成的是新一版，把当前节点指向它，否则下次刷新会回到旧版
    conv.selectNode('resume', conv.currentId, res.generation_id)
    ElMessage.success(`已生成第 ${res.version} 版`)
  } catch {
    /* 错误提示已由 store 处理 */
  }
}

// 补字段重渲染：0 次 LLM，只做字段赋值 + 重新套模板。
// 认不出的字段由后端返回 ignored_fields，不猜、不乱填。
const fillVisible = ref(false)
const fillValues = ref({})

const photoInput = ref(null)
const photoTarget = ref('dialog')

function isPhotoLabel(label) {
  return /照片|头像|相片/.test(label)
}

function openFill() {
  const next = {}
  for (const label of missing.value) next[label] = ''
  fillValues.value = next
  fillVisible.value = true
}

// 照片走文件选择而不是文本框：模板里是 26mm×36mm 的 <img src>，用户没法自己填 data URI。
// 入口有两个——补字段弹窗里的那一行，以及工具栏的「上传照片」（照片没被列为缺口时也能加）。
function pickPhoto(target) {
  photoTarget.value = target
  photoInput.value?.click()
}

function shrinkPhoto(file) {
  // 缩到 300×400 再转 JPEG：模板里照片只有 26mm×36mm，再大就是把 data_json 撑爆。
  // 后端把照片存在 TEXT(64KB) 的 data_json 里，整份 JSON 要压在这个限额内，
  // 所以单给照片留 45k（约 33KB 图），剩下的是正文。
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file)
    const img = new Image()
    img.onload = () => {
      const scale = Math.min(1, 300 / img.width, 400 / img.height)
      const canvas = document.createElement('canvas')
      canvas.width = Math.max(1, Math.round(img.width * scale))
      canvas.height = Math.max(1, Math.round(img.height * scale))
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height)
      URL.revokeObjectURL(url)
      for (const quality of [0.86, 0.76, 0.66, 0.55, 0.4]) {
        const dataUrl = canvas.toDataURL('image/jpeg', quality)
        if (dataUrl.length <= 45000) {
          resolve(dataUrl)
          return
        }
      }
      reject(new Error('too large'))
    }
    img.onerror = () => {
      URL.revokeObjectURL(url)
      reject(new Error('decode failed'))
    }
    img.src = url
  })
}

async function onPhotoPicked(event) {
  const file = event.target.files?.[0]
  event.target.value = '' // 同一个文件再选一次也要能触发 change
  if (!file) return
  if (!file.type.startsWith('image/')) {
    ElMessage.warning('请选择图片文件')
    return
  }
  if (file.size > 8 * 1024 * 1024) {
    ElMessage.warning('图片不要超过 8MB')
    return
  }
  let dataUrl = ''
  try {
    dataUrl = await shrinkPhoto(file)
  } catch {
    ElMessage.error('这张图片处理失败，换一张试试')
    return
  }
  if (photoTarget.value === 'dialog') {
    const key = Object.keys(fillValues.value).find(isPhotoLabel) || '照片'
    fillValues.value[key] = dataUrl
    return
  }
  try {
    const res = await gen.regenerate({ 照片: dataUrl })
    conv.selectNode('resume', conv.currentId, res.generation_id)
    if ((res.ignored_fields || []).length) {
      ElMessage.warning('照片没能写入，换一张图片试试')
    } else {
      ElMessage.success(`已生成第 ${res.version} 版`)
    }
  } catch {
    /* 错误提示已由 store 处理 */
  }
}

async function onFillSubmit() {
  const extra = {}
  for (const [key, value] of Object.entries(fillValues.value)) {
    const v = String(value || '').trim()
    if (v) extra[key] = v
  }
  if (!Object.keys(extra).length) {
    ElMessage.warning('请至少填写一项')
    return
  }
  try {
    const res = await gen.regenerate(extra)
    fillVisible.value = false
    conv.selectNode('resume', conv.currentId, res.generation_id)
    const ignored = res.ignored_fields || []
    ElMessage.success(
      ignored.length
        ? `已生成第 ${res.version} 版；${ignored.join('、')} 需手动编辑`
        : `已生成第 ${res.version} 版`
    )
  } catch {
    /* 错误提示已由 store 处理 */
  }
}
</script>

<template>
  <div class="rgen">
    <header class="rgen-head">
      <span class="rgen-title">
        简历预览
        <span v-if="gen.version" class="version-chip">第 {{ gen.version }} 版</span>
        <span v-if="stages.total" class="time-hint">生成耗时 {{ stages.total }}s</span>
        <span v-else-if="gen.opening" class="time-hint">加载中…</span>
      </span>
      <span class="head-actions">
        <!-- 示例态没有"上一版"可重新生成，按钮语义也不成立，直接不显示 -->
        <el-button
          v-if="!gen.showingTemplate"
          size="small"
          :loading="gen.loading"
          @click="onRegenerate"
        >
          重新生成一版
        </el-button>
        <!-- 照片不在缺口里时也能补：模型不一定把照片判成 missing，但用户想加就能加 -->
        <el-button
          v-if="gen.hasResult"
          size="small"
          :loading="gen.regenerating"
          @click="pickPhoto('direct')"
        >
          上传照片
        </el-button>
        <!-- 示例态不给导出入口：一份带示例内容的 HTML 落到本地，
             很容易被当成成品直接投出去。黄条里已说明原因。 -->
        <el-button v-if="gen.hasResult" size="small" @click="onDownload">下载 HTML</el-button>
        <el-button v-if="gen.hasResult" size="small" type="primary" @click="onPrint">
          打印 / 存为 PDF
        </el-button>
        <el-button size="small" text @click="ui.goTab('rag')">返回会话</el-button>
      </span>
    </header>

    <div class="rgen-scroll">
      <!-- 示例态：黄色警示条必须在最上面，位置比任何正文都靠前 -->
      <div v-if="gen.showingTemplate" class="notice notice--sample">
        <div class="notice-title">这是示例简历，不是你自己的经历</div>
        <div>
          {{ gen.templateNote || '示例内容只用于展示版式和写法，不能直接投递。' }}
          正式简历请上传简历文件，或直接在对话里说明你的学校、实习、项目和技能。
        </div>
        <div class="notice-actions">
          <el-button size="small" @click="gen.clearTemplate()">关闭示例</el-button>
        </div>
      </div>

      <div v-if="warnings.length" class="notice notice--warn">
        <div class="notice-title">以下内容无法在简历原文中找到出处，投递前请逐条核对</div>
        <ul>
          <li v-for="(w, i) in warnings" :key="i">{{ w }}</li>
        </ul>
      </div>

      <div v-if="missing.length" class="notice notice--info">
        <div class="notice-title">素材里缺这些信息（正文已用【待补】标出）</div>
        <div class="notice-tags">
          <span v-for="(m, i) in missing" :key="i" class="tag">{{ m }}</span>
        </div>
        <el-button
          size="small"
          class="fill-btn"
          :loading="gen.regenerating"
          @click="openFill"
        >
          补上这些字段再出一版
        </el-button>
      </div>

      <div v-if="gen.displayHtml" class="paper">
        <iframe
          ref="frame"
          class="paper-frame"
          :style="{ height: frameHeight + 'px' }"
          :srcdoc="gen.displayHtml"
          :title="gen.showingTemplate ? '简历模板示例' : '简历预览'"
          @load="onFrameLoad"
        ></iframe>
      </div>
      <div v-else class="empty">
        <p>还没有生成简历。</p>
        <p class="empty-hint">
          从「简历优化 → AI 简历生成」开始；生成后会基于当前会话里的简历与 JD 分析产出 A4 简历。
        </p>
        <el-button
          class="empty-btn"
          size="small"
          :loading="gen.templateLoading"
          @click="onShowTemplate"
        >
          先看看模板长什么样
        </el-button>
        <p class="empty-hint empty-hint--sub">示例内容仅供参考，不会被当成你的简历保存。</p>
      </div>
    </div>

    <el-dialog v-model="fillVisible" title="补上缺失字段" width="440px">
      <div class="fill-form">
        <div v-for="(_, label) in fillValues" :key="label" class="fill-row">
          <span class="fill-label">{{ label }}</span>
          <span v-if="isPhotoLabel(label)" class="fill-photo">
            <img v-if="fillValues[label]" :src="fillValues[label]" alt="" class="fill-photo-thumb" />
            <el-button size="small" @click="pickPhoto('dialog')">
              {{ fillValues[label] ? '重新选择' : '选择图片' }}
            </el-button>
            <el-button v-if="fillValues[label]" size="small" text @click="fillValues[label] = ''">
              移除
            </el-button>
          </span>
          <el-input v-else v-model="fillValues[label]" size="small" placeholder="留空则不填" />
        </div>
      </div>
      <p class="fill-tip">
        可自动填入：姓名、学校、专业、学历、毕业时间、手机、邮箱、城市、目标岗位、照片。
        其余字段会在生成后提示「需手动编辑」。
      </p>
      <template #footer>
        <el-button size="small" @click="fillVisible = false">取消</el-button>
        <el-button size="small" type="primary" :loading="gen.regenerating" @click="onFillSubmit">
          生成新一版
        </el-button>
      </template>
    </el-dialog>

    <input
      ref="photoInput"
      type="file"
      accept="image/png,image/jpeg,image/webp"
      class="photo-input"
      @change="onPhotoPicked"
    />
  </div>
</template>

<style scoped>
.rgen {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
  width: 100%;
  max-width: 900px;
  margin: 0 auto;
}
.rgen-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 0 8px 10px;
  border-bottom: 1px solid var(--border-sand);
  font-size: 14px;
  font-weight: 600;
}
.rgen-title {
  white-space: nowrap;
}
.time-hint {
  font-weight: 400;
  font-size: 12px;
  color: var(--text-secondary);
  margin-left: 8px;
}
.version-chip {
  margin-left: 8px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  color: var(--text-secondary);
  background: var(--bg-muted);
}
.head-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.rgen-scroll {
  flex: 1;
  overflow-y: auto;
  padding: 14px 8px 24px;
}

.notice {
  border-radius: 6px;
  padding: 10px 12px;
  margin-bottom: 12px;
  font-size: 13px;
  line-height: 1.6;
}
.notice--warn {
  background: var(--warn-bg);
  border: 1px solid var(--warn-line);
  color: #8A5A24;
}
/* 示例态用更重的陶土橘：它是"别投这份"的阻断提示，不是普通提醒 */
.notice--sample {
  background: var(--diff-before-bg);
  border: 1px solid var(--diff-before-border);
  border-left: 4px solid var(--accent-terracotta);
  color: #8A3E24;
}
.notice-actions {
  margin-top: 8px;
}
.notice--info {
  background: var(--bg-muted);
  border: 1px solid var(--border-sand);
  color: var(--text-secondary);
}
.notice-title {
  font-weight: 600;
  margin-bottom: 6px;
}
.notice ul {
  margin: 0;
  padding-left: 18px;
}
.notice-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.tag {
  background: var(--bg-card);
  border: 1px solid var(--border-sand-strong);
  border-radius: 6px;
  padding: 1px 6px;
  font-size: 12px;
  color: var(--text-primary);
}
.fill-btn {
  margin-top: 10px;
}
.fill-form {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.fill-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.fill-label {
  flex: none;
  width: 96px;
  font-size: 13px;
  color: var(--text-secondary);
  text-align: right;
}
.fill-tip {
  margin: 12px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}

/* 照片行：缩略图 + 按钮，宽度跟着输入框对齐 */
.fill-photo {
  flex: 1;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.fill-photo-thumb {
  width: 30px;
  height: 40px;
  object-fit: cover;
  border-radius: 3px;
  border: 1px solid var(--border-sand);
}

.photo-input {
  display: none;
}

/* 白纸：预览区底色用浅沙色，纸张带暖投影，模拟真实打印观感 */
.paper {
  background: var(--bg-muted);
  border-radius: 10px;
  padding: 16px;
  display: flex;
  justify-content: center;
}
.paper-frame {
  width: 100%;
  max-width: 794px;
  border: 0;
  background: #fff;
  box-shadow: var(--shadow-warm-md);
}

.empty {
  padding: 48px 16px;
  text-align: center;
  color: var(--text-secondary);
  font-size: 14px;
}
.empty-hint {
  font-size: 13px;
  color: var(--text-muted);
  margin-top: 8px;
}
.empty-btn {
  margin-top: 16px;
}
.empty-hint--sub {
  margin-top: 10px;
  font-size: 12px;
}
</style>
