<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import {
  Layers,
  Copy,
  Check,
  Download,
  Clock,
  Bookmark,
  Sparkles,
  Sliders,
} from 'lucide-vue-next'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import ApiKeyPolicyFields from '@/components/settings/ApiKeyPolicyFields.vue'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import type {
  ApiKeyExpireUnit,
  ApiKeyItem,
  ApiKeyModelLimit,
  ApiKeyTemplate,
  BatchCreateApiKeysRequest,
} from '@/types'

const props = defineProps<{
  modelValue: boolean
  templates: ApiKeyTemplate[]
  preselectedTemplateId?: string | null
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  created: [items: ApiKeyItem[]]
}>()

const toast = useToastStore()
const { copy, copied } = useClipboard()

const creating = ref(false)
const createdItems = ref<ApiKeyItem[]>([])

const selectedTemplateId = ref<string>('')
const countInput = ref(5)
const namePrefixInput = ref('')
const keyPrefixInput = ref('sk-aistudio-')

// 过期时间覆盖策略：template(沿用模板) | never(永不过期) | duration(按时长) | datetime(指定截止时间)
const expireMode = ref<'template' | 'never' | 'duration' | 'datetime'>('template')
const expireDurationVal = ref(7)
const expireDurationUnit = ref<Exclude<ApiKeyExpireUnit, 'none'>>('days')
const expireDateTimeLocal = ref('')

// 不套模板时的完整权限与限额配置（与新建 Key / 配置模板完全一致）
const customEnabled = ref(true)
const customRpm = ref(0)
const customDaily = ref(0)
const customTotal = ref(0)
const customAllowedModels = ref<string[]>([])
const customModelLimits = ref<Record<string, ApiKeyModelLimit>>({})

function cleanInt(v: unknown): number {
  const n = Math.trunc(Number(v))
  return Number.isFinite(n) && n > 0 ? n : 0
}

const countPresets = [5, 10, 20, 50]

const selectedTemplate = computed<ApiKeyTemplate | null>(() => {
  if (!selectedTemplateId.value) return null
  return props.templates.find((t) => t.id === selectedTemplateId.value) ?? null
})

function formatTemplateExpire(tpl: ApiKeyTemplate | null): string {
  if (!tpl || !tpl.default_expire_value || tpl.default_expire_unit === 'none') {
    return '永不过期'
  }
  const unitMap: Record<string, string> = {
    minutes: '分钟',
    hours: '小时',
    days: '天',
  }
  return `${tpl.default_expire_value} ${unitMap[tpl.default_expire_unit] || tpl.default_expire_unit}后自动停用`
}

