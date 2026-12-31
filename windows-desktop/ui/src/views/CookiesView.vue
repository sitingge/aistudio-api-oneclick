<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePolling } from '@/composables/usePolling.ts'
import type {
  BrowsersOverviewResponse,
  CookieKeepalive,
  ExtensionSyncStatus,
} from '@/types/pool.ts'
import Button from '@/components/ui/Button.vue'
import Modal from '@/components/ui/Modal.vue'
import CookieImportModal from '@/components/modals/CookieImportModal.vue'
import {
  Check,
  CheckCircle2,
  Copy,
  Download,
  ExternalLink,
  FolderOpen,
  Globe,
  KeyRound,
  Puzzle,
  RefreshCw,
  Save,
  ShieldAlert,
  Upload,
  X,
} from 'lucide-vue-next'

const toast = useToastStore()
const { copied, copy } = useClipboard()

const cookieStatus = ref<CookieKeepalive | null>(null)
const extensionStatus = ref<ExtensionSyncStatus | null>(null)
const browsersData = ref<BrowsersOverviewResponse | null>(null)
const loading = ref(false)
const saving = ref(false)
const switchingConsent = ref(false)
const deletingInstanceId = ref<string | null>(null)
const importModalOpen = ref(false)
const installGuideOpen = ref(false)
const installGuideKind = ref<'chromium' | 'firefox'>('chromium')
const openingGuideKind = ref<'chromium' | 'firefox' | null>(null)
const installGuidePaths = ref<{
  directory: string
  targetPath: string
  xpiPath: string
}>({
  directory: '',
  targetPath: '',
  xpiPath: '',
})
const formInitialized = ref(false)
const activeLoginPolls = new Map<string, AbortController>()
let unmounted = false

const form = ref({
  enabled: true,
  interval_minutes: 5,
  refresh_on_expired: true,
  browser_mode: 'hidden' as 'hidden' | 'headless' | 'off',
  browser_interval_minutes: 10,
  extension_interval_minutes: 5,
})

function syncForm(force = false) {
  if (formInitialized.value && !force) return
  const cfg = cookieStatus.value?.config
  if (!cfg) return
  form.value = {
    enabled: cfg.enabled,
    interval_minutes: cfg.interval_minutes,
    refresh_on_expired: cfg.refresh_on_expired,
    browser_mode: cfg.browser_mode || 'hidden',
    browser_interval_minutes: cfg.browser_interval_minutes ?? 10,
    extension_interval_minutes: cfg.extension_interval_minutes ?? 5,
  }
  formInitialized.value = true
}

async function loadAll(forceSyncForm = false) {
  try {
    const [cRes, extRes, brRes] = await Promise.all([
      poolApi.cookieStatus(),
      poolApi.extensionStatus().catch(() => null),
      poolApi.browsersOverview().catch(() => null),
    ])
    cookieStatus.value = cRes
    if (extRes) extensionStatus.value = extRes
    if (brRes) browsersData.value = brRes
    syncForm(forceSyncForm)
  } catch {
    // 后端不可用时保留旧数据
  }
}

async function saveConfig() {
  if (!formInitialized.value) {
    toast.error('当前续期配置尚未加载成功，已阻止保存以防默认值覆盖原配置，请先刷新重试')
    return
  }
  saving.value = true
  try {
    const res = await poolApi.updateCookieConfig({
      enabled: form.value.enabled,
      interval_minutes: Number(form.value.interval_minutes),
      refresh_on_expired: form.value.refresh_on_expired,
      allow_direct_rotate: false,
      browser_mode: form.value.browser_mode,
      browser_interval_minutes: Number(form.value.browser_interval_minutes),
      extension_interval_minutes: Number(form.value.extension_interval_minutes),
    })
    toast.success(
      res.config.enabled
        ? `已保存并即时生效：网关 ${res.config.interval_minutes} 分 / 扩展 ${res.config.extension_interval_minutes} 分`
        : '已保存：自动续期已关闭（扩展定时推送已暂停）',
    )
    await loadAll(true)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存失败')
  } finally {
    saving.value = false
  }
}

async function toggleProfileAutoLaunch(profileKey: string, nextVal: boolean) {
  try {
    await poolApi.updateBrowserSetting({ profile_key: profileKey, auto_launch: nextVal })
    toast.success(nextVal ? '已开启该浏览器的启动时自动打开 PG' : '已关闭该浏览器的自动启动')
    await loadAll(false)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '修改失败')
  }
}

async function renameProfile(profileKey: string, currentName: string) {
  const next = prompt('请输入该浏览器的显示名称（留空恢复默认）:', currentName)
  if (next === null) return
  try {
    await poolApi.updateBrowserSetting({ profile_key: profileKey, display_name: next })
    toast.success('浏览器名称已更新')
    await loadAll(false)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '重命名失败')
  }
}

async function launchBrowserPg(profileKey?: string) {
  loading.value = true
  try {
    const res = await poolApi.launchBrowsers(profileKey)
    if (res.ok) {
      toast.success(profileKey ? '已在指定浏览器配置文件打开 Google PG' : '已启动全部已启用的浏览器 PG')
    } else {
      toast.error(res.error || '启动浏览器失败')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '启动浏览器失败')
  } finally {
    loading.value = false
  }
}

