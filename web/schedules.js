import { $, drawSteady, esc, fetchJson, guardPresses, keepSeen, lastSeen, postJson, readFailed, readWorked, subscribe, tell } from './common.js';

const PATH = '/api/schedules';
const DAYS = { mon: 'Mon', tue: 'Tue', wed: 'Wed', thu: 'Thu', fri: 'Fri', sat: 'Sat', sun: 'Sun' };
const ENDS = {
  queued: 'Starting', running: 'Working', waiting_for_person: 'Asks you something', lost: 'Lost contact', succeeded: 'Finished',
  failed: 'Failed', stopped: 'Stopped', not_started: 'Could not start',
};
const EVERY = { '': 'Once a day, at a set time', 15: 'Every 15 minutes', 30: 'Every 30 minutes', 60: 'Every hour', 120: 'Every 2 hours', 240: 'Every 4 hours', 720: 'Every 12 hours' };
let state;
let open = new Set();
const guarded = guardPresses($('schedules'), () => tell('The page changed just before you pressed. Nothing was done.'));

/** "8:30 AM" for today, or with the day. */
function when(value) {
  const at = new Date(value);
  const days = Math.round((new Date(at).setHours(0, 0, 0, 0) - new Date(state.now).setHours(0, 0, 0, 0)) / 864e5);
  const clock = at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  const day = { '-1': 'yesterday', 0: 'today', 1: 'tomorrow' }[days] ?? at.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
  return '<time datetime="' + esc(value) + '">' + esc(day + ' ' + clock) + '</time>';
}
const options = (choices, chosen) =>
  Object.entries(choices).map(([value, label]) => '<option value="' + esc(value) + '"' + (value === String(chosen ?? '') ? ' selected' : '') + '>' + esc(label) + '</option>').join('');
const times = n => (n === 1 ? 'once' : n + ' times');
const runLink = (run, text) => '<a href="/runs#' + encodeURIComponent(run) + '">' + esc(text) + '</a>';

function tags(s) {
  const last = s.last?.status;
  return [
    s.status === 'paused' ? '<span class="tag">Paused</span>' : '',
    s.status === 'problem' ? '<span class="tag bad">' + (last === 'not_started' ? 'Could not start' : 'Cannot run') + '</span>' : '',
    s.preparing ? '<span class="tag good">Reading sources</span>' : s.status === 'working' ? '<span class="tag ' + (['queued', 'running'].includes(last) ? 'good' : 'warn') + '">' + ENDS[last] + '</span>' : '',
    s.status !== 'working' && last === 'failed' ? '<span class="tag bad">Last run failed</span>' : '',
    s.missed ? '<span class="tag warn">Missed ' + times(s.missed.count) + '</span>' : '',
  ].join('');
}

function row(s) {
  const isOpen = open.has(s.id);
  const can = action => s.actions.includes(action);
  const act = s.last?.run && s.status === 'working' ? '<a class="button" href="/runs#' + encodeURIComponent(s.last.run) + '">See agent</a>'
    : can('run_now') ? '<button type="button" data-key="run_now" data-action="run_now">Run now</button>' : '';
  const line = [
    esc(s.times_text), s.overdue ? 'due ' + when(s.overdue.at) : '', s.next ? 'next ' + when(s.next) : '',
    s.last ? 'last ' + when(s.last.at) + ', ' + ENDS[s.last.status].toLowerCase() : 'never ran',
  ].filter(Boolean).join(' · ');
  return '<article class="item' + (isOpen ? ' open' : '') + '" id="' + esc(s.id) + '" data-key="' + esc(s.id) + '">' +
    '<div class="row"><button type="button" class="row-main" data-open aria-expanded="' + isOpen + '"><span class="row-title"><span>' +
    esc(s.project_title) + ': ' + esc(s.title) + '</span>' + tags(s) + '</span><span class="row-why">' + line + '</span></button><div class="row-act">' + act + '</div></div>' +
    (isOpen ? '<div class="detail">' + detail(s, can) + '</div>' : '') + '</article>';
}

