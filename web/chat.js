import { $, esc, fetchJson, guardPresses, morph, postJson, subscribe, toast } from './common.js';
import { toHtml } from './chat-text.js';

const chat = new URLSearchParams(location.search).get('chat') || 'main';
const path = '/api/chat/chats/' + encodeURIComponent(chat);
const draftKey = 'chat-draft:' + chat;
const TOOL_NAMES = {
  overview: 'Read the overview',
  project: 'Read a project',
  merge_order: 'Read the merge order',
  inbox: 'Read the inbox',
  list_runs: 'Read the runs',
  list_goals: 'Read the goals',
  act_on_card: 'Suggest what to do with a card',
  set_goal: 'Suggest a goal',
  act_on_goal: 'Act on a goal',
  get_run: 'Read a run',
  start_run: 'Start a run',
  act_on_run: 'Act on a run',
  remember: 'Save a note',
  suggest_direction: 'Suggest a direction',
};

let summary = { chats: [], directions: {}, projects: [], proposals: [], link_hosts: [] };
let messages = [];
let turns = []; // Answers being written, with their text so far. Work left in the background may report at the same time.
// Every message has an entry of its own, so tabs with the same chat cannot drop each other's.
const UNSENT = 'chat-message:';
let unsent = readUnsent(); // Kept until the server has them.

// Loading. Pieces that arrive during a load are kept by position, so none is lost or doubled.

let loading = null;
let loadAgain = false;

function loadConversation() {
  if (loading) {
    loadAgain = true;
    return loading;
  }
  loading = fetchJson(path)
    .then(view => {
      messages = view.messages;
      const before = turns;
      turns = [];
      for (const next of [view.report, view.turn].filter(Boolean)) {
        const known = before.find(t => t.id === next.id);
        setTurn(next, known && known.text.length > next.text.length ? known.text : next.text);
      }
      for (const u of unsent.filter(u => messages.some(m => m.id === u.id))) forget(u);
      showProblem('');
      renderMessages();
      opened = true;
    })
    .catch(error => showProblem(error.message))
    .finally(() => {
      loading = null;
      if (loadAgain) {
        loadAgain = false;
        loadConversation();
      }
    });
  return loading;
}

let asks = 0;
let newest = 0;

async function loadSummary() {
  const ask = ++asks;
  try {
    const next = await fetchJson('/api/chat');
    if (ask < newest) return; // A later one was faster.
    newest = ask;
    summary = next;
  } catch (error) {
    showProblem(error.message);
    return;
  }
  if (!summary.provider) showProblem('Name a provider under "chat" in the configuration file to start. docs/CHAT.md explains how.');
  $('send').disabled = !summary.provider;
  renderTitle();
  renderDirections();
  renderProposals();
  if (opened) renderMessages(); // They may have been drawn before it was known which links are allowed.
}

function setTurn(next, text) {
  next = { ...next, text, started: performance.now() - next.elapsed_ms };
  const place = turns.findIndex(t => t.id === next.id);
  if (place < 0) turns.push(next);
  else turns[place] = next;
}

/** Text so long that the browser cannot keep it is still sent. It is only lost if the page closes first. */
function store(key, text) {
  try {
    localStorage.setItem(key, text);
  } catch (error) {
    console.error(error);
  }
}

function readUnsent() {
  const old = 'chat-unsent:' + chat; // Earlier versions kept one list for the chat.
  for (const { id, text } of JSON.parse(localStorage.getItem(old) || '[]')) store(UNSENT + id, JSON.stringify({ chat, id, text, at: Date.now() }));
  localStorage.removeItem(old);
  return Object.keys(localStorage)
    .filter(key => key.startsWith(UNSENT))
    .map(key => JSON.parse(localStorage.getItem(key)))
    .filter(u => u.chat === chat)
    .sort((a, b) => a.at - b.at)
    .map(u => ({ ...u, elsewhere: true }));
}

/** Only one tab at a time may send a message or take it back. The browser lets go when a tab closes. */
const alone = (message, action) => navigator.locks.request(UNSENT + message.id, action);

