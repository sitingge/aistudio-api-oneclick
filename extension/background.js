/**
 * AI Studio PG · Cookie 同步扩展（Chrome / Edge / Firefox 双端同步核心）
 *
 * 1. 每个浏览器/配置文件独立生成一个持久化 instanceId，并支持自定义别名（browserLabel），
 *    从而支持同一台电脑开多个浏览器配置文件各自登录多组 Google 账号。
 * 2. 本机回环网关直连免密通信；非回环远程网关支持 http:// 与 https://（必填目标网关管理密码）。
 * 3. 长轮询绑定 AbortController 超时并在修改配置/暂停时立即中止旧连接；Firefox 多容器严格按
 *    cookieStoreId 隔离邮箱映射；Chrome MV3 使用 storage.session 与 alarms 兜底休眠恢复。
 */

const extApi = typeof browser !== 'undefined' && browser?.runtime ? browser : chrome

const TARGET_PG_URL = 'https://aistudio.google.com/prompts/new_chat'
const TARGET_PG_REFRESH_URL = 'https://aistudio.google.com/prompts/new_chat?temporary=true'
const DEFAULT_BASE_URL = 'http://127.0.0.1:8080'
const ALARM_SYNC = 'aistudio-pg-periodic-sync'
const ALARM_KEEPALIVE = 'aistudio-pg-bridge-keepalive'
const ALARM_PASSIVE_SYNC = 'aistudio-pg-passive-sync'
const DEFAULT_INTERVAL_MINUTES = 30
const EXTENSION_VERSION = '2.3.11'
const PASSIVE_MIN_COOLDOWN_MS = 60_000
const REMOTE_AUTH_RETRY_INTERVAL_MS = 30 * 60 * 1000
const LONG_POLL_TIMEOUT_MS = 35_000
const GATEWAY_FETCH_TIMEOUT_MS = 15_000
const IMPORT_ALL_TIMEOUT_MS = 60_000

const SESSION_STATE_KEYS = [
  'lastPassivePushAt',
  'lastPushedFingerprint',
  'lastKnownAnchor',
  'skippedUnmatchedAnchor',
  'passiveSyncReason',
  'silentTempTabIds',
]

let pollLoopRunning = false
let pollLoopGeneration = 0
let activeLongPollController = null

let authStateLoaded = false
let authStateLoadPromise = null
let remoteAuthPaused = false
let remoteAuthPausedAt = 0
let localAuthPaused = false
let localAuthPausedAt = 0
let localAuthError = ''

let sessionStateLoaded = false
let sessionStateLoadPromise = null
let passiveSyncTimer = null
let passiveSyncReason = ''
let lastPassivePushAt = 0
let lastPushedFingerprint = ''
let lastKnownAnchor = ''
let skippedUnmatchedAnchor = ''
let refreshingNow = false
const silentTempTabIds = new Set()

function getSessionStorage() {
  try {
    return extApi?.storage?.session || null
  } catch {
    return null
  }
}

async function loadSessionState() {
  if (sessionStateLoaded) return
  if (!sessionStateLoadPromise) {
    sessionStateLoadPromise = (async () => {
      const store = getSessionStorage()
      if (!store) {
        sessionStateLoaded = true
        return
      }
      try {
        const stored = await store.get(SESSION_STATE_KEYS)
        if (stored && typeof stored === 'object') {
          const ts = Number(stored.lastPassivePushAt || 0)
          if (Number.isFinite(ts) && ts > lastPassivePushAt) {
            lastPassivePushAt = ts
          }
          if (typeof stored.lastPushedFingerprint === 'string' && !lastPushedFingerprint) {
            lastPushedFingerprint = stored.lastPushedFingerprint
          }
          if (typeof stored.lastKnownAnchor === 'string' && !lastKnownAnchor) {
            lastKnownAnchor = stored.lastKnownAnchor
          }
          if (typeof stored.skippedUnmatchedAnchor === 'string' && !skippedUnmatchedAnchor) {
            skippedUnmatchedAnchor = stored.skippedUnmatchedAnchor
          }
          if (typeof stored.passiveSyncReason === 'string' && !passiveSyncReason) {
            passiveSyncReason = stored.passiveSyncReason
          }
          if (Array.isArray(stored.silentTempTabIds)) {
            for (const tid of stored.silentTempTabIds) {
              if (typeof tid === 'number') silentTempTabIds.add(tid)
            }
          }
        }
      } catch {
        // 忽略 session storage 不可用场景
      } finally {
        sessionStateLoaded = true
      }
    })()
  }
  await sessionStateLoadPromise
}

async function persistSessionState(patch) {
  const store = getSessionStorage()
  if (!store) return
  try {
    await store.set(patch)
  } catch {
    // 忽略写入异常
  }
}

async function addSilentTempTab(tabId) {
  if (typeof tabId !== 'number') return
  silentTempTabIds.add(tabId)
  await persistSessionState({ silentTempTabIds: [...silentTempTabIds] })
}

async function removeSilentTempTab(tabId) {
  if (typeof tabId !== 'number') return
  silentTempTabIds.delete(tabId)
  await persistSessionState({ silentTempTabIds: [...silentTempTabIds] })
}

function isLocalHostname(hostname) {
  const host = String(hostname || '').trim().toLowerCase()
  return host === '127.0.0.1' || host === 'localhost' || host === '[::1]' || host === '::1'
}

function parseAndValidateGatewayUrl(urlStr, { allowInsecureRemoteHttp = true } = {}) {
  const raw = typeof urlStr === 'string' ? urlStr.trim() : ''
  if (!raw) {
    return {
      ok: false,
      baseUrl: DEFAULT_BASE_URL,
      isLocal: true,
      protocol: 'http:',
      error: '网关地址不能为空',
    }
  }
  let parsed
  try {
    parsed = new URL(raw)
  } catch {
    return {
      ok: false,
      baseUrl: '',
      isLocal: false,
      protocol: '',
      error: '网关地址格式无效，请输入完整的 http:// 或 https:// 地址',
    }
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return {
      ok: false,
      baseUrl: '',
      isLocal: false,
      protocol: parsed.protocol,
      error: '仅允许 http:// 或 https:// 协议的网关地址',
    }
  }
  const isLocal = isLocalHostname(parsed.hostname)
  const normalizedBase = `${parsed.origin}${parsed.pathname}`.replace(/\/+$/, '')
  if (false && !isLocal && parsed.protocol !== 'https:' && !allowInsecureRemoteHttp) {
    return {
      ok: false,
      baseUrl: normalizedBase,
      isLocal: false,
      protocol: parsed.protocol,
      error:
        '远程网关地址默认强制要求 https:// 加密传输；如确需在内网使用明文 HTTP，请先勾选高危风险确认框',
    }
  }
  return {
    ok: true,
    baseUrl: normalizedBase,
    isLocal,
    protocol: parsed.protocol,
    parsed,
    error: '',
  }
}

function isLocalGatewayUrl(urlStr) {
  if (!urlStr || typeof urlStr !== 'string') return true
  try {
    const parsed = new URL(urlStr.trim())
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false
    return isLocalHostname(parsed.hostname)
  } catch {
    return false
  }
}

function encodeHeaderToken(token) {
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

function buildGatewayHeaders(settings, extra = {}) {
  const headers = { ...extra }
  if (settings.isLocal) {
    // 本机回环直连免密
  } else if (settings.remotePassword) {
    headers.Authorization = `Bearer ${encodeHeaderToken(settings.remotePassword)}`
  }
  return headers
}

function extractResponseErrorCode(errText) {
  if (!errText || typeof errText !== 'string') return ''
  try {
    const parsed = JSON.parse(errText)
    if (parsed && typeof parsed === 'object') {
      if (parsed.detail && typeof parsed.detail === 'object' && typeof parsed.detail.code === 'string') {
        return parsed.detail.code
      }
      if (typeof parsed.code === 'string') {
        return parsed.code
      }
    }
  } catch {
    // 非 JSON 响应体
  }
  return ''
}

function abortActiveLongPoll() {
  pollLoopGeneration += 1
  pollLoopRunning = false
  if (activeLongPollController) {
    try {
      activeLongPollController.abort()
    } catch {
      // 忽略中止异常
    }
    activeLongPollController = null
  }
}

async function fetchWithTimeout(url, options = {}, timeoutMs = GATEWAY_FETCH_TIMEOUT_MS) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    return await fetch(url, { ...options, signal: controller.signal })
  } finally {
    clearTimeout(timer)
  }
}

