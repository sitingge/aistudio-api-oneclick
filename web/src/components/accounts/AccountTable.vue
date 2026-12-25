<script setup lang="ts">
import { ref, computed, toRef, onMounted, onUnmounted } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import { systemApi } from '@/api/system.ts'
import { poolApi } from '@/api/pool.ts'
import { useCookieGroups, type CookieGroup } from './useCookieGroups.ts'
import CookieGroupBlock from './CookieGroupBlock.vue'
import AccountRow from './AccountRow.vue'
import ExperimentalRoutingModal from '@/components/modals/ExperimentalRoutingModal.vue'
import type { ExperimentalRoutingConfig } from '@/types/pool.ts'
import {
  Cookie,
  Users,
  Search,
  Layers,
  Clock,
  Trash2,
} from 'lucide-vue-next'

const props = defineProps<{
  accounts: AccountWithStats[]
  activeId: string
}>()

const emit = defineEmits<{
  editName: [account: AccountWithStats]
}>()

const accountsStore = useAccountsStore()
const systemStore = useSystemStore()
const toast = useToastStore()

// 搜索与状态过滤
const searchKeyword = ref('')
const statusFilter = ref<'all' | 'ready' | 'limited' | 'expired'>('all')

const filteredAccounts = computed<AccountWithStats[]>(() => {
  const kw = searchKeyword.value.trim().toLowerCase()
  return props.accounts.filter((acc) => {
    // 状态过滤
    if (statusFilter.value === 'expired') {
      if (!acc.session_expired) return false
    } else if (statusFilter.value === 'limited') {
      if (acc.session_expired || acc.is_available !== false) return false
    } else if (statusFilter.value === 'ready') {
      if (acc.session_expired || acc.is_available === false) return false
    }

    // 关键词过滤
    if (!kw) return true
    const inName = (acc.name || '').toLowerCase().includes(kw)
    const inEmail = (acc.email || '').toLowerCase().includes(kw)
    const inId = acc.id.toLowerCase().includes(kw)
    const inAuthUser = `u/${acc.auth_user}`.toLowerCase().includes(kw) || acc.auth_user === kw
    const inTier = (acc.tier || 'free').toLowerCase().includes(kw)
    const inTrial = Boolean(acc.is_trial) && ('试用'.includes(kw) || 'trial'.includes(kw))
    return inName || inEmail || inId || inAuthUser || inTier || inTrial
  })
})

const browserMap = ref<Record<string, string>>({})
const { cookieGroups } = useCookieGroups(filteredAccounts, toRef(props, 'activeId'), browserMap)

async function loadBrowserMap() {
  try {
    const res = await poolApi.browsersOverview()
    browserMap.value = res.cookie_id_to_browser || {}
  } catch {
    // ignore
  }
}

// 实验性智能切号胶囊开关与弹窗
const expRoutingModalOpen = ref(false)
const expRoutingEnabled = ref(false)
const expAssignedAccountCount = ref(0)

function syncExperimentalRoutingState(cfg: ExperimentalRoutingConfig) {
  expRoutingEnabled.value = Boolean(cfg.enabled)
  const enabledIds = new Set(
    props.accounts.filter((a) => a.enabled !== false).map((a) => a.id),
  )
  const am = cfg.account_models || {}
  expAssignedAccountCount.value = Object.entries(am).filter(
    ([aid, list]) =>
      Array.isArray(list) &&
      list.length > 0 &&
      (enabledIds.size === 0 || enabledIds.has(aid)),
  ).length
}

async function loadExperimentalRoutingSummary() {
  try {
    const res = await poolApi.experimentalRouting(false)
    syncExperimentalRoutingState(res.routing)
  } catch {
    // ignore
  }
}

// 折叠状态持久化
const STORAGE_COLLAPSED_KEY = 'aistudio_collapsed_cookie_ids'
const collapsedCookieIds = ref<Set<string>>(new Set())

onMounted(() => {
  void loadBrowserMap()
  void loadExperimentalRoutingSummary()
  try {
    const raw = localStorage.getItem(STORAGE_COLLAPSED_KEY)
    if (raw) {
      const parsed = JSON.parse(raw)
      if (Array.isArray(parsed)) {
        collapsedCookieIds.value = new Set(parsed)
      }
    }
  } catch {
    // ignore
  }
})

