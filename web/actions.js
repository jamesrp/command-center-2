// The buttons under each card. Today draws the cards; this file draws and sends what the person decides.
import { $, esc, postJson, toast } from './common.js';

const LABELS = {
  retry: 'Send again', answer: 'Answer', done: 'Done', defer: 'Later', not_mine: 'Not mine', hand_off: 'Hand off',
  start_agent: 'Start an agent', undo: 'Undo',
};
const JUST_CHANGED = 700; // Milliseconds in which a press was probably meant for what was there before.
const AT_ONCE = new Set(['retry', 'done', 'not_mine', 'undo']); // No form: each can be undone or repeated safely.
const RUN_STATUS = {
  queued: 'is about to start', running: 'is working on this', waiting_for_person: 'is waiting for your answer', lost: 'cannot be reached',
  stopped: 'was stopped', succeeded: 'finished', failed: 'failed',
};

let cards = {};
let replayedNow = null; // A replay has its own time, and the server compares with that.
// What the person is writing, by card. It outlives every redraw of the page.
const forms = new Map();
const drafts = new Map(Object.entries(JSON.parse(sessionStorage.getItem('card-drafts') || '{}'))); // card -> action -> fields
const messages = new Map();
const busy = new Set();
const pending = new Map(); // What was sent without an answer from the app, by card: { id, action, title, seen }.
const changed = new Map(); // When each card last changed on screen.
const filled = new WeakSet(); // Forms that already hold what the person wrote.
let movedAt = 0; // When another card came under the pointer.
let passedAt = 0; // When the keyboard's place passed to another card.
let refusedAt = 0;

// What the card said when each draft was begun, so that old words are never sent for a new question.
const draftSeen = new Map(Object.entries(JSON.parse(sessionStorage.getItem('card-drafts-seen') || '{}')));

function saveDrafts() {
  sessionStorage.setItem('card-drafts', JSON.stringify(Object.fromEntries(drafts)));
  sessionStorage.setItem('card-drafts-seen', JSON.stringify(Object.fromEntries(draftSeen)));
}

/** Drop what was written for one action. Words for another action of the card stay. */
function forget(cardId, action) {
  if (forms.get(cardId)?.action === action) forms.delete(cardId);
  for (const kept of [drafts, draftSeen]) {
    const { [action]: _, ...others } = kept.get(cardId) ?? {};
    if (Object.keys(others).length) kept.set(cardId, others);
    else kept.delete(cardId);
  }
  saveDrafts();
}

const wordsOf = values => Object.values(values).filter(v => v?.trim()).join(' · ');
const draftWords = cardId => Object.values(drafts.get(cardId) ?? {}).map(wordsOf).filter(Boolean).join(' · ');

// Going back can show this page as it was left, without what was typed on the review packet since.
window.addEventListener('pageshow', event => {
  if (!event.persisted) return;
  drafts.clear();
  for (const [cardId, saved] of Object.entries(JSON.parse(sessionStorage.getItem('card-drafts') || '{}'))) drafts.set(cardId, saved);
});

// What the person saw: the evidence, and the decision that stood.
const seen = card => ({ evidence_key: card.evidence_key, decision: card.decision?.key });
const same = (a, b) => a.evidence_key === b.evidence_key && a.decision === b.decision;

const newId = () => 'web-' + crypto.randomUUID();

/** The card has something the person must be able to see: a form they opened, or a message about what they pressed. */
export const isInUse = cardId => forms.has(cardId) || messages.has(cardId);

/** Close the form and the message. What was written stays for the next time. */
export function putAway(cardId) {
  forms.delete(cardId);
  messages.delete(cardId);
}

/** The card under the pointer, or the one with the keyboard's place, is no longer the one that was there. */
export function cardsMoved({ pointer, keyboard }) {
  if (pointer) movedAt = Date.now();
  if (keyboard) passedAt = Date.now();
}

const REFUSED_PAUSE = 3000;
/** Someone whose press was refused may be typing an answer into a field that is not there. */
export const lettersMeanWords = () => Date.now() - refusedAt < REFUSED_PAUSE;

