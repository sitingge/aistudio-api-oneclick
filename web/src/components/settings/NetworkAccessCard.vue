<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { systemApi } from '@/api/system.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { useToastStore } from '@/stores/toast.ts'
import Modal from '@/components/ui/Modal.vue'
import type { ExtensionSyncStatus, NetworkAccessConfig, NetworkInfoResponse } from '@/types/pool.ts'
import type { ServerListenConfig } from '@/types/system.ts'
import {
  AlertTriangle,
  Check,
  Copy,
  Globe,
  Network,
  Puzzle,
  RefreshCw,
  Save,
  Server,
  ShieldAlert,
  ShieldCheck,
  Wifi,
} from 'lucide-vue-next'

const STORAGE_KEY = 'aistudio_network_access_v1'

const { copied, copy } = useClipboard()
const toast = useToastStore()
const netInfo = ref<NetworkInfoResponse | null>(null)
const serverCfg = ref<ServerListenConfig | null>(null)
const editListenHost = ref('0.0.0.0')
const editListenPort = ref<number>(8080)
const savingServer = ref(false)
const restartingServer = ref(false)
const extStatus = ref<ExtensionSyncStatus | null>(null)
const extPairingToken = ref('')
const extPortModalOpen = ref(false)
const extPortNotice = ref<{
  oldPort: number
  newPort: number
  restarting: boolean
  pendingRedirectUrl: string | null
  pendingReload: boolean
  restartStartedAt: number
}>({
  oldPort: 8080,
  newPort: 8080,
  restarting: false,
  pendingRedirectUrl: null,
  pendingReload: false,
  restartStartedAt: 0,
})
const activeMode = ref<'lan' | 'public' | 'domain'>('lan')
const customPublicHost = ref('')
const customDomain = ref('')
const saveState = ref<'idle' | 'saving' | 'saved' | 'local'>('idle')
const hydrating = ref(true)
let saveTimer: ReturnType<typeof setTimeout> | null = null
let lastSavedPayload = ''

function readLocalAccess(): Partial<NetworkAccessConfig> | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<NetworkAccessConfig>
    return parsed && typeof parsed === 'object' ? parsed : null
  } catch {
    return null
  }
}

function writeLocalAccess(cfg: NetworkAccessConfig) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(cfg))
  } catch {
    // ignore storage errors
  }
}

function currentAccessPayload(): NetworkAccessConfig {
  return {
    mode: activeMode.value,
    public_host: customPublicHost.value.trim(),
    custom_domain: customDomain.value.trim(),
  }
}

async function persistAccessToBackend(immediate = false) {
  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
  }
  const payload = currentAccessPayload()
  writeLocalAccess(payload)
  const serialized = JSON.stringify(payload)
  if (!immediate && serialized === lastSavedPayload) {
    return
  }

  const doSave = async () => {
    const latest = currentAccessPayload()
    const latestKey = JSON.stringify(latest)
    if (latestKey === lastSavedPayload) {
      saveState.value = 'saved'
      return
    }
    saveState.value = 'saving'
    try {
      await poolApi.updateNetworkAccess(latest)
      lastSavedPayload = latestKey
      saveState.value = 'saved'
    } catch {
      saveState.value = 'local'
    }
  }

  if (immediate) {
    await doSave()
  } else {
    saveState.value = 'saving'
    saveTimer = setTimeout(() => {
      saveTimer = null
      void doSave()
    }, 500)
  }
}

watch([activeMode, customPublicHost, customDomain], () => {
  if (hydrating.value) return
  void persistAccessToBackend(false)
})

function handleInputBlur() {
  if (hydrating.value) return
  void persistAccessToBackend(true)
}

const port = computed(() => netInfo.value?.port || 8080)

const selectedLanBase = computed(() => {
  const ip = netInfo.value?.primary_lan_ip || '192.168.1.100'
  return `http://${ip}:${port.value}`
})