function saveCollapsedState(set: Set<string>) {
  try {
    localStorage.setItem(STORAGE_COLLAPSED_KEY, JSON.stringify(Array.from(set)))
  } catch {
    // ignore
  }
}

function isGroupCollapsed(cid: string): boolean {
  return collapsedCookieIds.value.has(cid)
}

function toggleCookieGroup(cid: string) {
  const next = new Set(collapsedCookieIds.value)
  if (next.has(cid)) {
    next.delete(cid)
  } else {
    next.add(cid)
  }
  collapsedCookieIds.value = next
  saveCollapsedState(next)
}

function expandAll() {
  collapsedCookieIds.value = new Set()
  saveCollapsedState(collapsedCookieIds.value)
}

function collapseAll() {
  collapsedCookieIds.value = new Set(cookieGroups.value.map((g) => g.id))
  saveCollapsedState(collapsedCookieIds.value)
}

// 全局展开/收起模型今日配额明细
const forceExpandAllModels = ref(false)

function toggleAllModels() {
  forceExpandAllModels.value = !forceExpandAllModels.value
}

// 每日额度刷新倒计时：以后端 rotator.quota_reset 配置为准（默认北京时间 16:00 = 美西 00:00）
const quotaResetLabel = ref('16:00 Asia/Shanghai')
const quotaNextResetAt = ref<number | null>(null)
const nowTick = ref(Date.now())
let tickTimer: number | undefined

async function loadQuotaResetInfo() {
  try {
    const info = await poolApi.quotaReset()
    quotaResetLabel.value = `${info.local_time} ${info.timezone}`
    if (info.next_reset_at) {
      const ts = Date.parse(info.next_reset_at)
      if (!Number.isNaN(ts)) quotaNextResetAt.value = ts
    } else if (typeof info.seconds_remaining === 'number') {
      quotaNextResetAt.value = Date.now() + info.seconds_remaining * 1000
    }
  } catch {
    // 后端不可用时保留默认文案
  }
}

const hoursUntilPacificMidnight = computed(() => {
  const target = quotaNextResetAt.value
  if (!target) return '—'
  const remainMs = Math.max(0, target - nowTick.value)
  const totalMinutes = Math.floor(remainMs / 60000)
  return `${Math.floor(totalMinutes / 60)} 小时 ${totalMinutes % 60} 分`
})

onMounted(() => {
  void loadQuotaResetInfo()
  tickTimer = window.setInterval(() => {
    nowTick.value = Date.now()
    // 每 60 秒与后端对齐一次，保证刷新时刻被修改后自动生效
    if (Math.floor(nowTick.value / 1000) % 60 === 0) void loadQuotaResetInfo()
  }, 1000)
})

onUnmounted(() => {
  if (tickTimer) window.clearInterval(tickTimer)
})

// 清理幽灵残留状态
const cleaningGhosts = ref(false)

async function handleCleanupGhosts() {
  cleaningGhosts.value = true
  try {
    const res = await systemApi.cleanupGhosts()
    if (res.cleaned_count > 0) {
      toast.success(`已清理 ${res.cleaned_count} 个已删除账号的状态残留`)
    } else {
      toast.info('未发现幽灵状态残留，凭据库与调度器完全一致')
    }
    await accountsStore.fetchAll()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '清理失败'
    toast.error(msg)
  } finally {
    cleaningGhosts.value = false
  }
}

async function handleDeleteAccount(acc: AccountWithStats) {
  const name = acc.name || acc.email || acc.id
  if (confirm(`确定要删除子账号 "${name}" 吗？此操作不可逆。`)) {
    await accountsStore.deleteAccount(acc.id)
  }
}

async function handleDeleteCookieGroup(group: CookieGroup) {
  if (confirm(`确定要删除该 Cookie 凭据及其关联的全部 ${group.accounts.length} 个子账号吗？`)) {
    await accountsStore.deleteCookieGroup(group.id)
  }
}

// 针对登录态失效或受阻账号执行重新验证（解除禁用并重新激活会话）
async function handleReverifyAccount(acc: AccountWithStats) {
  await systemStore.clearCooldown({ account_id: acc.id })
  await accountsStore.activateAccount(acc.id)
}

