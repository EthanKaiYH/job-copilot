import { defineStore } from 'pinia'
import { userApi } from '../api'

// 注册用户（站点使用者）的登录态。
//
// 与 stores/auth.js（管理员）刻意分成两个 store：
// - 管理员的 token 存 localStorage、每个请求带 X-Admin-Token，前端能自己判过期；
// - 用户的令牌是 HttpOnly Cookie，前端**读不到**，唯一真相来源是 /user/me。
// 合成一个 store 就得在同一处混用两种真相来源，任何一次改动都可能让
// "界面上显示已登录"和"服务端认为你没登录"错位——那正好是越权发生的位置。
export const useUserStore = defineStore('user', {
  state: () => ({
    // 启动恢复是否跑完。跑完之前不显示"未登录"，否则会闪一下再变成昵称
    ready: false,
    loggedIn: false,
    id: 0,
    username: '',
    nickname: '',
    displayName: '',
  }),
  getters: {
    initial: (s) => (s.displayName || '用').trim().charAt(0).toUpperCase(),
    roleLabel: (s) => (s.loggedIn ? '已登录' : '未登录'),
  },
  actions: {
    apply(data) {
      const loggedIn = data?.role === 'user'
      this.loggedIn = loggedIn
      this.id = loggedIn ? data.id || 0 : 0
      this.username = loggedIn ? data.username || '' : ''
      this.nickname = loggedIn ? data.nickname || '' : ''
      this.displayName = loggedIn ? data.display_name || data.username || '' : ''
    },
    /** 启动恢复。未登录是正常状态，任何异常都按未登录处理，不打断应用启动。 */
    async restore() {
      try {
        const res = await userApi.me()
        this.apply(res.data)
      } catch {
        this.apply(null)
      } finally {
        this.ready = true
      }
    },
    async login(username, password) {
      const res = await userApi.login({ username, password })
      this.apply({ ...res.data, role: 'user' })
      this.ready = true
      return res
    },
    async register(username, password, nickname) {
      const res = await userApi.register({ username, password, nickname })
      this.apply({ ...res.data, role: 'user' })
      this.ready = true
      return res
    },
    async logout() {
      // 服务端确认撤销设备会话后才能宣告退出成功。
      await userApi.logout()
      this.apply(null)
    },
  },
})

// 不在浏览器存令牌。跨标签页只通知身份已经改变，重新挂载以清空所有业务 store。
export const IDENTITY_EVENT = 'jc_identity_changed'
export function changeIdentity() {
  try {
    localStorage.setItem(IDENTITY_EVENT, String(Date.now()))
  } finally {
    window.location.replace('/')
  }
}
