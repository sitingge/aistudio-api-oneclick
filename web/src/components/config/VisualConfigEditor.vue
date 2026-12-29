<script setup lang="ts">
import { ref, watch, computed } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import YAML from 'yaml'
import type {
  ParsedConfigYaml,
  ModelProfileItem,
  ModelOverrideMap,
  TierQuotasConfig,
  PaidModelRulesConfig,
  RotatorConfig,
} from './types.ts'
import ProfileCard from './ProfileCard.vue'
import ModelOverrideCard from './ModelOverrideCard.vue'
import TierQuotasEditor from './TierQuotasEditor.vue'
import PaidModelRulesEditor from './PaidModelRulesEditor.vue'
import RotatorConfigEditor from './RotatorConfigEditor.vue'
import SchemaDictionaryModal from './SchemaDictionaryModal.vue'
import ConfigSwitch from './ConfigSwitch.vue'
import FieldHelpTip from './FieldHelpTip.vue'
import Button from '@/components/ui/Button.vue'
import { systemApi } from '@/api/system.ts'
import { ApiError } from '@/api/client.ts'
import { useToastStore } from '@/stores/toast.ts'
import {
  FileCode,
  SlidersHorizontal,
  Save,
  Plus,
  RotateCcw,
  Layers,
  AlertCircle,
  BookOpen,
  Search,
  Gauge,
  ShieldCheck,
  Repeat,
} from 'lucide-vue-next'

const props = defineProps<{
  initialYaml?: string
  initialHash?: string
}>()

const emit = defineEmits<{
  saved: []
  reload: []
}>()

const toast = useToastStore()

type EditorTab = 'quotas' | 'paid' | 'rotator' | 'models' | 'yaml'

const activeTab = ref<EditorTab>('quotas')
const rawYaml = ref(props.initialYaml || '')
const lastAppliedInitialYaml = ref<string | undefined>(undefined)
const parsedConfig = ref<ParsedConfigYaml>({})
const yamlParseError = ref<string | null>(null)
const visualDirty = ref(false)
const conflictMessage = ref<string | null>(null)
const saving = ref(false)
const resetting = ref(false)
const dictModalOpen = ref(false)
const filterKeyword = ref('')
const dirtySections = ref<Set<string>>(new Set())

const filteredProfilesWithIndex = computed(() => {
  const rawProfiles = parsedConfig.value.model_defaults?.profiles
  const list = Array.isArray(rawProfiles) ? rawProfiles : []
  const kw = filterKeyword.value.trim().toLowerCase()
  return list
    .map((rawProfile, originalIndex) => {
      const profile: ModelProfileItem =
        rawProfile && typeof rawProfile === 'object' ? rawProfile : { name: '' }
      return { profile, originalIndex }
    })
    .filter(({ profile }) => {
      if (!kw) return true
      const nameStr = typeof profile.name === 'string' ? profile.name : String(profile.name ?? '')
      const inName = nameStr.toLowerCase().includes(kw)
      const contains = Array.isArray(profile.match?.contains) ? profile.match.contains : []
      const prefixes = Array.isArray(profile.match?.prefixes) ? profile.match.prefixes : []
      const exact = Array.isArray(profile.match?.exact) ? profile.match.exact : []
      const inContains = contains.some((c) => String(c ?? '').toLowerCase().includes(kw))
      const inPrefix = prefixes.some((p) => String(p ?? '').toLowerCase().includes(kw))
      const inExact = exact.some((e) => String(e ?? '').toLowerCase().includes(kw))
      return inName || inContains || inPrefix || inExact
    })
})

const allModelKeys = computed(() => {
  const rawModels = parsedConfig.value.model_defaults?.models
  const allModels =
    rawModels && typeof rawModels === 'object' && !Array.isArray(rawModels) ? rawModels : {}
  return Object.keys(allModels)
})

const filteredModels = computed(() => {
  const rawModels = parsedConfig.value.model_defaults?.models
  const allModels =
    rawModels && typeof rawModels === 'object' && !Array.isArray(rawModels) ? rawModels : {}
  const kw = filterKeyword.value.trim().toLowerCase()
  const result: ModelOverrideMap = {}
  for (const [key, val] of Object.entries(allModels)) {
    if (!kw || key.toLowerCase().includes(kw)) {
      result[key] = val && typeof val === 'object' ? val : {}
    }
  }
  return result
})

