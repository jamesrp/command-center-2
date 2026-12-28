import { $, drawSteady, duration, esc, fetchJson, keepSeen, lastSeen, postJson, rowHeads, subscribe, toast } from './common.js';
import { actionArea, actionButton, cardsMoved, decisionNote, fillForms, handleActions, isInUse, lettersMeanWords, newCards, putAway } from './actions.js';

const PATH = '/api/inbox';
const HOUR = 3600e3;
const ASKED = {
  explicit: 'Someone asked for this.',
  inferred: 'Nobody asked for this directly. It follows from the evidence.',
};

let data = null;
let projects = {};
let openCard = location.hash.slice(1); // Kept in the address, so a link, a reload or the Back button returns to it.

const time = value =>
  new Date(value).toLocaleString(undefined, { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const plural = (count, one, many) => count + ' ' + (count === 1 ? one : many);
const project = id => (projects[id] ? '<a href="/project/' + encodeURIComponent(id) + '">' + esc(projects[id].title) + '</a>' : esc(id));

function link(value) {
  if (!value) return '';
  // The server only sends an href that passed its host check.
  if (value.href?.startsWith('https://'))
    return '<a href="' + esc(value.href) + '" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">' + esc(value.label) + '</a>';
  return '<span class="subtle">' + esc(value.label) + (value.id && value.id !== value.label ? ' · <code>' + esc(value.id) + '</code>' : '') + '</span>';
}

function due(card) {
  if (!card.due) return '';
  const left = new Date(card.due) - new Date(data.as_of);
  const look = left < 0 ? ' bad' : left < 24 * HOUR ? ' warn' : '';
  return '<time class="tag' + look + '" datetime="' + esc(card.due) + '" title="' + esc(time(card.due)) + '">' +
    (left < 0 ? 'overdue ' : 'due in ') + duration(left) + '</time>';
}

/** "#202 to #205, #209": which pull requests a card for several is about. */
function numbers(pulls) {
  const runs = [];
  for (const n of pulls.map(p => Number(p.external_id.split('#')[1])).filter(Boolean).sort((a, b) => a - b)) {
    if (runs.length && n === runs.at(-1)[1] + 1) runs.at(-1)[1] = n;
    else runs.push([n, n]);
  }
  return runs.map(([a, b]) => '#' + a + (b === a ? '' : (b === a + 1 ? ', #' : ' to #') + b)).join(', ');
}

const newCommits = card => '/new-commits?card=' + encodeURIComponent(card.id);

/** The one step most likely to be next. Everything else is inside the card. */
function mainAction(card) {
  const can = action => card.actions.includes(action);
  for (const action of ['retry', 'undo', 'answer']) if (can(action)) return actionButton(card, action);
  if (card.kind === 'run') return '<a class="button" href="/runs#' + encodeURIComponent(card.evidence[0].external_id) + '">See the agent</a>';
  if (card.kind === 'goal') return '<a class="button" href="/goals#' + encodeURIComponent(card.evidence[0].external_id) + '">See the goal</a>';
  const { action } = card.details;
  if (action === 'nudge' && card.details.new_code_for) return '<a class="button" href="' + newCommits(card) + '">See what is new</a>';
  if (action === 'route' && can('hand_off')) return actionButton(card, 'hand_off');
  if (action === 'fix' && can('start_agent')) return actionButton(card, 'start_agent');
  const target = card.evidence.map(e => e.link).find(l => l?.href?.startsWith('https://'));
  if (!target) return '<a class="button" href="/project/' + encodeURIComponent(card.subject.project) + '">Open project</a>';
  const label = target.label.match(/#\d+$/)?.[0] ?? (target.label.length < 12 ? target.label.toLowerCase() : 'source');
  return '<a class="button" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer" href="' + esc(target.href) + '">Open ' + esc(label) + '</a>';
}

const isOpen = card => card.id === openCard || isInUse(card.id);

function row(card, lane) {
  const open = isOpen(card);
  const pulls = card.details.pull_requests ?? [];
  const tags = [
    due(card),
    news.has(card.id) ? '<span class="tag good">' + news.get(card.id) + '</span>' : '',
    card.earlier ? '<span class="tag">Back again</span>' : '',
    card.details.result && !card.details.result.seen ? '<span class="tag good">Not opened yet</span>' : '',
    card.runs.some(r => ['queued', 'running'].includes(r.status)) ? '<span class="tag good">Agent working</span>' : '',
    card.uncertainty.length ? '<span class="tag warn">Not certain</span>' : '',
  ];
  const has = lane === 'watch' && card.holder.is === 'other' ? card.holder.name + ' has this. ' : '';
  // An open card says the rest below.
  const why = card.held_reason ? 'Held back: ' + card.held_reason : has + card.why + (open || lane === 'watch' ? '' : ' ' + card.consequence);
  return (
    '<article class="item inbox-card' + (open ? ' open' : '') + '" data-key="' + esc(card.id) + '" data-card-id="' + esc(card.id) + '" data-kind="' + esc(card.kind) + '">' +
    '<div class="row"><button type="button" class="row-main" data-open aria-expanded="' + open + '">' +
    '<span class="row-title"><span>' + esc(card.title) + '</span>' + tags.join('') + '</span>' +
    '<span class="row-why">' + (pulls.length > 1 && !card.title.includes(numbers(pulls)) ? esc(numbers(pulls)) + ' · ' : '') + esc(why) + '</span></button>' +
    '<div class="row-act">' + mainAction(card) + '</div></div>' +
    (open ? '<div class="detail">' + detail(card, pulls) + '</div>' : '') + '</article>'
  );
}

function detail(card, pulls) {
  const { is, name } = card.holder;
  const holder = is === 'other' ? name + ' has this.' : is === 'you' ? '' : 'It is not known who has this.';
  const links = new Map(card.evidence.map(e => [e.external_id, link(e.link)]));
  const pullLinks = pulls.map(p => '<li>' + (links.get(p.external_id) || esc(p.external_id)) + ' ' + esc(p.title) + '</li>');
  const others = [...new Set(card.evidence.filter(e => !pulls.some(p => p.external_id === e.external_id)).map(e => link(e.link)).filter(Boolean))];
  const moves = [card.next_move, ...(card.details.related_moves || [])].filter(Boolean);
  return (
    decisionNote(card) +
    card.uncertainty.map(u => '<p class="uncertainty">' + esc(u) + '</p>').join('') +
    '<p>' + esc(card.held_reason ? card.why + ' ' : '') + esc(card.consequence) + '</p>' +
    (card.details.facts?.quote ? '<p>The words that ask for it: “' + esc(card.details.facts.quote) + '”</p>' : '') +
    (card.details.facts?.first_quote ? '<p>What it said at first: “' + esc(card.details.facts.first_quote) + '”</p>' : '') +
    (card.details.facts?.doubt ? '<p>What suggests that it is settled, in the agent’s words: “' + esc(card.details.facts.doubt) + '”</p>' : '') +
    (card.details.new_code_for?.length ? '<p><a href="' + newCommits(card) + '">See the new commits beside what ' + esc(card.details.new_code_for.join(' and ')) + ' asked for</a></p>' : '') +
    (moves.length ? '<ul>' + moves.map(m => '<li>' + esc(m) + '</li>').join('') + '</ul>' : '') +
    (pullLinks.length || others.length ? '<ul>' + pullLinks.join('') + others.map(o => '<li>' + o + '</li>').join('') + '</ul>' : '') +
    '<p class="subtle">' + project(card.subject.project) + ' · ' + esc(card.priority) + ' · ' +
    esc([holder, (card.details.facts?.found_by && 'An agent reported this.') || ASKED[card.asked] || 'The source does not say whether someone asked for this.'].filter(Boolean).join(' ')) +
    (card.due ? ' Due ' + esc(time(card.due)) + '.' : '') + ' ' + esc(readAt(card.evidence)) + '</p>' +
    actionArea(card)
  );
}

/** The oldest read counts, because the card is only as fresh as that. */
function readAt(evidence) {
  const oldest = evidence.map(e => e.observed_at).sort()[0];
  return 'Read from ' + [...new Set(evidence.map(e => e.source))].join(' and ') + ' ' + duration(new Date(data.as_of) - new Date(oldest)) + ' ago, ' + time(oldest) + '.';
}

/** Cards keep their rank. A project is named where it differs from the card above. */
function rows(cards, lane) {
  const parts = cards.map((card, i) => {
    const id = card.subject.project;
    const heading = id === cards[i - 1]?.subject.project ? '' : '<h3 class="project">' + project(id) + ' <span class="subtle">· ' + esc(card.priority) + '</span></h3>';
    return heading + row(card, lane);
  });
  return '<div class="rows">' + parts.join('') + '</div>';
}

function folded(key, title, intro, body) {
  return (
    '<details class="folded" data-key="' + key + '"><summary><strong>' + esc(title) + '</strong><span class="subtle">' + esc(intro) + '</span></summary>' + body + '</details>'
  );
}

// What is new since the person last looked. Leaving the page or the tab ends a look.
const LOOKED = 'today-looked';
let looked = JSON.parse(localStorage.getItem(LOOKED) || 'null');
const news = new Map();

function findNews() {
  news.clear();
  if (looked) for (const c of data.today) if (looked[c.id] !== c.evidence_key) news.set(c.id, looked[c.id] ? 'Changed' : 'New');
}

function endLook() {
  if (!data || data.stale) return;
  looked = Object.fromEntries(data.today.map(c => [c.id, c.evidence_key]));
  localStorage.setItem(LOOKED, JSON.stringify(looked));
}
window.addEventListener('pagehide', endLook);
document.addEventListener('visibilitychange', () => document.hidden && endLook());

const isUnseen = card => card.details.result && !card.details.result.seen;

/** Remember that the person looked at the results on these cards. The request outlives the page, because a link may be next. */
function seen(cards) {
  const keys = cards.filter(c => isUnseen(c) || c.runs.some(r => r.ended_at)).map(c => c.evidence_key);
  if (!keys.length || data.stale) return Promise.resolve();
  return fetchJson(PATH + '/seen', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ cards: keys }), keepalive: true });
}

