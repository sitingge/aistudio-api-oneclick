<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useAuthStore } from '@/stores/auth.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { AdminAccessMode, AdminAccessSnapshot } from '@/types'
import Button from '@/components/ui/Button.vue'
import {
  Shield,
  ShieldCheck,
  ShieldBan,
  UserCheck,
  UserX,
  Plus,
  Trash2,
  RefreshCw,
  Clock,
  Check,
  X,
  KeyRound,
  Lock,
  Unlock,
} from 'lucide-vue-next'

const toast = useToastStore()
const authStore = useAuthStore()
const snapshot = ref<AdminAccessSnapshot | null>(null)
const loading = ref(false)
const savingMode = ref(false)

const currentPwdInput = ref('')
const newPwdInput = ref('')
const confirmPwdInput = ref('')
const savingPwd = ref(false)
const clearingPwd = ref(false)

const newWhitelistIp = ref('')
const newWhitelistNote = ref('')
const addingWhitelist = ref(false)

const newBlacklistIp = ref('')
const newBlacklistNote = ref('')
const addingBlacklist = ref(false)

const modeOptions: { value: AdminAccessMode; label: string; desc: string }[] = [
  { value: 'off', label: '关闭', desc: '不限来源 IP，所有能打开后台的人按管理密码校验' },
  { value: 'whitelist', label: '仅白名单放行（推荐）', desc: '仅管理员同意的白名单 IP 可登录后台与创建 Key；陌生 IP 自动入待审批队列' },
  { value: 'blacklist', label: '仅拦截黑名单', desc: '放行普通 IP，仅拦截黑名单中的 IP / 网段' },
]

// 与后端 admin_access.MIN_PASSWORD_LENGTH 保持一致
const MIN_PASSWORD_LENGTH = 8

const pendingCount = computed(() => snapshot.value?.pending.length ?? 0)
const pwdStatus = computed(() => snapshot.value?.password_status ?? {
  auth_enabled: authStore.authEnabled,
  source: authStore.authSource,
  can_edit_in_ui: authStore.authSource !== 'env',
})

async function handleSavePassword() {
  const nextPwd = newPwdInput.value.trim()
  const confirmPwd = confirmPwdInput.value.trim()
  if (!nextPwd) {
    toast.error('请输入新的后台登录密码')
    return
  }
  if (nextPwd.length < MIN_PASSWORD_LENGTH) {
    toast.error(`后台登录密码至少需要 ${MIN_PASSWORD_LENGTH} 位`)
    return
  }
  if (nextPwd !== confirmPwd) {
    toast.error('两次输入的新密码不一致，请重新确认')
    return
  }
  if (pwdStatus.value.source === 'ui' && !currentPwdInput.value.trim()) {
    toast.error('修改密码前请先输入当前密码')
    return
  }
  savingPwd.value = true
  try {
    const res = await systemApi.updateAdminPassword({
      new_password: nextPwd,
      current_password: currentPwdInput.value.trim() || undefined,
    })
    snapshot.value = res.snapshot
    authStore.updateToken(nextPwd)
    authStore.authEnabled = true
    authStore.authSource = 'ui'
    currentPwdInput.value = ''
    newPwdInput.value = ''
    confirmPwdInput.value = ''
    toast.success('Web 后台登录密码已生效（仅保护控制台登录，不影响本机扩展正常同步）')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存后台密码失败')
  } finally {
    savingPwd.value = false
  }
}

async function handleClearPassword() {
  if (pwdStatus.value.source !== 'ui') return
  const cur = currentPwdInput.value.trim()
  if (!cur) {
    toast.error('清除密码前请先在「当前密码」输入框填写当前后台密码')
    return
  }
  if (!confirm('确定要清除 Web 后台登录密码并恢复免密进入吗？')) return
  clearingPwd.value = true
  try {
    const res = await systemApi.updateAdminPassword({
      new_password: '',
      current_password: cur,
    })
    snapshot.value = res.snapshot
    authStore.logout()
    authStore.authEnabled = false
    authStore.authSource = 'none'
    currentPwdInput.value = ''
    newPwdInput.value = ''
    confirmPwdInput.value = ''
    toast.success('已清除 Web 后台登录密码并恢复免密进入（仅本机或白名单 IP 可免密访问）')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '清除后台密码失败')
  } finally {
    clearingPwd.value = false
  }
}

