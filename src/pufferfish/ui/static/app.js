'use strict';
/* pufferfish dashboard. All data is inserted as text nodes, never as HTML. Writes go through send() (CSRF token). */

const main = document.getElementById('main');
const TZ = 'Europe/Berlin';
const fDateTime = new Intl.DateTimeFormat('en-GB', {timeZone: TZ, dateStyle: 'medium', timeStyle: 'medium'});
const fDay = new Intl.DateTimeFormat('en-GB', {timeZone: TZ, weekday: 'long', day: 'numeric', month: 'long', year: 'numeric'});
const fTime = new Intl.DateTimeFormat('en-GB', {timeZone: TZ, hour: '2-digit', minute: '2-digit'});

// ---------------------------------------------------------------- helpers

// replaceChildren() would print null/false as text; views build child lists with `cond ? node : null`.
const nativeReplace = Element.prototype.replaceChildren;
Element.prototype.replaceChildren = function (...kids) {
  nativeReplace.apply(this, kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false));
};

function add(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k === null || k === undefined || k === false) continue;
    el.append(k.nodeType ? k : document.createTextNode(String(k)));
  }
}
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'value') el.value = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  add(el, kids);
  return el;
}
const SVG = 'http://www.w3.org/2000/svg';
function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v); else el.setAttribute(k, v);
  }
  add(el, kids);
  return el;
}
function date(ts) { return new Date(String(ts).replace(/(\.\d{3})\d+/, '$1')); }
function ago(ts) {
  if (!ts) return '–';
  const sec = Math.round((Date.now() - date(ts)) / 1000);
  if (sec < 5) return 'just now';
  if (sec < 60) return sec + ' s ago';
  if (sec < 3600) return Math.round(sec / 60) + ' min ago';
  if (sec < 86400) return Math.round(sec / 3600) + ' h ago';
  return Math.round(sec / 86400) + ' d ago';
}
function when(ts) { return ts ? h('span', {title: fDateTime.format(date(ts)), class: 'nowrap'}, ago(ts)) : '–'; }
function until(ts) {
  const sec = Math.round((date(ts) - Date.now()) / 1000);
  return sec <= 0 ? 'expired' : sec < 90 ? 'in ' + sec + ' s' : sec < 5400 ? 'in ' + Math.round(sec / 60) + ' min' : 'in ' + Math.round(sec / 3600) + ' h';
}
function dur(sec) {
  if (sec === null || sec === undefined) return '–';
  if (sec < 90) return Math.round(sec) + ' s';
  if (sec < 5400) return Math.round(sec / 60) + ' min';
  return (sec / 3600).toFixed(1) + ' h';
}
function hue(name) { let x = 0; for (const c of String(name)) x = (x * 31 + c.charCodeAt(0)) % 360; return x; }
function color(name) { return `hsl(${hue(name)} 62% 58%)`; }
function agent(name) {
  const e = h('span', {class: 'agent'}, name);
  e.style.setProperty('--c', color(name));
  return e;
}
function badge(status, extra) {
  return h('span', {class: 'badge st-' + String(status).replace(/\W/g, '_') + (extra ? ' ' + extra : '')}, status);
}
function itemTitle(it) {
  const b = it.body || {};
  return b.title || b.name || (b.step && (b.title || b.step)) || b.text || `item ${it.id}`;
}
function link(href, ...kids) { return h('a', {href}, ...kids); }
function itemLink(it) { return link(`#/items/${it.id}`, itemTitle(it)); }
function table(head, rows, empty) {
  if (!rows.length) return h('div', {class: 'empty'}, empty || 'Nothing here.');
  return h('div', {class: 'tablewrap'}, h('table', {},
    h('thead', {}, h('tr', {}, head.map(c => h('th', {}, c)))),
    h('tbody', {}, rows.map(r => h('tr', {}, r.map(c => h('td', {}, c)))))));
}
function section(title, ...body) { return [h('h2', {}, title), ...body]; }
function pre(v) { return h('pre', {}, typeof v === 'string' ? v : JSON.stringify(v, null, 2)); }
function kv(obj) {
  const dl = h('dl', {class: 'kv'});
  for (const [k, v] of Object.entries(obj || {})) {
    dl.append(h('dt', {}, k));
    dl.append(h('dd', {}, typeof v === 'object' && v !== null ? pre(v) : String(v)));
  }
  return dl;
}
function card(n, label, cls) { return h('div', {class: 'card ' + (cls || '')}, h('div', {class: 'n'}, n), h('div', {class: 'l'}, label)); }
function sig(x) { return JSON.stringify(x); }

async function api(path) {
  const r = await fetch('/ui/api/' + path, {credentials: 'same-origin'});
  if (r.status === 401) { location.href = '/ui/login'; throw new Error('signed out'); }
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
  return r.json();
}

/** A view that loads one endpoint and repaints a container; `paint(data, box)` fills it. */
function simple(title, path, paint, controls) {
  const box = h('div');
  let last = '';
  const view = {
    title,
    el: h('div', {}, h('h1', {}, title), controls || null, box),
    async refresh() {
      const data = await api(typeof path === 'function' ? path() : path);
      const now = sig(data);
      if (now === last) return;
      last = now;
      box.replaceChildren(...[].concat(paint(data, view)));
    },
    reset() { last = ''; return view.refresh(); },
  };
  return view;
}

// ---------------------------------------------------------------- overview

function eventList(events) {
  if (!events.length) return h('div', {class: 'empty'}, 'No activity yet.');
  return h('ul', {class: 'feed'}, events.map(e => h('li', {},
    h('span', {class: 'when'}, when(e.ts)),
    h('span', {}, agent(e.agent), ' ', e.text.startsWith(e.agent) ? e.text.slice(e.agent.length) : e.text))));
}
function itemRows(list, extra) {
  return table(['Item', 'Space', 'Status', 'Assignee', extra || 'Updated'], list.map(it => [
    itemLink(it), it.space, badge(it.status), it.assignee ? agent(it.assignee) : '–',
    extra === 'Lease' ? (it.lease ? until(it.lease.until) : 'expired ' + ago(it.updated_at)) : when(it.updated_at)]));
}

// ---------------------------------------------------------------- inbox: what needs you

/** A toast with an optional Undo that stays for a few seconds. */
function toast(message, undo) {
  document.querySelectorAll('.toast').forEach(t => t.remove());
  const el = h('div', {class: 'toast'}, h('span', {}, message));
  const close = () => el.remove();
  if (undo) el.append(h('button', {onclick: async () => { try { await undo(); } catch (e) { alert(e.message); } close(); }}, 'Undo'));
  el.append(h('button', {class: 'x', title: 'Dismiss', onclick: close}, '×'));
  document.body.append(el);
  setTimeout(close, 10000);
}
/** Put a deleted note back (the version moved on when it was archived, so read it fresh). */
async function undeleteItem(id) {
  const d = await api(`items/${id}`);
  await send(`items/${id}/update`, {expected_version: d.item.version, status: 'open'});
}

function reviewRow(e, after) {
  const detail = h('div', {class: 'vdetail'}); detail.hidden = true;
  const verb = e.deleted ? 'deleted' : e.created ? 'created' : e.actions.includes('note.move') && e.actions.length === 1 ? 'moved' : 'edited';
  const show = h('button', {onclick: async () => {
    detail.hidden = !detail.hidden;
    if (detail.hidden || detail.childNodes.length) return;
    const revs = await api(`items/${e.item}/revisions`);
    const now = revs.find(r => r.version === e.current_version), older = e.before_version ? revs.find(r => r.version === e.before_version) : null;
    detail.replaceChildren(now ? (older ? diffView(versionText(older), versionText(now)) : pre(versionText(now))) : h('div', {class: 'muted small'}, 'No stored version to compare.'));
  }}, e.created ? 'Content' : 'Changes');
  const revert = h('button', {title: e.deleted ? 'Put the note back' : e.created ? 'Delete the note again' : 'Go back to the version before these edits', onclick: async () => {
    try {
      if (e.deleted) { await undeleteItem(e.item); }
      else if (e.created) { await send('notes/delete', {space: e.space, path: e.path}); }
      else if (e.before_version) { await send(`items/${e.item}/restore`, {version: e.before_version, expected_version: e.current_version}); }
      else return alert('Nothing earlier to go back to.');
      await send('review/done', {seq: e.last_seq, item: e.item}); toast(`Reverted ${e.path || e.title}`); await after();
    } catch (err) { alert(err.message); }
  }}, e.deleted ? 'Restore' : 'Revert');
  const ok = h('button', {class: 'primary', title: 'Mark as seen', onclick: async () => { await send('review/done', {seq: e.last_seq, item: e.item}); await after(); }}, 'OK');
  return h('div', {class: 'result'},
    h('div', {class: 'row'}, link(`#/items/${e.item}`, e.path || e.title), ' ', badge(verb, verb === 'deleted' ? 'st-warn' : ''), ' ',
      ...e.agents.map(a => [agent(a), ' ']), h('span', {class: 'muted small'}, `${e.changes} change${e.changes > 1 ? 's' : ''} · `, when(e.ts))),
    h('div', {class: 'row'}, show, ' ', revert, ' ', ok), detail);
}

async function inboxView() {
  const v = simple('Inbox', 'inbox', d => {
    const again = () => v.reset();
    const attention = d.attention.length;
    const parts = [];
    if (!d.chain.ok) parts.push(h('div', {class: 'panel bad-text'}, h('strong', {}, 'The audit chain is broken. '), link('#/audit', 'Open the audit log')));
    if (d.approvals.length) parts.push(h('div', {class: 'panel'}, h('h2', {}, `Waiting for your decision (${d.approvals.length})`),
      ...d.approvals.map(x => h('div', {class: 'result'}, h('strong', {}, x.title), ' ', h('span', {class: 'muted small'}, `${x.space} · `), link(`#/runs/${x.run}`, x.run_title),
        h('span', {class: 'muted small'}, ` · ${ago(x.waiting_since)}`), x.description ? h('p', {}, x.description) : null, decideBox(x.run, x.step, again)))));
    if (d.session_approvals && d.session_approvals.length) parts.push(h('div', {class: 'panel'}, h('h2', {}, `Agents asking to run a tool (${d.session_approvals.length})`),
      ...d.session_approvals.map(a => approvalCard(a, again, true))));
    if (d.review && d.review.edits.length) parts.push(h('div', {class: 'panel'},
      h('div', {class: 'row'}, h('h2', {}, `Agent edits to review (${d.review.edits.length})`),
        h('button', {title: 'Mark everything as seen', onclick: async () => { await send('review/done', {seq: d.review.head}); again(); }}, 'Mark all as seen')),
      h('p', {class: 'muted small'}, `Notes agents changed in the last ${d.review.days} days. Every version is kept, so Revert is safe.`),
      ...d.review.edits.map(e => reviewRow(e, again))));
    if (attention) parts.push(h('div', {class: 'panel'}, h('h2', {}, `Needs attention (${attention})`), d.attention.map(a => h('div', {class: 'attn'},
      badge(a.kind === 'stale' ? 'stale' : a.kind, a.kind === 'stale' || a.kind === 'failed' ? 'st-bad' : 'st-warn'),
      itemLink(a.item), h('span', {class: 'muted'}, `${a.title} · ${a.item.space} · `, a.item.assignee ? agent(a.item.assignee) : 'unassigned', ' · ', when(a.item.updated_at))))));
    if (!parts.length) parts.push(h('div', {class: 'empty'}, 'Nothing needs you. ', link('#/notes', 'Open the knowledge base →')));
    return parts;
  });
  return v;
}

async function overview() {
  const v = simple('System status', 'overview', d => {
    const stale = d.attention.filter(a => a.kind === 'stale').length;
    const chain = d.chain;
    return [
      h('div', {class: 'cards'},
        card(chain.ok ? 'OK' : 'BROKEN', `Audit chain · ${chain.events} events · checked ${ago(chain.checked_at)}`, chain.ok ? 'ok' : 'bad'),
        card(d.attention.length, 'Need attention', d.attention.length ? 'warn' : 'ok'),
        card(d.running_jobs.length, 'Running jobs'), card(d.active_runs.length, 'Active process runs'),
        card(d.denials_24h, 'Denied/failed logins · 24 h', d.denials_24h ? 'warn' : ''),
        card(d.counts.agents, 'Agents'), card(d.counts.messages, 'Messages'), card(d.counts.items, 'Items'), card(d.counts.spaces, 'Spaces')),
      ...section('Needs attention', d.attention.length
        ? h('div', {class: 'panel'}, d.attention.map(a => h('div', {class: 'attn'},
            badge(a.kind === 'stale' ? 'stale' : a.kind, a.kind === 'stale' || a.kind === 'failed' ? 'st-bad' : 'st-warn'),
            itemLink(a.item), h('span', {class: 'muted'}, `${a.title} · ${a.item.space} · `, a.item.assignee ? agent(a.item.assignee) : 'unassigned', ' · ', when(a.item.updated_at)))))
        : h('div', {class: 'empty'}, 'All clear.')),
      ...section('Running jobs', d.running_jobs.length ? table(['Job', 'Host', 'Progress', 'Message', 'Heartbeat'], d.running_jobs.map(j => [
        itemLink(j), j.body.host || '–', progress(j.body.progress), j.body.message || '', j.stale ? badge('stale') : when(j.updated_at)])) : h('div', {class: 'empty'}, 'No job is running.')),
      ...section('Active process runs', d.active_runs.length ? table(['Run', 'Process', 'Status', 'Steps'], d.active_runs.map(r => [
        link(`#/runs/${r.id}`, itemTitle(r)), r.space, badge(r.status), stepCounts(r.step_counts)])) : h('div', {class: 'empty'}, 'No runs in progress.')),
      ...section('Latest activity', h('div', {class: 'panel'}, eventList(d.events), h('div', {class: 'small'}, link('#/audit', 'Open the full audit log →')))),
    ];
  });
  return v;
}
function progress(p) {
  if (p === undefined || p === null) return '–';
  const bar = h('div', {class: 'bar', title: Math.round(p * 100) + ' %'}, h('i'));
  bar.firstChild.style.width = Math.max(0, Math.min(1, p)) * 100 + '%';
  return bar;
}
function stepCounts(c) {
  return Object.entries(c || {}).map(([k, n]) => h('span', {}, badge(`${n} ${k}`, 'st-' + k), ' '));
}