async function loadAuthPauseState() {
  if (authStateLoaded) {
    return {
      remotePaused: remoteAuthPaused,
      remotePausedAt: remoteAuthPausedAt,
      localPaused: localAuthPaused,
      localPausedAt: localAuthPausedAt,
      localError: localAuthError,
    }
  }
  if (!authStateLoadPromise) {
    authStateLoadPromise = (async () => {
      try {
        const stored = await extApi.storage.local.get([
          'remoteAuthPaused',
          'remoteAuthPausedAt',
          'localAuthPaused',
          'localAuthPausedAt',
          'localAuthError',
        ])
        remoteAuthPaused = Boolean(stored.remoteAuthPaused)
        const rTs = Number(stored.remoteAuthPausedAt || 0)
        remoteAuthPausedAt = Number.isFinite(rTs) && rTs > 0 ? rTs : 0
        if (remoteAuthPaused && !remoteAuthPausedAt) {
          remoteAuthPausedAt = Date.now()
          await Promise.resolve(extApi.storage.local.set({ remoteAuthPausedAt })).catch(() => {})
        }

        localAuthPaused = Boolean(stored.localAuthPaused)
        const lTs = Number(stored.localAuthPausedAt || 0)
        localAuthPausedAt = Number.isFinite(lTs) && lTs > 0 ? lTs : 0
        localAuthError = typeof stored.localAuthError === 'string' ? stored.localAuthError : ''
      } catch {
        // 忽略读取异常
      } finally {
        authStateLoaded = true
      }
      return {
        remotePaused: remoteAuthPaused,
        remotePausedAt: remoteAuthPausedAt,
        localPaused: localAuthPaused,
        localPausedAt: localAuthPausedAt,
        localError: localAuthError,
      }
    })()
  }
  return authStateLoadPromise
}

async function setLocalAuthPaused(paused, message = '') {
  localAuthPaused = Boolean(paused)
  authStateLoaded = true
  if (localAuthPaused) {
    const now = Date.now()
    localAuthPausedAt = now
    const errMsg =
      message ||
      '请填入控制台的本机扩展配对令牌（可在 Web 控制台「Cookie 同步与续期」页一键复制）'
    localAuthError = errMsg
    abortActiveLongPoll()
    await extApi.storage.local.set({
      localAuthPaused: true,
      localAuthPausedAt: now,
      localAuthError: errMsg,
      lastResult: {
        ok: false,
        loggedIn: true,
        at: now,
        message: errMsg,
      },
    })
    await updateBadge('!', '#dc2626')
  } else {
    localAuthPausedAt = 0
    localAuthError = ''
    await extApi.storage.local.set({
      localAuthPaused: false,
      localAuthPausedAt: 0,
      localAuthError: '',
    })
  }
}

async function setRemoteAuthPaused(paused, message = '') {
  remoteAuthPaused = Boolean(paused)
  authStateLoaded = true
  if (remoteAuthPaused) {
    const now = Date.now()
    remoteAuthPausedAt = now
    abortActiveLongPoll()
    const errMsg =
      message ||
      '向其他设备推送 Cookie 必须填写正确的目标网关管理密码（已暂停同步，修改密码、改回本机地址或 30 分钟后自动重试）'
    await extApi.storage.local.set({
      remoteAuthPaused: true,
      remoteAuthPausedAt: now,
      remoteAuthError: errMsg,
      lastResult: {
        ok: false,
        loggedIn: true,
        at: now,
        message: errMsg,
      },
    })
    await updateBadge('!', '#dc2626')
  } else {
    remoteAuthPausedAt = 0
    await extApi.storage.local.set({
      remoteAuthPaused: false,
      remoteAuthPausedAt: 0,
      remoteAuthError: '',
    })
  }
}

async function shouldSkipDueToAuthPause(settings, { allowPeriodicRetry = false } = {}) {
  await loadAuthPauseState()
  if (!settings.urlValid) {
    return true
  }
  if (settings.isLocal) {
    if (remoteAuthPaused) {
      await setRemoteAuthPaused(false)
    }
    if (localAuthPaused) {
      await setLocalAuthPaused(false)
    }
    return false
  }
  if (localAuthPaused) {
    await setLocalAuthPaused(false)
  }
  if (!settings.remotePassword) {
    return true
  }
  if (!remoteAuthPaused) {
    return false
  }
  if (allowPeriodicRetry) {
    const now = Date.now()
    if (now - remoteAuthPausedAt >= REMOTE_AUTH_RETRY_INTERVAL_MS) {
      remoteAuthPausedAt = now
      await Promise.resolve(extApi.storage.local.set({ remoteAuthPausedAt: now })).catch(() => {})
      return false
    }
  }
  return true
}

function localTokenErrorMessage(status, errCode) {
  if (errCode === 'extension_token_required' || status === 401) {
    return '请填入控制台的本机扩展配对令牌（当前令牌缺失或已轮换失效）'
  }
  return '本机网关拒绝扩展接入（配对令牌无效或来源未授权），请重新填入控制台的本机扩展配对令牌'
}

async function triggerExtensionReload(cmd = {}) {
  const target = String(cmd?.target_version || '').trim()
  const force = Boolean(cmd?.force)
  try {
    const stored = await extApi.storage.local.get(['lastAutoReload'])
    const prev = stored.lastAutoReload
    if (
      !force &&
      prev &&
      prev.target === target &&
      Date.now() - Number(prev.at || 0) < 30_000
    ) {
      return
    }
    await extApi.storage.local.set({
      lastAutoReload: { target, at: Date.now() },
    })
  } catch {
    // 忽略存储写入异常
  }
  abortActiveLongPoll()
  try {
    const runtimeApi =
      typeof browser !== 'undefined' && browser?.runtime?.reload
        ? browser.runtime
        : chrome.runtime
    if (runtimeApi && typeof runtimeApi.reload === 'function') {
      runtimeApi.reload()
    }
  } catch (err) {
    console.warn('[pg-cookie-sync] 自动重载扩展失败', err)
  }
}

function detectBrowserHint() {
  const ua = (navigator.userAgent || '').toLowerCase()
  if (ua.includes('firefox/')) return 'firefox'
  if (ua.includes('edg/')) return 'edge'
  if (ua.includes('chrome/')) return 'chrome'
  return 'chromium'
}

function defaultBrowserLabel() {
  const hint = detectBrowserHint()
  if (hint === 'firefox') return 'Mozilla Firefox'
  if (hint === 'edge') return 'Microsoft Edge'
  if (hint === 'chrome') return 'Google Chrome'
  return 'Chromium'
}

function isDefaultCookieStore(storeId) {
  const hint = detectBrowserHint()
  if (hint === 'firefox') {
    return String(storeId || '') === 'firefox-default'
  }
  return !storeId || String(storeId) === '0'
}

async function ensureIdentity() {
  const stored = await extApi.storage.local.get(['instanceId', 'browserLabel'])
  let instanceId = stored.instanceId
  if (!instanceId) {
    const rnd = crypto.randomUUID
      ? crypto.randomUUID().replace(/-/g, '').slice(0, 12)
      : `${Date.now().toString(36)}`
    instanceId = `br_${rnd}`
    await extApi.storage.local.set({ instanceId })
  }
  const browserLabel = stored.browserLabel ? String(stored.browserLabel).trim() : defaultBrowserLabel()
  return {
    instanceId: String(instanceId),
    browserHint: detectBrowserHint(),
    browserLabel: browserLabel || defaultBrowserLabel(),
  }
}

