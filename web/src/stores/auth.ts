import { defineStore } from 'pinia'
import { ref } from 'vue'
import { authApi } from '@/api/auth.ts'
import { getToken, setToken, clearToken } from '@/api/client.ts'
import type { AdminAccessMode } from '@/types'

export const useAuthStore = defineStore('auth', () => {
  const authEnabled = ref(false)
  const token = ref(getToken())
  const checking = ref(false)
  const initialized = ref(false)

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
      authEnabled.value = res.auth_enabled
      clientIp.value = res.client_ip || ''
      adminAccessAllowed.value = res.admin_access_allowed !== false
      adminAccessMode.value = res.admin_access_mode || 'off'
      adminAccessCode.value = res.admin_access_code || 'ok'
      adminAccessMessage.value = res.admin_access_message || ''
      canRequestApproval.value = Boolean(res.can_request_approval)
      approvalPending.value = Boolean(res.approval_pending)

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
      } catch {
        clearToken()
        token.value = ''
        return false
      }
    } catch {
      return false
    } finally {
      checking.value = false
      initialized.value = true
    }
  }

  async function login(newToken: string): Promise<boolean> {
    const trimmed = newToken.trim()
    if (!trimmed) return false

    try {
      await authApi.verifyToken(trimmed)
      setToken(trimmed)
      token.value = trimmed
      return true
    } catch {
      return false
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
    token,
    checking,
    initialized,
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
