<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import type { NetworkAccessConfig, NetworkInfoResponse } from '@/types/pool.ts'
import {
  Check,
  Copy,
  Globe,
  Network,
  ShieldAlert,
  ShieldCheck,
  Wifi,
} from 'lucide-vue-next'

const STORAGE_KEY = 'aistudio_network_access_v1'

const { copied, copy } = useClipboard()
const netInfo = ref<NetworkInfoResponse | null>(null)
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

    # 反代网关（关键：关闭缓冲，确保 SSE 流式输出不卡顿）
    location / {
        proxy_pass http://127.0.0.1:${port.value};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding on;
        proxy_read_timeout 300s;
    }
}`)

const caddySnippet = computed(() => `${customDomain.value.trim() || 'api.example.com'} {
    reverse_proxy 127.0.0.1:${port.value} {
        flush_interval -1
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

function handleCopy(text: string, key: string) {
  void copy(text, key, '已复制到剪贴板')
}

onMounted(() => {
  void loadNetwork()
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
          {{ netInfo.api_key_configured ? `API Key 已启用 (${netInfo.api_key_count})` : '未设 API Key（公网切勿免密开放）' }}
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
          网关默认监听 <code class="font-mono bg-white px-1.5 py-0.5 rounded border border-slate-200">0.0.0.0:{{ port }}</code>，同一 Wi-Fi / 局域网下的手机、平板或另一台电脑可直接访问：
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
        <div class="font-semibold">公网暴露前必做安全检查</div>
        <ul class="list-disc list-inside space-y-1 text-[11px]">
          <li>先在上方「API 密钥管理」添加至少 1 个 <code class="font-mono">api_keys</code>，否则公网任何人都能直接调用你的额度。</li>
          <li>在启动环境设置环境变量 <code class="font-mono">AISTUDIO_WEB_PASSWORD=你的强密码</code> 后重启网关，防止管理控制台和 Cookie 被外部访问。</li>
          <li>家庭宽带在路由器做「端口映射（外部端口 → 本机 {{ selectedLanBase.replace('http://', '') }}）」；云服务器在安全组放行 TCP {{ port }}。</li>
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
  </div>
</template>
