// Shared by every page. Features import from here and do not redefine these.
export const $ = id => document.getElementById(id);

export const esc = v =>
  String(v ?? '').replace(
    /[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );

/** Fetch JSON. Throws an Error with the server's own message; error.data holds the full answer. */
export async function fetchJson(path, options = {}) {
  const response = await fetch(path, { cache: 'no-store', ...options }).catch(error => {
    if (error.name === 'AbortError') throw error;
    throw new Error('The app did not answer' + (options.method === 'POST' ? ', so it is not known whether that was done. Look before you try again.' : '.'));
  });
  const data = await response.json().catch(() => ({ error: 'The server sent an unreadable answer.' }));
  if (!response.ok) throw Object.assign(new Error(data.error || 'Request failed'), { status: response.status, data });
  return data;
}

export const postJson = (path, body) =>
  fetchJson(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

const subscribers = new Set();
let stream;
let lastId = '';
let connecting = false;
let nextTry; // The timer of a window without a stream of its own.
let hiddenAt = 0;

// Browsers allow about six connections to one server, for all windows together. A stream keeps one, so a few windows
// have one each and any others ask again and again. Without this, a seventh window would never load.
const MOST_STREAMS = 4;
const ASK_AGAIN = 5000; // Milliseconds.
let givePlace = () => {};

async function takePlace() {
  if (!navigator.locks) return true; // Only on this computer or over https.
  for (let n = 0; n < MOST_STREAMS; n++) {
    const taken = await new Promise(taken => navigator.locks.request('live-' + n, { ifAvailable: true }, lock => {
      taken(Boolean(lock));
      return lock && new Promise(done => (givePlace = done));
    }));
    if (taken) return true;
  }
  return false;
}

/**
 * Receive live messages for one topic. message(data) runs for each one. missed() runs on the first
 * connection and whenever messages may have been lost, so load the full state there.
 * Returns a function that unsubscribes. All features on a page share one connection.
 */
export function subscribe(topic, { message, missed }) {
  const subscriber = { topic, message, missed, loaded: false };
  subscribers.add(subscriber);
  if (stream?.readyState === EventSource.OPEN) loadLate();
  connect();
  return () => {
    subscribers.delete(subscriber);
    if (!subscribers.size) disconnect();
  };
}

// Someone who subscribed after the first message needs their own first load.
function loadLate() {
  if (lastId) deliver('missed', null, s => !s.loaded);
}

function deliver(topic, data, wanted = () => true) {
  for (const s of [...subscribers].filter(wanted)) {
    try {
      if (topic === 'missed') {
        s.loaded = true;
        s.missed?.();
      } else if (topic === s.topic) s.message?.(data);
    } catch (error) {
      console.error(error); // One feature's mistake must not stop the others.
    }
  }
}

const connected = yes => document.dispatchEvent(new CustomEvent('connection', { detail: yes }));

async function connect() {
  if (stream || connecting || document.hidden || !subscribers.size) return;
  clearTimeout(nextTry);
  connecting = true;
  const hasPlace = await takePlace();
  connecting = false;
  if (document.hidden || !subscribers.size) return givePlace();
  if (!hasPlace) {
    const answers = await fetch('/static/common.js', { cache: 'no-store' }).then(() => true, () => false);
    connected(answers);
    if (answers) deliver('missed');
    clearTimeout(nextTry);
    nextTry = setTimeout(connect, ASK_AGAIN);
    return;
  }
  stream = new EventSource('/api/stream?after=' + encodeURIComponent(lastId));
  stream.onmessage = event => {
    lastId = event.lastEventId;
    const { topic, data } = JSON.parse(event.data);
    deliver(topic, data);
  };
  stream.onopen = () => {
    connected(true);
    loadLate();
  };
  stream.onerror = () => {
    connected(false);
    if (stream?.readyState !== EventSource.CLOSED) return; // The browser is already retrying.
    disconnect();
    setTimeout(connect, 2000);
  };
}

function disconnect() {
  clearTimeout(nextTry);
  stream?.close();
  stream = undefined;
  givePlace();
}

const LONG_AWAY = 30000; // Milliseconds after which ages and due times on a page are worth another look.

// Hidden tabs give their connection up and catch up later.
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    hiddenAt = Date.now();
    return disconnect();
  }
  connect();
  if (Date.now() - hiddenAt > LONG_AWAY) deliver('missed'); // Nothing is sent just because time passed.
});
window.addEventListener('pagehide', disconnect);
window.addEventListener('pageshow', connect);