const lookAt = id => seen([data.today, data.watch, data.held, data.set_aside].flat().filter(c => c.id === id)).catch(() => {}); // Its result then only stays longer.

function page() {
  const { today, held, quiet, set_aside: aside } = data;
  const isResult = c => c.kind === 'run' || c.details.result;
  const results = data.watch.filter(isResult);
  const watch = data.watch.filter(c => !isResult(c));
  const unseen = results.filter(isUnseen);
  return (
    data.warnings.map(w => '<p class="warning">' + esc((w.project_id ? w.project_id + ': ' : '') + w.detail) + '</p>').join('') +
    '<section data-key="today" aria-labelledby="today-heading"><h2 id="today-heading">Needs you <span class="subtle">' + today.length + '</span></h2>' +
    (today.length ? rows(today) : '<p class="rows empty">' + (data.warnings.length
      ? 'Nothing found, but something could not be read. See above.'
      : held.length ? 'Nothing here, but some items are held back below.' : 'Nothing needs you now.') + '</p>') + '</section>' +
    (held.length ? folded('held', held.length + ' held back', 'These may matter, but the facts behind them no longer match.', rows(held)) : '') +
    (results.length ? '<section data-key="results"><h2>Finished by agents <span class="subtle">' + results.length + '</span></h2>' +
      (unseen.length ? '<p class="subtle results-note"><span>Each stays here until a day after you open it.</span> <button type="button" class="quiet" data-all-seen>Mark ' + (unseen.length === 1 ? 'it' : 'all ' + unseen.length) + ' as seen</button></p>' : '') + rows(results) + '</section>' : '') +
    (watch.length ? folded('watch', watch.length + ' to watch', 'Someone else has these, or nothing shows that they need you yet.', rows(watch, 'watch')) : '') +
    (aside.length ? folded('aside', aside.length + ' set aside', 'You dealt with these. Each comes back if its evidence changes, or at the time you chose.', rows(aside)) : '') +
    (quiet.length
      ? folded('quiet', plural(quiet.length, 'item needs', 'items need') + ' nothing', 'Read and left out, with the reason.',
          '<ul class="quiet-list">' + quiet.map(q => '<li>' + project(q.project) + ' · ' + esc(q.title) + ' · ' + esc(q.reason) + '</li>').join('') + '</ul>')
      : '')
  );
}

