<script setup lang="ts">
import { computed } from 'vue'
import type { ActivityEntry } from '@/types/pool.ts'
import Button from '@/components/ui/Button.vue'
import { Clock, Copy } from 'lucide-vue-next'

const props = defineProps<{
  item: ActivityEntry
}>()

const emit = defineEmits<{
  copy: [item: ActivityEntry]
}>()

function fmtMs(ms: number | null | undefined) {
  if (ms === null || ms === undefined || Number.isNaN(ms)) return '-'
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(2)} s`
}

const totalMs = computed(() => {
  if (props.item.status === 'active') {
    return props.item.elapsed_ms ?? props.item.duration_ms ?? null
  }
  return props.item.duration_ms ?? props.item.elapsed_ms ?? null
})

const signPoolLabel = computed(() => {
  const s = props.item.sign_pool_state
  if (s === 'hot') return '热签'
  if (s === 'cold') return '冷启动'
  if (s === 'cached') return '缓存签名'
  return '签名'
})

const latencyBreakdown = computed(() => {
  const total = totalMs.value
  if (total === null || total <= 0) return null
  const prepare = Math.max(0, props.item.prepare_ms ?? 0)
  const hasSign = props.item.sign_ms !== null && props.item.sign_ms !== undefined
  const sign = hasSign ? Math.max(0, Math.min(prepare, props.item.sign_ms ?? 0)) : 0
  const preSign = hasSign
    ? Math.max(0, props.item.pre_sign_ms ?? (prepare - sign))
    : 0
  const showSplitPrepare = hasSign && preSign >= 50
  const ttft = props.item.ttft_ms ?? null
  const waitFirst =
    props.item.upstream_wait_ms !== null && props.item.upstream_wait_ms !== undefined
      ? Math.max(0, props.item.upstream_wait_ms)
      : ttft !== null
        ? Math.max(0, ttft - prepare)
        : 0
  const generation =
    props.item.generation_ms !== null && props.item.generation_ms !== undefined
      ? Math.max(0, props.item.generation_ms)
      : ttft !== null
        ? Math.max(0, total - ttft)
        : Math.max(0, total - prepare)

  const sum = prepare + waitFirst + generation
  const base = Math.max(total, sum, 1)
  return {
    prepare,
    preSign,
    sign,
    hasSign,
    showSplitPrepare,
    waitFirst,
    generation,
    preparePct: Math.min(100, (prepare / base) * 100),
    preSignPct: Math.min(100, (preSign / base) * 100),
    signPct: Math.min(100, (sign / base) * 100),
    waitFirstPct: Math.min(100, (waitFirst / base) * 100),
    generationPct: Math.min(100, (generation / base) * 100),
    hasTtft: ttft !== null,
  }
})

const cleanModel = computed(() => (props.item.model || '-').replace(/^models\//, ''))
const cleanRequested = computed(() => (props.item.requested_model || '').replace(/^models\//, ''))
const speedTooltip = computed(() => {
  const basis = props.item.tokens_per_sec_basis
  if (basis === 'upstream_with_thinking') {
    return '综合生成速率（含思考）：下行总 Token ÷（发往上游 → 请求结束）'
  }
  if (basis === 'upstream') {
    return '综合生成速率：下行总 Token ÷（发往上游 → 请求结束）'
  }
  return '流式出字速率：下行总 Token ÷（首包到达 → 请求结束）'
})
</script>

<template>
  <div class="space-y-3 text-xs">
    <!-- 顶部标识与复制按钮 -->
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-slate-500 font-mono">
        <span>
          请求编号: <code class="text-slate-700 dark:text-slate-200">{{ item.id }}</code>
        </span>
        <span v-if="item.http_status" class="text-slate-300">·</span>
        <span v-if="item.http_status">HTTP {{ item.http_status }}</span>
        <span v-if="item.finish_reason" class="text-slate-300">·</span>
        <span v-if="item.finish_reason">结束: {{ item.finish_reason }}</span>
        <span v-if="item.attempts && item.attempts > 1" class="text-slate-300">·</span>
        <span v-if="item.attempts && item.attempts > 1" class="text-amber-600 font-semibold">
          尝试 {{ item.attempts }} 次
        </span>
      </div>
      <Button variant="outline" size="sm" @click="emit('copy', item)">
        <Copy class="w-3 h-3" /><span>复制详情</span>
      </Button>
    </div>

    <!-- 阶段耗时占比条 -->
    <div
      v-if="latencyBreakdown"
      class="rounded-xl border border-slate-200/80 bg-slate-50/70 p-2.5 space-y-1.5"
    >
      <div class="flex flex-wrap items-center justify-between gap-1 text-[11px]">
        <span class="font-semibold text-slate-700 inline-flex items-center gap-1">
          <Clock class="w-3.5 h-3.5 text-brand-600" />
          耗时分布
        </span>
        <span class="font-mono text-slate-600">
          总计 {{ fmtMs(totalMs) }}
          <span v-if="item.tokens_per_sec" :title="speedTooltip"> · {{ item.tokens_per_sec }} tok/s</span>
        </span>
      </div>
      <div class="h-2 w-full rounded-full bg-slate-200/80 overflow-hidden flex">
        <template v-if="latencyBreakdown.showSplitPrepare">
          <div
            v-if="latencyBreakdown.preSign > 0"
            class="bg-violet-400 h-full transition-all"
            :style="{ width: `${Math.max(latencyBreakdown.preSignPct, 2)}%` }"
            :title="`前序准备(路由/解析/队列): ${fmtMs(latencyBreakdown.preSign)}`"
          />
          <div
            v-if="latencyBreakdown.sign > 0"
            class="bg-amber-400 h-full transition-all"
            :style="{ width: `${Math.max(latencyBreakdown.signPct, 2)}%` }"
            :title="`${signPoolLabel}: ${fmtMs(latencyBreakdown.sign)}`"
          />
        </template>
        <div
          v-else-if="latencyBreakdown.prepare > 0"
          class="bg-amber-400 h-full transition-all"
          :style="{ width: `${Math.max(latencyBreakdown.preparePct, 2)}%` }"
          :title="
            latencyBreakdown.hasSign
              ? `准备/签名: ${fmtMs(latencyBreakdown.prepare)}（${signPoolLabel} ${fmtMs(latencyBreakdown.sign)}）`
              : `准备/签名: ${fmtMs(latencyBreakdown.prepare)}`
          "
        />
        <div
          v-if="latencyBreakdown.waitFirst > 0"
          class="bg-sky-500 h-full transition-all"
          :style="{ width: `${Math.max(latencyBreakdown.waitFirstPct, 2)}%` }"
          :title="`上游等待首包: ${fmtMs(latencyBreakdown.waitFirst)}（TTFT ${fmtMs(item.ttft_ms)}）`"
        />
        <div
          v-if="latencyBreakdown.generation > 0"
          class="bg-emerald-500 h-full transition-all"
          :style="{ width: `${Math.max(latencyBreakdown.generationPct, 2)}%` }"
          :title="`首包到完成: ${fmtMs(latencyBreakdown.generation)}`"
        />
      </div>
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-slate-500 font-mono">
        <span v-if="latencyBreakdown.showSplitPrepare" class="inline-flex items-center gap-1">
          <span class="w-2 h-2 rounded-full bg-violet-400 shrink-0" />
          前序准备 {{ fmtMs(latencyBreakdown.preSign) }}
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="w-2 h-2 rounded-full bg-amber-400 shrink-0" />
          <template v-if="latencyBreakdown.showSplitPrepare">
            {{ signPoolLabel }} {{ fmtMs(latencyBreakdown.sign) }}
          </template>
          <template v-else>
            准备/签名 {{ fmtMs(item.prepare_ms) }}
            <template v-if="latencyBreakdown.hasSign">
              ({{ signPoolLabel }} {{ fmtMs(latencyBreakdown.sign) }})
            </template>
          </template>
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="w-2 h-2 rounded-full bg-sky-500 shrink-0" />
          等待首包 {{ fmtMs(latencyBreakdown.waitFirst) }}
          <template v-if="latencyBreakdown.hasTtft">
            (TTFT {{ fmtMs(item.ttft_ms) }})
          </template>
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="w-2 h-2 rounded-full bg-emerald-500 shrink-0" />
          首包到完成 {{ fmtMs(latencyBreakdown.generation) }}
        </span>
      </div>
    </div>

    <!-- 四个关键时间节点 -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2 font-mono text-[11px]">
      <div class="rounded-lg border border-slate-200/80 bg-white px-2.5 py-2">
        <div class="text-[10px] text-slate-400">收到请求</div>
        <div class="mt-0.5 text-slate-800 font-semibold break-all">
          {{ item.received_full_time || item.received_time || item.time }}
        </div>
      </div>
      <div class="rounded-lg border border-slate-200/80 bg-white px-2.5 py-2">
        <div class="text-[10px] text-slate-400">发往上游</div>
        <div class="mt-0.5 text-slate-800 font-semibold">
          {{ item.upstream_started_time || '-' }}
        </div>
        <div class="text-[10px] text-slate-400">
          准备 {{ fmtMs(item.prepare_ms) }}
          <template v-if="item.sign_ms !== null && item.sign_ms !== undefined">
            · {{ signPoolLabel }} {{ fmtMs(item.sign_ms) }}
          </template>
        </div>
      </div>
      <div class="rounded-lg border border-slate-200/80 bg-white px-2.5 py-2">
        <div class="text-[10px] text-slate-400">首次响应 (TTFT)</div>
        <div class="mt-0.5 text-sky-700 font-semibold">
          {{ item.first_token_time || (item.status === 'active' ? '等待中…' : '-') }}
        </div>
        <div class="text-[10px] text-slate-400">
          距收包 {{ fmtMs(item.ttft_ms) }}
        </div>
      </div>
      <div class="rounded-lg border border-slate-200/80 bg-white px-2.5 py-2">
        <div class="text-[10px] text-slate-400">请求结束</div>
        <div class="mt-0.5 text-slate-800 font-semibold break-all">
          {{ item.finished_full_time || item.finished_time || (item.status === 'active' ? '进行中…' : '-') }}
        </div>
        <div class="text-[10px] text-slate-400">
          总耗时 {{ fmtMs(totalMs) }}
        </div>
      </div>
    </div>

    <!-- 请求参数与用量明细 -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2 text-[11px] font-mono">
      <div class="rounded-lg border border-slate-200/70 bg-slate-50/50 px-2.5 py-1.5 min-w-0">
        <div class="text-[10px] text-slate-400">实际模型 / 原始模型</div>
        <div class="text-slate-800 break-all">{{ cleanModel }}</div>
        <div v-if="cleanRequested && cleanRequested !== cleanModel" class="text-[10px] text-slate-400 break-all">
          请求: {{ cleanRequested }}
        </div>
      </div>
      <div class="rounded-lg border border-slate-200/70 bg-slate-50/50 px-2.5 py-1.5 min-w-0">
        <div class="text-[10px] text-slate-400">接口路径 / 对话轮数</div>
        <div class="text-slate-800 break-all">
          {{ item.method ? `${item.method} ` : '' }}{{ item.path || '-' }}
        </div>
        <div class="text-[10px] text-slate-400">
          协议 {{ item.protocol }} · {{ item.mode }}
          <template v-if="item.message_count !== null && item.message_count !== undefined">
            · {{ item.message_count }} 条消息
          </template>
        </div>
      </div>
      <div class="rounded-lg border border-slate-200/70 bg-slate-50/50 px-2.5 py-1.5 min-w-0">
        <div class="text-[10px] text-slate-400">来源 / API Key</div>
        <div class="text-slate-800 break-all">
          {{ item.client_ip || '-' }}
        </div>
        <div class="text-[10px] text-slate-400 break-all">
          Key: {{ item.api_key_label || '-' }}
        </div>
      </div>
      <div class="rounded-lg border border-slate-200/70 bg-slate-50/50 px-2.5 py-1.5 min-w-0">
        <div class="text-[10px] text-slate-400">执行账号</div>
        <div class="text-slate-800 break-all">
          {{ item.account_email || item.account_id || '-' }}
        </div>
        <div v-if="item.auth_user !== null && item.auth_user !== undefined" class="text-[10px] text-slate-400">
          auth_user: u/{{ item.auth_user }}
        </div>
      </div>
      <div class="rounded-lg border border-slate-200/70 bg-slate-50/50 px-2.5 py-1.5 min-w-0 sm:col-span-2">
        <div class="text-[10px] text-slate-400">Token 用量与速度</div>
        <div class="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-slate-800">
          <span>上行: {{ item.prompt_tokens ? item.prompt_tokens.toLocaleString() : '-' }}</span>
          <span>下行: {{ item.completion_tokens ? item.completion_tokens.toLocaleString() : '-' }}</span>
          <span v-if="item.reasoning_tokens">思考: {{ item.reasoning_tokens.toLocaleString() }}</span>
          <span
            v-if="item.cache_replay_hit"
            class="inline-flex items-center rounded border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700"
          >
            断连缓存回放命中（0 次上游请求）
          </span>
          <span
            v-if="item.cached_tokens && item.cached_tokens > 0"
            class="text-teal-700 dark:text-teal-300 font-semibold"
          >
            缓存命中: {{ item.cached_tokens.toLocaleString() }}
            <template v-if="item.cache_hit_percent">({{ item.cache_hit_percent }}%)</template>
          </span>
          <span v-else-if="item.prompt_tokens" class="text-slate-400">
            缓存: 未命中
          </span>
          <span>总计: {{ item.total_tokens ? item.total_tokens.toLocaleString() : '-' }}</span>
          <span v-if="item.tokens_per_sec" class="text-emerald-700 font-semibold" :title="speedTooltip">
            {{ item.tokens_per_sec }} tok/s<span v-if="item.tokens_per_sec_basis === 'upstream_with_thinking'" class="ml-1 text-[10px] font-normal text-slate-400">(含思考均速)</span>
          </span>
        </div>
      </div>
    </div>

    <!-- 错误内容（若失败或中断） -->
    <div
      v-if="item.error"
      class="rounded-lg border border-rose-200 bg-rose-50/70 px-3 py-2 text-[11px] font-mono text-rose-700 whitespace-pre-wrap break-all"
    >
      {{ item.error }}
    </div>

    <!-- 阶段时间轴 -->
    <div v-if="item.events && item.events.length" class="space-y-1.5">
      <div class="text-[11px] font-semibold text-slate-600">请求时间轴</div>
      <div class="rounded-xl border border-slate-200/80 bg-white divide-y divide-slate-100">
        <div
          v-for="(ev, idx) in item.events"
          :key="`${item.id}-ev-${idx}`"
          class="px-2.5 py-1.5 flex flex-col sm:flex-row sm:items-center gap-1 sm:gap-2.5 text-[11px] font-mono"
        >
          <div class="flex items-center gap-2 shrink-0">
            <span class="text-slate-400">{{ ev.time }}</span>
            <span class="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600 tabular-nums">
              +{{ fmtMs(ev.offset_ms) }}
            </span>
            <span class="font-sans font-semibold text-slate-700">{{ ev.stage }}</span>
          </div>
          <span v-if="ev.detail" class="text-slate-500 break-all sm:flex-1">{{ ev.detail }}</span>
        </div>
      </div>
    </div>
  </div>
</template>
