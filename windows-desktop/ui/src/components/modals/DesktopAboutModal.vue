<script setup lang="ts">
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { Cpu, HardDrive, ShieldCheck, Tag } from 'lucide-vue-next'

defineProps<{
  modelValue: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
}>()
</script>

<template>
  <Modal
    :model-value="modelValue"
    max-width="lg"
    title="AI Studio PG 反代 · 纯本地端"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <!-- 版本徽标卡片 -->
      <div class="rounded-2xl border border-brand-200/80 bg-brand-50/70 p-4 flex items-center gap-3.5">
        <div class="w-11 h-11 rounded-xl bg-gradient-to-br from-brand-500 via-indigo-500 to-sky-500 text-white font-bold text-base flex items-center justify-center shadow-sm shadow-brand-500/25 shrink-0">
          AI
        </div>
        <div class="min-w-0 space-y-1">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-sm font-bold text-slate-900">AI Studio PG 反代 · 纯本地端</span>
            <span class="inline-flex items-center rounded-full border border-brand-300 bg-white px-2.5 py-0.5 font-mono text-[11px] font-bold text-brand-700">
              v1.0.0
            </span>
          </div>
          <p class="text-xs text-slate-600">
            Windows 纯本地运行桌面端（支持本机与同局域网设备调用，无远程公网模块）
          </p>
        </div>
      </div>

      <!-- 核心特性说明 -->
      <div class="space-y-2.5 text-xs leading-relaxed text-slate-700">
        <div class="rounded-xl border border-slate-200/80 bg-slate-50/60 p-3 flex items-start gap-2.5">
          <Cpu class="w-4 h-4 text-brand-600 shrink-0 mt-0.5" />
          <span>
            原生 Windows 桌面窗口托管本地反代与 WAA 签名服务，支持窗口尺寸记忆、最小化至系统托盘、自定义关闭窗口行为与开机自动启动；
          </span>
        </div>

        <div class="rounded-xl border border-slate-200/80 bg-slate-50/60 p-3 flex items-start gap-2.5">
          <ShieldCheck class="w-4 h-4 text-emerald-600 shrink-0 mt-0.5" />
          <span>
            纯本地运行设计：管理控制台严格锁定仅限本机（<code class="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[11px]">127.0.0.1</code>）免密操作，API 接口默认同时支持本机与同局域网设备调用，已彻底移除公网暴露、远程登录黑白名单及 Linux / Docker / VPS 冗余模块；
          </span>
        </div>

        <div class="rounded-xl border border-slate-200/80 bg-slate-50/60 p-3 flex items-start gap-2.5">
          <Tag class="w-4 h-4 text-sky-600 shrink-0 mt-0.5" />
          <span>
            独立纯本地端版本号（<code class="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[11px]">v1.0.0</code>），不跟随网页/服务器版在线 Git 更新提示；
          </span>
        </div>

        <div class="rounded-xl border border-slate-200/80 bg-slate-50/60 p-3 flex items-start gap-2.5">
          <HardDrive class="w-4 h-4 text-indigo-600 shrink-0 mt-0.5" />
          <span>
            纯本地数据存储：主配置位于程序目录 <code class="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[11px]">config.yaml</code>，账号凭据位于 <code class="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[11px]">data\accounts\</code>（100% 仅保存在本机）。
          </span>
        </div>
      </div>
    </div>

    <template #footer>
      <Button
        variant="primary"
        size="sm"
        @click="emit('update:modelValue', false)"
      >
        我知道了
      </Button>
    </template>
  </Modal>
</template>
