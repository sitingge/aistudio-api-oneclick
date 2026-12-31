<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { poolApi } from '@/api/pool.ts'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePolling } from '@/composables/usePolling.ts'
import type {
  ExtensionSyncStatus,
  ModelCatalogConfig,
  ModelCategoryInfo,
  ModelQuotaCard,
  PoolOverview,
  QuotaResetUpdate,
} from '@/types/pool.ts'
import Button from '@/components/ui/Button.vue'
import Modal from '@/components/ui/Modal.vue'
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Copy,
  ExternalLink,
  Info,
  KeyRound,
  RefreshCw,
  Search,
  SlidersHorizontal,
  Sparkles,
  Users,
} from 'lucide-vue-next'

const router = useRouter()
const accountsStore = useAccountsStore()
const toast = useToastStore()

const overview = ref<PoolOverview | null>(null)
const extStatus = ref<ExtensionSyncStatus | null>(null)
const modelCards = ref<ModelQuotaCard[]>([])
const categories = ref<ModelCategoryInfo[]>([])
const modelCatalog = ref<ModelCatalogConfig>({
  disabled_categories: [],
  disabled_models: [],
  disabled_variants: {},
  enabled_thinking_variants: {},
  image_defaults: {},
  enabled_image_variants: {},
})
const loading = ref(false)
const chatOnly = ref(false)
const onlyAvailable = ref(false)
const selectedCategory = ref<string>('all')
const searchQuery = ref('')
const expandedControlModels = ref<Record<string, boolean>>({})
const savingCatalog = ref(false)
const imageDraftSelection = ref<Record<string, { ratio: string; size: string }>>({})

const VARIANT_CHANNELS = [
  { key: '流式', label: '流式' },
  { key: '假流式', label: '假流式（非流）' },
  { key: '抗截断', label: '抗截断' },
] as const

const ALL_THINKING_OPTIONS = [
  { key: 'minimal', label: 'minimal' },
  { key: 'low', label: 'low' },
  { key: 'medium', label: 'medium' },
  { key: 'high', label: 'high' },
  { key: 'xhigh', label: 'xhigh' },
] as const

const DEFAULT_FALLBACK_THINKING_OPTIONS = ALL_THINKING_OPTIONS.filter((opt) =>
  ['low', 'medium', 'high', 'xhigh'].includes(opt.key),
)

const backendNeedsRestartForThinking = computed(
  () =>
    modelCards.value.length > 0 &&
    modelCards.value.every((m) => m.thinking_levels === undefined),
)

function thinkingOptionsForCard(card: ModelQuotaCard) {
  if (Array.isArray(card.thinking_levels)) {
    const allowed = new Set(card.thinking_levels.map((x) => String(x).trim().toLowerCase()))
    return ALL_THINKING_OPTIONS.filter((opt) => allowed.has(opt.key))
  }
  if (card.is_image) return []
  return card.chat ? DEFAULT_FALLBACK_THINKING_OPTIONS : []
}

const detailModel = ref<ModelQuotaCard | null>(null)
const resetModalOpen = ref(false)
const resetForm = ref<QuotaResetUpdate>({ timezone: 'Asia/Shanghai', hour: 16, minute: 0 })
const savingReset = ref(false)

const TIMEZONE_OPTIONS = [
  { value: 'Asia/Shanghai', label: '北京时间 (Asia/Shanghai)' },
  { value: 'America/Los_Angeles', label: '美西时间 (America/Los_Angeles)' },
  { value: 'UTC', label: 'UTC' },
]

const poolStats = computed(() => {
  const p = overview.value?.pool
  return {
    total: p?.total ?? accountsStore.accountRows.length,
    available: p?.available ?? 0,
    cooling: p?.cooling ?? 0,
    expired: p?.session_expired ?? 0,
  }
})

const resetCountdown = computed(() => {
  const secs = overview.value?.quota_reset?.seconds_remaining ?? 0
  const h = Math.floor(secs / 3600)
  const m = Math.floor((secs % 3600) / 60)
  const s = secs % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
})

const filteredModels = computed(() => {
  const kw = searchQuery.value.trim().toLowerCase()
  return modelCards.value.filter((m) => {
    if (selectedCategory.value !== 'all' && m.category !== selectedCategory.value) {
      return false
    }
    if (onlyAvailable.value && (m.status === 'locked' || m.status === 'unavailable' || m.remaining_requests <= 0)) {
      return false
    }
    if (!kw) return true
    return m.id.toLowerCase().includes(kw) || m.displayName.toLowerCase().includes(kw)
  })
})

const selectedCategoryInfo = computed(() =>
  categories.value.find((c) => c.key === selectedCategory.value) || null,
)

const totalRemainingAll = computed(() =>
  modelCards.value.reduce((acc, m) => acc + (m.remaining_requests || 0), 0),
)

const availableModelsCount = computed(() =>
  modelCards.value.filter((m) => m.status === 'available' || m.status === 'low').length,
)

async function loadData() {
  loading.value = true
  try {
    const [ov, quotas, ext] = await Promise.all([
      poolApi.overview().catch(() => null),
      poolApi.modelQuotas(chatOnly.value).catch(() => null),
      poolApi.extensionStatus().catch(() => null),
    ])
    if (ov) overview.value = ov
    if (quotas) {
      modelCards.value = quotas.models || []
      categories.value = quotas.categories || []
      if (quotas.model_catalog) {
        modelCatalog.value = quotas.model_catalog
      }
    }
    if (ext) extStatus.value = ext
    await accountsStore.fetchAll().catch(() => {})
  } finally {
    loading.value = false
  }
}

async function saveCatalogUpdate(next: ModelCatalogConfig, message?: string) {
  savingCatalog.value = true
  try {
    const res = await poolApi.updateModelCatalog(next)
    modelCatalog.value = res.model_catalog
    await loadData()
    if (message) toast.success(message)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存拉取开关失败')
  } finally {
    savingCatalog.value = false
  }
}

function isCategoryEnabled(categoryKey?: string): boolean {
  if (!categoryKey) return true
  return !modelCatalog.value.disabled_categories.includes(categoryKey.toLowerCase())
}

function isModelPullEnabled(card: ModelQuotaCard): boolean {
  const lower = card.id.toLowerCase()
  return !modelCatalog.value.disabled_models.includes(lower)
}

function isVariantPullEnabled(card: ModelQuotaCard, variant: string): boolean {
  const lower = card.id.toLowerCase()
  const list = modelCatalog.value.disabled_variants[lower] || []
  return !list.includes(variant)
}

function isThinkingPullEnabled(card: ModelQuotaCard, variant: string, level: string): boolean {
  const lower = card.id.toLowerCase()
  const perVar = modelCatalog.value.enabled_thinking_variants[lower] || {}
  const list = perVar[variant] || []
  if (level === 'xhigh') {
    return list.includes('xhigh') || list.includes('extra-high')
  }
  return list.includes(level)
}

function countEnabledThinkingForModel(card: ModelQuotaCard): number {
  const supported = new Set(thinkingOptionsForCard(card).map((o) => o.key))
  if (supported.size === 0) return 0
  const lower = card.id.toLowerCase()
  const perVar = modelCatalog.value.enabled_thinking_variants[lower] || {}
  return Object.values(perVar).reduce((acc, arr) => {
    if (!Array.isArray(arr)) return acc
    const validCount = arr.filter((lv) => {
      const norm = String(lv).trim().toLowerCase()
      return supported.has((norm === 'extra-high' ? 'xhigh' : norm) as 'minimal' | 'low' | 'medium' | 'high' | 'xhigh')
    }).length
    return acc + validCount
  }, 0)
}

