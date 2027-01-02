import { encodeHeaderToken, request } from './client.ts'
import type { AuthCheckResponse, RequestAccessResponse, StatsResponse } from '@/types'

export const authApi = {
  checkAuth(): Promise<AuthCheckResponse> {
    return request<AuthCheckResponse>('/auth/check')
  },

  requestAccess(note: string): Promise<RequestAccessResponse> {
    return request<RequestAccessResponse>('/auth/request-access', {
      method: 'POST',
      body: JSON.stringify({ note }),
    })
  },

  verifyToken(token: string): Promise<StatsResponse> {
    return request<StatsResponse>('/stats', {
      skipAuthRedirect: true,
      headers: {
        Authorization: `Bearer ${encodeHeaderToken(token)}`,
      },
    })
  },
}
