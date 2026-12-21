<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { Sliders, Plus, Trash2, Search, Check, Gauge } from 'lucide-vue-next'
import Button from '@/components/ui/Button.vue'
import { poolApi } from '@/api/pool.ts'
import type { ApiKeyModelLimit } from '@/types'

const rpmLimit = defineModel<number>('rpmLimit', { default: 0 })
const dailyLimit = defineModel<number>('dailyLimit', { default: 0 })
const totalLimit = defineModel<number>('totalLimit', { default: 0 })
const allowedModels = defineModel<string[]>('allowedModels', { default: () => [] })
const modelLimits = defineModel<Record<string, ApiKeyModelLimit>>('modelLimits', {
  default: () => ({}),
})

const loadingModels = ref(false)
const availableModels = ref<string[]>([])
const modelSearch = ref('')
const customModelInput = ref('')
const selectedLimitModel = ref('')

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

onMounted(() => {
  void fetchBaseModels()
})

const allCandidateModels = computed(() => {
  const set = new Set<string>([
    ...availableModels.value,
    ...(allowedModels.value ?? []),
    ...Object.keys(modelLimits.value ?? {}),
  ])
  return Array.from(set).sort()
})

const filteredCandidateModels = computed(() => {
  const kw = modelSearch.value.trim().toLowerCase()
  if (!kw) return allCandidateModels.value
  return allCandidateModels.value.filter((m) => m.toLowerCase().includes(kw))
})

const unconfiguredLimitModels = computed(() =>
  allCandidateModels.value.filter((m) => !(m in (modelLimits.value ?? {}))),
)

function toggleAllowedModel(modelId: string) {
  const next = [...(allowedModels.value ?? [])]
  const idx = next.indexOf(modelId)
  if (idx >= 0) next.splice(idx, 1)
  else next.push(modelId)
  allowedModels.value = next
}

function addCustomAllowedModel() {
  const raw = customModelInput.value.trim().replace(/^models\//, '')
  if (!raw) return
  if (!allowedModels.value.includes(raw)) {
    allowedModels.value = [...allowedModels.value, raw]
  }
  if (!availableModels.value.includes(raw)) {
    availableModels.value = [...availableModels.value, raw]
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
    modelLimits.value = {
      ...modelLimits.value,
      [target]: { rpm_limit: 0, daily_limit: 0, total_limit: 0 },
    }
  }
  selectedLimitModel.value = ''
}

function removeModelLimitRow(modelId: string) {
  const next = { ...modelLimits.value }
  delete next[modelId]
  modelLimits.value = next
}
</script>

<template>
  <div class="space-y-4 text-xs">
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
            v-model.number="rpmLimit"
            type="number"
            min="0"
            class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <span class="block text-[10px] text-slate-400">0 = 不限制；超过返回 429</span>
        </label>
        <label class="space-y-1">
          <span class="block text-slate-600 dark:text-slate-300 font-medium">每日最多可用次数</span>
          <input
            v-model.number="dailyLimit"
            type="number"
            min="0"
            class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <span class="block text-[10px] text-slate-400">0 = 不限制；每日定时重置</span>
        </label>
        <label class="space-y-1">
          <span class="block text-slate-600 dark:text-slate-300 font-medium">累计总可用次数</span>
          <input
            v-model.number="totalLimit"
            type="number"
            min="0"
            class="w-full rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-1.5 font-mono text-slate-900 dark:text-slate-100"
          >
          <span class="block text-[10px] text-slate-400">0 = 不限制；重启后仍保留</span>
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
            不勾选任何模型表示允许全部模型；勾选后仅允许所选模型（自动涵盖对应变体，拉取模型列表也会同步过滤）。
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
        <div
          v-if="filteredCandidateModels.length === 0"
          class="text-[11px] text-slate-400 px-1 py-1"
        >
          无匹配模型，可在上方手动输入模型名添加
        </div>
      </div>
    </div>

    <!-- 单模型独立限额 -->
    <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-white dark:bg-slate-900/40 p-4 space-y-3">
      <div>
        <div class="flex items-center gap-1.5 font-semibold text-slate-800 dark:text-slate-100">
          <Sliders class="w-3.5 h-3.5 text-brand-600 dark:text-brand-400" />
          <span>单模型独立限额（可选，未添加的模型默认不限制）</span>
        </div>
        <p class="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
          可单独给某个模型限制「每分钟几条 / 每天几次 / 总共几次」（某项填 0 表示该项不限）。
        </p>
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
        class="rounded-lg border border-dashed border-slate-200 dark:border-slate-700 py-2.5 text-center text-[11px] text-slate-400"
      >
        暂未配置单模型独立限额（全部模型按全局规则放行）
      </div>

      <div
        v-else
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
</template>
