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
    {
      // 知识地图：项目管理（§7.1）
      path: '/tca/projects',
      name: 'tca-projects',
      component: () => import('../views/TcaProjects.vue'),
    },
    {
      // 知识地图：代码扫描与知识点审核（§7.5）
      path: '/tca/projects/:projectId/scan',
      name: 'tca-scan',
      component: () => import('../views/TcaScan.vue'),
    },
    {
      // TCA：ASSESS 能力检测会话（§8 / §11.2）
      path: '/tca/projects/:projectId/assess',
      name: 'tca-assess',
      component: () => import('../views/TcaAssess.vue'),
    },
    {
      // TCA：能力账本（§10.5 / §11.3），支持 /tca/ledger 全局个人账本
      path: '/tca/projects/:projectId/ledger',
      name: 'tca-ledger',
      component: () => import('../views/TcaLedger.vue'),
    },
    {
      // TCA：RETEST 变式复测（§9.3 / §11.2）：已暴露题必须变式
      path: '/tca/projects/:projectId/retest',
      name: 'tca-retest',
      component: () => import('../views/TcaRetest.vue'),
    },
    {
      path: '/tca/ledger',
      name: 'tca-ledger-global',
      component: () => import('../views/TcaLedger.vue'),
    },
    {
      // TCA：设置（§15 Phase 7）：Obsidian 同步状态 + 同步入口（可选集成）
      path: '/tca/settings',
      name: 'tca-settings',
      component: () => import('../views/TcaSettings.vue'),
    },
    {
      // TCA：TRAIN 训练（§8.3）：针对性讲解 + 练习 + 变式复测 + 学习计划
      path: '/tca/projects/:projectId/train',
      name: 'tca-train',
      component: () => import('../views/TcaTrain.vue'),
    },
    {
      // TCA：INTERVIEW 压力面（§8.4）：无提示深挖 + 四维报告
      path: '/tca/projects/:projectId/interview',
      name: 'tca-interview',
      component: () => import('../views/TcaInterview.vue'),
    },
    {
      // TCA：作答/讲解归档（Phase 6）：待答题池 + 分批上传归档 + 讲解笔记
      path: '/tca/projects/:projectId/archive',
      name: 'tca-archive',
      component: () => import('../views/TcaArchive.vue'),
    },
    {
      // TCA：全局作答归档（不限定项目）
      path: '/tca/archive',
      name: 'tca-archive-global',
      component: () => import('../views/TcaArchive.vue'),
    },
    {
      // TCA：AI-COLLAB 协作（Phase 7）：登记任务 → 生成 → 人工确认 → 贡献声明
      path: '/tca/projects/:projectId/collab',
      name: 'tca-collab',
      component: () => import('../views/TcaCollab.vue'),
    },
  ],
})
