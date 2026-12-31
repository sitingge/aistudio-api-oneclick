<script setup lang="ts">
import { Info, Menu, Moon, RefreshCw, Sun } from 'lucide-vue-next'
import { useThemeStore } from '@/stores/theme.ts'

defineProps<{
  title: string
  refreshing?: boolean
}>()

const emit = defineEmits<{
  toggleSidebar: []
  openAboutModal: []
  refresh: []
}>()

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
      <!-- 桌面版版本徽标按钮 -->
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full border border-brand-200/80 dark:border-brand-400/30 bg-brand-50/80 dark:bg-brand-500/15 text-xs font-semibold text-brand-700 dark:text-brand-300 hover:bg-brand-100/80 dark:hover:bg-brand-500/25 transition-all cursor-pointer whitespace-nowrap"
        title="查看 Windows 桌面版版本说明"
        @click="emit('openAboutModal')"
      >
        <Info class="w-3.5 h-3.5 text-brand-600 dark:text-brand-400 shrink-0" />
        <span class="font-mono">Desktop v1.0.0</span>
      </button>

      <!-- 白天 / 夜间模式切换按钮 -->
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl border border-slate-200/90 dark:border-slate-700/80 bg-slate-50/90 dark:bg-slate-800/80 text-xs font-medium text-slate-700 dark:text-slate-200 hover:border-brand-300 dark:hover:border-brand-400/50 hover:text-brand-600 dark:hover:text-brand-300 transition-all cursor-pointer"
        :title="themeStore.isDark ? '当前为夜间模式，点击切换为白天模式' : '当前为白天模式，点击切换为夜间模式'"
        @click="themeStore.toggleTheme()"
      >
        <Sun
          v-if="themeStore.isDark"
          class="w-3.5 h-3.5 text-amber-400 shrink-0"
        />
        <Moon
          v-else
          class="w-3.5 h-3.5 text-brand-600 shrink-0"
        />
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
    </div>
  </header>
</template>
