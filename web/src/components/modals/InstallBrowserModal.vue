<script setup lang="ts">
import { ref, watch } from 'vue'
import { Copy, Download, FolderOpen, Globe, RefreshCw, Terminal, X } from 'lucide-vue-next'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { BrowserEnvInfo } from '@/types'

const props = defineProps<{
  modelValue: boolean
  browserEnv: BrowserEnvInfo | null
  rechecking?: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
  recheck: []
  installed: [env: BrowserEnvInfo]
}>()

const toast = useToastStore()

const selectedBrowser = ref<'chrome' | 'chromium' | 'firefox'>('chrome')
const installDir = ref('/opt/aistudio-browser')
const installDesktop = ref(false)
const installing = ref(false)
const logs = ref<string[]>([])
const errorMsg = ref('')
const manualCommand = ref('')

watch(
  () => [props.modelValue, props.browserEnv] as const,
  ([open, env]) => {
    if (!open || !env) return
    if (!installDir.value || installDir.value === '/opt/aistudio-browser') {
      installDir.value = env.default_install_dir || '/opt/aistudio-browser'
    }
    const arch = (env.arch || '').toLowerCase()
    if (arch.includes('arm') || arch.includes('aarch')) {
      selectedBrowser.value = 'firefox'
    }
  },
  { immediate: true },
)

function close() {
  if (installing.value) return
  emit('update:modelValue', false)
}

async function copyCmd() {
  if (!manualCommand.value) return
  try {
    await navigator.clipboard.writeText(manualCommand.value)
    toast.success('已复制安装命令')
  } catch {
    toast.warning('复制失败，请手动选中复制')
  }
}

