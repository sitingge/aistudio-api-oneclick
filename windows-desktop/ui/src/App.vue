<script setup lang="ts">
import AppLayout from '@/components/layout/AppLayout.vue'
</script>

<template>
  <div class="min-h-screen text-slate-900 dark:text-slate-100 transition-colors duration-200">
    <AppLayout>
      <router-view />
    </AppLayout>
  </div>
</template>
