import { $, drawSteady, esc, fetchJson, guardPresses, keepSeen, lastSeen, postJson, readFailed, readWorked, subscribe, tell } from './common.js';
import { linked, stripHtml } from './strip.js';
import { CHANGED_SINCE, keepForm, keepWords } from './words.js';

const STATUS = {
  needs_person: 'Needs you', working: 'Working', waiting: 'Waiting', paused: 'Paused', done: 'Done', stopped: 'Stopped',
};
const LIMITS = {
  fix_merge: 'Fix a failed merge, if trivial',
  restack: 'Restack after a change below',
  fix_conflicts: 'Resolve merge conflicts',
  fix_checks: 'Fix failing checks',
  address_feedback: 'Address review feedback',
};
const PERMISSIONS = {
  allow: 'Without asking', ask: 'Ask me first', never: 'Leave it to me', elsewhere: 'Another tool does it',
};
const OUTCOMES = {
  worked: 'It worked', still_broken: 'Not solved yet', unchanged: 'Nothing was pushed', moot: 'No longer needed',
  not_done: 'Not finished',
};
const RESULTS = {
  not_started: 'It could not start', not_needed: 'Not started', never_began: 'It never began', died: 'The agent died', stopped: 'Stopped',
  failed: 'The agent gave up', closed: 'You closed its run',
};
const PATH = '/api/goals';
const LOOK = { needs_person: 'warn', working: 'good' };
let state;
const guarded = guardPresses($('goals'), () => tell('The page changed just before you pressed. Nothing was done.'));
const words = keepWords('goals', $('goals'), field => state.goals.find(g => g.id === field.closest('.goal').id)?.title);

const time = value =>
  '<time datetime="' + esc(value) + '">' +
  esc(new Date(value).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })) + '</time>';
const options = choices =>
  Object.entries(choices).map(([value, label]) => '<option value="' + esc(value) + '">' + esc(label) + '</option>').join('');

function questionHtml(q) {
  const buttons = q.choices.map(c => '<button type="button" data-key="' + esc(c.id) + '" data-choice="' + esc(c.id) + '">' + esc(c.label) + '</button>').join('');
  const note = q.choices.some(c => ['allow', 'try_again'].includes(c.id) && !['not_started', 'problem'].includes(q.kind));
  return '<section class="question" data-key="' + esc(q.id) + '" data-question="' + esc(q.id) + '"><h3>' + esc(q.title) + '</h3><p>' + esc(q.why) + '</p>' +
    (note ? '<form><label>Tell the next agent something (optional)<textarea data-words="' + esc(q.id) + '" rows="2" maxlength="4000"></textarea></label></form>' : '') +
    '<div class="buttons">' + buttons + '</div></section>';
}

const strip = pulls => stripHtml(pulls.map(p => ({ key: p.external_id, name: p.name, title: p.title, text: p.text, href: p.link?.href, stage: p.stage })));

const isReady = p => p.stage === 'ready';

/** Where each stack is stuck: its lowest open pull request, and how many wait on it. */
function nextHtml(pulls) {
  const open = pulls.filter(p => p.state === 'open');
  const above = (p, seen = new Set([p])) => { // Two repositories can share a number, so do not go around in circles.
    for (const q of open) if (q.parent === p.name && !seen.has(q)) above(q, seen.add(q));
    return seen.size - 1;
  };
  const lowest = open.filter(p => !open.some(q => q.name === p.parent));
  return lowest.slice(0, 3).map(p => {
    const waiting = above(p);
    return '<p class="next" data-key="next ' + esc(p.external_id) + '"><strong>' + (isReady(p) ? 'Next: merge ' + linked(p.link?.href, esc(p.name)) + '.' : linked(p.link?.href, esc(p.name)) + ' comes first.') + '</strong> ' +
      (isReady(p) ? '' : esc(p.text[0].toUpperCase() + p.text.slice(1)) + '. ') + (waiting ? waiting + (waiting === 1 ? ' waits' : ' wait') + ' on it.' : '') + '</p>';
  }).join('') + (lowest.length > 3 ? '<p class="subtle" data-key="next more">' + (lowest.length - 3) + ' more can go on their own.</p>' : '');
}

function pullHtml(p) {
  return '<li data-key="' + esc(p.external_id) + '"><span class="swatch ' + p.stage + '"></span>' + linked(p.link?.href, esc(p.name)) + '<span>' + esc(p.title ?? '') +
    '</span><span class="subtle">' + esc(p.text) + '</span></li>';
}