/**
 * Change what is inside target to match html, and touch only what differs. Fields keep their text, focus and
 * cursor, sections stay open and selected text stays selected. An element with data-key or an id is recognized
 * when it moves; one whose key has changed is replaced.
 */
export function morph(target, html) {
  const template = document.createElement('template');
  template.innerHTML = html;
  morphChildren(target, template.content);
}

const keyOf = node => (node.nodeType === Node.ELEMENT_NODE && (node.dataset.key || node.id)) || null;
const alike = (a, b) => a.nodeName === b.nodeName && keyOf(a) === keyOf(b);

function morphChildren(parent, next) {
  const keyed = new Map([...parent.childNodes].filter(keyOf).map(n => [keyOf(n), n]));
  let at = parent.firstChild; // Everything before this is done.
  for (const wanted of [...next.childNodes]) {
    const key = keyOf(wanted);
    let found = key ? keyed.get(key) : at;
    if (!key) while (found && !alike(found, wanted)) found = found.nextSibling;
    if (!found || !alike(found, wanted)) {
      parent.insertBefore(wanted, at);
      continue;
    }
    keyed.delete(key);
    if (found.contains(document.activeElement)) {
      // Moving a focused field would lose the place in it, so the others move instead.
      while (at !== found) {
        const following = at.nextSibling;
        parent.append(at);
        at = following;
      }
    } else if (found !== at) parent.insertBefore(found, at);
    morphNode(found, wanted);
    at = found.nextSibling;
  }
  while (at) {
    const following = at.nextSibling;
    at.remove();
    at = following;
  }
}

function morphNode(old, wanted) {
  if (old.isEqualNode(wanted)) return;
  if (old.nodeType !== Node.ELEMENT_NODE) {
    old.nodeValue = wanted.nodeValue;
    return;
  }
  const own = name => name === 'open' && old.nodeName === 'DETAILS'; // Whether a section is open is up to the person.
  for (const { name } of [...old.attributes]) if (!wanted.hasAttribute(name) && !own(name)) old.removeAttribute(name);
  for (const { name, value } of wanted.attributes) if (old.getAttribute(name) !== value && !own(name)) old.setAttribute(name, value);
  morphChildren(old, wanted);
}

export const rowHeads = root => [...root.querySelectorAll('.row-main')].filter(h => h.checkVisibility());

const onScreen = element => {
  const { top, bottom } = element.getBoundingClientRect();
  return bottom > 0 && top < innerHeight;
};

/**
 * morph() for a list of .item, without moving the item that the person is on: the one where they type or use the
 * keyboard, or else the one under the pointer. If the item with the keyboard's place is gone, the next one gets
 * it. If the button with it is gone, the item's own row gets it. The result says for whom another item took the place of the old one, so that a press meant for the old one
 * can be refused.
 */
export function drawSteady(root, html, afterwards, items = '.item') {
  const active = root.contains(document.activeElement) ? document.activeElement : null;
  const focused = active?.closest(items);
  const pointed = root.querySelector(items + ':hover');
  const place = focused ? rowHeads(root).findIndex(h => h.closest(items) === focused) : -1;
  const steady = (focused && active.matches(':focus-visible') && onScreen(focused) ? focused : null) ?? pointed ??
    (focused && onScreen(focused) ? focused : scrollY ? [...root.querySelectorAll(items)].find(onScreen) : null); // At the top, something new comes into view.
  const top = steady?.getBoundingClientRect().top;
  const writing = steady && steady === focused && active.matches('textarea, input') ? active : null;
  const writingTop = writing?.getBoundingClientRect().top;
  const pointedTop = pointed?.getBoundingClientRect().top;
  morph(root, html);
  afterwards?.();
  if (writing?.isConnected) scrollBy(0, writing.getBoundingClientRect().top - writingTop);
  else if (steady?.isConnected) scrollBy(0, steady.getBoundingClientRect().top - top);
  const passed = Boolean(focused) && !focused.isConnected;
  if (passed) {
    const heads = rowHeads(root);
    heads[Math.min(place, heads.length - 1)]?.focus({ preventScroll: true });
  } else if (focused && !active.isConnected && active.matches('button')) {
    // Not after a text field: what the person goes on typing there must not reach a row, where letters do things.
    focused.querySelector('.row-main')?.focus({ preventScroll: true });
  }
  return {
    pointer: Boolean(pointed) && (!pointed.isConnected || Math.abs(pointed.getBoundingClientRect().top - pointedTop) > 4),
    keyboard: passed,
  };
}

