<script setup lang="ts">
import { ref } from 'vue'
import { AlertTriangle, Check, Copy, RefreshCw, Puzzle } from 'lucide-vue-next'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import type { ExtensionVersionMismatchItem } from '@/types'

interface Props {
  modelValue: boolean
  items: ExtensionVersionMismatchItem[]
  rechecking?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  rechecking: false,
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  dismiss: []
  recheck: []
}>()

const copiedKey = ref('')

async function copyUrl(url: string, key: string) {
  try {
    await navigator.clipboard.writeText(url)
    copiedKey.value = key
    setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 1800)
  } catch {
    // 剪贴板不可用时忽略
  }
}

function handleModalToggle(val: boolean) {
  if (!val) {
    emit('dismiss')
  }
  emit('update:modelValue', val)
}

function handleDismiss() {
  emit('dismiss')
  emit('update:modelValue', false)
}
</script>

<template>
  <Modal
    :model-value="props.modelValue"
    title="浏览器扩展版本不一致提醒"
    max-width="lg"
    @update:model-value="handleModalToggle"
  >
    <div class="space-y-4 text-xs sm:text-sm">
      <div class="rounded-xl border border-amber-200 dark:border-amber-500/40 bg-amber-50/80 dark:bg-amber-500/10 p-3.5 flex items-start gap-3">
        <AlertTriangle class="w-5 h-5 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
        <div class="space-y-1 text-amber-900 dark:text-amber-200 leading-relaxed">
          <p class="font-semibold">
            检测到浏览器中正在运行的同步扩展版本，与当前程序随包版本对不上
          </p>
          <p class="text-xs text-amber-800/90 dark:text-amber-300/90">
            主程序更新后，浏览器不会自动重载本地加载的扩展。不重载的话，新版扩展修复（例如中文管理密码、换登防串号邮箱上报等）不会生效。
          </p>
        </div>
      </div>

      <!-- 版本不一致的浏览器实例列表 -->
      <div class="space-y-2.5">
        <div
          v-for="item in props.items"
          :key="`${item.instance_id}-${item.installed_version || 'unknown'}`"
          class="rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/80 dark:bg-slate-800/60 p-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
        >
          <div class="space-y-1 min-w-0">
            <div class="flex items-center gap-2 flex-wrap">
              <Puzzle class="w-4 h-4 text-brand-600 dark:text-brand-400 shrink-0" />
              <span class="font-semibold text-slate-900 dark:text-slate-100 truncate">
                {{ item.browser_label || item.browser_hint }}
              </span>
              <span class="text-[11px] font-mono px-1.5 py-0.5 rounded bg-rose-100 dark:bg-rose-500/20 text-rose-700 dark:text-rose-300">
                当前: {{ item.installed_version ? `v${item.installed_version}` : '未知旧版' }}
              </span>
              <span class="text-slate-400">→</span>
              <span class="text-[11px] font-mono px-1.5 py-0.5 rounded bg-emerald-100 dark:bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 font-semibold">
                最新随包: v{{ item.expected_version }}
              </span>
            </div>
            <p class="text-[11px] text-slate-500 dark:text-slate-400 font-mono truncate">
              扩展页：{{ item.extensions_page_url }}（目录：{{ item.extension_dir }}）
            </p>
          </div>

          <button
            type="button"
            class="inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-900 text-xs font-medium text-slate-700 dark:text-slate-200 hover:border-brand-400 hover:text-brand-600 dark:hover:text-brand-300 transition-colors cursor-pointer shrink-0"
            @click="copyUrl(item.extensions_page_url, item.instance_id)"
          >
            <Check v-if="copiedKey === item.instance_id" class="w-3.5 h-3.5 text-emerald-500" />
            <Copy v-else class="w-3.5 h-3.5" />
            <span>{{ copiedKey === item.instance_id ? '已复制地址' : '复制扩展页地址' }}</span>
          </button>
        </div>
      </div>

      <!-- 三步重载指引 -->
      <div class="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900/50 p-3.5 space-y-1.5 text-xs text-slate-600 dark:text-slate-300">
        <p class="font-semibold text-slate-800 dark:text-slate-100">三步更新方法（约 5 秒，不会丢失账号）：</p>
        <ol class="list-decimal list-inside space-y-1 leading-relaxed">
          <li>点上方「复制扩展页地址」，粘贴到对应浏览器地址栏打开（Edge 为 <code class="font-mono">edge://extensions</code>，Chrome 为 <code class="font-mono">chrome://extensions</code>）。</li>
          <li>找到 <strong>「AI Studio PG · Cookie 同步」</strong>，点击卡片上的<strong>「重新加载」</strong>刷新按钮（如果是全新目录，可点「加载解压缩的扩展」重新指向 <code class="font-mono">extension</code> 目录）。</li>
          <li>回到本页点击下方<strong>「我已重载，重新检测」</strong>，版本号对齐后提醒自动消失。</li>
        </ol>
      </div>
    </div>

    <template #footer>
      <Button variant="outline" size="sm" @click="handleDismiss">
        稍后提醒
      </Button>
      <Button variant="primary" size="sm" :disabled="props.rechecking" @click="emit('recheck')">
        <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': props.rechecking }" />
        <span>{{ props.rechecking ? '检测中...' : '我已重载，重新检测' }}</span>
      </Button>
    </template>
  </Modal>
</template>
