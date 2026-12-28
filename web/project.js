import { $, esc, fetchJson, guardPresses, morph, postJson, subscribe, tell } from './common.js';
import { briefHtml, followBrief } from './brief.js';
import { matchPulls, parsePlan, planId, samePull } from './plan-text.js';
import { stripHtml } from './strip.js';

// Where the person is lives in the address, so a reload, a bookmark or the Back button returns there.
const VIEWS = ['board', 'review', 'order', 'planning', 'history'];
const place = { view: 'board', stack: null, revision: null, scope: null, who: null, all: null };
let state,
  revision,
  scope,
  busy = false,
  loads = 0,
  pending = false,
  refreshing = false,
  again = false,
  paging = false,
  records = null;
const tag = v => '<span class="tag">' + esc(v) + '</span>',
  list = xs => '<ul>' + xs.map(x => '<li>' + esc(x) + '</li>').join('') + '</ul>';
const btn = (text, action, extra = '') =>
  '<button data-action="' +
  action +
  '" ' +
  extra +
  (state?.local_operations === false ? ' disabled aria-disabled="true"' : '') +
  '>' +
  esc(text) +
  '</button>';
const projectRoute = /^\/project\/([A-Za-z0-9_.-]+)\/?$/.exec(location.pathname);
function api(path, query = {}) {
  const params = new URLSearchParams(projectRoute ? { project: projectRoute[1] } : {});
  for (const [k, v] of Object.entries(query)) if (v !== null && v !== undefined) params.set(k, v);
  return path + (params.size ? '?' + params : '');
}
function readPlace() {
  const params = new URLSearchParams(location.search);
  for (const k of Object.keys(place)) place[k] = params.get(k);
  if (!VIEWS.includes(place.view)) place.view = 'board';
}
function writePlace(push) {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(place)) if (v && !(k === 'view' && v === 'board')) params.set(k, v);
  const url = location.pathname + (params.size ? '?' + params : '');
  if (url !== location.pathname + location.search) history[push ? 'pushState' : 'replaceState'](null, '', url);
}

// Typed text belongs to the person until it is recorded. It survives a refusal, a selector change and a reload.
const DRAFTS = 'drafts:' + location.pathname;
const drafts = new Map();
const openDetails = new Set();
try {
  for (const [k, v] of Object.entries(JSON.parse(sessionStorage.getItem(DRAFTS) || '{}'))) drafts.set(k, v);
} catch {
  // Storage can be blocked. Drafts then last until the page closes.
}
const draftKey = id =>
  state.project.id + '|' + (place.view === 'review' ? 'review:' + state.stack : place.view) + '|' + id;
const isField = el => el.id && el.type !== 'file' && el.matches('#app input, #app textarea, #app select') && !('nav' in el.dataset);
const read = el => (el.type === 'checkbox' ? el.checked : el.value);
const recorded = el =>
  el.type === 'checkbox'
    ? el.defaultChecked
    : el.tagName === 'SELECT'
      ? ([...el.options].find(o => o.defaultSelected) || el.options[0] || { value: '' }).value
      : el.defaultValue;
function saveDrafts() {
  // A tick that gives permission is never carried over a reload. The one about a chain only says what a list means.
  const kept = Object.fromEntries([...drafts].filter(([k, d]) => typeof d.value === 'string' || k.endsWith('|text-chain')));
  try {
    sessionStorage.setItem(DRAFTS, JSON.stringify(kept));
  } catch {
    // As above.
  }
}
// Text means what it says only together with the choices beside it, such as which question it answers.
// So the first edit in a form also fixes the form's current choices, which a refresh must not move.
const isChoice = el => el.tagName === 'SELECT' || el.id === 'observed-revision';
function keepDraft(el) {
  const key = draftKey(el.id),
    about = place.view === 'review' ? revision : null;
  if (read(el) === recorded(el)) drafts.delete(key);
  else drafts.set(key, { value: read(el), base: drafts.get(key)?.base ?? recorded(el), about });
  const form = [...new Set(Object.values(RECORDS).filter(ids => ids.includes(el.id)).flat())],
    typed = form.some(id => drafts.has(draftKey(id)) && !drafts.get(draftKey(id)).fixed);
  for (const other of form.map($).filter(f => f && isChoice(f))) {
    const k = draftKey(other.id);
    if (typed && !drafts.has(k)) drafts.set(k, { value: read(other), base: recorded(other), about, fixed: true });
    else if (!typed && drafts.get(k)?.fixed) drafts.delete(k);
  }
  if (about && typed && place.revision !== revision) {
    place.revision = revision;
    writePlace(false);
  }
  saveDrafts();
}
const draftsHere = () => [...drafts].filter(([k]) => k.startsWith(draftKey(''))).map(([, d]) => d);
function warnAt(el, html) {
  (el.closest('label') || el).insertAdjacentHTML('afterend', '<p class="warn">' + html + '</p>');
}
function restoreDrafts() {
  const about = new Set();
  for (const el of document.querySelectorAll('#app input, #app textarea, #app select')) {
    const draft = isField(el) && drafts.get(draftKey(el.id));
    if (!draft) {
      // A field that stayed on the page may still show what was recorded or taken back.
      if (read(el) !== recorded(el)) el.type === 'checkbox' ? (el.checked = el.defaultChecked) : (el.value = recorded(el));
      continue;
    }
    if (draft.about && draft.about !== revision) about.add(draft.about);
    if (el.type === 'checkbox') el.checked = draft.value;
    else if (el.tagName !== 'SELECT' || [...el.options].some(o => o.value === draft.value)) el.value = draft.value;
    else {
      el.insertAdjacentHTML('afterbegin', '<option value="" disabled>Choose again</option>');
      el.value = '';
      warnAt(el, 'What you had chosen here is no longer available. Choose again before you record this.');
    }
    if (!draft.fixed) for (let d = el.closest('details'); d; d = d.parentElement.closest('details')) d.open = true;
    if (el.tagName !== 'SELECT' && draft.base !== recorded(el))
      warnAt(
        el,
        'The recorded value changed after you started typing. Yours is still here. <button data-discard="' +
          esc(el.id) +
          '">Use the recorded value</button>',
      );
  }
  if (about.size)
    $('app').insertAdjacentHTML(
      'afterbegin',
      '<p class="warn">Some of the text below was typed about ' +
        esc([...about].join(', ')) +
        '. This page shows ' +
        esc(revision) +
        '.</p>',
    );
}

