<script setup>
import { useI18n } from 'vue-i18n'

defineProps({ points: { type: Array, required: true } })
const { t } = useI18n()

function safeUrl(u) {
  return typeof u === 'string' && /^https?:\/\//i.test(u.trim()) ? u.trim() : ''
}
</script>

<template>
  <!-- 今日要点：标题 + 详情 + 影响 + 原文链接；没有标题的是旧的一期，或改用报道原标题的要点 -->
  <ol class="pts">
    <li v-for="(p, i) in points" :key="i">
      <strong v-if="p.title" class="pt">{{ p.title }}</strong>
      <span :class="p.title ? 'px' : 'pt'">{{ p.text }}</span>
      <span v-if="p.why" class="px why"><b>{{ t('issue.why') }}</b>{{ p.why }}</span>
      <span v-if="(p.refs || []).some(r => safeUrl(r.url))" class="refs">
        <template v-for="(r, j) in p.refs" :key="j">
          <a v-if="safeUrl(r.url)" :href="safeUrl(r.url)" target="_blank" rel="noopener noreferrer">{{ !r.title || r.title === (p.title || p.text) ? t('issue.source') : r.title }}</a>
        </template>
      </span>
    </li>
  </ol>
</template>

<style scoped>
.pts { margin: 0; padding-left: 1.6em; display: grid; gap: 20px; max-width: 46em; }
.pts li::marker { color: var(--muted); font-variant-numeric: tabular-nums; }
.pt { display: block; font-weight: 600; font-size: 17px; line-height: 1.5; }
.px { display: block; margin-top: 4px; font-size: 15.5px; line-height: 1.75; }
.why { color: var(--muted); }
.why b { color: var(--ink); font-weight: 600; margin-right: 4px; }
.refs { display: grid; gap: 2px; margin-top: 4px; font-size: 13px; line-height: 1.6; }
.refs a { overflow-wrap: anywhere; justify-self: start; }
</style>