async function handleClearAccountCooldown(accountId: string) {
  await systemStore.clearCooldown({ account_id: accountId })
  await accountsStore.fetchAll()
}

async function handleClearModelCooldown(accountId: string, model: string) {
  await systemStore.clearCooldown({ account_id: accountId, model })
  await accountsStore.fetchAll()
}
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden space-y-0">
    <!-- Header Bar -->
    <div class="px-6 py-4 border-b border-gray-100 flex flex-col gap-3 bg-gray-50 dark:bg-slate-800/60">
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div class="flex items-center gap-2 flex-wrap">
          <Users class="w-4 h-4 text-brand-600" />
          <h3 class="font-semibold text-gray-900 text-sm">
            已配置账号
          </h3>
          <span class="text-xs font-mono text-gray-500 bg-white border border-gray-200 px-2.5 py-0.5 rounded-full ml-1">
            {{ cookieGroups.length }} 组会话 · {{ filteredAccounts.length }} 个账号
          </span>

          <!-- 实验性智能切号胶囊开关（点击查看切号逻辑、开关及专号模型分配） -->
          <button
            type="button"
            class="inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-semibold transition-all cursor-pointer ml-1"
            :class="
              expRoutingEnabled
                ? 'bg-emerald-100 border-emerald-400 text-emerald-900 hover:bg-emerald-200/80 dark:bg-emerald-500/20 dark:border-emerald-500/45 dark:text-emerald-200 dark:hover:bg-emerald-500/30'
                : 'bg-white border-slate-300 text-slate-800 hover:bg-slate-100 dark:bg-slate-900/95 dark:border-slate-600 dark:text-slate-100 dark:hover:bg-slate-800'
            "
            title="点击查看实验性切号逻辑、总开关及账号模型分配"
            @click="expRoutingModalOpen = true"
          >
            <span
              class="relative inline-flex h-4 w-7 shrink-0 rounded-full transition-colors duration-200"
              :class="expRoutingEnabled ? 'bg-emerald-600 dark:bg-emerald-500' : 'bg-slate-400 dark:bg-slate-600'"
            >
              <span
                class="inline-block h-3 w-3 mt-0.5 rounded-full bg-white shadow-2xs transform transition-transform duration-200"
                :class="expRoutingEnabled ? 'translate-x-3.5' : 'translate-x-0.5'"
              />
            </span>
            <span>实验性切号</span>
            <span class="text-[11px] font-mono font-semibold">
              {{ expRoutingEnabled ? (expAssignedAccountCount ? `已开 · ${expAssignedAccountCount}专号` : '已开') : '已关' }}
            </span>
          </button>
        </div>

        <div class="flex items-center gap-2 flex-wrap">
          <button
            type="button"
            class="px-2.5 py-1 text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer flex items-center gap-1"
            title="一键展开或收起所有账号的模型独立调用统计"
            @click="toggleAllModels"
          >
            <Layers class="w-3.5 h-3.5 text-gray-500" />
            <span>{{ forceExpandAllModels ? '收起模型明细' : '展开模型明细' }}</span>
          </button>

          <button
            type="button"
            class="px-2.5 py-1 text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer"
            @click="expandAll"
          >
            展开全部
          </button>
          <button
            type="button"
            class="px-2.5 py-1 text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer"
            @click="collapseAll"
          >
            收起全部
          </button>

          <button
            type="button"
            class="px-2.5 py-1 text-xs font-medium text-gray-500 hover:text-rose-700 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer flex items-center gap-1"
            title="清除已从存储中删除但残留在调度器中的无效幽灵状态"
            :disabled="cleaningGhosts"
            @click="handleCleanupGhosts"
          >
            <Trash2 class="w-3.5 h-3.5" />
            <span>{{ cleaningGhosts ? '清理中...' : '清理残留' }}</span>
          </button>
        </div>
      </div>

      <!-- Search, Status Filter & Quota Countdown Bar -->
      <div class="flex flex-col md:flex-row md:items-center justify-between gap-3 pt-2 border-t border-gray-200/60">
        <!-- Search Input & Status Pills -->
        <div class="flex items-center gap-2 flex-wrap flex-1 min-w-0">
          <div class="relative w-full sm:w-64">
            <Search class="w-3.5 h-3.5 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
            <input
              v-model="searchKeyword"
              type="text"
              placeholder="搜索账号名、邮箱、u/0..."
              class="w-full pl-8 pr-3 py-1.5 bg-white border border-gray-200 rounded-xl text-xs outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 font-mono transition-all"
            >
          </div>

          <!-- Status Filter Pills -->
          <div class="flex items-center bg-gray-100 p-0.5 rounded-xl text-xs font-medium">
            <button
              type="button"
              class="px-2.5 py-1 rounded-lg transition-all cursor-pointer"
              :class="statusFilter === 'all' ? 'bg-white text-gray-900 font-semibold shadow-2xs' : 'text-gray-500 hover:text-gray-900'"
              @click="statusFilter = 'all'"
            >
              全部
            </button>
            <button
              type="button"
              class="px-2.5 py-1 rounded-lg transition-all cursor-pointer"
              :class="statusFilter === 'ready' ? 'bg-white text-emerald-700 font-semibold shadow-2xs' : 'text-gray-500 hover:text-gray-900'"
              @click="statusFilter = 'ready'"
            >
              就绪
            </button>
            <button
              type="button"
              class="px-2.5 py-1 rounded-lg transition-all cursor-pointer"
              :class="statusFilter === 'limited' ? 'bg-white text-amber-700 font-semibold shadow-2xs' : 'text-gray-500 hover:text-gray-900'"
              @click="statusFilter = 'limited'"
            >
              配额耗尽
            </button>
            <button
              type="button"
              class="px-2.5 py-1 rounded-lg transition-all cursor-pointer"
              :class="statusFilter === 'expired' ? 'bg-white text-rose-700 font-semibold shadow-2xs' : 'text-gray-500 hover:text-gray-900'"
              @click="statusFilter = 'expired'"
            >
              登录态失效
            </button>
          </div>
        </div>

        <!-- Quota Reset Functional Info -->
        <div class="flex items-center gap-1.5 text-xs text-gray-500 font-mono shrink-0">
          <Clock class="w-3.5 h-3.5 text-gray-400" />
          <span>每日额度刷新 ({{ quotaResetLabel }}): 还剩 {{ hoursUntilPacificMidnight }}</span>
        </div>
      </div>
    </div>

    <!-- Tree Body -->
    <div class="divide-y divide-gray-100">
      <CookieGroupBlock
        v-for="group in cookieGroups"
        :key="group.id"
        :group="group"
        :collapsed="isGroupCollapsed(group.id)"
        @toggle="toggleCookieGroup(group.id)"
        @delete-group="handleDeleteCookieGroup(group)"
      >
        <AccountRow
          v-for="acc in group.accounts"
          :key="acc.id"
          :account="acc"
          :active="acc.id === activeId"
          :activating="accountsStore.activatingId === acc.id"
          :force-expanded="forceExpandAllModels"
          @activate="accountsStore.activateAccount(acc.id)"
          @delete="handleDeleteAccount(acc)"
          @edit-name="emit('editName', acc)"
          @clear-cooldown="acc.session_expired ? handleReverifyAccount(acc) : handleClearAccountCooldown(acc.id)"
          @clear-model="handleClearModelCooldown(acc.id, $event)"
        />
      </CookieGroupBlock>

      <!-- Empty State -->
      <div
        v-if="!filteredAccounts.length"
        class="py-16 text-center text-gray-400 space-y-3"
      >
        <Cookie class="w-10 h-10 text-gray-300 mx-auto" />
        <div class="text-sm font-medium text-gray-600">
          {{ searchKeyword || statusFilter !== 'all' ? '未找到匹配的账号' : '未导入账号' }}
        </div>
        <p class="text-xs text-gray-400 max-w-sm mx-auto">
          {{ searchKeyword || statusFilter !== 'all' ? '请尝试更换搜索词或筛选条件。' : '点击上方导入按钮添加凭据。' }}
        </p>
      </div>
    </div>

    <!-- 实验性智能切号逻辑说明与配置弹窗 -->
    <ExperimentalRoutingModal
      v-model="expRoutingModalOpen"
      @updated="syncExperimentalRoutingState"
    />
  </div>
</template>
