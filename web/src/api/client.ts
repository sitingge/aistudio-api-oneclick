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

export async function request<T>(url: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers || {})
  const token = getToken()

  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${encodeHeaderToken(token)}`)
  }

  if (!headers.has('Content-Type') && !(options.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json')
  }

  if (!headers.has('Accept')) {
    headers.set('Accept', 'application/json')
  }

  const response = await fetch(url, {
    ...options,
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

    if (response.status === 401) {
      clearToken()
      if (onUnauthorizedHandler) {
        onUnauthorizedHandler()
      } else if (typeof window !== 'undefined' && !window.location.pathname.startsWith('/login')) {
        const redirect = encodeURIComponent(window.location.pathname + window.location.search)
        window.location.href = `/login?redirect=${redirect}`
      }
    } else if (
      response.status === 403 &&
      (errorCode === 'admin_ip_not_whitelisted' ||
        errorCode === 'admin_ip_blacklisted' ||
        errorCode === 'remote_admin_requires_password')
    ) {
      if (typeof window !== 'undefined' && !window.location.pathname.startsWith('/login')) {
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
