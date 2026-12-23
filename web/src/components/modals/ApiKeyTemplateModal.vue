<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import {
  Sliders,
  Plus,
  Trash2,
  Search,
  Check,
  Gauge,
  Clock,
  Bookmark,
} from 'lucide-vue-next'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { systemApi } from '@/api/system.ts'
import { poolApi } from '@/api/pool.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { ApiKeyExpireUnit, ApiKeyModelLimit, ApiKeyTemplate } from '@/types'

const props = defineProps<{
  modelValue: boolean
  template: ApiKeyTemplate | null
  initialDraft?: {
    name?: string
    key_name_prefix?: string
    enabled?: boolean
    allowed_models?: string[]
    rpm_limit?: number
    daily_limit?: number
    total_limit?: number
    model_limits?: Record<string, ApiKeyModelLimit>
    default_expire_value?: number
    default_expire_unit?: ApiKeyExpireUnit
  } | null
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  saved: [tpl: ApiKeyTemplate]
}>()

const toast = useToastStore()
const saving = ref(false)
const loadingModels = ref(false)

const availableModels = ref<string[]>([])
const modelSearch = ref('')
const customModelInput = ref('')
const selectedLimitModel = ref('')

// 表单状态
const nameInput = ref('')
const descInput = ref('')
const prefixInput = ref('')
const enabledInput = ref(true)
const rpmLimitInput = ref(0)
const dailyLimitInput = ref(0)
const totalLimitInput = ref(0)
const expireValueInput = ref(0)
const expireUnitInput = ref<ApiKeyExpireUnit>('none')
const allowedModels = ref<string[]>([])
const modelLimits = ref<Record<string, ApiKeyModelLimit>>({})

const expirePresets: Array<{ label: string; value: number; unit: ApiKeyExpireUnit }> = [
  { label: '永不过期', value: 0, unit: 'none' },
  { label: '1 小时', value: 1, unit: 'hours' },
  { label: '6 小时', value: 6, unit: 'hours' },
  { label: '1 天', value: 1, unit: 'days' },
  { label: '3 天', value: 3, unit: 'days' },
  { label: '7 天', value: 7, unit: 'days' },
  { label: '30 天', value: 30, unit: 'days' },
]

function cleanInt(v: unknown): number {
  const n = Math.trunc(Number(v))
  return Number.isFinite(n) && n > 0 ? n : 0
}

function hydrate() {
  const src = props.template
  const draft = props.initialDraft
  if (src) {
    nameInput.value = src.name || ''
    descInput.value = src.description || ''
    prefixInput.value = src.key_name_prefix || src.name || ''
    enabledInput.value = src.enabled !== false
    rpmLimitInput.value = cleanInt(src.rpm_limit)
    dailyLimitInput.value = cleanInt(src.daily_limit)
    totalLimitInput.value = cleanInt(src.total_limit)
    expireValueInput.value = cleanInt(src.default_expire_value)
    expireUnitInput.value = (src.default_expire_unit || 'none') as ApiKeyExpireUnit
    allowedModels.value = [...(src.allowed_models ?? [])]
    const ml: Record<string, ApiKeyModelLimit> = {}
    for (const [mid, cfg] of Object.entries(src.model_limits ?? {})) {
      ml[mid] = {
        rpm_limit: cleanInt(cfg?.rpm_limit),
        daily_limit: cleanInt(cfg?.daily_limit),
        total_limit: cleanInt(cfg?.total_limit),
      }
    }
    modelLimits.value = ml
  } else {
    nameInput.value = draft?.name || ''
    descInput.value = ''
    prefixInput.value = draft?.key_name_prefix || draft?.name || ''
    enabledInput.value = draft?.enabled !== false
    rpmLimitInput.value = cleanInt(draft?.rpm_limit)
    dailyLimitInput.value = cleanInt(draft?.daily_limit)
    totalLimitInput.value = cleanInt(draft?.total_limit)
    expireValueInput.value = cleanInt(draft?.default_expire_value)
    expireUnitInput.value = (draft?.default_expire_unit || 'none') as ApiKeyExpireUnit
    allowedModels.value = [...(draft?.allowed_models ?? [])]
    const ml: Record<string, ApiKeyModelLimit> = {}
    for (const [mid, cfg] of Object.entries(draft?.model_limits ?? {})) {
      ml[mid] = {
        rpm_limit: cleanInt(cfg?.rpm_limit),
        daily_limit: cleanInt(cfg?.daily_limit),
        total_limit: cleanInt(cfg?.total_limit),
      }
    }
    modelLimits.value = ml
  }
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
      // 允许手填模型名
    }
  } finally {
    loadingModels.value = false
  }
}

