// One box to open anything or to ask the chat, on every page.
import { esc, fetchJson, keepSeen, lastSeen } from './common.js';

const PATH = '/api/find';
const MOST = 40; // Results shown.
const KIND = { do: '', page: 'Page', card: '', project: 'Project', agent: 'Agent', goal: 'Goal', chat: 'Chat', 'pull request': 'Pull request' };
const FIXED = [
  ['page', 'Today', '/'], ['page', 'Agents', '/runs'], ['page', 'Goals', '/goals'], ['page', 'Chat', '/chat'], ['page', 'Sources', '/sources'],
  ['do', 'Start an agent', '/runs#new'], ['do', 'Set a goal', '/goals#new'],
].map(([kind, title, href]) => ({ kind, title, href, note: '', rank: 1 }));

let known = { items: [], missing: [], ask: false };
let results = [];
let at = 0;
let loading = false; // There is no list yet, not even an older one.
let picked = false; // The person moved the choice.

const dialog = document.createElement('dialog');
dialog.id = 'find';
dialog.setAttribute('aria-label', 'Find or ask');
dialog.innerHTML =
  '<input type="text" role="combobox" aria-expanded="true" aria-controls="find-results" aria-autocomplete="list" autocomplete="off" ' +
  'spellcheck="false" maxlength="4000" aria-label="Find or ask" placeholder="A number, a name, or a question"><ul id="find-results" role="listbox" aria-label="Results"></ul><p class="subtle" role="status" hidden></p>';
document.body.append(dialog);
const input = dialog.querySelector('input');
const list = dialog.querySelector('ul');
const status = dialog.querySelector('p');

/** How well an entry fits: every word must be in it, best at the start of a word. null: it does not fit. */
function fit(entry, words) {
  const text = (entry.title + ' ' + entry.note + ' ' + KIND[entry.kind]).toLowerCase();
  let total = entry.rank;
  for (const word of words) {
    const place = text.indexOf(word);
    if (place < 0) return null;
    // Of several places, one where a word starts counts.
    const starts = new RegExp('(^|[^\\p{L}\\p{N}])' + word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'u').test(text);
    total += starts ? 0 : 4;
  }
  if (entry.title.toLowerCase().startsWith(words.join(' '))) total -= 2;
  return total;
}

function search() {
  const query = input.value.trim();
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const all = [...FIXED, ...known.items];
  results = words.length
    ? all.map(entry => ({ entry, score: fit(entry, words) })).filter(r => r.score !== null).sort((a, b) => a.score - b.score).slice(0, MOST).map(r => r.entry)
    : [...known.items.filter(i => i.kind === 'card' && i.rank === 0).slice(0, 5), ...FIXED, ...known.items.filter(i => i.kind === 'project')];
  if (known.ask && query) {
    results.push({ kind: 'ask', title: 'Ask the main chat: ' + query, chat: 'main', text: query }, { kind: 'ask', title: 'Ask in a new chat: ' + query, chat: crypto.randomUUID(), text: query });
  } else if (known.ask) results.push({ kind: 'do', title: 'New chat', note: '', href: '/chat?chat=' + crypto.randomUUID() });
}

function draw() {
  at = Math.max(0, Math.min(at, results.length - 1));
  list.innerHTML = results.map((r, i) => {
    const inner = '<span>' + esc(r.title) + '</span><span class="subtle">' + esc([KIND[r.kind], r.note].filter(Boolean).join(' · ')) + '</span>';
    const more = ' role="option" id="find-' + i + '" tabindex="-1" aria-selected="' + (i === at) + '" data-at="' + i + '"';
    if (r.kind === 'ask') return '<li role="presentation"><div' + more + '>' + inner + '</div></li>';
    const outside = r.href.startsWith('https://') ? ' target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer"' : '';
    return '<li role="presentation"><a href="' + esc(r.href) + '"' + outside + more + '>' + inner + '</a></li>';
  }).join('');
  input.setAttribute('aria-activedescendant', results.length ? 'find-' + at : '');
  const problem = known.missing.length ? 'Not everything could be read: ' + known.missing.join(', ') + '.' : '';
  status.textContent = [loading ? 'Loading the list…' : results.length ? '' : 'Nothing found.', problem].filter(Boolean).join(' ');
  status.hidden = !status.textContent;
}

