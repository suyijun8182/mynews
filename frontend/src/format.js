import { ref } from 'vue'
import { i18n } from './i18n/index.js'

// 服务端推送所用的时区：网页上的时间和推送消息一致，不随浏览器所在地变化
const tz = ref(undefined)
export function setTimezone(v) {
  if (!v || v === tz.value) return
  try { new Intl.DateTimeFormat('en', { timeZone: v }); tz.value = v } catch (e) { /* 浏览器不认识这个时区：按本地时间显示 */ }
}

// 某个时刻在该时区的年月日时分和星期
function parts(ts) {
  const p = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: tz.value, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', weekday: 'short',
  }).formatToParts(new Date(ts * 1000)).map(x => [x.type, x.value]))
  return { ...p, dow: ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].indexOf(p.weekday) }
}

const zh = () => i18n.global.locale.value === 'zh'

export function safeUrl(u) {
  return typeof u === 'string' && /^https?:\/\//i.test(u.trim()) ? u.trim() : ''
}

export function hm(ts) {
  const p = parts(ts)
  return `${p.hour}:${p.minute}`
}

export function md(ts) {
  const p = parts(ts)
  return zh() ? `${p.month}月${p.day}日` : new Date(ts * 1000).toLocaleDateString('en', { timeZone: tz.value, month: 'short', day: 'numeric' })
}

export function longDate(ts) {
  const p = parts(ts)
  if (zh()) return `${p.year}年${p.month}月${p.day}日 星期${'日一二三四五六'[p.dow]}`
  return new Date(ts * 1000).toLocaleDateString('en', { timeZone: tz.value, weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' })
}

export function datetime(ts) {
  if (!ts) return '-'
  return `${md(ts)} ${hm(ts)}`
}

// 时间窗口：同一天只写一次日期
export function span(a, b) {
  return longDate(a) === longDate(b) ? `${md(a)} ${hm(a)}–${hm(b)}` : `${datetime(a)} – ${datetime(b)}`
}

export function flashStatus(last) {
  const t = i18n.global.t
  if (!last) return t('flash.none')
  return t('flash.last', { t: datetime(last.ts), msg: t('flash.result.' + last.result, { n: last.picked, c: last.candidates }) })
}

export function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts)
  const t = i18n.global.t
  if (s < 60) return t('time.now')
  if (s < 3600) return t('time.min', { n: Math.floor(s / 60) })
  if (s < 86400) return t('time.hour', { n: Math.floor(s / 3600) })
  return t('time.day', { n: Math.floor(s / 86400) })
}
