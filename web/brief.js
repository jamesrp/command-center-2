// The daily brief at the top of a project's page. An agent chose the items and wrote the reasons. What each item is
// called and how it stands comes from the app, now.
import { esc, fetchJson, postJson, subscribe } from './common.js';

let data;
let problem = '';
let busy = false;

function when(value) {
  const at = new Date(value);
  const sameDay = at.toDateString() === new Date(data.now).toDateString();
  return '<time datetime="' + esc(value) + '">' + esc(at.toLocaleString([], sameDay ? { hour: 'numeric', minute: '2-digit' }
    : { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })) + '</time>';
}
const linked = i => (i.href ? '<a href="' + esc(i.href) + '"' + (i.href.startsWith('/') ? '' : ' rel="noreferrer"') + '>' + esc(i.title) + '</a>' : esc(i.title));
const item = i =>
  '<span class="' + (i.now ? 'over' : '') + '">' + linked(i) + '</span>' + (i.now ? ' <span class="tag">' + esc(i.now) + '</span>' : '') +
  (i.due && !i.now ? ' <span class="tag">due ' + when(i.due) + '</span>' : '') +
  (i.why ? '<span class="why">' + esc(i.why) + '</span>' : '');
const first = (i, key = 'first', label = 'First today') => '<p class="first" data-key="' + key + '"><strong>' + label + '</strong>' + item(i) + '</p>';
const week = items => (items.length ? '<h4>This week</h4><ol>' + items.map(i => '<li>' + item(i) + '</li>').join('') + '</ol>' : '');

function written(b) {
  const sources = b.basis.map(s => s.title + ' ' + (s.last ? 'read ' : 'never read')).map((text, n) => esc(text) + (b.basis[n].last ? when(b.basis[n].last) : '') + (b.basis[n].failed ? ', the latest try failed' : ''));
  return '<p class="muted" data-key="written">An agent <a href="/runs#' + encodeURIComponent(b.run) + '">wrote this</a> ' + when(b.written_at) + ' from ' + b.facts + ' facts that this app had ' + when(b.facts_at) +
    (sources.length ? ' (' + sources.join('; ') + ')' : '') + '. ' + (b.read.length ? 'It says that it also read: ' + esc(b.read.join('; ')) + '.' : 'It names nothing else that it read.') +
    ' The choice and the reasons are its own.</p>';
}

/** top: what the app itself puts first, shown where the agent chose nothing. */
function body(b, top) {
  const filed = b.asks.new ? '<p data-key="filed">It found ' + (b.asks.new === 1 ? 'an ask' : b.asks.new + ' asks') + ' that this app cannot see, now in <a href="/">the inbox</a>.</p>' : '';
  return (b.status ? '<p data-key="status">' + esc(b.status) + '</p>' : '') + (b.text ? '<p class="words" data-key="text">' + esc(b.text) + '</p>' : '') +
    (b.today ? first(b.today) : b.nothing !== null ? '<p class="first" data-key="first"><strong>The agent put nothing first today</strong><span class="why">' + esc(b.nothing) + '</span></p>' : '') +
    ((!b.today || b.today.now) && top?.state === 'today' ? first(top, 'top', 'First in your inbox') : '') +
    week(b.week) + filed + b.problems.map(p => '<p class="muted">' + esc(p) + '</p>').join('') + written(b);
}

function schedule(s) {
  if (!s) return data.can_schedule ? '<a class="button" href="/schedules#new:' + encodeURIComponent(project()) + '">Get a brief every morning</a>' : '';
  const line = s.status === 'working' ? (s.last?.run && !s.preparing ? '<a href="/runs#' + encodeURIComponent(s.last.run) + '">An agent is writing a new one.</a>' : 'A new one starts now.')
    : s.status === 'problem' ? '<strong>The last one could not start.</strong> ' + esc(s.problem ?? s.last?.detail)
      : s.last?.status === 'failed' ? '<strong>The last one failed.</strong> ' + esc(s.last.detail)
        : s.missed ? '<strong>Missed ' + (s.missed.count === 1 ? 'once' : s.missed.count + ' times') + '.</strong> ' + esc(s.missed.why) : '';
  return '<p data-key="schedule">' + line + ' ' + (s.life === 'paused' ? 'Paused.' : s.next ? 'Next ' + when(s.next) + '.' : '') + ' <a href="/schedules#' + encodeURIComponent(s.id) + '">Schedule</a></p>' +
    (s.actions.includes('run_now') ? '<button type="button" data-brief="' + esc(s.id) + '"' + (busy ? ' disabled' : '') + '>Write one now</button>' : '');
}

/** The section, or nothing where the app has no inbox or could not be asked yet. */
export function briefHtml() {
  if (!data) return problem ? '<p class="warn">The brief could not be read: ' + esc(problem) + '</p>' : '';
  const { brief, old, picked, counts, unread } = data;
  const [top, ...rest] = picked;
  const own = !brief || old ? (top ? first(top) + week(rest) + '<p class="muted">The app picked these in the order of the inbox. No agent looked at them.</p>' : '<p>Nothing here needs you or is being watched.</p>') : '';
  return '<section class="card" id="brief"><h3>' + (brief && !old ? 'Brief' : 'What comes first') + '</h3>' +
    '<p class="muted" data-key="now">Now: <a href="/">' + counts.today + ' need you</a>, ' + counts.watch + ' to watch.</p>' +
    own + (brief && !old ? body(brief, top) : '') +
    (brief && !old && data.new.length ? '<h4>Needs you, and new or changed since</h4><ul>' + data.new.slice(0, 5).map(i => '<li>' + item(i) + '</li>').join('') + '</ul>' : '') +
    (brief && old ? '<details id="old-brief"><summary>The last brief, from ' + when(brief.written_at) + '</summary>' + body(brief) + '</details>' : '') +
    (unread ? '<p data-key="unread"><strong>No brief could be read from the latest answer</strong>, from ' + when(unread.at) + '. ' + unread.problems.map(p => esc(p) + ' ').join('') +
      '<a href="/runs#' + encodeURIComponent(unread.run) + '">See what it said</a></p>' : '') +
    (problem ? '<p class="warn">' + esc(problem) + '</p>' : '') + schedule(data.schedule) + '</section>';
}

const project = () => /^\/project\/([A-Za-z0-9_.-]+)\/?$/.exec(location.pathname)?.[1];

/** Keeps the brief current and calls redraw() when it changed. A page that shows one project by itself has none. */
export function followBrief(redraw) {
  if (!project()) return;
  let waiting;
  let shown = '';
  const load = async () => {
    waiting = undefined;
    try {
      data = await fetchJson('/api/brief/' + project());
      problem = '';
    } catch (error) {
      problem = error.message;
    }
    const looks = briefHtml();
    if (looks !== shown) redraw();
    shown = looks;
  };
  const soon = () => (waiting ??= setTimeout(load, 1000));
  for (const topic of ['schedules', 'runs', 'changed']) subscribe(topic, { message: soon, missed: topic === 'schedules' ? load : undefined });
  let request;
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-brief]');
    if (!button || busy) return;
    busy = button.disabled = true;
    request ??= crypto.randomUUID();
    try {
      await postJson('/api/schedules/' + button.dataset.brief + '/run_now', { request_id: request });
      request = undefined;
      problem = '';
    } catch (error) {
      if (error.status) request = undefined;
      problem = error.message;
      redraw();
    }
    busy = false;
    await load();
    redraw();
  });
}
