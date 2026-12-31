<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { systemApi } from '@/api/system.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { useToastStore } from '@/stores/toast.ts'
import Button from '@/components/ui/Button.vue'
import Modal from '@/components/ui/Modal.vue'
import type { ExtensionSyncStatus, NetworkInfoResponse } from '@/types/pool.ts'
import type { ServerListenConfig } from '@/types/system.ts'
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Copy,
  Info,
  Loader2,
  Lock,
  Network,
  Puzzle,
  RefreshCw,
  Server,
  Terminal,
  Wifi,
} from 'lucide-vue-next'

const { copied, copy } = useClipboard()
const toast = useToastStore()

const netInfo = ref<NetworkInfoResponse | null>(null)
const serverCfg = ref<ServerListenConfig | null>(null)
const editListenHost = ref<'127.0.0.1' | '0.0.0.0'>('127.0.0.1')
const editListenPort = ref<number>(8080)
const selectedLanIp = ref<string>('')
const restartingServer = ref(false)
const pollingNewPort = ref(false)
const extStatus = ref<ExtensionSyncStatus | null>(null)
const extPortModalOpen = ref(false)
const extPortNotice = ref<{
  oldPort: number
  newPort: number
  restarting: boolean
  newPortOnline: boolean
  pendingRedirectUrl: string | null
}>({
  oldPort: 8080,
  newPort: 8080,
  restarting: false,
  newPortOnline: false,
  pendingRedirectUrl: null,
})

let unmounted = false

function normalizeHost(host?: string | null): '127.0.0.1' | '0.0.0.0' {
  const trimmed = (host || '').trim().toLowerCase()
  if (trimmed === '127.0.0.1' || trimmed === 'localhost' || trimmed === '::1') {
    return '127.0.0.1'
  }
  return '0.0.0.0'
}

const activePort = computed(() => serverCfg.value?.listen_port || netInfo.value?.port || 8080)

const activeListenHost = computed(() =>
  normalizeHost(serverCfg.value?.listen_host || netInfo.value?.listen_host || '127.0.0.1'),
)

const isLocalOnlyActive = computed(() => activeListenHost.value === '127.0.0.1')

const lanIps = computed(() => netInfo.value?.lan_ips ?? [])

const effectiveLanIp = computed(
  () => selectedLanIp.value || netInfo.value?.primary_lan_ip || lanIps.value[0] || '',
)

const localOpenAiUrl = computed(() => `http://127.0.0.1:${activePort.value}/v1`)
const localGeminiUrl = computed(() => `http://127.0.0.1:${activePort.value}`)
const lanOpenAiUrl = computed(() =>
  effectiveLanIp.value ? `http://${effectiveLanIp.value}:${activePort.value}/v1` : '',
)
const lanGeminiUrl = computed(() =>
  effectiveLanIp.value ? `http://${effectiveLanIp.value}:${activePort.value}` : '',
)

const hasPendingChanges = computed(() => {
  if (!serverCfg.value) return false
  const runningHost = normalizeHost(serverCfg.value.listen_host)
  return (
    editListenHost.value !== runningHost ||
    Number(editListenPort.value) !== serverCfg.value.listen_port ||
    Boolean(serverCfg.value.restart_required)
  )
})

async function loadNetwork() {
  try {
    const info = await poolApi.networkInfo()
    netInfo.value = info
    const ips = info.lan_ips ?? []
    if (!selectedLanIp.value || !ips.includes(selectedLanIp.value)) {
      selectedLanIp.value = info.primary_lan_ip || ips[0] || ''
    }
  } catch {
    // ignore transient load failure
  }
}

async function loadServerListenConfig() {
  try {
    const cfg = await systemApi.getServerListenConfig()
    serverCfg.value = cfg
    editListenHost.value = normalizeHost(cfg.configured_host || cfg.listen_host)
    editListenPort.value = cfg.configured_port || cfg.listen_port || 8080
  } catch {
    // ignore transient load failure
  }
}

