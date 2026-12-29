const extApi = typeof browser !== 'undefined' && browser?.runtime ? browser : chrome

const DEFAULT_BASE_URL = 'http://127.0.0.1:8080'

let cachedHasLocalExtToken = false
let cachedHasRemotePassword = false

function fmtTime(ts) {
  if (!ts) return '-'
  try {
    return new Date(ts).toLocaleTimeString('zh-CN', { hour12: false })
  } catch {
    return '-'
  }
}

function isLocalHostname(hostname) {
  const host = String(hostname || '').trim().toLowerCase()
  return host === '127.0.0.1' || host === 'localhost' || host === '[::1]' || host === '::1'
}

function parseGatewayUrl(urlStr) {
  const raw = typeof urlStr === 'string' ? urlStr.trim() : ''
  if (!raw) {
    return { ok: false, error: '网关地址不能为空', isLocal: true, protocol: '', baseUrl: '' }
  }
  let parsed
  try {
    parsed = new URL(raw)
  } catch {
    return {
      ok: false,
      error: '网关地址格式无效，请输入完整的 http:// 或 https:// 地址',
      isLocal: false,
      protocol: '',
      baseUrl: '',
    }
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return {
      ok: false,
      error: '仅允许 http:// 或 https:// 协议的网关地址',
      isLocal: false,
      protocol: parsed.protocol,
      baseUrl: '',
    }
  }
  return {
    ok: true,
    error: '',
    parsed,
    protocol: parsed.protocol,
    isLocal: isLocalHostname(parsed.hostname),
    baseUrl: `${parsed.origin}${parsed.pathname}`.replace(/\/+$/, ''),
  }
}

function updateModeVisibility(urlStr) {
  const parsed = parseGatewayUrl(urlStr || DEFAULT_BASE_URL)
  const isLocal = parsed.ok ? parsed.isLocal : false
  const localWrap = document.getElementById('localTokenWrap')
  const remoteWrap = document.getElementById('remotePwdWrap')
  const hint = document.getElementById('localModeHint')
  if (localWrap) localWrap.style.display = isLocal ? 'block' : 'none'
  if (remoteWrap) remoteWrap.style.display = isLocal ? 'none' : 'block'
  if (hint) {
    if (!parsed.ok) {
      hint.textContent = parsed.error
    } else if (isLocal) {
      hint.textContent =
        '当前为本机回环地址：使用控制台「本机扩展配对令牌」通过 X-Aistudio-Ext-Token 鉴权，不受后台密码修改或 429 锁定影响。'
    } else if (parsed.protocol === 'https:') {
      hint.textContent =
        '检测到远程 HTTPS 网关地址：必须填写目标网关的管理密码才能加密推送 Cookie。'
    } else {
      hint.textContent =
        '警告：非回环地址默认强制要求 https://；如确需内网明文 HTTP 传输，请勾选上方高危确认项。'
    }
  }
}

function setSafePanelHref(linkEl, baseUrl) {
  if (!linkEl) return
  const parsed = parseGatewayUrl(baseUrl)
  if (parsed.ok) {
    linkEl.href = `${parsed.baseUrl}/`
  } else {
    linkEl.href = `${DEFAULT_BASE_URL}/`
  }
}

