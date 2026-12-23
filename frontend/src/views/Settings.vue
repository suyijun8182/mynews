<template>
  <div class="settings">
    <div class="head"><h1>{{ t('nav.settings') }}</h1></div>
    <div class="layout">
      <nav class="side" :aria-label="t('nav.settings')">
        <router-link v-for="x in TABS" :key="x.id" :to="{ name: 'settings', params: { tab: x.id } }" :class="{ on: tab === x.id }">
          <component :is="x.icon" :size="18" aria-hidden="true" /><span>{{ t('set.tab.' + x.id) }}</span></router-link>
      </nav>

      <section class="pane">
        <!-- 新闻源 -->
        <template v-if="tab === 'feeds'">
          <h2>{{ t('set.tab.feeds') }}</h2>
          <p class="muted lead">{{ t('feeds.lead') }}</p>
          <template v-if="feeds">
            <div class="acts">
              <button class="btn" :disabled="!!busy" @click="testFeeds">{{ busy === 'test' ? t('common.testing') : t('feeds.test') }}</button>
              <button class="btn primary" :disabled="!!busy" @click="saveFeeds()">{{ t('common.save') }}</button>
            </div>
            <p v-if="okMsg" class="okc small" role="status">{{ okMsg }}</p>
            <section v-for="group in feedGroups" :key="group.category" class="feed-group">
              <h3>{{ categoryName(group.category) }}</h3>
              <div v-for="f in group.items" :key="f.name" class="feed-row">
                <label v-if="f.id" class="chk"><input type="checkbox" v-model="f.on" :disabled="!!busy" />{{ f.name }}{{ f.kind === 'sina' ? ' 7×24' : '' }}</label>
                <span v-else>{{ f.name }}<small class="muted addr">{{ f.url }}</small></span>
                <span v-if="Object.hasOwn(feeds.status, f.name)" class="small" :class="feeds.status[f.name].ok ? 'muted' : 'err'">
                  {{ feeds.status[f.name].ok ? t('feeds.count', { n: feeds.status[f.name].count }) : feeds.status[f.name].error }}
                </span>
                <button v-if="!f.id" class="btn sm" :disabled="!!busy" @click="saveFeeds(feeds.custom.filter(x => x !== f))">{{ t('common.delete') }}</button>
              </div>
            </section>
            <h3>{{ t('feeds.custom') }}</h3>
            <form class="form" @submit.prevent="addFeed">
              <div class="two">
                <label class="field">{{ t('feeds.name') }}<input class="input" v-model.trim="draft.name" maxlength="255" required /></label>
                <label class="field">{{ t('feeds.category') }}
                  <select class="input" v-model="draft.category" required>
                    <option v-for="c in Object.keys(categories)" :key="c" :value="c">{{ categoryName(c) }}</option>
                  </select>
                </label>
              </div>
              <label class="field">{{ t('feeds.url') }}<input class="input addr" type="url" v-model.trim="draft.url" maxlength="1000" placeholder="https://" required /></label>
              <div class="acts">
                <button class="btn" :disabled="!!busy || feeds.custom.length >= 50">{{ t('feeds.add') }}</button>
                <button type="button" class="btn primary" :disabled="!!busy" @click="saveFeeds()">{{ t('common.save') }}</button>
              </div>
            </form>
          </template>
          <p v-if="err" class="err" role="alert">{{ err }}</p>
        </template>

        <!-- 播报 -->
        <template v-else-if="tab === 'flash'">
          <h2>{{ t('set.tab.flash') }}</h2>
          <p class="muted lead">{{ t('flash.lead') }}</p>
          <form v-if="flashCfg" class="form" @submit.prevent="saveFlash">
            <p v-if="!flashCfg.ai" class="warn" role="alert">{{ t('flash.needAi') }} <router-link to="/settings/ai">{{ t('set.tab.ai') }}</router-link></p>
            <label class="sw-row"><input type="checkbox" v-model="flashCfg.on" />{{ t('flash.enable') }}</label>
            <div class="two">
              <label class="field">{{ t('flash.interval') }}
                <select class="input" v-model="flashCfg.interval">
                  <option v-for="n in [15, 30, 60, 120]" :key="n" :value="n">{{ t('flash.minutes', { n }) }}</option>
                </select>
              </label>
              <label class="field">{{ t('flash.threshold') }}
                <select class="input" v-model="flashCfg.min_score">
                  <option v-for="n in [9, 8, 7]" :key="n" :value="n">{{ t('flash.score' + n) }}</option>
                </select>
              </label>
            </div>
            <label class="field">{{ t('flash.focus') }}
              <textarea class="input" rows="3" maxlength="200" v-model="flashCfg.focus" />
              <small>{{ t('flash.focusHint') }}</small>
            </label>
            <label class="sw-row"><input type="checkbox" v-model="flashCfg.quiet_on" />{{ t('flash.quiet') }}</label>
            <div v-if="flashCfg.quiet_on" class="two">
              <label class="field">{{ t('flash.start') }}<input class="input" type="time" v-model="flashCfg.quiet_start" required /></label>
              <label class="field">{{ t('flash.end') }}<input class="input" type="time" v-model="flashCfg.quiet_end" required /></label>
            </div>
            <div class="acts"><button class="btn primary" :disabled="!!busy">{{ t('common.save') }}</button></div>
            <p v-if="okMsg" class="okc small" role="status">{{ okMsg }}</p>
            <div class="checks num" role="status">
              <p>{{ flashStatus(flashCfg.last) }}</p>
              <p v-if="flashCfg.last?.error" class="err">{{ flashCfg.last.error }}</p>
              <p class="muted small">{{ t('flash.next', { t: datetime(flashCfg.next) }) }}</p>
            </div>
            <p class="muted small">{{ t('flash.warning') }}</p>
            <div class="acts"><button class="btn" type="button" :disabled="!!busy" @click="runFlash">{{ busy === 'check' ? t('flash.running') : t('flash.run') }}</button></div>
          </form>
          <p v-if="err" class="err" role="alert">{{ err }}</p>
        </template>

        <!-- FreshRSS -->
        <template v-else-if="tab === 'freshrss'">
          <h2>{{ t('set.tab.freshrss') }}</h2>
          <FreshForm />
        </template>

        <!-- 分类 -->
        <template v-else-if="tab === 'categories'">
          <h2>{{ t('set.tab.categories') }}</h2>
          <p class="muted lead">{{ t('cat.lead') }}</p>
          <p v-if="catErr" class="err" role="alert">{{ catErr }}</p>
          <div v-else-if="cats === null" class="muted">{{ t('common.loading') }}</div>
          <template v-else>
            <label class="chk all"><input type="checkbox" :checked="allCats" @change="toggleAll($event.target.checked)" />{{ t('cat.all') }}</label>
            <div class="cats">
              <label v-for="c in cats" :key="c" class="chk"><input type="checkbox" :value="c" v-model="picked" :disabled="allCats" />{{ c }}</label>
            </div>
            <div class="acts"><button class="btn primary" :disabled="!!busy" @click="saveCats">{{ t('common.save') }}</button></div>
          </template>
          <p v-if="okMsg" class="okc small" role="status">{{ okMsg }}</p>
        </template>

        <!-- 早报 / 午间报 / 晚报 -->
        <template v-else-if="tab === 'schedule'">
          <h2>{{ t('set.tab.schedule') }}</h2>
          <p class="muted lead">{{ t('sched.lead') }}</p>
          <form v-if="sched" class="form" @submit.prevent="saveSched">
            <div v-for="k in EDITIONS" :key="k" class="slot">
              <label class="sw-row"><input type="checkbox" v-model="sched[k + '_on']" />{{ t('kind.' + k) }}</label>
              <input class="input time" type="time" v-model="sched[k]" :disabled="!sched[k + '_on']" :aria-label="t('kind.' + k)" required />
              <span class="muted small">{{ t(EDITIONS.filter(x => sched[x + '_on']).length > 1 ? 'sched.cover' : 'sched.cover1') }}</span>
              <span v-if="sched.next && sched.next[k]" class="muted small num">{{ t('sched.next', { t: datetime(sched.next[k]) }) }}</span>
            </div>
            <p class="muted small">{{ t('sched.perHint') }}</p>
            <p v-if="err" class="err" role="alert">{{ err }}</p>
            <p v-if="okMsg" class="okc small" role="status">{{ okMsg }}</p>
            <div class="acts"><button class="btn primary" :disabled="!!busy">{{ t('common.save') }}</button></div>
          </form>
        </template>

        <!-- 推送渠道 -->
        <template v-else-if="tab === 'channels'">
          <NotifyChannels />
        </template>

        <!-- AI 总结 -->
        <template v-else-if="tab === 'ai'">
          <h2>{{ t('set.tab.ai') }}</h2>
          <p class="muted lead">{{ t('ai.lead') }}</p>
          <form v-if="aiCfg" class="form" @submit.prevent="saveAI">
            <label class="sw-row"><input type="checkbox" v-model="aiCfg.enabled" />{{ t('ai.enable') }}</label>
            <div class="presets">
              <span class="muted small">{{ t('ai.presets') }}</span>
              <button v-for="p in PRESETS" :key="p.name" type="button" class="btn sm" @click="preset(p)">{{ p.name }}</button>
            </div>
            <div class="field">
              <label for="ai-url">{{ t('ai.url') }}</label>
              <input id="ai-url" class="input addr" v-model.trim="aiCfg.base_url" placeholder="https://api.openai.com/v1" />
              <small>{{ t('ai.urlHint') }}</small>
            </div>
            <div class="two">
              <div class="field">
                <label for="ai-key">API Key</label>
                <input id="ai-key" class="input" type="password" v-model="aiCfg.api_key" autocomplete="new-password" placeholder="sk-..." />
                <small>{{ t('ai.keyHint') }}</small>
              </div>
              <div class="field">
                <div class="lbl-row">
                  <label for="ai-model">{{ t('ai.model') }}</label>
                  <button type="button" class="link-btn" :disabled="!!busy" @click="fetchModels">{{ busy === 'models' ? t('ai.fetchingModels') : t('ai.fetchModels') }}</button>
                </div>
                <input id="ai-model" class="input addr" list="ai-models" v-model.trim="aiCfg.model" placeholder="gpt-4o-mini" />
                <datalist id="ai-models"><option v-for="m in aiModels" :key="m" :value="m" /></datalist>
              </div>
            </div>
            <div class="two">
              <div class="field">
                <label for="ai-timeout">{{ t('ai.timeout') }}</label>
                <input id="ai-timeout" class="input" type="number" min="15" max="600" v-model.number="aiCfg.timeout" />
                <small>{{ t('ai.timeoutHint') }}</small>
              </div>
              <div class="field">
                <label for="ai-max">{{ t('ai.maxArticles') }}</label>
                <input id="ai-max" class="input" type="number" min="10" max="200" v-model.number="aiCfg.max_articles" />
                <small>{{ t('ai.maxArticlesHint') }}</small>
              </div>
            </div>
            <div class="field">
              <label class="sw-row"><input type="checkbox" v-model="aiCfg.disable_thinking" />{{ t('ai.disableThinking') }}</label>
              <small>{{ t('ai.disableThinkingHint') }}</small>
            </div>
            <div class="field">
              <label class="sw-row"><input type="checkbox" v-model="aiCfg.fulltext" />{{ t('ai.fulltext') }}</label>
              <small>{{ t('ai.fulltextHint') }}</small>
            </div>
            <div class="field">
              <label for="ai-prompt">{{ t('ai.prompt') }}</label>
              <textarea id="ai-prompt" class="input" rows="3" v-model="aiCfg.prompt" :placeholder="t('ai.promptPh')" maxlength="1000" />
            </div>
            <div v-if="aiPoints.length" class="ai-preview">
              <AiBrief :points="aiPoints" :brief="aiBrief" />
            </div>
            <p v-if="err" class="err" role="alert">{{ err }}</p>
            <p v-if="okMsg" class="okc small" role="status">{{ okMsg }}</p>
            <div class="acts">
              <button type="button" class="btn" :disabled="!!busy" @click="checkAI">{{ busy === 'check' ? t('ai.checking') : t('ai.check') }}</button>
              <button type="button" class="btn" :disabled="!!busy" @click="testAI">{{ busy === 'test' ? t('ai.testing') : t('ai.test') }}</button>
              <button class="btn primary" :disabled="!!busy">{{ t('common.save') }}</button>
            </div>
          </form>
          <h3>{{ t('ai.fallbackTitle') }}</h3>
          <p class="muted lead">{{ t('local.lead') }}</p>
          <p class="muted lead">{{ t('local.ranking') }}</p>
        </template>

        <!-- 系统 -->
        <template v-else-if="tab === 'system'">
          <h2>{{ t('set.tab.system') }}</h2>
          <form v-if="site" class="form" @submit.prevent="saveSite">
            <div class="field"><label for="pub">{{ t('sys.public') }}</label>
              <input id="pub" class="input addr" v-model.trim="site.public_url" placeholder="https://news.example.com:8844" />
              <small>{{ t('sys.publicHint') }}</small></div>
            <div class="field narrow"><label for="keep">{{ t('sys.keep') }}</label>
              <input id="keep" class="input" type="number" min="1" max="365" v-model.number="site.retention_days" />
              <small>{{ t('sys.keepHint') }}</small></div>
            <div class="acts"><button class="btn primary" :disabled="!!busy">{{ t('common.save') }}</button></div>
          </form>

          <h3>{{ t('sys.version') }}</h3>
          <div v-if="ver" class="ver">
            <p class="num">{{ t('sys.current', { v: ver.current }) }}<template v-if="ver.latest">　{{ t('sys.latest', { v: ver.latest }) }}</template></p>
            <p v-if="ver.error" class="muted small">{{ t('sys.checkFail', { e: ver.error }) }}</p>
            <template v-if="ver.available">
              <button v-if="ver.supported" class="btn primary" :disabled="!!busy" @click="update">{{ busy === 'update' ? t('sys.updating') : t('sys.update', { v: ver.latest }) }}</button>
              <div v-else class="small">{{ t('sys.dockerHint') }}<pre class="code">docker compose pull && docker compose up -d</pre></div>
            </template>
            <p v-else-if="ver.latest" class="okc small">{{ t('sys.upToDate') }}</p>
          </div>

          <h3>{{ t('sys.password') }}</h3>
          <form class="form narrow-form" @submit.prevent="changePw">
            <div class="field"><label for="opw">{{ t('sys.oldPw') }}</label><input id="opw" class="input" type="password" v-model="pw.old" autocomplete="current-password" required /></div>
            <div class="field"><label for="npw">{{ t('sys.newPw') }}</label><input id="npw" class="input" type="password" v-model="pw.new" minlength="6" autocomplete="new-password" required /></div>
            <div class="acts"><button class="btn" :disabled="!!busy">{{ t('sys.changePw') }}</button></div>
          </form>
          <p v-if="err" class="err" role="alert">{{ err }}</p>
          <p v-if="okMsg" class="okc small" role="status">{{ okMsg }}</p>
        </template>
      </section>
    </div>
  </div>
