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

const EXT_CHECKED_BOOT_KEY = 'asp_ext_ver_checked_boot_id'
const POST_UPDATE_EXT_CHECK_KEY = 'asp_post_update_ext_check'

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
let startupRetryTimer: ReturnType<typeof setTimeout> | null = null

const hasUpdate = computed(() => Boolean(updateInfo.value?.ok && updateInfo.value?.has_update))
const mismatchedExtItems = computed<ExtensionVersionMismatchItem[]>(() => {
  if (extStatus.value?.consent !== 'accepted' || !extStatus.value?.version_mismatch) return []
  return extStatus.value.mismatched_instances ?? []
})
const hasExtMismatch = computed(() => mismatchedExtItems.value.length > 0)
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

/**
 * 扩展版本一致性检查（仅限同意安装专用扩展的用户）：
 * - 'startup'：初次安装或本次项目启动时仅检查一次（若刚启动扩展尚未连上，仅 3.5s 后补查一次即止，绝不轮询）
 * - 'post-update'：在线更新完成后检查一次
 * - 'manual'：用户在弹窗/横幅中主动点击「重新检测」时检查
 */
async function checkExtensionVersion(
  trigger: 'startup' | 'post-update' | 'manual',
  allowOneStartupRetry = false,
) {
  const manual = trigger === 'manual'
  if (manual) recheckingExt.value = true
  try {
    const status = await poolApi.extensionStatus()
    extStatus.value = status

    // 未同意安装专用扩展（选了 [2] 不同意进入手动模式，或尚未确认）：完全静默，不弹窗也不显示横幅
    if (status.consent !== 'accepted') {
      extMismatchModalOpen.value = false
      localStorage.removeItem(POST_UPDATE_EXT_CHECK_KEY)
      return
    }

    const bootId = status.server_boot_id || ''
    const hasPostUpdateFlag = localStorage.getItem(POST_UPDATE_EXT_CHECK_KEY) === '1'
    const lastCheckedBootId = localStorage.getItem(EXT_CHECKED_BOOT_KEY) || ''
    const isFreshBootOrUpdate =
      trigger === 'post-update' ||
      hasPostUpdateFlag ||
      (Boolean(bootId) && lastCheckedBootId !== bootId)

    // 非手动且本次启动/更新已经检查过：不再重复检测弹窗
    if (!manual && !isFreshBootOrUpdate) {
      return
    }

    // 刚启动时如果扩展还在重连网关（1~3 秒），仅补查一次即止，不开启定时轮询
    if (!manual && !status.connected && allowOneStartupRetry) {
      if (startupRetryTimer) clearTimeout(startupRetryTimer)
      startupRetryTimer = setTimeout(() => {
        startupRetryTimer = null
        void checkExtensionVersion(trigger, false)
      }, 3500)
      return
    }

    // 记录本次启动/更新已完成检测
    if (bootId) {
      localStorage.setItem(EXT_CHECKED_BOOT_KEY, bootId)
    }
    localStorage.removeItem(POST_UPDATE_EXT_CHECK_KEY)

    if (status.version_mismatch && (status.mismatched_instances?.length ?? 0) > 0) {
      if (manual) {
        toast.warning('仍有浏览器扩展未更新到最新版本，请点扩展页的「重新加载」后再试')
      } else {
        extMismatchModalOpen.value = true
      }
    } else {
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
  const bootId = extStatus.value?.server_boot_id || ''
  if (bootId) {
    localStorage.setItem(EXT_CHECKED_BOOT_KEY, bootId)
  }
  localStorage.removeItem(POST_UPDATE_EXT_CHECK_KEY)
}

onMounted(() => {
  void silentCheckUpdate()
  void checkExtensionVersion('startup', true)
})

onUnmounted(() => {
  if (startupRetryTimer) {
    clearTimeout(startupRetryTimer)
    startupRetryTimer = null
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

      <!-- 扩展版本不一致轻提醒横幅（仅同意安装扩展且版本不一致时显示，对齐后自动消失） -->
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
              @click="checkExtensionVersion('manual')"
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
      @updated="checkExtensionVersion('post-update')"
    />

    <!-- Global Extension Version Mismatch Modal -->
    <ExtensionVersionMismatchModal
      v-model="extMismatchModalOpen"
      :items="mismatchedExtItems"
      :rechecking="recheckingExt"
      @dismiss="handleDismissExtMismatch"
      @recheck="checkExtensionVersion('manual')"
    />
  </div>
</template>