watch(
  () => [props.modelValue, props.template, props.initialDraft] as const,
  ([open]) => {
    if (open) {
      hydrate()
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

function addModelLimitRow(modelId?: string) {
  const target = (modelId || selectedLimitModel.value || '').trim().replace(/^models\//, '')
  if (!target) return
  if (!(target in modelLimits.value)) {
    modelLimits.value[target] = { rpm_limit: 0, daily_limit: 0, total_limit: 0 }
  }
  selectedLimitModel.value = ''
}

function removeModelLimitRow(modelId: string) {
  delete modelLimits.value[modelId]
}

function applyExpirePreset(preset: { value: number; unit: ApiKeyExpireUnit }) {
  expireValueInput.value = preset.value
  expireUnitInput.value = preset.unit
}

async function handleSave() {
  const cleanName = nameInput.value.trim()
  if (!cleanName) {
    toast.error('请填写模板名称')
    return
  }
  saving.value = true
  try {
    const cleanedLimits: Record<string, ApiKeyModelLimit> = {}
    for (const [mid, cfg] of Object.entries(modelLimits.value)) {
      const rpm = cleanInt(cfg.rpm_limit)
      const daily = cleanInt(cfg.daily_limit)
      const total = cleanInt(cfg.total_limit)
      if (rpm > 0 || daily > 0 || total > 0) {
        cleanedLimits[mid] = { rpm_limit: rpm, daily_limit: daily, total_limit: total }
      }
    }
    const effExpireVal = expireUnitInput.value === 'none' ? 0 : cleanInt(expireValueInput.value)
    const effExpireUnit: ApiKeyExpireUnit = effExpireVal > 0 ? expireUnitInput.value : 'none'

    const payload = {
      name: cleanName,
      description: descInput.value.trim(),
      key_name_prefix: prefixInput.value.trim() || cleanName,
      enabled: enabledInput.value,
      allowed_models: [...allowedModels.value],
      rpm_limit: cleanInt(rpmLimitInput.value),
      daily_limit: cleanInt(dailyLimitInput.value),
      total_limit: cleanInt(totalLimitInput.value),
      model_limits: cleanedLimits,
      default_expire_value: effExpireVal,
      default_expire_unit: effExpireUnit,
    }

    const saved = props.template
      ? await systemApi.updateApiKeyTemplate(props.template.id, payload)
      : await systemApi.createApiKeyTemplate(payload)
    toast.success(props.template ? `模板「${saved.name}」已更新` : `模板「${saved.name}」已创建`)
    emit('saved', saved)
    emit('update:modelValue', false)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存模板失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    :title="template ? `编辑配置模板 · ${template.name}` : '新建 API Key 配置模板'"
    max-width="3xl"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4 text-xs">
      <!-- 基本信息 -->
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div class="space-y-1">
          <label class="block font-semibold text-slate-700 dark:text-slate-200">
            模板名称 <span class="text-rose-500">*</span>
          </label>
          <input
            v-model="nameInput"
            type="text"
            placeholder="例如：7天体验卡、群友限速版、主力 Pro 模板"
            class="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-slate-900 dark:text-slate-100 outline-none focus:border-brand-500"
          >
        </div>
        <div class="space-y-1">
          <label class="block font-semibold text-slate-700 dark:text-slate-200">
            默认密钥备注前缀
          </label>
          <input
            v-model="prefixInput"
            type="text"
            placeholder="留空默认与模板名相同（批量时自动编号 #1 #2...）"
            class="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-slate-900 dark:text-slate-100 outline-none focus:border-brand-500"
          >
        </div>
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 items-end">
        <div class="sm:col-span-2 space-y-1">
          <label class="block font-semibold text-slate-700 dark:text-slate-200">模板说明（可选）</label>
          <input
            v-model="descInput"
            type="text"
            placeholder="例如：仅限 Flash 模型，每天 50 次，7 天自动过期删除"
            class="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-slate-900 dark:text-slate-100 outline-none focus:border-brand-500"
          >
        </div>
        <label class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 cursor-pointer">
          <span class="font-semibold text-slate-700 dark:text-slate-200">生成后默认启用</span>
          <input v-model="enabledInput" type="checkbox" class="h-4 w-4 accent-brand-600">
        </label>
      </div>

      <!-- 默认过期时间 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/70 dark:bg-slate-800/50 p-4 space-y-3">
        <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <Clock class="w-4 h-4 text-amber-600 dark:text-amber-400" />
          <span>默认过期时间（到期自动停用）</span>
        </div>
        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="p in expirePresets"
            :key="p.label"
            type="button"
            :class="[
              'px-2.5 py-1 rounded-lg border text-[11px] font-medium transition-colors cursor-pointer',
              expireUnitInput === p.unit && expireValueInput === p.value
                ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 hover:border-brand-300',
            ]"
            @click="applyExpirePreset(p)"
          >
            {{ p.label }}
          </button>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <span class="text-slate-500 dark:text-slate-400">自定义时长：</span>
          <input
            v-model.number="expireValueInput"
            type="number"
            min="0"
            class="w-24 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <select
            v-model="expireUnitInput"
            class="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 text-slate-900 dark:text-slate-100"
          >
            <option value="none">永不过期</option>
            <option value="minutes">分钟后过期</option>
            <option value="hours">小时后过期</option>
            <option value="days">天后过期</option>
          </select>
          <span class="text-[11px] text-slate-400">
            批量创建时按该时长计算截止时间，过期后后端自动停用（保留记录以防回退免密）。
          </span>
        </div>
      </div>

      <!-- 全局限额 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/70 dark:bg-slate-800/50 p-4 space-y-3">
        <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <Gauge class="w-4 h-4 text-brand-600 dark:text-brand-400" />
          <span>全局速率与次数上限（填 0 = 不限制）</span>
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
          </label>
          <label class="space-y-1">
            <span class="block text-slate-600 dark:text-slate-300 font-medium">每日最多可用次数</span>
            <input
              v-model.number="dailyLimitInput"
              type="number"
              min="0"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
          </label>
          <label class="space-y-1">
            <span class="block text-slate-600 dark:text-slate-300 font-medium">累计总可用次数</span>
            <input
              v-model.number="totalLimitInput"
              type="number"
              min="0"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
          </label>
        </div>
      </div>

      <!-- 允许使用的模型 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-white dark:bg-slate-900/40 p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="font-semibold text-slate-800 dark:text-slate-100">
            允许使用的模型
            <span
              v-if="allowedModels.length === 0"
              class="ml-1.5 rounded-full bg-emerald-100 dark:bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 px-2 py-0.5 text-[10px] font-semibold"
            >
              全部不限制
            </span>
            <span
              v-else
              class="ml-1.5 rounded-full bg-brand-100 dark:bg-brand-500/20 text-brand-700 dark:text-brand-300 px-2 py-0.5 text-[10px] font-semibold"
            >
              已选 {{ allowedModels.length }} 个
            </span>
          </div>
          <button
            v-if="allowedModels.length > 0"
            type="button"
            class="text-[11px] font-medium text-brand-600 dark:text-brand-400 hover:underline cursor-pointer"
            @click="allowedModels = []"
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
              placeholder="搜索模型本名..."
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
          class="max-h-36 overflow-y-auto flex flex-wrap gap-1.5 p-2 rounded-lg border border-slate-100 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-900/50"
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
        </div>
      </div>

      <!-- 单模型独立限额 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-white dark:bg-slate-900/40 p-4 space-y-3">
        <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <Sliders class="w-3.5 h-3.5 text-brand-600 dark:text-brand-400" />
          <span>单模型独立限额（可选）</span>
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
          v-if="Object.keys(modelLimits).length > 0"
          class="overflow-x-auto rounded-lg border border-slate-200 dark:border-slate-700/80"
        >
          <table class="w-full text-left border-collapse text-[11px]">
            <thead>
              <tr class="bg-slate-50 dark:bg-slate-800/80 text-slate-500 dark:text-slate-400 border-b border-slate-200 dark:border-slate-700">
                <th class="py-2 px-3">模型名</th>
                <th class="py-2 px-2">每分钟(RPM)</th>
                <th class="py-2 px-2">每日次数</th>
                <th class="py-2 px-2">总次数</th>
                <th class="py-2 px-2 text-right">删除</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100 dark:divide-slate-800">
              <tr v-for="(cfg, mid) in modelLimits" :key="mid">
                <td class="py-2 px-3 font-mono font-semibold text-slate-800 dark:text-slate-100">{{ mid }}</td>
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
                <td class="py-2 px-2 text-right">
                  <button
                    type="button"
                    class="p-1 text-slate-400 hover:text-rose-600 rounded cursor-pointer"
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
      <Button variant="ghost" size="sm" :disabled="saving" @click="emit('update:modelValue', false)">
        取消
      </Button>
      <Button variant="primary" size="sm" :loading="saving" @click="handleSave">
        <Bookmark class="w-3.5 h-3.5" />
        <span>{{ template ? '保存模板修改' : '保存配置模板' }}</span>
      </Button>
    </template>
  </Modal>
</template>
