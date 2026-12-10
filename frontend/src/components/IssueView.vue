<script setup>
import { AlertTriangle, Search } from '@lucide/vue'
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { hm, longDate, span } from '../format.js'

const props = defineProps({ issue: { type: Object, required: true } })
const { t } = useI18n()

const activeCat = ref('')
const query = ref('')

watch(() => [props.issue?.id, props.issue?.created], () => {
  activeCat.value = ''
  query.value = ''
})

function safeUrl(u) {
  return typeof u === 'string' && /^https?:\/\//i.test(u.trim()) ? u.trim() : ''
}

const filteredSections = computed(() => {
  const secs = props.issue?.sections || []
  const q = query.value.trim().toLowerCase()
  const cat = activeCat.value
  return secs
    .filter(s => !cat || s.category === cat)
    .map(s => {
      if (!q) return s
      const items = (s.items || []).filter(it =>
        (it.title || '').toLowerCase().includes(q)
        || (it.source || '').toLowerCase().includes(q)
        || (it.summary || '').toLowerCase().includes(q)
        || (s.category || '').toLowerCase().includes(q))
      return { ...s, items }
    })
    .filter(s => s.items.length > 0)
})
</script>

<template>
  <!-- 一期的版面：报头 + AI 今日要点 + 分类精选 + 全部报道（含筛选）。首页和「查看全部」只读页共用 -->
  <article class="issue">
    <header class="mast">
      <div class="mast-top">
        <span class="date">{{ longDate(issue.window_end) }}</span>
        <span class="sp" />
        <slot name="tools" />
      </div>
      <h1 class="name">{{ t('app.name') }}</h1>
      <div class="mast-sub">
        <span class="kind">{{ t('kind.' + issue.kind) }}</span>
        <span class="num">{{ t('issue.count', { n: issue.total, c: issue.sections.length }) }}</span>
        <span class="num muted">{{ span(issue.window_start, issue.window_end) }}</span>
        <slot name="status" />
      </div>
    </header>

    <div v-if="!issue.total" class="empty">{{ t('issue.none') }}</div>

    <section v-if="issue.ai_points && issue.ai_points.length" class="points" :aria-label="t('issue.points')">
      <h2>{{ t('issue.points') }}</h2>
      <ol>
        <li v-for="(p, i) in issue.ai_points" :key="i">
          <span>{{ p.text }}</span>
          <template v-for="(r, j) in p.refs" :key="j">
            <a v-if="safeUrl(r.url)" class="ref" :href="safeUrl(r.url)" target="_blank" rel="noopener noreferrer" :title="r.title">{{ t('issue.source') }}</a>
          </template>
        </li>
      </ol>
    </section>
    <p v-else-if="issue.ai_error" class="ai-err" role="note"><AlertTriangle :size="16" aria-hidden="true" />{{ t('issue.aiFailed', { e: issue.ai_error }) }}</p>

    <section v-if="issue.highlights && issue.highlights.some(s => s.items.length)" class="points" :aria-label="t('local.title')">
      <h2>{{ t('local.title') }}</h2>
      <div class="highlight-groups">
        <section v-for="s in issue.highlights" :key="s.category">
          <h3>{{ s.category }}</h3>
          <p v-if="issue.ai_categories && issue.ai_categories[s.category]" class="cat-sum">{{ issue.ai_categories[s.category] }}</p>
          <ol>
            <li v-for="it in s.items" :key="it.id">
              <a v-if="safeUrl(it.url)" :href="safeUrl(it.url)" target="_blank" rel="noopener noreferrer">{{ it.title }}</a>
              <span v-else>{{ it.title }}</span>
              <span v-if="it.reports > 1" class="rep num">{{ t('local.reports', { n: it.reports }) }}</span>
            </li>
          </ol>
        </section>
      </div>
    </section>

    <template v-if="issue.total">
      <div class="all-head">
        <h2 v-if="issue.highlights" class="all-title">{{ t('local.all') }}</h2>
        <div class="search-box">
          <Search :size="15" class="search-ic" aria-hidden="true" />
          <input class="input search-in" type="search" v-model="query" :placeholder="t('issue.searchPh')" :aria-label="t('issue.searchPh')" />
        </div>
      </div>
      <div v-if="issue.sections.length > 1" class="cat-bar" role="tablist">
        <button type="button" class="pill" :class="{ on: !activeCat }" @click="activeCat = ''">{{ t('issue.allCats') }} <span class="num">{{ issue.total }}</span></button>
        <button v-for="s in issue.sections" :key="s.category" type="button" class="pill" :class="{ on: activeCat === s.category }" @click="activeCat = activeCat === s.category ? '' : s.category">
          {{ s.category }} <span class="num">{{ s.items.length }}</span></button>
      </div>
      <div v-if="filteredSections.length" class="cols">
        <section v-for="s in filteredSections" :key="s.category" class="sec">
          <h2><span>{{ s.category }}</span><span class="cnt num">{{ s.items.length }}</span></h2>
          <ul>
            <li v-for="it in s.items" :key="it.id">
              <a v-if="safeUrl(it.url)" class="ttl" :href="safeUrl(it.url)" target="_blank" rel="noopener noreferrer">{{ it.title }}</a>
              <span v-else class="ttl">{{ it.title }}</span>
              <div class="meta"><span v-if="it.source">{{ it.source }}</span><span class="num">{{ hm(it.crawled) }}</span></div>
              <p v-if="it.summary" class="sum">{{ it.summary }}</p>
            </li>
          </ul>
        </section>
      </div>
      <div v-else class="empty">{{ t('issue.noMatch') }}</div>
    </template>
  </article>
