import { request } from './client.ts'
import type {
  AdminAccessMode,
  AdminAccessSnapshot,
  StatsResponse,
  RotationStatusResponse,
  ClearCooldownRequest,
  SystemConfig,
  ProxyStatus,
  ApiKeyItem,
  ApiKeyTemplate,
  BatchCreateApiKeysRequest,
  BatchCreateApiKeysResponse,
  CreateApiKeyRequest,
  CreateApiKeyTemplateRequest,
  UpdateApiKeyRequest,
  UpdateApiKeyTemplateRequest,
  UpdateLoggingConfigRequest,
  UpdateLoggingConfigResponse,
  HealthCheckResponse,
  SystemUpdateCheckResponse,
  SystemUpdateApplyResponse,
  ServerListenConfig,
  BrowserEnvInfo,
  BrowserInstallResponse,
  StorageInspectResponse,
  StorageCleanupResponse,
  AutostartStatusResponse,
} from '@/types'
import type { SystemConfigDefaults } from '@/components/config/types.ts'


export const systemApi = {
  health(): Promise<HealthCheckResponse> {
    return request<HealthCheckResponse>('/health')
  },

  getStats(): Promise<StatsResponse> {
    return request<StatsResponse>('/stats')
  },

  getRotation(): Promise<RotationStatusResponse> {
    return request<RotationStatusResponse>('/rotation')
  },

  clearCooldown(req: ClearCooldownRequest = {}): Promise<{ ok: boolean; accounts: Record<string, unknown> }> {
    return request('/rotation/clear-cooldown', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },
  cleanupGhosts(): Promise<{ ok: boolean; cleaned_count: number; cleaned_ids: string[]; accounts: Record<string, unknown> }> {
    return request('/rotation/cleanup-ghosts', {
      method: 'POST',
    })
  },


  forceNextAccount(): Promise<{ ok: boolean; account: { id: string; name: string; email: string | null } }> {
    return request('/rotation/next', {
      method: 'POST',
    })
  },

  getConfig(): Promise<SystemConfig> {
    return request<SystemConfig>('/config')
  },

  getConfigDefaults(): Promise<SystemConfigDefaults> {
    return request<SystemConfigDefaults>('/config/defaults')
  },

  getProxyStatus(): Promise<ProxyStatus> {
    return request<ProxyStatus>('/config/proxy')
  },

  setProxyMode(mode: 'direct' | 'auto'): Promise<{ ok: boolean } & ProxyStatus> {
    return request('/config/proxy', {
      method: 'PUT',
      body: JSON.stringify({ mode }),
    })
  },

  updateConfigYaml(
    yamlContent: string,
    expectedHash?: string,
  ): Promise<{ ok: boolean; message: string; yaml_hash?: string }> {
    const payload: Record<string, string> = { yaml_content: yamlContent }
    if (expectedHash) {
      payload.expected_hash = expectedHash
    }
    return request('/config/yaml', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  updateLoggingConfig(req: UpdateLoggingConfigRequest): Promise<UpdateLoggingConfigResponse> {
    return request<UpdateLoggingConfigResponse>('/config/logging', {
      method: 'PUT',
      body: JSON.stringify(req),
    })
  },

  listApiKeys(): Promise<ApiKeyItem[]> {
    return request<ApiKeyItem[]>('/api-keys')
  },

  createApiKey(req: CreateApiKeyRequest): Promise<ApiKeyItem> {
    return request<ApiKeyItem>('/api-keys', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  deleteApiKey(keyValue: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api-keys/${encodeURIComponent(keyValue)}`, {
      method: 'DELETE',
    })
  },

  updateApiKeyName(keyValue: string, req: UpdateApiKeyRequest): Promise<ApiKeyItem> {
    return request<ApiKeyItem>(`/api-keys/${encodeURIComponent(keyValue)}`, {
      method: 'PUT',
      body: JSON.stringify(req),
    })
  },

  updateApiKey(keyValue: string, req: UpdateApiKeyRequest): Promise<ApiKeyItem> {
    return request<ApiKeyItem>(`/api-keys/${encodeURIComponent(keyValue)}`, {
      method: 'PUT',
      body: JSON.stringify(req),
    })
  },

  resetApiKeyUsage(keyValue: string, modelId?: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>('/api-keys/reset-usage', {
      method: 'POST',
      body: JSON.stringify({ key: keyValue, model_id: modelId || null }),
    })
  },

  listApiKeyTemplates(): Promise<ApiKeyTemplate[]> {
    return request<ApiKeyTemplate[]>('/api-keys/templates')
  },

  createApiKeyTemplate(req: CreateApiKeyTemplateRequest): Promise<ApiKeyTemplate> {
    return request<ApiKeyTemplate>('/api-keys/templates', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  updateApiKeyTemplate(
    templateId: string,
    req: UpdateApiKeyTemplateRequest,
  ): Promise<ApiKeyTemplate> {
    return request<ApiKeyTemplate>(`/api-keys/templates/${encodeURIComponent(templateId)}`, {
      method: 'PUT',
      body: JSON.stringify(req),
    })
  },

  deleteApiKeyTemplate(templateId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api-keys/templates/${encodeURIComponent(templateId)}`, {
      method: 'DELETE',
    })
  },

  batchCreateApiKeys(req: BatchCreateApiKeysRequest): Promise<BatchCreateApiKeysResponse> {
    return request<BatchCreateApiKeysResponse>('/api-keys/batch', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  batchDeleteApiKeys(keys: string[]): Promise<{ ok: boolean; deleted_count: number }> {
    return request<{ ok: boolean; deleted_count: number }>('/api-keys/batch-delete', {
      method: 'POST',
      body: JSON.stringify({ keys }),
    })
  },

  purgeExpiredApiKeys(): Promise<{ ok: boolean; removed_count: number }> {
    return request<{ ok: boolean; removed_count: number }>('/api-keys/purge-expired', {
      method: 'POST',
    })
  },

  checkUpdate(fast = false, channel?: 'stable' | 'beta'): Promise<SystemUpdateCheckResponse> {
    const params = new URLSearchParams()
    if (fast) params.set('fast', 'true')
    if (channel) params.set('channel', channel)
    const qs = params.toString() ? `?${params.toString()}` : ''
    return request<SystemUpdateCheckResponse>(`/system/update/check${qs}`)
  },

  applyUpdate(channel?: 'stable' | 'beta'): Promise<SystemUpdateApplyResponse> {
    const qs = channel ? `?channel=${encodeURIComponent(channel)}` : ''
    return request<SystemUpdateApplyResponse>(`/system/update/apply${qs}`, {
      method: 'POST',
    })
  },

  getAdminAccess(): Promise<AdminAccessSnapshot> {
    return request<AdminAccessSnapshot>('/admin/access')
  },

  updateAdminAccessSettings(payload: {
    mode?: AdminAccessMode
    always_allow_localhost?: boolean
  }): Promise<AdminAccessSnapshot> {
    return request<AdminAccessSnapshot>('/admin/access/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  addAdminAccessRule(payload: {
    list_type: 'whitelist' | 'blacklist'
    ip: string
    note?: string
  }): Promise<AdminAccessSnapshot> {
    return request<AdminAccessSnapshot>('/admin/access/rules', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  removeAdminAccessRule(payload: {
    list_type: 'whitelist' | 'blacklist'
    ip: string
  }): Promise<AdminAccessSnapshot> {
    return request<AdminAccessSnapshot>('/admin/access/rules/remove', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  decideAdminAccessPending(payload: {
    ip: string
    action: 'approve' | 'blacklist' | 'dismiss'
    note?: string
  }): Promise<AdminAccessSnapshot> {
    return request<AdminAccessSnapshot>('/admin/access/pending/decide', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  updateAdminPassword(payload: {
    new_password: string
    current_password?: string
  }): Promise<{
    ok: boolean
    password_status: NonNullable<AdminAccessSnapshot['password_status']>
    extension_synced_count?: number
    snapshot: AdminAccessSnapshot
  }> {
    return request('/admin/access/password', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  getServerListenConfig(): Promise<ServerListenConfig> {
    return request<ServerListenConfig>('/config/server')
  },

  updateServerListenConfig(payload: {
    host?: string
    port?: number
    restart?: boolean
  }): Promise<ServerListenConfig> {
    return request<ServerListenConfig>('/config/server', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  getBrowserEnv(): Promise<BrowserEnvInfo> {
    return request<BrowserEnvInfo>('/system/browser-env')
  },

  refreshBrowserEnv(): Promise<BrowserEnvInfo> {
    return request<BrowserEnvInfo>('/system/browser-env/refresh', {
      method: 'POST',
    })
  },

  installLinuxBrowser(payload: {
    browser: 'chrome' | 'chromium' | 'firefox'
    install_dir?: string
    install_desktop?: boolean
  }): Promise<BrowserInstallResponse> {
    return request<BrowserInstallResponse>('/system/browser-env/install', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  inspectStorage(): Promise<StorageInspectResponse> {
    return request<StorageInspectResponse>('/system/storage')
  },

  cleanupStorage(categories?: string[]): Promise<StorageCleanupResponse> {
    return request<StorageCleanupResponse>('/system/storage/cleanup', {
      method: 'POST',
      body: JSON.stringify({ categories: categories ?? null }),
    })
  },

  getAutostartStatus(): Promise<AutostartStatusResponse> {
    return request<AutostartStatusResponse>('/system/autostart')
  },

  setAutostart(enabled: boolean): Promise<AutostartStatusResponse> {
    return request<AutostartStatusResponse>('/system/autostart', {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    })
  },
}