function channelsForCard(card: ModelQuotaCard) {
  if (card.supports_anti_truncation === false || card.is_image) {
    return VARIANT_CHANNELS.filter((c) => c.key !== '抗截断')
  }
  return VARIANT_CHANNELS
}

function getImageDefaultOf(card: ModelQuotaCard): { aspect_ratio: string; image_size: string } {
  const lower = card.id.toLowerCase()
  const saved = modelCatalog.value.image_defaults?.[lower]
  const fromCard = card.catalog?.image_default
  return {
    aspect_ratio: saved?.aspect_ratio || fromCard?.aspect_ratio || 'auto',
    image_size: saved?.image_size || fromCard?.image_size || 'auto',
  }
}

function formatImageSizeLabel(res: string): string {
  if (!res || res === 'auto') return '自动'
  if (res === '512') return '512px'
  return res
}

function buildImageVariantSpec(ratio: string, size: string): string | null {
  const cleanRatio = (ratio || 'auto').trim().toLowerCase()
  const cleanSize = (size || 'auto').trim().toLowerCase()
  const hasSize = cleanSize && cleanSize !== 'auto'
  const hasRatio = cleanRatio && cleanRatio !== 'auto'
  if (hasSize) return `${cleanRatio || 'auto'}-${cleanSize}`
  if (hasRatio) return cleanRatio
  return null
}

function getImagePresets(card: ModelQuotaCard): string[] {
  const ratios = card.image_capabilities?.aspect_ratios || ['auto', '1:1', '16:9', '9:16']
  const resolutions = card.image_capabilities?.resolutions || []
  const candidates: Array<[string, string]> = resolutions.length
    ? [
        ['auto', resolutions.includes('1K') ? '1K' : resolutions[0]],
        ['1:1', resolutions.includes('1K') ? '1K' : resolutions[0]],
        ['16:9', resolutions.includes('1K') ? '1K' : resolutions[0]],
        ['9:16', resolutions.includes('1K') ? '1K' : resolutions[0]],
        ...(resolutions.includes('2K') ? [['1:1', '2K'] as [string, string]] : []),
        ...(resolutions.includes('4K') ? [['1:1', '4K'] as [string, string]] : []),
        ...(resolutions.includes('512') ? [['1:1', '512'] as [string, string]] : []),
      ]
    : [
        ['1:1', 'auto'],
        ['16:9', 'auto'],
        ['9:16', 'auto'],
        ['3:4', 'auto'],
        ['4:3', 'auto'],
      ]
  const out: string[] = []
  for (const [r, s] of candidates) {
    if (!ratios.includes(r)) continue
    const spec = buildImageVariantSpec(r, s)
    if (spec && !out.includes(spec)) out.push(spec)
  }
  return out
}

function getEnabledImageSpecs(card: ModelQuotaCard, channel: string): string[] {
  const lower = card.id.toLowerCase()
  const root = modelCatalog.value.enabled_image_variants || {}
  const perVar = root[lower] || card.catalog?.image_variants_enabled || {}
  const list = perVar[channel]
  return Array.isArray(list) ? list : []
}

function isImageVariantPullEnabled(card: ModelQuotaCard, channel: string, spec: string): boolean {
  return getEnabledImageSpecs(card, channel).includes(spec)
}

function countEnabledImageVariants(card: ModelQuotaCard): number {
  const lower = card.id.toLowerCase()
  const perVar = (modelCatalog.value.enabled_image_variants || {})[lower] || {}
  return Object.values(perVar).reduce((acc, arr) => acc + (Array.isArray(arr) ? arr.length : 0), 0)
}

function getDraftForChannel(card: ModelQuotaCard, channel: string): { ratio: string; size: string } {
  const key = `${card.id}::${channel}`
  if (!imageDraftSelection.value[key]) {
    const resolutions = card.image_capabilities?.resolutions || []
    imageDraftSelection.value[key] = {
      ratio: '1:1',
      size: resolutions.includes('1K') ? '1K' : (resolutions[0] || 'auto'),
    }
  }
  return imageDraftSelection.value[key]
}

async function setImageDefault(card: ModelQuotaCard, ratio: string, size: string) {
  const key = card.id.toLowerCase()
  const nextDefaults: Record<string, { aspect_ratio?: string; image_size?: string }> = {
    ...(modelCatalog.value.image_defaults || {}),
  }
  const entry: { aspect_ratio?: string; image_size?: string } = {}
  if (ratio && ratio !== 'auto') entry.aspect_ratio = ratio
  if (size && size !== 'auto') entry.image_size = size
  if (Object.keys(entry).length > 0) nextDefaults[key] = entry
  else delete nextDefaults[key]

  await saveCatalogUpdate(
    { ...modelCatalog.value, image_defaults: nextDefaults },
    `${card.id} 默认生图参数已设为：画幅 ${ratio === 'auto' ? '自动' : ratio} · 画质 ${formatImageSizeLabel(size)}`,
  )
}

async function toggleImageVariantPull(card: ModelQuotaCard, channel: string, spec: string) {
  const key = card.id.toLowerCase()
  const nextRoot: Record<string, Record<string, string[]>> = {
    ...(modelCatalog.value.enabled_image_variants || {}),
  }
  const perVar: Record<string, string[]> = { ...(nextRoot[key] || {}) }
  const current = new Set(perVar[channel] || [])
  const enabling = !current.has(spec)
  if (enabling) {
    if (!isCategoryEnabled(card.category)) {
      toast.warning(
        `顶部「${card.category_label || card.category || '该分类'}」总开关已关闭，请先开启分类总开关再开启 ${card.id}-${channel}-${spec}`,
      )
      return
    }
    if (!isModelPullEnabled(card)) {
      toast.warning(`「${card.id}」模型拉取开关已关闭，请先开启该模型再开启 ${card.id}-${channel}-${spec}`)
      return
    }
    if (!isVariantPullEnabled(card, channel)) {
      toast.warning(`「${card.id}-${channel}」渠道开关已关闭，请先开启该渠道再开启 ${card.id}-${channel}-${spec}`)
      return
    }
  }
  if (enabling) current.add(spec)
  else current.delete(spec)
  if (current.size > 0) perVar[channel] = Array.from(current)
  else delete perVar[channel]
  if (Object.keys(perVar).length > 0) nextRoot[key] = perVar
  else delete nextRoot[key]

  await saveCatalogUpdate(
    { ...modelCatalog.value, enabled_image_variants: nextRoot },
    `${card.id}-${channel}-${spec}：已${enabling ? '开启' : '关闭'}客户端拉取（手写仍可调用）`,
  )
}

async function addDraftImageVariant(card: ModelQuotaCard, channel: string) {
  const draft = getDraftForChannel(card, channel)
  const spec = buildImageVariantSpec(draft.ratio, draft.size)
  if (!spec) {
    toast.error('请至少选择一个非自动的画幅或画质')
    return
  }
  if (isImageVariantPullEnabled(card, channel, spec)) {
    toast.success(`${card.id}-${channel}-${spec} 已在拉取列表中`)
    return
  }
  await toggleImageVariantPull(card, channel, spec)
}