async function loadExtensionStatus(): Promise<ExtensionSyncStatus | null> {
  try {
    const status = await poolApi.extensionStatus()
    extStatus.value = status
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

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms)
  })
}

async function pollGatewayHealth(targetPort: number, initialDelayMs: number): Promise<boolean> {
  await sleep(initialDelayMs)
  const healthUrl = `http://127.0.0.1:${targetPort}/health`
  for (let attempt = 0; attempt < 26; attempt++) {
    if (unmounted) return false
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 1200)
    try {
      await fetch(healthUrl, {
        mode: 'no-cors',
        cache: 'no-store',
        signal: controller.signal,
      })
      clearTimeout(timer)
      return true
    } catch {
      clearTimeout(timer)
      await sleep(500)
    }
  }
  return false
}

function buildPortRedirectUrl(targetPort: number): string {
  return `http://127.0.0.1:${targetPort}${window.location.pathname}${window.location.hash}`
}

function confirmExtPortModal() {
  extPortModalOpen.value = false
  if (pollingNewPort.value) {
    // 后台仍在探测新端口 /health，探测就绪后会自动完成跳转
    return
  }
  const redirectUrl = extPortNotice.value.pendingRedirectUrl
  if (redirectUrl) {
    extPortNotice.value.pendingRedirectUrl = null
    window.location.href = redirectUrl
  } else if (extPortNotice.value.restarting) {
    void Promise.all([loadNetwork(), loadServerListenConfig()])
  }
}

async function handleSaveAndApply() {
  const targetPort = Number(editListenPort.value)
  if (!Number.isInteger(targetPort) || targetPort < 1 || targetPort > 65535) {
    toast.error('监听端口必须是 1 ~ 65535 之间的整数')
    return
  }

  const targetHost = editListenHost.value
  const previousActivePort = activePort.value
  const previousConfiguredPort = serverCfg.value?.configured_port || previousActivePort

  restartingServer.value = true
  try {
    // 重启前先读取一次浏览器扩展状态，避免重启瞬间接口不可达
    const currentExtStatus = await loadExtensionStatus()
    const usingExtension = isUsingExtensionMode(currentExtStatus)

    const res = await systemApi.updateServerListenConfig({
      host: targetHost,
      port: targetPort,
      restart: true,
    })
    serverCfg.value = res

    const portChanged =
      targetPort !== previousActivePort || targetPort !== previousConfiguredPort
    const currentWindowPort = Number(
      window.location.port || (window.location.protocol === 'https:' ? 443 : 80),
    )
    const needPortRedirect = targetPort !== currentWindowPort
    const nextUrl = needPortRedirect ? buildPortRedirectUrl(targetPort) : null

    if (res.restarting) {
      toast.success(res.message || `正在平滑重启本地网关（${targetHost}:${targetPort}）...`)
      pollingNewPort.value = true

      if (portChanged && usingExtension) {
        extPortNotice.value = {
          oldPort: previousActivePort,
          newPort: targetPort,
          restarting: true,
          newPortOnline: false,
          pendingRedirectUrl: nextUrl,
        }
        extPortModalOpen.value = true

        const online = await pollGatewayHealth(targetPort, needPortRedirect ? 700 : 1300)
        pollingNewPort.value = false
        extPortNotice.value.newPortOnline = online

        if (!unmounted && !extPortModalOpen.value) {
          if (nextUrl) {
            window.location.href = nextUrl
          } else {
            await Promise.all([loadNetwork(), loadServerListenConfig()])
          }
        }
      } else {
        await pollGatewayHealth(targetPort, needPortRedirect ? 700 : 1300)
        pollingNewPort.value = false
        if (unmounted) return
        if (nextUrl) {
          window.location.href = nextUrl
          return
        }
        await Promise.all([loadNetwork(), loadServerListenConfig()])
        toast.success(`网关已平滑重启生效（当前监听 ${targetHost}:${targetPort}）`)
      }
    } else {
      toast.success(res.message || '监听配置已保存，重启桌面网关后生效')
      await Promise.all([loadNetwork(), loadServerListenConfig()])
      if (portChanged && usingExtension) {
        extPortNotice.value = {
          oldPort: previousActivePort,
          newPort: targetPort,
          restarting: false,
          newPortOnline: true,
          pendingRedirectUrl: null,
        }
        extPortModalOpen.value = true
      }
    }
  } catch (err: unknown) {
    pollingNewPort.value = false
    const msg = err instanceof Error ? err.message : '保存监听配置失败'
    toast.error(msg)
  } finally {
    restartingServer.value = false
  }
}

