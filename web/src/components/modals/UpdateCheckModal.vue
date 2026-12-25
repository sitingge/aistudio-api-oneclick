<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import {
  RefreshCw,
  Download,
  ExternalLink,
  CheckCircle2,
  AlertCircle,
  Sparkles,
  FileCode2,
  ChevronDown,
  ChevronUp,
  GitCommitHorizontal,
} from 'lucide-vue-next'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { SystemUpdateCheckResponse, SystemUpdateApplyResponse } from '@/types'

const props = defineProps<{
  modelValue: boolean
  initialData?: SystemUpdateCheckResponse | null
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  checked: [data: SystemUpdateCheckResponse]
  updated: []
}>()

const toast = useToastStore()
const loading = ref(false)
const applying = ref(false)
const restarting = ref(false)
const restartStatusText = ref('')
const showFiles = ref(false)
const errorMsg = ref('')
const data = ref<SystemUpdateCheckResponse | null>(props.initialData ?? null)
const applyResult = ref<SystemUpdateApplyResponse | null>(null)
const selectedChannel = ref<'stable' | 'beta'>(
  props.initialData?.channel === 'beta' || props.initialData?.local?.channel === 'beta'
    ? 'beta'
    : 'stable',
)

const DOCKER_REBUILD_CMD = 'git pull origin save && docker compose build --no-cache && docker compose up -d'
const dockerCmdCopied = ref(false)

async function copyDockerRebuildCmd() {
  try {
    await navigator.clipboard.writeText(DOCKER_REBUILD_CMD)
    dockerCmdCopied.value = true
    toast.success('已复制宿主机 Docker 重建升级命令')
    setTimeout(() => {
      dockerCmdCopied.value = false
    }, 2000)
  } catch {
    toast.warning('未能写入剪贴板，请手动复制上方命令')
  }
}

const isReleaseMode = computed(() => data.value?.source === 'release')

const localReleaseType = computed<'stable' | 'beta'>(() => {
  if (data.value?.local_release_type === 'beta') return 'beta'
  if (data.value?.local?.release_prerelease) return 'beta'
  if ((data.value?.local?.release_tag || '').toLowerCase().includes('beta')) return 'beta'
  return 'stable'
})

const isChannelSwitch = computed(() => Boolean(data.value?.is_channel_switch))

const switchDirection = computed<'to_beta' | 'to_stable' | ''>(() => {
  if (data.value?.switch_direction) return data.value.switch_direction
  if (!isChannelSwitch.value) return ''
  return data.value?.effective_release_type === 'beta' ? 'to_beta' : 'to_stable'
})

const actionButtonText = computed(() => {
  if (restarting.value) return '正在自动重启...'
  if (switchDirection.value === 'to_beta') return '一键切换为测试版'
  if (switchDirection.value === 'to_stable') return '一键切回稳定版'
  return '立即拉取更新'
})

const statusBannerTitle = computed(() => {
  if (switchDirection.value === 'to_beta') {
    return '可一键原地切换为测试版（保留全部账号与配置，无需另下压缩包）'
  }
  if (switchDirection.value === 'to_stable') {
    return '可一键原地切回稳定版（自动切换签名器并保留全部账号与配置）'
  }
  return data.value?.has_update ? '发现上游新版本，可立即拉取更新' : '当前已是该通道最新版本'
})

const appVersionLabel = computed(() => {
  const v = data.value?.app_version || data.value?.local?.app_version || '0.1.0'
  return v.startsWith('v') ? v : `v${v}`
})

const localVersionTag = computed(() => {
  const tag = data.value?.local?.release_tag
  if (tag) return tag
  const sha = data.value?.local?.short_sha
  return sha ? `${appVersionLabel.value} (${sha})` : appVersionLabel.value
})

const remoteVersionTag = computed(() => {
  const tag = data.value?.remote?.tag_name
  if (tag) return tag
  const sha = data.value?.remote?.short_sha
  return sha ? `${appVersionLabel.value} (${sha})` : '--'
})

const remoteAssetSizeLabel = computed(() => {
  const bytes = data.value?.remote?.asset_size
  if (!bytes || bytes <= 0) return ''
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
})

