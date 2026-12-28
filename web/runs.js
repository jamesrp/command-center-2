import { $, drawSteady, esc, fetchJson, guardPresses, keepSeen, lastSeen, postJson, readFailed, readWorked, subscribe, tell, toast } from './common.js';
import { CHANGED_SINCE, keepForm, keepWords } from './words.js';
import { sessionTools } from './sessions.js';

const PATH = '/api/runs';
const runs = new Map();
let sessions = [];
let workers = [];
let projects = [];
let live = true;
let clockAhead = 0; // The app may not share this browser's idea of the time.

const STATUS = {
  queued: 'Starting',
  running: 'Working',
  waiting_for_person: 'Waiting for you',
  lost: 'Lost',
  stopped: 'Stopped',
  succeeded: 'Finished',
  failed: 'Failed',
};
const ENDINGS = {
  succeeded: 'finished',
  failed: 'failed',
  stopped: 'stopped',
  died: 'ended without a result',
  never_started: 'never started',
};
const NOT_OVER = new Set(['queued', 'running', 'waiting_for_person', 'lost']);
const LOOK = { queued: 'good', running: 'good', waiting_for_person: 'warn', lost: 'bad', failed: 'bad' };
const BUTTONS = {
  answer: 'Send answer',
  stop: 'Stop',
  force_stop: 'Kill the process',
  resume: 'Continue where it stopped',
  start_again: 'Start over',
  'close done': 'Mark as done',
  'close abandoned': 'Give up',
};
const LONGEST = 50; // Finished runs shown.
const NEW = '#new'; // The address of the form that starts an agent.
let openRun = location.hash === NEW ? '' : decodeURIComponent(location.hash.slice(1));
let kept = null; // Where the open row was while its work went on: { id, place, rank }. It stays there until it is closed.

function notice(text, error = false) {
  tell(text, error ? 'error' : '');
}

function ago(time) {
  const seconds = Math.max(0, Math.round((Date.now() + clockAhead - new Date(time)) / 1000));
  if (seconds < 60) return seconds + ' s ago';
  if (seconds < 3600) return Math.floor(seconds / 60) + ' min ago';
  if (seconds < 172800) return Math.floor(seconds / 3600) + ' h ago';
  return Math.floor(seconds / 86400) + ' days ago';
}

const age = time => '<time datetime="' + esc(time) + '">' + ago(time) + '</time>';

const bar = p => (p?.total ? '<progress max="' + p.total + '" value="' + p.done + '" aria-label="' + p.done + ' of ' + p.total + ' done"></progress>' : '');

function recentHtml(item) {
  if (item.recent.length < 2) return '';
  const rows = [...item.recent].reverse().map(r => '<li>' + age(r.at) + ' ' + esc(r.text) + '</li>');
  return '<details data-key="recent"><summary>Recent progress</summary><ul>' + rows.join('') + '</ul></details>';
}

function attemptsHtml(run) {
  const interesting = run.attempts.length > 1 || run.attempts[0].late.length || run.attempts[0].ended?.ignored;
  if (!interesting) return '';
  const rows = run.attempts.map(a => {
    const end = a.ended;
    const parts = [
      'Started ' + age(a.started_at) + ' on ' + esc(a.where),
      a.note ? 'after a check: ' + esc(a.note) : '',
      a.set_aside_at ? 'set aside ' + age(a.set_aside_at) : '',
      end ? ENDINGS[end.outcome] + ' ' + age(end.at) + (end.summary ? ': ' + esc(end.summary) : '') : 'has not ended',
      end?.ignored ? '<strong>Not used.</strong> ' + esc(end.ignored) : '',
      ...a.late.map(l => 'A later report said it ' + ENDINGS[l.outcome] + '. It was not used.'),
    ];
    return '<li>' + parts.filter(Boolean).join('; ') + '</li>';
  });
  return '<details data-key="attempts"><summary>' + run.attempts.length + ' attempts</summary><ol>' + rows.join('') + '</ol></details>';
}