// ---------------------------------------------------------------- chats

function renderText(text) {
  return text.split(/(@[a-z0-9][a-z0-9_-]*)/g).map((p, i) => i % 2 ? h('span', {class: 'mention'}, p) : p);
}

async function chats(id) {
  id = id ? Number(id) : null;
  let list = [], filter = '', open = null, msgs = [], older = false, lastSig = '', query = '';
  const listBox = h('div', {class: 'items'});
  const paneHead = h('header');
  const msgBox = h('div', {class: 'msgs'});
  const draft = h('textarea', {rows: 2, placeholder: 'Write to the board… (Enter sends, Shift+Enter: new line, @agent mentions)'});
  const composer = h('div', {class: 'composer'}, draft, h('button', {class: 'primary', onclick: sendMsg}, 'Send'));
  composer.hidden = true;
  async function sendMsg() {
    const text = draft.value.trim();
    if (!text) return;
    try { await send(`chats/${id}/post`, {text}); draft.value = ''; await refreshOpen(false); paintMsgs('bottom'); } catch (e) { alert(e.message); }
  }
  draft.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMsg(); } });
  const el = h('div', {class: 'contents'},
    h('div', {class: 'chats-list'},
      h('div', {class: 'search'}, h('input', {type: 'search', placeholder: 'Search conversations…', oninput: e => { filter = e.target.value.toLowerCase(); paintList(); }})),
      listBox),
    h('div', {class: 'pane'}, paneHead, msgBox, composer));

  function paintList() {
    const shown = list.filter(c => !filter || (c.label + ' ' + (c.last ? c.last.text : '')).toLowerCase().includes(filter));
    listBox.replaceChildren(...(shown.length ? shown.map(c => {
      const a = h('a', {class: 'conv' + (c.id === id ? ' on' : ''), href: `#/chats/${c.id}`},
        h('div', {class: 'avatar'}, c.type === 'dm' ? '✉' : '#'),
        h('div', {class: 'meta'},
          h('div', {class: 'row'}, h('span', {class: 'name'}, c.label), h('span', {class: 'small muted'}, c.last ? ago(c.last.ts) : '')),
          h('div', {class: 'last'}, c.private ? '🔒 ' : '', c.last ? `${c.last.author}: ${c.last.text}` : 'No messages')));
      a.firstChild.style.setProperty('--c', color(c.name));
      return a;
    }) : [h('div', {class: 'empty pad'}, 'No conversations.')]));
  }

  function paintMsgs(keepScroll) {
    const atBottom = msgBox.scrollHeight - msgBox.scrollTop - msgBox.clientHeight < 80;
    const prevHeight = msgBox.scrollHeight;
    const space = open.space;
    const left = space.type === 'dm' ? space.members[0] && space.members[0].agent : null;
    const out = [];
    if (older) out.push(h('button', {class: 'btn center', onclick: loadOlder}, 'Load older messages'));
    let day = '';
    const q = query.toLowerCase();
    for (const m of msgs) {
      if (q && !(m.text + ' ' + m.author).toLowerCase().includes(q)) continue;
      const d = fDay.format(date(m.ts));
      if (d !== day) { day = d; out.push(h('div', {class: 'day'}, d)); }
      const right = space.type === 'dm' && m.author !== left;
      const other = space.type === 'dm' ? space.members.map(x => x.agent).find(a => a !== m.author) : null;
      const read = space.type === 'dm' ? m.acked_by.some(a => a.agent === other) : m.acked_by.length > 0;
      const tickTitle = m.acked_by.length ? 'Read by ' + m.acked_by.map(a => `${a.agent} (${fDateTime.format(date(a.at))})`).join(', ') : 'Not read by anyone yet';
      const b = h('div', {class: 'bubble' + (right ? ' right' : ''), id: 'm' + m.id},
        h('div', {class: 'who'}, m.author),
        m.reply_to ? h('div', {class: 'quote'}, h('b', {}, m.reply_to.author), ' ', m.reply_to.text) : null,
        h('div', {class: 'text'}, renderText(m.text)),
        h('div', {class: 'foot'}, h('span', {title: fDateTime.format(date(m.ts))}, fTime.format(date(m.ts))),
          h('span', {class: 'tick' + (read ? ' read' : ''), title: tickTitle}, read ? '✓✓' : '✓', space.type !== 'dm' && m.acked_by.length ? ' ' + m.acked_by.length : '')));
      b.style.setProperty('--c', color(m.author));
      if (b.firstChild) b.firstChild.style.setProperty('--c', color(m.author));
      if (m.reply_to) b.querySelector('.quote').style.setProperty('--c', color(m.reply_to.author));
      out.push(b);
    }
    if (!msgs.length) out.push(h('div', {class: 'empty'}, 'No messages in this conversation.'));
    msgBox.replaceChildren(...out);
    if (keepScroll === 'older') msgBox.scrollTop = msgBox.scrollHeight - prevHeight;
    else if (atBottom || keepScroll === 'bottom') msgBox.scrollTop = msgBox.scrollHeight;
  }

  function paintHead() {
    const sp = open.space;
    paneHead.replaceChildren(
      h('a', {class: 'btn back', href: '#/chats'}, '←'),
      h('strong', {}, sp.label), sp.private ? badge('private', 'st-private') : null, sp.archived ? badge('archived') : null,
      h('span', {class: 'muted small'}, sp.type === 'dm' ? 'direct message' : 'board', sp.description ? ' · ' + sp.description : ''),
      h('span', {class: 'grow'}),
      h('input', {type: 'search', placeholder: 'Search in this chat…', value: query, oninput: e => { query = e.target.value; paintMsgs(); }}));
  }

  async function loadOlder() {
    const r = await api(`chats/${id}?before=${msgs[0].id}&limit=100`);
    msgs = r.messages.concat(msgs); older = r.has_older; paintMsgs('older');
  }

  async function refreshOpen(first) {
    if (!id) return;
    if (first || !open) {
      open = await api(`chats/${id}?limit=100`);
      msgs = open.messages; older = open.has_older; paintHead(); paintMsgs('bottom');
      composer.hidden = open.space.type !== 'board' || open.space.archived;
      main.classList.add('open');
      return;
    }
    // read receipts change without new messages, so reload the visible tail
    const tail = await api(`chats/${id}?limit=${Math.max(30, msgs.length)}`);
    const fresh = sig(tail.messages);
    if (fresh !== lastSig) { lastSig = fresh; msgs = tail.messages; older = tail.has_older; open = tail; paintMsgs(); }
  }

  return {
    title: 'Chats', chat: true, el,
    async refresh() {
      const l = await api('chats');
      if (sig(l) !== sig(list)) { list = l; paintList(); }
      await refreshOpen(false);
    },
    async start() {
      list = await api('chats'); paintList();
      if (id) await refreshOpen(true);
      else paneHead.replaceChildren(h('span', {class: 'muted'}, 'Select a conversation.'));
    },
  };
}

// ---------------------------------------------------------------- lists and items

async function listsIndex() {
  const v = simple('Lists', 'lists', ls => table(['List', 'Type', 'Visibility', 'Members', 'Counts', 'Created'], ls.map(l => [
    link(`#/lists/${l.id}`, l.label), l.item_type, l.private ? badge('private', 'st-private') : 'public',
    l.members.map(m => [agent(m.agent), ' ']), stepCounts(l.counts), when(l.created_at)]), 'No lists yet.'),
    h('div', {class: 'toolbar'}, h('button', {class: 'primary', onclick: () => newList('note_list')}, 'New list or board')));
  return v;
}

async function listView(id) {
  let status = '', mode = 'table';
  const chips = h('div', {class: 'toolbar'});
  let space = null, editing = false;
  const editorBox = h('div');
  const v = simple('List', () => `lists/${id}` + (status ? `?status=${encodeURIComponent(status)}` : ''), (d, view) => {
    document.title = d.space.label;
    const first = !space;
    space = d.space;
    if (first) paintChips();
    view.el.firstChild.textContent = `${d.space.label} · ${d.space.item_type}`;
    const items = d.items;
    const content = mode === 'kanban' ? kanban(items) : table(['#', 'Item', 'Status', 'Assignee', 'Lease', 'Version', 'Updated'], items.map(it => [
      it.id, itemLink(it), badge(it.status, it.stale ? 'st-stale' : ''), it.assignee ? agent(it.assignee) : '–',
      it.lease ? [agent(it.lease.owner), ' ', until(it.lease.until)] : (it.stale ? 'expired' : '–'), it.version, when(it.updated_at)]), 'No items.');
    return [d.space.description ? h('p', {class: 'muted'}, d.space.description) : null, content];
  });
  const statuses = ['', 'open', 'in_progress', 'blocked', 'done', 'failed', 'cancelled', 'archived'];
  async function create() {
    if (space.item_type === 'note') { location.hash = `#/notes?space=${encodeURIComponent(space.label)}`; return; }
    if (space.item_type === 'document') { location.hash = `#/upload?space=${encodeURIComponent(space.label)}`; return; }
    editing = true;
    editorBox.replaceChildren(await itemEditor(null, space.label, space.item_type, r => {
      editing = false; editorBox.replaceChildren(); if (r) v.reset();
    }));
  }
  async function archive() {
    if (!confirm(`Archive ${space.label}? Agents can no longer see or change it; its history stays.`)) return;
    try { await send(`spaces/${space.id}/archive`); location.hash = '#/lists'; } catch (e) { alert(e.message); }
  }
  const paintChips = () => chips.replaceChildren(
    space && !space.archived && !['job'].includes(space.item_type)
      ? h('button', {class: 'primary', onclick: create}, space.item_type === 'document' ? 'Upload' : space.item_type === 'note' ? 'Open notes' : 'New item') : null,
    ...statuses.map(st => h('button', {class: 'chip' + (status === st ? ' on' : ''), onclick: () => { status = st; paintChips(); v.reset(); }}, st || 'all')),
    h('span', {class: 'grow'}),
    h('button', {class: 'chip' + (mode === 'table' ? ' on' : ''), onclick: () => { mode = 'table'; paintChips(); v.reset(); }}, 'Table'),
    h('button', {class: 'chip' + (mode === 'kanban' ? ' on' : ''), onclick: () => { mode = 'kanban'; paintChips(); v.reset(); }}, 'Kanban'),
    space && !space.archived ? h('button', {class: 'chip', onclick: archive}, 'Archive list') : null);
  paintChips();
  v.el.insertBefore(chips, v.el.children[1]);
  v.el.insertBefore(editorBox, v.el.children[2]);
  const refresh = v.refresh;
  v.refresh = () => editing ? Promise.resolve() : refresh();
  return v;
}
function kanban(items) {
  const cols = [['open', 'Open'], ['in_progress', 'In progress'], ['blocked', 'Blocked'], ['done', 'Done'], ['failed', 'Failed'], ['cancelled', 'Cancelled']];
  return h('div', {class: 'kanban'}, cols.map(([st, label]) => {
    const here = items.filter(i => i.status === st);
    return h('div', {class: 'col'}, h('h3', {}, `${label} · ${here.length}`), here.map(it => h('div', {class: 'k'},
      itemLink(it), h('div', {class: 'small muted'}, it.assignee ? agent(it.assignee) : 'unassigned', ' · ', when(it.updated_at)))));
  }));
}

function historyList(history) {
  return history.length ? table(['When', 'Who', 'What', 'Changes'], history.slice().reverse().map(e => [
    when(e.ts), agent(e.agent), e.action, (e.payload.changes || []).join(', ') + (e.payload.version ? ` → v${e.payload.version}` : '')])) : h('div', {class: 'empty'}, 'No history.');
}