const displayCommits = computed(() => {
  if (!data.value) return []
  if (data.value.has_update && data.value.commits && data.value.commits.length > 0) {
    return data.value.commits
  }
  return data.value.recent_commits ?? data.value.commits ?? []
})

const repoUrl = computed(() => {
  if (data.value?.repo_url) return data.value.repo_url
  if (data.value?.repo) {
    return `https://github.com/${data.value.repo}/releases`
  }
  return 'https://github.com/sitingge/aistudio-api-oneclick/releases'
})

function sourceLabel(source?: string): string {
  switch (source) {
    case 'git':
      return 'Git 仓库'
    case 'update_state':
      return '在线更新记录'
    case 'version_txt':
      return 'VERSION.txt'
    case 'file_mtime':
      return '本地代码时间'
    default:
      return '本地包'
  }
}

function fileStatusMeta(status: string): { label: string; cls: string } {
  switch (status) {
    case 'added':
      return {
        label: '新增',
        cls: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-500/20 dark:text-emerald-300',
      }
    case 'removed':
      return {
        label: '删除',
        cls: 'bg-rose-100 text-rose-700 dark:bg-rose-500/20 dark:text-rose-300',
      }
    case 'renamed':
      return {
        label: '重命名',
        cls: 'bg-amber-100 text-amber-700 dark:bg-amber-500/20 dark:text-amber-300',
      }
    default:
      return {
        label: '修改',
        cls: 'bg-sky-100 text-sky-700 dark:bg-sky-500/20 dark:text-sky-300',
      }
  }
}

async function runCheck(overrideChannel?: 'stable' | 'beta') {
  loading.value = true
  errorMsg.value = ''
  try {
    const reqChannel = overrideChannel ?? selectedChannel.value
    const res = await systemApi.checkUpdate(false, reqChannel)
    data.value = res
    if (res.channel === 'beta' || res.channel === 'stable') {
      selectedChannel.value = res.channel
    }
    emit('checked', res)
    if (!res.ok) {
      errorMsg.value = res.error || '无法连接上游仓库检查更新'
    }
  } catch (err: unknown) {
    errorMsg.value = err instanceof Error ? err.message : '检查更新失败'
  } finally {
    loading.value = false
  }
}

function switchChannel(ch: 'stable' | 'beta') {
  if (loading.value || applying.value || restarting.value) return
  if (selectedChannel.value === ch && data.value?.channel === ch) return
  selectedChannel.value = ch
  applyResult.value = null
  void runCheck(ch)
}

async function waitForGatewayRestart() {
  restarting.value = true
  restartStatusText.value = '服务正在自动重启，等待新版本上线...'
  // 先稍等旧服务优雅退出释放端口
  await new Promise((r) => setTimeout(r, 1800))
  const maxAttempts = 30
  for (let i = 0; i < maxAttempts; i++) {
    try {
      const h = await systemApi.health()
      if (h && h.status === 'ok') {
        restartStatusText.value = '新版服务已就绪，正在自动刷新页面...'
        toast.success('服务已自动重启完成，正在加载新版控制台')
        await new Promise((r) => setTimeout(r, 900))
        window.location.reload()
        return
      }
    } catch {
      // 重启期间连接断开属正常现象，继续轮询等待
    }
    restartStatusText.value = `服务正在重启中，等待恢复（${i + 1}/${maxAttempts}）...`
    await new Promise((r) => setTimeout(r, 1000))
  }
  restarting.value = false
  restartStatusText.value = '等待服务恢复超时，请手动刷新页面或检查启动器窗口。'
  toast.error('等待服务自动重启超时，请检查网关窗口')
}