function note(text, error = false) {
  $('notice').hidden = false;
  tell(text, 'status' + (error ? ' error' : ''));
}
function dismissNote() {
  $('notice').hidden = true;
}
function opts(values, current) {
  return values
    .map(
      ([id, label]) =>
        '<option value="' + esc(id) + '" ' + (id === current ? 'selected' : '') + '>' + esc(label) + '</option>',
    )
    .join('');
}
// An invented project says so in every fact, so that its records are never taken for real ones.
const synthetic = () => state.scenario?.synthetic !== false;
function prov(prefix) {
  return (
    '<fieldset><legend>' +
    (synthetic() ? 'How this is known (invented project)' : 'How this is known') +
    '</legend><label>Where it was seen <input id="' +
    prefix +
    '-source" placeholder="A link or a name"></label><label>Who saw it <input id="' +
    prefix +
    '-observer" placeholder="A name"></label><label>When <input id="' +
    prefix +
    '-time" placeholder="A date, or a day such as D5"></label></fieldset>'
  );
}
function readProv(prefix) {
  return {
    source: $(prefix + '-source').value,
    observer: $(prefix + '-observer').value,
    observed_at: $(prefix + '-time').value,
    classification: synthetic() ? 'synthetic_external_observation' : 'external_observation',
  };
}
const several = () => state.stacks?.length > 1;
const person = (name, yours) => (yours ? 'You' : name || 'Nobody named');
const num = v => String(Math.round(v * 100) / 100);
const range = ([low, high]) => (low === high ? num(low) : num(low) + ' to ' + num(high));
const words = status => String(status).replaceAll('_', ' ');
function independentStatuses() {
  return (
    '<section class="card"><h3>' +
    'What is known about it' +
    '</h3><p class="tags">' +
    tag('Code ' + words(state.code_status)) +
    tag('Launch review ' + words(state.launch_review.status)) +
    tag('Rollout ' + words(state.rollout.status)) +
    '</p><p>' +
    esc(state.code_basis || 'Historical code observations') +
    '</p><p>' +
    esc(state.rollout.basis) +
    '</p>' +
    (state.rollout.observation
      ? '<p>External fact provenance: ' +
        esc(JSON.stringify(state.rollout.observation.provenance)) +
        ' · observed revision ' +
        esc(state.rollout.observation.revision) +
        '</p>'
      : '') +
    ((state.discrepancies || []).length
      ? '<p class="warn">The recorded facts do not fit together. This is not a production incident.</p>'
      : '') +
    list(state.discrepancies || []) +
    '<details id="blockers"><summary>What the launch review waits for</summary>' +
    list(state.launch_review.reasons) +
    '</details></section>'
  );
}
/** What a named reviewer said about one part of the stack. */
function gateApproval(g) {
  const who = person(g.active_reviewer.reviewer_id, g.yours),
    what = (g.scope === 'stack' ? 'the whole stack' : '“' + g.scope + '”') + (g.approval_type === 'functional' ? ', as it works' : '');
  if (g.latest_disposition === 'missing') return who + (g.yours ? ' have' : ' has') + ' not approved ' + what + ' yet';
  if (g.latest_disposition === 'approved' && g.status !== 'blocked') return who + ' approved ' + what;
  if (g.latest_disposition === 'withheld') return who + ' withheld approval of ' + what + (g.latest_reason ? ': ' + g.latest_reason : '');
  if (g.latest_disposition === 'approved') return who + ' approved ' + what + ', but that does not cover what is recorded now';
  return g.approval_summary || who + ': ' + g.latest_disposition;
}
function linkedRequest(h) {
  const r = h.request_context;
  if (!r) return '';
  const l = r.link || {},
    binding =
      'Project ' +
      (l.project_id || 'unspecified') +
      ' · ' +
      (l.scope || 'unspecified') +
      ' @ ' +
      (l.revision || 'unspecified');
  return (
    '<div class="briefing-request" data-stakeholder-id="' +
    esc(l.stakeholder_id || '') +
    '"><strong>Linked request</strong>' +
    (r.status === 'available'
      ? '<dl class="briefing-facts"><dt>Requester</dt><dd>' +
        esc(r.requester) +
        '</dd><dt>Useful by</dt><dd>' +
        esc(r.useful_by_label || 'Unspecified') +
        '</dd><dt>Request status</dt><dd>' +
        esc(r.request_status) +
        '</dd></dl>'
      : '<p>Request context unavailable: ' + esc(r.reason) + '</p>') +
    '<p>' +
    esc(binding) +
    '</p></div>'
  );
}
function briefingCard(h, i) {
  const s = state.stacks.find(x => x.id === h.stack),
    g = h.requirement_id && s?.gates.find(x => x.id === h.requirement_id),
    proof = h.id.startsWith('prerequisite:') && g;
  const title = proof ? s.title + ': the check of “' + g.scope + '” is not recorded yet' : h.changed,
    who = proof ? 'Nobody is named to run it. ' + gateApproval(g) + '.' : person(h.holder, h.yours) === 'Nobody named' ? 'Nobody has it.' : person(h.holder, h.yours) + (h.yours ? ' have it.' : ' has it.'),
    next = proof ? 'Record the check, then ask ' + person(g.active_reviewer.reviewer_id, g.yours).replace('You', 'yourself') + ' to approve.' : h.move;
  return (
    '<details class="heads-up" id="heads-' + esc(h.id.replace(/[^\w-]/g, '-')) + '" data-period="' + (i === 0 ? 'today' : 'week') + '" data-head-id="' + esc(h.id) + '"><summary><strong>' + esc(title) + '</strong><span class="muted">' +
    esc(who) + '</span></summary>' + linkedRequest(h) + '<p>' + esc(next) + '</p><p class="muted">' + esc(h.impact) + ' If nothing happens: ' + esc(h.waiting) + '</p>' +
    (proof ? '<p class="muted">Recorded: ' + esc(h.changed + ' ' + h.move) + '</p><button data-nav="review" data-stack="' + esc(h.stack) + '">Open the stack</button>' : '') +
    '</details>'
  );
}
function slip() {
  const p = state.planning_view,
    [first, ...rest] = p.slips;
  return (
    '<section class="card" id="slip"><h3>Likeliest slip</h3>' +
    (first
      ? '<p><strong>' +
        esc(first.title) +
        '</strong>' +
        (first.holder ? ' · waiting on ' + esc(first.holder) : '') +
        '</p><p>' +
        esc(first.text) +
        '</p>' +
        (first.certain ? '' : '<p class="muted">Possible, not certain: the best recorded case is on time.</p>')
      : '<p>Nothing recorded points to a slip.</p>') +
    (rest.length
      ? '<details id="other-slips"><summary>' +
        rest.length +
        ' more</summary>' +
        list(rest.map(s => s.title + ': ' + s.text)) +
        '</details>'
      : '') +
    '<p class="muted">' +
    esc(p.slip_basis + ' Times are in: ' + p.units) +
    '</p></section>'
  );
}
function dates({ milestones: m }) {
  const say = v => (v === null ? 'no date set' : num(v));
  return '<p>Code complete: ' + say(m.code_complete) + ' · Launch: ' + say(m.launch) + '</p>';
}
function forecast() {
  const p = state.planning_view,
    f = p.forecast;
  if (!f)
    return '<section class="card"><h3>Forecast</h3><p>No estimates recorded, so there is no forecast.</p>' + dates(p) + '</section>';
  const possible = f.condition.status !== 'unavailable',
    cells = plan => {
      const fast = possible ? plan.accelerated : null;
      return ['code_complete', 'launch']
        .map(k => '<td>' + range(plan.ordinary[k]) + '</td><td>' + (fast ? range(fast[k]) : 'Not available') + '</td>')
        .join('');
    },
    row = (title, plan) => '<tr><th scope="row">' + esc(title) + '</th>' + cells(plan) + '</tr>',
    titles = Object.fromEntries(state.stacks.map(s => [s.id, s.title])),
    due = k => (p.milestones[k] === null ? 'no date set' : 'due ' + num(p.milestones[k]));
  return (
    '<section class="card" id="forecast"><h3>Forecast</h3><div class="scroll"><table><thead><tr><td></td><th colspan="2" scope="colgroup">Code complete · ' +
    esc(due('code_complete')) +
    '</th><th colspan="2" scope="colgroup">Launch · ' +
    esc(due('launch')) +
    '</th></tr><tr><td></td>' +
    '<th scope="col">Ordinary</th><th scope="col">Accelerated</th>'.repeat(2) +
    '</tr></thead><tbody>' +
    Object.entries(f.stacks)
      .map(([id, plan]) =>
        row((titles[id] || id) + (plan.merged ? ' (merged)' : plan.covered ? '' : ' (not in the reviewer block)'), plan),
      )
      .join('') +
    row('Whole project', f) +
    '</tbody></table></div><p>Working plan: <strong>' +
    esc(p.working_mode) +
    '</strong>. Accelerated: ' +
    esc(f.condition.text) +
    '</p>' +
    (f.unforecast_stacks.length
      ? '<p class="warn">Not included, because no estimate is recorded: ' +
        esc(f.unforecast_stacks.map(id => titles[id]).join(', ')) +
        '</p>'
      : '') +
    '<p class="muted">' +
    esc(f.label + '. Times are in: ' + p.units) +
    '</p></section>'
  );
}
function briefing() {
  const p = state.planning_view,
    heads = p.heads_up;
  if (!heads.length) return '';
  return (
    '<section class="card" id="briefing"><h3>Holding up this project</h3>' + heads.map(briefingCard).join('') +
    (p.heads_total > heads.length ? '<p class="muted">These are the first ' + heads.length + ' of ' + p.heads_total + '.</p>' : '') + '</section>'
  );
}
const canMerge = i => i.ready && i.step === 'merge' && i.checks !== 'pending';
function stageOf(i) {
  if (i.status === 'merged') return 'merged';
  if (['closed', 'absorbed'].includes(i.status)) return 'closed';
  if (i.unknown) return 'unknown';
  if (i.step === 'fix_checks' || i.checks === 'failing') return 'failing';
  if (i.step === 'fix') return 'fix';
  if (i.draft) return 'draft';
  return canMerge(i) ? 'ready' : { write: 'planned', review: 'review' }[i.step] || 'approved';
}
/** The items of one stack or plan, in the order they were declared. */
const itemsOf = container => {
  const o = state.merge_order,
    order = state.stack === container ? state.artifacts[state.current_revision].prs.map(p => p.id) : null,
    items = [...o.finished, ...o.items].filter(i => i.container === container);
  return order ? items.sort((a, b) => order.indexOf(a.id) - order.indexOf(b.id)) : items.sort((a, b) => a.id.localeCompare(b.id, undefined, { numeric: true }));
};
const numberOf = i => ((i.pull_request && samePull(i.pull_request).match(/#\d+$/)?.[0]) || i.id);
function strip(container) {
  return stripHtml(itemsOf(container).map(i => ({
    key: i.ref, name: numberOf(i), title: i.title, href: i.href, stage: stageOf(i),
    text: STEPS[i.step] ? STEPS[i.step] + (i.waiting_on.length ? ', after ' + i.waiting_on.join(', ') : '') : i.status,
  })));
}
const explainLink = stack => '<a href="/stack-brief?project=' + encodeURIComponent(state.project.id) + '&amp;stack=' + encodeURIComponent(stack) + '">Explain this stack</a>';
/** Stacks that only the sources know, such as those on the code host that nobody recorded here. */
function reportedStacks() {
  const rows = state.reported_stacks ?? [];
  return !rows.length ? '' : '<section class="card" id="reported-stacks"><h3>Stacks on the code host</h3><ul>' + rows.map(s =>
    '<li>' + esc(s.id) + ' <span class="muted">' + s.open + ' open pull request' + (s.open === 1 ? '' : 's') + ' · ' + explainLink(s.id) + '</span></li>').join('') + '</ul></section>';
}
function stackTable() {
  const row = s => {
    const blocked = s.gates.filter(g => g.status === 'blocked'),
      names = [...new Set(blocked.map(g => person(g.active_reviewer.reviewer_id, g.yours)))];
    const review = s.closed ? closedText(s.closed) : !s.gates.length ? '' : blocked.length ? 'Launch review waits for ' + names.join(', ') : 'Launch review is ready';
    return (
      '<div class="stack" data-key="' + esc(s.id) + '"><h4><button class="link" data-nav="review" data-stack="' + esc(s.id) + '">' + esc(s.title) + '</button> <span class="muted">' +
      esc([s.owner, s.merged + ' of ' + s.prs + ' merged', review].filter(Boolean).join(' · ')) +
      (s.closed || !state.inbox_context ? '' : ' · ' + explainLink(s.id)) + '</span></h4>' +
      (s.changed_interfaces.length ? '<p class="warn">Check it again: ' + esc(s.changed_interfaces.map(c => c.contract + ' is now ' + c.current_revision).join(', ')) + '</p>' : '') +
      (s.closed ? '' : strip(s.id)) + '</div>'
    );
  };
  const [open, ended] = [state.stacks.filter(s => !s.closed), state.stacks.filter(s => s.closed)];
  return (
    '<section class="card" id="stacks"><h3>Code stacks</h3>' + open.map(row).join('') +
    (state.stacks.length ? '' : '<p>None yet. To follow pull requests only, <button class="link" data-nav="order">add a plan to the merge order</button>. Add a stack when its code needs a recorded launch review.</p>') +
    (ended.length ? '<details id="ended-stacks"><summary>' + ended.length + ' ended</summary>' + ended.map(row).join('') + '</details>' : '') +
    '<details id="add-stack"><summary>Add a code stack</summary><p>One JSON object with id, title, artifact, scopes, requirements and providers. See docs/CONTRACT.md.</p><label>Stack JSON <textarea id="stack-json"></textarea></label><label>New reviewer seats JSON (optional) <textarea id="stack-reviewers"></textarea></label><label>Reason <input id="stack-reason"></label>' +
    btn('Add code stack', 'add_stack') +
    '</details></section>'
  );
}
function closedText(closed) {
  return closed.outcome === 'absorbed'
    ? 'Absorbed by ' + (closed.absorbed_by || 'other work') + '. ' + closed.reason
    : 'Closed. ' + closed.reason;
}
function dependencies() {
  const ds = state.planning_view.dependency_views;
  return (
    '<section class="card" id="dependencies"><h3>Answers from other people</h3>' +
    (ds.length
      ? '<div class="scroll"><table><thead><tr><th>Question</th><th>Who has it</th><th>Needed</th><th>Expected</th></tr></thead><tbody>' +
        ds
          .map(
            d =>
              '<tr><td>' +
              esc(d.question) +
              (d.requester ? '<br><small>Asked by ' + esc(d.requester) + '</small>' : '') +
              '</td><td>' +
              esc(person(d.holder, d.yours)) +
              '</td><td>' +
              esc(d.needed_label) +
              '</td><td>' +
              (d.status === 'answered'
                ? 'Answered' + (d.answer ? ': ' + esc(d.answer) : '')
                : esc(d.expected_label) + (d.late_by ? ' <span class="tag">' + num(d.late_by) + ' late</span>' : '')) +
              '</td></tr>',
          )
          .join('') +
        '</tbody></table></div>'
      : '<p>None recorded.</p>') +
    (ds.some(d => d.status === 'waiting')
      ? '<details id="answer-form"><summary>Record an answer</summary><label>Question <select id="answer-dependency">' +
        opts(ds.filter(d => d.status === 'waiting').map(d => [d.id, d.question])) +
        '</select></label><label>What the answer was <textarea id="answer-text"></textarea></label>' +
        prov('answer') +
        btn('Record this answer', 'record_answer') +
        '</details>'
      : '') +
    '</section>'
  );
}
function planTable() {
  const { plans } = state.merge_order;
  if (!plans.length) return '';
  const row = p => {
    const items = itemsOf(p.id);
    return '<div class="stack" data-key="' + esc(p.id) + '"><h4>' + esc(p.title) + ' <span class="muted">' +
      esc([p.owner, items.filter(i => i.status === 'merged').length + ' of ' + items.length + ' merged'].filter(Boolean).join(' · ')) + '</span></h4>' + strip(p.id) + '</div>';
  };
  return '<section class="card" id="plans"><h3>Plans</h3>' + plans.map(row).join('') + '</section>';
}
function approvals() {
  const mine = state.stacks.flatMap(s => s.gates.filter(g => g.status === 'blocked' && g.yours && !s.closed).map(g => ({ ...g, stack: s })));
  if (!mine.length) return '';
  return '<section class="card" id="your-approvals"><h3>Waiting for your approval</h3>' + list(mine.map(g => g.stack.title + ': ' + g.scope)) + '</section>';
}
const neverRead = r => !r.read_at && r.name !== 'store';
const planned = o => o.items.length || o.finished.length;
/** Why some items say "Not known", and what the person can do about it. */
const unknownText = count =>
  !count ? '' : '<p class="warn">' + count + (count === 1 ? ' item of a code stack has' : ' items of code stacks have') +
    ' no pull request linked, so this page does not know whether ' + (count === 1 ? 'it' : 'they') + ' can merge. An item is linked by itself when only one pull request in its stack has exactly its title. If the item was changed after it was first recorded, a merged pull request has to be linked by hand. ' +
    (state.local_operations === false ? '' : 'Link the others under “Link to real pull requests” in the merge order.') + '</p>';
/** Open pull requests that were read but belong to no plan or stack. Without this, an empty plan looks like nothing to do. */
function uncovered() {
  const rows = state.merge_order.uncovered,
    one = rows.length === 1;
  if (!rows.length) return '';
  const item = r =>
      '<li>' + (r.href ? '<a href="' + esc(r.href) + '" rel="noreferrer">' + esc(r.title) + '</a>' : esc(r.title)) + ' <span class="muted">' +
      esc([r.pull_request, state.stacks.find(s => s.id === r.stack)?.title, person(r.author, r.yours), r.draft ? 'draft' : r.status, r.blocker || (r.checks ? 'checks ' + r.checks : '')].filter(Boolean).join(' · ')) + '</span></li>',
    items = part => '<ul>' + part.map(item).join('') + '</ul>',
    few = rows.length <= 12 ? rows : rows.slice(0, 10);
  return (
    '<section class="card" id="uncovered"><h3>Not in the merge order yet</h3><p>' + rows.length + (one ? ' open pull request is' : ' open pull requests are') +
    ' linked to no item of a plan or stack, so the merge order leaves ' + (one ? 'it' : 'them') + ' out.</p>' + items(few) +
    (few.length < rows.length ? '<details id="uncovered-rest"><summary>The other ' + (rows.length - few.length) + '</summary>' + items(rows.slice(few.length)) + '</details>' : '') +
    (state.local_operations === false
      ? ''
      : place.view === 'order'
        ? '<p class="muted">Add a plan with them below' + (linkForm(state.merge_order) ? ', or link them to items that are already here' : '') + '.</p>'
        : '<button data-nav="order">Add them to a plan</button>') + '</section>'
  );
}
/** The first things to merge, without opening the whole order. */
function nextToMerge() {
  const o = state.merge_order,
    now = o.items.filter(canMerge),
    unknown = o.items.filter(i => i.unknown).length;
  return (
    '<section class="card" id="next"><h3>Merge order</h3><p>' + (planned(o) ? o.items.length + ' left to merge, ' + now.length + ' can merge now' + (o.reads.some(neverRead) ? ' as far as is recorded here' : '') : 'Nothing is planned yet') +
    (unknown ? ', ' + unknown + ' not known' : '') +
    (o.problems.length ? ', ' + o.problems.length + ' to settle' : '') +
    (o.disagreements.length ? ', ' + o.disagreements.length + ' where a source says something else than what is recorded' : '') + '.</p>' +
    (now.length ? '<ol>' + now.slice(0, 5).map(i => '<li>' + esc(numberOf(i)) + ' ' + (i.href ? '<a href="' + esc(i.href) + '" rel="noreferrer">' + esc(i.title) + '</a>' : esc(i.title)) +
      ' <span class="muted">' + esc(person(i.owner, i.yours) + (i.unblocks ? ' · ' + i.unblocks + ' wait for it' : '')) + '</span></li>').join('') + '</ol>' : '') +
    unknownText(unknown) +
    (o.items.length || o.finished.length || o.plans.length ? '<button data-nav="order">Open the merge order</button>' : '<button data-nav="order">Add a plan</button>') + '</section>'
  );
}
function board() {
  const sc = state.scenario,
    p = state.planning_view,
    dated = p.forecast || p.slips.length || Object.values(p.milestones).some(v => v !== null);
  return (
    readsNow() +
    briefHtml() +
    approvals() +
    nextToMerge() +
    uncovered() +
    stackTable() +
    reportedStacks() +
    planTable() +
    briefing() +
    (dated ? slip() + forecast() : '') +
    (p.dependency_views.length ? dependencies() : '') +
    '<p class="muted">' + [dated ? '' : 'No dates or estimates are recorded, so there is no forecast.', p.dependency_views.length ? '' : 'No questions to other people are recorded.'].filter(Boolean).join(' ') + '</p>' +
    '<details id="tracked"><summary>Workstreams and tracked work</summary><h4>Workstreams</h4>' +
    (sc.workstreams.length ? list(sc.workstreams.map(w => w.title + ' · ' + (w.due || 'no date set'))) : '<p>None recorded.</p>') +
    '<h4>Tracked work</h4>' +
    list(sc.work_items.map(w => w.id + ' · ' + w.title + ' · ' + w.workstream + (w.dependencies.length ? ' · after ' + w.dependencies.join(', ') : ''))) + '</details>'
  );
}
const STEPS = {
  merge: 'Merge',
  merging: 'Merging by itself',
  review: 'Review',
  fix_checks: 'Fix the failing checks',
  fix: 'Fix what blocks it',
  write: 'Write',
  link: 'Not known',
};
// Everyone the step waits for, so your name is never lost in a list.
const waitsFor = i => (i.your_step ? person(null, true) + (i.people.length > 1 ? ' and others' : '') : person(i.person));
/** What a typed plan says when the source says something else. */
function typed(i) {
  if (!i.source) return i.pull_request && !state.merge_order.reads.some(r => r.name === 'store') ? 'No source reports ' + i.pull_request + ' yet' : '';
  const { status, checks } = i.recorded,
    says = [];
  // A stack that is not merged or ended here is simply not recorded further, which is ordinary.
  if (status !== i.reported.status && status !== 'planned' && !(i.kind === 'stack' && ['open', 'approved'].includes(status))) says.push(status);
  if (checks && i.reported.checks && checks !== i.reported.checks) says.push('checks ' + checks);
  return says.length ? (i.kind === 'stack' ? 'Recorded here: ' : 'The plan says ') + says.join(', ') : '';
}
function mergeRow(i) {
  const status =
    i.wave === null
      ? 'No place yet'
      : i.waiting_on.length
        ? i.waiting_on.join(', ')
        : i.ready
          ? 'Nothing'
          : 'See “To settle”';
  return (
    '<tr data-ref="' +
    esc(i.ref) +
    '"><td>' +
    i.position +
    '</td><th scope="row">' +
    (i.href ? '<a href="' + esc(i.href) + '" rel="noreferrer">' + esc(i.title) + '</a>' : esc(i.title)) +
    '<br><small>' +
    esc(i.ref) +
    (i.pull_request ? ' · ' + esc(i.pull_request) : '') +
    '</small></th><td>' +
    esc(person(i.owner, i.yours)) +
    '</td><td class="step">' +
    esc(i.step !== 'merge' ? STEPS[i.step] : !i.ready ? 'Approved, not yet' : i.checks === 'pending' ? 'Merge when its checks pass' : STEPS.merge) +
    (!['merging', 'link'].includes(i.step) && (i.step !== 'merge' || i.ready) ? '<br><small>' + esc(waitsFor(i)) + '</small>' : '') +
    [i.blocker, i.note, typed(i)].map(v => (v ? '<br><small>' + esc(v[0].toUpperCase() + v.slice(1)) + '</small>' : '')).join('') +
    '</td><td data-label="After: "' + (status === 'Nothing' ? ' class="none"' : '') + '>' +
    esc(status) +
    '</td><td data-label="Holds up: "' + (i.unblocks ? '' : ' class="none"') + '>' +
    i.unblocks +
    '</td></tr>'
  );
}
function disagreements(o) {
  if (!o.disagreements.length) return '';
  return (
    '<section class="warn" id="disagreements"><h3>What is recorded here and the source disagree</h3><ul>' +
    o.disagreements
      .map(
        d =>
          '<li>' +
          esc(d.ref + ': ' + d.text) +
          ' ' +
          (d.kind === 'plan'
            ? btn(
                'Change the plan to ' + d.reported,
                'accept_reported',
                'data-plan="' + esc(d.container) + '" data-item="' + esc(d.id) + '" data-status="' + esc(d.reported) + '"',
              )
            : '') +
          '</li>',
      )
      .join('') +
    '</ul></section>'
  );
}
const whenRead = t => new Date(t).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
function reads(o) {
  const matched = [...o.items, ...o.finished].filter(i => i.matched).length;
  const items = o.items.length + o.finished.length,
    when = t => (t ? 'last read ' + whenRead(t) : 'never read in full'),
    say = r => (!r.items && neverRead(r) && !r.error ? unreadText(r) : r.items ? r.items + ' of ' + items + ' pull requests get their status from ' + r.name + ', ' + when(r.read_at) + '.' : '');
  return o.reads
    .map(
      r =>
        '<p class="' + (r.error ? 'warn' : 'muted') + '">' +
        esc([say(r), r.error ? 'Problem reading ' + r.name + ': ' + r.error : ''].filter(Boolean).join(' ')) +
        '</p>',
    )
    .join('') + (matched ? '<p class="muted">' + matched + (matched === 1 ? ' of them was' : ' of them were') + ' linked to an item of a stack by title. A link that you record counts for more.</p>' : '');
}
const OLD = 3600e3; // Milliseconds after which a status may well be out of date.
const unreadText = r => 'Nothing has been read from ' + r.name + ' yet, so this shows only what is recorded here.';
/** How far to trust what a source reported, for the pages that only show the result. */
function readsNow() {
  return state.merge_order.reads.map(r => {
    if (neverRead(r) && !r.error) return '<p class="warn">' + esc(unreadText(r)) + '</p>';
    const old = r.read_at && Date.now() - new Date(r.read_at) > OLD;
    if (r.error || old || !r.read_at) {
      return '<p class="warn">Statuses from ' + esc(r.name) + ' may be out of date: ' +
        esc((r.read_at ? 'last read ' + whenRead(r.read_at) : 'never read in full') + '.' + (r.error ? ' ' + r.error : '')) + '</p>';
    }
    return '<p class="muted">Statuses from ' + esc(r.name) + ', last read ' + esc(whenRead(r.read_at)) + '.</p>';
  }).join('');
}
const FIRST = 20; // Rows of the merge order shown at first.
function order() {
  const o = state.merge_order,
    who = o.owners.some(w => w.owner === place.who) ? place.who : null,
    shown = o.items.filter(i => !who || i.owner === who || i.people.includes(who)),
    cut = place.all || shown.length <= FIRST + 5 ? shown : shown.slice(0, FIRST),
    refs = [...o.items, ...o.finished].map(i => i.ref),
    ref = (id, label) => '<label>' + label + ' <input id="' + id + '" list="refs" autocomplete="off"></label>';
  return (
    '<p class="muted">Every stack and plan in one order: what others need first, then whatever holds up the most. This page never merges anything.</p>' +
    (o.problems.length
      ? '<section class="warn" id="problems"><h3>To settle</h3>' + list(o.problems.map(p => p.text)) + '</section>'
      : '') +
    disagreements(o) +
    reads(o) +
    unknownText(o.items.filter(i => i.unknown).length) +
    uncovered() +
    '<section class="card"><h3>By person</h3><div class="scroll"><table><thead><tr><th>Owner</th><th>Left</th><th>Can merge now</th><th>Not known</th><th>Merged</th><th>First in order</th></tr></thead><tbody>' +
    o.owners
      .map(
        w =>
          '<tr><th scope="row">' +
          esc(person(w.owner, w.yours)) +
          '</th><td>' +
          w.remaining +
          '</td><td>' +
          w.can_merge +
          '</td><td>' +
          w.unknown +
          '</td><td>' +
          w.merged +
          '</td><td>' +
          esc(w.next || 'Done') +
          '</td></tr>',
      )
      .join('') +
    '</tbody></table></div></section><label>Show work for <select id="who" data-nav>' +
    opts([['', 'Everyone'], ...o.owners.map(w => [w.owner, person(w.owner, w.yours)])], who || '') +
    '</select></label><section class="card"><div class="scroll"><table id="merge-order"><thead><tr><th>#</th><th>Pull request</th><th>Owner</th><th>Next step</th><th>Merges after</th><th>Holds up</th></tr></thead><tbody>' +
    (cut.map(mergeRow).join('') || '<tr><td colspan="6">' + (planned(o) ? 'Nothing left to merge.' : 'Nothing is planned yet.') + '</td></tr>') +
    '</tbody></table></div>' + (cut.length < shown.length ? '<button data-all>Show the other ' + (shown.length - cut.length) + '</button>' : '') + '</section><details id="finished"><summary>' +
    o.finished.length +
    ' finished</summary>' +
    list(
      o.finished.map(
        i => i.ref + ' · ' + i.title + ' · ' + i.status + (i.absorbed_by ? ' by ' + i.absorbed_by : '') + ' · ' + i.owner + (typed(i) ? ' · ' + typed(i) : ''),
      ),
    ) +
    '</details><datalist id="refs">' +
    refs.map(r => '<option value="' + esc(r) + '"></option>').join('') +
    '</datalist><details id="link-form"' +
    (o.problems.length ? ' open' : '') +
    '><summary>Decide which goes first</summary>' +
    ref('link-before', 'Merge this first') +
    ref('link-after', 'Then this') +
    '<label>Reason <input id="link-reason"></label>' +
    btn('Record this order', 'order_items') +
    o.links
      .map(
        l =>
          '<p>' +
          esc(l.before + ' before ' + l.after + ': ' + l.reason) +
          ' ' +
          btn('Remove', 'unorder_items', 'data-before="' + esc(l.before) + '" data-after="' + esc(l.after) + '"') +
          '</p>',
      )
      .join('') +
    '</details>' +
    (o.plans.length
      ? '<details id="items-form"><summary>Update items in a plan</summary><label>Plan <select id="items-plan">' +
        opts(o.plans.map(p => [p.id, p.title + ' (' + p.owner + ')'])) +
        '</select></label><label>Item IDs, separated by commas <input id="items-ids"></label><label>Status <select id="items-status">' +
        opts([['', 'Leave as it is'], ...['planned', 'open', 'approved', 'merged', 'absorbed', 'closed'].map(v => [v, v])]) +
        '</select></label>' +
        ref('items-absorbed', 'Absorbed by (only for absorbed)') +
        '<label>Checks <select id="items-checks">' +
        opts([['', 'Leave as it is'], ...['passing', 'failing', 'pending'].map(v => [v, v])]) +
        '</select></label><label>How you know <input id="items-reason"></label>' +
        btn('Record this update', 'update_plan_items') +
        '</details>'
      : '') +
    linkForm(o) +
    planForm(o)
  );
}
function planForm(o) {
  return (
    '<details id="plan-form"' + (o.items.length || o.finished.length || o.plans.length ? '' : ' open') + '><summary>Add a plan</summary>' +
    '<p>Paste a list with one pull request on each line, the first to merge at the top. A line can be a title, a number such as #41, an address, or both. “[x]” or “(merged)” marks one that is merged.</p>' +
    '<label>Title <input id="text-title" maxlength="200"></label><label>Whose plan <input id="text-owner" maxlength="200" value="' + esc(state.owner || '') + '"></label>' +
    '<label>Repository, for numbers alone <input id="text-repo" placeholder="owner/name"></label>' +
    '<label>The list <textarea id="text-list" placeholder="#41 Add the record&#10;#42 Read it everywhere"></textarea></label>' +
    '<label><input type="checkbox" id="text-chain" checked> Each one needs the one above it</label>' +
    '<label>Where it came from <input id="text-reason"></label><div id="text-preview" role="status"></div>' + btn('Add this plan', 'add_text_plan') +
    '<details id="plan-json-form"><summary>Use a JSON file, or replace a plan</summary>' +
    list(o.plans.map(p => p.title + ' · ' + p.owner + ' · ' + p.items + ' items · ' + (p.as_of || 'no date recorded'))) +
    '<p>One JSON object with id, title, owner, as_of and items. A plan with the same id is replaced. See docs/CONTRACT.md.</p><label>Choose a file <input type="file" data-plan-file accept=".json,application/json"></label><label>Plan JSON <textarea id="plan-json"></textarea></label><label>Where it came from <input id="plan-reason"></label><label><input type="checkbox" id="plan-unmerged"> Items recorded as merged are no longer merged</label>' +
    btn('Record this plan', 'import_plan') +
    '</details></details>'
  );
}
/** What would be recorded, shown while the person types. */
function preview() {
  if ($('text-preview')) {
    const { items, problems } = parsePlan($('text-list').value, { repo: $('text-repo').value.trim(), chain: $('text-chain').checked });
    $('text-preview').innerHTML = items.length || problems.length
      ? '<p>' + items.length + ' items, ' + items.filter(i => i.pull_request).length + ' with a pull request, ' + items.filter(i => i.status === 'merged').length + ' merged. ' +
        ($('text-chain').checked ? 'Each one waits for the one above it.' : 'They can merge in any order.') + '</p>' + problems.map(t => '<p class="warn">' + esc(t) + '</p>').join('') +
        '<ol class="preview">' + items.map(i => '<li>' + esc([i.title, i.pull_request, i.status === 'merged' ? 'merged' : ''].filter(Boolean).join(' · ')) + '</li>').join('') + '</ol>'
      : '';
  }
  if ($('pulls-preview')) {
    const { links, problems } = readPulls(),
      items = Object.fromEntries(itemsOf($('pulls-in').value).map(i => [i.id, i])),
      instead = i => (i?.pull_request || i?.url ? ', instead of ' + (i.pull_request || i.url) : '');
    $('pulls-preview').innerHTML = problems.map(t => '<p class="warn">' + esc(t) + '</p>').join('') +
      list(Object.entries(links).map(([id, pull]) => id + ' ' + (items[id]?.title || '') + ' is ' + pull + instead(items[id])));
  }
}
const readPulls = () => matchPulls($('pulls-list').value, itemsOf($('pulls-in').value).filter(i => !i.pull_request && !i.url).map(i => i.id));
/** Each item is linked to its real pull request once. After that nobody types its status. */
function linkForm(o) {
  const groups = [...state.stacks.filter(s => !s.closed), ...o.plans];
  if (!groups.length) return '';
  const all = [...o.items, ...o.finished],
    left = id => all.filter(i => i.container === id && !i.pull_request && !i.url).length;
  return (
    '<details id="pulls-form"><summary>Link to real pull requests</summary><p>A linked item takes its status, checks and reviewers from the source.</p><label>Stack or plan <select id="pulls-in">' +
    opts(groups.map(g => [g.id, g.title + ' (' + left(g.id) + ' not linked)'])) +
    '</select></label><label>The pull requests, the first to merge at the top. A range works too, and an item ID in front of one names its item <textarea id="pulls-list" placeholder="owner/name#41 to #56"></textarea></label><div id="pulls-preview" role="status"></div><label>How you know <input id="pulls-reason"></label>' +
    btn('Link these', 'link_pull_requests') +
    '</details>'
  );
}
/** Who has to approve what. Changing a reviewer is common, so it is here and not under the records by hand. */
function signOffs() {
  const gates = state.launch_review.gates;
  if (state.closed || !gates.length) return '';
  return (
    '<section class="card" id="sign-offs"><h3>Launch review</h3><ul class="plain">' +
    gates.map(g => '<li><span class="tag ' + (g.status === 'blocked' ? 'warn' : 'good') + '">' + (g.status === 'blocked' ? 'Waiting' : 'Ready') + '</span> ' +
      esc(gateApproval(g) + (g.evidence_present ? '' : '. Its check is not recorded')) + '</li>').join('') +
    '</ul><details id="reviewer-form"><summary>Change a reviewer</summary><label>Whom to replace <select id="replacement-seat">' +
    opts(Object.values(state.reviewers).map(r => [r.id, r.reviewer_id + ' (' + r.id + ')'])) +
    '</select></label><label>New reviewer <input id="replacement-id" maxlength="200"></label><label>Reason <input id="replacement-reason"></label>' +
    (several() ? '<p class="muted">This changes the reviewer for every stack that uses this role. Earlier approvals stay on record but no longer count.</p>' : '') +
    btn('Change the reviewer', 'replace_reviewer') + '</details></section>'
  );
}
function closing() {
  if (state.closed)
    return (
      '<section class="card" id="closed"><h3>This stack has ended</h3><p>' +
      esc(closedText(state.closed)) +
      '</p><p class="muted">Its history stays here.</p><label>Reason to reopen <input id="reopen-reason"></label>' +
      btn('Reopen this stack', 'reopen_stack') +
      '</section>'
    );
  return (
    '<details class="card" id="close-form"><summary>End this stack without merging it</summary><p>Use this when other work replaced it or it is no longer wanted. It stops asking for approvals, and work that waited for it waits for the replacement instead.</p><label>Outcome <select id="close-outcome"><option value="absorbed">Absorbed by other work</option><option value="closed">Closed, not replaced</option></select></label><label>Absorbed by: a stack, plan or item, or empty if it is not recorded here <input id="close-into" list="refs" autocomplete="off"></label><datalist id="refs">' +
    [
      ...state.stacks.filter(s => s.id !== state.stack).map(s => s.id),
      ...state.merge_order.plans.map(p => p.id),
      ...[...state.merge_order.items, ...state.merge_order.finished]
        .filter(i => i.container !== state.stack)
        .map(i => i.ref),
    ]
      .map(r => '<option value="' + esc(r) + '"></option>')
      .join('') +
    '</datalist><label>Reason <input id="close-reason"></label>' +
    btn('End this stack', 'close_stack') +
    '</details>'
  );
}
function review() {
  if (!state.stacks.length)
    return '<p>This project has no code stack yet. You can add one on the project board.</p>';
  const a = state.artifacts[revision],
    sc = state.scenario,
    packets = Object.values(state.packets).reverse(),
    evs = state.evidence_views;
  const summary = state.stacks.find(s => s.id === state.stack);
  return (
    (several()
      ? '<label>Code stack <select id="stack" data-nav>' +
        opts(
          state.stacks.map(s => [s.id, s.title + (s.closed ? ' (' + s.closed.outcome + ')' : '')]),
          state.stack,
        ) +
        '</select></label>'
      : '') +
    (revision !== state.current_revision
      ? '<p class="warn">You are looking at ' +
        esc(revision) +
        '. The current revision is ' +
        esc(state.current_revision) +
        '.</p>'
      : '') +
    readsNow() + '<section class="card" id="stack-now"><h3>' + esc(state.stack_title) + ' <span class="muted">' + summary.merged + ' of ' + summary.prs + ' merged</span></h3>' +
    (state.closed ? '' : strip(state.stack)) + '</section>' +
    signOffs() + closing() + independentStatuses() +
    '<h3 class="by-hand">Record by hand</h3><p class="muted">For facts that no source reports. Everything here is kept with who saw it, and nothing is ever merged, launched or changed elsewhere.</p>' +
    '<details class="card" id="pr-packets"><summary>What each pull request does (' + a.prs.length + ')</summary>' +
    a.prs
      .map(
        p =>
          '<details class="card" id="pr-' +
          esc(p.id) +
          '"><summary>' +
          esc(p.id + ' · ' + p.title) +
          '</summary><p>Intent: ' +
          esc(p.intent) +
          '</p><pre>' +
          esc(p.patch) +
          '</pre><p>Prerequisites: ' +
          esc(p.prerequisites.join(', ') || 'none') +
          '</p><p>Effect after merge: ' +
          esc(p.after_merge) +
          '</p><p>Safe intermediate expectation: ' +
          esc(p.intermediate_expectation) +
          '</p></details>',
      )
      .join('') +
    '</details><details class="card" id="hand-checks"><summary>Checks and approvals</summary><div class="fields"><label>Revision <select id="revision" data-nav>' +
    opts(
      Object.keys(state.artifacts).map(k => [k, k]),
      revision,
    ) +
    '</select></label><label>Part of the stack <select id="scope" data-nav>' +
    opts(
      ['stack', ...Object.keys(a.scope_revisions)].map(k => [
        k,
        k + (a.scope_revisions[k] ? ' @ ' + a.scope_revisions[k] : ''),
      ]),
      scope,
    ) +
    '</select></label></div><h4>Checks</h4><p>Only checks that this project declares can run. One without a program for it stays unverified.</p>' +
    btn('Check that the descriptions are complete', 'reviewability') +
    btn('Run the declared check on paper', 'verify-paper') +
    btn('Run the declared program', 'verify-executable') +
    evs
      .map(
        e =>
          '<details id="evidence-' +
          esc(e.id) +
          '"><summary>' +
          esc(
            e.id +
              ' · ' +
              e.kind +
              ' · ' +
              e.scope +
              ' · ' +
              e.artifact_revision +
              ' · ' +
              e.status +
              ' · ' +
              e.relationship,
          ) +
          '</summary><p>Provider: ' +
          esc(e.provider || 'undeclared') +
          ' · runner: ' +
          esc(e.runner) +
          '</p><p>Artifact digest ' +
          esc(e.artifact_digest) +
          '<br>Scope digest ' +
          esc(e.scope_digest) +
          '<br>Input digest ' +
          esc(e.input_digest || 'missing') +
          '</p><p>Provenance: ' +
          esc(typeof e.provenance === 'object' ? JSON.stringify(e.provenance) : e.provenance) +
          '</p><p>' +
          esc(e.reason || e.limitation) +
          '</p>' +
          list(e.checks.map(c => c.name + ': ' + c.passed)) +
          '</details>',
      )
      .join('') +
    '<details id="provider-form"><summary>Give a check new input</summary><p>Giving input is not a pass. Run the check afterwards.</p><label>Check ID <input id="provider-id" placeholder="static-paper-v1"></label><label>Input JSON <textarea id="provider-input" placeholder="{&quot;assertions&quot;:[]}"></textarea></label>' +
    prov('provider') +
    btn('Save this input', 'declare_provider_input') +
    '</details><h4>Decision on the design</h4><p>This never counts as a named reviewer’s approval.</p>' +
    Object.values(state.decisions)
      .map(
        d =>
          '<p>' +
          esc(d.id + ' → ' + d.revision + ' · ' + d.type + ' · ' + d.status) +
          (d.status === 'pending'
            ? btn(
                'Approve the design of ' + d.revision,
                'paper-approve',
                'data-decision="' + esc(d.id) + '" data-rev="' + esc(d.revision) + '"',
              )
            : '') +
          '</p>',
      )
      .join('') +
    '<label>Decision to replace <select id="decision-old">' +
    opts(
      Object.values(state.decisions)
        .filter(d => d.status !== 'superseded')
        .map(d => [d.id, d.id + ' @ ' + d.revision]),
      '',
    ) +
    '</select></label><label>ID of the new decision <input id="decision-new" placeholder="D4"></label><label>Reason <input id="decision-reason"></label>' +
    btn('Replace this decision', 'supersede') +
    '<h4>A reviewer’s approval</h4>' +
    '<label>Reviewer <select id="seat">' +
    opts(
      Object.values(state.reviewers).map(r => [r.id, r.id + ' / ' + r.reviewer_id + ' / generation ' + r.generation]),
    ) +
    '</select></label>' +
    btn('Prepare what the reviewer sees', 'make_packet') +
    '<label>Prepared for <select id="packet">' +
    opts(
      packets.map(p => [
        p.id,
        p.id + ' · ' + p.scope + ' @ ' + p.revision + ' · ' + p.reviewer_id + ' generation ' + p.reviewer_generation,
      ]),
      '',
    ) +
    '</select></label><label>Reason <input id="approval-reason"></label>' +
    prov('approval') +
    btn('Approved the design', 'approve-paper') +
    btn('Approved how it works', 'approve-functional') +
    btn('Withheld approval', 'withhold-functional') +
    '<details id="packets"><summary>Everything prepared and approved so far</summary>' +
    packets.map(p => '<pre>' + esc(JSON.stringify(p, null, 2)) + '</pre>').join('') +
    list(
      state.approvals.map(
        p =>
          p.id +
          ' · ' +
          p.seat +
          ' / ' +
          p.reviewer_id +
          ' generation ' +
          p.reviewer_generation +
          ' · ' +
          p.scope +
          ' @ ' +
          p.revision +
          ' · ' +
          p.approval_type +
          ' ' +
          p.status +
          ' · ' +
          p.reason,
      ),
    ) +
    '</details></details><details class="card" id="hand-merge"><summary>A pull request was merged</summary><label>Pull request <select id="merge-pr">' +
    opts(
      a.prs.map(p => [p.id, p.id]),
      a.prs[0].id,
    ) +
    '</select></label>' +
    prov('merge') +
    btn('Record this merge', 'record_merge') +
    '<p>Recorded for ' +
    esc(revision) +
    ': ' +
    esc(Object.keys(state.merges[revision] || {}).join(', ') || 'none') +
    '</p></details><details class="card" id="hand-rollout"><summary>It was launched, or not</summary><label>Revision that was seen <input id="observed-revision" value="' +
    esc(revision) +
    '"></label><label>What was seen <select id="observed-status" required><option value="" selected disabled>Choose…</option><option value="launched">It is launched</option><option value="not_launched">It is not launched</option><option value="unknown">Unknown</option></select></label>' +
    prov('rollout') +
    btn('Record what was seen', 'record_launch_observation') +
    '</details><details class="card" id="hand-reshape"><summary>Start a new revision of the stack</summary><p>It copies the pull requests as they are, or takes the ones you give below. Checks and approvals start again.</p><label>New revision ID <input id="reshape-id" placeholder="SIM-v4"></label><label>Reason <input id="reshape-reason"></label><label><input type="checkbox" id="reshape-authority"> I approve a new version of content that was fixed</label><label>New content as JSON (optional) <textarea id="reshape-artifact" placeholder="Leave empty to keep the same pull requests"></textarea></label>' +
    btn('Start the new revision', 'reshape') +
    '</details>'
  );
}
function interfaces() {
  const p = state.planning_view,
    names = Object.entries(p.contracts || {}),
    stale = p.exposure.consumers;
  if (!names.length) return '';
  return (
    '<section class="card" id="interfaces"><h3>Shared interfaces</h3>' +
    list(names.map(([name, current]) => name + ' · now ' + current)) +
    (stale.length
      ? '<h4>Work to recheck</h4>' +
        list(stale.map(c => c.title + ' used ' + c.contract + ' ' + c.consumed_revision)) +
        '<p>Waiting behind it: ' +
        esc(p.exposure.downstream_waiting.join(', ') || 'nothing') +
        '. Not affected: ' +
        esc(p.exposure.unaffected.join(', ') || 'nothing') +
        '.</p>'
      : '<p>Everything uses the current revisions.</p>') +
    '<details id="interface-form"><summary>Record a change</summary><label>Interface <select id="contract-name">' +
    opts(names.map(([name]) => [name, name])) +
    '</select></label><label>New revision <input id="contract-revision"></label><label>What changed <input id="contract-reason"></label>' +
    btn('Record the new revision', 'update_contract') +
    (stale.length
      ? '<label>Work that was rechecked <select id="recheck-task">' +
        opts(
          stale.map(c => [
            c.task + '|' + c.contract + '|' + c.current_revision,
            c.title + ' against ' + c.contract + ' ' + c.current_revision,
          ]),
        ) +
        '</select></label><label>What you found <input id="recheck-reason"></label>' +
        btn('Record that it still fits', 'reconcile_contract')
      : '') +
    '</details></section>'
  );
}
function plan() {
  const p = state.planning_view,
    c = p.capacity;
  return (
        slip() +
    forecast() +
    interfaces() +
    dependencies() +
    '<section class="card"><h3>Review time that someone offered</h3>' +
    (c
      ? '<pre>' +
        esc(JSON.stringify(c, null, 2)) +
        '</pre>' +
        btn('They confirmed it', 'capacity_confirm') +
        btn('They withdrew it', 'capacity_withdraw')
      : '<p>No reviewer has offered a block.</p>') +
    '<label>Today is day <input id="planning-day" type="number" value="' +
    p.day +
    '"></label>' +
    btn('Set the day', 'planning_tick') +
    '</section><details id="planning-form"><summary>Change dates, estimates and people</summary><p>The whole plan as JSON. See docs/CONTRACT.md.</p><label>Planning JSON <textarea id="planning-json">' +
    esc(JSON.stringify(state.planning)) +
    '</textarea></label><label>Planning change reason <input id="planning-reason"></label>' +
    btn('Record planning change', 'update_planning') +
    '<label>New offer JSON <textarea id="capacity-offer-json" placeholder="{&quot;owner&quot;:&quot;Fictional owner&quot;,&quot;offer_id&quot;:&quot;new-id&quot;,&quot;window&quot;:{&quot;start&quot;:7,&quot;end&quot;:8,&quot;scope&quot;:&quot;whole stack&quot;},&quot;latest_confirmation&quot;:6,&quot;reason&quot;:&quot;new explicit proposal&quot;}"></textarea></label>' +
    btn('Record new named capacity offer', 'capacity_offer') +
    '</details>' +
    (p.dependencies?.length ? '<h3>What depends on what</h3><div class="scroll"><table><tr><th>Dependency</th><th>Type</th><th>Consumed contract</th></tr>' +
    (p.dependencies || [])
      .map(
        e =>
          '<tr><td>' +
          esc(e.source + ' → ' + e.target) +
          '</td><td>' +
          esc(e.type) +
          (e.speculative ? ' · speculative' : '') +
          '</td><td>' +
          esc(e.consumed_revision || 'explicit land gate') +
          '</td></tr>',
      )
      .join('') +
    '</table></div>' : '')
  );
}
function historyView() {
  return (
    (synthetic()
      ? '<p>Import through <code>python3 dashboard.py --scenario scenario.json --data runs/new-case --port 8879</code>. Existing runs cannot be overwritten by another scenario. See docs/CONTRACT.md.</p><p>Scenario digest: ' + esc(state.scenario_digest || 'legacy') + '</p>'
      : '<p>Everything recorded in this project, kept on this computer. Nothing here is ever overwritten. To start another project, see “Start your own project” in docs/CONTRACT.md.</p>') +
    '<p>Journal version ' +
    state.version +
    '. Projections rebuild from append-only records. Missing executable providers stay unverified.</p>' +
    btn('Reconstruct controller from journal', 'restart') +
    '<section class="card"><h3>Records, newest first</h3>' +
    (records
      ? list(
          records.events.map(e =>
            ['#' + e.id, e.kind.replace(/^cc_(v2_)?/, '').replaceAll('_', ' '), e.stack, e.revision, e.reason]
              .filter(Boolean)
              .join(' · '),
          ),
        ) + (records.before ? '<button data-older>Show older records</button>' : '')
      : '<p>Loading…</p>') +
    '</section><details id="scenario-json"><summary>' + (synthetic() ? 'Scenario for this stack' : 'This project as data') + '</summary><pre>' +
    esc(JSON.stringify(state.scenario, null, 2)) +
    '</pre></details>'
  );
}
async function loadRecords(more = false) {
  if (paging) return;
  paging = true;
  const version = state.version;
  try {
    const page = await fetchJson(api('/api/history', { before: more ? records.before : null }));
    if (version === state.version)
      records = { ...page, version, events: more ? [...records.events, ...page.events] : page.events };
    if (place.view === 'history') render();
  } catch (e) {
    note('Unable to load the history: ' + e.message, true);
  } finally {
    paging = false;
  }
  if (state.version !== version && place.view === 'history') loadRecords();
}
const VIEW = { board, review, order, planning: plan, history: historyView };
function header() {
  $('title').textContent = state.project?.title || 'Project';
  $('objective').textContent = state.scenario?.project?.objective || '';
  const open = (state.stacks || []).filter(s => !s.closed),
    count = (n, word) => n + ' of ' + open.length + ' stacks ' + word;
  $('summary').innerHTML =
    (!state.stacks?.length && !state.read_only
      ? (planned(state.merge_order) || !state.merge_order.uncovered.length ? tag(state.merge_order.items.length + ' left to merge') : '') +
        (state.merge_order.uncovered.length ? tag(state.merge_order.uncovered.length + ' not in the merge order') : '')
      : several()
      ? tag(
          count(
            open.filter(s => s.code_status === 'merged').length,
            'merged',
          ),
        ) +
        tag(
          count(
            open.filter(s => s.review_status === 'ready').length,
            'ready for launch',
          ),
        ) +
        (state.stacks.length > open.length ? tag(state.stacks.length - open.length + ' ended') : '')
      : tag('Code ' + words(state.code_status)) +
        tag('Launch review ' + words(state.launch_review.status)) +
        tag('Rollout ' + words(state.rollout.status))) +
    '' +
    (state.local_operations === false ? tag('Configured project · read-only') : '');
  for (const b of document.querySelectorAll('nav [data-nav]'))
    b.setAttribute('aria-current', b.dataset.nav === place.view ? 'page' : 'false');
}
let drawnView = '';
const guarded = guardPresses($('app'), () => note('The page changed just before you pressed. Nothing was done.', true));
/** asked: the person asked for this, so they expect the page to change. */
function render(asked = false) {
  if (!state) return;
  header();
  if (state.read_only) {
    $('app').innerHTML =
      '<h2>Legacy journal · read-only</h2>' +
      independentStatuses() +
      '<p>Untyped demo history is preserved. No migration, new verification or commands are applied. Import a v2 scenario into a fresh directory to work with corrected gates.</p><p>Retained events: ' +
      state.version +
      '</p>';
    return;
  }
  // Unfinished text brings back the revision it is about, unless the person chose another.
  const about = place.view === 'review' ? draftsHere().find(d => state.artifacts[d.about])?.about : null;
  revision = state.artifacts[place.revision] ? place.revision : about || state.current_revision;
  scope = place.scope in (state.artifacts[revision]?.scope_revisions || {}) ? place.scope : 'stack';
  const active = document.activeElement,
    focus = active?.closest('#app') && active.id ? { id: active.id, at: active.selectionStart } : null;
  // The same view is changed in place, so what the person reads, selects or points at stays. Another one starts fresh.
  const here = [place.view, state.stack, revision].join('|');
  if (drawnView === here) guarded(() => morph($('app'), VIEW[place.view]()), asked);
  else $('app').innerHTML = VIEW[place.view]();
  drawnView = here;
  for (const d of document.querySelectorAll('#app details[id]')) if (openDetails.has(d.id)) d.open = true;
  restoreDrafts();
  preview();
  if (focus && $(focus.id)) {
    $(focus.id).focus({ preventScroll: true });
    try {
      if (typeof focus.at === 'number') $(focus.id).setSelectionRange(focus.at, focus.at);
    } catch {
      // Not every input type has a caret.
    }
  }
  if (place.view === 'history' && records?.version !== state.version) loadRecords();
}
const defaultStack = () => (state.stacks.find(s => !s.closed) || state.stacks[0])?.id ?? null;
async function load() {
  const mine = ++loads;
  pending = true;
  try {
    const next = await fetchJson(api('/api/state', { stack: place.stack }));
    if (mine !== loads) return; // The person has already moved on.
    if (!state || next.stack !== state.stack || next.version >= state.version) state = next;
  } catch (e) {
    if (mine !== loads) return;
    if (e.data?.code === 'UNKNOWN_STACK' && !state) {
      place.stack = null;
      writePlace(false);
      await load();
      note('This project has no such code stack.', true);
      return;
    }
    note('Unable to load this project: ' + e.message, true);
    if (state) place.stack = state.stack; // What is shown and what a command would change stay the same.
    else $('app').textContent = '';
  } finally {
    if (mine === loads) pending = false;
  }
  if (!state) return;
  if (place.view === 'review' && !state.read_only) place.stack = state.stack;
  writePlace(false);
  render();
  catchUp();
}
/** Another tab, process or command changed the journal. Never moves the person to another stack. */
async function refresh() {
  if (!state) return;
  if (busy || pending || refreshing) {
    again = true;
    return;
  }
  const mine = ++loads;
  refreshing = true;
  try {
    const next = await fetchJson(api('/api/state', { stack: state.stack }));
    if (mine !== loads || next.version < state.version) return;
    const changed = next.version > state.version || next.reported !== state.reported;
    // Replacing the facts under a half-filled form could change what the person is about to record.
    if (!changed) {
      // Something else was stored, or a source was read again and found nothing new.
      const read = JSON.stringify(next.merge_order?.reads) !== JSON.stringify(state.merge_order?.reads);
      if (draftsHere().length) return;
      state = next;
      if (read && ['order', 'board', 'review'].includes(place.view)) render();
      return;
    }
    if (draftsHere().length) {
      note('This project changed while you were typing. ');
      $('notice').insertAdjacentHTML('beforeend', '<button data-latest>Show the latest</button>');
      return;
    }
    state = next;
    render();
  } catch (e) {
    if (mine === loads) note('Unable to refresh this project: ' + e.message, true);
  } finally {
    refreshing = false;
    catchUp();
  }
}
function catchUp() {
  if (!again) return;
  again = false;
  refresh();
}
function show() {
  if (!state || (place.stack || (state.stacks ? defaultStack() : state.stack)) !== state.stack) {
    load();
    return;
  }
  loads++; // Drop an answer for somewhere the person has left.
  pending = false;
  render(true);
  catchUp();
}
function go(changes, push = true) {
  if (!state) return;
  const stack = place.stack || state.stack;
  Object.assign(place, changes);
  if (place.view === 'review' && !place.stack) place.stack = state.stack;
  if ((place.stack || state.stack) !== stack) place.revision = place.scope = null;
  writePlace(push);
  dismissNote();
  show();
}

// The fields that each command records. Only these are emptied, and only once it succeeds.
const provFields = prefix => [prefix + '-source', prefix + '-observer', prefix + '-time'];
const APPROVAL = ['packet', 'approval-reason', ...provFields('approval')];
const RECORDS = {
  declare_provider_input: ['provider-id', 'provider-input', ...provFields('provider')],
  supersede: ['decision-old', 'decision-new', 'decision-reason'],
  make_packet: ['packet'],
  record_approval: APPROVAL,
  replace_reviewer: ['replacement-seat', 'replacement-id', 'replacement-reason'],
  record_merge: ['merge-pr', ...provFields('merge')],
  record_launch_observation: ['observed-revision', 'observed-status', ...provFields('rollout')],
  reshape: ['reshape-id', 'reshape-reason', 'reshape-authority', 'reshape-artifact'],
  close_stack: ['close-outcome', 'close-into', 'close-reason'],
  reopen_stack: ['reopen-reason'],
  update_planning: ['planning-json', 'planning-reason'],
  capacity_offer: ['capacity-offer-json'],
  planning_tick: ['planning-day'],
  update_contract: ['contract-name', 'contract-revision', 'contract-reason'],
  reconcile_contract: ['recheck-task', 'recheck-reason'],
  record_answer: ['answer-dependency', 'answer-text', ...provFields('answer')],
  add_stack: ['stack-json', 'stack-reviewers', 'stack-reason'],
  add_text_plan: ['text-title', 'text-owner', 'text-repo', 'text-list', 'text-chain', 'text-reason'],
  import_plan: ['plan-json', 'plan-reason', 'plan-unmerged'],
  update_plan_items: ['items-plan', 'items-ids', 'items-status', 'items-absorbed', 'items-checks', 'items-reason'],
  link_pull_requests: ['pulls-in', 'pulls-list', 'pulls-reason'],
  order_items: ['link-before', 'link-after', 'link-reason'],
  unorder_items: ['link-reason'],
};
async function act(action, payload, fields = RECORDS[action] || []) {
  if (state?.local_operations === false) {
    note('Configured project is read-only.', true);
    return;
  }
  if (busy) return;
  if (pending) {
    note('Still loading. Nothing was recorded.', true);
    return;
  }
  busy = true;
  loads++; // An older load must not replace the answer to this command.
  const from = place.stack,
    sent = fields.map(id => [draftKey(id), drafts.get(draftKey(id))?.value]);
  try {
    const { state: next } = await postJson(api('/api/action'), {
      action,
      payload: { ...payload, stack: state.stack },
      expected_version: state.version,
    });
    // Text changed while the command ran was not recorded, so it stays.
    for (const [key, value] of sent) if (drafts.get(key)?.value === value) drafts.delete(key);
    saveDrafts();
    if (action === 'reshape') place.revision = payload.new_revision;
    if (place.stack === from) {
      state = next;
      writePlace(false);
      render();
    } else load();
    note('Recorded.');
  } catch (e) {
    if (e.data?.state && place.stack === from) {
      state = e.data.state;
      render();
    }
    note(e.message, true);
  } finally {
    busy = false;
    catchUp();
  }
}
document.addEventListener('input', e => {
  if (state && isField(e.target)) keepDraft(e.target);
  if (/^(text|pulls)-/.test(e.target.id)) preview();
});
document.addEventListener('change', async e => {
  if ('planFile' in e.target.dataset && e.target.files[0]) {
    $('plan-json').value = await e.target.files[0].text();
    keepDraft($('plan-json'));
    return;
  }
  const { id, value } = e.target;
  if (id === 'stack') go({ stack: value });
  else if (id === 'revision') go({ revision: value }, false);
  else if (id === 'scope') go({ scope: value === 'stack' ? null : value }, false);
  else if (id === 'who') go({ who: value || null }, false);
});
document.addEventListener(
  'toggle',
  e => {
    if (e.target.id && e.target.isConnected) openDetails[e.target.open ? 'add' : 'delete'](e.target.id);
  },
  true,
);
window.addEventListener('popstate', () => {
  readPlace();
  dismissNote();
  show();
});
document.addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  if (b.dataset.nav) {
    go({ view: b.dataset.nav, ...(b.dataset.stack ? { stack: b.dataset.stack } : {}) });
    return;
  }
  if (b.dataset.discard) {
    drafts.delete(draftKey(b.dataset.discard));
    saveDrafts();
    render(true);
    return;
  }
  if ('latest' in b.dataset) {
    dismissNote();
    load();
    return;
  }
  if ('all' in b.dataset) return void go({ all: '1' }, false);
  if ('older' in b.dataset) {
    loadRecords(true);
    return;
  }
  const cmd = b.dataset.action;
  if (!cmd || !state || state.read_only) return;
  if (cmd === 'accept_reported') {
    const { plan, item, status } = b.dataset,
      { source, observed_at: at } = [...state.merge_order.items, ...state.merge_order.finished].find(i => i.ref === plan + '/' + item);
    act('update_plan_items', { plan, items: [item], changes: { status }, reason: 'Reported by ' + source + ', read ' + at }, []);
    return;
  }
  let p = { revision, scope };
  if (cmd === 'declare_provider_input') {
    try {
      p.provider_id = $('provider-id').value;
      p.input = JSON.parse($('provider-input').value);
      p.artifact_digest = state.evidence_views.find(e => e.artifact_revision === revision)?.artifact_digest;
      if (!p.artifact_digest) {
        note('Run a declared check first.', true);
        return;
      }
      p.provenance = readProv('provider');
    } catch (e) {
      note('Invalid provider input JSON', true);
      return;
    }
  }
  if (cmd === 'update_planning' || cmd === 'capacity_offer') {
    try {
      p = JSON.parse($(cmd === 'update_planning' ? 'planning-json' : 'capacity-offer-json').value);
      if (cmd === 'update_planning') p = { planning: p, reason: $('planning-reason').value };
    } catch (e) {
      note('Invalid planning/offer JSON', true);
      return;
    }
  }
  if (cmd === 'verify-paper' || cmd === 'verify-executable') {
    p.kind = cmd === 'verify-paper' ? 'static_paper' : 'executable';
    act('verify', p);
    return;
  }
  if (cmd === 'paper-approve') {
    act('respond', { revision: b.dataset.rev, decision: b.dataset.decision, response: 'approved' });
    return;
  }
  if (cmd === 'supersede') {
    p = {
      revision,
      decision: $('decision-old').value,
      new_decision: $('decision-new').value,
      reason: $('decision-reason').value,
    };
  }
  if (cmd === 'make_packet') {
    p.seat = $('seat').value;
    p.evidence_ids = Object.values(state.evidence)
      .filter(x => x.scope === scope && x.artifact_revision === revision)
      .map(x => x.id);
  }
  if (['approve-paper', 'approve-functional', 'withhold-functional'].includes(cmd)) {
    const packet = state.packets[$('packet').value];
    if (!packet) {
      note('Prepare what the reviewer sees first.', true);
      return;
    }
    act('record_approval', {
      revision,
      scope,
      packet_id: packet.id,
      reviewer_id: state.reviewers[packet.seat].reviewer_id,
      reviewer_generation: state.reviewers[packet.seat].generation,
      approval_type: cmd === 'approve-paper' ? 'paper' : 'functional',
      status: cmd === 'withhold-functional' ? 'withheld' : 'approved',
      reason: $('approval-reason').value,
      provenance: readProv('approval'),
    });
    return;
  }
  if (cmd === 'replace_reviewer') {
    p.seat = $('replacement-seat').value;
    p.expected_generation = state.reviewers[p.seat].generation;
    p.new_reviewer_id = $('replacement-id').value;
    p.reason = $('replacement-reason').value;
  }
  if (cmd === 'record_merge') {
    p.pr = $('merge-pr').value;
    p.provenance = readProv('merge');
  }
  if (cmd === 'record_launch_observation') {
    p.status = $('observed-status').value;
    if (!['launched', 'not_launched', 'unknown'].includes(p.status)) {
      note('Choose what was seen first.', true);
      $('observed-status').focus();
      return;
    }
    p.revision = $('observed-revision').value;
    p.provenance = readProv('rollout');
  }
  if (cmd === 'reshape') {
    p = {
      revision,
      new_revision: $('reshape-id').value,
      reason: $('reshape-reason').value,
      authorize_new_generation: $('reshape-authority').checked,
    };
    if ($('reshape-artifact').value.trim()) {
      try {
        p.artifact = JSON.parse($('reshape-artifact').value);
      } catch (e) {
        note('Invalid artifact JSON', true);
        return;
      }
    }
  }
  if (cmd === 'close_stack') {
    const outcome = $('close-outcome').value;
    p = { outcome, absorbed_by: outcome === 'absorbed' ? $('close-into').value.trim() || null : null };
    p.reason = $('close-reason').value;
  }
  if (cmd === 'reopen_stack') p = { reason: $('reopen-reason').value };
  if (cmd === 'add_stack' || cmd === 'import_plan') {
    try {
      if (cmd === 'add_stack') {
        p = { definition: JSON.parse($('stack-json').value), reason: $('stack-reason').value };
        if ($('stack-reviewers').value.trim()) p.reviewers = JSON.parse($('stack-reviewers').value);
      } else {
        p = { plan: JSON.parse($('plan-json').value), reason: $('plan-reason').value };
        p.accept_unmerged = $('plan-unmerged').checked;
      }
    } catch (e) {
      note('This is not valid JSON: ' + e.message, true);
      return;
    }
  }
  if (cmd === 'add_text_plan') {
    const { items, problems } = parsePlan($('text-list').value, { repo: $('text-repo').value.trim(), chain: $('text-chain').checked });
    if (problems.length || !items.length) return void note(problems[0] || 'Write at least one line.', true);
    const taken = [...state.stacks, ...state.merge_order.plans].map(c => c.id);
    act('import_plan', {
      plan: { id: planId($('text-title').value, taken), title: $('text-title').value.trim(), owner: $('text-owner').value.trim(), as_of: new Date().toISOString(), items },
      reason: $('text-reason').value,
    }, ['text-title', 'text-owner', 'text-repo', 'text-list', 'text-chain', 'text-reason']);
    return;
  }
  if (cmd === 'order_items')
    p = { before: $('link-before').value.trim(), after: $('link-after').value.trim(), reason: $('link-reason').value };
  if (cmd === 'unorder_items')
    p = { before: b.dataset.before, after: b.dataset.after, reason: $('link-reason').value };
  if (cmd === 'update_plan_items') {
    const changes = {};
    if ($('items-status').value) changes.status = $('items-status').value;
    if ($('items-checks').value) changes.checks = $('items-checks').value;
    if ($('items-absorbed').value.trim()) changes.absorbed_by = $('items-absorbed').value.trim();
    p = { plan: $('items-plan').value, changes, reason: $('items-reason').value };
    p.items = $('items-ids')
      .value.split(',')
      .map(v => v.trim())
      .filter(Boolean);
  }
  if (cmd === 'link_pull_requests') {
    const { links, problems } = readPulls();
    if (problems.length || !Object.keys(links).length) return void note(problems[0] || 'Write at least one pull request.', true);
    p = { container: $('pulls-in').value, links, reason: $('pulls-reason').value };
  }
  if (cmd === 'update_contract')
    p = {
      contract: $('contract-name').value,
      revision: $('contract-revision').value.trim(),
      reason: $('contract-reason').value,
    };
  if (cmd === 'reconcile_contract') {
    const [task, contract, current] = $('recheck-task').value.split('|');
    p = { task, contract, revision: current, reason: $('recheck-reason').value };
  }
  if (cmd === 'record_answer')
    p = { dependency: $('answer-dependency').value, answer: $('answer-text').value, provenance: readProv('answer') };
  if (cmd === 'capacity_confirm') {
    const c = state.planning.capacity;
    p = { offer_id: c.offer_id, owner: c.owner, window: c.window };
  }
  if (cmd === 'planning_tick') p = { day: Number($('planning-day').value) };
  act(cmd, p);
});
readPlace();
load();
subscribe('changed', {
  message: d => (d.what === 'store' || (d.what === 'project' && (!projectRoute || d.project === projectRoute[1]))) && refresh(),
  missed: refresh,
});
followBrief(() => state && !state.read_only && place.view === 'board' && render());
