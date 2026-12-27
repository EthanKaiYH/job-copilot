<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { notifyError, skillsApi } from '../../api'
import { useChatStore } from '../../stores/chat'
import { useConversationStore } from '../../stores/conversation'
import { useResumeStore } from '../../stores/resume'
import AppIcon from '../shell/AppIcon.vue'
import PlusMenu from './PlusMenu.vue'
import SkillMenu from './SkillMenu.vue'

const props = defineProps({
  // hero：空态居中；docked：有消息后贴底。
  // 同一实例只换 CSS 位置，不能用 v-if 渲染两份——否则首条消息发出时
  // 组件重挂载，会丢输入内容、焦点和待发送图片。
  variant: { type: String, default: 'docked' },
})
const emit = defineEmits(['open-panel'])

const chat = useChatStore()
const conv = useConversationStore()
const resume = useResumeStore()

const text = ref('')
const fileInput = ref(null)
const uploading = ref(false)
const plusOpen = ref(false)
const plusWrap = ref(null)
const ta = ref(null)

// 拖拽上传：文件拖到输入框上时高亮，松手走与"添加照片和文件"相同的上传流程。
// dragenter / dragleave 会在输入框内的子元素之间来回触发，所以用计数器判断"真正离开"
let dragDepth = 0
const dragOver = ref(false)

// 技能面板：清单来自后端（只含可选的 5 个，interview / make-resume 由模块承接）
const skills = ref([])
const skillOpen = ref(false)
const skillIndex = ref(0)
const selectedSkill = ref(null)
const skillLoading = ref(false)

// project-guide 一次会产出导学 + 面经两份长文件（实测单次请求 278 秒、1.9 万输出
// token）。让用户在发送前选清楚范围，单次生成量就能减半；服务端按这个值在
// 技能指南里写死"只出哪一份"。其他技能不显示这个控件。
const SKILL_SCOPE_OPTIONS = [
  { value: 'guide', label: '导学', hint: '只生成导学-{简称}.md' },
  { value: 'interview', label: '面经', hint: '只生成面经-{简称}.md' },
  { value: 'both', label: '两份', hint: '导学和面经都生成，耗时约为单份的两倍' },
]
const skillOption = ref('both')
const isProjectGuide = computed(() => selectedSkill.value?.name === 'project-guide')
// 自动弹一次：只在本标签页首次聚焦空输入框时弹。
// 用 sessionStorage 而不是 localStorage——永久记住等于让这个入口消失
const hintSeen = ref(sessionStorage.getItem('jc_skill_hint_seen') === '1')

// 图片进"待发附件"，简历文档进会话级资料库——同一个入口，按类型分流
const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp']
const DOC_EXTS = /\.(pdf|docx|txt)$/i
const FILE_ACCEPT = 'image/png,image/jpeg,image/webp,.pdf,.docx,.txt'
const MAX_IMAGE_SIZE = 10 * 1024 * 1024 // 10MB
const MAX_DOC_SIZE = 20 * 1024 * 1024 // 20MB

const DOC_STATE = {
  uploading: '上传中',
  parsed: '索引中',
  pending: '索引中',
  indexed: '已加入资料库',
  failed: '上传失败',
}

function docState(doc) {
  return DOC_STATE[doc.status] || doc.status
}

const canSend = computed(() => Boolean(text.value.trim() || chat.pendingImages.length) && !uploading.value)

// 只读会话（演示样本）：服务端在列表项与详情上按当前身份算好了 readonly，
// 这里只做展示层降级——真正的拦截在后端，前端挡一道只是为了不让用户白点
const readonly = computed(() => conv.currentReadonly)

async function startOwn() {
  try {
    // 新建并选中：Workspace 的 watch 会跟着清空消息区与各模块状态
    await conv.create()
  } catch (err) {
    notifyError(err)
  }
}

