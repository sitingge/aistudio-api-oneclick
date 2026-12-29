export interface PoolSummary {
  total: number
  enabled: number
  disabled: number
  available: number
  cooling: number
  session_expired: number
  network_hold: number
}

export interface QuotaResetInfo {
  timezone: string
  hour: number
  minute: number
  local_time: string
  timezone_offset?: string
  next_reset_at?: string
  next_reset_beijing?: string
  seconds_remaining: number
  quota_date_key: string
}

export interface NetworkPolicy {
  same_account_retries: number
  retry_backoff_seconds: number
  rotate_after: number
  avoid_seconds: number
}

export interface ProtocolInfo {
  base_url: string
  example_path: string
  auth_headers: string[]
}

export interface PoolOverview {
  pool: PoolSummary
  quota_reset: QuotaResetInfo
  network_policy: NetworkPolicy
  models_cooling: Record<string, number>
  verification?: VerificationInfo
  protocols: {
    google: ProtocolInfo
    openai: ProtocolInfo
  }
  server_time: number
}

export interface PoolImportWarning {
  index: number
  missing: string[]
  recommended: string[]
  message: string
}

export interface PoolImportResult {
  ok: boolean
  created?: { id: string; name: string; index: number; verdict?: string; verdict_note?: string }[]
  imported_count: number
  failed_count: number
  total_blocks: number
  accounts: Array<{ id: string; name: string; index: number }>
  failed: Array<{ index: number; reason: string }>
  warnings?: PoolImportWarning[]
  warning_count?: number
  pairing_note?: string
}

export interface PoolBulkResult {
  ok: boolean
  action: string
  affected: number
  account_ids: string[]
}

export interface QuotaResetUpdate {
  timezone?: string
  hour?: number
  minute?: number
}

export interface AntiTruncationConfig {
  enabled: boolean
  ignore_client_max_tokens: boolean
}

export interface FakeStreamConfig {
  enabled: boolean
  chunk_chars: number
  chunk_delay_ms: number
}

export interface AutoRetryConfig {
  enabled: boolean
  max_retries: number
}

export interface CacheReplayConfig {
  enabled: boolean
  ttl_seconds: number
  max_entries: number
}

export interface HideNativeThinkingConfig {
  enabled: boolean
}

export interface CacheReplayStats {
  active: number
  ready: number
}

export interface EnhancementsConfig {
  anti_truncation: AntiTruncationConfig
  fake_stream: FakeStreamConfig
  auto_retry?: AutoRetryConfig
  cache_replay?: CacheReplayConfig
  hide_native_thinking?: HideNativeThinkingConfig
}

export interface ModelAliasesConfig {
  enabled: boolean
  fallback: string
  mapping: Record<string, string>
}

export interface PoolEnhancementsResponse {
  enhancements: EnhancementsConfig
  model_aliases: ModelAliasesConfig
  cache_replay_stats?: CacheReplayStats
}

export interface ExperimentalRoutingConfig {
  enabled: boolean
  prefer_free_for_unassigned: boolean
  same_tier_failover: boolean
  independent_model_quotas: boolean
  account_models: Record<string, string[]>
}

export interface ExperimentalRoutingAccount {
  id: string
  name: string
  email: string | null
  auth_user: string
  tier: string
  enabled: boolean
  assigned_models: string[]
  today_models: Record<string, PoolModelUsage>
}

export interface ExperimentalRoutingModelOption {
  id: string
  displayName: string
  chat?: boolean
  required_tiers: string[]
}

export interface ExperimentalRoutingResponse {
  routing: ExperimentalRoutingConfig
  accounts: ExperimentalRoutingAccount[]
  hidden_disabled_count?: number
  available_models: ExperimentalRoutingModelOption[]
}

export interface CookieKeepaliveRow {
  id: string
  email: string | null
  auth_user: string
  enabled: boolean
  needs_verification: boolean
  age_minutes: number | null
  ok?: boolean
  changed?: boolean
  status?: number | null
  error?: string | null
  note?: string | null
  psidts_changed?: boolean
  checked_at_text?: string | null
  last_ok_text?: string | null
  extension_bound?: boolean
  bound_browser_label?: string | null
}

