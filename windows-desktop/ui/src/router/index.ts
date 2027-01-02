import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'

const DashboardView = () => import('@/views/DashboardView.vue')
const AccountsView = () => import('@/views/AccountsView.vue')
const CookiesView = () => import('@/views/CookiesView.vue')
const DiagnosticsView = () => import('@/views/DiagnosticsView.vue')
const SettingsView = () => import('@/views/SettingsView.vue')

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'dashboard',
    component: DashboardView,
    meta: { title: '模型额度总览' },
  },
  {
    path: '/accounts',
    name: 'accounts',
    component: AccountsView,
    meta: { title: '账号与号池' },
  },
  {
    path: '/cookies',
    name: 'cookies',
    component: CookiesView,
    meta: { title: 'Cookie 同步与续期' },
  },
  {
    path: '/diagnostics',
    name: 'diagnostics',
    component: DiagnosticsView,
    meta: { title: '运行日志与报错排查' },
  },
  {
    path: '/pool',
    redirect: '/',
  },
  {
    path: '/settings',
    name: 'settings',
    component: SettingsView,
    meta: { title: '系统配置' },
  },
  {
    path: '/:pathMatch(.*)*',
    redirect: '/',
  },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
})

router.beforeEach((to) => {
  if (to.meta.title && typeof to.meta.title === 'string') {
    document.title = `${to.meta.title} - AI Studio PG 反代 · 纯本地端`
  }
})
