<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import AppLayout from '@/components/layout/AppLayout.vue'
import { useAuthStore } from '@/stores/auth.ts'

const route = useRoute()
const authStore = useAuthStore()
const isLoginPage = computed(() => route.meta.public === true)

// 关键：在 authStore.checkAuth() 完成且确认具备后台访问权限前，绝不提前挂载 AppLayout，
// 避免刚打开登录页还没输入密码时就误发 /system/update/check 与 /pool/extension/status 产生无意义的 401 拦截记录。
const canMountAppLayout = computed(() => {
  if (isLoginPage.value) return false
  if (!authStore.initialized) {
    return authStore.networkUnavailable && (Boolean(authStore.token) || !authStore.authEnabled)
  }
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
      class="min-h-screen flex items-center justify-center text-sm text-slate-400"
    >
      正在检查访问权限...
    </div>
  </div>
</template>