/** 后端以 UTC 保存时间（YYYY-MM-DD HH:mm:ss），按浏览器所在时区显示 */
function utcToLocal(value?: string | null): string {
  const raw = (value || '').trim()
  const parsed = new Date(`${raw.replace(' ', 'T')}Z`)
  return raw && !Number.isNaN(parsed.getTime())
    ? parsed.toLocaleString('zh-CN', { hour12: false })
    : raw
}

function ipOriginBadge(ip?: string | null): { label: string; cls: string } {
  const raw = (ip || '').trim()
  if (!raw || raw === '127.0.0.1' || raw === '::1' || raw.toLowerCase() === 'localhost') {
    return {
      label: '本机',
      cls: 'bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 border-slate-200 dark:border-slate-700',
    }
  }
  const isLan =
    /^10\./.test(raw) ||
    /^192\.168\./.test(raw) ||
    /^172\.(1[6-9]|2\d|3[0-1])\./.test(raw) ||
    /^169\.254\./.test(raw) ||
    /^100\.(6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\./.test(raw) ||
    /^(fc|fd|fe80:)/i.test(raw)
  if (isLan) {
    return {
      label: '局域网',
      cls: 'bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-200/80 dark:border-sky-500/30',
    }
  }
  return {
    label: '外网/隧道',
    cls: 'bg-violet-50 dark:bg-violet-500/15 text-violet-700 dark:text-violet-300 border-violet-200/80 dark:border-violet-500/30',
  }
}

async function loadAccess() {
  loading.value = true
  try {
    snapshot.value = await systemApi.getAdminAccess()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '获取后台访问控制配置失败')
  } finally {
    loading.value = false
  }
}

async function setMode(mode: AdminAccessMode) {
  if (!snapshot.value || snapshot.value.mode === mode) return
  savingMode.value = true
  try {
    snapshot.value = await systemApi.updateAdminAccessSettings({ mode })
    const label = mode === 'whitelist' ? '仅白名单放行' : mode === 'blacklist' ? '仅拦截黑名单' : '关闭'
    toast.success(`后台访问控制已切换为：${label}`)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '切换模式失败')
  } finally {
    savingMode.value = false
  }
}

async function toggleLocalhostGuard() {
  if (!snapshot.value) return
  const nextVal = !snapshot.value.always_allow_localhost
  savingMode.value = true
  try {
    snapshot.value = await systemApi.updateAdminAccessSettings({ always_allow_localhost: nextVal })
    toast.success(nextVal ? '已开启本机 127.0.0.1 防锁死放行' : '已关闭本机自动放行（请确保白名单中有本机 IP）')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '更新防锁死开关失败')
  } finally {
    savingMode.value = false
  }
}

async function handleAddRule(listType: 'whitelist' | 'blacklist') {
  const ip = (listType === 'whitelist' ? newWhitelistIp.value : newBlacklistIp.value).trim()
  const note = (listType === 'whitelist' ? newWhitelistNote.value : newBlacklistNote.value).trim()
  if (!ip) {
    toast.error('请先填写 IP 地址或 CIDR 网段（如 192.168.1.50 或 192.168.1.0/24）')
    return
  }
  if (listType === 'whitelist') addingWhitelist.value = true
  else addingBlacklist.value = true
  try {
    snapshot.value = await systemApi.addAdminAccessRule({ list_type: listType, ip, note })
    if (listType === 'whitelist') {
      newWhitelistIp.value = ''
      newWhitelistNote.value = ''
      toast.success(`已加入白名单：${ip}`)
    } else {
      newBlacklistIp.value = ''
      newBlacklistNote.value = ''
      toast.success(`已加入黑名单：${ip}`)
    }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '添加规则失败')
  } finally {
    addingWhitelist.value = false
    addingBlacklist.value = false
  }
}

