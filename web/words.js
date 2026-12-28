// What the person types into a page whose questions can be settled elsewhere. It survives a redraw, a reload and a
// visit to another page. It is never sent for another question, and it is never dropped without being shown.
import { $, esc } from './common.js';

/**
 * Keep the text of every <textarea data-words="KEY"> inside root, under a name of its own in this tab. The element
 * with the ID "unsent" shows words whose question is gone. label(field) says what the words were for.
 */
export function keepWords(name, root, label) {
  const saved = JSON.parse(sessionStorage.getItem('words:' + name) || '{}');
  // key -> { text, about, sent }. sent is 'now' while a request is on its way, and 'perhaps' if its reply was lost.
  const drafts = new Map(Object.entries(saved.drafts ?? {}));
  for (const draft of drafts.values()) if (draft.sent) draft.sent = 'perhaps'; // The page was closed before the reply.
  let returned = saved.returned ?? [];
  const filled = new WeakSet();

  const save = () => sessionStorage.setItem('words:' + name, JSON.stringify({ drafts: Object.fromEntries(drafts), returned }));

  function showReturned() {
    const box = $('unsent');
    box.hidden = !returned.length;
    box.innerHTML = returned.map((r, i) =>
      '<p>' + (r.sent ? 'The app did not answer, so it is not known whether this was sent' : 'This needs no more words, so what you wrote was not sent') +
      (r.about ? ' (' + esc(r.about) + ')' : '') + ': “' + esc(r.text) + '” <button type="button" data-clear="' + i + '">Clear</button></p>').join('');
  }

  $('unsent').addEventListener('click', event => {
    const { clear } = event.target.dataset;
    if (clear === undefined) return;
    returned.splice(Number(clear), 1);
    save();
    showReturned();
  });

  root.addEventListener('input', ({ target }) => {
    const key = target.dataset.words;
    if (key === undefined) return;
    if (target.value) drafts.set(key, { text: target.value, about: label(target) });
    else drafts.delete(key);
    save();
  });

  root.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || !(event.metaKey || event.ctrlKey) || event.repeat || event.target.dataset.words === undefined) return;
    event.target.form.querySelector('[type=submit]')?.click();
  });

  showReturned();
  return {
    keys: () => [...drafts.keys()],
    has: key => drafts.has(key),

    /** Call after every drawing. A field that was already there is left alone. */
    fill() {
      for (const field of root.querySelectorAll('[data-words]')) {
        if (filled.has(field)) continue;
        filled.add(field);
        field.value = drafts.get(field.dataset.words)?.text ?? field.defaultValue;
      }
    },

    /** Call with the current state, never with an old one: words whose place is gone move to the list at the top. */
    giveBack(stillWanted) {
      for (const [key, draft] of drafts) {
        if (draft.sent === 'now' || stillWanted(key)) continue;
        drafts.delete(key);
        if (draft.text.trim()) returned.push(draft);
        save();
        showReturned();
      }
    },

    /** Send words with request(), and remember what became of them. */
    async send(key, request) {
      const draft = drafts.get(key);
      const before = draft?.sent;
      const now = state => {
        if (draft) draft.sent = state;
        save();
      };
      now('now');
      try {
        const answer = await request();
        if (drafts.get(key) === draft) drafts.delete(key); // Unless more was typed meanwhile.
        for (const field of root.querySelectorAll('[data-words="' + CSS.escape(key) + '"]')) field.value = drafts.get(key)?.text ?? field.defaultValue;
        save();
        return answer;
      } catch (error) {
        now(error.status ? before : 'perhaps');
        throw error;
      }
    },
  };
}

export const CHANGED_SINCE = 'Started with what the form said when you pressed. What you changed since then is still here and was not sent.';

/**
 * Keep what the person fills in on a form inside <details>, in this tab, until clear(). Call restore() whenever
 * choices were added to the form, because a choice can only be made again once it is there. id names the request:
 * the same words keep it, also after a reload, so sending them twice cannot count twice.
 */
export function keepForm(form, name) {
  const KEY = 'form:' + name;
  const details = form.closest('details');
  const tag = document.createElement('span');
  tag.className = 'tag warn';
  tag.textContent = 'Not sent';
  details.querySelector('summary').append(' ', tag);
  let saved = JSON.parse(sessionStorage.getItem(KEY) || 'null'); // { id, open, values }
  let id = saved?.id ?? crypto.randomUUID();
  const fields = () => [...form.elements].filter(f => f.name);

  function save() {
    tag.hidden = !saved || details.open;
    if (saved) sessionStorage.setItem(KEY, JSON.stringify(saved));
    else sessionStorage.removeItem(KEY);
  }

  form.addEventListener('input', () => {
    id = crypto.randomUUID();
    const isWritten = fields().some(f => f.matches('textarea, input:not([type=checkbox])') && f.value.trim());
    saved = isWritten ? { id, open: true, values: Object.fromEntries(fields().map(f => [f.name, f.type === 'checkbox' ? f.checked : f.value])) } : null;
    save();
  });
  details.addEventListener('toggle', () => {
    if (saved) saved.open = details.open;
    save();
  });
  if (saved?.open) details.open = true;
  save();

  return {
    get id() {
      return id;
    },
    restore() {
      for (const field of saved ? fields() : []) {
        const value = saved.values[field.name];
        if (value === undefined) continue;
        if (field.type === 'checkbox') field.checked = value;
        else if (field.nodeName !== 'SELECT' || [...field.options].some(o => o.value === value)) field.value = value;
      }
    },
    /** The request with this ID was sent. Returns false, and keeps everything, if the person has written more since. */
    clear(sent) {
      if (sent !== id) return false;
      saved = null;
      id = crypto.randomUUID();
      save();
      return true;
    },
  };
}
