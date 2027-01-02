import { computed, ref } from 'vue'
import { defineStore } from 'pinia'

export type ThemePreference = 'light' | 'dark' | 'system'

const STORAGE_KEY = 'aistudio_theme'

function readStoredPreference(): ThemePreference {
  if (typeof window === 'undefined') return 'light'
  const raw = window.localStorage.getItem(STORAGE_KEY)
  if (raw === 'light' || raw === 'dark' || raw === 'system') return raw
  return 'light'
}

export const useThemeStore = defineStore('theme', () => {
  const preference = ref<ThemePreference>(readStoredPreference())
  const systemDark = ref(
    typeof window !== 'undefined' &&
      window.matchMedia?.('(prefers-color-scheme: dark)').matches,
  )

  const isDark = computed(() =>
    preference.value === 'system' ? systemDark.value : preference.value === 'dark',
  )

  let mediaListenerAttached = false

  function applyDomTheme() {
    if (typeof document === 'undefined') return
    const dark = isDark.value
    const root = document.documentElement
    root.classList.toggle('dark', dark)
    root.dataset.theme = dark ? 'dark' : 'light'
    root.style.colorScheme = dark ? 'dark' : 'light'
  }

  function setTheme(next: ThemePreference) {
    preference.value = next
    if (typeof window !== 'undefined') {
      window.localStorage.setItem(STORAGE_KEY, next)
    }
    applyDomTheme()
  }

  function toggleTheme() {
    setTheme(isDark.value ? 'light' : 'dark')
  }

  function initTheme() {
    if (typeof window !== 'undefined' && !mediaListenerAttached && window.matchMedia) {
      const mql = window.matchMedia('(prefers-color-scheme: dark)')
      systemDark.value = mql.matches
      mql.addEventListener('change', (e) => {
        systemDark.value = e.matches
        if (preference.value === 'system') {
          applyDomTheme()
        }
      })
      mediaListenerAttached = true
    }
    applyDomTheme()
  }

  return {
    preference,
    isDark,
    setTheme,
    toggleTheme,
    initTheme,
  }
})