function stepHtml(s, goal) {
  const over = ['stopped', 'done'].includes(goal.status) ? 'The agent finished' : 'Checking the result';
  const result = (goal.tasks ? RESULTS[s.result] ?? (s.outcome === 'worked' ? 'Done' : undefined) : undefined) ?? OUTCOMES[s.outcome] ?? RESULTS[s.result] ?? (s.ended_at ? over : 'Under way');
  return '<li data-key="' + esc(s.id) + '">' + time(s.started_at) + ' ' + esc(s.title) + '. <strong>' + esc(result) + '.</strong>' +
    (s.summary ? '<br><span class="subtle">' + esc(s.summary) + '</span>' : '') + '</li>';
}

const TASKS = { done: 'done', skipped: 'skipped', now: 'now', later: '' };

/** The steps that the person approved. Those that no agent has begun can be changed. */
function tasksHtml(g) {
  const over = g.tasks.filter(t => t.state === 'done').length;
  const open = g.tasks.filter(t => !t.begun);
  return '<p data-key="count"><strong>' + over + ' of ' + g.tasks.length + ' steps done</strong></p><ol class="tasks" data-key="tasks">' + g.tasks.map(t =>
    '<li class="' + t.state + '" data-key="' + t.number + '">' + esc(t.text) + (TASKS[t.state] ? ' <span class="tag' + (t.state === 'done' ? ' good' : '') + '">' + TASKS[t.state] + '</span>' : '') + '</li>').join('') + '</ol>' +
    (g.actions.includes('change') ? '<details data-key="change"><summary>Change what comes next</summary><form data-form="change">' +
      '<label>Steps that have not begun, one on each line<textarea data-words="' + esc(changeKey(g)) + '" data-key="' + esc(open.map(t => t.text).join('\n')) + '" name="tasks" rows="' + Math.min(open.length + 2, 12) + '">' +
      esc(open.map(t => t.text).join('\n')) + '</textarea></label><button type="submit">Save</button></form></details>' : '');
}

const lines = value => value.split('\n').map(line => line.trim()).filter(Boolean);
// Words about steps that have begun meanwhile must not be sent, because they would repeat a step.
const changeKey = g => 'change ' + g.id + ' ' + g.tasks.filter(t => t.begun).length;
const mergeKey = goal => 'merge ' + goal;

function goalHtml(g) {
  const can = action => g.actions.includes(action);
  const run = g.run;
  const stops = run ? [['stop', 'Stop the goal and its agent', true], ['stop', 'Stop only the goal']] : [['stop', 'Stop this goal']];
  const buttons = [['pause', 'Pause'], ['resume', 'Resume'], ['check_now', 'Check now'], ...stops].filter(([action]) => can(action))
    .map(([action, label, agent]) => '<button type="button" data-key="' + esc(label) + '" data-action="' + action + '"' + (agent ? ' data-agent' : '') + '>' + label + '</button>').join('');
  const open = g.pull_requests.filter(p => p.state === 'open');
  const last = g.history[0];
  return '<article class="goal" id="' + esc(g.id) + '" data-key="' + esc(g.id) + '"><div class="goal-head"><h2>' + esc(g.title) + '</h2><span class="tag ' + (LOOK[g.status] ?? '') + '">' + STATUS[g.status] + '</span></div>' +
    g.questions.map(questionHtml).join('') +
    (run ? '<p data-key="run"><a href="/runs#' + encodeURIComponent(run.id) + '">' + (run.stopping ? 'Stopping the agent' : 'Agent') + ' on ' + esc(run.where) + '</a>' +
      (run.progress_text && !run.stopping ? ': ' + esc(run.progress_text) : '') + '</p>' : '') +
    (g.questions.length ? '' : '<p data-key="detail">' + esc(g.detail) + '</p>') +
    (g.problem ? '<p class="error" data-key="problem">The last check had a problem: ' + esc(g.problem) + '</p>' : '') +
    (g.pull_requests.length ? strip(g.pull_requests) + (['done', 'stopped'].includes(g.status) ? '' : nextHtml(g.pull_requests)) : '') +
    (g.watching?.length ? '<p class="subtle" data-key="watching">Watching ' + esc(g.watching.join(', ')) +
      '. This goal notices a merge by itself, usually within ' +
      (g.watch_seconds > 30 ? Math.ceil(g.watch_seconds / 60 + .5) + ' minutes' : 'a minute') + '.</p>' : '') +
    (g.next_check ? '<p class="subtle" data-key="next">Next full look: ' + time(g.next_check) + '</p>' : '') +
    (g.tasks ? tasksHtml(g) : '<details data-key="pulls"><summary>' + open.length + ' open of ' + g.pull_requests.length + ' pull requests</summary><ul class="pulls">' +
      g.pull_requests.map(pullHtml).join('') + '</ul></details>') +
    (last ? '<details data-key="history"><summary>What agents did (' + g.history.length + ')</summary><ul class="steps">' +
      g.history.map(s => stepHtml(s, g)).join('') + '</ul></details>' : '') +
    (can('merge_failed') && open.length ? '<details data-key="merge"><summary>Tell it that a merge failed</summary><form data-form="merge_failed">' +
      '<label>Pull request<select name="pull_request" required><option value="" data-key="none">Choose one</option>' + open.map(p => '<option data-key="' + esc(p.external_id) + '">' + esc(p.external_id) + '</option>').join('') +
      '</select></label><label>What it said<textarea data-words="' + esc(mergeKey(g.id)) + '" name="detail" rows="3" maxlength="4000"></textarea></label><button type="submit">Send</button></form></details>' : '') +
    '<div class="buttons" data-key="buttons">' + buttons + '</div>' +
    (run && can('stop') ? '<p class="subtle" data-key="stops">If you pause or stop only the goal, its agent finishes what it is doing.</p>' : '') + '</article>';
}