// What the person is doing with a run: the action that needs words first, and the words. A draft belongs to one
// question or attempt, so it is never sent for the next.
const chosen = new Map(); // run ID -> { name, about }
const acting = new Set(); // Runs with a request on its way.
const guarded = guardPresses($('runs'), () => notice('The list changed just before you pressed. Nothing was done.', true));
const words = keepWords('runs', $('runs'), field => {
  const { run: id } = field.closest('[data-run]').dataset;
  return runs.get(id)?.goal ?? sessions.find(s => s.id === id)?.title;
});
const wordsKey = (run, name, about) => JSON.stringify([run, name, about]);
for (const key of words.keys()) {
  const [run, name, about] = JSON.parse(key);
  if (name !== 'answer') chosen.set(run, { name, about });
}
const outside = sessionTools({
  words, notice, wordsKey, chosen,
  find: id => sessions.find(s => s.id === id),
  replace: s => (sessions = sessions.map(x => (x.id === s.id ? s : x))),
  projects: () => projects,
  loadProjects: () => projectsLoaded ?? (projectsLoaded = loadProjects()),
  render: asked => render(asked),
  age, isOpen: id => id === openRun,
});
const lastAttempt = run => run.attempts.at(-1).id;
const aboutOf = (run, name) => (name === 'answer' ? run.question.id : lastAttempt(run));
const needsWords = (run, name) => name === 'answer' || name === 'close done' || Boolean(run.actions[name]?.needs_check);

function actionsHtml(run) {
  const names = Object.keys(run.actions).flatMap(n => (n === 'close' ? ['close done', 'close abandoned'] : n));
  if (!names.length) return '';
  let current = chosen.get(run.id);
  if (current && (!names.includes(current.name) || current.about !== aboutOf(run, current.name))) {
    chosen.delete(run.id);
    current = undefined;
  }
  // An answer is the reason to open a run that asks something, so its field is there at once.
  const name = current?.name ?? (run.actions.answer ? 'answer' : null);
  const buttons = names.filter(n => n !== 'answer' || name !== 'answer').map(n =>
    '<button type="button" data-key="' + n + '" data-action="' + n + '" aria-expanded="' + (n === name) + '">' + BUTTONS[n] + '</button>');
  return (name ? wordsHtml(run, name) : '') + '<div class="actions">' + buttons.join('') + '</div>';
}

function wordsHtml(run, name) {
  const label = name === 'answer' ? 'Your answer'
    : name === 'close done' ? 'What shows that it is done'
      : (run.actions[name].why ? run.actions[name].why + ' ' : '') + 'What did the last attempt already do? Check first, because this work is not safe to repeat.';
  const about = aboutOf(run, name);
  return (
    '<form data-key="' + esc(name + ' ' + about) + '" data-form="' + name + '" data-about="' + esc(about) + '"><label>' + esc(label) +
    '<textarea data-words="' + esc(wordsKey(run.id, name, about)) + '" rows="2" maxlength="4000" required></textarea></label><button type="submit" class="primary">' +
    BUTTONS[name] + '</button>' +
    (name === 'answer' && run.question.waits_for ? '<p class="subtle">' + esc('It waits for this decision: “' + run.question.waits_for.text + '” Your answer settles that too, for every agent that waits for it.') + '</p>' : '') + '</form>'
  );
}

function rowHtml(id, { title, below, tag, look, where, progress, sign, act, detail, attempt = '' }) {
  const open = id === openRun;
  return (
    '<article class="item run' + (open ? ' open' : '') + '" data-key="' + esc(id) + '" data-run="' + esc(id) + '" data-attempt="' + esc(attempt) + '">' +
    '<div class="row"><button type="button" class="row-main" data-open aria-expanded="' + open + '">' +
    '<span class="row-title"><span>' + esc(title) + '</span><span class="tag ' + look + '">' + tag + '</span></span>' +
    '<span class="row-why">' + esc(below) + '</span></button>' +
    '<div class="row-facts"><span class="where">' + esc(where) + '</span>' + bar(progress) + '<span class="subtle">' + sign + '</span></div>' +
    '<div class="row-act">' + act + '</div></div>' + (open ? '<div class="detail">' + detail() + '</div>' : '') + '</article>'
  );
}

const blockedHtml = ({ why, run }) =>
  '<p class="words" data-key="blocked">' + esc('It cannot go on now. ' + why) + (runs.has(run) ? ' <a href="#' + encodeURIComponent(run) + '">See that agent</a>' : '') + '</p>';

const counted = p => (p ? p.done + (p.total ? ' of ' + p.total : '') + ' done' : '');

