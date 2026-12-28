/**
 * AI Studio PG · Cookie 同步扩展（v2.1.0 - 多浏览器/多配置文件版）
 *
 * 1. 每个浏览器/配置文件独立生成一个持久化 instanceId，并支持自定义别名（browserLabel），
 *    从而支持同一台电脑开多个 Chrome / Edge 配置文件各自登录 10 个 Google 账号（突破单浏览器 10 号上限）。
 * 2. 严格按网关设定的 extension_interval_minutes 定时同步，修复以往 delayInMinutes=1 导致每分钟刷屏的问题。
 * 3. 支持网关下发 config_updated 指令立即重建定时器，以及关闭自动续期时暂停定时推送。
 */

const extApi = typeof browser !== 'undefined' && browser?.runtime ? browser : chrome

const TARGET_PG_URL = 'https://aistudio.google.com/prompts/new_chat'
const TARGET_PG_REFRESH_URL = 'https://aistudio.google.com/prompts/new_chat?temporary=true'
const DEFAULT_BASE_URL = 'http://127.0.0.1:8080'
const ALARM_SYNC = 'aistudio-pg-periodic-sync'
const ALARM_KEEPALIVE = 'aistudio-pg-bridge-keepalive'
const DEFAULT_INTERVAL_MINUTES = 30
const EXTENSION_VERSION = '2.3.7'
const PASSIVE_MIN_COOLDOWN_MS = 60_000
const REMOTE_AUTH_RETRY_INTERVAL_MS = 30 * 60 * 1000

let pollLoopRunning = false
let remoteAuthPaused = false
let remoteAuthPausedAt = 0
let remoteAuthStateLoaded = false
let remoteAuthLoadPromise = null
let passiveSyncTimer = null
let passiveSyncReason = ''
let lastPassivePushAt = 0
let lastPushedFingerprint = ''
let lastKnownAnchor = ''
let skippedUnmatchedAnchor = ''
let refreshingNow = false
const silentTempTabIds = new Set()

function isLocalGatewayUrl(urlStr) {
  if (!urlStr || typeof urlStr !== 'string') return true
  try {
    const parsed = new URL(urlStr.trim())
    const host = (parsed.hostname || '').toLowerCase()
    return host === '127.0.0.1' || host === 'localhost' || host === '[::1]' || host === '::1'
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
  // 本机直连免密通信（绝不发送管理密码，也不受后台锁定影响）；
  // 仅当目标地址为其他设备/远程网关时，才附带远程管理密码。
  if (!settings.isLocal && settings.remotePassword) {
    headers.Authorization = `Bearer ${encodeHeaderToken(settings.remotePassword)}`
  }
  return headers
}

async function loadRemoteAuthPauseState() {
  if (remoteAuthStateLoaded) {
    return { paused: remoteAuthPaused, pausedAt: remoteAuthPausedAt }
  }
  if (!remoteAuthLoadPromise) {
    remoteAuthLoadPromise = (async () => {
      try {
        const stored = await extApi.storage.local.get([
          'remoteAuthPaused',
          'remoteAuthPausedAt',
        ])
        remoteAuthPaused = Boolean(stored.remoteAuthPaused)
        const ts = Number(stored.remoteAuthPausedAt || 0)
        remoteAuthPausedAt = Number.isFinite(ts) && ts > 0 ? ts : 0
        if (remoteAuthPaused && !remoteAuthPausedAt) {
          remoteAuthPausedAt = Date.now()
          await Promise.resolve(extApi.storage.local.set({ remoteAuthPausedAt })).catch(() => {})
        }
      } catch {
        // 忽略读取异常
      } finally {
        remoteAuthStateLoaded = true
      }
      return { paused: remoteAuthPaused, pausedAt: remoteAuthPausedAt }
    })()
  }
  return remoteAuthLoadPromise
}

async function shouldSkipDueToRemoteAuthPause(settings, { allowPeriodicRetry = false } = {}) {
  await loadRemoteAuthPauseState()
  if (settings.isLocal) {
    if (remoteAuthPaused) {
      await setRemoteAuthPaused(false)
    }
    return false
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
      // 先刷新时间戳，避免并发入口在同一轮同时触发多次试探请求
      remoteAuthPausedAt = now
      await Promise.resolve(extApi.storage.local.set({ remoteAuthPausedAt: now })).catch(() => {})
      return false
    }
  }
  return true
}