function parseYamlToState(content: string): boolean {
  try {
    const doc = YAML.parse(content) || {}
    if (typeof doc !== 'object' || doc === null || Array.isArray(doc)) {
      throw new Error('YAML 顶层必须是字典结构')
    }
    parsedConfig.value = doc as ParsedConfigYaml
    yamlParseError.value = null
    return true
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : 'YAML 解析失败'
    yamlParseError.value = msg
    return false
  }
}

function syncStateToYaml(): string {
  // 原文件语法损坏时绝不用空对象覆盖源码！
  if (yamlParseError.value) {
    return rawYaml.value
  }
  // 未做过可视化改动时直接保留原文（完整保留全部 YAML 注释与排版）
  if (!visualDirty.value) {
    return rawYaml.value
  }
  try {
    // 使用 YAML AST (parseDocument) 仅回写被修改过的顶层区块，最大程度保留原文件注释
    const doc = YAML.parseDocument(rawYaml.value || '')
    if (!doc.errors.length && doc.contents && YAML.isMap(doc.contents)) {
      const sectionsToSync = dirtySections.value.size
        ? Array.from(dirtySections.value)
        : ['tier_quotas', 'paid_model_rules', 'rotator', 'model_defaults']
      for (const sec of sectionsToSync) {
        const val = (parsedConfig.value as Record<string, unknown>)[sec]
        if (val !== undefined) {
          doc.set(sec, val)
        }
      }
      const dumped = doc.toString({ indent: 2 })
      rawYaml.value = dumped
      visualDirty.value = false
      dirtySections.value.clear()
      return dumped
    }
    const dumped = YAML.stringify(parsedConfig.value, {
      indent: 2,
    })
    rawYaml.value = dumped
    visualDirty.value = false
    dirtySections.value.clear()
    return dumped
  } catch (err) {
    console.error('序列化 YAML 失败:', err)
    return rawYaml.value
  }
}

watch(
  () => props.initialYaml,
  (val) => {
    if (val === undefined) return
    const isInitialLoad = lastAppliedInitialYaml.value === undefined
    if (!isInitialLoad) {
      if (val === lastAppliedInitialYaml.value) return
      // 若用户存在未保存草稿或尚未解决的冲突，绝不静默冲毁正在编辑的内容
      if (conflictMessage.value || visualDirty.value || hasUnsavedChanges.value) {
        if (!conflictMessage.value) {
          conflictMessage.value =
            '检测到后端 config.yaml 已被其他操作更新；您的未保存草稿已安全保留，请选择「放弃修改并拉取最新」或「强制用当前草稿覆盖保存」。'
        }
        return
      }
    }
    rawYaml.value = val
    lastAppliedInitialYaml.value = val
    visualDirty.value = false
    dirtySections.value.clear()
    const ok = parseYamlToState(val)
    if (!ok) {
      // 配置文件写坏时自动切到 YAML 源码页方便直接修复，绝不让可视化表单把空对象覆盖回去
      activeTab.value = 'yaml'
    }
  },
  { immediate: true },
)

function switchTab(tab: EditorTab) {
  if (tab === activeTab.value) return
  if (tab === 'yaml') {
    if (!yamlParseError.value && visualDirty.value) {
      syncStateToYaml()
    }
  } else if (activeTab.value === 'yaml') {
    const ok = parseYamlToState(rawYaml.value)
    if (!ok) {
      toast.error('当前 YAML 语法有误，无法切换至可视化视图: ' + yamlParseError.value)
      return
    }
    visualDirty.value = false
    dirtySections.value.clear()
  }
  activeTab.value = tab
}

function markVisualDirty(section: string) {
  visualDirty.value = true
  dirtySections.value.add(section)
}

