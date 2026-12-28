// What the Agents page can do with a session that the person started by hand: put it in a project, read it, and send
// it a message. The app never stops one.
import { esc, fetchJson, postJson, toast } from './common.js';

const WHO = { person: 'Typed', message: 'Message', agent: 'Agent', tool: 'Used' };
const OUTCOME = {
  sending: 'On its way',
  read: 'Read',
  waiting: 'Arrived, not read yet',
  held: 'Waits for your approval',
  unread: 'No sign that it was read',
  refused: 'Not sent',
  unknown: 'Not known whether it arrived',
};
const IDLE = 'It is open and not working, so a message starts it working.';
const WHEN = {
  soon: 'It reads a message between two steps of its work.',
  after_turn: 'Codex reads a message only when its current turn ends.',
};
const IDS = 'message-ids'; // Kept over a reload, so that sending the same words again after a lost reply sends nothing twice.
const READ_AGAIN = 5000;

export function sessionTools({ words, notice, wordsKey, chosen, find, replace, projects, loadProjects, render, age, isOpen }) {
  const read = new Map(); // Session ID -> { entries, more, error, sign, at, loading }
  const busy = new Set(); // Sessions with a request on its way.
  const path = id => '/api/sessions/' + encodeURIComponent(id);
  const projectTitle = s => (s.project_id ? (projects().find(p => p.id === s.project_id)?.title ?? s.project_id) : '');

  function requestId(id, text) {
    const ids = JSON.parse(sessionStorage.getItem(IDS) || '{}');
    if (ids[id]?.text !== text) ids[id] = { text, request: crypto.randomUUID() };
    sessionStorage.setItem(IDS, JSON.stringify(ids));
    return ids[id].request;
  }

  function forget(id) {
    const ids = JSON.parse(sessionStorage.getItem(IDS) || '{}');
    delete ids[id];
    sessionStorage.setItem(IDS, JSON.stringify(ids));
  }

  function projectHtml(s) {
    const guess = projects().find(p => p.id === s.suggested_project_id);
    const list = projects().map(p => '<option value="' + esc(p.id) + '"' + (p.id === s.project_id ? ' selected' : '') + '>' + esc(p.title) + '</option>');
    if (s.project_id && !projects().some(p => p.id === s.project_id)) list.push('<option value="' + esc(s.project_id) + '" selected>' + esc(s.project_id) + '</option>');
    return (
      '<div class="actions project"><label data-key="project ' + esc(s.project_id ?? '') + '">Project <select data-project><option value="">None</option>' + list.join('') + '</select></label>' +
      (guess ? '<button type="button" data-key="guess" data-action="guess">Put in ' + esc(guess.title) + '</button><span class="subtle">as the last one from this folder</span>' : '') + '</div>'
    );
  }

  function messageHtml(s) {
    if (!s.takes) return '<p class="subtle">' + esc(s.takes_note) + (s.continue_with ? ' To go on with it, run <code>' + esc(s.continue_with) + '</code> in ' + esc(s.directory ?? 'the folder where it began') + '.' : '') + '</p>';
    const writing = chosen.get(s.id)?.name === 'message';
    const sending = busy.has(s.id) || s.messages.some(m => m.outcome === 'sending');
    const off = sending ? ' disabled' : '';
    return (
      (writing
        ? '<form data-key="message" data-form="message"><label>Your message<textarea data-words="' + esc(wordsKey(s.id, 'message', 'session')) + '" rows="3" maxlength="16000" required></textarea></label>' +
          '<button type="submit" class="primary"' + off + '>Send</button></form>'
        : '') +
      '<div class="actions">' + (s.idle ? '' : '<button type="button" data-key="wrap_up" data-action="wrap_up"' + off + '>Ask it to wrap up</button>') +
      '<button type="button" data-key="message" data-action="message" aria-expanded="' + writing + '">Send a message</button></div>' +
      '<p class="subtle">' + esc(s.takes_note ?? (s.idle ? IDLE : WHEN[s.takes])) + '</p>'
    );
  }

  const sentHtml = s => (s.messages.length
    ? '<div data-key="sent"><h3>Sent from here</h3><ul class="sent">' + [...s.messages].reverse().map(m =>
      '<li data-key="' + esc(m.id) + '"><strong>' + OUTCOME[m.outcome] + '</strong> <span class="subtle">' + age(m.at) + '</span> ' + (m.wrap_up ? 'You asked it to wrap up.' : '“' + esc(m.text) + '”') +
      (m.detail ? '<br><span class="subtle">' + esc(m.detail) + '</span>' : '') + '</li>').join('') + '</ul></div>'
    : '');

  function readHtml(s) {
    const r = read.get(s.id);
    if (!s.opens && !r?.entries) return '';
    const body = r?.entries
      ? (r.entries.length
        ? '<ol class="said">' + [...r.entries].reverse().map(e =>
          '<li class="' + e.who + '"><span class="subtle">' + WHO[e.who] + (e.at ? ' ' + age(e.at) : '') + '</span><div>' + esc(e.text) + '</div></li>').join('') + '</ol>' +
          (r.more ? '<p class="subtle">Older parts are not shown.</p>' : '')
        : '<p class="subtle">Nothing yet.</p>')
      : r?.error ? '' : '<p class="subtle">Reading…</p>';
    return '<div data-key="said"><h3>What it has been doing</h3>' + (r?.error ? '<p class="problem">' + esc(r.error) + '</p>' : '') + body + '</div>';
  }

  async function load(s) {
    const before = read.get(s.id);
    read.set(s.id, { ...before, sign: s.last_sign, loading: true, at: Date.now() });
    let now;
    try {
      now = await fetchJson(path(s.id));
    } catch (error) {
      now = { ...before, error: error.message };
    }
    read.set(s.id, { ...now, sign: s.last_sign, at: Date.now() });
    render(false);
  }

  /** Call after every drawing: read the open session again when it has done something. */
  function drawn(live) {
    for (const row of document.querySelectorAll('[data-run].open')) {
      const s = find(row.dataset.run);
      if (!s) continue;
      if (!projects().length) loadProjects().then(() => render(false), () => {});
      const r = read.get(s.id);
      if (live && s.opens && !r?.loading && (!r || (r.sign !== s.last_sign && Date.now() - r.at > READ_AGAIN))) load(s);
    }
  }

  async function request(id, change) {
    if (busy.has(id)) return false;
    busy.add(id);
    render(true);
    try {
      replace(await change());
      notice('');
      return true;
    } catch (error) {
      notice(error.message, true);
      return false;
    } finally {
      busy.delete(id);
      render(false); // The person may be pressing something else by now.
    }
  }

  async function place(id, project, select) {
    const before = find(id).project_id;
    const done = await request(id, () => postJson(path(id) + '/project', { project }));
    if (!done) {
      if (select) select.value = before ?? '';
      return;
    }
    const s = find(id);
    if (isOpen(id) && select) document.querySelector('.run.open [data-project]')?.focus();
    toast(project ? 'Put in ' + projectTitle(s) + ': ' + s.title : 'Taken out of its project: ' + s.title, ['Undo', () => place(id, before)]);
  }

  async function send(id, written) {
    const body = { request_id: requestId(id, written?.text ?? null), ...(written ? { text: written.text } : { wrap_up: true }) };
    const post = () => postJson(path(id) + '/message', body);
    const done = await request(id, () => (written ? words.send(written.key, post) : post()));
    if (!done) return;
    forget(id);
    if (!written || !words.has(written.key)) chosen.delete(id); // More may have been typed meanwhile.
    render(false);
  }

  function press(id, name, row) {
    const s = find(id);
    if (name === 'guess') return void place(id, s.suggested_project_id);
    if (name === 'wrap_up') return void send(id);
    if (chosen.get(id)?.name === name) chosen.delete(id);
    else chosen.set(id, { name, about: 'session' });
    render(true);
    row.querySelector('[data-words]')?.focus();
  }

  return { html: s => projectHtml(s) + messageHtml(s) + sentHtml(s) + readHtml(s), projectTitle, drawn, press, place, send };
}