async function setRemoteAuthPaused(paused, message = '') {
  remoteAuthPaused = Boolean(paused)
  remoteAuthStateLoaded = true
  if (remoteAuthPaused) {
    const now = Date.now()
    remoteAuthPausedAt = now
    pollLoopRunning = false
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
  pollLoopRunning = false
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

async function ensureIdentity() {
  const stored = await extApi.storage.local.get(['instanceId', 'browserLabel'])
  let instanceId = stored.instanceId
  if (!instanceId) {
    const rnd = crypto.randomUUID ? crypto.randomUUID().replace(/-/g, '').slice(0, 12) : `${Date.now().toString(36)}`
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
    'remotePassword',
    'webPassword',
    'intervalMinutes',
    'autoEnabled',
  ])
  let baseUrl = stored.baseUrl
  if (!baseUrl && stored.endpoint) {
    baseUrl = String(stored.endpoint).replace(/\/pool\/.*$/, '')
  }
  baseUrl = (baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, '')
  const isLocal = isLocalGatewayUrl(baseUrl)
  const interval = Number(stored.intervalMinutes)
  // 兼容旧版远程用户曾填在 webPassword 里的密码（本机地址自动忽略）
  const rawRemotePwd =
    stored.remotePassword !== undefined
      ? stored.remotePassword
      : !isLocal && stored.webPassword
        ? stored.webPassword
        : ''
  return {
    baseUrl,
    isLocal,
    remotePassword: rawRemotePwd ? String(rawRemotePwd).trim() : '',
    intervalMinutes: interval >= 1 && interval <= 240 ? interval : DEFAULT_INTERVAL_MINUTES,
    autoEnabled: stored.autoEnabled !== false,
  }
}

function parseEmailsFromOgsHtml(htmlText, defaultAuthUser = '0') {
  const mapping = {}
  if (!htmlText) return mapping
  const primary = /"oPEP7c"\s*:\s*"([^"@\s]+@[^"\s]+)"/.exec(htmlText)
  if (primary && primary[1]) {
    mapping[String(defaultAuthUser)] = primary[1].trim().toLowerCase()
  }
  const re1 = /data-au="(\d+)"\s+data-email="([^"@\s]+@[^"\s]+)"/g
  let m
  while ((m = re1.exec(htmlText)) !== null) {
    mapping[m[1]] = m[2].trim().toLowerCase()
  }
  const re2 = /data-email="([^"@\s]+@[^"\s]+)"\s+data-au="(\d+)"/g
  while ((m = re2.exec(htmlText)) !== null) {
    mapping[m[2]] = m[1].trim().toLowerCase()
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
    return parseEmailsFromOgsHtml(html, '0')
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

async function collectGooglePgCookies({ allStores = false } = {}) {
  const storeIds = new Set()
  try {
    const stores = await extApi.cookies.getAllCookieStores()
    for (const s of stores || []) {
      if (s && s.id) storeIds.add(String(s.id))
    }
  } catch (err) {
    console.warn('[pg-cookie-sync] 获取 cookieStore 失败', err)
  }
  if (storeIds.size === 0) {
    storeIds.add(detectBrowserHint() === 'firefox' ? 'firefox-default' : '0')
  }

  let preferredStoreIds = [...storeIds]
  const extraPgUrls = new Set([TARGET_PG_URL])
  try {
    const pgTabs = await extApi.tabs.query({ url: 'https://aistudio.google.com/*' })
    const tabStores = pgTabs
      .map((t) => (t.cookieStoreId ? String(t.cookieStoreId) : null))
      .filter(Boolean)
    for (const t of pgTabs) {
      if (t?.url && t.url.startsWith('https://aistudio.google.com/')) {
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
              d === '.aistudio.google.com'
            )
          }),
        )
      } catch (err) {
        console.warn('[pg-cookie-sync] domain fallback 失败', storeId, err)
      }
    }

    for (const list of rawLists) {
      for (const c of list || []) {
        if (!c || !c.name || !c.value) continue
        const pk = c.partitionKey ? JSON.stringify(c.partitionKey) : ''
        const key = `${c.storeId || '0'}|${c.domain}|${c.path || '/'}|${c.name}|${pk}`
        if (!deduped.has(key)) {
          deduped.set(key, serializeCookieEditorItem(c))
        }
      }
    }
    const items = [...deduped.values()]
    if (hasCoreLoginCookies(items)) {
      perStoreResults.push(items)
      if (!allStores) {
        return items
      }
    }
  }

  if (allStores) {
    return perStoreResults
  }
  return []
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
  await loadRemoteAuthPauseState()
  const passive = isPassiveSyncReason(reason) && !requestId
  const [settings, identity, items] = await Promise.all([
    getSettings(),
    ensureIdentity(),
    collectGooglePgCookies(),
  ])
  const { baseUrl } = settings
  if (!settings.isLocal) {
    if (!settings.remotePassword) {
      await setRemoteAuthPaused(true, '向其他设备推送 Cookie 必须先填写目标网关的管理密码')
      return { ok: false, skipped: true, remoteAuthPaused: true }
    }
    if (passive && (await shouldSkipDueToRemoteAuthPause(settings, { allowPeriodicRetry: false }))) {
      return { ok: false, skipped: true, remoteAuthPaused: true }
    }
  } else if (remoteAuthPaused) {
    await setRemoteAuthPaused(false)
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

  // 当检测到会话锚点变化（换登/重登）或非被动同步时，由扩展在浏览器内直接读取当前已登录邮箱列表并上报，
  // 避免后端 Python 进程跨指纹探测 Google。
  let emailsMap = null
  if (coreAnchor && (coreAnchor !== lastKnownAnchor || !passive)) {
    const map = await fetchBrowserEmailsMap()
    if (map && Object.keys(map).length > 0) {
      emailsMap = map
    }
  }

  try {
    const resp = await fetch(`${baseUrl}/pool/extension/sync`, {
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
        ...(emailsMap ? { emails_map: emailsMap } : {}),
      }),
    })
    if (!resp.ok) {
      const errText = await resp.text().catch(() => `HTTP ${resp.status}`)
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
    if (remoteAuthPaused) {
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
    if (data.skipped_unmatched && coreAnchor) {
      skippedUnmatchedAnchor = coreAnchor
    } else if (updatedCount > 0) {
      skippedUnmatchedAnchor = ''
    }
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
  await loadRemoteAuthPauseState()
  const [settings, identity] = await Promise.all([getSettings(), ensureIdentity()])
  const { baseUrl } = settings
  if (!settings.isLocal && !settings.remotePassword) {
    await setRemoteAuthPaused(true, '向其他设备推送 Cookie 必须先填写目标网关的管理密码')
    return { ok: false, skipped: true, remoteAuthPaused: true }
  }
  try {
    await fetch(TARGET_PG_REFRESH_URL, {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
      redirect: 'follow',
    })
    await sleep(400)
  } catch {
    // 忽略网络异常，仍读取现有 Cookie
  }
  const stores = await collectGooglePgCookies({ allStores: true })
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

  try {
    const resp = await fetch(`${baseUrl}/pool/extension/import-all`, {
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
      }),
    })
    if (!resp.ok) {
      const errText = await resp.text().catch(() => `HTTP ${resp.status}`)
      if (!settings.isLocal && (resp.status === 401 || resp.status === 403 || resp.status === 429)) {
        await setRemoteAuthPaused(true, '远程目标网关管理密码校验失败或拒绝接入，已暂停推送')
        return { ok: false, status: resp.status, remoteAuthPaused: true, error: errText }
      }
      await updateBadge('!', '#dc2626')
      return { ok: false, status: resp.status, error: errText }
    }
    if (remoteAuthPaused) {
      await setRemoteAuthPaused(false)
      startLongPollLoop().catch(() => {})
    }
    const data = await resp.json()
    skippedUnmatchedAnchor = ''
    lastPushedFingerprint = ''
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
    if (!settings.isLocal && !settings.remotePassword) return
    await fetch(`${baseUrl}/pool/extension/report`, {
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
    })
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
      // 若正在 accounts.google.com 静默续票重定向中，继续等它跳回 aistudio.google.com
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
  // 至少等待 1.5s 让 PG 首屏 XHR/Set-Cookie 落盘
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
  // 被动保活 / 定时同步 / 401 Stage 1 恢复时，不主动向 Google 发 fetch，也不在后台新建/关闭标签页，
  // 仅读取浏览器当前已有的本地 Cookie 同步给网关（0 次额外请求 Google，避免触发风控登出）。
  if (!forceTab) {
    return pushCookiesToGateway(reason, requestId)
  }
  refreshingNow = true
  try {
    let watchedTabId = null
    const beforeItems = await collectGooglePgCookies().catch(() => [])
    const beforeFingerprint = buildCoreCookieFingerprint(beforeItems)
    try {
      // 仅在过期兜底（forceTab=true）时触发，全程不切页、不激活、不抢焦点（窗口最小化亦可静默执行）：
      // 1. 优先查找已打开的 PG 标签页并原地后台 reload（先监听 loading->complete 再触发 reload，防止把旧页 complete 当完成）；
      // 2. 绝不调用 tabs.update({ active: true }) 或 windows.update({ focused: true })；
      // 3. 若归属浏览器当前未打开任何 PG 标签页，则在归属浏览器已有窗口里后台新建一个 PG 标签页（active: false）并保留，
      //    不秒关标签页（既避免“秒开秒关”触发风控，后续续票也能直接复用该 PG 标签页）。
      const existingTabs = await extApi.tabs
        .query({ url: 'https://aistudio.google.com/*' })
        .catch(() => [])
      if (existingTabs && existingTabs.length > 0) {
        let focusedWinId = null
        if (extApi.windows?.getAll) {
          const wins = await extApi.windows.getAll({ windowTypes: ['normal'] }).catch(() => [])
          const focused = (wins || []).find((w) => w && w.focused && typeof w.id === 'number')
          if (focused) focusedWinId = focused.id
        }
        // 优先挑非激活标签页或非聚焦/最小化窗口中的 PG 标签页，实在只有一个则直接原地刷新它（不切焦点）
        const bgTab =
          existingTabs.find(
            (t) =>
              t &&
              typeof t.id === 'number' &&
              (!t.active || (focusedWinId !== null && t.windowId !== focusedWinId)),
          ) || existingTabs.find((t) => t && typeof t.id === 'number')
        if (bgTab && typeof bgTab.id === 'number') {
          watchedTabId = bgTab.id
          silentTempTabIds.add(watchedTabId)
          // 关键：先挂监听（expectReload=true），再执行 reload，避免读到旧页面 status='complete' 提前返回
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
          silentTempTabIds.add(watchedTabId)
          await waitForTabComplete(createdTabId, 20000, { expectReload: false })
          await waitForCookieRotation(beforeFingerprint, 8000)
        }
      }
    } catch (err) {
      console.warn('[pg-cookie-sync] 后台标签页刷新异常', err)
    } finally {
      if (watchedTabId !== null) {
        silentTempTabIds.delete(watchedTabId)
      }
    }

    return await pushCookiesToGateway(reason, requestId)
  } finally {
    refreshingNow = false
  }
}

