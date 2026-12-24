<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { useToastStore } from '@/stores/toast.ts'
import type {
  ExperimentalRoutingAccount,
  ExperimentalRoutingConfig,
  ExperimentalRoutingModelOption,
} from '@/types/pool.ts'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import {
  Check,
  ChevronDown,
  ChevronUp,
  GitBranch,
  Info,
  RefreshCw,
  Save,
  Search,
  X,
} from 'lucide-vue-next'

const props = defineProps<{
  modelValue: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
  updated: [routing: ExperimentalRoutingConfig]
}>()

const toast = useToastStore()

const loading = ref(false)
const loaded = ref(false)
const refreshingModels = ref(false)
const saving = ref(false)
const modelSearch = ref('')
const chatOnly = ref(false)
const expandedAccountId = ref<string | null>(null)

const routing = ref<ExperimentalRoutingConfig>({
  enabled: false,
  prefer_free_for_unassigned: true,
  same_tier_failover: true,
  independent_model_quotas: true,
  account_models: {},
})
const accounts = ref<ExperimentalRoutingAccount[]>([])
const hiddenDisabledCount = ref(0)
const availableModels = ref<ExperimentalRoutingModelOption[]>([])

const enabledAccounts = computed(() => accounts.value.filter((a) => a.enabled))
const disabledAccountCount = computed(() =>
  Math.max(hiddenDisabledCount.value, accounts.value.length - enabledAccounts.value.length),
)

const filteredModels = computed(() => {
  const kw = modelSearch.value.trim().toLowerCase()
  return availableModels.value.filter((m) => {
    if (chatOnly.value && m.chat === false) return false
    if (!kw) return true
    return (
      m.id.toLowerCase().includes(kw) ||
      (m.displayName || '').toLowerCase().includes(kw)
    )
  })
})

function getAssigned(accountId: string): string[] {
  return routing.value.account_models[accountId] ?? []
}

function toggleModelForAccount(accountId: string, modelId: string) {
  const current = [...getAssigned(accountId)]
  const idx = current.indexOf(modelId)
  if (idx >= 0) {
    current.splice(idx, 1)
  } else {
    current.push(modelId)
  }
  const next = { ...routing.value.account_models }
  if (current.length > 0) {
    next[accountId] = current
  } else {
    delete next[accountId]
  }
  routing.value.account_models = next
}

function removeModelFromAccount(accountId: string, modelId: string) {
  const current = getAssigned(accountId).filter((m) => m !== modelId)
  const next = { ...routing.value.account_models }
  if (current.length > 0) {
    next[accountId] = current
  } else {
    delete next[accountId]
  }
  routing.value.account_models = next
}

function toggleAccountPicker(accountId: string) {
  expandedAccountId.value = expandedAccountId.value === accountId ? null : accountId
}

function tierBadgeClass(tier: string): string {
  const t = (tier || 'Free').toLowerCase()
  if (t.startsWith('ultra')) {
    return 'bg-purple-100 text-purple-900 border-purple-300 dark:bg-purple-500/20 dark:text-purple-200 dark:border-purple-500/45'
  }
  if (t === 'pro') {
    return 'bg-amber-100 text-amber-900 border-amber-400 dark:bg-amber-500/20 dark:text-amber-200 dark:border-amber-500/45'
  }
  if (t === 'plus') {
    return 'bg-sky-100 text-sky-900 border-sky-300 dark:bg-sky-500/20 dark:text-sky-200 dark:border-sky-500/45'
  }
  return 'bg-slate-200/80 text-slate-800 border-slate-300 dark:bg-slate-800 dark:text-slate-200 dark:border-slate-600'
}

function requiredTierLabel(tiers: string[]): string {
  if (!tiers || tiers.length === 0) return ''
  const lower = tiers.map((t) => t.toLowerCase())
  if (lower.includes('pro')) return 'Pro+'
  if (lower.some((t) => t.startsWith('ultra'))) return 'Ultra'
  if (lower.includes('plus')) return 'Plus+'
  return tiers[0] || ''
}

