import { $, esc, fetchJson, postJson } from './common.js';

const id = new URLSearchParams(location.search).get('card') || '';
const base = '/api/cards/' + encodeURIComponent(id);
let card;
let original = {};
let requestId = newId();

function newId() {
  return 'web-' + crypto.randomUUID();
}

function fail(error) {
  $('notice').textContent = error.message;
  $('notice').className = 'action-message';
}

// Shared with the hand-off form on Today, so words typed on either page are there on the other.
const drafts = () => JSON.parse(sessionStorage.getItem('card-drafts') || '{}');

function keep(values) {
  const all = drafts();
  if (values) all[id] = { ...all[id], hand_off: values };
  else delete all[id]?.hand_off;
  sessionStorage.setItem('card-drafts', JSON.stringify(all));
}

function draw(data, redraw = false) {
  card = data.card;
  $('about').textContent = card ? card.title : 'This card is no longer open. Below is what you handed over.';
  const possible = Boolean(card?.actions.includes('hand_off'));
  $('editor').hidden = !possible;
  if (possible && !redraw) {
    original = data.sections;
    const box = (name, label, value, rows) =>
      '<label>' + esc(label) + '<textarea name="' + name + '" rows="' + rows + '" maxlength="4000"' +
      (value ? '' : ' placeholder="Not recorded. Add it if you know."') + '>' + esc(value) + '</textarea></label>';
    $('form').innerHTML =
      '<label>Who takes it<input name="to" type="text" maxlength="200" required></label>' +
      '<label>Anything to add (optional)<textarea name="note" rows="2" maxlength="4000"></textarea></label>' +
      Object.entries(data.sections).map(([name, value]) => box('section-' + name, data.names[name], value, Math.min(12, Math.max(2, (value || '').split('\n').length + 1)))).join('') +
      '<label>Remind me to check (optional)<input name="until" type="datetime-local"></label>' +
      '<div class="actions"><button type="submit">Hand off</button></div>';
    $('text').textContent = data.text;
    const draft = drafts()[id]?.hand_off;
    if (draft) {
      for (const [name, value] of Object.entries(draft)) if ($('form').elements[name]) $('form').elements[name].value = value;
      preview();
    }
  }
  $('handed').innerHTML = data.handed
    .map(h => '<h2>Handed to ' + esc(h.to) + '</h2><p class="subtle">' + esc(new Date(h.at).toLocaleString()) +
      (h.out_of_date ? ' · Something changed since then, so this text may be out of date.' : '') +
      '</p><pre class="packet-text">' + esc(h.text) + '</pre>')
    .join('');
}

/** Only the sections the person changed, so the rest keeps following the facts. */
function words() {
  const data = new FormData($('form'));
  const packet = {};
  for (const [name, value] of Object.entries(original)) {
    const written = String(data.get('section-' + name)).replaceAll('\r\n', '\n');
    if (written.trim() !== (value || '').trim()) packet[name] = written;
  }
  const said = { packet };
  for (const name of ['to', 'note']) if (data.get(name).trim()) said[name] = data.get(name);
  return { said, until: data.get('until') };
}

let latest = 0;

async function preview() {
  const turn = ++latest;
  try {
    const { text, evidence_key } = await postJson(base + '/packet', words().said);
    if (turn !== latest) return;
    $('text').textContent = text;
    if (evidence_key !== card.evidence_key) fail(new Error('This card changed after you opened the page. Copy your words, then reload.'));
  } catch (error) {
    if (turn === latest) fail(error);
  }
}

let timer;
$('form').addEventListener('input', () => {
  requestId = newId();
  $('copied').textContent = '';
  keep(Object.fromEntries(['to', 'note', 'until', ...Object.keys(original).map(n => 'section-' + n)]
    .map(name => [name, $('form').elements[name].value])
    .filter(([name, value]) => !name.startsWith('section-') || value.trim() !== (original[name.slice(8)] || '').trim())));
  clearTimeout(timer);
  timer = setTimeout(preview, 200);
});

$('form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('form').querySelector('[type=submit]');
  button.disabled = true;
  const { said, until } = words();
  try {
    await postJson(base + '/hand_off', {
      ...said, request_id: requestId, evidence_key: card.evidence_key,
      ...(until ? { until: new Date(until).toISOString() } : {}), ...(card.decision ? { decision: card.decision.key } : {}),
    });
    $('notice').textContent = 'Saved. Nothing was sent, so give ' + said.to + ' the text below yourself.';
    $('notice').className = 'decision';
    keep(null);
    requestId = newId();
    draw(await fetchJson(base + '/packet'), true);
    $('editor').hidden = true;
  } catch (error) {
    fail(error);
    button.disabled = false;
  }
});

$('copy').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText($('text').textContent);
    $('copied').textContent = 'Copied.';
  } catch {
    getSelection().selectAllChildren($('text'));
    $('copied').textContent = 'Selected. Press Ctrl+C or ⌘C.';
  }
});

fetchJson(base + '/packet').then(data => draw(data), error => {
  $('about').textContent = '';
  fail(error);
});