const JUST_MOVED = 700; // Milliseconds in which a press was probably meant for what was there before.

/**
 * Refuse a press on a button inside root that appeared or moved just before, because it was probably meant for what
 * was there. refused() tells the person. Draw with the returned function: during(draw, asked). asked: the person
 * opened or closed something, so they expect buttons to move.
 */
export function guardPresses(root, refused) {
  const movedAt = new Map();
  let drawn = false;
  const name = button => {
    const keys = [button.dataset.key ?? (button.matches('.row-main') ? 'row' : button.textContent)];
    for (let at = button.parentElement; at && at !== root; at = at.parentElement) if (at.dataset.key) keys.push(at.dataset.key);
    return keys.join('\n');
  };
  const places = () => new Map([...root.querySelectorAll('button')].filter(b => b.checkVisibility()).map(b => {
    const { left, top } = b.getBoundingClientRect();
    return [name(b), { left, top }];
  }));
  root.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || !event.detail || !(Date.now() - movedAt.get(name(button)) < JUST_MOVED)) return; // A key presses what has the focus.
    event.preventDefault();
    event.stopImmediatePropagation();
    button.blur(); // The person may go on typing, and a space would press it.
    refused();
  }, true);
  return (draw, asked = false) => {
    if (asked) return draw();
    const before = places();
    const isFirst = !drawn && !root.childElementCount;
    drawn = true;
    const result = draw();
    for (const [key, at] of movedAt) if (Date.now() - at > JUST_MOVED) movedAt.delete(key);
    if (!isFirst) for (const [key, now] of places()) {
      const was = before.get(key);
      if (!was || Math.abs(was.top - now.top) > 4 || Math.abs(was.left - now.left) > 4) movedAt.set(key, Date.now());
    }
    return result;
  };
}

/** What this tab last loaded, so that a page can show it at once and then replace it with a fresh answer. */
export function lastSeen(path) {
  try {
    return JSON.parse(sessionStorage.getItem('last:' + path));
  } catch {
    return null;
  }
}

export function keepSeen(path, data) {
  try {
    sessionStorage.setItem('last:' + path, JSON.stringify(data));
  } catch {
    // Storage can be full or blocked. The page then waits for the answer.
  }
}

/** A short message in the corner. action is an optional [label, function]. */
export function toast(text, action) {
  let box = $('toasts');
  if (!box) {
    box = document.createElement('div');
    box.id = 'toasts';
    box.setAttribute('role', 'status');
    document.body.append(box);
  }
  const item = document.createElement('div');
  item.className = 'toast';
  item.innerHTML = '<span>' + esc(text) + '</span>' + (action ? '<button type="button">' + esc(action[0]) + '</button>' : '');
  const close = () => item.remove();
  let timer = setTimeout(close, 8000);
  item.addEventListener('mouseenter', () => clearTimeout(timer));
  item.addEventListener('mouseleave', () => (timer = setTimeout(close, 3000)));
  item.addEventListener('focusin', () => clearTimeout(timer));
  item.querySelector('button')?.addEventListener('click', () => {
    close();
    action[1]();
  });
  box.replaceChildren(...[...box.children].slice(-2), item);
}

/** Say something in the line under the title, and in the corner too if that line is out of sight. */
export function tell(text, look = '') {
  $('notice').textContent = text;
  $('notice').className = look;
  const { top, bottom } = $('notice').getBoundingClientRect();
  if (text && (bottom > innerHeight || top < 60)) toast(text); // A phone has the menu bar over the first 60 pixels.
}

let readProblem = '';

/** Reading the page's data failed. readWorked() takes the message away again, unless the line says something else by then. */
export function readFailed(error) {
  readProblem = error.message;
  if ($('notice').textContent !== readProblem) tell(readProblem, 'error');
}

export function readWorked() {
  if (readProblem && $('notice').textContent === readProblem) tell('');
  readProblem = '';
}

/** "3 h", "2 days": about how long a number of milliseconds is. */
export function duration(ms) {
  const minutes = Math.round(Math.abs(ms) / 60000);
  if (minutes < 1) return 'under a minute';
  if (minutes < 60) return minutes + ' min';
  return minutes < 2160 ? Math.round(minutes / 60) + ' h' : Math.round(minutes / 1440) + ' days';
}