async function toggleCategoryPull(cat: ModelCategoryInfo) {
  const key = cat.key.toLowerCase()
  const set = new Set(modelCatalog.value.disabled_categories)
  const enabling = set.has(key)
  if (enabling) set.delete(key)
  else set.add(key)
  await saveCatalogUpdate(
    { ...modelCatalog.value, disabled_categories: Array.from(set) },
    `${cat.label}：已${enabling ? '开启' : '关闭'}客户端拉取（直接写模型名仍可调用）`,
  )
}

async function toggleModelPull(card: ModelQuotaCard) {
  if (!isCategoryEnabled(card.category)) {
    toast.warning(
      `顶部「${card.category_label || card.category || '该分类'}」分类总开关已关闭，请先开启分类总开关再控制 ${card.id} 的客户端拉取`,
    )
    return
  }
  const key = card.id.toLowerCase()
  const set = new Set(modelCatalog.value.disabled_models)
  const enabling = set.has(key)
  if (enabling) set.delete(key)
  else set.add(key)
  await saveCatalogUpdate(
    { ...modelCatalog.value, disabled_models: Array.from(set) },
    `${card.id}：已${enabling ? '开启' : '关闭'}客户端拉取（手写模型名仍可调用）`,
  )
}

async function toggleVariantPull(card: ModelQuotaCard, variant: string) {
  const key = card.id.toLowerCase()
  const nextMap: Record<string, string[]> = { ...modelCatalog.value.disabled_variants }
  const current = new Set(nextMap[key] || [])
  const enabling = current.has(variant)
  if (enabling) {
    if (!isCategoryEnabled(card.category)) {
      toast.warning(
        `顶部「${card.category_label || card.category || '该分类'}」分类总开关已关闭，请先开启分类总开关再开启 ${card.id}-${variant}`,
      )
      return
    }
    if (!isModelPullEnabled(card)) {
      toast.warning(`「${card.id}」模型拉取开关已关闭，请先开启该模型再开启 ${card.id}-${variant}`)
      return
    }
  }
  if (enabling) current.delete(variant)
  else current.add(variant)
  if (current.size > 0) nextMap[key] = Array.from(current)
  else delete nextMap[key]
  await saveCatalogUpdate(
    { ...modelCatalog.value, disabled_variants: nextMap },
    `${card.id}-${variant}：已${enabling ? '开启' : '关闭'}客户端拉取`,
  )
}

async function toggleThinkingPull(card: ModelQuotaCard, variant: string, level: string) {
  const allowedLevels = new Set<string>(thinkingOptionsForCard(card).map((o) => o.key))
  const key = card.id.toLowerCase()
  const nextRoot: Record<string, Record<string, string[]>> = {
    ...modelCatalog.value.enabled_thinking_variants,
  }
  const perVar: Record<string, string[]> = { ...(nextRoot[key] || {}) }
  const current = new Set(perVar[variant] || [])
  const hasLevel =
    level === 'xhigh'
      ? current.has('xhigh') || current.has('extra-high')
      : current.has(level)
  const enabling = !hasLevel
  if (enabling && !allowedLevels.has(level)) {
    toast.warning(`「${card.id}」上游不支持 ${level} 思考档位`)
    return
  }
  if (enabling) {
    if (!isCategoryEnabled(card.category)) {
      toast.warning(
        `顶部「${card.category_label || card.category || '该分类'}」分类总开关已关闭，请先开启分类总开关再开启 ${card.id}-${variant}-${level}`,
      )
      return
    }
    if (!isModelPullEnabled(card)) {
      toast.warning(`「${card.id}」模型拉取开关已关闭，请先开启该模型再开启 ${card.id}-${variant}-${level}`)
      return
    }
    if (!isVariantPullEnabled(card, variant)) {
      toast.warning(`「${card.id}-${variant}」渠道开关已关闭，请先开启该渠道再开启 ${card.id}-${variant}-${level}`)
      return
    }
  }
  if (enabling) {
    if (level === 'xhigh') current.delete('extra-high')
    current.add(level)
  } else {
    current.delete(level)
    if (level === 'xhigh') current.delete('extra-high')
  }
  if (current.size > 0) perVar[variant] = Array.from(current)
  else delete perVar[variant]
  if (Object.keys(perVar).length > 0) nextRoot[key] = perVar
  else delete nextRoot[key]
  await saveCatalogUpdate(
    { ...modelCatalog.value, enabled_thinking_variants: nextRoot },
    `${card.id}-${variant}-${level}：已${enabling ? '加入' : '移出'}客户端拉取列表（手写仍可调用）`,
  )
}

function toggleCardExpand(modelId: string) {
  expandedControlModels.value = {
    ...expandedControlModels.value,
    [modelId]: !expandedControlModels.value[modelId],
  }
}

async function toggleChatOnly(next: boolean) {
  chatOnly.value = next
  await loadData()
}

function progressBarClass(card: ModelQuotaCard) {
  if (card.status === 'locked' || card.status === 'unavailable') return 'bg-slate-300 dark:bg-slate-700'
  if (card.status === 'cooling' || card.remain_pct <= 0) return 'bg-rose-500'
  if (card.remain_pct <= 20) return 'bg-amber-400'
  if (card.remain_pct <= 50) return 'bg-sky-500'
  return 'bg-gradient-to-r from-brand-500 to-sky-500'
}

function statusPill(card: ModelQuotaCard) {
  if (card.status === 'locked') {
    const tiers = card.required_tiers?.length ? card.required_tiers.join('/') : '付费'
    return { label: `需 ${tiers}`, cls: 'bg-slate-100 text-slate-600 border-slate-200' }
  }
  if (card.status === 'unavailable') {
    return { label: '无可用号', cls: 'bg-slate-100 text-slate-500 border-slate-200' }
  }
  if (card.status === 'cooling') {
    return { label: '冷却/耗尽', cls: 'bg-rose-50 text-rose-700 border-rose-200' }
  }
  if (card.status === 'low') {
    return { label: '余量偏低', cls: 'bg-amber-50 text-amber-700 border-amber-200' }
  }
  return { label: '可用', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' }
}

async function copyText(text: string, hint = '已复制') {
  try {
    await navigator.clipboard.writeText(text)
    toast.success(`${hint}: ${text}`)
  } catch {
    toast.error('复制失败，请手动选择')
  }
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
    toast.success(`额度重置时刻已更新为 ${res.local_time}`)
    resetModalOpen.value = false
    await loadData()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存失败')
  } finally {
    savingReset.value = false
  }
}