function handleAddProfile() {
  const currentProfiles = Array.isArray(parsedConfig.value.model_defaults?.profiles)
    ? parsedConfig.value.model_defaults!.profiles!
    : []
  const newProfile: ModelProfileItem = {
    name: `profile_${currentProfiles.length + 1}`,
    match: {
      prefixes: ['gemini-'],
    },
    safety_settings: {
      Harassment: 5,
      Hate: 5,
      'Sexually Explicit': 5,
      'Dangerous Content': 5,
    },
    drop_unsupported_params: true,
  }
  const nextModelDefaults = {
    ...(parsedConfig.value.model_defaults || {}),
    profiles: [...currentProfiles, newProfile],
  }
  parsedConfig.value = {
    ...parsedConfig.value,
    model_defaults: nextModelDefaults,
  }
  markVisualDirty('model_defaults')
}

function updateProfile(index: number, updated: ModelProfileItem) {
  const currentProfiles = [...(parsedConfig.value.model_defaults?.profiles || [])]
  currentProfiles[index] = updated
  const nextModelDefaults = {
    ...(parsedConfig.value.model_defaults || {}),
    profiles: currentProfiles,
  }
  parsedConfig.value = {
    ...parsedConfig.value,
    model_defaults: nextModelDefaults,
  }
  markVisualDirty('model_defaults')
}

function deleteProfile(index: number) {
  const currentProfiles = [...(parsedConfig.value.model_defaults?.profiles || [])]
  currentProfiles.splice(index, 1)
  const nextModelDefaults = {
    ...(parsedConfig.value.model_defaults || {}),
    profiles: currentProfiles,
  }
  parsedConfig.value = {
    ...parsedConfig.value,
    model_defaults: nextModelDefaults,
  }
  markVisualDirty('model_defaults')
}

function handleSelectExistingModel(modelKey: string) {
  if (filterKeyword.value.trim()) {
    filterKeyword.value = ''
  }
  toast.info(`模型 "${modelKey}" 已存在覆盖配置，已为您定位展开，未覆盖原有规则`)
}

function updateModelsOverride(updatedSubset: ModelOverrideMap) {
  // 若当前开启了筛选关键词，只更新/增删可见子集中的键，完整保留被筛选隐藏的其他模型规则！
  const existingAll =
    parsedConfig.value.model_defaults?.models &&
    typeof parsedConfig.value.model_defaults.models === 'object' &&
    !Array.isArray(parsedConfig.value.model_defaults.models)
      ? parsedConfig.value.model_defaults.models
      : {}
  let mergedModels: ModelOverrideMap
  if (filterKeyword.value.trim()) {
    const visibleBefore = new Set(Object.keys(filteredModels.value))
    mergedModels = {}
    for (const [k, v] of Object.entries(existingAll)) {
      if (!visibleBefore.has(k)) {
        mergedModels[k] = v
      }
    }
    for (const [k, v] of Object.entries(updatedSubset || {})) {
      // 纵深防御：若隐藏的完整字典中已存在同名模型，禁止用新建空对象覆写它
      if (!visibleBefore.has(k) && k in existingAll) {
        continue
      }
      mergedModels[k] = v
    }
  } else {
    mergedModels = updatedSubset
  }
  const nextModelDefaults = {
    ...(parsedConfig.value.model_defaults || {}),
    models: mergedModels,
  }
  parsedConfig.value = {
    ...parsedConfig.value,
    model_defaults: nextModelDefaults,
  }
  markVisualDirty('model_defaults')
}

function updateGlobalDropUnsupported(val: boolean) {
  const nextModelDefaults = {
    ...(parsedConfig.value.model_defaults || {}),
    drop_unsupported_params: val,
  }
  parsedConfig.value = {
    ...parsedConfig.value,
    model_defaults: nextModelDefaults,
  }
  markVisualDirty('model_defaults')
}
function updateTierQuotas(val: TierQuotasConfig) {
  parsedConfig.value = {
    ...parsedConfig.value,
    tier_quotas: val,
  }
  markVisualDirty('tier_quotas')
}

function updatePaidModelRules(val: PaidModelRulesConfig) {
  parsedConfig.value = {
    ...parsedConfig.value,
    paid_model_rules: val,
  }
  markVisualDirty('paid_model_rules')
}

function updateRotator(val: RotatorConfig) {
  parsedConfig.value = {
    ...parsedConfig.value,
    rotator: val,
  }
  markVisualDirty('rotator')
}