function runHtml(run) {
  const { status, subject: s } = run;
  const about = [s.project, s.workstream, s.stack && s.stack + ' at ' + s.revision].filter(Boolean).join(' / ');
  const over = !NOT_OVER.has(status);
  const away = ['queued', 'running'].includes(status) && isAway(run.where);
  const below = status === 'waiting_for_person' ? run.question.text : over ? run.detail || run.result?.summary : run.progress_text || run.detail;
  const facts = [below === run.detail ? '' : run.detail, below === run.progress_text || over ? '' : run.progress_text && 'Last step: ' + run.progress_text, counted(run.progress)];
  return rowHtml(run.id, {
    title: run.goal, below: below || 'No sign of progress reported', tag: away ? 'No contact, was working' : STATUS[status], look: away ? 'warn' : LOOK[status] ?? '', where: run.where,
    progress: over ? null : run.progress, attempt: lastAttempt(run),
    sign: over && run.ended_at ? age(run.ended_at) : run.last_sign ? age(run.last_sign) : run.ended_at ? 'not known' : 'no sign yet',
    act: !run.needs_person || run.id === openRun ? '' : '<button type="button" data-open>' + (words.has(wordsKey(run.id, 'answer', run.question?.id)) ? 'Continue your answer' : run.actions.answer ? 'Answer' : 'Decide') + '</button>',
    detail: () =>
      facts.filter(Boolean).map(t => '<p class="words">' + esc(t) + '</p>').join('') +
      (run.moved_to ? '<p class="problem">The stack is now at ' + esc(run.moved_to) + '.</p>' : '') +
      (run.problem ? '<p class="problem">Last check: ' + esc(run.problem) + '</p>' : '') +
      (run.problem && !over && run.question?.answer && !run.question.taken ? '<p class="problem">' + esc('Your answer “' + run.question.answer + '” may not have reached the agent yet. The app keeps trying.') + '</p>' : '') +
      '<p class="subtle">' + esc(about) + ' · on ' + esc(run.where) + ' · started ' + age(run.created_at) + (run.origin === 'person' ? '' : ' by ' + esc(run.origin)) +
      ' · ' + (run.last_sign ? 'last sign of progress ' + age(run.last_sign) : run.ended_at ? 'last sign of progress not known' : 'no sign of progress reported') + '</p>' +
      (run.blocked ? blockedHtml(run.blocked) : '') + actionsHtml(run) + recentHtml(run) + attemptsHtml(run),
  });
}

const isAway = where => workers.some(w => w.where === where && w.problem);
const isWorking = s => s.state !== 'ended' && !s.idle && !s.quiet && !s.needs_person;

function sessionHtml(s) {
  const [tag, look] = s.needs_person ? ['Waiting for you', 'warn'] : s.cut_off ? ['Cut off', 'warn'] : s.quiet ? ['Quiet', 'warn'] : s.idle ? ['Open, not working', '']
    : isWorking(s) && isAway(s.where) ? ['No contact, was working', 'warn']
    : { alive: ['Working', 'good'], ended: ['Finished', ''], starting: ['Starting', 'good'] }[s.state];
  return rowHtml(s.id, {
    title: s.title, below: s.detail || 'No sign of progress reported', tag, look, where: [s.where, outside.projectTitle(s)].filter(Boolean).join(' · '), progress: s.progress,
    sign: s.last_sign ? age(s.last_sign) : 'no sign yet', act: '',
    detail: () =>
      (s.cut_off ? '<p>It ended in the middle of its work.</p>' : '') +
      [s.opens ? '' : s.detail, counted(s.progress)].filter(Boolean).map(t => '<p class="words">' + esc(t) + '</p>').join('') +
      '<p class="subtle">' + [s.tool ? s.tool + ' session' : 'Started outside the app', s.project, s.directory, 'on ' + s.where].filter(Boolean).map(esc).join(' · ') +
      ' · ' + (s.last_sign ? 'last sign of progress ' + age(s.last_sign) : 'no sign of progress reported') + '</p>' + outside.html(s) + recentHtml(s),
  });
}

const rank = s => (s.cut_off || s.quiet ? 0 : isWorking(s) ? 1 : s.idle ? 2 : 3);
const SESSION_PLACE = ['silent', 'working', 'idle', 'over'];
const naturalPlace = x => {
  if (x.needs_person) return 'needs';
  return runs.has(x.id) ? (NOT_OVER.has(x.status) ? 'working' : 'over') : SESSION_PLACE[rank(x)];
};