async function markVerified(accountId: string) {
  try {
    await poolApi.markAccountVerified(accountId)
    toast.success('已恢复该账号')
    await loadData()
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

const apiOrigin = computed(() =>
  typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8080',
)

onMounted(loadData)
usePolling(loadData, 15000)
</script>

<template>
  <div class="space-y-5">
    <!-- 顶部简洁状态条 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white p-4 sm:p-5 shadow-2xs">
      <div class="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
        <div>
          <div class="flex flex-wrap items-center gap-2.5">
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-slate-900">
              可用模型额度总览
            </h2>
            <span class="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-700">
              {{ availableModelsCount }} 个模型可用
            </span>
            <span
              v-if="extStatus"
              class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium cursor-pointer"
              :class="extStatus.connected
                ? 'border-brand-200 bg-brand-50 text-brand-700'
                : 'border-amber-200 bg-amber-50 text-amber-700'"
              @click="router.push('/cookies')"
            >
              <KeyRound class="w-3 h-3" />
              {{ extStatus.connected ? '扩展已连接' : '扩展未连接' }}
            </span>
          </div>
          <p class="mt-1 text-xs text-slate-500">
            按当前号池全部启用账号汇总今日剩余请求次数；上方进度条展示剩余占比，下方显示剩余 / 总额度次数。
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <div class="flex items-center gap-2 rounded-xl border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs">
            <Clock class="w-3.5 h-3.5 text-brand-600 shrink-0" />
            <span class="text-slate-500">重置倒计时</span>
            <span class="font-mono font-bold text-slate-900">{{ resetCountdown }}</span>
            <button
              type="button"
              class="text-[11px] font-medium text-brand-600 hover:text-brand-700 cursor-pointer ml-1"
              @click="openResetModal"
            >
              设置
            </button>
          </div>
          <Button variant="outline" size="md" :loading="loading" @click="loadData">
            <RefreshCw class="w-4 h-4" />
            <span>刷新额度</span>
          </Button>
        </div>
      </div>

      <!-- 4 个精简指标条 -->
      <div class="mt-4 grid grid-cols-2 sm:grid-cols-4 gap-2.5">
        <button
          type="button"
          class="text-left rounded-xl border border-slate-200/80 bg-slate-50/70 hover:bg-slate-100/70 px-3.5 py-2.5 transition-colors cursor-pointer"
          @click="router.push('/accounts')"
        >
          <div class="flex items-center gap-1.5 text-[11px] text-slate-500">
            <Users class="w-3.5 h-3.5 text-brand-600" />
            <span>号池可用账号</span>
          </div>
          <div class="mt-1 text-lg font-bold font-mono text-slate-900">
            {{ poolStats.available }} <span class="text-xs font-normal text-slate-400">/ {{ poolStats.total }}</span>
          </div>
        </button>

        <div class="rounded-xl border border-emerald-200/70 bg-emerald-50/50 px-3.5 py-2.5">
          <div class="flex items-center gap-1.5 text-[11px] text-emerald-700">
            <Sparkles class="w-3.5 h-3.5" />
            <span>可调度模型总余次</span>
          </div>
          <div class="mt-1 text-lg font-bold font-mono text-emerald-700">
            {{ totalRemainingAll.toLocaleString() }}
          </div>
        </div>

        <div class="rounded-xl border border-amber-200/70 bg-amber-50/50 px-3.5 py-2.5">
          <div class="flex items-center gap-1.5 text-[11px] text-amber-700">
            <Activity class="w-3.5 h-3.5" />
            <span>429 冷却中账号</span>
          </div>
          <div class="mt-1 text-lg font-bold font-mono text-amber-700">
            {{ poolStats.cooling }}
          </div>
        </div>

        <button
          type="button"
          class="text-left rounded-xl border border-rose-200/70 bg-rose-50/50 hover:bg-rose-50 px-3.5 py-2.5 transition-colors cursor-pointer"
          @click="router.push('/cookies')"
        >
          <div class="flex items-center gap-1.5 text-[11px] text-rose-700">
            <KeyRound class="w-3.5 h-3.5" />
            <span>会话失效账号</span>
          </div>
          <div class="mt-1 text-lg font-bold font-mono text-rose-700">
            {{ poolStats.expired }}
          </div>
        </button>
      </div>
    </div>

    <!-- 账号需要验证提示 -->
    <div
      v-if="overview?.verification && overview.verification.count > 0"
      class="rounded-2xl border border-amber-300 bg-amber-50/90 p-4 shadow-2xs"
    >
      <div class="flex items-start gap-2.5">
        <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
        <div class="min-w-0 flex-1 space-y-2">
          <div class="text-sm font-semibold text-amber-900">
            {{ overview.verification.count }} 个账号需要完成 Google 身份验证
          </div>
          <div class="space-y-1.5">
            <div
              v-for="acc in overview.verification.accounts"
              :key="acc.id"
              class="flex flex-wrap items-center gap-2 rounded-xl border border-amber-200 bg-white/90 px-3 py-2 text-xs"
            >
              <span class="font-medium text-slate-800">{{ acc.email || acc.name }}</span>
              <span class="text-slate-400 font-mono">u/{{ acc.auth_user }}</span>
              <span class="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">{{ acc.tier }}</span>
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

    <!-- 后端尚未重启导致新旧前后端不匹配提醒 -->
    <div
      v-if="backendNeedsRestartForThinking"
      class="rounded-2xl border border-amber-300 bg-amber-50 dark:border-amber-500/40 dark:bg-amber-950/40 px-4 py-3 text-xs text-amber-900 dark:text-amber-100"
    >
      <div class="flex items-start gap-2.5">
        <AlertTriangle class="w-4 h-4 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
        <div class="leading-relaxed">
          <b>检测到后台服务尚未重启：</b>网页前端已是新版，但当前运行中的 Python 后端进程仍是旧版本，尚未下发每个模型的精确思考档位（<code>minimal / low / medium / high / xhigh</code>）。请<b>重启一次服务</b>后刷新本页，各模型就会自动显示上游真实支持的思考档位。
        </div>
      </div>
    </div>

    <!-- 提示用户可开关客户端模型拉取 -->
    <div class="rounded-2xl border border-indigo-200 bg-indigo-50 dark:border-indigo-500/40 dark:bg-slate-800/95 px-4 py-3 text-xs text-slate-800 dark:text-slate-100">
      <div class="flex items-start gap-2.5">
        <Info class="w-4 h-4 text-indigo-600 dark:text-indigo-400 shrink-0 mt-0.5" />
        <div class="space-y-1 leading-relaxed">
          <div>
            <b class="text-slate-900 dark:text-white">客户端拉取开关说明：</b>
            你可以按<b>分类</b>、<b>单个模型</b>、或点开卡片底部的<b>流式 / 假流式（非流）/ 抗截断</b>独立控制客户端自动拉取是否显示；系统会直接按上游 <code>ListModels</code> 返回的能力，仅为每个模型展示它真实支持的思考强度档位（如 <b>minimal / low / medium / high / xhigh</b>，默认关闭，不额外发探活请求）。
          </div>
          <div class="text-slate-600 dark:text-slate-300">
            关闭后<b>只是客户端拉取模型列表里看不到</b>，在客户端手写模型名或变体名（如 <code class="rounded border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-1.5 py-0.5 font-mono text-[11px] text-slate-900 dark:text-indigo-300">gemini-3.8-flash-流式-low</code>、<code class="rounded border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-1.5 py-0.5 font-mono text-[11px] text-slate-900 dark:text-indigo-300">gemini-3.8-flash-非流式-high</code>）<b>依旧可以正常调用</b>。
          </div>
        </div>
      </div>
    </div>

    <!-- 分类导航与分类整组拉取开关 -->
    <div v-if="categories.length" class="rounded-2xl border border-slate-200/80 dark:border-slate-700/80 bg-white p-3 shadow-2xs space-y-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="text-xs font-semibold text-slate-800 dark:text-slate-100 flex items-center gap-1.5">
          <SlidersHorizontal class="w-3.5 h-3.5 text-brand-600 dark:text-indigo-400" />
          <span>模型分类与整类拉取开关</span>
        </div>
        <div v-if="selectedCategoryInfo" class="flex items-center gap-2 text-xs">
          <span class="text-slate-500 dark:text-slate-300 hidden sm:inline">{{ selectedCategoryInfo.description }}</span>
          <button
            type="button"
            role="switch"
            :aria-checked="selectedCategoryInfo.enabled"
            :disabled="savingCatalog"
            class="inline-flex items-center gap-2 rounded-lg border px-2.5 py-1 text-[11px] font-semibold transition-colors cursor-pointer"
            :class="selectedCategoryInfo.enabled
              ? 'border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-500/40 dark:bg-emerald-950/60 dark:text-emerald-300'
              : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300'"
            @click="toggleCategoryPull(selectedCategoryInfo)"
          >
            <span
              class="inline-flex items-center w-7 h-4 rounded-full p-0.5 transition-colors shrink-0"
              :class="selectedCategoryInfo.enabled ? 'bg-emerald-500' : 'bg-slate-300 dark:bg-slate-600'"
            >
              <span
                class="block w-3 h-3 rounded-full bg-white shadow-xs transition-transform"
                :class="selectedCategoryInfo.enabled ? 'translate-x-3' : 'translate-x-0'"
              />
            </span>
            <span>{{ selectedCategoryInfo.enabled ? '该分类允许拉取' : '该分类已关闭拉取' }}</span>
          </button>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class="rounded-xl border px-3 py-1.5 text-xs transition-colors cursor-pointer"
          :class="selectedCategory === 'all'
            ? 'border-brand-500 bg-brand-600 text-white font-semibold'
            : 'border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-700'"
          @click="selectedCategory = 'all'"
        >
          全部分类 ({{ modelCards.length }})
        </button>
        <div
          v-for="cat in categories"
          :key="cat.key"
          class="inline-flex items-center rounded-xl border overflow-hidden transition-colors"
          :class="selectedCategory === cat.key
            ? 'border-brand-500 bg-brand-50 dark:border-indigo-400 dark:bg-indigo-950/60'
            : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800/80'"
        >
          <button
            type="button"
            class="px-2.5 py-1.5 text-xs cursor-pointer transition-colors"
            :class="[
              selectedCategory === cat.key
                ? 'text-brand-800 dark:text-indigo-200 font-semibold'
                : 'text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-700/60',
              !cat.enabled ? 'line-through opacity-60' : '',
            ]"
            @click="selectedCategory = cat.key"
          >
            {{ cat.label }} ({{ cat.model_count }})
          </button>
          <button
            type="button"
            role="switch"
            :aria-checked="cat.enabled"
            :disabled="savingCatalog"
            class="px-2 py-1.5 border-l border-slate-200/80 dark:border-slate-700 inline-flex items-center cursor-pointer transition-colors hover:bg-slate-100 dark:hover:bg-slate-700/70"
            :title="cat.enabled ? `点击关闭「${cat.label}」客户端拉取` : `点击开启「${cat.label}」客户端拉取`"
            @click.stop="toggleCategoryPull(cat)"
          >
            <span
              class="inline-flex items-center w-6 h-3.5 rounded-full p-0.5 transition-colors"
              :class="cat.enabled ? 'bg-emerald-500' : 'bg-slate-300 dark:bg-slate-600'"
            >
              <span
                class="block w-2.5 h-2.5 rounded-full bg-white shadow-xs transition-transform"
                :class="cat.enabled ? 'translate-x-2.5' : 'translate-x-0'"
              />
            </span>
          </button>
        </div>
      </div>
    </div>

    <!-- 筛选工具栏 -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-2">
        <div class="relative">
          <Search class="w-3.5 h-3.5 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            v-model="searchQuery"
            type="text"
            placeholder="搜索模型（如 3.8 / flash / pro / argon）"
            class="w-64 rounded-xl border border-slate-200 bg-white pl-8 pr-3 py-1.5 text-xs font-mono outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
          >
        </div>

        <div class="inline-flex rounded-xl bg-white border border-slate-200 p-0.5 text-xs">
          <button
            type="button"
            class="px-3 py-1 rounded-lg transition-colors cursor-pointer"
            :class="!chatOnly ? 'bg-brand-600 text-white font-semibold' : 'text-slate-600 hover:text-slate-900'"
            @click="toggleChatOnly(false)"
          >
            全部模型
          </button>
          <button
            type="button"
            class="px-3 py-1 rounded-lg transition-colors cursor-pointer"
            :class="chatOnly ? 'bg-brand-600 text-white font-semibold' : 'text-slate-600 hover:text-slate-900'"
            @click="toggleChatOnly(true)"
          >
            对话模型
          </button>
        </div>

        <label class="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-1.5 text-xs text-slate-600 cursor-pointer">
          <input v-model="onlyAvailable" type="checkbox" class="h-3.5 w-3.5 accent-brand-600">
          <span>只看当前有余量</span>
        </label>
      </div>

      <div class="text-xs text-slate-500">
        共 <b class="font-mono text-slate-800">{{ filteredModels.length }}</b> 个模型
      </div>
    </div>

    <!-- 空状态引导 -->
    <div
      v-if="poolStats.total === 0"
      class="rounded-2xl border border-dashed border-slate-300 bg-white p-10 text-center space-y-3"
    >
      <div class="text-sm font-semibold text-slate-800">号池里还没有账号</div>
      <p class="text-xs text-slate-500">前往「账号与号池」点击「一键导入所有 Cookie」，即可立刻显示每个可用模型的剩余额度。</p>
      <Button variant="primary" size="md" @click="router.push('/accounts')">
        前往导入账号
      </Button>
    </div>

    <!-- 所有可用模型额度卡片网格（上面进度条，下面显示次数） -->
    <div
      v-else-if="filteredModels.length"
      class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4"
    >
      <div
        v-for="card in filteredModels"
        :key="card.id"
        class="group rounded-2xl border border-slate-200/90 hover:border-brand-200 bg-white p-4 shadow-2xs hover:shadow-md transition-all flex flex-col justify-between gap-3"
        :class="(!isCategoryEnabled(card.category) || !isModelPullEnabled(card)) ? 'opacity-80 bg-slate-50 dark:bg-slate-900/60' : ''"
      >
        <!-- 模型名 + 拉取开关 + 状态徽标 -->
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0">
            <button
              type="button"
              class="text-left font-mono text-sm font-bold text-slate-900 hover:text-brand-600 truncate block max-w-full cursor-pointer"
              :title="`点击复制模型名: ${card.id}`"
              @click="copyText(card.id, '已复制模型名')"
            >
              {{ card.id }}
            </button>
            <div class="text-[11px] text-slate-400 truncate mt-0.5 flex items-center gap-1.5">
              <span class="truncate">{{ card.displayName }}</span>
              <span v-if="card.category_label" class="shrink-0 rounded bg-slate-100 dark:bg-slate-800 px-1 py-0.5 text-[10px] text-slate-500 dark:text-slate-300">
                {{ card.category_label }}
              </span>
            </div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              role="switch"
              :aria-checked="isModelPullEnabled(card) && isCategoryEnabled(card.category)"
              :disabled="savingCatalog"
              class="inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-semibold transition-colors cursor-pointer"
              :class="isModelPullEnabled(card) && isCategoryEnabled(card.category)
                ? 'border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-500/40 dark:bg-emerald-950/60 dark:text-emerald-300'
                : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-300'"
              :title="!isCategoryEnabled(card.category) ? '顶部分类总开关已关闭，请先开启分类总开关（仍可手写调用）' : (isModelPullEnabled(card) ? '点击关闭客户端拉取（仍可手写调用）' : '点击开启客户端拉取')"
              @click="toggleModelPull(card)"
            >
              <span
                class="inline-flex items-center w-5 h-3 rounded-full p-0.5 transition-colors shrink-0"
                :class="isModelPullEnabled(card) && isCategoryEnabled(card.category) ? 'bg-emerald-500' : 'bg-slate-300 dark:bg-slate-600'"
              >
                <span
                  class="block w-2 h-2 rounded-full bg-white shadow-xs transition-transform"
                  :class="isModelPullEnabled(card) && isCategoryEnabled(card.category) ? 'translate-x-2' : 'translate-x-0'"
                />
              </span>
              <span>{{ !isCategoryEnabled(card.category) ? '类已关' : (isModelPullEnabled(card) ? '拉取开' : '拉取关') }}</span>
            </button>
            <span
              class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
              :class="statusPill(card).cls"
            >
              {{ statusPill(card).label }}
            </span>
          </div>
        </div>

        <!-- 核心：上面是进度条，下面是次数 -->
        <div class="space-y-2">
          <div class="flex items-center gap-2">
            <div class="h-2.5 flex-1 rounded-full bg-slate-100 overflow-hidden">
              <div
                class="h-full rounded-full transition-all duration-500"
                :class="progressBarClass(card)"
                :style="{ width: `${card.status === 'locked' || card.status === 'unavailable' ? 0 : Math.max(card.remaining_requests > 0 ? 3 : 0, Math.round(card.remain_pct))}%` }"
              />
            </div>
            <span class="font-mono text-[11px] font-semibold text-slate-600 w-10 text-right">
              {{ card.status === 'locked' ? '-' : `${Math.round(card.remain_pct)}%` }}
            </span>
          </div>

          <div class="flex items-baseline justify-between gap-2 text-xs">
            <div class="font-mono">
              <span class="text-slate-500">剩余 </span>
              <span
                class="text-base font-bold"
                :class="card.remaining_requests > 0 ? 'text-slate-900' : 'text-rose-600'"
              >{{ card.remaining_requests }}</span>
              <span class="text-slate-400"> / {{ card.total_quota }} 次</span>
            </div>
            <div class="text-[11px] text-slate-400 font-mono shrink-0">
              已用 {{ card.used_requests }} · {{ card.available_accounts }}/{{ card.eligible_accounts }} 号
            </div>
          </div>
        </div>

        <!-- 底部变体快捷复制 & 展开控制（流式/假流式/抗截断 + 按模型真实支持的思考档位） -->
        <div class="pt-2 border-t border-slate-100 space-y-2">
          <div class="flex items-center justify-between gap-1.5">
            <div class="flex flex-wrap items-center gap-1">
              <button
                v-for="v in card.variants"
                :key="v"
                type="button"
                class="rounded-md border px-1.5 py-0.5 text-[10px] font-mono transition-colors cursor-pointer"
                :class="isVariantPullEnabled(card, v.replace(card.id + '-', '')) && isModelPullEnabled(card) && isCategoryEnabled(card.category)
                  ? 'bg-slate-50 hover:bg-brand-50 hover:text-brand-700 border-slate-200/70 text-slate-600'
                  : 'bg-slate-100 border-slate-200 text-slate-400 line-through'"
                :title="`复制 ${v}`"
                @click="copyText(v, '已复制模型变体')"
              >
                {{ v.replace(card.id + '-', '') }}
              </button>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <button
                type="button"
                class="inline-flex items-center gap-0.5 text-[11px] font-medium text-slate-600 hover:text-brand-700 cursor-pointer"
                @click="toggleCardExpand(card.id)"
              >
                <span>{{ card.is_image ? (thinkingOptionsForCard(card).length > 0 ? '画幅/思考' : '画幅/画质') : (thinkingOptionsForCard(card).length > 0 ? '思考/开关' : '通道开关') }}</span>
                <span
                  v-if="card.is_image && (getImageDefaultOf(card).aspect_ratio !== 'auto' || getImageDefaultOf(card).image_size !== 'auto' || countEnabledImageVariants(card) > 0)"
                  class="rounded-full bg-brand-100 text-brand-700 px-1.5 text-[9px] font-mono"
                >
                  {{ getImageDefaultOf(card).aspect_ratio === 'auto' ? 'auto' : getImageDefaultOf(card).aspect_ratio }}{{ getImageDefaultOf(card).image_size !== 'auto' ? '·' + formatImageSizeLabel(getImageDefaultOf(card).image_size) : '' }}{{ countEnabledImageVariants(card) > 0 ? ` +${countEnabledImageVariants(card)}` : '' }}
                </span>
                <span
                  v-if="countEnabledThinkingForModel(card) > 0"
                  class="rounded-full bg-brand-100 text-brand-700 px-1 text-[9px] font-mono"
                >
                  +{{ countEnabledThinkingForModel(card) }}
                </span>
                <ChevronUp v-if="expandedControlModels[card.id]" class="w-3 h-3" />
                <ChevronDown v-else class="w-3 h-3" />
              </button>
              <button
                v-if="card.accounts.length"
                type="button"
                class="text-[11px] font-medium text-brand-600 hover:text-brand-700 cursor-pointer"
                @click="detailModel = card"
              >
                明细
              </button>
            </div>
          </div>

          <!-- 展开面板：图片模型（默认画幅/画质 + 拉取变体开关）或对话模型（流式/假流式/抗截断 + 思考强度开关） -->
          <div
            v-if="expandedControlModels[card.id]"
            class="rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-900/90 p-2.5 space-y-2 text-[11px]"
          >
            <!-- 图片模型默认画幅 & 画质设置 -->
            <div
              v-if="card.is_image && card.image_capabilities"
              class="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-2.5 space-y-2"
            >
              <div class="font-semibold text-slate-800 dark:text-slate-100">
                直接调用 <code class="font-mono text-[10px] text-brand-600 dark:text-indigo-300">{{ card.id }}-流式 / -假流式</code> 的默认画幅与画质
              </div>

              <div class="space-y-1">
                <div class="text-[10px] text-slate-500 dark:text-slate-400">宽高比（Aspect ratio）</div>
                <div class="flex flex-wrap gap-1">
                  <button
                    v-for="ratio in card.image_capabilities.aspect_ratios"
                    :key="ratio"
                    type="button"
                    :disabled="savingCatalog"
                    class="rounded-md border px-1.5 py-0.5 font-mono text-[10px] transition-colors cursor-pointer"
                    :class="getImageDefaultOf(card).aspect_ratio === ratio
                      ? 'border-brand-500 bg-brand-600 text-white font-semibold'
                      : 'border-slate-200 dark:border-slate-600 bg-slate-50 dark:bg-slate-900 text-slate-700 dark:text-slate-200 hover:border-brand-300'"
                    @click="setImageDefault(card, ratio, getImageDefaultOf(card).image_size)"
                  >
                    {{ ratio === 'auto' ? 'auto (自动)' : ratio }}
                  </button>
                </div>
              </div>

              <div class="space-y-1 pt-1 border-t border-slate-100 dark:border-slate-700/80">
                <div class="text-[10px] text-slate-500 dark:text-slate-400">画质 / 分辨率（Resolution）</div>
                <div v-if="card.image_capabilities.resolutions.length" class="flex flex-wrap gap-1">
                  <button
                    v-for="res in ['auto', ...card.image_capabilities.resolutions]"
                    :key="res"
                    type="button"
                    :disabled="savingCatalog"
                    class="rounded-md border px-2 py-0.5 font-mono text-[10px] transition-colors cursor-pointer"
                    :class="getImageDefaultOf(card).image_size === res
                      ? 'border-brand-500 bg-brand-600 text-white font-semibold'
                      : 'border-slate-200 dark:border-slate-600 bg-slate-50 dark:bg-slate-900 text-slate-700 dark:text-slate-200 hover:border-brand-300'"
                    @click="setImageDefault(card, getImageDefaultOf(card).aspect_ratio, res)"
                  >
                    {{ res === 'auto' ? '默认' : formatImageSizeLabel(res) }}
                  </button>
                </div>
                <div v-else class="text-[10px] text-slate-400">
                  当前模型画质固定（仅支持宽高比设置）。
                </div>
              </div>
            </div>

            <div class="text-[10px] text-slate-600 dark:text-slate-300">
              滑动开关控制是否在客户端「拉取模型」显示（关闭后手写变体名仍可直连调用）：
            </div>
            <div
              v-for="ch in channelsForCard(card)"
              :key="ch.key"
              class="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-2 space-y-2"
            >
              <div class="flex items-center justify-between gap-2">
                <button
                  type="button"
                  class="font-mono font-semibold text-slate-800 dark:text-slate-100 hover:text-brand-600 dark:hover:text-indigo-300 truncate text-left cursor-pointer"
                  :title="`复制 ${card.id}-${ch.key}`"
                  @click="copyText(`${card.id}-${ch.key}`, '已复制模型变体')"
                >
                  {{ ch.label }}
                </button>
                <button
                  type="button"
                  role="switch"
                  :aria-checked="isVariantPullEnabled(card, ch.key)"
                  :disabled="savingCatalog"
                  class="inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-semibold transition-colors cursor-pointer shrink-0"
                  :class="isVariantPullEnabled(card, ch.key)
                    ? 'border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-500/40 dark:bg-emerald-950/60 dark:text-emerald-300'
                    : 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-600 dark:bg-slate-700/70 dark:text-slate-300'"
                  @click="toggleVariantPull(card, ch.key)"
                >
                  <span
                    class="inline-flex items-center w-6 h-3.5 rounded-full p-0.5 transition-colors"
                    :class="isVariantPullEnabled(card, ch.key) ? 'bg-emerald-500' : 'bg-slate-300 dark:bg-slate-600'"
                  >
                    <span
                      class="block w-2.5 h-2.5 rounded-full bg-white shadow-xs transition-transform"
                      :class="isVariantPullEnabled(card, ch.key) ? 'translate-x-2.5' : 'translate-x-0'"
                    />
                  </span>
                  <span>{{ isVariantPullEnabled(card, ch.key) ? '开' : '关' }}</span>
                </button>
              </div>

              <!-- 图片模型：按画幅/画质添加及开关客户端拉取变体 -->
              <div
                v-if="card.is_image && card.image_capabilities"
                class="space-y-2 pt-1 border-t border-slate-100 dark:border-slate-700/80"
              >
                <div class="flex flex-wrap items-center gap-1">
                  <button
                    v-for="spec in getImagePresets(card)"
                    :key="spec"
                    type="button"
                    :disabled="savingCatalog"
                    class="rounded border px-1.5 py-0.5 font-mono text-[10px] transition-colors cursor-pointer"
                    :class="isImageVariantPullEnabled(card, ch.key, spec)
                      ? 'border-emerald-400 bg-emerald-50 text-emerald-800 font-semibold dark:border-emerald-500/50 dark:bg-emerald-950/50 dark:text-emerald-200'
                      : 'border-slate-200 bg-slate-50 text-slate-600 hover:border-brand-300 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300'"
                    :title="`${isImageVariantPullEnabled(card, ch.key, spec) ? '关闭' : '开启'} ${card.id}-${ch.key}-${spec} 拉取`"
                    @click="toggleImageVariantPull(card, ch.key, spec)"
                  >
                    {{ isImageVariantPullEnabled(card, ch.key, spec) ? '✓ ' : '+ ' }}{{ spec }}
                  </button>
                </div>

                <div class="flex flex-wrap items-center gap-1.5">
                  <select
                    v-model="getDraftForChannel(card, ch.key).ratio"
                    class="rounded border border-slate-200 dark:border-slate-600 bg-slate-50 dark:bg-slate-900 px-1.5 py-0.5 font-mono text-[10px] text-slate-700 dark:text-slate-200 outline-none"
                  >
                    <option v-for="r in card.image_capabilities.aspect_ratios" :key="r" :value="r">
                      {{ r === 'auto' ? 'auto (自动)' : r }}
                    </option>
                  </select>
                  <select
                    v-if="card.image_capabilities.resolutions.length"
                    v-model="getDraftForChannel(card, ch.key).size"
                    class="rounded border border-slate-200 dark:border-slate-600 bg-slate-50 dark:bg-slate-900 px-1.5 py-0.5 font-mono text-[10px] text-slate-700 dark:text-slate-200 outline-none"
                  >
                    <option value="auto">默认画质</option>
                    <option v-for="s in card.image_capabilities.resolutions" :key="s" :value="s">
                      {{ formatImageSizeLabel(s) }}
                    </option>
                  </select>
                  <button
                    type="button"
                    :disabled="savingCatalog"
                    class="rounded border border-brand-300 bg-brand-50 text-brand-700 hover:bg-brand-100 dark:border-indigo-500/40 dark:bg-indigo-950/60 dark:text-indigo-200 px-2 py-0.5 text-[10px] font-semibold cursor-pointer"
                    @click="addDraftImageVariant(card, ch.key)"
                  >
                    添加到拉取
                  </button>
                </div>

                <div v-if="getEnabledImageSpecs(card, ch.key).length" class="flex flex-wrap gap-1.5">
                  <div
                    v-for="spec in getEnabledImageSpecs(card, ch.key)"
                    :key="spec"
                    class="inline-flex items-center gap-1 rounded-md border border-emerald-300 bg-emerald-50/70 text-emerald-900 dark:border-emerald-500/40 dark:bg-emerald-950/45 dark:text-emerald-200 px-1.5 py-0.5"
                  >
                    <button
                      type="button"
                      class="font-mono text-[10px] font-semibold cursor-pointer hover:underline"
                      :title="`点击关闭 ${card.id}-${ch.key}-${spec} 拉取`"
                      @click="toggleImageVariantPull(card, ch.key, spec)"
                    >
                      {{ spec }} ×
                    </button>
                    <button
                      type="button"
                      class="text-slate-500 hover:text-slate-800 dark:text-slate-300 dark:hover:text-white cursor-pointer"
                      :title="`复制 ${card.id}-${ch.key}-${spec}`"
                      @click.stop="copyText(`${card.id}-${ch.key}-${spec}`, '已复制图片模型变体')"
                    >
                      <Copy class="w-2.5 h-2.5" />
                    </button>
                  </div>
                </div>
              </div>

              <!-- 所有支持思考档位的模型（含对话、生图、Gemma 4、Live/Robotics）：仅渲染上游实际支持的思考强度拉取开关 -->
              <div
                v-if="thinkingOptionsForCard(card).length > 0"
                class="space-y-1.5 pt-1.5 border-t border-slate-100 dark:border-slate-700/80"
              >
                <div
                  v-if="card.is_image"
                  class="text-[10px] font-medium text-slate-500 dark:text-slate-400"
                >
                  思考强度变体（仅展示该绘图模型上游实际支持的档位）
                </div>
                <div class="grid grid-cols-2 gap-1.5">
                <div
                  v-for="lvl in thinkingOptionsForCard(card)"
                  :key="lvl.key"
                  class="flex items-center justify-between gap-1 rounded-md border px-2 py-1 transition-colors"
                  :class="isThinkingPullEnabled(card, ch.key, lvl.key)
                    ? 'border-emerald-300 bg-emerald-50/70 text-emerald-900 dark:border-emerald-500/40 dark:bg-emerald-950/45 dark:text-emerald-200'
                    : 'border-slate-200 bg-slate-50 text-slate-600 dark:border-slate-700 dark:bg-slate-900/70 dark:text-slate-300'"
                >
                  <button
                    type="button"
                    role="switch"
                    :aria-checked="isThinkingPullEnabled(card, ch.key, lvl.key)"
                    :disabled="savingCatalog"
                    class="flex items-center gap-1.5 min-w-0 flex-1 text-left cursor-pointer"
                    :title="`开关 ${card.id}-${ch.key}-${lvl.key} 客户端拉取`"
                    @click="toggleThinkingPull(card, ch.key, lvl.key)"
                  >
                    <span
                      class="inline-flex items-center w-6 h-3.5 rounded-full p-0.5 transition-colors shrink-0"
                      :class="isThinkingPullEnabled(card, ch.key, lvl.key) ? 'bg-emerald-500' : 'bg-slate-300 dark:bg-slate-600'"
                    >
                      <span
                        class="block w-2.5 h-2.5 rounded-full bg-white shadow-xs transition-transform"
                        :class="isThinkingPullEnabled(card, ch.key, lvl.key) ? 'translate-x-2.5' : 'translate-x-0'"
                      />
                    </span>
                    <span class="font-mono text-[10px] truncate" :class="isThinkingPullEnabled(card, ch.key, lvl.key) ? 'font-bold' : ''">
                      {{ lvl.label }}
                    </span>
                    <span
                      v-if="card.default_thinking_level === lvl.key"
                      class="rounded bg-slate-200/80 dark:bg-slate-700 px-1 text-[9px] text-slate-500 dark:text-slate-300 shrink-0"
                    >
                      默认
                    </span>
                  </button>
                  <button
                    type="button"
                    class="p-0.5 rounded text-slate-400 hover:text-slate-700 dark:text-slate-400 dark:hover:text-white cursor-pointer shrink-0"
                    :title="`复制 ${card.id}-${ch.key}-${lvl.key}`"
                    @click.stop="copyText(`${card.id}-${ch.key}-${lvl.key}`, '已复制强制思考变体')"
                  >
                    <Copy class="w-2.5 h-2.5" />
                  </button>
                </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div
      v-else
      class="rounded-2xl border border-dashed border-slate-200 bg-white p-8 text-center text-xs text-slate-400"
    >
      没有匹配「{{ searchQuery }}」的模型，试试清空筛选条件或切换到「全部模型」。
    </div>

    <!-- 底部精简接入地址条 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white px-4 py-3 shadow-2xs flex flex-wrap items-center justify-between gap-3 text-xs">
      <div class="flex flex-wrap items-center gap-4">
        <div class="flex items-center gap-1.5">
          <span class="font-semibold text-slate-700">OpenAI Base URL:</span>
          <code class="rounded bg-slate-100 px-2 py-0.5 font-mono text-slate-800">{{ apiOrigin }}/v1</code>
          <button
            type="button"
            class="text-slate-400 hover:text-brand-600 cursor-pointer"
            title="复制 OpenAI 地址"
            @click="copyText(`${apiOrigin}/v1`, '已复制 OpenAI 地址')"
          >
            <Copy class="w-3.5 h-3.5" />
          </button>
        </div>
        <div class="flex items-center gap-1.5">
          <span class="font-semibold text-slate-700">Gemini Base URL:</span>
          <code class="rounded bg-slate-100 px-2 py-0.5 font-mono text-slate-800">{{ apiOrigin }}</code>
          <button
            type="button"
            class="text-slate-400 hover:text-brand-600 cursor-pointer"
            title="复制 Gemini 地址"
            @click="copyText(apiOrigin, '已复制 Gemini 地址')"
          >
            <Copy class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
      <button
        type="button"
        class="text-[11px] font-medium text-brand-600 hover:text-brand-700 cursor-pointer"
        @click="router.push('/settings')"
      >
        管理 API Key 与网关设置 →
      </button>
    </div>

    <!-- 单模型分账号明细弹窗 -->
    <Modal
      :model-value="Boolean(detailModel)"
      max-width="lg"
      :title="detailModel ? `${detailModel.id} · 各账号剩余额度` : ''"
      @update:model-value="!$event && (detailModel = null)"
    >
      <div v-if="detailModel" class="space-y-2 max-h-[60vh] overflow-y-auto">
        <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs">
          <div class="min-w-0">
            <div class="font-mono font-bold text-slate-900">{{ detailModel.id }}</div>
            <div v-if="detailModel.displayName && detailModel.displayName !== detailModel.id" class="text-[11px] text-slate-400">
              {{ detailModel.displayName }}
            </div>
          </div>
          <span
            v-if="detailModel.required_tiers?.length"
            class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] font-medium text-slate-600"
          >
            需 {{ detailModel.required_tiers.join('/') }}
          </span>
        </div>
        <div
          v-for="acc in detailModel.accounts"
          :key="acc.id"
          class="flex items-center justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50/60 px-3 py-2 text-xs"
        >
          <div class="min-w-0">
            <div class="font-medium text-slate-800 truncate">{{ acc.email }}</div>
            <div class="text-[11px] text-slate-400 font-mono">u/{{ acc.auth_user }} · {{ acc.tier }}</div>
          </div>
          <div class="flex items-center gap-3 shrink-0">
            <div class="w-28 h-2 rounded-full bg-slate-200 overflow-hidden">
              <div
                class="h-full rounded-full"
                :class="acc.cooldown > 0 ? 'bg-rose-500' : 'bg-emerald-500'"
                :style="{ width: `${Math.round((acc.remaining / Math.max(1, acc.quota)) * 100)}%` }"
              />
            </div>
            <span class="font-mono font-semibold text-slate-800 w-24 text-right">
              {{ acc.remaining }} / {{ acc.quota }}
            </span>
          </div>
        </div>
      </div>
    </Modal>

    <!-- 额度重置时间弹窗 -->
    <Modal
      :model-value="resetModalOpen"
      max-width="sm"
      title="设置每日额度刷新时刻"
      @update:model-value="resetModalOpen = $event"
    >
      <div class="space-y-3 text-xs">
        <div>
          <label class="block font-medium text-slate-700 mb-1">时区</label>
          <select
            v-model="resetForm.timezone"
            class="w-full rounded-xl border border-slate-200 bg-white px-3 py-2 outline-none focus:border-brand-500"
          >
            <option v-for="tz in TIMEZONE_OPTIONS" :key="tz.value" :value="tz.value">
              {{ tz.label }}
            </option>
          </select>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="block font-medium text-slate-700 mb-1">小时 (0-23)</label>
            <input
              v-model.number="resetForm.hour"
              type="number"
              min="0"
              max="23"
              class="w-full rounded-xl border border-slate-200 px-3 py-2 font-mono outline-none focus:border-brand-500"
            >
          </div>
          <div>
            <label class="block font-medium text-slate-700 mb-1">分钟 (0-59)</label>
            <input
              v-model.number="resetForm.minute"
              type="number"
              min="0"
              max="59"
              class="w-full rounded-xl border border-slate-200 px-3 py-2 font-mono outline-none focus:border-brand-500"
            >
          </div>
        </div>
        <div class="flex justify-end gap-2 pt-2">
          <Button variant="outline" size="sm" @click="resetModalOpen = false">取消</Button>
          <Button variant="primary" size="sm" :loading="savingReset" @click="saveResetConfig">保存</Button>
        </div>
      </div>
    </Modal>
  </div>
</template>