export interface BrowserAccountSummary {
  id: string
  name: string
  email: string | null
  auth_user: string
  tier: string
  enabled: boolean
  cookie_id: string | null
}

export interface BrowserProfileInfo {
  profile_key: string
  browser: string
  browser_name: string
  profile_dir: string
  profile_name: string
  display_name: string
  gaia_email: string
  extension_installed: boolean
  extension_enabled: boolean
  auto_launch: boolean
  connected?: boolean
  instance_id?: string | null
  accounts?: BrowserAccountSummary[]
  account_count?: number
}

export interface BrowserInstanceInfo {
  instance_id: string
  browser_hint: string
  browser_label: string
  connected: boolean
  extension_version: string | null
  last_sync_at: number | null
  cookie_ids: string[]
  accounts: BrowserAccountSummary[]
}

export interface AccountBrowserOpenResult {
  ok: boolean
  account_id?: string
  auth_user?: string
  profile_key?: string
  browser_label?: string
  browser_exe?: string
  profile_dir?: string
  url?: string
  error?: string
}

export interface BrowsersOverviewResponse {
  profiles: BrowserProfileInfo[]
  instances: BrowserInstanceInfo[]
  cookie_id_to_browser: Record<string, string>
  connected_count: number
}

export interface ExtensionVersionMismatchItem {
  instance_id: string
  browser_hint: string
  browser_label: string
  installed_version: string | null
  expected_version: string
  extensions_page_url: string
  extension_dir: string
  supports_auto_reload?: boolean
  can_restart_browser?: boolean
  firefox_install_mode?: 'permanent' | 'temporary' | null
  profile_dir?: string | null
}

export interface ConnectedExtensionInstance {
  instance_id: string
  browser_hint: string | null
  browser_label: string | null
  extension_version: string | null
  expected_version?: string | null
  version_mismatch?: boolean
  last_seen_age_seconds: number
}

export interface ExtensionPairingTokenResponse {
  token: string
  allowed_moz_origins: string[]
}

export interface ExtensionSyncStatus {
  connected: boolean
  connected_count?: number
  connected_instances?: ConnectedExtensionInstance[]
  last_seen_at: number | null
  last_seen_age_seconds: number | null
  extension_id: string
  firefox_extension_id?: string
  extension_version: string | null
  bundled_extension_version?: string | null
  bundled_firefox_extension_version?: string | null
  version_mismatch?: boolean
  mismatched_instances?: ExtensionVersionMismatchItem[]
  server_boot_id?: string | null
  browser_hint: string | null
  last_sync_at: number | null
  last_sync_result: {
    ok?: boolean
    message?: string
    updated_count?: number
    skipped_unmatched?: boolean
    matched_accounts?: { id: string; name: string; email?: string | null }[]
  } | null
  consent?: 'accepted' | 'declined' | null
  preferred_browser?: 'chrome' | 'edge' | 'firefox' | null
  pg_url: string
}

export interface CookieKeepalive {
  config: {
    enabled: boolean
    interval_minutes: number
    refresh_on_expired: boolean
    browser_mode?: 'hidden' | 'headless' | 'off'
    browser_interval_minutes?: number
    extension_interval_minutes?: number
  }
  running: boolean
  last_run_text: string | null
  last_duration_ms: number | null
  ok: number
  failed: number
  changed: number
  errors: { account_id: string; time: string; error: string }[]
  rows: CookieKeepaliveRow[]
}

export interface ActivityTimelineEvent {
  ts: number
  time: string
  offset_ms: number
  stage: string
  detail: string
}

