import { $, esc, fetchJson, keepSeen, lastSeen, morph, postJson, readFailed, readWorked, subscribe, tell } from './common.js';
import { CHANGED_SINCE, keepForm } from './words.js';

const query = new URLSearchParams(location.search);
const [project, stack] = [query.get('project') || '', query.get('stack') || ''];
const PATH = '/api/stack-brief?' + new URLSearchParams({ project, stack });
const VIEWS = ['you', 'reviewer', 'agent'];
const READ = {
  closely: ['Read closely', 'Hard to change later'],
  quickly: ['Quick pass', 'Check against the rules'],
  separately: ['Separate decision', 'Switches it on'],
  unsorted: ['Not sorted', 'The agent did not say'],
};
const form = $('ask');
const kept = keepForm(form, 'stack-brief:' + project + '/' + stack);
let state;
let view = 'you';

const count = (n, one, many = one + 's') => n + ' ' + (n === 1 ? one : many);
const tag = (text, look = '') => '<span class="tag ' + look + '">' + esc(text) + '</span> ';
const line = (label, text) => (text ? '<p><span class="subtle">' + label + '</span> ' + esc(text) + '</p>' : '');
const time = value => new Date(value).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });

/** The real names of pull requests, from their numbers in the brief. */
const where = refs => (refs.length ? '<span class="subtle">' + esc(refs.map(n => state.brief.pulls[n - 1].name).join(', ')) + '</span>' : '');

const section = (key, title, entries, before = '') =>
  entries.length ? '<section data-key="' + key + '" id="part-' + key + '"><h2>' + title + '</h2>' + before + '<div>' + entries.map((e, i) => '<div class="entry" data-key="' + i + '">' + e + '</div>').join('') + '</div></section>' : '';

function headline(s) {
  const todo = [
    s.questions ? 'settle ' + count(s.questions, 'question') : '',
    s.bugs ? 'fix ' + count(s.bugs, 'problem') : '',
    !s.bugs && s.broken ? 'look at ' + count(s.broken, 'rule') + ' that ' + (s.broken === 1 ? 'does' : 'do') + ' not hold' : '',
  ].filter(Boolean);
  const gaps = [
    s.untried ? count(s.untried, 'rule') + ' not checked' : '',
    s.silent ? 'nothing about ' + count(s.silent, 'pull request') : '',
    s.missing.length ? 'nothing about ' + s.missing.join(', ') : '',
  ].filter(Boolean);
  if (todo.length) return 'Before you send it: ' + todo.join(', and ') + (gaps.length ? '. The brief also has gaps: ' + gaps.join(', ') : '');
  return gaps.length ? 'The agent named no problem, but its brief has gaps: ' + gaps.join(', ') : 'The agent found nothing that has to be settled first';
}

function map(b) {
  const troubled = new Set(b.problems.flatMap(p => p.refs));
  return '<div class="map" data-key="map">' + Object.entries(READ).map(([kind, [title, why]]) => {
    const rows = b.pull_requests.filter(p => (p.read ?? 'unsorted') === kind);
    return rows.length ? '<div data-key="' + kind + '-name"><strong>' + title + '</strong><br><span class="subtle">' + why + '</span></div><ul class="' + kind + '" data-key="' + kind + '">' +
      rows.map(p => '<li><a href="#pull-' + p.number + '" title="' + esc(b.pulls[p.number - 1].title) + '"' + (troubled.has(p.number) ? ' class="problem"' : '') + '>' +
        esc(b.pulls[p.number - 1].name) + '</a></li>').join('') + '</ul>' : '';
  }).join('') + '</div>' + (troubled.size ? '<p class="subtle" data-key="legend">Outlined: something to settle or fix.</p>' : '');
}

const code = text => (text ? '<details><summary>See the code</summary><pre>' + esc(text) + '</pre></details>' : '');
const checks = r => (r.check || r.misses ? '<details><summary>How to check it</summary>' + line('Do this:', r.check) + line('Not covered by that:', r.misses) + '</details>' : '');
const HOW = { ran: 'tried', read: 'only read in the code' };