function todayUsageEntries(acc: ExperimentalRoutingAccount) {
  return Object.entries(acc.today_models || {})
    .filter(([, st]) => st && (st.requests > 0 || st.cooldown_remaining > 0))
    .slice(0, 6)
}

async function loadData(refreshModels = false, showToast = false) {
  if (refreshModels) {
    refreshingModels.value = true
  } else {
    loading.value = true
  }
  try {
    const res = await poolApi.experimentalRouting(refreshModels)
    // 若用户已在弹窗内打开过并点击「拉取最新模型」，只刷新模型列表与账号列表，
    // 绝不覆写 routing.value 以免冲掉尚未保存的开关和专号勾选！
    if (!refreshModels || !loaded.value) {
      routing.value = {
        enabled: Boolean(res.routing.enabled),
        prefer_free_for_unassigned: Boolean(res.routing.prefer_free_for_unassigned),
        same_tier_failover: Boolean(res.routing.same_tier_failover),
        independent_model_quotas: Boolean(res.routing.independent_model_quotas),
        account_models: { ...(res.routing.account_models || {}) },
      }
      loaded.value = true
      emit('updated', routing.value)
    }
    accounts.value = res.accounts || []
    hiddenDisabledCount.value = Number(res.hidden_disabled_count || 0)
    availableModels.value = res.available_models || []
    if (showToast) {
      toast.success(`已拉取 ${availableModels.value.length} 个模型本名（不含变体）`)
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '加载实验性切号配置失败')
  } finally {
    loading.value = false
    refreshingModels.value = false
  }
}

