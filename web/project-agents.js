// The agents that work on this project now: runs of the app, and sessions that the person put in the project.
import { $, esc, fetchJson, morph, subscribe } from './common.js';

const project = /^\/project\/([A-Za-z0-9_.-]+)\/?$/.exec(location.pathname)?.[1];
const STATUS = { queued: 'Starting', running: 'Working', waiting_for_person: 'Waiting for you', lost: 'Lost', failed: 'Failed' };
const runs = new Map();
let sessions = [];

const ofRun = r => ({ id: r.id, title: r.goal, status: STATUS[r.status], needs: r.needs_person, works: ['queued', 'running'].includes(r.status), where: r.where });
const ofSession = s => {
  const works = !s.needs_person && !s.idle && !s.quiet && s.state !== 'ended';
  return { id: s.id, title: s.title, status: s.needs_person ? 'Waiting for you' : s.cut_off ? 'Cut off' : s.quiet ? 'Quiet' : works ? 'Working' : 'Open, not working', needs: s.needs_person || s.cut_off || s.quiet, works, where: s.where };
};

function draw() {
  const rows = [
    ...[...runs.values()].filter(r => r.subject.project === project && r.status in STATUS && !r.closed).map(ofRun),
    ...sessions.filter(s => s.project_id === project && (s.state !== 'ended' || s.cut_off)).map(ofSession),
  ].sort((a, b) => b.needs - a.needs || b.works - a.works);
  const count = (rule, text) => (rows.some(rule) ? rows.filter(rule).length + ' ' + text : '');
  $('agents').hidden = !rows.length;
  morph($('agents'),
    '<summary><strong>Agents</strong> <span class="muted">' +
    [count(r => r.needs, 'to look at'), count(r => r.works && !r.needs, 'working'), count(r => !r.works && !r.needs, 'open, not working')].filter(Boolean).join(', ') +
    '</span></summary><ul>' +
    rows.map(r => '<li data-key="' + esc(r.id) + '"><a href="/runs#' + encodeURIComponent(r.id) + '">' + esc(r.title) + '</a> <span class="muted">' + r.status + ' · ' + esc(r.where) + '</span></li>').join('') + '</ul>');
}

async function load() {
  let view;
  try {
    view = await fetchJson('/api/runs');
  } catch {
    return; // No workers are set up, or the page above already says that the app does not answer.
  }
  runs.clear();
  for (const run of view.runs) runs.set(run.id, run);
  sessions = view.sessions;
  draw();
}

if (project) {
  subscribe('runs', {
    message: data => {
      if (data.run) runs.set(data.run.id, data.run);
      if (data.sessions) ({ sessions } = data);
      draw();
    },
    missed: load,
  });
}
