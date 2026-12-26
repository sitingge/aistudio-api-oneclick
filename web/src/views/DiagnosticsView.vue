<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePolling } from '@/composables/usePolling.ts'
import type {
  AccessAuditEntry,
  ActivityEntry,
  BackendLogEntry,
  ErrorRecord,
} from '@/types/pool.ts'
import type { ProxyStatus } from '@/types/system.ts'
import Button from '@/components/ui/Button.vue'
import ActivityDetailPanel from '@/components/diagnostics/ActivityDetailPanel.vue'
import {
  Activity,
  AlertTriangle,
  ChevronDown,
  Copy,
  Globe,
  Pause,
  Play,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  Trash2,
} from 'lucide-vue-next'

const toast = useToastStore()
const activeTab = ref<'logs' | 'errors' | 'audit' | 'activity'>('logs')

// 0. 当前生效的上游代理（来源与环境变量/系统代理/自动探测）
const proxyStatus = ref<ProxyStatus | null>(null)
const proxySaving = ref(false)

async function loadProxyStatus() {
  try {
    proxyStatus.value = await systemApi.getProxyStatus()
  } catch {
    // 保留上次已知状态
  }
}

async function toggleDirectProxy() {
  proxySaving.value = true
  try {
    const nextMode = proxyStatus.value?.runtime_direct ? 'auto' : 'direct'
    proxyStatus.value = await systemApi.setProxyMode(nextMode)
    toast.success(nextMode === 'direct' ? '已切换为强制直连（本次运行）' : '已恢复自动代理检测')
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '切换代理模式失败')
  } finally {
    proxySaving.value = false
  }
}

// 1. 后端实时运行日志
const logs = ref<BackendLogEntry[]>([])
const logLevelFilter = ref<'ALL' | 'INFO' | 'WARNING' | 'ERROR'>('ALL')
const logSearch = ref('')
const autoRefreshLogs = ref(true)
const logsLoading = ref(false)

// 2. 报错记录
const errors = ref<ErrorRecord[]>([])
const errorCapacity = ref(200)
const errorOpen = ref<string | null>(null)
const errorsLoading = ref(false)

// 2.5 访问拦截 / 通过记录（含 IP 地址与拦截/通过时间）
const auditItems = ref<AccessAuditEntry[]>([])
const auditCapacity = ref(500)
const auditTotals = ref<{
  blocked: number
  allowed: number
  total: number
  buffer_blocked?: number
  buffer_allowed?: number
}>({
  blocked: 0,
  allowed: 0,
  total: 0,
  buffer_blocked: 0,
  buffer_allowed: 0,
})
const auditDecisionFilter = ref<'all' | 'blocked' | 'allowed'>('all')
const auditScopeFilter = ref<'all' | 'admin' | 'api' | 'csrf' | 'access_request'>('all')
const auditSearch = ref('')
const auditOpen = ref<string | null>(null)
const auditLoading = ref(false)
const autoRefreshAudit = ref(true)

