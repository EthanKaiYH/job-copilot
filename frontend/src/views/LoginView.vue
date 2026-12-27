<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { notifyError } from '../api'
import { useAuthStore } from '../stores/auth'
import { changeIdentity, useUserStore } from '../stores/user'

const router = useRouter()
const user = useUserStore()
const auth = useAuthStore()

const mode = ref('login')
const submitting = ref(false)
const form = reactive({ username: '', password: '', confirm: '', nickname: '' })

// 管理员登录仍留在对话框里：他是站主，入口越少越好，不该和普通用户的注册流
// 出现在同一个表单里——那会让人以为"注册"也能注册出管理员。
const adminVisible = ref(false)
const adminSubmitting = ref(false)
const adminForm = reactive({ username: '', password: '' })

const secure = window.isSecureContext

const tip = computed(() =>
  mode.value === 'login'
    ? '登录后可以跨设备找回自己的会话与简历档案'
    : '用户名 3~32 位字母、数字或下划线；密码至少 8 位'
)

onMounted(async () => {
  await user.restore()
  if (user.loggedIn || auth.token) router.replace('/')
})

function switchMode(next) {
  if (submitting.value) return
  mode.value = next
  form.password = ''
  form.confirm = ''
}

async function submit() {
  if (!secure || submitting.value) return
  if (new TextEncoder().encode(form.password).length > 72) {
    ElMessage.warning('密码的 UTF-8 长度不能超过 72 字节')
    return
  }
  const username = form.username.trim()
  if (!username || !form.password) {
    ElMessage.warning('请输入用户名和密码')
    return
  }
  if (mode.value === 'register') {
    if (form.password !== form.confirm) {
      ElMessage.warning('两次输入的密码不一致')
      return
    }
    if (form.password.length < 8) {
      ElMessage.warning('密码至少 8 位')
      return
    }
  }

  submitting.value = true
  try {
    if (mode.value === 'login') {
      await user.login(username, form.password)
    } else {
      await user.register(username, form.password, form.nickname.trim())
    }
    ElMessage.success(mode.value === 'login' ? '登录成功' : '注册成功')
    changeIdentity()
  } catch (err) {
    notifyError(err, mode.value === 'login' ? '登录失败' : '注册失败')
  } finally {
    submitting.value = false
  }
}

async function submitAdmin() {
  if (!adminForm.username.trim() || !adminForm.password) {
    ElMessage.warning('请输入用户名和密码')
    return
  }
  adminSubmitting.value = true
  try {
    const data = await auth.login(adminForm.username.trim(), adminForm.password)
    adminVisible.value = false
    ElMessage.success(`欢迎，${data.username}`)
    changeIdentity()
  } catch (err) {
    notifyError(err, '管理员登录失败')
  } finally {
    adminSubmitting.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <div class="login-card">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true">J</span>
        <div class="brand-text">
          <span class="brand-name">Job Copilot</span>
          <span class="brand-sub">求职助手 Agent 平台</span>
        </div>
      </div>

      <div class="tabs">
        <button
          class="tab"
          :class="{ active: mode === 'login' }"
          type="button"
          @click="switchMode('login')"
        >
          登录
        </button>
        <button
          class="tab"
          :class="{ active: mode === 'register' }"
          type="button"
          @click="switchMode('register')"
        >
          注册
        </button>
      </div>

      <p class="tip" v-if="!secure">请通过 HTTPS 打开本站后登录或注册。</p>
      <p class="tip" v-else>{{ tip }}。登录或注册后，当前浏览器里的匿名会话将转入该账号。</p>

      <form v-if="secure" class="form" @submit.prevent="submit">
        <label class="field">
          <span class="field-label">用户名</span>
          <input
            v-model="form.username"
            class="input"
            type="text"
            autocomplete="username"
            maxlength="32"
            placeholder="请输入用户名"
          />
        </label>

        <label v-if="mode === 'register'" class="field">
          <span class="field-label">昵称<span class="opt">（选填）</span></span>
          <input
            v-model="form.nickname"
            class="input"
            type="text"
            autocomplete="nickname" maxlength="32"
            placeholder="展示用，留空则用用户名"
          />
        </label>

        <label class="field">
          <span class="field-label">密码</span>
          <input
            v-model="form.password"
            class="input"
            type="password"
            maxlength="64"
            :autocomplete="mode === 'login' ? 'current-password' : 'new-password'"
            placeholder="请输入密码"
          />
        </label>

        <label v-if="mode === 'register'" class="field">
          <span class="field-label">确认密码</span>
          <input
            v-model="form.confirm"
            class="input"
            type="password"
            autocomplete="new-password"
            placeholder="请再次输入密码"
          />
        </label>

        <button class="submit" type="submit" :disabled="submitting">
          {{ submitting ? '处理中…' : mode === 'login' ? '登录' : '注册并登录' }}
        </button>
      </form>

      <div class="foot">
        <button class="link" v-if="secure" type="button" @click="adminVisible = true">管理员登录</button>
        <button class="link" type="button" @click="router.push('/')">先随便看看</button>
      </div>
    </div>

    <el-dialog v-model="adminVisible" title="管理员登录" width="360px" append-to-body class="app-dialog">
      <el-form label-position="top" @submit.prevent>
        <el-form-item label="用户名">
          <el-input v-model="adminForm.username" placeholder="管理员用户名" autocomplete="username" />
        </el-form-item>
        <el-form-item label="密码">
          <el-input
            v-model="adminForm.password"
            type="password"
            show-password
            placeholder="管理员密码"
            autocomplete="current-password"
            @keyup.enter="submitAdmin"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="adminVisible = false">取消</el-button>
        <el-button type="primary" :loading="adminSubmitting" @click="submitAdmin">登录</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.login-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--sidebar-bg);
}

