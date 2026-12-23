<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import { AlertTriangle, RefreshCw } from 'lucide-vue-next'
import Sidebar from './Sidebar.vue'
import Topbar from './Topbar.vue'
import TokenSettingsModal from '@/components/modals/TokenSettingsModal.vue'
import UpdateCheckModal from '@/components/modals/UpdateCheckModal.vue'
import ExtensionVersionMismatchModal from '@/components/modals/ExtensionVersionMismatchModal.vue'
import ToastContainer from '@/components/ui/ToastContainer.vue'
import { systemApi } from '@/api/system.ts'
import { poolApi } from '@/api/pool.ts'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type {
  ExtensionSyncStatus,
  ExtensionVersionMismatchItem,
  SystemUpdateCheckResponse,
} from '@/types'

const EXT_MISMATCH_DISMISS_KEY = 'asp_ext_version_mismatch_dismissed'

const route = useRoute()
const accountsStore = useAccountsStore()
const systemStore = useSystemStore()
const toast = useToastStore()

const sidebarOpen = ref(false)
const tokenModalOpen = ref(false)
const updateModalOpen = ref(false)
const extMismatchModalOpen = ref(false)
const recheckingExt = ref(false)
const refreshing = ref(false)
const checkingUpdate = ref(false)
const updateInfo = ref<SystemUpdateCheckResponse | null>(null)
const extStatus = ref<ExtensionSyncStatus | null>(null)
let extPollTimer: ReturnType<typeof setInterval> | null = null

const hasUpdate = computed(() => Boolean(updateInfo.value?.ok && updateInfo.value?.has_update))
const mismatchedExtItems = computed<ExtensionVersionMismatchItem[]>(() => {
  if (!extStatus.value?.version_mismatch) return []
  return extStatus.value.mismatched_instances ?? []
})
const hasExtMismatch = computed(() => mismatchedExtItems.value.length > 0)
const extMismatchFingerprint = computed(() =>
  mismatchedExtItems.value
    .map((item) => `${item.instance_id}:${item.installed_version || 'unknown'}->${item.expected_version}`)
    .sort()
    .join('|')
)
const versionLabel = computed(() => {
  const info = updateInfo.value
  if (!info) return '检查版本更新'
  const rawVer = info.app_version || info.local?.app_version || '0.1.0'
  const ver = rawVer.startsWith('v') ? rawVer : `v${rawVer}`
  const sha = info.local?.short_sha
  return sha ? `${ver} · ${sha}` : ver
})

async function silentCheckUpdate() {
  checkingUpdate.value = true
  try {
    updateInfo.value = await systemApi.checkUpdate(true)
  } catch {
    // 静默检查失败不打扰用户
  } finally {
    checkingUpdate.value = false
  }
}

async function checkExtensionVersion(manual = false) {
  if (manual) recheckingExt.value = true
  try {
    const status = await poolApi.extensionStatus()
    extStatus.value = status
    if (status.version_mismatch && (status.mismatched_instances?.length ?? 0) > 0) {
      const fp = extMismatchFingerprint.value
      const dismissedFp = sessionStorage.getItem(EXT_MISMATCH_DISMISS_KEY) || ''
      if (manual) {
        toast.warning('仍有浏览器扩展未更新到最新版本，请点扩展页的「重新加载」后再试')
      } else if (fp && dismissedFp !== fp) {
        extMismatchModalOpen.value = true
      }
    } else {
      sessionStorage.removeItem(EXT_MISMATCH_DISMISS_KEY)
      if (extMismatchModalOpen.value) {
        extMismatchModalOpen.value = false
      }
      if (manual) {
        toast.success('浏览器扩展版本号已与当前程序完全一致')
      }
    }
  } catch {
    if (manual) {
      toast.error('检测扩展版本失败，请确认本地网关运行正常')
    }
  } finally {
    if (manual) recheckingExt.value = false
  }
}

function handleDismissExtMismatch() {
  if (extMismatchFingerprint.value) {
    sessionStorage.setItem(EXT_MISMATCH_DISMISS_KEY, extMismatchFingerprint.value)
  }
}

onMounted(() => {
  void silentCheckUpdate()
  void checkExtensionVersion(false)
  extPollTimer = setInterval(() => {
    void checkExtensionVersion(false)
  }, 60_000)
})

