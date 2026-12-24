import { defineStore } from 'pinia'
import { ref } from 'vue'
import { authApi } from '@/api/auth.ts'
import { ApiError, getToken, setToken, clearToken } from '@/api/client.ts'
import type { AdminAccessMode, AdminAuthSource } from '@/types'

export const useAuthStore = defineStore('auth', () => {
  const authEnabled = ref(false)
  const authSource = ref<AdminAuthSource>('none')
  const token = ref(getToken())
  const checking = ref(false)
  const initialized = ref(false)
  const networkUnavailable = ref(false)

  const clientIp = ref('')
  const adminAccessAllowed = ref(true)
  const adminAccessMode = ref<AdminAccessMode>('off')
  const adminAccessCode = ref('ok')
  const adminAccessMessage = ref('')
  const canRequestApproval = ref(false)
  const approvalPending = ref(false)

  async function checkAuth(): Promise<boolean> {
    checking.value = true
    try {
      const res = await authApi.checkAuth()
      networkUnavailable.value = false
      authEnabled.value = res.auth_enabled
      authSource.value = res.auth_source || (res.auth_enabled ? 'env' : 'none')
      clientIp.value = res.client_ip || ''
      adminAccessAllowed.value = res.admin_access_allowed !== false
      adminAccessMode.value = res.admin_access_mode || 'off'
      adminAccessCode.value = res.admin_access_code || 'ok'
      adminAccessMessage.value = res.admin_access_message || ''
      canRequestApproval.value = Boolean(res.can_request_approval)
      approvalPending.value = Boolean(res.approval_pending)
      initialized.value = true

      if (!adminAccessAllowed.value) {
        return false
      }

      if (!res.auth_enabled) {
        return true
      }

      if (!token.value) {
        return false
      }

      try {
        await authApi.verifyToken(token.value)
        return true
      } catch (err: unknown) {
        // 仅明确收到 HTTP 401 才判定密码失效并清除登录态；
        // 断网 / 服务重启（fetch TypeError 或 502/503/504）保留本地 token，绝不把管理员踢回登录页！
        if (err instanceof ApiError && err.status === 401) {
          clearToken()
          token.value = ''
          return false
        }
        // 429 = 密码连续输错被临时锁定，同样回到登录页，由登录页显示剩余等待时间
        if (err instanceof ApiError && (err.status === 403 || err.status === 429)) {
          return false
        }
        networkUnavailable.value = true
        return true
      }
    } catch {
      // /auth/check 本身因断网或服务重启失败：保持既有登录态且不把 initialized 误锁为免密
      networkUnavailable.value = true
      return Boolean(token.value) || !authEnabled.value
    } finally {
      checking.value = false
    }
  }

  async function login(newToken: string): Promise<boolean> {
    const trimmed = newToken.trim()
    if (!trimmed) return false

    try {
      await authApi.verifyToken(trimmed)
      setToken(trimmed)
      token.value = trimmed
      networkUnavailable.value = false
      return true
    } catch (err: unknown) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        return false
      }
      // 网络断开、5xx 重启、429 锁定向上抛出，让登录页给出准确提示而非误报密码错误
      throw err
    }
  }

  function logout() {
    clearToken()
    token.value = ''
  }

  function updateToken(newToken: string) {
    const trimmed = newToken.trim()
    setToken(trimmed)
    token.value = trimmed
  }

  return {
    authEnabled,
    authSource,
    token,
    checking,
    initialized,
    networkUnavailable,
    clientIp,
    adminAccessAllowed,
    adminAccessMode,
    adminAccessCode,
    adminAccessMessage,
    canRequestApproval,
    approvalPending,
    checkAuth,
    login,
    logout,
    updateToken,
  }
})
