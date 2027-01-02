<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePolling } from '@/composables/usePolling.ts'
import type {
  BrowsersOverviewResponse,
  CookieKeepalive,
  ExtensionSyncStatus,
} from '@/types/pool.ts'
import Button from '@/components/ui/Button.vue'
import CookieImportModal from '@/components/modals/CookieImportModal.vue'
import {
  CheckCircle2,
  Download,
  ExternalLink,
  Globe,
  KeyRound,
  RefreshCw,
  Save,
  ShieldAlert,
  Upload,
} from 'lucide-vue-next'

const toast = useToastStore()

const cookieStatus = ref<CookieKeepalive | null>(null)
const extensionStatus = ref<ExtensionSyncStatus | null>(null)
const browsersData = ref<BrowsersOverviewResponse | null>(null)
const loading = ref(false)
const saving = ref(false)
const switchingConsent = ref(false)
const importModalOpen = ref(false)
const directRotateConfirmOpen = ref(false)
const togglingDirectRotate = ref(false)
const formInitialized = ref(false)
const activeLoginPolls = new Map<string, AbortController>()
let unmounted = false

const form = ref({
  enabled: true,
  interval_minutes: 5,
  refresh_on_expired: true,
  allow_direct_rotate: false,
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
    allow_direct_rotate: Boolean(cfg.allow_direct_rotate),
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
  const currentlyOn = Boolean(cookieStatus.value?.config?.allow_direct_rotate)
  if (!currentlyOn && form.value.allow_direct_rotate) {
    directRotateConfirmOpen.value = true
    return
  }
  saving.value = true
  try {
    const res = await poolApi.updateCookieConfig({
      enabled: form.value.enabled,
      interval_minutes: Number(form.value.interval_minutes),
      refresh_on_expired: form.value.refresh_on_expired,
      allow_direct_rotate: form.value.allow_direct_rotate,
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

function requestToggleDirectRotate() {
  if (!formInitialized.value) {
    toast.error('当前续期配置尚未加载成功，请稍候重试')
    return
  }
  if (!form.value.allow_direct_rotate) {
    directRotateConfirmOpen.value = true
  } else {
    void applyDirectRotate(false)
  }
}

async function applyDirectRotate(enable: boolean) {
  togglingDirectRotate.value = true
  try {
    await poolApi.updateCookieConfig({
      enabled: form.value.enabled,
      interval_minutes: Number(form.value.interval_minutes),
      refresh_on_expired: form.value.refresh_on_expired,
      allow_direct_rotate: enable,
      browser_mode: enable ? 'off' : form.value.browser_mode,
      browser_interval_minutes: Number(form.value.browser_interval_minutes),
      extension_interval_minutes: Number(form.value.extension_interval_minutes),
    })
    directRotateConfirmOpen.value = false
    if (enable) {
      toast.warning(
        '已开启「纯 VPS 无人值守直连续期」，并自动禁用扩展保活（避免双端同时在线触发风控登出）',
        6500,
      )
    } else {
      toast.success('已关闭「纯 VPS 无人值守直连续期」。如需恢复自动保活，请点上方「启用扩展同步模式」。', 5000)
    }
    await loadAll(true)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '切换失败')
  } finally {
    togglingDirectRotate.value = false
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

async function importAllFromBrowsers(instanceId?: string) {
  loading.value = true
  try {
    const res = await poolApi.triggerExtensionSync({
      instance_id: instanceId || undefined,
      mode: 'import_all',
      force_tab: false,
      reason: instanceId ? 'cookies_view_import_profile' : 'cookies_view_import_all',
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

        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer disabled:opacity-50"
          :class="form.allow_direct_rotate
            ? 'border-amber-400 bg-amber-100 text-amber-900 hover:bg-amber-200/70'
            : 'border-slate-300 bg-white text-slate-700 hover:border-amber-400 hover:text-amber-800'"
          :disabled="!formInitialized || togglingDirectRotate || saving"
          title="仅建议无浏览器扩展的纯 Linux VPS / Docker 环境开启；开启后将自动禁用扩展保活，防止与桌面浏览器同时在线触发风控登出"
          @click="requestToggleDirectRotate"
        >
          <span
            class="h-2 w-2 rounded-full"
            :class="form.allow_direct_rotate ? 'bg-amber-600' : 'bg-slate-300'"
          />
          <span>{{ form.allow_direct_rotate ? '纯 VPS 直连续期：已开启' : '纯 VPS 无人值守直连续期（默认关）' }}</span>
        </button>

        <div class="ml-auto">
          <Button variant="primary" size="sm" :loading="saving" :disabled="!formInitialized || loading" @click="saveConfig">
            <Save class="w-3.5 h-3.5" />
            <span>{{ formInitialized ? '保存策略（即时生效）' : '等待配置加载...' }}</span>
          </Button>
        </div>
      </div>

      <div
        v-if="form.allow_direct_rotate"
        class="rounded-xl border border-amber-200 bg-amber-50/90 px-3.5 py-2.5 text-[11px] leading-relaxed text-amber-900 flex flex-wrap items-center justify-between gap-2"
      >
        <span>
          <b>纯 VPS 无人值守直连续期已开启（扩展保活已自动禁用）：</b>后端将直接用 Python 请求 Google RotateCookies 维持会话。请勿同时在本地桌面浏览器长期登录使用同一批账号，以免双端争抢轮换触发风控登出。
        </span>
        <button
          type="button"
          class="shrink-0 rounded-lg border border-amber-400 bg-white px-2.5 py-1 text-[11px] font-medium text-amber-900 hover:bg-amber-100 cursor-pointer disabled:opacity-50"
          :disabled="togglingDirectRotate"
          @click="applyDirectRotate(false)"
        >
          关闭直连续期
        </button>
      </div>
      <div
        v-else
        class="rounded-xl border border-slate-200/70 bg-slate-50/50 px-3.5 py-2 text-[11px] leading-relaxed text-slate-600"
      >
        <b>Linux VPS 部署提示：</b>无桌面环境的 VPS 有三种保活方式 —
        ① <b>推荐</b>：在你自己电脑的 Chrome / Edge / Firefox 安装扩展，把扩展弹窗里的「网关地址」改成 VPS 地址并填写后台管理密码，即可远程自动推送 Cookie；
        ② 纯 VPS 无人值守可点击上方「纯 VPS 无人值守直连续期（默认关）」（与桌面浏览器同时轮换可能触发风控登出）；
        ③ 也可运行 <code class="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[10px]">bash scripts/setup-linux-browser.sh</code> 在 VPS 部署 Xvfb + noVNC 虚拟桌面浏览器。详见 <code class="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[10px]">docs/LINUX_VPS_KEEPALIVE.md</code>。
      </div>
    </div>

    <!-- 多浏览器与多配置文件管理（自动拉起开关 + 各自名下账号） -->
    <div class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <Globe class="w-4 h-4 text-brand-600" />
          <h3 class="text-sm font-semibold text-slate-900">已安装扩展的浏览器与配置文件</h3>
          <span class="text-xs text-slate-400">
            （Edge / Chrome 加载 extension 目录，Firefox 加载 extension-firefox 目录即可多开另一组 10 账号）
          </span>
        </div>
        <Button variant="outline" size="sm" :loading="loading" @click="launchBrowserPg()">
          <ExternalLink class="w-3.5 h-3.5" /><span>一键启动全部已勾选浏览器</span>
        </Button>
      </div>

      <div
        v-if="!browsersData?.profiles?.length && !browsersData?.instances?.length"
        class="rounded-xl border border-dashed border-slate-200 p-6 text-center text-xs text-slate-400"
      >
        暂未检测到已加载扩展的 Chrome / Edge / Firefox 配置文件。请在 Chrome/Edge 加载 extension 目录，或在 Firefox 加载 extension-firefox 目录。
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
                v-if="prof.connected && prof.instance_id"
                variant="primary"
                size="sm"
                :loading="loading"
                @click="importAllFromBrowsers(prof.instance_id)"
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
          {{ inst.browser_label }} ({{ inst.accounts.length }} 账号 · {{ inst.connected ? '在线' : '离线' }})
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

    <!-- 开启纯 VPS 无人值守直连续期 确认与风控引导弹窗 -->
    <Teleport to="body">
      <div
        v-if="directRotateConfirmOpen"
        class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-4"
        @click.self="!togglingDirectRotate && (directRotateConfirmOpen = false)"
      >
        <div class="w-full max-w-md rounded-2xl border border-amber-200 bg-white p-5 shadow-2xl space-y-4">
          <div class="flex items-start gap-3">
            <div class="w-9 h-9 rounded-xl bg-amber-100 flex items-center justify-center shrink-0">
              <ShieldAlert class="w-5 h-5 text-amber-600" />
            </div>
            <div>
              <h3 class="text-sm font-bold text-slate-900">确认开启「纯 VPS 无人值守直连续期」？</h3>
              <p class="mt-0.5 text-[11px] text-slate-500">
                默认关闭，是为了防止与桌面浏览器同时在线触发 Google 风控登出
              </p>
            </div>
          </div>

          <div class="rounded-xl border border-amber-200/80 bg-amber-50/80 p-3 text-xs leading-relaxed text-amber-900 space-y-1.5">
            <div><b>开启后将自动执行：</b></div>
            <ul class="list-disc pl-4 space-y-1 text-[11px]">
              <li><b>自动禁用扩展保活</b>（停止扩展定时推送、关闭后台无感知刷新），改为后端 Python 无人值守直连 <code>RotateCookies</code>。</li>
              <li><b>严禁双端混用</b>：请勿同时在本地电脑浏览器长期登录并使用同一批 Google 账号。</li>
              <li><b>更稳妥的替代方案</b>：若你平时会开自己电脑，保持此项关闭，把本地电脑浏览器扩展的「网关地址」指向 VPS 地址 + 后台密码远程推送即可。</li>
              <li>若 VPS 内存充足，也可在顶栏点「安装浏览器」或运行 <code>scripts/setup-linux-browser.sh</code>。</li>
            </ul>
          </div>

          <div class="flex items-center justify-end gap-2 pt-1">
            <Button
              variant="outline"
              size="sm"
              :disabled="togglingDirectRotate"
              @click="directRotateConfirmOpen = false"
            >
              取消（保持关闭）
            </Button>
            <Button
              variant="primary"
              size="sm"
              class="!bg-amber-600 hover:!bg-amber-700"
              :loading="togglingDirectRotate"
              @click="applyDirectRotate(true)"
            >
              确认开启并禁用扩展保活
            </Button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
