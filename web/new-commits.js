import { $, esc as escape, fetchJson, morph, readFailed, readWorked } from './common.js';

const query = new URLSearchParams(location.search);
const id = query.get('card') || '';
const person = query.get('person') || '';
let state;

// Characters that are not seen or that turn the direction of the text could make code read as something else.
const HIDDEN = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u061c\u180e\u200b-\u200f\u115f\u1160\u3164\u2028-\u202e\u2060-\u206f\ufeff\u{e0000}-\u{e0fff}]/gu;
const esc = text => escape(String(text ?? '').replace(/\r(?=\n|$)/g, '').replace(HIDDEN, c => '⟨U+' + c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0') + '⟩'));
const count = (n, one, many = one + 's') => n + ' ' + (n === 1 ? one : many);
const tag = (text, look = '') => '<span class="tag ' + look + '">' + esc(text) + '</span> ';
const time = value => new Date(value).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
const away = (href, text, look = '') => (href ? '<a class="' + look + '" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">' + esc(text) + '</a>' : '');
const seeAgent = run => ' <a href="/runs#' + encodeURIComponent(run) + '">See the agent</a>';
const warning = (key, html) => '<p class="warning" data-key="' + key + '">' + html + '</p>';
const short = sha => sha.slice(0, 7);
const number = name => name.match(/#\d+$/)?.[0] ?? name;
const ENDED = { succeeded: 'finished', failed: 'failed', stopped: 'was stopped' };

// A merge that only brings in other work needs no comment to explain it.
const unexplained = commit => !commit.answers.length && (commit.kind !== 'merge' || commit.files?.length > 0);

// It can be the same change on a newer base, or the same lines moved to another place.
const sameLines = commit => commit.kind === 'rewritten' && commit.files?.length > 0 && !commit.more_files &&
  commit.files.every(f => f.difference?.every(([mark, line]) => mark === ' ' || !'+-'.includes(line[0] || ' ')));
const partly = commit => commit.more_files || (commit.files === null && commit.kind !== 'merge') || commit.files?.some(f => f.cut || (!f.patch && !f.difference));

/** What the person should look at first, each with a link to it. */
function standsOut({ changes: c, agents, checks, failing_checks: failing, person: who }) {
  const now = c?.comments.filter(x => x.current) ?? [];
  const rows = [];
  const add = (found, one, many, place) => {
    if (found.length) rows.push('<a href="#' + place(found[0]) + '">' + esc(count(found.length, one, many)) + '</a>');
  };
  const comment = x => 'comment-' + x.number;
  const commit = x => 'commit-' + x.id;
  add(now.filter(x => !x.claim), 'comment that no agent accounts for', 'comments that no agent accounts for', comment);
  add(now.filter(x => x.claim && x.later), 'comment that was added to after the agent began', 'comments that were added to after the agent began', comment);
  add(now.filter(x => x.claim && !x.claim.done), 'comment that the agent left as it is', 'comments that the agent left as they are', comment);
  add(now.filter(x => x.doubts), 'answer that does not fit the commits', 'answers that do not fit the commits', comment);
  add((c?.commits ?? []).filter(unexplained), 'commit that no comment explains', 'commits that no comment explains', commit);
  add((c?.commits ?? []).filter(x => x.kind === 'merge' && !x.files), 'merge whose own changes are not known', 'merges whose own changes are not known', commit);
  add((c?.commits ?? []).filter(x => x.decisions.length), 'commit with a decision made while coding', 'commits with decisions made while coding', commit);
  add((c?.commits ?? []).filter(partly), 'commit that this page cannot show in full', 'commits that this page cannot show in full', commit);
  const broken = agents.filter(a => !a.working && a.status !== 'succeeded');
  add(broken, 'agent that did not finish, so its work may be partial', 'agents that did not finish, so their work may be partial', a => 'agent-' + a.run);
  if (agents.some(a => a.working)) rows.push('An agent has not ended yet, so more commits may come');
  if (c?.gone.length) rows.push('<a href="#commits">' + count(c.gone.length, 'commit that ' + esc(who) + ' read is', 'commits that ' + esc(who) + ' read are') + ' no longer there</a>');
  if (c?.history === 'unknown') rows.push('It is not known which commits ' + esc(who) + ' has read');
  if (c?.newer) rows.push('It is not known whether checks pass on the newest commit');
  for (const note of c?.notes ?? []) rows.push(esc(note));
  const unanswered = c?.comments.filter(x => !x.current && !x.claim) ?? [];
  if (unanswered.length) rows.push('<a href="#earlier">' + count(unanswered.length, 'comment from before that review has', 'comments from before that review have') + ' no account</a>');
  if (!c?.newer && checks === 'failing') rows.push('Checks fail' + (failing?.length ? ': ' + esc(failing.join(', ')) : ''));
  if (!c?.newer && checks === 'pending') rows.push('Checks are still running');
  if (rows.length) return '<section data-key="first"><h2>Look at these first</h2><ul>' + rows.map(r => '<li>' + r + '</li>').join('') + '</ul></section>';
  return c && now.length ? '<p data-key="first">The agent says what it did about each comment that ' + esc(who) + ' made with that review or after it, and names a comment for each new commit. Whether that is right is for you to judge.</p>' : '';
}

function patch(file, commit) {
  if (file.difference) {
    const rows = file.difference.map(([mark, line]) =>
      '<span class="' + (mark === '+' ? 'add' : mark === '-' ? 'del' : 'same') + '">' + (mark === '+' ? 'now     ' : mark === '-' ? 'before  ' : '        ') + esc(line) + '</span>');
    return '<p class="subtle">Compared with ' + (commit.kind === 'merge' ? 'the branch just before this merge' : 'the version that ' + esc(state.person) + ' read') + '. “Now” is new, and “before” is gone.</p><pre class="diff" tabindex="0">' + rows.join('') + '</pre>';
  }
  if (!file.patch) return '<p class="subtle">The source does not show this file’s changes, for example because it is large or not text.</p>';
  const rows = file.patch.split('\n').map(line =>
    '<span class="' + ({ '+': 'add', '-': 'del', '@': 'place' }[line[0]] ?? '') + '">' + (esc(line) || ' ') + '</span>');
  return (commit.kind === 'rewritten' ? '<p class="subtle">It was not compared with the version that ' + esc(state.person) + ' read. This is all that it changes in this file.</p>' : '') +
    '<pre class="diff" tabindex="0">' + rows.join('') + '</pre>' + (file.cut ? '<p class="subtle">It goes on. The rest is too long to show here.</p>' : '');
}

const files = commit =>
  (commit.files ?? []).map(f =>
    '<details data-key="' + esc(f.name) + '"><summary><code>' + esc(f.was ? f.was + ' → ' + f.name : f.name) + '</code> <span class="subtle">' +
    esc(f.status === 'left out' ? 'no longer changed here' : f.status + (f.added === null ? '' : ', +' + f.added + ' −' + f.removed)) + '</span></summary>' + patch(f, commit) + '</details>').join('') +
  (commit.more_files ? '<p class="subtle">It changes more files than the source sends at once, so there may be more here.</p>' : '');

const line = (label, text) => (text ? '<br><span class="subtle">' + label + '</span> ' + esc(text) : '');
const toComment = n => '<a href="#comment-' + n + '">comment ' + n + '</a>';

function commitEntry(c, history) {
  const [, ...rest] = c.message.split('\n');
  const body = rest.join('\n').trim();
  const unread = c.kind === 'merge'
    ? 'It brings other work into this branch' + (!c.files ? '. Whether it changes anything of its own, such as settled conflicts, is not known here.' : c.files.length ? ', and changes this besides:' : ' and changes nothing else.')
    : c.files === null ? 'There are too many commits to show what each one changes.'
      : !c.files.length && !c.more_files ? (c.kind === 'rewritten' ? 'Only its message changed since the review.' : 'It changes no file.') : '';
  return (
    '<div class="entry" data-key="' + esc(c.id) + '" id="commit-' + esc(c.id) + '">' +
    (c.kind === 'rewritten' ? tag(sameLines(c) ? 'Same lines, but what is around them changed' : 'Changed since the review', 'warn') : c.kind === 'merge' ? tag('Merge') : history === 'unknown' ? '' : tag('New', 'good')) +
    (c.answers.length ? '<span class="subtle">For ' + c.answers.map(toComment).join(', ') + ', the agent says</span>' : unexplained(c) ? tag('No comment explains it', 'warn') : '') +
    '<h3>' + esc(c.title) + '</h3><p class="subtle">' + (away(c.href, short(c.id)) || esc(short(c.id))) + esc([c.author && ' by ' + c.author, c.at && time(c.at)].filter(Boolean).join(', ')) + '</p>' +
    c.decisions.map(d => '<p class="agent-says"><strong>Decided while coding:</strong> ' + esc(d.title) + line('Instead of:', d.instead_of) + line('Because:', d.why) + line('Cost:', d.cost) + '</p>').join('') +
    (body ? '<details data-key="message"><summary>The whole message</summary><p class="said">' + esc(body) + '</p></details>' : '') +
    (unread ? '<p class="subtle">' + unread + '</p>' : '') + files(c) + '</div>'
  );
}

function commentEntry(x, c) {
  const { claim } = x;
  const by = ids => ids.map(sha => '<a href="#commit-' + esc(sha) + '">' + esc(c.commits.find(k => k.id === sha).title) + '</a>').join(', ');
  const place = x.path ? '<code>' + esc(x.path + (x.line ? ':' + x.line : '')) + '</code>' : x.kind === 'review' ? 'In the review itself' : 'In the conversation';
  const nothing = x.later ? 'This was written after the last agent began, so it may not have seen it.' : 'No agent says what became of this.';
  const touched = x.path && !x.touching.length ? (c.unread ? '' : ' No new commit changes this file.') : x.path && !claim ? ' This file changes in ' + by(x.touching) + '.' : '';
  return (
    '<div class="entry" data-key="' + x.number + '" id="comment-' + x.number + '">' +
    (claim ? tag(claim.done ? 'Done, the agent says' : 'Left as it is', claim.done ? (x.doubts || x.later ? 'warn' : 'good') : 'warn') : x.current ? tag('No account', 'warn') : '') +
    '<strong>' + x.number + '.</strong> ' + place + ' ' + away(x.href, 'Open it') +
    (x.code ? '<pre class="diff">' + x.code.split('\n').map(l => '<span>' + (esc(l) || ' ') + '</span>').join('') + '</pre>' : '') +
    '<p class="said">' + (x.person === state.person ? '' : '<strong>' + esc(x.person) + ':</strong> ') + esc(x.body) + '</p>' +
    x.replies.map(r => '<p class="said"><strong>' + esc(r.person) + ':</strong> ' + esc(r.body) + '</p>').join('') +
    (claim
      ? '<div class="agent-says">' + (claim.what ? '<p>' + esc(claim.what) + '</p>' : '<p class="subtle">It gave no details.</p>') + (claim.reply ? '<p><span class="subtle">Reply it suggests:</span> ' + esc(claim.reply) + '</p>' : '') +
        (x.commits.length ? '<p><span class="subtle">In</span> ' + by(x.commits) + '</p>' : '') + (x.doubts ? '<p class="warning">' + esc(x.doubts) + '</p>' : '') +
        (x.later ? '<p class="warning">' + esc(state.person) + ' wrote here again after that agent began, so this may not cover it.</p>' : '') + '</div>'
      : x.current ? '<p class="subtle">' + nothing + touched + '</p>' : '') + '</div>'
  );
}

function changed(c, who) {
  const now = c.comments.filter(x => x.current);
  const before = c.comments.filter(x => !x.current);
  const notes = [
    c.history === 'unknown' ? 'The version that ' + who + ' read is not known or no longer there, so this shows every commit of the pull request.' : '',
    c.history === 'rewritten' ? 'The branch was rewritten since the review, for example rebased. Commits are compared by what they change, and only those that differ are listed.' : '',
    c.same && c.history !== 'unknown' ? count(c.same, 'other commit is', 'other commits are') + ' as ' + who + ' read ' + (c.same === 1 ? 'it' : 'them') + '.' : '',
    c.gone.length ? 'No longer there: ' + c.gone.map(g => '“' + g + '”').join(', ') + '. That work was taken out, joined with another commit or merged with an earlier pull request.' : '',
    ...c.notes,
  ].filter(Boolean);
  return (
    '<section data-key="comments"><h2>What ' + esc(who) + ' asked for</h2>' +
    (now.length ? now.map(x => commentEntry(x, c)).join('') : '<p>No comment by ' + esc(who) + ' came with that review or after it.</p>') +
    (before.length ? '<details data-key="earlier" id="earlier"><summary>' + count(before.length, 'comment') + ' from before that review' + (before.some(x => !x.claim) ? ', ' + before.filter(x => !x.claim).length + ' without an account' : '') + '</summary>' + before.map(x => commentEntry(x, c)).join('') + '</details>' : '') + '</section>' +
    '<section data-key="commits" id="commits"><h2>' + (c.history === 'unknown' ? 'All commits' : 'What is new since the review') + '</h2>' +
    (notes.length ? '<p class="subtle">' + esc(notes.join(' ')) + '</p>' : '') +
    (c.compare_href ? '<p>' + away(c.compare_href, 'Everything at once') + (c.history === 'rewritten' ? ' <span class="subtle">This also shows what the base branch gained.</span>' : '') + '</p>' : '') +
    (c.commits.length ? c.commits.map(k => commitEntry(k, c.history)).join('') : '<p>Nothing that this pull request changes is different from what ' + esc(who) + ' read.</p>') + '</section>'
  );
}

function agentEntry(a) {
  return '<div class="entry" data-key="' + esc(a.run) + '" id="agent-' + esc(a.run) + '"><strong>' + esc(a.goal) + '</strong><p class="subtle">' +
    (a.working ? 'It has not ended.' : 'It ' + esc(ENDED[a.status] ?? 'ended') + (a.ended_at ? ', ' + esc(time(a.ended_at)) : '') + '.') + seeAgent(a.run) + '</p>' +
    (a.summary ? '<p class="said">' + esc(a.summary) + '</p>' : '') + '</div>';
}

function draw() {
  const { pull_request: pull, person: who, people, changes: c, agents, card } = state;
  const name = number(pull.name);
  document.title = name + ' for ' + who + ' · New commits';
  $('title').textContent = name + ' ' + pull.title;
  $('place').innerHTML = '<a href="/#' + encodeURIComponent(card.id) + '">Back to the card on Today</a>';
  const fresh = c?.commits.length ?? 0;
  $('summary').textContent = who + ' asked for changes' + (state.reviewed.at ? ' ' + time(state.reviewed.at) : '') + '. ' +
    (!c ? '' : c.history === 'unknown' ? '' : count(fresh, 'commit is', 'commits are') + ' new or different since then.');
  const others = people.filter(p => p !== who);
  morph($('found'),
    (others.length ? '<p data-key="others">' + others.map(p => '<a href="?' + esc(new URLSearchParams({ card: id, person: p })) + '">See what is new for ' + esc(p) + '</a>').join(' · ') + '</p>' : '') +
    (c && c.state !== 'open' ? warning('ended', 'This pull request is ' + esc(c.state) + ' now.') : '') +
    agents.filter(a => a.working).map(a => warning('working-' + a.run, 'An agent has not ended yet, so more commits may come.' + seeAgent(a.run))).join('') +
    (c?.newer ? warning('newer', 'A newer commit was pushed since Today last read this pull request. This page shows it. Whether checks pass on it is not known here.') : '') +
    (state.problem ? warning('problem', esc(state.problem)) : '') +
    standsOut(state) + (c ? changed(c, who) : '') +
    '<section data-key="agents"><h2>What agents said</h2>' +
    (agents.length ? agents.map(agentEntry).join('') : '<p>This app started no agent for this pull request since the review, or can no longer read it. Who wrote these commits is not known here.</p>') + '</section>' +
    '<section data-key="next"><h2>If you stand behind it</h2><p>Ask ' + esc(who) + ' yourself where the pull request is reviewed. This app asks nobody.</p><div class="next">' +
    away(pull.href, 'Open ' + name, 'button') + (card.may_send_back ? '<a class="button" href="/#' + encodeURIComponent(card.id) + '">Not yet: have an agent change something</a>' : '') +
    '<button type="button" id="again">Read again</button></div>' + (card.no_agent_yet ? '<p class="subtle">' + esc(card.no_agent_yet) + '</p>' : '') + '</section>');
}

let turn = 0;
async function load() {
  const mine = ++turn;
  try {
    const next = await fetchJson('/api/cards/' + encodeURIComponent(id) + '/new-commits' + (person ? '?' + new URLSearchParams({ person }) : ''));
    if (mine !== turn) return;
    const first = !state;
    state = next;
    readWorked();
    draw();
    if (first && location.hash) $(decodeURIComponent(location.hash.slice(1)))?.scrollIntoView();
  } catch (error) {
    if (mine !== turn) return;
    if (!state) $('summary').textContent = '';
    readFailed(error);
  }
}

$('found').addEventListener('click', event => {
  if (event.target.id === 'again') load();
});
load();
