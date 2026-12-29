<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { ApiKeyExpireUnit, ApiKeyItem, ApiKeyModelLimit, ApiKeyTemplate, CreateApiKeyRequest } from '@/types'
import Button from '@/components/ui/Button.vue'
import Modal from '@/components/ui/Modal.vue'
import ApiKeyPolicyModal from '@/components/modals/ApiKeyPolicyModal.vue'
import ApiKeyTemplateModal from '@/components/modals/ApiKeyTemplateModal.vue'
import ApiKeyBatchCreateModal from '@/components/modals/ApiKeyBatchCreateModal.vue'
import ApiKeyPolicyFields from '@/components/settings/ApiKeyPolicyFields.vue'
import { useClipboard } from '@/composables/useClipboard.ts'
import {
  Key,
  Plus,
  Copy,
  Check,
  Eye,
  EyeOff,
  Trash2,
  Sliders,
  ShieldCheck,
  AlertTriangle,
  Bookmark,
  Layers,
  Clock,
  Pencil,
} from 'lucide-vue-next'

const toast = useToastStore()

const apiKeys = ref<ApiKeyItem[]>([])
const templates = ref<ApiKeyTemplate[]>([])
const loading = ref(false)
const visibleKeys = ref<Set<string>>(new Set())
const selectedKeys = ref<Set<string>>(new Set())
const { copy, copied } = useClipboard()

// 新建单个 Key 弹窗
const createModalOpen = ref(false)
const creating = ref(false)
const newKeyName = ref('')
const customKeyValue = ref('')
const singleTemplateId = ref('')
const singleEnabled = ref(true)
const singleRpm = ref(0)
const singleDaily = ref(0)
const singleTotal = ref(0)
const singleAllowedModels = ref<string[]>([])
const singleModelLimits = ref<Record<string, ApiKeyModelLimit>>({})
const singleExpireMode = ref<'template' | 'never' | 'duration' | 'datetime'>('never')
const singleExpireVal = ref(7)
const singleExpireUnit = ref<Exclude<ApiKeyExpireUnit, 'none'>>('days')
const singleExpireDateTime = ref('')

function cleanPositiveInt(v: unknown): number {
  const n = Math.trunc(Number(v))
  return Number.isFinite(n) && n > 0 ? n : 0
}

// 权限与限额编辑弹窗
const policyModalOpen = ref(false)
const editingPolicyKey = ref<ApiKeyItem | null>(null)

// 配置模板弹窗
const templateModalOpen = ref(false)
const editingTemplate = ref<ApiKeyTemplate | null>(null)
const templateDraft = ref<{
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
} | null>(null)

// 批量创建弹窗
const batchModalOpen = ref(false)
const batchPreselectedTemplateId = ref<string | null>(null)

const allSelected = computed(
  () => apiKeys.value.length > 0 && apiKeys.value.every((k) => selectedKeys.value.has(k.key)),
)

