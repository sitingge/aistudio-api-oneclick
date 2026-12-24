<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import {
  Sliders,
  Plus,
  Trash2,
  RotateCcw,
  Search,
  Check,
  ShieldCheck,
  Gauge,
  Clock,
  Bookmark,
} from 'lucide-vue-next'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { systemApi } from '@/api/system.ts'
import { poolApi } from '@/api/pool.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { ApiKeyExpireUnit, ApiKeyItem, ApiKeyModelLimit } from '@/types'

const props = defineProps<{
  modelValue: boolean
  item: ApiKeyItem | null
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  saved: []
  saveAsTemplate: [draft: {
    name: string
    key_name_prefix: string
    enabled: boolean
    allowed_models: string[]
    rpm_limit: number
    daily_limit: number
    total_limit: number
    model_limits: Record<string, ApiKeyModelLimit>
    default_expire_value: number
    default_expire_unit: ApiKeyExpireUnit
  }]
}>()

const toast = useToastStore()
const saving = ref(false)
const resetting = ref(false)
const loadingModels = ref(false)

// 可选基础模型列表（不带 -流式/-假流式/-抗截断 等变体后缀）
const availableModels = ref<string[]>([])
const modelSearch = ref('')
const customModelInput = ref('')
const selectedLimitModel = ref('')

// 表单状态
const nameInput = ref('')
const enabledInput = ref(true)
const rpmLimitInput = ref(0)
const dailyLimitInput = ref(0)
const totalLimitInput = ref(0)
const allowedModels = ref<string[]>([])
const modelLimits = ref<Record<string, ApiKeyModelLimit>>({})

// 过期时间设置：keep(保持现有) | never(永不过期) | duration(按时长重设) | datetime(指定截止时间)
const expireMode = ref<'never' | 'duration' | 'datetime'>('never')
const expireDurationVal = ref(7)
const expireDurationUnit = ref<Exclude<ApiKeyExpireUnit, 'none'>>('days')
const expireDateTimeLocal = ref('')