async function itemView(id) {
  let editing = false;
  const editorBox = h('div');
  const v = simple('Item', `items/${id}`, d => {
    const it = d.item;
    document.title = itemTitle(it);
    const canEdit = !READONLY_TYPES.includes(it.type);
    async function startEdit() {
      editing = true;
      const done = r => { editing = false; editorBox.replaceChildren(); v.el.lastChild.hidden = false; if (r) v.reset(); };
      const listType = it.type;
      editorBox.replaceChildren(it.type === 'note' ? noteEditor(it, it.space, done) : await itemEditor(it, it.space, listType, done));
      v.el.lastChild.hidden = true;
    }
    async function remove() {
      
      try {
        await send('notes/delete', {space: it.space, path: it.body.path}); v.reset();
        toast(`Deleted ${it.body.path}`, async () => { await undeleteItem(it.id); location.reload(); });
      } catch (e) { alert(e.message); }
    }
    async function undelete() {
      try { await send(`items/${it.id}/update`, {expected_version: it.version, status: 'open'}); v.reset(); } catch (e) { alert(e.message); }
    }
    return [
      h('div', {class: 'panel'},
        h('div', {class: 'toolbar right-tools'},
          canEdit && it.status !== 'archived' ? h('button', {class: 'primary', onclick: startEdit}, 'Edit') : null,
          it.type === 'note' && it.status !== 'archived' ? h('button', {onclick: remove}, 'Delete') : null,
          it.status === 'archived' && it.type === 'note' ? h('button', {class: 'primary', onclick: undelete}, 'Restore note') : null,
          it.type === 'note' ? link(`#/notes?space=${encodeURIComponent(it.space)}`, 'All notes') : null),
        h('h1', {}, itemTitle(it), ' ', badge(it.status, it.stale ? 'st-stale' : '')),
        kv({space: it.space, type: it.type, assignee: it.assignee || '–', version: it.version,
          lease: it.lease ? `${it.lease.owner} (${until(it.lease.until)})` : (it.stale ? 'expired – abandoned' : 'none'),
          created: `${it.created_by}, ${fDateTime.format(date(it.created_at))}`, updated: fDateTime.format(date(it.updated_at))}),
        it.parent ? h('p', {}, link(`#/runs/${it.parent}`, '← process run')) : null,
        it.type === 'process_run' ? h('p', {}, link(`#/runs/${it.id}`, 'Open as step graph →')) : null),
      ...itemBody(it, d.links),
      ...(d.children.length ? section('Steps', itemRows(d.children)) : []),
      ...linkSections(d.links),
      ...relatedSection(d.related),
      ...(canEdit ? section('Versions', versionsSection(it, () => v.reset())) : []),
      ...section('History', historyList(d.history)),
    ];
  });
  v.el.insertBefore(editorBox, v.el.lastChild);
  const refresh = v.refresh;
  v.refresh = () => editing ? Promise.resolve() : refresh();
  return v;
}
/** Notes (a long text field) read as text with working links; everything else stays a JSON dump. */
function itemBody(it, links) {
  const b = it.body || {};
  if (it.type === 'document') {
    const {title, filename, mime, size, sha256, pages, text_status, ...rest} = b;
    return [...section('Document', docPanel(it, links)), ...(Object.keys(rest).length ? section('Details', kv(rest)) : [])];
  }
  const textKey = typeof b.content === 'string' ? 'content' : null;
  if (!textKey) return section('Body', pre(it.body));
  const {[textKey]: text, ...rest} = b;
  return [...section('Body', Object.keys(rest).length ? kv(rest) : null), h('div', {class: 'note'}, rich(text, links && links.outgoing))];
}

// ---------------------------------------------------------------- processes

/** Approve / reject buttons for one waiting step. */
function decideBox(run, step, after) {
  const comment = h('input', {type: 'text', placeholder: 'Comment (optional)', class: 'grow'});
  const go = async decision => {
    try { await send(`runs/${run}/decide`, {step, decision, comment: comment.value}); await after(); } catch (e) { alert(e.message); }
  };
  return h('div', {class: 'row'}, comment, h('button', {onclick: () => go('approve')}, 'Approve'), h('button', {onclick: () => go('reject')}, 'Reject'));
}

function triggerLine(t) {
  const when_ = t.kind === 'schedule' ? (t.config.cron ? `cron ${t.config.cron}${t.config.tz ? ' ' + t.config.tz : ''}` : `every ${t.config.every_seconds} s`)
    : t.kind === 'webhook' ? `POST /hooks/${t.id}` : `${t.config.actions.join(', ')} in ${t.config.space}`;
  return [t.name, t.kind, when_, t.enabled ? badge('on') : badge('off', 'st-stale'), t.next_due ? when(t.next_due) : '–', t.last_fired_at ? when(t.last_fired_at) : '–', t.fires,
    t.last_error ? h('span', {class: 'bad-text'}, t.last_error) : ''];
}

async function processesView() {
  const wait = h('div');
  const paintWait = async () => {
    const a = await api('approvals');
    wait.replaceChildren(...(a.length ? [h('div', {class: 'panel'}, h('h2', {}, `Waiting for your decision (${a.length})`),
      ...a.map(x => h('div', {class: 'result'}, h('strong', {}, x.title), ' ', h('span', {class: 'muted small'}, `${x.space} · `), link(`#/runs/${x.run}`, x.run_title),
        h('span', {class: 'muted small'}, ` · ${ago(x.waiting_since)}`), x.description ? h('p', {}, x.description) : null,
        x.inputs && Object.keys(x.inputs).length ? h('pre', {class: 'small'}, JSON.stringify(x.inputs, null, 1)) : null,
        decideBox(x.run, x.step, paintWait))))] : []));
  };
  paintWait().catch(() => {});
  const view = await simple('Processes', 'processes', ps => ps.length ? ps.map(p => [
    h('h2', {}, p.label, p.private ? ' 🔒' : ''),
    p.definition ? h('p', {class: 'muted'}, p.definition.steps.map(st => st.id + (st.needs.length ? ` ← ${st.needs.join(', ')}` : '')).join('  ·  ')) : null,
    p.triggers && p.triggers.length ? table(['Trigger', 'Kind', 'When', 'State', 'Next', 'Last fired', 'Runs', 'Error'], p.triggers.map(triggerLine)) : null,
    table(['Run', 'Status', 'Steps', 'Started by', 'Updated'], p.runs.map(r => [link(`#/runs/${r.id}`, `${itemTitle(r)} (#${r.id})`), badge(r.status), stepCounts(r.step_counts), agent(r.created_by), when(r.updated_at)]), 'No runs yet.')])
    : h('div', {class: 'empty'}, 'No process definitions yet.'));
  view.el.insertBefore(wait, view.el.children[1] || null);
  return view;
}

function graph(steps, openItem) {
  const byId = Object.fromEntries(steps.map(st => [st.body.step, st]));
  const depth = {};
  const dep = id => depth[id] !== undefined ? depth[id] : (depth[id] = byId[id] ? 1 + Math.max(-1, ...(byId[id].body.needs || []).map(dep)) : 0);
  steps.forEach(st => dep(st.body.step));
  const cols = {};
  steps.forEach(st => { (cols[depth[st.body.step]] = cols[depth[st.body.step]] || []).push(st); });
  const W = 190, H = 58, GX = 70, GY = 22, pos = {};
  let rows = 0;
  Object.entries(cols).forEach(([c, list]) => { rows = Math.max(rows, list.length); list.forEach((st, i) => { pos[st.body.step] = {x: 12 + c * (W + GX), y: 12 + i * (H + GY)}; }); });
  const width = 24 + (Object.keys(cols).length) * (W + GX), height = 24 + rows * (H + GY);
  const svg = s('svg', {width, height, viewBox: `0 0 ${width} ${height}`});
  svg.append(s('defs', {}, s('marker', {id: 'arrow', viewBox: '0 0 10 10', refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: 'auto'}, s('path', {d: 'M0,0 L10,5 L0,10 z', fill: 'currentColor', class: 'arrowhead'}))));
  for (const st of steps) for (const n of st.body.needs || []) {
    if (!pos[n]) continue;
    const a = pos[n], b = pos[st.body.step];
    svg.append(s('path', {class: 'edge', 'marker-end': 'url(#arrow)', d: `M${a.x + W},${a.y + H / 2} C${a.x + W + GX / 2},${a.y + H / 2} ${b.x - GX / 2},${b.y + H / 2} ${b.x},${b.y + H / 2}`}));
  }
  const clip = (t, n) => t.length > n ? t.slice(0, n - 1) + '…' : t;
  for (const st of steps) {
    const p = pos[st.body.step];
    const g = s('g', {class: 'pointer', onclick: () => openItem(st.id)},
      s('rect', {class: 'node ' + st.status, x: p.x, y: p.y, width: W, height: H, rx: 8}),
      s('text', {x: p.x + 10, y: p.y + 22}, clip(st.body.title || st.body.step, 26)),
      s('text', {class: 'sub', x: p.x + 10, y: p.y + 42}, `${st.body.step} · ${st.status}${st.assignee ? ' · ' + st.assignee : ''}${st.stale ? ' · stale' : ''}`));
    g.append(s('title', {}, `${st.body.title}\n${st.status}${st.assignee ? '\nassignee: ' + st.assignee : ''}`));
    svg.append(g);
  }
  return h('div', {class: 'graph'}, svg);
}

async function runView(id) {
  return simple('Process run', `runs/${id}`, d => {
    const r = d.run;
    return [
      h('div', {class: 'panel'}, h('h1', {}, itemTitle(r), ' ', badge(r.status)),
        kv({process: r.space, started: `${r.created_by}, ${fDateTime.format(date(r.created_at))}`, updated: fDateTime.format(date(r.updated_at)), inputs: r.body.inputs || '–'})),
      ...d.steps.filter(st => st.body.approval && st.status === 'open').map(st => h('div', {class: 'panel'}, h('h2', {}, `Waiting for your decision: ${st.body.title}`),
        st.body.description ? h('p', {}, st.body.description) : null, decideBox(r.id, st.body.step, () => location.reload()))),
      ...section('Steps', graph(d.steps, sid => { location.hash = `#/items/${sid}`; })),
      ...section('Step list', itemRows(d.steps)),
      ...section('History', historyList(d.history)),
    ];
  });
}

// ---------------------------------------------------------------- jobs

async function jobsView() {
  return simple('Jobs', 'jobs', d => [
    ...section('By name', table(['Job', 'Runs', 'Done', 'Failed', 'Avg duration', 'Last status', 'Last run'], d.by_name.map(j => [
      j.name, j.runs, j.done, j.failed ? h('span', {class: 'bad-text'}, j.failed) : 0, dur(j.avg_seconds), badge(j.last_status.replace(' (stale)', ''), j.last_status.includes('stale') ? 'st-stale' : ''), when(j.last_at)]), 'No jobs yet.')),
    ...section('Recent runs', table(['Job', 'Host', 'Status', 'Progress', 'Message', 'Duration', 'Started'], d.jobs.map(j => [
      itemLink(j), j.body.host || '–', badge(j.status, j.stale ? 'st-stale' : ''), progress(j.body.progress), j.body.message || (j.body.result && j.body.result.exit_code !== undefined ? 'exit ' + j.body.result.exit_code : ''), dur(j.seconds), when(j.created_at)]), 'No jobs yet.')),
  ]);
}

// ---------------------------------------------------------------- agents, types, spaces

async function agentsView() {
  return simple('Agents', 'agents', as => table(['Agent', 'Login', 'Scopes', 'Last seen', 'Actions', 'Calls 7 d', 'Denied', 'Spaces', 'Created'], as.map(a => [
    [agent(a.name), a.revoked_at ? [' ', badge('revoked', 'st-failed')] : ''], a.login, a.scopes.join(', ') || '(from token)', when(a.last_seen), a.actions, a.calls_7d, a.denied ? h('span', {class: 'warn-text'}, a.denied) : 0,
    a.spaces.map(sp => [link(sp.type === 'dm' ? '#/chats/' + sp.id : sp.type === 'board' ? `#/chats/${sp.id}` : sp.type === 'process' ? '#/processes' : `#/lists/${sp.id}`, sp.label), h('span', {class: 'muted small'}, ` ${sp.role}  `)]), when(a.created_at)])));
}

async function typesView() {
  return simple('Item types', 'types', ts => ts.map(t => [
    h('h2', {}, t.name, ' ', badge(t.builtin ? 'built in' : 'v' + t.version)),
    h('p', {class: 'muted'}, t.description, t.builtin ? '' : ` · by ${t.created_by}, updated ${ago(t.updated_at)}`),
    h('details', {}, h('summary', {}, 'JSON schema'), pre(t.schema))]));
}

async function spacesView() {
  return simple('Spaces', 'spaces', ss => table(['Space', 'Type', 'Item type', 'Visibility', 'Items', 'Members', 'Created by', 'Created'], ss.map(sp => [
    link(sp.type === 'board' || sp.type === 'dm' ? `#/chats/${sp.id}` : sp.type === 'process' ? '#/processes' : `#/lists/${sp.id}`, sp.label) , sp.type + (sp.archived ? ' (archived)' : ''), sp.item_type || '–',
    sp.private ? badge('private', 'st-private') : 'public', sp.items, sp.members.map(m => m.agent + ':' + m.role).join(', '), agent(sp.created_by), when(sp.created_at)])));
}

// ---------------------------------------------------------------- usage

function stackedBars(perDay, days) {
  const names = [...new Set(perDay.map(r => r.agent))].sort();
  const start = new Date(); start.setUTCHours(0, 0, 0, 0);
  const labels = [];
  for (let i = days - 1; i >= 0; i--) labels.push(new Date(start - i * 86400000).toISOString().slice(0, 10));
  const totals = labels.map(d => perDay.filter(r => r.day === d).reduce((a, r) => a + r.calls, 0));
  const max = Math.max(1, ...totals), bw = Math.max(14, Math.min(40, 700 / days)), H = 160, W = labels.length * (bw + 6) + 40;
  const svg = s('svg', {width: W, height: H + 28, viewBox: `0 0 ${W} ${H + 28}`});
  svg.append(s('text', {x: 0, y: 10}, String(max)), s('text', {x: 0, y: H}, '0'));
  labels.forEach((d, i) => {
    let y = H;
    for (const n of names) {
      const row = perDay.find(r => r.day === d && r.agent === n);
      if (!row) continue;
      const hh = row.calls / max * (H - 14);
      y -= hh;
      svg.append(s('rect', {x: 34 + i * (bw + 6), y, width: bw, height: hh, fill: color(n)}, s('title', {}, `${d} · ${n}: ${row.calls} calls${row.errors ? `, ${row.errors} errors` : ''}`)));
    }
    if (i % Math.ceil(labels.length / 10) === 0) svg.append(s('text', {x: 34 + i * (bw + 6), y: H + 14}, d.slice(5)));
  });
  return h('div', {class: 'chart'}, svg, h('div', {class: 'legend'}, names.map(n => { const i = h('i'); i.style.setProperty('--c', color(n)); return h('span', {}, i, n); })));
}

