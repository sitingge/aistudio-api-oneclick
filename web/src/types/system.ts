export interface ProxyStatus {
  url: string | null
  configured: boolean
  source: string
  source_label: string
  runtime_direct: boolean
  env_direct: boolean
  forced_direct: boolean
  system_proxy_enabled: boolean
}

export interface SystemConfig {
  port: number
  signer_mode?: string
  signer_ready?: boolean
  signer_running?: boolean
  proxy_configured: boolean
  proxy_url?: string | null
  proxy_source?: string
  proxy_source_label?: string
  proxy?: ProxyStatus
  auth_enabled: boolean
  yaml_content: string
  yaml_hash?: string
  log_level?: string
  dump_requests?: boolean
  debug_env_active?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigRequest {
  level?: string
  dump_requests?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigResponse {
  ok: boolean
  log_level: string
  dump_requests: boolean
  debug_env_active: boolean
  dump_to_file: boolean
  dump_dir: string
}

export interface HealthCheckResponse {
  status: string
}
export interface ApiKeyModelLimit {
  rpm_limit: number
  daily_limit: number
  total_limit: number
}

export interface ApiKeyModelUsage {
  total: number
  today: number
  rpm_current: number
}

export interface ApiKeyUsageSummary {
  date_key: string
  total_requests: number
  today_requests: number
  rpm_current: number
  models: Record<string, ApiKeyModelUsage>
}

export type ApiKeyExpireUnit = 'none' | 'minutes' | 'hours' | 'days'

export interface ApiKeyItem {
  name: string
  key: string
  created_at?: string | null
  created_by_ip?: string | null
  expires_at?: string | null
  enabled?: boolean
  allowed_models?: string[]
  rpm_limit?: number
  daily_limit?: number
  total_limit?: number
  model_limits?: Record<string, ApiKeyModelLimit>
  usage?: ApiKeyUsageSummary | null
}

export interface CreateApiKeyRequest {
  name?: string
  key?: string
  template_id?: string | null
  enabled?: boolean
  allowed_models?: string[]
  rpm_limit?: number
  daily_limit?: number
  total_limit?: number
  model_limits?: Record<string, ApiKeyModelLimit>
  expires_at?: string | null
  expires_in_minutes?: number | null
  expires_in_hours?: number | null
  expires_in_days?: number | null
  never_expire?: boolean
}

export interface UpdateApiKeyRequest {
  name?: string
  enabled?: boolean
  allowed_models?: string[]
  rpm_limit?: number
  daily_limit?: number
  total_limit?: number
  model_limits?: Record<string, ApiKeyModelLimit>
  expires_at?: string | null
  expires_in_minutes?: number | null
  expires_in_hours?: number | null
  expires_in_days?: number | null
  clear_expires_at?: boolean
}

export interface ApiKeyTemplate {
  id: string
  name: string
  description?: string
  key_name_prefix: string
  enabled: boolean
  allowed_models: string[]
  rpm_limit: number
  daily_limit: number
  total_limit: number
  model_limits: Record<string, ApiKeyModelLimit>
  default_expire_value: number
  default_expire_unit: ApiKeyExpireUnit
  created_at?: string | null
  updated_at?: string | null
}

export interface CreateApiKeyTemplateRequest {
  name: string
  description?: string
  key_name_prefix?: string
  enabled?: boolean
  allowed_models?: string[]
  rpm_limit?: number
  daily_limit?: number
  total_limit?: number
  model_limits?: Record<string, ApiKeyModelLimit>
  default_expire_value?: number
  default_expire_unit?: ApiKeyExpireUnit
}

export interface UpdateApiKeyTemplateRequest {
  name?: string
  description?: string
  key_name_prefix?: string
  enabled?: boolean
  allowed_models?: string[]
  rpm_limit?: number
  daily_limit?: number
  total_limit?: number
  model_limits?: Record<string, ApiKeyModelLimit>
  default_expire_value?: number
  default_expire_unit?: ApiKeyExpireUnit
}

export interface BatchCreateApiKeysRequest {
  count: number
  template_id?: string | null
  name_prefix?: string
  key_prefix?: string
  enabled?: boolean
  allowed_models?: string[]
  rpm_limit?: number
  daily_limit?: number
  total_limit?: number
  model_limits?: Record<string, ApiKeyModelLimit>
  expires_at?: string | null
  expires_in_minutes?: number | null
  expires_in_hours?: number | null
  expires_in_days?: number | null
  never_expire?: boolean
}

export interface BatchCreateApiKeysResponse {
  ok: boolean
  count: number
  items: ApiKeyItem[]
}

export interface LocalVersionInfo {
  app_version?: string
  version_summary?: string
  commit_sha: string
  short_sha: string
  updated_at: string
  updated_ts?: number | null
  source: string
}

export interface RemoteVersionInfo {
  commit_sha: string
  short_sha: string
  date_iso: string
  date_local: string
  message: string
}

export interface UpdateCommitItem {
  sha: string
  date: string
  message: string
}

export interface UpdateChangedFileItem {
  status: string
  filename: string
}

export interface ReleaseChannelSummary {
  tag_name: string
  name: string
  prerelease: boolean
  published_at: string
  published_local: string
  html_url?: string
  asset_name?: string
  asset_size?: number
  asset_url?: string
}

export interface SystemUpdateCheckResponse {
  ok: boolean
  source?: 'release' | 'branch'
  channel?: 'stable' | 'beta'
  local_release_type?: 'stable' | 'beta'
  effective_release_type?: 'stable' | 'beta'
  effective_release_label?: string
  is_channel_switch?: boolean
  switch_direction?: 'to_beta' | 'to_stable' | ''
  has_update: boolean
  app_version?: string
  version_summary?: string
  repo: string
  branch: string
  repo_url?: string
  local: LocalVersionInfo & {
    channel?: 'stable' | 'beta'
    release_tag?: string
    release_prerelease?: boolean
  }
  remote?: RemoteVersionInfo & {
    tag_name?: string
    name?: string
    body?: string
    prerelease?: boolean
    asset_name?: string
    asset_size?: number
    html_url?: string
  }
  available_channels?: {
    stable?: ReleaseChannelSummary | null
    beta?: ReleaseChannelSummary | null
  }
  commits?: UpdateCommitItem[]
  recent_commits?: UpdateCommitItem[]
  changed_files?: UpdateChangedFileItem[]
  in_docker?: boolean
  docker_supervised?: boolean
  docker_hot_update_supported?: boolean
  error?: string
}

export interface SystemUpdateApplyResponse {
  ok: boolean
  protocol_version?: number
  source?: 'release' | 'branch'
  channel?: 'stable' | 'beta'
  bootstrapped?: boolean
  repo: string
  branch: string
  remote?: RemoteVersionInfo & {
    tag_name?: string
    name?: string
    prerelease?: boolean
  }
  updated_count: number
  unchanged_count?: number
  skipped_count: number
  removed_count?: number
  updated_files?: string[]
  removed_files?: string[]
  failed_files: string[]
  extension_updated: boolean
  extension_changed_files?: string[]
  deps_updated: boolean
  deps_changed_files?: string[]
  signer_updated?: boolean
  signer_check?: { ok?: boolean; engine?: string; mode?: string; error?: string } | null
  in_docker?: boolean
  docker_hot_updated?: boolean
  docker_supervised?: boolean
  restarting?: boolean
  error?: string
}

export interface ServerListenConfig {
  listen_host: string
  listen_port: number
  configured_host: string
  configured_port: number
  env_port_override: boolean
  env_host_override: boolean
  restart_required: boolean
  can_auto_restart?: boolean
  ok?: boolean
  restarting?: boolean
  message?: string
}

export interface BrowserEnvBrowserItem {
  family: string
  label: string
  path: string
  source: string
}

export interface BrowserEnvInfo {
  ok: boolean
  platform: string
  is_linux: boolean
  arch: string
  distro_id: string
  distro_pretty: string
  pkg_manager: string | null
  is_docker: boolean
  is_wsl: boolean
  has_browser: boolean
  browsers: BrowserEnvBrowserItem[]
  selected_exe: string | null
  default_install_dir: string
  saved_install_dir: string | null
  can_auto_install: boolean
  has_root_or_sudo: boolean
  direct_rotate_active?: boolean
  trigger: string
  checked_at: number
  checked_at_text: string
  server_boot_id: string
}

export interface BrowserInstallResponse {
  ok: boolean
  browser?: string
  family?: string
  install_dir?: string
  installed_exe?: string | null
  in_docker?: boolean
  manual_command?: string
  env?: BrowserEnvInfo
  logs?: string[]
  error?: string
}

export interface StorageCategoryItem {
  id: string
  label: string
  description: string
  bytes: number
  size_text: string
  item_count: number
  recommended: boolean
  startup_auto: boolean
  risk: 'safe' | 'reinstallable' | string
}

export interface StorageBreakdownItem {
  id: string
  label: string
  bytes: number
  size_text: string
}

export interface StorageInspectResponse {
  ok: boolean
  platform: string
  project_root: string
  data_dir: string
  total_bytes: number
  total_size_text: string
  total_files: number
  reclaimable_bytes: number
  reclaimable_size_text: string
  disk_free_bytes: number
  disk_free_text: string
  disk_total_bytes: number
  disk_total_text: string
  categories: StorageCategoryItem[]
  breakdown: StorageBreakdownItem[]
  checked_at: number
  checked_at_text: string
}

export interface StorageCleanupResponse {
  ok: boolean
  categories: string[]
  freed_bytes: number
  freed_text: string
  deleted_items: number
  details: Record<string, { freed_bytes: number; freed_text: string; deleted_items: number }>
  warnings: string[]
  storage: StorageInspectResponse
}

export interface AutostartStatusResponse {
  ok: boolean
  supported: boolean
  enabled: boolean
  platform: string
  method: string
  method_label: string
  target_path: string
  detail: string
  message?: string
  error?: string
}
