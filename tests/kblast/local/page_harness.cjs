'use strict';
// Runs Kblast's real page scripts without a browser: index.html is parsed into a small DOM,
// the scripts run in one vm context (so they share global bindings as they do in a window),
// timers are a manual clock and fetch is answered in process. `createMock` is an in-memory
// stand-in for the /api/local routes built from wire_examples.json; it refuses unknown request
// keys the way the contract says the server does, so a passing page test also proves the page
// sends only contract fields.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '../../..');
const STATIC = path.join(ROOT, 'src/kblast/static');
const EXAMPLES = JSON.parse(fs.readFileSync(path.join(__dirname, 'wire_examples.json'), 'utf8'));
const clone = value => value === undefined ? undefined : JSON.parse(JSON.stringify(value));

// ------------------------------------------------------------------------------ DOM
const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr']);
const RAW = new Set(['script', 'style', 'textarea', 'title']);
const ENTITIES = {amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' '};
const REFLECTED = {id: 'id', className: 'class', title: 'title', type: 'type', name: 'name', placeholder: 'placeholder', htmlFor: 'for', content: 'content', href: 'href'};
const BOOLEAN = ['hidden', 'disabled', 'open'];
const decode = text => text.replace(/&(#x[0-9a-f]+|#[0-9]+|[a-z]+);/gi, (whole, entity) => entity[0] === '#'
  ? String.fromCodePoint(entity[1].toLowerCase() === 'x' ? parseInt(entity.slice(2), 16) : parseInt(entity.slice(1), 10))
  : ENTITIES[entity] ?? whole);

function parseSelector(text) {
  return text.split(',').map(alternative => {
    const parts = [];
    for (const token of alternative.trim().replace(/\s*>\s*/g, ' > ').split(/\s+/)) {
      if (token === '>') { parts[parts.length - 1].child = true; continue; }
      const compound = {tag: null, id: null, classes: [], attributes: [], child: false};
      const pattern = /^([a-zA-Z][a-zA-Z0-9-]*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/;
      let rest = token;
      while (rest) {
        const match = pattern.exec(rest);
        if (!match || match.index !== 0) throw new Error('Unsupported selector: ' + text);
        if (match[1]) compound.tag = match[1].toLowerCase();
        else if (match[2]) compound.id = match[2];
        else if (match[3]) compound.classes.push(match[3]);
        else compound.attributes.push([match[4], match[5] ?? match[6] ?? match[7]]);
        rest = rest.slice(match[0].length);
      }
      parts.push(compound);
    }
    return parts;
  });
}
function matchesCompound(node, c) {
  return (!c.tag || node.localName === c.tag) && (!c.id || node.id === c.id) && c.classes.every(name => node.classList.contains(name))
    && c.attributes.every(([name, value]) => node.hasAttribute(name) && (value === undefined || node.getAttribute(name) === value));
}
function matchesChain(node, parts, index) {
  if (!matchesCompound(node, parts[index])) return false;
  if (index === 0) return true;
  // parts[index - 1].child marks "previous > this".
  if (parts[index - 1].child) return !!node.parentElement && matchesChain(node.parentElement, parts, index - 1);
  for (let up = node.parentElement; up; up = up.parentElement) if (matchesChain(up, parts, index - 1)) return true;
  return false;
}

class FakeEvent {
  constructor(type, init = {}) {
    Object.assign(this, init);
    this.type = type; this.bubbles = init.bubbles !== false; this.cancelable = init.cancelable !== false;
    this.defaultPrevented = false; this.stopped = false; this.target = null; this.currentTarget = null;
  }
  preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
  stopPropagation() { this.stopped = true; }
}
class FakeNode {
  constructor(document) { this.ownerDocument = document; this.parentNode = null; this.childNodes = []; this.listeners = new Map(); }
  get parentElement() { return this.parentNode instanceof FakeElement ? this.parentNode : null; }
  get isConnected() { for (let node = this; node; node = node.parentNode) if (node === this.ownerDocument) return true; return false; }
  contains(other) { for (let node = other; node; node = node.parentNode) if (node === this) return true; return false; }
  addEventListener(type, listener) { if (!this.listeners.has(type)) this.listeners.set(type, []); this.listeners.get(type).push(listener); }
  removeEventListener(type, listener) { this.listeners.set(type, (this.listeners.get(type) || []).filter(item => item !== listener)); }
  dispatchEvent(event) {
    event.target = this;
    for (let node = this; node; node = event.bubbles ? node.parentNode : null) {
      event.currentTarget = node;
      for (const listener of [...(node.listeners.get(event.type) || [])]) listener.call(node, event);
      if (event.stopped) break;
    }
    return !event.defaultPrevented;
  }
  detach(child) { const index = this.childNodes.indexOf(child); if (index >= 0) this.childNodes.splice(index, 1); child.parentNode = null; }
  append(...nodes) {
    for (let node of nodes) {
      if (!(node instanceof FakeNode)) node = new FakeText(this.ownerDocument || this, String(node));
      node.parentNode?.detach(node);
      node.parentNode = this; this.childNodes.push(node);
    }
  }
  appendChild(node) { this.append(node); return node; }
  removeChild(node) { this.detach(node); return node; }
  remove() { this.parentNode?.detach(this); }
  replaceChildren(...nodes) { for (const child of [...this.childNodes]) this.detach(child); this.append(...nodes); }
  get children() { return this.childNodes.filter(node => node instanceof FakeElement); }
  get firstElementChild() { return this.children[0] || null; }
  get textContent() { return this.childNodes.map(node => node.textContent).join(''); }
  set textContent(value) { this.replaceChildren(...(value == null || value === '' ? [] : [String(value)])); }
  * descendants() { for (const child of this.children) { yield child; yield* child.descendants(); } }
  querySelectorAll(selector) { const parsed = parseSelector(selector); return [...this.descendants()].filter(node => parsed.some(parts => matchesChain(node, parts, parts.length - 1))); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}
class FakeText extends FakeNode {
  constructor(document, data) { super(document); this.data = data; this.nodeType = 3; }
  get textContent() { return this.data; }
  set textContent(value) { this.data = String(value); }
  * descendants() {}
}
class FakeElement extends FakeNode {
  constructor(document, tag, namespace) {
    super(document);
    this.localName = tag.toLowerCase(); this.tagName = namespace ? tag : tag.toUpperCase(); this.namespaceURI = namespace || 'http://www.w3.org/1999/xhtml';
    this.nodeType = 1; this.attributes = new Map(); this.observers = []; this.style = {}; this.clientWidth = 0;
    this.indeterminate = false; this.checkedState = undefined; this.valueState = undefined;
    const element = this;
    this.dataset = new Proxy({}, {
      get: (_, key) => typeof key === 'string' ? element.attributes.get('data-' + key.replace(/[A-Z]/g, c => '-' + c.toLowerCase())) : undefined,
      set: (_, key, value) => { element.setAttribute('data-' + key.replace(/[A-Z]/g, c => '-' + c.toLowerCase()), String(value)); return true; },
      has: (_, key) => element.attributes.has('data-' + key.replace(/[A-Z]/g, c => '-' + c.toLowerCase())),
    });
    this.classList = {
      contains: name => element.classNames().includes(name),
      add: (...names) => element.setAttribute('class', [...new Set([...element.classNames(), ...names])].join(' ')),
      remove: (...names) => element.setAttribute('class', element.classNames().filter(name => !names.includes(name)).join(' ')),
      toggle: (name, force) => { const on = force === undefined ? !element.classList.contains(name) : !!force; element.classList[on ? 'add' : 'remove'](name); return on; },
    };
  }
  classNames() { return (this.attributes.get('class') || '').split(/\s+/).filter(Boolean); }
  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  hasAttribute(name) { return this.attributes.has(name); }
  setAttribute(name, value) { this.attributes.set(name, String(value)); this.notify(name); }
  removeAttribute(name) { if (this.attributes.delete(name)) this.notify(name); }
  notify(name) { for (const observer of this.observers) if (!observer.filter || observer.filter.includes(name)) queueMicrotask(() => observer.callback([{attributeName: name, target: this}])); }
  get tabIndex() { return this.attributes.has('tabindex') ? Number(this.attributes.get('tabindex')) : ['button', 'input', 'select', 'textarea', 'a', 'summary'].includes(this.localName) ? 0 : -1; }
  set tabIndex(value) { this.setAttribute('tabindex', String(value)); }
  get options() { return this.querySelectorAll('option'); }
  get value() {
    if (this.localName === 'select') {
      const options = this.options;
      const chosen = options.find(option => option.value === this.valueState) || options.find(option => option.hasAttribute('selected')) || options[0];
      return chosen ? chosen.value : '';
    }
    if (this.valueState !== undefined) return this.valueState;
    if (this.localName === 'textarea') return this.textContent;
    if (this.localName === 'option') return this.attributes.has('value') ? this.attributes.get('value') : this.textContent;
    return this.attributes.get('value') || '';
  }
  set value(value) { this.valueState = String(value); }
  get valueAsNumber() { return this.value === '' ? NaN : Number(this.value); }
  get checked() { return this.checkedState ?? this.attributes.has('checked'); }
  set checked(value) {
    this.checkedState = !!value;
    if (value && this.type === 'radio' && this.name) {
      for (const other of this.ownerDocument.querySelectorAll('input')) if (other !== this && other.type === 'radio' && other.name === this.name) other.checkedState = false;
    }
  }
  matches(selector) { return parseSelector(selector).some(parts => matchesChain(this, parts, parts.length - 1)); }
  closest(selector) { for (let node = this; node instanceof FakeElement; node = node.parentNode) if (node.matches(selector)) return node; return null; }
  set innerHTML(html) { this.ownerDocument.markupWrites.push(this); this.replaceChildren(); parseInto(this.ownerDocument, this, String(html)); }
  get innerHTML() { return this.childNodes.map(node => node instanceof FakeText ? node.data : `<${node.localName}>${node.innerHTML}</${node.localName}>`).join(''); }
  insertAdjacentHTML(_, html) { this.ownerDocument.markupWrites.push(this); parseInto(this.ownerDocument, this, String(html)); }
  focus() { if (!this.disabled && this.isConnected) this.ownerDocument.activeElement = this; }
  blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body; }
  select() {}
  scrollIntoView() {}
  checkValidity() { return true; }
  showModal() { if (this.open) throw new Error('showModal on an open dialog'); this.open = true; this.ownerDocument.modals.push(this); }
  close() { if (!this.open) return; this.open = false; this.ownerDocument.modals = this.ownerDocument.modals.filter(d => d !== this); this.dispatchEvent(new FakeEvent('close', {bubbles: false})); }
  requestSubmit() { this.dispatchEvent(new FakeEvent('submit')); }
  // The parts of activation behavior the page relies on.
  click() {
    if (this.disabled || this.closest('fieldset[disabled]')) return;
    if (this.localName === 'input' && this.type === 'checkbox') { this.checked = !this.checked; this.dispatchEvent(new FakeEvent('click')); this.dispatchEvent(new FakeEvent('change')); return; }
    if (this.localName === 'input' && this.type === 'radio') { const was = this.checked; this.checked = true; this.dispatchEvent(new FakeEvent('click')); if (!was) this.dispatchEvent(new FakeEvent('change')); return; }
    const event = new FakeEvent('click');
    this.dispatchEvent(event);
    const form = this.closest('form');
    if (!event.defaultPrevented && form && this.localName === 'button' && (this.getAttribute('type') || 'submit') === 'submit') form.requestSubmit();
  }
}
for (const [property, attribute] of Object.entries(REFLECTED)) {
  Object.defineProperty(FakeElement.prototype, property, {
    get() { return this.attributes.get(attribute) || ''; }, set(value) { this.setAttribute(attribute, String(value)); }});
}
for (const name of BOOLEAN) {
  Object.defineProperty(FakeElement.prototype, name, {
    get() { return this.attributes.has(name); }, set(value) { if (value) { if (!this.attributes.has(name)) this.setAttribute(name, ''); } else this.removeAttribute(name); }});
}
class FakeDocument extends FakeNode {
  constructor() { super(null); this.ownerDocument = this; this.markupWrites = []; this.modals = []; this.activeElement = null; this.body = null; }
  get isConnected() { return true; }
  createElement(tag) { return new FakeElement(this, tag); }
  createElementNS(namespace, tag) { return new FakeElement(this, tag, namespace); }
  createTextNode(text) { return new FakeText(this, String(text)); }
  getElementById(id) { for (const node of this.descendants()) if (node.attributes.get('id') === id) return node; return null; }
  get title() { return this.querySelector('title')?.textContent || ''; }
  set title(value) { this.querySelector('title').textContent = value; }
}
function parseInto(document, parent, html) {
  const stack = [parent];
  const tag = /<!--[\s\S]*?-->|<!doctype[^>]*>|<\/([a-zA-Z][a-zA-Z0-9-]*)\s*>|<([a-zA-Z][a-zA-Z0-9-]*)((?:\s+[^\s"'<>\/=]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'<>]+))?)*)\s*\/?>|([^<]+)|(<)/gi;
  let match;
  while ((match = tag.exec(html))) {
    const top = stack[stack.length - 1];
    if (match[1]) {
      const index = stack.map(node => node.localName).lastIndexOf(match[1].toLowerCase());
      if (index > 0) stack.length = index;
    } else if (match[2]) {
      const name = match[2].toLowerCase();
      const element = new FakeElement(document, name, name === 'svg' || top.namespaceURI?.endsWith('svg') ? 'http://www.w3.org/2000/svg' : undefined);
      for (const attribute of match[3].matchAll(/([^\s"'<>\/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>]+)))?/g)) {
        element.attributes.set(attribute[1].toLowerCase(), decode(attribute[2] ?? attribute[3] ?? attribute[4] ?? ''));
      }
      top.append(element);
      if (RAW.has(name)) {
        const end = html.toLowerCase().indexOf('</' + name, tag.lastIndex);
        const text = html.slice(tag.lastIndex, end < 0 ? html.length : end);
        if (text) element.append(name === 'script' || name === 'style' ? text : decode(text));
        tag.lastIndex = end < 0 ? html.length : html.indexOf('>', end) + 1;
      } else if (!VOID.has(name) && !match[0].endsWith('/>')) stack.push(element);
    } else if (match[4] || match[5]) top.append(decode(match[4] || match[5]));
  }
}
function parseDocument(html) {
  const document = new FakeDocument();
  parseInto(document, document, html);
  document.body = document.querySelector('body');
  document.activeElement = document.body;
  return document;
}

// ------------------------------------------------------------------------------ clock
function createClock() {
  let now = 0, sequence = 0;
  const timers = new Map();
  const add = (fn, ms, repeat) => { timers.set(++sequence, {fn, at: now + Math.max(0, Number(ms) || 0), repeat: repeat ? Math.max(1, Number(ms) || 0) : 0}); return sequence; };
  const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve)); };
  return {
    setTimeout: (fn, ms) => add(fn, ms, false), setInterval: (fn, ms) => add(fn, ms, true),
    clearTimeout: id => timers.delete(id), clearInterval: id => timers.delete(id), settle,
    pending: () => timers.size,
    async advance(ms) {
      const end = now + ms;
      for (;;) {
        await settle();
        let next = null;
        for (const [id, timer] of timers) if (timer.at <= end && (!next || timer.at < next.timer.at)) next = {id, timer};
        if (!next) break;
        now = next.timer.at;
        if (next.timer.repeat) next.timer.at += next.timer.repeat; else timers.delete(next.id);
        next.timer.fn();
      }
      now = end;
      await settle();
    },
  };
}

// ------------------------------------------------------------------------------ mock API
const KEYS = {
  search: ['program', 'query', 'subject', 'settings', 'mode', 'csv', 'csv_destination', 'discard_current', 'expected_result'],
  side: ['input', 'template', 'save'], template: ['fields', 'delimiter'], save: ['name', 'replacing'],
  files: ['kind', 'paths'], paste: ['kind', 'text'], saved: ['kind', 'id'], options: ['semantics', 'fields'],
  create: ['role', 'molecule', 'input', 'template', 'save'], preview: ['molecule', 'input', 'template'],
  export: ['result', 'format', 'scope', 'options', 'destination'], scope: ['query_id', 'filter', 'selected'],
  preferences: ['threads', 'protein_template', 'nucleotide_template'],
};
const ALPHABET = 'ACDEFGHIKLMNPQRSTVWY';
class Refusal extends Error { constructor(status, body) { super(body.error); this.status = status; this.body = body; } }
const refuse = (status, error, extra) => { throw new Refusal(status, {error, ...extra}); };
function only(data, keys, what) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) refuse(400, `${what} must be a JSON object.`);
  const unknown = Object.keys(data).filter(key => !keys.includes(key)).sort();
  if (unknown.length) refuse(400, `${what} has an unknown field: ${unknown[0]}.`);
  return data;
}
function residues(seed, length) {
  let state = seed >>> 0, out = '';
  for (let i = 0; i < length; i++) { state = (Math.imul(state, 1664525) + 1013904223) >>> 0; out += ALPHABET[state % ALPHABET.length]; }
  return out;
}
function uuid(n) { return `${String(n).padStart(8, '0')}-AAAA-4AAA-8AAA-${String(n).padStart(12, '0')}`; }

function createMock(options = {}) {
  const R = EXAMPLES.responses, S = EXAMPLES.status;
  const state = {
    desktop: options.desktop !== false, cores: 12,
    supervisor: clone(options.supervisor === false ? S.supervisor_missing.supervisor : S.ready.supervisor),
    toolchain: clone(S[options.toolchain || 'ready'].toolchain), probe: clone(S[options.probe || 'ready'].toolchain),
    revision: 7, items: clone(R.library.body.items).map(item => ({...item, in_use: false})), prefs: clone(R.preferences.body),
    operation: null, outcome: clone(options.outcome || null), result: null, close: null, exported: [], calls: [], unauthenticated: [],
    auto: options.auto || 0, polls: 0, counter: 100, pending: null, picks: [], pickCancelled: false,
    hostile: '<img src=x onerror="window.pwned=1">', queryCount: options.queryCount || 10,
  };
  const now = () => '2026-11-25T18:04:09.320Z';
  const ready = () => state.supervisor.available && state.toolchain.state === 'ready';
  const blocked = () => !state.supervisor.available ? state.supervisor.message : state.toolchain.state === 'ready' ? null
    : state.toolchain.state === 'unchecked' ? 'BLAST+ has not been checked yet.' : state.toolchain.state === 'checking' ? 'Checking BLAST+ executables.' : state.toolchain.message;
  const pinned = () => state.result ? state.result.pinned : [];
  const item = id => state.items.find(candidate => candidate.id === id) || refuse(404, 'Saved item no longer exists. Choose another item.');
  const busy = () => { if (state.operation) refuse(409, R.busy.body.error, {busy: {operation_id: state.operation.id, kind: state.operation.kind, stage: state.operation.stage}}); };
  const current = id => { if (!state.result || state.result.id !== id) refuse(410, R.expired.body.error, {expired: {result: id ?? null}}); };
  const outcome = (operation, status, message, extra = {}) => ({operation_id: operation.id, kind: operation.kind, status, message, details: null, finished: now(),
    elapsed: operation.elapsed, saved: operation.saved, item: null, export: null, csv: null, preview: null, ...extra});
  function start(kind, stage, complete) {
    state.operation = {id: uuid(++state.counter), kind, stage, started: '2026-11-25T18:04:05.123Z', elapsed: 0, cancelling: false, saved: []};
    state.outcome = null; state.polls = 0; state.pending = complete;
    if (kind === 'toolchain') state.toolchain = {...state.toolchain, state: 'checking'};
    return {status: 202, body: {operation_id: state.operation.id}};
  }
  // Ends the running operation: completed (the default), or {fail: sentence, details?}.
  function finish(how = {}) {
    const operation = state.operation;
    if (!operation) return;
    state.operation = null;
    const complete = state.pending; state.pending = null;
    if (operation.cancelling) {
      if (operation.kind === 'toolchain') state.toolchain = clone(S.unchecked.toolchain);
      state.outcome = outcome(operation, 'cancelled', operation.kind === 'search' ? S.cancelled.outcome.message : 'Operation cancelled.');
    } else if (how.fail) {
      if (operation.kind === 'toolchain') state.toolchain = clone(S.unchecked.toolchain);
      state.outcome = outcome(operation, 'failed', how.fail, {details: how.details || null});
    } else state.outcome = outcome(operation, 'completed', ...complete(operation));
  }
  function save(operation, role, molecule, request, sources) {
    const replaced = request.replacing ? state.items.findIndex(candidate => candidate.id === request.replacing) : -1;
    const created = {id: replaced >= 0 ? state.items[replaced].id : uuid(++state.counter), name: request.name, role, molecule, created: now(), sequence_count: 3, total_length: 1236,
      sources, template: clone(state.prefs[molecule + '_template']), database_version: role === 'database' ? 'makeblastdb: 2.17.0+' : null, bytes: 49152, in_use: false,
      programs: EXAMPLES.definitions.programs.filter(p => p[role === 'query' ? 'query' : 'subject'] === molecule).map(p => p.id)};
    if (replaced >= 0) state.items[replaced] = created; else state.items.push(created);
    state.revision++;
    operation.saved.push({id: created.id, name: created.name, role});
    return created;
  }
  function conflict(role, request) {
    if (!request) return;
    if (!String(request.name).trim()) refuse(400, 'Enter a name for the item you want to save.');
    const taken = state.items.find(candidate => candidate.role === role && candidate.name.toLowerCase() === request.name.toLowerCase());
    if (taken && request.replacing !== taken.id) refuse(409, `A saved item named “${taken.name}” already exists. Choose Replace or another name.`,
      {conflict: {role, id: taken.id, name: taken.name, in_use: pinned().includes(taken.id)}});
    if (taken && pinned().includes(taken.id)) refuse(409, R.pinned.body.error, {pinned: {id: taken.id, name: taken.name}});
  }
  function input(data, role, molecule, allowSaved) {
    const kind = data?.kind;
    if (!['files', 'paste', ...(allowSaved ? ['saved'] : [])].includes(kind)) refuse(400, 'An input must be files, paste or saved.');
    only(data, KEYS[kind], 'An input');
    if (kind === 'files' && !(Array.isArray(data.paths) && data.paths.length)) refuse(400, 'Choose at least one FASTA or GenBank file.');
    if (kind === 'saved') { const chosen = item(data.id); if (chosen.role !== role || chosen.molecule !== molecule) refuse(400, 'That saved item cannot be used here.'); }
    return kind === 'files' ? data.paths.map(file => file.split('/').pop()) : kind === 'paste' ? ['Pasted input'] : item(data.id).sources;
  }
  function queries() {
    return Array.from({length: state.queryCount}, (_, i) => ({id: 'kb' + (i + 1), ordinal: i + 1, length: i === 1 ? 75 : 412 - (i % 120) * 3,
      name: i === 0 ? R.result_queries.body.rows[0].name : i === 1 ? 'no-hit control' : i === 2 ? state.hostile : `synthetic query ${i + 1} | hypothetical protein | ABC_${String(1234 + i).padStart(5, '0')}`,
      hit_count: i === 1 ? 0 : i === 0 ? 147 : 12 + i}));
  }
  function hits(query) {
    const nucleotide = state.result.subject_unit === 'nt';
    return Array.from({length: query.hit_count}, (_, index) => {
      const n = index + 1, id = (query.ordinal - 1) * 1000 + n, bits = Math.round((880 * 0.93 ** index + 22) * 10) / 10;
      const coverage = Math.max(6, Math.round((99 - index * 0.6) * 10) / 10), span = Math.max(12, Math.round(query.length * coverage / 100));
      const start = 1 + (index * 7) % Math.max(1, query.length - span), subjectStart = 5 + index, length = Math.ceil(span / state.result.query_step);
      const subjectEnd = subjectStart + length * state.result.subject_step - 1, reverse = nucleotide && n % 4 === 0;
      return {id, query_id: query.id, subject_id: 'kb' + (5000 + id), max_bit_score: bits, min_evalue: bits > 700 ? 0 : Number(`1e-${Math.round(bits / 4)}`), coverage,
        subject_name: n === 2 ? R.result_hits.body.rows[1].subject_name : n === 3 ? state.hostile : `EXAMPLE${String(id).padStart(4, '0')}.1|c1|${id * 3}-${id * 3 + 1200}|+|EXPROT${30000 + id}.1|synthetic synthase ${n}`,
        total_bit_score: bits * (n % 3 === 0 ? 1.4 : 1), hsp_count: n % 3 === 0 ? 2 : 1,
        best: {id: id * 10, query_id: query.id, subject_id: 'kb' + (5000 + id), query_length: query.length, subject_length: 415 + n, bit_score: bits, raw_score: Math.round(bits * 2.58),
          evalue: bits > 700 ? 0 : Number(`1e-${Math.round(bits / 4)}`), identity: Math.max(21, Math.round((97 - index * 0.5) * 10) / 10), length, gaps: index % 5,
          query_start: start, query_end: start + span - 1, subject_start: reverse ? subjectEnd : subjectStart, subject_end: reverse ? subjectStart : subjectEnd,
          query_frame: state.result.query_step === 3 ? 1 : 0, subject_frame: state.result.subject_step === 3 ? (reverse ? -1 : 1) : 0,
          identities: Math.round(length * 0.9), positives: Math.round(length * 0.94)}};
    });
  }
  const SORTS = {score: (a, b) => b.max_bit_score - a.max_bit_score, evalue: (a, b) => a.min_evalue - b.min_evalue, identity: (a, b) => b.best.identity - a.best.identity,
    coverage: (a, b) => b.coverage - a.coverage, name: (a, b) => a.subject_name.toLowerCase() < b.subject_name.toLowerCase() ? -1 : a.subject_name.toLowerCase() > b.subject_name.toLowerCase() ? 1 : 0};
  function page(rows, query, limit) {
    const offset = Number(query.offset || 0), size = Number(query.limit || limit);
    if (!(offset >= 0) || !(size >= 1 && size <= limit)) refuse(400, 'Page bounds are out of range.');
    return {rows: rows.slice(offset, offset + size), total: rows.length, offset, limit: size};
  }
  function findHit(id) {
    for (const query of queries()) { const hit = hits(query).find(candidate => candidate.id === Number(id)); if (hit) return hit; }
    return refuse(404, 'That hit is not part of this result.');
  }
  function alignment(query) {
    if (!state.result.has_alignments) refuse(400, 'This result was created without alignments.');
    const hit = findHit(query.hit), index = Number(query.hsp || 0), column = Number(query.column || 0);
    if (!(index >= 0 && index < hit.hsp_count) || !(column >= 0)) refuse(400, 'That HSP or column does not exist.');
    const total = hit.id % 5 === 0 ? 1500 : 137;
    const base = residues(hit.id * 31 + index, total).split('');
    const q = base.map((c, i) => i % 41 === 17 ? '-' : c).join(''), s = base.map((c, i) => i % 29 === 9 ? '-' : i % 11 === 3 ? ALPHABET[(ALPHABET.indexOf(c) + 3) % 20] : c).join('');
    const offset = Math.min(column, total - 1), h = {...hit.best, id: hit.best.id + index, bit_score: Math.round(hit.best.bit_score / (index + 1) * 10) / 10};
    const qs = state.result.query_step * (h.query_end >= h.query_start ? 1 : -1), ss = state.result.subject_step * (h.subject_end >= h.subject_start ? 1 : -1);
    const gapless = text => text.replace(/-/g, '').length;
    return {hit: hit.id, hit_name: hit.subject_name, hsp_index: index, hsp_count: hit.hsp_count,
      hsp: {...h, query_sequence: q.slice(offset, offset + 600), subject_sequence: s.slice(offset, offset + 600)}, offset, total_columns: total,
      query_cursor: h.query_start + gapless(q.slice(0, offset)) * qs, subject_cursor: h.subject_start + gapless(s.slice(0, offset)) * ss, query_step: qs, subject_step: ss};
  }
  function sequence(id, ordinal, name, full, extra) {
    const length = ordinal % 7 === 0 ? 12000 : 415, text = residues(ordinal, length);
    return {...extra, id, ordinal, name, length, provenance: clone(R.library_sequence.body.provenance), unit: extra.unit,
      residues: full ? text : text.slice(0, 10000), truncated: !full && length > 10000};
  }
  function absolute(file, what) { if (typeof file !== 'string' || !file.startsWith('/')) refuse(400, `${what} must be an absolute path.`); return file; }
  function status() {
    if (state.operation) {
      state.operation.elapsed = Math.round((state.operation.elapsed + 0.25) * 100) / 100;
      if (state.auto && ++state.polls >= state.auto) finish();
    }
    const body = {desktop: state.desktop, cores: state.cores, can_run: ready(), blocked: blocked(),
      library: {...S.ready.library, revision: state.revision}, supervisor: state.supervisor, toolchain: state.toolchain,
      operation: state.operation, outcome: state.outcome, result: state.result, close_request: state.close};
    return body;
  }
  const routes = {
    'GET status': () => status(),
    'GET definitions': () => EXAMPLES.definitions,
    'GET preferences': () => state.prefs,
    'POST preferences': (_, body) => {
      only(body, KEYS.preferences, 'Preferences');
      if ('threads' in body && !(Number.isInteger(body.threads) && body.threads >= 1)) refuse(400, 'Thread count must be positive.');
      for (const molecule of ['protein', 'nucleotide']) {
        const template = body[molecule + '_template'];
        if (!template) continue;
        only(template, KEYS.template, 'A name template');
        if (template.fields.some(field => !EXAMPLES.definitions.name_fields[molecule].includes(field)) || new Set(template.fields).size !== template.fields.length) refuse(400, 'Choose distinct supported naming fields and a single-line delimiter.');
      }
      Object.assign(state.prefs, clone(body));
      return state.prefs;
    },
    'POST toolchain': (action, body) => {
      if (!state.supervisor.available) refuse(400, state.supervisor.message);
      busy();
      if (action === 'check' && body !== undefined) refuse(400, 'This request takes no body.');
      if (action === 'folder') absolute(only(body, ['path'], 'The request').path, 'The BLAST+ folder');
      if (action === 'source' && !['shared', 'discover'].includes(only(body, ['source'], 'The request').source)) refuse(400, 'The source must be shared or discover.');
      if (state.result) refuse(409, R.holds_result_toolchain.body.error, {holds_result: {id: state.result.id, discardable: false}});
      return start('toolchain', 'Checking BLAST+ executables', () => {
        state.toolchain = clone(state.probe);
        if (action === 'folder') Object.assign(state.toolchain, {source: 'configured', detail: 'Folder: ' + body.path, folder: body.path, resource: null});
        return [state.toolchain.state === 'ready' ? `BLAST+ ${state.toolchain.version} is ready.` : state.toolchain.message];
      });
    },
    'GET library': () => {
      const rows = state.items.map(candidate => ({...candidate, in_use: pinned().includes(candidate.id)})).sort((a, b) => a.name.localeCompare(b.name, 'en', {sensitivity: 'base', numeric: true}));
      const total = role => { const list = rows.filter(row => row.role === role); return {count: list.length, bytes: list.reduce((sum, row) => sum + (row.bytes || 0), 0), accounted: list.every(row => row.bytes != null)}; };
      return {revision: state.revision, items: rows, totals: {query: total('query'), database: total('database')}};
    },
    'POST library': (_, body) => {
      only(body, KEYS.create, 'A Library request'); busy();
      const sources = input(body.input, body.role, body.molecule, false);
      only(body.template, KEYS.template, 'A name template'); only(body.save, KEYS.save, 'A save request');
      if (!['protein', 'nucleotide'].includes(body.molecule) || !['query', 'database'].includes(body.role)) refuse(400, 'Choose a role and a molecule.');
      if (body.role === 'database' && !ready()) refuse(400, 'Creating a database needs BLAST+.');
      conflict(body.role, body.save);
      return start('create', 'Creating Library item', operation => { const created = save(operation, body.role, body.molecule, body.save, sources); return ['Saved ' + created.name, {item: {id: created.id, name: created.name, role: created.role}}]; });
    },
    'POST library/refresh': (_, body) => { if (body !== undefined) refuse(400, 'This request takes no body.'); busy(); return start('refresh', 'Refreshing Library', () => { state.revision++; return ['Library refreshed.']; }); },
    'POST library/item': (action, body, _, id) => {
      const target = item(id), reference = {id: target.id, name: target.name, role: target.role};
      if (action !== 'rename' && body !== undefined) refuse(400, 'This request takes no body.');
      busy();
      if (action === 'rename') {
        const name = only(body, ['name'], 'The request').name;
        if (typeof name !== 'string' || !name.trim()) refuse(400, 'Enter a name.');
        const taken = state.items.find(candidate => candidate !== target && candidate.role === target.role && candidate.name.toLowerCase() === name.toLowerCase());
        if (taken) refuse(409, R.conflict_rename.body.error, {conflict: {role: taken.role, id: taken.id, name: taken.name, in_use: pinned().includes(taken.id)}});
        return start('rename', 'Renaming saved item', () => { target.name = name; state.revision++; return ['Renamed to ' + name, {item: {...reference, name}}]; });
      }
      if (action === 'rebuild' && (target.role !== 'database' || !ready())) refuse(400, 'Only a Saved Database can be rebuilt, and BLAST+ must be ready.');
      if (pinned().includes(target.id)) refuse(409, R.pinned.body.error, {pinned: {id: target.id, name: target.name}});
      if (action === 'delete') return start('delete', 'Deleting saved item', () => { state.items = state.items.filter(candidate => candidate !== target); state.revision++; return ['Deleted ' + target.name, {item: reference}]; });
      return start('rebuild', 'Rebuilding database', () => { state.revision++; return ['Rebuilt ' + target.name, {item: reference}]; });
    },
    'GET library/sequences': (_, __, query, id) => {
      const target = item(id), filter = String(query.filter || '').toLowerCase();
      const row = i => ({id: 'kb' + (i + 1), ordinal: i + 1, length: (i + 1) % 7 === 0 ? 12000 : 415,
        name: i === 0 ? R.library_sequences.body.rows[0].name : i === 1 ? state.hostile : `${target.name} record ${i + 1} | synthetic protein`});
      const result = {item: target.id, filter: query.filter || '', ...page([], query, 100)};
      if (filter) {
        for (let i = 0; i < target.sequence_count; i++) {
          const record = row(i);
          if (!record.name.toLowerCase().includes(filter)) continue;
          if (result.total++ >= result.offset && result.rows.length < result.limit) result.rows.push(record);
        }
      } else {
        result.total = target.sequence_count;
        for (let i = result.offset; i < Math.min(result.total, result.offset + result.limit); i++) result.rows.push(row(i));
      }
      return result;
    },
    'GET library/sequence': (_, __, query, id, seq) => {
      const target = item(id), ordinal = Number(String(seq).slice(2));
      if (!/^kb[1-9][0-9]*$/.test(seq) || ordinal > target.sequence_count) refuse(404, 'That sequence is not part of this item.');
      return sequence(seq, ordinal, ordinal === 2 ? state.hostile : `${target.name} record ${ordinal} | synthetic protein`, query.full === '1', {item: target.id, unit: target.molecule === 'protein' ? 'aa' : 'nt'});
    },
    'POST preview-names': (_, body) => {
      only(body, KEYS.preview, 'A preview request'); busy();
      input(body.input, 'query', body.molecule, false);
      if (body.template) only(body.template, KEYS.template, 'A name template');
      return start('preview', 'Reading name preview', () => ['Name preview ready.', {preview: clone(S.preview_completed.outcome.preview)}]);
    },
    'POST search': (_, body) => {
      only(body, KEYS.search, 'A search request'); busy();
      const program = EXAMPLES.definitions.programs.find(p => p.id === body.program) || refuse(400, 'The program must be one of: blastn, blastp, blastx, tblastn, tblastx.');
      if (!ready()) refuse(400, blocked());
      const sides = {query: [body.query, 'query', program.query], subject: [body.subject, 'database', program.subject]}, sources = {};
      for (const [name, [side, role, molecule]] of Object.entries(sides)) {
        only(side, KEYS.side, 'An input request');
        sources[name] = input(side.input, role, molecule, true);
        if (side.template) only(side.template, KEYS.template, 'A name template');
        if (side.save) only(side.save, KEYS.save, 'A save request');
      }
      const settings = only(body.settings || {}, Object.keys(EXAMPLES.definitions.settings.defaults), 'Search settings');
      for (const [key, value] of Object.entries(settings)) {
        const integer = key === 'max_targets' || key === 'threads';
        if (integer ? !Number.isInteger(value) : typeof value !== 'string') refuse(400, `The search setting ${key} has the wrong type.`);
        // A setting that does not apply to the program is ignored; one that applies must be supported.
        const flag = EXAMPLES.definitions.settings.rules.find(candidate => candidate.name === key)?.flags[program.id];
        if (flag && !integer && value !== '' && value !== 'default' && !(state.toolchain.supported[program.id] || []).includes(flag)) refuse(400, `The installed ${program.id} does not support -${flag}. Reset this setting.`);
      }
      if (!/^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(settings.evalue ?? '10')) refuse(400, R.invalid.body.error);
      if (body.mode === 'csv') {
        if (!body.csv || !body.csv_destination) refuse(400, 'Choose a CSV destination and fields before running.');
        only(body.csv, KEYS.options, 'Export options'); absolute(body.csv_destination, 'The CSV destination');
      } else if ('csv' in body || 'csv_destination' in body) refuse(400, 'CSV options belong to CSV-only mode.');
      for (const [side, role] of [[body.query, 'query'], [body.subject, 'database']]) if (side.input.kind !== 'saved') conflict(role, side.save);
      if ('expected_result' in body) {
        if (body.discard_current !== true) refuse(400, 'Confirm replacement before naming the result to discard.');
        current(body.expected_result);
      }
      if (state.result && body.discard_current !== true) refuse(409, R.holds_result_search.body.error, {holds_result: {id: state.result.id, discardable: true}});
      return start('search', 'Preparing search', operation => {
        const saved = {};
        for (const [name, [side, role, molecule]] of Object.entries(sides)) if (side.input.kind !== 'saved' && side.save) saved[name] = save(operation, role, molecule, side.save, sources[name]);
        if (body.mode === 'csv') {
          state.result = null;
          const file = body.csv_destination; state.exported.push(file);
          return [S.csv_completed.outcome.message, {csv: {...S.csv_completed.outcome.csv, path: file, name: file.split('/').pop()}}];
        }
        const template = clone(S.result.result), mode = body.mode || 'alignments';
        const summary = (name, role, molecule) => {
          const side = sides[name][0], chosen = side.input.kind === 'saved' ? item(side.input.id) : saved[name];
          return chosen ? {...clone(chosen), in_use: undefined, bytes: undefined, programs: undefined} : {...template[name], id: uuid(++state.counter), name: sources[name].join(', '), role, molecule, sources: sources[name]};
        };
        const query = JSON.parse(JSON.stringify(summary('query', 'query', program.query))), subject = JSON.parse(JSON.stringify(summary('subject', 'database', program.subject)));
        state.result = {...template, id: uuid(++state.counter), program: program.id, mode, has_alignments: mode !== 'table', has_overview: mode === 'overview', query, subject,
          query_count: state.queryCount, query_unit: program.query === 'protein' ? 'aa' : 'nt', subject_unit: program.subject === 'protein' ? 'aa' : 'nt',
          query_step: program.query_step, subject_step: program.subject_step, pinned: [query.id, subject.id].filter(id => state.items.some(candidate => candidate.id === id)),
          details: {...template.details, program: program.id, task: program.default_task, query, subject}};
        return ['Search complete.'];
      });
    },
    'POST cancel': (_, body) => {
      only(body, ['operation_id'], 'The request');
      if (!state.operation || state.operation.id !== body.operation_id) return {cancelling: false};
      Object.assign(state.operation, {cancelling: true, stage: EXAMPLES.definitions.stages.cancelling});
      return {cancelling: true};
    },
    'GET result/queries': (_, __, query) => {
      current(query.result);
      const filter = String(query.filter || '').toLowerCase();
      return {...page(queries().filter(row => row.name.toLowerCase().includes(filter)), query, 200), filter: query.filter || ''};
    },
    'GET result/hits': (_, __, query) => {
      current(query.result);
      const owner = queries().find(row => row.id === query.query) || refuse(404, 'That query is not part of this result.');
      const sort = query.sort || 'score', filter = String(query.filter || '').toLowerCase();
      if (!SORTS[sort]) refuse(400, 'Unknown sort.');
      const rows = hits(owner).filter(hit => `${hit.subject_name} ${hit.subject_id}`.toLowerCase().includes(filter)).sort((a, b) => SORTS[sort](a, b) || a.id - b.id);
      return {query: {id: owner.id, ordinal: owner.ordinal, name: owner.name, length: owner.length}, ...page(rows, query, 50), sort, filter: query.filter || ''};
    },
    'GET result/alignment': (_, __, query) => { current(query.result); return alignment(query); },
    'GET result/subject': (_, __, query) => {
      current(query.result);
      const hit = findHit(query.hit), owner = queries().find(row => row.id === hit.query_id), body = clone(R.result_subject.body);
      Object.assign(body.query, {id: owner.id, ordinal: owner.ordinal, name: owner.name, length: owner.length});
      Object.assign(body.subject, {id: hit.subject_id, name: hit.subject_name, length: hit.best.subject_length});
      return {...body, hit: hit.id, query_molecule: state.result.query.molecule, subject_molecule: state.result.subject.molecule};
    },
    'GET result/sequence': (_, __, query) => {
      current(query.result);
      const owner = queries().find(row => row.id === query.id) || refuse(404, 'That sequence is not part of this result.');
      return sequence(owner.id, owner.ordinal, owner.name, query.full === '1', {role: query.role, unit: state.result.query_unit});
    },
    'POST result/export': (_, body) => {
      only(body, KEYS.export, 'An export request'); current(body.result); busy();
      const format = EXAMPLES.definitions.export_formats.find(f => f.id === body.format) || refuse(400, 'Unknown export format.');
      const scope = only(body.scope || {}, KEYS.scope, 'An export scope');
      if (format.whole_run && (scope.query_id != null || (scope.filter || '') !== '' || scope.selected != null)) refuse(400, 'XML and pairwise text always export the whole recorded report.');
      if (format.requires_overview && !state.result.has_overview) refuse(400, 'SVG export needs a result created with the overview.');
      if (body.options) { only(body.options, KEYS.options, 'Export options'); if (!format.delimited) refuse(400, 'Only CSV and TSV take field options.'); if (!body.options.fields.length) refuse(400, 'Choose distinct export fields appropriate for the row semantics.'); }
      const file = absolute(body.destination, 'The destination');
      return start('export', 'Exporting ' + format.id.toUpperCase(), () => { state.exported.push(file); return ['Export complete: ' + file.split('/').pop(), {export: {path: file, name: file.split('/').pop(), format: format.id}}]; });
    },
    'POST result/dismiss': (_, body) => { only(body, ['result'], 'The request'); current(body.result); busy(); return start('dismiss', 'Dismissing result', () => { state.result = null; return ['Result dismissed.']; }); },
    'POST pick-files': (_, body) => {
      only(body, ['role', 'paths'], 'The request');
      if (!['query', 'database'].includes(body.role)) refuse(400, 'The role must be query or database.');
      if (!body.paths && !state.desktop) refuse(400, R.no_dialog.body.error);
      if (!body.paths && state.pickCancelled) return {cancelled: true};
      const files = body.paths || state.picks.shift() || R.pick_files.body.files.map(file => file.path);
      for (const file of files) { absolute(file, `The input ${file}`); if (file.includes('missing')) refuse(400, `${file} does not exist or is not a regular file.`); }
      return {files: files.map(file => ({path: file, name: file.split('/').pop(), bytes: 4096}))};
    },
    'POST pick-folder': (_, body) => {
      only(body, ['path'], 'The request');
      if (!body.path && !state.desktop) refuse(400, R.no_dialog.body.error);
      if (!body.path && state.pickCancelled) return {cancelled: true};
      return {path: absolute(body.path || R.pick_folder.body.path, 'The folder')};
    },
    'POST pick-destination': (_, body) => {
      only(body, ['format', 'program', 'path'], 'The request');
      const format = EXAMPLES.definitions.export_formats.find(f => f.id === body.format) || refuse(400, 'Unknown export format.');
      if (!body.path && !state.desktop) refuse(400, R.no_dialog.body.error);
      if (!body.path && state.pickCancelled) return {cancelled: true};
      const program = body.program || state.result?.program || refuse(400, 'Name a program for the suggested file name.');
      const file = absolute(body.path || `/Volumes/Lab/exports/Kblast-local-${program}-2026-11-25.${format.extension}`, 'The destination');
      return {path: file, name: file.split('/').pop(), exists: file.includes('existing')};
    },
    'POST reveal': (_, body) => {
      only(body, ['path'], 'The request');
      if (body.path !== S.ready.library.root && !state.exported.includes(body.path)) refuse(400, R.reveal_refused.body.error);
      state.revealed = body.path;
      return {ok: true};
    },
    'POST close': (_, body) => {
      only(body, ['confirm'], 'The request');
      state.close = null;
      if (body.confirm !== true) return {closing: false};
      if (state.operation) { state.operation.cancelling = true; finish(); }
      state.result = null; state.closed = true;
      return {closing: state.desktop};
    },
  };
  function handle(method, pathname, query = {}, body) {
    const local = pathname.replace(/^\/api\/local\//, '');
    state.calls.push({method, path: local, query, body: clone(body)});
    const item = /^library\/([0-9A-F-]{36})\/(rename|delete|rebuild|sequences)(?:\/([^/]+))?$/.exec(local);
    const tool = /^toolchain\/(check|folder|source)$/.exec(local);
    try {
      let key = `${method} ${local}`, args = [null, body, query];
      if (tool) { key = 'POST toolchain'; args = [tool[1], body, query]; }
      else if (item && item[2] === 'sequences') { key = item[3] ? 'GET library/sequence' : 'GET library/sequences'; args = [null, body, query, item[1], item[3]]; }
      else if (item) { key = 'POST library/item'; args = [item[2], body, query, item[1]]; }
      if (!routes[key] || !key.startsWith(method + ' ')) return {status: 404, body: {error: 'No such Local BLAST route.'}};
      const answer = routes[key](...args);
      return answer && answer.status ? answer : {status: 200, body: answer};
    } catch (error) {
      if (error instanceof Refusal) return {status: error.status, body: error.body};
      throw error;
    }
  }
  return {state, handle, finish,
    stage(text) { state.operation.stage = text; },
    requestClose(reason = state.operation ? 'busy' : 'result', ncbi = false) { state.close = {reason, ncbi_active: ncbi}; },
    calls(pathname, method) { return state.calls.filter(call => call.path === pathname && (!method || call.method === method)); },
    last(pathname) { return state.calls.filter(call => call.path === pathname).pop(); }};
}

// ------------------------------------------------------------------------------ page
const NCBI = {'/api/config': {api_key_configured: false, email: '', data_directory: '/Volumes/Lab/KBioSuite/Kblast', desktop: false}, '/api/runs': {runs: [], active_id: null}};
const SCRIPTS = ['app.js', 'workspace.js', 'local-model.js', 'local.js'];

// Loads index.html and its scripts in order. Returns the document, the mock, the clock and a
// few helpers that perform what a user gesture performs.
async function loadPage(options = {}) {
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8').replace('__KBLAST_TOKEN__', 'test-token').replace('__VERSION__', '0.0.0');
  const document = parseDocument(html);
  const clock = createClock(), mock = options.mock || createMock(options), requests = [], clipboard = [], errors = [];
  async function fetch(url, init = {}) {
    const parsed = new URL(url, 'http://127.0.0.1');
    requests.push({url, method: init.method || 'GET'});
    if (init.headers?.['X-Kblast-Token'] !== 'test-token') mock.state.unauthenticated.push(url);
    if (options.offline) throw new TypeError('Load failed');
    let answer;
    if (parsed.pathname.startsWith('/api/local/')) {
      answer = options.missing ? {status: 404, body: null}
        : mock.handle(init.method || 'GET', parsed.pathname, Object.fromEntries(parsed.searchParams), init.body === undefined ? undefined : JSON.parse(init.body));
    } else answer = {status: NCBI[parsed.pathname] ? 200 : 404, body: NCBI[parsed.pathname] || {error: 'Unknown route.'}};
    const body = clone(answer.body);
    if (options.afterResponse) await options.afterResponse(parsed, body);
    return {ok: answer.status >= 200 && answer.status < 300, status: answer.status, json: async () => { if (body === null) throw new SyntaxError('Not JSON'); return body; }};
  }
  class MutationObserver {
    constructor(callback) { this.callback = callback; }
    observe(node, config) { node.observers.push({callback: this.callback, filter: config.attributeFilter}); }
  }
  const context = {document, fetch, URL, URLSearchParams, MutationObserver, Event: FakeEvent, location: {search: ''},
    console: {log() {}, warn() {}, error: (...args) => errors.push(args.join(' '))},
    navigator: {clipboard: {writeText: async text => { clipboard.push(text); }}},
    setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout, setInterval: clock.setInterval, clearInterval: clock.clearInterval};
  context.window = context;
  vm.createContext(context);
  for (const name of options.scripts || SCRIPTS) vm.runInContext(fs.readFileSync(path.join(STATIC, name), 'utf8'), context, {filename: name});
  await clock.settle();
  const $ = id => document.getElementById(id) || (() => { throw new Error('No element #' + id); })();
  const visible = node => { for (let up = node; up instanceof FakeElement; up = up.parentNode) if (up.hidden || (up.localName === 'dialog' && !up.open)) return false; return true; };
  const page = {document, window: context, mock, clock, requests, clipboard, errors, $, visible,
    text: id => $(id).textContent, shown: id => visible($(id)),
    async settle() { await clock.settle(); },
    async advance(ms) { await clock.advance(ms); },
    async click(target) { const node = typeof target === 'string' ? $(target) : target; if (!visible(node)) throw new Error('Clicked an element that is not shown: ' + (node.id || node.localName)); node.focus(); node.click(); await clock.settle(); },
    async type(id, value, event = 'input') { $(id).focus(); $(id).value = value; $(id).dispatchEvent(new FakeEvent(event)); await clock.settle(); },
    async choose(id, value) { $(id).value = value; $(id).dispatchEvent(new FakeEvent('change')); await clock.settle(); },
    async key(target, key, init = {}) { const event = new FakeEvent('keydown', {key, ...init}); (typeof target === 'string' ? $(target) : target).dispatchEvent(event); await clock.settle(); return event; },
    async escape(id) { const dialog = $(id); if (dialog.dispatchEvent(new FakeEvent('cancel', {bubbles: false}))) dialog.close(); await clock.settle(); },
    async openLocal() { await page.click('workspace-tab-local'); await clock.advance(0); },
    // Lets the running mock operation end and the page see it.
    async finish(how) { mock.finish(how); await clock.advance(1600); },
    localCalls: () => requests.filter(request => request.url.startsWith('/api/local/')),
    ncbiCalls: () => requests.filter(request => !request.url.startsWith('/api/local/')),
  };
  return page;
}

module.exports = {EXAMPLES, STATIC, ROOT, createMock, loadPage, parseDocument, residues};
