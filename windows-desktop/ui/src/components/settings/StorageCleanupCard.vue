<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { StorageCategoryItem, StorageInspectResponse } from '@/types/system.ts'
import Button from '@/components/ui/Button.vue'
import {
  CheckCircle2,
  HardDrive,
  RefreshCw,
  ShieldCheck,
  Trash2,
} from 'lucide-vue-next'

const toast = useToastStore()

const loading = ref(false)
const cleaning = ref(false)
const data = ref<StorageInspectResponse | null>(null)
const selectedIds = ref<string[]>([])
const lastCleanupSummary = ref<string>('')
const lastWarnings = ref<string[]>([])

const visibleCategories = computed(() =>
  (data.value?.categories || []).filter((c) => c.id !== 'linux_desktop_cache'),
)

const selectedBytes = computed(() => {
  const pick = new Set(selectedIds.value)
  return visibleCategories.value
    .filter((c) => pick.has(c.id))
    .reduce((acc, c) => acc + c.bytes, 0)
})

function categoryDescription(cat: StorageCategoryItem): string {
  if (cat.id === 'stale_signer_backups') {
    return '历史重编或更新残留的 waa-signer *.old 备份文件（不会触碰正在使用的 waa-signer.exe）。'
  }
  return cat.description
}

function formatBytes(n: number): string {
  let val = Math.max(0, Number(n) || 0)
  for (const unit of ['B', 'KB', 'MB', 'GB', 'TB']) {
    if (val < 1024 || unit === 'TB') {
      return unit === 'B' ? `${Math.round(val)} B` : `${val.toFixed(2)} ${unit}`
    }
    val /= 1024
  }
  return `${val.toFixed(2)} TB`
}

