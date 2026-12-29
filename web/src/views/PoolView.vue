<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePolling } from '@/composables/usePolling.ts'
import type {
  ActivityEntry,
  CookieKeepalive,
  EnhancementsConfig,
  ErrorRecord,
  ExtensionSyncStatus,
  LiveModel,
  ModelAliasesConfig,
  PoolModelUsage,
  PoolOverview,
  QuotaResetUpdate,
} from '@/types/pool.ts'
import Button from '@/components/ui/Button.vue'
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ExternalLink,
  Clock,
  Copy,
  KeyRound,
  Layers,
  RefreshCw,
  Plus,
  Power,
  Save,
  Trash2,
  Users,
  Wand2,
  Zap,
} from 'lucide-vue-next'

const accountsStore = useAccountsStore()
const systemStore = useSystemStore()
const toast = useToastStore()

const overview = ref<PoolOverview | null>(null)
const loading = ref(false)
const importing = ref(false)
const importText = ref('')
const namePrefix = ref('Google Account')
const importGroup = ref('default')
const selected = ref<string[]>([])

const resetModalOpen = ref(false)
const resetForm = ref<QuotaResetUpdate>({ timezone: 'Asia/Shanghai', hour: 16, minute: 0 })
const savingReset = ref(false)

const enh = ref<EnhancementsConfig | null>(null)
const aliasInfo = ref<ModelAliasesConfig | null>(null)
const savingEnh = ref(false)

const errors = ref<ErrorRecord[]>([])
const errorCapacity = ref(200)
const errorOpen = ref<string | null>(null)
const errorsLoading = ref(false)

// 调用记录（实时活动请求）
const activity = ref<ActivityEntry[]>([])
const activeCount = ref(0)
const activityTotals = ref<{
  ok: number
  error: number
  avg_ms: number
  cached_requests?: number
  total_cached_tokens?: number
}>({ ok: 0, error: 0, avg_ms: 0, cached_requests: 0, total_cached_tokens: 0 })
const activityLoading = ref(false)

// 实时模型列表（直接问 Google）
const liveModels = ref<LiveModel[]>([])
const liveLoading = ref(false)
const liveMeta = ref<{
  count: number
  elapsed_ms: number
  source: string
  probed: boolean
  email?: string | null
  tier?: string | null
} | null>(null)
const liveChatOnly = ref(true)

const TIMEZONE_OPTIONS = [
  { value: 'Asia/Shanghai', label: '北京时间 (Asia/Shanghai)' },
  { value: 'America/Los_Angeles', label: '美西时间 (America/Los_Angeles)' },
  { value: 'UTC', label: 'UTC' },
]

const rows = computed(() => accountsStore.accountRows)

const poolStats = computed(() => {
  const p = overview.value?.pool
  return {
    total: p?.total ?? rows.value.length,
    available: p?.available ?? 0,
    cooling: p?.cooling ?? 0,
    expired: p?.session_expired ?? 0,
    networkHold: p?.network_hold ?? 0,
    disabled: p?.disabled ?? 0,
  }
})

const resetCountdown = computed(() => {
  const secs = overview.value?.quota_reset?.seconds_remaining ?? 0
  const h = Math.floor(secs / 3600)
  const m = Math.floor((secs % 3600) / 60)
  const s = secs % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
})

const coolingModels = computed(() => {
  const raw = overview.value?.models_cooling || {}
  return Object.entries(raw)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 6)
})

const activeId = computed(() => accountsStore.activeId)

// 账号余量记忆与独立切换其它余量
const POOL_FOCUS_MODEL_KEY = 'aistudio_pool_focus_model'
const POOL_EXPANDED_ACCOUNTS_KEY = 'aistudio_pool_expanded_accounts'

function readStoredString(key: string, fallback = ''): string {
  try {
    return localStorage.getItem(key) ?? fallback
  } catch {
    return fallback
  }
}

function readStoredSet(key: string): Set<string> {
  try {
    const raw = localStorage.getItem(key)
    if (!raw) return new Set()
    const arr = JSON.parse(raw)
    return Array.isArray(arr) ? new Set(arr.map(String)) : new Set()
  } catch {
    return new Set()
  }
}

const focusModel = ref<string>(readStoredString(POOL_FOCUS_MODEL_KEY, ''))
const expandedAccountQuotas = ref<Set<string>>(readStoredSet(POOL_EXPANDED_ACCOUNTS_KEY))
const accountSearch = ref('')
const accountStatusFilter = ref<'all' | 'available' | 'cooling' | 'expired' | 'disabled'>('all')
const activeSectionTab = ref<'accounts' | 'cookies' | 'activity' | 'errors' | 'models' | 'config'>('accounts')

function setFocusModel(model: string) {
  focusModel.value = model
  try {
    localStorage.setItem(POOL_FOCUS_MODEL_KEY, model)
  } catch {
    // ignore
  }
}

function toggleAccountOtherQuotas(accountId: string) {
  const next = new Set(expandedAccountQuotas.value)
  if (next.has(accountId)) next.delete(accountId)
  else next.add(accountId)
  expandedAccountQuotas.value = next
  try {
    localStorage.setItem(POOL_EXPANDED_ACCOUNTS_KEY, JSON.stringify(Array.from(next)))
  } catch {
    // ignore
  }
}

function isAccountOtherQuotasOpen(accountId: string): boolean {
  return expandedAccountQuotas.value.has(accountId)
}

const allKnownQuotaModels = computed(() => {
  const counts = new Map<string, number>()
  for (const row of rows.value) {
    for (const [m, u] of Object.entries(row.today_models || {})) {
      counts.set(m, (counts.get(m) || 0) + (u.requests || 0))
    }
  }
  return Array.from(counts.entries())
    .sort((a, b) => b[1] - a[1])
    .map(([m]) => m)
})

const effectiveFocusModel = computed(() => {
  if (focusModel.value) return focusModel.value
  return allKnownQuotaModels.value[0] || ''
})

function buildQuotaLines(row: {
  today_models?: Record<string, PoolModelUsage>
  tier_default_limit?: number
  id: string
}) {
  const entries = Object.entries(row.today_models || {}).map(([model, usage]) => {
    const quota = Math.max(1, usage.configured_quota || row.tier_default_limit || 50)
    const used = usage.requests || 0
    const remaining = Math.max(0, quota - used)
    const remainPct = usage.cooldown_remaining > 0
      ? 0
      : Math.max(0, Math.min(100, 100 - (usage.quota_used_percent || (used / quota) * 100)))
    return {
      model,
      used,
      quota,
      remaining,
      remainPct,
      cooldown: usage.cooldown_remaining || 0,
      tokens: usage.total_tokens || 0,
      tokenQuota: usage.configured_token_quota || null,
      drip: Boolean(usage.drip_mode),
    }
  })

  entries.sort((a, b) => {
    if (effectiveFocusModel.value && a.model === effectiveFocusModel.value) return -1
    if (effectiveFocusModel.value && b.model === effectiveFocusModel.value) return 1
    if (b.used !== a.used) return b.used - a.used
    return a.model.localeCompare(b.model)
  })
  return entries
}

function primaryQuotaLine(row: { today_models?: Record<string, PoolModelUsage>; tier_default_limit?: number; id: string }) {
  const lines = buildQuotaLines(row)
  if (!lines.length) return null
  if (effectiveFocusModel.value) {
    const exact = lines.find((l) => l.model === effectiveFocusModel.value)
    if (exact) return exact
  }
  return lines[0]
}

function secondaryQuotaLines(row: { today_models?: Record<string, PoolModelUsage>; tier_default_limit?: number; id: string }) {
  const lines = buildQuotaLines(row)
  const primary = primaryQuotaLine(row)
  if (!primary) return []
  return lines.filter((l) => l.model !== primary.model)
}

function remainBarColor(item: { cooldown: number; remainPct: number }) {
  if (item.cooldown > 0 || item.remainPct <= 0) return 'bg-rose-400'
  if (item.remainPct <= 25) return 'bg-amber-400'
  return 'bg-emerald-500'
}

const filteredPoolRows = computed(() => {
  const kw = accountSearch.value.trim().toLowerCase()
  return rows.value.filter((row) => {
    if (accountStatusFilter.value === 'disabled' && row.enabled) return false
    if (accountStatusFilter.value === 'expired' && !row.session_expired) return false
    if (accountStatusFilter.value === 'cooling' && (row.cooldown_remaining || 0) <= 0) return false
    if (accountStatusFilter.value === 'available' && (!row.enabled || row.session_expired || (row.cooldown_remaining || 0) > 0)) return false
    if (!kw) return true
    return (
      (row.name || '').toLowerCase().includes(kw) ||
      (row.email || '').toLowerCase().includes(kw) ||
      (row.id || '').toLowerCase().includes(kw) ||
      `u/${row.auth_user || '0'}`.toLowerCase().includes(kw) ||
      (row.tier || '').toLowerCase().includes(kw)
    )
  })
})

function selectAllFiltered() {
  selected.value = filteredPoolRows.value.map((r) => r.id)
}

async function loadOverview() {
  try {
    overview.value = await poolApi.overview()
  } catch {
    // 后端不可用时保留旧数据
  }
}

async function loadAll() {
  loading.value = true
  try {
    await Promise.all([
      accountsStore.fetchAll(),
      loadOverview(),
      systemStore.fetchRotation(),
      loadEnhancements(),
      loadErrors(),
      loadActivity(),
      loadCookieStatus(),
    ])
  } finally {
    loading.value = false
  }
}