async function handleApplyUpdate() {
  if (applying.value || restarting.value) return
  applying.value = true
  applyResult.value = null
  restartStatusText.value = ''
  try {
    const res = await systemApi.applyUpdate(selectedChannel.value)
    applyResult.value = res
    // 标记更新已完成：重启刷新或就地完成后触发一次扩展版本核验
    try {
      localStorage.setItem('asp_post_update_ext_check', '1')
    } catch {
      // 忽略存储异常
    }
    if (res.restarting) {
      toast.success(`本次实际更新 ${res.updated_count} 个文件，服务正在自动重启...`)
      void waitForGatewayRestart()
    } else {
      toast.success(`本次实际更新 ${res.updated_count} 个文件，请重启服务后生效`)
      emit('updated')
      await runCheck(selectedChannel.value)
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '拉取更新失败'
    toast.error(msg)
  } finally {
    applying.value = false
  }
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      applyResult.value = null
      showFiles.value = false
      if (props.initialData && !data.value) {
        data.value = props.initialData
      }
      const detectedCh =
        data.value?.channel ?? data.value?.local?.channel ?? props.initialData?.channel
      if (detectedCh === 'beta' || detectedCh === 'stable') {
        selectedChannel.value = detectedCh
      }
      void runCheck(detectedCh === 'beta' || detectedCh === 'stable' ? detectedCh : undefined)
    }
  },
)
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="检查版本更新"
    max-width="2xl"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4 text-sm">
      <!-- Release 更新通道切换（支持单套程序原地互切稳定版 / 测试版） -->
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/70 dark:bg-slate-800/50 px-3.5 py-2.5">
        <div class="space-y-0.5">
          <div class="flex flex-wrap items-center gap-2 text-xs font-semibold text-slate-800 dark:text-slate-100">
            <span>版本通道（原地无缝切换，无需下载两套）</span>
            <span
              :class="[
                'rounded-full px-2 py-0.5 text-[10px] font-semibold',
                localReleaseType === 'beta'
                  ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                  : 'bg-brand-500/15 text-brand-700 dark:text-brand-300',
              ]"
            >
              当前运行：{{ localReleaseType === 'beta' ? '测试版' : '稳定版' }}
            </span>
          </div>
          <div class="text-[11px] text-slate-500 dark:text-slate-400">
            {{
              selectedChannel === 'beta'
                ? '测试版：跟进最新测试版；测试版转正发布新版稳定版后自动归位最新稳定版。随时可点左侧切回稳定版。'
                : '稳定版：仅跟进正式稳定版（SpiderMonkey 152）。想体验新特性可点右侧一键原地切换为测试版。'
            }}
          </div>
        </div>
        <div class="inline-flex rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-0.5 text-xs shrink-0">
          <button
            type="button"
            :disabled="loading || applying || restarting"
            :class="[
              'px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer disabled:opacity-50',
              selectedChannel === 'stable'
                ? 'bg-brand-600 text-white shadow-xs'
                : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800',
            ]"
            @click="switchChannel('stable')"
          >
            稳定版
          </button>
          <button
            type="button"
            :disabled="loading || applying || restarting"
            :class="[
              'px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer disabled:opacity-50',
              selectedChannel === 'beta'
                ? 'bg-amber-500 text-white shadow-xs'
                : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800',
            ]"
            @click="switchChannel('beta')"
          >
            测试版
          </button>
        </div>
      </div>

      <!-- Docker 容器智能在线更新说明卡 -->
      <div
        v-if="data?.in_docker"
        class="rounded-xl border border-sky-200 dark:border-sky-500/40 bg-sky-50/80 dark:bg-sky-500/10 px-3.5 py-2.5 text-xs text-sky-900 dark:text-sky-200 space-y-1.5"
      >
        <div class="font-semibold flex items-center justify-between gap-2 flex-wrap">
          <span>
            {{
              data.docker_hot_update_supported
                ? 'Docker 容器模式：支持日常代码 / 前端 / 扩展在线热更新'
                : 'Docker 容器模式：当前镜像需先在宿主机重建一次'
            }}
          </span>
          <button
            type="button"
            class="px-2 py-0.5 rounded-md border border-sky-300 dark:border-sky-500/50 bg-white/80 dark:bg-slate-900/60 text-[11px] font-medium hover:border-sky-500 cursor-pointer"
            @click="copyDockerRebuildCmd"
          >
            {{ dockerCmdCopied ? '已复制重建命令' : '复制宿主机重建命令' }}
          </button>
        </div>
        <p class="text-[11px] opacity-90 leading-relaxed">
          <template v-if="data.docker_hot_update_supported">
            日常同通道代码与界面更新可直接点击下方按钮拉取{{ data.docker_supervised ? '并自动原地重启生效' : '（更新后在宿主机执行 docker restart 生效）' }}；若涉及底层签名器变更、跨通道切换（稳定版↔测试版）或新增 Python 依赖，会自动拦截并提示在宿主机重建镜像。注意：删除重建容器后会回到构建镜像时的版本。
          </template>
          <template v-else>
            旧版 Docker 镜像尚未写入签名器指纹与原地守护脚本，请先在宿主机执行一次重建命令升级镜像，之后日常小版本即可在后台直接拉取热更新。
          </template>
        </p>
        <code class="block font-mono text-[11px] bg-white/80 dark:bg-slate-900/70 rounded-lg px-2.5 py-1.5 text-slate-700 dark:text-slate-200 break-all">
          {{ DOCKER_REBUILD_CMD }}
        </code>
      </div>

      <!-- 顶部状态横幅 -->
      <div
        v-if="loading && !data"
        class="flex items-center gap-3 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/60 px-4 py-3 text-slate-600 dark:text-slate-300"
      >
        <RefreshCw class="w-4 h-4 animate-spin text-brand-600 dark:text-brand-400 shrink-0" />
        <span>正在连接上游仓库检查最新版本与更新记录...</span>
      </div>

      <div
        v-else-if="errorMsg"
        class="flex items-start gap-2.5 rounded-xl border border-rose-200 dark:border-rose-500/40 bg-rose-50 dark:bg-rose-500/10 px-4 py-3 text-xs text-rose-700 dark:text-rose-300"
      >
        <AlertCircle class="w-4 h-4 shrink-0 mt-0.5" />
        <div class="space-y-1 min-w-0">
          <div class="font-semibold">检查上游更新失败</div>
          <div class="break-all opacity-90">{{ errorMsg }}</div>
        </div>
      </div>

      <div
        v-else-if="data?.ok"
        :class="[
          'flex flex-wrap items-center justify-between gap-2 rounded-xl border px-4 py-3',
          data.has_update
            ? 'border-amber-300/80 dark:border-amber-500/40 bg-amber-50/90 dark:bg-amber-500/10 text-amber-900 dark:text-amber-200'
            : 'border-emerald-200/80 dark:border-emerald-500/40 bg-emerald-50/90 dark:bg-emerald-500/10 text-emerald-900 dark:text-emerald-200',
        ]"
      >
        <div class="flex items-center gap-2.5">
          <Sparkles v-if="data.has_update" class="w-4 h-4 text-amber-600 dark:text-amber-400 shrink-0" />
          <CheckCircle2 v-else class="w-4 h-4 text-emerald-600 dark:text-emerald-400 shrink-0" />
          <div>
            <div class="font-semibold text-xs sm:text-sm">
              {{ statusBannerTitle }}
            </div>
            <div class="text-[11px] opacity-80">
              <template v-if="isReleaseMode">
                更新源：{{ data.repo }} Releases（当前目标：{{ data.effective_release_label || (selectedChannel === 'beta' ? '测试版' : '稳定版') }}
                <template v-if="remoteAssetSizeLabel"> · {{ remoteAssetSizeLabel }}</template>）
              </template>
              <template v-else>
                上游仓库：{{ data.repo }}（分支：{{ data.branch }}）
              </template>
            </div>
          </div>
        </div>
        <span
          v-if="loading"
          class="inline-flex items-center gap-1 text-[11px] opacity-80"
        >
          <RefreshCw class="w-3 h-3 animate-spin" />
          <span>刷新中...</span>
        </span>
      </div>

      <!-- 版本号对比卡片 -->
      <div v-if="data" class="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
        <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-800/60 p-3.5 space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="text-slate-500 dark:text-slate-400 font-medium">当前本地版本</span>
            <span class="rounded-md bg-slate-200/70 dark:bg-slate-700 px-1.5 py-0.5 text-[10px] text-slate-600 dark:text-slate-300">
              {{ sourceLabel(data.local?.source) }}
            </span>
          </div>
          <div class="font-mono text-sm font-bold text-slate-900 dark:text-slate-100">
            {{ localVersionTag }}
          </div>
          <div class="text-[11px] text-slate-500 dark:text-slate-400">
            更新时间：{{ data.local?.updated_at || '未知' }}
          </div>
        </div>

        <div class="rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/80 dark:bg-slate-800/60 p-3.5 space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="text-slate-500 dark:text-slate-400 font-medium">上游最新版本</span>
            <span
              v-if="data.has_update"
              class="rounded-full bg-amber-500 px-1.5 py-0.5 text-[10px] font-bold text-white"
            >
              NEW
            </span>
            <span
              v-else-if="data.ok"
              class="rounded-full bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 px-1.5 py-0.5 text-[10px] font-semibold"
            >
              同步
            </span>
          </div>
          <div class="font-mono text-sm font-bold text-slate-900 dark:text-slate-100">
            {{ remoteVersionTag }}
          </div>
          <div class="text-[11px] text-slate-500 dark:text-slate-400">
            发布时间：{{ data.remote?.date_local || '未知' }}
          </div>
        </div>
      </div>

      <!-- 本地 VERSION.txt 说明 -->
      <div
        v-if="data?.version_summary"
        class="rounded-xl border border-slate-200/80 dark:border-slate-700/70 bg-white dark:bg-slate-900/50 px-3.5 py-2.5 text-[11px] text-slate-600 dark:text-slate-300 leading-relaxed"
      >
        <span class="font-semibold text-slate-700 dark:text-slate-200">当前构建摘要：</span>
        {{ data.version_summary }}
      </div>

      <!-- 在线更新成功后的提示 -->
      <div
        v-if="applyResult?.ok"
        class="rounded-xl border border-emerald-300 dark:border-emerald-500/40 bg-emerald-50 dark:bg-emerald-500/10 p-3.5 text-xs text-emerald-900 dark:text-emerald-200 space-y-1.5"
      >
        <div class="font-semibold">
          更新完成：本次实际更新 {{ applyResult.updated_count }} 个文件
          <span v-if="typeof applyResult.unchanged_count === 'number'">
            （跳过 {{ applyResult.unchanged_count }} 个未改动文件，保留 {{ applyResult.skipped_count }} 项本地数据/配置）
          </span>
          <span v-else>
            （已保留 data / config.yaml / .venv 共 {{ applyResult.skipped_count }} 项）
          </span>
        </div>
        <div
          v-if="restarting || restartStatusText"
          class="flex items-center gap-2 font-medium text-brand-700 dark:text-brand-300"
        >
          <RefreshCw v-if="restarting" class="w-3.5 h-3.5 animate-spin shrink-0" />
          <span>{{ restartStatusText }}</span>
        </div>
        <div v-else>
          请重新启动网关服务使新版代码完全生效。
        </div>
        <div v-if="applyResult.extension_updated" class="text-amber-700 dark:text-amber-300 font-medium">
          提示：本次更新包含浏览器扩展实际变动
          <span v-if="applyResult.extension_changed_files?.length" class="font-mono text-[11px]">
            （{{ applyResult.extension_changed_files.slice(0, 4).join(', ') }}）
          </span>
          ，请在浏览器扩展管理页点击刷新扩展。
        </div>
        <div v-if="applyResult.deps_updated" class="text-amber-700 dark:text-amber-300 font-medium">
          提示：本次更新包含 Python 依赖清单实际调整，如重启后报缺包可运行一次 install.bat 补齐。
        </div>
        <div v-if="applyResult.failed_files?.length" class="text-rose-700 dark:text-rose-300">
          有 {{ applyResult.failed_files.length }} 个文件因占用未能覆盖（可关闭服务后使用启动菜单「10 检查更新」重试）：{{ applyResult.failed_files.join(', ') }}
        </div>
      </div>

      <!-- 更新记录列表 -->
      <div v-if="displayCommits.length > 0" class="space-y-2">
        <div class="flex items-center justify-between text-xs font-semibold text-slate-800 dark:text-slate-200">
          <span class="inline-flex items-center gap-1.5">
            <GitCommitHorizontal class="w-4 h-4 text-brand-600 dark:text-brand-400" />
            <span>{{ data?.has_update ? `本次待更新内容（${displayCommits.length} 条提交）` : `最近上游更新记录（${displayCommits.length} 条）` }}</span>
          </span>
        </div>

        <div class="max-h-56 overflow-y-auto rounded-xl border border-slate-200 dark:border-slate-700/80 divide-y divide-slate-100 dark:divide-slate-800 bg-white dark:bg-slate-900/40">
          <div
            v-for="commit in displayCommits"
            :key="commit.sha + commit.date"
            class="px-3.5 py-2.5 space-y-1"
          >
            <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
              <span class="font-mono font-semibold text-brand-600 dark:text-brand-400 bg-brand-50 dark:bg-brand-500/15 px-1.5 py-0.5 rounded">
                {{ commit.sha }}
              </span>
              <span class="text-slate-400 dark:text-slate-500 font-mono">{{ commit.date || '' }}</span>
            </div>
            <div class="text-xs text-slate-800 dark:text-slate-200 whitespace-pre-wrap break-words leading-relaxed">
              {{ commit.message }}
            </div>
          </div>
        </div>
      </div>

      <!-- 变更文件明细（可展开） -->
      <div v-if="data?.changed_files && data.changed_files.length > 0" class="space-y-1.5">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-slate-300 hover:text-brand-600 dark:hover:text-brand-400 cursor-pointer"
          @click="showFiles = !showFiles"
        >
          <FileCode2 class="w-3.5 h-3.5" />
          <span>涉及变更文件（{{ data.changed_files.length }} 个）</span>
          <ChevronUp v-if="showFiles" class="w-3.5 h-3.5" />
          <ChevronDown v-else class="w-3.5 h-3.5" />
        </button>

        <div
          v-if="showFiles"
          class="max-h-40 overflow-y-auto rounded-xl border border-slate-200 dark:border-slate-700/80 bg-slate-50/70 dark:bg-slate-900/40 p-2.5 space-y-1 text-[11px]"
        >
          <div
            v-for="f in data.changed_files"
            :key="f.filename"
            class="flex items-center gap-2 font-mono"
          >
            <span
              :class="['px-1.5 py-0.5 rounded text-[10px] font-sans font-semibold shrink-0', fileStatusMeta(f.status).cls]"
            >
              {{ fileStatusMeta(f.status).label }}
            </span>
            <span class="text-slate-700 dark:text-slate-300 break-all">{{ f.filename }}</span>
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="w-full flex flex-wrap items-center justify-between gap-2">
        <a
          :href="repoUrl"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex items-center gap-1 text-xs font-medium text-slate-500 dark:text-slate-400 hover:text-brand-600 dark:hover:text-brand-400"
        >
          <ExternalLink class="w-3.5 h-3.5" />
          <span>{{ isReleaseMode ? '查看 GitHub Releases' : '查看 GitHub 提交记录' }}</span>
        </a>

        <div class="flex items-center gap-2">
          <Button variant="outline" size="sm" :loading="loading" :disabled="applying || restarting" @click="runCheck()">
            <RefreshCw class="w-3.5 h-3.5" />
            <span>重新检查</span>
          </Button>
          <Button
            v-if="data?.ok && data.has_update"
            variant="primary"
            size="sm"
            :loading="applying || restarting"
            @click="handleApplyUpdate"
          >
            <Download class="w-3.5 h-3.5" />
            <span>{{ actionButtonText }}</span>
          </Button>
          <Button
            v-else-if="data?.ok"
            variant="outline"
            size="sm"
            :loading="applying || restarting"
            title="即使版本号相同，也可强制重新下载并同步当前通道最新压缩包"
            @click="handleApplyUpdate"
          >
            <Download class="w-3.5 h-3.5" />
            <span>{{ restarting ? '正在自动重启...' : '强制重新同步' }}</span>
          </Button>
        </div>
      </div>
    </template>
  </Modal>
</template>