const availableQuotaTiers = computed(() => {
  const keys = Object.keys(parsedConfig.value.tier_quotas || {}).filter((k) => k !== 'overrides')
  return keys.length ? keys : ['Free', 'Plus', 'Pro', 'Ultra', 'Ultra_20X']
})

async function handleResetDefaults() {
  if (yamlParseError.value) {
    toast.error('当前 config.yaml 存在语法错误，请先在「YAML 源码」中修复后再恢复默认')
    activeTab.value = 'yaml'
    return
  }
  const sectionLabelMap: Record<EditorTab, string> = {
    quotas: '订阅每日额度 (tier_quotas)',
    paid: '付费准入规则 (paid_model_rules)',
    rotator: '调度策略 (rotator)',
    models: '模型默认规则 (model_defaults)',
    yaml: '全部核心配置（保留 API Keys 与 WAA 节点）',
  }
  if (!confirm(`确定要将「${sectionLabelMap[activeTab.value]}」恢复为系统默认推荐配置吗？`)) {
    return
  }

  resetting.value = true
  try {
    const defaults = await systemApi.getConfigDefaults()
    const nextDoc: ParsedConfigYaml = { ...parsedConfig.value }
    if (activeTab.value === 'quotas' && defaults.tier_quotas) {
      nextDoc.tier_quotas = defaults.tier_quotas
      markVisualDirty('tier_quotas')
    } else if (activeTab.value === 'paid' && defaults.paid_model_rules) {
      nextDoc.paid_model_rules = defaults.paid_model_rules
      markVisualDirty('paid_model_rules')
    } else if (activeTab.value === 'rotator' && defaults.rotator) {
      nextDoc.rotator = defaults.rotator
      markVisualDirty('rotator')
    } else if (activeTab.value === 'models' && defaults.model_defaults) {
      nextDoc.model_defaults = defaults.model_defaults
      markVisualDirty('model_defaults')
    } else {
      if (defaults.tier_quotas) {
        nextDoc.tier_quotas = defaults.tier_quotas
        markVisualDirty('tier_quotas')
      }
      if (defaults.paid_model_rules) {
        nextDoc.paid_model_rules = defaults.paid_model_rules
        markVisualDirty('paid_model_rules')
      }
      if (defaults.rotator) {
        nextDoc.rotator = defaults.rotator
        markVisualDirty('rotator')
      }
      if (defaults.model_defaults) {
        nextDoc.model_defaults = defaults.model_defaults
        markVisualDirty('model_defaults')
      }
    }
    parsedConfig.value = nextDoc
    syncStateToYaml()
    toast.info(`已载入「${sectionLabelMap[activeTab.value]}」默认配置，请点击右上角「保存并热重载」使其生效`)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '获取系统默认配置失败'
    toast.error(msg)
  } finally {
    resetting.value = false
  }
}

async function handleSave(forceOverwrite = false) {
  if (activeTab.value !== 'yaml' && yamlParseError.value) {
    toast.error('当前 config.yaml 存在语法错误，已阻止保存以防清空文件，请先在「YAML 源码」修复语法。')
    activeTab.value = 'yaml'
    return
  }
  saving.value = true
  let contentToSave = rawYaml.value
  if (activeTab.value !== 'yaml') {
    contentToSave = syncStateToYaml()
  } else {
    const ok = parseYamlToState(rawYaml.value)
    if (!ok) {
      toast.error('YAML 格式错误: ' + yamlParseError.value)
      saving.value = false
      return
    }
  }

  try {
    await systemApi.updateConfigYaml(contentToSave, forceOverwrite ? undefined : props.initialHash)
    conflictMessage.value = null
    visualDirty.value = false
    dirtySections.value.clear()
    toast.success('配置已成功保存并完成热重载！')
    emit('saved')
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '保存配置失败'
    const isConflict =
      (err instanceof ApiError && err.status === 409) ||
      msg.includes('已被其他操作更新') ||
      msg.includes('409')
    if (isConflict) {
      // 保留用户的未保存草稿，不自动 reload 覆盖！让用户自主选择覆盖保存或放弃草稿并刷新
      conflictMessage.value = msg
      toast.error('保存冲突：配置已被其他操作更新，您的修改已保留在编辑器中，请选择处理方式')
    } else {
      toast.error(msg)
    }
  } finally {
    saving.value = false
  }
}

