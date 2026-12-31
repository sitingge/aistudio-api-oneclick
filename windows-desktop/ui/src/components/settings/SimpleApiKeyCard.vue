<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { useToastStore } from '@/stores/toast.ts'
import Button from '@/components/ui/Button.vue'
import type { ApiKeyItem } from '@/types/system.ts'
import {
  Check,
  Copy,
  Eye,
  EyeOff,
  Info,
  KeyRound,
  Lock,
  Save,
  ShieldCheck,
  Sparkles,
  Unlock,
} from 'lucide-vue-next'

const toast = useToastStore()
const { copied, copy } = useClipboard()

const existingKeys = ref<ApiKeyItem[]>([])
const mode = ref<'off' | 'on'>('off')
const passwordInput = ref('')
const showPassword = ref(false)
const loading = ref(false)
const saving = ref(false)

const activeKeys = computed(() => existingKeys.value.filter((k) => k.enabled !== false))
const isBackendProtected = computed(() => activeKeys.value.length > 0)

async function loadKeys(syncUiState = true) {
  loading.value = true
  try {
    const allItems = await systemApi.listApiKeys()
    existingKeys.value = allItems
    const activeItems = allItems.filter((k) => k.enabled !== false)
    if (syncUiState) {
      const primary = activeItems[0]
      if (primary) {
        mode.value = 'on'
        passwordInput.value = primary.key
      } else {
        mode.value = 'off'
        passwordInput.value = ''
      }
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '读取客户端调用密码状态失败'
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

async function handleSwitchOff() {
  if (saving.value || loading.value) return
  if (existingKeys.value.length === 0) {
    mode.value = 'off'
    return
  }
  saving.value = true
  try {
    await systemApi.batchDeleteApiKeys(existingKeys.value.map((k) => k.key))
    existingKeys.value = await systemApi.listApiKeys()
    mode.value = 'off'
    passwordInput.value = ''
    toast.success('已切换为本机与局域网免密直连')
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '切换免密直连失败'
    toast.error(msg)
  } finally {
    saving.value = false
  }
}

function handleSwitchOn() {
  if (saving.value || loading.value) return
  mode.value = 'on'
  if (!passwordInput.value && activeKeys.value[0]) {
    passwordInput.value = activeKeys.value[0].key
  }
}

function handleGenerateRandom() {
  const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  let suffix = ''
  for (let i = 0; i < bytes.length; i++) {
    suffix += chars[(bytes[i] ?? 0) % chars.length]
  }
  passwordInput.value = `sk-local-${suffix}`
  showPassword.value = true
}

function handleCopyPassword() {
  const trimmed = passwordInput.value.trim()
  if (!trimmed) {
    toast.error('请先输入或随机生成一把调用密码')
    return
  }
  void copy(trimmed, 'simple-api-password', '已复制客户端调用密码')
}

async function handleSavePassword() {
  const trimmed = passwordInput.value.trim()
  if (!trimmed) {
    toast.error('请先输入或随机生成一把调用密码')
    return
  }

  saving.value = true
  try {
    const otherKeys = existingKeys.value
      .filter((k) => k.key !== trimmed)
      .map((k) => k.key)
    const sameItem = existingKeys.value.find((k) => k.key === trimmed)

    if (sameItem && sameItem.enabled === false) {
      await systemApi.batchDeleteApiKeys([...otherKeys, sameItem.key])
      await systemApi.createApiKey({
        name: '本地客户端密码',
        key: trimmed,
        enabled: true,
        never_expire: true,
      })
    } else {
      if (otherKeys.length > 0) {
        await systemApi.batchDeleteApiKeys(otherKeys)
      }
      if (!sameItem) {
        await systemApi.createApiKey({
          name: '本地客户端密码',
          key: trimmed,
          enabled: true,
          never_expire: true,
        })
      }
    }

    passwordInput.value = trimmed
    await loadKeys(true)
    toast.success('客户端调用密码已保存生效')
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '保存客户端调用密码失败'
    toast.error(msg)
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void loadKeys(true)
})
</script>

<template>
  <div class="rounded-2xl border border-slate-200/80 bg-white p-6 shadow-xs space-y-5">
    <!-- 标题与状态徽标 -->
    <div class="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-4">
      <div class="flex items-center gap-2.5">
        <div class="p-2 rounded-xl bg-brand-50 text-brand-600 border border-brand-100">
          <KeyRound class="w-5 h-5" />
        </div>
        <div>
          <h3 class="text-sm font-semibold text-slate-900 flex flex-wrap items-center gap-2">
            <span>客户端 API 调用密码</span>
            <span
              v-if="isBackendProtected"
              class="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-700"
            >
              <ShieldCheck class="w-3 h-3" />
              <span>密码保护已开启</span>
            </span>
            <span
              v-else
              class="inline-flex items-center gap-1 rounded-full border border-sky-200 bg-sky-50 px-2.5 py-0.5 text-[11px] font-semibold text-sky-700"
            >
              <Unlock class="w-3 h-3" />
              <span>免密直连中</span>
            </span>
          </h3>
          <p class="text-[11px] text-slate-500 mt-0.5">
            极简本地开关：家庭自用推荐免密直连；在公共 Wi-Fi 开启局域网访问时可设一把固定调用密码。
          </p>
        </div>
      </div>
    </div>

    <!-- 模式切换按钮 -->
    <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
      <button
        type="button"
        :disabled="saving || loading"
        class="flex items-center justify-center gap-2 rounded-xl border px-4 py-2.5 text-xs font-semibold transition-all cursor-pointer disabled:opacity-50"
        :class="mode === 'off'
          ? 'border-brand-500 bg-brand-600 text-white shadow-2xs'
          : 'border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100'"
        @click="handleSwitchOff"
      >
        <Unlock class="w-3.5 h-3.5" />
        <span>免密直连（本机与局域网免填 Key）</span>
      </button>

      <button
        type="button"
        :disabled="saving || loading"
        class="flex items-center justify-center gap-2 rounded-xl border px-4 py-2.5 text-xs font-semibold transition-all cursor-pointer disabled:opacity-50"
        :class="mode === 'on'
          ? 'border-brand-500 bg-brand-600 text-white shadow-2xs'
          : 'border-slate-200 bg-slate-50 text-slate-700 hover:bg-slate-100'"
        @click="handleSwitchOn"
      >
        <Lock class="w-3.5 h-3.5" />
        <span>启用固定调用密码</span>
      </button>
    </div>

    <!-- 免密直连提示卡片 -->
    <div
      v-if="mode === 'off'"
      class="rounded-xl border border-sky-200/80 bg-sky-50/70 p-4 flex items-start gap-3 text-xs text-slate-800 leading-relaxed"
    >
      <Info class="w-4 h-4 text-sky-600 shrink-0 mt-0.5" />
      <div>
        当前无需 API Key：本机（127.0.0.1）与同局域网（Wi-Fi）设备可直接调用模型；若客户端软件要求必填 API Key 输入框，随便填任意字符（如
        <code class="font-mono rounded bg-white px-1.5 py-0.5 border border-sky-200 text-sky-800 font-semibold">123</code>）即可正常连接。
      </div>
    </div>

    <!-- 固定调用密码编辑面板 -->
    <div
      v-else
      class="rounded-xl border border-slate-200 bg-slate-50/70 p-4 space-y-3"
    >
      <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
        <label class="font-semibold text-slate-800">
          客户端调用密码（填入酒馆 / Cherry Studio 等客户端的 API Key 栏）
        </label>
        <span
          v-if="!isBackendProtected"
          class="text-[11px] text-amber-700 font-medium"
        >
          尚未保存，点击「保存密码」后生效
        </span>
      </div>

      <div class="flex flex-col md:flex-row items-stretch md:items-center gap-2.5">
        <div class="relative flex-1">
          <input
            v-model="passwordInput"
            :type="showPassword ? 'text' : 'password'"
            placeholder="输入自定义调用密码，或点击右侧随机生成"
            class="w-full rounded-xl border border-slate-200 bg-white pl-3.5 pr-10 py-2 font-mono text-xs text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
            @keydown.enter.prevent="handleSavePassword"
          >
          <button
            type="button"
            class="absolute right-2.5 top-1/2 -translate-y-1/2 p-1 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-100 cursor-pointer"
            :title="showPassword ? '隐藏密码' : '显示密码'"
            @click="showPassword = !showPassword"
          >
            <EyeOff v-if="showPassword" class="w-4 h-4" />
            <Eye v-else class="w-4 h-4" />
          </button>
        </div>

        <div class="flex flex-wrap items-center gap-2 shrink-0">
          <Button
            variant="outline"
            size="sm"
            :disabled="saving"
            @click="handleGenerateRandom"
          >
            <Sparkles class="w-3.5 h-3.5 text-brand-600" />
            <span>随机生成</span>
          </Button>

          <Button
            variant="outline"
            size="sm"
            :disabled="saving"
            @click="handleCopyPassword"
          >
            <Check v-if="copied === 'simple-api-password'" class="w-3.5 h-3.5 text-emerald-600" />
            <Copy v-else class="w-3.5 h-3.5" />
            <span>{{ copied === 'simple-api-password' ? '已复制' : '复制密码' }}</span>
          </Button>

          <Button
            variant="primary"
            size="sm"
            :loading="saving"
            @click="handleSavePassword"
          >
            <Save class="w-3.5 h-3.5" />
            <span>保存密码</span>
          </Button>
        </div>
      </div>
    </div>
  </div>
</template>
