<script setup>
import { useI18n } from 'vue-i18n'
import { safeUrl } from '../format.js'

defineProps({ broadcast: { type: Object, required: true } })
const { t } = useI18n()
const links = item => item.refs.filter(r => safeUrl(r.url))
const sources = item => item.sources.length ? '[' + item.sources.join(t('broadcast.separator')) + ']' : ''
</script>

<template>
  <div class="broadcast">
    <p v-if="broadcast.opening" class="opening"><b>{{ t('broadcast.opening') }}</b> {{ broadcast.opening }}</p>
    <section v-for="(s, i) in broadcast.sections" :key="i">
      <h2><span aria-hidden="true">{{ s.emoji }}</span> {{ s.title }}</h2>
      <p v-if="s.context" class="context"><b>{{ t('broadcast.context') }}</b> {{ s.context }}</p>
      <ul>
        <li v-for="(f, j) in s.facts" :key="j">{{ f.text }} <small>{{ sources(f) }}</small></li>
      </ul>
      <p v-if="s.analysis" class="note"><b>{{ t('broadcast.analysis') }}</b> {{ s.analysis }}</p>
      <p v-if="s.relevant" class="note relevant"><b>{{ t('broadcast.relevant') }}</b> {{ s.relevant }}</p>
      <a v-for="r in links(s)" :key="r.url" class="ref" :href="safeUrl(r.url)" target="_blank" rel="noopener noreferrer">{{ r.title || t('issue.source') }}</a>
    </section>
    <section v-if="broadcast.others.length">
      <h2>📋 {{ t('broadcast.others') }}</h2>
      <ul>
        <li v-for="(p, i) in broadcast.others" :key="i">
          {{ p.text }} <small>{{ sources(p) }}</small>
          <a v-for="(r, j) in links(p)" :key="r.url" :href="safeUrl(r.url)" :title="r.title" target="_blank" rel="noopener noreferrer">{{ t('issue.source') }} {{ j + 1 }}</a>
        </li>
      </ul>
    </section>
    <section v-if="broadcast.takeaways.length">
      <h2>📌 {{ t('broadcast.changes') }}</h2>
      <ol><li v-for="(line, i) in broadcast.takeaways" :key="i">{{ line }}</li></ol>
    </section>
  </div>
</template>

<style scoped>
.broadcast { max-width: 46em; margin: 0 auto; overflow-wrap: anywhere; }
section, .opening { padding: 22px 0; border-bottom: 1px solid var(--rule); }
.opening { margin: 0; font: 400 18px/1.8 var(--serif); }
h2 { margin: 0 0 12px; font-size: 22px; line-height: 1.4; }
.context { margin: 0 0 10px; color: var(--muted); font-size: 15px; }
ul, ol { margin: 0; padding-left: 1.4em; }
ol:lang(zh) { list-style-type: cjk-ideographic; padding-left: 2em; }
li + li { margin-top: 6px; }
small, li::marker { color: var(--muted); }
.note { margin: 12px 0 0; padding: 10px 14px; background: var(--wash); border-left: 2px solid var(--rule-strong); font-size: 15px; }
.relevant { border-color: var(--brand); }
.relevant b { color: var(--brand); }
b { margin-right: 6px; }
a { font-size: 13px; }
li a { margin-left: 6px; white-space: nowrap; }
.ref { display: block; width: fit-content; margin-top: 6px; }
@media (max-width: 640px) {
  h2 { font-size: 19px; }
  section, .opening { padding: 16px 0; }
  .note { padding: 8px 10px; }
}
</style>