function select(next) {
  picked = true;
  list.querySelector('[aria-selected="true"]')?.setAttribute('aria-selected', 'false');
  at = next;
  const chosen = $at();
  chosen?.setAttribute('aria-selected', 'true');
  chosen?.scrollIntoView({ block: 'nearest' });
  input.setAttribute('aria-activedescendant', 'find-' + at);
}
const $at = () => list.querySelector('[data-at="' + at + '"]');

/** The chat page sends it when it opens. The ID is made here, so a reload cannot ask twice. */
function ask({ chat, text }) {
  sessionStorage.setItem('chat-ask', JSON.stringify({ chat, id: crypto.randomUUID(), text }));
  location.assign('/chat' + (chat === 'main' ? '' : '?chat=' + chat));
}

input.addEventListener('input', () => {
  at = 0;
  picked = false;
  search();
  draw();
  list.scrollTop = 0;
});
input.addEventListener('keydown', event => {
  if (event.isComposing) return;
  const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
  if (step && results.length) select((at + step + results.length) % results.length);
  else if (event.key === 'Enter' && !event.repeat) $at()?.click();
  else return;
  event.preventDefault();
});
list.addEventListener('click', event => {
  const chosen = event.target.closest('[data-at]');
  if (!chosen) return;
  const result = results[chosen.dataset.at];
  lettersIgnored = chosenAt = Date.now();
  const to = chosen.href && new URL(chosen.href);
  const elsewhere = chosen.target || event.ctrlKey || event.metaKey || event.shiftKey; // It opens in another tab.
  if (result.kind === 'ask' || (!elsewhere && !(to.hash && to.pathname + to.search === location.pathname + location.search))) {
    // The box stays until the next page is there, so that nothing typed meanwhile reaches this one.
    if (!elsewhere) sessionStorage.setItem(CHOSEN, '1');
    status.textContent = 'Opening…';
    status.hidden = false;
    if (result.kind === 'ask') ask(result);
    return;
  }
  dialog.close();
  document.activeElement.blur(); // Closing gave the focus back to where the person was before.
  if (!elsewhere && to.href === location.href) window.dispatchEvent(new HashChangeEvent('hashchange')); // They are there already, so show it again.
});
window.addEventListener('pageshow', event => event.persisted && dialog.close());

// Someone who chose a result may still be typing. Those letters are not meant as keys of the page.
// That goes on when the next page is ready, however long it took to load.
const PAUSE = 1500;
const CHOSEN = 'find-chosen';
let chosenAt = sessionStorage.getItem(CHOSEN) ? Date.now() : 0;
let lettersIgnored = chosenAt;
sessionStorage.removeItem(CHOSEN);
window.addEventListener('keydown', event => {
  if (Date.now() - lettersIgnored > PAUSE || dialog.open) return;
  const isSecondEnter = event.key === 'Enter' && Date.now() - chosenAt < 600;
  if ((event.key.length > 1 && !isSecondEnter) || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.target.closest?.('input, textarea, select, [contenteditable]')) return;
  if (!isSecondEnter) lettersIgnored = Date.now();
  event.preventDefault();
  event.stopImmediatePropagation();
}, true);
dialog.addEventListener('click', event => event.target === dialog && dialog.close());

/** Opens at once, because what is typed right after the key must not reach the page below. */
export async function open() {
  if (dialog.open) return void input.select(); // Escape closes it.
  const before = lastSeen(PATH);
  known = before ?? known;
  loading = !before;
  input.value = '';
  at = 0;
  picked = false;
  search();
  draw();
  dialog.showModal();
  input.focus();
  try {
    known = await fetchJson(PATH);
    keepSeen(PATH, known);
  } catch {
    known = { ...known, missing: ['the app is not answering'] };
  }
  loading = false;
  const chosen = results[at];
  search();
  // The choice stays where the person put it.
  at = !picked ? 0 : Math.max(0, results.findIndex(r => r.kind === chosen?.kind && r.title === chosen.title));
  draw();
}