/** Why a press on this card now was probably meant for something else, or ''. */
export function tooSoon(cardId, by) {
  const now = Date.now();
  if (now - (changed.get(cardId) || 0) < JUST_CHANGED) return 'card changed';
  return now - (by === 'pointer' ? movedAt : by === 'keyboard' ? passedAt : 0) < JUST_CHANGED ? 'list moved' : '';
}

/** What was decided, or why the card is back. */
export function decisionNote(card) {
  const lines = [];
  if (card.earlier) lines.push(card.earlier.text + ' (' + card.earlier.ago + '). ' + card.earlier.returned_because);
  if (card.decision) {
    const d = card.decision;
    lines.push(d.text + ' (' + d.ago + ').' + (d.until ? ' It comes back ' + when(d.until) + '.' : ''));
    if (d.note) lines.push('Your note: ' + d.note);
    if (d.reminder) lines.push(d.reminder);
    lines.push(...(d.shared ?? []).map(reachedText));
  }
  for (const run of card.runs || []) lines.push('An agent ' + (RUN_STATUS[run.status] || run.status) + ': ' + (run.summary || run.detail || run.goal));
  if (!lines.length) return '';
  const packet = card.decision?.has_packet ? ' <a href="' + packetPage(card.id) + '">The packet you handed over</a>' : '';
  return '<div class="decision">' + lines.map(line => '<p>' + esc(line) + '</p>').join('') + packet + '</div>';
}

const agentName = s => 'the agent “' + (s.agent === true ? s.title : s.agent) + '”' + (s.where ? ' on ' + s.where : '');

/** What became of the same answer on another card. */
function reachedText(s) {
  if (!s.agent) return 'It also settled “' + s.title + '”.';
  const name = agentName(s);
  return {
    arrived: 'It arrived at ' + name + '.',
    on_its_way: 'It is on its way to ' + name + '.',
    cut_off: 'It is not known yet whether it has reached ' + name + ', because the last check of that machine failed. The app keeps trying.',
    held: 'It has not reached ' + name + ' yet, because the last check of that machine failed. The app passes it on when the machine is back.',
    sent: 'It was meant for ' + name + ', but nothing shows that it was read.',
    refused: 'It was not accepted by ' + name + '. That card says why, and can send it again.',
    differs: 'Another answer went to ' + name + ': “' + s.answer + '”.',
    earlier: name[0].toUpperCase() + name.slice(1) + ' still works with an earlier answer: “' + s.answer + '”.',
    unknown: 'It is not known whether it arrived at ' + name + '. That card can send it again.',
  }[s.state];
}

/** The other questions that this answer goes to: those linked to it, and those the person ticked. */
const partners = (card, form) => (card.same_question ?? []).filter(s => s.linked || form.also?.[s.card] === s.evidence_key);

/** Who else gets this answer. A question that only reads alike gets it if the person says so. */
function alsoHtml(card) {
  return (card.same_question ?? []).map(s => {
    const key = ' data-key="' + esc('also ' + s.card + ' ' + s.evidence_key) + '"';
    if (s.linked) return '<p' + key + ' class="also">' + esc(s.agent ? 'Also goes to ' + agentName(s) + ', which waits for this decision.' : 'Also settles “' + s.question + '”.') + '</p>';
    return '<label' + key + ' class="also"><input type="checkbox" data-also="' + esc(s.card) + '"><span>' +
      esc(s.agent ? 'Give the same answer to ' + agentName(s) + from(s) + '. It asks: ' : 'This also settles' + from(s) + ': ') + '<q>' + esc(s.question) + '</q></span></label>';
  }).join('');
}

/** Answers that were given to a question much like this one.
 *
 * An agent's answer cannot be taken back. One from another project may not fit, and one that is too long is not shown in full.
 * So a press only writes those into the field, to be read and sent from there.
 */
const givenHtml = card => (card.answered_before?.length ? '<div class="presets">' + card.answered_before.map(a => {
  const toRead = a.project || short(a.answer) !== a.answer || short(a.question) !== a.question;
  return '<button type="button" data-' + (toRead ? 'fill' : 'choice') + '="' + esc(a.answer) + '">' +
    esc((toRead ? 'Write' : 'Use') + ' “' + short(a.answer) + '”, your answer to “' + short(a.question) + '”' + from(a) + (toRead ? ', into the field below' : '')) + '</button>';
}).join('') + '</div>' : '');
const from = other => (other.project ? ' in the project ' + other.project : '');
const short = text => (text.length > 120 ? text.slice(0, 119) + '…' : text);