async function refreshStatus() {
  const res = await extApi.runtime.sendMessage({ type: 'status' })
  if (!res) return

  const instanceBadge = document.getElementById('instanceBadge')
  const gwBadge = document.getElementById('gwBadge')
  const loginBadge = document.getElementById('loginBadge')
  const statusMsg = document.getElementById('statusMsg')
  const browserLabelInput = document.getElementById('browserLabelInput')
  const baseUrlInput = document.getElementById('baseUrlInput')
  const localExtTokenInput = document.getElementById('localExtTokenInput')
  const remotePwdInput = document.getElementById('remotePwdInput')
  const allowInsecureCheckbox = document.getElementById('allowInsecureHttpCheckbox')
  const openPanelLink = document.getElementById('openPanelLink')

  cachedHasLocalExtToken = Boolean(res.settings?.hasLocalExtToken)
  cachedHasRemotePassword = Boolean(res.settings?.hasRemotePassword)

  if (instanceBadge && res.identity) {
    instanceBadge.textContent = `${res.identity.browserLabel} (${res.identity.instanceId.slice(-6)})`
    instanceBadge.className = 'badge ok'
  }

  if (res.localAuthPaused) {
    gwBadge.textContent = '需配对令牌(已暂停)'
    gwBadge.className = 'badge warn'
  } else if (res.remoteAuthPaused) {
    gwBadge.textContent = '远程鉴权(已暂停)'
    gwBadge.className = 'badge warn'
  } else if (res.gatewayReachable) {
    gwBadge.textContent = res.settings?.isLocal ? '本机已配对' : '远程已连接'
    gwBadge.className = 'badge ok'
  } else {
    gwBadge.textContent = '未连接'
    gwBadge.className = 'badge warn'
  }

  if (res.hasLogin) {
    loginBadge.textContent = `已登录 (${res.cookieCount} 项)`
    loginBadge.className = 'badge ok'
  } else {
    loginBadge.textContent = '未登录'
    loginBadge.className = 'badge warn'
  }

  const last = res.lastResult
  if (res.localAuthPaused && res.localAuthError) {
    statusMsg.textContent = `已暂停：${res.localAuthError}`
  } else if (res.remoteAuthPaused && res.remoteAuthError) {
    statusMsg.textContent = `已暂停：${res.remoteAuthError}`
  } else if (last && last.message) {
    statusMsg.textContent = `最近 (${fmtTime(last.at)})：${last.message}`
  } else {
    statusMsg.textContent = '等待首次同步...'
  }

  if (browserLabelInput && !browserLabelInput.dataset.dirty) {
    browserLabelInput.value = res.identity?.browserLabel || ''
  }
  if (baseUrlInput && !baseUrlInput.dataset.dirty) {
    baseUrlInput.value = res.settings?.baseUrl || DEFAULT_BASE_URL
  }
  if (localExtTokenInput && !localExtTokenInput.dataset.dirty) {
    localExtTokenInput.value = ''
    localExtTokenInput.placeholder = cachedHasLocalExtToken
      ? '已保存配对令牌（留空保持不变，输入新令牌可替换）'
      : '从控制台「Cookie 同步与续期」页复制令牌'
  }
  if (remotePwdInput && !remotePwdInput.dataset.dirty) {
    remotePwdInput.value = ''
    remotePwdInput.placeholder = cachedHasRemotePassword
      ? '已保存管理密码（留空保持不变，输入新密码可替换）'
      : '请输入目标设备 Web 后台管理密码'
  }
  if (allowInsecureCheckbox && !allowInsecureCheckbox.dataset.dirty) {
    allowInsecureCheckbox.checked = Boolean(res.settings?.allowInsecureRemoteHttp)
  }

  const displayUrl = baseUrlInput?.value || res.settings?.baseUrl || DEFAULT_BASE_URL
  updateModeVisibility(displayUrl)
  setSafePanelHref(openPanelLink, res.settings?.baseUrl || DEFAULT_BASE_URL)
}