/** The section that shows a run or session. One that ends while it is open would otherwise vanish among the finished ones. */
function placeOf(x) {
  const place = naturalPlace(x);
  if (x.id !== openRun) return place;
  if (place !== 'over' || kept?.id !== x.id) kept = { id: x.id, place, rank: runs.has(x.id) ? 0 : rank(x) };
  return kept.place;
}
const shownRank = s => (s.id === openRun && kept?.id === s.id ? kept.rank : rank(s));
const bySession = (a, b) => shownRank(a) - shownRank(b) || a.where.localeCompare(b.where) || a.id.localeCompare(b.id);
const rows = list => '<div class="rows">' + list.join('') + '</div>';

/** One machine each: is it there, and is anything running on it? */
function machineHtml(where, working, open) {
  const problem = workers.find(w => w.where === where && w.problem);
  const busy = working.filter(r => r.where === where).length + open.filter(s => s.where === where && isWorking(s)).length;
  const count = rule => open.filter(s => s.where === where && rule(s)).length;
  const silent = count(s => !s.needs_person && rank(s) === 0);
  const asks = count(s => s.needs_person);
  const idle = count(s => !s.needs_person && rank(s) === 2);
  const text = problem
    ? (problem.last_listed ? 'No contact. What you see is from ' + age(problem.last_listed) : 'No contact yet')
    : [asks ? asks + ' waiting for you' : '', busy ? busy + ' working' : '', silent ? silent + ' silent or cut off' : '', idle ? idle + ' idle' : ''].filter(Boolean).join(', ') || 'Nothing running';
  return (
    '<li data-key="' + esc(where) + '"' + (problem ? ' title="' + esc(problem.problem) + '"' : '') + '><span class="dot ' + (problem ? 'trouble' : busy ? 'working' : '') +
    '"></span><strong>' + esc(where) + '</strong> <span class="subtle">' + text + '</span>' +
    (problem ? '<details data-key="why"><summary>Why</summary><p class="problem">' + esc(problem.problem) + '</p></details>' : '') + '</li>'
  );
}

const returnWords = () => words.giveBack(key => {
  const [id, name, about] = JSON.parse(key);
  if (name === 'message') return Boolean(sessions.find(s => s.id === id)?.takes);
  const run = runs.get(id);
  return run && name.split(' ')[0] in run.actions && aboutOf(run, name) === about;
});

/** asked: the person opened or closed something, so they expect the list to move. */
function render(asked = false) {
  guarded(() => draw(), asked);
}

function draw() {
  const all = [...runs.values()].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const needs = all.filter(r => r.needs_person);
  const working = all.filter(r => !r.needs_person && NOT_OVER.has(r.status));
  const asking = sessions.filter(s => s.needs_person);
  const open = sessions.filter(s => !s.needs_person && rank(s) < 3);
  const silent = open.filter(s => rank(s) === 0);
  const places = new Map([...all, ...sessions].map(x => [x.id, placeOf(x)])); // Before sorting, which needs the kept rank.
  const ordered = [...all, ...[...sessions].sort(bySession)];
  const at = place => ordered.filter(x => places.get(x.id) === place);
  const html = x => (runs.has(x.id) ? runHtml(x) : sessionHtml(x));
  const over = at('over').filter(x => runs.has(x.id));
  const finished = at('over').filter(x => !runs.has(x.id));
  const machines = [...new Set([...workers.map(w => w.where), ...working.map(r => r.where)])];
  const section = (key, title) => {
    const list = at(key);
    const count = list.filter(x => naturalPlace(x) !== 'over').length;
    return list.length ? '<section data-key="' + key + '"><h2>' + title + ' <span class="subtle">' + count + '</span></h2>' + rows(list.map(html)) + '</section>' : '';
  };
  const sections = section('needs', 'Needs you') + section('silent', 'Silent or cut off') + section('working', 'Running') + section('idle', 'Open, not working');
  const shown = over.filter((r, i) => i < LONGEST || r.id === openRun);
  const result = drawSteady($('runs'),
    (machines.length ? '<ul class="machines">' + machines.map(m => machineHtml(m, working, [...asking, ...open])).join('') + '</ul>' : '') +
    (sections || '<p class="rows empty">Nothing is running.</p>') +
    (over.length || finished.length
      ? '<details class="folded" data-key="over"><summary><strong>' + (over.length + finished.length) + ' finished or stopped</strong></summary>' +
        rows([...shown.map(runHtml), ...finished.map(sessionHtml)]) +
        (over.length > shown.length ? '<p class="subtle">These are the latest ' + LONGEST + ' runs. ' + (over.length - shown.length) + ' older ones are not shown.</p>' : '') + '</details>'
      : ''),
    words.fill);
  const wanted = needs.length + asking.length;
  const busy = [...working, ...open.filter(isWorking)];
  const away = busy.filter(x => isAway(x.where)).length;
  $('summary').textContent =
    wanted + ' need' + (wanted === 1 ? 's' : '') + ' you, ' + (busy.length - away) + ' working' + (away ? ', ' + away + ' without contact' : '') +
    (silent.length ? ', ' + silent.length + ' other session' + (silent.length === 1 ? '' : 's') + ' silent or cut off' : '') +
    (live ? '' : '. The app is replaying a fixed time and does not contact agents.');
  outside.drawn(live);
  return result;
}