</template>

<script setup>
import { Bot, Clock, Cog, Newspaper, Rss, Send, Tags, Zap } from '@lucide/vue'
import { computed, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute } from 'vue-router'
import http, { setAuth } from '../api.js'
import FreshForm from '../components/FreshForm.vue'
import AiBrief from '../components/AiBrief.vue'
import NotifyChannels from '../components/NotifyChannels.vue'
import { datetime, flashStatus } from '../format.js'

const { t } = useI18n()
const route = useRoute()
const TABS = [{ id: 'feeds', icon: Newspaper }, { id: 'flash', icon: Zap },
  { id: 'freshrss', icon: Rss }, { id: 'categories', icon: Tags }, { id: 'schedule', icon: Clock },
  { id: 'channels', icon: Send }, { id: 'ai', icon: Bot }, { id: 'system', icon: Cog }]
// OpenAI 兼容接口的常用预设：只填地址和模型，Key 自己填（Ollama 本地可留空）
const PRESETS = [
  { name: 'OpenAI', base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini' },
  { name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat' },
  { name: '通义千问', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus' },
  { name: 'Kimi', base_url: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k' },
  { name: 'Ollama', base_url: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:7b' },
  { name: 'llama.cpp / vLLM', base_url: 'http://127.0.0.1:8080/v1', model: '' },
]
const tab = computed(() => (TABS.some(x => x.id === route.params.tab) ? route.params.tab : 'feeds'))
const busy = ref('')
const err = ref('')
const okMsg = ref('')

// 新闻源
const feeds = ref(null)
const draft = reactive({ name: '', url: '', category: '国际大事' })
const categories = { 国际大事: 'world', 国内大事: 'china', 财经: 'finance', 科技: 'tech' }
const categoryName = c => Object.hasOwn(categories, c) ? t('feeds.' + categories[c]) : c
const feedGroups = computed(() => {
  const all = [...feeds.value.builtin, ...feeds.value.custom]
  return [...new Set(all.map(f => f.category))].map(category => ({ category, items: all.filter(f => f.category === category) }))
})
function feedData(custom = feeds.value.custom) {
  return { off: feeds.value.builtin.filter(f => !f.on).map(f => f.id), custom }
}
async function saveFeeds(custom) {
  await run(async () => { feeds.value = await http.put('/settings/feeds', feedData(custom)) })
}
async function addFeed() {
  await saveFeeds([...feeds.value.custom, { ...draft }])
  if (!err.value) draft.name = draft.url = ''
}
async function testFeeds() {
  await run(async () => {
    feeds.value.status = await http.post('/settings/feeds/test', feedData(), { timeout: 300000 })
  }, 'test', t('feeds.tested'))
}

// 播报
const flashCfg = ref(null)
async function saveFlash() { await run(async () => { flashCfg.value = await http.put('/settings/flash', flashCfg.value) }) }
async function runFlash() {
  await run(async () => {
    flashCfg.value.last = await http.post('/flash/run', null, { timeout: 1800000 })
    flashCfg.value.next = (await http.get('/settings/flash')).next
  }, 'check', null)
}

// 分类
const fresh = ref(null)
const cats = ref(null)
const catErr = ref('')
const picked = ref([])
const allCats = computed(() => !picked.value.length)
function toggleAll(on) { picked.value = on ? [] : [...(cats.value || [])] }
async function loadCats() {
  cats.value = null
  catErr.value = ''
  try {
    fresh.value = await http.get('/settings/freshrss')
    if (!fresh.value.url) { catErr.value = t('cat.needFresh'); return }
    const r = await http.post('/settings/freshrss/test', fresh.value, { timeout: 60000 })
    cats.value = [...r.categories, t('cat.uncat')]
    // 后端用「未分类」表示没有分类的订阅源，英文界面显示成 Uncategorized
    picked.value = (fresh.value.categories || []).map(c => (c === '未分类' ? t('cat.uncat') : c)).filter(c => cats.value.includes(c))
  } catch (e) { catErr.value = e.message }
}
async function saveCats() {
  await run(async () => {
    await http.put('/settings/freshrss', { ...fresh.value, categories: picked.value.map(c => (c === t('cat.uncat') ? '未分类' : c)) })
  })
}

// 早报 / 午间报 / 晚报
const EDITIONS = ['morning', 'noon', 'evening']
const sched = ref(null)
async function saveSched() { await run(async () => { sched.value = await http.put('/settings/schedule', sched.value) }) }

// AI 总结
const aiCfg = ref(null)
const aiPoints = ref([])
const aiBrief = ref(null)
const aiModels = ref([])
function preset(p) { Object.assign(aiCfg.value, { base_url: p.base_url, model: p.model }) }
async function saveAI() { await run(async () => { aiCfg.value = await http.put('/settings/ai', aiCfg.value) }) }
async function fetchModels() {
  await run(async () => {
    const r = await http.post('/settings/ai/models', aiCfg.value, { timeout: 30000 })
    aiModels.value = r.models || []
    if (aiModels.value.length === 1) {
      aiCfg.value.model = aiModels.value[0]
      okMsg.value = t('ai.modelsPicked', { m: aiModels.value[0] })
    } else {
      if (!aiCfg.value.model && aiModels.value.length) aiCfg.value.model = aiModels.value[0]
      okMsg.value = t('ai.modelsOk', { n: aiModels.value.length })
    }
  }, 'models', null)
}
async function checkAI() {
  await run(async () => {
    const r = await http.post('/settings/ai/check', aiCfg.value, { timeout: 45000 })
    const s = ((r.latency_ms || 0) / 1000).toFixed(1)
    okMsg.value = t('ai.checkOk', { m: r.model || aiCfg.value.model, s })
  }, 'check', null)
}
async function testAI() {
  aiPoints.value = []
  aiBrief.value = null
  const ms = Math.max(((Number(aiCfg.value.timeout) || 180) + 30) * 2000, 180000)
  await run(async () => {
    const r = await http.post('/settings/ai/test', aiCfg.value, { timeout: ms })
    aiPoints.value = r.points || []
    aiBrief.value = r.brief
    okMsg.value = r.articles ? t('ai.testOk', { n: r.articles }) : t('ai.testSample')
  }, 'test', null)
}

// 系统
const site = ref(null)
const ver = ref(null)
const pw = reactive({ old: '', new: '' })
async function saveSite() { await run(async () => { site.value = await http.put('/settings/site', site.value) }) }
async function update() {
  await run(async () => { okMsg.value = (await http.post('/system/update', null, { timeout: 300000 })).message }, 'update', null)
}
async function changePw() {
  await run(async () => {
    const r = await http.post('/auth/password', { old_password: pw.old, new_password: pw.new })
    setAuth(r.token, r.username)
    pw.old = pw.new = ''
  }, 'pw', t('sys.pwChanged'))
}

async function run(fn, kind = 'save', done = t('common.saved')) {
  err.value = okMsg.value = ''
  busy.value = kind
  try { await fn(); if (done) okMsg.value = done } catch (e) { err.value = e.message } finally { busy.value = '' }
}

async function loadTab(x) {
  err.value = okMsg.value = ''
  try {
    if (x === 'feeds') feeds.value = await http.get('/settings/feeds')
    else if (x === 'flash') flashCfg.value = await http.get('/settings/flash')
    else if (x === 'categories') await loadCats()
    else if (x === 'schedule') sched.value = await http.get('/settings/schedule')
    else if (x === 'ai') {
      aiPoints.value = []
      aiBrief.value = null
      aiModels.value = []
      aiCfg.value = await http.get('/settings/ai')
    }
    else if (x === 'system') {
      site.value = await http.get('/settings/site')
      ver.value = await http.get('/system/version')
    }
  } catch (e) { err.value = e.message }
}
watch(tab, loadTab, { immediate: true })
</script>

<style scoped>
.head { border-bottom: 3px solid var(--rule-strong); margin-bottom: 24px; }
.head h1 { margin: 0 0 8px; font-size: 30px; }
.layout { display: grid; grid-template-columns: 200px minmax(0, 1fr); gap: 40px; }
.side { display: flex; flex-direction: column; gap: 2px; }
.side a { display: flex; align-items: center; gap: 10px; min-height: 44px; padding: 0 12px; color: var(--muted); border-left: 2px solid transparent; }
.side a:hover { color: var(--ink); background: var(--wash); text-decoration: none; }
.side a.on { color: var(--ink); font-weight: 600; border-left-color: var(--brand); }
.pane { min-width: 0; max-width: 760px; }
.pane h2 { margin: 0 0 6px; font-size: 22px; }
.pane h3 { margin: 32px 0 10px; font-size: 18px; padding-top: 20px; border-top: 1px solid var(--rule); }
.lead { margin: 0 0 18px; font-size: 14.5px; line-height: 1.7; }
.form { display: flex; flex-direction: column; gap: 16px; margin-top: 12px; }
.narrow { max-width: 220px; }
.narrow-form { max-width: 360px; }
.two { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.acts { display: flex; gap: 10px; flex-wrap: wrap; }
.feed-group h3 { margin: 16px 0 4px; padding-top: 12px; }
.feed-row { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; min-height: 44px; padding: 4px 0; overflow-wrap: anywhere; }
.feed-row > :first-child { flex: 1 1 150px; min-width: 0; }
.feed-row small { display: block; }
.checks, .warn { padding: 12px 14px; background: var(--wash); border-left: 3px solid var(--rule-strong); overflow-wrap: anywhere; }
.warn { border-color: var(--warn); font-weight: 600; }
.slot { display: flex; align-items: center; gap: 12px 16px; flex-wrap: wrap; padding: 10px 0; border-bottom: 1px solid var(--rule); }
.sw-row, .chk { display: inline-flex; align-items: center; gap: 8px; min-height: 40px; cursor: pointer; font-size: 15px; }
.sw-row { min-width: 90px; font-weight: 600; }
.sw-row input, .chk input { width: 18px; height: 18px; accent-color: var(--ink); }
.time { width: 130px; }
.cats { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 0 16px; margin: 4px 0 16px; padding: 8px 0;
  border-top: 1px solid var(--rule); border-bottom: 1px solid var(--rule); }
.all { font-weight: 600; }
.presets { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.lbl-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.lbl-row label { font-size: 14px; color: var(--muted); }
.link-btn { padding: 0; border: 0; background: transparent; color: var(--link); font: 500 13px/1.2 var(--sans); cursor: pointer; }
.link-btn:hover { text-decoration: underline; text-underline-offset: 3px; }
.link-btn:disabled { opacity: .45; cursor: not-allowed; text-decoration: none; }
.ai-preview { display: flex; flex-direction: column; gap: 12px; padding: 12px 14px; background: var(--wash); border-left: 3px solid var(--rule-strong); }
.ver p { margin: 0 0 8px; }
.code { margin: 8px 0 0; padding: 10px 12px; background: var(--wash); font: 13px var(--mono); overflow-x: auto; }
p { margin: 0; }
@media (max-width: 760px) {
  .layout { grid-template-columns: minmax(0, 1fr); gap: 16px; }
  /* grid 子项默认 min-width: auto，不设 0 的话一排标签会把整页撑宽 */
  .side { flex-direction: row; overflow-x: auto; min-width: 0; border-bottom: 1px solid var(--rule); }
  .side a { border-left: 0; border-bottom: 2px solid transparent; white-space: nowrap; }
  .side a.on { border-bottom-color: var(--brand); }
  .two { grid-template-columns: minmax(0, 1fr); }
}
</style>
