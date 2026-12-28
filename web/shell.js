// The side panel on every page: where to go, what needs the person and what is running. Every page loads this file.
import { $, duration, esc, fetchJson, keepSeen, lastSeen, morph, subscribe } from './common.js';
import * as find from './find.js';

const PATH = '/api/shell';
const LONGEST = { agents: 6, chats: 5 };
const STATE = {
  asks: ['asks', 'Asks you something'], lost: ['trouble', 'Lost contact'], cut_off: ['trouble', 'Cut off'], quiet: ['trouble', 'Quiet'],
  no_contact: ['trouble', 'No contact, was working'],
  working: ['working', ''], starting: ['working', 'Starting'],
};
const isMac = /Mac|iP(hone|ad)/.test(navigator.platform);
const shell = $('shell');
let data = lastSeen(PATH);
let connected = true;

function item(href, inner, { key = '', current = false, title = '' } = {}) {
  return (
    '<li data-key="' + esc('go-' + (key || href)) + '"><a href="' + esc(href) + '"' + (current ? ' aria-current="page"' : '') +
    (title ? ' title="' + esc(title) + '"' : '') + '>' + inner + '</a></li>'
  );
}
const name = (text, below) => '<span class="name">' + esc(text) + (below ? '<small>' + esc(below) + '</small>' : '') + '</span>';
const count = (n, what) => (n ? '<span class="count" aria-label="' + esc(n + ' ' + what) + '">' + n + '</span>' : '');
const section = (title, note, rows) =>
  rows.length ? '<h2>' + title + '<span>' + esc(note) + '</span></h2><ul>' + rows.join('') + '</ul>' : '';
const unread = (part, what) => (data[part] === null ? '<p class="side-problem">' + what + ' could not be read.</p>' : '');

function pages() {
  const waiting = {
    '/': count(data.today?.items.length, 'need you'),
    '/runs': count(data.agents?.rows.filter(r => ['asks', 'lost'].includes(r.state)).length, 'need you'),
    '/chat': count(data.proposals, 'suggestions wait for you'),
    '/goals': count(data.goals?.filter(g => g.status === 'needs_person').length, 'need you'),
  };
  const here = p => (p === '/' ? ['/', '/inbox'].includes(location.pathname) : p === location.pathname && (p !== '/chat' || (new URLSearchParams(location.search).get('chat') || 'main') === 'main'));
  return data.pages.filter(p => p.path !== '/sources').map(p => item(p.path, name(p.title) + (waiting[p.path] || ''), { current: here(p.path) }));
}

function agents() {
  const { rows, unreachable } = data.agents ?? { rows: [], unreachable: [] };
  const shown = rows.filter(r => r.state !== 'idle');
  const working = rows.filter(r => ['working', 'starting'].includes(r.state)).length;
  const idle = rows.length - shown.length;
  const list = shown.slice(0, LONGEST.agents).map(r => {
    const [dot, words] = STATE[r.state];
    return item('/runs#' + encodeURIComponent(r.id), '<span class="dot ' + dot + '"></span>' +
      name(r.title, [r.where, words || r.text].filter(Boolean).join(' · ')), { key: r.id, title: r.title + (r.text ? '\n' + r.text : '') });
  });
  const left = shown.length - list.length;
  if (left) list.push(item('/runs', '<span class="more">' + left + ' more</span>', { key: 'more-runs' }));
  return (
    section('Agents', [working ? working + ' working' : '', rows.length - working - idle ? rows.length - working - idle + ' need a look' : ''].filter(Boolean).join(', '), list) +
    unreachable.map(where => '<p class="side-problem">' + esc(where) + ' cannot be reached.</p>').join('') +
    unread('agents', 'Agents')
  );
}

let allChats = false;
function chats() {
  const others = (data.chats ?? []).filter(c => c.id !== 'main');
  const open = new URLSearchParams(location.search).get('chat');
  const list = others.slice(0, allChats ? Infinity : LONGEST.chats).map(c =>
    item('/chat?chat=' + encodeURIComponent(c.id), name(c.title) + (c.running ? '<span class="dot working"></span>' : ''),
      { current: location.pathname === '/chat' && open === c.id }));
  if (others.length > list.length) list.push('<li data-key="more-chats"><button type="button" class="more" data-all-chats>' + (others.length - list.length) + ' more</button></li>');
  return section('Chats', '', list) + unread('chats', 'Chats');
}