async function loadAll() {
  loading.value = true
  try {
    const [list, tpls] = await Promise.all([
      systemApi.listApiKeys(),
      systemApi.listApiKeyTemplates().catch(() => [] as ApiKeyTemplate[]),
    ])
    apiKeys.value = list
    templates.value = tpls
    const validSet = new Set(list.map((k) => k.key))
    for (const k of Array.from(selectedKeys.value)) {
      if (!validSet.has(k)) selectedKeys.value.delete(k)
    }
    if (editingPolicyKey.value) {
      const refreshed = list.find((k) => k.key === editingPolicyKey.value?.key)
      if (refreshed) editingPolicyKey.value = refreshed
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '获取 API Key 列表失败'
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

function hasAnyLimit(item: ApiKeyItem): boolean {
  if (item.enabled === false) return true
  if (item.allowed_models && item.allowed_models.length > 0) return true
  if ((item.rpm_limit ?? 0) > 0 || (item.daily_limit ?? 0) > 0 || (item.total_limit ?? 0) > 0) {
    return true
  }
  return Object.keys(item.model_limits ?? {}).length > 0
}

function formatTemplateExpire(tpl: ApiKeyTemplate): string {
  if (!tpl.default_expire_value || tpl.default_expire_unit === 'none') return '永不过期'
  const unitMap: Record<string, string> = { minutes: '分钟', hours: '小时', days: '天' }
  return `${tpl.default_expire_value}${unitMap[tpl.default_expire_unit] || tpl.default_expire_unit}过期`
}

function expiryBadgeInfo(expiresAt?: string | null): {
  label: string
  title: string
  urgent: boolean
} | null {
  if (!expiresAt) return null
  const dt = new Date(expiresAt)
  if (Number.isNaN(dt.getTime())) {
    return { label: expiresAt, title: expiresAt, urgent: false }
  }
  const diffMs = dt.getTime() - Date.now()
  const exact = dt.toLocaleString('zh-CN', { hour12: false })
  if (diffMs <= 0) {
    return { label: '已到期停用', title: `已到期并自动停用: ${exact}`, urgent: true }
  }
  const mins = Math.floor(diffMs / 60000)
  const hours = Math.floor(mins / 60)
  const days = Math.floor(hours / 24)
  let remain: string
  if (days >= 1) {
    remain = `剩 ${days}天${hours % 24 > 0 ? `${hours % 24}小时` : ''}`
  } else if (hours >= 1) {
    remain = `剩 ${hours}小时${mins % 60 > 0 ? `${mins % 60}分` : ''}`
  } else {
    remain = `剩 ${Math.max(1, mins)}分钟`
  }
  return {
    label: remain,
    title: `过期时间：${exact}（到期自动停用）`,
    urgent: diffMs < 24 * 3600 * 1000,
  }
}

function openPolicyModal(item: ApiKeyItem) {
  editingPolicyKey.value = item
  policyModalOpen.value = true
}

function openNewTemplateModal(draft: typeof templateDraft.value = null) {
  editingTemplate.value = null
  templateDraft.value = draft
  templateModalOpen.value = true
}

function openEditTemplateModal(tpl: ApiKeyTemplate) {
  editingTemplate.value = tpl
  templateDraft.value = null
  templateModalOpen.value = true
}

function openBatchCreateModal(templateId: string | null = null) {
  batchPreselectedTemplateId.value = templateId
  batchModalOpen.value = true
}

async function handleDeleteTemplate(tpl: ApiKeyTemplate) {
  if (!confirm(`确定要删除配置模板「${tpl.name}」吗？（不会影响已生成的密钥）`)) return
  try {
    await systemApi.deleteApiKeyTemplate(tpl.id)
    toast.success(`模板「${tpl.name}」已删除`)
    await loadAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除模板失败')
  }
}

onMounted(() => {
  loadAll()
})

function toggleVisibility(key: string) {
  if (visibleKeys.value.has(key)) {
    visibleKeys.value.delete(key)
  } else {
    visibleKeys.value.add(key)
  }
}

function toggleSelectKey(key: string) {
  if (selectedKeys.value.has(key)) {
    selectedKeys.value.delete(key)
  } else {
    selectedKeys.value.add(key)
  }
}

function toggleSelectAll() {
  if (allSelected.value) {
    selectedKeys.value.clear()
  } else {
    for (const item of apiKeys.value) {
      selectedKeys.value.add(item.key)
    }
  }
}

function maskKey(key: string): string {
  if (key.length <= 12) return '••••••••••••'
  return `${key.slice(0, 8)}••••••••${key.slice(-4)}`
}

function handleCopy(key: string) {
  void copy(key, key, '已复制 API Key 到剪贴板')
}

function handleCopySelected() {
  const chosen = apiKeys.value.filter((k) => selectedKeys.value.has(k.key))
  if (!chosen.length) return
  const text = chosen.map((k) => k.key).join('\n')
  void copy(text, 'bulk-selected', `已复制选中的 ${chosen.length} 个密钥`)
}

async function handleBatchDeleteSelected() {
  const keys = Array.from(selectedKeys.value)
  if (!keys.length) return
  if (!confirm(`确定要批量删除选中的 ${keys.length} 个 API Key 吗？删除后对应客户端将无法访问。`)) {
    return
  }
  try {
    const res = await systemApi.batchDeleteApiKeys(keys)
    selectedKeys.value.clear()
    toast.success(`已批量删除 ${res.deleted_count} 个 API Key`)
    await loadAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '批量删除失败')
  }
}

function defaultFutureDateTimeLocal(days = 7): string {
  const dt = new Date(Date.now() + days * 86400 * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`
}

function openCreateModal() {
  newKeyName.value = ''
  customKeyValue.value = ''
  singleTemplateId.value = ''
  singleEnabled.value = true
  singleRpm.value = 0
  singleDaily.value = 0
  singleTotal.value = 0
  singleAllowedModels.value = []
  singleModelLimits.value = {}
  singleExpireMode.value = 'never'
  singleExpireVal.value = 7
  singleExpireUnit.value = 'days'
  singleExpireDateTime.value = defaultFutureDateTimeLocal(7)
  createModalOpen.value = true
}

function onSingleTemplateChange() {
  if (singleTemplateId.value) {
    singleExpireMode.value = 'template'
    const tpl = templates.value.find((t) => t.id === singleTemplateId.value)
    if (tpl && !newKeyName.value.trim()) {
      newKeyName.value = tpl.key_name_prefix || tpl.name
    }
  } else if (singleExpireMode.value === 'template') {
    singleExpireMode.value = 'never'
  }
}

async function handleCreateKey() {
  const payload: CreateApiKeyRequest = {
    name: newKeyName.value.trim() || 'API Key',
    key: customKeyValue.value.trim() || undefined,
    template_id: singleTemplateId.value || null,
  }
  if (!singleTemplateId.value) {
    payload.enabled = singleEnabled.value
    payload.allowed_models = [...singleAllowedModels.value]
    payload.rpm_limit = cleanPositiveInt(singleRpm.value)
    payload.daily_limit = cleanPositiveInt(singleDaily.value)
    payload.total_limit = cleanPositiveInt(singleTotal.value)
    const cleanedLimits: Record<string, ApiKeyModelLimit> = {}
    for (const [mid, cfg] of Object.entries(singleModelLimits.value)) {
      const rpm = cleanPositiveInt(cfg.rpm_limit)
      const daily = cleanPositiveInt(cfg.daily_limit)
      const total = cleanPositiveInt(cfg.total_limit)
      if (rpm > 0 || daily > 0 || total > 0) {
        cleanedLimits[mid] = { rpm_limit: rpm, daily_limit: daily, total_limit: total }
      }
    }
    payload.model_limits = cleanedLimits
  }
  if (singleExpireMode.value === 'never') {
    payload.never_expire = true
  } else if (singleExpireMode.value === 'duration') {
    const val = Math.trunc(Number(singleExpireVal.value))
    if (!Number.isFinite(val) || val <= 0) {
      toast.error('请填写大于 0 的有效时长')
      return
    }
    if (singleExpireUnit.value === 'minutes') payload.expires_in_minutes = val
    else if (singleExpireUnit.value === 'hours') payload.expires_in_hours = val
    else payload.expires_in_days = val
  } else if (singleExpireMode.value === 'datetime') {
    if (!singleExpireDateTime.value) {
      toast.error('请选择具体的过期截止时间')
      return
    }
    const dt = new Date(singleExpireDateTime.value)
    if (Number.isNaN(dt.getTime()) || dt.getTime() <= Date.now()) {
      toast.error('过期时间必须晚于当前时间')
      return
    }
    payload.expires_at = dt.toISOString()
  }

  creating.value = true
  try {
    const created = await systemApi.createApiKey(payload)
    toast.success(`成功创建 API Key: ${created.name}`)
    createModalOpen.value = false
    await loadAll()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '创建 API Key 失败'
    toast.error(msg)
  } finally {
    creating.value = false
  }
}

function creatorIpMeta(ip?: string | null): { label: string; cls: string } | null {
  const raw = (ip || '').trim()
  if (!raw) return null
  if (raw === '127.0.0.1' || raw === '::1' || raw.toLowerCase() === 'localhost') {
    return {
      label: '本机',
      cls: 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700',
    }
  }
  const isLan =
    /^10\./.test(raw) ||
    /^192\.168\./.test(raw) ||
    /^172\.(1[6-9]|2\d|3[0-1])\./.test(raw) ||
    /^169\.254\./.test(raw) ||
    /^100\.(6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\./.test(raw) ||
    /^(fc|fd|fe80:)/i.test(raw)
  if (isLan) {
    return {
      label: '局域网',
      cls: 'bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-200/80 dark:border-sky-500/30',
    }
  }
  return {
    label: '外网/隧道',
    cls: 'bg-violet-50 dark:bg-violet-500/15 text-violet-700 dark:text-violet-300 border-violet-200/80 dark:border-violet-500/30',
  }
}

async function handleDeleteKey(item: ApiKeyItem) {
  if (confirm(`确定要删除 API Key "${item.name}" 吗？删除后使用该 Key 的客户端将无法访问。`)) {
    try {
      await systemApi.deleteApiKey(item.key)
      selectedKeys.value.delete(item.key)
      toast.success('API Key 已删除')
      await loadAll()
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : '删除失败'
      toast.error(msg)
    }
  }
}
</script>

<template>
  <div class="bg-white dark:bg-slate-900 border border-gray-200/80 dark:border-slate-800 rounded-2xl p-6 shadow-xs space-y-5">
    <!-- Header -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-gray-100 dark:border-slate-800 pb-4">
      <div class="flex items-center gap-2">
        <Key class="w-4 h-4 text-brand-600 dark:text-brand-400" />
        <div>
          <h3 class="font-semibold text-gray-900 dark:text-slate-100 text-sm">
            客户端 API 密钥 (API Keys)
          </h3>
          <p class="text-[11px] text-gray-500 dark:text-slate-400 mt-0.5">
            支持配置模板复用、一键批量创建同配置密钥，以及设置过期时间（到期自动停用）
          </p>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        <Button
          variant="outline"
          size="sm"
          @click="openNewTemplateModal(null)"
        >
          <Bookmark class="w-3.5 h-3.5" />
          <span>新建配置模板</span>
        </Button>
        <Button
          variant="outline"
          size="sm"
          @click="openBatchCreateModal(null)"
        >
          <Layers class="w-3.5 h-3.5" />
          <span>批量创建 Key</span>
        </Button>
        <Button
          variant="primary"
          size="sm"
          @click="openCreateModal"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>创建 API Key</span>
        </Button>
      </div>
    </div>

    <!-- 配置设定模板快捷区 -->
    <div class="rounded-xl border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-800/40 p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
          <Bookmark class="w-3.5 h-3.5 text-brand-600 dark:text-brand-400" />
          <span>配置设定模板</span>
          <span class="rounded-full bg-slate-200/80 dark:bg-slate-700 text-slate-600 dark:text-slate-300 px-2 py-0.5 text-[10px] font-mono">
            {{ templates.length }}
          </span>
        </div>
        <span class="text-[11px] text-slate-500 dark:text-slate-400">
          先建好模板（模型权限 / 次数 / RPM / 默认有效期），点模板即可一键批量生成多把同配置密钥
        </span>
      </div>

      <div
        v-if="!templates.length"
        class="rounded-lg border border-dashed border-slate-200 dark:border-slate-700 py-3 px-4 flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500 dark:text-slate-400"
      >
        <span>还没有保存的配置模板（例如：7天体验卡、Flash 限速模板）</span>
        <button
          type="button"
          class="text-brand-600 dark:text-brand-400 font-medium hover:underline cursor-pointer"
          @click="openNewTemplateModal(null)"
        >
          + 立即创建第一个模板
        </button>
      </div>

      <div v-else class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-2.5">
        <div
          v-for="tpl in templates"
          :key="tpl.id"
          class="rounded-xl border border-slate-200/90 dark:border-slate-700 bg-white dark:bg-slate-900/70 p-3 flex flex-col justify-between gap-2.5 shadow-2xs"
        >
          <div class="space-y-1.5">
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="font-semibold text-xs text-slate-900 dark:text-slate-100 truncate">
                  {{ tpl.name }}
                </div>
                <div
                  v-if="tpl.description"
                  class="text-[11px] text-slate-500 dark:text-slate-400 truncate mt-0.5"
                  :title="tpl.description"
                >
                  {{ tpl.description }}
                </div>
              </div>
              <div class="flex items-center gap-0.5 shrink-0">
                <button
                  type="button"
                  class="p-1 rounded text-slate-400 hover:text-brand-600 hover:bg-brand-50 dark:hover:bg-slate-800 cursor-pointer"
                  title="编辑模板"
                  @click="openEditTemplateModal(tpl)"
                >
                  <Pencil class="w-3.5 h-3.5" />
                </button>
                <button
                  type="button"
                  class="p-1 rounded text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-slate-800 cursor-pointer"
                  title="删除模板"
                  @click="handleDeleteTemplate(tpl)"
                >
                  <Trash2 class="w-3.5 h-3.5" />
                </button>
              </div>
            </div>

            <div class="flex flex-wrap gap-1">
              <span
                class="inline-flex items-center gap-1 rounded-full bg-amber-50 dark:bg-amber-500/15 text-amber-800 dark:text-amber-200 border border-amber-200/70 dark:border-amber-500/30 px-2 py-0.5 text-[10px] font-medium"
              >
                <Clock class="w-2.5 h-2.5" />
                {{ formatTemplateExpire(tpl) }}
              </span>
              <span
                v-if="tpl.allowed_models.length > 0"
                class="rounded-full bg-brand-50 dark:bg-brand-500/15 text-brand-700 dark:text-brand-200 border border-brand-200/70 dark:border-brand-500/30 px-2 py-0.5 text-[10px]"
                :title="tpl.allowed_models.join(', ')"
              >
                限 {{ tpl.allowed_models.length }} 模型
              </span>
              <span
                v-else
                class="rounded-full bg-emerald-50 dark:bg-emerald-500/15 text-emerald-700 dark:text-emerald-200 border border-emerald-200/70 dark:border-emerald-500/30 px-2 py-0.5 text-[10px]"
              >
                全模型
              </span>
              <span
                v-if="tpl.rpm_limit > 0"
                class="rounded-full bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 px-2 py-0.5 text-[10px] font-mono"
              >
                {{ tpl.rpm_limit }}条/分
              </span>
              <span
                v-if="tpl.daily_limit > 0"
                class="rounded-full bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-200 px-2 py-0.5 text-[10px] font-mono"
              >
                日限{{ tpl.daily_limit }}
              </span>
              <span
                v-if="tpl.total_limit > 0"
                class="rounded-full bg-purple-50 dark:bg-purple-500/15 text-purple-700 dark:text-purple-200 px-2 py-0.5 text-[10px] font-mono"
              >
                总限{{ tpl.total_limit }}
              </span>
            </div>
          </div>

          <Button
            variant="primary"
            size="sm"
            class="w-full justify-center"
            @click="openBatchCreateModal(tpl.id)"
          >
            <Layers class="w-3.5 h-3.5" />
            <span>按此模板批量创建密钥</span>
          </Button>
        </div>
      </div>
    </div>

    <!-- Status Banner -->
    <div
      v-if="!apiKeys.length"
      class="p-4 bg-amber-50/70 dark:bg-amber-500/10 border border-amber-200/80 dark:border-amber-500/30 rounded-xl text-xs text-amber-900 dark:text-amber-200 flex items-start gap-3"
    >
      <AlertTriangle class="w-4 h-4 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
      <div>
        未配置 API Key 时只有本机可以调用接口，其他设备会被拒绝。添加密钥后所有请求都要带上密钥。
      </div>
    </div>

    <!-- 选中批量操作栏 -->
    <div
      v-if="selectedKeys.size > 0"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-brand-200 dark:border-brand-500/30 bg-brand-50/60 dark:bg-brand-500/10 px-4 py-2.5 text-xs"
    >
      <span class="font-medium text-brand-800 dark:text-brand-200">
        已选中 <strong>{{ selectedKeys.size }}</strong> 个密钥
      </span>
      <div class="flex items-center gap-2">
        <Button variant="outline" size="sm" @click="handleCopySelected">
          <Check v-if="copied === 'bulk-selected'" class="w-3.5 h-3.5 text-emerald-500" />
          <Copy v-else class="w-3.5 h-3.5" />
          <span>复制选中密钥</span>
        </Button>
        <Button variant="danger" size="sm" @click="handleBatchDeleteSelected">
          <Trash2 class="w-3.5 h-3.5" />
          <span>批量删除</span>
        </Button>
      </div>
    </div>

    <!-- Key List Table -->
    <div
      v-if="apiKeys.length"
      class="overflow-x-auto border border-gray-100 dark:border-slate-800 rounded-xl"
    >
      <table class="w-full text-left border-collapse text-xs">
        <thead>
          <tr class="bg-gray-50 dark:bg-slate-800/80 text-gray-500 dark:text-slate-400 font-semibold border-b border-gray-100 dark:border-slate-800">
            <th class="py-3 px-3 w-8">
              <input
                type="checkbox"
                :checked="allSelected"
                class="h-3.5 w-3.5 accent-brand-600 cursor-pointer"
                @change="toggleSelectAll"
              >
            </th>
            <th class="py-3 px-3 whitespace-nowrap">
              备注名称
            </th>
            <th class="py-3 px-3 whitespace-nowrap">
              API 密钥 (Token)
            </th>
            <th class="py-3 px-3 whitespace-nowrap">
              权限与限额 / 已用
            </th>
            <th class="py-3 px-3 whitespace-nowrap">
              有效期 / 创建信息
            </th>
            <th class="py-3 px-4 text-right whitespace-nowrap">
              操作
            </th>
          </tr>
        </thead>
        <tbody class="divide-y divide-gray-100 dark:divide-slate-800">
          <tr
            v-for="item in apiKeys"
            :key="item.key"
            class="hover:bg-gray-50/60 dark:hover:bg-slate-800/40 transition-colors"
          >
            <td class="py-3.5 px-3">
              <input
                type="checkbox"
                :checked="selectedKeys.has(item.key)"
                class="h-3.5 w-3.5 accent-brand-600 cursor-pointer"
                @change="toggleSelectKey(item.key)"
              >
            </td>

            <!-- Name / Memo -->
            <td class="py-3.5 px-3 whitespace-nowrap">
              <div class="flex items-center gap-1.5 font-semibold text-gray-900 dark:text-slate-100">
                <span>{{ item.name }}</span>
                <span
                  v-if="item.enabled === false"
                  class="rounded-full bg-rose-100 dark:bg-rose-500/20 text-rose-700 dark:text-rose-300 px-1.5 py-0.5 text-[10px] font-semibold"
                >
                  已禁用
                </span>
              </div>
            </td>

            <!-- Secret Key with Visibility -->
            <td class="py-3.5 px-3 font-mono whitespace-nowrap">
              <div class="flex items-center gap-1.5">
                <span class="text-gray-800 dark:text-slate-200 bg-gray-50 dark:bg-slate-800 px-2 py-0.5 rounded border border-gray-200/60 dark:border-slate-700">
                  {{ visibleKeys.has(item.key) ? item.key : maskKey(item.key) }}
                </span>

                <button
                  type="button"
                  class="text-gray-400 hover:text-gray-700 dark:hover:text-slate-200 p-1 rounded hover:bg-gray-100 dark:hover:bg-slate-800 cursor-pointer"
                  :title="visibleKeys.has(item.key) ? '隐藏密钥' : '显示完整密钥'"
                  @click="toggleVisibility(item.key)"
                >
                  <EyeOff
                    v-if="visibleKeys.has(item.key)"
                    class="w-3.5 h-3.5"
                  />
                  <Eye
                    v-else
                    class="w-3.5 h-3.5"
                  />
                </button>

                <button
                  type="button"
                  class="text-gray-400 hover:text-brand-600 p-1 rounded hover:bg-brand-50 dark:hover:bg-slate-800 cursor-pointer"
                  title="复制密钥"
                  @click="handleCopy(item.key)"
                >
                  <Check
                    v-if="copied === item.key"
                    class="w-3.5 h-3.5 text-emerald-500"
                  />
                  <Copy
                    v-else
                    class="w-3.5 h-3.5"
                  />
                </button>
              </div>
            </td>

            <!-- Policy & Usage Summary -->
            <td class="py-3.5 px-3">
              <div class="flex flex-wrap items-center gap-1.5">
                <span
                  v-if="!hasAnyLimit(item)"
                  class="rounded-full bg-emerald-50 dark:bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-200/70 dark:border-emerald-500/30 px-2 py-0.5 text-[10px] font-semibold whitespace-nowrap"
                >
                  不限制
                </span>
                <template v-else>
                  <span
                    v-if="item.allowed_models && item.allowed_models.length > 0"
                    class="rounded-full bg-brand-50 dark:bg-brand-500/15 text-brand-700 dark:text-brand-300 border border-brand-200/70 dark:border-brand-500/30 px-2 py-0.5 text-[10px] font-medium whitespace-nowrap"
                    :title="item.allowed_models.join(', ')"
                  >
                    限 {{ item.allowed_models.length }} 模型
                  </span>
                  <span
                    v-if="(item.rpm_limit ?? 0) > 0"
                    class="rounded-full bg-amber-50 dark:bg-amber-500/15 text-amber-800 dark:text-amber-200 border border-amber-200/70 dark:border-amber-500/30 px-2 py-0.5 text-[10px] font-mono whitespace-nowrap"
                  >
                    {{ item.rpm_limit }} 条/分
                  </span>
                  <span
                    v-if="(item.daily_limit ?? 0) > 0"
                    class="rounded-full bg-sky-50 dark:bg-sky-500/15 text-sky-800 dark:text-sky-200 border border-sky-200/70 dark:border-sky-500/30 px-2 py-0.5 text-[10px] font-mono whitespace-nowrap"
                  >
                    今日 {{ item.usage?.today_requests ?? 0 }}/{{ item.daily_limit }}
                  </span>
                  <span
                    v-if="(item.total_limit ?? 0) > 0"
                    class="rounded-full bg-purple-50 dark:bg-purple-500/15 text-purple-800 dark:text-purple-200 border border-purple-200/70 dark:border-purple-500/30 px-2 py-0.5 text-[10px] font-mono whitespace-nowrap"
                  >
                    总计 {{ item.usage?.total_requests ?? 0 }}/{{ item.total_limit }}
                  </span>
                  <span
                    v-if="Object.keys(item.model_limits ?? {}).length > 0"
                    class="rounded-full bg-slate-100 dark:bg-slate-800 text-slate-700 dark:text-slate-300 border border-slate-200 dark:border-slate-700 px-2 py-0.5 text-[10px] font-medium whitespace-nowrap"
                  >
                    单模型限额 {{ Object.keys(item.model_limits ?? {}).length }} 项
                  </span>
                </template>
                <span
                  v-if="item.usage && (item.usage.today_requests > 0 || item.usage.total_requests > 0)"
                  class="text-[10px] text-slate-400 font-mono whitespace-nowrap"
                >
                  已用 {{ item.usage.today_requests }}次/日 · {{ item.usage.total_requests }}总
                </span>
              </div>
            </td>

            <!-- Expiry & Created At -->
            <td class="py-3.5 px-3 whitespace-nowrap">
              <div class="space-y-1">
                <div>
                  <span
                    v-if="expiryBadgeInfo(item.expires_at)"
                    :title="expiryBadgeInfo(item.expires_at)!.title"
                    :class="[
                      'inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold border',
                      expiryBadgeInfo(item.expires_at)!.urgent
                        ? 'bg-rose-50 dark:bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-200 dark:border-rose-500/30'
                        : 'bg-amber-50 dark:bg-amber-500/15 text-amber-800 dark:text-amber-200 border-amber-200/80 dark:border-amber-500/30',
                    ]"
                  >
                    <Clock class="w-2.5 h-2.5" />
                    {{ expiryBadgeInfo(item.expires_at)!.label }}
                  </span>
                  <span
                    v-else
                    class="inline-flex items-center rounded-full bg-slate-100 dark:bg-slate-800 text-slate-500 dark:text-slate-400 px-2 py-0.5 text-[10px]"
                  >
                    永不过期
                  </span>
                </div>
                <div class="text-[10px] text-gray-400 font-mono">
                  {{ item.created_at || '配置文件导入' }}
                </div>
                <div
                  v-if="item.created_by_ip"
                  class="flex items-center gap-1 text-[10px] text-slate-500 dark:text-slate-400 font-mono"
                  :title="`创建者 IP: ${item.created_by_ip}`"
                >
                  <span
                    v-if="creatorIpMeta(item.created_by_ip)"
                    :class="[
                      'inline-flex items-center rounded border px-1 py-0 text-[9px] font-sans font-medium leading-4',
                      creatorIpMeta(item.created_by_ip)!.cls,
                    ]"
                  >
                    {{ creatorIpMeta(item.created_by_ip)!.label }}
                  </span>
                  <span>{{ item.created_by_ip }}</span>
                </div>
                <div v-else class="text-[10px] text-slate-400/70">
                  创建IP: 未记录
                </div>
              </div>
            </td>

            <!-- Actions -->
            <td class="py-3.5 px-4 text-right whitespace-nowrap">
              <div class="inline-flex items-center gap-1">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-700 dark:text-slate-200 hover:border-brand-400 hover:text-brand-600 text-[11px] font-medium transition-colors cursor-pointer"
                  title="编辑该 Key 允许使用的模型、次数、每分钟频率与过期时间"
                  @click="openPolicyModal(item)"
                >
                  <Sliders class="w-3.5 h-3.5" />
                  <span>权限/限额</span>
                </button>
                <button
                  type="button"
                  class="text-gray-400 hover:text-rose-600 p-1.5 rounded-lg hover:bg-rose-50 dark:hover:bg-rose-500/10 transition-colors cursor-pointer"
                  title="删除 API Key"
                  @click="handleDeleteKey(item)"
                >
                  <Trash2 class="w-4 h-4" />
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- Single Create Modal -->
    <Modal
      v-model="createModalOpen"
      title="创建新 API Key"
      max-width="3xl"
    >
      <div class="space-y-4 text-xs">
        <div v-if="templates.length > 0" class="space-y-1.5">
          <label class="block font-semibold text-gray-700 dark:text-slate-200">
            套用配置模板 <span class="text-gray-400 font-normal">(可选)</span>
          </label>
          <select
            v-model="singleTemplateId"
            class="w-full px-3 py-2 bg-gray-50 dark:bg-slate-800 border border-gray-200 dark:border-slate-700 rounded-xl text-xs text-slate-900 dark:text-slate-100 outline-none focus:border-brand-500"
            @change="onSingleTemplateChange"
          >
            <option value="">不套用模板（下方手动设定）</option>
            <option v-for="tpl in templates" :key="tpl.id" :value="tpl.id">
              {{ tpl.name }}（{{ formatTemplateExpire(tpl) }}）
            </option>
          </select>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div class="space-y-1.5">
            <label class="block font-semibold text-gray-700 dark:text-slate-200">
              备注名称 / 标识
            </label>
            <input
              v-model="newKeyName"
              type="text"
              placeholder="例如: dev-client、朋友专用"
              class="w-full px-3.5 py-2.5 bg-gray-50 dark:bg-slate-800 border border-gray-200 dark:border-slate-700 rounded-xl text-xs text-slate-900 dark:text-slate-100 outline-none focus:bg-white dark:focus:bg-slate-900 focus:border-brand-500"
            >
          </div>

          <div class="space-y-1.5">
            <label class="block font-semibold text-gray-700 dark:text-slate-200">
              自定义密钥 <span class="text-gray-400 font-normal">(留空将自动生成)</span>
            </label>
            <input
              v-model="customKeyValue"
              type="text"
              placeholder="sk-..."
              class="w-full px-3.5 py-2.5 bg-gray-50 dark:bg-slate-800 border border-gray-200 dark:border-slate-700 rounded-xl text-xs font-mono text-slate-900 dark:text-slate-100 outline-none focus:bg-white dark:focus:bg-slate-900 focus:border-brand-500"
            >
          </div>
        </div>

        <!-- 过期时间 -->
        <div class="space-y-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-800/50 p-3.5">
          <div class="flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200">
            <Clock class="w-3.5 h-3.5 text-amber-600 dark:text-amber-400" />
            <span>过期时间（到期后自动停用）</span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-if="singleTemplateId"
              type="button"
              :class="[
                'px-2 py-1 rounded-lg border text-[11px] cursor-pointer',
                singleExpireMode === 'template'
                  ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300',
              ]"
              @click="singleExpireMode = 'template'"
            >
              沿用模板
            </button>
            <button
              type="button"
              :class="[
                'px-2 py-1 rounded-lg border text-[11px] cursor-pointer',
                singleExpireMode === 'never'
                  ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300',
              ]"
              @click="singleExpireMode = 'never'"
            >
              永不过期
            </button>
            <button
              type="button"
              :class="[
                'px-2 py-1 rounded-lg border text-[11px] cursor-pointer',
                singleExpireMode === 'duration'
                  ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300',
              ]"
              @click="singleExpireMode = 'duration'"
            >
              按有效时长
            </button>
            <button
              type="button"
              :class="[
                'px-2 py-1 rounded-lg border text-[11px] cursor-pointer',
                singleExpireMode === 'datetime'
                  ? 'border-brand-500 bg-brand-50 dark:bg-brand-500/20 text-brand-700 dark:text-brand-200 font-semibold'
                  : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300',
              ]"
              @click="singleExpireMode = 'datetime'"
            >
              指定截止时间
            </button>
          </div>

          <div v-if="singleExpireMode === 'duration'" class="flex flex-wrap items-center gap-2 pt-1">
            <input
              v-model.number="singleExpireVal"
              type="number"
              min="1"
              class="w-20 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 font-mono text-slate-900 dark:text-slate-100"
            >
            <select
              v-model="singleExpireUnit"
              class="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2 py-1 text-slate-900 dark:text-slate-100"
            >
              <option value="minutes">分钟后</option>
              <option value="hours">小时后</option>
              <option value="days">天后</option>
            </select>
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="singleExpireVal = 1; singleExpireUnit = 'hours'">1小时</button>
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="singleExpireVal = 1; singleExpireUnit = 'days'">1天</button>
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="singleExpireVal = 7; singleExpireUnit = 'days'">7天</button>
            <button type="button" class="px-2 py-1 rounded border border-slate-200 dark:border-slate-700 text-[10px] hover:border-brand-400 cursor-pointer" @click="singleExpireVal = 30; singleExpireUnit = 'days'">30天</button>
          </div>

          <div v-else-if="singleExpireMode === 'datetime'" class="pt-1">
            <input
              v-model="singleExpireDateTime"
              type="datetime-local"
              class="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-2.5 py-1.5 font-mono text-slate-900 dark:text-slate-100"
            >
          </div>
        </div>

        <!-- 不套模板时展示与批量创建/配置模板完全一致的完整权限与限额配置 -->
        <div v-if="!singleTemplateId" class="space-y-4">
          <label class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3.5 py-2.5 cursor-pointer">
            <span class="font-semibold text-slate-700 dark:text-slate-200">创建后立即启用此密钥</span>
            <input v-model="singleEnabled" type="checkbox" class="h-4 w-4 accent-brand-600">
          </label>

          <ApiKeyPolicyFields
            v-model:rpm-limit="singleRpm"
            v-model:daily-limit="singleDaily"
            v-model:total-limit="singleTotal"
            v-model:allowed-models="singleAllowedModels"
            v-model:model-limits="singleModelLimits"
          />
        </div>
      </div>

      <template #footer>
        <Button
          variant="ghost"
          size="sm"
          :disabled="creating"
          @click="createModalOpen = false"
        >
          取消
        </Button>
        <Button
          variant="primary"
          size="sm"
          :loading="creating"
          @click="handleCreateKey"
        >
          <ShieldCheck class="w-3.5 h-3.5" />
          <span>确认创建</span>
        </Button>
      </template>
    </Modal>

    <!-- Policy & Rate-Limit & Expiry Edit Modal -->
    <ApiKeyPolicyModal
      v-model="policyModalOpen"
      :item="editingPolicyKey"
      @saved="loadAll"
      @save-as-template="openNewTemplateModal($event)"
    />

    <!-- Template Create/Edit Modal -->
    <ApiKeyTemplateModal
      v-model="templateModalOpen"
      :template="editingTemplate"
      :initial-draft="templateDraft"
      @saved="loadAll"
    />

    <!-- Batch Create Modal -->
    <ApiKeyBatchCreateModal
      v-model="batchModalOpen"
      :templates="templates"
      :preselected-template-id="batchPreselectedTemplateId"
      @created="loadAll"
    />
  </div>
</template>
