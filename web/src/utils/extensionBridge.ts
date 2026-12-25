/**
 * 本机控制台 -> 本机浏览器扩展密码同步桥接（适配 Chrome / Edge / Firefox）。
 *
 * 安全约束：仅在当前页面为本机 http://127.0.0.1 / http://localhost / http://[::1] 时发送；
 * 绝不向任何远程域名或 HTTPS 公网来源推送密码。
 *
 * 双通道推送：
 * 1) window.postMessage -> 由扩展 content_bridge.js 转发给 background.js（Chrome / Edge / Firefox 通用）；
 * 2) chrome.runtime.sendMessage(EXTENSION_ID, ...) -> Chrome / Edge 即使页面在扩展升级前打开也能直达。
 */

const CHROMIUM_EXTENSION_ID = 'pofkahaefknkpngnlamncaghpekkdola'
const LOCAL_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]', '::1'])

function isLocalConsoleOrigin(): boolean {
  if (typeof window === 'undefined' || !window.location) return false
  if (window.location.protocol !== 'http:') return false
  return LOCAL_HOSTS.has((window.location.hostname || '').toLowerCase())
}

export function syncPasswordToLocalExtensions(webPassword: string): void {
  if (!isLocalConsoleOrigin()) return
  const cleanPwd = typeof webPassword === 'string' ? webPassword.trim() : ''
  const origin = window.location.origin

  // 通道 1：content_bridge.js（Chrome / Edge / Firefox 全兼容）
  try {
    window.postMessage(
      {
        source: 'aistudio-console',
        type: 'sync-web-password',
        webPassword: cleanPwd,
        baseUrl: origin,
      },
      origin,
    )
  } catch {
    // 忽略跨域或环境异常
  }

  // 通道 2：Chrome / Edge externally_connectable 直连兜底
  try {
    const win = window as unknown as {
      chrome?: {
        runtime?: {
          sendMessage?: (
            extensionId: string,
            message: Record<string, unknown>,
            callback?: (resp?: unknown) => void,
          ) => void
          lastError?: unknown
        }
      }
    }
    const sendMsg = win.chrome?.runtime?.sendMessage
    if (typeof sendMsg === 'function') {
      sendMsg(
        CHROMIUM_EXTENSION_ID,
        {
          type: 'sync-web-password',
          webPassword: cleanPwd,
          baseUrl: origin,
        },
        () => {
          void win.chrome?.runtime?.lastError
        },
      )
    }
  } catch {
    // 扩展未安装或浏览器不支持 externally_connectable（如 Firefox）时静默忽略
  }
}