/** What happens to a failed merge of a pull request that is in none of the goals the person set. */
function ruleText({ on, repositories }) {
  if (!on) return '';
  return repositories.length ? 'If a merge fails outside these goals, an agent fixes it when the fix is trivial. This covers your pull requests in ' + repositories.join(', ') + '.' :
    'If a merge fails outside these goals, it comes to you. To let an agent try first, see “Failed merges outside goals” in docs/GOALS.md.';
}

function render() {
  $('failed-merges').textContent = state.live ? ruleText(state.failed_merges) : '';
  const counts = state.goals.filter(g => g.status === 'needs_person').length;
  const ready = state.goals.filter(g => !['done', 'stopped'].includes(g.status)).flatMap(g => g.pull_requests).filter(isReady).length;
  $('summary').textContent = !state.live ? 'The app is replaying a fixed time, so goals do nothing.' :
    !state.goals.length ? 'No goals yet. Say what should happen, and agents do the steps.' :
      [counts ? counts + (counts === 1 ? ' goal has' : ' goals have') + ' a question for you.' : 'No questions for you.',
        ready ? ready + (ready === 1 ? ' pull request is' : ' pull requests are') + ' ready to merge.' : ''].filter(Boolean).join(' ');
  const over = state.goals.filter(g => ['done', 'stopped'].includes(g.status) && !g.questions.length);
  const fixed = state.goals.filter(g => g.rule && g.status === 'waiting' && !g.run); // Nothing to see until someone merges it.
  const html = state.goals.filter(g => !over.includes(g) && !fixed.includes(g)).map(goalHtml).join('') +
    (fixed.length ? '<details class="folded" data-key="fixed"><summary><strong>' + fixed.length + (fixed.length === 1 ? ' failed merge' : ' failed merges') +
      ' an agent dealt with, waiting for the next merge</strong></summary>' + fixed.map(goalHtml).join('') + '</details>' : '') +
    (over.length ? '<details class="folded" data-key="over"><summary><strong>' + over.length + ' done or stopped</strong></summary>' + over.map(goalHtml).join('') + '</details>' : '');
  guarded(() => drawSteady($('goals'), html, words.fill, '.goal'));
}

/** Words for a question or a form that is gone. */
function returnWords() {
  const places = new Set(state.goals.flatMap(g => [...g.questions.map(q => q.id), ...(g.actions.includes('merge_failed') ? [mergeKey(g.id)] : []),
    ...(g.tasks && g.actions.includes('change') ? [changeKey(g)] : [])]));
  words.giveBack(key => places.has(key));
}

/** A link names the goal to show, which can be among the folded ones. */
function reveal(fresh = true) {
  if (location.hash === '#new' && !$('new-goal').open) {
    $('new-goal').open = true;
    $('create').elements.title.focus();
  }
  const id = decodeURIComponent(location.hash.slice(1));
  const goal = document.getElementById(id);
  if (fresh && id && id !== 'new' && !goal) tell('There is no goal at this address.');
  goal?.closest('details')?.setAttribute('open', '');
  goal?.scrollIntoView({ block: 'nearest' });
}

async function load() {
  state = await fetchJson(PATH);
  returnWords();
  render();
  keepSeen(PATH, state);
}

function fail(error) {
  tell(error.message);
}

