import { request } from './client.ts'
import type {
  AccessAuditListResponse,
  ActivitySnapshot,
  AccountBrowserOpenResult,
  BackendLogsResponse,
  BrowsersOverviewResponse,
  CookieKeepalive,
  EnhancementsConfig,
  ErrorListResponse,
  ExperimentalRoutingConfig,
  ExperimentalRoutingResponse,
  ExtensionSyncStatus,
  LiveModelsResponse,
  ModelCatalogConfig,
  ModelQuotasResponse,
  NetworkAccessConfig,
  NetworkInfoResponse,
  PoolAccountRow,
  PoolBulkResult,
  PoolEnhancementsResponse,
  PoolImportResult,
  PoolOverview,
  QuotaResetInfo,
  QuotaResetUpdate,
} from '@/types/pool.ts'

export const poolApi = {
  overview(): Promise<PoolOverview> {
    return request<PoolOverview>('/pool/overview')
  },

  accounts(): Promise<Record<string, PoolAccountRow>> {
    return request<Record<string, PoolAccountRow>>('/rotation/accounts')
  },

  quotaReset(): Promise<QuotaResetInfo> {
    return request<QuotaResetInfo>('/pool/quota-reset')
  },

  updateQuotaReset(payload: QuotaResetUpdate): Promise<QuotaResetInfo & { ok: boolean }> {
    return request<QuotaResetInfo & { ok: boolean }>('/pool/quota-reset', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  importMulti(content: string, namePrefix = 'Google Account', group = 'default'): Promise<PoolImportResult> {
    return request<PoolImportResult>('/pool/import', {
      method: 'POST',
      body: JSON.stringify({ content, name_prefix: namePrefix, group }),
    })
  },

  bulk(action: 'enable' | 'disable' | 'delete' | 'clear_cooldown', accountIds: string[], model?: string): Promise<PoolBulkResult> {
    return request<PoolBulkResult>('/pool/bulk', {
      method: 'POST',
      body: JSON.stringify({ action, account_ids: accountIds, model }),
    })
  },

  enhancements(): Promise<PoolEnhancementsResponse> {
    return request<PoolEnhancementsResponse>('/pool/enhancements')
  },

  updateEnhancements(payload: Partial<EnhancementsConfig>): Promise<{
    ok: boolean
    enhancements: EnhancementsConfig
    cache_replay_stats?: { active: number; ready: number }
  }> {
    return request<{
      ok: boolean
      enhancements: EnhancementsConfig
      cache_replay_stats?: { active: number; ready: number }
    }>('/pool/enhancements', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  experimentalRouting(refresh = false): Promise<ExperimentalRoutingResponse> {
    const qs = refresh ? '?refresh=true' : ''
    return request<ExperimentalRoutingResponse>(`/pool/experimental-routing${qs}`)
  },

  updateExperimentalRouting(
    payload: Partial<ExperimentalRoutingConfig>,
  ): Promise<{ ok: boolean; routing: ExperimentalRoutingConfig }> {
    return request<{ ok: boolean; routing: ExperimentalRoutingConfig }>('/pool/experimental-routing', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  errors(limit = 100): Promise<ErrorListResponse> {
    return request<ErrorListResponse>(`/pool/errors?limit=${limit}`)
  },

  activity(limit = 100): Promise<ActivitySnapshot> {
    return request<ActivitySnapshot>(`/pool/activity?limit=${limit}`)
  },

  clearActivity(): Promise<{ ok: boolean; cleared: number }> {
    return request<{ ok: boolean; cleared: number }>('/pool/activity', { method: 'DELETE' })
  },

  /** Cookie 保活状态与手动续期 */
  cookieStatus(): Promise<CookieKeepalive> {
    return request<CookieKeepalive>('/pool/cookies')
  },

  extensionStatus(): Promise<ExtensionSyncStatus> {
    return request<ExtensionSyncStatus>('/pool/extension/status')
  },

  reloadExtensions(
    instanceId?: string,
    onlyMismatched = true,
  ): Promise<{
    ok: boolean
    dispatched_count: number
    legacy_count?: number
    targets: {
      instance_id: string
      browser_hint: string
      browser_label: string
      installed_version?: string | null
      expected_version?: string | null
      supports_auto_reload?: boolean
      can_restart_browser?: boolean
    }[]
    legacy_targets?: {
      instance_id: string
      browser_hint: string
      browser_label: string
      installed_version?: string | null
      expected_version?: string | null
      supports_auto_reload?: boolean
      can_restart_browser?: boolean
    }[]
    message?: string
  }> {
    return request('/pool/extension/reload', {
      method: 'POST',
      body: JSON.stringify({
        instance_id: instanceId || null,
        only_mismatched: onlyMismatched,
      }),
    })
  },

  restartBrowserForLegacyExtension(
    browserHint: 'edge' | 'chrome' | 'chromium' | 'firefox',
    profileDir?: string,
  ): Promise<{
    ok: boolean
    still_running?: boolean
    firefox_temporary?: boolean
    ff_xpi_updated?: number
    message?: string
    error?: string
  }> {
    return request('/pool/extension/restart-browser', {
      method: 'POST',
      body: JSON.stringify({
        browser_hint: browserHint,
        profile_dir: profileDir || null,
      }),
    })
  },

  openFirefoxDebugPage(profileDir?: string): Promise<{
    ok: boolean
    url?: string
    manifest_path?: string
    message?: string
    error?: string
  }> {
    return request('/pool/extension/open-firefox-debug', {
      method: 'POST',
      body: JSON.stringify({ profile_dir: profileDir || null }),
    })
  },

  updateExtensionConsent(
    consent: 'accepted' | 'declined',
  ): Promise<{ ok: boolean; status: ExtensionSyncStatus }> {
    return request<{ ok: boolean; status: ExtensionSyncStatus }>('/pool/extension/consent', {
      method: 'PUT',
      body: JSON.stringify({ consent }),
    })
  },

  browsersOverview(): Promise<BrowsersOverviewResponse> {
    return request<BrowsersOverviewResponse>('/pool/extension/browsers')
  },

  deleteOfflineExtensionInstance(
    instanceId: string,
  ): Promise<{ ok: boolean; deleted_instance_id: string }> {
    return request<{ ok: boolean; deleted_instance_id: string }>(
      `/api/desktop/extension/instances/${encodeURIComponent(instanceId)}`,
      { method: 'DELETE' },
    )
  },

  openExtensionInstallGuide(
    browser: 'chromium' | 'firefox',
  ): Promise<{
    ok: boolean
    browser: 'chromium' | 'firefox'
    directory: string
    target_path: string
    xpi_path: string
  }> {
    return request<{
      ok: boolean
      browser: 'chromium' | 'firefox'
      directory: string
      target_path: string
      xpi_path: string
    }>('/api/desktop/extension/open-install-guide', {
      method: 'POST',
      body: JSON.stringify({ browser }),
    })
  },

  updateBrowserSetting(payload: {
    profile_key: string
    auto_launch?: boolean
    display_name?: string
  }): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>('/pool/extension/browsers/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  launchBrowsers(profileKey?: string): Promise<{ ok: boolean; error?: string }> {
    return request<{ ok: boolean; error?: string }>('/pool/extension/browsers/launch', {
      method: 'POST',
      body: JSON.stringify(profileKey ? { profile_key: profileKey } : {}),
    })
  },

  triggerExtensionSync(payload: {
    account_id?: string
    instance_id?: string
    profile_key?: string
    force_tab?: boolean
    open_browser?: boolean
    mode?: 'update_only' | 'import_all'
    name_prefix?: string
    group?: string
    reason?: string
  }): Promise<{
    ok: boolean
    imported_count?: number
    updated_count?: number
    needs_login?: boolean
    message?: string
    error?: string
    probe_failed?: boolean
    probe_errors?: string[]
    proxy_url?: string | null
    warnings?: string[]
  }> {
    return request('/pool/extension/trigger', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  updateCookieConfig(payload: {
    enabled?: boolean
    interval_minutes?: number
    refresh_on_expired?: boolean
    allow_direct_rotate?: boolean
    browser_mode?: 'hidden' | 'headless' | 'off'
    browser_interval_minutes?: number
    extension_interval_minutes?: number
  }): Promise<{ ok: boolean; config: CookieKeepalive['config'] }> {
    return request<{ ok: boolean; config: CookieKeepalive['config'] }>('/pool/cookies', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  /** 在账号绑定浏览器配置中打开它自己的 u/索引页面 */
  openAccountBrowser(accountId: string): Promise<AccountBrowserOpenResult> {
    return request<AccountBrowserOpenResult>(
      `/api/accounts/${encodeURIComponent(accountId)}/open-browser`,
      { method: 'POST' },
    )
  },

  /** 打开真浏览器窗口登录一次，成功后自动抓取新 Cookie */
  browserLogin(accountId: string): Promise<{
    started: boolean
    manual_only?: boolean
    error?: string
    opened_browser?: AccountBrowserOpenResult
  }> {
    return request(
      `/api/accounts/${encodeURIComponent(accountId)}/browser-login`,
      { method: 'POST' },
    )
  },

  browserLoginStatus(accountId: string, signal?: AbortSignal): Promise<{
    running: boolean
    ok?: boolean
    needs_login?: boolean
    url?: string
    count?: number
    error?: string
    has_profile?: boolean
  }> {
    return request(`/api/accounts/${encodeURIComponent(accountId)}/browser-status`, {
      signal,
    })
  },

  /** 无头浏览器打开 AI Studio，让 Google 重新下发 Cookie */
  browserRefresh(accountId: string): Promise<{
    ok: boolean
    needs_login: boolean
    changed?: number
    changed_names?: string[]
    error?: string
    url?: string
  }> {
    return request(`/api/accounts/${encodeURIComponent(accountId)}/browser-refresh`, {
      method: 'POST',
    })
  },

  refreshCookies(accountIds?: string[]): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>('/pool/cookies/refresh', {
      method: 'POST',
      body: JSON.stringify(accountIds && accountIds.length ? accountIds : null),
    })
  },

  liveModels(probe = false, refresh = false): Promise<LiveModelsResponse> {
    const qs = `probe=${probe ? 'true' : 'false'}&refresh=${refresh ? 'true' : 'false'}`
    return request<LiveModelsResponse>(`/pool/models/live?${qs}`, {
      method: 'POST',
    })
  },

  clearErrors(): Promise<{ ok: boolean; cleared: number }> {
    return request<{ ok: boolean; cleared: number }>('/pool/errors', { method: 'DELETE' })
  },

  modelQuotas(chatOnly = true): Promise<ModelQuotasResponse> {
    return request<ModelQuotasResponse>(`/pool/model-quotas?chat_only=${chatOnly ? 'true' : 'false'}`)
  },

  updateModelCatalog(
    payload: Partial<ModelCatalogConfig>,
  ): Promise<{ ok: boolean; model_catalog: ModelCatalogConfig }> {
    return request<{ ok: boolean; model_catalog: ModelCatalogConfig }>('/pool/model-catalog', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  logs(limit = 200, level?: string): Promise<BackendLogsResponse> {
    const qs = new URLSearchParams({ limit: String(limit) })
    if (level && level !== 'ALL') qs.set('level', level)
    return request<BackendLogsResponse>(`/pool/logs?${qs.toString()}`)
  },

  clearLogs(): Promise<{ ok: boolean; cleared: number }> {
    return request<{ ok: boolean; cleared: number }>('/pool/logs', { method: 'DELETE' })
  },

  accessAudit(params?: {
    limit?: number
    decision?: 'all' | 'blocked' | 'allowed'
    scope?: string
    q?: string
  }): Promise<AccessAuditListResponse> {
    const qs = new URLSearchParams()
    qs.set('limit', String(params?.limit ?? 200))
    if (params?.decision && params.decision !== 'all') qs.set('decision', params.decision)
    if (params?.scope && params.scope !== 'all') qs.set('scope', params.scope)
    if (params?.q && params.q.trim()) qs.set('q', params.q.trim())
    return request<AccessAuditListResponse>(`/pool/access-audit?${qs.toString()}`)
  },

  clearAccessAudit(): Promise<{ ok: boolean; cleared: number }> {
    return request<{ ok: boolean; cleared: number }>('/pool/access-audit', { method: 'DELETE' })
  },

  /** 用户确认已完成 Google 身份验证：清除标记并重新启用账号 */
  markAccountVerified(accountId: string): Promise<{ id: string; enabled: boolean; needs_verification: boolean }> {
    return request<{ id: string; enabled: boolean; needs_verification: boolean }>(
      `/api/accounts/${encodeURIComponent(accountId)}/verify`,
      { method: 'POST' },
    )
  },

  networkInfo(): Promise<NetworkInfoResponse> {
    return request<NetworkInfoResponse>('/pool/network-info')
  },

  updateNetworkAccess(
    payload: Partial<NetworkAccessConfig>,
  ): Promise<{ ok: boolean; network_access: NetworkAccessConfig }> {
    return request<{ ok: boolean; network_access: NetworkAccessConfig }>('/pool/network-access', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },
}
