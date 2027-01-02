<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { poolApi } from '@/api/pool.ts'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { EnhancementsConfig, LiveModel } from '@/types/pool.ts'
import type { SystemConfig } from '@/types/system.ts'
import AdminAccessControlCard from '@/components/settings/AdminAccessControlCard.vue'
import ApiKeyManagerCard from '@/components/settings/ApiKeyManagerCard.vue'
import AutostartCard from '@/components/settings/AutostartCard.vue'
import LogConfigCard from '@/components/settings/LogConfigCard.vue'
import NetworkAccessCard from '@/components/settings/NetworkAccessCard.vue'
import StorageCleanupCard from '@/components/settings/StorageCleanupCard.vue'
import VisualConfigEditor from '@/components/config/VisualConfigEditor.vue'
import QuickApiExamples from '@/components/dashboard/QuickApiExamples.vue'
import Button from '@/components/ui/Button.vue'
import {
  AlertCircle,
  CheckCircle2,
  Cpu,
  Globe,
  Key,
  Layers,
  Lock,
  RefreshCw,
  Save,
  Server,
  Sliders,
  Wand2,
} from 'lucide-vue-next'

const toast = useToastStore()
const activeTab = ref<'access' | 'enhancements' | 'advanced'>('access')

const config = ref<SystemConfig | null>(null)
const enh = ref<EnhancementsConfig | null>(null)
const savingEnh = ref(false)
const proxySaving = ref(false)
const proxyUrl = computed(() => config.value?.proxy?.url ?? config.value?.proxy_url ?? null)
const proxySourceLabel = computed(
  () => config.value?.proxy?.source_label ?? config.value?.proxy_source_label ?? '直连 / TUN（系统网络）',
)
const proxyRuntimeDirect = computed(() => Boolean(config.value?.proxy?.runtime_direct))
const liveModels = ref<LiveModel[]>([])
const liveWarnings = ref<string[]>([])
const liveSource = ref<string>('')
const liveLoading = ref(false)
const liveChatOnly = ref(false)
const cacheReplayStats = ref<{ active: number; ready: number } | null>(null)

async function loadConfig() {
  try {
    config.value = await systemApi.getConfig()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '获取系统配置失败')
  }
}

async function loadEnhancements() {
  try {
    const res = await poolApi.enhancements()
    const data = res.enhancements
    if (!data.auto_retry) {
      data.auto_retry = { enabled: false, max_retries: 0 }
    }
    if (!data.cache_replay) {
      data.cache_replay = { enabled: false, ttl_seconds: 600, max_entries: 20 }
    }
    if (!data.hide_native_thinking) {
      data.hide_native_thinking = { enabled: false }
    }
    enh.value = data
    cacheReplayStats.value = res.cache_replay_stats ?? null
  } catch {
    // ignore
  }
}

function onAutoRetryToggle() {
  if (!enh.value?.auto_retry) return
  if (enh.value.auto_retry.enabled && (!enh.value.auto_retry.max_retries || enh.value.auto_retry.max_retries < 1)) {
    enh.value.auto_retry.max_retries = 2
  }
}

async function saveEnhancements() {
  if (!enh.value) return
  savingEnh.value = true
  try {
    const autoRetry = enh.value.auto_retry ?? { enabled: false, max_retries: 0 }
    const clampedRetries = Math.max(0, Math.min(10, Math.trunc(Number(autoRetry.max_retries) || 0)))
    const cacheReplay = enh.value.cache_replay ?? { enabled: false, ttl_seconds: 600, max_entries: 20 }
    const clampedTtl = Math.max(30, Math.min(3600, Math.trunc(Number(cacheReplay.ttl_seconds) || 600)))
    const clampedMaxEntries = Math.max(1, Math.min(100, Math.trunc(Number(cacheReplay.max_entries) || 20)))
    const hideNativeThinking = enh.value.hide_native_thinking ?? { enabled: false }
    const res = await poolApi.updateEnhancements({
      anti_truncation: { ...enh.value.anti_truncation },
      fake_stream: { ...enh.value.fake_stream },
      auto_retry: {
        enabled: Boolean(autoRetry.enabled),
        max_retries: autoRetry.enabled ? clampedRetries : 0,
      },
      cache_replay: {
        enabled: Boolean(cacheReplay.enabled),
        ttl_seconds: clampedTtl,
        max_entries: clampedMaxEntries,
      },
      hide_native_thinking: {
        enabled: Boolean(hideNativeThinking.enabled),
      },
    })
    const saved = res.enhancements
    const backendMissingHideThinking = saved.hide_native_thinking === undefined
    if (!saved.auto_retry) {
      saved.auto_retry = { enabled: false, max_retries: 0 }
    }
    if (!saved.cache_replay) {
      saved.cache_replay = { enabled: false, ttl_seconds: 600, max_entries: 20 }
    }
    if (!saved.hide_native_thinking) {
      saved.hide_native_thinking = { enabled: false }
    }
    enh.value = saved
    cacheReplayStats.value = res.cache_replay_stats ?? cacheReplayStats.value
    if (backendMissingHideThinking && hideNativeThinking.enabled) {
      toast.error('当前运行中的后端进程尚未重启，未能保存「隐藏原生思维链」开关；请先重启网关服务后再保存')
    } else {
      toast.success('网关增强配置已保存并热重载')
    }
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存失败')
  } finally {
    savingEnh.value = false
  }
}