const cardAt = element => element?.closest?.('[data-card-id]') ?? null;

/** Where the keyboard was last, for when what had the focus is gone. */
const place = {
  id: '',
  index: -1,
  follow() {
    const now = rowHeads($('inbox')).findIndex(h => cardAt(h).dataset.cardId === this.id);
    if (now >= 0) this.index = now;
    return now;
  },
  /** The row to go to from there: the next (1) or the one before (-1). If the card is gone, another one took its place. */
  next(step) {
    const now = this.follow();
    return now >= 0 ? now + step : this.index < 0 ? 0 : step > 0 ? this.index : this.index - 1;
  },
};
$('inbox').addEventListener('focusin', ({ target }) => {
  place.id = cardAt(target)?.dataset.cardId ?? '';
  place.index = -1;
  place.follow();
});

/** asked: the person opened or closed something, so they expect the list to move. */
function draw(asked = false) {
  place.follow();
  const moved = drawSteady($('inbox'), page(), fillForms);
  if (!asked) cardsMoved(moved);
}

/** How old the facts are, which is not when this page last drew them. */
function freshness() {
  if (data.clock === 'replay') return 'replay of ' + time(data.as_of);
  const sources = data.sources ?? [];
  if (!sources.length) return 'as of ' + time(data.as_of);
  const unread = sources.filter(s => !s.last);
  if (unread.length) return unread.map(s => s.title).join(', ') + ' not read yet';
  const oldest = sources.reduce((a, b) => (a.last < b.last ? a : b));
  return oldest.title + ' read ' + duration(new Date(data.as_of) - new Date(oldest.last)) + ' ago, ' + time(oldest.last);
}

