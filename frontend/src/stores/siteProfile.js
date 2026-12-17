import { defineStore } from 'pinia'
import { client, notifyError } from '../api'

export const useSiteProfileStore = defineStore('siteProfile', {
  state: () => ({
    profile: null, // 公开脱敏视图：{profile_id, version, updated_at, data}
    loaded: false,
  }),
  getters: {
    hasProfile: (s) => !!(s.profile && s.profile.data),
    info: (s) => (s.profile && s.profile.data ? s.profile.data.profile || {} : {}),
  },
  actions: {
    async load() {
      try {
        const res = await client.get('/profile/site')
        this.profile = res.data.profile
        this.loaded = true
      } catch (err) {
        // 展示页加载失败不弹全局错误：侧栏入口常驻，弹窗会骚扰每次进入
        this.profile = null
        this.loaded = true
        console.warn('站点档案加载失败', err)
      }
    },
  },
})
