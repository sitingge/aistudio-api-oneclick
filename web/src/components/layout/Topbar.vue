<script setup lang="ts">
import { Menu, Key, RefreshCw, ShieldAlert, ShieldCheck, Sun, Moon, ArrowUpCircle, Download } from 'lucide-vue-next'
import { useAuthStore } from '@/stores/auth.ts'
import { useThemeStore } from '@/stores/theme.ts'

defineProps<{
  title: string
  refreshing?: boolean
  hasUpdate?: boolean
  checkingUpdate?: boolean
  showInstallBrowser?: boolean
}>()

const emit = defineEmits<{
  toggleSidebar: []
  openTokenModal: []
  openUpdateModal: []
  openInstallBrowserModal: []
  refresh: []
}>()

const authStore = useAuthStore()
const themeStore = useThemeStore()
</script>

<template>
  <header class="h-16 bg-white/80 dark:bg-slate-900/80 backdrop-blur-md border-b border-slate-200/80 dark:border-slate-800/80 px-4 sm:px-6 flex items-center justify-between sticky top-0 z-30 transition-colors">
    <div class="flex items-center gap-3">
      <button
        type="button"
        class="lg:hidden p-2 rounded-xl text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer"
        @click="emit('toggleSidebar')"
      >
        <Menu class="w-5 h-5" />
      </button>
      <h1 class="text-base sm:text-lg font-bold text-slate-900 dark:text-slate-100 tracking-tight">
        {{ title }}
      </h1>
    </div>

    <div class="flex items-center gap-2 sm:gap-2.5">
      <!-- Auth State Badge -->
      <div
        v-if="!authStore.authEnabled"
        class="hidden md:flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-amber-50 border border-amber-200/70 text-[11px] font-medium text-amber-800"
        title="尚未设置后台登录密码：现在只有本机能打开后台，远程访问会被拦截"
      >
        <ShieldAlert class="w-3.5 h-3.5 text-amber-600 shrink-0" />
        <span>免密模式</span>
      </div>
      <div
        v-else
        class="hidden md:flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-emerald-50 border border-emerald-200/70 text-[11px] font-medium text-emerald-800"
        title="服务端已启用 AISTUDIO_WEB_PASSWORD 控制台鉴权"
      >
        <ShieldCheck class="w-3.5 h-3.5 text-emerald-600 shrink-0" />
        <span>鉴权已启用</span>
      </div>

      <!-- Linux 无浏览器时在顶栏显示「安装浏览器」按钮 -->
      <button
        v-if="showInstallBrowser"
        type="button"
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl border border-amber-400/90 dark:border-amber-500/60 bg-amber-50/90 dark:bg-amber-500/15 text-xs font-medium text-amber-800 dark:text-amber-200 hover:bg-amber-100/90 dark:hover:bg-amber-500/25 transition-all cursor-pointer whitespace-nowrap"
        title="检测到当前为 Linux 环境且未安装可用浏览器，点击可选择类型与安装位置"
        @click="emit('openInstallBrowserModal')"
      >
        <Download class="w-3.5 h-3.5 text-amber-600 dark:text-amber-400 shrink-0" />
        <span class="hidden sm:inline">安装浏览器</span>
        <span class="sm:hidden">装浏览器</span>
      </button>

      <!-- 检查更新按钮 -->
      <button
        type="button"
        :class="[
          'relative inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl border text-xs font-medium transition-all cursor-pointer whitespace-nowrap',
          hasUpdate
            ? 'border-amber-400/90 dark:border-amber-500/60 bg-amber-50/90 dark:bg-amber-500/15 text-amber-800 dark:text-amber-200 hover:bg-amber-100/90 dark:hover:bg-amber-500/25'
            : 'border-slate-200/90 dark:border-slate-700/80 bg-slate-50/90 dark:bg-slate-800/80 text-slate-700 dark:text-slate-200 hover:border-brand-300 dark:hover:border-brand-400/50 hover:text-brand-600 dark:hover:text-brand-300',
        ]"
        :title="hasUpdate ? '发现上游新版本，点击查看更新内容与版本号' : '检查版本更新与查看更新内容'"
        @click="emit('openUpdateModal')"
      >
        <ArrowUpCircle
          class="w-3.5 h-3.5 shrink-0"
          :class="[
            hasUpdate ? 'text-amber-600 dark:text-amber-400' : 'text-brand-600 dark:text-brand-400',
            checkingUpdate ? 'animate-pulse' : '',
          ]"
        />
        <span class="hidden sm:inline">检查更新</span>
        <span
          v-if="hasUpdate"
          class="rounded-full bg-amber-500 px-1.5 py-0.5 text-[9px] font-bold leading-none text-white"
        >
          NEW
        </span>
      </button>

      <!-- 白天 / 夜间模式切换按钮 -->
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl border border-slate-200/90 dark:border-slate-700/80 bg-slate-50/90 dark:bg-slate-800/80 text-xs font-medium text-slate-700 dark:text-slate-200 hover:border-brand-300 dark:hover:border-brand-400/50 hover:text-brand-600 dark:hover:text-brand-300 transition-all cursor-pointer"
        :title="themeStore.isDark ? '当前为夜间模式，点击切换为白天模式' : '当前为白天模式，点击切换为夜间模式'"
        @click="themeStore.toggleTheme()"
      >
        <Sun v-if="themeStore.isDark" class="w-3.5 h-3.5 text-amber-400 shrink-0" />
        <Moon v-else class="w-3.5 h-3.5 text-brand-600 shrink-0" />
        <span class="hidden sm:inline">{{ themeStore.isDark ? '夜间模式' : '白天模式' }}</span>
      </button>

      <button
        type="button"
        :disabled="refreshing"
        class="p-2 text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-100 hover:bg-slate-100 dark:hover:bg-slate-800 rounded-xl transition-all cursor-pointer disabled:opacity-50"
        title="刷新数据"
        @click="emit('refresh')"
      >
        <RefreshCw
          class="w-4 h-4 transition-transform"
          :class="{ 'animate-spin text-brand-600': refreshing }"
        />
      </button>

      <button
        v-if="authStore.authEnabled"
        type="button"
        class="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 dark:text-slate-200 bg-slate-100 dark:bg-slate-800 hover:bg-slate-200/80 dark:hover:bg-slate-700 rounded-xl transition-colors cursor-pointer"
        @click="emit('openTokenModal')"
      >
        <Key class="w-3.5 h-3.5 text-slate-500 dark:text-slate-400" />
        <span class="hidden sm:inline">密码设置</span>
        <span class="sm:hidden">密码</span>
      </button>
    </div>
  </header>
</template>