function show(next, stale = false) {
  data = { ...next, stale };
  projects = Object.fromEntries(data.projects.map(p => [p.id, p]));
  const { today, watch, held, set_aside: aside } = data;
  $('context').textContent = data.actor + ' · ' + freshness();
  newCards([...today, ...watch, ...held, ...aside], data.clock === 'replay' ? data.as_of : null, stale);
  findNews();
  draw();
}

let reading = null;
let following = null;

/** One read at a time. A change that arrives during a read needs one more, and whoever asked waits for that one. */
function refresh() {
  if (!reading) return (reading = read().finally(() => (reading = null)));
  following ??= reading.then(() => {
    following = null;
    return refresh();
  });
  return following;
}

function say(text) {
  $('notice').textContent = text;
  $('notice').hidden = !text;
}

let readProblem = '';

async function read() {
  try {
    const next = await fetchJson(PATH, { signal: AbortSignal.timeout(15000) });
    keepSeen(PATH, next);
    show(next);
    if ($('notice').textContent === readProblem) say(''); // Anything else there is for the person to read.
    if (!lookedUp) reveal(); // What this tab last knew may have lacked the card.
    if (linked) lookAt(linked); // What this tab last knew does not say which results are new.
    linked = '';
  } catch (e) {
    readProblem = 'This page may be out of date. ' + e.message;
    say(readProblem);
  }
}

/** Read the sources themselves, then show what that changed. */
async function readSources() {
  const button = $('refresh');
  if (button.getAttribute('aria-disabled') === 'true') return;
  button.setAttribute('aria-disabled', 'true');
  button.textContent = 'Reading…';
  try {
    if (!data) await refresh();
    const said = await Promise.all((data?.sources ?? []).filter(s => s.can_read).map(async s => {
      try {
        const { counts, problems } = await postJson('/api/sources/' + encodeURIComponent(s.name) + '/refresh', {});
        if (problems.length) return s.title + ': not everything could be read.';
        return s.title + ': ' + (counts?.current ? counts.current + ' new or changed.' : 'nothing has changed.');
      } catch (error) {
        return error.message;
      }
    }));
    await refresh();
    if (said.length) toast(said.join(' '));
  } finally {
    button.textContent = 'Refresh';
    button.removeAttribute('aria-disabled');
  }
}