async function usageView() {
  let days = 14;
  const sel = h('select', {onchange: e => { days = Number(e.target.value); v.reset(); }}, [7, 14, 30, 90].map(n => h('option', {value: n, selected: n === days}, `last ${n} days`)));
  const v = simple('Usage', () => `usage?days=${days}`, d => {
    const t = d.totals, tokens = t.input_tokens + t.output_tokens;
    return [
      h('div', {class: 'cards'}, card(t.calls.toLocaleString('en'), 'Tool calls'), card(t.errors, 'Errors', t.errors ? 'warn' : ''), card(t.waits.toLocaleString('en'), 'events_wait polls'),
        card(t.jobs_total ? `${t.jobs_done}/${t.jobs_total}` : '–', 'Jobs done / started'), card(t.todo_median_seconds === null ? '–' : dur(t.todo_median_seconds), 'Median todo lifetime (done)'),
        card(tokens ? tokens.toLocaleString('en') : '–', 'Tokens reported'), card(t.cost_usd ? '$' + t.cost_usd : '–', 'Cost reported')),
      ...section('Calls per day', d.per_day.length ? stackedBars(d.per_day, d.days) : h('div', {class: 'empty'}, 'No calls recorded yet. Recording started with this version.')),
      ...section('By agent', table(['Agent', 'Calls', 'Errors', 'Denied', 'Created things', 'Last call'], d.per_agent.map(a => [agent(a.agent), a.calls, a.errors || 0, a.denied, a.created, when(a.last_call)]), 'No data.')),
      ...section('By tool', table(['Tool', 'Calls', 'Errors', 'Avg ms', 'p95 ms'], d.per_tool.map(x => [h('code', {}, x.tool), x.calls, x.errors || 0, x.avg_ms === null ? 'long-poll' : x.avg_ms, x.p95_ms === null ? '–' : x.p95_ms]), 'No data.')),
      ...section('Busiest hours (UTC)', d.hours.length ? hoursChart(d.hours) : h('div', {class: 'empty'}, 'No data.')),
      ...section('Tokens and cost reported by agents', d.reports.length
        ? table(['Day', 'Agent', 'Model', 'Input tokens', 'Output tokens', 'Cost (USD)', 'Reports'], d.reports.map(r => [r.day, agent(r.agent), r.model, r.input_tokens.toLocaleString('en'), r.output_tokens.toLocaleString('en'), r.cost_usd === null ? '–' : r.cost_usd.toFixed(4), r.reports]))
        : h('div', {class: 'empty'}, 'Nothing reported. pufferfish cannot see token use itself; agents report it with the usage_report tool.')),
    ];
  }, h('div', {class: 'toolbar'}, sel));
  return v;
}
function hoursChart(hours) {
  const max = Math.max(...hours.map(x => x.calls)), W = 24 * 26 + 30, H = 80;
  const svg = s('svg', {width: W, height: H + 20, viewBox: `0 0 ${W} ${H + 20}`});
  for (let i = 0; i < 24; i++) {
    const r = hours.find(x => Number(x.hour) === i), hh = r ? r.calls / max * H : 0;
    svg.append(s('rect', {x: 28 + i * 26, y: H - hh, width: 20, height: hh, fill: 'var(--accent)'}, s('title', {}, `${String(i).padStart(2, '0')}:00 · ${r ? r.calls : 0} calls`)));
    if (i % 3 === 0) svg.append(s('text', {x: 28 + i * 26, y: H + 14}, String(i).padStart(2, '0')));
  }
  return h('div', {class: 'chart'}, svg);
}

// ---------------------------------------------------------------- audit

async function auditView() {
  const f = {agent: '', action: '', q: '', since: '', denials: false};
  let events = [], next = null;
  const agents = (await api('agents')).map(a => a.name);
  const box = h('div'), more = h('div', {class: 'mt'}), verifyOut = h('span', {class: 'muted'});
  const qs = before => {
    const p = new URLSearchParams({limit: '100'});
    if (f.agent) p.set('agent', f.agent);
    if (f.action) p.set('action', f.action);
    if (f.q) p.set('q', f.q);
    if (f.since) p.set('since', f.since);
    if (f.denials) p.set('denials', '1');
    if (before) p.set('before', before);
    return 'audit?' + p;
  };
  const row = e => [e.seq, when(e.ts), agent(e.agent), e.text, h('details', {}, h('summary', {}, e.action), pre({target: e.target, payload: e.payload, hash: e.hash}))];
  function paint() {
    box.replaceChildren(table(['#', 'When', 'Agent', 'What', 'Details'], events.map(row), 'No matching events.'));
    more.replaceChildren(next ? h('button', {onclick: async () => { const r = await api(qs(next)); events = events.concat(r.events); next = r.next_before; paint(); }}, 'Load more') : '');
  }
  async function load() { const r = await api(qs()); events = r.events; next = r.next_before; paint(); }
  const bar = h('div', {class: 'toolbar'},
    h('select', {onchange: e => { f.agent = e.target.value; load(); }}, h('option', {value: ''}, 'all agents'), agents.map(a => h('option', {value: a}, a))),
    h('input', {type: 'text', placeholder: 'action prefix, e.g. item.', onchange: e => { f.action = e.target.value.trim(); load(); }}),
    h('input', {type: 'search', placeholder: 'search…', onchange: e => { f.q = e.target.value.trim(); load(); }}),
    h('input', {type: 'date', title: 'since (UTC)', onchange: e => { f.since = e.target.value; load(); }}),
    h('label', {}, h('input', {type: 'checkbox', onchange: e => { f.denials = e.target.checked; load(); }}), ' denials & failed logins'),
    h('span', {class: 'grow'}),
    h('button', {onclick: async () => { verifyOut.textContent = 'verifying…'; const r = await api('audit/verify'); verifyOut.textContent = r.ok ? `chain OK (${r.events} events)` : `BROKEN at event ${r.broken_at}`; verifyOut.style.color = r.ok ? 'var(--ok)' : 'var(--bad)'; }}, 'Verify chain'),
    verifyOut, h('a', {class: 'btn', href: '/ui/audit.jsonl', download: ''}, 'Download JSONL'));
  await load();
  return {title: 'Audit log', el: h('div', {}, h('h1', {}, 'Audit log'), bar, box, more),
    async refresh() { if (!f.q && !f.since && !f.action && !f.agent && !f.denials && events.length) { const r = await api(qs()); if (r.events[0] && r.events[0].seq !== events[0].seq) { events = r.events; next = r.next_before; paint(); } } }};
}

// ---------------------------------------------------------------- search, links, knowledge graph