onUnmounted(() => {
  if (extPollTimer) {
    clearInterval(extPollTimer)
    extPollTimer = null
  }
})

const currentTitle = computed(() => {
  const t = route.meta.title
  return typeof t === 'string' ? t.replace(' - AI Studio Proxy', '') : 'AI Studio Proxy'
})

async function handleRefresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await Promise.allSettled([
      accountsStore.fetchAll(),
      systemStore.fetchStats(),
      systemStore.fetchRotation(),
      systemStore.checkHealth(),
      checkExtensionVersion(false),
    ])
    toast.success('数据已刷新')
  } finally {
    refreshing.value = false
  }
}
</script>

<template>
  <div class="min-h-screen bg-transparent flex">
    <ToastContainer />

    <!-- Sidebar -->
    <Sidebar
      :open="sidebarOpen"
      :version-label="versionLabel"
      :has-update="hasUpdate"
      @update:open="sidebarOpen = $event"
      @open-token-modal="tokenModalOpen = true"
      @open-update-modal="updateModalOpen = true"
    />

    <!-- Main Content Area -->
    <div class="flex-1 lg:pl-64 flex flex-col min-w-0">
      <Topbar
        :title="currentTitle"
        :refreshing="refreshing"
        :has-update="hasUpdate"
        :checking-update="checkingUpdate"
        @toggle-sidebar="sidebarOpen = !sidebarOpen"
        @open-token-modal="tokenModalOpen = true"
        @open-update-modal="updateModalOpen = true"
        @refresh="handleRefresh"
      />

      <!-- 扩展版本不一致轻提醒横幅（即使点过稍后提醒也保留入口，对齐后自动消失） -->
      <div
        v-if="hasExtMismatch"
        class="px-4 sm:px-6 lg:px-8 pt-3 max-w-[1440px] w-full mx-auto"
      >
        <div class="rounded-xl border border-amber-300/80 dark:border-amber-500/40 bg-amber-50/90 dark:bg-amber-500/15 px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs text-amber-900 dark:text-amber-200">
          <div class="flex items-center gap-2 min-w-0">
            <AlertTriangle class="w-4 h-4 text-amber-600 dark:text-amber-400 shrink-0" />
            <span class="truncate">
              检测到 {{ mismatchedExtItems.length }} 个浏览器扩展版本与程序随包版本不一致（{{ mismatchedExtItems.map((i) => `${i.browser_label || i.browser_hint}: ${i.installed_version ? 'v' + i.installed_version : '旧版'} → v${i.expected_version}`).join('；') }}）
            </span>
          </div>
          <div class="flex items-center gap-2 shrink-0">
            <button
              type="button"
              class="px-2.5 py-1 rounded-lg bg-amber-600 hover:bg-amber-700 text-white font-medium transition-colors cursor-pointer"
              @click="extMismatchModalOpen = true"
            >
              查看重载指引
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-amber-400/70 dark:border-amber-500/50 hover:bg-amber-100 dark:hover:bg-amber-500/20 font-medium transition-colors cursor-pointer"
              :disabled="recheckingExt"
              @click="checkExtensionVersion(true)"
            >
              <RefreshCw class="w-3 h-3" :class="{ 'animate-spin': recheckingExt }" />
              <span>重新检测</span>
            </button>
          </div>
        </div>
      </div>

      <main class="flex-1 p-4 sm:p-6 lg:p-8 max-w-[1440px] w-full mx-auto">
        <slot />
      </main>
    </div>

    <!-- Global Token Settings Modal -->
    <TokenSettingsModal v-model="tokenModalOpen" />

    <!-- Global Update Check Modal -->
    <UpdateCheckModal
      v-model="updateModalOpen"
      :initial-data="updateInfo"
      @checked="updateInfo = $event"
    />

    <!-- Global Extension Version Mismatch Modal -->
    <ExtensionVersionMismatchModal
      v-model="extMismatchModalOpen"
      :items="mismatchedExtItems"
      :rechecking="recheckingExt"
      @dismiss="handleDismissExtMismatch"
      @recheck="checkExtensionVersion(true)"
    />
  </div>
</template>