function defaultFutureDateTimeLocal(days = 7): string {
  const dt = new Date(Date.now() + days * 86400 * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`
}

function resetForm() {
  createdItems.value = []
  countInput.value = 5
  keyPrefixInput.value = 'sk-aistudio-'
  customEnabled.value = true
  customRpm.value = 0
  customDaily.value = 0
  customTotal.value = 0
  customAllowedModels.value = []
  customModelLimits.value = {}
  expireDurationVal.value = 7
  expireDurationUnit.value = 'days'
  expireDateTimeLocal.value = defaultFutureDateTimeLocal(7)

  const preId = props.preselectedTemplateId || ''
  if (preId && props.templates.some((t) => t.id === preId)) {
    selectedTemplateId.value = preId
    const tpl = props.templates.find((t) => t.id === preId)
    namePrefixInput.value = tpl?.key_name_prefix || tpl?.name || ''
    expireMode.value = 'template'
  } else if (props.templates.length > 0 && preId === '') {
    selectedTemplateId.value = ''
    namePrefixInput.value = ''
    expireMode.value = 'never'
  } else {
    selectedTemplateId.value = ''
    namePrefixInput.value = ''
    expireMode.value = 'never'
  }
}

watch(
  () => [props.modelValue, props.preselectedTemplateId] as const,
  ([open]) => {
    if (open) {
      resetForm()
    }
  },
)

function selectTemplate(tplId: string) {
  selectedTemplateId.value = tplId
  const tpl = props.templates.find((t) => t.id === tplId)
  if (tpl) {
    namePrefixInput.value = tpl.key_name_prefix || tpl.name
    expireMode.value = 'template'
  } else {
    if (expireMode.value === 'template') expireMode.value = 'never'
  }
}

function formatExpiryDisplay(iso?: string | null): string {
  if (!iso) return '永不过期'
  const dt = new Date(iso)
  if (Number.isNaN(dt.getTime())) return iso
  return dt.toLocaleString('zh-CN', { hour12: false })
}

async function handleBatchCreate() {
  const count = Math.trunc(Number(countInput.value))
  if (!Number.isFinite(count) || count < 1 || count > 200) {
    toast.error('批量创建数量必须在 1 ~ 200 之间')
    return
  }

  const req: BatchCreateApiKeysRequest = {
    count,
    template_id: selectedTemplateId.value || null,
    name_prefix: namePrefixInput.value.trim() || undefined,
    key_prefix: keyPrefixInput.value.trim() || 'sk-aistudio-',
  }

  if (!selectedTemplateId.value) {
    req.enabled = customEnabled.value
    req.allowed_models = [...customAllowedModels.value]
    req.rpm_limit = cleanInt(customRpm.value)
    req.daily_limit = cleanInt(customDaily.value)
    req.total_limit = cleanInt(customTotal.value)
    const cleanedLimits: Record<string, ApiKeyModelLimit> = {}
    for (const [mid, cfg] of Object.entries(customModelLimits.value)) {
      const rpm = cleanInt(cfg.rpm_limit)
      const daily = cleanInt(cfg.daily_limit)
      const total = cleanInt(cfg.total_limit)
      if (rpm > 0 || daily > 0 || total > 0) {
        cleanedLimits[mid] = { rpm_limit: rpm, daily_limit: daily, total_limit: total }
      }
    }
    req.model_limits = cleanedLimits
  }

  if (expireMode.value === 'never') {
    req.never_expire = true
  } else if (expireMode.value === 'duration') {
    const val = Math.trunc(Number(expireDurationVal.value))
    if (!Number.isFinite(val) || val <= 0) {
      toast.error('请填写大于 0 的有效时长')
      return
    }
    if (expireDurationUnit.value === 'minutes') req.expires_in_minutes = val
    else if (expireDurationUnit.value === 'hours') req.expires_in_hours = val
    else req.expires_in_days = val
  } else if (expireMode.value === 'datetime') {
    if (!expireDateTimeLocal.value) {
      toast.error('请选择具体的过期截止时间')
      return
    }
    const dt = new Date(expireDateTimeLocal.value)
    if (Number.isNaN(dt.getTime()) || dt.getTime() <= Date.now()) {
      toast.error('过期时间必须晚于当前时间')
      return
    }
    req.expires_at = dt.toISOString()
  }

  creating.value = true
  try {
    const res = await systemApi.batchCreateApiKeys(req)
    createdItems.value = res.items || []
    toast.success(`成功批量创建 ${res.count} 个 API Key`)
    emit('created', createdItems.value)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '批量创建失败')
  } finally {
    creating.value = false
  }
}

function copyAllKeysOnly() {
  const text = createdItems.value.map((it) => it.key).join('\n')
  void copy(text, 'batch-keys-only', `已复制全部 ${createdItems.value.length} 个密钥`)
}

function copyAllWithNames() {
  const text = createdItems.value
    .map((it) => `${it.name}: ${it.key}${it.expires_at ? ` (过期: ${formatExpiryDisplay(it.expires_at)})` : ''}`)
    .join('\n')
  void copy(text, 'batch-keys-named', `已复制全部 ${createdItems.value.length} 条（含备注与过期时间）`)
}

function downloadTxt() {
  const lines = createdItems.value.map(
    (it) => `${it.name}\t${it.key}\t${it.expires_at ? formatExpiryDisplay(it.expires_at) : '永不过期'}`,
  )
  const blob = new Blob([lines.join('\n') + '\n'], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `api-keys-batch-${Date.now()}.txt`
  a.click()
  URL.revokeObjectURL(url)
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    :title="createdItems.length ? `批量创建完成（共 ${createdItems.length} 个）` : '批量创建 API Key'"
    max-width="3xl"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <!-- 批量创建结果页 -->
    <div v-if="createdItems.length > 0" class="space-y-4 text-xs">
      <div class="rounded-xl border border-emerald-200 dark:border-emerald-500/30 bg-emerald-50/70 dark:bg-emerald-500/10 p-3.5 flex flex-wrap items-center justify-between gap-2">
        <div class="text-emerald-900 dark:text-emerald-200">
          已成功生成 <strong>{{ createdItems.length }}</strong> 个相同配置的 API Key
          <span v-if="createdItems[0]?.expires_at" class="ml-1.5 text-emerald-700 dark:text-emerald-300">
            · 到期时间：{{ formatExpiryDisplay(createdItems[0].expires_at) }}（到期自动停用）
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-1.5">
          <Button variant="primary" size="sm" @click="copyAllKeysOnly">
            <Check v-if="copied === 'batch-keys-only'" class="w-3.5 h-3.5" />
            <Copy v-else class="w-3.5 h-3.5" />
            <span>一键复制全部密钥</span>
          </Button>
          <Button variant="outline" size="sm" @click="copyAllWithNames">
            <Check v-if="copied === 'batch-keys-named'" class="w-3.5 h-3.5" />
            <Copy v-else class="w-3.5 h-3.5" />
            <span>复制备注+密钥</span>
          </Button>
          <Button variant="outline" size="sm" @click="downloadTxt">
            <Download class="w-3.5 h-3.5" />
            <span>导出 TXT</span>
          </Button>
        </div>
      </div>

      <div class="max-h-80 overflow-y-auto rounded-xl border border-slate-200 dark:border-slate-700 divide-y divide-slate-100 dark:divide-slate-800">
        <div
          v-for="it in createdItems"
          :key="it.key"
          class="flex items-center justify-between gap-3 px-3.5 py-2.5 bg-white dark:bg-slate-900/60"
        >
          <div class="min-w-0 flex-1">
            <div class="font-semibold text-slate-800 dark:text-slate-100">{{ it.name }}</div>
            <div class="font-mono text-[11px] text-slate-600 dark:text-slate-300 truncate">{{ it.key }}</div>
          </div>
          <button
            type="button"
            class="inline-flex items-center gap-1 px-2 py-1 rounded-lg border border-slate-200 dark:border-slate-700 text-[11px] text-slate-600 dark:text-slate-300 hover:border-brand-400 hover:text-brand-600 cursor-pointer shrink-0"
            @click="copy(it.key, it.key, `已复制 ${it.name}`)"
          >
            <Check v-if="copied === it.key" class="w-3 h-3 text-emerald-500" />
            <Copy v-else class="w-3 h-3" />
            <span>复制</span>
          </button>
        </div>
      </div>
    </div>

    <!-- 批量创建表单 -->
    <div v-else class="space-y-4 text-xs">
      <!-- 1. 选择配置模板 -->
      <div class="space-y-2">
        <div class="flex items-center justify-between">
          <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
            <Bookmark class="w-4 h-4 text-brand-600 dark:text-brand-400" />
            <span>选择配置设定模板（点击模板即可套用整套权限、限额与默认有效期）</span>
          </div>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 max-h-48 overflow-y-auto pr-0.5">
          <button
            type="button"
            :class="[
              'text-left rounded-xl border p-3 transition-all cursor-pointer',
              !selectedTemplateId
                ? 'border-brand-500 bg-brand-50/70 dark:bg-brand-500/15 ring-1 ring-brand-500/30'
                : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800/60 hover:border-brand-300',
            ]"
            @click="selectTemplate('')"
          >
            <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
              <Sliders class="w-3.5 h-3.5 text-slate-500" />
              <span>不套模板（手动设定）</span>
            </div>
            <div class="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
              自由设定模型白名单、全局/单模型次数与 RPM、启用状态和过期时间
            </div>
          </button>

          <button
            v-for="tpl in templates"
            :key="tpl.id"
            type="button"
            :class="[
              'text-left rounded-xl border p-3 transition-all cursor-pointer',
              selectedTemplateId === tpl.id
                ? 'border-brand-500 bg-brand-50/70 dark:bg-brand-500/15 ring-1 ring-brand-500/30'
                : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800/60 hover:border-brand-300',
            ]"
            @click="selectTemplate(tpl.id)"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="font-semibold text-slate-800 dark:text-slate-100 truncate">{{ tpl.name }}</span>
              <span class="rounded-full bg-amber-100 dark:bg-amber-500/20 text-amber-800 dark:text-amber-200 px-2 py-0.5 text-[10px] shrink-0">
                {{ formatTemplateExpire(tpl) }}
              </span>
            </div>
            <div class="flex flex-wrap gap-1 mt-1.5">
              <span
                v-if="tpl.allowed_models.length > 0"
                class="rounded bg-brand-100/80 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 px-1.5 py-0.5 text-[10px]"
              >
                限 {{ tpl.allowed_models.length }} 模型
              </span>
              <span
                v-else
                class="rounded bg-emerald-100/80 dark:bg-emerald-500/20 text-emerald-700 dark:text-emerald-200 px-1.5 py-0.5 text-[10px]"
              >
                全模型
              </span>
              <span v-if="tpl.rpm_limit > 0" class="rounded bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-200 px-1.5 py-0.5 text-[10px] font-mono">
                {{ tpl.rpm_limit }}/分
              </span>
              <span v-if="tpl.daily_limit > 0" class="rounded bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-200 px-1.5 py-0.5 text-[10px] font-mono">
                {{ tpl.daily_limit }}/日
              </span>
              <span v-if="tpl.total_limit > 0" class="rounded bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-200 px-1.5 py-0.5 text-[10px] font-mono">
                总{{ tpl.total_limit }}次
              </span>
            </div>
          </button>
        </div>
      </div>

      <!-- 2. 批量数量与命名 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/70 dark:bg-slate-800/50 p-4 space-y-3">
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <div class="space-y-1">
            <label class="block font-semibold text-slate-700 dark:text-slate-200">
              创建数量（1 ~ 200）
            </label>
            <input
              v-model.number="countInput"
              type="number"
              min="1"
              max="200"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
            <div class="flex gap-1 pt-0.5">
              <button
                v-for="n in countPresets"
                :key="n"
                type="button"
                :class="[
                  'px-2 py-0.5 rounded border text-[10px] font-mono cursor-pointer',
                  countInput === n
                    ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                    : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-500',
                ]"
                @click="countInput = n"
              >
                {{ n }}个
              </button>
            </div>
          </div>

          <div class="space-y-1">
            <label class="block font-semibold text-slate-700 dark:text-slate-200">备注前缀</label>
            <input
              v-model="namePrefixInput"
              type="text"
              placeholder="例如：体验卡（自动生成 #1 #2...）"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 text-slate-900 dark:text-slate-100"
            >
            <span class="block text-[10px] text-slate-400">
              预览：{{ (namePrefixInput.trim() || selectedTemplate?.key_name_prefix || 'API Key') + (countInput > 1 ? ' #1' : '') }}
            </span>
          </div>

          <div class="space-y-1">
            <label class="block font-semibold text-slate-700 dark:text-slate-200">密钥前缀</label>
            <input
              v-model="keyPrefixInput"
              type="text"
              placeholder="sk-aistudio-"
              class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
            <span class="block text-[10px] text-slate-400">仅允许字母、数字、_ 和 -</span>
          </div>
        </div>
      </div>

      <!-- 3. 过期时间设置 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-white dark:bg-slate-900/40 p-4 space-y-3">
        <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <Clock class="w-4 h-4 text-amber-600 dark:text-amber-400" />
          <span>密钥过期时间（过期后自动停用）</span>
        </div>

        <div class="flex flex-wrap gap-1.5">
          <button
            v-if="selectedTemplate"
            type="button"
            :class="[
              'px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer',
              expireMode === 'template'
                ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                : 'border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 text-slate-600 dark:text-slate-300',
            ]"
            @click="expireMode = 'template'"
          >
            沿用模板（{{ formatTemplateExpire(selectedTemplate) }}）
          </button>
          <button
            type="button"
            :class="[
              'px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer',
              expireMode === 'never'
                ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                : 'border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 text-slate-600 dark:text-slate-300',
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
                : 'border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 text-slate-600 dark:text-slate-300',
            ]"
            @click="expireMode = 'duration'"
          >
            按有效时长
          </button>
          <button
            type="button"
            :class="[
              'px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer',
              expireMode === 'datetime'
                ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                : 'border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 text-slate-600 dark:text-slate-300',
            ]"
            @click="expireMode = 'datetime'"
          >
            指定截止时间
          </button>
        </div>

        <div v-if="expireMode === 'duration'" class="flex flex-wrap items-center gap-2">
          <input
            v-model.number="expireDurationVal"
            type="number"
            min="1"
            class="w-24 rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-2.5 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <select
            v-model="expireDurationUnit"
            class="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-2.5 py-1.5 text-slate-900 dark:text-slate-100"
          >
            <option value="minutes">分钟后过期</option>
            <option value="hours">小时后过期</option>
            <option value="days">天后过期</option>
          </select>
          <div class="flex flex-wrap gap-1">
            <button
              type="button"
              class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer"
              @click="expireDurationVal = 1; expireDurationUnit = 'hours'"
            >
              1小时
            </button>
            <button
              type="button"
              class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer"
              @click="expireDurationVal = 1; expireDurationUnit = 'days'"
            >
              1天
            </button>
            <button
              type="button"
              class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer"
              @click="expireDurationVal = 7; expireDurationUnit = 'days'"
            >
              7天
            </button>
            <button
              type="button"
              class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer"
              @click="expireDurationVal = 30; expireDurationUnit = 'days'"
            >
              30天
            </button>
          </div>
        </div>

        <div v-else-if="expireMode === 'datetime'" class="flex flex-wrap items-center gap-2">
          <input
            v-model="expireDateTimeLocal"
            type="datetime-local"
            class="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <span class="text-[11px] text-slate-400">到达该时间后自动失效并从配置中删除</span>
        </div>
      </div>

      <!-- 4. 未套模板时提供与单个新建/配置模板完全一致的完整权限与限额配置 -->
      <div v-if="!selectedTemplate" class="space-y-4">
        <label class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3.5 py-2.5 cursor-pointer">
          <span class="font-semibold text-slate-700 dark:text-slate-200">生成后立即启用这些密钥</span>
          <input v-model="customEnabled" type="checkbox" class="h-4 w-4 accent-brand-600">
        </label>

        <ApiKeyPolicyFields
          v-model:rpm-limit="customRpm"
          v-model:daily-limit="customDaily"
          v-model:total-limit="customTotal"
          v-model:allowed-models="customAllowedModels"
          v-model:model-limits="customModelLimits"
        />
      </div>

      <!-- 选了模板时的只读规则确认 -->
      <div
        v-else
        class="rounded-xl border border-brand-200/80 dark:border-brand-500/30 bg-brand-50/50 dark:bg-brand-500/10 p-3.5 text-[11px] text-slate-700 dark:text-slate-200 space-y-1"
      >
        <div class="font-semibold flex items-center gap-1.5 text-brand-700 dark:text-brand-300">
          <Sparkles class="w-3.5 h-3.5" />
          <span>将按模板「{{ selectedTemplate.name }}」批量创建 {{ countInput }} 个同配置密钥</span>
        </div>
        <div>
          模型权限：{{ selectedTemplate.allowed_models.length ? `仅允许 ${selectedTemplate.allowed_models.join(', ')}` : '全部模型不限制' }}
        </div>
        <div>
          全局上限：RPM {{ selectedTemplate.rpm_limit || '不限' }} · 每日 {{ selectedTemplate.daily_limit || '不限' }} · 总计 {{ selectedTemplate.total_limit || '不限' }}
          <span v-if="Object.keys(selectedTemplate.model_limits || {}).length">
            · 含 {{ Object.keys(selectedTemplate.model_limits).length }} 项单模型独立限额
          </span>
        </div>
      </div>
    </div>

    <template #footer>
      <template v-if="createdItems.length > 0">
        <Button variant="outline" size="sm" @click="resetForm">
          继续批量创建
        </Button>
        <Button variant="primary" size="sm" @click="emit('update:modelValue', false)">
          完成
        </Button>
      </template>
      <template v-else>
        <Button variant="ghost" size="sm" :disabled="creating" @click="emit('update:modelValue', false)">
          取消
        </Button>
        <Button variant="primary" size="sm" :loading="creating" @click="handleBatchCreate">
          <Layers class="w-3.5 h-3.5" />
          <span>立即批量创建 {{ countInput }} 个密钥</span>
        </Button>
      </template>
    </template>
  </Modal>
</template>
