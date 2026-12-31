<script setup lang="ts">
import { Info, KeyRound, LayoutDashboard, Sliders, Terminal, Users } from 'lucide-vue-next'
import { useRouter, useRoute } from 'vue-router'
import { useSystemHealth } from '@/composables/useSystemHealth.ts'

defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  'update:open': [val: boolean]
  openAboutModal: []
}>()

const router = useRouter()
const route = useRoute()
const { state: healthState } = useSystemHealth(15000)

const navItems = [
  {
    name: '模型额度总览',
    path: '/',
    icon: LayoutDashboard,
  },
  {
    name: '账号与号池',
    path: '/accounts',
    icon: Users,
  },
  {
    name: 'Cookie 续期',
    path: '/cookies',
    icon: KeyRound,
  },
  {
    name: '日志与报错',
    path: '/diagnostics',
    icon: Terminal,
  },
  {
    name: '系统配置',
    path: '/settings',
    icon: Sliders,
  },
]

function handleNav(path: string) {
  router.push(path)
  emit('update:open', false)
}
</script>

<template>
  <!-- Mobile Backdrop -->
  <div
    v-if="open"
    class="fixed inset-0 z-40 bg-gray-900/40 backdrop-blur-xs lg:hidden transition-opacity"
    @click="emit('update:open', false)"
  />

  <!-- Sidebar -->
  <aside
    :class="[
      'fixed top-0 bottom-0 left-0 z-40 w-64 bg-white/95 backdrop-blur-md border-r border-slate-200/80 flex flex-col transition-transform duration-200 ease-in-out lg:translate-x-0',
      open ? 'translate-x-0 shadow-2xl lg:shadow-none' : '-translate-x-full',
    ]"
  >
    <!-- Logo Header -->
    <div class="h-16 px-5 border-b border-slate-100 dark:border-slate-800/80 flex items-center gap-3">
      <div class="w-9 h-9 rounded-xl bg-gradient-to-br from-brand-500 via-indigo-500 to-sky-500 text-white font-bold text-sm flex items-center justify-center shadow-sm shadow-brand-500/25">
        AI
      </div>
      <div class="flex flex-col">
        <span class="font-bold text-sm text-slate-900 dark:text-slate-100 leading-tight">AI Studio Proxy</span>
        <span class="text-[10px] font-mono text-slate-400">Windows 桌面版 · v1.0.0</span>
      </div>
    </div>

    <!-- Nav Items -->
    <nav class="flex-1 px-3 py-4 space-y-1.5 overflow-y-auto">
      <button
        v-for="item in navItems"
        :key="item.path"
        type="button"
        :class="[
          'w-full flex items-center gap-3 px-3.5 py-2.5 rounded-xl text-sm font-medium transition-all text-left cursor-pointer',
          route.path === item.path
            ? 'bg-gradient-to-r from-brand-50 to-sky-50/80 dark:from-brand-500/20 dark:to-sky-500/10 text-brand-700 dark:text-brand-300 font-semibold ring-1 ring-brand-200/70 dark:ring-brand-400/30 shadow-2xs'
            : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100/80 dark:hover:bg-slate-800/70 hover:text-slate-900 dark:hover:text-white',
        ]"
        @click="handleNav(item.path)"
      >
        <component
          :is="item.icon"
          class="w-4 h-4 shrink-0"
          :class="route.path === item.path ? 'text-brand-600 dark:text-brand-400' : 'text-slate-400'"
        />
        <span>{{ item.name }}</span>
      </button>
    </nav>

    <!-- Footer Status / Action -->
    <div class="p-3 border-t border-gray-100 flex flex-col gap-2">
      <button
        type="button"
        class="w-full flex items-center justify-between px-3 py-2 rounded-xl text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer"
        @click="emit('openAboutModal'); emit('update:open', false)"
      >
        <div class="flex items-center gap-2 min-w-0">
          <Info class="w-4 h-4 shrink-0 text-brand-500 dark:text-brand-400" />
          <span class="truncate">桌面版 v1.0.0 · 关于</span>
        </div>
        <span class="text-[10px] text-slate-400 font-mono shrink-0">说明</span>
      </button>

      <div class="flex items-center justify-between px-3 py-2 bg-gray-50 rounded-xl text-xs text-gray-500">
        <div class="flex items-center gap-2">
          <span
            class="w-2 h-2 rounded-full transition-colors"
            :class="{
              'bg-emerald-500 animate-pulse': healthState === 'online',
              'bg-rose-500': healthState === 'offline',
              'bg-amber-400 animate-pulse': healthState === 'checking',
            }"
          />
          <span class="font-medium text-gray-700">
            {{ healthState === 'online' ? '系统在线' : healthState === 'offline' ? '服务离线' : '探测中' }}
          </span>
        </div>
      </div>
    </div>
  </aside>
</template>