function shouldNotifyBrowserWakeForRenewal(accountId?: string): boolean {
  if (accountId) {
    const matchedRow = cookieStatus.value?.rows?.find((r) => r.id === accountId)
    if (matchedRow && matchedRow.extension_bound === false) {
      return false
    }
    const boundOfflineProf = browsersData.value?.profiles?.some(
      (p) => !p.connected && p.accounts?.some((a) => a.id === accountId),
    )
    const boundOfflineInst = browsersData.value?.instances?.some(
      (inst) => !inst.connected && inst.accounts?.some((a) => a.id === accountId),
    )
    if (boundOfflineProf || boundOfflineInst) return true
    return !extensionStatus.value?.connected
  }
  const anyBoundOfflineProf = browsersData.value?.profiles?.some(
    (p) => !p.connected && (p.accounts?.length ?? 0) > 0,
  )
  const anyBoundOfflineInst = browsersData.value?.instances?.some(
    (inst) => !inst.connected && (inst.accounts?.length ?? 0) > 0,
  )
  return Boolean(!extensionStatus.value?.connected || anyBoundOfflineProf || anyBoundOfflineInst)
}

async function openInstallGuide(kind: 'chromium' | 'firefox') {
  installGuideKind.value = kind
  openingGuideKind.value = kind
  try {
    const res = await poolApi.openExtensionInstallGuide(kind)
    installGuidePaths.value = {
      directory: res.directory,
      targetPath: res.target_path,
      xpiPath: res.xpi_path,
    }
    installGuideOpen.value = true
    const primaryText = kind === 'firefox' ? (res.target_path || res.directory) : res.directory
    if (primaryText) {
      await copy(
        primaryText,
        kind === 'firefox' ? 'guide-ff-path' : 'guide-cr-dir',
        kind === 'firefox'
          ? '已自动打开目录并复制 Firefox 扩展文件路径，按弹窗步骤操作即可'
          : '已自动打开 extension 文件夹并复制目录路径，按弹窗 3 步加载即可',
      )
    } else {
      toast.success('已打开扩展安装目录与指引')
    }
  } catch (err) {
    installGuideOpen.value = true
    toast.error(err instanceof Error ? err.message : '打开扩展目录失败，请按弹窗步骤手动定位')
  } finally {
    openingGuideKind.value = null
  }
}

function copyGuideText(text: string, key: string, message: string) {
  if (!text) return
  void copy(text, key, message)
}

async function importAllFromBrowsers(opts?: { instanceId?: string; profileKey?: string }) {
  loading.value = true
  try {
    const instanceId = opts?.instanceId || undefined
    const profileKey = opts?.profileKey || undefined
    if (profileKey) {
      const matchedProf = browsersData.value?.profiles?.find((p) => p.profile_key === profileKey)
      if (!matchedProf?.connected) {
        toast.info('正在唤醒浏览器同步 Cookie（空白页将停留约 3.5 秒供您确认，随后自动收起至任务栏）...', 5500)
      }
    } else if (!extensionStatus.value?.connected) {
      toast.info('正在唤醒浏览器同步 Cookie（空白页将停留约 3.5 秒供您确认，随后自动收起至任务栏）...', 5500)
    }
    const res = await poolApi.triggerExtensionSync({
      instance_id: instanceId,
      profile_key: profileKey,
      mode: 'import_all',
      force_tab: false,
      reason: instanceId || profileKey ? 'cookies_view_import_profile' : 'cookies_view_import_all',
    })
    if (res.ok) {
      const message = res.message || `导入完成：新增 ${res.imported_count ?? 0} 个，更新 ${res.updated_count ?? 0} 个`
      if (res.probe_failed || res.warnings?.length) {
        toast.warning(message, 6000)
      } else {
        toast.success(message)
      }
      await loadAll(false)
    } else {
      toast.error(res.error || '导入失败，请确认对应浏览器已登录 Google AI Studio (PG)')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '导入失败')
  } finally {
    loading.value = false
  }
}

async function removeOfflineInstance(instanceId: string, label: string) {
  if (deletingInstanceId.value) return
  deletingInstanceId.value = instanceId
  try {
    await poolApi.deleteOfflineExtensionInstance(instanceId)
    toast.success(`已移除离线空记录：${label}`)
    await loadAll(false)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '移除离线记录失败')
  } finally {
    deletingInstanceId.value = null
  }
}

async function toggleExtensionConsentMode() {
  if (switchingConsent.value) return
  const nextConsent: 'accepted' | 'declined' =
    extensionStatus.value?.consent === 'accepted' ? 'declined' : 'accepted'
  switchingConsent.value = true
  try {
    const res = await poolApi.updateExtensionConsent(nextConsent)
    extensionStatus.value = res.status
    if (nextConsent === 'accepted') {
      toast.success('已切换为「扩展同步模式」，本机浏览器安装扩展后将免密自动同步 Cookie')
    } else {
      toast.success('已切换为「手动导入模式」，将不再弹出扩展版本提醒；若日后安装扩展会自动重新启用')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '切换同步模式失败')
  } finally {
    switchingConsent.value = false
  }
}