const WIKILINK = /\[\[([^\[\]\n|#^]+?)(?:[#^][^\[\]\n|]*)?(?:\|([^\[\]\n]*))?\]\]/g;
const CODE = /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)/;

/** Text with working [[wikilinks]]: `links` is the item's outgoing list from the API (target -> item or null). */
function rich(text, links) {
  const byTarget = new Map((links || []).map(l => [l.target, l.item]));
  return text.split(CODE).map((part, i) => {
    if (i % 2) return h('code', {}, part);
    const out = [];
    let last = 0;
    for (const m of part.matchAll(WIKILINK)) {
      out.push(part.slice(last, m.index));
      const target = m[1].trim().replace(/\s+/g, ' ');
      const item = byTarget.get(target);
      const label = m[2] || m[1];
      out.push(item ? h('a', {href: `#/items/${item.id}`, class: 'wikilink', title: item.path || item.title}, label)
                    : h('span', {class: 'wikilink dangling', title: 'no item with this name'}, label));
      last = m.index + m[0].length;
    }
    out.push(part.slice(last));
    return out;
  });
}

function itemRef(it) {
  return h('a', {href: `#/items/${it.id}`, title: it.path || ''}, it.title, ' ', h('span', {class: 'muted small'}, it.path || it.space));
}

function linkSections(links) {
  if (!links) return [];
  const out = links.outgoing, back = links.backlinks;
  if (!out.length && !back.length) return [];
  return [
    ...section(`Links (${out.length})`, out.length ? h('ul', {class: 'refs'}, out.map(l => h('li', {},
      l.item ? itemRef(l.item) : [h('span', {class: 'wikilink dangling'}, l.target), ' ', h('span', {class: 'muted small'}, 'not found')]))) : h('div', {class: 'empty'}, 'No outgoing links.')),
    ...section(`Backlinks (${back.length})`, back.length ? h('ul', {class: 'refs'}, back.map(b => h('li', {}, itemRef(b)))) : h('div', {class: 'empty'}, 'Nothing links here.')),
  ];
}

function relatedSection(rel) {
  if (!rel || !rel.related.length) return [];
  return section(`Related (${rel.by})`, h('ul', {class: 'refs'}, rel.related.map(r => h('li', {},
    itemRef(r), ' ', h('span', {class: 'muted small'}, r.score), ' ', r.linked ? h('span', {class: 'badge'}, 'linked') : h('span', {class: 'badge st-warn', title: 'similar, but no link between them'}, 'not linked')))));
}

function marked(snippet) {
  return String(snippet || '').split(/(«[^»]*»)/).map(p => p.startsWith('«') ? h('mark', {}, p.slice(1, -1)) : p);
}

async function searchView(qs) {
  const params = new URLSearchParams(qs || '');
  let q = params.get('q') || '', mode = params.get('mode') || 'hybrid', space = params.get('space') || '', fusion = params.get('fusion') || '', follow = params.get('follow') === '1';
  const spaces = (await api('spaces')).filter(s => s.type === 'list');
  const box = h('div');
  const input = h('input', {type: 'search', value: q, placeholder: 'Search by words or meaning…', class: 'wide'});
  const go = () => { q = input.value.trim(); location.hash = `#/search?q=${encodeURIComponent(q)}&mode=${mode}` + (space ? `&space=${encodeURIComponent(space)}` : '') + (fusion ? `&fusion=${fusion}` : '') + (follow ? '&follow=1' : ''); };
  input.addEventListener('keydown', e => { if (e.key === 'Enter') go(); });
  const sel = h('select', {onchange: e => { space = e.target.value; if (q) go(); }},
    h('option', {value: ''}, 'all lists'), ...spaces.map(s => h('option', {value: s.label || '#' + s.name, selected: (s.label || '#' + s.name) === space}, s.label || '#' + s.name)));
  const chips = h('span', {});
  const paintChips = () => chips.replaceChildren(...['hybrid', 'text', 'semantic'].map(m => h('button', {class: 'chip' + (m === mode ? ' on' : ''), onclick: () => { mode = m; paintChips(); if (q) go(); }}, m)));
  paintChips();
  const fusionSel = h('select', {title: 'How text and meaning are combined', onchange: e => { fusion = e.target.value; if (q) go(); }},
    ...[['', 'default ranking'], ['rrf', 'rank fusion'], ['weighted', 'weighted scores']].map(([v, l]) => h('option', {value: v, selected: v === fusion}, l)));
  const followBox = h('label', {class: 'small', title: 'Also show notes linked from the best results'}, h('input', {type: 'checkbox', checked: follow, onchange: e => { follow = e.target.checked; if (q) go(); }}), ' follow links');
  async function run() {
    if (!q) { box.replaceChildren(h('div', {class: 'empty'}, 'Type a question or a few words. Hybrid combines word matches with meaning.')); return; }
    box.replaceChildren(h('p', {class: 'muted'}, 'Searching…'));
    const r = await api(`search?q=${encodeURIComponent(q)}&mode=${mode}&limit=30` + (space ? `&space=${encodeURIComponent(space)}` : '') + (fusion ? `&fusion=${fusion}` : '') + (follow ? '&expand=0.5' : '')).catch(e => ({error: e.message}));
    if (r.error) { box.replaceChildren(h('div', {class: 'panel'}, r.error)); return; }
    box.replaceChildren(
      h('p', {class: 'muted small'}, `${r.results.length} results · ${r.mode}` + (r.semantic_enabled ? '' : ' · semantic search is off on this server (text only)')),
      r.results.length ? r.results.map(x => h('div', {class: 'result'},
        h('div', {}, h('a', {href: `#/items/${x.id}`, class: 'rt'}, x.title), ' ', h('span', {class: 'muted small'}, x.path || x.space), ' ',
          x.found_by.map(f => h('span', {class: 'badge ' + (f === 'semantic' ? 'st-private' : f === 'link' ? 'st-warn' : '')}, f)), ' ',
          x.similarity !== undefined ? h('span', {class: 'muted small'}, 'sim ' + x.similarity) : null),
        h('div', {class: 'snip'}, marked(x.snippet)))) : h('div', {class: 'empty'}, 'No results.'));
  }
  return {title: q ? `Search: ${q}` : 'Search', el: h('div', {}, h('h1', {}, 'Search'), h('div', {class: 'toolbar'}, input, sel, chips, fusionSel, followBox), box),
    async start() { await run(); input.focus(); }, async refresh() {}};
}

function kgraphColors(nodes) {
  const groups = [...new Set(nodes.map(n => n.group || n.space))].sort();
  return new Map(groups.map(g => [g, color(g)]));
}

async function graphView(qs) {
  const params = new URLSearchParams(qs || '');
  let space = params.get('space') || '';
  const spaces = (await api('spaces')).filter(s => s.type === 'list');
  const data = await api('graph' + (space ? `?space=${encodeURIComponent(space)}` : ''));
  const N = data.nodes, byId = new Map(N.map(n => [n.id, n]));
  const E = data.edges.filter(([a, b]) => byId.has(a) && byId.has(b)).map(([a, b]) => [byId.get(a), byId.get(b)]);
  const adj = new Map(N.map(n => [n.id, new Set()]));
  for (const [a, b] of E) { adj.get(a.id).add(b.id); adj.get(b.id).add(a.id); }
  const colors = kgraphColors(N);
  let hideOrphans = false, filter = '', hover = null, alpha = 1, raf = 0;
  const view = {x: 0, y: 0, k: 1};
  // deterministic start: a spiral, so reloads look alike
  N.forEach((n, i) => { const r = 14 * Math.sqrt(i + 1), t = i * 2.4; n.x = Math.cos(t) * r; n.y = Math.sin(t) * r; n.vx = n.vy = 0; n.r = 3.5 + Math.sqrt(n.in + n.out) * 1.7; });

  const svg = s('svg', {class: 'kg', role: 'img', 'aria-label': 'Knowledge graph'});
  const root = s('g'); const edgePath = s('path', {class: 'kedge'}); const edgeHi = s('path', {class: 'kedge hi'});
  const nodeG = s('g'); const labelG = s('g');
  root.append(edgePath, edgeHi, nodeG, labelG); svg.append(root);
  const circles = new Map(), labels = new Map();
  for (const n of N) {
    const c = s('circle', {r: n.r, fill: colors.get(n.group || n.space), class: 'knode'});
    const t = s('text', {class: 'klabel'}, n.title);
    c.append(s('title', {}, `${n.title}\n${n.path || n.space}\n${n.in} in · ${n.out} out`));
    nodeG.append(c); labelG.append(t); circles.set(n.id, c); labels.set(n.id, t);
  }
  const hubs = new Set([...N].sort((a, b) => (b.in + b.out) - (a.in + a.out)).slice(0, Math.max(8, Math.ceil(N.length * 0.08))).map(n => n.id));
  const visible = n => !(hideOrphans && n.in + n.out === 0);
  const matches = n => !filter || n.title.toLowerCase().includes(filter) || (n.path || '').toLowerCase().includes(filter);

  function paint() {
    root.setAttribute('transform', `translate(${view.x} ${view.y}) scale(${view.k})`);
    let d = '', dh = '';
    for (const [a, b] of E) {
      if (!visible(a) || !visible(b)) continue;
      const seg = `M${a.x.toFixed(1)} ${a.y.toFixed(1)}L${b.x.toFixed(1)} ${b.y.toFixed(1)}`;
      if (hover && (a === hover || b === hover)) dh += seg; else d += seg;
    }
    edgePath.setAttribute('d', d); edgeHi.setAttribute('d', dh);
    const near = hover ? adj.get(hover.id) : null;
    for (const n of N) {
      const c = circles.get(n.id), t = labels.get(n.id), show = visible(n);
      const dim = (hover && n !== hover && !near.has(n.id)) || !matches(n);
      c.setAttribute('cx', n.x.toFixed(1)); c.setAttribute('cy', n.y.toFixed(1));
      c.style.display = show ? '' : 'none'; c.style.opacity = dim ? 0.18 : 1;
      c.classList.toggle('sel', n === hover || (filter && matches(n)));
      const label = show && !dim && (n === hover || (near && near.size <= 25 && near.has(n.id)) || (filter && matches(n)) || (!hover && (view.k > 1.6 || (view.k > 0.7 && hubs.has(n.id)))));
      t.style.display = label ? '' : 'none';
      if (label) { t.setAttribute('x', (n.x + n.r + 3).toFixed(1)); t.setAttribute('y', (n.y + 4).toFixed(1)); t.setAttribute('font-size', (11 / Math.max(view.k, 0.6)).toFixed(1)); }
    }
  }

  // force layout: repulsion between nearby nodes (grid), springs along links, a pull to the centre
  function tick() {
    const live = N.filter(visible);
    const push = (n, m) => {
      let dx = n.x - m.x, dy = n.y - m.y;
      if (dx === 0 && dy === 0) { dx = Math.random() - 0.5; dy = Math.random() - 0.5; }
      const f = 60 / (dx * dx + dy * dy + 25) * alpha; n.vx += dx * f; n.vy += dy * f;  // softened, so close pairs cannot explode
    };
    if (live.length <= 700) {
      for (const n of live) for (const m of live) if (m !== n) push(n, m);
    } else {  // big graphs: only look at nearby cells
      const CELL = 160, grid = new Map();
      for (const n of live) { const key = Math.floor(n.x / CELL) + ',' + Math.floor(n.y / CELL); (grid.get(key) || grid.set(key, []).get(key)).push(n); }
      for (const n of live) {
        const cx = Math.floor(n.x / CELL), cy = Math.floor(n.y / CELL);
        for (let i = -1; i <= 1; i++) for (let j = -1; j <= 1; j++) for (const m of grid.get((cx + i) + ',' + (cy + j)) || []) if (m !== n) push(n, m);
      }
    }
    for (const [a, b] of E) {
      if (!visible(a) || !visible(b)) continue;
      const dx = b.x - a.x, dy = b.y - a.y, d = Math.sqrt(dx * dx + dy * dy) || 1, f = (d - 60) * 0.08 * alpha / Math.sqrt(Math.min(a.in + a.out, b.in + b.out));  // hubs do not collapse everything onto themselves
      a.vx += dx / d * f; a.vy += dy / d * f; b.vx -= dx / d * f; b.vy -= dy / d * f;
    }
    for (const n of live) {
      const g = (n.in + n.out === 0 ? 0.03 : 0.01) * alpha; n.vx -= n.x * g; n.vy -= n.y * g;  // unlinked items stay near the rest
      if (n.fixed) { n.vx = n.vy = 0; continue; }
      n.vx *= 0.8; n.vy *= 0.8; n.x += n.vx; n.y += n.vy;
    }
    alpha *= 0.985;
  }
  function loop() { raf = 0; for (let i = 0; i < 2 && alpha > 0.012; i++) tick(); paint(); if (alpha > 0.012 || drag) raf = requestAnimationFrame(loop); }
  function wake(a) { alpha = Math.max(alpha, a || 0.4); if (!raf) raf = requestAnimationFrame(loop); }

  let drag = null, pan = null, moved = 0;
  const pt = e => { const r = svg.getBoundingClientRect(); return [(e.clientX - r.left - view.x) / view.k, (e.clientY - r.top - view.y) / view.k]; };
  function nodeAt(target) { for (const [id, c] of circles) if (c === target) return byId.get(id); return null; }
  svg.addEventListener('pointerdown', e => {
    svg.setPointerCapture(e.pointerId); moved = 0;
    const n = e.target.classList && e.target.classList.contains('knode') ? nodeAt(e.target) : null;
    if (n) { drag = n; n.fixed = true; } else pan = {x: e.clientX - view.x, y: e.clientY - view.y};
  });
  svg.addEventListener('pointermove', e => {
    if (drag) { [drag.x, drag.y] = pt(e); moved++; wake(0.3); }
    else if (pan) { view.x = e.clientX - pan.x; view.y = e.clientY - pan.y; moved++; paint(); }
    else { const n = e.target.classList && e.target.classList.contains('knode') ? nodeAt(e.target) : null; if (n !== hover) { hover = n; paint(); } }
  });
  svg.addEventListener('pointerup', e => {
    if (drag && moved < 4) location.hash = `#/items/${drag.id}`;
    if (drag) drag.fixed = false;
    drag = pan = null; wake(0.1);
  });
  svg.addEventListener('wheel', e => {
    e.preventDefault();
    const r = svg.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top, f = Math.exp(-e.deltaY * 0.0015);
    const k = Math.min(6, Math.max(0.1, view.k * f));
    view.x = mx - (mx - view.x) * k / view.k; view.y = my - (my - view.y) * k / view.k; view.k = k; paint();
  }, {passive: false});

  function fit() {
    const live = N.filter(visible); if (!live.length) return;
    // frame the 1st-99th percentile, so a few stray nodes do not shrink the picture
    const xs = live.map(n => n.x).sort((a, b) => a - b), ys = live.map(n => n.y).sort((a, b) => a - b), w = svg.clientWidth || 800, hgt = svg.clientHeight || 600;
    const q = (a, p) => a[Math.min(a.length - 1, Math.max(0, Math.round(p * (a.length - 1))))];
    const x0 = q(xs, 0.01), x1 = q(xs, 0.99), y0 = q(ys, 0.01), y1 = q(ys, 0.99);
    view.k = Math.min(2, 0.85 * Math.min(w / ((x1 - x0) || 1), hgt / ((y1 - y0) || 1)));
    view.x = w / 2 - (x0 + x1) / 2 * view.k; view.y = hgt / 2 - (y0 + y1) / 2 * view.k; paint();
  }

  const find = h('input', {type: 'search', placeholder: 'Highlight…', oninput: e => { filter = e.target.value.trim().toLowerCase(); paint(); }});
  const sel = h('select', {onchange: e => { location.hash = '#/graph' + (e.target.value ? `?space=${encodeURIComponent(e.target.value)}` : ''); }},
    h('option', {value: ''}, 'all lists'), ...spaces.map(sp => h('option', {value: sp.label || '#' + sp.name, selected: (sp.label || '#' + sp.name) === space}, sp.label || '#' + sp.name)));
  const orphans = N.filter(n => n.in + n.out === 0).length;
  const legend = h('div', {class: 'legend'}, [...colors].map(([g, c]) => { const i = h('span', {}, h('i'), g || '(root)'); i.firstChild.style.setProperty('--c', c); return i; }));
  const report = h('details', {class: 'mt'}, h('summary', {}, 'Link health: dangling links, unlinked items, suggested links'), h('p', {class: 'muted'}, 'Loading…'));
  api('report' + (space ? `?space=${encodeURIComponent(space)}` : '')).then(r => report.replaceChildren(
    h('summary', {}, `Link health: ${r.counts.dangling} dangling · ${r.counts.unlinked} unlinked · ${r.suggestions.length} suggested links`),
    ...section(`Dangling links (${r.dangling.length})`, r.dangling.length ? h('ul', {class: 'refs'}, r.dangling.map(d => h('li', {}, itemRef(d.item), ' → ', h('span', {class: 'wikilink dangling'}, d.target)))) : h('div', {class: 'empty'}, 'None.')),
    ...section(`Suggested links (${r.suggestions.length})`, r.suggestions.length ? h('ul', {class: 'refs'}, r.suggestions.map(x => h('li', {}, itemRef(x.a), ' ↔ ', itemRef(x.b), ' ', h('span', {class: 'muted small'}, x.similarity)))) : h('div', {class: 'empty'}, 'None (needs semantic search).')),
    ...section(`Unlinked items (${r.unlinked.length})`, r.unlinked.length ? h('ul', {class: 'refs'}, r.unlinked.map(u => h('li', {}, itemRef(u)))) : h('div', {class: 'empty'}, 'None.')))
  ).catch(e => report.replaceChildren(h('summary', {}, 'Link health'), h('p', {class: 'muted'}, String(e.message || e))));
  const el = h('div', {class: 'kgwrap'},
    h('h1', {}, 'Knowledge graph'),
    h('div', {class: 'toolbar'}, sel, find,
      h('label', {class: 'small'}, h('input', {type: 'checkbox', onchange: e => { hideOrphans = e.target.checked; wake(0.3); }}), ` hide ${orphans} unlinked`),
      h('button', {onclick: () => { for (const n of N) { n.x *= 0.5; n.y *= 0.5; } alpha = 1; wake(1); setTimeout(fit, 800); }}, 'Re-layout'),
      h('button', {onclick: fit}, 'Fit'),
      h('span', {class: 'muted small'}, `${N.length} items · ${E.length} links · ${data.unresolved} dangling`)),
    h('div', {class: 'kgbox'}, svg), legend, report);
  return {title: 'Graph', el, async start() { for (let i = 0; i < 120; i++) tick(); alpha = 0.3; fit(); wake(0.3); },
    async refresh() {}, stop() { cancelAnimationFrame(raf); alpha = 0; }};
}

// ---------------------------------------------------------------- documents

function bytes(n) { return n < 1024 ? n + ' B' : n < 1048576 ? (n / 1024).toFixed(0) + ' KiB' : (n / 1048576).toFixed(1) + ' MiB'; }

/** The file of a document item: download, and its extracted text page by page, with find-in-document. */
function docPanel(it, links) {
  const b = it.body;
  let page = b.pages ? 1 : null, offset = 0;
  const out = h('div', {class: 'note doctext'}, 'Loading…');
  const nav = h('span', {});
  const matches = h('div', {class: 'small muted'});
  const base = `docs/${it.id}/text`;
  async function show() {
    const r = await api(base + (page ? `?page=${page}` : `?offset=${offset}`));
    out.replaceChildren(r.text ? rich(r.text, links && links.outgoing) : h('span', {class: 'muted'}, b.text_status === 'ok' ? '(empty page)' : noText(b)));
    nav.replaceChildren(
      b.pages ? [h('button', {disabled: page <= 1 ? '' : null, onclick: () => { page--; show(); }}, '‹'), ` page ${page} / ${b.pages} `,
                 h('button', {disabled: page >= b.pages ? '' : null, onclick: () => { page++; show(); }}, '›')]
              : (r.next_offset !== null && r.next_offset !== undefined ? h('button', {onclick: () => { offset = r.next_offset; show(); }}, 'next part') : null));
  }
  const find = h('input', {type: 'search', placeholder: 'Find in document…', onkeydown: async e => {
    if (e.key !== 'Enter') return;
    const q = e.target.value.trim();
    if (!q) { matches.replaceChildren(); return; }
    const r = await api(`${base}?q=${encodeURIComponent(q)}`);
    matches.replaceChildren(r.matches.length ? ['Found on: ', r.matches.map(m => [h('a', {href: '#', title: m.snippet, onclick: ev => { ev.preventDefault(); page = m.page; show(); }}, b.pages ? `page ${m.page}` : 'text'), ' '])] : 'No matches.');
  }});
  const el = h('div', {},
    h('p', {}, h('a', {class: 'btn', href: `/ui/files/${it.id}`, target: '_blank', rel: 'noopener'}, 'Download / open'), ' ',
      h('span', {class: 'muted small'}, `${b.filename} · ${b.mime} · ${bytes(b.size)}` + (b.pages ? ` · ${b.pages} pages` : '') + ` · text: ${b.text_status}`)),
    h('div', {class: 'toolbar'}, find, nav), matches, out);
  if (b.text_status === 'ok') show(); else out.replaceChildren(h('span', {class: 'muted'}, noText(b)));
  return el;
}
function noText(b) {
  return b.text_status === 'empty' ? 'No text found: this looks like a scanned document (there is no OCR).'
    : b.text_status === 'unavailable' ? 'Text of PDF files needs the pypdf package on the server.'
    : b.text_status === 'none' ? 'This file type has no text to search.' : String(b.text_status);
}

async function uploadView(qs) {
  const want = new URLSearchParams(qs || '').get('space');
  const lists = (await api('spaces')).filter(s => s.type === 'list' && s.item_type === 'document' && !s.archived).sort((a, b) => Number(a.private) - Number(b.private));
  const me = await api('me');
  const log = h('div', {class: 'mt'});
  if (!lists.length) return {title: 'Upload', el: h('div', {}, h('h1', {}, 'Upload documents'),
    h('div', {class: 'panel'}, 'There is no document list yet. ', h('button', {class: 'primary', onclick: () => newList('document_list')}, 'Create one'))), async refresh() {}};
  const space = h('select', {}, lists.map(l => h('option', {value: l.label, selected: l.label === want}, l.label + (l.private ? ' (private)' : ''))));
  const file = h('input', {type: 'file', multiple: ''});
  const title = h('input', {type: 'text', placeholder: 'Title (one file only; default: file name)'});
  const path = h('input', {type: 'text', placeholder: 'Folder, e.g. uni/ml/lectures'});
  const tags = h('input', {type: 'text', placeholder: 'Tags, comma separated'});
  const notes = h('input', {type: 'text', class: 'wide', placeholder: 'Notes'});
  const drop = h('div', {class: 'drop'}, 'Drop files here or choose them below. PDF, DOCX, PPTX, Markdown and text are searchable by content.');
  async function send(f) {
    const q = new URLSearchParams({space: space.value, filename: f.name});
    if (title.value && file.files.length === 1) q.set('title', title.value);
    for (const [k, el] of [['path', path], ['tags', tags], ['notes', notes]]) if (el.value) q.set(k, el.value);
    const row = h('div', {class: 'result'}, h('strong', {}, f.name), ' ', h('span', {class: 'muted small'}, bytes(f.size) + ' …'));
    log.prepend(row);
    try {
      const r = await fetch('/ui/api/upload?' + q, {method: 'POST', body: f, credentials: 'same-origin',
        headers: {'X-CSRF-Token': me.csrf, 'Content-Type': 'application/octet-stream'}});
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || r.statusText);
      row.replaceChildren(h('strong', {}, f.name), ' → ', link(`#/items/${j.id}`, j.body.title), ' ',
        h('span', {class: 'badge ' + (j.duplicate ? 'st-warn' : 'st-done')}, j.duplicate ? 'already there' : 'stored'), ' ',
        h('span', {class: 'muted small'}, 'text: ' + j.body.text_status));
    } catch (e) { row.replaceChildren(h('strong', {}, f.name), ' ', h('span', {class: 'bad-text'}, String(e.message || e))); }
  }
  async function sendAll(files) { for (const f of files) await send(f); file.value = ''; }
  drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('over'); });
  drop.addEventListener('dragleave', () => drop.classList.remove('over'));
  drop.addEventListener('drop', e => { e.preventDefault(); drop.classList.remove('over'); sendAll([...e.dataTransfer.files]); });
  return {title: 'Upload', el: h('div', {}, h('h1', {}, 'Upload documents'),
    h('div', {class: 'toolbar'}, 'To', space, path, tags), h('div', {class: 'toolbar'}, title, notes),
    drop, h('div', {class: 'toolbar'}, file, h('button', {onclick: () => file.files.length && sendAll([...file.files])}, 'Upload')), log),
    async refresh() {}};
}