async function saveConfig() {
  if (!loaded.value) {
    toast.error('实验性切号配置尚未加载成功，已阻止保存以防默认值覆盖原设置，请重新打开或重试加载')
    return
  }
  saving.value = true
  try {
    const res = await poolApi.updateExperimentalRouting({
      enabled: routing.value.enabled,
      prefer_free_for_unassigned: routing.value.prefer_free_for_unassigned,
      same_tier_failover: routing.value.same_tier_failover,
      independent_model_quotas: routing.value.independent_model_quotas,
      account_models: routing.value.account_models,
    })
    routing.value = {
      enabled: Boolean(res.routing.enabled),
      prefer_free_for_unassigned: Boolean(res.routing.prefer_free_for_unassigned),
      same_tier_failover: Boolean(res.routing.same_tier_failover),
      independent_model_quotas: Boolean(res.routing.independent_model_quotas),
      account_models: { ...(res.routing.account_models || {}) },
    }
    emit('updated', routing.value)
    toast.success(
      routing.value.enabled
        ? '实验性智能切号已开启并立即生效'
        : '配置已保存（开关已关闭，恢复原有调度）',
    )
    emit('update:modelValue', false)
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存实验性切号配置失败')
  } finally {
    saving.value = false
  }
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      loaded.value = false
      void loadData(false, false)
    }
  },
)
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="实验性智能切号与模型专号路由"
    max-width="4xl"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <!-- 顶部总开关（胶囊滑动开关） -->
      <div
        class="rounded-xl border p-4 transition-colors"
        :class="
          routing.enabled
            ? 'bg-emerald-50 border-emerald-400 dark:bg-emerald-500/15 dark:border-emerald-500/45'
            : 'bg-slate-100/80 border-slate-300 dark:bg-slate-800/85 dark:border-slate-700'
        "
      >
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="flex items-center gap-2.5">
            <GitBranch
              class="w-4 h-4 shrink-0"
              :class="routing.enabled ? 'text-emerald-700 dark:text-emerald-400' : 'text-slate-700 dark:text-slate-300'"
            />
            <div>
              <div class="flex items-center gap-2">
                <span class="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  启用实验性智能切号
                </span>
                <span
                  class="px-2 py-0.5 rounded-full text-[11px] font-semibold border"
                  :class="
                    routing.enabled
                      ? 'bg-emerald-100 text-emerald-900 border-emerald-400 dark:bg-emerald-500/25 dark:text-emerald-200 dark:border-emerald-500/45'
                      : 'bg-amber-100 text-amber-900 border-amber-400 dark:bg-amber-500/20 dark:text-amber-200 dark:border-amber-500/40'
                  "
                >
                  {{ routing.enabled ? '运行中' : '实验性 · 默认关闭' }}
                </span>
              </div>
              <p class="text-xs text-slate-700 dark:text-slate-300 mt-0.5">
                关闭时完全沿用原有黏性切号；开启后按下方专号、同级兜底与 Free 优先规则自动选号。
              </p>
            </div>
          </div>

          <button
            type="button"
            role="switch"
            :aria-checked="routing.enabled"
            class="relative inline-flex h-6 w-11 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 focus:outline-none"
            :class="routing.enabled ? 'bg-emerald-600 dark:bg-emerald-500' : 'bg-slate-400 dark:bg-slate-600'"
            @click="routing.enabled = !routing.enabled"
          >
            <span
              class="pointer-events-none inline-block h-5 w-5 transform rounded-full bg-white shadow-sm transition duration-200"
              :class="routing.enabled ? 'translate-x-5' : 'translate-x-0'"
            />
          </button>
        </div>
      </div>

      <!-- 切号逻辑说明 + 3 项子开关 -->
      <div class="rounded-xl border border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/70 p-4 space-y-3">
        <div class="flex items-center gap-1.5 text-xs font-semibold text-slate-900 dark:text-slate-100">
          <Info class="w-3.5 h-3.5 text-brand-600 dark:text-brand-400" />
          <span>切号逻辑说明</span>
        </div>

        <ol class="space-y-1.5 text-xs leading-relaxed text-slate-700 dark:text-slate-200 list-decimal pl-4">
          <li>
            <strong class="text-slate-900 dark:text-white">专号优先（支持多号指定同一模型）：</strong>
            给账号指定模型本名（如给 1pro 指定 <code class="px-1.5 py-0.5 rounded bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100 font-mono text-[11px]">gemini-4-neon</code>、<code class="px-1.5 py-0.5 rounded bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100 font-mono text-[11px]">gemini-4-argon</code>），请求这些模型优先走对应专号。
          </li>
          <li>
            <strong class="text-slate-900 dark:text-white">专号用完自动切同级订阅：</strong>
            专号在该模型上额度耗尽或 429 时，自动切到同级别备用号（如 1pro → 4pro），不会连坐同号其他模型。
          </li>
          <li>
            <strong class="text-slate-900 dark:text-white">未指定模型优先 Free 并保护专号：</strong>
            Free 可用模型先用 2free 用完再切 3free；Pro 专属未指定模型（如 3.6f）优先切未设专号的备用 Pro（如 4pro）。
          </li>
          <li>
            <strong class="text-slate-900 dark:text-white">单 Pro / 单号兜底：</strong>
            池里只有 1 个 Pro 或只有 1 个账号时自动兜底使用自己，绝不报无号可用。
          </li>
        </ol>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-2.5 pt-1">
          <button
            type="button"
            class="flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-left transition-colors cursor-pointer bg-white dark:bg-slate-900/90 border-slate-300 dark:border-slate-700 hover:border-brand-400 dark:hover:border-brand-400"
            @click="routing.prefer_free_for_unassigned = !routing.prefer_free_for_unassigned"
          >
            <div class="min-w-0">
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">未指定优先 Free</div>
              <div class="text-[11px] text-slate-600 dark:text-slate-300">保护已设专号的账号</div>
            </div>
            <span
              class="relative inline-flex h-4 w-7 shrink-0 rounded-full transition-colors"
              :class="routing.prefer_free_for_unassigned ? 'bg-brand-600 dark:bg-brand-500' : 'bg-slate-400 dark:bg-slate-600'"
            >
              <span
                class="inline-block h-3 w-3 mt-0.5 rounded-full bg-white transition-transform"
                :class="routing.prefer_free_for_unassigned ? 'translate-x-3.5' : 'translate-x-0.5'"
              />
            </span>
          </button>

          <button
            type="button"
            class="flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-left transition-colors cursor-pointer bg-white dark:bg-slate-900/90 border-slate-300 dark:border-slate-700 hover:border-brand-400 dark:hover:border-brand-400"
            @click="routing.same_tier_failover = !routing.same_tier_failover"
          >
            <div class="min-w-0">
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">耗尽切同级订阅</div>
              <div class="text-[11px] text-slate-600 dark:text-slate-300">如 1pro 耗尽切 4pro</div>
            </div>
            <span
              class="relative inline-flex h-4 w-7 shrink-0 rounded-full transition-colors"
              :class="routing.same_tier_failover ? 'bg-brand-600 dark:bg-brand-500' : 'bg-slate-400 dark:bg-slate-600'"
            >
              <span
                class="inline-block h-3 w-3 mt-0.5 rounded-full bg-white transition-transform"
                :class="routing.same_tier_failover ? 'translate-x-3.5' : 'translate-x-0.5'"
              />
            </span>
          </button>

          <button
            type="button"
            class="flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-left transition-colors cursor-pointer bg-white dark:bg-slate-900/90 border-slate-300 dark:border-slate-700 hover:border-brand-400 dark:hover:border-brand-400"
            @click="routing.independent_model_quotas = !routing.independent_model_quotas"
          >
            <div class="min-w-0">
              <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">按模型独立统计</div>
              <div class="text-[11px] text-slate-600 dark:text-slate-300">单模型 429 不连坐</div>
            </div>
            <span
              class="relative inline-flex h-4 w-7 shrink-0 rounded-full transition-colors"
              :class="routing.independent_model_quotas ? 'bg-brand-600 dark:bg-brand-500' : 'bg-slate-400 dark:bg-slate-600'"
            >
              <span
                class="inline-block h-3 w-3 mt-0.5 rounded-full bg-white transition-transform"
                :class="routing.independent_model_quotas ? 'translate-x-3.5' : 'translate-x-0.5'"
              />
            </span>
          </button>
        </div>
      </div>

      <!-- 模型本名拉取工具条 -->
      <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
        <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">
          账号专号模型分配
          <span class="font-normal text-xs text-slate-600 dark:text-slate-300 ml-1">
            （仅显示已开启的 {{ enabledAccounts.length }} 个账号{{ disabledAccountCount > 0 ? `，已隐藏 ${disabledAccountCount} 个未开启账号` : '' }} · 点选模型本名即可）
          </span>
        </div>

        <div class="flex items-center gap-2 flex-wrap">
          <div class="relative">
            <Search class="w-3.5 h-3.5 text-slate-500 dark:text-slate-400 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
            <input
              v-model="modelSearch"
              type="text"
              placeholder="筛选模型本名..."
              class="w-40 pl-7 pr-2.5 py-1 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 text-xs font-mono text-slate-900 dark:text-slate-100 placeholder:text-slate-500 dark:placeholder:text-slate-400"
            >
          </div>

          <label class="inline-flex items-center gap-1.5 text-xs text-slate-700 dark:text-slate-200 cursor-pointer">
            <input v-model="chatOnly" type="checkbox" class="h-3.5 w-3.5 accent-brand-600">
            <span>只看对话模型</span>
          </label>

          <Button
            variant="outline"
            size="sm"
            :loading="refreshingModels"
            @click="loadData(true, true)"
          >
            <RefreshCw class="w-3.5 h-3.5" />
            <span>拉取最新模型 ({{ availableModels.length }})</span>
          </Button>
        </div>
      </div>

      <!-- 账号清单 -->
      <div v-if="loading" class="py-10 text-center text-xs text-slate-700 dark:text-slate-300">
        正在加载账号与模型本名列表...
      </div>

      <div
        v-else-if="enabledAccounts.length === 0"
        class="rounded-xl border border-dashed border-slate-300 dark:border-slate-600 p-8 text-center text-xs text-slate-700 dark:text-slate-300"
      >
        当前没有已开启的账号，请先在号池里打开至少一个账号的开关。
      </div>

      <div v-else class="space-y-2.5">
        <div
          v-for="acc in enabledAccounts"
          :key="acc.id"
          class="rounded-xl border border-slate-300 bg-white dark:border-slate-700 dark:bg-slate-900/95 p-3.5 space-y-2.5 transition-colors"
        >
          <!-- 账号头 -->
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2 text-xs">
              <span class="px-2 py-0.5 rounded-full text-[11px] font-mono font-bold bg-slate-200 text-slate-800 dark:bg-slate-700 dark:text-slate-100">
                u/{{ acc.auth_user }}
              </span>
              <span
                class="px-2 py-0.5 rounded-full border text-[11px] font-mono font-semibold"
                :class="tierBadgeClass(acc.tier)"
              >
                {{ acc.tier || 'Free' }}
              </span>
              <span class="font-semibold text-slate-900 dark:text-slate-100">
                {{ acc.email || acc.name || acc.id }}
              </span>
              <span
                v-if="acc.email && acc.name && acc.name !== acc.email"
                class="text-xs text-slate-600 dark:text-slate-300"
              >
                {{ acc.name }}
              </span>
              <span
                v-if="getAssigned(acc.id).length > 0"
                class="px-2 py-0.5 rounded-full bg-brand-100 text-brand-900 border border-brand-300 dark:bg-brand-500/25 dark:text-brand-200 dark:border-brand-500/45 text-[11px] font-semibold"
              >
                专号 · {{ getAssigned(acc.id).length }} 个模型
              </span>
              <span
                v-else
                class="px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-900 border border-emerald-300 dark:bg-emerald-500/20 dark:text-emerald-200 dark:border-emerald-500/40 text-[11px] font-medium"
              >
                通用 / 同级备用号
              </span>
            </div>

            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer"
              :class="
                expandedAccountId === acc.id
                  ? 'bg-brand-600 text-white border-brand-600'
                  : 'bg-white dark:bg-slate-800 text-slate-800 dark:text-slate-100 border-slate-300 dark:border-slate-600 hover:border-brand-500 dark:hover:border-brand-400'
              "
              @click="toggleAccountPicker(acc.id)"
            >
              <span>{{ expandedAccountId === acc.id ? '收起模型列表' : '选择专号模型' }}</span>
              <ChevronUp v-if="expandedAccountId === acc.id" class="w-3.5 h-3.5" />
              <ChevronDown v-else class="w-3.5 h-3.5" />
            </button>
          </div>

          <!-- 已选模型标签 -->
          <div class="flex flex-wrap items-center gap-1.5">
            <span
              v-for="mid in getAssigned(acc.id)"
              :key="mid"
              class="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full bg-brand-600 text-white font-mono text-xs"
            >
              <span>{{ mid }}</span>
              <button
                type="button"
                class="hover:text-amber-200 cursor-pointer"
                title="移除此模型"
                @click="removeModelFromAccount(acc.id, mid)"
              >
                <X class="w-3 h-3" />
              </button>
            </span>
            <span
              v-if="getAssigned(acc.id).length === 0"
              class="text-xs text-slate-600 dark:text-slate-300"
            >
              未指定专号模型（将按订阅等级承接未指定模型，或在同级专号耗尽时顶上）
            </span>
          </div>

          <!-- 可点选的拉取模型本名列表（展开时显示，免手填） -->
          <div
            v-if="expandedAccountId === acc.id"
            class="rounded-lg border border-slate-300 dark:border-slate-600 bg-slate-50 dark:bg-slate-950/80 p-3 space-y-2"
          >
            <div class="flex items-center justify-between text-xs text-slate-700 dark:text-slate-300">
              <span>点击下方模型本名直接加入/取消（仅展示本名，无变体）：</span>
              <span class="font-mono font-semibold">{{ filteredModels.length }} 个可选</span>
            </div>

            <div
              v-if="filteredModels.length === 0"
              class="py-4 text-center text-xs text-slate-600 dark:text-slate-300"
            >
              暂未匹配到模型，可点击右上角「拉取最新模型」刷新上游模型列表。
            </div>

            <div v-else class="flex flex-wrap gap-1.5 max-h-52 overflow-y-auto pr-1">
              <button
                v-for="m in filteredModels"
                :key="m.id"
                type="button"
                class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border font-mono text-xs transition-all cursor-pointer"
                :class="
                  getAssigned(acc.id).includes(m.id)
                    ? 'bg-brand-600 text-white border-brand-600 shadow-2xs'
                    : 'bg-white dark:bg-slate-800 text-slate-800 dark:text-slate-100 border-slate-300 dark:border-slate-600 hover:border-brand-500 dark:hover:border-brand-400'
                "
                :title="m.displayName"
                @click="toggleModelForAccount(acc.id, m.id)"
              >
                <Check v-if="getAssigned(acc.id).includes(m.id)" class="w-3 h-3 shrink-0" />
                <span>{{ m.id }}</span>
                <span
                  v-if="requiredTierLabel(m.required_tiers)"
                  class="px-1.5 py-0.5 rounded text-[10px] font-sans font-semibold border"
                  :class="
                    getAssigned(acc.id).includes(m.id)
                      ? 'bg-white/20 text-white border-white/30'
                      : 'bg-amber-100 text-amber-900 border-amber-300 dark:bg-amber-500/20 dark:text-amber-200 dark:border-amber-500/40'
                  "
                >
                  {{ requiredTierLabel(m.required_tiers) }}
                </span>
              </button>
            </div>
          </div>

          <!-- 今日按模型独立统计 -->
          <div
            v-if="todayUsageEntries(acc).length > 0"
            class="flex flex-wrap items-center gap-1.5 pt-2 border-t border-slate-200 dark:border-slate-700 text-[11px] font-mono"
          >
            <span class="font-sans text-slate-600 dark:text-slate-300">今日独立统计：</span>
            <span
              v-for="[mKey, st] in todayUsageEntries(acc)"
              :key="mKey"
              class="px-2 py-0.5 rounded border"
              :class="
                st.cooldown_remaining > 0
                  ? 'bg-rose-100 text-rose-900 border-rose-300 dark:bg-rose-500/20 dark:text-rose-200 dark:border-rose-500/40'
                  : st.quota_used_percent >= 100
                    ? 'bg-amber-100 text-amber-900 border-amber-300 dark:bg-amber-500/20 dark:text-amber-200 dark:border-amber-500/40'
                    : 'bg-slate-100 text-slate-800 border-slate-300 dark:bg-slate-800 dark:text-slate-200 dark:border-slate-600'
              "
            >
              {{ mKey }}: {{ st.requests }}/{{ st.configured_quota }}
              <template v-if="st.cooldown_remaining > 0"> · 冷却 {{ st.cooldown_remaining }}s</template>
            </span>
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <Button variant="outline" size="sm" @click="emit('update:modelValue', false)">
        取消
      </Button>
      <Button variant="primary" size="sm" :loading="saving" :disabled="!loaded || loading" @click="saveConfig">
        <Save class="w-3.5 h-3.5" />
        <span>{{ loaded ? '保存切号配置' : '配置未加载' }}</span>
      </Button>
    </template>
  </Modal>
</template>