</template>

<style scoped>
/* 报头：粗细双线夹着刊名 */
.mast { border-top: 3px solid var(--rule-strong); border-bottom: 1px solid var(--rule-strong); padding: 10px 0 14px; position: relative; }
.mast::before { content: ""; position: absolute; left: 0; right: 0; top: 4px; border-top: 1px solid var(--rule-strong); }
.mast-top { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding-top: 8px; font-size: 14px; color: var(--muted); min-height: 40px; }
.mast-top .sp { flex: 1; }
.name { margin: 4px 0 6px; font: 700 56px/1.05 var(--serif); letter-spacing: -0.5px; color: var(--brand); text-align: center; }
.mast-sub { display: flex; justify-content: center; align-items: center; gap: 8px 18px; flex-wrap: wrap; font-size: 14px; }
.kind { font-family: var(--serif); font-weight: 700; font-size: 16px; }

.points { margin: 28px 0 8px; padding: 18px 0 6px; border-bottom: 1px solid var(--rule); }
.points h2, .sec h2 { margin: 0 0 12px; font-size: 22px; line-height: 1.3; }
.points ol { margin: 0; padding-left: 1.6em; display: grid; gap: 8px; }
.points li { line-height: 1.7; }
.highlight-groups { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 24px 48px; }
.highlight-groups h3 { margin: 0 0 8px; font-size: 17px; }
.cat-sum { margin: 0 0 10px; padding: 8px 10px; background: var(--wash); border-left: 2px solid var(--rule-strong); font-size: 14px; line-height: 1.6; color: var(--ink); }
.highlight-groups a { overflow-wrap: anywhere; }
.rep { margin-left: 6px; font-size: 12px; color: var(--muted); white-space: nowrap; }
.ref { margin-left: 6px; font-size: 13px; white-space: nowrap; }
.ai-err { display: flex; gap: 8px; align-items: flex-start; margin: 20px 0 0; padding: 10px 12px; border-left: 3px solid var(--warn);
  background: var(--wash); color: var(--ink); font-size: 14px; line-height: 1.6; }
.ai-err svg { color: var(--warn); flex: none; margin-top: 3px; }

.all-head { display: flex; align-items: center; justify-content: space-between; gap: 12px 16px; flex-wrap: wrap; margin-top: 28px; }
.all-title { margin: 0; font-size: 22px; }
.search-box { position: relative; flex: 1 1 220px; max-width: 300px; }
.search-ic { position: absolute; left: 10px; top: 50%; transform: translateY(-50%); color: var(--muted); pointer-events: none; }
.search-in { min-height: 36px; padding: 6px 10px 6px 32px; font-size: 14px; }
.cat-bar { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 12px; }
.pill { display: inline-flex; align-items: center; gap: 5px; min-height: 32px; padding: 0 10px; border: 1px solid var(--rule); border-radius: 4px;
  background: transparent; color: var(--muted); font: 500 13px/1 var(--sans); cursor: pointer; transition: background .15s, color .15s, border-color .15s; }
.pill:hover { color: var(--ink); background: var(--wash); }
.pill.on { background: var(--ink); border-color: var(--ink); color: var(--paper); }

/* 分类分栏：宽屏两栏 */
.cols { columns: 2; column-gap: 48px; margin-top: 24px; }
.sec { break-inside: avoid-column; margin-bottom: 28px; }
.sec h2 { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; padding-bottom: 6px; border-bottom: 1px solid var(--rule-strong); }
.cnt { font: 500 13px var(--sans); color: var(--muted); }
.sec ul { list-style: none; margin: 0; padding: 0; }
.sec li { padding: 12px 0; border-bottom: 1px solid var(--rule); }
.sec li:last-child { border-bottom: 0; }
.ttl { display: block; color: var(--ink); font-weight: 600; font-size: 16px; line-height: 1.5; }
a.ttl:hover { color: var(--link); }
.meta { display: flex; gap: 10px; margin-top: 2px; font-size: 13px; color: var(--muted); }
.sum { margin: 4px 0 0; font-size: 14.5px; line-height: 1.65; color: var(--muted); }
@media (max-width: 960px) { .cols { columns: 1; } .highlight-groups { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 640px) { .name { font-size: 36px; } .mast-sub { justify-content: flex-start; } .name { text-align: left; } .search-box { max-width: none; } }
</style>