function sources() {
  const all = data.sources;
  if (!all?.length) return unread('sources', 'Sources');
  const failed = all.filter(s => s.failed);
  const never = all.filter(s => !s.last && !s.failed);
  const oldest = all.map(s => s.last).filter(Boolean).sort()[0];
  const text = failed.length ? 'Problem reading ' + failed.map(s => s.title).join(', ')
    : never.length ? 'Not read yet: ' + never.map(s => s.title).join(', ')
      : 'Read ' + duration(new Date(data.now) - new Date(oldest)) + ' ago';
  return '<ul>' + item('/sources', '<span class="dot ' + (failed.length || never.length ? 'trouble' : 'working') + '"></span>' + name('Sources', text),
    { current: location.pathname === '/sources', title: text }) + '</ul>';
}

function render() {
  if (!data) return;
  const alone = data.pages.length < 2;
  shell.classList.toggle('alone', alone);
  if (alone) return;
  const projects = (data.today?.projects ?? []).map(p => {
    const href = '/project/' + encodeURIComponent(p.id);
    return item(href, name(p.title) + '<span class="more">' + esc(p.priority) + '</span>', { current: location.pathname === href });
  });
  const needs = data.today?.items.length;
  morph(shell,
    '<div class="top-bar"><button type="button" id="menu" aria-expanded="' + shell.classList.contains('side-open') + '">Menu' +
    (needs ? ' <span class="count">' + needs + '</span>' : '') + '</button><button type="button" data-find>Find or ask</button></div>' +
    '<button type="button" class="side-cover" id="cover" aria-label="Close the menu"></button>' +
    '<nav class="side" id="side" aria-label="Command center">' +
    (connected ? '' : '<p class="side-problem" role="status">The app is not answering. What you see may be out of date.</p>') +
    '<button type="button" class="find-button" data-find><span>Find or ask</span><kbd>' + (isMac ? '⌘K' : 'Ctrl K') + '</kbd></button>' +
    '<ul>' + pages().join('') + '</ul>' + unread('today', 'Today') +
    agents() + section('Projects', '', projects) + chats() + '<div class="side-end">' + sources() + '</div></nav>');
  const title = document.title.replace(/^\(\d+\) /, '');
  document.title = (needs ? '(' + needs + ') ' : '') + title;
}

let loading = false;
let again = false;
let timer;

async function load() {
  if (loading) {
    again = true;
    return;
  }
  loading = true;
  try {
    data = await fetchJson(PATH);
    keepSeen(PATH, data);
    render();
  } catch {
    // The connection below says so, and what was known stays.
  } finally {
    loading = false;
    if (again) {
      again = false;
      soon();
    }
  }
}

/** Many small changes arrive together, so read at most about once a second. */
function soon() {
  timer ??= setTimeout(() => {
    timer = undefined;
    load();
  }, 700);
}

function toggle(open) {
  shell.classList.toggle('side-open', open);
  document.querySelector('.page').inert = open;
  render();
  (open ? $('side').querySelector('a') : $('menu')).focus();
}

function openFind() {
  if (shell.classList.contains('side-open')) toggle(false);
  find.open();
}
document.addEventListener('keydown', event => {
  const wanted = event.key.toLowerCase() === 'k' && (isMac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey) && !event.altKey && !event.shiftKey;
  if (!wanted || shell.classList.contains('alone')) return;
  event.preventDefault();
  if (!event.repeat) openFind();
});

shell.addEventListener('click', event => {
  if (event.target.closest('[data-all-chats]')) {
    allChats = true;
    return void render();
  }
  if (event.target.closest('[data-find]')) openFind();
  else if (event.target.closest('#menu')) toggle(!shell.classList.contains('side-open'));
  else if (event.target.closest('#cover')) toggle(false);
  // A link to a place on this page does not load anything, so the menu has to close by itself.
  else if (event.target.closest('a') && shell.classList.contains('side-open')) toggle(false);
});
shell.addEventListener('keydown', event => event.key === 'Escape' && shell.classList.contains('side-open') && toggle(false));

// Above this width the panel is always there and nothing could close the menu.
matchMedia('(min-width: 801px)').addEventListener('change', ({ matches }) => {
  if (!matches || !shell.classList.contains('side-open')) return;
  shell.classList.remove('side-open');
  document.querySelector('.page').inert = false;
  render();
});

let silent;
document.addEventListener('connection', ({ detail: yes }) => {
  if (!yes) {
    // Opening a page or a short pause also ends the connection, which is not worth a warning.
    silent ??= setTimeout(() => {
      connected = false;
      render();
    }, 3000);
    return;
  }
  clearTimeout(silent);
  silent = undefined;
  if (connected) return;
  connected = true;
  load();
});

render();
// The page's own data comes first. The panel already shows what this tab last knew.
subscribe('changed', { message: soon, missed: () => (data ? soon() : load()) });
subscribe('runs', { message: soon });
subscribe('goals', { message: soon });
subscribe('chat', { message: m => m.type !== 'text' && soon() });
setInterval(() => document.hidden || soon(), 60000);