function autosize() {
  const el = ta.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, 200)}px`
}

async function send() {
  const query = text.value
  if (!query.trim() && !chat.pendingImages.length) {
    ElMessage.warning('请输入问题或上传图片')
    return
  }
  // 运行中：文字变成追加指令，走当前任务队列，不新建第二条流
  if (chat.sending) {
    if (!chat.runId) {
      ElMessage.warning('当前回答不支持中途追加，请等它结束或先停止')
      return
    }
    if (chat.pendingImages.length) {
      ElMessage.warning('生成中不能追加图片，等这一轮结束再发')
      return
    }
    text.value = ''
    await nextTick()
    autosize()
    try {
      await chat.sendSteering(query)
    } catch (err) {
      // 服务端没收到：内容交还输入框，别让用户重打一遍
      text.value = query
      await nextTick()
      autosize()
      notifyError(err)
    }
    ta.value?.focus()
    return
  }
  text.value = ''
  await nextTick()
  autosize()
  try {
    await chat.sendStream(query, {
      skill: selectedSkill.value?.name || '',
      skillOption: isProjectGuide.value ? skillOption.value : '',
    })
  } catch (err) {
    notifyError(err)
  }
  ta.value?.focus()
}

function onKeydown(e) {
  // 技能面板打开时焦点仍在 textarea，方向键/回车先给面板
  if (skillOpen.value) {
    const total = skills.value.length
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault()
      if (total) {
        const step = e.key === 'ArrowDown' ? 1 : -1
        skillIndex.value = (skillIndex.value + step + total) % total
      }
      return
    }
    if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault()
      pickSkill(skills.value[skillIndex.value])
      return
    }
    if (e.key === 'Escape') {
      e.preventDefault()
      skillOpen.value = false
      return
    }
  }
  if (e.key === 'Escape' && plusOpen.value) {
    plusOpen.value = false
    return
  }
  // 中文输入法：候选词确认的 Enter 带 isComposing（部分浏览器是 keyCode 229），
  // 不能当成"发送"，否则打"项目经理"时会先把半截话发出去。
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault()
    send()
  }
}

function togglePlus() {
  plusOpen.value = !plusOpen.value
}

// ---- 技能面板 ----

async function loadSkills() {
  if (skills.value.length || skillLoading.value) return
  skillLoading.value = true
  try {
    const res = await skillsApi.list()
    skills.value = res.data?.skills || []
  } catch (err) {
    // 清单拉不到不该挡住输入，关掉面板让用户继续打字
    notifyError(err)
    skillOpen.value = false
  } finally {
    skillLoading.value = false
  }
}

async function openSkillMenu() {
  plusOpen.value = false
  skillOpen.value = true
  await loadSkills()
  // 高亮停在已选技能上；没选过就停在第一项
  const index = selectedSkill.value
    ? skills.value.findIndex((item) => item.name === selectedSkill.value.name)
    : 0
  skillIndex.value = index > 0 ? index : 0
}

function pickSkill(item) {
  if (!item) return
  selectedSkill.value = item
  // 换技能时把范围重置回默认，避免上一个技能的选项残留到下一个技能
  skillOption.value = 'both'
  skillOpen.value = false
  ta.value?.focus()
}

function clearSkill() {
  selectedSkill.value = null
  skillOption.value = 'both'
}

function onOpenSkills() {
  plusOpen.value = false
  openSkillMenu()
}

function onFocus() {
  // 只在"空输入 + 还没选技能 + 本页还没弹过"时自动露一次，
  // 否则每写一句话都弹菜单，反而挡住消息区
  if (hintSeen.value || skillOpen.value || selectedSkill.value || text.value.trim()) return
  hintSeen.value = true
  sessionStorage.setItem('jc_skill_hint_seen', '1')
  openSkillMenu()
}

// 外部视图（JD 分析卡片）带技能与草稿进来：挂技能 chip、填好输入框、聚焦
async function applyPreset(preset) {
  if (!preset) return
  await loadSkills()
  const name = preset.skill || ''
  selectedSkill.value = name
    ? skills.value.find((item) => item.name === name) || { name, title: name }
    : null
  if (preset.text) {
    text.value = preset.text
    await nextTick()
    autosize()
  }
  ta.value?.focus()
}

watch(
  () => chat.composerPreset,
  (preset) => {
    if (!preset) return
    chat.composerPreset = null
    applyPreset(preset)
  }
)

function onInput() {
  autosize()
  // 恰好输入 "/" 才唤起（"and/or" 这种不会命中），顺手把 "/" 吃掉
  if (text.value === '/') {
    text.value = ''
    nextTick(autosize)
    openSkillMenu()
  }
}

function onDocMousedown(e) {
  if (!plusOpen.value && !skillOpen.value) return
  if (plusWrap.value && !plusWrap.value.contains(e.target)) {
    plusOpen.value = false
    skillOpen.value = false
  }
}

onMounted(() => {
  document.addEventListener('mousedown', onDocMousedown)
  document.addEventListener('dragover', onDocDragOver)
  document.addEventListener('drop', onDocDrop)
  autosize()
  // 从 JD 分析卡片跳过来时 Composer 刚挂载，watch 还没生效，这里补一次
  if (chat.composerPreset) {
    const preset = chat.composerPreset
    chat.composerPreset = null
    applyPreset(preset)
  }
})
onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocMousedown)
  document.removeEventListener('dragover', onDocDragOver)
  document.removeEventListener('drop', onDocDrop)
})
watch(() => chat.pendingImages.length, () => nextTick(autosize))

function pickFiles() {
  fileInput.value.click()
}

async function onFilesChange(e) {
  const files = [...e.target.files]
  e.target.value = ''
  if (files.length) await addFiles(files)
}

// 文件选择器与拖拽共用：校验 → 图片进待发附件、文档进会话资料库
async function addFiles(files) {
  if (!files.length) return
  // 文档要串行解析建索引，两批同时进来会互相抢 CPU；与"添加"按钮的上传态保持一致
  if (uploading.value) {
    ElMessage.warning('正在上传，等这一批完成后再添加')
    return
  }

  // 空文件/超限前端直接拦截，不发请求
  const images = []
  const docs = []
  for (const file of files) {
    if (IMAGE_TYPES.includes(file.type)) {
      if (file.size === 0) ElMessage.warning(`「${file.name}」是空文件，已跳过`)
      else if (file.size > MAX_IMAGE_SIZE) ElMessage.warning(`「${file.name}」超过 10MB 上限，已跳过`)
      else images.push(file)
    } else if (DOC_EXTS.test(file.name)) {
      if (file.size === 0) ElMessage.warning(`「${file.name}」是空文件，已跳过`)
      else if (file.size > MAX_DOC_SIZE) ElMessage.warning(`「${file.name}」超过 20MB 上限，已跳过`)
      else docs.push(file)
    } else {
      ElMessage.warning(`「${file.name}」格式不支持，可上传图片或 PDF / Word / txt`)
    }
  }
  if (!images.length && !docs.length) return

  uploading.value = true
  try {
    // 图片和文档都挂在会话下：空态直接传会 400，这里先建会话
    if (!conv.currentId) await conv.create()

    // 多图并行；单张失败只提示该张，不影响其余
    await Promise.all(images.map((file) => chat.uploadImage(file).catch((err) => notifyError(err))))

    // 简历串行：一次上传要解析并重建索引，并行只会互相抢 CPU
    let uploaded = 0
    for (const file of docs) {
      try {
        await chat.uploadDoc(file)
        uploaded += 1
      } catch (err) {
        notifyError(err, `「${file.name}」上传失败`)
      }
    }
    if (uploaded) {
      // 资料库抽屉与简历版本都读会话 detail，这里同步一次；
      // 正在流式生成时不刷新，避免把半截回答覆盖掉
      if (!chat.sending) await conv.refreshDetail().catch(() => {})
      // 空态上传时服务端会把会话标题改成文档名，标题在列表数据里，得单独刷
      conv.loadList().catch(() => {})
      resume.load(conv.currentId).catch(() => {})
    }
  } catch (err) {
    notifyError(err)
  } finally {
    uploading.value = false
    await nextTick()
    autosize()
  }
}

// ---- 拖拽 ----

function dragHasFiles(e) {
  return Array.from(e.dataTransfer?.types || []).includes('Files')
}

function onDragEnter(e) {
  // 只接管文件拖拽；把选中的文字拖进输入框仍走浏览器原生行为
  if (!dragHasFiles(e)) return
  e.preventDefault()
  dragDepth += 1
  dragOver.value = true
}

function onDragOver(e) {
  if (!dragHasFiles(e)) return
  e.preventDefault()
  e.dataTransfer.dropEffect = 'copy'
}

function onDragLeave(e) {
  if (!dragOver.value) return
  dragDepth -= 1
  // relatedTarget 为 null 说明已经离开窗口，子元素之间的计数不可信，直接清零
  if (e.relatedTarget === null) dragDepth = 0
  if (dragDepth <= 0) {
    dragDepth = 0
    dragOver.value = false
  }
}

function onDrop(e) {
  if (!dragHasFiles(e)) return
  e.preventDefault()
  // 已命中输入框：不让文档级的兜底再弹"请拖到输入框"的提示
  e.stopPropagation()
  dragDepth = 0
  dragOver.value = false
  addFiles(Array.from(e.dataTransfer?.files || []))
}

// 文件拖到输入框之外：拦掉浏览器默认的"打开文件"（否则整页会被替换），
// 并提示一句，免得用户以为文件已经加上了
function onDocDragOver(e) {
  if (dragHasFiles(e)) e.preventDefault()
}

function onDocDrop(e) {
  if (!dragHasFiles(e)) return
  e.preventDefault()
  dragDepth = 0
  dragOver.value = false
  if (!readonly.value) ElMessage.info('请把文件拖到输入框里')
}
</script>

<template>
  <div class="composer" :class="`composer--${props.variant}`">
    <!-- 只读会话换成引导条而不是灰掉的输入框：
         灰输入框会让人反复尝试，一条"这是演示 + 去哪开始"更省事 -->
    <div v-if="readonly" class="composer-shell composer-readonly">
      <div class="readonly-copy">
        <span class="readonly-title">演示对话 · 只读</span>
        <span class="readonly-hint">可以翻看完整流程，想自己试请新建一个对话</span>
      </div>
      <button class="readonly-cta" @click="startOwn">开始我自己的对话</button>
    </div>

    <div
      v-else
      ref="plusWrap"
      class="composer-shell"
      :class="{ 'is-dragover': dragOver }"
      @dragenter="onDragEnter"
      @dragover="onDragOver"
      @dragleave="onDragLeave"
      @drop="onDrop"
    >
      <!-- 文件拖到框上时盖住输入区，提示松手即可添加 -->
      <div v-if="dragOver" class="composer-drop-hint">
        <AppIcon name="upload" :size="18" />
        <span>松开即可添加文件</span>
      </div>

      <PlusMenu
        v-if="plusOpen"
        @close="plusOpen = false"
        @pick-image="pickFiles"
        @open-docs="emit('open-panel', 'docs')"
        @open-kb="emit('open-panel', 'kb')"
        @open-skills="onOpenSkills"
      />

      <SkillMenu
        v-if="skillOpen"
        :skills="skills"
        :active-index="skillIndex"
        @pick="pickSkill"
        @close="skillOpen = false"
      />

      <div v-if="chat.pendingImages.length || chat.pendingDocs.length" class="composer-attach">
        <div v-for="(img, i) in chat.pendingImages" :key="img.url" class="attach-thumb">
          <img :src="img.url" alt="待发送图片" />
          <button class="attach-remove" title="移除" @click="chat.removeImage(i)">
            <AppIcon name="close" :size="11" />
          </button>
        </div>

        <div
          v-for="(doc, i) in chat.pendingDocs"
          :key="doc.key"
          class="attach-file"
          :class="{ 'is-failed': doc.status === 'failed' }"
          :title="doc.status === 'failed' ? '上传失败，可移除后重试' : '点击查看资料库'"
          @click="emit('open-panel', 'docs')"
        >
          <AppIcon name="file" :size="15" class="attach-file-icon" />
          <span class="attach-file-name">{{ doc.name }}</span>
          <span class="attach-file-state">{{ docState(doc) }}</span>
          <button class="attach-file-remove" title="从输入区移除（文件仍在资料库）" @click.stop="chat.dismissDoc(i)">
            <AppIcon name="close" :size="11" />
          </button>
        </div>
      </div>

      <!-- 选中技能后挂在输入框上方：发完保留，连续追问同一个技能是常态 -->
      <div v-if="selectedSkill" class="composer-skill">
        <AppIcon name="sparkle" :size="13" class="composer-skill-icon" />
        <span class="composer-skill-name">{{ selectedSkill.title }}</span>
        <!-- 产出范围：只在 project-guide 下出现，默认"两份"（等价于旧行为） -->
        <div v-if="isProjectGuide" class="composer-skill-scope" role="group" aria-label="生成范围">
          <button
            v-for="opt in SKILL_SCOPE_OPTIONS"
            :key="opt.value"
            type="button"
            class="scope-opt"
            :class="{ 'is-active': skillOption === opt.value }"
            :title="opt.hint"
            @click="skillOption = opt.value"
          >
            {{ opt.label }}
          </button>
        </div>
        <button class="composer-skill-remove" title="取消技能" @click="clearSkill">
          <AppIcon name="close" :size="11" />
        </button>
      </div>

      <div class="composer-row">
        <button
          class="composer-icon plus-btn"
          :class="{ 'is-open': plusOpen, 'is-busy': uploading }"
          title="添加照片和文件"
          @click="togglePlus"
        >
          <AppIcon name="plus" :size="20" />
        </button>

        <textarea
          ref="ta"
          v-model="text"
          class="composer-input"
          rows="1"
          placeholder="询问 Job Copilot，输入 / 选择技能"
          @input="onInput"
          @focus="onFocus"
          @keydown="onKeydown"
        />

        <input
          ref="fileInput"
          type="file"
          :accept="FILE_ACCEPT"
          multiple
          style="display: none"
          @change="onFilesChange"
        />

        <!-- 生成中打字要能发：有文字时显示发送键（追加指令），空输入时才显示停止 -->
        <button
          v-if="chat.sending && !text.trim()"
          class="composer-icon"
          title="停止生成"
          @click="chat.stopStreaming()"
        >
          <AppIcon name="stop" :size="15" />
        </button>
        <button v-else class="send-btn" :disabled="!canSend" :title="chat.sending ? '追加指令 (Enter)' : '发送 (Enter)'" @click="send">
          <AppIcon name="arrowUp" :size="18" />
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.composer-shell.is-dragover {
  border-color: var(--accent-terracotta);
  box-shadow: 0 0 0 3px rgba(217, 107, 67, 0.12);
}
.composer-drop-hint {
  position: absolute;
  inset: 0;
  z-index: 5;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  border-radius: inherit;
  background: rgba(255, 253, 250, 0.96);
  color: var(--text-primary);
  font-size: 14px;
  /* 不参与命中测试：拖拽事件仍落在下面的元素上，进出子元素的计数才不会被它打乱 */
  pointer-events: none;
}
</style>