// Another tab may still be sending these. Once none is, they did not get through.
for (const u of unsent) {
  alone(u, () => {
    u.elsewhere = false;
    if (!localStorage.getItem(UNSENT + u.id)) forget(u);
    else u.error = 'sending it did not finish.';
    renderMessages();
  });
}

function forget(message) {
  unsent = unsent.filter(u => u.id !== message.id);
  localStorage.removeItem(UNSENT + message.id);
}

window.addEventListener('storage', event => {
  if (!event.key?.startsWith(UNSENT) || event.newValue !== null) return;
  const gone = unsent.find(u => UNSENT + u.id === event.key && (u.error || u.elsewhere)); // Sent or taken back in another tab.
  if (!gone) return;
  forget(gone);
  renderMessages();
});

function onMessage(data) {
  if (data.type === 'state') return void loadSummary();
  if (data.type === 'finished' || (data.type === 'message' && data.id)) refreshChats();
  if (data.chat !== chat) return;
  if (data.type === 'text') addText(data);
  else if (data.type === 'turn') {
    setTurn(data.turn, turns.find(t => t.id === data.turn.id)?.text || '');
    renderMessages();
  } else loadConversation();
}

function addText({ id, offset, text }) {
  const turn = turns.find(t => t.id === id);
  if (!turn || offset > turn.text.length) return void loadConversation();
  const known = turn.text.length - offset;
  if (known >= text.length) return;
  turn.text += text.slice(known);
  scheduleTurns();
}

let chatsTimer;
function refreshChats() {
  clearTimeout(chatsTimer);
  chatsTimer = setTimeout(loadSummary, 200);
}

// Conversation