async function loadEnhancements() {
  try {
    const res = await poolApi.enhancements()
    enh.value = res.enhancements
    aliasInfo.value = res.model_aliases
  } catch {
    // 后端不可用时保留上一次配置
  }
}

async function markVerified(accountId: string) {
  try {
    await poolApi.markAccountVerified(accountId)
    toast.success('已恢复该账号，可以继续调用')
    await loadOverview()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '操作失败')
  }
}

async function openVerifyPage(accountId: string) {
  try {
    const res = await poolApi.openAccountBrowser(accountId)
    toast.success(
      `已在 ${res.browser_label || '账号所属浏览器'} 打开 u/${res.auth_user || '0'} 验证页`,
    )
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '打开账号所属浏览器失败')
  }
}

// Cookie 保活与真实浏览器扩展同步
const cookieStatus = ref<CookieKeepalive | null>(null)
const extensionStatus = ref<ExtensionSyncStatus | null>(null)
const cookieLoading = ref(false)
const cookieSaving = ref(false)
const keepaliveForm = ref({
  enabled: true,
  interval_minutes: 5,
  refresh_on_expired: true,
  browser_mode: 'hidden' as 'hidden' | 'headless' | 'off',
  browser_interval_minutes: 10,
  extension_interval_minutes: 5,
})

async function syncKeepaliveForm() {
  const cfg = cookieStatus.value?.config
  if (!cfg) return
  keepaliveForm.value = {
    enabled: cfg.enabled,
    interval_minutes: cfg.interval_minutes,
    refresh_on_expired: cfg.refresh_on_expired,
    browser_mode: cfg.browser_mode || 'hidden',
    browser_interval_minutes: cfg.browser_interval_minutes ?? 10,
    extension_interval_minutes: cfg.extension_interval_minutes ?? 5,
  }
}

async function saveKeepalive() {
  cookieSaving.value = true
  try {
    const res = await poolApi.updateCookieConfig({
      enabled: keepaliveForm.value.enabled,
      interval_minutes: Number(keepaliveForm.value.interval_minutes),
      refresh_on_expired: keepaliveForm.value.refresh_on_expired,
      browser_mode: keepaliveForm.value.browser_mode,
      browser_interval_minutes: Number(keepaliveForm.value.browser_interval_minutes),
      extension_interval_minutes: Number(keepaliveForm.value.extension_interval_minutes),
    })
    toast.success(
      res.config.enabled
        ? `已保存：每 ${res.config.interval_minutes} 分钟续期一次`
        : '已保存：自动续期已关闭',
    )
    await loadCookieStatus()
    await syncKeepaliveForm()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存失败')
  } finally {
    cookieSaving.value = false
  }
}

function setIntervalPreset(minutes: number) {
  keepaliveForm.value.interval_minutes = minutes
}

async function loadCookieStatus() {
  try {
    const [cookiesRes, extRes] = await Promise.all([
      poolApi.cookieStatus(),
      poolApi.extensionStatus().catch(() => null),
    ])
    cookieStatus.value = cookiesRes
    if (extRes) extensionStatus.value = extRes
    await syncKeepaliveForm()
  } catch {
    // 后端不可用时保留旧数据
  }
}

async function openPgAndSync() {
  cookieLoading.value = true
  try {
    const res = await poolApi.triggerExtensionSync({
      open_browser: true,
      force_tab: false,
      reason: 'web_ui_open_pg',
    })
    if (res.ok) {
      toast.success(res.message || '已在您的浏览器打开 Google PG 并触发同步（只更新号池已有账号）')
      await loadCookieStatus()
      await loadOverview()
    } else {
      toast.error(res.error || '未能完成 PG 同步')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '打开 Google PG 失败')
  } finally {
    cookieLoading.value = false
  }
}

async function refreshCookiesNow(accountId?: string) {
  cookieLoading.value = true
  try {
    await poolApi.refreshCookies(accountId ? [accountId] : undefined)
    await loadCookieStatus()
    const s = cookieStatus.value
    toast.success(
      accountId
        ? '已为该账号续期 Cookie'
        : `续期完成：成功 ${s?.ok ?? 0}，失败 ${s?.failed ?? 0}`,
    )
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '续期失败')
  } finally {
    cookieLoading.value = false
  }
}

async function browserRefreshOne(accountId: string) {
  cookieLoading.value = true
  try {
    const res = await poolApi.browserRefresh(accountId)
    if (res.ok) {
      toast.success(
        res.changed
          ? `真实浏览器扩展刷新成功：更新 ${res.changed} 项 Cookie`
          : '真实浏览器扩展已校验并同步最新 Cookie',
      )
      await loadCookieStatus()
      await loadOverview()
    } else if (res.needs_login) {
      toast.error('您的浏览器当前未登录 Google PG，请点「打开 PG 登录」在您自己的浏览器登录一次')
    } else {
      toast.error(res.error || '浏览器扩展刷新未成功')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '浏览器刷新失败')
  } finally {
    cookieLoading.value = false
  }
}

const activeLoginPolls = new Map<string, AbortController>()
let poolViewUnmounted = false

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
    if (poolViewUnmounted || controller.signal.aborted) return
    if (!res.started) {
      toast.error(res.error || '未能启动真实浏览器同步')
      return
    }
    const opened = res.opened_browser
    toast.success(
      `已在 ${opened?.browser_label || '账号所属浏览器'} 打开 u/${opened?.auth_user || '0'} 的 Google PG，扩展会自动无感知同步 Cookie`,
    )
    // 轮询任务状态
    for (let i = 0; i < 60; i += 1) {
      const okSleep = await abortableSleep(2500, controller.signal)
      if (!okSleep || poolViewUnmounted || controller.signal.aborted) return
      const st = await poolApi.browserLoginStatus(accountId, controller.signal)
      if (poolViewUnmounted || controller.signal.aborted) return
      if (!st.running) {
        if (st.ok) {
          toast.success('真实浏览器同步成功，号池 Cookie 已更新')
          await loadCookieStatus()
          await loadOverview()
        } else {
          toast.error(st.error || '等待扩展同步超时，请确认浏览器已登录且扩展已启用')
        }
        return
      }
    }
    if (!poolViewUnmounted && !controller.signal.aborted) {
      toast.error('等待同步超时，可再点一次「打开 PG 登录」')
    }
  } catch (err) {
    if (poolViewUnmounted || controller.signal.aborted) return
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

async function loadActivity() {
  activityLoading.value = true
  try {
    const res = await poolApi.activity(100)
    activity.value = res.items
    activeCount.value = res.active
    activityTotals.value = res.totals
  } catch {
    // 后端不可用时保留旧数据
  } finally {
    activityLoading.value = false
  }
}

async function clearActivity() {
  if (!confirm('清空调用记录列表吗？（只清显示，不影响账号与统计）')) return
  try {
    await poolApi.clearActivity()
    await loadActivity()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '清空失败')
  }
}

async function loadLiveModels(probe = false, refresh = false, silent = false) {
  liveLoading.value = true
  try {
    const res = await poolApi.liveModels(probe, refresh)
    liveModels.value = res.models
    liveMeta.value = {
      count: res.count,
      elapsed_ms: res.elapsed_ms,
      source: res.source,
      probed: res.probed,
      email: res.account?.email,
      tier: res.account?.tier,
    }
    if (!silent) {
      if (res.warnings?.length) toast.error(res.warnings.join('；'))
      else toast.success(`已${refresh ? '实时拉取' : '加载缓存'} ${res.count} 个模型（${Math.round(res.elapsed_ms)}ms）`)
    }
  } catch (err) {
    if (!silent) {
      toast.error(err instanceof Error ? err.message : '拉取失败')
    }
  } finally {
    liveLoading.value = false
  }
}

const liveFiltered = computed(() =>
  liveChatOnly.value ? liveModels.value.filter((m) => m.chat) : liveModels.value,
)

