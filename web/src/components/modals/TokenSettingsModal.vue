<script setup lang="ts">
import { ref, watch } from 'vue'
import { authApi } from '@/api/auth.ts'
import { ApiError } from '@/api/client.ts'
import { useAuthStore } from '@/stores/auth.ts'
import { useToastStore } from '@/stores/toast.ts'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { KeyRound, Trash2 } from 'lucide-vue-next'

const props = defineProps<{
  modelValue: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
}>()

const authStore = useAuthStore()
const toast = useToastStore()

const inputToken = ref(authStore.token)
const saving = ref(false)

watch(
  () => props.modelValue,
  (val) => {
    if (val) {
      inputToken.value = authStore.token
    }
  },
)

async function handleSave() {
  if (saving.value) return
  const pwd = inputToken.value.trim()

  if (!pwd) {
    if (authStore.authEnabled) {
      toast.error('服务端已启用后台密码保护，不能保存空密码；如需退出请点击下方「清除本地 Token」')
      return
    }
    authStore.updateToken('')
    toast.success('已清除本地管理密码')
    emit('update:modelValue', false)
    return
  }

  saving.value = true
  try {
    await authApi.verifyToken(pwd)
    authStore.updateToken(pwd)
    toast.success('管理密码校验通过并已保存')
    emit('update:modelValue', false)
  } catch (err: unknown) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
      toast.error('管理密码无效，未覆盖本地已存凭证')
    } else if (err instanceof ApiError && err.status === 429) {
      toast.error(err.detail || '验证尝试过于频繁，请稍后再试')
    } else {
      toast.error(err instanceof Error ? err.message : '校验管理密码失败，请确认网关在线')
    }
  } finally {
    saving.value = false
  }
}

function handleClearCache() {
  if (confirm('确定要清除本地保存的 Token 和缓存吗？')) {
    authStore.logout()
    inputToken.value = ''
    toast.info('本地缓存已清除')
    emit('update:modelValue', false)
    window.location.reload()
  }
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="控制台管理密码设置"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <div class="flex items-start gap-3 p-3 bg-brand-50/60 rounded-xl border border-brand-100 text-xs text-brand-900 leading-relaxed">
        <KeyRound class="w-4 h-4 text-brand-600 shrink-0 mt-0.5" />
        <div>
          当服务端启用后台密码保护时，保存前会先向服务端校验密码有效性，校验通过后才会更新本地凭证。
        </div>
      </div>

      <div class="space-y-1.5">
        <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider">
          控制台管理密码 (Web Password)
        </label>
        <input
          v-model="inputToken"
          type="password"
          placeholder="请输入有效的管理密码（未设密模式下可留空）"
          class="w-full px-3.5 py-2.5 bg-gray-50 border border-gray-200 rounded-xl text-sm outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
          @keydown.enter.prevent="handleSave"
        >
      </div>

      <div class="pt-2 border-t border-gray-100">
        <button
          type="button"
          class="w-full flex items-center justify-center gap-2 py-2 text-xs font-medium text-rose-600 hover:text-rose-700 hover:bg-rose-50 rounded-xl transition-colors cursor-pointer"
          @click="handleClearCache"
        >
          <Trash2 class="w-3.5 h-3.5" />
          <span>清除本地 Token 与缓存</span>
        </button>
      </div>
    </div>

    <template #footer>
      <Button
        variant="ghost"
        size="sm"
        :disabled="saving"
        @click="emit('update:modelValue', false)"
      >
        取消
      </Button>
      <Button
        variant="primary"
        size="sm"
        :loading="saving"
        @click="handleSave"
      >
        校验并保存
      </Button>
    </template>
  </Modal>
</template>