// ---------------------------------------------------------------- editing

let ME = null, TYPES = null;
async function meInfo() { return ME || (ME = await api('me')); }
/** A dashboard write: JSON POST with the session's CSRF token. Throws with the server's message. */
async function send(path, data) {
  const m = await meInfo();
  const r = await fetch('/ui/api/' + path, {method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': m.csrf}, body: JSON.stringify(data || {})});
  if (r.status === 401) { location.href = '/ui/login'; throw new Error('signed out'); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
async function typeSchema(name) {
  if (!TYPES) TYPES = await api('types');
  const t = TYPES.find(x => x.name === name);
  return t ? t.schema : null;
}
const STATUSES = ['open', 'in_progress', 'blocked', 'done', 'failed', 'cancelled', 'archived'];
const LONG_FIELD = /^(content|notes|description|text|body|message|summary)$/;
const READONLY_TYPES = ['job', 'process_run', 'process_step'];

/** Form fields generated from a JSON schema; value() returns the body (throws on bad JSON in free fields). */
function schemaForm(schema, body) {
  const props = (schema && schema.properties) || {};
  const req = new Set((schema && schema.required) || []);
  const fields = [];
  const box = h('div', {class: 'form'});
  for (const [k, p] of Object.entries(props)) {
    const v = body ? body[k] : undefined;
    const t = Array.isArray(p.type) ? p.type.find(x => x !== 'null') : p.type;
    let input, get;
    if (p.enum) {
      input = h('select', {}, h('option', {value: ''}, '—'), p.enum.map(o => h('option', {value: String(o), selected: v === o}, String(o))));
      get = () => input.value === '' ? undefined : p.enum.find(e => String(e) === input.value);
    } else if (t === 'boolean') {
      input = h('input', {type: 'checkbox'}); input.checked = !!v; get = () => input.checked;
    } else if (t === 'integer' || t === 'number') {
      input = h('input', {type: 'number', step: t === 'integer' ? '1' : 'any', min: p.minimum, max: p.maximum});
      input.value = v ?? ''; get = () => input.value === '' ? undefined : Number(input.value);
    } else if (t === 'array' && p.items && p.items.type === 'string') {
      input = h('input', {type: 'text', placeholder: 'comma separated'}); input.value = (v || []).join(', ');
      get = () => { const a = input.value.split(',').map(x => x.trim()).filter(Boolean); return a.length ? a : undefined; };
    } else if (t === 'string') {
      const long = LONG_FIELD.test(k) || (p.maxLength || 0) > 1000;
      input = long ? h('textarea', {rows: k === 'content' ? 20 : 4}) : h('input', {type: p.format === 'date' ? 'date' : 'text'});
      input.value = v ?? ''; get = () => input.value === '' ? undefined : input.value;
    } else {
      input = h('textarea', {rows: 4, class: 'mono'}); input.value = v === undefined ? '' : JSON.stringify(v, null, 2);
      get = () => { if (!input.value.trim()) return undefined; try { return JSON.parse(input.value); } catch (e) { throw new Error(`${k}: not valid JSON`); } };
    }
    box.append(h('label', {class: 'field'}, h('span', {}, k, req.has(k) ? ' *' : '', p.description ? h('span', {class: 'muted small'}, ' · ' + p.description) : null), input));
    fields.push([k, get]);
  }
  const extra = Object.keys(body || {}).filter(k => !(k in props));
  let free = null;
  if (extra.length || !Object.keys(props).length) {
    free = h('textarea', {rows: 6, class: 'mono'});
    free.value = JSON.stringify(Object.fromEntries(extra.map(k => [k, body[k]])), null, 2);
    box.append(h('label', {class: 'field'}, h('span', {}, Object.keys(props).length ? 'Other fields (JSON)' : 'Body (JSON)'), free));
  }
  return {el: box, value() {
    const out = {};
    for (const [k, get] of fields) { const v = get(); if (v !== undefined) out[k] = v; }
    if (free && free.value.trim()) {
      let x; try { x = JSON.parse(free.value); } catch (e) { throw new Error('the JSON fields are not valid JSON'); }
      Object.assign(out, x);
    }
    return out;
  }};
}
/** JSON merge patch from the old to the new body: removed keys become null. */
function mergePatch(oldB, newB) { const p = {...newB}; for (const k of Object.keys(oldB || {})) if (!(k in newB)) p[k] = null; return p; }

/** Editor for a note (it = the item, or null for a new note in space). done(result|null). */
function noteEditor(it, space, done) {
  const b = it ? it.body : {path: '', title: '', content: ''};
  const path = h('input', {type: 'text', class: 'wide', placeholder: 'folder/Note name.md'}); path.value = b.path || '';
  const title = h('input', {type: 'text', placeholder: 'Title (default: file name)'}); title.value = it ? (b.title || '') : '';
  const text = h('textarea', {class: 'mono editor', rows: 28, placeholder: '# Heading\n\nText. Link notes with [[Note name]].'}); text.value = b.content || '';
  const preview = h('div', {class: 'note preview'}); preview.hidden = true;
  const err = h('div', {class: 'bad-text'});
  const toggle = h('button', {onclick: () => {
    preview.hidden = !preview.hidden; text.hidden = !preview.hidden;
    if (!preview.hidden) preview.replaceChildren(rich(text.value, []));
    toggle.textContent = preview.hidden ? 'Preview' : 'Edit';
  }}, 'Preview');
  let busy = false;
  async function save() {
    if (busy) return;
    busy = true; err.textContent = '';
    try {
      const r = it
        ? await send('notes/save', {space: it.space, path: b.path, new_path: path.value, title: title.value || null, content: text.value, expected_version: it.version})
        : await send('notes/save', {space, path: path.value, title: title.value || null, content: text.value});
      done(r);
      if (it && r && r.version) toast(`Saved ${b.path}`, async () => { await send(`items/${it.id}/restore`, {version: it.version, expected_version: r.version}); location.reload(); });
      else if (!it) toast(`Created ${path.value}`, async () => { await send('notes/delete', {space, path: path.value}); location.reload(); });
    } catch (e) { err.textContent = e.message; } finally { busy = false; }
  }
  text.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && e.key === 's') { e.preventDefault(); save(); }
    if (e.key === 'Tab' && !e.shiftKey) { e.preventDefault(); text.setRangeText('  ', text.selectionStart, text.selectionEnd, 'end'); }
  });
  const el = h('div', {class: 'panel editor-panel'},
    h('div', {class: 'toolbar'}, h('label', {class: 'grow'}, 'Path ', path), h('label', {}, 'Title ', title)),
    text, preview, err,
    h('div', {class: 'toolbar'}, h('button', {class: 'primary', onclick: save}, it ? 'Save' : 'Create note'), toggle,
      h('button', {onclick: () => done(null)}, 'Cancel'), h('span', {class: 'muted small'}, 'Ctrl+S saves · a changed path moves the note and updates links to it')));
  setTimeout(() => (it ? text : path).focus(), 0);
  return el;
}

/** Editor for any other item (documents: only title, notes, tags, path). */
async function itemEditor(it, space, itemType, done) {
  const isDoc = itemType === 'document';
  let schema = await typeSchema(itemType);
  let body = it ? it.body : {};
  if (isDoc) {
    const keep = ['title', 'notes', 'tags', 'path'];
    schema = {properties: Object.fromEntries(keep.map(k => [k, schema.properties[k]])), required: ['title']};
    body = Object.fromEntries(Object.entries(body).filter(([k]) => keep.includes(k)));
  }
  const form = schemaForm(schema, body);
  const status = h('select', {}, STATUSES.filter(s => it || s !== 'archived').map(s => h('option', {value: s, selected: s === (it ? it.status : 'open')}, s)));
  const assignee = h('input', {type: 'text', placeholder: 'agent name (empty: nobody)'}); assignee.value = it ? (it.assignee || '') : '';
  const err = h('div', {class: 'bad-text'});
  async function save() {
    err.textContent = '';
    try {
      const nb = form.value();
      let r;
      if (it) {
        const data = {expected_version: it.version, body: mergePatch(body, nb)};
        if (status.value !== it.status) data.status = status.value;
        if (assignee.value.trim() !== (it.assignee || '')) data.assignee = assignee.value.trim();
        r = await send(`items/${it.id}/update`, data);
      } else {
        r = await send('items', {space, body: nb, status: status.value, assignee: assignee.value.trim() || null});
      }
      done(r);
    } catch (e) { err.textContent = e.message; }
  }
  return h('div', {class: 'panel editor-panel'}, form.el,
    isDoc ? null : h('div', {class: 'toolbar'}, h('label', {}, 'Status ', status), h('label', {}, 'Assignee ', assignee)),
    err, h('div', {class: 'toolbar'}, h('button', {class: 'primary', onclick: save}, it ? 'Save' : 'Create'), h('button', {onclick: () => done(null)}, 'Cancel')));
}

// ---------------------------------------------------------------- versions

function lineDiff(a, b) {
  const A = a.split('\n'), B = b.split('\n'), n = A.length, m = B.length;
  if (n * m > 4e6) return null;
  const L = Array.from({length: n + 1}, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = A[i] === B[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (A[i] === B[j]) { out.push([' ', A[i]]); i++; j++; } else if (L[i + 1][j] >= L[i][j + 1]) out.push(['-', A[i++]]); else out.push(['+', B[j++]]);
  }
  while (i < n) out.push(['-', A[i++]]);
  while (j < m) out.push(['+', B[j++]]);
  return out;
}
/** Lines removed/added going from text a (older) to b (newer); long unchanged stretches are folded. */
function diffView(a, b) {
  const d = lineDiff(a, b);
  if (!d) return pre(b);
  if (!d.some(([op]) => op !== ' ')) return h('div', {class: 'muted small'}, 'No difference.');
  const keep = new Set();
  d.forEach(([op], i) => { if (op !== ' ') for (let k = i - 3; k <= i + 3; k++) keep.add(k); });
  const out = [];
  let skipped = 0;
  d.forEach(([op, line], i) => {
    if (!keep.has(i)) { skipped++; return; }
    if (skipped) { out.push(h('div', {class: 'fold'}, `… ${skipped} unchanged lines`)); skipped = 0; }
    out.push(h('div', {class: op === '+' ? 'add' : op === '-' ? 'del' : ''}, op + ' ' + line));
  });
  if (skipped) out.push(h('div', {class: 'fold'}, `… ${skipped} unchanged lines`));
  return h('div', {class: 'diff mono'}, out);
}
function versionText(r) {
  return typeof r.body.content === 'string' ? r.body.content : JSON.stringify({...r.body, status: r.status, assignee: r.assignee}, null, 2);
}
/** The versions of an item: what changed in each, and restore. */
function versionsSection(it, onChange) {
  const box = h('div', {}, h('button', {onclick: load}, 'Show versions'));
  async function load() {
    const revs = await api(`items/${it.id}/revisions`);
    box.replaceChildren(table(['Version', 'Written by', 'When', 'Size', ''], revs.map((r, i) => {
      const older = revs[i + 1];
      const detail = h('div', {class: 'vdetail'}); detail.hidden = true;
      const show = h('button', {onclick: () => {
        detail.hidden = !detail.hidden;
        if (!detail.hidden) detail.replaceChildren(older ? diffView(versionText(older), versionText(r)) : pre(versionText(r)));
      }}, older ? 'Changes' : 'Content');
      const restore = r.current ? h('span', {class: 'muted small'}, 'current') : h('button', {onclick: async () => {
        if (!confirm(`Make version ${r.version} the current one? (A new version is written; nothing is lost.)`)) return;
        try { await send(`items/${it.id}/restore`, {version: r.version, expected_version: it.version}); onChange(); } catch (e) { alert(e.message); }
      }}, 'Restore');
      return [h('span', {}, 'v' + r.version, ' ', r.status && r.status !== it.status ? badge(r.status) : null), agent(r.agent), when(r.ts),
        bytes(versionText(r).length), h('span', {}, show, ' ', restore, detail)];
    })));
  }
  return box;
}

// ---------------------------------------------------------------- notes

function folderTree(list) {
  const root = {dirs: {}, notes: []};
  for (const n of list) {
    const parts = n.path.split('/');
    let at = root;
    for (const p of parts.slice(0, -1)) at = at.dirs[p] || (at.dirs[p] = {dirs: {}, notes: []});
    at.notes.push(n);
  }
  return root;
}
function countNotes(t) { return t.notes.length + Object.values(t.dirs).reduce((a, d) => a + countNotes(d), 0); }

async function notesView(qs) {
  const params = new URLSearchParams(qs || '');
  let space = params.get('space') || '', filter = '', last = '', editing = false;
  const open = new Set(JSON.parse(localStorage.getItem('pf-open-folders') || '[]'));
  const head = h('div', {class: 'toolbar'});
  const editorBox = h('div');
  const tree = h('div', {class: 'tree panel'});
  const deletedBox = h('div');
  const el = h('div', {}, h('h1', {}, 'Notes'), head, editorBox, tree, deletedBox);
  let data = null;

  function folder(name, t, prefix, depth) {
    const key = prefix + name;
    const d = h('details', {open: open.has(key) || depth === 0 && !name, ontoggle: () => {
      if (d.open) open.add(key); else open.delete(key);
      localStorage.setItem('pf-open-folders', JSON.stringify([...open]));
    }}, h('summary', {}, name || '/', h('span', {class: 'muted small'}, ' ' + countNotes(t))),
    h('div', {class: 'kids'}, Object.keys(t.dirs).sort((a, b) => a.localeCompare(b)).map(k => folder(k, t.dirs[k], key + '/', depth + 1)),
      t.notes.map(noteRow)));
    return d;
  }
  function noteRow(n) {
    return h('div', {class: 'leaf'}, link(`#/items/${n.id}`, n.title || n.path.split('/').pop()),
      h('span', {class: 'muted small'}, ` ${bytes(n.chars || 0)} · `, when(n.updated_at)));
  }
  function paint() {
    if (!data.space) {
      head.replaceChildren(h('span', {class: 'muted'}, 'There is no note list yet. '), h('button', {class: 'primary', onclick: () => newList('note_list')}, 'Create one'));
      tree.replaceChildren();
      return;
    }
    const sel = h('select', {onchange: e => { space = e.target.value; last = ''; refresh(); }},
      data.lists.map(l => h('option', {value: l.label, selected: l.label === data.space.label}, l.label + (l.private ? ' (private)' : ''))));
    const f = h('input', {type: 'search', placeholder: 'Filter by path or title…', value: filter, oninput: e => { filter = e.target.value; paintTree(); }});
    head.replaceChildren(sel, f, h('button', {class: 'primary', onclick: () => edit(null)}, 'New note'),
      h('span', {class: 'muted small'}, `${data.notes.length} notes`), h('span', {class: 'grow'}),
      link(`#/graph?space=${encodeURIComponent(data.space.label)}`, 'Graph'), ' ', link(`#/lists/${data.space.id}`, 'As list'));
    paintTree();
    deletedBox.replaceChildren(data.deleted.length ? h('details', {}, h('summary', {}, `Deleted notes · ${data.deleted.length}`),
      table(['Note', 'Deleted', ''], data.deleted.map(n => [link(`#/items/${n.id}`, n.path), when(n.updated_at),
        h('button', {onclick: async () => {
          try { await send(`items/${n.id}/update`, {expected_version: n.version, status: 'open'}); last = ''; refresh(); } catch (e) { alert(e.message); }
        }}, 'Restore')]))) : null);
  }
  function paintTree() {
    const q = filter.trim().toLowerCase();
    if (q) {
      const hits = data.notes.filter(n => (n.path + ' ' + (n.title || '')).toLowerCase().includes(q));
      tree.replaceChildren(hits.length ? hits.map(n => h('div', {class: 'leaf'}, link(`#/items/${n.id}`, n.title || n.path), h('span', {class: 'muted small'}, ' ' + n.path))) : h('div', {class: 'empty'}, 'No note matches.'));
    } else {
      const t = folderTree(data.notes);
      tree.replaceChildren(data.notes.length ? [Object.keys(t.dirs).sort((a, b) => a.localeCompare(b)).map(k => folder(k, t.dirs[k], '', 1)), t.notes.map(noteRow)] : h('div', {class: 'empty'}, 'No notes yet.'));
    }
  }
  function edit() {
    editing = true;
    editorBox.replaceChildren(noteEditor(null, data.space.label, r => {
      editing = false; editorBox.replaceChildren();
      if (r) location.hash = `#/items/${r.id}`;
    }));
  }
  async function refresh() {
    if (editing) return;
    data = await api('notes/tree' + (space ? `?space=${encodeURIComponent(space)}` : ''));
    const now = sig(data);
    if (now === last) return;
    last = now; paint();
  }
  return {title: 'Notes', el, refresh};
}

// ---------------------------------------------------------------- new lists

async function newList(kind) {
  if (!TYPES) TYPES = await api('types');
  const name = h('input', {type: 'text', placeholder: 'name, e.g. uni (a-z 0-9 _ -)'});
  const type = h('select', {},
    [['note_list', 'Notes (Markdown knowledge base)'], ['todo_list', 'Todos'], ['document_list', 'Documents (files)'], ['board', 'Board (chat)']]
      .map(([v, l]) => h('option', {value: v, selected: v === kind}, l)),
    h('optgroup', {label: 'List of an item type'}, TYPES.filter(t => !['job', 'process_run', 'process_step', 'todo', 'note', 'document'].includes(t.name))
      .map(t => h('option', {value: 'type:' + t.name}, t.name))));
  const vis = h('select', {}, h('option', {value: 'public'}, 'public: every agent'), h('option', {value: 'private'}, 'private: members only'));
  const desc = h('input', {type: 'text', class: 'wide', placeholder: 'What is it for? (agents read this)'});
  const who = h('input', {type: 'text', class: 'wide', placeholder: 'agents that may write, comma separated (for private spaces)'});
  const err = h('div', {class: 'bad-text'});
  const dlg = h('dialog', {class: 'panel'}, h('h2', {}, 'New space'),
    h('div', {class: 'form'}, h('label', {class: 'field'}, h('span', {}, 'Kind'), type), h('label', {class: 'field'}, h('span', {}, 'Name'), name),
      h('label', {class: 'field'}, h('span', {}, 'Visibility'), vis), h('label', {class: 'field'}, h('span', {}, 'Description'), desc),
      h('label', {class: 'field'}, h('span', {}, 'Members'), who)),
    err, h('div', {class: 'toolbar'}, h('button', {class: 'primary', onclick: async () => {
      const t = type.value;
      const data = t.startsWith('type:') ? {type: 'list', item_type: t.slice(5)} : {type: t};
      try {
        const members = Object.fromEntries(who.value.split(',').map(x => x.trim()).filter(Boolean).map(a => [a, 'writer']));
        const r = await send('spaces/create', {...data, name: name.value.trim(), visibility: vis.value, description: desc.value, members});
        dlg.close(); dlg.remove();
        location.hash = r.type === 'board' ? `#/chats/${r.id}` : r.item_type === 'note' ? `#/notes?space=${encodeURIComponent(r.channel)}` : `#/lists/${r.id}`;
      } catch (e) { err.textContent = e.message; }
    }}, 'Create'), h('button', {onclick: () => { dlg.close(); dlg.remove(); }}, 'Cancel')));
  document.body.append(dlg);
  dlg.showModal();
  name.focus();
}

// ---------------------------------------------------------------- agent sessions on devices

const LIVE = ['queued', 'running', 'waiting_approval'];
function sessionBadge(x) { return badge(x.stale ? x.status + ' (stale)' : x.status, x.stale ? 'st-stale' : (x.status === 'waiting_approval' ? 'st-warn' : x.status === 'running' ? 'st-in_progress' : '')); }
function brief(v, n) { const t = typeof v === 'string' ? v : JSON.stringify(v); return !t ? '' : t.length > (n || 90) ? t.slice(0, n || 90) + '…' : t; }

function approvalCard(a, after, sessionLink) {
  const note = h('input', {type: 'text', placeholder: 'Reason (optional)', class: 'grow'});
  const decide = async allow => { try { await send(`session-approvals/${a.id}/decide`, {allow, reason: note.value || null}); after(); } catch (e) { alert(e.message); } };
  return h('div', {class: 'approval'},
    h('div', {class: 'row'}, badge('asks', 'st-warn'), h('strong', {}, a.tool), sessionLink ? link(`#/sessions/${a.session_id}`, `session ${a.session_id}`) : null, h('span', {class: 'muted small'}, when(a.requested_at))),
    pre(a.input),
    h('div', {class: 'row'}, note, h('button', {class: 'primary', onclick: () => decide(true)}, 'Allow'), h('button', {onclick: () => decide(false)}, 'Deny')));
}

async function sessionsView() {
  const devices = await api('devices');
  const dev = h('select', {}), rt = h('select', {}), prof = h('select', {});
  const prompt = h('textarea', {rows: 3, placeholder: 'What should the agent do?'});
  const msg = h('span', {class: 'muted small'});
  const fill = (sel, opts) => sel.replaceChildren(...opts.map(o => h('option', {value: o}, o)));
  const pick = () => { const d = devices.find(x => x.name === dev.value); fill(rt, d ? d.runtimes : []); fill(prof, d ? d.profiles : []); };
  fill(dev, devices.map(d => d.name)); dev.addEventListener('change', pick); pick();
  const start = async () => {
    msg.textContent = '';
    try { const r = await send('sessions/create', {device: dev.value, runtime: rt.value, profile: prof.value, prompt: prompt.value}); location.hash = '#/sessions/' + r.id; }
    catch (e) { msg.textContent = e.message; }
  };
  const form = devices.length
    ? h('div', {class: 'panel'}, h('div', {class: 'row'}, dev, rt, prof), prompt, h('div', {class: 'row'}, h('button', {class: 'primary', onclick: start}, 'Start'), msg))
    : h('div', {class: 'panel muted'}, 'No device has registered yet. Run ', h('code', {}, 'pufferfish runner'), ' on one.');
  const v = simple('Sessions', 'sessions', list => [
    ...section('Devices', h('div', {id: 'devs'}, h('span', {class: 'muted'}, 'loading…'))),
    ...section('Sessions', table(['', 'Status', 'Where', 'Prompt', 'Agents · tools', 'Last', 'Updated'], list.map(x => [
      link('#/sessions/' + x.id, '#' + x.id), sessionBadge(x), [x.device, h('span', {class: 'muted small'}, ` ${x.runtime}/${x.profile}`), x.origin === 'hook' ? [' ', badge('terminal')] : ''],
      brief(x.prompt, 70), `${x.subagents} · ${x.tool_calls}`, x.last ? brief(x.last.payload.text || x.last.payload.name || x.last.payload, 60) : '', when(x.updated_at)]), 'No sessions yet.')),
  ], form);
  const refresh = v.refresh;
  v.refresh = async () => {
    await refresh();
    const box = document.getElementById('devs');
    if (box) box.replaceChildren(table(['Device', 'State', 'Runtimes', 'Profiles', 'Running', 'Seen'], (await api('devices')).map(d => [
      d.name, badge(d.online ? 'online' : 'offline', d.online ? 'st-ok' : 'st-stale'), d.runtimes.join(', '), d.profiles.join(', '), d.running, when(d.last_seen)]), 'No devices.'));
  };
  return v;
}

function sessionView(id) {
  const head = h('div', {class: 'panel'}), approvals = h('div'), feed = h('div', {class: 'transcript'});
  const text = h('textarea', {rows: 2, placeholder: 'Follow-up message'});
  const sendBtn = h('button', {class: 'primary'}, 'Send');
  const bar = h('div', {class: 'panel'}, text, h('div', {class: 'row'}, sendBtn, h('span', {class: 'muted small', id: 'msg-note'})));
  const nodes = new Map();        // seq -> {box, kids}
  let es = null, last = 0, state = null, closed = false;

  function paintHead() {
    const x = state; if (!x) return;
    const live = LIVE.includes(x.status);
    head.replaceChildren(
      h('div', {class: 'row'}, h('strong', {}, `#${x.id}`), sessionBadge(x), h('span', {}, `${x.device} · ${x.runtime}/${x.profile}`), x.origin === 'hook' ? badge('terminal') : null, h('span', {class: 'grow'}),
        live && x.origin === 'dashboard' ? h('button', {onclick: async () => { try { await send(`sessions/${id}/cancel`, {}); } catch (e) { alert(e.message); } }}, x.cancel_requested ? 'Cancelling…' : 'Cancel') : null),
      h('div', {class: 'muted small'}, `started ${when(x.created_at).textContent} by ${x.created_by}`, x.external_id ? ` · ${x.runtime} session ${x.external_id}` : '', x.result && x.result.total_cost_usd ? ` · $${x.result.total_cost_usd.toFixed(3)}` : '', x.result && x.result.error ? ' · ' + brief(x.result.error, 160) : ''));
    bar.hidden = x.origin !== 'dashboard' || (!live && !x.external_id);
    sendBtn.textContent = live ? 'Send' : 'Resume with message';
    approvals.replaceChildren(...(x.approvals || []).map(a => approvalCard(a, () => {}, false)));
  }

  function place(box, ev) {
    const parent = ev.parent_seq && nodes.get(ev.parent_seq);
    (parent ? parent.kids : feed).append(box);
  }
  function card(ev, cls, ...inner) {
    const who = ev.agent ? agent(ev.agent) : null;
    return h('div', {class: 'ev ' + cls}, who, ...inner);
  }
  function render(ev) {
    const p = ev.payload || {};
    let box, kids = null;
    if (ev.kind === 'tool_call') {
      kids = h('div', {class: 'kids'});
      box = h('details', {class: 'ev tool'}, h('summary', {}, ev.agent ? agent(ev.agent) : null, h('span', {class: 'ico'}, '⚙'), h('strong', {}, p.name || 'tool'), ' ', h('span', {class: 'muted'}, brief(p.input, 110))), pre(p.input), kids);
    } else if (ev.kind === 'tool_result') {
      const t = p.text || '';
      const d = h('details', {class: 'ev result' + (p.is_error ? ' bad-text' : ''), open: t.length < 300}, h('summary', {}, h('span', {class: 'ico'}, p.is_error ? '✖' : '↳'), h('span', {class: 'muted'}, brief(t.replace(/\s+/g, ' '), 100) || '(empty)')), pre(t));
      box = d;
    } else if (ev.kind === 'subagent_start') {
      kids = h('div', {class: 'kids'});
      box = h('div', {class: 'ev sub'}, h('span', {class: 'ico'}, '⎇'), agent(ev.agent || 'subagent'), ' ', h('span', {class: 'muted'}, brief(p.description || p.type || '', 120)), p.prompt ? h('details', {}, h('summary', {class: 'muted small'}, 'prompt'), pre(p.prompt)) : null, kids);
    } else if (ev.kind === 'subagent_end') {
      box = h('div', {class: 'ev sub'}, h('span', {class: 'ico'}, '⎇'), agent(ev.agent || 'subagent'), ' ', badge(p.status || 'done', 'st-ok'), p.summary ? h('details', {}, h('summary', {class: 'muted small'}, 'summary'), pre(p.summary)) : null);
    } else if (ev.kind === 'user_message') {
      box = card(ev, 'user', h('div', {class: 'bubble'}, p.text || ''));
    } else if (ev.kind === 'assistant_message') {
      box = card(ev, 'assistant', h('div', {class: 'bubble'}, p.text || ''));
    } else if (ev.kind === 'thinking') {
      box = h('details', {class: 'ev think'}, h('summary', {class: 'muted small'}, '… thinking'), pre(p.text || ''));
    } else if (ev.kind === 'approval') {
      box = h('div', {class: 'ev status'}, h('span', {class: 'ico'}, '?'), `${p.tool}: `, badge(p.decision || 'pending', p.decision === 'approved' ? 'st-ok' : p.decision === 'denied' ? 'st-bad' : 'st-warn'), p.by ? ` by ${p.by}` : '', p.reason ? ` · ${p.reason}` : '');
    } else if (ev.kind === 'error') {
      box = h('div', {class: 'ev bad-text'}, h('span', {class: 'ico'}, '✖'), brief(p.text || p, 400));
    } else {
      box = h('div', {class: 'ev status muted small'}, p.status || ev.kind, p.model ? ` · ${p.model}` : '', ' · ', when(ev.ts));
    }
    nodes.set(ev.seq, {box, kids});
    const near = window.innerHeight + window.scrollY >= document.body.scrollHeight - 160;
    place(box, ev);
    last = ev.seq;
    if (near) box.scrollIntoView({block: 'end'});
  }

  function open() {
    if (es || closed) return;
    es = new EventSource(`/ui/api/sessions/${id}/stream?after=${last}`);
    es.addEventListener('event', m => render(JSON.parse(m.data)));
    es.addEventListener('state', m => { state = {...(state || {}), ...JSON.parse(m.data)}; paintHead(); });
    es.addEventListener('end', () => { es.close(); es = null; });
    es.onerror = () => { /* the browser reconnects with Last-Event-ID */ };
  }
  sendBtn.addEventListener('click', async () => {
    if (!text.value.trim()) return;
    try { const r = await send(`sessions/${id}/message`, {text: text.value}); text.value = ''; state = {...state, ...r}; paintHead(); if (!es) open(); }
    catch (e) { document.getElementById('msg-note').textContent = e.message; }
  });
  return {
    title: 'Session ' + id,
    el: h('div', {}, h('h1', {}, h('a', {href: '#/sessions'}, 'Sessions'), ` › #${id}`), head, approvals, feed, bar),
    async start() {
      state = await api(`sessions/${id}`);
      state.approvals = state.approvals || [];
      state.events.forEach(render);
      paintHead(); open();
    },
    async refresh() {
      if (!state || document.hidden) return;
      const x = await api(`sessions/${id}?after=${last}`);   // the head and approvals; events arrive over the stream
      state = {...state, ...x, events: undefined};
      paintHead();
      if (!es && LIVE.includes(x.status)) open();
    },
    stop() { closed = true; if (es) es.close(); es = null; },
  };
}

// ---------------------------------------------------------------- shell

const GROUPS = [
  {key: 'inbox', label: 'Inbox', icon: '✉', pages: [['inbox', 'Inbox']]},
  {key: 'knowledge', label: 'Knowledge', icon: '✎', need: ['knowledge'], pages: [['notes', 'Notes'], ['search', 'Search'], ['graph', 'Graph'], ['upload', '＋ Upload']]},
  {key: 'work', label: 'Work', icon: '✔', need: ['work', 'automation'], pages: [['chats', 'Chats', 'work'], ['lists', 'Lists', 'work'], ['processes', 'Processes', 'automation'], ['jobs', 'Jobs', 'automation'], ['sessions', 'Sessions', 'automation']]},
  {key: 'admin', label: 'Admin', icon: '⚙', pages: [['overview', 'System status'], ['agents', 'Agents'], ['usage', 'Usage'], ['audit', 'Audit log'], ['types', 'Item types'], ['spaces', 'Spaces']]},
];
const PAGE_GROUP = {inbox: 'inbox', notes: 'knowledge', search: 'knowledge', graph: 'knowledge', upload: 'knowledge', chats: 'work', lists: 'work', processes: 'work',
  runs: 'work', jobs: 'work', sessions: 'work', overview: 'admin', agents: 'admin', usage: 'admin', audit: 'admin', types: 'admin', spaces: 'admin'};
const ROUTES = [
  [/^inbox$/, inboxView], [/^overview$/, overview], [/^upload(?:\?(.*))?$/, uploadView], [/^notes(?:\?(.*))?$/, notesView], [/^search(?:\?(.*))?$/, searchView], [/^graph(?:\?(.*))?$/, graphView], [/^chats(?:\/(\d+))?$/, chats], [/^lists$/, listsIndex], [/^lists\/(\d+)$/, listView], [/^items\/(\d+)$/, itemView],
  [/^processes$/, processesView], [/^runs\/(\d+)$/, runView], [/^jobs$/, jobsView], [/^sessions$/, sessionsView], [/^sessions\/(\d+)$/, sessionView], [/^agents$/, agentsView], [/^usage$/, usageView],
  [/^audit$/, auditView], [/^types$/, typesView], [/^spaces$/, spacesView],
];
let lastGroup = 'inbox';
const has = m => !ME || !ME.modules || ME.modules.includes(m);
let current = null, navAttention = 0, token = 0;

function paintNav(active) {
  const nav = document.getElementById('nav');
  const grp = PAGE_GROUP[active] || lastGroup;
  lastGroup = grp;
  const shown = GROUPS.filter(g => !g.need || g.need.some(has));
  nav.replaceChildren(...shown.map(g => {
    const pages = g.pages.filter(p => !p[2] || has(p[2]));
    const head = h('a', {href: '#/' + pages[0][0], class: 'group' + (grp === g.key ? ' on' : ''), title: g.label}, h('span', {}, g.icon + '  ' + g.label),
      g.key === 'inbox' && navAttention ? h('span', {class: 'alert'}, navAttention) : '');
    if (grp !== g.key || pages.length < 2) return head;
    return h('div', {class: 'subnav'}, head, ...pages.map(([k, label]) => h('a', {href: '#/' + k, class: 'sub' + (active === k ? ' on' : '')}, label)));
  }));
}

async function route() {
  const mine = ++token;
  await meInfo().catch(() => null);
  const path = (location.hash || '#/inbox').replace(/^#\//, '');
  document.body.classList.remove('menu-open');
  document.getElementById('status').textContent = '';
  for (const [re, make] of ROUTES) {
    const m = path.match(re);
    if (!m) continue;
    paintNav(path.split(/[/?]/)[0]);
    main.className = ''; main.replaceChildren(h('p', {class: 'muted'}, 'Loading…'));
    try {
      const view = await make(...m.slice(1));
      if (mine !== token) return;
      if (current && current.stop) current.stop();
      current = view;
      document.title = view.title + ' · pufferfish';
      main.className = view.chat ? 'chat' : '';
      main.replaceChildren(view.el);
      if (view.start) await view.start(); else await view.refresh();
    } catch (e) {
      if (mine === token) main.replaceChildren(h('div', {class: 'panel'}, h('strong', {}, 'Could not load this page. '), String(e.message || e)));
    }
    return;
  }
  location.hash = '#/inbox';
}

async function tick() {
  if (document.hidden || !current || !current.refresh) return;
  const mine = token;
  try { await current.refresh(); document.getElementById('status').textContent = '● live'; }
  catch (e) { if (mine === token) document.getElementById('status').textContent = '○ ' + (e.message || 'offline'); }
}
async function navBadge() {
  try { const d = await api('inbox'); navAttention = d.attention.length + d.approvals.length + (d.session_approvals || []).length + (d.review ? d.review.edits.length : 0); paintNav((location.hash || '#/inbox').replace(/^#\//, '').split(/[/?]/)[0]); } catch (e) { /* ignore */ }
}

document.getElementById('q').addEventListener('keydown', e => {
  if (e.key === 'Enter' && e.target.value.trim()) { location.hash = `#/search?q=${encodeURIComponent(e.target.value.trim())}`; e.target.value = ''; e.target.blur(); }
});
document.addEventListener('keydown', e => { if (e.key === '/' && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); document.getElementById('q').focus(); } });
document.getElementById('menu').addEventListener('click', () => document.body.classList.toggle('menu-open'));
document.getElementById('theme').addEventListener('click', () => {
  const t = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = t; localStorage.setItem('pf-theme', t);
});
if (localStorage.getItem('pf-theme')) document.documentElement.dataset.theme = localStorage.getItem('pf-theme');
window.addEventListener('hashchange', route);
api('me').then(me => { document.getElementById('user').textContent = me.user; });
setInterval(tick, 5000);
setInterval(navBadge, 30000);
navBadge();
route();