export interface ActivityEntry {
  id: string
  ts?: number
  received_at?: number
  time: string
  received_time?: string
  received_full_time?: string
  protocol: string
  method?: string | null
  path?: string | null
  client_ip?: string | null
  api_key_label?: string | null
  requested_model?: string | null
  model: string | null
  mode: string
  thinking?: string | null
  stream: boolean
  message_count?: number | null
  attempts?: number
  status: 'active' | 'ok' | 'error' | 'aborted'
  http_status: number | null
  finish_reason?: string | null
  prompt_tokens: number
  completion_tokens: number
  reasoning_tokens?: number
  cached_tokens?: number
  cache_hit_percent?: number
  cache_replay_hit?: boolean
  total_tokens: number
  upstream_started_at?: number | null
  upstream_started_time?: string | null
  first_token_at?: number | null
  first_token_time?: string | null
  first_token_kind?: 'thinking' | 'body' | 'complete' | string | null
  finished_at?: number | null
  finished_time?: string | null
  finished_full_time?: string | null
  prepare_ms?: number | null
  sign_ms?: number | null
  pre_sign_ms?: number | null
  sign_pool_state?: 'hot' | 'cold' | 'cached' | string | null
  upstream_wait_ms?: number | null
  ttft_ms?: number | null
  generation_ms?: number | null
  duration_ms: number | null
  elapsed_ms?: number | null
  tokens_per_sec?: number | null
  tokens_per_sec_basis?: 'generation' | 'upstream' | 'upstream_with_thinking' | string | null
  error: string | null
  account_id: string | null
  account_email: string | null
  auth_user: string | null
  events?: ActivityTimelineEvent[]
}

export interface ActivitySnapshot {
  active: number
  capacity: number
  items: ActivityEntry[]
  totals: {
    ok: number
    error: number
    aborted?: number
    avg_ms: number
    avg_ttft_ms?: number
    cached_requests?: number
    total_cached_tokens?: number
  }
}

export interface LiveModel {
  id: string
  displayName: string
  chat: boolean
  input_limit: number | null
  output_limit: number | null
  tier: string | null
  probe: string | null
  variants: string[]
  thinking_levels?: string[]
  default_thinking_level?: string | null
  thinking_levels_source?: string
}

export interface LiveModelsResponse {
  ok: boolean
  count: number
  elapsed_ms: number
  source: string
  probed: boolean
  account: { id?: string | null; email?: string | null; auth_user?: string | null; tier?: string | null }
  warnings: string[]
  models: LiveModel[]
}

export interface VerificationAccount {
  id: string
  name: string
  email: string | null
  auth_user: string
  tier: string
  enabled: boolean
  reason: string | null
  kind?: 'captcha' | 'account'
  verify_url: string
}

export interface VerificationInfo {
  count: number
  accounts: VerificationAccount[]
}

export interface ErrorRecord {
  id: string
  ts: number
  time: string
  method: string
  path: string
  status: number
  code: string | null
  message: string
  model: string | null
  account_id: string | null
  auth_user: string | null
  account_email?: string | null
  client_ip?: string | null
  duration_ms: number | null
  source: string
  upstream_body: string | null
  detail: string | null
  traceback: string | null
  exc_type: string | null
}

export interface ErrorListResponse {
  items: ErrorRecord[]
  count: number
  capacity: number
  totals: Record<string, number>
}

/** 单账号在某模型上的当日额度明细（对应后端 today_models 字段） */
export interface PoolModelUsage {
  requests: number
  success: number
  rate_limited: number
  errors: number
  total_tokens: number
  configured_quota: number
  configured_token_quota?: number | null
  quota_used_percent: number
  token_quota_used_percent?: number
  cooldown_remaining: number
  cooldown_until?: string | null
  drip_mode: boolean
  is_available: boolean
  last_limit_metric?: string | null
  last_limit_unit?: string | null
  last_limit_dimension?: string | null
  last_limit_reason?: string | null
  last_limit_badge?: string | null
}

export interface ModelQuotaAccountDetail {
  id: string
  email: string
  auth_user: string
  tier: string
  used: number
  quota: number
  remaining: number
  cooldown: number
}

export interface ImageModelDefaults {
  aspect_ratio: string
  image_size: string
}