async function getSettings() {
  const stored = await extApi.storage.local.get([
    'baseUrl',
    'endpoint',
    'localExtToken',
    'remotePassword',
    'webPassword',
    'allowInsecureRemoteHttp',
    'intervalMinutes',
    'autoEnabled',
  ])
  let rawBaseUrl = stored.baseUrl
  if (!rawBaseUrl && stored.endpoint) {
    rawBaseUrl = String(stored.endpoint).replace(/\/pool\/.*$/, '')
  }
  rawBaseUrl = String(rawBaseUrl || DEFAULT_BASE_URL).trim().replace(/\/+$/, '')
  const allowInsecureRemoteHttp = true
  const validated = parseAndValidateGatewayUrl(rawBaseUrl, { allowInsecureRemoteHttp })
  const effectiveBaseUrl = validated.baseUrl || DEFAULT_BASE_URL
  const isLocal = validated.ok ? validated.isLocal : isLocalGatewayUrl(rawBaseUrl)
  const interval = Number(stored.intervalMinutes)
  const rawRemotePwd =
    stored.remotePassword !== undefined
      ? stored.remotePassword
      : !isLocal && stored.webPassword
        ? stored.webPassword
        : ''
  const rawLocalToken = stored.localExtToken !== undefined ? stored.localExtToken : ''
  return {
    baseUrl: effectiveBaseUrl,
    isLocal,
    allowInsecureRemoteHttp,
    urlValid: validated.ok,
    urlError: validated.ok ? '' : validated.error,
    localExtToken: rawLocalToken ? String(rawLocalToken).trim() : '',
    remotePassword: rawRemotePwd ? String(rawRemotePwd).trim() : '',
    intervalMinutes: interval >= 1 && interval <= 240 ? interval : DEFAULT_INTERVAL_MINUTES,
    autoEnabled: stored.autoEnabled !== false,
  }
}

function buildPublicSettings(settings) {
  return {
    baseUrl: settings.baseUrl,
    isLocal: settings.isLocal,
    allowInsecureRemoteHttp: Boolean(settings.allowInsecureRemoteHttp),
    urlValid: Boolean(settings.urlValid),
    urlError: settings.urlError || '',
    hasLocalExtToken: Boolean(settings.localExtToken),
    hasRemotePassword: Boolean(settings.remotePassword),
    intervalMinutes: settings.intervalMinutes,
    autoEnabled: settings.autoEnabled,
  }
}

function cleanHtmlEmail(raw) {
  return String(raw || '')
    .replace(/&#64;/gi, '@')
    .replace(/&amp;/gi, '&')
    .trim()
    .toLowerCase()
}

function extractAuthUserFromUrl(url, fallback = '0') {
  const m = /\/u\/(\d{1,2})(?:\/|$|\?)/.exec(String(url || ''))
  return m ? m[1] : String(fallback || '0')
}

function parseEmailsFromOgsHtml(htmlText, defaultAuthUser = '0') {
  const mapping = {}
  if (!htmlText) return mapping
  const re1 = /<[^>]*?\bdata-au=["'](\d{1,2})["'][^>]*?\bdata-email=["']([^"'@\s]+(?:@|&#64;)[^"'\s]+)["']/gi
  let m
  while ((m = re1.exec(htmlText)) !== null) {
    const email = cleanHtmlEmail(m[2])
    if (email.includes('@')) mapping[m[1]] = email
  }
  const re2 = /<[^>]*?\bdata-email=["']([^"'@\s]+(?:@|&#64;)[^"'\s]+)["'][^>]*?\bdata-au=["'](\d{1,2})["']/gi
  while ((m = re2.exec(htmlText)) !== null) {
    const email = cleanHtmlEmail(m[1])
    if (email.includes('@')) mapping[m[2]] = email
  }
  const defaultKey = String(defaultAuthUser || '0')
  if (!(defaultKey in mapping)) {
    const primary = /"oPEP7c"\s*:\s*"([^"@\s]+@[^"\s]+)"/.exec(htmlText)
    if (primary && primary[1]) {
      mapping[defaultKey] = cleanHtmlEmail(primary[1])
    }
  }
  return mapping
}

async function fetchBrowserEmailsMap() {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 4000)
  try {
    const resp = await fetch('https://ogs.google.com/u/0/widget/account', {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
      signal: controller.signal,
    })
    if (!resp.ok) return {}
    const html = await resp.text()
    const actualU = extractAuthUserFromUrl(resp.url, '0')
    return parseEmailsFromOgsHtml(html, actualU)
  } catch {
    return {}
  } finally {
    clearTimeout(timer)
  }
}

function serializeCookieEditorItem(c) {
  const out = {
    domain: c.domain,
    hostOnly: Boolean(c.hostOnly),
    httpOnly: Boolean(c.httpOnly),
    name: c.name,
    path: c.path || '/',
    sameSite: c.sameSite || null,
    secure: Boolean(c.secure),
    session: Boolean(c.session),
    storeId: c.storeId || '0',
    value: c.value,
  }
  if (typeof c.expirationDate === 'number') {
    out.expirationDate = c.expirationDate
  }
  if (c.partitionKey !== undefined && c.partitionKey !== null) {
    out.partitionKey = c.partitionKey
  }
  return out
}

function hasCoreLoginCookies(items) {
  return items.some(
    (c) =>
      c &&
      c.value &&
      (c.name === 'SAPISID' ||
        c.name === '__Secure-3PAPISID' ||
        c.name === '__Secure-1PAPISID' ||
        c.name === 'SID'),
  )
}

async function collectGooglePgCookiesWithMeta({ allStores = false } = {}) {
  const storeIds = new Set()
  const incognitoStoreIds = new Set()
  try {
    const stores = await extApi.cookies.getAllCookieStores()
    for (const s of stores || []) {
      if (!s || !s.id) continue
      const sid = String(s.id)
      if (s.incognito) {
        incognitoStoreIds.add(sid)
        continue
      }
      storeIds.add(sid)
    }
  } catch (err) {
    console.warn('[pg-cookie-sync] 获取 cookieStore 失败', err)
  }
  const defaultStoreId = detectBrowserHint() === 'firefox' ? 'firefox-default' : '0'
  if (storeIds.size === 0) {
    storeIds.add(defaultStoreId)
  }

  let preferredStoreIds = [...storeIds]
  const extraPgUrls = new Set([TARGET_PG_URL])
  try {
    const pgTabs = await extApi.tabs.query({ url: 'https://aistudio.google.com/*' })
    const tabStores = pgTabs
      .filter((t) => !t?.incognito)
      .map((t) => (t.cookieStoreId ? String(t.cookieStoreId) : null))
      .filter((sid) => sid && !incognitoStoreIds.has(sid))
    for (const t of pgTabs) {
      if (!t?.incognito && t?.url && t.url.startsWith('https://aistudio.google.com/')) {
        extraPgUrls.add(t.url)
      }
    }
    if (tabStores.length) {
      preferredStoreIds = [...new Set([...tabStores, ...storeIds])]
    }
  } catch {
    // 忽略
  }

  const perStoreResults = []
  for (const storeId of preferredStoreIds) {
    const deduped = new Map()
    const rawLists = []
    for (const pgUrl of extraPgUrls) {
      try {
        rawLists.push(
          await extApi.cookies.getAll({
            url: pgUrl,
            storeId,
            partitionKey: {},
          }),
        )
      } catch {
        // 忽略低版本参数异常
      }
      try {
        rawLists.push(
          await extApi.cookies.getAll({
            url: pgUrl,
            storeId,
          }),
        )
      } catch (err) {
        console.warn('[pg-cookie-sync] getAll 失败', storeId, pgUrl, err)
      }
    }

    const preliminary = rawLists.flat()
    if (!hasCoreLoginCookies(preliminary)) {
      try {
        const domainCookies = await extApi.cookies.getAll({ domain: 'google.com', storeId })
        rawLists.push(
          (domainCookies || []).filter((c) => {
            const d = (c?.domain || '').toLowerCase()
            return (
              d === '.google.com' ||
              d === 'google.com' ||
              d === 'aistudio.google.com' ||
              d === '.aistudio.google.com' ||
              d === 'accounts.google.com' ||
              d === '.accounts.google.com' ||
              d === 'ogs.google.com' ||
              d === 'alkalimakersuite-pa.clients6.google.com'
            )
          }),
        )
      } catch (err) {
        console.warn('[pg-cookie-sync] domain fallback 失败', storeId, err)
      }
      if (!hasCoreLoginCookies(rawLists.flat())) {
        try {
          const accountsCookies = await extApi.cookies.getAll({
            url: 'https://accounts.google.com/',
            storeId,
          })
          rawLists.push(accountsCookies || [])
        } catch {
          // 忽略
        }
      }
    }

    for (const list of rawLists) {
      for (const c of list || []) {
        if (!c || !c.name || !c.value) continue
        const pk = c.partitionKey ? JSON.stringify(c.partitionKey) : ''
        const key = `${c.storeId || storeId}|${c.domain}|${c.path || '/'}|${c.name}|${pk}`
        if (!deduped.has(key)) {
          deduped.set(key, serializeCookieEditorItem(c))
        }
      }
    }
    const items = [...deduped.values()]
    if (hasCoreLoginCookies(items)) {
      const entry = { storeId, items }
      perStoreResults.push(entry)
      if (!allStores) {
        return entry
      }
    }
  }

  if (allStores) {
    return perStoreResults
  }
  return { storeId: preferredStoreIds[0] || defaultStoreId, items: [] }
}

