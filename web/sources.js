import { $, esc, fetchJson, keepSeen, lastSeen, morph, postJson, readFailed, readWorked, subscribe } from './common.js';

const REVIEW = {
  requested: 'review requested',
  commented: 'commented',
  approved: 'approved',
  changes_requested: 'asked for changes',
  dismissed: 'review dismissed',
};

function age(from, now) {
  const minutes = Math.round((Date.parse(now) - Date.parse(from)) / 60000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return minutes + ' min ago';
  return minutes < 2880 ? Math.round(minutes / 60) + ' h ago' : Math.round(minutes / 1440) + ' days ago';
}

function reviewer(row, head) {
  const old = row.revision && head && row.revision !== head ? ' (an older version)' : '';
  return row.person + ' ' + REVIEW[row.state] + old;
}

function checks(facts) {
  const names = facts.failing_checks?.length ? ': ' + facts.failing_checks.join(', ') : '';
  return 'Checks ' + (facts.checks || 'not reported') + names;
}

function pullRequest(item, now) {
  const { facts } = item;
  const reviews = facts.reviewers?.map(r => reviewer(r, facts.head)).join(' · ');
  const lines = [reviews ?? 'Reviews not reported'].map(l => l || 'No reviews');
  if (facts.state === 'open') {
    const conflict = { true: 'No conflicts', false: 'Conflicts with base' }[facts.mergeable] || 'Conflicts not reported';
    lines.push(checks(facts) + ' · ' + conflict);
  }
  if (facts.head) lines.push('Version ' + facts.head.slice(0, 8));
  return entry(item, now, facts.title, [facts.draft ? 'draft' : facts.state, facts.auto_merge ? 'merges automatically' : '', 'by ' + facts.author], lines);
}

const ATTEMPT = {
  running: 'Merge in progress',
  merged: 'Merged',
  failed: 'Merge failed',
  cancelled: 'Merge cancelled',
  ended: 'Left the queue without merging, reason not reported',
};
const CAUSE = { checks: 'checks', conflict: 'a conflict' };

function mergeAttempt(item, now) {
  const { facts } = item;
  const cause = CAUSE[facts.cause] ? ' because of ' + CAUSE[facts.cause] : '';
  const names = facts.failing_checks?.length ? ': ' + facts.failing_checks.join(', ') : '';
  const lines = [ATTEMPT[facts.status] + cause + names];
  if (facts.reason) lines.push(facts.reason);
  const when = facts.finished_at || facts.started_at;
  return entry(item, now, 'Merge attempt for ' + facts.pull_request, [when && age(when, now)], lines);
}

/** Any other kind: its title and status, then each fact that was reported. */
function other(item, now) {
  const { title, question, goal, person, status, ...rest } = item.facts;
  const lines = Object.entries(rest)
    .filter(([, value]) => value !== null)
    .map(([name, value]) => name.replaceAll('_', ' ') + ': ' + (typeof value === 'object' ? JSON.stringify(value) : value));
  return entry(item, now, title || question || goal || person, [status?.replaceAll('_', ' ')], lines);
}

function entry(item, now, title, context, lines) {
  const { link, subject } = item;
  const label = link?.url ? '<a href="' + esc(link.url) + '" rel="noreferrer">' + esc(link.label) + '</a>' : esc(link?.label || item.external_id);
  const rest = [...context, subject?.project, 'read ' + age(item.observed_at, now), item.watched ? '' : 'no longer watched'].filter(Boolean);
  return (
    '<li data-key="' + esc(item.kind + ' ' + item.external_id) + '"><strong>' + esc(title) + '</strong> ' + label +
    '<p class="subtle">' + esc([...rest, ...lines].join(' · ')) + '</p></li>'
  );
}

const PATH = '/api/sources';
const reading = new Set();
const filters = new Map(); // source -> what the person looks for in it

// Kinds that deserve more than the plain list of facts.
const RENDER = { pull_request: pullRequest, merge_attempt: mergeAttempt };

/** Failed merges of open pull requests first, then open pull requests. */
function ranking(items) {
  const done = new Set(items.filter(i => i.facts.state && i.facts.state !== 'open').map(i => i.external_id));
  return i =>
    ['failed', 'ended'].includes(i.facts.status) && !done.has(i.facts.pull_request) ? 0 : i.facts.state === 'open' ? 1 : 2;
}

function source(s, now) {
  const { refresh } = s;
  const status = !refresh
    ? 'Not read yet.'
    : refresh.last_success_at
      ? 'Last successful read ' + age(refresh.last_success_at, now) + (s.live ? '.' : ', from saved data.') +
        (s.every_minutes ? ' Reads by itself every ' + s.every_minutes + ' min.' : '')
      : 'Never read successfully.';
  const rank = ranking(s.items);
  const items = [...s.items].sort((a, b) => rank(a) - rank(b));
  const isTrouble = i => rank(i) === 0;
  const draw = i => (RENDER[i.kind] || other)(i, now);
  const words = (filters.get(s.name) ?? '').toLowerCase().split(/\s+/).filter(Boolean);
  const fits = i => {
    const text = draw(i).replace(/<[^>]*>/g, ' ').toLowerCase();
    return words.every(w => text.includes(w));
  };
  const shown = items.filter(fits);
  const open = items.filter(i => i.facts.state === 'open').length;
  const trouble = items.filter(isTrouble);
  return (
    '<section class="source" data-key="' + esc(s.name) + '"><div class="source-head"><div><h2><span class="dot ' + (!refresh?.last_success_at || refresh.error ? 'trouble' : 'working') + '"></span>' +
    esc(s.title) +
    '</h2><p class="subtle">' +
    esc(status) +
    '</p></div><button type="button" data-source="' +
    esc(s.name) +
    '" aria-disabled="' + reading.has(s.name) + '">' + (reading.has(s.name) ? 'Reading…' : 'Read now') + '</button></div>' +
    (refresh?.error
      ? '<p class="warning">The last read was not complete. Older facts below may be out of date. ' + esc(refresh.error) + '</p>'
      : '') +
    (trouble.length ? '<h3>Merges that failed</h3><ul class="items">' + trouble.map(draw).join('') + '</ul>' : '') +
    (items.length
      ? '<details data-key="items"><summary>' + items.length + ' item' + (items.length === 1 ? '' : 's') + (open ? ', ' + open + ' open' : '') + '</summary>' +
        '<label>Show only <input type="search" data-filter="' + esc(s.name) + '" placeholder="A number, a name or a word"></label>' +
        '<ul class="items">' + (shown.map(draw).join('') || '<li>Nothing fits.</li>') + '</ul></details>'
      : '<p class="subtle">It reported nothing.</p>') +
    '</section>'
  );
}

let data = lastSeen(PATH);

function render() {
  if (data) morph($('sources'), data.sources.map(s => source(s, data.now)).join('') || '<p>No source is set up. docs/SOURCES.md explains how.</p>');
}

async function load() {
  data = await fetchJson(PATH);
  render();
  keepSeen(PATH, data);
}

$('sources').addEventListener('input', event => {
  filters.set(event.target.dataset.filter, event.target.value);
  render();
});

function notify(text, error = false) {
  $('notice').textContent = text;
  $('notice').className = error ? 'error' : '';
}

$('sources').addEventListener('click', async event => {
  const pressed = event.target.closest('button[data-source]');
  if (!pressed || reading.has(pressed.dataset.source)) return;
  const name = pressed.dataset.source;
  reading.add(name);
  render();
  notify('Reading…');
  try {
    const { counts, problems } = await postJson('/api/sources/' + encodeURIComponent(name) + '/refresh', {});
    const parts = [counts?.current ? counts.current + ' new or changed.' : problems.length ? '' : 'Nothing has changed.'];
    if (counts?.outdated) parts.push(counts.outdated + ' ignored, because the answer was older than the facts below.');
    if (problems.length) parts.push('Not everything could be read.');
    notify(parts.filter(Boolean).join(' '), problems.length > 0);
  } catch (error) {
    notify(error.message, true);
  } finally {
    reading.delete(name);
    await reload();
    render(); // Reading it again may have failed.
  }
});

const reload = () => load().then(readWorked, readFailed);
render();
// A scheduled job may read a source while this page is open.
subscribe('changed', { message: change => change.what === 'store' && reload(), missed: reload });
setInterval(() => document.hidden || reload(), 60000); // Ages move on by themselves.