async function handleInstall() {
  if (installing.value) return
  errorMsg.value = ''
  manualCommand.value = ''
  logs.value = []
  installing.value = true
  try {
    const res = await systemApi.installLinuxBrowser({
      browser: selectedBrowser.value,
      install_dir: installDir.value.trim() || undefined,
      install_desktop: installDesktop.value,
    })
    logs.value = res.logs || []
    if (res.ok && res.env) {
      toast.success(`浏览器安装成功：${res.installed_exe || res.install_dir}`)
      emit('installed', res.env)
      emit('update:modelValue', false)
    } else {
      errorMsg.value = res.error || '安装失败，请查看日志或使用下方命令手动安装'
      manualCommand.value = res.manual_command || ''
      toast.error(errorMsg.value, 6000)
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : '安装请求失败'
    toast.error(errorMsg.value)
  } finally {
    installing.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="modelValue"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-4"
      @click.self="close"
    >
      <div class="w-full max-w-lg rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 shadow-2xl overflow-hidden">
        <!-- Header -->
        <div class="flex items-center justify-between px-5 py-4 border-b border-slate-100 dark:border-slate-800">
          <div class="flex items-center gap-2.5">
            <div class="w-8 h-8 rounded-xl bg-amber-100 dark:bg-amber-500/20 flex items-center justify-center">
              <Globe class="w-4 h-4 text-amber-600 dark:text-amber-400" />
            </div>
            <div>
              <h3 class="text-sm font-bold text-slate-900 dark:text-slate-100">安装 Linux 浏览器</h3>
              <p class="text-[11px] text-slate-500 dark:text-slate-400">
                仅在您主动确认后安装，可自由指定安装位置
              </p>
            </div>
          </div>
          <button
            type="button"
            class="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer disabled:opacity-40"
            :disabled="installing"
            @click="close"
          >
            <X class="w-4 h-4" />
          </button>
        </div>

        <div class="p-5 space-y-4 text-xs">
          <!-- 环境摘要 -->
          <div
            v-if="browserEnv"
            class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-800/60 px-3.5 py-2.5 space-y-1 text-[11px]"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="font-medium text-slate-700 dark:text-slate-200">
                {{ browserEnv.distro_pretty || 'Linux' }} · {{ browserEnv.arch }}
                <span v-if="browserEnv.is_wsl" class="ml-1 rounded bg-sky-100 dark:bg-sky-500/20 px-1.5 py-0.5 text-[10px] text-sky-700 dark:text-sky-300">WSL</span>
                <span v-if="browserEnv.is_docker" class="ml-1 rounded bg-amber-100 dark:bg-amber-500/20 px-1.5 py-0.5 text-[10px] text-amber-700 dark:text-amber-300">Docker</span>
              </span>
              <span class="text-slate-400 font-mono">上次检测：{{ browserEnv.checked_at_text }}</span>
            </div>
            <div class="flex items-center justify-between gap-2 text-slate-500 dark:text-slate-400">
              <span>
                状态：
                <b :class="browserEnv.has_browser ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600 dark:text-amber-400'">
                  {{ browserEnv.has_browser ? `已检测到 ${browserEnv.browsers.length} 个浏览器` : '未检测到可用浏览器' }}
                </b>
              </span>
              <button
                type="button"
                class="inline-flex items-center gap-1 text-brand-600 dark:text-brand-400 hover:underline cursor-pointer disabled:opacity-50"
                :disabled="rechecking || installing"
                @click="emit('recheck')"
              >
                <RefreshCw class="w-3 h-3" :class="{ 'animate-spin': rechecking }" />
                <span>手动重新检测</span>
              </button>
            </div>
          </div>

          <!-- 浏览器选择 -->
          <div class="space-y-1.5">
            <label class="block font-semibold text-slate-700 dark:text-slate-200">选择要安装的浏览器</label>
            <div class="grid grid-cols-3 gap-2">
              <button
                type="button"
                :class="[
                  'rounded-xl border px-3 py-2 text-left transition-all cursor-pointer',
                  selectedBrowser === 'chrome'
                    ? 'border-brand-500 bg-brand-50/80 dark:bg-brand-500/15 text-brand-700 dark:text-brand-300'
                    : 'border-slate-200 dark:border-slate-700 hover:border-slate-300 text-slate-700 dark:text-slate-300',
                ]"
                @click="selectedBrowser = 'chrome'"
              >
                <div class="font-semibold">Chrome</div>
                <div class="text-[10px] opacity-75">官方独立版 (x86_64)</div>
              </button>
              <button
                type="button"
                :class="[
                  'rounded-xl border px-3 py-2 text-left transition-all cursor-pointer',
                  selectedBrowser === 'chromium'
                    ? 'border-brand-500 bg-brand-50/80 dark:bg-brand-500/15 text-brand-700 dark:text-brand-300'
                    : 'border-slate-200 dark:border-slate-700 hover:border-slate-300 text-slate-700 dark:text-slate-300',
                ]"
                @click="selectedBrowser = 'chromium'"
              >
                <div class="font-semibold">Chromium</div>
                <div class="text-[10px] opacity-75">避开 Ubuntu snap</div>
              </button>
              <button
                type="button"
                :class="[
                  'rounded-xl border px-3 py-2 text-left transition-all cursor-pointer',
                  selectedBrowser === 'firefox'
                    ? 'border-brand-500 bg-brand-50/80 dark:bg-brand-500/15 text-brand-700 dark:text-brand-300'
                    : 'border-slate-200 dark:border-slate-700 hover:border-slate-300 text-slate-700 dark:text-slate-300',
                ]"
                @click="selectedBrowser = 'firefox'"
              >
                <div class="font-semibold">Firefox</div>
                <div class="text-[10px] opacity-75">x86_64 / ARM 通用</div>
              </button>
            </div>
          </div>

          <!-- 自定义安装位置 -->
          <div class="space-y-1.5">
            <label class="flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
              <FolderOpen class="w-3.5 h-3.5 text-slate-400" />
              <span>浏览器安装位置（Linux 绝对路径）</span>
            </label>
            <input
              v-model="installDir"
              type="text"
              placeholder="/opt/aistudio-browser"
              class="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 px-3 py-2 font-mono text-xs text-slate-900 dark:text-slate-100 focus:border-brand-500 focus:outline-none"
            >
            <p class="text-[10px] text-slate-400">
              安装为官方独立便携压缩包，适用于 Ubuntu / Debian / CentOS / Fedora / Arch 等所有常见 glibc Linux 版本，不依赖 snap。
            </p>
          </div>

          <!-- 可选虚拟桌面 -->
          <label class="flex items-start gap-2 rounded-xl border border-slate-200/80 dark:border-slate-700/80 bg-slate-50/60 dark:bg-slate-800/40 px-3 py-2.5 cursor-pointer">
            <input
              v-model="installDesktop"
              type="checkbox"
              class="mt-0.5 h-3.5 w-3.5 accent-brand-600"
            >
            <span class="text-[11px] leading-relaxed text-slate-600 dark:text-slate-300">
              <b class="text-slate-800 dark:text-slate-100">同时配置轻量虚拟桌面 (Xvfb + openbox + x11vnc + noVNC)</b><br>
              适合没有图形界面的 Debian/Ubuntu VPS（需要 root 或免密 sudo；仅监听 `127.0.0.1:6080`）。
            </span>
          </label>

          <!-- 错误与手动命令 -->
          <div
            v-if="errorMsg"
            class="rounded-xl border border-rose-200 dark:border-rose-500/40 bg-rose-50 dark:bg-rose-500/10 px-3.5 py-2.5 text-[11px] text-rose-800 dark:text-rose-200 space-y-2"
          >
            <div>{{ errorMsg }}</div>
            <div v-if="manualCommand" class="flex items-center gap-2 rounded-lg bg-slate-900 px-2.5 py-1.5 font-mono text-[10px] text-slate-100">
              <Terminal class="w-3 h-3 shrink-0 text-emerald-400" />
              <span class="truncate flex-1">{{ manualCommand }}</span>
              <button type="button" class="shrink-0 text-sky-300 hover:text-sky-200 cursor-pointer" @click="copyCmd">
                <Copy class="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          <!-- 安装日志 -->
          <div
            v-if="logs.length"
            class="max-h-28 overflow-y-auto rounded-xl bg-slate-900 px-3 py-2 font-mono text-[10px] leading-relaxed text-slate-200 space-y-0.5"
          >
            <div v-for="(line, idx) in logs" :key="idx">{{ line }}</div>
          </div>
        </div>

        <!-- Footer -->
        <div class="flex items-center justify-between px-5 py-3.5 border-t border-slate-100 dark:border-slate-800 bg-slate-50/50 dark:bg-slate-900/60">
          <span class="text-[11px] text-slate-400">
            如不需要装浏览器，可在「Cookie 续期」开启纯 VPS 直连续期
          </span>
          <div class="flex items-center gap-2">
            <button
              type="button"
              class="px-3 py-1.5 rounded-xl border border-slate-200 dark:border-slate-700 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer disabled:opacity-50"
              :disabled="installing"
              @click="close"
            >
              取消
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl bg-brand-600 hover:bg-brand-700 text-xs font-semibold text-white transition-colors cursor-pointer disabled:opacity-60"
              :disabled="installing"
              @click="handleInstall"
            >
              <Download class="w-3.5 h-3.5" :class="{ 'animate-pulse': installing }" />
              <span>{{ installing ? '安装中（请稍候）...' : '开始安装' }}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