function handleDiscardAndReload() {
  conflictMessage.value = null
  visualDirty.value = false
  dirtySections.value.clear()
  lastAppliedInitialYaml.value = undefined
  if (props.initialYaml !== undefined) {
    rawYaml.value = props.initialYaml
    lastAppliedInitialYaml.value = props.initialYaml
    parseYamlToState(props.initialYaml)
  }
  emit('reload')
}
function handleYamlKeydown(e: KeyboardEvent) {
  if (e.key === 'Tab') {
    e.preventDefault()
    const target = e.target as HTMLTextAreaElement
    const start = target.selectionStart
    const end = target.selectionEnd
    const val = rawYaml.value
    rawYaml.value = val.substring(0, start) + '  ' + val.substring(end)
    requestAnimationFrame(() => {
      target.selectionStart = target.selectionEnd = start + 2
    })
  }
}

const normalizedInitialYaml = computed(() => {
  if (!props.initialYaml) return ''
  try {
    const doc = YAML.parse(props.initialYaml) || {}
    return YAML.stringify(doc, { indent: 2 }).trim()
  } catch {
    return props.initialYaml.trim()
  }
})

const hasUnsavedChanges = computed(() => {
  if (!props.initialYaml) return false
  if (activeTab.value === 'yaml') {
    try {
      const doc = YAML.parse(rawYaml.value) || {}
      return YAML.stringify(doc, { indent: 2 }).trim() !== normalizedInitialYaml.value
    } catch {
      return rawYaml.value.trim() !== props.initialYaml.trim()
    }
  }
  try {
    return YAML.stringify(parsedConfig.value, { indent: 2 }).trim() !== normalizedInitialYaml.value
  } catch {
    return false
  }
})