const GONE = 'This link is about an agent that is not in the list.';

function openRow(id, focus) {
  if (id !== openRun) kept = null;
  openRun = id;
  history.replaceState(null, '', id ? '#' + encodeURIComponent(id) : location.pathname);
  render(true);
  const row = id && document.querySelector('[data-run="' + CSS.escape(id) + '"]');
  if (id && !row) notice(GONE);
  if (!row || !focus) return;
  row.closest('details')?.setAttribute('open', '');
  row.scrollIntoView({ block: 'nearest' });
  (row.querySelector('[data-words]') ?? row.querySelector('.row-main')).focus({ preventScroll: true });
}

let queued = false;
function renderSoon() {
  if (queued) return;
  queued = true;
  requestAnimationFrame(() => {
    queued = false;
    returnWords();
    render();
  });
}

function setClock(now) {
  clockAhead = new Date(now) - Date.now();
}

let revealed = !openRun;

function take(view, fresh = true) {
  ({ sessions, workers, live } = view);
  runs.clear();
  for (const run of view.runs) runs.set(run.id, run);
  render();
  if (fresh) returnWords();
  // A link names the run to show. It can be among the finished ones, which are folded.
  const row = !revealed && document.querySelector('[data-run="' + CSS.escape(openRun) + '"]');
  if (!row) {
    if (fresh && !revealed) notice(GONE);
    return;
  }
  if ($('notice').textContent === GONE) notice(''); // A session can be listed later than the page opens.
  revealed = true;
  row.closest('details')?.setAttribute('open', '');
  row.scrollIntoView({ block: 'nearest' });
}

async function load() {
  try {
    const view = await fetchJson(PATH);
    setClock(view.now);
    take(view);
    keepSeen(PATH, view);
    fillWorkers();
    $('new-run').hidden = !live || !workers.some(w => w.starts);
    readWorked();
  } catch (error) {
    readFailed(error);
  }
}

function receive(data) {
  setClock(data.now);
  if (data.run) runs.set(data.run.id, data.run);
  if (data.sessions) ({ sessions, workers } = data);
  renderSoon();
}

function options(select, rows, none) {
  const before = select.value;
  select.innerHTML =
    (none ? '<option value="">' + none + '</option>' : '') +
    rows.map(r => '<option value="' + esc(r.id) + '">' + esc(r.title) + '</option>').join('');
  if (rows.some(r => r.id === before)) select.value = before;
}

const form = $('start');
const draft = keepForm(form, 'agent');
draft.restore();

function fillWorkers() {
  options(form.worker, workers.filter(w => w.starts).map(w => ({ id: w.name, title: w.where === w.name ? w.name : w.where + ' (' + w.name + ')' })));
  draft.restore();
}

function fillProject() {
  const project = projects.find(p => p.id === form.project.value);
  options(form.workstream, project?.workstreams ?? [], 'None');
  options(form.stack, (project?.stacks ?? []).map(s => ({ id: s.id, title: s.title + ' at ' + s.revision })), 'None');
}

let projectsLoaded;
async function loadProjects() {
  projects = await fetchJson('/api/runs/projects');
  options(form.project, projects);
  draft.restore();
  fillProject();
  draft.restore();
}

form.project.addEventListener('change', fillProject);
$('new-run').addEventListener('toggle', () => loadProjects().catch(e => notice(e.message, true)));