function answerLabel(card, form) {
  const agents = partners(card, form).filter(s => s.agent).length + (card.kind === 'run' ? 1 : 0);
  return agents ? 'Save and send to ' + (agents === 1 ? 'the agent' : agents + ' agents') : 'Save answer';
}

const when = value => new Date(value).toLocaleString(undefined, { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const packetPage = id => '/packet?card=' + encodeURIComponent(id);

export function actionArea(card) {
  const form = forms.get(card.id);
  const message = messages.get(card.id);
  return (
    '<div class="actions" role="group" aria-label="' + esc('Actions for ' + card.title) + '">' + card.actions.map(a => actionButton(card, a)).join('') +
    '</div>' +
    (card.no_agent_yet ? '<p class="subtle">' + esc(card.no_agent_yet) + '</p>' : '') +
    (form ? drawForm(card, form) : '') +
    (message ? '<p class="action-message" role="alert">' + esc(message) + '</p>' : '')
  );
}

/** A busy button is not disabled, because that would lose the keyboard's place. A second press does nothing. */
export function actionButton(card, action, look = '') {
  return (
    '<button type="button" class="' + look + '" data-action="' + action + '" aria-expanded="' + (forms.get(card.id)?.action === action) + '"' +
    (busy.has(card.id) ? ' aria-disabled="true"' : '') + '>' + (action === 'start_agent' && card.details.answered ? 'Have an agent change something' : LABELS[action]) + '</button>'
  );
}

function drawForm(card, form) {
  const field = (name, label, control) => '<label>' + label + control.replace('$', 'data-field="' + name + '"') + '</label>';
  const area = '<textarea $ rows="3" maxlength="4000"></textarea>';
  if (!same(form.seen, seen(card))) {
    const written = wordsOf(form.values);
    return (
      '<div class="action-form" data-key="changed"><p class="uncertainty">' + (form.sent
        ? 'This card changed after you sent your words. Read it again before you send anything more.'
        : 'This card changed while you were writing, so nothing was sent. Read it again first.') + '</p>' +
      (written ? '<p>You wrote: ' + esc(written) + '</p>' : '') +
      '<div class="actions"><button type="button" data-accept>I read it. Continue</button><button type="button" data-cancel>Cancel</button></div></div>'
    );
  }
  const text = '<input $ type="text" maxlength="200">';
  const time = '<input $ type="datetime-local">';
  const body = {
    answer: () => {
      const choices = card.details.facts?.choices || [];
      return choices.length
        ? field('note', 'Anything to add (optional)', area) + '<div class="presets">' +
            choices.map(c => '<button type="button" data-choice="' + esc(c) + '">' + esc(c) + '</button>').join('') + '</div>'
        : givenHtml(card) + field('text', 'Your answer', area) + alsoHtml(card);
    },
    defer: () => '<div class="presets">' + presets().map(([label, at]) => '<button type="button" data-until="' + at.toISOString() + '">' + label + '</button>').join('') +
      '</div>' + field('until', 'Or bring it back at', time),
    hand_off: () => field('to', 'Who takes it', text) + field('note', 'Anything to add (optional)', area) + field('until', 'Remind me to check (optional)', time) +
      '<p><a href="' + packetPage(card.id) + '">Read or edit the review packet first</a></p>',
    start_agent: () => field('goal', card.details.answered ? 'What should change before ' + esc(card.details.answered.join(' and ')) + ' looks again' : 'What the agent should achieve', area) + field('context', 'Anything else it should know (optional)', area) +
      '<p class="subtle">It also gets what this card and its project say.</p>',
  }[form.action]();
  const send = { answer: answerLabel(card, form), defer: 'Put off', hand_off: 'Hand off', start_agent: 'Start the agent' }[form.action];
  return (
    '<form class="action-form" data-form="' + form.action + '" data-key="' + esc(form.action + ' ' + form.seen.evidence_key + ' ' + form.seen.decision) + '">' +
    body + '<div class="actions">' + (card.details.facts?.choices?.length && form.action === 'answer' ? '' : '<button type="submit" class="primary"' + (busy.has(card.id) ? ' aria-disabled="true"' : '') + '>' + send + '</button>') +
    '<button type="button" data-cancel>Cancel</button></div></form>'
  );
}

function presets() {
  const now = replayedNow ? new Date(replayedNow) : new Date();
  const at = (days, hour) => {
    const d = new Date(now);
    d.setDate(d.getDate() + days);
    d.setHours(hour, 0, 0, 0);
    return d;
  };
  const day = now.getDay();
  return [
    ['In 3 hours', new Date(now.getTime() + 3 * 3600e3)],
    ['Tomorrow morning', at(1, 9)],
    ['Monday morning', at((8 - day) % 7 || 7, 9)],
  ];
}

/** Call before drawing newly loaded cards, with the time of a replay. stale: they are from an earlier visit. */
export function newCards(list, replayed, stale = false) {
  replayedNow = replayed;
  const before = cards;
  cards = Object.fromEntries(list.map(c => [c.id, c]));
  for (const c of list) if (before[c.id] && !same(seen(before[c.id]), seen(c))) changed.set(c.id, Date.now());
  for (const [cardId, sent] of pending) {
    if (!cards[cardId]) {
      pending.delete(cardId);
      if (!forms.has(cardId)) toast('It is not known whether this was saved, and the card is gone: ' + sent.title);
    } else if (wasSaved(cardId, sent)) settled(cardId, sent);
    else if (cards[cardId].earlier && !same(sent.seen, seen(cards[cardId]))) {
      // It was saved, and the card is back because something changed. The card says so itself.
      pending.delete(cardId);
      messages.delete(cardId);
    }
  }
  for (const [cardId, form] of forms) {
    if (busy.has(cardId) || cards[cardId]?.actions.includes(form.action)) continue; // The reply on its way says what became of it.
    const written = wordsOf(form.values);
    forget(cardId, form.action);
    if (written) lost(written, form.sent);
  }
  if (!stale) {
    // Drafts of a card that is not there any more. A stale list may just not have it yet.
    for (const cardId of [...drafts.keys()]) {
      if (cards[cardId]) continue;
      const written = draftWords(cardId);
      drafts.delete(cardId);
      draftSeen.delete(cardId);
      saveDrafts();
      if (written) lost(written);
    }
  }
  for (const cardId of messages.keys()) if (!cards[cardId]) messages.delete(cardId);
}

/** The app may have saved something although its reply was lost. */
function wasSaved(cardId, sent) {
  const decision = cards[cardId]?.decision;
  return sent.action === 'undo' ? decision?.key !== sent.seen.decision : Boolean(decision?.key.endsWith(':' + sent.id));
}

function settled(cardId, { action, title }) {
  pending.delete(cardId);
  messages.delete(cardId);
  forget(cardId, action);
  changed.delete(cardId); // The person made this change.
  if (!DECIDED[action]) return;
  const card = cards[cardId];
  const agents = action === 'answer' ? (card?.decision?.shared ?? []).filter(s => s.agent && !['differs', 'earlier'].includes(s.state)) : [];
  const missed = agents.filter(s => ['refused', 'unknown'].includes(s.state)).length;
  const named = found => (found.length === 1 ? agentName(found[0]) : found.length + ' agents');
  const cutOff = agents.filter(s => ['cut_off', 'held'].includes(s.state));
  const going = agents.filter(s => ['arrived', 'on_its_way', 'sent'].includes(s.state));
  const others = (going.length ? '. Now on its way to ' + named(going) : '') +
    (cutOff.length ? '. It may have to wait for ' + named(cutOff) + ', because the last check there failed' : '') +
    (missed ? '. ' + (missed === 1 ? 'One agent' : missed + ' agents') + ' may not have got it. Look at Needs you' : '');
  const kept = draftWords(cardId) ? '. What you wrote but did not send is kept in the card.' : '';
  toast(DECIDED[action] + ': ' + title + (/[.?!]$/.test(title) ? others.replace('.', '') : others) + kept, card?.actions.includes('undo') ? ['Undo', () => undo(cardId, card.decision?.key)] : undefined);
}

let undo; // Set by handleActions.

/** Call after every drawing. A form that was already on the page was left alone and needs nothing. */
export function fillForms() {
  for (const [cardId, form] of forms) {
    const drawn = find(cardId)?.querySelector('.action-form');
    for (const box of drawn?.querySelectorAll('[data-also]') ?? [])
      box.checked = partners(cards[cardId], form).some(s => s.card === box.dataset.also);
    if (!drawn || filled.has(drawn) || busy.has(cardId)) continue;
    filled.add(drawn);
    for (const input of drawn.querySelectorAll('[data-field]')) input.value = form.values[input.dataset.field] || '';
    // A decision in another window moves the card to a closed list. Keep the words in sight.
    drawn.closest('details')?.setAttribute('open', '');
  }
}

function lost(written, sent) {
  const p = document.createElement('p');
  p.textContent = (sent ? 'The card you wrote on is gone, and it is not known whether this was saved: ' :
    'The card you were writing on needs nothing more, so this was not sent: ') + written + ' ';
  const clear = document.createElement('button');
  clear.type = 'button';
  clear.textContent = 'Clear';
  clear.addEventListener('click', () => {
    p.remove();
    $('unsent').hidden = !$('unsent').childElementCount;
  });
  p.append(clear);
  $('unsent').append(p);
  $('unsent').hidden = false;
}

const find = id => document.querySelector('[data-card-id="' + CSS.escape(id) + '"]');

const DECIDED = { done: 'Done', not_mine: 'Not mine', defer: 'Put off', hand_off: 'Handed off', answer: 'Answered', start_agent: 'Agent started' };

/** Handle presses inside root. refresh() loads the cards again; draw() only draws them. Returns press(cardId, action). */
export function handleActions(root, refresh, draw) {
  const cardOf = target => cards[target.closest('[data-card-id]')?.dataset.cardId];

  async function send(card, action, fields, requestId, shown = seen(card)) {
    if (busy.has(card.id)) return;
    busy.add(card.id);
    messages.delete(card.id);
    const sent = { id: requestId, action, title: card.title, seen: shown };
    if (forms.has(card.id)) forms.get(card.id).sent = true;
    draw();
    let saved = false;
    try {
      await postJson('/api/cards/' + encodeURIComponent(card.id) + '/' + action, {
        ...fields, request_id: requestId, ...shown,
      });
      saved = true;
      pending.delete(card.id);
      forget(card.id, action);
    } catch (error) {
      if (!error.status) pending.set(card.id, sent);
      messages.set(card.id, error.status ? error.message : 'The app did not answer. Try again; it will not be saved twice.');
      if (error.data?.code === 'NOT_DELIVERED') forget(card.id, action);
    } finally {
      busy.delete(card.id);
      draw(); // Now, because refreshing may fail as well.
      await refresh();
      changed.delete(card.id); // The person made this change.
    }
    if (saved) settled(card.id, sent);
  }

  undo = (cardId, key) => {
    if (cards[cardId]?.decision?.key === key && cards[cardId].actions.includes('undo')) begin(cards[cardId], 'undo');
    else toast('Nothing was undone, because this card has changed since.');
  };

  /** The same request again keeps its ID, so that it cannot count twice. About a changed card it is another request. */
  const again = (card, action) => {
    const sent = pending.get(card.id);
    return sent?.action === action && same(sent.seen, seen(card)) ? sent.id : newId();
  };

  function begin(card, action) {
    const form = forms.get(card.id);
    if (AT_ONCE.has(action)) return void send(card, action, {}, again(card, action));
    if (form?.action === action) forms.delete(card.id);
    else {
      const values = drafts.get(card.id)?.[action] || (action === 'start_agent' && !card.details.answered ? { goal: card.title } : {});
      forms.set(card.id, { action, seen: draftSeen.get(card.id)?.[action] ?? seen(card), id: newId(), values });
    }
    redraw(card, action);
  }

  const alsoField = (card, form) => {
    const also = partners(card, form).filter(s => !s.linked).map(s => ({ card: s.card, evidence_key: s.evidence_key }));
    return also.length ? { also } : {};
  };

  /** A press on a choice is a request of its own, and the same choice again is the same request. */
  function pick(form, choice) {
    if (form.picked !== choice) Object.assign(form, { picked: choice, id: newId() });
    return form.id;
  }

  function redraw(card, action) {
    draw();
    const box = find(card.id);
    (forms.has(card.id) ? box?.querySelector('.action-form :is([data-until], [data-field], [data-accept])') : box?.querySelector('[data-action="' + action + '"]'))?.focus();
  }

  root.addEventListener('click', event => {
    const button = event.target.closest('button');
    const card = button && cardOf(button);
    if (!card || !['action', 'until', 'choice', 'fill', 'accept', 'cancel'].some(name => name in button.dataset)) return;
    const problem = tooSoon(card.id, event.detail > 0 ? 'pointer' : ''); // Only a pointer can miss because a list moved.
    if (problem) {
      refusedAt = Date.now();
      messages.set(card.id, 'This ' + problem + ' just before you pressed. Nothing was done. Read it again.');
      return void draw();
    }
    const { action, until, choice, fill } = button.dataset;
    const form = forms.get(card.id);
    if (action) return void begin(card, action);
    if (choice) return void send(card, 'answer', { text: [choice, (form.values.note ?? form.values.text)?.trim()].filter(Boolean).join('\n'), ...alsoField(card, form) }, pick(form, choice), form.seen);
    if (fill) {
      const area = button.closest('form').querySelector('[data-field=text]');
      if (!('\n' + area.value + '\n').includes('\n' + fill + '\n')) area.value = [area.value.trim(), fill].filter(Boolean).join('\n');
      area.dispatchEvent(new Event('input', { bubbles: true })); // The same as if it had been typed.
      return void area.focus();
    }
    if (until) return void send(card, 'defer', { until }, pick(form, until), form.seen);
    const was = form.action;
    messages.delete(card.id);
    if ('accept' in button.dataset) {
      Object.assign(form, { seen: seen(card), id: newId(), picked: undefined, sent: false }); // A new request, about the card as it is now.
      if (draftSeen.get(card.id)?.[was]) draftSeen.set(card.id, { ...draftSeen.get(card.id), [was]: form.seen });
      saveDrafts();
      return void redraw(card, was);
    }
    forget(card.id, was);
    draw();
    find(card.id)?.querySelector('.row-main')?.focus();
  });

  root.addEventListener('keydown', event => {
    const form = event.target.closest('.action-form');
    if (!form) return;
    const card = cardOf(form);
    if (event.key === 'Escape') {
      putAway(card.id); // The words stay for the next time.
      draw();
      find(card.id)?.querySelector('.row-main')?.focus();
    } else if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !event.repeat) form.querySelector('[type=submit]')?.click();
  });

  root.addEventListener('input', event => {
    const card = cardOf(event.target);
    const form = forms.get(card?.id);
    if (form && event.target.dataset.also) {
      const picked = card.same_question.find(s => s.card === event.target.dataset.also);
      form.also = { ...form.also, [picked.card]: event.target.checked ? picked.evidence_key : undefined };
      Object.assign(form, { id: newId(), picked: undefined, sent: false }); // It goes to someone else, so it is another request.
      return void draw();
    }
    if (!form || !event.target.dataset.field) return;
    form.values[event.target.dataset.field] = event.target.value;
    form.id = newId(); // Different words are a different request.
    form.sent = false;
    drafts.set(card.id, { ...drafts.get(card.id), [form.action]: form.values });
    draftSeen.set(card.id, { ...draftSeen.get(card.id), [form.action]: form.seen });
    saveDrafts();
  });

  root.addEventListener('submit', event => {
    event.preventDefault();
    const card = cardOf(event.target);
    const form = forms.get(card?.id);
    if (!form) return;
    const fields = Object.fromEntries(Object.entries(form.values).filter(([, v]) => v.trim()));
    if (fields.until) fields.until = new Date(fields.until).toISOString();
    if (form.action === 'answer') Object.assign(fields, alsoField(card, form));
    send(card, form.action, fields, form.id, form.seen);
  });

  /** For keys. A press that comes too soon after a change is refused, as it is for the pointer. */
  return (cardId, action) => {
    const card = cards[cardId];
    if (!card || (action && !card.actions.includes(action)) || busy.has(cardId)) return false;
    const problem = tooSoon(cardId, 'keyboard');
    if (problem) {
      toast('Nothing was done, because the ' + problem + ' just before you pressed.');
      return false;
    }
    if (action) begin(card, action);
    return true;
  };
}