async function loadStorage(showToast = false) {
  loading.value = true
  try {
    const res = await systemApi.inspectStorage()
    data.value = res
    // 默认勾选所有有占用的安全推荐项；全为 0 时保持勾选推荐项方便用户了解覆盖范围
    const winCategories = res.categories.filter((c) => c.id !== 'linux_desktop_cache')
    const nonZeroRecommended = winCategories
      .filter((c) => c.recommended && c.bytes > 0)
      .map((c) => c.id)
    selectedIds.value = nonZeroRecommended.length
      ? nonZeroRecommended
      : winCategories.filter((c) => c.recommended).map((c) => c.id)
    if (showToast) {
      toast.success(`存储统计已刷新（总计 ${res.total_size_text}，可回收 ${res.reclaimable_size_text}）`)
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '获取存储占用失败'
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

function toggleCategory(id: string) {
  if (selectedIds.value.includes(id)) {
    selectedIds.value = selectedIds.value.filter((x) => x !== id)
  } else {
    selectedIds.value = [...selectedIds.value, id]
  }
}

async function handleCleanup() {
  if (!selectedIds.value.length) {
    toast.info('请先至少勾选一项要清理的内容')
    return
  }
  cleaning.value = true
  lastWarnings.value = []
  try {
    const res = await systemApi.cleanupStorage(selectedIds.value)
    data.value = res.storage
    lastWarnings.value = res.warnings || []
    if (res.freed_bytes > 0 || res.deleted_items > 0) {
      const msg = `已释放 ${res.freed_text}（共清理 ${res.deleted_items} 项），账号凭据与配置完好无损`
      lastCleanupSummary.value = msg
      toast.success(msg)
    } else {
      const msg = '当前勾选的分类已很干净，无需额外清理'
      lastCleanupSummary.value = msg
      toast.info(msg)
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '存储清理失败'
    toast.error(msg)
  } finally {
    cleaning.value = false
  }
}

onMounted(() => {
  void loadStorage(false)
})
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl p-6 shadow-xs space-y-5">
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-gray-100 pb-4">
      <div class="flex items-center gap-2.5">
        <div class="p-2 rounded-xl bg-emerald-50 text-emerald-600 border border-emerald-100">
          <HardDrive class="w-5 h-5" />
        </div>
        <div>
          <h3 class="font-semibold text-gray-900 text-sm flex items-center gap-2">
            <span>磁盘存储占用与一键安全瘦身</span>
            <span
              v-if="data && data.reclaimable_bytes > 0"
              class="inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-100 text-amber-800"
            >
              可释放 {{ data.reclaimable_size_text }}
            </span>
          </h3>
          <p class="text-[11px] text-slate-500 mt-0.5">
            查看各模块真实磁盘占用，并一键清理历史编译缓存、旧签名器残留与临时垃圾（仅按需统计，不后台轮询）。
          </p>
        </div>
      </div>

      <div class="flex items-center gap-2">
        <Button variant="outline" size="sm" :loading="loading" @click="loadStorage(true)">
          <RefreshCw class="w-3.5 h-3.5" />
          <span>刷新统计</span>
        </Button>
        <Button
          variant="primary"
          size="sm"
          :loading="cleaning"
          :disabled="!selectedIds.length || loading"
          @click="handleCleanup"
        >
          <Trash2 class="w-3.5 h-3.5" />
          <span>一键清理{{ selectedBytes > 0 ? ` (${formatBytes(selectedBytes)})` : '' }}</span>
        </Button>
      </div>
    </div>

    <!-- 安全边界说明 -->
    <div class="p-3 bg-emerald-50/70 border border-emerald-200/80 rounded-xl flex items-start gap-2 text-xs text-emerald-900">
      <ShieldCheck class="w-4 h-4 text-emerald-600 shrink-0 mt-0.5" />
      <div>
        <span class="font-semibold">安全保护边界：</span>
        清理范围严格限定为临时缓存、旧版 <code class="font-mono">*.old</code> 备份、构建工具链与日志归档，<b>绝不触碰</b> <code class="font-mono">data/accounts/</code> 账号 Cookie、<code class="font-mono">config.yaml</code>、<code class="font-mono">.env</code>、统计数据及正在运行的签名器。
      </div>
    </div>

    <div v-if="lastCleanupSummary" class="p-3 bg-blue-50/80 border border-blue-200 rounded-xl flex items-center gap-2 text-xs text-blue-900">
      <CheckCircle2 class="w-4 h-4 text-blue-600 shrink-0" />
      <span>{{ lastCleanupSummary }}</span>
    </div>

    <div v-if="lastWarnings.length" class="p-3 bg-amber-50 border border-amber-200 rounded-xl text-xs text-amber-900 space-y-1">
      <div class="font-semibold">部分文件被占用未能立即删除（重启后启动维护会自动清理）：</div>
      <div v-for="(w, i) in lastWarnings" :key="i" class="font-mono text-[11px]">· {{ w }}</div>
    </div>

    <template v-if="data">
      <!-- 顶部汇总指标 -->
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 text-xs">
        <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5">
          <div class="text-slate-500">项目总占用</div>
          <div class="text-base font-bold text-slate-900 font-mono mt-0.5">{{ data.total_size_text }}</div>
          <div class="text-[11px] text-slate-400 mt-0.5">共 {{ data.total_files.toLocaleString() }} 个文件</div>
        </div>
        <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5">
          <div class="text-slate-500">当前可安全回收</div>
          <div
            class="text-base font-bold font-mono mt-0.5"
            :class="data.reclaimable_bytes > 50 * 1024 * 1024 ? 'text-amber-600' : 'text-emerald-600'"
          >
            {{ data.reclaimable_size_text }}
          </div>
          <div class="text-[11px] text-slate-400 mt-0.5">统计时间：{{ data.checked_at_text }}</div>
        </div>
        <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5">
          <div class="text-slate-500">所在分区剩余空间</div>
          <div class="text-base font-bold text-slate-900 font-mono mt-0.5">{{ data.disk_free_text }}</div>
          <div class="text-[11px] text-slate-400 mt-0.5">分区总容量：{{ data.disk_total_text }}</div>
        </div>
      </div>

      <!-- 可清理项勾选项 -->
      <div class="space-y-2">
        <div class="text-xs font-semibold text-slate-700">可清理项（按需勾选）</div>
        <div class="grid grid-cols-1 md:grid-cols-2 gap-2.5">
          <label
            v-for="cat in visibleCategories"
            :key="cat.id"
            class="flex items-start gap-2.5 rounded-xl border p-3 text-xs cursor-pointer transition-colors"
            :class="selectedIds.includes(cat.id)
              ? 'border-brand-300 bg-brand-50/30'
              : 'border-slate-200 bg-slate-50/50 hover:bg-slate-50'"
          >
            <input
              type="checkbox"
              class="mt-0.5 h-4 w-4 accent-brand-600 shrink-0"
              :checked="selectedIds.includes(cat.id)"
              @change="toggleCategory(cat.id)"
            >
            <div class="min-w-0 flex-1 space-y-1">
              <div class="flex items-center justify-between gap-2">
                <span class="font-semibold text-slate-800">{{ cat.label }}</span>
                <span
                  class="font-mono text-[11px] font-semibold shrink-0 px-1.5 py-0.5 rounded"
                  :class="cat.bytes > 0 ? 'bg-amber-100 text-amber-800' : 'bg-slate-100 text-slate-500'"
                >
                  {{ cat.size_text }}
                </span>
              </div>
              <p class="text-[11px] text-slate-500 leading-relaxed">{{ categoryDescription(cat) }}</p>
            </div>
          </label>
        </div>
      </div>

      <!-- 核心本体只读占用说明 -->
      <div class="space-y-2 pt-1">
        <div class="text-xs font-semibold text-slate-700">核心运行组件占用（只读参考，不会被清理）</div>
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5 text-xs">
          <div
            v-for="item in data.breakdown"
            :key="item.id"
            class="rounded-xl border border-slate-200/80 bg-white px-3 py-2.5"
          >
            <div class="text-[11px] text-slate-500 truncate" :title="item.label">{{ item.label }}</div>
            <div class="font-mono font-semibold text-slate-800 mt-0.5">{{ item.size_text }}</div>
          </div>
        </div>
      </div>
    </template>

    <div v-else class="text-xs text-slate-500 py-4 text-center">
      {{ loading ? '正在统计各目录磁盘占用...' : '点击右上角「刷新统计」查看占用明细' }}
    </div>
  </div>
</template>
