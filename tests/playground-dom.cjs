/* Minimal synthetic DOM harness. No browser, network or storage. Run: node tests/playground-dom.cjs */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
// textContent aggregates descendants like the DOM; strings appended become text nodes.
class Element {
  constructor(tag, text = '') {
    this.tag = tag; this.children = []; this.listeners = {}; this._text = String(text);
    this.dataset = {}; this.attrs = {}; this.style = {}; this.value = ''; this.disabled = false; this.isConnected = true; this.className = '';
  }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this._text = String(value); this.children = []; }
  append(...children) {
    for (let child of children) {
      if (typeof child === 'string') child = new Element('#text', child);
      this.children.push(child); child.parent = this;
    }
  }
  replaceChildren(...children) { this.children = []; this._text = ''; this.append(...children); }
  setAttribute(key, value) { this.attrs[key] = value; if (key === 'class') this.className = value; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(key, fn) { (this.listeners[key] ||= []).push(fn); }
  click() { if (!this.disabled) for (const fn of this.listeners.click || []) fn(); }
  change(value = this.value) { this.value = value; for (const fn of this.listeners.change || []) fn(); }
  key(key) { for (const fn of this.listeners.keydown || []) fn({key, preventDefault() {}}); }
  focus() { this.focused = true; }
  scrollIntoView() {}
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(x => x !== this); }
  getClientRects() { return [1]; }
  matches(simple) {
    const m = /^([a-z0-9#]*)((?:\.[\w-]+)*)((?:\[[\w-]+\])*)(:not\(:disabled\))?$/.exec(simple);
    if (!m) throw Error('harness selector unsupported: ' + simple);
    const classes = this.className.split(' ');
    return (!m[1] || this.tag === m[1]) && m[2].split('.').filter(Boolean).every(c => classes.includes(c)) &&
      (m[3].match(/[\w-]+/g) || []).every(a => a.startsWith('data-') ? this.dataset[a.slice(5)] !== undefined : this.attrs[a] !== undefined) &&
      (!m[4] || !this.disabled);
  }
  querySelectorAll(selector) {
    const descendants = this.children.flatMap(child => [child, ...child.querySelectorAll('*')]);
    if (selector === '*') return descendants;
    const parts = selector.trim().split(/\s+/);
    return descendants.filter(x => {
      if (!x.matches(parts.at(-1))) return false;
      let up = x.parent;
      for (const part of parts.slice(0, -1).reverse()) {
        while (up && up !== this && !up.matches(part)) up = up.parent;
        if (!up || up === this) return false;
        up = up.parent;
      }
      return true;
    });
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}
const body = new Element('body');
const document = {body, hidden: false, createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag), activeElement: null};
const calls = [];
// Synthetic memory fixtures: invented text only.
const claim = (id, extra = {}) => ({id, text: 'Synthetic memory ' + id + ' about the blue shed', kind: 'environment',
  origin: 'assistant_proposal', authority: 'assistant', review_status: 'accepted', current: true, recorded_at: '2026-10-01T10:00:00.000Z',
  quote_verified: 0, supersedes: null, superseded_by: null, valid_to: null, auto_accepted: 0, suggestion: null, unreviewed: false, ...extra});
const memory = {
  claims: {total: 3, offset: 0, limit: 50, ledger_totals: {accepted: 2, pending: 1}, counts: {unreviewed: 2, added_week: 3},
    filters: {status: ['pending', 'accepted', 'rejected', 'expired', 'current'], kind: ['environment', 'preference'], authority: ['owner', 'assistant', 'imported']},
    items: [claim(3, {review_status: 'pending', current: true, suggestion: 'accept', kind: 'preference', authority: 'imported'}),
            claim(2, {supersedes: 1, auto_accepted: 1, unreviewed: true}), claim(1, {superseded_by: 2, current: false, valid_to: '2026-10-02T00:00:00.000Z'})]},
  detail: id => ({...(id === 2 ? {lookup: {at: '2026-10-20T09:00:00.000+00:00', days: 30}} : {}),
    ...(id === 1 ? {lookup: {at: null, days: 30}} : {}),
    claim: {...claim(id), proposer: 'assistant:cron', evidence_locator: 'hermes:tg1:1', evidence_quote: id === 2 ? 'I keep the kayak in the green shed.' : null,
      reason: 'synthetic', valid_from: '2026-10-01T10:00:00.000Z', since: '2026-10-01T10:00:00.000Z', until: null,
      reviewed_at: id === 2 ? null : '2026-10-01T11:00:00.000Z', review_note: 'approved via hermes:tg1:9',
      ...(id === 2 ? {auto_accepted: 1, quote_verified: 1, origin: 'owner_statement', authority: 'owner', since: '2019-03-01T00:00:00.000Z'} : {}),
      ...(id === 7 ? {quote_verified: 1, origin: 'owner_note', authority: 'owner', evidence_locator: 'HOME/shed.md:1-3', evidence_quote: 'Kayak: green shed.'} : {}),
      ...(id === 1 ? {superseded_by: 2, current: false} : {}), ...(id === 3 ? {review_status: 'pending', reviewed_at: null} : {}),
      ...(id === 6 ? {review_status: 'rejected', current: false} : {})},
    suggestion: id === 3 ? {action: 'duplicate', duplicate_of: 2, suggested_kind: null, rewrite: null, note: 'same shed', suggested_by: 'assistant', suggested_at: '2026-10-03'} : null,
    events: [{at: '2026-10-01T10:00:00.000Z', action: 'proposed', actor: 'assistant', detail: {kind: 'environment'}}],
    chain: id === 3 ? [] : [{id: 1, text: 'Synthetic memory 1', review_status: 'accepted', current: false, ...(id === 1 ? {self: true} : {})},
                            {id: 2, text: 'Synthetic memory 2', review_status: 'accepted', current: true, ...(id === 2 ? {self: true} : {})}]}),
  queue: {pending: 3, unreviewed: 2, oldest_pending_age_days: 2.5, status: 'green', reasons: [], truncated: false,
    counts: {accept: 2, duplicate: 1, covered: 0, reject: 0, stale: 0, keep: 0, none: 0},
    plan: {cleanup: 1, to_read: 2, unsorted: 0, round_size: 10, rounds: 1},
    topics: [{topic: 'Home', total: 2, to_read: 1}, {topic: 'Work', total: 1, to_read: 1}],
    buckets: {duplicate: 1, covered: 0, stale: 0, reject: 0},
    groups: {accept: [claim(4, {review_status: 'pending', position: 1, suggestion: {action: 'accept', topic: 'Home', rewrite: 'Synthetic rewrite 4'}}),
                      claim(5, {review_status: 'pending', position: 1, suggestion: {action: 'accept', topic: 'Work', rewrite: 'Synthetic memory 5 about the blue shed'}})],
      duplicate: [claim(3, {review_status: 'pending', position: 2, suggestion: {action: 'duplicate', duplicate_of: 2, note: 'same shed', topic: 'Home'},
        duplicate_target: {id: 2, text: 'Synthetic memory 2', review_status: 'accepted', kept: true, kept_id: 2}})],
      covered: [], reject: [], stale: [], keep: [], none: []}},
  // The sidecar's status is red because of the queue alone; the card says so, with the reason.
  sidecar: {version: '0.20.5', page_version: '0.20.5', status: 'red', quote_verification: true,
    core_picks: {status: 'green', picked_at: '2026-10-27T04:10:00Z', age_days: 0.5, behind_days: 0, picked: 28, refused: 3},
    ledger: {status: 'red', reasons: ['pending_queue_large'], pending: 2, accepted_current: 2},
    evidence: {status: 'disabled'}, episodes: {status: 'green', reasons: [], messages: 3, pending: 0, last_tick_at: '2026-10-01T10:00:00+00:00'},
    owner_episodes: {status: 'disabled'}},
  core: {source: 'published', file: 'core-abc.md', text: 'Core memory\n## Environment\n- Synthetic memory 2', claim_ids: [2], live_differs: true,
    live: {claim_ids: [2, 6], dropped_ids: [], chars: 60, limit: 3200, budget: 4000},
    versions: [{id: 1, sha256: 'a'.repeat(64), chars: 40, claims: 1, budget: 4000, compiled_at: '2026-10-01T12:00:00.000Z'}]},
  ask: {notes_error: null, memories: [{id: 2, kind: 'environment', authority: 'assistant', text: 'Synthetic memory 2', since: '2026-10-01', reviewed: false, label: null},
      {id: 1, kind: 'environment', authority: 'owner', text: 'Synthetic memory 1', since: '2026-09-01', reviewed: true, label: null}],
    notes: [{locator: 'PROJECTS/Garden.md:1-3', note_date: '2026-01-02', text: 'Synthetic note text'}]},
  episodes: {answer_use: 'assistant-origin', hits: [{locator: 'hermes:tg1:2', timestamp: '2026-10-01T10:00:00+00:00', score: 0.66, text: 'Synthetic reply about paddles'}]},
  refresh: {receipts_state: 'ok', heartbeat: {state: 'ok', status: 'red', reasons: ['last_run_hold'], checked_at: '2026-10-27T02:06:00Z',
      fresh_as_of: '2026-10-26T02:05:00Z', fresh_age_hours: 24, max_fresh_age_hours: 36, max_run_age_hours: 26,
      serving: {frozen_at: '2026-10-26T02:00:00Z', age_hours: 24.1}, last_run: {outcome: 'HOLD', reasons: ['x'], recorded_at: '2026-10-27T02:05:00Z'}},
    receipts: [{receipt_id: 'r2', recorded_at: '2026-10-27T02:05:00Z', outcome: 'HOLD', gate_mode: 'code', seconds: {build: 10}, total_seconds: 10,
                reasons: ['private_hit@10_regressed'], gold_drift: {renamed: 2, stale: 1}, rollback: null}]},
};
let askFails = true;
const held = [];  // when set, the next ask waits here until the test releases it
let holdAsk = false;
const window = {addEventListener() {}};
const context = {window, document, structuredClone, console, setInterval: () => 1, clearInterval() {},
  fetch: async (url, args) => {
    assert(url.startsWith('/api/memory/v1/'), 'not the same-origin API: ' + url);
    const path = url.slice('/api/memory/v1'.length);
    calls.push([path,args]);
    let result;
    if (path === '/memory/claims') result = memory.claims;
    else if (/^\/memory\/claims\/\d+$/.test(path)) result = memory.detail(Number(path.split('/').at(-1)));
    else if (path === '/memory/queue') result = memory.queue;
    else if (path === '/memory/core') result = memory.core;
    else if (path === '/memory/core/versions/1') result = {id: 1, text: 'Synthetic old core version'};
    else if (path === '/memory/ask') {
      if (askFails) { askFails = false; return {ok: false, status: 503, json: async () => ({error: {code: 'sidecar_unconfigured', retryable: true}})}; }
      result = memory.ask;
      if (holdAsk) { holdAsk = false; await new Promise(release => held.push(release)); result = {...memory.ask, memories: [{...memory.ask.memories[0], text: 'Answer to the first question'}]}; }
    }
    else if (path === '/memory/episodes') result = memory.episodes;
    else if (path === '/memory/refresh') result = memory.refresh;
    else if (path === '/memory/sidecar') result = memory.sidecar;
    else throw Error('unexpected API '+path);
    return {ok:true,status:200,json:async()=>result};
  }};

vm.runInNewContext(fs.readFileSync('web/memory-page/boot.js','utf8'),context);
const find = (part, tag = 'button') => body.querySelectorAll('*').find(x => x.tag === tag && x.textContent.includes(part));
const flush = async () => { for (let i=0;i<8;i++) await new Promise(resolve => setImmediate(resolve)); };
const text = () => body.querySelectorAll('*').map(x => x._text).filter(Boolean).join(' | ');
const lastClaimsBody = () => JSON.parse(calls.filter(([p]) => p === '/memory/claims').at(-1)[1].body);
(async () => {
  await flush();
  // The page mounts itself on load: one page, one labelled nav of five views, one main, one title; no dialog, launcher or lab.
  const page = body.querySelector('.quoth-page');
  assert.equal(body.children.length, 1); assert.equal(page.attrs.role, undefined);
  assert.deepEqual(body.querySelectorAll('nav').map(x => x.attrs['aria-label']), ['Memory views']);
  assert.deepEqual(body.querySelectorAll('.quoth-nav button').map(x => x.dataset.view), ['Overview', 'Review', 'Memories', 'Core', 'Ask']);
  assert.equal(body.querySelectorAll('main').length, 1);
  assert(find('Quoth', 'h1'), 'no page title');
  // The overview leads: what needs you, what the assistant knows, health with the jobs; never a decision button.
  assert(find('Overview', 'h2'), 'overview did not render: ' + text());
  assert(find('Needs you', 'h3') && find('What the assistant knows', 'h3') && find('Health', 'h3') && find('Jobs', 'h4'));
  assert(find('memories wait for your word', 'p') && find('review memory', 'q'), 'no plain call to action: ' + text());
  assert(find('2 memories added from your chats without your review', 'p') && find('/quoth review', 'q'), 'no unreviewed line: ' + text());
  assert(find('Not reviewed by you', 'dt'), 'no unreviewed figure');
  // The sidecar row reads the sidecar's own status, with the reason in plain words and its version.
  const row = label => body.querySelectorAll('.quoth-checks li').find(li => li.textContent.startsWith(label));
  assert.equal(row('Sidecar').dataset.status, 'red'); assert(row('Sidecar').textContent.includes('more than 40 waiting · v0.20.5'));
  assert.equal(row('This page').dataset.status, 'green'); assert(row('This page').textContent.includes('v0.20.5'));
  assert.equal(row('Nightly pick').dataset.status, 'green'); assert(row('Nightly pick').textContent.includes('28 memories picked · 3 refused'));
  assert(row('Vault refresh').textContent.includes('HOLD'));
  assert(find('Recent vault refreshes', 'summary') && body.querySelectorAll('*').some(x => x.tag === 'td' && x.textContent === 'HOLD'));
  // An opened fold stays open when Overview redraws.
  const refreshes = () => find('Recent vault refreshes', 'summary').parent;
  assert.equal(refreshes().open, false);
  refreshes().open = true; for (const fn of refreshes().listeners.toggle) fn();
  find('Overview').click(); await flush(); assert.equal(refreshes().open, true, 'the redraw closed the open fold');
  assert(body.querySelectorAll('*').some(x => x.attrs['aria-label'] === 'Last 1 runs: 1 HOLD'), 'night strip has no text summary');
  assert(find('A newer core is ready', 'span'), 'the core banner is missing');
  assert.equal(body.querySelector('.quoth-nav button').attrs['aria-current'], 'page');
  const noDecisions = () => assert(!body.querySelectorAll('button').some(x => /^(accept|reject|approve|apply|forget|delete|edit|undo)\b/i.test(x.textContent.trim())),
    'a decision button appeared: ' + text());
  noDecisions();
  // A page older or newer than its sidecar says so.
  const sidecar = memory.sidecar;
  memory.sidecar = {...sidecar, version: '0.20.4'}; find('Overview').click(); await flush();
  assert.equal(row('This page').dataset.status, 'red'); assert(row('This page').textContent.includes('the sidecar runs v0.20.4'));
  memory.sidecar = {page_version: '0.20.5', error: 'sidecar_unavailable'}; find('Overview').click(); await flush();
  assert.equal(row('Sidecar').dataset.status, 'unknown'); assert(row('Sidecar').textContent.includes('sidecar'), row('Sidecar').textContent);
  assert(row('This page') && row('This page').textContent.includes('v0.20.5'), 'the page lost its version with the sidecar down: ' + text());
  assert(row('Nightly pick').textContent.includes('sidecar unavailable'));
  memory.sidecar = sidecar;
  // Keyboard: arrows move between views in the sidebar.
  const navButtons = body.querySelectorAll('.quoth-nav button');
  document.activeElement = navButtons[0]; page.key('ArrowDown'); assert(navButtons[1].focused);
  // Memories open on "added this week"; "Show everything" lifts it.
  find('Memories').click(); await flush();
  assert(find('Memories', 'h2'), 'memories did not render: ' + text());
  assert.deepEqual(lastClaimsBody(), {added: 'week', offset: 0, limit: 50});
  assert(find('3 added this week', 'span') && find('2 not reviewed by you', 'span'));
  assert(body.querySelectorAll('*').some(x => x.tag === 'table' && x.className.split(' ').includes('quoth-table')));
  assert(body.querySelectorAll('*').some(x => x.tag === 'td' && x.textContent === 'imported'));
  assert(body.querySelectorAll('*').some(x => x.tag === 'td' && x.textContent.includes('replaced by #2')));
  assert(body.querySelectorAll('*').some(x => x.tag === 'span' && x.textContent === 'accepted · not reviewed'), 'an unreviewed row is not marked');
  assert(body.querySelectorAll('*').some(x => x.tag === 'td' && x.textContent === '2026-10-01'), 'no added date');
  assert(!body.querySelectorAll('*').some(x => x.tag === 'th' && x.textContent === 'Presort'));
  find('Show everything').click(); await flush();
  assert.deepEqual(lastClaimsBody(), {offset: 0, limit: 50});
  // A sidecar older than the page sends no counts: the list still shows.
  const counts = memory.claims.counts; delete memory.claims.counts;
  find('Memories').click(); await flush();
  assert(find('— added this week', 'span') && body.querySelectorAll('*').some(x => x.tag === 'td' && x.textContent === 'imported'), 'no list without counts: ' + text());
  memory.claims.counts = counts;
  // A rejected memory was looked at, not approved.
  memory.claims.items.push(claim(6, {review_status: 'rejected', current: false}));
  find('Memories').click(); await flush();
  find('#6').click(); await flush(); assert(find('Memory #6', 'h2') && find('Rejected on 2026-10-01', 'p'));
  assert(!find('You reviewed this wording', 'span') && find('The assistant\'s summary, not your words · rejected', 'span'), 'a rejected wording reads as approved: ' + text());
  memory.claims.items.pop();
  find('Back to memories').click(); await flush();
  // A quote from a note was checked against the note, not the chat.
  memory.claims.items.push(claim(7));
  find('Overview').click(); await flush(); find('Memories').click(); await flush();
  find('#7').click(); await flush();
  assert(find('From your note · checked against it', 'span') && !find('checked against your chat', 'span'), 'a note quote reads as chat: ' + text());
  memory.claims.items.pop();
  find('Back to memories').click(); await flush();
  const pick = label => body.querySelectorAll('*').find(x => x.tag === 'select' && x.parent?._text === label);
  pick('Your review').change('unreviewed'); await flush(); assert.deepEqual(lastClaimsBody(), {review: 'unreviewed', offset: 0, limit: 50});
  pick('Your review').change(''); await flush();
  pick('Status').change('pending'); await flush(); assert.deepEqual(lastClaimsBody(), {status: 'pending', offset: 0, limit: 50});
  const search = body.querySelectorAll('*').find(x => x.tag === 'input' && x.type === 'search');
  search.value = 'blue shed'; search.key('Enter'); await flush();
  assert.deepEqual(lastClaimsBody(), {status: 'pending', q: 'blue shed', offset: 0, limit: 50});
  // A memory's page: what it says (the assistant's summary), your words, where from, copy-ready phrases.
  find('#2').click(); await flush();
  assert(find('Memory #2', 'h2') && find('The assistant\'s summary, not your words', 'span') && find('Synthetic memory 2 about the blue shed', 'blockquote'));
  assert(find('I keep the kayak in the green shed.', 'blockquote') && find('You wrote this · checked against your chat', 'span'));
  assert(find('Where it came from', 'h3') && find('A message in your chat', 'dd') && find('hermes:tg1:1', 'dd') && find('2026-10-01', 'dd'));
  // The start of a fact is not the day it was said.
  assert(find('Dated', 'dt') && find('2019-03-01', 'dd') && !find('Said', 'dt'), 'a stated start reads as the day it was said: ' + text());
  assert(find('forget #2', 'q') && find('#2: new text', 'q'), 'no copy-ready phrases: ' + text());
  assert(find('Last looked up', 'dt') && find('A search by the assistant returned it on 2026-10-20 (the core and automatic recall are not counted)', 'dd'), 'no last lookup: ' + text());
  assert(body.querySelectorAll('.quoth-tell .quoth-copy').length >= 2 && !find('Nevermore.', 'p'));
  noDecisions();
  find('Back to memories').click(); await flush(); assert(find('Memories', 'h2'));
  find('#1').click(); await flush();
  assert(find('Memory #1', 'h2') && find('You reviewed this wording', 'span') && find('No quote of yours is on record', 'p'));
  assert(find('#1 (this memory)', 'strong') && find('Earlier and later versions', 'h3'));
  assert(find('Nevermore.', 'p') && find('Replaced by #2', 'p'), 'a replaced memory must say so plainly');
  assert(!find('forget #1', 'q'), 'a replaced memory offers no forget phrase');
  assert(find('No search by the assistant returned it in the last 30 days (the core and automatic recall are not counted)', 'dd'), 'a memory never looked up does not say so: ' + text());
  assert(find('The full record', 'summary') && find('approved via', 'dd'));
  find('#2 · accepted').click(); await flush(); assert(find('Memory #2', 'h2'));
  find('Back to memories').click(); await flush(); assert(find('Memories', 'h2'));
  // The pile the jobs added without review opens the Memories list on that filter.
  find('Overview').click(); await flush();
  find('See them in Memories').click(); await flush();
  assert.deepEqual(lastClaimsBody(), {review: 'unreviewed', offset: 0, limit: 50});
  // Review: the added-without-review pile, the plan, the clean-up bucket with its provenance, a numbered round with a drafted reply.
  find('Review').click(); await flush();
  assert(find('Review', 'h2') && find('How a review goes', 'h3') && find('Added without your review', 'h3'));
  assert(find('Duplicates', 'summary') && find('Same as #2', 'p') && find('Synthetic memory 2', 'q'));
  assert(find('First, the clean-up', 'h3') && find('Then, topic by topic', 'h3') && find('Home', 'h4'));
  assert(find('Synthetic rewrite 4', 'p') && find('Originally: Synthetic memory 4', 'p'));
  assert(!find('Originally: Synthetic memory 5', 'p'), 'a rewrite equal to the original is not repeated');
  const reply = () => body.querySelector('.quoth-reply q').textContent;
  assert.equal(reply(), 'ok');
  const drop = body.querySelectorAll('*').find(x => x.tag === 'input' && x.type === 'checkbox');
  assert.equal(drop.attrs['aria-label'], 'Drop 1 in your drafted answer');
  drop.checked = true; drop.change(); assert.equal(reply(), 'ok, drop 1');
  // Only the round the assistant shows next is numbered and drafted; a later topic says so instead.
  assert.equal(body.querySelectorAll('.quoth-reply').length, 1, 'a later topic got a drafted reply');
  assert.equal(body.querySelectorAll('input').filter(x => x.type === 'checkbox').length, 1);
  assert(find('The assistant reaches this topic after “Home”', 'p') && find('Work', 'h4'));
  // Copy re-reads the queue first; an unchanged round copies (here: the no-clipboard fallback).
  const queueReads = () => calls.filter(([p]) => p === '/memory/queue').length;
  const copyDraft = () => body.querySelector('.quoth-reply .quoth-copy').click();
  let reads = queueReads();
  copyDraft(); await flush();
  assert.equal(queueReads(), reads + 1, 'copy did not re-check the queue');
  assert(body.querySelector('.quoth-live').textContent.includes('Copy unavailable'), 'copy fallback not announced');
  // The assistant moved on (Home answered in chat): the stale draft is refused, never copied.
  const saved = memory.queue;
  memory.queue = {...saved, topics: saved.topics.filter(t => t.topic !== 'Home'), groups: {...saved.groups, accept: [saved.groups.accept[1]], duplicate: []}};
  copyDraft(); await flush();
  assert(find('The assistant has moved on to “Work”', 'span') && body.querySelector('.quoth-live').textContent.includes('Nothing copied'));
  // Same topic, different memory in a numbered place: refused too.
  memory.queue = {...saved, groups: {...saved.groups, accept: [{...saved.groups.accept[0], id: 9}, saved.groups.accept[1]]}};
  copyDraft(); await flush();
  assert(find('This round changed since the page loaded', 'span'));
  memory.queue = saved;
  find('Refresh the queue').click(); await flush();
  assert(!find('Nothing copied', 'span') && body.querySelector('.quoth-reply q').textContent === 'ok, drop 1');
  noDecisions();
  find('By suggestion').click(); await flush();
  assert(find('Remember', 'summary') && find('Duplicates', 'summary'));
  find('In review order').click(); await flush();
  find('#3').click(); await flush(); assert(find('Memory #3', 'h2') && find('Suggests', 'dt') && find('review memory', 'q') && !find('forget #3', 'q'));
  assert(!find('Last looked up', 'dt'), 'a lookup row without a lookup log');
  find('Duplicate of #2').click(); await flush(); assert(find('Memory #2', 'h2'));
  find('Back to review').click(); await flush(); assert(find('Review', 'h2'));
  // Core: its own summary said plainly, each line linked to its memory, the newer core in a banner.
  find('Core').click(); await flush();
  assert(find('assistant\'s own summary of them, not your words', 'p'));
  assert(find('Synthetic memory 2', 'pre') && find('Synthetic memory 2', 'li') && find('A newer core is ready', 'span'));
  const lineLink = find('#2', 'button');
  assert(lineLink && body.querySelectorAll('li').some(li => li.textContent.includes('Synthetic memory 2') && li.querySelector('.quoth-link')), 'core line has no link');
  find('Show version #1').click(); await flush(); assert(find('Synthetic old core version', 'pre'));
  // Ask: a configuration error is named, then a dry run shows what the assistant gets, then what it said.
  find('Ask').click(); await flush();
  const askText = body.querySelectorAll('*').find(x => x.tag === 'textarea' && x.dataset.private);
  askText.value = 'where is the kayak';
  find('Show what the assistant gets').click(); await flush();
  assert(find('--quoth-socket', 'p'), 'unconfigured socket not named: ' + text());
  find('Show what the assistant gets').click(); await flush();
  assert(find('Memories · 2', 'h3') && find('Synthetic memory 2', 'p') && find('not reviewed by you', 'span') && find('since 2026-10-01', 'span'));
  assert(find('PROJECTS/Garden.md:1-3', 'li') && find('Synthetic note text', 'li') && find('Read the core', 'button') && find('The core, always', 'h3'));
  assert(find('What the assistant said', 'h3') && find('Synthetic reply about paddles', 'blockquote'));
  assert(!/paused/i.test(text()), 'a hard-coded paused label');
  assert.equal(JSON.parse(calls.filter(([p]) => p === '/memory/ask').at(-1)[1].body).text, 'where is the kayak');
  assert.deepEqual(JSON.parse(calls.filter(([p]) => p === '/memory/episodes').at(-1)[1].body), {query: 'where is the kayak', k: 5});
  // A slow first answer never shows under a later question, or after Clear.
  const question = () => body.querySelectorAll('*').find(x => x.tag === 'textarea' && x.dataset.private);
  holdAsk = true; find('Show what the assistant gets').click(); await flush();
  question().value = 'and the paddles'; find('Show what the assistant gets').click(); await flush();
  held.shift()(); await flush();
  assert(!find('Answer to the first question', 'p') && find('Synthetic memory 2', 'p'), 'the first answer replaced the second: ' + text());
  holdAsk = true; find('Show what the assistant gets').click(); await flush();
  find('Clear').click(); held.shift()(); await flush();
  assert(!find('Answer to the first question', 'p'), 'an answer appeared after Clear: ' + text());
  find('Show what the assistant gets').click(); await flush();
  question().value = 'where is the kayak'; find('Show what the assistant gets').click(); await flush();
  find('Read the core').click(); await flush(); assert(find('Core', 'h2'));
  find('Ask').click(); await flush();
  assert.equal(body.querySelectorAll('*').find(x => x.tag === 'textarea' && x.dataset.private).value, '', 'the private question survived a tab switch');
  noDecisions();
  assert(!calls.some(([p, args]) => p.startsWith('/memory/') && args?.method && args.method !== 'GET' &&
    !['/memory/claims', '/memory/ask', '/memory/episodes'].includes(p)), 'unexpected memory write route');
  assert(!calls.some(([p]) => p.startsWith('/lab')), 'the page still calls the retrieval lab');
  const source = fs.readFileSync('web/memory-page/boot.js','utf8');
  assert(!/localStorage|sessionStorage|indexedDB|innerHTML|console\.|\/lab\//.test(source));
  console.log('Synthetic DOM: standalone page landmarks, five views, overview with health and jobs, nav keys, memories on added-this-week with the unreviewed filter, a memory\'s page, review pile/plan/buckets/round reply draft, no decision buttons, core with linked lines, ask and what the assistant said');
})().catch(error => {console.error(error);process.exitCode=1});