const seconds = ms => (ms < 100 ? 'under 0.1' : ms < 9950 ? (ms / 1000).toFixed(1) : Math.round(ms / 1000)) + ' s';
const time = at => new Date(at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

// The conversation may be followed by other parts of the page, so its own end counts, not the page's.
const belowView = () => document.querySelector('.conversation').getBoundingClientRect().bottom - innerHeight;

const guarded = guardPresses($('proposals'), () => toast('The page changed just before you pressed. Nothing was done.'));
let opened = false; // The first load starts at the newest message.
const keepAtEnd = change => guarded(() => {
  const follow = !opened || belowView() < 80;
  change();
  if (follow) scrollBy(0, Math.max(0, belowView()));
});

const isWaiting = m => m.status === 'waiting';
const drawn = new Map(); // message ID -> [what it depends on, its HTML]. Old messages do not change, so they are written once.

function rowOnce(m) {
  const about = JSON.stringify([m, summary.link_hosts, messages.some(r => r.reply_to?.includes(m.id))]);
  if (drawn.get(m.id)?.[0] !== about) drawn.set(m.id, [about, row(m)]);
  return drawn.get(m.id)[1];
}

function renderMessages() {
  keepAtEnd(() => {
    const rows = messages.filter(m => !isWaiting(m)).map(rowOnce);
    const later = [...messages.filter(isWaiting).map(rowOnce), ...unsent.map(unsentRow)];
    const empty = rows.length || turns.length || later.length ? '' : '<p class="subtle empty">Ask what needs you today, or say what should get done.</p>';
    morph($('messages'), rows.join('') + empty + turns.map(liveRow).join('') + later.join(''));
  });
  $('stop').hidden = !turns.length;
  $('stop').disabled = turns.every(t => t.stopping);
  showStatus();
}

function row(m) {
  if (m.role === 'person') {
    const replied = messages.some(r => r.reply_to?.includes(m.id));
    const note = {
      waiting: 'Goes in when the current answer ends.',
      unanswered:
        (replied ? '' : 'No answer was saved. Some work may have started. ') +
        '<button type="button" data-retry="' + esc(m.id) + '">Send again</button>',
    }[m.status];
    return '<article class="person" data-key="' + esc(m.id) + '"><div class="body">' + esc(m.text) + '</div>' + (note ? '<p class="note">' + note + '</p>' : '') + '</article>';
  }
  const ending = { stopped: 'Stopped. ', failed: 'This answer failed. ', interrupted: 'Cut off when the command center closed. ' }[m.status] || '';
  const error = ending || m.error ? '<p class="note">' + ending + esc(m.error || '') + '</p>' : '';
  return '<article class="assistant" data-key="' + esc(m.id) + '">' + tools(m.tools) + '<div class="body">' + toHtml(m.text, summary.link_hosts) + '</div>' +
    error + '<p class="meta" title="' + esc(time(m.at) + timing(m.timing)) + '">' + esc(time(m.at) + (isSlow(m.timing) ? timing(m.timing) : '')) + '</p></article>';
}

const unsentRow = u =>
  '<article class="person" data-key="' + esc(u.id) + '"><div class="body">' + esc(u.text) + '</div><p class="note">' +
  (u.error
    ? 'Not sent: ' + esc(u.error) + (u.refused ? '' : ' <button type="button" data-resend="' + esc(u.id) + '">Try again</button>') +
      ' <button type="button" data-edit="' + esc(u.id) + '">Edit</button>'
    : 'Sending') +
  '</p></article>';

const isSlow = t => t && (t.first_ms ?? t.total_ms) > 5000; // Otherwise the time it took is only shown on hover.
function timing(t) {
  if (!t) return '';
  const first = t.first_ms === null ? '' : ' · first output in ' + seconds(t.first_ms);
  const start = !t.warm && t.ready_ms !== null ? ', ' + seconds(t.ready_ms) + ' of it starting up' : '';
  return first + (first && start) + ' · ' + seconds(t.total_ms) + ' in total';
}

function tools(list) {
  if (!list?.length) return '';
  const items = list.map(t => {
    const state = { running: ' …', failed: ' (failed)', unknown: ' (not finished)' }[t.status] || '';
    return '<li>' + esc(TOOL_NAMES[t.name] || t.name) + (t.detail ? ': <span class="detail">' + esc(t.detail) + '</span>' : '') + state + '</li>';
  });
  if (list.length <= 2) return '<ul class="tools">' + items.join('') + '</ul>';
  return '<details class="tools"><summary>' + list.length + ' steps, latest: ' +
    esc(TOOL_NAMES[list.at(-1).name] || list.at(-1).name) + '</summary><ul>' + items.join('') + '</ul></details>';
}

const liveRow = turn =>
  '<article class="assistant live" data-key="' + esc(turn.id) + '">' + tools(turn.tools) + '<div class="body">' + toHtml(turn.text, summary.link_hosts) + '</div>' +
  (turn.notice ? '<p class="note">' + esc(turn.notice) + '</p>' : '') + '</article>';

/** At most once a frame, and only the answer being written, so a long conversation does not slow it down. */
let turnFrame = 0;
function scheduleTurns() {
  turnFrame ||= requestAnimationFrame(() => {
    turnFrame = 0;
    const boxes = turns.map(t => document.querySelector('.live[data-key="' + CSS.escape(t.id) + '"]'));
    if (!boxes.every(Boolean)) return void renderMessages();
    keepAtEnd(() => {
      const parsed = document.createElement('template');
      turns.forEach((turn, i) => {
        parsed.innerHTML = liveRow(turn);
        morph(boxes[i], parsed.content.firstChild.innerHTML);
      });
    });
  });
}

let wasAnswering = false;
function showStatus() {
  const turn = turns.at(-1);
  if (turn) {
    const spent = seconds(performance.now() - turn.started);
    $('status').textContent = turn.stopping ? 'Stopping' : (turn.text || turn.tools.length ? 'Answering, ' : 'Waiting for the first words, ') + spent;
  } else if (wasAnswering) $('status').textContent = 'Answer ready';
  wasAnswering = Boolean(turn);
}
// A screen reader must not read a clock aloud, so only the words outside a turn are announced.
setInterval(() => {
  $('status').setAttribute('aria-live', turns.length ? 'off' : 'polite');
  if (turns.length) showStatus();
}, 200);

function showProblem(text) {
  if (!text && !summary.provider && $('problem').textContent) return;
  $('problem').hidden = !text;
  $('problem').textContent = text;
}

// Sending

async function send(message) {
  message.error = '';
  store(UNSENT + message.id, JSON.stringify({ chat, id: message.id, text: message.text, at: message.at }));
  renderMessages();
  try {
    await alone(message, async () => {
      await postJson(path + '/messages', { id: message.id, text: message.text });
      localStorage.removeItem(UNSENT + message.id);
    });
    await loadConversation();
  } catch (error) {
    message.error = error.status ? error.message : 'the app did not answer.'; // The ID stays the same, so trying again cannot send it twice.
    message.refused = error.status === 400; // Trying again would not help.
    renderMessages();
  }
}

/** Move a message that was not sent back to where it was written. It gets a new ID there, so the app must not have the old one. */
async function takeBack(message) {
  const isMine = await alone(message, async () => {
    if (!message.refused && (await fetchJson(path)).messages.some(m => m.id === message.id)) return false;
    if (!unsent.includes(message) || !message.error) return false; // Another press or tab was faster.
    forget(message);
    return true;
  });
  if (!isMine) return loadConversation();
  $('text').value = [message.text, $('text').value].filter(t => t.trim()).join('\n\n');
  store(draftKey, $('text').value);
  fitText();
  renderMessages();
  $('text').focus();
}

$('composer').addEventListener('submit', event => {
  event.preventDefault();
  const text = $('text').value;
  if (!text.trim() || $('send').disabled) return;
  const message = { id: crypto.randomUUID(), text, at: Date.now() };
  unsent.push(message);
  $('text').value = '';
  localStorage.removeItem(draftKey);
  fitText();
  send(message);
  scrollBy(0, Math.max(0, belowView()));
});

$('text').addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  $('composer').requestSubmit();
});

