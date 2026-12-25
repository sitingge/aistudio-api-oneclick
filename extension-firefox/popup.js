const extApi = typeof browser !== 'undefined' && browser?.runtime ? browser : chrome

function fmtTime(ts) {
  if (!ts) return '-'
  try {
    return new Date(ts).toLocaleTimeString('zh-CN', { hour12: false })
  } catch {
    return '-'
  }
}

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

function updateRemotePwdVisibility(urlStr) {
  const isLocal = isLocalGatewayUrl(urlStr)
  const wrap = document.getElementById('remotePwdWrap')
  const hint = document.getElementById('localModeHint')
  if (wrap) wrap.style.display = isLocal ? 'none' : 'block'
  if (hint) {
    hint.textContent = isLocal
      ? '当前为本机直连地址：免密通信，不受后台密码或外部攻击影响。'
      : '检测到跨设备/远程网关地址：必须填写目标网关的管理密码才能推送 Cookie。'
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
  const remotePwdInput = document.getElementById('remotePwdInput')
  const openPanelLink = document.getElementById('openPanelLink')

  if (instanceBadge && res.identity) {
    instanceBadge.textContent = `${res.identity.browserLabel} (${res.identity.instanceId.slice(-6)})`
    instanceBadge.className = 'badge ok'
  }

  if (res.remoteAuthPaused) {
    gwBadge.textContent = '远程需密码(已暂停)'
    gwBadge.className = 'badge warn'
  } else if (res.gatewayReachable) {
    gwBadge.textContent = res.settings?.isLocal ? '本机已连接' : '远程已连接'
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
  if (res.remoteAuthPaused && res.remoteAuthError) {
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
    baseUrlInput.value = res.settings?.baseUrl || 'http://127.0.0.1:8080'
  }
  if (remotePwdInput && !remotePwdInput.dataset.dirty) {
    remotePwdInput.value = res.settings?.remotePassword || ''
  }
  updateRemotePwdVisibility(baseUrlInput?.value || res.settings?.baseUrl || 'http://127.0.0.1:8080')
  if (openPanelLink) {
    openPanelLink.href = `${(res.settings?.baseUrl || 'http://127.0.0.1:8080').replace(/\/+$/, '')}/`
  }
}

document.addEventListener('DOMContentLoaded', () => {
  const browserLabelInput = document.getElementById('browserLabelInput')
  const baseUrlInput = document.getElementById('baseUrlInput')
  const remotePwdInput = document.getElementById('remotePwdInput')
  const syncBtn = document.getElementById('syncBtn')
  const refreshBtn = document.getElementById('refreshBtn')
  const importAllBtn = document.getElementById('importAllBtn')
  const saveBtn = document.getElementById('saveBtn')
  const statusMsg = document.getElementById('statusMsg')

  browserLabelInput?.addEventListener('input', () => { browserLabelInput.dataset.dirty = '1' })
  baseUrlInput?.addEventListener('input', () => {
    baseUrlInput.dataset.dirty = '1'
    updateRemotePwdVisibility(baseUrlInput.value)
  })
  remotePwdInput?.addEventListener('input', () => { remotePwdInput.dataset.dirty = '1' })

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
    const nextUrl = baseUrlInput?.value?.trim() || 'http://127.0.0.1:8080'
    const isLocal = isLocalGatewayUrl(nextUrl)
    const remotePassword = isLocal ? '' : (remotePwdInput?.value || '').trim()
    if (!isLocal && !remotePassword) {
      statusMsg.textContent = '向其他设备推送 Cookie 必须填写目标网关的管理密码。'
      remotePwdInput?.focus()
      return
    }
    saveBtn.disabled = true
    try {
      // 跨设备推送时在用户点击同步调用栈中按需申请目标站点的可选主机权限（符合 Firefox 用户手势策略）
      if (!isLocal && extApi.permissions?.request) {
        try {
          const parsed = new URL(nextUrl)
          await extApi.permissions.request({ origins: [`${parsed.protocol}//${parsed.host}/*`] })
        } catch {
          // 忽略可选权限申请异常
        }
      }
      const saveResp = await extApi.runtime.sendMessage({
        type: 'save-settings',
        browserLabel: browserLabelInput?.value?.trim() || '',
        baseUrl: nextUrl,
        remotePassword,
      })
      delete browserLabelInput.dataset.dirty
      delete baseUrlInput.dataset.dirty
      if (remotePwdInput) delete remotePwdInput.dataset.dirty
      statusMsg.textContent = saveResp?.ok === false
        ? (saveResp.error || '保存失败')
        : '设置已保存并已尝试同步。'
      await refreshStatus()
    } finally {
      saveBtn.disabled = false
    }
  })

  refreshStatus()
})