async function collectGooglePgCookies({ allStores = false } = {}) {
  const res = await collectGooglePgCookiesWithMeta({ allStores })
  if (allStores) {
    return res.map((entry) => entry.items)
  }
  return res.items
}

async function updateBadge(text, color) {
  try {
    await extApi.action.setBadgeText({ text: text || '' })
    if (text && color) {
      await extApi.action.setBadgeBackgroundColor({ color })
    }
  } catch {
    // 忽略图标更新异常
  }
}

function extractCoreAnchor(items) {
  const byName = new Map()
  for (const c of items || []) {
    if (c && c.name && c.value && !byName.has(c.name)) {
      byName.set(c.name, String(c.value))
    }
  }
  return (
    byName.get('SAPISID') ||
    byName.get('__Secure-3PAPISID') ||
    byName.get('__Secure-1PAPISID') ||
    byName.get('SID') ||
    byName.get('__Secure-3PSID') ||
    ''
  )
}

function buildCoreCookieFingerprint(items) {
  const keys = [
    'SID',
    'SAPISID',
    '__Secure-1PSID',
    '__Secure-3PSID',
    '__Secure-1PAPISID',
    '__Secure-3PAPISID',
    '__Secure-1PSIDTS',
    '__Secure-3PSIDTS',
    'SIDCC',
    '__Secure-1PSIDCC',
    '__Secure-3PSIDCC',
  ]
  const byName = new Map()
  for (const c of items || []) {
    if (c && c.name && c.value && !byName.has(c.name)) {
      byName.set(c.name, String(c.value))
    }
  }
  return keys.map((k) => `${k}=${byName.get(k) || ''}`).join('|')
}

function isPassiveSyncReason(reason) {
  return (
    reason === 'cookie-changed' ||
    reason === 'pg-tab-loaded' ||
    reason === 'alarm' ||
    reason === 'browser-startup'
  )
}

async function pushCookiesToGateway(reason = 'manual', requestId = null) {
  await Promise.all([loadAuthPauseState(), loadSessionState()])
  const passive = isPassiveSyncReason(reason) && !requestId
  const [settings, identity, collected] = await Promise.all([
    getSettings(),
    ensureIdentity(),
    collectGooglePgCookiesWithMeta(),
  ])
  const { items, storeId } = collected
  const { baseUrl } = settings

  if (!settings.urlValid) {
    const errMsg = settings.urlError || '网关地址不合法，已拒绝发送 Cookie'
    if (settings.isLocal) {
      await setLocalAuthPaused(true, errMsg)
    } else {
      await setRemoteAuthPaused(true, errMsg)
    }
    return { ok: false, skipped: true, error: errMsg }
  }

  if (settings.isLocal) {
    if (remoteAuthPaused) {
      await setRemoteAuthPaused(false)
    }
    if (localAuthPaused) {
      await setLocalAuthPaused(false)
    }
  } else {
    if (localAuthPaused) {
      await setLocalAuthPaused(false)
    }
    if (!settings.remotePassword) {
      await setRemoteAuthPaused(true, '向其他设备推送 Cookie 必须先填写目标网关的管理密码')
      return { ok: false, skipped: true, remoteAuthPaused: true }
    }
    if (passive && (await shouldSkipDueToAuthPause(settings, { allowPeriodicRetry: false }))) {
      return { ok: false, skipped: true, remoteAuthPaused: true }
    }
  }

  const loggedIn = hasCoreLoginCookies(items)
  const coreAnchor = extractCoreAnchor(items)
  const coreFingerprint = buildCoreCookieFingerprint(items)

  if (passive && loggedIn) {
    if (skippedUnmatchedAnchor && coreAnchor && coreAnchor === skippedUnmatchedAnchor) {
      return { ok: true, skipped: true, skipped_unmatched: true, deduped: 'unmatched-anchor' }
    }
    if (coreFingerprint && coreFingerprint === lastPushedFingerprint) {
      return { ok: true, skipped: true, deduped: 'unchanged' }
    }
    if (Date.now() - lastPassivePushAt < PASSIVE_MIN_COOLDOWN_MS) {
      return { ok: true, skipped: true, deduped: 'cooldown' }
    }
  }

  if (!loggedIn) {
    const info = {
      ok: false,
      loggedIn: false,
      at: Date.now(),
      message: `当前浏览器尚未登录 Google AI Studio (PG)（已读取 ${items.length} 项，缺 SAPISID/SID）`,
      updatedCount: 0,
    }
    await extApi.storage.local.set({ lastResult: info })
    await updateBadge('!', '#d97706')
    if (requestId) {
      await reportRefreshResult(requestId, false, false, '浏览器未登录 Google AI Studio')
    }
    return { ok: false, loggedIn: false, skipped: true }
  }

  // Firefox 多容器隔离：background fetch 固定走默认容器 firefox-default，
  // 因此仅当本次采集来自默认容器时才附加 fetchBrowserEmailsMap()，严禁跨容器错配邮箱导致串号！
  let emailsMap = null
  if (isDefaultCookieStore(storeId) && coreAnchor && (coreAnchor !== lastKnownAnchor || !passive)) {
    const map = await fetchBrowserEmailsMap()
    if (map && Object.keys(map).length > 0) {
      emailsMap = map
    }
  }

  try {
    const resp = await fetchWithTimeout(
      `${baseUrl}/pool/extension/sync`,
      {
        method: 'POST',
        headers: buildGatewayHeaders(settings, { 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          cookies: items,
          source_url: TARGET_PG_URL,
          reason,
          request_id: requestId,
          extension_version: EXTENSION_VERSION,
          browser_hint: identity.browserHint,
          instance_id: identity.instanceId,
          browser_label: identity.browserLabel,
          cookie_store_id: storeId,
          ...(emailsMap ? { emails_map: emailsMap } : {}),
        }),
      },
      GATEWAY_FETCH_TIMEOUT_MS,
    )
    if (!resp.ok) {
      const errText = await resp.text().catch(() => `HTTP ${resp.status}`)
      const errCode = extractResponseErrorCode(errText)
      if (settings.isLocal && (resp.status === 401 || resp.status === 403)) {
        await setLocalAuthPaused(true, localTokenErrorMessage(resp.status, errCode))
        return { ok: false, status: resp.status, localAuthPaused: true, error: errText }
      }
      if (!settings.isLocal && (resp.status === 401 || resp.status === 403 || resp.status === 429)) {
        await setRemoteAuthPaused(
          true,
          resp.status === 403
            ? '远程目标网关拒绝接入（请确认目标网关已设置后台管理密码且允许当前 IP）'
            : resp.status === 429
              ? '远程目标网关触发频率限制，已暂停推送'
              : '远程目标网关管理密码不正确，已暂停推送',
        )
        return { ok: false, status: resp.status, remoteAuthPaused: true, error: errText }
      }
      await extApi.storage.local.set({
        lastResult: {
          ok: false,
          loggedIn: true,
          at: Date.now(),
          message: `网关返回 ${resp.status}: ${errText.slice(0, 120)}`,
        },
      })
      await updateBadge('!', '#dc2626')
      return { ok: false, status: resp.status, error: errText }
    }
    if (localAuthPaused && settings.isLocal) {
      await setLocalAuthPaused(false)
      startLongPollLoop().catch(() => {})
    }
    if (remoteAuthPaused && !settings.isLocal) {
      await setRemoteAuthPaused(false)
      startLongPollLoop().catch(() => {})
    }

    const data = await resp.json()
    const updatedCount = Number(data.updated_count || 0)
    lastPassivePushAt = Date.now()
    if (coreFingerprint) {
      lastPushedFingerprint = coreFingerprint
    }
    if (coreAnchor && updatedCount > 0) {
      lastKnownAnchor = coreAnchor
    }
    if (data.skipped_unmatched && !data.identity_unverified && coreAnchor) {
      skippedUnmatchedAnchor = coreAnchor
    } else if (updatedCount > 0 || data.identity_unverified) {
      skippedUnmatchedAnchor = ''
    }
    await persistSessionState({
      lastPassivePushAt,
      lastPushedFingerprint,
      lastKnownAnchor,
      skippedUnmatchedAnchor,
    })

    const msg =
      updatedCount > 0
        ? `已同步更新 ${updatedCount} 个号池账号`
        : data.skipped_unmatched
          ? '已读取 PG Cookie，但该浏览器账号尚未入池（可点「一键导入全部」加入）'
          : data.message || '同步完成'

    await extApi.storage.local.set({
      lastResult: {
        ok: true,
        loggedIn: true,
        at: Date.now(),
        message: msg,
        updatedCount,
        matchedAccounts: data.matched_accounts || [],
        cookieCount: items.length,
      },
      gatewayReachable: true,
    })
    await updateBadge(updatedCount > 0 ? 'OK' : '', updatedCount > 0 ? '#0d9488' : '#64748b')
    return { ok: true, data }
  } catch (err) {
    await extApi.storage.local.set({
      gatewayReachable: false,
      lastResult: {
        ok: false,
        loggedIn: true,
        at: Date.now(),
        message: '本地网关未启动或端口不可达',
        error: String(err),
      },
    })
    await updateBadge('', '#64748b')
    return { ok: false, offline: true, error: String(err) }
  }
}