form.addEventListener('submit', async event => {
  event.preventDefault();
  const button = form.querySelector('button');
  const stack = projects.find(p => p.id === form.project.value)?.stacks.find(s => s.id === form.stack.value);
  const sent = draft.id;
  button.disabled = true;
  try {
    const run = await postJson('/api/runs', {
      request_id: sent, // The same until something is edited, so a second click cannot start a second agent.
      goal: form.goal.value,
      project: form.project.value,
      workstream: form.workstream.value || null,
      stack: stack?.id ?? null,
      revision: stack?.revision ?? null,
      worker: form.worker.value,
      repeatable: form.repeatable.checked,
    });
    runs.set(run.id, run);
    const isDone = draft.clear(sent);
    if (isDone) {
      form.goal.value = '';
      $('new-run').open = false;
    }
    notice(isDone ? 'Started.' : CHANGED_SINCE);
    render();
  } catch (error) {
    notice(error.message, true);
    if (error.status === 409) loadProjects().catch(() => {});
  } finally {
    button.disabled = false;
  }
});

async function act(row, name, written) {
  const run = runs.get(row.dataset.run);
  const [action, outcome] = name.split(' ');
  // What the page shows, which may be older than what has just arrived.
  const body = { attempt: row.dataset.attempt };
  if (action === 'answer') Object.assign(body, { question: written.about, answer: written.text });
  else if (!['stop', 'force_stop'].includes(action)) body.note = written?.text ?? null;
  if (outcome) body.outcome = outcome;
  if (acting.has(run.id)) return;
  acting.add(run.id);
  try {
    const request = () => postJson('/api/runs/' + encodeURIComponent(run.id) + '/' + action, body);
    const changed = await (written ? words.send(written.key, request) : request());
    chosen.delete(run.id);
    runs.set(changed.id, changed);
    notice('');
    toast(DID[name] + ': ' + run.goal);
    render();
  } catch (error) {
    if (error.status === 409) await load();
    notice(error.message, true);
  } finally {
    acting.delete(run.id);
    returnWords();
  }
}
const DID = {
  answer: 'Answered', stop: 'Asked to stop', force_stop: 'Killed', resume: 'Continuing', start_again: 'Started over', 'close done': 'Marked as done',
  'close abandoned': 'Given up',
};

$('runs').addEventListener('click', event => {
  const button = event.target.closest('button');
  const row = button?.closest('[data-run]');
  if (!row) return;
  const { run: id } = row.dataset;
  if ('open' in button.dataset) {
    const isHead = button.classList.contains('row-main');
    return void openRow(id === openRun ? '' : id, !isHead);
  }
  const name = button.dataset.action;
  if (!name) return;
  const run = runs.get(id);
  if (!run) return void outside.press(id, name, row);
  if (!needsWords(run, name)) return void act(row, name);
  if (chosen.get(id)?.name === name) chosen.delete(id);
  else chosen.set(id, { name, about: aboutOf(run, name) });
  render(true);
  row.querySelector('[data-words]')?.focus();
});

$('runs').addEventListener('submit', event => {
  event.preventDefault();
  const { form: name, about } = event.target.dataset;
  const field = event.target.querySelector('[data-words]');
  if (name === 'message') return void outside.send(event.target.closest('[data-run]').dataset.run, { key: field.dataset.words, text: field.value });
  act(event.target.closest('[data-run]'), name, { key: field.dataset.words, about, text: field.value });
});
$('runs').addEventListener('change', event => {
  if ('project' in event.target.dataset) outside.place(event.target.closest('[data-run]').dataset.run, event.target.value || null, event.target);
});
$('runs').addEventListener('keydown', event => {
  if (event.key !== 'Escape' || !event.target.closest('[data-form]')) return;
  const row = event.target.closest('[data-run]');
  const { run: id } = row.dataset;
  if (chosen.delete(id)) render(true);
  else openRow('');
  row.querySelector('.row-main').focus(); // The words stay for the next time.
});
window.addEventListener('hashchange', () => (location.hash === NEW ? startOne() : openRow(decodeURIComponent(location.hash.slice(1)), true)));

function startOne() {
  $('new-run').open = true;
  $('start').elements.goal.focus();
}
if (location.hash === NEW) startOne();

const before = lastSeen(PATH);
if (before) take(before, false);

subscribe('runs', { message: receive, missed: load });
subscribe('changed', { message: data => data.what === 'store' && load() });
setInterval(() => {
  for (const el of document.querySelectorAll('time')) el.textContent = ago(el.dateTime);
}, 1000);
setInterval(() => !document.hidden && load(), 60000);
