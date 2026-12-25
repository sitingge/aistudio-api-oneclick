<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { authApi } from '@/api/auth.ts'
import { ApiError } from '@/api/client.ts'
import { useAuthStore } from '@/stores/auth.ts'
import { useThemeStore } from '@/stores/theme.ts'
import { useToastStore } from '@/stores/toast.ts'
import Button from '@/components/ui/Button.vue'
import ToastContainer from '@/components/ui/ToastContainer.vue'
import {
  Lock,
  Eye,
  EyeOff,
  ShieldCheck,
  ShieldAlert,
  AlertCircle,
  Sun,
  Moon,
  RefreshCw,
  Send,
  CheckCircle2,
} from 'lucide-vue-next'

const router = useRouter()
const route = useRoute()
const authStore = useAuthStore()
const themeStore = useThemeStore()
const toast = useToastStore()

const inputToken = ref('')
const showPassword = ref(false)
const loading = ref(false)
const errorMsg = ref('')

const requestNote = ref('')
const requestingAccess = ref(false)
const rechecking = ref(false)
const requestSubmittedMsg = ref('')

function lockedMessage(err: unknown): string {
  return err instanceof ApiError && err.status === 429 ? err.detail : ''
}

function safeRedirectTarget(): string {
  const raw = typeof route.query.redirect === 'string' ? route.query.redirect.trim() : ''
  if (raw && raw.startsWith('/') && !raw.startsWith('//') && !raw.includes('\\')) {
    return raw
  }
  return '/'
}

async function redirectIfAllowed() {
  const redirect = safeRedirectTarget()
  if (authStore.networkUnavailable && !authStore.initialized) return
  if (!authStore.adminAccessAllowed) return
  if (!authStore.authEnabled) {
    router.replace(redirect)
    return
  }
  if (authStore.token) {
    inputToken.value = authStore.token
    loading.value = true
    try {
      const ok = await authStore.login(authStore.token)
      if (ok) {
        router.replace(redirect)
      }
    } catch (err: unknown) {
      errorMsg.value = lockedMessage(err) || '后端服务暂时不可达，请确认服务已启动后重试'
    } finally {
      loading.value = false
    }
  }
}

onMounted(async () => {
  await authStore.checkAuth()
  await redirectIfAllowed()
})

async function handleRecheckAccess() {
  rechecking.value = true
  try {
    await authStore.checkAuth()
    if (authStore.adminAccessAllowed) {
      toast.success('已获得后台访问权限')
      await redirectIfAllowed()
    } else {
      toast.info('当前 IP 尚未获得放行，请稍后再试')
    }
  } finally {
    rechecking.value = false
  }
}

