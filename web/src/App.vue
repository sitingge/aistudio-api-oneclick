<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import AppLayout from '@/components/layout/AppLayout.vue'
import { useAuthStore } from '@/stores/auth.ts'

const route = useRoute()
const authStore = useAuthStore()
const isLoginPage = computed(() => route.meta.public === true)

// 关键：在 authStore.checkAuth() 完成且确认具备后台访问权限前，绝不提前挂载 AppLayout，
// 避免后端离线或尚未输入密码时误发 /system/update/check 与 /pool/extension/status 产生无意义的 401 拦截记录。
const canMountAppLayout = computed(() => {
  if (isLoginPage.value) return false
  if (!authStore.initialized) return false
  if (!authStore.adminAccessAllowed) return false
  if (authStore.authEnabled && !authStore.token) return false
  return true
})
</script>

<template>
  <div class="min-h-screen text-slate-900 dark:text-slate-100 transition-colors duration-200">
    <router-view v-if="isLoginPage" />
    <AppLayout v-else-if="canMountAppLayout">
      <router-view />
    </AppLayout>
    <div
      v-else
      class="min-h-screen flex flex-col items-center justify-center gap-3 text-sm text-slate-500"
    >
      <span v-if="authStore.networkUnavailable && !authStore.initialized">
        无法连接到网关服务，正在等待服务恢复...
      </span>
      <span v-else>正在检查访问权限...</span>
      <button
        v-if="authStore.networkUnavailable && !authStore.initialized"
        type="button"
        class="px-3.5 py-1.5 rounded-lg border border-slate-300 bg-white text-xs font-medium text-slate-700 hover:bg-slate-50 transition-colors cursor-pointer disabled:opacity-50"
        :disabled="authStore.checking"
        @click="authStore.checkAuth()"
      >
        {{ authStore.checking ? '重新检测中...' : '重新检测连接' }}
      </button>
    </div>
  </div>
</template>