const filteredAudit = computed(() => {
  const kw = auditSearch.value.trim().toLowerCase()
  return auditItems.value.filter((item) => {
    if (auditDecisionFilter.value !== 'all' && item.decision !== auditDecisionFilter.value) {
      return false
    }
    if (auditScopeFilter.value !== 'all' && item.scope !== auditScopeFilter.value) {
      return false
    }
    if (!kw) return true
    const hay = [
      item.id,
      item.time,
      item.decision === 'blocked' ? '拦截 blocked' : '通过 allowed',
      item.scope,
      item.client_ip,
      item.ip_source,
      item.method,
      item.path,
      item.code,
      item.reason,
      item.identity,
      String(item.status),
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
    return hay.includes(kw)
  })
})

// 3. 实时调用记录
const activity = ref<ActivityEntry[]>([])
const activeCount = ref(0)
const activityTotals = ref<{
  ok: number
  error: number
  aborted?: number
  avg_ms: number
  avg_ttft_ms?: number
  cached_requests?: number
  total_cached_tokens?: number
}>({
  ok: 0,
  error: 0,
  aborted: 0,
  avg_ms: 0,
  avg_ttft_ms: 0,
  cached_requests: 0,
  total_cached_tokens: 0,
})
const activityLoading = ref(false)
const activityOpen = ref<string | null>(null)
const activitySearch = ref('')
const activityStatusFilter = ref<'ALL' | 'active' | 'ok' | 'error'>('ALL')
const autoRefreshActivity = ref(true)

const filteredActivity = computed(() => {
  const kw = activitySearch.value.trim().toLowerCase()
  return activity.value.filter((item) => {
    if (activityStatusFilter.value === 'active' && item.status !== 'active') return false
    if (activityStatusFilter.value === 'ok' && item.status !== 'ok') return false
    if (activityStatusFilter.value === 'error' && item.status !== 'error' && item.status !== 'aborted') {
      return false
    }
    if (!kw) return true
    const hay = [
      item.id,
      item.model,
      item.requested_model,
      item.account_email,
      item.account_id,
      item.path,
      item.api_key_label,
      item.client_ip,
      item.error,
      item.received_full_time,
      item.received_time,
      item.time,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
    return hay.includes(kw)
  })
})

const filteredLogs = computed(() => {
  const kw = logSearch.value.trim().toLowerCase()
  return logs.value.filter((item) => {
    if (logLevelFilter.value !== 'ALL' && item.level !== logLevelFilter.value) return false
    if (!kw) return true
    return (
      item.message.toLowerCase().includes(kw) ||
      item.logger.toLowerCase().includes(kw) ||
      item.time.toLowerCase().includes(kw)
    )
  })
})

async function loadLogs() {
  logsLoading.value = true
  try {
    const res = await poolApi.logs(300, logLevelFilter.value)
    logs.value = res.items || []
  } catch {
    // 保留旧日志
  } finally {
    logsLoading.value = false
  }
}

async function clearLogs() {
  try {
    await poolApi.clearLogs()
    logs.value = []
    toast.success('已清空内存日志视图')
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '清空失败')
  }
}

async function loadErrors() {
  errorsLoading.value = true
  try {
    const res = await poolApi.errors(100)
    errors.value = res.items
    errorCapacity.value = res.capacity
  } catch {
    // ignore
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

async function loadAudit() {
  auditLoading.value = true
  try {
    const res = await poolApi.accessAudit({ limit: 300 })
    auditItems.value = res.items || []
    auditCapacity.value = res.capacity || 500
    auditTotals.value = res.totals || { blocked: 0, allowed: 0, total: 0 }
  } catch {
    // ignore
  } finally {
    auditLoading.value = false
  }
}

async function clearAudit() {
  if (!confirm('确定清空全部拦截 / 通过审计记录吗？')) return
  try {
    const res = await poolApi.clearAccessAudit()
    toast.success(`已清空 ${res.cleared} 条访问记录`)
    await loadAudit()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '清空失败')
  }
}

function auditScopeLabel(scope: string) {
  if (scope === 'admin') return '后台管理'
  if (scope === 'api') return 'API 调用'
  if (scope === 'csrf') return 'CSRF 防护'
  if (scope === 'access_request') return '访客申请'
  return scope || '其他'
}

function auditIpSourceClass(src: string) {
  if (src === '本机') return 'bg-slate-100 text-slate-600 border-slate-200'
  if (src === '局域网') return 'bg-sky-50 text-sky-700 border-sky-200'
  return 'bg-amber-50 text-amber-700 border-amber-200'
}

async function copyIp(ip: string) {
  try {
    await navigator.clipboard.writeText(ip)
    toast.success(`已复制 IP: ${ip}`)
  } catch {
    toast.error('复制失败')
  }
}

async function copyAuditItem(item: AccessAuditEntry) {
  try {
    await navigator.clipboard.writeText(JSON.stringify(item, null, 2))
    toast.success('已复制完整访问记录')
  } catch {
    toast.error('复制失败')
  }
}

async function copyAuditText() {
  const txt = filteredAudit.value
    .map(
      (it) =>
        `${it.time} [${it.decision === 'blocked' ? '拦截' : '通过'}] [HTTP ${it.status}] [${auditScopeLabel(it.scope)}] IP=${it.client_ip}(${it.ip_source}) ${it.method} ${it.path} | ${it.reason}${it.identity ? ` (${it.identity})` : ''}`,
    )
    .join('\n')
  try {
    await navigator.clipboard.writeText(txt)
    toast.success('已复制当前拦截/通过记录')
  } catch {
    toast.error('复制失败')
  }
}

async function loadActivity() {
  activityLoading.value = true
  try {
    const res = await poolApi.activity(100)
    activity.value = res.items
    activeCount.value = res.active
    activityTotals.value = res.totals
  } catch {
    // ignore
  } finally {
    activityLoading.value = false
  }
}

async function clearActivity() {
  if (!confirm('清空调用记录列表吗？')) return
  try {
    await poolApi.clearActivity()
    await loadActivity()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '清空失败')
  }
}

function levelColor(level: string) {
  if (level === 'ERROR' || level === 'CRITICAL') return 'text-rose-400'
  if (level === 'WARNING') return 'text-amber-300'
  if (level === 'DEBUG') return 'text-cyan-300'
  return 'text-emerald-400'
}

function errorStatusClass(status: number) {
  if (status >= 500) return 'bg-rose-50 text-rose-700 border-rose-200'
  if (status === 429) return 'bg-amber-50 text-amber-700 border-amber-200'
  if (status >= 400) return 'bg-sky-50 text-sky-700 border-sky-200'
  return 'bg-slate-100 text-slate-600 border-slate-200'
}

function activityStatusOf(entry: ActivityEntry) {
  if (entry.status === 'active') return { label: '进行中', cls: 'bg-sky-50 text-sky-700 border-sky-200' }
  if (entry.status === 'ok') return { label: '成功', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' }
  if (entry.status === 'aborted') return { label: '中断', cls: 'bg-slate-100 text-slate-600 border-slate-200' }
  return { label: '失败', cls: 'bg-rose-50 text-rose-700 border-rose-200' }
}

function thinkingBadgeOf(entry: ActivityEntry) {
  const raw = (entry.thinking || '').trim()
  if (!raw) return { label: '-', cls: 'bg-slate-100 text-slate-500 border-slate-200' }
  const norm = raw.toLowerCase()
  if (norm === 'extra_high' || norm === 'xhigh') {
    return { label: 'xhigh', cls: 'bg-rose-50 text-rose-700 border-rose-200' }
  }
  if (norm === 'high') {
    return { label: 'high', cls: 'bg-brand-50 text-brand-700 border-brand-200' }
  }
  if (norm === 'medium') {
    return { label: 'medium', cls: 'bg-sky-50 text-sky-700 border-sky-200' }
  }
  if (norm === 'low') {
    return { label: 'low', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' }
  }
  if (norm === 'minimal') {
    return { label: 'minimal', cls: 'bg-amber-50 text-amber-700 border-amber-200' }
  }
  if (norm === 'none' || norm === 'off' || norm === 'disabled') {
    return { label: 'none', cls: 'bg-slate-100 text-slate-500 border-slate-200' }
  }
  if (norm === 'auto') {
    return { label: 'auto', cls: 'bg-slate-100 text-slate-600 border-slate-200' }
  }
  if (norm.startsWith('budget:')) {
    const budget = raw.slice('budget:'.length).trim()
    return { label: budget ? `${budget} tok` : raw, cls: 'bg-sky-50 text-sky-700 border-sky-200' }
  }
  return { label: raw, cls: 'bg-slate-100 text-slate-600 border-slate-200' }
}

function fmtMs(ms: number | null | undefined) {
  if (ms === null || ms === undefined || Number.isNaN(ms)) return '-'
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(2)} s`
}

function displayDurationMs(entry: ActivityEntry): number | null {
  if (entry.status === 'active') {
    return entry.elapsed_ms ?? entry.duration_ms ?? null
  }
  return entry.duration_ms ?? entry.elapsed_ms ?? null
}

function speedTooltipOf(entry: ActivityEntry): string {
  if (entry.tokens_per_sec_basis === 'upstream_with_thinking') {
    return '综合生成速率（含思考）：按「发往上游 → 请求结束」计算'
  }
  if (entry.tokens_per_sec_basis === 'upstream') {
    return '综合生成速率：按「发往上游 → 请求结束」计算'
  }
  return '流式出字速率：按「首包到达 → 请求结束」计算'
}

function toggleActivityOpen(id: string) {
  activityOpen.value = activityOpen.value === id ? null : id
}

async function copyActivity(item: ActivityEntry) {
  try {
    await navigator.clipboard.writeText(JSON.stringify(item, null, 2))
    toast.success('已复制完整调用详情')
  } catch {
    toast.error('复制失败')
  }
}

async function copyError(item: ErrorRecord) {
  try {
    await navigator.clipboard.writeText(JSON.stringify(item, null, 2))
    toast.success('已复制完整报错详情')
  } catch {
    toast.error('复制失败')
  }
}

async function copyLogsText() {
  const txt = filteredLogs.value
    .map((l) => `${l.time} [${l.level}] [${l.logger}] ${l.message}`)
    .join('\n')
  try {
    await navigator.clipboard.writeText(txt)
    toast.success('已复制当前日志内容')
  } catch {
    toast.error('复制失败')
  }
}

onMounted(() => {
  void loadProxyStatus()
  void loadLogs()
  void loadErrors()
  void loadAudit()
  void loadActivity()
})

usePolling(() => {
  void loadProxyStatus()
  if (autoRefreshLogs.value) void loadLogs()
  if (autoRefreshActivity.value) void loadActivity()
  if (autoRefreshAudit.value) void loadAudit()
  void loadErrors()
}, 4000)
</script>

<template>
  <div class="space-y-4">
    <!-- 上游代理与来源 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white px-4 py-3 shadow-2xs flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-2 text-xs text-slate-600">
        <Globe class="w-4 h-4 text-brand-600" />
        <span class="font-semibold text-slate-800">上游代理</span>
        <code class="rounded-lg bg-slate-100 px-2 py-1 font-mono text-[11px] text-slate-800 break-all">
          {{ proxyStatus?.url || '直连 / TUN' }}
        </code>
        <span class="text-slate-400">·</span>
        <span>来源：{{ proxyStatus?.source_label || '读取中…' }}</span>
        <span
          v-if="proxyStatus?.runtime_direct"
          class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700"
        >
          强制直连中
        </span>
        <span
          v-else-if="proxyStatus?.env_direct"
          class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] font-semibold text-slate-600"
        >
          环境变量直连
        </span>
      </div>
      <Button
        variant="outline"
        size="sm"
        :loading="proxySaving"
        title="仅本次运行生效；重启后恢复环境变量/系统代理自动检测"
        @click="toggleDirectProxy"
      >
        {{ proxyStatus?.runtime_direct ? '恢复自动检测' : '强制直连' }}
      </Button>
    </div>

    <!-- 顶部切换栏 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white p-3.5 sm:p-4 shadow-2xs flex flex-wrap items-center justify-between gap-2.5 sm:gap-3">
      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3 sm:px-3.5 py-2 rounded-xl text-xs font-semibold whitespace-nowrap transition-all cursor-pointer"
          :class="activeTab === 'logs' ? 'bg-brand-600 text-white shadow-2xs' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
          @click="activeTab = 'logs'"
        >
          <Terminal class="w-3.5 h-3.5 shrink-0" />
          <span>后端实时运行日志 ({{ logs.length }})</span>
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3 sm:px-3.5 py-2 rounded-xl text-xs font-semibold whitespace-nowrap transition-all cursor-pointer"
          :class="activeTab === 'errors' ? 'bg-brand-600 text-white shadow-2xs' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
          @click="activeTab = 'errors'"
        >
          <AlertTriangle class="w-3.5 h-3.5 shrink-0" />
          <span>报错排查记录 ({{ errors.length }})</span>
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3 sm:px-3.5 py-2 rounded-xl text-xs font-semibold whitespace-nowrap transition-all cursor-pointer"
          :class="activeTab === 'audit' ? 'bg-brand-600 text-white shadow-2xs' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
          @click="activeTab = 'audit'"
        >
          <ShieldAlert class="w-3.5 h-3.5 shrink-0" />
          <span>拦截 / 通过记录 ({{ auditItems.length }})</span>
          <span
            v-if="auditTotals.buffer_blocked && auditTotals.buffer_blocked > 0"
            class="rounded-full px-1.5 py-0.2 text-[10px] font-bold"
            :class="activeTab === 'audit' ? 'bg-rose-400/30 text-white' : 'bg-rose-100 text-rose-700'"
          >
            拦截 {{ auditTotals.buffer_blocked }}
          </span>
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3 sm:px-3.5 py-2 rounded-xl text-xs font-semibold whitespace-nowrap transition-all cursor-pointer"
          :class="activeTab === 'activity' ? 'bg-brand-600 text-white shadow-2xs' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
          @click="activeTab = 'activity'"
        >
          <Activity class="w-3.5 h-3.5 shrink-0" />
          <span>实时调用记录 ({{ activity.length }})</span>
        </button>
      </div>

      <span class="text-[11px] text-slate-400 font-mono break-all">
        日志: data/gateway.log · 报错: data/errors.jsonl · 审计: data/access_audit.jsonl
      </span>
    </div>

    <!-- 分页 1：后端实时日志 -->
    <div v-show="activeTab === 'logs'" class="rounded-2xl border border-slate-200/80 bg-white p-3.5 sm:p-4 shadow-2xs space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2 w-full sm:w-auto">
          <div class="relative w-full sm:w-64">
            <input
              v-model="logSearch"
              type="search"
              name="diag_log_filter"
              autocomplete="off"
              autocorrect="off"
              autocapitalize="off"
              spellcheck="false"
              data-lpignore="true"
              data-1p-ignore
              placeholder="过滤日志关键词（如 401 / sync / error / model）"
              class="w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-1.5 pr-7 text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
            >
            <button
              v-if="logSearch"
              type="button"
              title="清空筛选"
              class="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 text-xs px-1 cursor-pointer"
              @click="logSearch = ''"
            >
              ✕
            </button>
          </div>
          <div class="inline-flex rounded-xl bg-slate-100 p-0.5 text-xs">
            <button
              v-for="lvl in (['ALL', 'INFO', 'WARNING', 'ERROR'] as const)"
              :key="lvl"
              type="button"
              class="px-2.5 py-1 rounded-lg transition-all cursor-pointer font-mono whitespace-nowrap"
              :class="logLevelFilter === lvl ? 'bg-white text-slate-900 font-semibold shadow-2xs' : 'text-slate-500'"
              @click="logLevelFilter = lvl; loadLogs()"
            >
              {{ lvl }}
            </button>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-1.5">
          <Button variant="outline" size="sm" @click="autoRefreshLogs = !autoRefreshLogs">
            <Pause v-if="autoRefreshLogs" class="w-3.5 h-3.5" />
            <Play v-else class="w-3.5 h-3.5" />
            <span>{{ autoRefreshLogs ? '暂停自动刷新' : '恢复自动刷新' }}</span>
          </Button>
          <Button variant="outline" size="sm" :loading="logsLoading" @click="loadLogs">
            <RefreshCw class="w-3.5 h-3.5" /><span>刷新</span>
          </Button>
          <Button variant="outline" size="sm" @click="copyLogsText">
            <Copy class="w-3.5 h-3.5" /><span>复制</span>
          </Button>
          <Button variant="danger" size="sm" @click="clearLogs">
            <Trash2 class="w-3.5 h-3.5" /><span>清空</span>
          </Button>
        </div>
      </div>

      <div class="rounded-xl bg-slate-950 text-slate-200 p-3 sm:p-3.5 font-mono text-[11px] leading-relaxed h-[62vh] overflow-y-auto space-y-1.5 sm:space-y-1">
        <div v-if="!filteredLogs.length" class="text-slate-500 py-10 text-center space-y-2">
          <div>暂无匹配的后端日志。</div>
          <button
            v-if="logs.length && (logSearch || logLevelFilter !== 'ALL')"
            type="button"
            class="inline-flex items-center rounded-lg border border-slate-700 bg-slate-900 px-3 py-1 text-xs font-sans font-medium text-sky-400 hover:bg-slate-800 cursor-pointer"
            @click="logSearch = ''; logLevelFilter = 'ALL'; loadLogs()"
          >
            清空筛选条件（显示全部 {{ logs.length }} 条）
          </button>
        </div>
        <div
          v-for="entry in filteredLogs"
          :key="entry.id"
          class="flex flex-col sm:flex-row sm:items-start gap-0.5 sm:gap-2 border-b border-slate-800/60 pb-1.5 sm:pb-1 last:border-0"
        >
          <div class="flex items-center gap-1.5 sm:contents text-[10px] sm:text-[11px]">
            <span class="text-slate-500 shrink-0">{{ entry.time }}</span>
            <span class="font-semibold shrink-0 sm:w-16" :class="levelColor(entry.level)">[{{ entry.level }}]</span>
            <span class="text-sky-400 shrink-0 max-w-[160px] sm:max-w-[180px] truncate" :title="entry.logger">[{{ entry.logger }}]</span>
          </div>
          <span class="whitespace-pre-wrap break-all text-slate-100">{{ entry.message }}</span>
        </div>
      </div>
    </div>

    <!-- 分页 2：报错记录 -->
    <div v-show="activeTab === 'errors'" class="rounded-2xl border border-slate-200/80 bg-white p-3.5 sm:p-4 shadow-2xs space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="text-xs text-slate-500">
          保留最近 {{ errorCapacity }} 条调用报错与上游原始错误内容，点击条目可展开堆栈并一键复制。
        </div>
        <div class="flex items-center gap-1.5">
          <Button variant="outline" size="sm" :loading="errorsLoading" @click="loadErrors">
            <RefreshCw class="w-3.5 h-3.5" /><span>刷新</span>
          </Button>
          <Button variant="danger" size="sm" :disabled="!errors.length" @click="clearErrors">
            <Trash2 class="w-3.5 h-3.5" /><span>清空</span>
          </Button>
        </div>
      </div>

      <div v-if="!errors.length" class="rounded-xl border border-dashed border-slate-200 p-10 text-center text-xs text-slate-400">
        目前没有报错记录。
      </div>

      <div v-else class="space-y-2">
        <div
          v-for="err in errors"
          :key="err.id"
          class="rounded-xl border border-slate-200 bg-slate-50/40 overflow-hidden"
        >
          <button
            type="button"
            class="w-full px-3 sm:px-3.5 py-2.5 flex flex-wrap items-center gap-2 text-left text-xs hover:bg-slate-50 cursor-pointer"
            @click="errorOpen = errorOpen === err.id ? null : err.id"
          >
            <span class="inline-flex items-center whitespace-nowrap shrink-0 rounded border px-1.5 py-0.5 font-mono font-semibold" :class="errorStatusClass(err.status)">
              HTTP {{ err.status }}
            </span>
            <span class="font-mono text-slate-400 whitespace-nowrap shrink-0">{{ err.time }}</span>
            <span
              v-if="err.client_ip"
              class="inline-flex items-center rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[11px] text-slate-600 whitespace-nowrap shrink-0"
              title="请求来源 IP"
            >
              IP {{ err.client_ip }}
            </span>
            <span class="font-mono text-slate-700 font-medium break-all sm:break-normal">{{ err.model || err.path }}</span>
            <span class="basis-full sm:basis-auto sm:flex-1 min-w-0 truncate text-slate-700">{{ err.message }}</span>
            <ChevronDown
              class="w-4 h-4 text-slate-400 shrink-0 ml-auto transition-transform"
              :class="{ 'rotate-180': errorOpen === err.id }"
            />
          </button>

          <div v-if="errorOpen === err.id" class="border-t border-slate-200 bg-white p-3.5 space-y-2 text-xs">
            <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500">
              <span>错误编号: <code class="font-mono text-slate-700">{{ err.id }}</code> · 来源 IP: <code class="font-mono text-slate-700">{{ err.client_ip || '-' }}</code> · 账号: {{ err.account_email || err.account_id || '-' }}</span>
              <Button variant="outline" size="sm" @click="copyError(err)">
                <Copy class="w-3 h-3" /><span>复制完整报错</span>
              </Button>
            </div>
            <pre v-if="err.upstream_body" class="rounded-lg bg-slate-950 text-rose-200 p-2.5 text-[11px] overflow-x-auto max-h-48">{{ err.upstream_body }}</pre>
            <pre v-if="err.traceback" class="rounded-lg bg-slate-100 text-slate-700 p-2.5 text-[11px] overflow-x-auto max-h-48">{{ err.traceback }}</pre>
          </div>
        </div>
      </div>
    </div>

    <!-- 分页 2.5：访问拦截 / 通过记录（IP 地址 + 拦截/通过时间） -->
    <div v-show="activeTab === 'audit'" class="rounded-2xl border border-slate-200/80 bg-white p-3.5 sm:p-4 shadow-2xs space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span class="inline-flex items-center gap-1 rounded-full border border-rose-200 bg-rose-50 px-2.5 py-0.5 font-semibold text-rose-700">
            <ShieldAlert class="w-3 h-3" />
            <span>已拦截 {{ auditTotals.blocked }}</span>
          </span>
          <span class="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 font-semibold text-emerald-700">
            <ShieldCheck class="w-3 h-3" />
            <span>已通过 {{ auditTotals.allowed }}</span>
          </span>
          <span class="text-slate-400">
            保留最近 {{ auditCapacity }} 条（自动落盘至 data/access_audit.jsonl）
          </span>
        </div>

        <div class="flex flex-wrap items-center gap-1.5">
          <Button variant="outline" size="sm" @click="autoRefreshAudit = !autoRefreshAudit">
            <Pause v-if="autoRefreshAudit" class="w-3.5 h-3.5" />
            <Play v-else class="w-3.5 h-3.5" />
            <span>{{ autoRefreshAudit ? '暂停自动刷新' : '恢复自动刷新' }}</span>
          </Button>
          <Button variant="outline" size="sm" :loading="auditLoading" @click="loadAudit">
            <RefreshCw class="w-3.5 h-3.5" /><span>刷新</span>
          </Button>
          <Button variant="outline" size="sm" :disabled="!filteredAudit.length" @click="copyAuditText">
            <Copy class="w-3.5 h-3.5" /><span>复制</span>
          </Button>
          <Button variant="danger" size="sm" :disabled="!auditItems.length" @click="clearAudit">
            <Trash2 class="w-3.5 h-3.5" /><span>清空</span>
          </Button>
        </div>
      </div>

      <!-- 筛选栏 -->
      <div class="flex flex-wrap items-center gap-2">
        <div class="relative w-full sm:w-64">
          <input
            v-model="auditSearch"
            type="search"
            name="diag_audit_filter"
            autocomplete="off"
            spellcheck="false"
            placeholder="搜索 IP / 路径 / 原因 / Key 备注"
            class="w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-1.5 pr-7 text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
          >
          <button
            v-if="auditSearch"
            type="button"
            class="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 text-xs px-1 cursor-pointer"
            @click="auditSearch = ''"
          >
            ✕
          </button>
        </div>

        <div class="inline-flex rounded-xl bg-slate-100 p-0.5 text-xs">
          <button
            v-for="opt in ([
              { key: 'all', label: '全部' },
              { key: 'blocked', label: '仅拦截' },
              { key: 'allowed', label: '仅通过' },
            ] as const)"
            :key="opt.key"
            type="button"
            class="px-2.5 py-1 rounded-lg transition-all cursor-pointer whitespace-nowrap"
            :class="auditDecisionFilter === opt.key ? 'bg-white text-slate-900 font-semibold shadow-2xs' : 'text-slate-500'"
            @click="auditDecisionFilter = opt.key"
          >
            {{ opt.label }}
          </button>
        </div>

        <div class="inline-flex flex-wrap rounded-xl bg-slate-100 p-0.5 text-xs">
          <button
            v-for="sc in ([
              { key: 'all', label: '全部范围' },
              { key: 'admin', label: '后台管理' },
              { key: 'api', label: 'API 调用' },
              { key: 'csrf', label: 'CSRF' },
              { key: 'access_request', label: '访客申请' },
            ] as const)"
            :key="sc.key"
            type="button"
            class="px-2 py-1 rounded-lg transition-all cursor-pointer whitespace-nowrap"
            :class="auditScopeFilter === sc.key ? 'bg-white text-slate-900 font-semibold shadow-2xs' : 'text-slate-500'"
            @click="auditScopeFilter = sc.key"
          >
            {{ sc.label }}
          </button>
        </div>
      </div>

      <div v-if="!filteredAudit.length" class="rounded-xl border border-dashed border-slate-200 p-10 text-center text-xs text-slate-400">
        暂无匹配的拦截 / 通过记录。
      </div>

      <div v-else class="space-y-2 max-h-[64vh] overflow-y-auto pr-0.5">
        <div
          v-for="item in filteredAudit"
          :key="item.id"
          class="rounded-xl border overflow-hidden transition-colors"
          :class="item.decision === 'blocked' ? 'border-rose-200/80 bg-rose-50/25' : 'border-slate-200 bg-slate-50/40'"
        >
          <button
            type="button"
            class="w-full px-3 sm:px-3.5 py-2.5 flex flex-wrap items-center gap-2 text-left text-xs hover:bg-white/70 cursor-pointer"
            @click="auditOpen = auditOpen === item.id ? null : item.id"
          >
            <!-- 拦截 / 通过结论 -->
            <span
              class="inline-flex items-center gap-1 whitespace-nowrap shrink-0 rounded-md border px-2 py-0.5 font-semibold"
              :class="item.decision === 'blocked'
                ? 'border-rose-200 bg-rose-50 text-rose-700'
                : 'border-emerald-200 bg-emerald-50 text-emerald-700'"
            >
              <ShieldAlert v-if="item.decision === 'blocked'" class="w-3 h-3" />
              <ShieldCheck v-else class="w-3 h-3" />
              <span>{{ item.decision === 'blocked' ? '拦截' : '通过' }}</span>
              <span class="font-mono text-[10px] opacity-80">{{ item.status }}</span>
            </span>

            <!-- 拦截或通过时间 -->
            <span
              class="font-mono text-[11px] text-slate-500 whitespace-nowrap shrink-0"
              :title="item.decision === 'blocked' ? '拦截时间' : '通过时间'"
            >
              {{ item.time }}
            </span>

            <!-- 来源 IP 地址与归属标签 -->
            <span
              class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-0.5 font-mono text-[11px] font-semibold text-slate-800 whitespace-nowrap shrink-0 hover:border-brand-400"
              title="点击复制 IP 地址"
              @click.stop="copyIp(item.client_ip)"
            >
              <span>{{ item.client_ip }}</span>
              <span
                class="rounded border px-1 py-0 text-[10px] font-sans font-medium"
                :class="auditIpSourceClass(item.ip_source)"
              >
                {{ item.ip_source }}
              </span>
            </span>

            <!-- 范围与接口路径 -->
            <span class="inline-flex items-center rounded border border-slate-200 bg-slate-100/80 px-1.5 py-0.5 text-[10px] font-medium text-slate-600 whitespace-nowrap shrink-0">
              {{ auditScopeLabel(item.scope) }}
            </span>
            <span class="font-mono text-[11px] text-slate-700 shrink-0 max-w-[220px] truncate" :title="`${item.method} ${item.path}`">
              {{ item.method }} {{ item.path }}
            </span>

            <!-- 原因与身份 -->
            <span class="basis-full sm:basis-auto sm:flex-1 min-w-0 truncate text-slate-700" :title="item.reason">
              {{ item.reason }}
            </span>

            <span
              v-if="item.identity"
              class="inline-flex items-center rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[10px] font-medium text-indigo-700 whitespace-nowrap shrink-0"
            >
              {{ item.identity }}
            </span>
            <span
              v-if="item.repeat_count && item.repeat_count > 1"
              class="inline-flex items-center rounded-full border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-500 whitespace-nowrap shrink-0"
              title="短时间内合并计数的同来源次数"
            >
              ×{{ item.repeat_count }}
            </span>

            <ChevronDown
              class="w-4 h-4 text-slate-400 shrink-0 ml-auto transition-transform"
              :class="{ 'rotate-180': auditOpen === item.id }"
            />
          </button>

          <div v-if="auditOpen === item.id" class="border-t border-slate-200/80 bg-white p-3.5 space-y-2 text-xs">
            <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500">
              <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
                <span>记录编号: <code class="font-mono text-slate-700">{{ item.id }}</code></span>
                <span>{{ item.decision === 'blocked' ? '拦截时间' : '通过时间' }}: <code class="font-mono text-slate-700">{{ item.time }}</code></span>
                <span>来源 IP: <code class="font-mono text-slate-700">{{ item.client_ip }}</code> ({{ item.ip_source }})</span>
                <span>原因码: <code class="font-mono text-slate-700">{{ item.code }}</code></span>
              </div>
              <Button variant="outline" size="sm" @click="copyAuditItem(item)">
                <Copy class="w-3 h-3" /><span>复制详情</span>
              </Button>
            </div>
            <div class="rounded-lg bg-slate-50 border border-slate-200/80 p-2.5 text-[11px] text-slate-700 space-y-1">
              <div><span class="text-slate-400">请求目标：</span><code class="font-mono">{{ item.method }} {{ item.path }}</code> (HTTP {{ item.status }})</div>
              <div><span class="text-slate-400">判定说明：</span>{{ item.reason }}</div>
              <div v-if="item.identity"><span class="text-slate-400">凭据标识：</span>{{ item.identity }}</div>
              <div v-if="item.user_agent" class="break-all"><span class="text-slate-400">User-Agent：</span><code class="font-mono text-slate-600">{{ item.user_agent }}</code></div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 分页 3：实时调用活动 -->
    <div v-show="activeTab === 'activity'" class="rounded-2xl border border-slate-200/80 bg-white p-3.5 sm:p-4 shadow-2xs space-y-3">
      <!-- 汇总指标与控制按钮 -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1.5 text-xs">
          <span
            class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 font-semibold whitespace-nowrap shrink-0"
            :class="activeCount > 0 ? 'border-sky-300 bg-sky-50 text-sky-700' : 'border-slate-200 bg-slate-50 text-slate-500'"
          >
            <span class="h-1.5 w-1.5 rounded-full" :class="activeCount > 0 ? 'animate-pulse bg-sky-500' : 'bg-slate-400'" />
            进行中 {{ activeCount }}
          </span>
          <span class="text-slate-500 whitespace-nowrap">
            成功 <strong class="text-emerald-600">{{ activityTotals.ok }}</strong>
            · 失败 <strong class="text-rose-600">{{ activityTotals.error }}</strong>
          </span>
          <span class="text-slate-500 whitespace-nowrap font-mono text-[11px]">
            均首包 {{ fmtMs(activityTotals.avg_ttft_ms) }} · 均总耗时 {{ fmtMs(activityTotals.avg_ms) }}
            <template v-if="activityTotals.cached_requests">
              · <strong class="text-teal-600">缓存命中 {{ activityTotals.cached_requests }} 次</strong>
            </template>
          </span>
        </div>

        <div class="flex flex-wrap items-center gap-1.5">
          <Button variant="outline" size="sm" @click="autoRefreshActivity = !autoRefreshActivity">
            <Pause v-if="autoRefreshActivity" class="w-3.5 h-3.5" />
            <Play v-else class="w-3.5 h-3.5" />
            <span>{{ autoRefreshActivity ? '暂停刷新' : '恢复刷新' }}</span>
          </Button>
          <Button variant="outline" size="sm" :loading="activityLoading" @click="loadActivity">
            <RefreshCw class="w-3.5 h-3.5" /><span>刷新</span>
          </Button>
          <Button variant="danger" size="sm" :disabled="!activity.length" @click="clearActivity">
            <Trash2 class="w-3.5 h-3.5" /><span>清空</span>
          </Button>
        </div>
      </div>

      <!-- 搜索与状态筛选栏（窄屏自动换行） -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2 w-full sm:w-auto">
          <div class="relative w-full sm:w-64">
            <input
              v-model="activitySearch"
              type="search"
              name="diag_activity_filter"
              autocomplete="off"
              autocorrect="off"
              autocapitalize="off"
              spellcheck="false"
              data-lpignore="true"
              data-1p-ignore
              placeholder="筛选模型 / 账号 / 编号 / 路径 / Key"
              class="w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-1.5 pr-7 text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
            >
            <button
              v-if="activitySearch"
              type="button"
              title="清空筛选"
              class="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600 text-xs px-1 cursor-pointer"
              @click="activitySearch = ''"
            >
              ✕
            </button>
          </div>
          <div class="inline-flex rounded-xl bg-slate-100 p-0.5 text-xs">
            <button
              v-for="opt in ([
                { key: 'ALL', label: '全部' },
                { key: 'active', label: '进行中' },
                { key: 'ok', label: '成功' },
                { key: 'error', label: '失败/中断' },
              ] as const)"
              :key="opt.key"
              type="button"
              class="px-2.5 py-1 rounded-lg transition-all cursor-pointer whitespace-nowrap"
              :class="activityStatusFilter === opt.key ? 'bg-white text-slate-900 font-semibold shadow-2xs' : 'text-slate-500'"
              @click="activityStatusFilter = opt.key"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>
        <span class="text-[11px] text-slate-400">
          点击任意一条可展开收包/发往上游/首包/完成时间轴（共 {{ filteredActivity.length }} 条）
        </span>
      </div>

      <div v-if="!filteredActivity.length" class="rounded-xl border border-dashed border-slate-200 p-10 text-center text-xs text-slate-400 space-y-2">
        <div>{{ activity.length ? '没有符合筛选条件的调用记录。' : '还没有调用记录。' }}</div>
        <button
          v-if="activity.length && (activitySearch || activityStatusFilter !== 'ALL')"
          type="button"
          class="inline-flex items-center rounded-lg border border-slate-200 bg-white px-3 py-1 text-xs font-medium text-brand-600 hover:bg-slate-50 cursor-pointer"
          @click="activitySearch = ''; activityStatusFilter = 'ALL'"
        >
          清空筛选条件（显示全部 {{ activity.length }} 条）
        </button>
      </div>

      <template v-else>
        <!-- 手机 / 窄屏卡片列表（< lg 启用，杜绝横向溢出与挤压断字） -->
        <div class="lg:hidden space-y-2.5">
          <div
            v-for="item in filteredActivity"
            :key="`m-${item.id}`"
            class="rounded-xl border border-slate-200/90 bg-slate-50/40 overflow-hidden text-xs"
          >
            <button
              type="button"
              class="w-full p-3 text-left space-y-2 hover:bg-slate-50/80 transition-colors cursor-pointer"
              @click="toggleActivityOpen(item.id)"
            >
              <!-- 头部：模型名 + 状态 + 展开箭头 -->
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0 flex-1">
                  <div class="font-mono font-semibold text-slate-800 break-all leading-snug" :title="item.model || '-'">
                    {{ (item.model || '-').replace(/^models\//, '') }}
                  </div>
                  <div class="mt-1 flex flex-wrap items-center gap-1.5 font-mono text-[10px] text-slate-500">
                    <span class="rounded bg-slate-200/70 px-1.5 py-0.5 text-slate-700">{{ item.protocol }} · {{ item.mode }}</span>
                    <span
                      v-if="item.thinking"
                      class="inline-flex items-center whitespace-nowrap rounded border px-1.5 py-0.5 font-semibold leading-none"
                      :class="thinkingBadgeOf(item).cls"
                    >
                      {{ thinkingBadgeOf(item).label }}
                    </span>
                    <span
                      v-if="item.cache_replay_hit"
                      class="rounded border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 text-indigo-700 font-semibold"
                      title="断连缓存回放命中（0 次上游请求，未重复扣额度）"
                    >
                      回放命中
                    </span>
                    <span
                      v-if="item.cached_tokens && item.cached_tokens > 0"
                      class="rounded border border-teal-200 bg-teal-50 px-1.5 py-0.5 text-teal-700 font-semibold"
                      :title="`缓存命中 ${item.cached_tokens.toLocaleString()} tokens`"
                    >
                      缓存 {{ item.cache_hit_percent ? `${item.cache_hit_percent}%` : item.cached_tokens.toLocaleString() }}
                    </span>
                    <span
                      v-if="item.attempts && item.attempts > 1"
                      class="rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-amber-700 font-semibold"
                    >
                      重试 {{ item.attempts }}x
                    </span>
                    <span v-if="item.api_key_label" class="truncate max-w-[120px] text-slate-400">
                      Key: {{ item.api_key_label }}
                    </span>
                  </div>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                  <span
                    class="inline-flex items-center gap-1 whitespace-nowrap rounded border px-1.5 py-0.5 text-[11px] font-semibold leading-none"
                    :class="activityStatusOf(item).cls"
                  >
                    <span>{{ activityStatusOf(item).label }}</span>
                    <span v-if="item.http_status" class="font-mono text-[10px] opacity-80">{{ item.http_status }}</span>
                  </span>
                  <ChevronDown
                    class="w-4 h-4 text-slate-400 transition-transform shrink-0"
                    :class="{ 'rotate-180': activityOpen === item.id }"
                  />
                </div>
              </div>

              <!-- 核心时间与响应耗时三列条 -->
              <div class="grid grid-cols-3 gap-1.5 rounded-lg bg-white/90 border border-slate-200/70 px-2.5 py-1.5 font-mono text-[11px]">
                <div class="min-w-0">
                  <div class="text-[10px] text-slate-400">收到时间</div>
                  <div class="text-slate-700 font-medium tabular-nums truncate">
                    {{ item.received_time || item.time }}
                  </div>
                </div>
                <div class="min-w-0 text-center">
                  <div class="text-[10px] text-slate-400">首包响应</div>
                  <div class="text-sky-700 font-medium tabular-nums truncate">
                    {{ item.ttft_ms !== null && item.ttft_ms !== undefined ? fmtMs(item.ttft_ms) : (item.status === 'active' ? '等待中' : '-') }}
                  </div>
                </div>
                <div class="min-w-0 text-right">
                  <div class="text-[10px] text-slate-400">{{ item.status === 'active' ? '已耗时' : '总耗时' }}</div>
                  <div
                    class="font-medium tabular-nums truncate"
                    :class="item.status === 'active' ? 'text-sky-600' : 'text-slate-700'"
                  >
                    {{ fmtMs(displayDurationMs(item)) }}
                  </div>
                </div>
              </div>

              <!-- 底部摘要：Token 与账号 -->
              <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-[11px] text-slate-500 font-mono">
                <span class="whitespace-nowrap tabular-nums">
                  ↑{{ item.prompt_tokens ? item.prompt_tokens.toLocaleString() : '-' }}
                  / ↓{{ item.completion_tokens ? item.completion_tokens.toLocaleString() : '-' }}
                  <template v-if="item.cached_tokens && item.cached_tokens > 0">
                    · <span class="text-teal-600 font-medium">缓 {{ item.cached_tokens.toLocaleString() }}</span>
                  </template>
                  <template v-if="item.tokens_per_sec"> · {{ item.tokens_per_sec }} tok/s</template>
                </span>
                <span class="truncate max-w-full" :title="item.account_email || item.account_id || '-'">
                  {{ item.account_email || item.account_id || '-' }}
                </span>
              </div>
            </button>

            <div
              v-if="activityOpen === item.id"
              class="border-t border-slate-200 bg-white p-3"
            >
              <ActivityDetailPanel :item="item" @copy="copyActivity" />
            </div>
          </div>
        </div>

        <!-- 宽屏桌面可展开明细表格（>= lg） -->
        <div class="hidden lg:block overflow-x-auto rounded-xl border border-slate-200">
          <table class="w-full min-w-[880px] text-left text-xs">
            <thead class="bg-slate-50 text-slate-500 border-b border-slate-100">
              <tr>
                <th class="px-3 py-2 font-medium whitespace-nowrap">收到时间</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">模型 / 通道</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">思考</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">结果</th>
                <th class="px-3 py-2 font-medium text-right whitespace-nowrap">首包响应</th>
                <th class="px-3 py-2 font-medium text-right whitespace-nowrap">总耗时 / 速率</th>
                <th class="px-3 py-2 font-medium text-right whitespace-nowrap">Token (上/下)</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">账号 / Key</th>
                <th class="px-2 py-2 w-8" />
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100 font-mono text-[11px]">
              <template v-for="item in filteredActivity" :key="item.id">
                <tr
                  class="hover:bg-slate-50/80 cursor-pointer transition-colors"
                  :class="{ 'bg-brand-50/30': activityOpen === item.id }"
                  @click="toggleActivityOpen(item.id)"
                >
                  <td class="px-3 py-2 whitespace-nowrap align-top">
                    <div class="text-slate-700 font-medium tabular-nums" :title="item.received_full_time || item.time">
                      {{ item.received_time || item.time }}
                    </div>
                    <div v-if="item.finished_time" class="text-[10px] text-slate-400 tabular-nums">
                      完 {{ item.finished_time }}
                    </div>
                    <div v-else-if="item.status === 'active'" class="text-[10px] text-sky-500">
                      进行中…
                    </div>
                  </td>
                  <td class="px-3 py-2 max-w-[230px] align-top">
                    <div class="text-slate-800 font-semibold truncate" :title="item.model || '-'">
                      {{ (item.model || '-').replace(/^models\//, '') }}
                    </div>
                    <div class="text-[10px] text-slate-400 truncate">
                      {{ item.protocol }} · {{ item.mode }}
                      <template v-if="item.message_count !== null && item.message_count !== undefined">
                        · {{ item.message_count }}轮
                      </template>
                    </div>
                  </td>
                  <td class="px-3 py-2 whitespace-nowrap align-top">
                    <span class="inline-flex items-center whitespace-nowrap rounded border px-1.5 py-0.5 font-semibold" :class="thinkingBadgeOf(item).cls">
                      {{ thinkingBadgeOf(item).label }}
                    </span>
                  </td>
                  <td class="px-3 py-2 whitespace-nowrap align-top">
                    <div class="flex items-center gap-1">
                      <span class="inline-flex items-center gap-1 whitespace-nowrap rounded border px-1.5 py-0.5 font-semibold" :class="activityStatusOf(item).cls">
                        <span>{{ activityStatusOf(item).label }}</span>
                        <span v-if="item.http_status" class="text-[10px] opacity-80">{{ item.http_status }}</span>
                      </span>
                      <span
                        v-if="item.cache_replay_hit"
                        class="rounded bg-indigo-50 border border-indigo-200 px-1 py-0.5 text-[10px] font-semibold text-indigo-700"
                        title="断连缓存回放命中（0 次上游请求，未重复扣额度）"
                      >
                        回放
                      </span>
                      <span
                        v-if="item.attempts && item.attempts > 1"
                        class="rounded bg-amber-50 border border-amber-200 px-1 py-0.5 text-[10px] text-amber-700"
                        :title="`共尝试 ${item.attempts} 次`"
                      >
                        {{ item.attempts }}x
                      </span>
                    </div>
                  </td>
                  <td class="px-3 py-2 text-right whitespace-nowrap tabular-nums align-top">
                    <div class="text-sky-700 font-medium">
                      {{ item.ttft_ms !== null && item.ttft_ms !== undefined ? fmtMs(item.ttft_ms) : (item.status === 'active' ? '等待中' : '-') }}
                    </div>
                    <div
                      v-if="item.prepare_ms !== null && item.prepare_ms !== undefined"
                      class="text-[10px] text-slate-400"
                      :title="
                        item.sign_ms !== null && item.sign_ms !== undefined
                          ? `准备/签名总计 ${fmtMs(item.prepare_ms)}（${item.sign_pool_state === 'cold' ? '冷启动' : item.sign_pool_state === 'hot' ? '热签' : item.sign_pool_state === 'cached' ? '缓存签名' : '签名'} ${fmtMs(item.sign_ms)}）`
                          : `准备/签名 ${fmtMs(item.prepare_ms)}`
                      "
                    >
                      准 {{ fmtMs(item.prepare_ms) }}<template v-if="item.sign_pool_state === 'cold'"> · 冷</template>
                    </div>
                  </td>
                  <td class="px-3 py-2 text-right whitespace-nowrap tabular-nums align-top">
                    <div :class="item.status === 'active' ? 'text-sky-600 font-semibold' : 'text-slate-700 font-medium'">
                      {{ fmtMs(displayDurationMs(item)) }}
                    </div>
                    <div v-if="item.tokens_per_sec" class="text-[10px] text-emerald-600" :title="speedTooltipOf(item)">
                      {{ item.tokens_per_sec }} tok/s
                    </div>
                  </td>
                  <td class="px-3 py-2 text-right whitespace-nowrap tabular-nums align-top">
                    <div class="text-slate-600">
                      ↑{{ item.prompt_tokens ? item.prompt_tokens.toLocaleString() : '-' }}
                      <span class="text-slate-300">/</span>
                      ↓{{ item.completion_tokens ? item.completion_tokens.toLocaleString() : '-' }}
                    </div>
                    <div v-if="item.total_tokens || item.reasoning_tokens || item.cached_tokens" class="text-[10px] text-slate-400">
                      总 {{ item.total_tokens ? item.total_tokens.toLocaleString() : '-' }}
                      <template v-if="item.reasoning_tokens"> · 思 {{ item.reasoning_tokens.toLocaleString() }}</template>
                      <template v-if="item.cached_tokens && item.cached_tokens > 0">
                        · <span class="text-teal-600 font-semibold" :title="`缓存命中 ${item.cached_tokens.toLocaleString()} tokens`">缓 {{ item.cached_tokens.toLocaleString() }}<template v-if="item.cache_hit_percent">({{ item.cache_hit_percent }}%)</template></span>
                      </template>
                    </div>
                  </td>
                  <td class="px-3 py-2 max-w-[180px] align-top">
                    <div class="text-slate-600 truncate" :title="item.account_email || item.account_id || '-'">
                      {{ item.account_email || item.account_id || '-' }}
                    </div>
                    <div v-if="item.api_key_label" class="text-[10px] text-slate-400 truncate" :title="item.api_key_label">
                      Key: {{ item.api_key_label }}
                    </div>
                  </td>
                  <td class="px-2 py-2 align-top text-right">
                    <ChevronDown
                      class="w-4 h-4 text-slate-400 inline-block transition-transform"
                      :class="{ 'rotate-180': activityOpen === item.id }"
                    />
                  </td>
                </tr>
                <tr v-if="activityOpen === item.id" class="bg-slate-50/50">
                  <td colspan="9" class="p-3.5 font-sans">
                    <ActivityDetailPanel :item="item" @copy="copyActivity" />
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </template>
    </div>
  </div>
</template>