async function openPgAndSync() {
  loading.value = true
  try {
    const res = await poolApi.triggerExtensionSync({
      open_browser: true,
      force_tab: false,
      reason: 'cookies_view_open_pg',
    })
    if (res.ok) {
      toast.success(res.message || '已在您的浏览器打开 Google PG 并完成同步')
      await loadAll(false)
    } else {
      toast.error(res.error || '未能完成 PG 同步')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '打开 Google PG 失败')
  } finally {
    loading.value = false
  }
}

async function refreshCookiesNow(accountId?: string) {
  loading.value = true
  if (shouldNotifyBrowserWakeForRenewal(accountId)) {
    toast.info('正在后台唤醒所属浏览器续期 Cookie（空白页停留约 3.5 秒后自动最小化收起）...', 5500)
  }
  try {
    await poolApi.refreshCookies(accountId ? [accountId] : undefined)
    await loadAll(false)
    const s = cookieStatus.value
    toast.success(accountId ? '已为该账号续期 Cookie' : `续期完成：成功 ${s?.ok ?? 0}，失败 ${s?.failed ?? 0}`)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '续期失败')
  } finally {
    loading.value = false
  }
}

async function browserRefreshOne(accountId: string) {
  loading.value = true
  if (shouldNotifyBrowserWakeForRenewal(accountId)) {
    toast.info('正在后台唤醒所属浏览器续期 Cookie（空白页停留约 3.5 秒后自动最小化收起）...', 5500)
  }
  try {
    const res = await poolApi.browserRefresh(accountId)
    if (res.ok) {
      toast.success(res.changed ? `扩展刷新成功：更新 ${res.changed} 项 Cookie` : '扩展已同步最新 Cookie')
      await loadAll(false)
    } else if (res.needs_login) {
      toast.error('当前浏览器尚未登录 Google PG，请点「打开 PG 登录」在浏览器里登录一次')
    } else {
      toast.error(res.error || '刷新未成功')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '刷新失败')
  } finally {
    loading.value = false
  }
}

function abortableSleep(ms: number, signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return Promise.resolve(false)
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer)
      resolve(false)
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort)
      resolve(true)
    }, ms)
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

async function browserLoginOne(accountId: string) {
  if (activeLoginPolls.has(accountId)) {
    toast.info('该账号已在等待浏览器登录同步中，请勿重复点击')
    return
  }
  const controller = new AbortController()
  activeLoginPolls.set(accountId, controller)
  try {
    const res = await poolApi.browserLogin(accountId)
    if (unmounted || controller.signal.aborted) return
    if (!res.started) {
      toast.error(res.error || '未能启动真实浏览器同步')
      return
    }
    const opened = res.opened_browser
    toast.success(
      `已在 ${opened?.browser_label || '账号所属浏览器'} 打开 u/${opened?.auth_user || '0'} 的 Google PG，扩展会自动同步`,
    )
    for (let i = 0; i < 60; i += 1) {
      const okSleep = await abortableSleep(2500, controller.signal)
      if (!okSleep || unmounted || controller.signal.aborted) return
      const st = await poolApi.browserLoginStatus(accountId, controller.signal)
      if (unmounted || controller.signal.aborted) return
      if (!st.running) {
        if (st.ok) {
          toast.success('同步成功，号池 Cookie 已更新')
          await loadAll(false)
        } else {
          toast.error(st.error || '等待扩展同步超时')
        }
        return
      }
    }
    if (!unmounted && !controller.signal.aborted) {
      toast.error('等待扩展同步超时，请确认浏览器已登录并已开启扩展同步')
    }
  } catch (err) {
    if (unmounted || controller.signal.aborted) return
    toast.error(err instanceof Error ? err.message : '打开浏览器失败')
  } finally {
    if (activeLoginPolls.get(accountId) === controller) {
      activeLoginPolls.delete(accountId)
    }
  }
}