function forYou(b) {
  const rule = r => tag(r.holds === null ? 'Not checked' : r.holds ? 'Holds' : 'Does not hold', r.holds === null ? 'warn' : r.holds ? 'good' : 'bad') +
    '<strong>' + esc(r.rule) + '</strong>' + (r.holds === null ? '' : ' <span class="subtle">' + (HOW[r.how] ?? 'not said how it was checked') + '</span>') + checks(r);
  const unread = b.fields.filter(f => f.read_by?.length === 0);
  const parts = Object.entries({ problems: ['To settle or fix', b.problems], fields: ['Unread fields', unread], decisions: ['Decisions', b.decisions], questions: ['Likely questions', b.questions],
    rules: ['Rules', b.rules], safety: ['Safety', b.safety], loose: ['Not connected', b.not_connected], open: ['Still open', b.open], pulls: ['Pull requests', b.pull_requests] }).filter(([, [, rows]]) => rows.length);
  return map(b) +
    '<p data-key="parts">' + parts.map(([key, [title, rows]]) => '<a href="#part-' + key + '">' + title + '</a> <span class="subtle">' + rows.length + '</span>').join(' · ') + '</p>' +
    section('problems', headline(b.standing), b.problems.map(p =>
      tag(p.kind === 'question' ? 'To settle' : 'Problem', p.kind === 'question' ? 'warn' : 'bad') + where(p.refs) + '<h3>' + esc(p.title) + '</h3>' + (p.detail ? '<p>' + esc(p.detail) + '</p>' : '') + code(p.code)),
    ) +
    (b.problems.length ? '' : '<h2 data-key="none">' + headline(b.standing) + '</h2>') +
    section('fields', count(unread.length, 'part of an interface has', 'parts of an interface have') + ' no reader in this stack', unread.map(f =>
      tag(f.advice === 'cut' ? 'Cut it' : f.advice === 'keep' ? 'Keep it' : 'No advice', f.advice === 'cut' ? 'bad' : '') + '<strong>' + esc(f.name) + '</strong>' + (f.why ? '<p>' + esc(f.why) + '</p>' : '')),
      '<p class="subtle">Adding a field later is easy. Removing one that others read is not.</p>') +
    section('decisions', 'What was decided in the code', b.decisions.map(d =>
      '<h3>' + esc(d.title) + '</h3>' + tag(d.noted ? 'Noted while coding' : 'Found in the code', d.noted ? '' : 'warn') + (d.undo === 'hard' ? tag('Hard to change later', 'warn') : '') + where(d.refs) +
      line('Instead of:', d.instead_of) + line(d.noted ? 'Because:' : 'Nobody wrote the reason down. The agent’s guess:', d.why) + line('Cost:', d.cost))) +
    section('questions', 'What a reviewer may ask', b.questions.map(q => '<h3>' + esc(q.question) + '</h3>' + (q.answer ? '<p>' + esc(q.answer) + '</p>' : ''))) +
    section('rules', 'Rules for the finished stack', b.rules.map(rule)) +
    section('safety', 'Is it safe?', b.safety.map(s => '<h3>' + esc(s.question) + '</h3>' + (s.answer ? '<p>' + esc(s.answer) + '</p>' : '') + checks(s))) +
    section('loose', 'Not connected yet', b.not_connected.map(r => esc(r.text))) +
    section('open', 'Still open or not tried', b.open.map(r => esc(r.text))) +
    '<section data-key="pulls" id="part-pulls"><h2>The pull requests, from the bottom up</h2>' + b.pull_requests.map(p => {
      const pull = b.pulls[p.number - 1];
      return '<div class="entry" data-key="' + p.number + '" id="pull-' + p.number + '"><strong>' + (pull.href ? '<a href="' + esc(pull.href) + '" rel="noreferrer">' + esc(pull.name) + '</a>' : esc(pull.name)) + ' ' +
        esc(pull.title) + '</strong> ' + (p.read ? tag(READ[p.read][0]) : '') + (p.does ? '<p>' + esc(p.does) + '</p>' : '') + (p.why ? '<p class="subtle">' + esc(p.why) + '</p>' : '') + '</div>';
    }).join('') + '</section>';
}

function toCopy(text, about) {
  return '<div data-key="copy-' + view + '"><p>' + about + '</p><div class="buttons"><button type="button" id="copy">Copy the text</button><span id="copied" role="status" class="subtle"></span></div>' +
    '<pre class="copy-text" id="text" tabindex="0">' + esc(text) + '</pre></div>';
}