async function resolveIntervalAndEnsureAlarm(forceReset = false) {
  await loadRemoteAuthPauseState()
  const settings = await getSettings()
  const { baseUrl } = settings
  let effectiveMinutes = settings.intervalMinutes
  let autoEnabled = settings.autoEnabled

  const skipDueToPause = await shouldSkipDueToRemoteAuthPause(settings, {
    allowPeriodicRetry: false,
  })
  if (!skipDueToPause && (settings.isLocal || settings.remotePassword)) {
    try {
      const resp = await fetch(`${baseUrl}/pool/extension/config`, {
        method: 'GET',
        headers: buildGatewayHeaders(settings),
        cache: 'no-store',
      })
      if (!settings.isLocal && (resp.status === 401 || resp.status === 403 || resp.status === 429)) {
        await setRemoteAuthPaused(true, '远程目标网关管理密码不正确或拒绝接入，已暂停同步')
      } else if (resp.ok) {
        if (remoteAuthPaused) {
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
      // 关键：delayInMinutes 必须等于 effectiveMinutes，不能写 1，否则每次触发后会变成 1 分钟无限续期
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
      // 部分 Firefox ESR 版本要求 periodInMinutes >= 1
      await extApi.alarms.create(ALARM_KEEPALIVE, { periodInMinutes: 1 })
    }
  }
  return effectiveMinutes
}

async function startLongPollLoop({ allowPeriodicRetry = false } = {}) {
  if (pollLoopRunning) return
  await loadRemoteAuthPauseState()
  const preSettings = await getSettings()
  if (await shouldSkipDueToRemoteAuthPause(preSettings, { allowPeriodicRetry })) {
    return
  }
  let retryingPausedAuth = !preSettings.isLocal && remoteAuthPaused
  pollLoopRunning = true
  try {
    while (pollLoopRunning) {
      const [settings, identity] = await Promise.all([
        getSettings(),
        ensureIdentity(),
      ])
      const { baseUrl } = settings
      if (!settings.isLocal) {
        if (!settings.remotePassword) {
          await setRemoteAuthPaused(true, '向其他设备推送 Cookie 必须先填写目标网关的管理密码')
          break
        }
        if (remoteAuthPaused && !retryingPausedAuth) break
      } else if (remoteAuthPaused) {
        retryingPausedAuth = false
        await setRemoteAuthPaused(false)
      }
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
        })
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
        if (remoteAuthPaused || retryingPausedAuth) {
          retryingPausedAuth = false
          await setRemoteAuthPaused(false)
          resolveIntervalAndEnsureAlarm(false).catch(() => {})
        }
        await extApi.storage.local.set({ gatewayReachable: true })
        const cmd = await resp.json()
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
      } catch {
        await extApi.storage.local.set({ gatewayReachable: false })
        if (retryingPausedAuth) break
        await sleep(5000)
      }
    }
  } finally {
    pollLoopRunning = false
  }
}

