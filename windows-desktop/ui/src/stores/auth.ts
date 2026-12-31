import { defineStore } from 'pinia'
import { ref } from 'vue'
import { getToken, setToken, clearToken } from '@/api/client.ts'
import type { AdminAccessMode, AdminAuthSource } from '@/types'

export const useAuthStore = defineStore('auth', () => {
  const authEnabled = ref(false)
  const authSource = ref<AdminAuthSource>('none')
  const token = ref(getToken())
  const checking = ref(false)
  const initialized = ref(true)
  const networkUnavailable = ref(false)

  const clientIp = ref('127.0.0.1')
  const adminAccessAllowed = ref(true)
  const adminAccessMode = ref<AdminAccessMode>('off')
  const adminAccessCode = ref('ok')
  const adminAccessMessage = ref('')
  const canRequestApproval = ref(false)
  const approvalPending = ref(false)

  async function checkAuth(): Promise<boolean> {
    authEnabled.value = false
    authSource.value = 'none'
    adminAccessAllowed.value = true
    adminAccessMode.value = 'off'
    adminAccessCode.value = 'ok'
    adminAccessMessage.value = ''
    canRequestApproval.value = false
    approvalPending.value = false
    networkUnavailable.value = false
    initialized.value = true
    return true
  }

  async function login(newToken: string): Promise<boolean> {
    const trimmed = newToken.trim()
    setToken(trimmed)
    token.value = trimmed
    return true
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