function draw() {
  const { brief: b, run } = state;
  document.title = state.title + ' · Explain a stack';
  $('title').textContent = state.title;
  $('place').innerHTML = '<a href="/project/' + encodeURIComponent(project) + '">' + esc(state.project_title) + '</a>';
  $('summary').textContent = count(state.pulls.length, 'open pull request');
  $('new').hidden = !state.workers.length || !state.pulls.length || Boolean(run?.working);
  $('new').querySelector('summary').firstChild.data = b ? 'Write a new one' : 'Have an agent explain this stack';
  if (!b && !run && !$('new').dataset.shown) $('new').open = $('new').dataset.shown = true;
  const names = state.workers.map(w => w.name).join('\n');
  if (form.dataset.names !== names) {
    form.elements.worker.innerHTML = state.workers.map(w => '<option value="' + esc(w.name) + '">' + esc(w.name + (w.access === 'read' ? ', only reads' : w.access === 'edit' ? ', can change files' : '')) + '</option>').join('');
    form.dataset.names = names;
    kept.restore();
  }
  $('views').hidden = !b;
  for (const button of $('views').children) button.setAttribute('aria-pressed', button.dataset.view === view);
  const seeAgent = run ? ' <a href="/runs#' + encodeURIComponent(run.id) + '">See the agent</a>' : '';
  const notes = [
    run?.working ? '<p data-key="working">' + (run.status === 'waiting_for_person' ? 'The agent asks you something.' : run.status === 'lost' ? 'The agent gives no sign.' : 'An agent is reading the stack' + (run.progress ? ': ' + esc(run.progress) : '.')) + seeAgent + '</p>' : '',
    run && !run.working && run.id !== b?.run ? '<p class="warning" data-key="ended">' + esc(state.problem || 'The last agent ended without a brief. ' + (run.detail || '')) + (b ? ' What you see below is from before.' : '') + seeAgent + '</p>' : '',
    !state.workers.length ? '<p class="warning" data-key="workers">No worker that can start agents is configured. See docs/RUNS.md.</p>' : '',
    !state.pulls.length ? '<p data-key="empty">No open pull request of this stack is known.</p>' : '',
    b?.changed.length ? '<p class="warning" data-key="changed">Written before this: ' + esc(b.changed.join(' ')) + '</p>' : '',
    b ? '<p class="subtle" data-key="source">Written by an agent' + (b.written_at ? ', ' + esc(time(b.written_at)) : '') + '. Its claims are its own: check what you will repeat. <a href="/runs#' + encodeURIComponent(b.run) + '">See the agent</a></p>' : '',
    b?.silent.length ? '<p class="warning" data-key="silent">It says nothing about ' + esc(b.silent.map(n => b.pulls[n - 1].name).join(', ')) + '.</p>' : '',
    b?.notes.length ? '<p class="subtle" data-key="notes">' + esc(b.notes.join(' ')) + '</p>' : '',
  ].join('');
  const s = b?.standing;
  const early = s && (s.questions || s.bugs || s.broken) ? ' It names what is not settled or fixed yet.' : '';
  morph($('brief'), notes + (!b ? '' : '<div data-key="view-' + view + '">' + (view === 'reviewer' ? toCopy(b.reviewer, 'What a reviewer reads first.' + early + ' Nothing is sent: copy it, change what you like, and send it yourself.')
    : view === 'agent' ? toCopy(b.agent, 'For a reviewer who lets their own agent check the stack. It asks that agent to doubt every claim. Nothing is sent.')
      : (b.about ? '<p data-key="about">' + esc(b.about) + '</p>' : '') + forYou(b)) + '</div>'));
}

function choose() {
  const wanted = location.hash.slice(1);
  if (VIEWS.includes(wanted) || !wanted) view = wanted || 'you';
  else view = 'you';      // The address of one pull request further down.
  if (state) draw();
  toPlace();
}

/** The address can name a pull request or a part, which exists only once the brief is drawn. */
function toPlace() {
  const place = location.hash.slice(1);
  if (/^(pull|part)-/.test(place)) $(place)?.scrollIntoView();
}

let turn = 0;
async function load() {
  const mine = ++turn;
  try {
    const next = await fetchJson(PATH);
    if (mine !== turn) return;
    readWorked();
    const first = !state?.brief;
    state = next;
    keepSeen(PATH, state);
    draw();
    if (first) toPlace();
  } catch (error) {
    if (mine !== turn) return;
    if (!state) $('summary').textContent = '';
    readFailed(error);
  }
}

$('views').addEventListener('click', event => {
  if (event.target.dataset.view) location.hash = event.target.dataset.view;
});
addEventListener('hashchange', choose);

$('brief').addEventListener('click', async event => {
  if (event.target.id !== 'copy') return;
  try {
    await navigator.clipboard.writeText($('text').textContent);
    $('copied').textContent = 'Copied.';
  } catch {
    getSelection().selectAllChildren($('text'));
    $('copied').textContent = 'Selected. Press Ctrl+C or ⌘C.';
  }
});

const requestId = crypto.randomUUID();
let sentEmpty = 0;
form.addEventListener('submit', async event => {
  event.preventDefault();
  const button = form.querySelector('[type=submit]');
  const { note, worker } = Object.fromEntries(new FormData(form));
  const id = kept.id;
  button.disabled = true;
  try {
    state = await postJson('/api/stack-brief', { request_id: note.trim() ? id : requestId + '-' + sentEmpty, project, stack, worker, note });
    turn++;
    sentEmpty++;
    if (kept.clear(id)) {
      form.elements.note.value = '';
      $('new').open = false;
      tell('');
    } else tell(CHANGED_SINCE);
    draw();
  } catch (error) {
    tell(error.message, 'error');
  } finally {
    button.disabled = false;
  }
});

state = lastSeen(PATH);
choose();
load();

// Many small changes arrive together, so load at most once a second.
let waiting;
const reload = () => {
  waiting ??= setTimeout(() => {
    waiting = undefined;
    load();
  }, 1000);
};
for (const topic of ['runs', 'changed']) subscribe(topic, { message: reload, missed: reload });