async function handleQuickAddCurrentIp() {
  const ip = snapshot.value?.current_ip?.trim()
  if (!ip) return
  addingWhitelist.value = true
  try {
    snapshot.value = await systemApi.addAdminAccessRule({
      list_type: 'whitelist',
      ip,
      note: '管理员当前设备',
    })
    toast.success(`已将当前 IP (${ip}) 加入白名单`)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '添加当前 IP 失败')
  } finally {
    addingWhitelist.value = false
  }
}

async function handleRemoveRule(listType: 'whitelist' | 'blacklist', ip: string) {
  try {
    snapshot.value = await systemApi.removeAdminAccessRule({ list_type: listType, ip })
    toast.success(`已从${listType === 'whitelist' ? '白名单' : '黑名单'}移除：${ip}`)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '移除规则失败')
  }
}

async function handleDecidePending(ip: string, action: 'approve' | 'blacklist' | 'dismiss', note?: string) {
  try {
    snapshot.value = await systemApi.decideAdminAccessPending({ ip, action, note })
    if (action === 'approve') toast.success(`已同意 ${ip} 加入白名单`)
    else if (action === 'blacklist') toast.success(`已拒绝并将 ${ip} 加入黑名单`)
    else toast.info(`已忽略 ${ip} 的访问申请`)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '审批操作失败')
  }
}

onMounted(() => {
  void loadAccess()
})
</script>

