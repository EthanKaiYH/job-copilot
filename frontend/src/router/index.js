import { createRouter, createWebHistory } from 'vue-router'
import Workspace from '../views/Workspace.vue'

export default createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'workspace', component: Workspace },
    {
      // 注册用户登录/注册页。不做全局路由守卫：这是个公开站点，
      // 匿名也能用完所有功能，强制登录只会把第一次来的访客挡在门外。
      // 需要登录的只有"跨设备拿回自己的会话"这一件事。
      path: '/login',
      name: 'login',
      component: () => import('../views/LoginView.vue'),
    },
    {
      // 运维监控页：不进侧栏导航（展示站主界面不出现运维概念），
      // 管理员从侧栏底部头像菜单进入；页面内自检角色，非管理员显示登录卡
      path: '/admin',
      name: 'admin-stats',
      component: () => import('../views/AdminStatsView.vue'),
    },
  ],
})