function activityStatusOf(entry: ActivityEntry) {
  if (entry.status === 'active') return { label: '进行中', cls: 'bg-sky-50 text-sky-700 border-sky-200' }
  if (entry.status === 'ok') return { label: '成功', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' }
  if (entry.status === 'aborted') return { label: '中断', cls: 'bg-gray-100 text-gray-600 border-gray-200' }
  return { label: '失败', cls: 'bg-rose-50 text-rose-700 border-rose-200' }
}

function fmtMs(ms: number | null) {
  if (ms === null || ms === undefined) return '-'
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(2)} s`
}

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    toast.success('已复制')
  } catch {
    toast.error('复制失败，请手动选择')
  }
}

async function loadErrors() {
  errorsLoading.value = true
  try {
    const res = await poolApi.errors(100)
    errors.value = res.items
    errorCapacity.value = res.capacity
  } catch {
    // 后端不可用时保留旧记录
  } finally {
    errorsLoading.value = false
  }
}

async function clearErrors() {
  if (!confirm('确定清空全部报错记录吗？（只清列表，不影响账号）')) return
  try {
    const res = await poolApi.clearErrors()
    toast.success(`已清空 ${res.cleared} 条报错记录`)
    await loadErrors()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '清空失败')
  }
}

function errorStatusClass(status: number) {
  if (status >= 500) return 'bg-rose-50 text-rose-700 border-rose-200'
  if (status === 429) return 'bg-amber-50 text-amber-700 border-amber-200'
  if (status >= 400) return 'bg-sky-50 text-sky-700 border-sky-200'
  return 'bg-gray-100 text-gray-600 border-gray-200'
}

async function copyError(item: ErrorRecord) {
  const text = JSON.stringify(item, null, 2)
  try {
    await navigator.clipboard.writeText(text)
    toast.success('已复制该条报错（含原始内容与堆栈）')
  } catch {
    toast.error('复制失败，请手动选择文本')
  }
}

async function saveEnhancements() {
  if (!enh.value) return
  savingEnh.value = true
  try {
    const res = await poolApi.updateEnhancements({
      anti_truncation: { ...enh.value.anti_truncation },
      fake_stream: { ...enh.value.fake_stream },
    })
    enh.value = res.enhancements
    toast.success('增强配置已保存并热重载（无需重启）')
    await loadAll()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存增强配置失败')
  } finally {
    savingEnh.value = false
  }
}

onMounted(loadAll)
onMounted(() => {
  // 首次进入只读本地缓存，不主动打上游 ListModels；要最新的点「实时拉取」
  void loadLiveModels(false, false, true)
})
onUnmounted(() => {
  poolViewUnmounted = true
  for (const ctrl of activeLoginPolls.values()) {
    ctrl.abort()
  }
  activeLoginPolls.clear()
})
usePolling(loadAll, 15000)
usePolling(loadActivity, 5000)

function statusOf(row: {
  enabled: boolean
  needs_verification?: boolean
  session_expired?: boolean
  cooldown_remaining?: number
  network_avoid_remaining?: number
}) {
  if (row.needs_verification) return { label: '需要验证', cls: 'bg-amber-100 text-amber-800 border-amber-300' }
  if (!row.enabled) return { label: '已停用', cls: 'bg-gray-100 text-gray-500 border-gray-200' }
  if (row.session_expired) return { label: '会话失效', cls: 'bg-rose-50 text-rose-700 border-rose-200' }
  if ((row.cooldown_remaining || 0) > 0) return { label: '429 冷却中', cls: 'bg-amber-50 text-amber-700 border-amber-200' }
  if ((row.network_avoid_remaining || 0) > 0) return { label: '网络规避中', cls: 'bg-sky-50 text-sky-700 border-sky-200' }
  return { label: '可用', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' }
}

function toggleSelected(id: string) {
  const idx = selected.value.indexOf(id)
  if (idx >= 0) selected.value.splice(idx, 1)
  else selected.value.push(id)
}

function clearSelection() {
  selected.value = []
}

async function handleBulk(action: 'enable' | 'disable' | 'delete' | 'clear_cooldown') {
  if (action === 'delete' && !confirm(`确定删除选中的 ${selected.value.length} 个账号凭证吗？`)) return
  try {
    const res = await poolApi.bulk(action, selected.value)
    toast.success(`批量操作完成: ${res.affected} 个账号`)
    selected.value = []
    await loadAll()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '批量操作失败')
  }
}

async function importFromClipboard() {
  try {
    if (!navigator.clipboard?.readText) {
      toast.error('这个浏览器不允许读剪贴板，请直接粘贴到输入框')
      return
    }
    const text = await navigator.clipboard.readText()
    if (!text.trim()) {
      toast.error('剪贴板是空的：先在 Cookie-Editor 点 Export → Copy')
      return
    }
    importText.value = text
    toast.success('已从剪贴板读入，开始导入…')
    await handleImport()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '读剪贴板失败（需允许权限）')
  }
}

async function importAllFromBrowser() {
  importing.value = true
  try {
    const res = await poolApi.triggerExtensionSync({
      mode: 'import_all',
      name_prefix: namePrefix.value.trim() || 'Google Account',
      group: importGroup.value.trim() || 'default',
      reason: 'pool_view_import_all',
    })
    if (res.ok) {
      const message = res.message || `一键导入完成：新增 ${res.imported_count ?? 0}，更新 ${res.updated_count ?? 0}`
      if (res.probe_failed || res.warnings?.length) {
        toast.warning(message, 6000)
      } else {
        toast.success(message)
      }
      await loadAll()
    } else {
      toast.error(res.error || '一键导入失败，请确认已开启「AI Studio PG · Cookie 同步」扩展')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '一键导入失败')
  } finally {
    importing.value = false
  }
}

async function handleImport() {
  if (!importText.value.trim()) {
    toast.info('请先粘贴至少一段 Google Cookie')
    return
  }
  importing.value = true
  try {
    const res = await poolApi.importMulti(importText.value, namePrefix.value, importGroup.value)
    if (res.imported_count > 0) {
      toast.success(`已导入 ${res.imported_count} 个账号（失败 ${res.failed_count} 段）`)
      const dead = (res.created || []).filter((a) => a.verdict === 'dead')
      if (dead.length) {
        toast.error(
          `有 ${dead.length} 个号的 Cookie 已失效（Google 侧会话判废）：在该浏览器打开 AI Studio 刷新一下，再用 Cookie-Editor 重新导出`,
        )
      } else if (res.warning_count && res.warnings?.length) {
        const first = res.warnings[0]
        toast.error(`第 ${first.index} 段${first.message}；缺 SAPISID 等字段会直接调用失败`)
      }
      importText.value = ''
      await loadAll()
    } else {
      toast.error('未导入任何账号，请检查 Cookie 格式')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '批量导入失败')
  } finally {
    importing.value = false
  }
}

async function handleActivate(id: string) {
  await accountsStore.activateAccount(id)
  await loadAll()
}

async function handleToggle(row: { id: string; enabled: boolean }) {
  await accountsStore.toggleAccountEnabled(row.id, !row.enabled)
  await loadAll()
}

async function handleClearCooldown(id: string) {
  await systemStore.clearCooldown({ account_id: id })
  await loadAll()
}

async function handleDelete(row: { id: string; name: string }) {
  if (!confirm(`确定删除账号「${row.name}」吗？`)) return
  await accountsStore.deleteAccount(row.id)
  await loadAll()
}

function openResetModal() {
  const info = overview.value?.quota_reset
  resetForm.value = {
    timezone: info?.timezone || 'Asia/Shanghai',
    hour: info?.hour ?? 16,
    minute: info?.minute ?? 0,
  }
  resetModalOpen.value = true
}

async function saveResetConfig() {
  savingReset.value = true
  try {
    const res = await poolApi.updateQuotaReset(resetForm.value)
    toast.success(`额度刷新时刻已更新为 ${res.local_time} (${res.timezone})`)
    resetModalOpen.value = false
    await loadAll()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存失败')
  } finally {
    savingReset.value = false
  }
}

async function copyTextPlain(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    toast.success('已复制到剪贴板')
  } catch {
    toast.error('复制失败，请手动选择复制')
  }
}

const curlExample = computed(() => {
  const origin = typeof window !== 'undefined' ? window.location.origin : 'http://localhost:8080'
  return `curl ${origin}/v1/chat/completions \\
  -H "Authorization: Bearer your-api-key" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"gemini-3.7-flash","messages":[{"role":"user","content":"你好"}]}'`
})
</script>

