export class ApiError extends Error {
  status: number
  detail: string

  constructor(status: number, detail: string) {
    super(detail)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

const TOKEN_KEY = 'asp_api_token'

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) || ''
}

export function setToken(token: string): void {
  if (token.trim()) {
    localStorage.setItem(TOKEN_KEY, token.trim())
  } else {
    localStorage.removeItem(TOKEN_KEY)
  }
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

type UnauthorizedHandler = () => void
let onUnauthorizedHandler: UnauthorizedHandler | null = null

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  onUnauthorizedHandler = handler
}

export function encodeHeaderToken(token: string): string {
  if (!token) return ''
  let asciiOnly = true
  for (let i = 0; i < token.length; i += 1) {
    if (token.charCodeAt(i) > 0x7f) {
      asciiOnly = false
      break
    }
  }
  if (asciiOnly) return token
  const bytes = new TextEncoder().encode(token)
  let out = ''
  for (let i = 0; i < bytes.length; i += 1) {
    out += String.fromCharCode(bytes[i])
  }
  return out
}

const ADMIN_BLOCKED_CODES = new Set([
  'admin_ip_not_whitelisted',
  'admin_ip_blacklisted',
  'remote_admin_requires_password',
  'admin_config_corrupted',
])

export interface RequestOptions extends RequestInit {
  skipAuthRedirect?: boolean
}

export async function request<T>(url: string, options: RequestOptions = {}): Promise<T> {
  const { skipAuthRedirect = false, ...fetchOptions } = options
  const headers = new Headers(fetchOptions.headers || {})
  const token = getToken()

  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${encodeHeaderToken(token)}`)
  }

  if (!headers.has('Content-Type') && !(fetchOptions.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json')
  }

  if (!headers.has('Accept')) {
    headers.set('Accept', 'application/json')
  }

  const sentAuthorization = headers.get('Authorization') || ''

  const response = await fetch(url, {
    ...fetchOptions,
    headers,
  })

  if (!response.ok) {
    let errorDetail = `请求失败 (${response.status})`
    let errorCode = ''
    try {
      const errJson = await response.json()
      if (errJson && typeof errJson.detail === 'string') {
        errorDetail = errJson.detail
      } else if (errJson && typeof errJson.detail === 'object' && errJson.detail !== null) {
        if (typeof errJson.detail.message === 'string') {
          errorDetail = errJson.detail.message
        }
        if (typeof errJson.detail.code === 'string') {
          errorCode = errJson.detail.code
        }
      } else if (errJson && typeof errJson.error?.message === 'string') {
        errorDetail = errJson.error.message
      }
      if (!errorCode && errJson && typeof errJson.error?.reason === 'string') {
        errorCode = errJson.error.reason
      }
    } catch {
      // ignore json parse error
    }

    // 请求发出后用户可能已经（在本页或其他标签页）用新密码登录：
    // 旧密码的迟到 401 不能清掉刚保存的新密码，否则会反复被踢回登录页
    const savedToken = getToken()
    const tokenReplaced =
      savedToken !== '' && sentAuthorization !== `Bearer ${encodeHeaderToken(savedToken)}`

    if (!skipAuthRedirect && response.status === 401 && !tokenReplaced) {
      clearToken()
      if (onUnauthorizedHandler) {
        onUnauthorizedHandler()
      } else if (typeof window !== 'undefined' && !window.location.pathname.startsWith('/login')) {
        const redirect = encodeURIComponent(window.location.pathname + window.location.search)
        window.location.href = `/login?redirect=${redirect}`
      }
    } else if (
      !skipAuthRedirect &&
      (response.status === 403 || response.status === 503) &&
      ADMIN_BLOCKED_CODES.has(errorCode)
    ) {
      if (onUnauthorizedHandler) {
        onUnauthorizedHandler()
      } else if (typeof window !== 'undefined' && !window.location.pathname.startsWith('/login')) {
        const redirect = encodeURIComponent(window.location.pathname + window.location.search)
        window.location.href = `/login?redirect=${redirect}`
      }
    }

    throw new ApiError(response.status, errorDetail)
  }

  // 204 No Content
  if (response.status === 204) {
    return {} as T
  }

  return response.json()
}
