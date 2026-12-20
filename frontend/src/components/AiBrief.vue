<script setup>
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import AiPoints from './AiPoints.vue'

const props = defineProps({ flash: Boolean, points: { type: Array, required: true }, brief: { type: Object, default: null } })
const { t } = useI18n()
const themes = computed(() => (props.brief?.themes || []).map(th => ({ ...th, points: props.points.filter(p => p.theme === th.name) })))
</script>

<template>
  <!-- AI 简报：今日总览 + 各主题（脉络 + 每件事）；旧的一期没有主题，只有今日要点 -->
  <template v-if="brief">
    <section v-if="brief.overview" class="over">
      <h2>{{ t('issue.overview') }}</h2>
      <p>{{ brief.overview }}</p>
    </section>
    <section v-for="th in themes" :key="th.name" class="theme">
      <h2>{{ th.name }}</h2>
      <p v-if="th.insight" class="insight">{{ th.insight }}</p>
      <AiPoints :points="th.points" />
    </section>
  </template>
  <section v-else class="theme">
    <h2>{{ t(flash ? 'kind.flash' : 'issue.points') }}</h2>
    <AiPoints :points="points" />
  </section>
</template>

<style scoped>
h2 { margin: 0 0 10px; font-size: 22px; line-height: 1.3; }
.over, .theme { padding: 22px 0; border-bottom: 1px solid var(--rule); }
.over p { margin: 0; max-width: 44em; font: 400 18px/1.8 var(--serif); }
.insight { margin: 0 0 18px; max-width: 46em; font-size: 15.5px; line-height: 1.75; color: var(--muted); }
</style>