<template>
  <div class="space-y-5">
    <!-- 顶部栏 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs">
      <div class="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
        <div>
          <div class="flex items-center gap-2.5">
            <h2 class="text-xl font-bold tracking-tight text-slate-900">号池控制台</h2>
            <span class="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-700 border border-emerald-200/70">
              {{ poolStats.available }} / {{ poolStats.total }} 可用
            </span>
          </div>
          <p class="mt-1 text-xs text-slate-500">
            多 Google 账号统一池化（/v1beta 与 /v1 共用），429 按模型独立冷却，403/503 走网络退避不耗额度。
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <div class="flex items-center gap-2 rounded-xl border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs">
            <Clock class="w-3.5 h-3.5 text-brand-600 shrink-0" />
            <span class="text-slate-500">额度刷新</span>
            <span class="font-mono font-bold text-slate-900">{{ resetCountdown }}</span>
            <button
              type="button"
              class="text-[11px] font-medium text-brand-600 hover:text-brand-700 cursor-pointer ml-1"
              @click="openResetModal"
            >
              修改
            </button>
          </div>
          <Button variant="outline" size="md" :loading="loading" @click="loadAll">
            <RefreshCw class="w-4 h-4" />
            <span>刷新</span>
          </Button>
        </div>
      </div>

      <!-- 统计概览条 -->
      <div class="mt-4 grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-5">
        <div class="rounded-xl border border-slate-200/80 bg-slate-50/70 px-3.5 py-2.5">
          <div class="flex items-center gap-1.5 text-[11px] font-medium text-slate-500">
            <Users class="w-3.5 h-3.5" /> 号池总数
          </div>
          <div class="mt-1 text-xl font-bold font-mono text-slate-900">{{ poolStats.total }}</div>
        </div>
        <div class="rounded-xl border border-emerald-200/70 bg-emerald-50/60 px-3.5 py-2.5">
          <div class="flex items-center gap-1.5 text-[11px] font-medium text-emerald-700">
            <CheckCircle2 class="w-3.5 h-3.5" /> 当前可用
          </div>
          <div class="mt-1 text-xl font-bold font-mono text-emerald-700">{{ poolStats.available }}</div>
        </div>
        <div class="rounded-xl border border-amber-200/70 bg-amber-50/60 px-3.5 py-2.5">
          <div class="flex items-center gap-1.5 text-[11px] font-medium text-amber-700">
            <Activity class="w-3.5 h-3.5" /> 429 冷却
          </div>
          <div class="mt-1 text-xl font-bold font-mono text-amber-700">{{ poolStats.cooling }}</div>
        </div>
        <div class="rounded-xl border border-rose-200/70 bg-rose-50/60 px-3.5 py-2.5">
          <div class="flex items-center gap-1.5 text-[11px] font-medium text-rose-700">
            <KeyRound class="w-3.5 h-3.5" /> 会话失效
          </div>
          <div class="mt-1 text-xl font-bold font-mono text-rose-700">{{ poolStats.expired }}</div>
        </div>
        <div class="rounded-xl border border-sky-200/70 bg-sky-50/60 px-3.5 py-2.5">
          <div class="flex items-center gap-1.5 text-[11px] font-medium text-sky-700">
            <Zap class="w-3.5 h-3.5" /> 网络规避
          </div>
          <div class="mt-1 text-xl font-bold font-mono text-sky-700">{{ poolStats.networkHold }}</div>
        </div>
      </div>

      <!-- 导航分栏：让账号列表一屏直达，其余工具按需切换 -->
      <div class="mt-4 flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-3">
        <button
          v-for="tab in [
            { id: 'accounts', label: `账号与余量 (${rows.length})` },
            { id: 'cookies', label: 'Cookie 自动续期 & 导入' },
            { id: 'activity', label: `实时调用 (${activity.length})` },
            { id: 'errors', label: `报错记录 (${errors.length})` },
            { id: 'models', label: '实时模型列表' },
            { id: 'config', label: '网关增强 & 接入示例' },
          ]"
          :key="tab.id"
          type="button"
          class="px-3 py-1.5 rounded-xl text-xs font-medium transition-all cursor-pointer"
          :class="activeSectionTab === tab.id
            ? 'bg-brand-600 text-white shadow-2xs'
            : 'bg-slate-100/80 text-slate-600 hover:bg-slate-200/70 hover:text-slate-900'"
          @click="activeSectionTab = tab.id as any"
        >
          {{ tab.label }}
        </button>
      </div>
    </div>

    <!-- 需要账号验证时的提示条：无论在哪个分页都置顶可见 -->
    <div
      v-if="overview?.verification && overview.verification.count > 0"
      class="rounded-2xl border border-amber-300 bg-amber-50/80 p-4 shadow-2xs"
    >
      <div class="flex items-start gap-2">
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
        <div class="min-w-0 flex-1">
          <div class="text-sm font-semibold text-amber-900">
            {{ overview.verification.count }} 个账号需要完成 Google 身份验证
          </div>
          <p class="mt-1 text-xs leading-relaxed text-amber-800">
            这些账号调用时被 Google 要求验证，已自动停用（不影响其他账号）。
            请点右侧「打开验证页」，系统会在<b>该账号所属的浏览器配置</b>中打开它自己的
            <b>u/索引</b>页面（网络出口要与导入 Cookie 时一致），完成后点右侧「已完成验证」恢复。
          </p>
          <p
            v-if="overview.verification.accounts.some((a) => a.kind === 'captcha')"
            class="mt-1.5 rounded-md border border-amber-300 bg-amber-100/70 px-2 py-1.5 text-xs leading-relaxed text-amber-900"
          >
            <b>其中带「扫码验证」的号是 reCAPTCHA 人机验证</b>：浏览器打开页面后会出现
            「请扫描此二维码，以验证您是真人」，用<b>手机扫码</b>确认即可。
            验证通过后<b>重新导出该账号的 Cookie 再导入</b>（验证会更新 Cookie），
            再点「已完成验证」。
          </p>
          <div class="mt-2 space-y-1.5">
            <div
              v-for="acc in overview.verification.accounts"
              :key="acc.id"
              class="flex flex-wrap items-center gap-2 rounded-lg border border-amber-200 bg-white/80 px-2.5 py-1.5 text-xs"
            >
              <span class="font-mono text-gray-500">{{ acc.id }}</span>
              <span class="font-medium text-gray-800">{{ acc.email || acc.name }}</span>
              <span class="text-gray-400">u/{{ acc.auth_user }}</span>
              <span class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] text-gray-600">{{ acc.tier }}</span>
              <span
                v-if="acc.kind === 'captcha'"
                class="rounded border border-amber-300 bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800"
              >
                reCAPTCHA 扫码验证
              </span>
              <span v-if="acc.reason" class="min-w-0 flex-1 truncate text-gray-400" :title="acc.reason">
                {{ acc.reason }}
              </span>
              <div class="ml-auto flex items-center gap-1.5">
                <Button variant="outline" size="sm" @click="openVerifyPage(acc.id)">
                  <ExternalLink class="h-3 w-3" /><span>打开验证页</span>
                </Button>
                <Button variant="primary" size="sm" @click="markVerified(acc.id)">
                  <CheckCircle2 class="h-3 w-3" /><span>已完成验证</span>
                </Button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 分页 1：账号与余量（逐条列表 + 焦点模型记忆 + 独立展开其余余量） -->
    <div v-show="activeSectionTab === 'accounts'" class="space-y-3">
      <!-- 筛选 + 焦点模型记忆 + 批量操作 -->
      <div class="rounded-2xl border border-slate-200/80 bg-white p-3.5 shadow-2xs space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
            <input
              v-model="accountSearch"
              type="text"
              placeholder="搜邮箱 / u/索引 / 名称 / Tier..."
              class="w-56 rounded-xl border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
            >
            <div class="flex items-center rounded-xl bg-slate-100 p-0.5 text-xs">
              <button
                v-for="f in [
                  { id: 'all', label: '全部' },
                  { id: 'available', label: '可用' },
                  { id: 'cooling', label: '冷却' },
                  { id: 'expired', label: '失效' },
                  { id: 'disabled', label: '停用' },
                ]"
                :key="f.id"
                type="button"
                class="px-2.5 py-1 rounded-lg transition-all cursor-pointer"
                :class="accountStatusFilter === f.id ? 'bg-white text-slate-900 font-semibold shadow-2xs' : 'text-slate-500 hover:text-slate-900'"
                @click="accountStatusFilter = f.id as any"
              >
                {{ f.label }}
              </button>
            </div>
          </div>

          <!-- 焦点余量模型记忆 -->
          <div class="flex items-center gap-2 text-xs">
            <span class="text-slate-500 shrink-0">主看模型余量(已记忆):</span>
            <select
              :value="focusModel"
              class="rounded-xl border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs font-mono text-slate-800 outline-none focus:border-brand-500"
              @change="setFocusModel(($event.target as HTMLSelectElement).value)"
            >
              <option value="">自动（按调用最多）</option>
              <option v-for="m in allKnownQuotaModels" :key="m" :value="m">{{ m }}</option>
            </select>
          </div>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-2.5">
          <div class="flex items-center gap-2 text-xs text-slate-600">
            <Layers class="w-3.5 h-3.5 text-slate-400" />
            <span>已选 {{ selected.length }} / {{ filteredPoolRows.length }}</span>
            <button type="button" class="text-brand-600 hover:text-brand-700 font-medium cursor-pointer" @click="selectAllFiltered">全选当前</button>
            <button type="button" class="text-slate-500 hover:text-slate-700 cursor-pointer" @click="clearSelection">清空</button>
          </div>
          <div class="flex flex-wrap items-center gap-1.5">
            <Button variant="outline" size="sm" :disabled="!selected.length" @click="handleBulk('enable')">批量启用</Button>
            <Button variant="outline" size="sm" :disabled="!selected.length" @click="handleBulk('disable')">批量停用</button>
            <Button variant="outline" size="sm" :disabled="!selected.length" @click="handleBulk('clear_cooldown')">清冷却</Button>
            <Button variant="danger" size="sm" :disabled="!selected.length" @click="handleBulk('delete')">
              <Trash2 class="w-3.5 h-3.5" />
              <span>批量删除</span>
            </Button>
          </div>
        </div>
      </div>

      <!-- 一条一条的账号余量列表 -->
      <div v-if="filteredPoolRows.length === 0" class="rounded-2xl border border-dashed border-slate-300 bg-white p-10 text-center text-sm text-slate-500">
        {{ rows.length === 0 ? '号池还是空的：切到「Cookie 自动续期 & 导入」粘贴 Cookie 批量入池。' : '没有符合当前筛选条件的账号。' }}
      </div>

      <div v-else class="divide-y divide-slate-200/80 rounded-2xl border border-slate-200/80 bg-white shadow-2xs overflow-hidden">
        <div
          v-for="row in filteredPoolRows"
          :key="row.id"
          class="px-4 py-3 transition-colors"
          :class="[
            !row.enabled ? 'bg-slate-50/70 opacity-75' : 'hover:bg-slate-50/70',
            selected.includes(row.id) ? 'bg-brand-50/30' : '',
            row.id === activeId ? 'ring-1 ring-inset ring-brand-300/70 bg-brand-50/20' : '',
          ]"
        >
          <!-- 主行：单条水平对齐（选框 / 身份 / 状态 / 主余量条 / 独立切换其他余量 / 操作） -->
          <div class="flex flex-col lg:flex-row lg:items-center gap-3">
            <!-- 1. 选框 + 账号身份 -->
            <div class="flex items-center gap-2.5 lg:w-[300px] shrink-0 min-w-0">
              <input
                :checked="selected.includes(row.id)"
                type="checkbox"
                class="h-3.5 w-3.5 shrink-0 cursor-pointer accent-brand-500"
                @change="toggleSelected(row.id)"
              >
              <span class="px-2 py-0.5 rounded-full text-[11px] font-mono font-bold shrink-0"
                :class="row.id === activeId ? 'bg-brand-500 text-white' : 'bg-slate-100 text-slate-700'">
                u/{{ row.auth_user || '0' }}
              </span>
              <span
                class="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold shrink-0 border"
                :class="row.tier === 'Pro'
                  ? 'bg-amber-50 text-amber-700 border-amber-200'
                  : (row.tier || '').startsWith('Ultra')
                    ? 'bg-purple-50 text-purple-700 border-purple-200'
                    : 'bg-slate-50 text-slate-600 border-slate-200'"
              >
                {{ row.tier || 'Free' }}
              </span>
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-1.5">
                  <span class="truncate text-xs font-semibold text-slate-900" :title="row.email || row.name">
                    {{ row.email || row.name }}
                  </span>
                  <span
                    v-if="row.id === activeId"
                    class="shrink-0 rounded bg-brand-100 px-1.5 py-0.2 text-[10px] font-semibold text-brand-700"
                  >
                    当前
                  </span>
                </div>
                <div class="text-[10px] font-mono text-slate-400 truncate">
                  {{ row.id }} · 今日 {{ row.today_total_requests ?? 0 }} 次
                </div>
              </div>
            </div>

            <!-- 2. 主模型余量条（占主导宽度的单行进度） -->
            <div class="flex-1 min-w-0">
              <template v-if="primaryQuotaLine(row)">
                <div class="flex items-center gap-2.5">
                  <span class="w-36 shrink-0 truncate font-mono text-[11px] font-medium text-slate-700" :title="primaryQuotaLine(row)!.model">
                    {{ primaryQuotaLine(row)!.model }}
                  </span>
                  <div class="h-2 flex-1 rounded-full bg-slate-100 overflow-hidden">
                    <div
                      class="h-full rounded-full transition-all duration-300"
                      :class="remainBarColor(primaryQuotaLine(row)!)"
                      :style="{ width: `${primaryQuotaLine(row)!.cooldown > 0 ? 0 : Math.max(4, Math.round(primaryQuotaLine(row)!.remainPct))}%` }"
                    />
                  </div>
                  <span class="w-28 shrink-0 text-right font-mono text-[11px] text-slate-600">
                    余 <b class="text-slate-900">{{ primaryQuotaLine(row)!.remaining }}</b>/{{ primaryQuotaLine(row)!.quota }}
                    <span v-if="primaryQuotaLine(row)!.cooldown > 0" class="text-rose-500"> · {{ primaryQuotaLine(row)!.cooldown }}s</span>
                  </span>
                </div>
              </template>
              <div v-else class="flex items-center gap-2 text-[11px] text-slate-400">
                <span class="h-2 flex-1 rounded-full bg-slate-100 overflow-hidden">
                  <span class="block h-full w-full bg-emerald-400/70 rounded-full" />
                </span>
                <span class="w-28 shrink-0 text-right font-mono text-emerald-700">
                  余 {{ row.tier_default_limit || 50 }}/{{ row.tier_default_limit || 50 }}
                </span>
              </div>
            </div>

            <!-- 3. 状态 + 独立查看其它余量按钮 + 操作 -->
            <div class="flex flex-wrap items-center justify-between lg:justify-end gap-1.5 shrink-0">
              <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="statusOf(row).cls">
                {{ statusOf(row).label }}
              </span>

              <button
                v-if="secondaryQuotaLines(row).length > 0"
                type="button"
                class="inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[11px] font-medium transition-colors cursor-pointer"
                :class="isAccountOtherQuotasOpen(row.id)
                  ? 'border-brand-300 bg-brand-50 text-brand-700'
                  : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50'"
                title="单独展开/收起此账号其它模型的余量"
                @click="toggleAccountOtherQuotas(row.id)"
              >
                <span>其它余量 ({{ secondaryQuotaLines(row).length }})</span>
                <ChevronDown class="w-3 h-3 transition-transform" :class="isAccountOtherQuotasOpen(row.id) ? 'rotate-180' : ''" />
              </button>

              <Button variant="outline" size="sm" :disabled="row.id === activeId" @click="handleActivate(row.id)">
                设为当前
              </Button>
              <Button variant="outline" size="sm" @click="handleClearCooldown(row.id)">清冷却</Button>
              <Button variant="outline" size="sm" @click="handleToggle(row)">
                <Power class="w-3.5 h-3.5" />
                <span>{{ row.enabled ? '停用' : '启用' }}</span>
              </Button>
              <Button variant="danger" size="sm" @click="handleDelete(row)">
                <Trash2 class="w-3.5 h-3.5" />
              </Button>
            </div>
          </div>

          <!-- 独立记忆的其它模型余量抽屉：同样是一条一条 -->
          <div
            v-if="isAccountOtherQuotasOpen(row.id) && secondaryQuotaLines(row).length"
            class="mt-2.5 ml-0 lg:ml-6 rounded-xl border border-slate-200/70 bg-slate-50/70 divide-y divide-slate-200/60 overflow-hidden"
          >
            <div
              v-for="item in secondaryQuotaLines(row)"
              :key="item.model"
              class="px-3 py-2 flex flex-wrap items-center gap-2.5 text-[11px]"
            >
              <span class="w-44 shrink-0 truncate font-mono font-medium text-slate-700" :title="item.model">
                {{ item.model }}
              </span>
              <div class="h-1.5 flex-1 min-w-[120px] rounded-full bg-slate-200/80 overflow-hidden">
                <div
                  class="h-full rounded-full transition-all duration-300"
                  :class="remainBarColor(item)"
                  :style="{ width: `${item.cooldown > 0 ? 0 : Math.max(4, Math.round(item.remainPct))}%` }"
                />
              </div>
              <span class="font-mono text-slate-600 shrink-0">
                余 <b class="text-slate-900">{{ item.remaining }}</b>/{{ item.quota }}
                <span class="text-slate-400 ml-1">(已用 {{ item.used }})</span>
              </span>
              <span v-if="item.cooldown > 0" class="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-mono text-rose-700 border border-rose-200">
                冷却 {{ item.cooldown }}s
              </span>
              <span v-else class="rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-mono text-emerald-700 border border-emerald-200">
                {{ Math.round(item.remainPct) }}%
              </span>
            </div>
          </div>
        </div>
      </div>

      <!-- 冷却模型概览 -->
      <div v-if="coolingModels.length" class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
        <div class="text-sm font-semibold text-slate-800">当前被 429 冷却的模型</div>
        <div class="mt-2 flex flex-wrap gap-1.5">
          <span
            v-for="[model, count] in coolingModels"
            :key="model"
            class="rounded-lg border border-amber-200 bg-amber-50 px-2 py-1 font-mono text-[11px] text-amber-800"
          >{{ model }} · {{ count }} 个号</span>
        </div>
      </div>
    </div>

    <!-- 分页 2：Cookie 自动续期 & 批量导入 -->
    <div v-show="activeSectionTab === 'cookies'" class="space-y-4">
      <!-- 批量添加账号 -->
      <div class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 text-sm font-semibold text-gray-800">
            <Plus class="w-4 h-4 text-brand-600" /> 批量添加 Google 账号
          </div>
          <Button
            variant="primary"
            size="sm"
            :loading="importing"
            title="不受「仅更新号池已有账号」限制，把浏览器在 Google PG 已登录的全部账号一次性全部导入"
            @click="importAllFromBrowser"
          >
            <Plus class="w-3.5 h-3.5" /><span>一键导入所有 Cookie</span>
          </Button>
        </div>
        <p class="mt-1 text-[11px] text-gray-500">
          支持 Cookie-Editor 的 JSON 数组 / storage_state / 凭据包 <code>{"accounts":[...]}</code>，也支持多段首尾相接粘贴；
          每段经解析后各自建号，自动补全邮箱与订阅等级。
        </p>
        <p class="mt-1 rounded-lg border border-amber-200/70 bg-amber-50/70 px-2 py-1 text-[11px] text-amber-800">
          必备字段：<b>SAPISID</b>、<b>SID</b>（或 __Secure-1PSID）、<b>HSID/SSID</b>，建议再带 __Secure-1PSIDTS。
          缺 SAPISID 会被上游直接拒绝；获取方法见项目文档「怎么获取 Cookie」。
        </p>
        <textarea
          v-model="importText"
          rows="5"
          spellcheck="false"
          class="mt-2 w-full rounded-xl border border-gray-200 bg-gray-50/60 p-2.5 font-mono text-[11px] text-gray-700 outline-none focus:border-brand-400 focus:ring-2 focus:ring-brand-100"
          placeholder='在此粘贴一个或多个账号的 Cookie JSON...'
        />
        <div class="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-4">
          <input
            v-model="namePrefix"
            type="text"
            class="rounded-xl border border-gray-200 px-2.5 py-1.5 text-xs outline-none focus:border-brand-400"
            placeholder="账号名前缀"
          >
          <input
            v-model="importGroup"
            type="text"
            class="rounded-xl border border-gray-200 px-2.5 py-1.5 text-xs outline-none focus:border-brand-400"
            placeholder="业务分组（默认 default）"
          >
          <Button variant="primary" size="md" :loading="importing" @click="handleImport">
            <Plus class="w-4 h-4" />
            <span>批量入池</span>
          </Button>
          <Button variant="outline" size="md" :loading="importing" @click="importFromClipboard">
            <Copy class="w-4 h-4" />
            <span>从剪贴板导入</span>
          </Button>
        </div>
      </div>

      <!-- Cookie 保活卡片 -->
      <div class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <KeyRound class="h-4 w-4 text-brand-600" />
            <span class="text-sm font-semibold text-gray-800">Cookie 自动续期</span>
            <span
              v-if="cookieStatus?.config"
              class="rounded-full border px-2 py-0.5 text-[11px]"
              :class="cookieStatus.config.enabled
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                : 'border-gray-200 bg-gray-50 text-gray-500'"
            >
              {{ cookieStatus.config.enabled ? `每 ${cookieStatus.config.interval_minutes} 分钟自动续期` : '已关闭' }}
            </span>
            <span
              v-if="extensionStatus"
              class="rounded-full border px-2 py-0.5 text-[11px]"
              :class="extensionStatus.connected
                ? 'border-brand-200 bg-brand-50 text-brand-700'
                : extensionStatus.consent === 'declined'
                  ? 'border-gray-200 bg-gray-50 text-gray-600'
                  : 'border-amber-200 bg-amber-50 text-amber-700'"
            >
              {{
                extensionStatus.connected
                  ? `扩展已连接 (${extensionStatus.browser_hint || extensionStatus.preferred_browser || '浏览器'} · 仅更新号池)`
                  : extensionStatus.consent === 'declined'
                    ? '手动导入模式（未装扩展）'
                    : '扩展未连接'
              }}
            </span>
            <span v-if="cookieStatus?.last_run_text" class="text-[11px] text-gray-400">
              上次 {{ cookieStatus.last_run_text }} · 成功 {{ cookieStatus.ok }} / 失败 {{ cookieStatus.failed }} ·
              {{ Math.round(cookieStatus.last_duration_ms || 0) }}ms
            </span>
          </div>
          <div class="flex items-center gap-1.5">
            <Button variant="outline" size="sm" :loading="cookieLoading" @click="openPgAndSync()">
              <ExternalLink class="h-3.5 w-3.5" /><span>打开 Google PG 并同步</span>
            </Button>
            <Button variant="primary" size="sm" :loading="cookieLoading" @click="refreshCookiesNow()">
              <RefreshCw class="h-3.5 w-3.5" /><span>立即全部续期</span>
            </Button>
          </div>
        </div>

        <p class="mt-2 text-[11px] leading-relaxed text-gray-500">
          所有刷新均统一通过您自己的真实浏览器扩展无感知获取 Google PG Cookie，严格只更新号池中已有账号（不再使用会触发安全拦截的 Playwright 弹窗）。
          <span v-if="extensionStatus?.last_sync_result?.message" class="ml-1 text-brand-700">
            最近同步：{{ extensionStatus.last_sync_result.message }}
          </span>
        </p>

        <div class="mt-2 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border border-gray-100 bg-gray-50/60 px-3 py-2 text-xs">
          <label class="flex items-center gap-1.5 text-gray-600">
            <input v-model="keepaliveForm.enabled" type="checkbox" class="h-3.5 w-3.5" />
            自动续期
          </label>
          <label class="flex items-center gap-1.5 text-gray-600">
            间隔
            <input
              v-model.number="keepaliveForm.interval_minutes"
              type="number"
              min="1"
              max="240"
              step="1"
              class="w-16 rounded border border-gray-200 bg-white px-1.5 py-0.5 text-right font-mono"
            />
            分钟
          </label>
          <div class="flex items-center gap-1">
            <button
              v-for="p in [1, 5, 15, 30, 60]"
              :key="p"
              type="button"
              class="rounded border px-1.5 py-0.5 text-[10px]"
              :class="Number(keepaliveForm.interval_minutes) === p
                ? 'border-brand-300 bg-brand-50 text-brand-700'
                : 'border-gray-200 bg-white text-gray-500 hover:border-brand-300'"
              @click="setIntervalPreset(p)"
            >
              {{ p }} 分
            </button>
          </div>
          <label class="flex items-center gap-1.5 text-gray-600">
            401 时先续期
            <input v-model="keepaliveForm.refresh_on_expired" type="checkbox" class="h-3.5 w-3.5" />
          </label>
          <label class="flex items-center gap-1.5 text-gray-600">
            静默浏览器
            <select
              v-model="keepaliveForm.browser_mode"
              class="rounded border border-gray-200 bg-white px-1.5 py-0.5 text-xs"
            >
              <option value="hidden">屏幕外窗口（推荐）</option>
              <option value="headless">无头（可能被识别）</option>
              <option value="off">关闭</option>
            </select>
          </label>
          <label
            v-if="keepaliveForm.browser_mode !== 'off'"
            class="flex items-center gap-1.5 text-gray-600"
          >
            每
            <input
              v-model.number="keepaliveForm.browser_interval_minutes"
              type="number"
              min="3"
              max="720"
              step="1"
              class="w-14 rounded border border-gray-200 bg-white px-1.5 py-0.5 text-right font-mono"
            />
            分钟静默刷新
          </label>
          <label class="flex items-center gap-1.5 text-gray-600">
            扩展推送 每
            <input
              v-model.number="keepaliveForm.extension_interval_minutes"
              type="number"
              min="1"
              max="240"
              step="1"
              class="w-14 rounded border border-gray-200 bg-white px-1.5 py-0.5 text-right font-mono"
            />
            分钟
          </label>
          <Button variant="primary" size="sm" :loading="cookieSaving" @click="saveKeepalive">
            <Save class="h-3.5 w-3.5" /><span>保存参数</span>
          </Button>
        </div>

        <div v-if="cookieStatus?.rows?.length" class="mt-3 overflow-x-auto rounded-xl border border-gray-100">
          <table class="w-full text-left text-[11px]">
            <thead class="bg-gray-50 text-gray-500">
              <tr>
                <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">账号</th>
                <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">Cookie 年龄</th>
                <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">上次续期</th>
                <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">状态</th>
                <th class="px-2.5 py-1.5 font-medium text-right whitespace-nowrap">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr v-for="row in cookieStatus.rows" :key="row.id" class="hover:bg-gray-50/70">
                <td class="max-w-[220px] truncate px-2.5 py-1.5 text-gray-700" :title="row.email || row.id">
                  {{ row.email || row.id }}
                  <span class="ml-1 text-gray-400">u/{{ row.auth_user }}</span>
                </td>
                <td class="whitespace-nowrap px-2.5 py-1.5 text-gray-500">{{ cookieAgeText(row.age_minutes) }}</td>
                <td class="whitespace-nowrap px-2.5 py-1.5 font-mono text-gray-400">{{ row.last_ok_text || '-' }}</td>
                <td class="px-2.5 py-1.5 whitespace-nowrap">
                  <span v-if="row.needs_verification" class="inline-flex items-center whitespace-nowrap rounded border border-amber-300 bg-amber-50 px-1.5 py-0.5 text-amber-800">需验证</span>
                  <span v-else-if="row.ok === true"
                    class="inline-flex items-center whitespace-nowrap rounded border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 text-emerald-700">
                    正常{{ row.changed ? ' · 已续期' : '' }}
                  </span>
                  <span v-else-if="row.ok === false" class="inline-flex items-center whitespace-nowrap rounded border border-rose-200 bg-rose-50 px-1.5 py-0.5 text-rose-700"
                    :title="row.error || ''">
                    {{ (row.note || row.error || '').includes('浏览器登录') ? '需浏览器登录' : '失败' }}
                  </span>
                  <span v-else class="text-gray-400">未续期</span>
                </td>
                <td class="whitespace-nowrap px-2.5 py-1.5 text-right">
                  <div class="flex items-center justify-end gap-1">
                    <Button variant="outline" size="sm" :loading="cookieLoading" @click="browserRefreshOne(row.id)">
                      <RefreshCw class="h-3 w-3" /><span>扩展无感知刷新</span>
                    </Button>
                    <Button variant="outline" size="sm" @click="browserLoginOne(row.id)">
                      <KeyRound class="h-3 w-3" /><span>打开 PG 登录</span>
                    </Button>
                    <Button variant="outline" size="sm" :loading="cookieLoading" @click="refreshCookiesNow(row.id)">
                      <RefreshCw class="h-3 w-3" /><span>续期</span>
                    </Button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- 分页 3：实时调用记录 -->
    <div v-show="activeSectionTab === 'activity'" class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <Activity class="h-4 w-4 text-emerald-600" />
          <span class="text-sm font-semibold text-gray-800">调用记录</span>
          <span
            class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-semibold"
            :class="activeCount > 0
              ? 'border-sky-300 bg-sky-50 text-sky-700'
              : 'border-gray-200 bg-gray-50 text-gray-500'"
          >
            <span
              class="h-1.5 w-1.5 rounded-full"
              :class="activeCount > 0 ? 'animate-pulse bg-sky-500' : 'bg-gray-400'"
            />
            进行中 {{ activeCount }}
          </span>
          <span class="text-[11px] text-gray-400">
            成功 {{ activityTotals.ok }} · 失败 {{ activityTotals.error }} · 平均 {{ fmtMs(activityTotals.avg_ms) }}
            <template v-if="activityTotals.cached_requests">
              · <strong class="text-teal-600">缓存命中 {{ activityTotals.cached_requests }} 次</strong>
            </template>
          </span>
        </div>
        <div class="flex items-center gap-1.5">
          <Button variant="outline" size="sm" :loading="activityLoading" @click="loadActivity">
            <RefreshCw class="h-3.5 w-3.5" /><span>刷新</span>
          </Button>
          <Button variant="danger" size="sm" :disabled="!activity.length" @click="clearActivity">
            <Trash2 class="h-3.5 w-3.5" /><span>清空</span>
          </Button>
        </div>
      </div>

      <div v-if="!activity.length" class="mt-3 rounded-xl border border-dashed border-gray-200 p-6 text-center text-xs text-gray-400">
        还没有调用。客户端每发一次请求，这里会实时多出一行（进行中 → 成功/失败），并带上 token 与耗时。
      </div>

      <div v-else class="mt-3 overflow-x-auto rounded-xl border border-gray-100">
        <table class="w-full text-left text-[11px]">
          <thead class="bg-gray-50 text-gray-500">
            <tr>
              <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">时间</th>
              <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">模型</th>
              <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">方式</th>
              <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">结果</th>
              <th class="px-2.5 py-1.5 font-medium text-right whitespace-nowrap">上行 Token</th>
              <th class="px-2.5 py-1.5 font-medium text-right whitespace-nowrap">缓存命中</th>
              <th class="px-2.5 py-1.5 font-medium text-right whitespace-nowrap">下行 Token</th>
              <th class="px-2.5 py-1.5 font-medium text-right whitespace-nowrap">耗时</th>
              <th class="px-2.5 py-1.5 font-medium whitespace-nowrap">账号</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100">
            <tr v-for="item in activity" :key="item.id" class="hover:bg-gray-50/70">
              <td class="whitespace-nowrap px-2.5 py-1.5 font-mono text-gray-400">{{ item.time }}</td>
              <td class="max-w-[240px] truncate px-2.5 py-1.5 font-mono text-gray-700" :title="item.model || ''">
                {{ (item.model || '-').replace(/^models\//, '') }}
              </td>
              <td class="whitespace-nowrap px-2.5 py-1.5 text-gray-500">
                <span class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px]">{{ item.protocol }}</span>
                <span class="ml-1">{{ item.mode }}</span>
              </td>
              <td class="whitespace-nowrap px-2.5 py-1.5">
                <span class="inline-flex items-center whitespace-nowrap rounded border px-1.5 py-0.5 font-semibold" :class="activityStatusOf(item).cls">
                  {{ activityStatusOf(item).label }}
                </span>
                <span
                  v-if="item.cache_replay_hit"
                  class="ml-1 inline-flex items-center whitespace-nowrap rounded border border-indigo-200 bg-indigo-50 px-1 py-0.5 text-[10px] font-semibold text-indigo-700"
                  title="断连缓存回放命中（0 次上游请求）"
                >
                  回放
                </span>
                <span v-if="item.http_status" class="ml-1 font-mono text-gray-400">{{ item.http_status }}</span>
                <span v-if="item.error" class="ml-1 text-rose-500" :title="item.error">ⓘ</span>
              </td>
              <td class="whitespace-nowrap px-2.5 py-1.5 text-right font-mono text-gray-600">
                {{ item.prompt_tokens ? item.prompt_tokens.toLocaleString() : '-' }}
              </td>
              <td class="whitespace-nowrap px-2.5 py-1.5 text-right font-mono">
                <span
                  v-if="item.cached_tokens && item.cached_tokens > 0"
                  class="inline-flex items-center gap-1 rounded border border-teal-200 bg-teal-50 px-1.5 py-0.5 text-[10px] font-semibold text-teal-700"
                  :title="`缓存命中 ${item.cached_tokens.toLocaleString()} tokens`"
                >
                  <span>{{ item.cached_tokens.toLocaleString() }}</span>
                  <span v-if="item.cache_hit_percent" class="opacity-80">{{ item.cache_hit_percent }}%</span>
                </span>
                <span v-else class="text-gray-300">-</span>
              </td>
              <td
                class="whitespace-nowrap px-2.5 py-1.5 text-right font-mono text-gray-600"
                :title="item.total_tokens ? `总计 ${item.total_tokens.toLocaleString()} tokens` : ''"
              >
                {{ item.completion_tokens ? item.completion_tokens.toLocaleString() : '-' }}
              </td>
              <td class="whitespace-nowrap px-2.5 py-1.5 text-right font-mono text-gray-600">
                {{ fmtMs(item.duration_ms) }}
              </td>
              <td class="max-w-[180px] truncate px-2.5 py-1.5 text-gray-500" :title="item.account_email || item.account_id || ''">
                {{ item.account_email || item.account_id || '-' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 分页 4：报错记录 -->
    <div v-show="activeSectionTab === 'errors'" class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <AlertTriangle class="h-4 w-4 text-amber-500" />
          <span class="text-sm font-semibold text-gray-800">报错记录</span>
          <span class="rounded-full bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-700">
            {{ errors.length }} / {{ errorCapacity }}
          </span>
          <span class="text-[11px] text-gray-400">最近 100 条，含错误编号、上游原始内容与堆栈</span>
        </div>
        <div class="flex items-center gap-1.5">
          <Button variant="outline" size="sm" :loading="errorsLoading" @click="loadErrors">
            <RefreshCw class="h-3.5 w-3.5" /><span>刷新</span>
          </Button>
          <Button variant="danger" size="sm" :disabled="!errors.length" @click="clearErrors">
            <Trash2 class="h-3.5 w-3.5" /><span>清空</span>
          </Button>
        </div>
      </div>

      <div v-if="!errors.length" class="mt-3 rounded-xl border border-dashed border-gray-200 p-6 text-center text-xs text-gray-400">
        暂无报错。客户端调用失败（401 / 429 / 403 / 5xx / 参数错误）都会自动记录在这里。
      </div>

      <div v-else class="mt-3 max-h-[520px] divide-y divide-gray-100 overflow-y-auto rounded-xl border border-gray-100">
        <div v-for="item in errors" :key="item.id">
          <button
            type="button"
            class="flex w-full items-center gap-2 px-2.5 py-2 text-left text-[11px] hover:bg-gray-50"
            @click="errorOpen = errorOpen === item.id ? null : item.id"
          >
            <span class="shrink-0 font-mono text-gray-400">{{ item.time }}</span>
            <span class="shrink-0 rounded border px-1.5 py-0.5 font-mono font-semibold" :class="errorStatusClass(item.status)">
              {{ item.status }}
            </span>
            <span class="w-20 shrink-0 truncate text-gray-400">{{ item.source }}</span>
            <span class="w-32 shrink-0 truncate text-gray-500" :title="item.account_email || item.account_id || ''">
              {{ item.account_email || item.account_id || '-' }}
            </span>
            <span class="w-56 shrink-0 truncate font-mono text-gray-500" :title="item.path">{{ item.path }}</span>
            <span class="min-w-0 flex-1 truncate text-gray-700" :title="item.message">{{ item.message }}</span>
            <span class="shrink-0 font-mono text-gray-300">{{ item.id }}</span>
            <ChevronDown class="h-3.5 w-3.5 shrink-0 text-gray-400" :class="errorOpen === item.id ? 'rotate-180' : ''" />
          </button>

          <div v-if="errorOpen === item.id" class="space-y-2 bg-gray-50/80 px-3 py-2.5 text-[11px] text-gray-600">
            <div class="flex flex-wrap gap-x-4 gap-y-1 font-mono">
              <span>error_id: <b>{{ item.id }}</b></span>
              <span>model: {{ item.model || '-' }}</span>
              <span>account: <b class="font-semibold text-gray-800">{{ item.account_email || item.account_id || '-' }}</b><template v-if="item.auth_user"> (u/{{ item.auth_user }})</template></span>
              <span>code: {{ item.code || '-' }}</span>
              <span v-if="item.duration_ms">耗时: {{ item.duration_ms }} ms</span>
            </div>
            <div v-if="item.upstream_body">
              <div class="mb-0.5 font-semibold text-gray-700">上游原始内容</div>
              <pre class="max-h-48 overflow-auto whitespace-pre-wrap break-all rounded border border-gray-200 bg-white p-2 font-mono text-[10px] text-gray-700">{{ item.upstream_body }}</pre>
            </div>
            <div v-if="item.detail">
              <div class="mb-0.5 font-semibold text-gray-700">detail</div>
              <pre class="max-h-40 overflow-auto whitespace-pre-wrap break-all rounded border border-gray-200 bg-white p-2 font-mono text-[10px] text-gray-700">{{ item.detail }}</pre>
            </div>
            <div v-if="item.traceback">
              <div class="mb-0.5 font-semibold text-gray-700">堆栈（{{ item.exc_type }}）</div>
              <pre class="max-h-56 overflow-auto whitespace-pre-wrap break-all rounded border border-gray-200 bg-white p-2 font-mono text-[10px] text-gray-700">{{ item.traceback }}</pre>
            </div>
            <div class="flex justify-end">
              <Button variant="outline" size="sm" @click="copyError(item)">
                <Copy class="h-3 w-3" /><span>复制整条</span>
              </Button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 分页 5：实时模型列表 -->
    <div v-show="activeSectionTab === 'models'" class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <Layers class="h-4 w-4 text-violet-600" />
          <span class="text-sm font-semibold text-gray-800">实时模型（向 Google 现查）</span>
          <span v-if="liveMeta" class="text-[11px] text-gray-400">
            {{ liveMeta.count }} 个 · {{ Math.round(liveMeta.elapsed_ms) }}ms ·
            {{ liveMeta.source === 'upstream' ? '上游直查' : '缓存' }}
            <template v-if="liveMeta.email"> · {{ liveMeta.email }}（{{ liveMeta.tier }}）</template>
          </span>
        </div>
        <div class="flex items-center gap-1.5">
          <label class="flex items-center gap-1 text-[11px] text-gray-500">
            <input v-model="liveChatOnly" type="checkbox" class="h-3 w-3" />
            只看对话模型
          </label>
          <Button variant="outline" size="sm" :loading="liveLoading" @click="loadLiveModels(false, true)">
            <RefreshCw class="h-3.5 w-3.5" /><span>实时拉取</span>
          </Button>
          <Button variant="outline" size="sm" :loading="liveLoading" @click="loadLiveModels(true, true)">
            <Zap class="h-3.5 w-3.5" /><span>拉取并探活</span>
          </Button>
        </div>
      </div>

      <div v-if="!liveModels.length" class="mt-3 rounded-xl border border-dashed border-gray-200 p-6 text-center text-xs text-gray-400">
        点「实时拉取」会用当前账号直接问 Google 要一遍模型清单（不走缓存），
        每个模型都给出 <code>-流式</code> / <code>-假流式</code> / <code>-抗截断</code> 三个可调用名字。
      </div>

      <div v-else class="mt-3 max-h-[480px] space-y-1.5 overflow-y-auto rounded-xl border border-gray-100 p-2">
        <div
          v-for="m in liveFiltered"
          :key="m.id"
          class="rounded-xl border border-gray-100 bg-gray-50/60 px-2.5 py-2"
        >
          <div class="flex flex-wrap items-center gap-2 text-xs">
            <span class="font-mono font-semibold text-gray-800">{{ m.id }}</span>
            <span class="text-gray-400">{{ m.displayName }}</span>
            <span v-if="m.chat" class="rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] text-emerald-700">对话</span>
            <span v-else class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] text-gray-500">非对话</span>
            <span v-if="m.probe" class="rounded px-1.5 py-0.5 text-[10px]"
              :class="m.probe === 'ok' ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-600'">
              {{ m.probe === 'ok' ? '可调用' : '探活失败' }}
            </span>
            <span v-if="m.output_limit" class="text-[10px] text-gray-400">输出上限 {{ m.output_limit }}</span>
            <button class="ml-auto text-[10px] text-sky-600 hover:underline" @click="copyText(m.variants.join('\n'))">
              复制三个名字
            </button>
          </div>
          <div class="mt-1 flex flex-wrap gap-1">
            <button
              v-for="v in m.variants"
              :key="v"
              class="rounded border border-gray-200 bg-white px-1.5 py-0.5 font-mono text-[10px] text-gray-600 hover:border-sky-300 hover:text-sky-700"
              @click="copyText(v)"
            >
              {{ v }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 分页 6：网关增强 & 接入示例 -->
    <div v-show="activeSectionTab === 'config'" class="space-y-4">
      <div v-if="enh" class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div class="flex items-center gap-1.5 text-sm font-semibold text-gray-800">
              <Wand2 class="w-4 h-4 text-brand-600" /> 网关增强（抗截断 / 假流式）
            </div>
            <p class="mt-1 text-[11px] text-gray-500">
              上游把思维链也算进 maxOutputTokens，正文常被截断。抗截断＝给模型一个唯一的正文出口（output_text.content），把整轮内容塞进函数参数、网关解包成正文：单次请求、不续写。只对 -抗截断 生效。
            </p>
          </div>
          <Button variant="primary" size="md" :loading="savingEnh" @click="saveEnhancements">
            <Save class="w-4 h-4" />
            <span>保存增强配置</span>
          </Button>
        </div>

        <div class="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-2">
          <div class="rounded-xl border border-gray-200/80 p-3">
            <label class="flex items-center justify-between gap-2 text-xs font-semibold text-gray-800">
              <span>抗截断（单次完整响应）</span>
              <input v-model="enh.anti_truncation.enabled" type="checkbox" class="h-4 w-4 cursor-pointer accent-brand-500">
            </label>
            <div class="mt-2 space-y-2 text-[11px] text-gray-600">
              <p class="text-gray-500">
                一次请求取回上游完整响应，不注入工具、不续写；客户端要流式时由网关合成 SSE。
              </p>
              <label class="flex items-center justify-between gap-2">
                <span>忽略客户端 max_tokens</span>
                <input v-model="enh.anti_truncation.ignore_client_max_tokens" type="checkbox" class="h-4 w-4 cursor-pointer accent-brand-500">
              </label>
            </div>
          </div>

          <div class="space-y-3">
            <div class="rounded-xl border border-gray-200/80 p-3">
              <label class="flex items-center justify-between gap-2 text-xs font-semibold text-gray-800">
                <span>假流式（非流式取全量 + SSE 切片）</span>
                <input v-model="enh.fake_stream.enabled" type="checkbox" class="h-4 w-4 cursor-pointer accent-brand-500">
              </label>
              <div class="mt-2 grid grid-cols-2 gap-2 text-[11px] text-gray-600">
                <label class="flex items-center justify-between gap-1">
                  <span>切片字符</span>
                  <input v-model.number="enh.fake_stream.chunk_chars" type="number" min="1" class="w-16 rounded border border-gray-200 px-2 py-1 text-right font-mono">
                </label>
                <label class="flex items-center justify-between gap-1">
                  <span>帧间隔 ms</span>
                  <input v-model.number="enh.fake_stream.chunk_delay_ms" type="number" min="0" class="w-16 rounded border border-gray-200 px-2 py-1 text-right font-mono">
                </label>
              </div>
            </div>

            <div class="rounded-xl border border-gray-200/80 p-3 text-[11px] text-gray-600">
              <div class="text-xs font-semibold text-gray-800">模型列表里的三种变体</div>
              <div class="mt-1 space-y-0.5">
                <div><code class="font-mono">模型名-流式</code>：真流式（上游 SSE 直通，首包快）</div>
                <div><code class="font-mono">模型名-假流式</code>：假流式（上游取全量后网关切片推 SSE）</div>
                <div><code class="font-mono">模型名-抗截断</code>：抗截断（正文塞进 output_text 函数参数，一次性完整输出）</div>
              </div>
              <div class="mt-1 text-gray-500">
                兜底模型 <code class="font-mono">{{ aliasInfo?.fallback || 'gemini-flash-latest' }}</code>，
                另配 {{ Object.keys(aliasInfo?.mapping || {}).length }} 条旧名/OpenAI 名映射。
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <div class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
          <div class="text-sm font-semibold text-gray-800">双协议接入地址</div>
          <div class="mt-2 space-y-2 text-[11px]">
            <div class="rounded-xl bg-gray-50 p-2.5">
              <div class="font-semibold text-gray-700">Google Gemini 原生</div>
              <div class="mt-0.5 font-mono text-gray-600">{{ overview?.protocols?.google?.base_url || '/v1beta' }} → {{ overview?.protocols?.google?.example_path }}</div>
              <div class="text-gray-400">鉴权：x-goog-api-key / ?key=</div>
            </div>
            <div class="rounded-xl bg-gray-50 p-2.5">
              <div class="font-semibold text-gray-700">OpenAI 兼容</div>
              <div class="mt-0.5 font-mono text-gray-600">{{ overview?.protocols?.openai?.base_url || '/v1' }} → /v1/chat/completions</div>
              <div class="text-gray-400">鉴权：Authorization: Bearer &lt;api_key&gt;（支持 stream / tools / json_schema）</div>
            </div>
          </div>
        </div>

        <div class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs">
          <div class="flex items-center justify-between">
            <div class="text-sm font-semibold text-gray-800">OpenAI 协议调用示例</div>
            <button type="button" class="flex items-center gap-1 text-[11px] text-brand-600 hover:text-brand-700 cursor-pointer" @click="copyTextPlain(curlExample)">
              <Copy class="w-3 h-3" /> 复制
            </button>
          </div>
          <pre class="mt-2 overflow-x-auto rounded-xl bg-gray-900 p-3 font-mono text-[10px] leading-relaxed text-gray-100">{{ curlExample }}</pre>
        </div>
      </div>
    </div>

    <!-- 额度刷新设置弹窗 -->
    <div v-if="resetModalOpen" class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4 backdrop-blur-xs">
      <div class="w-full max-w-md space-y-4 rounded-2xl border border-gray-100 bg-white p-5 shadow-xl">
        <h3 class="text-base font-bold text-gray-900">设置每日额度刷新时刻</h3>
        <p class="text-[11px] text-gray-500">
          上游 PG 额度按美西自然日结算，美西 00:00 换算到北京时间即 16:00。若你的账号在其它时区结算，可在此改成对应的本地时刻。
        </p>
        <div class="space-y-3 text-xs">
          <div>
            <label class="mb-1 block font-medium text-gray-700">时区</label>
            <select v-model="resetForm.timezone" class="w-full rounded-lg border px-3 py-2 focus:outline-none focus:ring-2 focus:ring-brand-500">
              <option v-for="tz in TIMEZONE_OPTIONS" :key="tz.value" :value="tz.value">{{ tz.label }}</option>
            </select>
          </div>
          <div class="grid grid-cols-2 gap-2">
            <div>
              <label class="mb-1 block font-medium text-gray-700">小时 (0-23)</label>
              <input v-model.number="resetForm.hour" type="number" min="0" max="23" class="w-full rounded-lg border px-3 py-2 focus:outline-none focus:ring-2 focus:ring-brand-500">
            </div>
            <div>
              <label class="mb-1 block font-medium text-gray-700">分钟 (0-59)</label>
              <input v-model.number="resetForm.minute" type="number" min="0" max="59" class="w-full rounded-lg border px-3 py-2 focus:outline-none focus:ring-2 focus:ring-brand-500">
            </div>
          </div>
        </div>
        <div class="flex justify-end gap-2 pt-1">
          <Button variant="outline" size="sm" @click="resetModalOpen = false">取消</Button>
          <Button variant="primary" size="sm" :loading="savingReset" @click="saveResetConfig">
            <Save class="w-3.5 h-3.5" />
            <span>保存并热重载</span>
          </Button>
        </div>
      </div>
    </div>
  </div>
</template>