export interface ImageModelCapabilities {
  is_image: boolean
  aspect_ratios: string[]
  resolutions: string[]
}

export interface ModelCatalogConfig {
  disabled_categories: string[]
  disabled_models: string[]
  disabled_variants: Record<string, string[]>
  enabled_thinking_variants: Record<string, Record<string, string[]>>
  image_defaults?: Record<string, { aspect_ratio?: string; image_size?: string }>
  enabled_image_variants?: Record<string, Record<string, string[]>>
}

export interface ModelCategoryInfo {
  key: string
  label: string
  description: string
  enabled: boolean
  model_count: number
  available_count: number
}

export interface ModelQuotaCatalogState {
  category_enabled: boolean
  model_enabled: boolean
  variants_enabled: Record<string, boolean>
  thinking_enabled: Record<string, string[]>
  image_default?: ImageModelDefaults | null
  image_variants_enabled?: Record<string, string[]> | null
}

export interface ModelQuotaCard {
  id: string
  displayName: string
  chat: boolean
  is_image?: boolean
  supports_anti_truncation?: boolean
  image_capabilities?: ImageModelCapabilities | null
  thinking_levels?: string[]
  default_thinking_level?: string | null
  thinking_levels_source?: string
  category?: string
  category_label?: string
  is_4n?: boolean
  status: 'available' | 'low' | 'cooling' | 'locked' | 'unavailable'
  total_quota: number
  used_requests: number
  remaining_requests: number
  remain_pct: number
  eligible_accounts: number
  available_accounts: number
  cooling_accounts: number
  total_tokens: number
  required_tiers: string[]
  variants: string[]
  catalog?: ModelQuotaCatalogState
  accounts: ModelQuotaAccountDetail[]
}

export interface ModelQuotasResponse {
  ok: boolean
  count: number
  quota_reset: QuotaResetInfo
  categories?: ModelCategoryInfo[]
  model_catalog?: ModelCatalogConfig
  models: ModelQuotaCard[]
}

export interface BackendLogEntry {
  id: number
  ts: number
  time: string
  level: string
  logger: string
  message: string
}

export interface BackendLogsResponse {
  level: string
  count: number
  items: BackendLogEntry[]
}

export interface AccessAuditEntry {
  id: string
  ts: number
  time: string
  decision: 'blocked' | 'allowed'
  scope: 'admin' | 'api' | 'csrf' | 'access_request' | string
  client_ip: string
  ip_source: string
  method: string
  path: string
  last_path?: string
  status: number
  code: string
  reason: string
  identity?: string | null
  user_agent?: string | null
  repeat_count?: number
}

export interface AccessAuditListResponse {
  count: number
  capacity: number
  totals: {
    blocked: number
    allowed: number
    total: number
    buffer_blocked?: number
    buffer_allowed?: number
  }
  items: AccessAuditEntry[]
}

export interface PoolAccountRow {
  id: string
  name: string
  email: string | null
  auth_user: string
  tier: string
  enabled: boolean
  needs_verification?: boolean
  verification_reason?: string | null
  group: string
  today_total_requests: number
  today_total_tokens: number
  is_available: boolean
  session_expired: boolean
  network_faults: number
  network_avoid_remaining: number
  cooldown_remaining: number
  model_cooldowns: Record<string, number>
  today_models: Record<string, PoolModelUsage>
  tier_default_limit?: number
  model_requests: Record<string, number>
  last_used: string | null
  last_rate_limited: string | null
}

export interface NetworkAccessConfig {
  mode: 'lan' | 'public' | 'domain'
  public_host: string
  custom_domain: string
}

export interface NetworkInfoResponse {
  port: number
  listen_host: string
  configured_port?: number
  configured_host?: string
  env_port_override?: boolean
  env_host_override?: boolean
  lan_ips: string[]
  primary_lan_ip: string | null
  current_origin: string
  api_key_configured: boolean
  api_key_count: number
  web_password_configured: boolean
  web_password_source?: string
  network_access?: NetworkAccessConfig
  firewall_cmd_ps: string
}