function detail(s, can) {
  const button = (action, label) => (can(action) ? '<button type="button" data-key="' + action + '" data-action="' + action + '">' + label + '</button>' : '');
  return (s.problem ? '<p class="uncertainty" data-key="problem">' + esc(s.problem) + '</p>' : '') +
    (s.overdue ? '<p class="uncertainty" data-key="overdue">It was due ' + when(s.overdue.at) + '. ' + esc(s.overdue.why ? s.overdue.why + ' It starts after that one.' : 'It starts in a moment.') + '</p>' : '') +
    (s.kind === 'brief' ? '<p data-key="what">An agent reads and writes the brief on <a href="/project/' + encodeURIComponent(s.project) + '">the project page</a>.</p>' :
      '<p class="words" data-key="what">' + esc(s.goal) + '</p>') +
    (s.note ? '<p class="words" data-key="note">' + esc(s.note) + '</p>' : '') +
    '<p class="subtle" data-key="late">' + (s.if_missed === 'run' ? 'If the computer was asleep or the app closed, it runs late, until halfway to the next time. After that it counts as missed.'
      : 'If it cannot start within 15 minutes, it counts as missed.') + '</p>' +
    '<div class="buttons" data-key="buttons">' + button('pause', 'Pause') + button('resume', 'Resume') + '</div>' +
    history(s) +
    (can('change') ? '<details data-key="change"><summary>Change it</summary>' + form(s) + '</details>' : '') +
    (can('remove') ? '<details data-key="remove"><summary>Remove it</summary><p>Its past runs stay on the Agents page' + (s.kind === 'brief' ? ', and the last brief stays on the project page' : '') +
      '.</p><button type="button" data-key="remove" data-action="remove">Remove this schedule</button></details>' : '');
}

function history(s) {
  if (!s.history.length) return '';
  const rows = s.history.map(h => '<li data-key="' + esc(h.kind + h.at) + '"><span>' + when(h.at) + '</span><span>' + (h.kind === 'missed'
    ? '<strong>Missed ' + times(h.count) + (h.count > 1 ? ', since ' + when(h.first) : '') + '.</strong> ' + esc(h.why)
    : (h.run ? runLink(h.run, ENDS[h.status]) : '<strong>' + ENDS[h.status] + '</strong>') + (h.by_hand ? ', started by you' : h.late ? ', late: it was due ' + when(h.due) : '') + '.' +
      (h.detail && h.status !== 'succeeded' ? ' ' + esc(h.detail) : '')) + '</span></li>').join('');
  return '<h3>What happened</h3><ul class="history">' + rows + '</ul>' + (s.more ? '<p class="subtle">Older ones are on the Agents page.</p>' : '');
}

/** The same fields make a schedule and change it. */
function form(s) {
  const every = s?.times.every_minutes;
  const known = every && !(every in EVERY) ? { ...EVERY, [every]: s.times_text } : EVERY;
  const brief = !s || s.kind === 'brief';
  const daily = s?.times.days ?? ['mon', 'tue', 'wed', 'thu', 'fri'];
  return '<form data-key="form ' + esc(s?.id ?? 'new') + '" data-form="' + esc(s?.id ?? 'new') + '">' +
    (s ? '<label>Name<input name="title" required maxlength="200" value="' + esc(s.title) + '"></label>' :
      '<div class="fields"><label>What<select name="kind">' + options({ brief: 'A brief of the project', run: 'Something else an agent should do' }) + '</select></label>' +
      '<label>Project<select name="project" required></select></label></div>') +
    (s?.kind === 'brief' ? '' : '<label data-only="run"' + (brief ? ' hidden' : '') + '>What the agent should do<textarea name="goal" rows="3" maxlength="4000">' + esc(s?.goal) + '</textarea></label>') +
    '<label><span data-only="brief"' + (brief ? '' : ' hidden') + '>Where the agent should also look, such as chat rooms or tickets, and what matters to you (optional)</span>' +
    '<span data-only="run"' + (brief ? ' hidden' : '') + '>Anything else it should know (optional)</span><textarea name="note" rows="3" maxlength="4000">' + esc(s?.note) + '</textarea></label>' +
    '<div class="fields"><label>How often<select name="every">' + options(known, every) + '</select></label>' +
    '<label data-daily' + (every ? ' hidden' : '') + '>At<input type="time" name="at" value="' + esc(s?.times.at ?? '08:30') + '" required></label>' +
    '<label>If it is late<select name="if_missed">' + options({ run: 'Run it anyway, until halfway to the next', skip: 'Skip it after 15 minutes' }, s?.if_missed) + '</select></label>' +
    '<label>Agent runs on<select name="worker">' + options({ '': 'Default', ...Object.fromEntries(state.workers.map(w => [w.name, w.name])) }, s?.worker) + '</select></label></div>' +
    '<p class="uncertainty" data-access hidden></p>' +
    '<fieldset class="days" data-daily' + (every ? ' hidden' : '') + '><legend class="unseen">Days</legend>' +
    Object.entries(DAYS).map(([d, label]) => '<label><input type="checkbox" name="days" value="' + d + '"' + (daily.includes(d) ? ' checked' : '') + '> ' + label + '</label>').join('') + '</fieldset>' +
    (s?.kind === 'brief' ? '' : '<label data-only="run"' + (brief ? ' hidden' : '') + '><input type="checkbox" name="repeatable"' + (s?.repeatable ? ' checked' : '') + '> Doing this twice does no harm</label>') +
    '<button type="submit">' + (s ? 'Save' : 'Add') + '</button></form>';
}