<template>
  <div class="bg-white dark:bg-slate-900 border border-gray-200/80 dark:border-slate-800 rounded-2xl p-6 shadow-xs space-y-5">
    <!-- Header -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-gray-100 dark:border-slate-800 pb-4">
      <div class="flex items-start gap-2.5">
        <Shield class="w-4 h-4 text-brand-600 dark:text-brand-400 mt-0.5 shrink-0" />
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <h3 class="font-semibold text-gray-900 dark:text-slate-100 text-sm">
              后台登录与密钥管理黑白名单
            </h3>
            <span
              v-if="pendingCount > 0"
              class="inline-flex items-center gap-1 rounded-full bg-amber-100 dark:bg-amber-500/20 text-amber-800 dark:text-amber-200 border border-amber-200 dark:border-amber-500/30 px-2 py-0.5 text-[10px] font-semibold"
            >
              <Clock class="w-2.5 h-2.5" />
              {{ pendingCount }} 个待审批
            </span>
          </div>
          <p class="text-xs text-gray-500 dark:text-slate-400 mt-0.5">
            仅限制登录后台与创建/管理 API Key，不影响已持有 Key 的用户正常调用 <code class="font-mono">/v1</code> / <code class="font-mono">/v1beta</code> 对话接口。
          </p>
        </div>
      </div>

      <div class="flex items-center gap-2 shrink-0">
        <Button
          variant="outline"
          size="sm"
          :loading="loading"
          @click="loadAccess"
        >
          <RefreshCw class="w-3.5 h-3.5" />
          <span>刷新</span>
        </Button>
      </div>
    </div>

    <template v-if="snapshot">
      <!-- Web Admin Login Password Section (Optional / Self-configurable) -->
      <div class="rounded-xl border border-indigo-200/80 dark:border-indigo-500/30 bg-indigo-50/50 dark:bg-indigo-500/5 p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <KeyRound class="w-4 h-4 text-indigo-600 dark:text-indigo-400 shrink-0" />
            <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">
              Web 后台登录密码（可选）
            </span>
            <span
              v-if="pwdStatus.source === 'env'"
              class="inline-flex items-center gap-1 rounded-full bg-emerald-100 dark:bg-emerald-500/20 text-emerald-800 dark:text-emerald-200 border border-emerald-200 dark:border-emerald-500/30 px-2 py-0.5 text-[10px] font-semibold"
            >
              <Lock class="w-2.5 h-2.5" />
              环境变量托管中
            </span>
            <span
              v-else-if="pwdStatus.source === 'ui'"
              class="inline-flex items-center gap-1 rounded-full bg-indigo-100 dark:bg-indigo-500/20 text-indigo-800 dark:text-indigo-200 border border-indigo-200 dark:border-indigo-500/30 px-2 py-0.5 text-[10px] font-semibold"
            >
              <Lock class="w-2.5 h-2.5" />
              已开启自定义密码
            </span>
            <span
              v-else
              class="inline-flex items-center gap-1 rounded-full bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 border border-slate-200 dark:border-slate-700 px-2 py-0.5 text-[10px] font-medium"
            >
              <Unlock class="w-2.5 h-2.5" />
              未设置（免密进入）
            </span>
          </div>
          <span
            v-if="pwdStatus.source === 'ui' && pwdStatus.updated_at"
            class="text-[11px] text-slate-400"
          >
            更新于 {{ utcToLocal(pwdStatus.updated_at) }}
          </span>
        </div>

        <p
          v-if="pwdStatus.source === 'env'"
          class="text-[11px] text-slate-600 dark:text-slate-300"
        >
          当前登录密码由环境变量 <code class="font-mono">AISTUDIO_WEB_PASSWORD</code> 托管，优先于网页端密码；如需改用网页端自行设置或恢复免密，请先取消该环境变量后重启服务。
        </p>

        <template v-else>
          <p class="text-[11px] text-slate-500 dark:text-slate-400">
            不设密码时只有本机能直接进入后台，其他设备一律拦截；设置后访问管理后台必须输入密码（至少 {{ MIN_PASSWORD_LENGTH }} 位，支持中英文与符号，仅以加盐哈希保存在本机 <code class="font-mono">data/admin_access.json</code>）。清除密码只能在运行服务的电脑上操作。
          </p>
          <p class="text-[11px] text-amber-700 dark:text-amber-300">
            后台登录密码仅用于保护 Web 管理控制台，本机专用浏览器扩展采用本机直连免密通信，修改密码或遭遇外部攻击时均不会影响扩展同步。
          </p>
          <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <input
              v-if="pwdStatus.source === 'ui'"
              v-model="currentPwdInput"
              type="password"
              autocomplete="off"
              placeholder="当前后台密码（修改/清除必填）"
              class="px-3 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-xs outline-none focus:border-brand-500"
            >
            <input
              v-model="newPwdInput"
              type="password"
              autocomplete="new-password"
              :placeholder="pwdStatus.source === 'ui' ? '输入新密码（至少 8 位）' : '输入后台登录密码（至少 8 位）'"
              class="px-3 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-xs outline-none focus:border-brand-500"
            >
            <input
              v-model="confirmPwdInput"
              type="password"
              autocomplete="new-password"
              placeholder="再次确认新密码"
              class="px-3 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-xs outline-none focus:border-brand-500"
              @keydown.enter.prevent="handleSavePassword"
            >
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <Button
              variant="primary"
              size="sm"
              :loading="savingPwd"
              @click="handleSavePassword"
            >
              <Lock class="w-3.5 h-3.5" />
              <span>{{ pwdStatus.source === 'ui' ? '修改后台密码' : '设置后台密码' }}</span>
            </Button>
            <Button
              v-if="pwdStatus.source === 'ui'"
              variant="outline"
              size="sm"
              :loading="clearingPwd"
              @click="handleClearPassword"
            >
              <Unlock class="w-3.5 h-3.5" />
              <span>清除密码（恢复免密）</span>
            </Button>
          </div>
        </template>
      </div>

      <!-- Current IP & Mode Bar -->
      <div class="rounded-xl border border-slate-200/80 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-800/40 p-4 space-y-3.5">
        <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-slate-500 dark:text-slate-400">你当前访问 IP：</span>
            <code class="font-mono font-semibold text-slate-900 dark:text-slate-100 px-2 py-0.5 rounded bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700">
              {{ snapshot.current_ip || '127.0.0.1' }}
            </code>
            <span
              :class="[
                'inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-medium',
                ipOriginBadge(snapshot.current_ip).cls,
              ]"
            >
              {{ ipOriginBadge(snapshot.current_ip).label }}
            </span>
          </div>

          <div class="flex flex-wrap items-center gap-3">
            <label class="inline-flex items-center gap-1.5 text-[11px] text-slate-600 dark:text-slate-300 cursor-pointer select-none">
              <input
                type="checkbox"
                :checked="snapshot.always_allow_localhost"
                :disabled="savingMode"
                class="h-3.5 w-3.5 accent-brand-600 cursor-pointer"
                @change="toggleLocalhostGuard"
              >
              <span>本机 127.0.0.1 始终放行（防锁死）</span>
            </label>
            <button
              v-if="snapshot.current_ip && snapshot.current_ip !== '127.0.0.1'"
              type="button"
              class="text-[11px] font-semibold text-brand-600 dark:text-brand-400 hover:underline cursor-pointer"
              @click="handleQuickAddCurrentIp"
            >
              + 将当前 IP 加入白名单
            </button>
          </div>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-2.5">
          <button
            v-for="opt in modeOptions"
            :key="opt.value"
            type="button"
            :disabled="savingMode"
            :class="[
              'text-left rounded-xl border p-3 transition-all cursor-pointer',
              snapshot.mode === opt.value
                ? 'border-brand-500 bg-brand-50/70 dark:bg-brand-500/15 shadow-2xs'
                : 'border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900/60 hover:border-slate-300',
            ]"
            @click="setMode(opt.value)"
          >
            <div class="flex items-center justify-between gap-2 text-xs font-semibold text-slate-900 dark:text-slate-100">
              <span>{{ opt.label }}</span>
              <span
                v-if="snapshot.mode === opt.value"
                class="rounded-full bg-brand-600 text-white px-1.5 py-0.5 text-[10px]"
              >
                当前
              </span>
            </div>
            <p class="mt-1 text-[11px] text-slate-500 dark:text-slate-400 leading-relaxed">
              {{ opt.desc }}
            </p>
          </button>
        </div>
      </div>

      <!-- Pending Approvals Queue -->
      <div
        v-if="snapshot.pending.length > 0"
        class="rounded-xl border border-amber-200 dark:border-amber-500/30 bg-amber-50/60 dark:bg-amber-500/10 p-4 space-y-3"
      >
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 text-xs font-semibold text-amber-900 dark:text-amber-200">
            <Clock class="w-4 h-4 text-amber-600 dark:text-amber-400" />
            <span>待审批访问申请（{{ snapshot.pending.length }}）</span>
          </div>
          <span class="text-[11px] text-amber-700/90 dark:text-amber-300/90">
            点击「同意」即加入白名单，点击「拉黑」即永久拦截
          </span>
        </div>

        <div class="space-y-2">
          <div
            v-for="item in snapshot.pending"
            :key="item.ip"
            class="rounded-xl border border-amber-200/80 dark:border-amber-500/20 bg-white dark:bg-slate-900 px-3.5 py-2.5 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 text-xs"
          >
            <div class="min-w-0 space-y-1">
              <div class="flex flex-wrap items-center gap-1.5">
                <code class="font-mono font-semibold text-slate-900 dark:text-slate-100">{{ item.ip }}</code>
                <span
                  :class="[
                    'inline-flex items-center rounded border px-1.5 py-0 text-[10px] font-medium leading-4',
                    ipOriginBadge(item.ip).cls,
                  ]"
                >
                  {{ ipOriginBadge(item.ip).label }}
                </span>
                <span class="text-[10px] text-slate-400 font-mono">
                  尝试 {{ item.attempts }} 次 · 最近 {{ utcToLocal(item.last_seen_at) }}
                </span>
              </div>
              <div v-if="item.note" class="text-[11px] text-slate-700 dark:text-slate-300">
                留言：{{ item.note }}
              </div>
              <div v-else class="text-[11px] text-slate-400">
                未填写留言（最近路径：{{ item.last_path || '/auth/check' }}）
              </div>
            </div>

            <div class="flex items-center gap-1.5 shrink-0">
              <Button
                variant="primary"
                size="sm"
                @click="handleDecidePending(item.ip, 'approve', item.note)"
              >
                <UserCheck class="w-3.5 h-3.5" />
                <span>同意进白名单</span>
              </Button>
              <button
                type="button"
                class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-rose-200 dark:border-rose-500/30 bg-rose-50 dark:bg-rose-500/15 text-rose-700 dark:text-rose-300 hover:bg-rose-100 text-[11px] font-semibold cursor-pointer"
                @click="handleDecidePending(item.ip, 'blacklist', item.note)"
              >
                <UserX class="w-3.5 h-3.5" />
                <span>拉黑</span>
              </button>
              <button
                type="button"
                class="p-1.5 rounded-lg text-slate-400 hover:text-slate-600 hover:bg-slate-100 dark:hover:bg-slate-800 cursor-pointer"
                title="忽略此条申请"
                @click="handleDecidePending(item.ip, 'dismiss')"
              >
                <X class="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Whitelist & Blacklist Dual Panels -->
      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4 text-xs">
        <!-- Whitelist -->
        <div class="rounded-xl border border-emerald-200/80 dark:border-emerald-500/25 bg-emerald-50/30 dark:bg-emerald-500/5 p-4 space-y-3">
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-1.5 font-semibold text-emerald-800 dark:text-emerald-300">
              <ShieldCheck class="w-4 h-4 text-emerald-600 dark:text-emerald-400" />
              <span>白名单（允许登录与创建 Key）</span>
              <span class="rounded-full bg-emerald-100 dark:bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-mono">
                {{ snapshot.whitelist.length }}
              </span>
            </div>
          </div>

          <div class="flex flex-col sm:flex-row sm:flex-wrap gap-1.5">
            <input
              v-model="newWhitelistIp"
              type="text"
              placeholder="IP 或网段，如 192.168.1.0/24"
              class="min-w-0 sm:flex-[1_1_11rem] px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 font-mono text-xs text-slate-900 dark:text-slate-100 outline-none focus:border-emerald-500"
              @keyup.enter="handleAddRule('whitelist')"
            >
            <input
              v-model="newWhitelistNote"
              type="text"
              placeholder="备注（如：我的手机）"
              class="min-w-0 sm:flex-[1_1_7rem] px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-xs text-slate-900 dark:text-slate-100 outline-none focus:border-emerald-500"
              @keyup.enter="handleAddRule('whitelist')"
            >
            <Button
              variant="primary"
              size="sm"
              class="shrink-0 whitespace-nowrap justify-center"
              :loading="addingWhitelist"
              @click="handleAddRule('whitelist')"
            >
              <Plus class="w-3.5 h-3.5" />
              <span>添加</span>
            </Button>
          </div>

          <div v-if="!snapshot.whitelist.length" class="text-[11px] text-slate-400 py-3 text-center">
            暂无手动白名单条目{{ snapshot.always_allow_localhost ? '（本机 127.0.0.1 已自动放行）' : '' }}
          </div>
          <div v-else class="space-y-1.5 max-h-56 overflow-y-auto pr-0.5">
            <div
              v-for="rule in snapshot.whitelist"
              :key="rule.ip"
              class="flex items-center justify-between gap-2 rounded-lg border border-slate-200/80 dark:border-slate-700/80 bg-white dark:bg-slate-900 px-2.5 py-2"
            >
              <div class="min-w-0">
                <div class="flex items-center gap-1.5">
                  <Check class="w-3 h-3 text-emerald-600 shrink-0" />
                  <code class="font-mono font-semibold text-slate-800 dark:text-slate-100 truncate">{{ rule.ip }}</code>
                  <span
                    :class="[
                      'inline-flex items-center rounded border px-1 py-0 text-[9px] font-medium leading-4',
                      ipOriginBadge(rule.ip).cls,
                    ]"
                  >
                    {{ ipOriginBadge(rule.ip).label }}
                  </span>
                </div>
                <div class="text-[10px] text-slate-400 truncate mt-0.5">
                  {{ rule.note || '无备注' }}
                  <template v-if="rule.added_at"> · {{ utcToLocal(rule.added_at) }}</template>
                </div>
              </div>
              <button
                type="button"
                class="p-1 rounded text-slate-400 hover:text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-500/10 cursor-pointer shrink-0"
                title="移出白名单"
                @click="handleRemoveRule('whitelist', rule.ip)"
              >
                <Trash2 class="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        </div>

        <!-- Blacklist -->
        <div class="rounded-xl border border-rose-200/80 dark:border-rose-500/25 bg-rose-50/30 dark:bg-rose-500/5 p-4 space-y-3">
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-1.5 font-semibold text-rose-800 dark:text-rose-300">
              <ShieldBan class="w-4 h-4 text-rose-600 dark:text-rose-400" />
              <span>黑名单（优先级最高，强制拦截）</span>
              <span class="rounded-full bg-rose-100 dark:bg-rose-500/20 px-1.5 py-0.5 text-[10px] font-mono">
                {{ snapshot.blacklist.length }}
              </span>
            </div>
          </div>

          <div class="flex flex-col sm:flex-row sm:flex-wrap gap-1.5">
            <input
              v-model="newBlacklistIp"
              type="text"
              placeholder="IP 或网段，如 203.0.113.9"
              class="min-w-0 sm:flex-[1_1_11rem] px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 font-mono text-xs text-slate-900 dark:text-slate-100 outline-none focus:border-rose-500"
              @keyup.enter="handleAddRule('blacklist')"
            >
            <input
              v-model="newBlacklistNote"
              type="text"
              placeholder="拉黑原因（可选）"
              class="min-w-0 sm:flex-[1_1_7rem] px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 text-xs text-slate-900 dark:text-slate-100 outline-none focus:border-rose-500"
              @keyup.enter="handleAddRule('blacklist')"
            >
            <button
              type="button"
              :disabled="addingBlacklist"
              class="shrink-0 whitespace-nowrap inline-flex items-center justify-center gap-1 px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-xs font-semibold cursor-pointer disabled:opacity-50"
              @click="handleAddRule('blacklist')"
            >
              <Plus class="w-3.5 h-3.5" />
              <span>拉黑</span>
            </button>
          </div>

          <div v-if="!snapshot.blacklist.length" class="text-[11px] text-slate-400 py-3 text-center">
            当前没有拉黑任何 IP
          </div>
          <div v-else class="space-y-1.5 max-h-56 overflow-y-auto pr-0.5">
            <div
              v-for="rule in snapshot.blacklist"
              :key="rule.ip"
              class="flex items-center justify-between gap-2 rounded-lg border border-slate-200/80 dark:border-slate-700/80 bg-white dark:bg-slate-900 px-2.5 py-2"
            >
              <div class="min-w-0">
                <div class="flex items-center gap-1.5">
                  <ShieldBan class="w-3 h-3 text-rose-500 shrink-0" />
                  <code class="font-mono font-semibold text-slate-800 dark:text-slate-100 truncate">{{ rule.ip }}</code>
                  <span
                    :class="[
                      'inline-flex items-center rounded border px-1 py-0 text-[9px] font-medium leading-4',
                      ipOriginBadge(rule.ip).cls,
                    ]"
                  >
                    {{ ipOriginBadge(rule.ip).label }}
                  </span>
                </div>
                <div class="text-[10px] text-slate-400 truncate mt-0.5">
                  {{ rule.note || '无备注' }}
                  <template v-if="rule.added_at"> · {{ utcToLocal(rule.added_at) }}</template>
                </div>
              </div>
              <button
                type="button"
                class="p-1 rounded text-slate-400 hover:text-emerald-600 hover:bg-emerald-50 dark:hover:bg-emerald-500/10 cursor-pointer shrink-0"
                title="解除拉黑"
                @click="handleRemoveRule('blacklist', rule.ip)"
              >
                <Trash2 class="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>
