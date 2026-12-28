"""A page that explains one stack of pull requests, written by an agent that reads the code. See docs/STACK-BRIEFS.md.

The app decides which pull requests belong to the stack and says when they have changed since. What the brief says is
the agent's. Nothing here is sent to anyone.
"""
import threading
import contracts
import stack_briefs_text as text
from clock import format_time
from config import safe_url
from goals_stack import Stack, key_of, short
from inbox_rules import clip
from runs_state import id_for
from store import Conflict
from web import HttpError, json_response

ORIGIN = 'stack-brief'
LONGEST_NOTE = 2000
WORKING = ('queued', 'running', 'waiting_for_person', 'lost')
EMPTY = dict(id='', answers={}, steps={}, merge_reports={}, created_at='')


class StackBriefs:
    def __init__(self, app):
        self.app, self.store, self.clock = app, app.store, app.clock
        self._reading, self._read_to, self._streams, self._written = threading.Lock(), 0, {}, set()

    # The stack as it is now

    def stack(self, project, stack):
        """(title, open pull requests from the bottom up). Everybody's count, because a reviewer reads all of them."""
        self.app.require_project(project)
        facts = self.app.project_facts(project)
        recorded = next((s for s in facts['stacks'] if s['id'] == stack), None)
        observations, problems = self.app.stored_observations(project)
        if problems:
            raise HttpError(503, 'What the sources reported cannot be read: ' + problems[0]['message'])
        listed = [dict(source=o['source'], external_id=o['external_id']) for o in observations
                  if o['kind'] == 'pull_request' and o['subject']['stack'] == stack and o['facts']['state'] == 'open']
        if recorded is None and not any(o['subject'] and o['subject']['stack'] == stack for o in observations):
            raise HttpError(404, 'This project has no stack called ' + clip(stack, 80), code='UNKNOWN_STACK')
        title = recorded['title'] if recorded else stack
        if listed:
            state = dict(EMPTY, subject=dict(project=project, workstream=None, stack=stack), pull_requests=listed)
            ordered = Stack(state, observations, lambda o: [], self.app.is_actor, self.clock.now())
            return title, [self._reported(ordered.found[key]) for key in ordered.order]
        return title, [self._recorded(p) for p in recorded['pull_requests'] if p.get('pull_request') or p.get('url')] if recorded else []

    def _reported(self, o):
        f = o['facts']
        return dict(key=key_of(o), name=short(o['external_id']), title=f['title'], url=(o['link'] or {}).get('url'), branch=f['branch'], base=f['base'],
                    head=f['head'], state='draft' if f['draft'] else 'open')

    @staticmethod
    def _recorded(p):
        """An item of the project's own record, for a stack that no source reports."""
        name = p.get('pull_request') or p['url']
        return dict(key='project ' + p['id'], name=short(name), title=p['title'], url=p.get('url'), branch=None, base=None, head=None, state=None)

    # What was asked for

    def _asked(self, project, stack):
        return self.store.events(stream=_stream(project, stack), kind='stack_brief.asked')

    def _workers(self):
        """The workers that can start agents, one that can change nothing first."""
        found = [dict(name=w.name, access=getattr(w, 'settings', {}).get('access')) for w in self.app.runs.workers.values() if w.starts] if self.app.runs else []
        return sorted(found, key=lambda w: w['access'] != 'read')

    def ask(self, request):
        """Start an agent that writes the brief. The same request_id finds the same agent."""
        if self.app.runs is None:
            raise HttpError(409, 'No worker that can start agents is configured. See docs/RUNS.md.')
        unknown = set(request) - {'request_id', 'project', 'stack', 'worker', 'note'}
        if unknown:
            raise HttpError(400, 'Unknown fields: ' + ', '.join(sorted(unknown)))
        try:
            request_id, project, stack = (contracts.identifier(request.get(k), k) for k in ('request_id', 'project', 'stack'))
        except contracts.ContractError as error:
            raise HttpError(400, str(error)) from error
        note = request.get('note') or ''
        if not isinstance(note, str) or len(note) > LONGEST_NOTE:
            raise HttpError(400, 'note: text of up to ' + format(LONGEST_NOTE, ',') + ' characters required')
        key = 'stack-brief:' + contracts.digest([project, stack, request_id])
        asked = self._asked(project, stack)
        if any(e['key'] == key for e in asked):
            return self.view(project, stack)
        if self._now(asked):
            raise HttpError(409, 'An agent is already writing about this stack.')
        title, pulls = self.stack(project, stack)
        if not pulls:
            raise HttpError(409, 'No open pull request of this stack is known, so there is nothing to explain.')
        try:
            context = text.write_context(title, pulls, note.strip())
        except text.TooLong as error:
            raise HttpError(400, str(error)) from error
        workers = self._workers()
        # It names no stack: it only reads, so no goal has to wait for it, and no revision has to match.
        self.app.runs.start(dict(request_id=key, project=project, goal=text.GOAL.format(title=clip(title, 200)), context=context, origin=ORIGIN,
                                 wants_document=True, worker=request.get('worker') or (workers[0]['name'] if workers else None)))
        event = dict(key=key, kind='stack_brief.asked', stream=_stream(project, stack), subject=dict(project=project, stack=stack),
                     at=format_time(self.clock.now()), actor=self.app.config.actor,
                     payload=dict(run=id_for(key), title=title, pulls=pulls))
        try:
            with self.store.transaction() as tx:
                tx.append(event)
        except Conflict:
            pass    # The same press, sent twice at once. The first one is recorded.
        return self.view(project, stack)

    def _runs(self):
        return {r['id']: r for r in self.app.runs.view(watched=False)['runs']} if self.app.runs else {}

    def _now(self, asked, runs=None):
        """The run that is still at work on the newest request, or None."""
        run = (self._runs() if runs is None else runs).get(asked[-1]['payload']['run']) if asked else None
        return run if run and run['status'] in WORKING and not run['closed'] else None

    def settles(self, run):
        """Why nobody needs to look at the result of this ended run, or None. Runs.settled asks."""
        if run['origin'] != ORIGIN or run['status'] != 'failed':
            return None
        with self._reading:     # Asked for each failed brief, so what was read once is kept. Events never change.
            for e in self.store.events(kind='stack_brief.asked', after=self._read_to):
                self._streams.setdefault(e['stream'], []).append(e['payload']['run'])
                self._read_to = e['seq']
            runs = next((runs for runs in self._streams.values() if run['id'] in runs), [])
            for later in reversed(runs[runs.index(run['id']) + 1:] if runs else []):
                if later in self._written or self._document(later):
                    self._written.add(later)
                    return 'A later agent explained this stack. The Agents page still shows this one.'
        return None

    def _document(self, run_id):
        return self.app.runs.document(run_id) if self.app.runs else None

    # What the page shows

    def view(self, project, stack):
        title, pulls = self.stack(project, stack)
        asked, runs = self._asked(project, stack), self._runs()
        last = runs.get(asked[-1]['payload']['run']) if asked else None
        result = dict(project=project, project_title=self.app.project_facts(project)['title'], stack=stack, title=title,
                      pulls=[self._link(p) for p in pulls], workers=self._workers(), brief=None, problem=None,
                      run=last and dict(id=last['id'], status=last['status'], detail=last['detail'], working=bool(self._now(asked, runs)), started_at=last['created_at'],
                                        progress=last['progress_text']))
        for event in reversed(asked):
            document = self._document(event['payload']['run'])
            if document is None:
                continue
            given = event['payload']['pulls']
            try:
                brief = text.read(document, len(given))
            except ValueError as error:
                result['problem'] = result['problem'] or str(error)
                continue
            brief = text.name_all(brief, [p['name'] for p in given])
            title, run = event['payload']['title'], runs.get(event['payload']['run'])
            result['brief'] = dict(brief, pulls=[self._link(p) for p in given], standing=text.standing(brief), run=event['payload']['run'],
                                   written_at=run and run['ended_at'], changed=self._changed(brief, given, pulls),
                                   reviewer=text.reviewer_text(title, brief, given), agent=text.agent_text(title, brief, given))
            break
        if last and last['status'] == 'succeeded' and not result['problem'] and (result['brief'] or {}).get('run') != last['id']:
            result['problem'] = 'The agent finished without a brief.'
        return result

    def _link(self, pull):
        return dict(pull, href=safe_url(pull['url'], self.app.config.hosts) if pull['url'] else None)

    @staticmethod
    def _changed(brief, given, now):
        """Why the brief may no longer fit the code, in sentences."""
        current, said = {p['key']: p for p in now}, []
        by_key = {p['key'] for p in given}
        moved = [p['name'] for p in given if p['key'] in current and p['head'] and current[p['key']]['head'] != p['head']]
        gone, new = [p['name'] for p in given if p['key'] not in current], [p['name'] for p in now if p['key'] not in by_key]
        other = [p['name'] for p, row in zip(given, brief['pull_requests']) if p['head'] and row['commit'] and not p['head'].startswith(row['commit'])
                 and p['name'] not in moved]
        for names, one, many in ((moved, 'has new commits', 'have new commits'), (gone, 'is no longer open', 'are no longer open'),
                                 (new, 'is new in the stack', 'are new in the stack'),
                                 (other, 'was read at another commit than the app knew', 'were read at other commits than the app knew')):
            if names:
                said.append(', '.join(names) + ' ' + (one if len(names) == 1 else many) + '.')
        unnamed = [p['name'] for p, row in zip(given, brief['pull_requests']) if not row['commit'] and p['name'] not in moved + gone]
        if unnamed:
            said.append('The agent did not say which commit it read of ' + ', '.join(unnamed) + '.')
        return said


def _stream(project, stack):
    return 'stack-brief:' + project + '/' + stack


def register(app):
    if app.config is None:
        return
    app.stack_briefs = service = StackBriefs(app)
    if app.runs:
        app.runs.settled.append(service.settles)

    def asked_for(request):
        project, stack = request.one('project'), request.one('stack')
        if not project or not stack:
            raise HttpError(400, 'project and stack are required')
        return project, stack
    app.page('/stack-brief', 'stack-brief.html')
    app.router.get('/api/stack-brief', lambda request: json_response(service.view(*asked_for(request))))
    app.router.post('/api/stack-brief', lambda request: json_response(service.ask(request.json())))