async function toggleDirectProxy() {
  if (!config.value) return
  proxySaving.value = true
  try {
    const nextMode = proxyRuntimeDirect.value ? 'auto' : 'direct'
    await systemApi.setProxyMode(nextMode)
    await loadConfig()
    toast.success(nextMode === 'direct' ? '已切换为强制直连（本次运行）' : '已恢复自动代理检测')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '切换代理模式失败')
  } finally {
    proxySaving.value = false
  }
}

async function loadLiveModels(probe = false, refresh = false, silent = false) {
  liveLoading.value = true
  try {
    const res = await poolApi.liveModels(probe, refresh)
    liveModels.value = res.models
    liveWarnings.value = res.warnings || []
    liveSource.value = res.source || ''
    if (!silent) {
      if (res.source === 'fallback') {
        toast.info(`上游实时拉取失败，请检查 Cookie 登录态或代理连接（当前展示 ${res.count} 个本地默认项）`)
      } else {
        toast.success(`已${refresh ? '刷新' : '加载'} ${res.count} 个模型（${Math.round(res.elapsed_ms)}ms）`)
      }
    }
  } catch (err) {
    if (!silent) {
      toast.error(err instanceof Error ? err.message : '拉取失败')
    }
  } finally {
    liveLoading.value = false
  }
}

onMounted(() => {
  void loadConfig()
  void loadEnhancements()
  // 首次进入只读本地 600s 缓存，不主动打上游 ListModels，避免切换页面频繁请求触发风控
  void loadLiveModels(false, false, true)
})
</script>