function handleCopy(text: string, key: string, label = '已复制到剪贴板') {
  if (!text) return
  void copy(text, key, label)
}

onMounted(() => {
  void loadNetwork()
  void loadServerListenConfig()
  void loadExtensionStatus()
})

onBeforeUnmount(() => {
  unmounted = true
})
</script>

<template>
  <div class="rounded-2xl border border-slate-200/80 bg-white p-6 shadow-xs space-y-5">
    <!-- 顶部标题与当前运行状态 -->
    <div class="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-4">
      <div class="flex items-center gap-2.5">
        <div class="p-2 rounded-xl bg-brand-50 text-brand-600 border border-brand-100">
          <Network class="w-5 h-5" />
        </div>
        <div>
          <h3 class="text-sm font-semibold text-slate-900 flex flex-wrap items-center gap-2">
            <span>本机与局域网监听接入</span>
            <span
              class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-mono text-[11px] font-semibold"
              :class="isLocalOnlyActive
                ? 'border-slate-200 bg-slate-100 text-slate-700'
                : 'border-emerald-200 bg-emerald-50 text-emerald-700'"
            >
              <Lock v-if="isLocalOnlyActive" class="w-3 h-3" />
              <Wifi v-else class="w-3 h-3" />
              <span>当前监听 {{ activeListenHost }}:{{ activePort }}</span>
            </span>
          </h3>
          <p class="text-[11px] text-slate-500 mt-0.5">
            配置本机或家庭/办公局域网设备调用范围与端口，一键复制客户端接入地址。
          </p>
        </div>
      </div>

      <span
        v-if="hasPendingChanges"
        class="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-[11px] font-medium text-amber-800"
      >
        <span>配置已修改，点击下方「保存并应用」即时生效</span>
      </span>
    </div>

    <!-- 1. 监听范围切换（两张直观单选卡片） -->
    <div class="space-y-2.5">
      <div class="text-xs font-semibold text-slate-800">1. 选择允许调用接口的设备范围</div>
      <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
        <!-- 仅本机访问 -->
        <button
          type="button"
          class="text-left rounded-xl border p-4 transition-all cursor-pointer flex items-start gap-3"
          :class="editListenHost === '127.0.0.1'
            ? 'border-brand-400 bg-brand-50/50 ring-2 ring-brand-500/15'
            : 'border-slate-200 bg-slate-50/50 hover:bg-slate-50'"
          @click="editListenHost = '127.0.0.1'"
        >
          <div
            class="mt-0.5 p-2 rounded-lg shrink-0"
            :class="editListenHost === '127.0.0.1'
              ? 'bg-brand-600 text-white'
              : 'bg-slate-200/70 text-slate-600'"
          >
            <Lock class="w-4 h-4" />
          </div>
          <div class="min-w-0 flex-1 space-y-1">
            <div class="flex items-center justify-between gap-2">
              <span class="text-xs font-semibold text-slate-900">
                仅本机访问 <code class="font-mono text-[11px] text-brand-700">(127.0.0.1)</code>
              </span>
              <CheckCircle2
                v-if="editListenHost === '127.0.0.1'"
                class="w-4 h-4 text-brand-600 shrink-0"
              />
            </div>
            <p class="text-[11px] text-slate-500 leading-relaxed">
              仅当前这台 Windows 电脑上的客户端（如本机 SillyTavern 酒馆、Cherry Studio）可调用接口，彻底隔绝局域网其他设备。
            </p>
          </div>
        </button>

        <!-- 允许局域网访问 -->
        <button
          type="button"
          class="text-left rounded-xl border p-4 transition-all cursor-pointer flex items-start gap-3"
          :class="editListenHost === '0.0.0.0'
            ? 'border-brand-400 bg-brand-50/50 ring-2 ring-brand-500/15'
            : 'border-slate-200 bg-slate-50/50 hover:bg-slate-50'"
          @click="editListenHost = '0.0.0.0'"
        >
          <div
            class="mt-0.5 p-2 rounded-lg shrink-0"
            :class="editListenHost === '0.0.0.0'
              ? 'bg-brand-600 text-white'
              : 'bg-slate-200/70 text-slate-600'"
          >
            <Wifi class="w-4 h-4" />
          </div>
          <div class="min-w-0 flex-1 space-y-1">
            <div class="flex items-center justify-between gap-2">
              <span class="text-xs font-semibold text-slate-900">
                允许局域网访问 <code class="font-mono text-[11px] text-brand-700">(0.0.0.0)</code>
              </span>
              <CheckCircle2
                v-if="editListenHost === '0.0.0.0'"
                class="w-4 h-4 text-brand-600 shrink-0"
              />
            </div>
            <p class="text-[11px] text-slate-500 leading-relaxed">
              除本机外，允许连接同一 Wi-Fi / 路由器的手机、平板或其他电脑调用模型接口（桌面管理控制台仍严格锁定仅本机可打开）。
            </p>
          </div>
        </button>
      </div>
    </div>

    <!-- 2. 服务监听端口 + 保存并应用 -->
    <div class="rounded-xl border border-slate-200/90 bg-slate-50/70 p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-1.5 text-xs font-semibold text-slate-800">
          <Server class="w-3.5 h-3.5 text-brand-600" />
          <span>2. 服务监听端口</span>
        </div>
        <div class="flex items-center gap-1.5 text-[11px] text-slate-500">
          <span>快捷端口：</span>
          <button
            v-for="preset in [8080, 8888, 18080]"
            :key="preset"
            type="button"
            class="rounded-md border px-2 py-0.5 font-mono text-[11px] transition-colors cursor-pointer"
            :class="editListenPort === preset
              ? 'border-brand-400 bg-brand-50 text-brand-700 font-semibold'
              : 'border-slate-200 bg-white text-slate-600 hover:border-brand-300'"
            @click="editListenPort = preset"
          >
            {{ preset }}
          </button>
        </div>
      </div>

      <div class="flex flex-col sm:flex-row sm:items-center gap-3">
        <div class="flex items-center gap-2 sm:w-64">
          <input
            v-model.number="editListenPort"
            type="number"
            min="1"
            max="65535"
            placeholder="8080"
            class="w-full rounded-xl border border-slate-200 bg-white px-3 py-2 font-mono text-xs text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
          >
          <span class="text-[11px] text-slate-400 whitespace-nowrap">1 ~ 65535</span>
        </div>

        <Button
          variant="primary"
          size="sm"
          :loading="restartingServer || pollingNewPort"
          @click="handleSaveAndApply"
        >
          <RefreshCw v-if="!restartingServer && !pollingNewPort" class="w-3.5 h-3.5" />
          <span>
            {{
              pollingNewPort
                ? `正在等待新端口 ${editListenPort} 就绪...`
                : restartingServer
                  ? '正在保存并重启...'
                  : '保存并应用（平滑重启网关）'
            }}
          </span>
        </Button>
      </div>
    </div>

    <!-- 3. 客户端接入地址一键复制面板 -->
    <div class="space-y-3">
      <div class="text-xs font-semibold text-slate-800">3. 客户端接入地址（一键复制填入客户端）</div>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-3.5 text-xs">
        <!-- 本机接入地址 -->
        <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="font-semibold text-slate-800 flex items-center gap-1.5">
              <Lock class="w-3.5 h-3.5 text-brand-600" />
              <span>本机客户端接入地址</span>
            </span>
            <span class="rounded-full bg-emerald-50 border border-emerald-200 px-2 py-0.5 text-[10px] font-medium text-emerald-700">
              本机始终可用
            </span>
          </div>

          <div class="space-y-2">
            <div class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 bg-white px-3 py-2.5">
              <div class="min-w-0">
                <div class="text-[11px] text-slate-500">
                  OpenAI 兼容地址（酒馆 SillyTavern / Cherry Studio / Chatbox）
                </div>
                <div class="font-mono text-slate-900 font-medium truncate mt-0.5">
                  {{ localOpenAiUrl }}
                </div>
              </div>
              <button
                type="button"
                class="shrink-0 inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 hover:bg-slate-100 px-2.5 py-1.5 text-[11px] font-medium text-slate-700 cursor-pointer"
                @click="handleCopy(localOpenAiUrl, 'local-openai', '已复制本机 OpenAI 兼容地址')"
              >
                <Check v-if="copied === 'local-openai'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                <span>{{ copied === 'local-openai' ? '已复制' : '复制' }}</span>
              </button>
            </div>

            <div class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 bg-white px-3 py-2.5">
              <div class="min-w-0">
                <div class="text-[11px] text-slate-500">
                  Gemini 原生地址（Base URL 免加 <code class="font-mono">/v1beta</code>，自动兼容 <code class="font-mono">/v1beta</code>）
                </div>
                <div class="font-mono text-slate-900 font-medium truncate mt-0.5">
                  {{ localGeminiUrl }}
                </div>
              </div>
              <button
                type="button"
                class="shrink-0 inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 hover:bg-slate-100 px-2.5 py-1.5 text-[11px] font-medium text-slate-700 cursor-pointer"
                @click="handleCopy(localGeminiUrl, 'local-gemini', '已复制本机 Gemini 原生地址')"
              >
                <Check v-if="copied === 'local-gemini'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                <span>{{ copied === 'local-gemini' ? '已复制' : '复制' }}</span>
              </button>
            </div>
          </div>
        </div>

        <!-- 局域网接入地址 -->
        <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-4 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-semibold text-slate-800 flex items-center gap-1.5">
              <Wifi class="w-3.5 h-3.5 text-brand-600" />
              <span>局域网接入地址（同 Wi-Fi 手机 / 平板 / 电脑）</span>
            </span>

            <!-- 多网卡局域网 IP 切换 -->
            <select
              v-if="lanIps.length > 1"
              v-model="selectedLanIp"
              class="rounded-lg border border-slate-200 bg-white px-2 py-1 font-mono text-[11px] text-slate-700 outline-none focus:border-brand-500 cursor-pointer"
              title="选择本机局域网网卡 IP"
            >
              <option v-for="ip in lanIps" :key="ip" :value="ip">
                网卡 IP: {{ ip }}
              </option>
            </select>
            <span
              v-else-if="effectiveLanIp"
              class="rounded-full bg-white border border-slate-200 px-2 py-0.5 font-mono text-[10px] text-slate-600"
            >
              本机 IP: {{ effectiveLanIp }}
            </span>
          </div>

          <!-- 当前为 127.0.0.1 时的温和提示 -->
          <div
            v-if="isLocalOnlyActive"
            class="rounded-lg border border-amber-200/80 bg-amber-50/80 px-3 py-2 text-[11px] text-amber-900 flex items-start gap-2 leading-relaxed"
          >
            <Info class="w-3.5 h-3.5 text-amber-600 shrink-0 mt-0.5" />
            <span>当前为仅本机模式，切换为「允许局域网访问 (0.0.0.0)」并保存后即可在手机/局域网设备调用</span>
          </div>

          <div v-if="effectiveLanIp" class="space-y-2" :class="{ 'opacity-75': isLocalOnlyActive }">
            <div class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 bg-white px-3 py-2.5">
              <div class="min-w-0">
                <div class="text-[11px] text-slate-500">
                  局域网 OpenAI 兼容地址
                </div>
                <div class="font-mono text-slate-900 font-medium truncate mt-0.5">
                  {{ lanOpenAiUrl }}
                </div>
              </div>
              <button
                type="button"
                class="shrink-0 inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 hover:bg-slate-100 px-2.5 py-1.5 text-[11px] font-medium text-slate-700 cursor-pointer"
                @click="handleCopy(lanOpenAiUrl, 'lan-openai', '已复制局域网 OpenAI 兼容地址')"
              >
                <Check v-if="copied === 'lan-openai'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                <span>{{ copied === 'lan-openai' ? '已复制' : '复制' }}</span>
              </button>
            </div>

            <div class="flex items-center justify-between gap-2 rounded-xl border border-slate-200 bg-white px-3 py-2.5">
              <div class="min-w-0">
                <div class="text-[11px] text-slate-500">
                  局域网 Gemini 原生地址（兼容 <code class="font-mono">/v1beta</code>）
                </div>
                <div class="font-mono text-slate-900 font-medium truncate mt-0.5">
                  {{ lanGeminiUrl }}
                </div>
              </div>
              <button
                type="button"
                class="shrink-0 inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 hover:bg-slate-100 px-2.5 py-1.5 text-[11px] font-medium text-slate-700 cursor-pointer"
                @click="handleCopy(lanGeminiUrl, 'lan-gemini', '已复制局域网 Gemini 原生地址')"
              >
                <Check v-if="copied === 'lan-gemini'" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5 text-slate-500" />
                <span>{{ copied === 'lan-gemini' ? '已复制' : '复制' }}</span>
              </button>
            </div>
          </div>

          <div
            v-else
            class="rounded-xl border border-dashed border-slate-200 bg-white px-3.5 py-4 text-[11px] text-slate-500 text-center"
          >
            暂未检测到本机局域网 IPv4 地址，请确认电脑已连接路由器 Wi-Fi 或网线。
          </div>
        </div>
      </div>

      <!-- Windows 防火墙放行辅助（仅在开启局域网访问且后端提供命令时可展开查看） -->
      <details
        v-if="!isLocalOnlyActive && netInfo?.firewall_cmd_ps"
        class="rounded-xl border border-slate-200 bg-slate-50/60 px-4 py-2.5 text-xs group"
      >
        <summary class="cursor-pointer select-none font-medium text-slate-700 flex items-center gap-1.5">
          <Terminal class="w-3.5 h-3.5 text-brand-600" />
          <span>同 Wi-Fi 手机或平板连接超时？点此查看 Windows 防火墙端口放行命令</span>
        </summary>
        <div class="mt-2.5 rounded-xl border border-slate-800 bg-slate-900 text-slate-100 p-3 space-y-1.5">
          <div class="flex items-center justify-between gap-2 text-[11px] text-slate-400">
            <span>在 Windows「终端（管理员）/ PowerShell（管理员）」执行一次即可放行端口 {{ activePort }}：</span>
            <button
              type="button"
              class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 cursor-pointer shrink-0"
              @click="handleCopy(netInfo.firewall_cmd_ps, 'win-fw', '已复制 Windows 防火墙放行命令')"
            >
              <Check v-if="copied === 'win-fw'" class="w-3 h-3 text-emerald-400" />
              <Copy v-else class="w-3 h-3" />
              <span>{{ copied === 'win-fw' ? '已复制' : '复制命令' }}</span>
            </button>
          </div>
          <pre class="font-mono text-[11px] overflow-x-auto text-emerald-300"><code>{{ netInfo.firewall_cmd_ps }}</code></pre>
        </div>
      </details>
    </div>

    <!-- 浏览器扩展同步端口更新提醒弹窗 -->
    <Modal
      :model-value="extPortModalOpen"
      title="请同步更新浏览器扩展端口"
      max-width="md"
      @update:model-value="(val) => { if (!val) confirmExtPortModal() }"
    >
      <div class="space-y-4 text-xs sm:text-sm">
        <div class="rounded-xl border border-amber-200 bg-amber-50/90 p-3.5 flex items-start gap-3">
          <AlertTriangle class="w-5 h-5 text-amber-600 shrink-0 mt-0.5" />
          <div class="space-y-1.5 text-amber-900 leading-relaxed">
            <p class="font-semibold">
              检测到已连接浏览器保活扩展，本地网关端口已改为
              <span class="font-mono px-1.5 py-0.5 rounded bg-amber-200/70">{{ extPortNotice.newPort }}</span>
              <span
                v-if="extPortNotice.oldPort !== extPortNotice.newPort"
                class="text-[11px] font-normal text-amber-800/80"
              >
                （原端口 {{ extPortNotice.oldPort }}）
              </span>
            </p>
            <p class="text-xs text-amber-800">
              请在浏览器扩展弹窗中将<strong>「网关地址」</strong>同步更新为新端口，否则扩展将无法自动推送 Cookie。
            </p>
          </div>
        </div>

        <div class="rounded-xl border border-slate-200 bg-slate-50/80 p-3.5 space-y-2">
          <div class="flex items-center justify-between gap-2">
            <span class="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-800">
              <Puzzle class="w-3.5 h-3.5 text-brand-600" />
              <span>新的本地扩展连接地址</span>
            </span>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:border-brand-400 cursor-pointer"
              @click="handleCopy(`http://127.0.0.1:${extPortNotice.newPort}`, 'ext-new-port-url', '已复制新扩展网关地址')"
            >
              <Check v-if="copied === 'ext-new-port-url'" class="w-3 h-3 text-emerald-600" />
              <Copy v-else class="w-3 h-3" />
              <span>{{ copied === 'ext-new-port-url' ? '已复制' : '复制地址' }}</span>
            </button>
          </div>
          <div class="font-mono text-xs rounded-lg border border-slate-200 bg-white px-3 py-2 text-slate-900 select-all">
            http://127.0.0.1:{{ extPortNotice.newPort }}
          </div>
          <p class="text-[11px] text-slate-500 leading-relaxed">
            操作方法：点击浏览器右上角 <strong>「AI Studio PG · Cookie 同步」</strong> 扩展图标 → 将 <strong>网关地址</strong> 改为上方新地址 → 点击 <strong>「保存设置并测试连接」</strong>。
          </p>
        </div>

        <div v-if="extPortNotice.restarting" class="flex items-center gap-2 text-[11px] text-slate-600">
          <Loader2 v-if="pollingNewPort" class="w-3.5 h-3.5 animate-spin text-brand-600 shrink-0" />
          <CheckCircle2 v-else-if="extPortNotice.newPortOnline" class="w-3.5 h-3.5 text-emerald-600 shrink-0" />
          <span>
            {{
              pollingNewPort
                ? `正在检测新端口 ${extPortNotice.newPort} 启动状态...`
                : `新端口 ${extPortNotice.newPort} 已就绪，点击「确定」立即跳转。`
            }}
          </span>
        </div>
      </div>

      <template #footer>
        <Button variant="primary" size="sm" @click="confirmExtPortModal">
          <span>确定</span>
        </Button>
      </template>
    </Modal>
  </div>
</template>