async function handleRequestAccess() {
  requestingAccess.value = true
  try {
    const res = await authApi.requestAccess(requestNote.value.trim())
    if (res.status === 'allowed') {
      toast.success(res.message)
      await authStore.checkAuth()
      await redirectIfAllowed()
    } else {
      authStore.approvalPending = true
      requestSubmittedMsg.value = res.message
      toast.success('访问申请已提交，等待管理员同意')
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '提交访问申请失败'
    toast.error(msg)
  } finally {
    requestingAccess.value = false
  }
}

async function handleLogin() {
  const token = inputToken.value.trim()
  if (!token) {
    errorMsg.value = '请输入控制台访问密码'
    return
  }

  errorMsg.value = ''
  loading.value = true

  try {
    const ok = await authStore.login(token)
    if (ok) {
      toast.success('登录成功')
      router.replace(safeRedirectTarget())
    } else {
      await authStore.checkAuth()
      if (!authStore.adminAccessAllowed) {
        errorMsg.value = authStore.adminAccessMessage || '当前 IP 无权访问控制台'
        toast.error('当前 IP 未获授权')
      } else {
        errorMsg.value = '密码错误或无权访问'
        toast.error('密码校验失败，请检查后重试')
      }
    }
  } catch (err: unknown) {
    const locked = lockedMessage(err)
    errorMsg.value = locked || '网络请求异常，请检查服务状态'
    toast.error(locked ? '密码输错次数过多，已临时锁定' : '登录异常')
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="relative min-h-screen bg-transparent flex flex-col justify-center items-center p-4 sm:p-6">
    <ToastContainer />

    <button
      type="button"
      class="fixed top-4 right-4 inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-slate-200/80 dark:border-slate-700/80 bg-white/85 dark:bg-slate-900/85 backdrop-blur-md text-xs font-medium text-slate-700 dark:text-slate-200 hover:border-brand-300 transition-all cursor-pointer shadow-xs"
      @click="themeStore.toggleTheme()"
    >
      <Sun v-if="themeStore.isDark" class="w-3.5 h-3.5 text-amber-400" />
      <Moon v-else class="w-3.5 h-3.5 text-brand-600" />
      <span>{{ themeStore.isDark ? '夜间模式' : '白天模式' }}</span>
    </button>

    <div class="w-full max-w-md bg-white dark:bg-slate-900 rounded-3xl shadow-xl border border-slate-200/80 dark:border-slate-800 p-8 sm:p-10 transition-all">
      <!-- Header / Logo -->
      <div class="text-center mb-7">
        <div
          :class="[
            'w-14 h-14 text-white rounded-2xl flex items-center justify-center font-bold text-2xl mx-auto mb-4 shadow-md',
            authStore.adminAccessAllowed
              ? 'bg-gradient-to-br from-brand-500 via-indigo-500 to-sky-500 shadow-brand-500/25'
              : 'bg-gradient-to-br from-rose-500 to-amber-500 shadow-rose-500/25',
          ]"
        >
          <ShieldAlert v-if="!authStore.adminAccessAllowed" class="w-7 h-7" />
          <span v-else>AI</span>
        </div>
        <h1 class="text-2xl font-extrabold text-gray-900 dark:text-slate-100 tracking-tight">
          AI Studio Proxy
        </h1>
        <p class="text-xs text-gray-400 mt-1.5">
          {{ authStore.adminAccessAllowed ? '请输入控制台管理密码' : '后台访问控制 · IP 准入校验' }}
        </p>
      </div>

      <!-- Blocked by IP Whitelist / Blacklist -->
      <div v-if="!authStore.adminAccessAllowed" class="space-y-4">
        <div class="p-4 rounded-2xl border border-rose-200/80 dark:border-rose-500/30 bg-rose-50/80 dark:bg-rose-500/10 space-y-2 text-xs">
          <div class="flex items-start gap-2 font-semibold text-rose-800 dark:text-rose-200">
            <AlertCircle class="w-4 h-4 text-rose-600 dark:text-rose-400 shrink-0 mt-0.5" />
            <span>
              {{
                authStore.adminAccessCode === 'admin_ip_blacklisted'
                  ? '当前 IP 已被管理员加入黑名单'
                  : authStore.adminAccessCode === 'remote_admin_requires_password'
                    ? '远程访问管理后台需先设置 Web 登录密码'
                    : authStore.adminAccessCode === 'admin_config_corrupted'
                      ? '后台访问控制文件已损坏，已自动锁定后台'
                      : '当前 IP 尚未获得管理员白名单授权'
              }}
            </span>
          </div>
          <p class="text-rose-700/90 dark:text-rose-300/90 leading-relaxed">
            {{ authStore.adminAccessMessage || '仅管理员同意的 IP 可以登录后台与创建 API Key（不影响已持有 Key 的正常对话调用）。' }}
          </p>
          <div
            v-if="authStore.clientIp"
            class="pt-1 flex items-center justify-between text-[11px] text-slate-600 dark:text-slate-300 border-t border-rose-200/60 dark:border-rose-500/20"
          >
            <span>识别到的当前 IP</span>
            <code class="font-mono font-semibold text-slate-900 dark:text-white px-1.5 py-0.5 rounded bg-white/80 dark:bg-slate-800">
              {{ authStore.clientIp }}
            </code>
          </div>
        </div>

        <div v-if="authStore.canRequestApproval" class="space-y-3">
          <div
            v-if="requestSubmittedMsg || authStore.approvalPending"
            class="p-3 rounded-xl border border-amber-200/80 dark:border-amber-500/30 bg-amber-50/80 dark:bg-amber-500/10 text-xs text-amber-800 dark:text-amber-200 flex items-start gap-2"
          >
            <CheckCircle2 class="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
            <span>
              {{ requestSubmittedMsg || '您的 IP 已出现在管理员后台的「待审批列表」中。可补充留言说明身份，待管理员同意后点下方按钮刷新即可进入。' }}
            </span>
          </div>

          <div class="space-y-1.5">
            <label class="block text-xs font-semibold text-gray-700 dark:text-slate-300">
              申请留言（可选，方便管理员确认你是谁）
            </label>
            <input
              v-model="requestNote"
              type="text"
              maxlength="120"
              placeholder="例如：我是小王，用手机连隧道进来建个 Key"
              class="w-full px-3.5 py-2.5 bg-gray-50 dark:bg-slate-800 border border-gray-200 dark:border-slate-700 rounded-xl text-xs text-slate-900 dark:text-slate-100 outline-none focus:bg-white dark:focus:bg-slate-900 focus:border-brand-500"
            >
          </div>

          <div class="flex flex-col sm:flex-row gap-2">
            <Button
              type="button"
              variant="primary"
              class="flex-1 justify-center text-xs font-semibold"
              :loading="requestingAccess"
              @click="handleRequestAccess"
            >
              <Send class="w-3.5 h-3.5" />
              <span>{{ authStore.approvalPending ? '更新申请留言' : '提交访问申请' }}</span>
            </Button>
            <Button
              type="button"
              variant="outline"
              class="justify-center text-xs font-semibold"
              :loading="rechecking"
              @click="handleRecheckAccess"
            >
              <RefreshCw class="w-3.5 h-3.5" />
              <span>重新检查</span>
            </Button>
          </div>
        </div>

        <div v-else class="flex justify-center pt-1">
          <Button
            type="button"
            variant="outline"
            class="w-full justify-center text-xs font-semibold"
            :loading="rechecking"
            @click="handleRecheckAccess"
          >
            <RefreshCw class="w-3.5 h-3.5" />
            <span>重新检查权限</span>
          </Button>
        </div>
      </div>

      <!-- Normal Password Login Form -->
      <template v-else>
        <!-- Error Alert -->
        <div
          v-if="errorMsg"
          class="mb-6 p-3.5 bg-rose-50 border border-rose-200/80 rounded-xl text-xs font-medium text-rose-800 flex items-start gap-2.5 animate-shake"
        >
          <AlertCircle class="w-4 h-4 text-rose-600 shrink-0 mt-0.5" />
          <span>{{ errorMsg }}</span>
        </div>

        <!-- Form -->
        <form
          class="space-y-5"
          @submit.prevent="handleLogin"
        >
          <div class="space-y-1.5">
            <label class="block text-xs font-semibold text-gray-700 dark:text-slate-300 uppercase tracking-wider">
              访问密码
            </label>
            <div class="relative">
              <div class="absolute inset-y-0 left-0 pl-3.5 flex items-center pointer-events-none text-gray-400">
                <Lock class="w-4 h-4" />
              </div>
              <input
                v-model="inputToken"
                :type="showPassword ? 'text' : 'password'"
                placeholder="输入访问密码"
                autocomplete="current-password"
                autofocus
                class="w-full pl-10 pr-10 py-3 bg-gray-50 dark:bg-slate-800 border border-gray-200 dark:border-slate-700 rounded-xl text-sm text-slate-900 dark:text-slate-100 outline-none focus:bg-white dark:focus:bg-slate-900 focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all font-mono"
              >
              <button
                type="button"
                class="absolute inset-y-0 right-0 pr-3.5 flex items-center text-gray-400 hover:text-gray-600 transition-colors"
                @click="showPassword = !showPassword"
              >
                <EyeOff
                  v-if="showPassword"
                  class="w-4 h-4"
                />
                <Eye
                  v-else
                  class="w-4 h-4"
                />
              </button>
            </div>
          </div>

          <Button
            type="submit"
            variant="primary"
            size="lg"
            class="w-full justify-center text-sm font-semibold shadow-md shadow-brand-500/10"
            :loading="loading"
            :disabled="!inputToken.trim()"
          >
            <ShieldCheck class="w-4 h-4" />
            <span>登录</span>
          </Button>
        </form>
      </template>
    </div>
  </div>
</template>
