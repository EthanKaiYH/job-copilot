<script setup>
import AppIcon from '../shell/AppIcon.vue'

defineProps({
  label: { type: String, default: '正在整理思路…' },
  elapsed: { type: String, default: '' },
  pill: { type: Boolean, default: false },
  showSkeleton: { type: Boolean, default: true },
  compactSkeleton: { type: Boolean, default: false },
})
</script>

<template>
  <div class="thinking-block" :class="{ 'is-compact': compactSkeleton }" role="status" aria-live="polite">
    <div class="thinking-head" :class="{ 'is-pill': pill }">
      <AppIcon name="sparkle" :size="pill ? 14 : 16" class="thinking-sparkle is-live" />
      <span class="thinking-shimmer">{{ label }}</span>
      <span v-if="elapsed" class="thinking-elapsed">{{ elapsed }}</span>
    </div>

    <div v-if="showSkeleton" class="thinking-skeleton" aria-hidden="true">
      <div class="thinking-skel-line is-primary"></div>
      <div class="thinking-skel-line is-secondary"></div>
    </div>
  </div>
</template>
