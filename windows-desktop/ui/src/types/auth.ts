export type AdminAccessMode = 'off' | 'whitelist' | 'blacklist'
export type AdminAuthSource = 'env' | 'ui' | 'none'

export interface AdminPasswordStatus {
  auth_enabled: boolean
  source: AdminAuthSource
  can_edit_in_ui: boolean
  updated_at?: string
  updated_by_ip?: string
}

export interface AuthCheckResponse {
  auth_enabled: boolean
  auth_source?: AdminAuthSource
  client_ip?: string
  admin_access_allowed?: boolean
  admin_access_mode?: AdminAccessMode
  admin_access_code?: string
  admin_access_message?: string
  can_request_approval?: boolean
  approval_pending?: boolean
}

export interface RequestAccessResponse {
  ok: boolean
  status: 'allowed' | 'pending'
  client_ip: string
  message: string
}

export interface AdminAccessRule {
  ip: string
  note: string
  added_at: string
  added_by_ip: string
}

export interface AdminAccessPendingItem {
  ip: string
  note: string
  user_agent: string
  first_seen_at: string
  last_seen_at: string
  attempts: number
  last_path: string
}

export interface AdminAccessSnapshot {
  mode: AdminAccessMode
  always_allow_localhost: boolean
  current_ip: string
  whitelist: AdminAccessRule[]
  blacklist: AdminAccessRule[]
  pending: AdminAccessPendingItem[]
  password_status?: AdminPasswordStatus
}