const ALL = '*';

/** Show only the fields that the choices above them call for. */
function fit(formElement) {
  const { every, kind, worker } = formElement.elements;
  const doing = kind?.value ?? state.schedules.find(s => s.id === formElement.dataset.form)?.kind;
  const does = state.workers.find(w => w.name === (worker.value || state.defaults[doing]));
  const warning = formElement.querySelector('[data-access]');
  warning.hidden = doing !== 'brief' || !does || does.access === 'read';
  warning.textContent = !does ? '' : does.access === 'edit' ? does.name + ' can change files. A brief reads what other people wrote, so a worker that can only read is safer.'
    : 'The app does not know what ' + does.name + ' may change. A brief reads what other people wrote, so a worker that can only read is safer.';
  for (const e of formElement.querySelectorAll('[data-daily]')) e.hidden = Boolean(every.value);
  if (!kind) return;
  for (const e of formElement.querySelectorAll('[data-only]')) e.hidden = e.dataset.only !== kind.value;
  formElement.elements.goal.required = kind.value === 'run';
  const { project } = formElement.elements;
  const free = kind.value === 'run' ? state.projects : state.projects.filter(p => !state.schedules.some(s => s.kind === 'brief' && s.project === p.id));
  const choices = { ...(kind.value === 'brief' && free.length > 1 ? { [ALL]: 'Every project without one (' + free.length + ')' } : {}), ...Object.fromEntries(free.map(p => [p.id, p.title])) };
  const chosen = project.options.length ? project.value : Object.keys(choices)[0];
  const offered = JSON.stringify([choices, chosen in choices]);
  if (project.dataset.offered !== offered) {
    // A choice that is gone is never replaced by another one, which could mean every project.
    const gone = state.projects.find(p => p.id === chosen);
    project.innerHTML = (chosen in choices ? '' : '<option value="" selected disabled>' + (gone ? esc(gone.title) + ' already has a brief' : 'Choose a project') + '</option>') + options(choices, chosen);
    project.dataset.offered = offered;
  }
  formElement.querySelector('[type=submit]').disabled = !free.length;
}

// What is typed into a form survives a reload.
const DRAFTS = 'drafts:' + PATH;
const drafts = JSON.parse(sessionStorage.getItem(DRAFTS) || '{}');
const saveDrafts = () => sessionStorage.setItem(DRAFTS, JSON.stringify(drafts));
const restored = new WeakSet();
function restore() {
  for (const f of document.querySelectorAll('form[data-form]')) {
    if (!restored.has(f)) {
      restored.add(f);
      const draft = drafts[f.dataset.form];
      if (draft) {
        if (f.elements.kind) f.elements.kind.value = draft.kind[0];
        fit(f);
        for (const field of f.elements) {
          if (field.type === 'checkbox') field.checked = Boolean(draft[field.name]?.includes(field.value));
          else if (field.name === 'project') field.value = draft.project?.[0] ?? '';
          else if (field.name && draft[field.name]) field.value = draft[field.name][0];
        }
        f.closest('details').open = true;
      }
    }
    fit(f);
  }
}
document.addEventListener('input', event => {
  const f = event.target.closest('form[data-form]');
  if (!f) return;
  fit(f);
  const data = new FormData(f);
  drafts[f.dataset.form] = Object.fromEntries([...new Set(data.keys())].map(k => [k, data.getAll(k)]));
  saveDrafts();
});

function read(f, kind) {
  const value = name => f.elements[name].value.trim();
  const every = Number(value('every'));
  const days = [...f.querySelectorAll('[name=days]:checked')].map(d => d.value);
  if (!every && !days.length) throw new Error('Choose at least one day.');
  return {
    times: every ? { every_minutes: every } : { at: value('at'), days }, note: value('note'), if_missed: value('if_missed'), worker: value('worker'),
    ...(kind === 'run' ? { goal: value('goal'), repeatable: f.elements.repeatable.checked } : {}),
  };
}