$('text').addEventListener('input', () => {
  store(draftKey, $('text').value);
  fitText();
});

function fitText() {
  $('text').rows = Math.min(12, Math.max(2, $('text').value.split('\n').length));
}

const attempt = action => action().catch(error => showProblem(error.message));

$('stop').addEventListener('click', () => {
  for (const turn of turns) {
    turn.stopping = true;
    attempt(() => postJson(path + '/stop', { turn: turn.id }));
  }
  $('stop').disabled = true;
  showStatus();
});

$('messages').addEventListener('click', event => {
  const { retry, resend, edit } = event.target.dataset;
  if (retry) {
    event.target.disabled = true;
    attempt(() => postJson(path + '/retry', { id: retry })).then(loadConversation);
  }
  if (resend) send(unsent.find(u => u.id === resend));
  if (edit) attempt(() => takeBack(unsent.find(u => u.id === edit)));
});

// The side panel lists the chats.

function renderTitle() {
  const known = summary.chats.find(c => c.id === chat);
  $('chat-title').textContent = chat === 'main' ? 'Main chat' : known?.title ?? 'New chat';
}

$('new').addEventListener('click', () => location.assign('/chat?chat=' + crypto.randomUUID()));

const SHOWN = 'chat-directions-shown';
function showDirections(shown) {
  $('directions-panel').hidden = !shown;
  $('show-directions').setAttribute('aria-expanded', shown);
  localStorage.setItem(SHOWN, shown ? '1' : '');
}
$('show-directions').addEventListener('click', () => showDirections($('directions-panel').hidden));
if (localStorage.getItem(SHOWN)) showDirections(true);

// Proposals

function renderProposals() {
  const open = summary.proposals.filter(p => p.status === 'waiting' || p.status === 'approved');
  const recent = summary.proposals.filter(p => p.status === 'done' || p.status === 'failed').slice(-2);
  keepAtEnd(() => {
    morph($('proposals'), [
      ...recent.map(p => '<p class="note" data-key="' + esc(p.id) + '">' + esc(p.summary) + ': ' + esc(p.status === 'failed' ? 'failed. ' + p.result : p.result) + '</p>'),
      ...open.map(proposal),
    ].join(''));
  });
}