async function importAllCookiesToGateway({
  reason = 'import_all',
  requestId = null,
  namePrefix = 'Google Account',
  group = 'default',
} = {}) {
  await Promise.all([loadAuthPauseState(), loadSessionState()])
  const [settings, identity] = await Promise.all([getSettings(), ensureIdentity()])
  const { baseUrl } = settings

  if (!settings.urlValid) {
    const errMsg = settings.urlError || '网关地址不合法，已拒绝发送 Cookie'
    if (settings.isLocal) {
      await setLocalAuthPaused(true, errMsg)
    } else {
      await setRemoteAuthPaused(true, errMsg)
    }
    return { ok: false, skipped: true, error: errMsg }
  }
  // 本机直连免密，无需配对令牌
  if (!settings.isLocal && !settings.remotePassword) {
    await setRemoteAuthPaused(true, '向其他设备推送 Cookie 必须先填写目标网关的管理密码')
    return { ok: false, skipped: true, remoteAuthPaused: true }
  }

  try {
    await fetchWithTimeout(
      TARGET_PG_REFRESH_URL,
      {
        method: 'GET',
        credentials: 'include',
        cache: 'no-store',
        redirect: 'follow',
      },
      10_000,
    )
    await sleep(400)
  } catch {
    // 忽略网络异常，仍读取现有 Cookie
  }
  const storeEntries = await collectGooglePgCookiesWithMeta({ allStores: true })
  const stores = storeEntries.map((entry) => entry.items)
  if (!stores.length) {
    const info = {
      ok: false,
      loggedIn: false,
      at: Date.now(),
      message: '当前浏览器尚未登录 Google AI Studio (PG)',
      updatedCount: 0,
    }
    await extApi.storage.local.set({ lastResult: info })
    await updateBadge('!', '#d97706')
    if (requestId) {
      await reportRefreshResult(requestId, false, false, '浏览器未登录 Google AI Studio')
    }
    return { ok: false, loggedIn: false, skipped: true }
  }

  // Firefox 多容器隔离：仅在包含默认容器时读取浏览器侧 emails_map，并标注其对应的 store 索引
  let emailsMap = null
  const defaultStoreIndex = storeEntries.findIndex((entry) => isDefaultCookieStore(entry.storeId))
  if (defaultStoreIndex !== -1) {
    const map = await fetchBrowserEmailsMap()
    if (map && Object.keys(map).length > 0) {
      emailsMap = map
    }
  }

  try {
    const resp = await fetchWithTimeout(
      `${baseUrl}/pool/extension/import-all`,
      {
        method: 'POST',
        headers: buildGatewayHeaders(settings, { 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          stores,
          name_prefix: namePrefix,
          group,
          reason,
          request_id: requestId,
          extension_version: EXTENSION_VERSION,
          browser_hint: identity.browserHint,
          instance_id: identity.instanceId,
          browser_label: identity.browserLabel,
          ...(emailsMap
            ? { emails_map: emailsMap, emails_map_store_index: defaultStoreIndex }
            : {}),
        }),
      },
      IMPORT_ALL_TIMEOUT_MS,
    )
    if (!resp.ok) {
      const errText = await resp.text().catch(() => `HTTP ${resp.status}`)
      const errCode = extractResponseErrorCode(errText)
      if (settings.isLocal && (resp.status === 401 || resp.status === 403)) {
        await setLocalAuthPaused(true, localTokenErrorMessage(resp.status, errCode))
        return { ok: false, status: resp.status, localAuthPaused: true, error: errText }
      }
      if (!settings.isLocal && (resp.status === 401 || resp.status === 403 || resp.status === 429)) {
        await setRemoteAuthPaused(true, '远程目标网关管理密码校验失败或拒绝接入，已暂停推送')
        return { ok: false, status: resp.status, remoteAuthPaused: true, error: errText }
      }
      await updateBadge('!', '#dc2626')
      return { ok: false, status: resp.status, error: errText }
    }
    if (localAuthPaused && settings.isLocal) {
      await setLocalAuthPaused(false)
      startLongPollLoop().catch(() => {})
    }
    if (remoteAuthPaused && !settings.isLocal) {
      await setRemoteAuthPaused(false)
      startLongPollLoop().catch(() => {})
    }
    const data = await resp.json()
    skippedUnmatchedAnchor = ''
    lastPushedFingerprint = ''
    await persistSessionState({ skippedUnmatchedAnchor: '', lastPushedFingerprint: '' })
    await extApi.storage.local.set({
      lastResult: {
        ok: Boolean(data.ok),
        loggedIn: true,
        at: Date.now(),
        message: data.message || '一键导入完成',
        updatedCount: Number(data.imported_count || 0) + Number(data.updated_count || 0),
        matchedAccounts: data.accounts || [],
      },
      gatewayReachable: true,
    })
    await updateBadge('OK', '#0d9488')
    return { ok: true, data }
  } catch (err) {
    await extApi.storage.local.set({ gatewayReachable: false })
    await updateBadge('', '#64748b')
    return { ok: false, offline: true, error: String(err) }
  }
}