function schedulePassiveSync(reason, delayMs = 15000) {
  passiveSyncReason = reason
  if (passiveSyncTimer) clearTimeout(passiveSyncTimer)
  passiveSyncTimer = setTimeout(() => {
    passiveSyncTimer = null
    const finalReason = passiveSyncReason || reason
    passiveSyncReason = ''
    pushCookiesToGateway(finalReason).catch(() => {})
  }, delayMs)
}

if (extApi.cookies?.onChanged) {
  extApi.cookies.onChanged.addListener((changeInfo) => {
    const c = changeInfo.cookie
    if (!c || changeInfo.removed) return
    const dom = (c.domain || '').toLowerCase()
    if (!dom.endsWith('google.com')) return
    // 仅监听稳定核心登录锚点变更（不再监听高频自动轮转的 *PSIDTS/*PSIDCC/HSID/SSID，
    // 彻底杜绝正常浏览期间频繁触发扩展同步与并发探测）。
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
    if (silentTempTabIds.has(tabId)) return
    if (changeInfo.status !== 'complete') return
    const url = tab?.url || ''
    if (!url.startsWith('https://aistudio.google.com/')) return
    if (url.includes('/welcome')) return
    schedulePassiveSync('pg-tab-loaded', 10000)
  })
}

extApi.runtime.onInstalled.addListener(async () => {
  await loadRemoteAuthPauseState()
  await ensureIdentity()
  await resolveIntervalAndEnsureAlarm(true)
  const settings = await getSettings()
  if (!(await shouldSkipDueToRemoteAuthPause(settings, { allowPeriodicRetry: false }))) {
    await pushCookiesToGateway('installed')
  }
  startLongPollLoop({ allowPeriodicRetry: true })
})