function toDateTimeLocalString(iso?: string | null): string {
  if (!iso) return ''
  const dt = new Date(iso)
  if (Number.isNaN(dt.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`
}

function cleanInt(v: unknown): number {
  const n = Math.trunc(Number(v))
  return Number.isFinite(n) && n > 0 ? n : 0
}

function hydrateFromItem(it: ApiKeyItem | null) {
  if (!it) return
  nameInput.value = it.name || 'API Key'
  enabledInput.value = it.enabled !== false
  rpmLimitInput.value = cleanInt(it.rpm_limit)
  dailyLimitInput.value = cleanInt(it.daily_limit)
  totalLimitInput.value = cleanInt(it.total_limit)
  allowedModels.value = [...(it.allowed_models ?? [])]
  const ml: Record<string, ApiKeyModelLimit> = {}
  for (const [mid, cfg] of Object.entries(it.model_limits ?? {})) {
    ml[mid] = {
      rpm_limit: cleanInt(cfg?.rpm_limit),
      daily_limit: cleanInt(cfg?.daily_limit),
      total_limit: cleanInt(cfg?.total_limit),
    }
  }
  modelLimits.value = ml
  if (it.expires_at) {
    expireMode.value = 'datetime'
    expireDateTimeLocal.value = toDateTimeLocalString(it.expires_at)
  } else {
    expireMode.value = 'never'
    expireDateTimeLocal.value = toDateTimeLocalString(
      new Date(Date.now() + 7 * 86400 * 1000).toISOString(),
    )
  }
  expireDurationVal.value = 7
  expireDurationUnit.value = 'days'
  modelSearch.value = ''
  customModelInput.value = ''
  selectedLimitModel.value = ''
}

async function fetchBaseModels() {
  if (availableModels.value.length > 0) return
  loadingModels.value = true
  try {
    const res = await poolApi.experimentalRouting(false)
    const ids = (res.available_models ?? [])
      .map((m) => String(m.id || '').trim().replace(/^models\//, ''))
      .filter(Boolean)
    availableModels.value = Array.from(new Set(ids))
  } catch {
    try {
      const live = await poolApi.liveModels(false)
      const ids = (live.models ?? [])
        .map((m) => String(m.id || '').trim().replace(/^models\//, ''))
        .filter(Boolean)
      availableModels.value = Array.from(new Set(ids))
    } catch {
      // 允许手动输入模型名
    }
  } finally {
    loadingModels.value = false
  }
}

const hydratedKey = ref<string | null>(null)

watch(
  () => [props.modelValue, props.item] as const,
  ([open, it]) => {
    if (!open) {
      hydratedKey.value = null
      return
    }
    // 仅在首次打开或切换编辑另一把 Key 时初始化表单；
    // 弹窗打开期间点击「清零计数」刷新 props.item 引用时，绝不冲掉用户未保存的表单修改！
    if (it && hydratedKey.value !== it.key) {
      hydratedKey.value = it.key
      hydrateFromItem(it)
      void fetchBaseModels()
    }
  },
)

const allCandidateModels = computed(() => {
  const set = new Set<string>([
    ...availableModels.value,
    ...allowedModels.value,
    ...Object.keys(modelLimits.value),
  ])
  return Array.from(set).sort()
})

const filteredCandidateModels = computed(() => {
  const kw = modelSearch.value.trim().toLowerCase()
  if (!kw) return allCandidateModels.value
  return allCandidateModels.value.filter((m) => m.toLowerCase().includes(kw))
})

const unconfiguredLimitModels = computed(() =>
  allCandidateModels.value.filter((m) => !(m in modelLimits.value)),
)

function toggleAllowedModel(modelId: string) {
  const idx = allowedModels.value.indexOf(modelId)
  if (idx >= 0) {
    allowedModels.value.splice(idx, 1)
  } else {
    allowedModels.value.push(modelId)
  }
}

function addCustomAllowedModel() {
  const raw = customModelInput.value.trim().replace(/^models\//, '')
  if (!raw) return
  if (!allowedModels.value.includes(raw)) {
    allowedModels.value.push(raw)
  }
  if (!availableModels.value.includes(raw)) {
    availableModels.value.push(raw)
  }
  customModelInput.value = ''
}

function clearAllowedModels() {
  allowedModels.value = []
}

function addModelLimitRow(modelId?: string) {
  const target = (modelId || selectedLimitModel.value || '').trim().replace(/^models\//, '')
  if (!target) return
  if (!(target in modelLimits.value)) {
    modelLimits.value[target] = {
      rpm_limit: 0,
      daily_limit: 0,
      total_limit: 0,
    }
  }
  selectedLimitModel.value = ''
}

function removeModelLimitRow(modelId: string) {
  delete modelLimits.value[modelId]
}

function modelUsageText(modelId: string): string {
  const u = props.item?.usage?.models?.[modelId]
  if (!u) return '今日 0 / 累计 0'
  return `今日 ${u.today} / 累计 ${u.total}（近1分 ${u.rpm_current}）`
}

async function handleResetUsage(modelId?: string) {
  if (!props.item) return
  const label = modelId ? `模型 ${modelId}` : '该 API Key 全部'
  if (!confirm(`确定要清零 ${label} 的已用次数与频率计数吗？`)) return
  resetting.value = true
  try {
    await systemApi.resetApiKeyUsage(props.item.key, modelId)
    toast.success(`已清零 ${label} 计数`)
    emit('saved')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '重置失败')
  } finally {
    resetting.value = false
  }
}

function buildCleanedModelLimits(): Record<string, ApiKeyModelLimit> {
  const cleanedLimits: Record<string, ApiKeyModelLimit> = {}
  for (const [mid, cfg] of Object.entries(modelLimits.value)) {
    const rpm = cleanInt(cfg.rpm_limit)
    const daily = cleanInt(cfg.daily_limit)
    const total = cleanInt(cfg.total_limit)
    if (rpm > 0 || daily > 0 || total > 0) {
      cleanedLimits[mid] = { rpm_limit: rpm, daily_limit: daily, total_limit: total }
    }
  }
  return cleanedLimits
}

function handleSaveAsTemplate() {
  const cleanedLimits = buildCleanedModelLimits()
  emit('saveAsTemplate', {
    name: `${nameInput.value.trim() || 'API Key'} 模板`,
    key_name_prefix: nameInput.value.trim() || 'API Key',
    enabled: enabledInput.value,
    allowed_models: [...allowedModels.value],
    rpm_limit: cleanInt(rpmLimitInput.value),
    daily_limit: cleanInt(dailyLimitInput.value),
    total_limit: cleanInt(totalLimitInput.value),
    model_limits: cleanedLimits,
    default_expire_value: expireMode.value === 'duration' ? cleanInt(expireDurationVal.value) : 0,
    default_expire_unit: expireMode.value === 'duration' ? expireDurationUnit.value : 'none',
  })
  emit('update:modelValue', false)
}

async function handleSave() {
  if (!props.item) return
  saving.value = true
  try {
    const cleanedLimits = buildCleanedModelLimits()
    const payload: Record<string, unknown> = {
      name: nameInput.value.trim() || 'API Key',
      enabled: enabledInput.value,
      allowed_models: [...allowedModels.value],
      rpm_limit: cleanInt(rpmLimitInput.value),
      daily_limit: cleanInt(dailyLimitInput.value),
      total_limit: cleanInt(totalLimitInput.value),
      model_limits: cleanedLimits,
    }
    if (expireMode.value === 'never') {
      payload.clear_expires_at = true
    } else if (expireMode.value === 'duration') {
      const val = cleanInt(expireDurationVal.value)
      if (val <= 0) {
        toast.error('请填写大于 0 的有效时长')
        saving.value = false
        return
      }
      if (expireDurationUnit.value === 'minutes') payload.expires_in_minutes = val
      else if (expireDurationUnit.value === 'hours') payload.expires_in_hours = val
      else payload.expires_in_days = val
    } else if (expireMode.value === 'datetime') {
      if (!expireDateTimeLocal.value) {
        toast.error('请选择具体的过期截止时间')
        saving.value = false
        return
      }
      const dt = new Date(expireDateTimeLocal.value)
      if (Number.isNaN(dt.getTime()) || dt.getTime() <= Date.now()) {
        toast.error('过期时间必须晚于当前时间')
        saving.value = false
        return
      }
      payload.expires_at = dt.toISOString()
    }
    await systemApi.updateApiKey(props.item.key, payload)
    toast.success('API Key 权限、限额与有效期配置已保存并生效')
    emit('saved')
    emit('update:modelValue', false)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    :title="`编辑 API Key 权限与限额${item ? ' · ' + item.name : ''}`"
    max-width="3xl"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div v-if="item" class="space-y-5 text-xs">
      <!-- 基本信息与总开关 -->
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 items-end">
        <div class="sm:col-span-2 space-y-1">
          <label class="block font-semibold text-slate-700 dark:text-slate-200">备注名称</label>
          <input
            v-model="nameInput"
            type="text"
            placeholder="例如：朋友专用、酒馆主力"
            class="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-slate-900 dark:text-slate-100 outline-none focus:border-brand-500"
          >
        </div>

        <label class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 cursor-pointer">
          <span class="font-semibold text-slate-700 dark:text-slate-200">启用此 Key</span>
          <input v-model="enabledInput" type="checkbox" class="h-4 w-4 accent-brand-600">
        </label>
      </div>

      <!-- 过期时间设置（到期自动停用） -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/70 dark:bg-slate-800/50 p-4 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
            <Clock class="w-4 h-4 text-amber-600 dark:text-amber-400" />
            <span>过期时间设置（到期后自动停用并保留记录）</span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              type="button"
              :class="[
                'px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer',
                expireMode === 'never'
                  ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300',
              ]"
              @click="expireMode = 'never'"
            >
              永不过期
            </button>
            <button
              type="button"
              :class="[
                'px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer',
                expireMode === 'duration'
                  ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300',
              ]"
              @click="expireMode = 'duration'"
            >
              从现在起重设时长
            </button>
            <button
              type="button"
              :class="[
                'px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer',
                expireMode === 'datetime'
                  ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300',
              ]"
              @click="expireMode = 'datetime'"
            >
              指定截止时间
            </button>
          </div>
        </div>

        <div v-if="expireMode === 'duration'" class="flex flex-wrap items-center gap-2">
          <input
            v-model.number="expireDurationVal"
            type="number"
            min="1"
            class="w-24 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <select
            v-model="expireDurationUnit"
            class="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-slate-900 dark:text-slate-100"
          >
            <option value="minutes">分钟后过期</option>
            <option value="hours">小时后过期</option>
            <option value="days">天后过期</option>
          </select>
          <div class="flex flex-wrap gap-1">
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="expireDurationVal = 1; expireDurationUnit = 'hours'">1小时</button>
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="expireDurationVal = 1; expireDurationUnit = 'days'">1天</button>
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="expireDurationVal = 7; expireDurationUnit = 'days'">7天</button>
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="expireDurationVal = 30; expireDurationUnit = 'days'">30天</button>
          </div>
        </div>

        <div v-else-if="expireMode === 'datetime'" class="flex flex-wrap items-center gap-2">
          <input
            v-model="expireDateTimeLocal"
            type="datetime-local"
            class="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <span class="text-[11px] text-slate-400">到达该时间点后自动从 config.yaml 中删除</span>
        </div>
      </div>

      <!-- 全局限额区 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/70 dark:bg-slate-800/50 p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
            <Gauge class="w-4 h-4 text-brand-600 dark:text-brand-400" />
            <span>全局速率与次数上限（填 0 = 不限制）</span>
          </div>
          <div class="flex items-center gap-2 text-[11px] text-slate-500 dark:text-slate-400">
            <span>
              当前已用：今日 <strong class="text-slate-800 dark:text-slate-200">{{ item.usage?.today_requests ?? 0 }}</strong> 次 ·
              累计 <strong class="text-slate-800 dark:text-slate-200">{{ item.usage?.total_requests ?? 0 }}</strong> 次 ·
              近1分钟 <strong class="text-slate-800 dark:text-slate-200">{{ item.usage?.rpm_current ?? 0 }}</strong> 条
            </span>
            <button
              type="button"
              :disabled="resetting"
              class="inline-flex items-center gap-1 rounded-lg border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-800 px-2 py-0.5 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:text-rose-600 dark:hover:text-rose-400 cursor-pointer disabled:opacity-50"
              @click="handleResetUsage()"
            >
              <RotateCcw class="w-3 h-3" />
              <span>清零计数</span>
            </button>
          </div>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <label class="space-y-1">
            <span class="block text-slate-600 dark:text-slate-300 font-medium">每分钟最多出几条（RPM）</span>
            <input
              v-model.number="rpmLimitInput"
              type="number"
              min="0"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
            <span class="block text-[10px] text-slate-400">0 = 不限制；超过后返回 429</span>
          </label>

          <label class="space-y-1">
            <span class="block text-slate-600 dark:text-slate-300 font-medium">每日最多可用次数</span>
            <input
              v-model.number="dailyLimitInput"
              type="number"
              min="0"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
            <span class="block text-[10px] text-slate-400">0 = 不限制；跟随每日刷新时间清零</span>
          </label>

          <label class="space-y-1">
            <span class="block text-slate-600 dark:text-slate-300 font-medium">累计总可用次数</span>
            <input
              v-model.number="totalLimitInput"
              type="number"
              min="0"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
            <span class="block text-[10px] text-slate-400">0 = 不限制；重启服务后仍保留计数</span>
          </label>
        </div>
      </div>

      <!-- 允许使用的模型白名单 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-white dark:bg-slate-900/40 p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div class="font-semibold text-slate-800 dark:text-slate-100">
              允许使用的模型
              <span
                v-if="allowedModels.length === 0"
                class="ml-1.5 rounded-full bg-emerald-100 dark:bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 px-2 py-0.5 text-[10px] font-semibold"
              >
                当前：全部不限制
              </span>
              <span
                v-else
                class="ml-1.5 rounded-full bg-brand-100 dark:bg-brand-500/20 text-brand-700 dark:text-brand-300 px-2 py-0.5 text-[10px] font-semibold"
              >
                已选 {{ allowedModels.length }} 个模型
              </span>
            </div>
            <p class="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              不勾选任何模型表示允许全部模型；勾选后仅允许所选模型（自动涵盖对应的 -流式 / -假流式 / -抗截断 / 思考强度 / 图片画质变体，拉取模型列表也会同步过滤）。
            </p>
          </div>
          <button
            v-if="allowedModels.length > 0"
            type="button"
            class="text-[11px] font-medium text-brand-600 dark:text-brand-400 hover:underline cursor-pointer"
            @click="clearAllowedModels"
          >
            清空（恢复不限制）
          </button>
        </div>

        <div class="flex flex-wrap gap-2">
          <div class="relative flex-1 min-w-[180px]">
            <Search class="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-1/2 -translate-y-1/2" />
            <input
              v-model="modelSearch"
              type="text"
              placeholder="搜索模型名..."
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 pl-8 pr-3 py-1.5 text-slate-800 dark:text-slate-100 outline-none focus:border-brand-500"
            >
          </div>
          <div class="flex items-center gap-1.5">
            <input
              v-model="customModelInput"
              type="text"
              placeholder="手动添加模型名"
              class="w-40 rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-2.5 py-1.5 font-mono text-slate-800 dark:text-slate-100 outline-none focus:border-brand-500"
              @keyup.enter="addCustomAllowedModel"
            >
            <Button variant="outline" size="sm" @click="addCustomAllowedModel">
              <Plus class="w-3 h-3" />
              <span>加入</span>
            </Button>
          </div>
        </div>

        <div
          v-if="loadingModels && allCandidateModels.length === 0"
          class="text-[11px] text-slate-400 py-2"
        >
          正在加载可用模型列表...
        </div>
        <div
          v-else
          class="max-h-44 overflow-y-auto flex flex-wrap gap-1.5 p-2 rounded-lg border border-slate-100 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-900/50"
        >
          <button
            v-for="m in filteredCandidateModels"
            :key="m"
            type="button"
            :class="[
              'inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border text-[11px] font-mono transition-colors cursor-pointer',
              allowedModels.includes(m)
                ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-300 hover:border-brand-300',
            ]"
            @click="toggleAllowedModel(m)"
          >
            <Check v-if="allowedModels.includes(m)" class="w-3 h-3 text-brand-600 dark:text-brand-400 shrink-0" />
            <span>{{ m }}</span>
          </button>
          <div
            v-if="filteredCandidateModels.length === 0"
            class="text-[11px] text-slate-400 px-1 py-1"
          >
            无匹配模型，可在上方手动输入模型名添加
          </div>
        </div>
      </div>

      <!-- 单模型独立次数与速率限制 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-white dark:bg-slate-900/40 p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
              <Sliders class="w-3.5 h-3.5 text-brand-600 dark:text-brand-400" />
              <span>单模型独立限额（可选，未添加的模型默认不限制）</span>
            </div>
            <p class="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
              可单独给某个模型限制「每分钟几条 / 每天几次 / 总共几次」（某项填 0 表示该项不限）。
            </p>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <select
            v-model="selectedLimitModel"
            class="flex-1 min-w-[200px] rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-2.5 py-1.5 font-mono text-slate-800 dark:text-slate-100 outline-none focus:border-brand-500"
          >
            <option value="">选择要单独限额的模型...</option>
            <option v-for="m in unconfiguredLimitModels" :key="m" :value="m">
              {{ m }}
            </option>
          </select>
          <Button
            variant="outline"
            size="sm"
            :disabled="!selectedLimitModel"
            @click="addModelLimitRow()"
          >
            <Plus class="w-3.5 h-3.5" />
            <span>添加模型限额</span>
          </Button>
        </div>

        <div
          v-if="Object.keys(modelLimits).length === 0"
          class="rounded-lg border border-dashed border-slate-200 dark:border-slate-700 py-3 text-center text-[11px] text-slate-400"
        >
          暂未配置单模型独立限额（全部模型按全局规则放行）
        </div>

        <div v-else class="overflow-x-auto rounded-lg border border-slate-200 dark:border-slate-700/80">
          <table class="w-full text-left border-collapse text-[11px]">
            <thead>
              <tr class="bg-slate-50 dark:bg-slate-800/80 text-slate-500 dark:text-slate-400 border-b border-slate-200 dark:border-slate-700">
                <th class="py-2 px-3 whitespace-nowrap">模型名 / 已用统计</th>
                <th class="py-2 px-2 whitespace-nowrap">每分钟(RPM)</th>
                <th class="py-2 px-2 whitespace-nowrap">每日次数</th>
                <th class="py-2 px-2 whitespace-nowrap">总次数</th>
                <th class="py-2 px-2 text-right whitespace-nowrap">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100 dark:divide-slate-800">
              <tr v-for="(cfg, mid) in modelLimits" :key="mid">
                <td class="py-2 px-3">
                  <div class="font-mono font-semibold text-slate-800 dark:text-slate-100">{{ mid }}</div>
                  <div class="text-[10px] text-slate-400">{{ modelUsageText(String(mid)) }}</div>
                </td>
                <td class="py-2 px-2">
                  <input
                    v-model.number="cfg.rpm_limit"
                    type="number"
                    min="0"
                    class="w-20 rounded border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 font-mono text-right text-slate-900 dark:text-slate-100"
                  >
                </td>
                <td class="py-2 px-2">
                  <input
                    v-model.number="cfg.daily_limit"
                    type="number"
                    min="0"
                    class="w-20 rounded border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 font-mono text-right text-slate-900 dark:text-slate-100"
                  >
                </td>
                <td class="py-2 px-2">
                  <input
                    v-model.number="cfg.total_limit"
                    type="number"
                    min="0"
                    class="w-20 rounded border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 font-mono text-right text-slate-900 dark:text-slate-100"
                  >
                </td>
                <td class="py-2 px-2 text-right whitespace-nowrap">
                  <button
                    type="button"
                    class="p-1 text-slate-400 hover:text-brand-600 rounded cursor-pointer"
                    title="清零该模型计数"
                    @click="handleResetUsage(String(mid))"
                  >
                    <RotateCcw class="w-3.5 h-3.5" />
                  </button>
                  <button
                    type="button"
                    class="p-1 text-slate-400 hover:text-rose-600 rounded cursor-pointer"
                    title="移除该模型限额"
                    @click="removeModelLimitRow(String(mid))"
                  >
                    <Trash2 class="w-3.5 h-3.5" />
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="flex flex-wrap items-center justify-between gap-2 w-full">
        <Button variant="outline" size="sm" :disabled="saving" @click="handleSaveAsTemplate">
          <Bookmark class="w-3.5 h-3.5" />
          <span>另存为配置模板</span>
        </Button>
        <div class="flex items-center gap-2">
          <Button variant="ghost" size="sm" :disabled="saving" @click="emit('update:modelValue', false)">
            取消
          </Button>
          <Button variant="primary" size="sm" :loading="saving" @click="handleSave">
            <ShieldCheck class="w-3.5 h-3.5" />
            <span>保存权限与限额</span>
          </Button>
        </div>
      </div>
    </template>
  </Modal>
</template>