<template>
  <div class="space-y-5">
    <!-- 分类页签 -->
    <div class="rounded-2xl border border-slate-200/80 bg-white p-4 shadow-2xs flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="activeTab === 'access' ? 'bg-brand-600 text-white shadow-2xs' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
          @click="activeTab = 'access'"
        >
          <Key class="w-3.5 h-3.5" />
          <span>API 密钥与客户端接入</span>
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="activeTab === 'enhancements' ? 'bg-brand-600 text-white shadow-2xs' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
          @click="activeTab = 'enhancements'"
        >
          <Wand2 class="w-3.5 h-3.5" />
          <span>网关增强与模型探测</span>
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="activeTab === 'advanced' ? 'bg-brand-600 text-white shadow-2xs' : 'bg-slate-100 text-slate-600 hover:bg-slate-200/70'"
          @click="activeTab = 'advanced'; loadConfig()"
        >
          <Sliders class="w-3.5 h-3.5" />
          <span>运行状态、自启与存储</span>
        </button>
      </div>
    </div>

    <!-- 分页 1：API 密钥与客户端接入 -->
    <div v-show="activeTab === 'access'" class="space-y-5">
      <AdminAccessControlCard />
      <ApiKeyManagerCard />
      <NetworkAccessCard />
      <QuickApiExamples />
    </div>

    <!-- 分页 2：网关增强与模型探测 -->
    <div v-show="activeTab === 'enhancements'" class="space-y-5">
      <div v-if="enh" class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <Wand2 class="w-4 h-4 text-brand-600" />
            <h3 class="text-sm font-semibold text-slate-900">输出增强与容错策略（抗截断 / 假流式 / 自动重试 / 断连缓存回放 / 隐藏原生思维链）</h3>
          </div>
          <Button variant="primary" size="sm" :loading="savingEnh" @click="saveEnhancements">
            <Save class="w-3.5 h-3.5" /><span>保存增强配置</span>
          </Button>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-2">
            <label class="flex items-center justify-between font-semibold text-slate-800 cursor-pointer">
              <span>抗截断模式（-抗截断）</span>
              <input v-model="enh.anti_truncation.enabled" type="checkbox" class="h-4 w-4 accent-brand-600">
            </label>
            <p class="text-[11px] text-slate-500">
              给模型一个唯一的正文出口（output_text.content），整轮内容塞进函数参数后由网关解包；单次请求、不续写。
            </p>
            <label class="flex items-center gap-2 text-slate-600 cursor-pointer">
              <input v-model="enh.anti_truncation.ignore_client_max_tokens" type="checkbox" class="h-3.5 w-3.5 accent-brand-600">
              <span>忽略客户端较小的 max_tokens 限制</span>
            </label>
          </div>

          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-2">
            <label class="flex items-center justify-between font-semibold text-slate-800 cursor-pointer">
              <span>假流式模式（-假流式）</span>
              <input v-model="enh.fake_stream.enabled" type="checkbox" class="h-4 w-4 accent-brand-600">
            </label>
            <p class="text-[11px] text-slate-500">
              上游走非流式完整取回后由本机切片按 SSE 推送，在网络抖动时更稳定。
            </p>
            <div class="flex items-center gap-3 text-slate-600">
              <label class="flex items-center gap-1">
                <span>每次</span>
                <input v-model.number="enh.fake_stream.chunk_chars" type="number" min="1" max="200" class="w-14 rounded border border-slate-200 bg-white px-1.5 py-0.5 text-right font-mono">
                <span>字</span>
              </label>
              <label class="flex items-center gap-1">
                <span>间隔</span>
                <input v-model.number="enh.fake_stream.chunk_delay_ms" type="number" min="0" max="500" class="w-14 rounded border border-slate-200 bg-white px-1.5 py-0.5 text-right font-mono">
                <span>ms</span>
              </label>
            </div>
          </div>

          <div v-if="enh.auto_retry" class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-2">
            <label class="flex items-center justify-between font-semibold text-slate-800 cursor-pointer">
              <span>失败自动重试（默认关闭）</span>
              <input v-model="enh.auto_retry.enabled" type="checkbox" class="h-4 w-4 accent-brand-600" @change="onAutoRetryToggle">
            </label>
            <p class="text-[11px] text-slate-500">
              关闭时遇到网络波动、上游 5xx 或空响应直接返回错误，不重复尝试；开启后可自定义最大自动重试次数（多号池 429 切换不受影响）。
            </p>
            <label class="flex items-center gap-2 text-slate-600">
              <span>最大自动重试次数</span>
              <input
                v-model.number="enh.auto_retry.max_retries"
                type="number"
                min="0"
                max="10"
                :disabled="!enh.auto_retry.enabled"
                class="w-16 rounded border border-slate-200 bg-white px-1.5 py-0.5 text-right font-mono disabled:opacity-50 disabled:bg-slate-100"
              >
              <span>次（0~10）</span>
            </label>
          </div>

          <div v-if="enh.cache_replay" class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-2">
            <label class="flex items-center justify-between font-semibold text-slate-800 cursor-pointer">
              <span class="inline-flex items-center gap-1.5">
                <span>断连缓存回放（默认关闭）</span>
                <span
                  v-if="cacheReplayStats && (cacheReplayStats.active > 0 || cacheReplayStats.ready > 0)"
                  class="rounded-full bg-brand-100 px-1.5 py-0.5 text-[10px] font-medium text-brand-700 whitespace-nowrap"
                >
                  续收 {{ cacheReplayStats.active }} / 待回放 {{ cacheReplayStats.ready }}
                </span>
              </span>
              <input v-model="enh.cache_replay.enabled" type="checkbox" class="h-4 w-4 accent-brand-600">
            </label>
            <p class="text-[11px] text-slate-500">
              酒馆等客户端切后台、锁屏或断网后，反代后台继续收完回复并暂存；重连再次发送相同请求直接回放、不重复扣额度。每条缓存成功回放一次后立即清除，不影响正常点重新生成（Swipe）。
            </p>
            <div class="flex flex-wrap items-center gap-3 text-slate-600">
              <label class="flex items-center gap-1">
                <span>保留</span>
                <input
                  v-model.number="enh.cache_replay.ttl_seconds"
                  type="number"
                  min="30"
                  max="3600"
                  :disabled="!enh.cache_replay.enabled"
                  class="w-16 rounded border border-slate-200 bg-white px-1.5 py-0.5 text-right font-mono disabled:opacity-50 disabled:bg-slate-100"
                >
                <span>秒</span>
              </label>
              <label class="flex items-center gap-1">
                <span>最多</span>
                <input
                  v-model.number="enh.cache_replay.max_entries"
                  type="number"
                  min="1"
                  max="100"
                  :disabled="!enh.cache_replay.enabled"
                  class="w-14 rounded border border-slate-200 bg-white px-1.5 py-0.5 text-right font-mono disabled:opacity-50 disabled:bg-slate-100"
                >
                <span>条</span>
              </label>
            </div>
          </div>

          <div v-if="enh.hide_native_thinking" class="md:col-span-2 rounded-xl border border-slate-200 bg-slate-50/60 p-3.5 space-y-1.5">
            <label class="flex items-center justify-between font-semibold text-slate-800 cursor-pointer">
              <span>隐藏原生思维链（关闭 mode=1，默认关闭）</span>
              <input v-model="enh.hide_native_thinking.enabled" type="checkbox" class="h-4 w-4 accent-brand-600">
            </label>
            <p class="text-[11px] text-slate-500 leading-relaxed">
              开启后，发往 Google 上游的思考配置会关掉 <code class="font-mono text-slate-700">mode=1</code>（原生思考摘要展示开关），仅保留你指定的思考档位（<code class="font-mono text-slate-700">low/medium/high/xhigh</code>）或思考预算：<b>不影响模型内部深度思考与智力</b>，只是让 Google 不再返回原生英文思维链，避免抢占酒馆等客户端的 RP 预设思维链。关闭时保持原样（选思考后缀或传思考参数时正常吐原生思维链）；保存后即时生效，无需重启。
            </p>
          </div>
        </div>
      </div>

      <div class="rounded-2xl border border-slate-200/80 bg-white p-5 shadow-2xs space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <Layers class="w-4 h-4 text-brand-600" />
            <h3 class="text-sm font-semibold text-slate-900">实时上游模型探测</h3>
            <span
              v-if="liveSource === 'fallback'"
              class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-medium text-amber-800"
            >
              兜底列表
            </span>
            <span
              v-else-if="liveSource === 'upstream'"
              class="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[10px] font-medium text-emerald-700"
            >
              上游实时
            </span>
          </div>
          <div class="flex items-center gap-2">
            <label class="inline-flex items-center gap-1.5 text-xs text-slate-600 cursor-pointer">
              <input v-model="liveChatOnly" type="checkbox" class="h-3.5 w-3.5 accent-brand-600">
              <span>只看对话模型</span>
            </label>
            <Button variant="outline" size="sm" :loading="liveLoading" @click="loadLiveModels(false, true)">
              <RefreshCw class="w-3.5 h-3.5" /><span>刷新列表</span>
            </Button>
            <Button variant="primary" size="sm" :loading="liveLoading" @click="loadLiveModels(true, true)">
              <span>逐个探活</span>
            </Button>
          </div>
        </div>

        <div
          v-if="liveModels.length > 0 && liveModels.every((m) => m.thinking_levels === undefined)"
          class="rounded-xl border border-amber-300 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900"
        >
          检测到后台 Python 服务尚未重启，当前接口尚未返回 <code>thinking_levels</code>，请重启服务后刷新页面即可看到各模型真实思考档位。
        </div>

        <div
          v-if="liveWarnings.length"
          class="rounded-xl border border-amber-200 bg-amber-50/80 px-3.5 py-2.5 text-xs text-amber-900 space-y-1"
        >
          <div v-for="(w, idx) in liveWarnings" :key="idx">{{ w }}</div>
        </div>

        <div class="overflow-x-auto rounded-xl border border-slate-200">
          <table class="w-full text-left text-xs">
            <thead class="bg-slate-50 text-slate-500 border-b border-slate-100">
              <tr>
                <th class="px-3 py-2 font-medium whitespace-nowrap">模型 ID</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">名称</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">思考档位</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">上下文</th>
                <th class="px-3 py-2 font-medium whitespace-nowrap">探活</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100 font-mono text-[11px]">
              <tr
                v-for="m in (liveChatOnly ? liveModels.filter(x => x.chat) : liveModels)"
                :key="m.id"
                class="hover:bg-slate-50/70"
              >
                <td class="px-3 py-2 font-semibold text-slate-800">{{ m.id }}</td>
                <td class="px-3 py-2 font-sans text-slate-600">{{ m.displayName }}</td>
                <td class="px-3 py-2">
                  <div v-if="m.thinking_levels && m.thinking_levels.length" class="flex flex-wrap gap-1">
                    <span
                      v-for="lvl in m.thinking_levels"
                      :key="lvl"
                      class="rounded px-1.5 py-0.5 text-[10px]"
                      :class="m.default_thinking_level === lvl
                        ? 'bg-brand-100 text-brand-700 font-semibold'
                        : 'bg-slate-100 text-slate-600'"
                      :title="m.default_thinking_level === lvl ? '上游默认思考档位' : undefined"
                    >
                      {{ lvl }}
                    </span>
                  </div>
                  <span v-else class="text-slate-400">-</span>
                </td>
                <td class="px-3 py-2 text-slate-500">{{ m.input_limit?.toLocaleString() || '-' }} / {{ m.output_limit?.toLocaleString() || '-' }}</td>
                <td class="px-3 py-2">
                  <span v-if="m.probe === 'ok'" class="text-emerald-600 font-semibold">可用</span>
                  <span v-else-if="m.probe" class="text-rose-600">{{ m.probe }}</span>
                  <span v-else class="text-slate-400">-</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- 分页 3：运行状态与规则配置 -->
    <div v-show="activeTab === 'advanced'" class="space-y-5">
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div class="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-2xs">
          <div class="flex items-center gap-2 text-xs font-semibold text-slate-500 mb-1.5">
            <Server class="w-4 h-4 text-blue-600" />
            <span>服务端口与签名器</span>
          </div>
          <div class="text-base font-bold text-slate-900 font-mono">:{{ config?.port || 8080 }}</div>
          <div class="text-[11px] mt-1" :class="config?.signer_ready ? 'text-emerald-600' : 'text-amber-600'">
            WAA 本地 IPC: {{ config?.signer_ready ? '已就绪' : '未编译' }}
          </div>
        </div>

        <div class="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-2xs">
          <div class="flex items-center gap-2 text-xs font-semibold text-slate-500 mb-1.5">
            <Cpu class="w-4 h-4 text-emerald-600" />
            <span>日志输出级别</span>
          </div>
          <div class="text-base font-bold text-slate-900 font-mono">{{ config?.log_level || 'INFO' }}</div>
          <div class="text-[11px] text-slate-400 mt-1">
            报文转储: {{ config?.dump_to_file ? '已启用' : '未启用' }}
          </div>
        </div>

        <div class="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-2xs">
          <div class="flex items-center gap-2 text-xs font-semibold text-slate-500 mb-1.5">
            <Globe class="w-4 h-4 text-amber-600" />
            <span>网络代理状态</span>
          </div>
          <div class="text-sm font-bold text-slate-900 font-mono break-all">
            {{ proxyUrl || '直连 / TUN' }}
          </div>
          <div class="text-[11px] text-slate-500 mt-1">来源：{{ proxySourceLabel }}</div>
          <div class="mt-2 flex flex-wrap items-center gap-2">
            <span
              v-if="proxyRuntimeDirect"
              class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700"
            >
              强制直连中
            </span>
            <span
              v-else-if="config?.proxy?.env_direct"
              class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] font-semibold text-slate-600"
            >
              环境变量直连
            </span>
            <Button
              variant="outline"
              size="sm"
              :loading="proxySaving"
              title="仅本次运行生效；重启后恢复环境变量/系统代理自动检测"
              @click="toggleDirectProxy"
            >
              {{ proxyRuntimeDirect ? '恢复自动检测' : '强制直连' }}
            </Button>
          </div>
          <div class="text-[11px] text-slate-400 mt-1">支持 HTTP / SOCKS5；开关仅本次运行生效</div>
        </div>

        <div class="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-2xs">
          <div class="flex items-center gap-2 text-xs font-semibold text-slate-500 mb-1.5">
            <Lock class="w-4 h-4 text-rose-600" />
            <span>控制台鉴权</span>
          </div>
          <div class="text-base font-bold">
            <span v-if="config?.auth_enabled" class="text-emerald-600 flex items-center gap-1">
              <CheckCircle2 class="w-4 h-4" /> 已启用
            </span>
            <span v-else class="text-amber-600 flex items-center gap-1">
              <AlertCircle class="w-4 h-4" /> 本地免密模式
            </span>
          </div>
          <div class="text-[11px] text-slate-400 mt-1">
            {{ config?.auth_enabled ? '受后台登录密码保护（可在「API 密钥与客户端接入」页管理）' : '本地免密，公网部署建议在接入页设置密码' }}
          </div>
        </div>
      </div>

      <AutostartCard />
      <LogConfigCard v-if="config" :initial-config="config" @saved="loadConfig" />
      <StorageCleanupCard />
      <VisualConfigEditor
        v-if="config"
        :initial-yaml="config.yaml_content"
        :initial-hash="config.yaml_hash"
        @saved="loadConfig"
        @reload="loadConfig"
      />
    </div>
  </div>
</template>