document.addEventListener('DOMContentLoaded', () => {
  const browserLabelInput = document.getElementById('browserLabelInput')
  const baseUrlInput = document.getElementById('baseUrlInput')
  const localExtTokenInput = document.getElementById('localExtTokenInput')
  const remotePwdInput = document.getElementById('remotePwdInput')
  const allowInsecureCheckbox = document.getElementById('allowInsecureHttpCheckbox')
  const syncBtn = document.getElementById('syncBtn')
  const refreshBtn = document.getElementById('refreshBtn')
  const importAllBtn = document.getElementById('importAllBtn')
  const saveBtn = document.getElementById('saveBtn')
  const statusMsg = document.getElementById('statusMsg')

  browserLabelInput?.addEventListener('input', () => {
    browserLabelInput.dataset.dirty = '1'
  })
  baseUrlInput?.addEventListener('input', () => {
    baseUrlInput.dataset.dirty = '1'
    updateModeVisibility(baseUrlInput.value)
  })
  localExtTokenInput?.addEventListener('input', () => {
    localExtTokenInput.dataset.dirty = '1'
  })
  remotePwdInput?.addEventListener('input', () => {
    remotePwdInput.dataset.dirty = '1'
  })
  allowInsecureCheckbox?.addEventListener('change', () => {
    allowInsecureCheckbox.dataset.dirty = '1'
  })

  syncBtn?.addEventListener('click', async () => {
    syncBtn.disabled = true
    syncBtn.textContent = '同步中...'
    try {
      await extApi.runtime.sendMessage({ type: 'push-now' })
      await refreshStatus()
    } finally {
      syncBtn.disabled = false
      syncBtn.textContent = '同步已有号池'
    }
  })

  importAllBtn?.addEventListener('click', async () => {
    importAllBtn.disabled = true
    importAllBtn.textContent = '正在探活并导入全部账号...'
    try {
      await extApi.runtime.sendMessage({ type: 'import-all' })
      await refreshStatus()
    } finally {
      importAllBtn.disabled = false
      importAllBtn.textContent = '一键导入当前浏览器全部 PG Cookie'
    }
  })

  refreshBtn?.addEventListener('click', async () => {
    refreshBtn.disabled = true
    refreshBtn.textContent = '刷新中...'
    try {
      await extApi.runtime.sendMessage({ type: 'refresh-now' })
      await refreshStatus()
    } finally {
      refreshBtn.disabled = false
      refreshBtn.textContent = '无感知刷新 PG'
    }
  })

  saveBtn?.addEventListener('click', async () => {
    const rawUrl = baseUrlInput?.value?.trim() || DEFAULT_BASE_URL
    const parsed = parseGatewayUrl(rawUrl)
    if (!parsed.ok) {
      statusMsg.textContent = parsed.error
      baseUrlInput?.focus()
      return
    }
    const allowInsecureRemoteHttp = Boolean(allowInsecureCheckbox?.checked)
    if (!parsed.isLocal && parsed.protocol !== 'https:' && !allowInsecureRemoteHttp) {
      statusMsg.textContent =
        '远程网关默认强制要求 https://；如确需内网明文 HTTP 传输，请先勾选高危风险确认框。'
      allowInsecureCheckbox?.focus()
      return
    }

    const typedLocalToken = (localExtTokenInput?.value || '').trim()
    const typedRemotePwd = (remotePwdInput?.value || '').trim()

    if (parsed.isLocal && !typedLocalToken && !cachedHasLocalExtToken) {
      statusMsg.textContent = '请填入控制台的本机扩展配对令牌（可在 Web 控制台「Cookie 同步与续期」页复制）。'
      localExtTokenInput?.focus()
      return
    }
    if (!parsed.isLocal && !typedRemotePwd && !cachedHasRemotePassword) {
      statusMsg.textContent = '向其他设备推送 Cookie 必须填写目标网关的管理密码。'
      remotePwdInput?.focus()
      return
    }

    saveBtn.disabled = true
    try {
      // 跨设备推送时仅在所有校验通过后按需申请目标站点的可选主机权限（符合 Firefox 用户手势策略）
      if (!parsed.isLocal && extApi.permissions?.request) {
        try {
          await extApi.permissions.request({
            origins: [`${parsed.protocol}//${parsed.parsed.host}/*`],
          })
        } catch {
          // 忽略可选权限申请异常
        }
      }
      const saveResp = await extApi.runtime.sendMessage({
        type: 'save-settings',
        browserLabel: browserLabelInput?.value?.trim() || '',
        baseUrl: parsed.baseUrl,
        allowInsecureRemoteHttp,
        localExtToken: typedLocalToken,
        keepExistingLocalExtToken: !typedLocalToken && cachedHasLocalExtToken,
        remotePassword: typedRemotePwd,
        keepExistingRemotePassword: !typedRemotePwd && cachedHasRemotePassword,
      })
      delete browserLabelInput.dataset.dirty
      delete baseUrlInput.dataset.dirty
      if (localExtTokenInput) {
        delete localExtTokenInput.dataset.dirty
        localExtTokenInput.value = ''
      }
      if (remotePwdInput) {
        delete remotePwdInput.dataset.dirty
        remotePwdInput.value = ''
      }
      if (allowInsecureCheckbox) {
        delete allowInsecureCheckbox.dataset.dirty
      }
      statusMsg.textContent =
        saveResp?.ok === false
          ? saveResp.error || '保存失败'
          : '设置已保存并已尝试同步。'
      await refreshStatus()
    } finally {
      saveBtn.disabled = false
    }
  })

  refreshStatus()
})