async function act(goal, action, body, button, field) {
  if (button) button.disabled = true;
  $('notice').textContent = '';
  try {
    const request = () => postJson('/api/goals/' + goal + '/' + action, body);
    await (field ? words.send(field.dataset.words, request) : request());
    await load();
  } catch (error) {
    fail(error);
    returnWords();
  } finally {
    if (button) button.disabled = false;
  }
}

$('goals').addEventListener('click', event => {
  const button = event.target.closest('button');
  const goal = button?.closest('.goal')?.id;
  const asked = button?.closest('[data-question]');
  if (button?.dataset.choice) {
    const note = asked.querySelector('textarea')?.value.trim();
    act(goal, 'answer', { question: asked.dataset.question, choice: button.dataset.choice, ...(note ? { note } : {}) }, button, asked.querySelector('textarea'));
  } else if (button?.dataset.action) {
    act(goal, button.dataset.action, 'agent' in button.dataset ? { stop_agent: true } : {}, button);
  }
});

$('goals').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.target;
  if (form.dataset.form === 'change') {
    const goal = state.goals.find(g => g.id === form.closest('.goal').id);
    const tasks = [...goal.tasks.filter(t => t.begun).map(t => t.text), ...lines(form.elements.tasks.value)];
    act(goal.id, 'change', { tasks }, null, form.elements.tasks);
  }
  if (form.dataset.form !== 'merge_failed') return;
  const detail = form.elements.detail.value.trim();
  act(form.closest('.goal').id, 'merge_failed', { pull_request: form.elements.pull_request.value, ...(detail ? { detail } : {}) }, null, form.elements.detail);
});

const draft = keepForm($('create'), 'goal');
draft.restore();
$('create').elements.kind.addEventListener('change', showKind);

$('create').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.target;
  const value = name => form.elements[name].value.trim();
  const pulls = value('pull_requests').split(/[\s,]+/).filter(Boolean);
  const guardrails = Object.fromEntries(Object.keys(LIMITS).map(name => [name, value(name)]));
  const sent = draft.id;
  const request = { request_id: sent, project: value('project'), title: value('title') };
  if (value('kind') === 'build') request.tasks = lines(value('tasks'));
  else {
    request.guardrails = guardrails;
    if (pulls.length) request.pull_requests = pulls;
  }
  for (const name of ['stack', 'worker', 'note']) if (value(name)) request[name] = value(name);
  const button = form.querySelector('button[type=submit]');
  button.disabled = true;
  $('notice').textContent = '';
  try {
    await postJson('/api/goals', request);
    const isDone = draft.clear(sent);
    if (isDone) {
      form.reset();
      setDefaults();
      $('new-goal').open = false;
    }
    await load();
    if (!isDone) tell(CHANGED_SINCE);
  } catch (error) {
    fail(error);
  } finally {
    button.disabled = false;
  }
});

/** Only the fields that the chosen kind of goal uses. */
function showKind() {
  const kind = $('create').elements.kind.value;
  for (const part of $('create').querySelectorAll('[data-for]')) part.hidden = part.dataset.for !== kind;
  $('create').elements.tasks.required = kind === 'build';
}

function setDefaults() {
  showKind();
  for (const name of Object.keys(LIMITS)) $('create').elements[name].value = state.defaults[name];
}

async function start() {
  $('limits').insertAdjacentHTML('beforeend', Object.entries(LIMITS).map(([name, label]) =>
    '<label>' + esc(label) + '<select name="' + name + '">' + options(PERMISSIONS) + '</select></label>').join(''));
  state = lastSeen(PATH);
  if (state) {
    render();
    reveal(false);
  }
  await load();
  reveal();
  setDefaults();
  draft.restore();
  $('create').elements.worker.innerHTML = '<option value="">Default</option>' + options(Object.fromEntries(state.workers.map(w => [w, w])));
  const projects = await fetchJson('/api/runs/projects');
  $('create').elements.project.innerHTML = options(Object.fromEntries(projects.map(p => [p.id, p.title ?? p.id])));
  const stacks = () => {
    const project = projects.find(p => p.id === $('create').elements.project.value);
    $('stacks').innerHTML = (project?.stacks ?? []).map(s => '<option value="' + esc(s.id) + '">' + esc(s.title) + '</option>').join('');
  };
  $('create').elements.project.addEventListener('change', stacks);
  draft.restore();
  showKind();
  stacks();
}

window.addEventListener('hashchange', () => reveal());
start().catch(readFailed);

// Many small changes arrive together, so load at most once a second.
let waiting;
const reload = () => {
  waiting ??= setTimeout(() => {
    waiting = undefined;
    load().then(readWorked, readFailed);
  }, 1000);
};
for (const topic of ['goals', 'runs', 'changed']) subscribe(topic, { message: reload, missed: reload });
