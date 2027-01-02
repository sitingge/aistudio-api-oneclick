<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import type { ModelDailyDetail } from '@/types/rotation.ts'
import { formatDate, formatTokenCount } from '@/utils/format.ts'
import { Flame, RotateCcw, Brain, Database, Eye, EyeOff, Check } from 'lucide-vue-next'

const props = defineProps<{
  account: AccountWithStats
}>()

const emit = defineEmits<{
  clearModel: [model: string]
}>()

const STORAGE_PINNED_MODEL_KEY = 'aistudio_quota_focus_model'
const STORAGE_SHOW_ALL_KEY = 'aistudio_quota_show_other_models'

const pinnedModel = ref<string>(readLocalStorage(STORAGE_PINNED_MODEL_KEY, ''))
const showOtherModels = ref<boolean>(readLocalStorage(STORAGE_SHOW_ALL_KEY, '1') !== '0')

function readLocalStorage(key: string, fallback: string): string {
  try {
    return localStorage.getItem(key) ?? fallback
  } catch {
    return fallback
  }
}

watch(pinnedModel, (val) => {
  try {
    localStorage.setItem(STORAGE_PINNED_MODEL_KEY, val)
  } catch {
    // ignore
  }
})

watch(showOtherModels, (val) => {
  try {
    localStorage.setItem(STORAGE_SHOW_ALL_KEY, val ? '1' : '0')
  } catch {
    // ignore
  }
})

function getModelDetail(modelKey: string): ModelDailyDetail | null {
  const today = props.account.today_models || {}
  return today[modelKey] || null
}

