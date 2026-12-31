// Runs the script of the admin page in node against a small stand-in for the
// browser, so tests can press buttons and read what the page shows.
// Input (stdin, JSON): {page, routes, test, setup}. Output: JSON of what `test` returns.
'use strict';
const vm = require('node:vm');
const fs = require('node:fs');

const VOID = new Set(['meta', 'link', 'br', 'input', 'img', 'hr']);
const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', '#39': "'", nbsp: '\u00a0' };
const decode = (s) => s.replace(/&(amp|lt|gt|quot|#39|nbsp);/g, (_, k) => ENTITIES[k]);
const camel = (s) => s.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
let doc;

class TextNode {
  constructor(text) { this.text = text; this.parent = null; }
  get textContent() { return this.text; }
}

class Element {
  constructor(tag) {
    this.tag = tag.toLowerCase(); this.nodes = []; this.parent = null; this.attrs = {}; this.dataset = {};
    this.listeners = {}; this.style = {}; this.scrollTop = 0; this.clientHeight = 100; this.files = []; this._value = '';
  }
  get tagName() { return this.tag.toUpperCase(); }
  get children() { return this.nodes.filter(n => n instanceof Element); }
  get nextElementSibling() { const c = this.parent ? this.parent.children : []; return c[c.indexOf(this) + 1] || null; }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k.startsWith('data-')) this.dataset[camel(k.slice(5))] = String(v);
    if (k === 'value') this._value = String(v);
  }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  attr(k) {
    if (k.startsWith('data-')) { const d = this.dataset[camel(k.slice(5))]; return d === undefined ? null : String(d); }
    return this.getAttribute(k);
  }
  get value() {
    if (this.tag !== 'select' || this._value) return this._value;
    const all = this.querySelectorAll('option'), o = all.find(x => x.getAttribute('selected') !== null) || all[0];
    return o ? o.getAttribute('value') : '';
  }
  set value(v) { this._value = String(v); }
  get id() { return this.attrs.id || ''; }
  get className() { return this.attrs.class || ''; }
  set className(v) { this.attrs.class = String(v); }
  get classList() { const el = this; return { contains: (c) => el.className.split(/\s+/).includes(c) }; }
  get textContent() { return this.nodes.map(n => n.textContent).join(''); }
  set textContent(v) { this.nodes = []; if (String(v)) this.append(String(v)); }
  // One line of text is 10 high, enough to test scrolling.
  get scrollHeight() { return Math.max(this.clientHeight, this.textContent.split('\n').length * 10); }
  get innerHTML() { return this._raw || ''; }
  set innerHTML(html) { this._raw = html; this.nodes = []; parse(html, this); }
  append(...items) { for (const i of items) { const n = i instanceof Element ? i : new TextNode(String(i)); n.parent = this; this.nodes.push(n); } }
  appendChild(n) { this.append(n); return n; }
  remove() { if (this.parent) { this.parent.nodes = this.parent.nodes.filter(n => n !== this); this.parent = null; } }
  after(n) { const at = this.parent.nodes.indexOf(this); n.parent = this.parent; this.parent.nodes.splice(at + 1, 0, n); }
  contains(n) { for (; n; n = n.parent) if (n === this) return true; return false; }
  closest(sel) { for (let n = this; n; n = n.parent) if (n instanceof Element && matches(n, sel)) return n; return null; }
  querySelectorAll(sel) { const out = []; walk(this, (n) => { if (n !== this && matches(n, sel)) out.push(n); }); return out; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  dispatch(type, extra) {
    const ev = Object.assign({ type, target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, stopPropagation() {} }, extra);
    if (typeof this['on' + type] === 'function') this['on' + type](ev);
    for (let n = this; n; n = n.parent) for (const fn of (n.listeners[type] || []).slice()) fn.call(n, ev);
    for (const fn of (doc.listeners[type] || []).slice()) fn.call(doc, ev);
    return ev;
  }
  click(extra) {
    if (this.disabled) return;
    if (this.tag === 'a' && this.download) downloads.push(this.download);
    const form = this.closest('form');
    if (this.getAttribute('type') === 'checkbox') { this.checked = !this.checked; this.dispatch('change'); return; }
    this.dispatch('click', extra);
    if (form && this.getAttribute('type') === 'submit') form.dispatch('submit');
  }
  focus() { doc.activeElement = this; }
  scrollIntoView() {}
  // Nothing is laid out here: a test gives an element its place in "rect".
  getBoundingClientRect() { return this.rect || { left: 0, top: 0, right: 50, bottom: 20 }; }
  get offsetWidth() { const r = this.getBoundingClientRect(); return r.right - r.left; }
  get offsetHeight() { const r = this.getBoundingClientRect(); return r.bottom - r.top; }
  showModal() { this.open = true; }
  close() { if (this.open) { this.open = false; this.dispatch('close'); } }
}
for (const flag of ['hidden', 'disabled', 'checked', 'open']) {
  Object.defineProperty(Element.prototype, flag, {
    get() { return this.attrs[flag] !== undefined; },
    set(v) { if (v) this.attrs[flag] = ''; else delete this.attrs[flag]; },
  });
}

function walk(el, visit) { visit(el); for (const c of el.children) walk(c, visit); }
function matchOne(el, sel) {
  const re = /([a-z][a-z0-9]*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:(\^?=)"([^"]*)")?\]|:(checked)/gy;
  let m, at = 0;
  while ((m = re.exec(sel))) {
    at = re.lastIndex;
    if (m[1] && el.tag !== m[1]) return false;
    if (m[2] && el.attrs.id !== m[2]) return false;
    if (m[3] && !el.classList.contains(m[3])) return false;
    if (m[4]) {
      const v = el.attr(m[4]);
      if (v === null || (m[5] === '=' && v !== m[6]) || (m[5] === '^=' && !v.startsWith(m[6]))) return false;
    }
    if (m[7] && !el.checked) return false;
  }
  if (at !== sel.length) throw new Error('selector not supported by the test page: ' + sel);
  return true;
}
function matches(el, list) {
  return list.split(',').some((one) => {
    const parts = one.trim().match(/(?:[^\s"]|"[^"]*")+/g);
    if (!matchOne(el, parts.pop())) return false;
    let n = el.parent;
    while (parts.length) {
      while (n && !(n instanceof Element && matchOne(n, parts[parts.length - 1]))) n = n.parent;
      if (!n) return false;
      parts.pop(); n = n.parent;
    }
    return true;
  });
}

function parse(html, root) {
  const re = /<!--[\s\S]*?-->|<!doctype[^>]*>|<\/([a-z0-9]+)\s*>|<([a-z][a-z0-9]*)((?:\s+[\w:-]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?)*)\s*\/?>/gi;
  let cur = root, last = 0, m;
  const text = (s) => { if (s) cur.append(decode(s)); };
  while ((m = re.exec(html))) {
    text(html.slice(last, m.index));
    last = re.lastIndex;
    if (m[1]) {
      const tag = m[1].toLowerCase();
      for (let n = cur; n && n !== root; n = n.parent) if (n.tag === tag) { cur = n.parent; break; }
    } else if (m[2]) {
      const el = new Element(m[2]);
      for (const a of m[3].matchAll(/([\w:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g)) el.setAttribute(a[1], decode(a[2] ?? a[3] ?? a[4] ?? ''));
      cur.append(el);
      if (el.tag === 'script' || el.tag === 'style') {
        const end = html.indexOf('</' + el.tag, last);
        el.append(html.slice(last, end));
        last = re.lastIndex = html.indexOf('>', end) + 1;
      } else if (!VOID.has(el.tag)) cur = el;
    }
  }
  text(html.slice(last));
}

const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const root = new Element('html');
doc = {
  root, listeners: {}, activeElement: null, visibilityState: 'visible', title: '',
  getElementById: (id) => root.querySelector('#' + id),
  querySelector: (s) => root.querySelector(s),
  querySelectorAll: (s) => root.querySelectorAll(s),
  createElement: (t) => new Element(t),
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
};
parse(input.page, root);
doc.body = root.querySelector('body');

// Time stands still until a test moves it.
let now = Date.UTC(2026, 11, 24, 10, 0, 0), timers = [], ids = 0;
class FakeDate extends Date {
  constructor(...a) { if (a.length) super(...a); else super(now); }
  static now() { return now; }
}
const addTimer = (every) => (fn, ms) => { const t = { id: ++ids, fn, ms: ms || 0, at: now + (ms || 0), every }; timers.push(t); return t.id; };
const drop = (id) => { timers = timers.filter(t => t.id !== id); };
const settle = async () => { for (let i = 0; i < 25; i++) await new Promise(r => setImmediate(r)); };
async function advance(ms) {
  const end = now + ms;
  for (;;) {
    const t = timers.filter(x => x.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
    if (!t) break;
    now = Math.max(now, t.at);
    if (t.every) t.at = now + Math.max(1, t.ms); else drop(t.id);
    t.fn();
    await settle();
  }
  now = end;
  await settle();
}

const storage = {}, calls = [], warnings = [], downloads = [];
const routes = input.routes;
const world = {
  document: doc, location: { hostname: '10.0.0.5', port: '5050' },
  sessionStorage: {
    getItem: (k) => (k in storage ? storage[k] : null),
    setItem: (k, v) => { storage[k] = String(v); }, removeItem: (k) => { delete storage[k]; },
  },
  setTimeout: addTimer(false), setInterval: addTimer(true), clearInterval: drop, clearTimeout: drop,
  Date: FakeDate, AbortController, URLSearchParams,
  FormData: class { constructor() { this.fields = {}; } append(k, v) { this.fields[k] = v; } set(k, v) { this.fields[k] = v; } },
  URL: { createObjectURL: () => 'blob:test', revokeObjectURL() {} },
  console: { log() {}, error(...a) { warnings.push(a.join(' ')); }, warn(...a) { warnings.push(a.join(' ')); } },
};
// A wide window, unless the test sets innerWidth.
Object.assign(world, {
  window: world, innerWidth: 1280, innerHeight: 800, addEventListener() {},
  matchMedia: (q) => ({ matches: world.innerWidth >= Number(q.match(/min-width: (\d+)px/)[1]) }),
});
const ctx = vm.createContext(world);
const PageTypeError = vm.runInContext('TypeError', ctx);
// A route is an answer or a list of answers (the last one repeats).
// An answer: {status, json, text, headers, delay (ms), broken (ends half way)},
// "down" for no connection, or "hang" for a server that never answers.
world.fetch = async (path, opts = {}) => {
  const method = opts.method || 'GET', bare = path.split('?')[0];
  let body = opts.body;
  if (typeof body === 'string') { try { body = JSON.parse(body); } catch (_) { /* keep it */ } }
  if (body && body.fields) body = Object.assign({}, body.fields);
  calls.push({ method, path, headers: Object.assign({}, opts.headers), body });
  let a = [`${method} ${path}`, `${method} ${bare}`].map(k => routes[k]).find(x => x !== undefined);
  if (Array.isArray(a)) a = a.length > 1 ? a.shift() : a[0];
  if (a === undefined) a = { status: 404, json: { error: 'not found' } };
  if (a === 'down') throw new PageTypeError('Failed to fetch');
  if (a === 'hang') {
    return new Promise((_, fail) => {
      if (opts.signal) opts.signal.addEventListener('abort', () => fail(opts.signal.reason));
    });
  }
  if (a.delay) await new Promise(done => addTimer(false)(done, a.delay));
  if (a.token && (opts.headers || {}).Authorization !== 'Bearer ' + a.token) a = { status: 401, json: { ok: false, error: 'Missing or invalid bearer token' } };
  const status = a.status || 200;
  return {
    status, ok: status < 400,
    headers: { get: (k) => (a.headers || {})[k] || null },
    json: async () => { if (a.broken) throw new PageTypeError('network error'); if (a.json === undefined) throw new Error('no JSON'); return JSON.parse(JSON.stringify(a.json)); },
    text: async () => { if (a.broken) throw new PageTypeError('network error'); return a.text || (a.json === undefined ? '' : JSON.stringify(a.json)); },
    blob: async () => ({ size: 2048 }),
  };
};
Object.assign(world, {
  t: {
    calls, storage, warnings, routes, downloads, settle, advance,
    $: (s) => { const el = root.querySelector(s); if (!el) throw new Error('not on the page: ' + s); return el; },
    all: (s) => root.querySelectorAll(s),
    text: (s) => root.querySelector(s).textContent.replace(/\s+/g, ' ').trim(),
    click: async (s) => {
      const el = typeof s === 'string' ? root.querySelector(s) : s;
      if (!el) throw new Error('not on the page: ' + s);
      if (el.disabled) throw new Error('this button is off: ' + s);
      el.click(); await settle();
    },
    // Yes to a question that takes the place of another one. Its button waits.
    clickAgain: async () => { await advance(700); await world.t.click('#ask-ok'); },
    open: async (s) => { const el = root.querySelector(s); el.open = true; el.dispatch('toggle'); await settle(); },
    type: async (s, v) => { const el = root.querySelector(s); el.value = v; el.dispatch('input'); await settle(); },
    // The open question as text, '' when there is none.
    question: () => { const d = root.querySelector('#ask'); return d.open ? d.textContent.replace(/\s+/g, ' ').trim() : ''; },
    toasts: () => root.querySelectorAll('.toast').map(x => x.textContent),
    posts: (p) => calls.filter(c => c.method === 'POST' && c.path.split('?')[0] === p),
  },
});

(async () => {
  if (input.setup) vm.runInContext(input.setup, ctx);
  vm.runInContext(root.querySelector('script').textContent, ctx, { filename: 'admin-page.js' });
  await settle();
  const result = await vm.runInContext(`(async () => { ${input.test} })()`, ctx, { filename: 'test.js' });
  process.stdout.write(JSON.stringify(result === undefined ? null : result));
})().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exitCode = 1; });
process.on('unhandledRejection', (e) => { process.stderr.write('unhandled: ' + String(e && e.stack || e)); process.exitCode = 1; });
