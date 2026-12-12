<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { notifyError } from '../../api'
import { useAuthStore } from '../../stores/auth'
import { changeIdentity, useUserStore } from '../../stores/user'
import { useRouter } from 'vue-router'
import AppIcon from './AppIcon.vue'

const auth = useAuthStore()
const user = useUserStore()
const router = useRouter()

const menuOpen = ref(false)
const dialogVisible = ref(false)
const submitting = ref(false)
const form = reactive({ username: '', password: '' })

// 两种身份共用一个头像位：管理员优先显示（他同时也是访客），
// 其次注册用户，最后是没登录的默认图标
const initial = computed(() =>
  auth.isAdmin
    ? (auth.displayName || '管').trim().charAt(0).toUpperCase()
    : user.initial
)
const displayName = computed(() => {
  if (auth.isAdmin) return auth.displayName || '管理员'
  if (user.loggedIn) return user.displayName || user.username
  return '未登录'
})
const roleLabel = computed(() => {
  if (auth.isAdmin) return '管理员'
  if (user.loggedIn) return '已登录'
  return '点击登录'
})

function onTrigger() {
  menuOpen.value = !menuOpen.value
}

function openAdminDialog() {
  menuOpen.value = false
  form.username = ''
  form.password = ''
  dialogVisible.value = true
}

function goLogin() {
  menuOpen.value = false
  router.push('/login')
}

async function submit() {
  if (!form.username.trim() || !form.password) {
    ElMessage.warning('请输入用户名和密码')
    return
  }
  submitting.value = true
  try {
    const data = await auth.login(form.username.trim(), form.password)
    dialogVisible.value = false
    ElMessage.success(`欢迎，${data.username}`)
    changeIdentity()
  } catch (err) {
    notifyError(err, '登录失败')
  } finally {
    submitting.value = false
  }
}

async function logoutAdmin() {
  menuOpen.value = false
  auth.logout()
  ElMessage.success('已退出管理员身份')
  changeIdentity()
}

async function logoutUser() {
  menuOpen.value = false
  try {
    await user.logout()
    changeIdentity()
  } catch (err) {
    notifyError(err, '退出失败，请重试')
  }
}

function openStats() {
  menuOpen.value = false
  router.push('/admin')
}

function closeOnOutside() {
  menuOpen.value = false
}

onMounted(() => document.addEventListener('click', closeOnOutside))
onBeforeUnmount(() => document.removeEventListener('click', closeOnOutside))
</script>

<template>
  <div class="sidebar-footer" @click.stop>
    <!-- 管理员菜单 -->
    <div class="footer-menu" v-if="menuOpen && auth.isAdmin">
      <button class="footer-menu-item" @click="openStats">
        <AppIcon name="chart" :size="15" /> 运行监控
      </button>
      <button class="footer-menu-item" @click="logoutAdmin">
        <AppIcon name="logout" :size="15" /> 退出管理员
      </button>
    </div>

    <!-- 注册用户菜单 -->
    <div class="footer-menu" v-else-if="menuOpen && user.loggedIn">
      <div class="footer-menu-info">
        <span class="info-name">{{ user.displayName || user.username }}</span>
        <span class="info-sub">@{{ user.username }}</span>
      </div>
      <button class="footer-menu-item" @click="logoutUser">
        <AppIcon name="logout" :size="15" /> 退出登录
      </button>
    </div>

    <!-- 未登录：两个入口都要给。管理员入口只是多一次点击，
         换来的是普通用户不会误入一个"管理员登录"表单 -->
    <div class="footer-menu" v-else-if="menuOpen">
      <button class="footer-menu-item" @click="goLogin">
        <AppIcon name="user" :size="15" /> 登录 / 注册
      </button>
      <button class="footer-menu-item" @click="openAdminDialog">
        <AppIcon name="chart" :size="15" /> 管理员登录
      </button>
    </div>

    <button
      class="user-row"
      :title="auth.isAdmin ? '当前为管理员' : user.loggedIn ? '当前账号' : '点击登录或注册'"
      @click="onTrigger"
    >
      <span class="user-avatar">
        <template v-if="auth.isAdmin || user.loggedIn">{{ initial }}</template>
        <AppIcon v-else name="user" :size="15" />
      </span>
      <span class="user-meta">
        <span class="user-name">{{ displayName }}</span>
        <span class="user-role">{{ roleLabel }}</span>
      </span>
      <span class="user-more"><AppIcon name="more" :size="16" /></span>
    </button>

    <el-dialog v-model="dialogVisible" title="管理员登录" width="360px" append-to-body class="app-dialog">
      <el-form label-position="top" @submit.prevent>
        <el-form-item label="用户名">
          <el-input v-model="form.username" placeholder="管理员用户名" autocomplete="username" />
        </el-form-item>
        <el-form-item label="密码">
          <el-input
            v-model="form.password"
            type="password"
            show-password
            placeholder="管理员密码"
            autocomplete="current-password"
            @keyup.enter="submit"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="submit">登录</el-button>
      </template>
    </el-dialog>
  </div>
</template>