async function reportRefreshResult(requestId, ok, loggedIn, message) {
  if (!requestId) return
  try {
    const [settings, identity] = await Promise.all([getSettings(), ensureIdentity()])
    const { baseUrl } = settings
    if (!settings.urlValid) return
    if (!settings.isLocal && !settings.remotePassword) return
    await fetchWithTimeout(
      `${baseUrl}/pool/extension/report`,
      {
        method: 'POST',
        headers: buildGatewayHeaders(settings, { 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          request_id: requestId,
          ok,
          logged_in: loggedIn,
          message,
          extension_version: EXTENSION_VERSION,
          browser_hint: identity.browserHint,
          instance_id: identity.instanceId,
          browser_label: identity.browserLabel,
        }),
      },
      10_000,
    )
  } catch {
    // 忽略上报失败
  }
}

function waitForTabComplete(tabId, timeoutMs = 20000, { expectReload = false } = {}) {
  return new Promise((resolve) => {
    let settled = false
    let sawLoading = !expectReload
    const finish = (timedOut) => {
      if (settled) return
      settled = true
      extApi.tabs.onUpdated.removeListener(onUpdated)
      clearTimeout(timer)
      resolve({ timedOut })
    }
    const isFinalPgUrl = (url) => {
      if (!url) return true
      if (url.startsWith('https://accounts.google.com/')) return false
      return true
    }
    const onUpdated = (id, info, tab) => {
      if (id !== tabId) return
      if (info.status === 'loading') {
        sawLoading = true
        return
      }
      if (info.status === 'complete' && sawLoading && isFinalPgUrl(tab?.url || info.url || '')) {
        finish(false)
      }
    }
    const timer = setTimeout(() => finish(true), timeoutMs)
    extApi.tabs.onUpdated.addListener(onUpdated)
    if (!expectReload) {
      extApi.tabs
        .get(tabId)
        .then((t) => {
          if (t && t.status === 'complete' && isFinalPgUrl(t.url || '')) {
            finish(false)
          }
        })
        .catch(() => finish(true))
    }
  })
}

