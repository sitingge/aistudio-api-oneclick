import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import { router } from './router/index.ts'
import { setUnauthorizedHandler } from './api/client.ts'
import { useAuthStore } from './stores/auth.ts'
import { useThemeStore } from './stores/theme.ts'
import './assets/main.css'

const app = createApp(App)
const pinia = createPinia()

app.use(pinia)
useThemeStore(pinia).initTheme()
app.use(router)

let redirectingToLogin = false
setUnauthorizedHandler(() => {
  const authStore = useAuthStore(pinia)
  authStore.logout()
  if (redirectingToLogin) return
  const current = router.currentRoute.value
  if (current.name === 'login' || current.path.startsWith('/login')) return
  redirectingToLogin = true
  const redirect = current.fullPath && current.fullPath !== '/' ? current.fullPath : undefined
  void router
    .replace(redirect ? { name: 'login', query: { redirect } } : { name: 'login' })
    .finally(() => {
      redirectingToLogin = false
    })
})

app.mount('#app')