extApi.runtime.onStartup.addListener(async () => {
  await loadRemoteAuthPauseState()
  await ensureIdentity()
  await resolveIntervalAndEnsureAlarm(true)
  await pushCookiesToGateway('browser-startup')
  startLongPollLoop({ allowPeriodicRetry: true })
})

extApi.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === ALARM_KEEPALIVE) {
    startLongPollLoop({ allowPeriodicRetry: true })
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
    loadRemoteAuthPauseState()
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
          ]),
          collectGooglePgCookies(),
        ]),
      )
      .then(([settings, identity, state, cookies]) => {
        const isRemotePaused = !settings.isLocal && Boolean(state.remoteAuthPaused || remoteAuthPaused || !settings.remotePassword)
        sendResponse({
          settings,
          identity,
          lastResult: state.lastResult || null,
          gatewayReachable: Boolean(state.gatewayReachable) && !isRemotePaused,
          remoteAuthPaused: isRemotePaused,
          remoteAuthPausedAt: Number(state.remoteAuthPausedAt || remoteAuthPausedAt || 0),
          remoteAuthError: !settings.isLocal
            ? (state.remoteAuthError || (!settings.remotePassword ? '向其他设备推送 Cookie 必须先填写目标网关的管理密码' : ''))
            : '',
          cookieCount: cookies.length,
          hasLogin: hasCoreLoginCookies(cookies),
          browser: identity.browserHint,
          version: EXTENSION_VERSION,
        })
      }, replyErr)
    return true
  }
  if (msg?.type === 'save-settings') {
    const baseUrl = String(msg.baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, '')
    const isLocal = isLocalGatewayUrl(baseUrl)
    const remotePassword = isLocal ? '' : String(msg.remotePassword || '').trim()
    const browserLabel = String(msg.browserLabel || '').trim() || defaultBrowserLabel()
    if (!isLocal && !remotePassword) {
      setRemoteAuthPaused(true, '向其他设备推送 Cookie 必须填写目标网关的管理密码')
        .then(() => sendResponse({ ok: false, error: '向其他设备推送 Cookie 必须填写目标网关的管理密码' }), replyErr)
      return true
    }
    remoteAuthPaused = false
    remoteAuthPausedAt = 0
    remoteAuthStateLoaded = true
    extApi.storage.local
      .set({
        baseUrl,
        remotePassword,
        browserLabel,
        remoteAuthPaused: false,
        remoteAuthPausedAt: 0,
        remoteAuthError: '',
      })
      .then(() => extApi.storage.local.remove(['webPassword', 'authPaused', 'authError']).catch(() => {}))
      .then(() => resolveIntervalAndEnsureAlarm(true))
      .then(() => {
        startLongPollLoop()
        return pushCookiesToGateway('settings-updated')
      })
      .then((res) => sendResponse({ ok: true, res }), replyErr)
    return true
  }
  return false
})

// 清理旧版残留暂停态；先从 storage 恢复远程鉴权暂停态，再决定是否启动长轮询（避免后台重启后继续用错密码请求）
;(async () => {
  await extApi.storage.local.remove(['authPaused', 'authError']).catch(() => {})
  await loadRemoteAuthPauseState()
  await ensureIdentity().catch(() => {})
  await resolveIntervalAndEnsureAlarm(false).catch(() => {})
  await startLongPollLoop({ allowPeriodicRetry: true })
})()
