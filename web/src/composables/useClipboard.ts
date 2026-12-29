import { onUnmounted, ref } from 'vue'
import { useToastStore } from '@/stores/toast.ts'

/**
 * 复制文本到剪贴板，并在 2 秒内记录“已复制”的键；
 * 计时器隔离在单个 composable 实例作用域内，并在组件卸载时自动清理。
 */
export function useClipboard() {
  const toast = useToastStore()
  const copied = ref<string | number | null>(null)
  let timer: ReturnType<typeof setTimeout> | undefined

  async function copy(text: string, key: string | number, message = '已复制到剪贴板') {
    try {
      await navigator.clipboard.writeText(text)
    } catch {
      toast.error('复制失败，浏览器可能拒绝了剪贴板权限')
      return
    }
    copied.value = key
    toast.success(message)
    if (timer !== undefined) {
      clearTimeout(timer)
    }
    timer = setTimeout(() => {
      timer = undefined
      if (copied.value === key) copied.value = null
    }, 2000)
  }

  onUnmounted(() => {
    if (timer !== undefined) {
      clearTimeout(timer)
      timer = undefined
    }
  })

  return { copied, copy }
}