const publicBase = computed(() => {
  const raw = customPublicHost.value.trim()
  if (!raw) return `http://你的公网IP:${port.value}`
  if (/^https?:\/\//i.test(raw)) return raw.replace(/\/+$/, '')
  return raw.includes(':') ? `http://${raw}` : `http://${raw}:${port.value}`
})

const domainBase = computed(() => {
  const raw = customDomain.value.trim() || 'api.example.com'
  if (/^https?:\/\//i.test(raw)) return raw.replace(/\/+$/, '')
  return `https://${raw.replace(/\/+$/, '')}`
})

const activeBaseUrl = computed(() => {
  if (activeMode.value === 'lan') return selectedLanBase.value
  if (activeMode.value === 'public') return publicBase.value
  return domainBase.value
})

const nginxSnippet = computed(() => `server {
    listen 443 ssl http2;
    server_name ${customDomain.value.trim() || 'api.example.com'};

    ssl_certificate     /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;

    # 反代网关（关键：关闭缓冲保流式，并清除客户端伪造的 CF 头防 IP 绕过）
    location / {
        proxy_pass http://127.0.0.1:${port.value};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header CF-Connecting-IP "";
        proxy_set_header True-Client-IP "";
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding on;
        proxy_read_timeout 300s;
    }
}`)

const caddySnippet = computed(() => `${customDomain.value.trim() || 'api.example.com'} {
    reverse_proxy 127.0.0.1:${port.value} {
        flush_interval -1
        header_up -CF-Connecting-IP
        header_up -True-Client-IP
    }
}`)

const cloudflaredSnippet = computed(() => `# 无需公网 IP：在本机启动临时或固定 Cloudflare Tunnel
cloudflared tunnel --url http://127.0.0.1:${port.value}`)

const curlSnippet = computed(() => `curl ${activeBaseUrl.value}/v1/chat/completions \\
  -H "Authorization: Bearer 你的API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"gemini-3.8-flash","messages":[{"role":"user","content":"你好"}],"stream":false}'`)

async function loadNetwork() {
  hydrating.value = true
  const localSaved = readLocalAccess()
  if (localSaved) {
    if (localSaved.mode === 'lan' || localSaved.mode === 'public' || localSaved.mode === 'domain') {
      activeMode.value = localSaved.mode
    }
    if (typeof localSaved.public_host === 'string') {
      customPublicHost.value = localSaved.public_host
    }
    if (typeof localSaved.custom_domain === 'string') {
      customDomain.value = localSaved.custom_domain
    }
  }
  try {
    const info = await poolApi.networkInfo()
    netInfo.value = info
    const remote = info.network_access
    if (remote) {
      const hasRemote = Boolean(
        remote.public_host || remote.custom_domain || (remote.mode && remote.mode !== 'lan'),
      )
      const hasLocal = Boolean(
        localSaved && (localSaved.public_host || localSaved.custom_domain || (localSaved.mode && localSaved.mode !== 'lan')),
      )
      if (hasRemote) {
        activeMode.value = remote.mode
        customPublicHost.value = remote.public_host || ''
        customDomain.value = remote.custom_domain || ''
        lastSavedPayload = JSON.stringify(currentAccessPayload())
        writeLocalAccess(currentAccessPayload())
        saveState.value = 'saved'
      } else if (hasLocal) {
        // 首次从本地缓存自动同步到服务端 config.yaml
        hydrating.value = false
        await persistAccessToBackend(true)
        return
      } else {
        lastSavedPayload = JSON.stringify(currentAccessPayload())
      }
    }
  } catch {
    // 忽略失败
  } finally {
    hydrating.value = false
  }
}

async function loadServerListenConfig() {
  try {
    const cfg = await systemApi.getServerListenConfig()
    serverCfg.value = cfg
    editListenHost.value = cfg.configured_host || '0.0.0.0'
    editListenPort.value = cfg.configured_port || 8080
  } catch {
    // ignore
  }
}

async function loadExtensionStatus(): Promise<ExtensionSyncStatus | null> {
  try {
    const [status, pairing] = await Promise.all([
      poolApi.extensionStatus(),
      poolApi.extensionPairingToken().catch(() => null),
    ])
    extStatus.value = status
    if (pairing?.token) {
      extPairingToken.value = pairing.token
    }
    return status
  } catch {
    return extStatus.value
  }
}

function isUsingExtensionMode(status: ExtensionSyncStatus | null): boolean {
  if (!status) return false
  return Boolean(
    status.consent === 'accepted' ||
      status.connected ||
      (status.connected_count ?? 0) > 0,
  )
}

function schedulePostRestartNavigation(targetUrl: string | null, shouldReload: boolean, startedAt: number) {
  const elapsed = Date.now() - startedAt
  const delay = Math.max(0, 2800 - elapsed)
  if (targetUrl) {
    setTimeout(() => {
      window.location.href = targetUrl
    }, delay)
  } else if (shouldReload) {
    setTimeout(() => {
      window.location.reload()
    }, delay)
  }
}

function confirmExtPortModal() {
  const notice = extPortNotice.value
  extPortModalOpen.value = false
  if (notice.restarting && (notice.pendingRedirectUrl || notice.pendingReload)) {
    const redirectUrl = notice.pendingRedirectUrl
    const shouldReload = notice.pendingReload
    const startedAt = notice.restartStartedAt
    extPortNotice.value = {
      ...notice,
      pendingRedirectUrl: null,
      pendingReload: false,
    }
    schedulePostRestartNavigation(redirectUrl, shouldReload, startedAt)
  }
}

async function handleSaveServerConfig(restart: boolean) {
  const targetPort = Number(editListenPort.value)
  if (!Number.isInteger(targetPort) || targetPort < 1 || targetPort > 65535) {
    toast.error('监听端口必须是 1 ~ 65535 之间的整数')
    return
  }
  const targetHost = editListenHost.value.trim() || '0.0.0.0'
  const previousActivePort = Number(
    serverCfg.value?.listen_port || serverCfg.value?.configured_port || port.value || 8080,
  )
  const previousConfiguredPort = Number(
    serverCfg.value?.configured_port || previousActivePort,
  )
  if (restart) {
    restartingServer.value = true
  } else {
    savingServer.value = true
  }
  try {
    // 必须在触发重启前先读取一次扩展模式状态，避免重启瞬间接口不可达
    const currentExtStatus = await loadExtensionStatus()
    const usingExtension = isUsingExtensionMode(currentExtStatus)

    const res = await systemApi.updateServerListenConfig({
      host: targetHost,
      port: targetPort,
      restart,
    })
    serverCfg.value = res
    const portChanged = targetPort !== previousActivePort || targetPort !== previousConfiguredPort

    if (res.restarting) {
      const restartStartedAt = Date.now()
      toast.success(res.message || `已保存并正在按新端口 ${targetPort} 重启服务...`)
      const currentPort = Number(window.location.port || (window.location.protocol === 'https:' ? 443 : 80))
      const isDirectPortAccess = Boolean(window.location.port) || currentPort === (res.listen_port || 8080)
      const nextUrl =
        isDirectPortAccess && targetPort !== currentPort
          ? `${window.location.protocol}//${window.location.hostname}:${targetPort}${window.location.pathname}${window.location.search}`
          : null

      if (portChanged && usingExtension) {
        extPortNotice.value = {
          oldPort: previousActivePort,
          newPort: targetPort,
          restarting: true,
          pendingRedirectUrl: nextUrl,
          pendingReload: !nextUrl,
          restartStartedAt,
        }
        extPortModalOpen.value = true
      } else {
        schedulePostRestartNavigation(nextUrl, !nextUrl, restartStartedAt)
      }
    } else {
      toast.success(res.message || '监听配置已保存，重启网关服务后生效')
      await loadNetwork()
      if (portChanged && usingExtension) {
        extPortNotice.value = {
          oldPort: previousActivePort,
          newPort: targetPort,
          restarting: false,
          pendingRedirectUrl: null,
          pendingReload: false,
          restartStartedAt: 0,
        }
        extPortModalOpen.value = true
      }
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '保存监听端口失败'
    toast.error(msg)
  } finally {
    savingServer.value = false
    restartingServer.value = false
  }
}

function handleCopy(text: string, key: string) {
  void copy(text, key, '已复制到剪贴板')
}

onMounted(() => {
  void loadNetwork()
  void loadServerListenConfig()
  void loadExtensionStatus()
})

onBeforeUnmount(() => {
  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
    void persistAccessToBackend(true)
  }
})
</script>

<template>
  <div class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <Network class="w-4 h-4 text-brand-600" />
        <h3 class="text-sm font-semibold text-slate-900">局域网 / 公网 / 域名调用接入指南</h3>
        <span
          v-if="saveState === 'saving'"
          class="inline-flex items-center rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] font-medium text-slate-500"
        >
          自动保存中...
        </span>
        <span
          v-else-if="saveState === 'saved'"
          class="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[10px] font-medium text-emerald-700"
        >
          <Check class="w-2.5 h-2.5" />
          已自动保存
        </span>
        <span
          v-else-if="saveState === 'local'"
          class="inline-flex items-center rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-medium text-amber-700"
        >
          已保存在本机浏览器
        </span>
      </div>
      <div v-if="netInfo" class="flex flex-wrap items-center gap-2 text-[11px]">
        <span
          class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-medium"
          :class="netInfo.api_key_configured
            ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
            : 'border-amber-200 bg-amber-50 text-amber-800'"
        >
          <ShieldCheck v-if="netInfo.api_key_configured" class="w-3 h-3" />
          <ShieldAlert v-else class="w-3 h-3" />
          {{ netInfo.api_key_configured ? `API Key 已启用 (${netInfo.api_key_count})` : '未设 API Key（仅本机与局域网直连免密，公网自动拦截）' }}
        </span>
        <span
          class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-medium"
          :class="netInfo.web_password_configured
            ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
            : 'border-amber-200 bg-amber-50 text-amber-800'"
        >
          <ShieldCheck v-if="netInfo.web_password_configured" class="w-3 h-3" />
          <ShieldAlert v-else class="w-3 h-3" />
          {{ netInfo.web_password_configured ? 'Web 管理密码已启用' : '未设 AISTUDIO_WEB_PASSWORD' }}
        </span>
      </div>
    </div>

    <!-- 服务监听地址与自定义端口（防 8080 端口扫描器） -->
    <div class="rounded-xl border border-slate-200/90 bg-slate-50/70 p-3.5 space-y-3 text-xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-1.5 font-semibold text-slate-800">
          <Server class="w-3.5 h-3.5 text-brand-600" />
          <span>自定义监听端口与网卡地址</span>
          <span
            v-if="serverCfg"
            class="inline-flex items-center rounded-full border border-slate-200 bg-white px-2 py-0.5 font-mono text-[10px] font-medium text-slate-600"
          >
            当前运行: {{ serverCfg.listen_host }}:{{ serverCfg.listen_port }}
          </span>
          <span
            v-if="serverCfg?.restart_required"
            class="inline-flex items-center rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-medium text-amber-700"
          >
            配置已改，待重启生效
          </span>
        </div>
        <div class="flex items-center gap-1 text-[11px] text-slate-500">
          <span>常用端口:</span>
          <button
            v-for="preset in [8080, 18080, 28443]"
            :key="preset"
            type="button"
            class="rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-700 hover:border-brand-400 cursor-pointer"
            @click="editListenPort = preset"
          >
            {{ preset }}
          </button>
        </div>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-end">
        <div class="md:col-span-5 space-y-1">
          <label class="block text-[11px] font-medium text-slate-600">监听网卡地址 (server.host)</label>
          <select
            v-model="editListenHost"
            class="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-800 outline-none focus:border-brand-500"
          >
            <option value="0.0.0.0">0.0.0.0（所有网卡 · 局域网/公网直连）</option>
            <option value="127.0.0.1">127.0.0.1（仅本机 · VPS 配合 Nginx/Caddy/隧道最安全）</option>
          </select>
        </div>
        <div class="md:col-span-3 space-y-1">
          <label class="block text-[11px] font-medium text-slate-600">监听端口 (1~65535)</label>
          <input
            v-model.number="editListenPort"
            type="number"
            min="1"
            max="65535"
            class="w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-800 outline-none focus:border-brand-500"
            placeholder="例如 18080"
          >
        </div>
        <div class="md:col-span-4 flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50 cursor-pointer"
            :disabled="savingServer || restartingServer"
            @click="handleSaveServerConfig(false)"
          >
            <Save class="w-3.5 h-3.5" />
            <span>{{ savingServer ? '保存中...' : '仅保存' }}</span>
          </button>
          <button
            v-if="serverCfg?.can_auto_restart !== false"
            type="button"
            class="inline-flex items-center gap-1 rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50 cursor-pointer"
            :disabled="savingServer || restartingServer"
            @click="handleSaveServerConfig(true)"
          >
            <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': restartingServer }" />
            <span>{{ restartingServer ? '重启中...' : '保存并重启生效' }}</span>
          </button>
        </div>
      </div>

      <div class="text-[11px] text-slate-500 leading-relaxed space-y-0.5">
        <p>VPS / 公网部署建议：把默认 <code class="font-mono">8080</code> 改成高位随机端口（如 <code class="font-mono">18080</code> / <code class="font-mono">28443</code>），若前面挂了 Nginx / Caddy / Cloudflare Tunnel 则建议把监听地址改为 <code class="font-mono">127.0.0.1</code> 彻底屏蔽公网直扫。</p>
        <p v-if="serverCfg?.env_port_override || serverCfg?.env_host_override" class="text-amber-700">
          提示：检测到启动环境变量已设置 <code class="font-mono">AISTUDIO_PORT / AISTUDIO_HOST</code>；Docker 或命令行手动启动时环境变量优先级高于 config.yaml，请同步更新对应启动参数。
        </p>
      </div>
    </div>

    <!-- 场景切换 -->
    <div class="flex flex-wrap items-center gap-1.5">
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
        :class="activeMode === 'lan' ? 'bg-brand-600 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
        @click="activeMode = 'lan'"
      >
        <Wifi class="w-3.5 h-3.5" />
        <span>局域网调用</span>
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
        :class="activeMode === 'public' ? 'bg-brand-600 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
        @click="activeMode = 'public'"
      >
        <Network class="w-3.5 h-3.5" />
        <span>公网 IP 调用</span>
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
        :class="activeMode === 'domain' ? 'bg-brand-600 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
        @click="activeMode = 'domain'"
      >
        <Globe class="w-3.5 h-3.5" />
        <span>域名 HTTPS 调用</span>
      </button>
    </div>

    <!-- 局域网 -->
    <div v-if="activeMode === 'lan'" class="space-y-3 text-xs">
      <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 space-y-2">
        <div class="text-slate-700 font-medium">
          网关当前监听 <code class="font-mono bg-white px-1.5 py-0.5 rounded border border-slate-200">{{ netInfo?.listen_host || '0.0.0.0' }}:{{ port }}</code>，同一 Wi-Fi / 局域网下的手机、平板或另一台电脑可直接访问：
        </div>
        <div v-if="netInfo?.lan_ips?.length" class="flex flex-wrap gap-2">
          <button
            v-for="ip in netInfo.lan_ips"
            :key="ip"
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1 font-mono text-slate-800 hover:border-brand-300 cursor-pointer"
            @click="handleCopy(`http://${ip}:${port}/v1`, `lan-${ip}`)"
          >
            <span>http://{{ ip }}:{{ port }}/v1</span>
            <Check v-if="copied === `lan-${ip}`" class="w-3 h-3 text-emerald-600" />
            <Copy v-else class="w-3 h-3 text-slate-400" />
          </button>
        </div>
        <div v-else class="text-slate-400">未检测到局域网 IPv4，请在终端执行 ipconfig 查看。</div>
      </div>

      <div v-if="netInfo?.firewall_cmd_ps" class="rounded-xl border border-slate-200 bg-slate-900 text-slate-100 p-3 space-y-1.5">
        <div class="flex items-center justify-between text-[11px] text-slate-400">
          <span>若同局域网设备连不上，请以「管理员 PowerShell」放行专网入站端口 {{ port }}：</span>
          <button
            type="button"
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 cursor-pointer"
            @click="handleCopy(netInfo.firewall_cmd_ps, 'fw')"
          >
            <Check v-if="copied === 'fw'" class="w-3 h-3 text-emerald-400" />
            <Copy v-else class="w-3 h-3" />
            <span>复制</span>
          </button>
        </div>
        <pre class="font-mono text-[11px] overflow-x-auto text-emerald-300"><code>{{ netInfo.firewall_cmd_ps }}</code></pre>
      </div>
    </div>

    <!-- 公网 IP -->
    <div v-else-if="activeMode === 'public'" class="space-y-3 text-xs">
      <div class="rounded-xl border border-amber-200 bg-amber-50/70 p-3.5 space-y-1.5 text-amber-900">
        <div class="font-semibold">公网 / VPS 安全防护说明（已开启默认锁闭）</div>
        <ul class="list-disc list-inside space-y-1 text-[11px]">
          <li>未设 Web 管理密码时，系统现已默认<strong>拦截所有非本机 IP 进入管理后台</strong>，防止 VPS 被扫端口后遭恶意建 Key。</li>
          <li>未设任何 API Key 且未设密码时，系统现已默认<strong>拦截所有非本机 IP 调用 /v1 与 /v1beta 对话接口</strong>。</li>
          <li>公网暴露前请先：1) 改掉默认 8080 端口（上方可直接修改）；2) 设置强 Web 管理密码并开启 IP 白名单；3) 创建带额度限制的 API Key。</li>
          <li>云服务器请在安全组仅放行你的自定义端口（当前 TCP {{ port }}），或改为监听 <code class="font-mono">127.0.0.1</code> 走 Nginx/Caddy HTTPS 反代。</li>
        </ul>
      </div>

      <div class="flex items-center gap-2">
        <span class="text-slate-600 shrink-0">输入公网 IP（可选端口）：</span>
        <input
          v-model="customPublicHost"
          type="text"
          placeholder="例如 123.45.67.89 或 123.45.67.89:18080（输入即自动保存）"
          class="flex-1 rounded-lg border border-slate-200 px-3 py-1.5 font-mono text-xs"
          @blur="handleInputBlur"
        >
      </div>
    </div>

    <!-- 域名 HTTPS -->
    <div v-else class="space-y-3 text-xs">
      <div class="flex items-center gap-2">
        <span class="text-slate-600 shrink-0">输入你的域名：</span>
        <input
          v-model="customDomain"
          type="text"
          placeholder="例如 api.example.com（输入即自动保存）"
          class="flex-1 rounded-lg border border-slate-200 px-3 py-1.5 font-mono text-xs"
          @blur="handleInputBlur"
        >
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <div class="rounded-xl border border-slate-800 bg-slate-900 text-slate-100 p-3 space-y-1.5">
          <div class="flex items-center justify-between text-[11px] text-slate-400">
            <span>Nginx 反向代理配置（已关闭缓冲保流式）</span>
            <button
              type="button"
              class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 cursor-pointer"
              @click="handleCopy(nginxSnippet, 'nginx')"
            >
              <Check v-if="copied === 'nginx'" class="w-3 h-3 text-emerald-400" />
              <Copy v-else class="w-3 h-3" />
              <span>复制</span>
            </button>
          </div>
          <pre class="font-mono text-[11px] overflow-x-auto text-slate-200 leading-relaxed"><code>{{ nginxSnippet }}</code></pre>
        </div>

        <div class="space-y-3">
          <div class="rounded-xl border border-slate-800 bg-slate-900 text-slate-100 p-3 space-y-1.5">
            <div class="flex items-center justify-between text-[11px] text-slate-400">
              <span>Caddyfile（全自动 HTTPS 证书）</span>
              <button
                type="button"
                class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 cursor-pointer"
                @click="handleCopy(caddySnippet, 'caddy')"
              >
                <Check v-if="copied === 'caddy'" class="w-3 h-3 text-emerald-400" />
                <Copy v-else class="w-3 h-3" />
                <span>复制</span>
              </button>
            </div>
            <pre class="font-mono text-[11px] overflow-x-auto text-slate-200"><code>{{ caddySnippet }}</code></pre>
          </div>

          <div class="rounded-xl border border-slate-800 bg-slate-900 text-slate-100 p-3 space-y-1.5">
            <div class="flex items-center justify-between text-[11px] text-slate-400">
              <span>Cloudflare Tunnel（无公网 IP 也能域名调用）</span>
              <button
                type="button"
                class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 cursor-pointer"
                @click="handleCopy(cloudflaredSnippet, 'cf')"
              >
                <Check v-if="copied === 'cf'" class="w-3 h-3 text-emerald-400" />
                <Copy v-else class="w-3 h-3" />
                <span>复制</span>
              </button>
            </div>
            <pre class="font-mono text-[11px] overflow-x-auto text-emerald-300"><code>{{ cloudflaredSnippet }}</code></pre>
          </div>
        </div>
      </div>
    </div>

    <!-- 当前模式对应接口地址与 cURL 测通 -->
    <div class="rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 space-y-2 text-xs">
      <div class="grid grid-cols-1 md:grid-cols-2 gap-2">
        <div class="flex items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2">
          <div class="min-w-0">
            <div class="text-[11px] text-slate-400">OpenAI 兼容接口（Cherry Studio / SillyTavern / NextChat）</div>
            <div class="font-mono text-slate-800 truncate">{{ activeBaseUrl }}/v1</div>
          </div>
          <button
            type="button"
            class="shrink-0 p-1.5 rounded hover:bg-slate-100 text-slate-500 cursor-pointer"
            @click="handleCopy(`${activeBaseUrl}/v1`, 'oa-url')"
          >
            <Check v-if="copied === 'oa-url'" class="w-3.5 h-3.5 text-emerald-600" />
            <Copy v-else class="w-3.5 h-3.5" />
          </button>
        </div>

        <div class="flex items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2">
          <div class="min-w-0">
            <div class="text-[11px] text-slate-400">Google Gemini 原生地址（Base URL，勿重复加 /v1beta）</div>
            <div class="font-mono text-slate-800 truncate">{{ activeBaseUrl }}</div>
          </div>
          <button
            type="button"
            class="shrink-0 p-1.5 rounded hover:bg-slate-100 text-slate-500 cursor-pointer"
            @click="handleCopy(activeBaseUrl, 'gm-url')"
          >
            <Check v-if="copied === 'gm-url'" class="w-3.5 h-3.5 text-emerald-600" />
            <Copy v-else class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>

      <div class="rounded-lg border border-slate-800 bg-slate-900 text-slate-100 p-2.5">
        <div class="flex items-center justify-between text-[11px] text-slate-400 mb-1">
          <span>对应 cURL 测试命令</span>
          <button
            type="button"
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 cursor-pointer"
            @click="handleCopy(curlSnippet, 'curl-demo')"
          >
            <Check v-if="copied === 'curl-demo'" class="w-3 h-3 text-emerald-400" />
            <Copy v-else class="w-3 h-3" />
            <span>复制</span>
          </button>
        </div>
        <pre class="font-mono text-[11px] overflow-x-auto text-slate-200"><code>{{ curlSnippet }}</code></pre>
      </div>
    </div>

    <!-- 扩展模式修改端口同步提醒弹窗 -->
    <Modal
      :model-value="extPortModalOpen"
      title="请同步修改浏览器扩展端口"
      max-width="md"
      @update:model-value="(val) => { if (!val) confirmExtPortModal() }"
    >
      <div class="space-y-4 text-xs sm:text-sm">
        <div class="rounded-xl border border-amber-200 dark:border-amber-500/40 bg-amber-50/90 dark:bg-amber-500/10 p-3.5 flex items-start gap-3">
          <AlertTriangle class="w-5 h-5 text-amber-600 dark:text-amber-400 shrink-0 mt-0.5" />
          <div class="space-y-1.5 text-amber-900 dark:text-amber-200 leading-relaxed">
            <p class="font-semibold">
              检测到当前正在使用浏览器扩展模式，网关端口已更改为
              <span class="font-mono px-1.5 py-0.5 rounded bg-amber-200/70 dark:bg-amber-500/30">{{ extPortNotice.newPort }}</span>
              <span v-if="extPortNotice.oldPort !== extPortNotice.newPort" class="text-[11px] font-normal text-amber-800/80 dark:text-amber-300/80">
                （原端口 {{ extPortNotice.oldPort }}）
              </span>
            </p>
            <p class="text-xs text-amber-800 dark:text-amber-300">
              请务必同步修改浏览器扩展里的<strong>「网关地址」</strong>端口；<strong>不修改扩展端口会导致扩展无法向网关传输 Cookie 及自动保活续期</strong>。
            </p>
          </div>
        </div>

        <div class="rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/80 dark:bg-slate-800/60 p-3.5 space-y-2">
          <div class="flex items-center justify-between gap-2">
            <span class="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-800 dark:text-slate-100">
              <Puzzle class="w-3.5 h-3.5 text-brand-600 dark:text-brand-400" />
              新的扩展网关地址（本机直连）
            </span>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-md border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-700 px-2 py-0.5 text-[11px] font-medium text-slate-700 dark:text-slate-200 hover:border-brand-400 cursor-pointer"
              @click="handleCopy(`http://127.0.0.1:${extPortNotice.newPort}`, 'ext-new-port-url')"
            >
              <Check v-if="copied === 'ext-new-port-url'" class="w-3 h-3 text-emerald-600" />
              <Copy v-else class="w-3 h-3" />
              <span>{{ copied === 'ext-new-port-url' ? '已复制' : '复制地址' }}</span>
            </button>
          </div>
          <div class="font-mono text-xs rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-2 text-slate-900 dark:text-slate-100 select-all">
            http://127.0.0.1:{{ extPortNotice.newPort }}
          </div>
          <p class="text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
            操作方法：点击浏览器右上角 <strong>「AI Studio PG · Cookie 同步」</strong> 扩展图标 → 将 <strong>网关地址</strong> 改为上方新地址 → 确认已填入 <strong>本机扩展配对令牌</strong> → 点击 <strong>「保存设置并测试连接」</strong>（若用其他设备推 Cookie 到本机，也请同步修改目标端口并优先使用 HTTPS）。
          </p>
          <div v-if="extPairingToken" class="pt-1 flex items-center justify-between gap-2 border-t border-slate-200 dark:border-slate-700">
            <span class="text-[11px] text-slate-600 dark:text-slate-300">本机扩展配对令牌 (X-Aistudio-Ext-Token)</span>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-md border border-slate-200 dark:border-slate-600 bg-white dark:bg-slate-700 px-2 py-0.5 text-[11px] font-medium text-slate-700 dark:text-slate-200 hover:border-brand-400 cursor-pointer"
              @click="handleCopy(extPairingToken, 'ext-modal-pairing-token')"
            >
              <Check v-if="copied === 'ext-modal-pairing-token'" class="w-3 h-3 text-emerald-600" />
              <Copy v-else class="w-3 h-3" />
              <span>{{ copied === 'ext-modal-pairing-token' ? '已复制令牌' : '复制配对令牌' }}</span>
            </button>
          </div>
        </div>

        <p v-if="extPortNotice.restarting" class="text-[11px] text-slate-500 dark:text-slate-400">
          网关正在按新端口 <code class="font-mono">{{ extPortNotice.newPort }}</code> 重启，点击下方「确定」后将自动跳转到新地址。
        </p>
      </div>

      <template #footer>
        <button
          type="button"
          class="inline-flex items-center justify-center rounded-lg bg-brand-600 px-4 py-2 text-xs sm:text-sm font-semibold text-white hover:bg-brand-700 transition-colors cursor-pointer"
          @click="confirmExtPortModal"
        >
          确定
        </button>
      </template>
    </Modal>
  </div>
</template>