function render(asked = false) {
  const { schedules, live } = state;
  const missed = schedules.filter(s => s.missed).length;
  const troubled = schedules.filter(s => s.status === 'problem').length;
  const next = schedules.map(s => s.next).filter(Boolean).sort()[0];
  $('summary').innerHTML = !live ? 'The app is replaying a fixed time, so schedules do nothing.' : !schedules.length
    ? 'Nothing is scheduled. Agents can write a brief of each project every morning, or do something else at a set time.'
    : [troubled ? troubled + ' could not run.' : '', missed ? missed + ' missed the last time.' : '', next ? 'Next: ' + when(next) + '.' : 'Nothing runs next.',
      'They start while the app is open.'].filter(Boolean).join(' ');
  guarded(() => drawSteady($('schedules'), schedules.length ? '<div class="rows">' + schedules.map(row).join('') + '</div>' : '', restore), asked);
  if (!$('create').firstChild) $('create').innerHTML = form();
  $('new').hidden = !live;
  restore();
}

/** A link names the schedule to show, or #new, which may name a project. */
function reveal() {
  const [name, project] = decodeURIComponent(location.hash.slice(1)).split(':');
  if (name === 'new') {
    $('new').open = true;
    const field = $('create').querySelector('form').elements.project;
    if (project) {
      field.value = project;
      fit(field.form);
    }
    $('new').scrollIntoView({ block: 'nearest' });
  } else if (state.schedules.some(s => s.id === name)) {
    open.add(name);
    render(true);
    $(name).scrollIntoView({ block: 'nearest' });
  }
}

async function load() {
  state = await fetchJson(PATH);
  render();
  keepSeen(PATH, state);
}
const fail = error => tell(error.message, 'error');

const requests = new Map(); // The request ID of each press, until its answer arrives. So a press that is repeated does one thing.
async function send(key, button, job) {
  if (!requests.has(key)) requests.set(key, crypto.randomUUID());
  if (button) button.disabled = true;
  tell('');
  try {
    await job(requests.get(key));
    requests.delete(key);
    await load();
  } catch (error) {
    if (error.status && error.status < 500) requests.delete(key);
    fail(error);
  } finally {
    if (button) button.disabled = false;
    restore();
  }
}

$('schedules').addEventListener('click', event => {
  const button = event.target.closest('button');
  const id = button?.closest('.item')?.id;
  if (button && 'open' in button.dataset) {
    if (!open.delete(id)) open.add(id);
    render(true);
  } else if (button?.dataset.action) {
    const { action } = button.dataset;
    send(id + action, button, request => postJson(PATH + '/' + id + '/' + action, action === 'run_now' ? { request_id: request } : {}));
  }
});

document.addEventListener('submit', event => {
  const f = event.target.closest('form[data-form]');
  if (!f) return;
  event.preventDefault();
  const id = f.dataset.form;
  send('form ' + id, f.querySelector('[type=submit]'), async request => {
    if (id !== 'new') {
      const s = state.schedules.find(one => one.id === id);
      await postJson(PATH + '/' + id + '/change', { ...read(f, s.kind), title: f.elements.title.value.trim() });
      f.closest('details').open = false;
    } else {
      const kind = f.elements.kind.value;
      const wanted = f.elements.project.value === ALL ? [...f.elements.project.options].map(o => o.value).filter(v => v && v !== ALL) : [f.elements.project.value];
      const body = { ...read(f, kind), kind };
      for (const project of wanted) await postJson(PATH, { ...body, project, request_id: (request + '-' + project).slice(0, 100) });
      f.reset();
      $('new').open = false;
    }
    delete drafts[id];
    saveDrafts();
  });
});

window.addEventListener('hashchange', reveal);
state = lastSeen(PATH);
if (state) render();
load().then(reveal).catch(readFailed);

// Many small changes arrive together, so load at most once a second.
let waiting;
const reload = () => {
  waiting ??= setTimeout(() => {
    waiting = undefined;
    load().then(readWorked, readFailed);
  }, 1000);
};
for (const topic of ['schedules', 'runs']) subscribe(topic, { message: reload, missed: reload });
setInterval(reload, 60000); // "Tomorrow" becomes today without any news.
