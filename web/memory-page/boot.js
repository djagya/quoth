/* The memory page: no browser storage, raw query or excerpts outside this page. */
(() => {
  'use strict';
  const P = '/api/memory/v1';
  const NS = 'http://www.w3.org/2000/svg';
  // [view, icon]
  const NAV = [['Overview', 'home'], ['Review', 'quill'], ['Memories', 'book'], ['Core', 'candle'], ['Ask', 'search']];
  // Views the 60-second poll may re-render: no typed input, open detail or scroll position to lose.
  const autoRefresh = new Set(['Overview', 'Core']);
  let page, active = 'Overview', generation = 0;
  // Memory table filters, the open detail and review marks live in page RAM only; never browser storage.
  // Memories open on what was added this week.
  const NEW_FILTERS = () => ({status: '', kind: '', authority: '', q: '', added: 'week', review: ''});
  const memoryState = {filters: NEW_FILTERS(), offset: 0, detail: null, back: null};
  const reviewState = {mode: 'order', drops: new Set()};
  let refreshesOpen = false;  // Overview redraws every minute; an opened fold stays open
  const WHO = {owner: 'you', assistant: 'the assistant', imported: 'imported'};
  const UNAVAILABLE = {
    ledger_unconfigured: 'Ledger not configured: start the control sidecar with --ledger.',
    ledger_unavailable: 'Ledger file missing or unreadable (opened read-only).',
    core_unconfigured: 'Core not configured: start the control sidecar with --core-dir and/or --ledger.',
    core_unavailable: 'Published core.md could not be read.',
    sidecar_unconfigured: 'Quoth sidecar socket not configured: start the page with --quoth-socket.',
    sidecar_unavailable: 'Quoth sidecar not reachable on its socket; the assistant\'s own recall may be down too.',
    sidecar_outdated: 'The Quoth sidecar is older than this page; update it to the same release.',
    episodes_unconfigured: 'The Quoth sidecar runs without --episodes; nothing to search.',
    evidence_unconfigured: 'The sidecar has no vault configured, so no notes can be searched.',
    evidence_unavailable: 'The vault snapshot is not ready yet, so no notes can be searched.',
    receipts_unconfigured: 'Refresh receipts not configured: start the control sidecar with --nightly-receipts.',
    busy: 'Another question is still running. Try again in a moment.',
  };
  // Presort suggestions, named with the same tags the assistant uses in chat.
  const SUGGEST = {
    accept: {tag: 'remember', title: 'Remember', blurb: 'Durable and about you: the assistant suggests keeping it.'},
    keep: {tag: 'your call', title: 'Your call', blurb: 'The assistant could not judge; it stays pending under “ok”.'},
    none: {tag: 'unsorted', title: 'Not presorted yet', blurb: 'The assistant has not read these yet.'},
    duplicate: {tag: 'duplicate', title: 'Duplicates', blurb: 'Another memory already says this; that one stays.'},
    covered: {tag: 'in notes', title: 'Already in your notes', blurb: 'Your vault says it already; the note stays the source.'},
    stale: {tag: 'outdated', title: 'Outdated', blurb: 'True once, no longer.'},
    reject: {tag: 'drop', title: 'Drop', blurb: 'Wrong, one-off, or not about you.'},
  };
  const TO_READ = ['accept', 'keep', 'none'];
  const CLEANUP = ['duplicate', 'covered', 'stale', 'reject'];
  const REASONS = {pending_queue_large: 'more than 40 waiting', pending_queue_old: 'oldest waiting over two weeks',
    core_picks_behind: 'the nightly pick is behind', core_stale: 'the published core is out of date', core_unpublished: 'no core published yet',
    core_unreadable: 'the published core cannot be read'};
  const ICONS = {
    home: ['M4 11.5 12 5l8 6.5', 'M6 10v9h12v-9', 'M10 19v-5h4v5'],
    quill: ['M19.5 4.5C13 5 8.5 9.5 7 16l-1.5 3.5L9 18c6.5-1.5 10.5-6.5 10.5-13.5Z', 'M7 16.5l5-5'],
    book: ['M6 4.5h9.5A2.5 2.5 0 0 1 18 7v12.5H8.5A2.5 2.5 0 0 1 6 17Z', 'M6 17a2.5 2.5 0 0 1 2.5-2.5H18', 'M9.5 8h5'],
    candle: ['M12 3.5c1.6 1.8 1.6 3.4 0 4.8-1.6-1.4-1.6-3 0-4.8Z', 'M9.5 10.5h5V20h-5Z', 'M7 20h10'],
    search: ['M10.5 4.5a6 6 0 1 0 0 12 6 6 0 0 0 0-12Z', 'M15 15l4.5 4.5'],
    copy: ['M9 9h10v10.5H9Z', 'M6 15.5H5V4.5h10v1'],
    back: ['M14.5 6l-6 6 6 6'],
    next: ['M9.5 6l6 6-6 6'],
    down: ['M6.5 9.5l5.5 5.5 5.5-5.5'],
    alert: ['M12 4.5 20.5 19h-17Z', 'M12 10v4', 'M12 16.5v.5'],
    check: ['M5.5 12.5l4 4 9-9.5'],
  };
  // The mark: a perched raven, eye cut out (even-odd), on a 48-unit grid; the perch is drawn apart.
  const RAVEN = 'M3 16.4C5.6 14.4 8.6 12.9 11.4 12C13.2 10 16.6 9.2 19.8 9.9C22.6 10.6 24.6 12.4 26.2 14.4' +
    'C31.4 17 38 21.6 43.6 26.8L47.4 31.4L44.4 32.2C41.4 30.6 38.6 30 35.6 30.2C30.6 31.8 24 31.2 20 28.2' +
    'C17 25.8 15.4 23 14.6 20.8L13.2 21.2L13.4 19.4L11.8 19.6L12.2 18C10 17.6 6.4 17.4 3 16.4Z' +
    'M18 13.2a1.2 1.2 0 1 0 -2.4 0a1.2 1.2 0 1 0 2.4 0Z';

  function node(tag, text, cls) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = String(text);
    if (cls) el.className = cls;
    return el;
  }
  function button(label, action, parent, cls) {
    const el = node('button', label, cls);
    el.type = 'button';
    el.addEventListener('click', action);
    parent.append(el);
    return el;
  }
  function icon(name, cls) {
    const el = document.createElementNS(NS, 'svg');
    el.setAttribute('viewBox', '0 0 24 24'); el.setAttribute('aria-hidden', 'true'); el.setAttribute('focusable', 'false');
    el.setAttribute('class', 'quoth-icon' + (cls ? ' ' + cls : ''));
    for (const d of ICONS[name]) { const path = document.createElementNS(NS, 'path'); path.setAttribute('d', d); el.append(path); }
    return el;
  }
  function raven(cls) {
    const el = document.createElementNS(NS, 'svg');
    el.setAttribute('viewBox', '0 0 48 48'); el.setAttribute('aria-hidden', 'true'); el.setAttribute('focusable', 'false');
    el.setAttribute('class', 'quoth-raven' + (cls ? ' ' + cls : ''));
    const pose = document.createElementNS(NS, 'g'); pose.setAttribute('transform', 'rotate(16 24 24) translate(-1 -3)');
    const bird = document.createElementNS(NS, 'path'); bird.setAttribute('d', RAVEN); bird.setAttribute('fill-rule', 'evenodd');
    const perch = document.createElementNS(NS, 'path'); perch.setAttribute('d', 'M22.4 31 21.6 38.6M27 32.4 27.4 38.6M12 39h26');
    perch.setAttribute('class', 'quoth-perch');
    pose.append(bird); el.append(pose, perch);
    return el;
  }
  // A button with an icon and a visible (or screen-reader-only) label.
  function iconButton(name, label, action, parent, cls, hideLabel) {
    const el = button(undefined, action, parent, cls);
    el.append(icon(name), node('span', label, hideLabel ? 'quoth-sr' : undefined));
    return el;
  }
  async function api(path, method = 'GET', payload) {
    const response = await fetch(P + path, {
      method, credentials: 'same-origin', cache: 'no-store',
      headers: payload === undefined ? {} : {'Content-Type': 'application/json'},
      body: payload === undefined ? undefined : JSON.stringify(payload),
    });
    if (!response.ok) {
      const error = new Error('API ' + response.status);
      error.status = response.status;
      try { error.code = (await response.json())?.error?.code; } catch (_) { error.code = undefined; }
      throw error;
    }
    return response.status === 204 ? null : response.json();
  }
  function failure(parent, error, fallback) {
    message(parent, UNAVAILABLE[error?.code] || fallback);
  }
  // A notice: ok (information), unavailable (warning or error). Text only, never markup.
  function message(parent, text, state = 'unavailable') {
    const p = node('p', undefined, 'quoth-state');
    p.dataset.state = state;
    p.append(icon(state === 'ok' ? 'check' : 'alert'), node('span', text));
    parent.append(p);
    return p;
  }
  // An empty state: plain meaning first, then (sometimes) a line of Poe.
  function empty(parent, text, epigraph) {
    const box = node('div', undefined, 'quoth-empty');
    box.append(raven('quoth-empty-mark'), node('p', text, 'quoth-empty-text'));
    if (epigraph) box.append(node('p', epigraph, 'quoth-epigraph'));
    parent.append(box);
    return box;
  }
  function field(parent, label, value) {
    const row = node('div', undefined, 'quoth-row');
    row.append(node('dt', label), node('dd', value == null ? 'Unknown — not observed' : value));
    parent.append(row);
    return row;
  }
  function pageHead(parent, title, lede, eyebrow) {
    const head = node('header', undefined, 'quoth-pagehead');
    if (eyebrow) head.append(node('p', eyebrow, 'quoth-eyebrow'));
    const h2 = node('h2', title); h2.tabIndex = -1; head.append(h2);
    if (lede) head.append(node('p', lede, 'quoth-lede'));
    parent.append(head);
    return head;
  }
  function section(parent, title, cls) {
    const el = node('section', undefined, 'quoth-section' + (cls ? ' ' + cls : ''));
    const h3 = node('h3', title); el.append(h3);
    parent.append(el);
    return el;
  }
  function chip(text, tone, parent) {
    const el = node('span', text, 'quoth-chip');
    el.dataset.tone = tone || 'plain';
    parent?.append(el);
    return el;
  }
  function dot(status) {
    const el = node('span', undefined, 'quoth-dot');
    el.dataset.status = status || 'unknown';
    el.setAttribute('aria-hidden', 'true');
    return el;
  }
  function meter(parent, value, max, label) {
    const bar = node('span', undefined, 'quoth-meter');
    bar.setAttribute('role', 'img'); bar.setAttribute('aria-label', label);
    const fill = node('span'); fill.style.width = Math.min(100, max ? value / max * 100 : 0).toFixed(1) + '%';
    bar.append(fill); parent.append(bar);
    return bar;
  }
  function number(n) { return n == null ? '—' : Number(n).toLocaleString('en-GB'); }
  function plural(n, one, many) { return number(n) + ' ' + (n === 1 ? one : (many || one + 's')); }
  function day(value) { return value ? String(value).slice(0, 10) : '—'; }
  function stamp(value) { return value ? String(value).replace('T', ' ').slice(0, 16) : '—'; }
  function ago(value) {
    const ms = Date.now() - new Date(value).getTime();
    if (!value || Number.isNaN(ms)) return 'unknown';
    const minutes = Math.round(ms / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 90) return minutes + ' min ago';
    const hours = Math.round(minutes / 60);
    return hours < 48 ? hours + ' h ago' : Math.round(hours / 24) + ' days ago';
  }
  // Copy a reply phrase (never memory text) to the clipboard; the live region says what happened.
  async function copyText(text, control) {
    let done = false;
    try { if (window.navigator?.clipboard) { await window.navigator.clipboard.writeText(text); done = true; } } catch (_) { done = false; }
    const label = control.querySelector('span');
    if (label) label.textContent = done ? 'Copied' : 'Select to copy';
    announce(done ? 'Copied “' + text + '”' : 'Copy unavailable here: select the text instead.');
    if (typeof setTimeout === 'function') setTimeout(() => { if (label) label.textContent = 'Copy'; }, 2000);
  }
  function say(parent, phrase, cls, onCopy) {
    const wrap = node('span', undefined, 'quoth-say' + (cls ? ' ' + cls : ''));
    const text = node('q', phrase, 'quoth-phrase');
    wrap.append(text);
    const copy = iconButton('copy', 'Copy', onCopy || (() => copyText(text.textContent, copy)), wrap, 'quoth-copy');
    copy.setAttribute('aria-label', 'Copy “' + phrase + '”');
    parent.append(wrap);
    return {wrap, text, copy};
  }
  function announce(text) {
    page.querySelector('.quoth-live').textContent = text;
  }
  // What the owner typed to ask is cleared when the view is left.
  function clearSensitive() {
    generation += 1;
    for (const input of page.querySelectorAll('[data-private]')) input.value = '';
  }
  function skeleton() {
    const box = node('div', undefined, 'quoth-loading');
    box.setAttribute('aria-hidden', 'true');
    for (const width of [38, 92, 84, 70, 88, 60]) { const line = node('span'); line.style.width = width + '%'; box.append(line); }
    return box;
  }
  function renderFrame(focus) {
    const pane = page.querySelector('.quoth-content');
    pane.replaceChildren();
    const view = node('div', undefined, 'quoth-view'); const wait = skeleton();
    pane.append(view, wait); pane.setAttribute('aria-busy', 'true');
    for (const b of page.querySelectorAll('.quoth-nav button')) {
      if (b.dataset.view === active) { b.setAttribute('aria-current', 'page'); revealTab(b); } else b.removeAttribute('aria-current');
    }
    const render = {'Overview': overview, 'Review': reviewQueue, 'Memories': memories, 'Core': coreView, 'Ask': ask}[active];
    render(view).catch(error => {
      if (view.isConnected) failure(view, error, 'The memory page could not reach its server, or your sign-in expired: reload the page. Nothing inferred.');
    }).finally(() => {
      wait.remove(); pane.removeAttribute('aria-busy');
      if (focus && view.isConnected) view.querySelector('h2')?.focus();
    });
  }
  // Phone tab strip: say which edges have more tabs (CSS fades them) and keep the active tab in view.
  function railEdges() {
    const rail = page.querySelector('.quoth-rail');
    const more = rail.scrollWidth - rail.clientWidth;
    rail.dataset.edge = !(more > 2) ? 'none' : rail.scrollLeft <= 2 ? 'end' : rail.scrollLeft >= more - 2 ? 'start' : 'both';
  }
  function revealTab(tab) {
    const rail = page.querySelector('.quoth-rail');
    if (!rail || !(rail.scrollWidth > rail.clientWidth)) return;
    const r = rail.getBoundingClientRect(), b = tab.getBoundingClientRect();
    if (b.left < r.left + 32 || b.right > r.right - 32) rail.scrollLeft += b.left - r.left - (r.width - b.width) / 2;
    railEdges();
  }
  function go(view) { clearSensitive(); memoryState.detail = null; active = view; renderFrame(true); }
  function who(c) { return WHO[c.authority] || c.authority; }
  // Ledger actors and proposers: 'owner', 'assistant' or 'assistant:<context>'; others shown as stored.
  function actor(name) {
    const value = String(name ?? '');
    if (value === 'owner') return 'you';
    if (value === 'assistant') return 'the assistant';
    if (value.startsWith('assistant:')) return 'the assistant (' + value.slice(10) + ')';
    return value;
  }
  // Added by a job from the owner's own words, not yet looked at by the owner. The list says so itself.
  function unreviewed(c) { return c.unreviewed ?? (c.review_status === 'accepted' && !!c.auto_accepted && !c.reviewed_at); }
  function statusLabel(c) {
    if (c.superseded_by) return c.review_status + ' · replaced by #' + c.superseded_by;
    if (c.valid_to) return c.review_status + ' · ended ' + String(c.valid_to).slice(0, 10);
    return unreviewed(c) ? c.review_status + ' · not reviewed' : c.review_status;
  }
  // Rejected, expired, replaced or forgotten: on the record, never recalled.
  function nevermore(c) { return c.review_status === 'rejected' || c.review_status === 'expired' || !!c.superseded_by || !!c.valid_to; }
  function statusChip(c, parent) {
    const tone = nevermore(c) ? 'never' : c.review_status === 'pending' || unreviewed(c) ? 'wait' : c.review_status === 'accepted' ? 'ok' : 'plain';
    return chip(statusLabel(c), tone, parent);
  }
  function openMemory(id) {
    if (!memoryState.detail) memoryState.back = active;
    clearSensitive(); memoryState.detail = id; active = 'Memories'; renderFrame(true);
  }
  function memoryLink(id, parent, label) {
    const link = button(label || '#' + id, () => openMemory(id), parent);
    link.className = 'quoth-link' + (label && label !== '#' + id ? ' quoth-link-text' : '');
    link.setAttribute('aria-label', 'Open memory ' + id + (label && label !== '#' + id ? ': ' + label : ''));
    return link;
  }
  function select(parent, label, value, options, onChange) {
    const wrap = node('label', label, 'quoth-field');
    const pick = node('select');
    for (const [optionValue, text] of options) {
      const option = node('option', text); option.value = optionValue; pick.append(option);
    }
    pick.value = value;
    pick.addEventListener('change', () => onChange(pick.value));
    wrap.append(pick); parent.append(wrap);
    return pick;
  }
  function table(parent, columns, rows, caption, cls) {
    const el = node('table', undefined, 'quoth-table' + (cls ? ' ' + cls : ''));
    if (caption) el.append(node('caption', caption));
    const head = node('thead'); const headRow = node('tr'); head.append(headRow);
    for (const column of columns) { const th = node('th', column); th.setAttribute('scope', 'col'); headRow.append(th); }
    const bodyRows = node('tbody');
    for (const cells of rows) {
      const tr = node('tr'); bodyRows.append(tr);
      cells.forEach((cell, index) => {
        const td = node('td'); td.dataset.label = columns[index];
        if (cell && typeof cell === 'object') td.append(cell); else td.textContent = cell == null ? '—' : String(cell);
        if (td.textContent === '—') td.dataset.empty = 'true';
        tr.append(td);
      });
    }
    el.append(head, bodyRows);
    const scroll = node('div', undefined, 'quoth-table-wrap'); scroll.append(el); parent.append(scroll);
    return el;
  }

  // ------------------------------------------------------------ overview

  async function overview(pane) {
    pageHead(pane, 'Overview', 'What waits for you, what the assistant knows, and whether its nightly jobs ran.');
    const [queue, ledgerTotals, core, refresh, side] = await Promise.allSettled([
      api('/memory/queue'), api('/memory/claims', 'POST', {offset: 0, limit: 1}), api('/memory/core'),
      api('/memory/refresh'), api('/memory/sidecar')]);
    if (!pane.isConnected) return;
    const grid = node('div', undefined, 'quoth-overview'); pane.append(grid);
    needsYou(grid, queue);
    assistantKnows(grid, ledgerTotals, core, side);
    health(grid, refresh, side);
  }
  function needsYou(grid, result) {
    const card = section(grid, 'Needs you', 'quoth-card quoth-hero');
    if (result.status === 'rejected') { failure(card, result.reason, 'Review queue unavailable; nothing inferred.'); return; }
    const out = result.value;
    if (!out.pending && !out.unreviewed) { empty(card, 'Nothing waits for your review.', '“Only this and nothing more.”'); return; }
    if (out.pending) {
      const plan = out.plan;
      const figure = node('p', undefined, 'quoth-figure');
      figure.append(node('span', number(out.pending), 'quoth-numeral'), node('span', out.pending === 1 ? 'memory waits for your word' : 'memories wait for your word'));
      card.append(figure);
      card.append(node('p', 'After the clean-up, about ' + plural(plan.to_read, 'memory', 'memories') + ' to read: ' +
        plural(plan.rounds, 'round') + ' of ' + (plan.round_size || 10) + '.', 'quoth-plan'));
      composition(card, out);
      const act = node('div', undefined, 'quoth-actions'); card.append(act);
      const tell = node('p', 'To start, say to the assistant ', 'quoth-tell'); say(tell, 'review memory'); act.append(tell);
      iconButton('next', 'Open the review', () => go('Review'), act, 'quoth-primary');
      const meta = node('p', undefined, 'quoth-meta'); card.append(meta);
      meta.append(dot(out.status), node('span', 'Queue ' + out.status + (out.reasons.includes('pending_queue_large') ? ' · more than 40 waiting' : '') +
        ' · oldest waiting ' + plural(Math.round(out.oldest_pending_age_days ?? 0), 'day')));
    } else card.append(node('p', 'Nothing waits for your word.', 'quoth-plan'));
    if (out.unreviewed) unreviewedBox(card, out.unreviewed);
  }
  // The memories the jobs added from the owner's own words, which the owner has not looked at.
  function unreviewedBox(parent, n) {
    const box = node('div', undefined, 'quoth-unreviewed'); parent.append(box);
    box.append(node('p', plural(n, 'memory', 'memories') + ' added from your chats without your review. The assistant already recalls the ones still current.', 'quoth-plan'));
    const tell = node('p', 'To go through them, say ', 'quoth-tell'); say(tell, '/quoth review'); box.append(tell);
    iconButton('next', 'See them in Memories', showUnreviewed, box, 'quoth-quiet');
  }
  function showUnreviewed() {
    memoryState.filters = {...NEW_FILTERS(), added: '', review: 'unreviewed'}; memoryState.offset = 0; go('Memories');
  }
  // Pending split into what the assistant will offer to clear and what you read, as one bar and a legend.
  function composition(parent, out) {
    const counts = out.counts || {};
    const total = Object.values(counts).reduce((a, b) => a + b, 0) || 1;
    const bar = node('div', undefined, 'quoth-stack');
    const legend = node('dl', undefined, 'quoth-legend');
    const parts = [...TO_READ, ...CLEANUP].filter(g => counts[g]);
    bar.setAttribute('role', 'img');
    bar.setAttribute('aria-label', parts.map(g => SUGGEST[g].tag + ' ' + counts[g]).join(', '));
    for (const group of parts) {
      const part = node('span'); part.dataset.group = group;
      part.style.flexGrow = String(counts[group] / total);
      bar.append(part);
    }
    for (const [name, groups] of [['To read', TO_READ], ['Clean-up', CLEANUP]]) {
      const n = groups.reduce((a, g) => a + (counts[g] || 0), 0);
      const row = node('div', undefined, 'quoth-legend-row');
      row.append(node('dt', name + ' · ' + number(n)));
      const dd = node('dd');
      for (const g of groups.filter(g => counts[g])) {
        const item = node('span', undefined, 'quoth-key'); item.dataset.group = g;
        item.append(node('i'), node('span', SUGGEST[g].tag + ' ' + number(counts[g]))); dd.append(item);
      }
      row.append(dd); legend.append(row);
    }
    parent.append(bar, legend);
  }
  // The core's figures come from the text shown: the latest published version, or the live compile when nothing is published.
  function coreFigures(out) {
    const latest = out.source === 'published' ? out.versions?.[0] : null;
    if (latest) return {chars: latest.chars, claims: latest.claims, limit: out.live?.limit, dropped: null};
    return out.live ? {chars: out.live.chars, claims: out.live.claim_ids.length, limit: out.live.limit, dropped: out.live.dropped_ids.length} : null;
  }
  function coreBanner(parent, out) {
    if (out.live_differs) message(parent, 'A newer core is ready' + (out.live ? ' (' + plural(out.live.claim_ids.length, 'memory', 'memories') + ')' : '') +
      '. The assistant gets it at the next publish: after a review that changes a memory, or with tonight\'s pick.');
  }
  function assistantKnows(grid, totalsResult, coreResult, sideResult) {
    const card = section(grid, 'What the assistant knows', 'quoth-card');
    const stats = node('dl', undefined, 'quoth-stats'); card.append(stats);
    const out = totalsResult.status === 'fulfilled' ? totalsResult.value : null;
    const totals = out?.ledger_totals;
    const accepted = sideResult.status === 'fulfilled' ? sideResult.value.ledger?.accepted_current : null;
    const stat = (label, value, note, tone) => {
      const row = node('div', undefined, 'quoth-stat'); if (tone) row.dataset.tone = tone;
      row.append(node('dt', label), node('dd', value, 'quoth-stat-value'));
      if (note) row.append(node('dd', note, 'quoth-stat-note'));
      stats.append(row);
    };
    if (!totals && accepted == null) { failure(card, totalsResult.reason, 'Ledger unavailable; nothing inferred.'); }
    else {
      stat('Remembered', number(accepted ?? totals?.accepted), accepted != null ? 'accepted and current: what recall may serve' : 'accepted, including replaced');
      if (out?.counts) stat('Not reviewed by you', number(out.counts.unreviewed), 'added from your own words; the assistant\'s summaries', out.counts.unreviewed ? 'wait' : undefined);
      if (totals) stat('Nevermore', number((totals.rejected || 0) + (totals.expired || 0)), 'rejected or expired: kept on the record, never recalled', 'never');
    }
    const core = node('div', undefined, 'quoth-core-summary'); card.append(core);
    core.append(node('h4', 'Core block'));
    if (coreResult.status === 'rejected') { failure(core, coreResult.reason, 'Core unavailable; nothing inferred.'); return; }
    const shown = coreResult.value;
    const figures = coreFigures(shown);
    core.append(node('p', (shown.source === 'published' ? 'Published' + (shown.versions?.[0] ? ' ' + day(shown.versions[0].compiled_at) : '') : 'Live compile, nothing published') +
      (figures?.claims != null ? ' · ' + plural(figures.claims, 'memory', 'memories') : '') + ' · the assistant\'s summary of them, loaded at the start of every session.'));
    if (figures?.limit) {
      meter(core, figures.chars, figures.limit, figures.chars + ' of ' + figures.limit + ' characters');
      core.append(node('p', number(figures.chars) + ' of ' + number(figures.limit) + ' characters' +
        (figures.dropped ? ' · ' + figures.dropped + ' dropped for budget' : ''), 'quoth-meta'));
    }
    coreBanner(core, shown);
    iconButton('next', 'Read the core', () => go('Core'), core, 'quoth-quiet');
  }
  function health(grid, refreshResult, sideResult) {
    const card = section(grid, 'Health', 'quoth-card quoth-health');
    const list = node('ul', undefined, 'quoth-checks'); card.append(list);
    const row = (status, label, detail) => {
      const li = node('li'); li.dataset.status = status || 'unknown';
      li.append(dot(status), node('span', label, 'quoth-check-label'), node('span', detail, 'quoth-check-detail'));
      list.append(li);
    };
    const s = sideResult.status === 'fulfilled' ? sideResult.value : {error: sideResult.reason?.code};
    const pageRow = () => {
      if (!s.page_version) return;
      const mismatch = s.version && s.version !== s.page_version;
      row(mismatch ? 'red' : 'green', 'This page', 'v' + s.page_version + (mismatch ? ': the sidecar runs v' + s.version + '; restart the older one' : ''));
    };
    if (sideResult.status === 'fulfilled' && !s.error) {
      const why = [...(s.ledger?.reasons || []), ...(s.evidence?.status && !['ok', 'disabled'].includes(s.evidence.status) ? ['vault ' + s.evidence.status] : [])];
      row(s.status, 'Sidecar', (s.status === 'green' ? 'ok' : s.status + ': ' + (why.map(r => REASONS[r] || r).join(', ') || 'no reason given')) + (s.version ? ' · v' + s.version : ''));
      pageRow();
      const ev = s.evidence || {};
      row(ev.status === 'ok' ? 'green' : ev.status === 'disabled' ? 'unknown' : 'red', 'Vault snapshot',
        ev.status === 'ok' ? ev.snapshot_id || 'serving' : ev.status || 'unknown');
      for (const [label, lane] of [['Assistant chats', s.episodes], ['Your chats', s.owner_episodes]]) {
        if (!lane) continue;
        row(lane.status === 'disabled' ? 'unknown' : lane.status, label, lane.status === 'disabled' ? 'disabled' :
          number(lane.messages) + ' messages · ' + number(lane.pending) + ' to embed · last tick ' + ago(lane.last_tick_at) +
          (lane.reasons?.length ? ' · ' + lane.reasons.join(', ') : ''));
      }
      row(s.quote_verification ? 'green' : 'red', 'Quote check', s.quote_verification ? 'your words are verified against chat' : 'off: approvals cannot be verified');
    } else { row('unknown', 'Sidecar', UNAVAILABLE[s.error] || 'unavailable'); pageRow(); }
    card.append(node('h4', 'Jobs'));
    const jobs = node('ul', undefined, 'quoth-checks'); card.append(jobs);
    const job = (status, label, detail) => {
      const li = node('li'); li.dataset.status = status || 'unknown';
      li.append(dot(status), node('span', label, 'quoth-check-label'), node('span', detail, 'quoth-check-detail'));
      jobs.append(li);
    };
    if (sideResult.status === 'fulfilled' && sideResult.value.core_picks) {
      const p = sideResult.value.core_picks;
      job(p.status, 'Nightly pick', p.picked_at ? plural(p.picked, 'memory', 'memories') + ' picked · ' + number(p.refused) + ' refused · ' + ago(p.picked_at) +
        (p.behind_days ? ' · ' + p.behind_days + ' days behind' : '') : 'no pick yet: the core holds the memories you reviewed');
    } else job('unknown', 'Nightly pick', s.error || sideResult.status === 'rejected' ? 'sidecar unavailable' : 'not reported');
    if (refreshResult.status === 'fulfilled') {
      const hb = refreshResult.value.heartbeat;
      if (hb?.state === 'ok') {
        job(hb.status, 'Vault refresh', (hb.last_run?.outcome || hb.status.toUpperCase()) + ' · ' + ago(hb.last_run?.recorded_at || hb.checked_at) +
          (hb.reasons.length ? ' · ' + hb.reasons.join(', ') : ''));
        job(hb.fresh_age_hours != null && hb.max_fresh_age_hours != null && hb.fresh_age_hours > hb.max_fresh_age_hours ? 'red' : 'green',
          'Fresh as of', hb.fresh_as_of ? stamp(hb.fresh_as_of) + ' (' + hb.fresh_age_hours + ' h)' : 'unknown');
      } else job('unknown', 'Vault refresh', 'heartbeat ' + (hb?.state || 'not configured'));
      refreshRuns(card, refreshResult.value);
    } else job('unknown', 'Vault refresh', UNAVAILABLE[refreshResult.reason?.code] || 'unavailable');
  }
  // The last nightly vault refreshes, folded away: outcomes, timings and reasons only, no note text.
  const OUTCOME_TONE = {SWITCH: 'ok', SKIP: 'plain', HOLD: 'wait', INCOMPLETE: 'wait', BUSY: 'wait', FAIL: 'never'};
  function refreshRuns(parent, out) {
    if (out.receipts_state !== 'ok' || !out.receipts.length) return;
    const fold = node('details', undefined, 'quoth-raw'); parent.append(fold);
    fold.open = refreshesOpen; fold.addEventListener('toggle', () => { refreshesOpen = fold.open; });
    fold.append(node('summary', 'Recent vault refreshes · ' + out.receipts.length));
    strip(fold, out.receipts);
    table(fold, ['Recorded', 'Outcome', 'Reasons'], out.receipts.slice(0, 14).map(r => [
      stamp(r.recorded_at), chip(r.outcome + (r.rollback ? ' · ' + r.rollback : ''), OUTCOME_TONE[r.outcome]), r.reasons.join(', ') || '—']), 'Newest first', 'quoth-receipts');
  }
  // One mark per night, oldest left: the shape of the last weeks at a glance, summarised for screen readers.
  function strip(parent, receipts) {
    const nights = [...receipts].reverse();
    const counts = {};
    for (const r of nights) counts[r.outcome] = (counts[r.outcome] || 0) + 1;
    const wrap = node('figure', undefined, 'quoth-nights'); parent.append(wrap);
    const row = node('div', undefined, 'quoth-nights-row');
    row.setAttribute('role', 'img');
    row.setAttribute('aria-label', 'Last ' + nights.length + ' runs: ' + Object.entries(counts).map(([k, v]) => v + ' ' + k).join(', '));
    for (const r of nights) { const mark = node('span'); mark.dataset.tone = OUTCOME_TONE[r.outcome] || 'plain'; mark.title = stamp(r.recorded_at) + ' · ' + r.outcome; row.append(mark); }
    wrap.append(row);
    const cap = node('figcaption', undefined, 'quoth-legend-inline');
    for (const [k, v] of Object.entries(counts)) { const key = node('span', undefined, 'quoth-key'); key.dataset.tone = OUTCOME_TONE[k] || 'plain'; key.append(node('i'), node('span', k + ' ' + v)); cap.append(key); }
    wrap.append(cap);
  }

  // ------------------------------------------------------------ memories

  async function memories(pane) {
    if (memoryState.detail) return memoryDetail(pane, memoryState.detail);
    pageHead(pane, 'Memories', 'What the assistant remembers, newest first. Read-only: every decision stays in your chat with the assistant, with your own words as approval.');
    const f = memoryState.filters;
    const out = await api('/memory/claims', 'POST', {...Object.fromEntries(Object.entries(f).filter(([, v]) => v)),
      offset: memoryState.offset, limit: 50});
    if (!pane.isConnected) return;
    const filters = node('div', undefined, 'quoth-filters'); filters.setAttribute('role', 'search');
    filters.setAttribute('aria-label', 'Filter memories'); pane.append(filters);
    const refilter = (key, value) => { f[key] = value; memoryState.offset = 0; renderFrame(); };
    select(filters, 'Added', f.added, [['week', 'This week'], ['', 'Any time']], v => refilter('added', v));
    select(filters, 'Your review', f.review, [['', 'Any'], ['unreviewed', 'Not reviewed by you']], v => refilter('review', v));
    select(filters, 'Status', f.status, [['', 'Any status'], ...out.filters.status.map(s => [s, s])], v => refilter('status', v));
    select(filters, 'Kind', f.kind, [['', 'Any kind'], ...out.filters.kind.map(k => [k, k.replace('_', ' ')])], v => refilter('kind', v));
    select(filters, 'From', f.authority, [['', 'Anyone'], ['owner', 'You'], ['assistant', 'Assistant'], ['imported', 'Imported']],
      v => refilter('authority', v));
    const searchLabel = node('label', 'Search text', 'quoth-field quoth-search');
    const search = node('input'); search.type = 'search'; search.maxLength = 200; search.value = f.q;
    search.placeholder = 'Words in the memory';
    search.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); refilter('q', search.value.trim()); } });
    searchLabel.append(search); filters.append(searchLabel);
    const controls = node('div', undefined, 'quoth-controls'); filters.append(controls);
    button('Search', () => refilter('q', search.value.trim()), controls, 'quoth-primary');
    const filtered = Object.values(f).some(Boolean);
    if (filtered) button('Show everything', () => { memoryState.filters = {status: '', kind: '', authority: '', q: '', added: '', review: ''}; memoryState.offset = 0; renderFrame(); }, controls);
    const summary = node('p', undefined, 'quoth-summary'); pane.append(summary);
    summary.append(node('span', out.total ? 'Showing ' + number(out.offset + 1) + '–' + number(out.offset + out.items.length) +
      ' of ' + number(out.total) + (filtered ? ' matching' : '') : 'No matches', 'quoth-count'));
    const totals = node('span', undefined, 'quoth-totals'); summary.append(totals);
    totals.append(node('span', 'In the ledger: ', 'quoth-sr'));
    totals.append(node('span', number(out.counts?.added_week) + ' added this week'), node('span', number(out.counts?.unreviewed) + ' not reviewed by you'));
    for (const [k, v] of Object.entries(out.ledger_totals)) totals.append(node('span', k + ' ' + number(v)));
    if (!out.items.length) {
      empty(pane, f.added === 'week' && !f.status && !f.kind && !f.authority && !f.q && !f.review ? 'Nothing was added this week.' :
        filtered ? 'No memories match these filters.' : 'The ledger holds no memories yet.', filtered ? '“Darkness there, and nothing more.”' : undefined);
      return;
    }
    table(pane, ['#', 'Memory', 'Kind', 'From', 'Added', 'Status'], out.items.map(c => {
      const open = node('span'); memoryLink(c.id, open);
      const text = node('span', c.text, 'quoth-claim-text'); if (nevermore(c)) text.dataset.never = 'true';
      return [open, text, c.kind.replace('_', ' '), who(c), day(c.recorded_at), statusChip(c)];
    }), 'Memories, newest first', 'quoth-catalogue');
    const pager = node('nav', undefined, 'quoth-pager'); pager.setAttribute('aria-label', 'Pages'); pane.append(pager);
    iconButton('back', 'Previous page', () => { memoryState.offset = Math.max(0, out.offset - out.limit); renderFrame(); }, pager).disabled = out.offset === 0;
    pager.append(node('span', 'Page ' + (Math.floor(out.offset / out.limit) + 1) + ' of ' + Math.max(1, Math.ceil(out.total / out.limit)), 'quoth-meta'));
    const next = iconButton('next', 'Next page', () => { memoryState.offset = out.offset + out.limit; renderFrame(); }, pager);
    next.disabled = out.offset + out.items.length >= out.total;
  }
  // Where a memory came from, in the owner's terms.
  function origin(c) {
    const place = c.evidence_locator || '';
    if (place.startsWith('hermes:')) return 'A message in your chat';
    if (c.origin === 'owner_note' || /\.md\b/.test(place)) return 'One of your notes';
    if (c.origin === 'imported') return 'Imported from the assistant\'s built-in memory';
    const job = String(c.proposer ?? '').startsWith('assistant:') ? String(c.proposer).slice(10) : '';
    return 'Found by the assistant' + (job ? ' (' + job + ')' : '');
  }
  // A memory's page: what it says, your words, where it came from, and what to say to change it.
  async function memoryDetail(pane, id) {
    const back = memoryState.back && memoryState.back !== 'Memories' ? memoryState.back : 'Memories';
    iconButton('back', 'Back to ' + back.toLowerCase(), () => { memoryState.detail = null; active = back; memoryState.back = null; renderFrame(true); }, pane, 'quoth-back');
    const out = await api('/memory/claims/' + id);
    if (!pane.isConnected) return;
    const c = out.claim;
    pageHead(pane, 'Memory #' + c.id, undefined, c.kind.replace('_', ' ') + ' · ' + statusLabel(c));
    const says = node('figure', undefined, 'quoth-quotation'); pane.append(says);
    if (nevermore(c)) says.dataset.never = 'true';
    says.append(node('blockquote', c.text));
    const cite = node('figcaption'); says.append(cite);
    cite.append(node('span', c.reviewed_at && c.review_status !== 'rejected' ? 'You reviewed this wording · ' + day(c.reviewed_at)
      : 'The assistant\'s summary, not your words · ' + ({pending: 'waiting for your review', rejected: 'rejected'}[c.review_status] || 'not reviewed by you')));
    if (nevermore(c)) {
      const gone = node('div', undefined, 'quoth-nevermore'); pane.append(gone);
      gone.append(node('p', 'Nevermore.', 'quoth-nevermore-word'));
      const why = c.superseded_by ? 'Replaced by #' + c.superseded_by + '. '
        : c.forget_reason ? 'Forgotten: ' + c.forget_reason + '. '
        : c.review_status === 'rejected' ? 'Rejected' + (c.reviewed_at ? ' on ' + day(c.reviewed_at) : '') + '. '
        : c.review_status === 'expired' || c.valid_to ? 'Ended ' + day(c.valid_to) + '. ' : '';
      gone.append(node('p', why + 'It stays on the record with its history; the assistant does not recall it.'));
      if (c.superseded_by) memoryLink(c.superseded_by, gone, 'Read #' + c.superseded_by + ', which replaced it');
    }
    const words = node('figure', undefined, 'quoth-quotation quoth-quotation-small quoth-words'); pane.append(words);
    if (c.evidence_quote) {
      words.append(node('blockquote', c.evidence_quote));
      const caption = node('figcaption'); words.append(caption);
      caption.append(node('span', (c.origin === 'owner_note' ? ['From your note · checked against it', 'From your note, not checked against it'] : ['You wrote this · checked against your chat', 'Quoted, but not matched to your chat'])[c.quote_verified ? 0 : 1]));
    } else { words.dataset.none = 'true'; words.append(node('p', 'No quote of yours is on record for this memory.', 'quoth-meta')); }
    const columns = node('div', undefined, 'quoth-detail'); pane.append(columns);
    const main = node('div'); columns.append(main);
    const from = section(main, 'Where it came from');
    const dl = node('dl', undefined, 'quoth-fields'); from.append(dl);
    field(dl, 'Source', origin(c));
    if (c.evidence_locator) field(dl, 'Locator', c.evidence_locator);
    field(dl, 'Dated', day(c.since || c.valid_from || c.recorded_at));  // when it became true, else when it was said or noted
    field(dl, 'Recorded', day(c.recorded_at));
    if (out.lookup) field(dl, 'Last looked up', (out.lookup.at ? 'A search by the assistant returned it on ' + day(out.lookup.at)
      : 'No search by the assistant returned it in the last ' + out.lookup.days + ' days') + ' (the core and automatic recall are not counted)');
    const change = section(main, 'To change it, say');
    if (c.review_status === 'accepted' && c.current) {
      const forget = node('p', undefined, 'quoth-tell'); say(forget, 'forget #' + c.id); change.append(forget);
      const edit = node('p', undefined, 'quoth-tell'); say(edit, '#' + c.id + ': new text'); change.append(edit);
      change.append(node('p', 'Say it to the assistant in your chat; replace “new text” with your own wording. Your reply is the approval.', 'quoth-meta'));
    } else if (c.review_status === 'pending') {
      const tell = node('p', 'Decided only in your chat: say ', 'quoth-tell'); say(tell, 'review memory'); change.append(tell);
    } else change.append(node('p', 'Nothing to change: it is not current.', 'quoth-meta'));
    const side = node('div', undefined, 'quoth-detail-side'); columns.append(side);
    const presort = section(side, 'Presort suggestion');
    if (!out.suggestion) presort.append(node('p', c.review_status === 'pending' ? 'None yet.' : 'None (not pending).', 'quoth-meta'));
    else {
      const s = out.suggestion, sdl = node('dl', undefined, 'quoth-fields'); presort.append(sdl);
      field(sdl, 'Suggests', (SUGGEST[s.action]?.tag || s.action) + (s.suggested_kind ? ' as ' + s.suggested_kind : ''));
      if (s.topic) field(sdl, 'Topic', s.topic);
      if (s.rewrite) field(sdl, 'Rewrite', s.rewrite);
      if (s.note) field(sdl, 'Note', s.note);
      if (s.evidence_locator) field(sdl, 'In notes', s.evidence_locator);
      field(sdl, 'By', actor(s.suggested_by) + ' · ' + day(s.suggested_at));
      if (s.duplicate_of) memoryLink(s.duplicate_of, presort, 'Duplicate of #' + s.duplicate_of + ': open it');
    }
    const chain = section(side, 'Earlier and later versions');
    if (!out.chain.length) chain.append(node('p', 'No other version of this memory.', 'quoth-meta'));
    else {
      const list = node('ol', undefined, 'quoth-chain quoth-timeline'); chain.append(list);
      for (const link of out.chain) {
        const li = node('li'); list.append(li);
        if (link.self) { li.dataset.self = 'true'; li.append(node('strong', '#' + link.id + ' (this memory) · ' + link.review_status + ' · ' + link.text)); }
        else memoryLink(link.id, li, '#' + link.id + ' · ' + link.review_status + (link.current ? ' · current' : '') + ' · ' + link.text);
      }
    }
    const history = section(side, 'History');
    const events = node('ol', undefined, 'quoth-timeline'); history.append(events);
    for (const event of out.events) {
      const li = node('li'); events.append(li);
      li.append(node('time', stamp(event.at)), node('span', event.action + ' by ' + actor(event.actor)));
    }
    const record = node('details', undefined, 'quoth-raw'); pane.append(record);
    record.append(node('summary', 'The full record'));
    const rdl = node('dl', undefined, 'quoth-fields quoth-fields-wide'); record.append(rdl);
    field(rdl, 'Status', statusLabel(c) + (c.current ? ' · current' : ''));
    field(rdl, 'Added', unreviewed(c) ? 'by the assistant, without your review' : c.reviewed_at ? 'reviewed by you · ' + stamp(c.reviewed_at) : '—');
    if (c.reason) field(rdl, 'Reason given', c.reason);
    if (c.confidence != null) field(rdl, 'Confidence', c.confidence);
    if (c.subject_key) field(rdl, 'Subject', c.subject_key);
    field(rdl, 'True', 'since ' + day(c.since || c.valid_from) + (c.until ? ' until ' + day(c.until) : ''));
    if (c.review_note) field(rdl, 'Review note', c.review_note);
    if (c.forget_reason) field(rdl, 'Forget reason', c.forget_reason);
  }

  // ------------------------------------------------------------ review queue

  async function reviewQueue(pane) {
    const head = pageHead(pane, 'Review');
    const out = await api('/memory/queue');
    if (!pane.isConnected) return;
    const lede = text => head.append(node('p', text + ' Nothing is decided on this page: every decision is made in your chat with the assistant and carries your own reply.', 'quoth-lede'));
    if (out.unreviewed) unreviewedBox(section(pane, 'Added without your review', 'quoth-card'), out.unreviewed);
    if (!out.pending) {
      lede('Nothing waits for your word.');
      if (!out.unreviewed) empty(pane, 'Nothing waits for your review.', '“Only this and nothing more.”');
      return;
    }
    lede(number(out.pending) + ' ' + (out.pending === 1 ? 'memory waits' : 'memories wait') + ' for your word.');
    const plan = out.plan;
    const layout = node('div', undefined, 'quoth-review'); pane.append(layout);
    const main = node('div', undefined, 'quoth-review-main');
    const rail = node('div', undefined, 'quoth-review-rail');
    layout.append(main, rail);
    howItGoes(rail);
    const facts = node('dl', undefined, 'quoth-plan-strip'); main.append(facts);
    for (const [label, value, note] of [['Waiting', number(out.pending), 'queue ' + out.status + ' · oldest ' + plural(Math.round(out.oldest_pending_age_days ?? 0), 'day')],
      ['Clean-up', number(plan.cleanup), 'one reply per bucket'], ['To read', number(plan.to_read), plan.unsorted ? number(plan.unsorted) + ' not presorted' : 'all presorted'],
      ['Rounds', '≈ ' + number(plan.rounds), (plan.round_size || 10) + ' memories each']]) {
      const item = node('div'); item.append(node('dt', label), node('dd', value, 'quoth-plan-value'), node('dd', note, 'quoth-meta'));
      facts.append(item);
    }
    const modes = node('div', undefined, 'quoth-segmented'); modes.setAttribute('role', 'group'); modes.setAttribute('aria-label', 'Arrange the queue');
    main.append(modes);
    for (const [mode, label] of [['order', 'In review order'], ['suggestion', 'By suggestion']]) {
      const b = button(label, () => { reviewState.mode = mode; renderFrame(); }, modes);
      b.setAttribute('aria-pressed', String(reviewState.mode === mode));
    }
    if (out.truncated) message(main, 'Only the oldest 300 pending memories are listed; the counts and plan cover all ' + number(out.pending) + '.');
    if (reviewState.mode === 'suggestion') bySuggestion(main, out);
    else inReviewOrder(main, out, plan);
  }
  // The flow, told once: it opens wide on a desktop and folds away on narrow screens.
  function howItGoes(parent) {
    const box = node('details', undefined, 'quoth-howto');
    box.open = reviewState.howto ?? !!window.matchMedia?.('(min-width: 1181px)').matches;
    box.addEventListener('toggle', () => { reviewState.howto = box.open; });
    parent.append(box);
    const summary = node('summary'); summary.append(node('h3', 'How a review goes'), icon('down', 'quoth-chevron')); box.append(summary);
    const steps = node('ol', undefined, 'quoth-steps'); box.append(steps);
    const step = (head, build) => { const li = node('li'); li.append(node('strong', head)); const p = node('p'); build(p); li.append(p); steps.append(li); };
    const words = (p, ...parts) => parts.forEach(part => p.append(Array.isArray(part) ? node('q', part[0], 'quoth-word') : part));
    step('Say it to the assistant', p => { p.append('In your chat, say '); say(p, 'review memory'); });
    step('Clear the clean-up', p => words(p, 'It offers each bucket with a few examples. Answer ', ['ok'], ' to clear it or ', ['skip'], ' to leave it.'));
    step('Read in rounds of ten', p => words(p, 'Topic by topic, numbered. Answer ', ['ok'], ', ', ['ok, drop 3 5'], ', ', ['3: new text'], ', ',
      ['skip'], ' or ', ['stop'], '. ', ['undo'], ' takes back your last answer.'));
    box.append(node('p', 'Your reply is the approval: the assistant records your exact words with each decision. This page explains and drafts; it never decides.', 'quoth-meta'));
  }
  function inReviewOrder(pane, out, plan) {
    const items = Object.values(out.groups).flat();
    const cleanup = section(pane, 'First, the clean-up', 'quoth-phase');
    cleanup.append(node('p', number(plan.cleanup) + ' memories the assistant suggests clearing, one bucket per message. Each answer clears exactly the bucket you saw.', 'quoth-lede'));
    let anyCleanup = false;
    for (const group of CLEANUP) {
      const list = out.groups[group] || [];
      const total = out.counts[group] || 0;
      if (!total) continue;
      anyCleanup = true;
      bucket(cleanup, group, list, total, out.buckets?.[group]);
    }
    if (!anyCleanup) cleanup.append(node('p', 'Nothing to clear.', 'quoth-meta'));
    const rounds = section(pane, 'Then, topic by topic', 'quoth-phase');
    rounds.append(node('p', 'Rounds of ' + (plan.round_size || 10) + ', in the order the assistant reads them. The first round of each topic is numbered as it will number it; mark what you would drop to draft your answer.', 'quoth-lede'));
    const next = nextRound(out);
    for (const t of out.topics) {
      if (!t.to_read) continue;
      topic(rounds, t, items.filter(c => topicOf(c) === t.topic && TO_READ.includes(c.suggestion?.action || 'none')),
        plan.round_size || 10, next?.topic === t.topic ? next : null, next?.topic);
    }
    if (!out.topics.some(t => t.to_read)) rounds.append(node('p', 'Nothing left to read once the clean-up is done.', 'quoth-meta'));
  }
  function topicOf(c) { return c.suggestion?.topic || 'Other'; }
  // The round the assistant shows next: `digest`'s default group (the first topic with something to read),
  // numbered 1..n. `complete` is false when part of it is missing from the listed 300.
  function nextRound(out) {
    const size = out.plan?.round_size || 10;
    const items = Object.values(out.groups).flat();
    const t = out.topics.find(x => x.to_read);
    if (!t) return null;
    const want = Math.min(size, t.to_read);
    const round = items.filter(c => topicOf(c) === t.topic && TO_READ.includes(c.suggestion?.action || 'none') &&
      c.position != null && c.position <= want).sort((a, b) => a.position - b.position);
    const complete = round.length === want && round.every((c, i) => c.position === i + 1);
    return {topic: t.topic, round, complete, key: t.topic + '|' + round.map(c => c.position + ':' + c.id).join(',')};
  }
  function bucket(parent, group, list, total, bucketCount) {
    const details = node('details', undefined, 'quoth-bucket'); details.dataset.group = group; parent.append(details);
    details.append(bucketSummary(group, total));
    if (total > 200) details.append(node('p', 'Over 200: the assistant clears it a page per reply.', 'quoth-meta'));
    if ((bucketCount ?? total) !== list.length) details.append(node('p', 'Showing the ' + number(list.length) + ' listed of ' + number(total) + '.', 'quoth-meta'));
    slips(details, list, {limit: 12});
  }
  function bucketSummary(group, total) {
    const summary = node('summary'); const words = node('span', undefined, 'quoth-bucket-words');
    words.append(node('span', SUGGEST[group].title, 'quoth-bucket-title'), node('span', SUGGEST[group].blurb, 'quoth-bucket-blurb'));
    summary.append(chip(SUGGEST[group].tag, group), words, node('span', number(total), 'quoth-bucket-count'), icon('down', 'quoth-chevron'));
    return summary;
  }
  // A topic's items. Only the round the assistant shows next is numbered and may be drafted; a later topic is
  // renumbered when the assistant reaches it, so drafting numbers for it could map to the wrong memories.
  function topic(parent, t, items, roundSize, next, nextTopic) {
    const article = node('article', undefined, 'quoth-topic'); parent.append(article);
    if (next) article.dataset.next = 'true';
    const head = node('header'); article.append(head);
    head.append(node('h4', t.topic));
    const rounds = Math.ceil(t.to_read / roundSize);
    head.append(node('p', number(t.to_read) + ' to read · ' + plural(rounds, 'round') +
      (t.total > t.to_read ? ' · ' + number(t.total - t.to_read) + ' in the clean-up' : ''), 'quoth-meta'));
    const ordered = [...items].sort((a, b) => (a.position ?? Infinity) - (b.position ?? Infinity));
    const first = next?.complete ? next.round : [];
    const later = ordered.filter(c => !first.includes(c));
    if (first.length) {
      head.append(node('p', 'The assistant shows this round next when you say “review memory”, numbered as it will number it. ' +
        'Copy checks the queue again first and refuses if its round has changed. If you skipped “' + t.topic +
        '” in chat, this draft does not apply.', 'quoth-meta quoth-topic-note'));
      const marks = () => first.filter(c => reviewState.drops.has(c.id)).map(c => c.position);
      const draft = () => { const drop = marks(); return drop.length ? 'ok, drop ' + drop.join(' ') : 'ok'; };
      const list = slips(article, first, {numbered: true, onDrop: () => { bar.phrase.text.textContent = draft(); bar.phrase.copy.setAttribute('aria-label', 'Copy “' + draft() + '”'); }});
      list.setAttribute('aria-label', t.topic + ', round 1');
      const bar = draftBar(article, draft, next.key);
    } else if (next) {
      head.append(node('p', 'Part of this round is beyond the 300 memories listed here, so no answer is drafted. Say “review memory” and answer what the assistant shows.', 'quoth-meta quoth-topic-note'));
    } else if (nextTopic) {
      head.append(node('p', 'The assistant reaches this topic after “' + nextTopic + '” and numbers it then; nothing is drafted for it yet.', 'quoth-meta quoth-topic-note'));
    }
    if (!next && later.length) slips(article, later.splice(0, roundSize), {});
    if (later.length) {
      const more = node('details', undefined, 'quoth-later'); article.append(more);
      more.append(node('summary', 'Later rounds · ' + number(later.length) + ' more (the assistant numbers each round afresh)'));
      slips(more, later, {limit: 30});
    }
  }
  // The drafted reply, held at the bottom of the round. Copy re-reads the queue and copies only
  // if the assistant's next round is still exactly the one numbered on this page.
  function draftBar(article, draft, key) {
    const bar = node('div', undefined, 'quoth-reply'); article.append(bar);
    bar.append(node('span', 'Your answer to round 1', 'quoth-reply-label'));
    const phrase = say(bar, draft(), 'quoth-say-large', async () => {
      phrase.copy.disabled = true; status.replaceChildren();
      try {
        const now = nextRound(await api('/memory/queue'));
        if (!bar.isConnected) return;
        if (now?.complete && now.key === key) { await copyText(draft(), phrase.copy); return; }
        bar.dataset.stale = 'true';
        status.append(node('span', !now ? 'Nothing is left to read: nothing copied.'
          : now.topic !== key.split('|')[0] ? 'The assistant has moved on to “' + now.topic + '”: this draft no longer applies. Nothing copied.'
          : 'This round changed since the page loaded, so these numbers could point at other memories. Nothing copied.'));
        button('Refresh the queue', () => renderFrame(), status, 'quoth-quiet');
        announce(status.textContent);
      } catch (error) {
        if (bar.isConnected) status.append(node('span', 'Could not re-check the queue, so nothing was copied.'));
      } finally { phrase.copy.disabled = false; }
    });
    bar.append(node('span', 'as of ' + new Date().toTimeString().slice(0, 5), 'quoth-reply-stamp'));
    const status = node('p', undefined, 'quoth-reply-status'); bar.append(status);
    return {phrase};
  }
  function bySuggestion(pane, out) {
    for (const group of [...TO_READ, ...CLEANUP]) {
      const items = out.groups[group] || [];
      if (!items.length) continue;
      const details = node('details', undefined, 'quoth-bucket'); details.open = true; details.dataset.group = group; pane.append(details);
      details.append(bucketSummary(group, out.counts[group]));
      slips(details, items, {limit: 40, showTopic: true});
    }
  }
  // Index-card list of pending memories with their provenance. `limit` folds the rest behind a button.
  function slips(parent, items, {numbered = false, onDrop, limit, showTopic} = {}) {
    const list = node(numbered ? 'ol' : 'ul', undefined, 'quoth-slips'); parent.append(list);
    const draw = upto => {
      list.replaceChildren();
      for (const c of items.slice(0, upto)) list.append(slip(c, {numbered, onDrop, showTopic}));
      if (upto < items.length) {
        const li = node('li', undefined, 'quoth-more');
        button('Show all ' + number(items.length), () => draw(items.length), li);
        list.append(li);
      }
    };
    draw(limit || items.length);
    return list;
  }
  function slip(c, {numbered, onDrop, showTopic}) {
    const s = c.suggestion || {};
    const li = node('li', undefined, 'quoth-slip' + (numbered ? ' quoth-slip-numbered' : '')); li.dataset.group = s.action || 'none';
    if (numbered) li.append(node('span', String(c.position), 'quoth-num'));
    const body = node('div', undefined, 'quoth-slip-body'); li.append(body);
    body.append(node('p', s.rewrite || c.text, 'quoth-claim-text'));
    if (s.rewrite && s.rewrite.trim() !== c.text.trim()) body.append(node('p', 'Originally: ' + c.text, 'quoth-original'));
    const prov = node('div', undefined, 'quoth-prov');
    if (s.action === 'covered' && s.evidence_locator) {
      const line = node('p'); line.append(node('span', 'In your notes ', 'quoth-prov-label'), node('cite', s.evidence_locator, 'quoth-locator'));
      prov.append(line);
    }
    if (s.action === 'duplicate' && s.duplicate_of) {
      const target = c.duplicate_target;
      const line = node('p'); line.append(node('span', 'Same as ', 'quoth-prov-label'));
      memoryLink(s.duplicate_of, line);
      if (target?.text) line.append(node('q', target.text, 'quoth-target'));
      if (target) line.append(chip(target.kept ? 'stays' : 'not kept: will not apply', target.kept ? 'ok' : 'never'));
      prov.append(line);
    }
    if (s.note) { const note = node('p', undefined, 'quoth-note'); note.append(node('span', 'Assistant\'s note ', 'quoth-prov-label'), node('span', s.note)); prov.append(note); }
    if (prov.children.length) body.append(prov);
    const meta = node('p', undefined, 'quoth-meta quoth-slip-meta'); body.append(meta);
    chip(SUGGEST[s.action || 'none'].tag, s.action || 'none', meta);
    if (showTopic && s.topic) meta.append(node('span', s.topic));
    meta.append(node('span', (s.suggested_kind || c.kind).replace('_', ' '), 'quoth-kind'), node('span', 'from ' + who(c)),
      node('span', day(c.recorded_at), 'quoth-date'));
    memoryLink(c.id, meta);
    if (numbered && onDrop) {
      const label = node('label', undefined, 'quoth-drop');
      const box = node('input'); box.type = 'checkbox'; box.checked = reviewState.drops.has(c.id);
      box.setAttribute('aria-label', 'Drop ' + c.position + ' in your drafted answer');
      box.addEventListener('change', () => { if (box.checked) reviewState.drops.add(c.id); else reviewState.drops.delete(c.id); li.dataset.drop = String(box.checked); onDrop(); });
      li.dataset.drop = String(box.checked);
      label.append(box, node('span', 'drop'));
      li.append(label);
    }
    return li;
  }

  // ------------------------------------------------------------ core

  async function coreView(pane) {
    pageHead(pane, 'Core', 'The short block the assistant loads at the start of every session: the memories it keeps closest. ' +
      'It is the assistant\'s own summary of them, not your words; tap a number to read your quote.');
    const out = await api('/memory/core');
    if (!pane.isConnected) return;
    const facts = node('dl', undefined, 'quoth-plan-strip'); pane.append(facts);
    const fact = (label, value, note) => { const d = node('div'); d.append(node('dt', label), node('dd', value, 'quoth-plan-value')); if (note) d.append(node('dd', note, 'quoth-meta')); facts.append(d); return d; };
    fact('Shown', out.source === 'published' ? 'Published' : 'Live compile', out.source === 'published' ? out.file + ' (what the assistant loads)' : 'nothing published yet');
    const figures = coreFigures(out);
    if (figures) {
      fact('Memories', number(figures.claims), figures.dropped ? figures.dropped + ' dropped for budget' : undefined);
      const size = fact('Size', number(figures.chars), figures.limit ? 'of ' + number(figures.limit) + ' characters' : undefined);
      if (figures.limit) meter(size, figures.chars, figures.limit, figures.chars + ' of ' + figures.limit + ' characters');
    }
    coreBanner(pane, out);
    manuscript(pane, out.text, out.claim_ids);
    const raw = node('details', undefined, 'quoth-raw'); pane.append(raw);
    raw.append(node('summary', 'Exact text, as the assistant receives it'), node('pre', out.text, 'quoth-pre'));
    const versions = section(pane, 'Published versions');
    if (!out.versions.length) { versions.append(node('p', 'No published versions recorded.', 'quoth-meta')); return; }
    const list = node('ol', undefined, 'quoth-versions'); versions.append(list);
    for (const v of out.versions) {
      const li = node('li'); list.append(li);
      const line = node('p');
      line.append(node('strong', '#' + v.id), node('time', stamp(v.compiled_at)),
        node('span', number(v.chars) + ' chars · ' + (v.claims ?? '?') + ' memories'), node('code', String(v.sha256).slice(0, 12)));
      li.append(line);
      const slot = node('div', undefined, 'quoth-version-text');
      button('Show version #' + v.id, async () => {
        slot.replaceChildren();
        try { const full = await api('/memory/core/versions/' + v.id); if (slot.isConnected) slot.append(node('pre', full.text, 'quoth-pre')); }
        catch (error) { failure(slot, error, 'Version unavailable.'); }
      }, li, 'quoth-quiet');
      li.append(slot);
    }
  }
  // The core as a page: '#' lines become headings, '-' lines list items, everything as plain text.
  // `ids` are the memories behind the list items, in order: each item gets a link to its memory.
  function manuscript(parent, text, ids) {
    const page = node('article', undefined, 'quoth-manuscript'); page.setAttribute('aria-label', 'Core block');
    const linked = ids && String(text || '').split('\n').filter(l => /^\s*[-*]\s+/.test(l)).length === ids.length;
    let list = null, n = 0;
    for (const raw of String(text || '').split('\n')) {
      const line = raw.trimEnd();
      if (!line.trim()) { list = null; continue; }
      const head = /^(#{1,3})\s+(.*)$/.exec(line);
      const item = /^\s*[-*]\s+(.*)$/.exec(line);
      if (head) { list = null; page.append(node(head[1].length === 1 ? 'h3' : 'h4', head[2])); }
      else if (item) {
        if (!list) { list = node('ul'); page.append(list); }
        const li = node('li', item[1]); list.append(li);
        if (linked) memoryLink(ids[n], li);
        n += 1;
      }
      else { list = null; page.append(node('p', line)); }
    }
    if (!page.children.length) page.append(node('p', '(empty)', 'quoth-meta'));
    parent.append(page);
  }

  // ------------------------------------------------------------ ask

  async function ask(pane) {
    pageHead(pane, 'Ask', 'Type a question as you might put it to the assistant: see what it gets for it, and what it said before. ' +
      'A dry run on the Quoth sidecar: nothing is marked used, and it is not logged as the assistant\'s own search.');
    const form = node('div', undefined, 'quoth-ask'); pane.append(form);
    const label = node('label', 'Your question', 'quoth-field');
    label.append(node('span', 'Stays in page memory; cleared when you leave this view.', 'quoth-hint'));
    const text = node('textarea'); text.rows = 3; text.maxLength = 2048; text.dataset.private = 'true';
    text.placeholder = 'Where did I leave the kayak paddles?';
    label.append(text); form.append(label);
    const controls = node('div', undefined, 'quoth-controls'); form.append(controls);
    const output = node('div', undefined, 'quoth-results'); output.setAttribute('aria-live', 'polite'); pane.append(output);
    let latest = 0;  // each Run or Clear takes a new id
    const run = async () => {
      const id = ++latest;
      output.replaceChildren();
      if (!text.value.trim()) { message(output, 'Enter a question first.'); return; }
      const requestGeneration = generation, question = text.value;
      const current = () => output.isConnected && requestGeneration === generation && id === latest;
      output.append(skeleton());
      let out;
      try { out = await api('/memory/ask', 'POST', {text: question}); }
      catch (error) { if (current()) { output.replaceChildren(); failure(output, error, 'Ask unavailable; nothing inferred.'); } return; }
      if (!current()) return;
      output.replaceChildren();
      const grid = node('div', undefined, 'quoth-recall'); output.append(grid);
      const memories = section(grid, 'Memories · ' + out.memories.length, 'quoth-card');
      if (!out.memories.length) memories.append(node('p', 'No accepted memory matches this question.', 'quoth-meta'));
      const list = node('ol', undefined, 'quoth-slips'); memories.append(list);
      for (const c of out.memories) {
        const li = node('li', undefined, 'quoth-slip'); list.append(li);
        const body = node('div', undefined, 'quoth-slip-body'); li.append(body);
        body.append(node('p', c.label ? c.text + ' (' + c.label + ')' : c.text, 'quoth-claim-text'));
        const meta = node('p', undefined, 'quoth-meta quoth-slip-meta'); body.append(meta);
        chip(c.reviewed === false ? 'not reviewed by you' : 'reviewed', c.reviewed === false ? 'wait' : 'ok', meta);
        meta.append(node('span', c.kind.replace('_', ' ')), node('span', 'from ' + who(c)));
        if (c.since) meta.append(node('span', 'since ' + c.since));
        memoryLink(c.id, meta);
      }
      const notes = section(grid, 'Notes from your vault · ' + out.notes.length, 'quoth-card');
      if (out.notes_error) failure(notes, {code: out.notes_error}, 'The vault search is unavailable (' + out.notes_error + ').');
      const found = node('ol', undefined, 'quoth-plainlist'); notes.append(found);
      for (const n of out.notes) found.append(node('li', n.locator + (n.note_date ? ' · written ' + n.note_date : '') + (n.text ? ': ' + n.text : '')));
      const core = section(grid, 'The core, always', 'quoth-card');
      core.append(node('p', 'On top of this, every session starts with the core: the assistant\'s summary of the memories it keeps closest.', 'quoth-meta'));
      iconButton('next', 'Read the core', () => go('Core'), core, 'quoth-quiet');
      // What the assistant said earlier about it: one call at a time, the sidecar has one evidence worker.
      const said = section(output, 'What the assistant said · earlier replies', 'quoth-card');
      let past;
      try { past = await api('/memory/episodes', 'POST', {query: question, k: 5}); }
      catch (error) { if (current()) failure(said, error, 'Earlier replies unavailable; nothing inferred.'); return; }
      if (!current()) return;
      if (!past.hits.length) said.append(node('p', 'Nothing found.', 'quoth-meta'));
      const replies = node('ol', undefined, 'quoth-said'); said.append(replies);
      for (const hit of past.hits) {
        const li = node('li'); replies.append(li);
        const fig = node('figure', undefined, 'quoth-quotation quoth-quotation-small'); li.append(fig);
        fig.append(node('blockquote', hit.text));
        const cap = node('figcaption');
        cap.append(node('span', 'Assistant · ' + stamp(hit.timestamp)), node('cite', hit.locator, 'quoth-locator'));
        fig.append(cap);
      }
    };
    text.addEventListener('keydown', event => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); run(); } });
    button('Show what the assistant gets', run, controls, 'quoth-primary');
    button('Clear', () => { latest += 1; text.value = ''; output.replaceChildren(); }, controls);
    controls.append(node('span', '⌘/Ctrl + Enter runs it', 'quoth-hint'));
  }

  // ------------------------------------------------------------ frame

  function navigation(parent) {
    const nav = node('nav', undefined, 'quoth-nav'); nav.setAttribute('aria-label', 'Memory views');
    const list = node('ul'); nav.append(list);
    for (const [view, glyph] of NAV) {
      const li = node('li'); list.append(li);
      iconButton(glyph, view, () => go(view), li).dataset.view = view;
    }
    parent.append(nav);
  }
  // Arrow keys move between views in the sidebar; Enter or Space opens one.
  function navKeys(event) {
    const items = [...page.querySelectorAll('.quoth-nav button')];
    const index = items.indexOf(document.activeElement);
    if (index < 0) return;
    const next = {ArrowDown: index + 1, ArrowRight: index + 1, ArrowUp: index - 1, ArrowLeft: index - 1, Home: 0, End: items.length - 1}[event.key];
    if (next === undefined) return;
    event.preventDefault();
    items[(next + items.length) % items.length].focus();
  }
  function mount() {
    page = node('div', undefined, 'quoth-page');
    const panel = node('div', undefined, 'quoth-panel'); page.append(panel);
    const side = node('div', undefined, 'quoth-side'); panel.append(side);
    const top = node('div', undefined, 'quoth-brand'); side.append(top);
    const title = node('h1', undefined);
    title.append(raven(), node('span', 'Quoth', 'quoth-wordmark'), node('span', ' · memory', 'quoth-sr'));
    top.append(title, node('p', 'Memory, quoted with its source.', 'quoth-tagline'));
    const rail = node('div', undefined, 'quoth-rail'); side.append(rail);
    rail.addEventListener('scroll', railEdges, {passive: true});
    navigation(rail);
    side.append(node('p', 'Read-only. Decisions are made in your chat with the assistant, in your own words.', 'quoth-colophon'));
    const body = node('main', undefined, 'quoth-content'); body.tabIndex = -1; panel.append(body);
    const live = node('p', undefined, 'quoth-live quoth-sr'); live.setAttribute('aria-live', 'polite'); panel.append(live);
    page.addEventListener('keydown', navKeys);
    document.body.append(page); renderFrame(); railEdges();
    window.addEventListener('resize', railEdges);
    setInterval(() => { if (!document.hidden && autoRefresh.has(active) && !memoryState.detail) renderFrame(); }, 60000);
  }
  mount();
})();
