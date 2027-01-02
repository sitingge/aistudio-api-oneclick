<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { AutostartStatusResponse } from '@/types/system.ts'
import Button from '@/components/ui/Button.vue'
import { CheckCircle2, Power, RefreshCw, ShieldAlert } from 'lucide-vue-next'

const toast = useToastStore()
const status = ref<AutostartStatusResponse | null>(null)
const loading = ref(false)
const saving = ref(false)

async function loadStatus() {
  loading.value = true
  try {
    status.value = await systemApi.getAutostartStatus()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '读取开机自启状态失败')
  } finally {
    loading.value = false
  }
}

async function toggleAutostart() {
  if (!status.value || !status.value.supported) return
  const nextEnabled = !status.value.enabled
  saving.value = true
  try {
    const res = await systemApi.setAutostart(nextEnabled)
    status.value = res
    toast.success(res.message || (res.enabled ? '已开启开机自启动' : '已关闭开机自启动'))
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '切换开机自启动失败')
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void loadStatus()
})
</script>

<template>
  <div class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs space-y-3">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <Power class="w-4 h-4 text-brand-600" />
        <h3 class="text-sm font-semibold text-slate-900">开机自启动设置</h3>
        <span
          v-if="status"
          class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
          :class="
            !status.supported
              ? 'bg-slate-100 text-slate-600'
              : status.enabled
                ? 'bg-emerald-50 text-emerald-700 border border-emerald-200'
                : 'bg-slate-100 text-slate-600 border border-slate-200'
          "
        >
          <CheckCircle2 v-if="status.supported && status.enabled" class="w-3 h-3" />
          <ShieldAlert v-else-if="!status.supported" class="w-3 h-3" />
          <span>
            {{
              !status.supported
                ? status.method_label
                : status.enabled
                  ? '已开启开机自启'
                  : '未开启'
            }}
          </span>
        </span>
      </div>

      <div class="flex items-center gap-2">
        <Button variant="outline" size="sm" :loading="loading" @click="loadStatus">
          <RefreshCw class="w-3.5 h-3.5" />
          <span>刷新状态</span>
        </Button>
        <Button
          v-if="status?.supported"
          :variant="status.enabled ? 'outline' : 'primary'"
          size="sm"
          :loading="saving"
          @click="toggleAutostart"
        >
          <Power class="w-3.5 h-3.5" />
          <span>{{ status.enabled ? '关闭开机自启' : '开启开机自启' }}</span>
        </Button>
      </div>
    </div>

    <div v-if="status" class="rounded-xl border border-slate-200/80 bg-slate-50/70 p-3.5 space-y-1.5 text-xs">
      <p class="text-slate-700 leading-relaxed">
        {{ status.detail }}
      </p>
      <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-500">
        <span>实现方式：<b class="text-slate-700">{{ status.method_label }}</b></span>
        <span v-if="status.target_path" class="font-mono break-all">
          配置位置：{{ status.target_path }}
        </span>
      </div>
    </div>
    <div v-else class="text-xs text-slate-400">
      正在检测当前系统开机自启动状态...
    </div>
  </div>
</template>