function cookieAgeText(minutes: number | null | undefined) {
  if (minutes === null || minutes === undefined) return '未知'
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${Math.round(minutes)} 分钟前`
  if (minutes < 1440) return `${(minutes / 60).toFixed(1)} 小时前`
  return `${(minutes / 1440).toFixed(1)} 天前`
}

onMounted(() => void loadAll(true))
onUnmounted(() => {
  unmounted = true
  for (const ctrl of activeLoginPolls.values()) {
    ctrl.abort()
  }
  activeLoginPolls.clear()
})
usePolling(() => void loadAll(false), 15000)
</script>

<template>
  <div class="space-y-5">
    <!-- 顶部扩展同步状态 & 定时策略卡片 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="flex items-center gap-2.5">
          <KeyRound class="w-5 h-5 text-brand-600" />
          <div>
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="text-base font-bold text-slate-900">真实浏览器扩展 · Cookie 同步与续期</h2>
              <span
                v-if="extensionStatus"
                class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-semibold"
                :class="extensionStatus.connected
                  ? 'border-brand-200 bg-brand-50 text-brand-700'
                  : extensionStatus.consent === 'declined'
                    ? 'border-slate-200 bg-slate-50 text-slate-600'
                    : 'border-amber-200 bg-amber-50 text-amber-700'"
              >
                <CheckCircle2 v-if="extensionStatus.connected" class="w-3 h-3" />
                <ShieldAlert v-else class="w-3 h-3" />
                {{
                  extensionStatus.connected
                    ? `在线 ${extensionStatus.connected_count || 1} 个浏览器实例`
                    : extensionStatus.consent === 'declined'
                      ? '手动导入模式（未装扩展）'
                      : '扩展未连接'
                }}
              </span>
              <button
                v-if="extensionStatus"
                type="button"
                class="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 hover:bg-slate-100 px-2.5 py-0.5 text-[11px] font-medium text-slate-600 transition-colors cursor-pointer disabled:opacity-50"
                :disabled="switchingConsent"
                @click="toggleExtensionConsentMode"
              >
                {{
                  extensionStatus.consent === 'accepted'
                    ? '切回手动导入模式'
                    : '启用扩展同步模式'
                }}
              </button>
            </div>
            <p class="mt-0.5 text-xs text-slate-500">
              常规同步与后台续期严格遵循「只更新号池已有账号」；可在 Edge / Chrome / Firefox 多配置文件或火狐多容器中安装扩展，突破单浏览器 10 账号限制。
            </p>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <Button variant="primary" size="sm" :loading="loading" @click="importAllFromBrowsers()">
            <Download class="w-3.5 h-3.5" />
            <span>一键导入扩展 Cookie</span>
          </Button>
          <Button
            variant="outline"
            size="sm"
            title="导入不属于本机扩展的其他 Google PG Cookie（可正常调用，仅无法使用扩展自动保活）"
            @click="importModalOpen = true"
          >
            <Upload class="w-3.5 h-3.5" />
            <span>手动导入外部 Cookie</span>
          </Button>
          <Button variant="outline" size="sm" :loading="loading" @click="openPgAndSync()">
            <ExternalLink class="w-3.5 h-3.5" />
            <span>启动已启用浏览器 PG</span>
          </Button>
          <Button variant="outline" size="sm" :loading="loading" @click="refreshCookiesNow()">
            <RefreshCw class="w-3.5 h-3.5" />
            <span>立即全部续期</span>
          </Button>
        </div>
      </div>

      <div
        v-if="extensionStatus?.last_sync_result?.message"
        class="rounded-xl border border-brand-200 bg-brand-50 px-3.5 py-2 text-xs text-brand-800 flex flex-wrap items-center justify-between gap-2"
      >
        <span>最近扩展同步：{{ extensionStatus.last_sync_result.message }}</span>
        <span v-if="cookieStatus?.last_run_text" class="font-mono text-[11px] text-brand-700">
          上次批量续期：{{ cookieStatus.last_run_text }} · 成功 {{ cookieStatus.ok }} / 失败 {{ cookieStatus.failed }}
        </span>
      </div>

      <!-- 续期策略参数 -->
      <div class="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border border-slate-200/80 bg-slate-50/70 px-3.5 py-2.5 text-xs">
        <label class="flex items-center gap-1.5 text-slate-700 cursor-pointer">
          <input v-model="form.enabled" type="checkbox" class="h-3.5 w-3.5 accent-brand-600">
          <span>开启自动续期</span>
        </label>

        <label class="flex items-center gap-1.5 text-slate-700">
          <span>网关续期间隔</span>
          <input
            v-model.number="form.interval_minutes"
            type="number"
            min="1"
            max="240"
            class="w-16 rounded-lg border border-slate-200 bg-white px-2 py-1 text-right font-mono"
          >
          <span>分钟</span>
        </label>

        <label class="flex items-center gap-1.5 text-slate-700">
          <span>扩展推送间隔</span>
          <input
            v-model.number="form.extension_interval_minutes"
            type="number"
            min="1"
            max="240"
            class="w-16 rounded-lg border border-slate-200 bg-white px-2 py-1 text-right font-mono"
          >
          <span>分钟</span>
        </label>

        <label class="flex items-center gap-1.5 text-slate-700 cursor-pointer">
          <input v-model="form.refresh_on_expired" type="checkbox" class="h-3.5 w-3.5 accent-brand-600">
          <span>401 时先触发刷新再切换</span>
        </label>

        <div class="ml-auto">
          <Button variant="primary" size="sm" :loading="saving" :disabled="!formInitialized || loading" @click="saveConfig">
            <Save class="w-3.5 h-3.5" />
            <span>{{ formInitialized ? '保存策略（即时生效）' : '等待配置加载...' }}</span>
          </Button>
        </div>
      </div>

      <div class="rounded-xl border border-slate-200/70 bg-slate-50/50 px-3.5 py-2 text-[11px] leading-relaxed text-slate-600">
        Windows 本地保活提示：在本机 Chrome / Edge / Firefox 安装扩展并登录 Google PG 后，桌面程序会在后台配合扩展自动维持全部账号登录态。
      </div>
    </div>

    <!-- 多浏览器与多配置文件管理（自动拉起开关 + 各自名下账号） -->
    <div class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2 flex-wrap">
          <Globe class="w-4 h-4 text-brand-600" />
          <h3 class="text-sm font-semibold text-slate-900">已安装扩展的浏览器与配置文件</h3>
          <span class="text-xs text-slate-400">
            （Edge / Chrome 加载 extension 目录，Firefox 加载 extension-firefox 目录即可多开另一组 10 账号）
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            :loading="openingGuideKind === 'chromium'"
            @click="openInstallGuide('chromium')"
          >
            <Puzzle class="w-3.5 h-3.5 text-brand-600" />
            <span>安装 Chrome/Edge 扩展</span>
          </Button>
          <Button
            variant="outline"
            size="sm"
            :loading="openingGuideKind === 'firefox'"
            @click="openInstallGuide('firefox')"
          >
            <Puzzle class="w-3.5 h-3.5 text-amber-600" />
            <span>安装 Firefox 扩展</span>
          </Button>
          <Button variant="outline" size="sm" :loading="loading" @click="launchBrowserPg()">
            <ExternalLink class="w-3.5 h-3.5" /><span>一键启动全部已勾选浏览器</span>
          </Button>
        </div>
      </div>

      <div
        v-if="!browsersData?.profiles?.length && !browsersData?.instances?.length"
        class="rounded-xl border border-dashed border-slate-200 p-6 text-center text-xs text-slate-500 space-y-3"
      >
        <p>
          暂未检测到已加载扩展的 Chrome / Edge / Firefox 配置文件。点击下方按钮会自动为您打开扩展文件夹、复制路径并展示 3 步傻瓜安装指引：
        </p>
        <div class="flex flex-wrap items-center justify-center gap-2.5">
          <Button
            variant="outline"
            size="sm"
            :loading="openingGuideKind === 'chromium'"
            @click="openInstallGuide('chromium')"
          >
            <FolderOpen class="w-3.5 h-3.5 text-brand-600" />
            <span>安装 Chrome/Edge 扩展</span>
          </Button>
          <Button
            variant="outline"
            size="sm"
            :loading="openingGuideKind === 'firefox'"
            @click="openInstallGuide('firefox')"
          >
            <FolderOpen class="w-3.5 h-3.5 text-amber-600" />
            <span>安装 Firefox 扩展</span>
          </Button>
        </div>
      </div>

      <div v-else class="grid grid-cols-1 md:grid-cols-2 gap-3">
        <div
          v-for="prof in (browsersData?.profiles || [])"
          :key="prof.profile_key"
          class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-2.5"
        >
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="text-sm font-bold text-slate-900">{{ prof.display_name }}</span>
                <span
                  class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                  :class="prof.connected
                    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                    : 'border-slate-200 bg-white text-slate-500'"
                >
                  {{ prof.connected ? '扩展在线' : '未运行' }}
                </span>
                <button
                  type="button"
                  class="text-[11px] text-brand-600 hover:underline cursor-pointer"
                  @click="renameProfile(prof.profile_key, prof.display_name)"
                >
                  改名
                </button>
              </div>
              <div class="text-[11px] font-mono text-slate-400 mt-0.5">
                {{ prof.browser_name }} · {{ prof.profile_dir }}
                <span v-if="prof.gaia_email"> · {{ prof.gaia_email }}</span>
              </div>
            </div>

            <div class="flex items-center gap-2 shrink-0">
              <label class="inline-flex items-center gap-1.5 text-xs text-slate-700 cursor-pointer bg-white border border-slate-200 rounded-lg px-2 py-1">
                <input
                  type="checkbox"
                  :checked="prof.auto_launch"
                  class="h-3.5 w-3.5 accent-brand-600"
                  @change="toggleProfileAutoLaunch(prof.profile_key, ($event.target as HTMLInputElement).checked)"
                >
                <span>启动时打开 PG</span>
              </label>
              <Button
                v-if="prof.extension_installed && prof.extension_enabled !== false"
                variant="primary"
                size="sm"
                :loading="loading"
                title="若该浏览器未运行，将仅在后台拉起当前浏览器配置并导入账号"
                @click="importAllFromBrowsers({
                  instanceId: prof.connected && prof.instance_id ? prof.instance_id : undefined,
                  profileKey: prof.profile_key,
                })"
              >
                <Download class="w-3 h-3" /><span>导入账号</span>
              </Button>
              <Button variant="outline" size="sm" @click="launchBrowserPg(prof.profile_key)">
                <ExternalLink class="w-3 h-3" /><span>打开</span>
              </Button>
            </div>
          </div>

          <!-- 名下账号列表 -->
          <div class="rounded-lg border border-slate-200/70 bg-white px-3 py-2 text-[11px]">
            <div class="text-slate-500 mb-1">
              名下号池账号：<b class="font-mono text-slate-800">{{ prof.accounts?.length || 0 }}</b> 个
            </div>
            <div v-if="prof.accounts?.length" class="flex flex-wrap gap-1.5">
              <span
                v-for="acc in prof.accounts"
                :key="acc.id"
                class="inline-flex items-center gap-1 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-slate-700"
              >
                <span>{{ acc.email || acc.name }}</span>
                <span class="text-slate-400">u/{{ acc.auth_user }}</span>
              </span>
            </div>
            <div v-else class="text-slate-400">
              尚未关联号池账号，打开该浏览器并点「一键导入所有 Cookie」即可归入新凭据组。
            </div>
          </div>
        </div>
      </div>

      <!-- 若存在自定义扩展实例（如非默认目录）也列出来 -->
      <div
        v-if="browsersData?.instances?.length"
        class="pt-2 border-t border-slate-100 flex flex-wrap items-center gap-2 text-[11px] text-slate-500"
      >
        <span>已记录扩展实例：</span>
        <span
          v-for="inst in browsersData.instances"
          :key="inst.instance_id"
          class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-mono"
          :class="inst.connected ? 'border-brand-200 bg-brand-50 text-brand-800' : 'border-slate-200 bg-slate-50 text-slate-500'"
        >
          <span>{{ inst.browser_label }} ({{ inst.accounts.length }} 账号 · {{ inst.connected ? '在线' : '离线' }})</span>
          <button
            v-if="!inst.connected && inst.accounts.length === 0"
            type="button"
            class="ml-0.5 inline-flex items-center justify-center rounded-full p-0.5 text-slate-400 hover:bg-rose-100 hover:text-rose-600 transition-colors cursor-pointer disabled:opacity-40"
            :disabled="deletingInstanceId === inst.instance_id"
            title="删除这条已离线的 0 账号空扩展记录"
            @click="removeOfflineInstance(inst.instance_id, inst.browser_label)"
          >
            <X class="w-3 h-3" />
          </button>
        </span>
      </div>
    </div>

    <!-- 各账号 Cookie 状态表 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white shadow-2xs overflow-hidden">
      <div class="px-5 py-3.5 border-b border-slate-100 flex items-center justify-between">
        <h3 class="text-sm font-semibold text-slate-800">号池账号 Cookie 状态明细</h3>
        <span class="text-xs text-slate-400 font-mono">{{ cookieStatus?.rows?.length || 0 }} 个账号</span>
      </div>

      <div v-if="!cookieStatus?.rows?.length" class="p-8 text-center text-xs text-slate-400">
        号池暂无账号，请先在「账号与号池」导入 Cookie。
      </div>

      <div v-else class="overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="bg-slate-50 text-slate-500 border-b border-slate-100">
            <tr>
              <th class="px-4 py-2.5 font-medium whitespace-nowrap">账号</th>
              <th class="px-4 py-2.5 font-medium whitespace-nowrap">Cookie 年龄</th>
              <th class="px-4 py-2.5 font-medium whitespace-nowrap">上次成功</th>
              <th class="px-4 py-2.5 font-medium whitespace-nowrap">状态</th>
              <th class="px-4 py-2.5 font-medium text-right whitespace-nowrap">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="row in cookieStatus.rows" :key="row.id" class="hover:bg-slate-50/70">
              <td class="px-4 py-2.5">
                <div class="flex items-center gap-1.5 flex-wrap">
                  <span class="font-medium text-slate-800">{{ row.email || row.id }}</span>
                  <span
                    v-if="row.extension_bound"
                    class="inline-flex items-center rounded-full border border-emerald-200 bg-emerald-50 px-1.5 py-0.2 text-[10px] font-medium text-emerald-700"
                    :title="`已绑定本机浏览器扩展：${row.bound_browser_label || '浏览器扩展'}`"
                  >
                    扩展保活{{ row.bound_browser_label ? ` · ${row.bound_browser_label}` : '' }}
                  </span>
                  <span
                    v-else
                    class="inline-flex items-center rounded-full border border-slate-200 bg-slate-100 px-1.5 py-0.2 text-[10px] font-medium text-slate-600"
                    title="外部手动导入的 Google PG Cookie，未绑定本机浏览器扩展，可正常调用但无法使用扩展自动保活"
                  >
                    外部导入 · 无法扩展保活
                  </span>
                </div>
                <div class="text-[11px] font-mono text-slate-400">u/{{ row.auth_user }} · {{ row.id }}</div>
              </td>
              <td class="px-4 py-2.5 whitespace-nowrap text-slate-600 font-mono">
                {{ cookieAgeText(row.age_minutes) }}
              </td>
              <td class="px-4 py-2.5 whitespace-nowrap font-mono text-slate-400">
                {{ row.last_ok_text || '-' }}
              </td>
              <td class="px-4 py-2.5 whitespace-nowrap">
                <span
                  v-if="row.needs_verification"
                  class="inline-flex items-center whitespace-nowrap rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800"
                >需身份验证</span>
                <span
                  v-else-if="row.ok === true"
                  class="inline-flex items-center whitespace-nowrap rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                >正常{{ row.changed ? ' · 已续期' : '' }}</span>
                <span
                  v-else-if="row.ok === false"
                  class="inline-flex items-center whitespace-nowrap rounded-full border border-rose-200 bg-rose-50 px-2 py-0.5 text-[11px] font-medium text-rose-700"
                  :title="row.error || ''"
                >{{ row.note || row.error || '失效' }}</span>
                <span v-else-if="!row.extension_bound" class="text-slate-500">外部导入（可正常调用）</span>
                <span v-else class="text-slate-400">待续期</span>
              </td>
              <td class="px-4 py-2.5 text-right whitespace-nowrap">
                <div class="inline-flex items-center gap-1.5">
                  <template v-if="row.extension_bound">
                    <Button variant="outline" size="sm" :loading="loading" @click="browserRefreshOne(row.id)">
                      <RefreshCw class="w-3 h-3" /><span>扩展无感知刷新</span>
                    </Button>
                    <Button variant="outline" size="sm" @click="browserLoginOne(row.id)">
                      <KeyRound class="w-3 h-3" /><span>打开 PG 登录</span>
                    </Button>
                  </template>
                  <template v-else>
                    <Button
                      variant="outline"
                      size="sm"
                      title="该账号为外部导入 Cookie，无法使用扩展保活，过期后可点此手动重新导入"
                      @click="importModalOpen = true"
                    >
                      <Upload class="w-3 h-3" /><span>重新导入</span>
                    </Button>
                  </template>
                  <Button variant="outline" size="sm" :loading="loading" @click="refreshCookiesNow(row.id)">
                    <span>续期</span>
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 扩展模式下随时可手动导入外部 Google PG Cookie -->
    <CookieImportModal v-model="importModalOpen" @imported="loadAll(false)" />

    <!-- 一键扩展安装 3 步傻瓜指引弹窗 -->
    <Modal
      v-model="installGuideOpen"
      max-width="xl"
      :title="installGuideKind === 'firefox' ? 'Firefox 浏览器扩展安装指引' : 'Chrome / Edge 浏览器扩展 3 步安装指引'"
    >
      <div class="space-y-4 text-xs leading-relaxed text-slate-700">
        <!-- 顶部切换芯片 -->
        <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200/80 bg-slate-50/80 px-3 py-2">
          <div class="inline-flex items-center gap-1.5">
            <button
              type="button"
              class="rounded-lg px-2.5 py-1 text-xs font-semibold transition-colors cursor-pointer"
              :class="installGuideKind === 'chromium'
                ? 'bg-brand-600 text-white shadow-2xs'
                : 'bg-white border border-slate-200 text-slate-600 hover:bg-slate-100'"
              @click="openInstallGuide('chromium')"
            >
              Chrome / Edge 扩展
            </button>
            <button
              type="button"
              class="rounded-lg px-2.5 py-1 text-xs font-semibold transition-colors cursor-pointer"
              :class="installGuideKind === 'firefox'
                ? 'bg-amber-600 text-white shadow-2xs'
                : 'bg-white border border-slate-200 text-slate-600 hover:bg-slate-100'"
              @click="openInstallGuide('firefox')"
            >
              Firefox 扩展
            </button>
          </div>
          <Button
            variant="outline"
            size="sm"
            :loading="openingGuideKind !== null"
            @click="openInstallGuide(installGuideKind)"
          >
            <FolderOpen class="w-3.5 h-3.5" />
            <span>重新打开扩展文件夹</span>
          </Button>
        </div>

        <!-- Chrome / Edge 3 步傻瓜指引 -->
        <template v-if="installGuideKind === 'chromium'">
          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-2">
            <div class="font-bold text-slate-900">
              第 1 步：打开浏览器扩展管理页，开启「开发人员模式」
            </div>
            <p class="text-slate-600">
              在 Edge 地址栏粘贴输入 <code class="rounded bg-white border border-slate-200 px-1.5 py-0.5 font-mono text-slate-900">edge://extensions</code>（或 Chrome 输入 <code class="rounded bg-white border border-slate-200 px-1.5 py-0.5 font-mono text-slate-900">chrome://extensions</code>）回车，打开页面右上角或左侧的 <strong>「开发人员模式」</strong> 开关。
            </p>
            <div class="flex flex-wrap items-center gap-2 pt-0.5">
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white hover:border-brand-400 px-2.5 py-1 text-[11px] font-medium text-slate-700 cursor-pointer"
                @click="copyGuideText('edge://extensions', 'url-edge-ext', '已复制 edge://extensions，请粘贴到 Edge 地址栏回车')"
              >
                <Check v-if="copied === 'url-edge-ext'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                <span>复制 edge://extensions</span>
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white hover:border-brand-400 px-2.5 py-1 text-[11px] font-medium text-slate-700 cursor-pointer"
                @click="copyGuideText('chrome://extensions', 'url-chrome-ext', '已复制 chrome://extensions，请粘贴到 Chrome 地址栏回车')"
              >
                <Check v-if="copied === 'url-chrome-ext'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                <span>复制 chrome://extensions</span>
              </button>
            </div>
          </div>

          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-1.5">
            <div class="font-bold text-slate-900">
              第 2 步：点击「加载解压缩的扩展 / 加载已解压的扩展程序」
            </div>
            <p class="text-slate-600">
              开启开发人员模式后，点击页面上方出现的 <strong>「加载解压缩的扩展」</strong>（Chrome 为 <strong>「加载已解压的扩展程序」</strong>）按钮。
            </p>
          </div>

          <div class="rounded-xl border border-brand-200 bg-brand-50/60 p-3.5 space-y-2">
            <div class="font-bold text-slate-900">
              第 3 步：选择刚为您打开的 <code class="font-mono text-brand-700">extension</code> 文件夹
            </div>
            <p class="text-slate-700">
              目录路径已自动复制！您可以在弹出的「选择文件夹」窗口地址栏直接按 <kbd class="rounded border border-slate-300 bg-white px-1.5 py-0.5 font-mono text-[11px]">Ctrl + V</kbd> 粘贴并回车，点「选择文件夹」即安装完成。
            </p>
            <div class="flex items-center justify-between gap-2 rounded-lg border border-brand-200 bg-white px-3 py-2">
              <span class="font-mono text-[11px] text-slate-800 truncate select-all">
                {{ installGuidePaths.directory || 'extension' }}
              </span>
              <button
                type="button"
                class="shrink-0 inline-flex items-center gap-1 rounded-lg border border-brand-200 bg-brand-50 hover:bg-brand-100 px-2.5 py-1 text-[11px] font-semibold text-brand-700 cursor-pointer"
                @click="copyGuideText(installGuidePaths.directory || 'extension', 'guide-cr-dir', '已复制 extension 扩展目录路径')"
              >
                <Check v-if="copied === 'guide-cr-dir'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5" />
                <span>{{ copied === 'guide-cr-dir' ? '已复制路径' : '复制扩展目录路径' }}</span>
              </button>
            </div>
          </div>
        </template>

        <!-- Firefox 双模式傻瓜指引 -->
        <template v-else>
          <div class="rounded-xl border border-amber-200 bg-amber-50/60 p-3.5 space-y-2.5">
            <div class="font-bold text-slate-900">
              方式一（推荐 · Firefox ESR / Developer Edition 永久安装）
            </div>
            <ol class="list-decimal list-inside space-y-2 text-slate-700">
              <li>
                地址栏输入 <code class="rounded bg-white border border-amber-200 px-1.5 py-0.5 font-mono text-slate-900">about:config</code> 回车 → 搜索 <code class="rounded bg-white border border-amber-200 px-1.5 py-0.5 font-mono text-slate-900">xpinstall.signatures.required</code> → 双击设为 <strong>false</strong>。
                <div class="mt-1.5 flex flex-wrap items-center gap-2 pl-4">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white hover:border-amber-400 px-2.5 py-1 text-[11px] font-medium text-slate-700 cursor-pointer"
                    @click="copyGuideText('about:config', 'ff-about-cfg', '已复制 about:config')"
                  >
                    <Check v-if="copied === 'ff-about-cfg'" class="w-3.5 h-3.5 text-emerald-600" />
                    <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                    <span>复制 about:config</span>
                  </button>
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white hover:border-amber-400 px-2.5 py-1 text-[11px] font-medium text-slate-700 cursor-pointer"
                    @click="copyGuideText('xpinstall.signatures.required', 'ff-xpinstall-key', '已复制 xpinstall.signatures.required')"
                  >
                    <Check v-if="copied === 'ff-xpinstall-key'" class="w-3.5 h-3.5 text-emerald-600" />
                    <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                    <span>复制 xpinstall.signatures.required</span>
                  </button>
                </div>
              </li>
              <li>
                地址栏输入 <code class="rounded bg-white border border-amber-200 px-1.5 py-0.5 font-mono text-slate-900">about:addons</code> 回车，把刚刚为您打开并高亮定位的 <code class="font-mono font-semibold text-amber-900">aistudio-pg-cookie-sync.xpi</code> 直接拖进火狐页面点击「添加」即可永久安装。
                <div class="mt-1.5 flex flex-wrap items-center gap-2 pl-4">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white hover:border-amber-400 px-2.5 py-1 text-[11px] font-medium text-slate-700 cursor-pointer"
                    @click="copyGuideText('about:addons', 'ff-about-addons', '已复制 about:addons')"
                  >
                    <Check v-if="copied === 'ff-about-addons'" class="w-3.5 h-3.5 text-emerald-600" />
                    <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                    <span>复制 about:addons</span>
                  </button>
                </div>
              </li>
            </ol>
          </div>

          <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 space-y-2">
            <div class="font-bold text-slate-900">
              方式二（Firefox 普通正式版临时加载）
            </div>
            <p class="text-slate-600">
              地址栏输入 <code class="rounded bg-white border border-slate-200 px-1.5 py-0.5 font-mono text-slate-900">about:debugging#/runtime/this-firefox</code> 回车 → 点击 <strong>「临时载入附加组件…」</strong> → 选择 <code class="font-mono">extension-firefox</code> 目录下的 <code class="font-mono">.xpi</code> 或 <code class="font-mono">manifest.json</code> 文件即可。
            </p>
            <div class="flex flex-wrap items-center gap-2">
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white hover:border-brand-400 px-2.5 py-1 text-[11px] font-medium text-slate-700 cursor-pointer"
                @click="copyGuideText('about:debugging#/runtime/this-firefox', 'ff-about-debug', '已复制 about:debugging#/runtime/this-firefox')"
              >
                <Check v-if="copied === 'ff-about-debug'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                <span>复制 about:debugging#/runtime/this-firefox</span>
              </button>
            </div>
            <div class="flex items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2">
              <span class="font-mono text-[11px] text-slate-800 truncate select-all">
                {{ installGuidePaths.targetPath || installGuidePaths.directory || 'extension-firefox' }}
              </span>
              <button
                type="button"
                class="shrink-0 inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 hover:bg-slate-100 px-2.5 py-1 text-[11px] font-semibold text-slate-700 cursor-pointer"
                @click="copyGuideText(installGuidePaths.targetPath || installGuidePaths.directory || 'extension-firefox', 'guide-ff-path', '已复制 Firefox 扩展文件路径')"
              >
                <Check v-if="copied === 'guide-ff-path'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5" />
                <span>{{ copied === 'guide-ff-path' ? '已复制路径' : '复制文件路径' }}</span>
              </button>
            </div>
          </div>
        </template>
      </div>

      <template #footer>
        <Button variant="primary" size="sm" @click="installGuideOpen = false">
          <span>我知道了</span>
        </Button>
      </template>
    </Modal>
  </div>
</template>