function open(id) {
  openCard = id;
  if ($('notice').textContent === GONE) say('');
  history.replaceState(null, '', id ? '#' + id : location.pathname);
  draw(true);
}

const GONE = 'This link is about a card that is not here now. It may be settled.';
let linked = openCard; // The card in the address, until fresh cards are there.
let lookedUp = !openCard; // Whether the card in the address was looked for among fresh cards.

function reveal() {
  const card = openCard && document.querySelector('[data-card-id="' + CSS.escape(openCard) + '"]');
  if (card || !data.stale) lookedUp = true;
  if (!card) {
    if (openCard && !data.stale) say(GONE);
    return;
  }
  if ($('notice').textContent === GONE) say('');
  card.closest('details')?.setAttribute('open', '');
  lookAt(openCard);
  card.scrollIntoView({ block: 'nearest' });
  card.querySelector('.row-main').focus({ preventScroll: true });
}

$('inbox').addEventListener('click', event => {
  if (event.target.closest('[data-all-seen]')) {
    seen(data.watch.filter(isUnseen)).then(refresh).catch(error => toast(error.message));
    return;
  }
  const head = event.target.closest('[data-open]');
  const id = cardAt(event.target)?.dataset.cardId;
  if (head || event.target.closest('a')) lookAt(id);
  if (!head) return;
  const wasOpen = head.getAttribute('aria-expanded') === 'true';
  head.focus({ preventScroll: true }); // Safari does not do this for a click, and the keys need a place.
  if (wasOpen) putAway(id);
  open(wasOpen ? '' : id);
});

const press = handleActions($('inbox'), refresh, draw);
const KEYS = { d: 'done', l: 'defer' };

document.addEventListener('keydown', event => {
  if (event.ctrlKey || event.metaKey || event.altKey || lettersMeanWords()) return;
  // Letters act only from a row itself. Inside an open card, someone may be about to write.
  const head = document.activeElement.closest('.row-main');
  if (!head && document.activeElement !== document.body) return;
  const current = cardAt(head);
  if (event.key === 'j' || event.key === 'k') {
    const all = rowHeads($('inbox'));
    const step = event.key === 'j' ? 1 : -1;
    const next = all[Math.min(all.length - 1, Math.max(0, head ? all.indexOf(head) + step : place.next(step)))];
    next?.focus();
    next?.scrollIntoView({ block: 'nearest' });
  } else if (!current || event.repeat) return;
  else if (KEYS[event.key]) press(current.dataset.cardId, KEYS[event.key]);
  else if (event.key === 'a') {
    if (press(current.dataset.cardId)) current.querySelector('.row-act > *')?.click();
  } else return;
  event.preventDefault();
});

window.addEventListener('hashchange', () => {
  openCard = location.hash.slice(1);
  draw();
  reveal();
});
$('refresh').addEventListener('click', readSources);
const before = lastSeen(PATH);
if (before) {
  show(before, true);
  reveal();
}
// The first load happens as soon as the live connection is there, so that no change can fall in between.
subscribe('changed', { message: refresh, missed: refresh });
// Whether a machine can be reached is not in the store, but a card says it of an answer that is on its way there.
subscribe('runs', { message: ({ run }) => {
  if (!run || !data) return;
  const sent = [data.today, data.watch, data.held, data.set_aside].flat().flatMap(card => card.decision?.shared ?? []).filter(s => s.run === run.id);
  if (sent.some(s => (run.problem ? s.state === 'on_its_way' : ['cut_off', 'held'].includes(s.state)))) refresh();
} });
// Things also become due and go stale while nothing changes.
setInterval(() => document.hidden || refresh(), 60000);