async function waitForCookieRotation(beforeFingerprint, maxWaitMs = 8000) {
  const deadline = Date.now() + maxWaitMs
  await sleep(1500)
  while (Date.now() < deadline) {
    try {
      const latest = await collectGooglePgCookies()
      const fp = buildCoreCookieFingerprint(latest)
      if (fp && beforeFingerprint && fp !== beforeFingerprint) {
        return true
      }
    } catch {
      // ignore
    }
    await sleep(500)
  }
  return false
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function performSilentPgRefresh({ forceTab = false, reason = 'refresh', requestId = null } = {}) {
  if (refreshingNow) {
    return pushCookiesToGateway(reason, requestId)
  }
  if (!forceTab) {
    return pushCookiesToGateway(reason, requestId)
  }
  refreshingNow = true
  try {
    let watchedTabId = null
    const beforeItems = await collectGooglePgCookies().catch(() => [])
    const beforeFingerprint = buildCoreCookieFingerprint(beforeItems)
    try {
      const existingTabs = await extApi.tabs
        .query({ url: 'https://aistudio.google.com/*' })
        .catch(() => [])
      const normalTabs = (existingTabs || []).filter((t) => t && !t.incognito && typeof t.id === 'number')
      if (normalTabs.length > 0) {
        let focusedWinId = null
        if (extApi.windows?.getAll) {
          const wins = await extApi.windows.getAll({ windowTypes: ['normal'] }).catch(() => [])
          const focused = (wins || []).find((w) => w && w.focused && typeof w.id === 'number')
          if (focused) focusedWinId = focused.id
        }
        const bgTab =
          normalTabs.find(
            (t) => !t.active || (focusedWinId !== null && t.windowId !== focusedWinId),
          ) || normalTabs[0]
        if (bgTab && typeof bgTab.id === 'number') {
          watchedTabId = bgTab.id
          await addSilentTempTab(watchedTabId)
          const loadPromise = waitForTabComplete(watchedTabId, 20000, { expectReload: true })
          await extApi.tabs.reload(watchedTabId)
          await loadPromise
          await waitForCookieRotation(beforeFingerprint, 8000)
        }
      } else {
        const createOpts = {
          url: TARGET_PG_URL,
          active: false,
          pinned: false,
        }
        if (extApi.windows?.getAll) {
          const wins = await extApi.windows.getAll({ windowTypes: ['normal'] }).catch(() => [])
          if (!wins || wins.length === 0) {
            return await pushCookiesToGateway(reason, requestId)
          }
          const bgWin = wins.find((w) => w && !w.focused && typeof w.id === 'number')
          const targetWin = bgWin || wins.find((w) => w && typeof w.id === 'number')
          if (targetWin && typeof targetWin.id === 'number') {
            createOpts.windowId = targetWin.id
          }
        }
        const created = await extApi.tabs.create(createOpts)
        const createdTabId = created?.id ?? null
        if (createdTabId !== null) {
          watchedTabId = createdTabId
          await addSilentTempTab(watchedTabId)
          await waitForTabComplete(createdTabId, 20000, { expectReload: false })
          await waitForCookieRotation(beforeFingerprint, 8000)
        }
      }
    } catch (err) {
      console.warn('[pg-cookie-sync] 后台标签页刷新异常', err)
    } finally {
      if (watchedTabId !== null) {
        await removeSilentTempTab(watchedTabId)
      }
    }

    return await pushCookiesToGateway(reason, requestId)
  } finally {
    refreshingNow = false
  }
}

async function resolveIntervalAndEnsureAlarm(forceReset = false) {
  await loadAuthPauseState()
  const settings = await getSettings()
  const { baseUrl } = settings
  let effectiveMinutes = settings.intervalMinutes
  let autoEnabled = settings.autoEnabled

  const skipDueToPause = await shouldSkipDueToAuthPause(settings, {
    allowPeriodicRetry: false,
  })
  if (
    !skipDueToPause &&
    settings.urlValid &&
    (settings.isLocal || (!settings.isLocal && settings.remotePassword))
  ) {
    try {
      const resp = await fetchWithTimeout(
        `${baseUrl}/pool/extension/config`,
        {
          method: 'GET',
          headers: buildGatewayHeaders(settings),
          cache: 'no-store',
        },
        10_000,
      )
      if (settings.isLocal && (resp.status === 401 || resp.status === 403)) {
        const errText = await resp.text().catch(() => '')
        await setLocalAuthPaused(true, localTokenErrorMessage(resp.status, extractResponseErrorCode(errText)))
      } else if (!settings.isLocal && (resp.status === 401 || resp.status === 403 || resp.status === 429)) {
        await setRemoteAuthPaused(true, '远程目标网关管理密码不正确或拒绝接入，已暂停同步')
      } else if (resp.ok) {
        if (localAuthPaused && settings.isLocal) {
          await setLocalAuthPaused(false)
        }
        if (remoteAuthPaused && !settings.isLocal) {
          await setRemoteAuthPaused(false)
        }
        const data = await resp.json()
        const mins = Number(data?.config?.extension_interval_minutes)
        const enabled = data?.config?.enabled !== false
        autoEnabled = enabled
        if (mins >= 1 && mins <= 240) {
          effectiveMinutes = mins
        }
        await extApi.storage.local.set({
          intervalMinutes: effectiveMinutes,
          autoEnabled,
          gatewayReachable: true,
        })
      }
    } catch {
      // 网关离线时保留本地配置
    }
  }

  if (!autoEnabled) {
    await extApi.alarms.clear(ALARM_SYNC)
  } else {
    const existing = await extApi.alarms.get(ALARM_SYNC)
    const changed = !existing || Math.abs((existing.periodInMinutes || 0) - effectiveMinutes) > 0.01
    if (forceReset || changed) {
      await extApi.alarms.create(ALARM_SYNC, {
        periodInMinutes: effectiveMinutes,
        delayInMinutes: effectiveMinutes,
      })
    }
  }

  const keepaliveExisting = await extApi.alarms.get(ALARM_KEEPALIVE)
  if (!keepaliveExisting) {
    try {
      await extApi.alarms.create(ALARM_KEEPALIVE, { periodInMinutes: 0.5 })
    } catch {
      await extApi.alarms.create(ALARM_KEEPALIVE, { periodInMinutes: 1 })
    }
  }
  return effectiveMinutes
}

async function startLongPollLoop({ allowPeriodicRetry = false } = {}) {
  if (pollLoopRunning) return
  await loadAuthPauseState()
  const preSettings = await getSettings()
  if (await shouldSkipDueToAuthPause(preSettings, { allowPeriodicRetry })) {
    return
  }
  let retryingPausedAuth = !preSettings.isLocal && remoteAuthPaused
  const myGen = ++pollLoopGeneration
  pollLoopRunning = true
  try {
    while (pollLoopRunning && myGen === pollLoopGeneration) {
      const [settings, identity] = await Promise.all([
        getSettings(),
        ensureIdentity(),
      ])
      if (myGen !== pollLoopGeneration) break
      const { baseUrl } = settings
      if (!settings.urlValid) {
        if (settings.isLocal) {
          await setLocalAuthPaused(true, settings.urlError)
        } else {
          await setRemoteAuthPaused(true, settings.urlError)
        }
        break
      }
      if (settings.isLocal) {
        if (remoteAuthPaused) {
          retryingPausedAuth = false
          await setRemoteAuthPaused(false)
        }
        if (localAuthPaused) {
          await setLocalAuthPaused(false)
        }
      } else {
        if (localAuthPaused) {
          await setLocalAuthPaused(false)
        }
        if (!settings.remotePassword) {
          await setRemoteAuthPaused(true, '向其他设备推送 Cookie 必须先填写目标网关的管理密码')
          break
        }
        if (remoteAuthPaused && !retryingPausedAuth) break
      }

      const controller = new AbortController()
      activeLongPollController = controller
      const timeoutId = setTimeout(() => controller.abort(), LONG_POLL_TIMEOUT_MS)
      try {
        const qs = new URLSearchParams({
          timeout: '25',
          version: EXTENSION_VERSION,
          browser: identity.browserHint,
          instance_id: identity.instanceId,
          browser_label: identity.browserLabel,
        })
        const resp = await fetch(`${baseUrl}/pool/extension/wait?${qs.toString()}`, {
          method: 'GET',
          headers: buildGatewayHeaders(settings),
          cache: 'no-store',
          signal: controller.signal,
        })
        if (myGen !== pollLoopGeneration) break
        if (settings.isLocal && (resp.status === 401 || resp.status === 403)) {
          const errText = await resp.text().catch(() => '')
          await setLocalAuthPaused(true, localTokenErrorMessage(resp.status, extractResponseErrorCode(errText)))
          break
        }
        if (!settings.isLocal && (resp.status === 401 || resp.status === 403 || resp.status === 429)) {
          await setRemoteAuthPaused(
            true,
            resp.status === 403
              ? '远程目标网关拒绝接入（请确认目标网关已设管理密码且允许当前 IP）'
              : '远程目标网关管理密码不正确，已暂停同步',
          )
          break
        }
        if (!resp.ok) {
          if (retryingPausedAuth) break
          await sleep(5000)
          continue
        }
        if (localAuthPaused && settings.isLocal) {
          await setLocalAuthPaused(false)
          resolveIntervalAndEnsureAlarm(false).catch(() => {})
        }
        if (remoteAuthPaused || retryingPausedAuth) {
          retryingPausedAuth = false
          await setRemoteAuthPaused(false)
          resolveIntervalAndEnsureAlarm(false).catch(() => {})
        }
        await extApi.storage.local.set({ gatewayReachable: true })
        const cmd = await resp.json()

        // 执行下发指令前再次核验当前代际与生效地址，杜绝切换服务器后的残留指令窗口
        if (myGen !== pollLoopGeneration) break
        const latestSettings = await getSettings()
        if (myGen !== pollLoopGeneration || latestSettings.baseUrl !== baseUrl) break

        if (cmd && cmd.reload_extension) {
          await triggerExtensionReload(cmd)
          return
        }
        if (cmd && cmd.config_updated) {
          await resolveIntervalAndEnsureAlarm(true)
        }
        if (cmd && cmd.refresh_requested) {
          if (cmd.mode === 'import_all') {
            await importAllCookiesToGateway({
              reason: cmd.reason || 'console_import_all',
              requestId: cmd.request_id || null,
              namePrefix: cmd.name_prefix || 'Google Account',
              group: cmd.group || 'default',
            })
          } else {
            await performSilentPgRefresh({
              forceTab: Boolean(cmd.force_tab),
              reason: cmd.reason || 'gateway-command',
              requestId: cmd.request_id || null,
            })
          }
        }
      } catch (err) {
        if (myGen !== pollLoopGeneration) break
        if (err && err.name === 'AbortError') {
          // 35s 客户端超时自动进入下一轮重连，不误判离线；若是外部切换配置已递增 pollLoopGeneration 并在上方 break
          continue
        }
        await extApi.storage.local.set({ gatewayReachable: false })
        if (retryingPausedAuth) break
        await sleep(5000)
      } finally {
        clearTimeout(timeoutId)
        if (activeLongPollController === controller) {
          activeLongPollController = null
        }
      }
    }
  } finally {
    if (myGen === pollLoopGeneration) {
      pollLoopRunning = false
    }
  }
}

function schedulePassiveSync(reason, delayMs = 15000) {
  passiveSyncReason = reason
  persistSessionState({ passiveSyncReason: reason }).catch(() => {})
  if (passiveSyncTimer) clearTimeout(passiveSyncTimer)
  // MV3 Service Worker 休眠兜底：同时注册延迟 alarm，若 setTimeout 正常触发则立即清理该 alarm
  try {
    extApi.alarms.create(ALARM_PASSIVE_SYNC, {
      when: Date.now() + Math.max(delayMs, 30_000),
    })
  } catch {
    // 忽略低版本兼容异常
  }
  passiveSyncTimer = setTimeout(() => {
    passiveSyncTimer = null
    const finalReason = passiveSyncReason || reason
    passiveSyncReason = ''
    persistSessionState({ passiveSyncReason: '' }).catch(() => {})
    Promise.resolve(extApi.alarms.clear(ALARM_PASSIVE_SYNC)).catch(() => {})
    pushCookiesToGateway(finalReason).catch(() => {})
  }, delayMs)
}

if (extApi.cookies?.onChanged) {
  extApi.cookies.onChanged.addListener((changeInfo) => {
    const c = changeInfo.cookie
    if (!c || changeInfo.removed) return
    const dom = (c.domain || '').toLowerCase()
    if (dom !== 'google.com' && dom !== '.google.com' && !dom.endsWith('.google.com')) return
    const coreLoginAnchors = new Set([
      'SID',
      'SAPISID',
      '__Secure-1PSID',
      '__Secure-3PSID',
      '__Secure-1PAPISID',
      '__Secure-3PAPISID',
    ])
    if (!coreLoginAnchors.has(c.name)) return
    schedulePassiveSync('cookie-changed', 15000)
  })
}

if (extApi.tabs?.onUpdated) {
  extApi.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (tab?.incognito) return
    if (changeInfo.status !== 'complete') return
    const url = tab?.url || ''
    if (!url.startsWith('https://aistudio.google.com/')) return
    if (url.includes('/welcome')) return
    loadSessionState()
      .then(() => {
        if (silentTempTabIds.has(tabId)) return
        schedulePassiveSync('pg-tab-loaded', 10000)
      })
      .catch(() => {})
  })
}

extApi.runtime.onInstalled.addListener(async () => {
  await Promise.all([loadAuthPauseState(), loadSessionState()])
  await ensureIdentity()
  // 先立即建立长轮询上报最新版本号，避免控制台复检时仍停留在旧版状态
  startLongPollLoop({ allowPeriodicRetry: true }).catch(() => {})
  await resolveIntervalAndEnsureAlarm(true)
  const settings = await getSettings()
  if (!(await shouldSkipDueToAuthPause(settings, { allowPeriodicRetry: false }))) {
    await pushCookiesToGateway('installed')
  }
})

