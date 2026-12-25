export interface ModelDailyDetail {
  requests: number
  success: number
  rate_limited: number
  errors: number
  prompt_tokens: number
  completion_tokens: number
  reasoning_tokens: number
  cached_tokens: number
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

export interface UnsupportedModelInfo {
  remaining: number
  reason?: string
  until?: string | null
}

export interface AccountRotationStats {
  name?: string
  email?: string | null
  auth_user?: string
  tier?: string
  is_trial?: boolean
  enabled?: boolean
  group?: string
  notes?: string
  requests: number
  success: number
  rate_limited: number
  errors: number
  today_total_requests?: number
  today_total_tokens?: number
  last_used?: string | null
  last_rate_limited?: string | null
  is_available?: boolean
  session_expired?: boolean
  auth_errors?: number
  network_faults?: number
  network_avoid_remaining?: number
  cooldown_remaining?: number
  model_cooldowns?: Record<string, number>
  unsupported_models?: Record<string, UnsupportedModelInfo>
  today_models?: Record<string, ModelDailyDetail>
  tier_default_limit?: number
  model_requests?: Record<string, number>
  model_rate_limited?: Record<string, number>
  model_drip_mode?: Record<string, boolean>
}

export interface RotationStatusResponse {
  enabled: boolean
  mode: string
  accounts: Record<string, AccountRotationStats>
  message?: string
}

export interface ClearCooldownRequest {
  account_id?: string
  model?: string
}