const modelEntries = computed(() => {
  const reqs = props.account.model_requests || {}
  const keys = new Set<string>([
    ...Object.keys(reqs),
    ...Object.keys(props.account.today_models || {}),
  ])
  const list = Array.from(keys).map((key) => {
    const detail = getModelDetail(key)
    const count = Number(reqs[key] ?? detail?.requests ?? 0)
    const configuredQuota = detail?.configured_quota || props.account.tier_default_limit || 50
    const remaining = Math.max(0, configuredQuota - count)
    const cooldown = props.account.model_cooldowns?.[key] || detail?.cooldown_remaining || 0
    const usedPct = detail?.quota_used_percent ?? Math.min(100, (count / Math.max(1, configuredQuota)) * 100)
    const remainPct = Math.max(0, Math.min(100, 100 - usedPct))
    return {
      key,
      label: key.replace(/^models\//, ''),
      count,
      configuredQuota,
      remaining,
      usedPct,
      remainPct,
      cooldown,
      drip: Boolean(props.account.model_drip_mode?.[key] ?? detail?.drip_mode),
      rateLimited: Number(props.account.model_rate_limited?.[key] ?? detail?.rate_limited ?? 0),
      detail,
    }
  })

  // 记住的焦点模型排第一，其余按今日调用次数降序
  list.sort((a, b) => {
    if (pinnedModel.value && a.key === pinnedModel.value) return -1
    if (pinnedModel.value && b.key === pinnedModel.value) return 1
    if (b.count !== a.count) return b.count - a.count
    return a.label.localeCompare(b.label)
  })
  return list
})

const visibleEntries = computed(() => {
  if (showOtherModels.value || !pinnedModel.value) return modelEntries.value
  const matched = modelEntries.value.filter((item) => item.key === pinnedModel.value)
  return matched.length ? matched : modelEntries.value
})

const hiddenCount = computed(() => Math.max(0, modelEntries.value.length - visibleEntries.value.length))

function togglePin(key: string) {
  pinnedModel.value = pinnedModel.value === key ? '' : key
}

function fmtCooldown(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  if (s < 60) return `${s}s`
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const rem = s % 60
  if (h > 0) return m > 0 ? `${h}h${m}m` : `${h}h`
  return rem > 0 ? `${m}m${rem}s` : `${m}m`
}

function limitBadgeOf(detail: ModelDailyDetail | null): string {
  return detail?.last_limit_badge || '429'
}

function limitTooltipOf(detail: ModelDailyDetail | null): string {
  const parts = ['点击重置该模型锁定']
  if (detail?.last_limit_badge) parts.push(`类型: ${detail.last_limit_badge}`)
  if (detail?.last_limit_reason) parts.push(detail.last_limit_reason)
  return parts.join(' · ')
}
</script>

<template>
  <div class="mt-3 pt-3 border-t border-slate-100 space-y-2.5 bg-slate-50/70 p-3.5 rounded-xl">
    <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] font-semibold text-slate-700">
      <div class="flex items-center gap-2">
        <span class="flex items-center gap-1.5">
          <Flame class="w-3.5 h-3.5 text-amber-500" />
          <span>今日模型余量明细</span>
        </span>
        <span class="rounded-full bg-white px-2 py-0.5 text-[10px] font-mono text-slate-500 border border-slate-200/80">
          {{ modelEntries.length }} 个模型
        </span>
      </div>

      <div class="flex items-center gap-2 font-normal">
        <button
          v-if="modelEntries.length > 1 && pinnedModel"
          type="button"
          class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-0.5 text-[10px] font-medium text-slate-600 hover:border-brand-300 hover:text-brand-700 transition-colors cursor-pointer"
          @click="showOtherModels = !showOtherModels"
        >
          <Eye v-if="!showOtherModels" class="w-3 h-3" />
          <EyeOff v-else class="w-3 h-3" />
          <span>{{ showOtherModels ? '仅看焦点模型' : `展开其余 ${hiddenCount} 个模型` }}</span>
        </button>
        <span class="text-slate-400 font-mono text-[10px]">
          最后调用: {{ formatDate(account.last_used) }}
        </span>
      </div>
    </div>

    <!-- 一条一条的列表布局 -->
    <div
      v-if="visibleEntries.length"
      class="divide-y divide-slate-200/70 rounded-xl border border-slate-200/80 bg-white overflow-hidden"
    >
      <div
        v-for="item in visibleEntries"
        :key="item.key"
        class="px-3 py-2.5 flex flex-col sm:flex-row sm:items-center gap-2 sm:gap-3 text-xs transition-colors hover:bg-slate-50/70"
        :class="pinnedModel === item.key ? 'bg-brand-50/30' : ''"
      >
        <!-- 模型名 + 设为默认关注 -->
        <div class="flex items-center gap-2 sm:w-48 shrink-0 min-w-0">
          <button
            type="button"
            class="shrink-0 w-4 h-4 rounded border flex items-center justify-center transition-colors cursor-pointer"
            :class="pinnedModel === item.key
              ? 'bg-brand-500 border-brand-500 text-white'
              : 'border-slate-300 bg-white text-transparent hover:border-brand-400'"
            :title="pinnedModel === item.key ? '取消置顶记忆' : '记住此模型为优先余量'"
            @click="togglePin(item.key)"
          >
            <Check class="w-2.5 h-2.5" />
          </button>
          <span
            class="font-mono font-semibold text-slate-800 truncate text-[11px]"
            :title="item.label"
          >
            {{ item.label }}
          </span>
        </div>

        <!-- 余量进度条（剩余占比） -->
        <div class="flex-1 min-w-0 space-y-1">
          <div class="h-2 w-full rounded-full bg-slate-100 overflow-hidden">
            <div
              class="h-full rounded-full transition-all duration-300"
              :class="[
                item.cooldown > 0 || item.remainPct <= 0
                  ? 'bg-rose-400'
                  : item.remainPct <= 25
                    ? 'bg-amber-400'
                    : 'bg-emerald-500',
              ]"
              :style="{ width: `${item.cooldown > 0 ? 0 : Math.max(4, Math.round(item.remainPct))}%` }"
            />
          </div>
          <div
            v-if="item.detail && (item.detail.configured_token_quota || item.detail.reasoning_tokens > 0 || item.detail.cached_tokens > 0)"
            class="flex items-center gap-2 flex-wrap font-mono text-[10px] text-slate-400"
          >
            <span v-if="item.detail.configured_token_quota">
              Token {{ formatTokenCount(item.detail.total_tokens) }} / {{ formatTokenCount(item.detail.configured_token_quota) }}
            </span>
            <span
              v-else-if="item.detail.total_tokens > 0"
            >
              Token {{ formatTokenCount(item.detail.total_tokens) }}
            </span>
            <span
              v-if="item.detail.reasoning_tokens > 0"
              class="inline-flex items-center gap-0.5 text-purple-600"
            >
              <Brain class="w-2.5 h-2.5" />{{ item.detail.reasoning_tokens.toLocaleString() }}
            </span>
            <span
              v-if="item.detail.cached_tokens > 0"
              class="inline-flex items-center gap-0.5 text-teal-600"
            >
              <Database class="w-2.5 h-2.5" />{{ item.detail.cached_tokens.toLocaleString() }}
            </span>
          </div>
        </div>

        <!-- 剩余次数 + 状态徽章 -->
        <div class="flex items-center justify-between sm:justify-end gap-2.5 shrink-0 font-mono text-[11px]">
          <span class="text-slate-600">
            余 <b class="text-slate-900">{{ item.remaining }}</b>/{{ item.configuredQuota }}
            <span class="text-slate-400 text-[10px] ml-1">(已用 {{ item.count }})</span>
          </span>

          <button
            v-if="item.cooldown > 0"
            type="button"
            class="px-2 py-0.5 rounded-md text-[10px] font-medium bg-rose-50 text-rose-700 hover:bg-rose-100 border border-rose-200 cursor-pointer flex items-center gap-1"
            :title="limitTooltipOf(item.detail)"
            @click="emit('clearModel', item.key)"
          >
            <RotateCcw class="w-2.5 h-2.5" />
            <span>{{ limitBadgeOf(item.detail) }} ({{ fmtCooldown(item.cooldown) }})</span>
          </button>
          <span
            v-else-if="item.drip"
            class="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-sky-50 text-sky-700 border border-sky-200"
          >
            滴灌
          </span>
          <span
            v-else-if="item.rateLimited > 0"
            class="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-amber-50 text-amber-700 border border-amber-200"
          >
            429×{{ item.rateLimited }}
          </span>
          <span
            v-else
            class="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200"
          >
            余 {{ Math.round(item.remainPct) }}%
          </span>
        </div>
      </div>
    </div>

    <div
      v-else
      class="text-[11px] text-slate-400 italic py-1"
    >
      今日暂无模型调用记录
    </div>
  </div>
</template>