extApi.runtime.onStartup.addListener(async () => {
  await Promise.all([loadAuthPauseState(), loadSessionState()])
  await ensureIdentity()
  startLongPollLoop({ allowPeriodicRetry: true }).catch(() => {})
  await resolveIntervalAndEnsureAlarm(true)
  await pushCookiesToGateway('browser-startup')
})

extApi.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === ALARM_KEEPALIVE) {
    startLongPollLoop({ allowPeriodicRetry: true })
    return
  }
  if (alarm.name === ALARM_PASSIVE_SYNC) {
    await loadSessionState()
    const pendingReason = passiveSyncReason || 'cookie-changed'
    passiveSyncReason = ''
    await persistSessionState({ passiveSyncReason: '' })
    await pushCookiesToGateway(pendingReason)
    return
  }
  if (alarm.name === ALARM_SYNC) {
    const { autoEnabled } = await getSettings()
    if (!autoEnabled) return
    await pushCookiesToGateway('alarm')
  }
})

extApi.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const replyErr = (err) => sendResponse({ ok: false, error: String(err?.message || err || 'unknown error') })
  if (msg?.type === 'push-now') {
    pushCookiesToGateway('popup-manual').then(sendResponse, replyErr)
    return true
  }
  if (msg?.type === 'refresh-now') {
    performSilentPgRefresh({ forceTab: true, reason: 'popup-refresh' }).then(sendResponse, replyErr)
    return true
  }
  if (msg?.type === 'import-all') {
    importAllCookiesToGateway({ reason: 'popup-import-all' }).then(sendResponse, replyErr)
    return true
  }
  if (msg?.type === 'status') {
    Promise.all([loadAuthPauseState(), loadSessionState()])
      .then(() =>
        Promise.all([
          getSettings(),
          ensureIdentity(),
          extApi.storage.local.get([
            'lastResult',
            'gatewayReachable',
            'remoteAuthPaused',
            'remoteAuthPausedAt',
            'remoteAuthError',
            'localAuthPaused',
            'localAuthPausedAt',
            'localAuthError',
          ]),
          collectGooglePgCookies(),
        ]),
      )
      .then(([settings, identity, state, cookies]) => {
        const isLocalPaused =
          settings.isLocal && Boolean(!settings.urlValid)
        const isRemotePaused =
          !settings.isLocal &&
          Boolean(state.remoteAuthPaused || remoteAuthPaused || !settings.remotePassword || !settings.urlValid)
        const localErr = settings.isLocal && !settings.urlValid ? settings.urlError : ''
        const remoteErr = !settings.isLocal
          ? (!settings.urlValid
              ? settings.urlError
              : state.remoteAuthError ||
                (!settings.remotePassword ? '向其他设备推送 Cookie 必须先填写目标网关的管理密码' : ''))
          : ''
        sendResponse({
          // 严禁回显明文 remotePassword 或 localExtToken
          settings: buildPublicSettings(settings),
          identity,
          lastResult: state.lastResult || null,
          gatewayReachable: Boolean(state.gatewayReachable) && !isLocalPaused && !isRemotePaused,
          localAuthPaused: isLocalPaused,
          localAuthError: localErr,
          remoteAuthPaused: isRemotePaused,
          remoteAuthPausedAt: Number(state.remoteAuthPausedAt || remoteAuthPausedAt || 0),
          remoteAuthError: remoteErr,
          cookieCount: cookies.length,
          hasLogin: hasCoreLoginCookies(cookies),
          browser: identity.browserHint,
          version: EXTENSION_VERSION,
        })
      }, replyErr)
    return true
  }
  if (msg?.type === 'save-settings') {
    ;(async () => {
      const allowInsecureRemoteHttp = true
      const rawUrl = String(msg.baseUrl || DEFAULT_BASE_URL).trim()
      const validated = parseAndValidateGatewayUrl(rawUrl, { allowInsecureRemoteHttp })
      if (!validated.ok) {
        sendResponse({ ok: false, error: validated.error })
        return
      }
      const { baseUrl, isLocal } = validated
      const browserLabel = String(msg.browserLabel || '').trim() || defaultBrowserLabel()

      const existing = await extApi.storage.local.get(['baseUrl', 'endpoint', 'localExtToken', 'remotePassword'])
      const prevRawUrl =
        existing.baseUrl ||
        (existing.endpoint ? String(existing.endpoint).replace(/\/pool\/.*$/, '') : DEFAULT_BASE_URL)
      const prevValidated = parseAndValidateGatewayUrl(String(prevRawUrl || DEFAULT_BASE_URL).trim(), {
        allowInsecureRemoteHttp,
      })
      const prevBaseUrl = prevValidated.ok ? prevValidated.baseUrl : String(prevRawUrl || DEFAULT_BASE_URL).trim().replace(/\/+$/, '')
      const urlChanged = prevBaseUrl !== baseUrl

      const prevLocalToken = String(existing.localExtToken || '').trim()
      const prevRemotePwd = String(existing.remotePassword || '').trim()

      const typedLocalToken = typeof msg.localExtToken === 'string' ? msg.localExtToken.trim() : ''
      const keepExistingLocal = !urlChanged && msg.keepExistingLocalExtToken !== false
      const nextLocalExtToken = typedLocalToken || (keepExistingLocal ? prevLocalToken : '')

      const typedRemotePwd = typeof msg.remotePassword === 'string' ? msg.remotePassword.trim() : ''
      // 网关地址一旦发生变更，严禁把旧网关的管理密码沿用并发给新地址（防密码泄露给第三方服务器）
      const keepExistingRemote = !urlChanged && msg.keepExistingRemotePassword !== false
      const nextRemotePassword = isLocal
        ? ''
        : typedRemotePwd || (keepExistingRemote ? prevRemotePwd : '')

      if (!isLocal && !nextRemotePassword) {
        const pwdErr = urlChanged
          ? '检测到网关地址已变更，请重新填写新网关的管理密码（为防密码泄露，已禁止沿用旧地址密码）'
          : '向其他设备推送 Cookie 必须填写目标网关的管理密码'
        if (!urlChanged) {
          await setRemoteAuthPaused(true, pwdErr)
        }
        sendResponse({ ok: false, error: pwdErr })
        return
      }

      // 立即中止旧服务器在飞长轮询，防止旧端在切换窗口继续下发指令
      abortActiveLongPoll()
      // 本机直连免密，无需配对令牌

      remoteAuthPaused = false
      remoteAuthPausedAt = 0
      localAuthPaused = false
      localAuthPausedAt = 0
      localAuthError = ''
      authStateLoaded = true

      await extApi.storage.local.set({
        baseUrl,
        localExtToken: nextLocalExtToken,
        remotePassword: nextRemotePassword,
        allowInsecureRemoteHttp,
        browserLabel,
        remoteAuthPaused: false,
        remoteAuthPausedAt: 0,
        remoteAuthError: '',
        localAuthPaused: false,
        localAuthPausedAt: 0,
        localAuthError: '',
      })
      await extApi.storage.local.remove(['webPassword', 'authPaused', 'authError']).catch(() => {})
      await resolveIntervalAndEnsureAlarm(true)
      startLongPollLoop().catch(() => {})
      const res = await pushCookiesToGateway('settings-updated')
      sendResponse({ ok: true, res })
    })().catch(replyErr)
    return true
  }
  return false
})

// 启动自恢复：先还原认证暂停态与 session 状态，再决定是否开启长轮询
;(async () => {
  await extApi.storage.local.remove(['authPaused', 'authError']).catch(() => {})
  await Promise.all([loadAuthPauseState(), loadSessionState()])
  await ensureIdentity().catch(() => {})
  await resolveIntervalAndEnsureAlarm(false).catch(() => {})
  await startLongPollLoop({ allowPeriodicRetry: true })
})()