onBeforeRouteLeave((_to, _from, next) => {
  if (hasUnsavedChanges.value) {
    if (confirm('当前配置有未保存的修改，离开本页将丢失修改，确定离开吗？')) {
      next()
    } else {
      next(false)
    }
  } else {
    next()
  }
})
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl p-6 shadow-xs space-y-5">
    <!-- Header & Mode Switcher -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-gray-100 pb-5">
      <div>
        <div class="flex items-center gap-2">
          <SlidersHorizontal class="w-4 h-4 text-brand-600" />
          <h3 class="font-bold text-gray-900 text-sm">
            调度、额度与模型规则配置 (config.yaml)
          </h3>
        </div>
      </div>

      <!-- Controls & Actions -->
      <div class="flex items-center gap-2 flex-wrap">
        <Button
          variant="secondary"
          size="sm"
          title="查看所有配置项详细规范与推荐说明"
          @click="dictModalOpen = true"
        >
          <BookOpen class="w-3.5 h-3.5 text-brand-600" />
          <span>参数规范字典</span>
        </Button>

        <!-- Tab Pill Toggle -->
        <div class="flex items-center bg-gray-100 p-1 rounded-xl text-xs font-medium flex-wrap gap-0.5">
          <button
            type="button"
            class="px-2.5 py-1.5 rounded-lg transition-all flex items-center gap-1.5 cursor-pointer"
            :class="activeTab === 'quotas' ? 'bg-white text-brand-700 shadow-2xs font-semibold' : 'text-gray-600 hover:text-gray-900'"
            @click="switchTab('quotas')"
          >
            <Gauge class="w-3.5 h-3.5" />
            <span>订阅额度</span>
          </button>
          <button
            type="button"
            class="px-2.5 py-1.5 rounded-lg transition-all flex items-center gap-1.5 cursor-pointer"
            :class="activeTab === 'paid' ? 'bg-white text-brand-700 shadow-2xs font-semibold' : 'text-gray-600 hover:text-gray-900'"
            @click="switchTab('paid')"
          >
            <ShieldCheck class="w-3.5 h-3.5" />
            <span>付费准入</span>
          </button>
          <button
            type="button"
            class="px-2.5 py-1.5 rounded-lg transition-all flex items-center gap-1.5 cursor-pointer"
            :class="activeTab === 'rotator' ? 'bg-white text-brand-700 shadow-2xs font-semibold' : 'text-gray-600 hover:text-gray-900'"
            @click="switchTab('rotator')"
          >
            <Repeat class="w-3.5 h-3.5" />
            <span>调度策略</span>
          </button>
          <button
            type="button"
            class="px-2.5 py-1.5 rounded-lg transition-all flex items-center gap-1.5 cursor-pointer"
            :class="activeTab === 'models' ? 'bg-white text-brand-700 shadow-2xs font-semibold' : 'text-gray-600 hover:text-gray-900'"
            @click="switchTab('models')"
          >
            <SlidersHorizontal class="w-3.5 h-3.5" />
            <span>模型规则</span>
          </button>
          <button
            type="button"
            class="px-2.5 py-1.5 rounded-lg transition-all flex items-center gap-1.5 cursor-pointer"
            :class="activeTab === 'yaml' ? 'bg-white text-brand-700 shadow-2xs font-semibold' : 'text-gray-600 hover:text-gray-900'"
            @click="switchTab('yaml')"
          >
            <FileCode class="w-3.5 h-3.5" />
            <span>YAML 源码</span>
          </button>
        </div>

        <Button
          variant="ghost"
          size="sm"
          :loading="resetting"
          title="恢复当前标签页为官方推荐配置"
          @click="handleResetDefaults"
        >
          <RotateCcw class="w-3.5 h-3.5" />
          <span class="hidden md:inline">恢复默认</span>
        </Button>

        <Button
          variant="primary"
          size="sm"
          :loading="saving"
          :disabled="Boolean(yamlParseError && activeTab !== 'yaml')"
          @click="handleSave(false)"
        >
          <Save class="w-3.5 h-3.5" />
          <span>保存并热重载</span>
        </Button>
      </div>
    </div>

    <!-- Search Filter Bar in Quotas / Models Mode -->
    <div
      v-if="activeTab === 'models' || activeTab === 'quotas'"
      class="relative"
    >
      <Search class="w-4 h-4 text-gray-400 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none" />
      <input
        v-model="filterKeyword"
        type="text"
        :placeholder="activeTab === 'quotas' ? '筛选额度规则或模型覆盖（如：hydrogen、argon、flash）...' : '在下方快速筛选规则组或模型名称（如：image、gemini、gemma）...'"
        class="w-full pl-10 pr-4 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 font-mono transition-all"
      >
    </div>

    <!-- 409 Conflict Banner (preserves unsaved draft!) -->
    <div
      v-if="conflictMessage"
      class="p-3.5 bg-amber-50 border border-amber-300 rounded-xl text-xs text-amber-900 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
    >
      <div class="flex items-start gap-2.5">
        <AlertCircle class="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
        <div>
          <div class="font-semibold">
            配置版本冲突（您的未保存修改已安全保留）
          </div>
          <div class="mt-0.5 text-[11px]">
            {{ conflictMessage }}
          </div>
        </div>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <Button
          variant="outline"
          size="sm"
          @click="handleDiscardAndReload"
        >
          放弃修改并拉取最新
        </Button>
        <Button
          variant="primary"
          size="sm"
          :loading="saving"
          @click="handleSave(true)"
        >
          强制用当前草稿覆盖保存
        </Button>
      </div>
    </div>

    <!-- Error Banner if YAML is invalid -->
    <div
      v-if="yamlParseError"
      class="p-3.5 bg-rose-50 border border-rose-200 rounded-xl text-xs text-rose-800 flex items-start gap-2.5"
    >
      <AlertCircle class="w-4 h-4 text-rose-600 shrink-0 mt-0.5" />
      <div>
        <div class="font-semibold">
          YAML 语法解析错误
        </div>
        <div class="mt-0.5 font-mono text-[11px]">
          {{ yamlParseError }}
        </div>
      </div>
    </div>

    <!-- Mode 1: Tier Quotas Editor -->
    <TierQuotasEditor
      v-if="activeTab === 'quotas'"
      :tier-quotas="parsedConfig.tier_quotas || {}"
      :filter-keyword="filterKeyword"
      @update:tier-quotas="updateTierQuotas"
    />

    <!-- Mode 2: Paid Model Access Rules Editor -->
    <PaidModelRulesEditor
      v-else-if="activeTab === 'paid'"
      :rules="parsedConfig.paid_model_rules || {}"
      :available-tiers="availableQuotaTiers"
      @update:rules="updatePaidModelRules"
    />

    <!-- Mode 3: Rotator Strategy Editor -->
    <RotatorConfigEditor
      v-else-if="activeTab === 'rotator'"
      :rotator="parsedConfig.rotator || {}"
      @update:rotator="updateRotator"
    />

    <!-- Mode 4: Model Defaults Visual Form Editor -->
    <div
      v-else-if="activeTab === 'models'"
      class="space-y-6"
    >
      <!-- Global Drop Unsupported Params Switch -->
      <div class="p-4 bg-gray-50/80 border border-gray-200/80 rounded-2xl flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <div class="text-xs font-bold text-gray-900 flex items-center gap-1.5">
            <span>全局丢弃不支持参数 (drop_unsupported_params)</span>
            <span class="text-[10px] text-brand-700 bg-brand-50 px-1.5 py-0.5 rounded font-mono border border-brand-200/60 font-semibold">全局默认</span>
            <FieldHelpTip schema-key="system.drop_unsupported_params" />
          </div>
          <p class="text-[11px] text-gray-400 mt-0.5">
            自动过滤下游客户端传入的未知安全类别（如 HARM_CATEGORY_CIVIC_INTEGRITY）或模型不支持的工具，避免 400 报错阻断
          </p>
        </div>
        <div class="shrink-0">
          <ConfigSwitch
            :model-value="Boolean(parsedConfig.model_defaults?.drop_unsupported_params)"
            label="启用全局自动丢弃"
            @update:model-value="updateGlobalDropUnsupported($event)"
          />
        </div>
      </div>

      <!-- Section 1: Model Profiles -->
      <div class="space-y-4">
        <div class="flex items-center justify-between border-b border-gray-100 pb-3">
          <div>
            <h4 class="text-xs font-bold text-gray-900 flex items-center gap-2">
              <Layers class="w-4 h-4 text-brand-600" />
              <span>模型分组规则 (Model Profiles)</span>
            </h4>
          </div>

          <Button
            variant="secondary"
            size="sm"
            @click="handleAddProfile"
          >
            <Plus class="w-3.5 h-3.5" />
            <span>添加规则组</span>
          </Button>
        </div>

        <div
          v-if="filteredProfilesWithIndex.length"
          class="space-y-4"
        >
          <ProfileCard
            v-for="item in filteredProfilesWithIndex"
            :key="item.originalIndex"
            :profile="item.profile"
            :index="item.originalIndex"
            @update:profile="updateProfile(item.originalIndex, $event)"
            @delete="deleteProfile(item.originalIndex)"
          />
        </div>
        <div
          v-else-if="filterKeyword.trim()"
          class="p-6 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl"
        >
          未找到匹配 "{{ filterKeyword }}" 的模型分组规则
        </div>
        <div
          v-else
          class="p-8 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl"
        >
          未配置任何模型分组规则。点击上方按钮添加规则。
        </div>
      </div>

      <!-- Section 2: Specific Model Overrides -->
      <ModelOverrideCard
        :models="filteredModels"
        :all-model-keys="allModelKeys"
        @update:models="updateModelsOverride"
        @select-existing="handleSelectExistingModel"
      />
    </div>

    <!-- Mode 2: Raw YAML Code Editor -->
    <div
      v-else
      class="space-y-2"
    >
      <div class="flex items-center justify-between text-xs text-gray-400 font-mono">
        <span>config.yaml 直接编辑</span>
        <span>保存后自动热重载，无需重启进程</span>
      </div>
      <textarea
        v-model="rawYaml"
        rows="22"
        spellcheck="false"
        placeholder="正在加载 config.yaml..."
        class="w-full p-4 font-mono text-xs bg-gray-900 text-gray-100 rounded-xl outline-none focus:ring-2 focus:ring-brand-500 leading-relaxed shadow-inner border border-gray-800"
        @keydown="handleYamlKeydown"
      />
    </div>

    <!-- Schema Specification Dictionary Modal -->
    <SchemaDictionaryModal v-model="dictModalOpen" />
  </div>
</template>