function proposal(p) {
  const cut = p.status === 'approved';
  const readable = (label, text) => (label === 'Comes back' ? new Date(text).toLocaleString([], { dateStyle: 'medium', timeStyle: 'long' }) : text);
  const details = p.details
    .map(([label, text]) => '<p class="subtle">' + esc(label) + '</p><div class="body">' + esc(readable(label, text)) + '</div>')
    .join('');
  const button = (answer, label) => '<button type="button" data-proposal="' + esc(p.id) + '" data-answer="' + answer + '">' + label + '</button>';
  return '<article class="proposal" data-key="' + esc(p.id) + '"><p><strong>' + esc(p.summary) + '</strong></p><p class="subtle">' +
    (p.project === summary.everything ? 'All projects' : esc(p.project)) +
    (cut ? ' · You approved this, but the result is not known. Finishing it cannot do it twice.' : '') + '</p>' + details +
    '<div class="buttons">' + button('approved', cut ? 'Finish' : 'Approve') + (cut ? '' : button('declined', 'Decline')) + '</div></article>';
}

$('proposals').addEventListener('click', event => {
  const { proposal: id, answer } = event.target.dataset;
  if (!id) return;
  for (const b of event.target.parentElement.children) b.disabled = true;
  attempt(() => postJson('/api/chat/proposals/' + encodeURIComponent(id), { answer })).then(loadSummary);
});

// Direction and limits

// What the person changed and has not saved: project -> { base, values, notes, problem }. base is the saved direction they
// started from. The app refuses a save that is based on an older one, so an old tab cannot undo newer limits.
const DRAFTS = 'direction-drafts';
const LABELS = { aim: 'Aim', guardrails: 'Guardrails', start_runs: 'Starting agent runs' };
const MODES = { inherit: 'Same as all projects', ask: 'Ask me each time', allowed: 'Start without asking' };
const drafts = JSON.parse(sessionStorage.getItem(DRAFTS) || '{}');
const keepDrafts = () => sessionStorage.setItem(DRAFTS, JSON.stringify(drafts));
const saving = new Set();
const modes = id => (id === summary.everything ? { ...MODES, inherit: 'Not set, so ask me' } : MODES);

function saved(id) {
  const d = summary.directions[id];
  const lines = text => (text ?? '').replace(/\r\n?/g, '\n'); // As a text field gives it back.
  return { version: d?.version ?? 0, aim: lines(d?.aim), guardrails: lines(d?.guardrails), start_runs: d?.start_runs ?? 'inherit' };
}

/** The saved direction changed while the person was writing. Show it wherever they changed nothing themselves. */
function catchUp(draft, now) {
  for (const name of Object.keys(LABELS)) {
    if (now[name] === draft.base[name]) continue;
    if (!(name in draft.values)) draft.notes[name] = 'taken';
    else if (draft.values[name].trim() !== now[name]) draft.notes[name] = 'both';
    else {
      delete draft.values[name];
      delete draft.notes[name];
    }
  }
  draft.base = now;
}

function dropIfSame(id) {
  if (drafts[id] && !Object.keys(drafts[id].values).length) delete drafts[id];
  keepDrafts();
}

function directionNotes(id, draft) {
  if (!draft) return '';
  const named = kind => Object.keys(LABELS).filter(name => draft.notes[name] === kind);
  const said = name => (name === 'start_runs' ? modes(id)[draft.base[name]] : draft.base[name]);
  const taken = named('taken').map(name => LABELS[name]).join(' and ');
  return [
    draft.problem && esc(draft.problem),
    taken && esc(taken) + ' changed elsewhere while you were writing. The new version is shown here.',
    ...named('both').map(name => esc(LABELS[name]) + ' also changed elsewhere, ' +
      (said(name) ? 'to: “' + esc(said(name)) + '”.' : 'and is now empty.') + ' Saving replaces that with yours.'),
  ].filter(Boolean).map(note => '<p class="note">' + note + '</p>').join('');
}

const guardedDirections = guardPresses($('directions'), () => toast('The page changed just before you pressed. Nothing was done.'));