.login-card {
  width: 100%;
  max-width: 400px;
  background: var(--bg-card);
  border: 1px solid var(--border-sand);
  border-radius: 16px;
  padding: 32px;
  box-shadow: var(--shadow-warm-md);
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 24px;
}

.brand-mark {
  display: grid;
  place-items: center;
  width: 38px;
  height: 38px;
  padding-bottom: 2px;
  border-radius: 11px;
  background: var(--accent-terracotta);
  color: var(--accent-fg);
  font-family: var(--font-serif);
  font-size: 21px;
  font-weight: 700;
  line-height: 1;
  box-shadow: var(--shadow-warm-sm);
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}

.brand-name {
  font-size: 17px;
  font-weight: 600;
  color: var(--text-1);
}

.brand-sub {
  font-size: 12px;
  color: var(--text-3);
}

.tabs {
  display: flex;
  gap: 4px;
  padding: 4px;
  background: var(--surface-sunken);
  border-radius: 10px;
}

.tab {
  flex: 1;
  height: 34px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--text-2);
  font-size: 14px;
  font-family: var(--font-sans);
  cursor: pointer;
}

.tab.active {
  background: var(--bg-card);
  color: var(--text-primary);
  font-weight: 600;
  box-shadow: var(--shadow-warm-sm);
}

.tip {
  margin: 12px 0 20px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-3);
}

.form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field-label {
  font-size: 13px;
  color: var(--text-2);
}

.opt {
  color: var(--text-3);
}

.input {
  height: 38px;
  padding: 0 12px;
  border: 1px solid var(--line-strong);
  border-radius: 10px;
  background: var(--surface-1);
  color: var(--text-1);
  font-size: 14px;
  font-family: var(--font-sans);
  outline: none;
}

.input:focus {
  border-color: var(--text-1);
}

.submit {
  height: 40px;
  margin-top: 6px;
  border: none;
  border-radius: 10px;
  background: var(--accent);
  color: var(--accent-fg);
  font-size: 14px;
  font-weight: 600;
  font-family: var(--font-sans);
  cursor: pointer;
}

.submit:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.foot {
  display: flex;
  justify-content: space-between;
  margin-top: 18px;
}

.link {
  border: none;
  background: none;
  padding: 0;
  color: var(--text-3);
  font-size: 12px;
  font-family: var(--font-sans);
  cursor: pointer;
}

.link:hover {
  color: var(--text-1);
  text-decoration: underline;
}
</style>