/** asked: the person's own typing or press changed it, so they expect buttons to move. */
function renderDirections(asked = false) {
  const rows = [{ id: summary.everything, title: 'All projects' }, ...summary.projects.map(p => ({ id: p.id, title: p.id }))];
  for (const { id } of rows) {
    const now = saved(id);
    if (!drafts[id] || saving.has(id) || drafts[id].base.version === now.version) continue;
    catchUp(drafts[id], now);
    dropIfSame(id);
  }
  guardedDirections(() => {
    morph($('directions'), rows.map(({ id, title }) => {
      const { aim } = saved(id);
      const draft = drafts[id];
      return '<details data-key="' + esc(id) + '" data-direction="' + esc(id) + '"><summary>' + esc(title) + (aim ? ': <span class="subtle">' + esc(aim) + '</span>' : '') +
        (draft ? ' <strong>Not saved</strong>' : '') + '</summary><form>' +
        '<label>Aim<textarea name="aim" rows="3"></textarea></label>' +
        '<label>Guardrails<textarea name="guardrails" rows="3" placeholder="For example: ask before touching the shared library"></textarea></label>' +
        '<label>Starting agent runs<select name="start_runs">' +
        Object.entries(modes(id)).map(([value, label]) => '<option value="' + value + '">' + label + '</option>').join('') + '</select></label>' +
        '<div role="status">' + directionNotes(id, draft) + '</div>' +
        '<div class="buttons">' + (draft ? '<button type="button" data-discard>Discard changes</button>' : '') + '<button type="submit">Save</button></div></form></details>';
    }).join(''));
    for (const { id } of rows) {
      const { elements } = document.querySelector('[data-direction="' + CSS.escape(id) + '"] form');
      const shown = { ...(drafts[id]?.base ?? saved(id)), ...drafts[id]?.values };
      for (const name of Object.keys(LABELS)) if (elements[name].value !== shown[name]) elements[name].value = shown[name];
    }
  }, asked);
}

const directionOf = element => element.closest('[data-direction]').dataset.direction;

$('directions').addEventListener('input', ({ target }) => {
  const id = directionOf(target);
  const draft = (drafts[id] ??= { base: saved(id), values: {}, notes: {} });
  const same = target.value === draft.base[target.name];
  if (same && !saving.has(id)) delete draft.values[target.name];
  else draft.values[target.name] = target.value; // During a save the base is about to change, so going back to it is a change too.
  if (same || draft.notes[target.name] === 'taken') delete draft.notes[target.name];
  dropIfSame(id);
  renderDirections(true);
});

$('directions').addEventListener('click', ({ target }) => {
  if (target.dataset.discard === undefined) return;
  if (saving.has(directionOf(target))) return void toast('This is being saved already');
  delete drafts[directionOf(target)];
  keepDrafts();
  renderDirections(true);
});

$('directions').addEventListener('submit', async event => {
  event.preventDefault();
  const id = directionOf(event.target);
  const draft = drafts[id];
  if (saving.has(id)) return;
  if (!draft) return void toast('Nothing was changed');
  const sent = { ...draft.values };
  let done = false;
  let refused = false;
  saving.add(id);
  draft.problem = '';
  try {
    summary.directions[id] = await postJson('/api/chat/directions', { project: id, seen: draft.base.version, ...sent });
    done = true;
    draft.base = saved(id);
    draft.notes = {};
    // What was changed again while this was being saved is still to be saved.
    for (const name of Object.keys(draft.values)) if ([sent[name], draft.base[name]].includes(draft.values[name])) delete draft.values[name];
  } catch (error) {
    draft.problem = error.message;
    refused = Boolean(error.status);
  }
  await loadSummary();
  saving.delete(id);
  if (saved(id).version !== draft.base.version) catchUp(draft, saved(id)); // First, or a choice would be compared with an old value.
  if (refused) for (const name of Object.keys(draft.values)) if (draft.values[name] === draft.base[name]) delete draft.values[name];
  dropIfSame(id);
  renderDirections();
  if (done && drafts[id]) toast('Saved, except what you changed since');
  else if (done || !drafts[id]) toast('Saved');
});

$('text').value = localStorage.getItem(draftKey) || '';
fitText();
$('text').focus();
// A question from the search box. It is taken out first, so a reload cannot ask it again.
const asked = JSON.parse(sessionStorage.getItem('chat-ask') || 'null');
if (asked?.chat === chat) {
  sessionStorage.removeItem('chat-ask');
  const message = { id: asked.id, text: asked.text, at: Date.now() };
  unsent.push(message);
  send(message);
}
subscribe('chat', {
  message: onMessage,
  missed: () => {
    loadSummary();
    loadConversation();
  },
});
subscribe('changed', { message: data => data.what === 'store' && refreshChats() });
