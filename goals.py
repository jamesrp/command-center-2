#!/usr/bin/env python3
"""Goals: the person says what should happen, and agents do the steps. See docs/GOALS.md.

A goal decides its next step from fresh facts, records it, and only then starts
an agent run. app.runs owns the runs, and the sources own the facts.
"""
import needs_python  # noqa: F401  Must come first.
import argparse
import math
import sys
import threading
import traceback
from contextlib import contextmanager
from datetime import timedelta
from functools import cached_property
from pathlib import Path
import contracts
import goals_brief
import goals_rule
import goals_state as states
import goals_steps
import runs_state
from clock import format_time, parse_time
from config import safe_url
from goals_rule import from_card
from goals_stack import LAUNCH, TRUNKS, covered, ending, is_live, key_of, next_check, plain, plan, question, said_gone, short, title, watched
from sources.errors import SourceError
from runs_state import id_for
from store import Conflict, StoreError
from web import HttpError, json_response

ACTIONS = ('pause', 'resume', 'stop', 'check_now', 'answer', 'change', 'merge_failed')
TICK_SECONDS = 5
LOOK = timedelta(seconds=30)        # Between cheap looks for a merge, after the last look or read.
AT_ONCE = 5                         # Pull requests looked at in that time, by all goals and outside them. More make the time longer.
LONGEST_PAUSE = timedelta(minutes=5)    # The time doubles up to this while looks fail, or a read does not explain the news.
LONGEST = 4000
HELD_UP = timedelta(minutes=30)     # How long a failed merge may wait for its agent before it is the person's again.
TROUBLE = timedelta(minutes=30)     # A problem that lasts this long is a question for the person.
ITS_TURN = timedelta(minutes=10)    # After an agent, how long the next step of a list lets another goal go first on the same code stack.
MOST_AT_ONCE = 12   # Records one goal may add in one tick, so a mistake cannot loop.


class Moved(HttpError):
    """Someone else recorded something for this goal first."""


class Goals:
    """Every rule about goals. The page, the chat, the inbox and the command line all go through here."""

    def __init__(self, app, settings=None, live=True):
        settings = settings or {}
        unknown = sorted(set(settings) - {'guardrails', 'worker', 'failed_merges'})
        if unknown:
            raise ValueError('goals: unknown ' + ', '.join(unknown))
        self.app, self.store, self.clock, self.live = app, app.store, app.clock, live
        self.defaults, self.worker = states.guardrails(settings.get('guardrails')), settings.get('worker')
        self.rule = goals_rule.FailedMerges(self, goals_rule.settings(settings.get('failed_merges'), app.runs))
        self._ticking, self._wake, self._closing, self._thread = threading.Lock(), threading.Event(), threading.Event(), None
        self._tried, self._problems = {}, {}    # The last request to read a source; goal ID -> (problem, since when).
        self._looks = {}        # (goal ID, source) -> (when to look again, the news or failure of the last look, how often it came).
        self._outside = {}      # (pull request outside goals, source) -> the same, after when it was last looked at.
        self._watching = {}     # Goal ID -> how many pull requests it watches now.
        self._repeats = {}      # Source -> (when news from outside goals that came before may cause a read again, how often it did).
        self._next_outside = None   # When the next look at pull requests outside goals may be.
        self._reading, self._events, self._folded, self._seen = threading.Lock(), {}, {}, 0
        self._runs_read = 0, [], {}     # Until which event, all of them, and the runs that they make.
        if app.runs:
            app.runs.refusals.append(self.replaced)

    # Reading. Nothing below changes anything.

    def _states(self):
        """Every goal by ID, reading only the events that are new since last time."""
        with self._reading:
            new = self.store.events(kind='goal', after=self._seen)
            for event in new:
                self._events.setdefault(event['stream'], []).append(event)
                self._seen = event['seq']
            for stream in {e['stream'] for e in new}:
                self._folded[stream] = states.fold(self._events[stream])
            return {s['id']: s for s in self._folded.values() if s}

    def _state(self, goal_id):
        state = self._states().get(goal_id)
        if state is None:
            raise HttpError(404, 'Unknown goal')
        return state

    def _observations(self, project):
        """Stored facts that the configuration still asks for. Live providers are left out, because goals is one of them."""
        for o in self.store.observations(project=project):
            keep = self.app.filters.get(o['source'])
            try:
                wanted = keep is None or keep(o)
            except Exception:
                wanted = True   # The inbox reports the failing filter.
            if wanted:
                yield o

    def look(self):
        """Everything that several goals have in common, read once."""
        return _World(self)

    def plan(self, state, world=None):
        world = world or self.look()
        runs = {i: world.runs.get(id_for(i)) for i in state['steps']}
        if state['kind'] == states.BUILD:
            touched = world.touched(state)
            result = goals_steps.plan(state, runs, self.clock.now(), [o for o in world.others(state) if o[2] & touched and not said_gone(state, o[0])])
            first = self._goes_first(state, world) if result['next'] and result['next'][0] == 'start' else None
            if first:
                result.update(next=None, step=None, status='waiting', detail='Waiting a moment, because “' + plain(first, 100) + '” needs these branches first.')
        else:
            result = plan(state, world.observations(state['subject']['project']), self.history(), runs, self.app.is_actor, self.clock.now(),
                          world.others(state), world.shared(state), self.store.refreshes(), world.every, world.said)
        trouble = self._problems.get(state['id'])
        if state['life'] == 'active' and trouble and self.clock.now() - trouble[1] > TROUBLE:
            result['questions'].insert(0, question(
                'problem', 'Look at “' + state['title'] + '”, which cannot go on', 'The same problem keeps coming back: ' + trouble[0],
                ['try_again', 'pause'], dict(problem=True), state['id'], format_time(trouble[1])))
            result['status'] = 'needs_person'
        busy = self._same_folder(state, world) if result['next'] and result['next'][0] == 'start' else None
        if busy:
            result.update(next=None, step=None, status='waiting', facts=result['facts'] and 'later', detail='Waiting for the agent on “' + plain(busy['goal'], 100)
                          + '” to end, because both would work in the same folder.')
        if state['rule'] and result['status'] == 'waiting' and all(s['result'] in states.NOT_RUN for s in state['steps'].values()) and (
                self.clock.now() - parse_time(state['created_at']) > HELD_UP):
            result['handles'] = []      # Nobody works on it, so the inbox must ask the person again.
        return result

    def history(self):
        """A function that gives the earlier versions of an observation, reading each only once."""
        cache = {}

        def read(o):
            key = key_of(o)
            if key not in cache:
                cache[key] = self.store.observation_history(o['source'], o['external_id'])
            return cache[key]
        return read

    def _goes_first(self, state, world):
        """The title of a goal that is about to repair something on the same code stack, or None.

        Without this, the next step would always start before it can, and a failed merge would wait for the whole list.
        """
        def ended(goal):
            return [s['ended_at'] for s in world.every if s['id'] in goal['steps'] and s['ended_at'] and s['result'] not in states.NOT_RUN]
        for other in world.states.values():
            if other['kind'] != states.BUILD and other['life'] == 'active' and world.covered(other) & world.touched(state):
                if self.clock.now() - parse_time(max([*ended(state), *ended(other), state['created_at']])) > ITS_TURN:
                    continue    # Its last agent counts too, because a restack follows a repair.
                wants = self.plan(other, world)
                if wants['status'] != 'needs_person' and (
                        wants['status'] == 'working' or wants['facts'] == 'now'):   # Also while it checks what its last agent did.
                    return other['title']
        return None

    def _same_folder(self, state, world):
        """The run that a new agent has to wait for, because both would work in one folder."""
        ours = self._folder(state['worker'], state['subject']['project'])
        if ours is None:
            return None
        owners = {id_for(i): other for other in world.states.values() for i in other['steps']}
        return next((r for r in world.runs.values() if _take_turns(state, owners.get(r['id'])) and is_live(r) and not r['closed']
                     and self._folder(r['worker'], r['subject']['project']) == ours), None)

    def _folder(self, name, project):
        """The folder that agents of this worker share on this project. None if each gets one of its own."""
        worker = self.app.runs.workers.get(name) or next((w for w in self.app.runs.workers.values() if w.starts), None)
        return worker.shared_folder(project) if worker else 'no worker'

    def agents_on(self, source, external_id):
        """The runs of every step of any goal that was to change this pull request."""
        return {s['run'] for state in self._states().values() for s in state['steps'].values()
                if s['run'] and key_of(dict(source=source, external_id=external_id)) in {t['key'] for t in s['targets']}}

    def _runs(self):
        return {r['id']: r for r in self.app.runs.view(watched=False)['runs']} if self.app.runs else {}

    def _due(self, state, result):
        """source name -> when this goal wants it read again."""
        names = self.app.sources.sources if self.app.sources else {}
        refreshes, now, due = self.store.refreshes(), self.clock.now(), {}
        for name in names:
            row = refreshes.get(name) or {}
            tries = [t for t in (row.get('last_success_at'), row.get('last_failure_at'), self._tried.get(name)) if t]
            when = next_check(result, state, max(tries, default=None), bool(row.get('last_failure_at')) and not row.get('ok', True), now)
            if when is not None:
                due[name] = when
        return due

    def _watched(self, result):
        """The pull requests that their own source can look at cheaply."""
        found = [result['stack'].found[key] for key in watched(result)]
        return [o['external_id'] for o in found if o['source'] in self._with_looks()]

    def _look_every(self):
        """Each look costs requests, which the code host limits for one person, so all goals share one allowance."""
        return LOOK * max(1, math.ceil(sum(self._watching.values()) / AT_ONCE))

    def _with_looks(self):
        return [name for name in self.app.sources.sources if self.app.sources.has_news(name)] if self.app.sources else []

    def _show(self, state, world=None):
        result = self.plan(state, world)
        due, step, run = self._due(state, result), result['step'], result['run']
        questions = [dict(q, asked_at=state['asked'].get(q['id'])) for q in result['questions']]
        done = [dict({k: s[k] for k in ('id', 'number', 'action', 'title', 'why', 'started_at', 'ended_at', 'result', 'summary',
                                       'outcome', 'run')}) for s in reversed(states.steps(state))]
        actions = {'active': ['pause', 'stop', 'change'] + (['check_now', 'merge_failed'] if state['kind'] != states.BUILD else []),
                   'paused': ['resume', 'stop', 'change']}.get(state['life'], [])
        return dict(
            {k: state[k] for k in ('id', 'kind', 'rule', 'title', 'subject', 'guardrails', 'worker', 'note', 'created_at', 'changed_at')},
            status=result['status'], detail=result['detail'], questions=questions,
            handles=result['handles'] + self._at_work(result) + self._settled_runs(state), answered=self._answered(result['stack']),
            pull_requests=[dict(r, link=self._link(r['link'])) for r in result['rows']], history=done,
            tasks=result.get('tasks'),
            next_check=format_time(max(min(due.values()), self.clock.now())) if due else None,
            watching=[short(i) for i in self._watched(result)] if state['life'] == 'active' and self.live else [],
            watch_seconds=int(self._look_every().total_seconds()),
            step=step and dict(id=step['id'], title=step['title'], action=step['action']),
            run=run and dict({k: run.get(k) for k in ('id', 'status', 'where', 'progress_text', 'last_sign')},
                                 stopping=bool(run['attempts'][-1]['stop_requested_at'])),
            actions=actions + (['answer'] if questions else []), problem=(self._problems.get(state['id']) or [None])[0])

    @staticmethod
    def _at_work(result):
        """The pull requests that an agent may be changing now, also when its goal is paused or was stopped.

        Once the person has closed a silent run, nothing else would tell them that the work is not done.
        """
        run = result['run']
        if not result['step'] or run and (run['closed'] or not is_live(run)):
            return []
        found = [result['stack'].found[t['key']] for t in result['step']['targets'] if t['key'] in result['stack'].found]
        return [dict(source=o['source'], external_id=o['external_id'], action='working') for o in found]

    @staticmethod
    def _answered(stack):
        return [dict(source=stack.found[key]['source'], external_id=stack.found[key]['external_id'], person=request['person'],
                     revision=request['revision'], at=request['at'], by=by)
                for key in stack.listed if stack.mine(key) and stack.facts(key)['state'] == 'open' for request, by in stack.answered(key)]

    def _settled_runs(self, state):
        """Runs whose result the goal judges itself, so nobody needs to look at each one."""
        going_on = state['life'] in ('active', 'paused')
        return [dict(source='runs', external_id=s['run'], action='fix') for s in state['steps'].values()
                if s['run'] and s['result'] in ('succeeded', 'failed', 'died', 'never_began')
                and (state['kind'] == states.BUILD or going_on and s['result'] != 'succeeded' or self.clock.now() - parse_time(s['ended_at']) < timedelta(days=2))]

    def _link(self, link):
        url = link and safe_url(link['url'], self.app.config.hosts if self.app.config else set())
        return dict(label=link['label'], href=url) if url else None

    def view(self):
        world, order = self.look(), dict(needs_person=0, working=1, waiting=2, paused=3, done=4, stopped=5)
        shown = [self._show(s, world) for s in world.states.values()]
        shown.sort(key=lambda g: g['changed_at'], reverse=True)
        shown.sort(key=lambda g: order[g['status']])
        workers = self.app.runs.view()['workers'] if self.app.runs else []
        return dict(now=format_time(self.clock.now()), live=self.live, goals=shown, defaults=self.defaults, failed_merges=self.rule.view(),
                    workers=[w['name'] for w in workers if w['starts']])

    def get(self, goal_id):
        return self._show(self._state(goal_id))

    def observations(self, now):
        world, result = self.look(), []
        for state in world.states.values():
            shown = self._show(state, world)
            first = shown['questions'][0] if shown['questions'] else None
            read = [r['observed_at'] for r in shown['pull_requests'] if r['observed_at']]
            detail = shown['detail'] if first is None else first['why'] + ' ' + _how_to_answer(first) + (
                ' ' + str(len(shown['questions']) - 1) + ' more to answer for this goal.' if len(shown['questions']) > 1 else '')
            o = dict(source='goals', external_id=state['id'], version='unset', kind='goal', subject=state['subject'],
                     observed_at=min(max(read), format_time(now)) if read else format_time(now),
                     since=first['asked_at'] if first else None, link=dict(label='Goal', id=state['id']),
                     facts=dict(title=state['title'], status=shown['status'], question=first and first['title'],
                                detail=detail or None, next_check=shown['next_check'], handles=shown['handles'],
                                answered=shown['answered'], **self._fixed(state)))
            if first and 'choices' in contracts.FACTS['goal']:
                o['facts']['choices'] = [c['label'] for c in first['choices']]
            result.append(dict(o, version=contracts.content_version(o)))
        return result

    def _fixed(self, state):
        """What an agent of the standing rule said, if the branch changed after it started and nobody was asked. For a list, what the last one said."""
        step = next((s for s in reversed(states.steps(state)) if s['outcome'] == 'worked'), None)
        if step and state['kind'] == states.BUILD and state['life'] == 'done':
            return dict(result=step['summary'] or 'It left no summary.', result_at=state['changed_at'], built=True)
        if step is None or not state['rule'] or state['answers']:    # After an answer, the person knows.
            return {}
        target = step['targets'][0]
        history = self.store.observation_history(target['source'], target['external_id'])
        if not any(step['started_at'] <= h['since'] <= step['checked_at'] and h['facts']['head'] != target['head'] for h in history):
            return {}
        return dict(result=step['summary'] or 'It left no summary.', result_at=step['checked_at'])

    # Asking for something

    def create(self, request, actor=None, rule=None):
        """Start a goal. The same request_id returns the first goal. rule names the standing rule that asks for it."""
        self._need_live()
        request_id = _text(request, 'request_id', 200)
        about = {k: v for k, v in request.items() if k != 'request_id'}
        about['note'] = _text(about, 'note', required=False)
        # A repeat means what it meant the first time, whatever the defaults are now.
        first = next((e['payload']['goal'] for e in self.store.events(stream=states.stream(states.goal_id(request_id)))
                      if e['kind'] == 'goal.created'), None)
        if about.get('worker') is None:
            about['worker'] = first['worker'] if first else self.worker
        with _refusals():
            self.app.require_project(contracts.identifier(about.get('project'), 'project'))
            about['pull_requests'] = self._find(about['project'], about.get('pull_requests'))
            spec = states.specification(about, first['guardrails'] if first else self.defaults)
            if rule:
                spec['rule'] = rule
            goal_id = states.goal_id(request_id)
            workers = [w['name'] for w in self.app.runs.view()['workers'] if w['starts']] if self.app.runs else []
            if not first and spec['worker'] is not None and spec['worker'] not in workers:
                raise HttpError(400, 'Choose one of these workers: ' + ', '.join(workers))
            if not first:
                self._check_stack(spec['subject'])
            world = self.look()
            new = dict(spec, id=goal_id, created_at=format_time(self.clock.now()), answers={})
            with self.store.transaction() as tx:
                known = _all_states(tx)
                if goal_id not in known:
                    for other in known.values():
                        if other['life'] in ('active', 'paused') and (
                                _same_stack(new, other) or world.covered(new) & world.covered(other)):
                            if other['rule'] and not rule:      # What the person asks for comes before the standing rule.
                                tx.append(self._superseded(other, 'Another goal covers it now.'))
                                continue
                            raise HttpError(409, 'The goal “' + other['title'] + '” already covers this. Change or stop that one first.')
                tx.append(self._event(goal_id, spec['subject'], 'created', 'created', dict(id=goal_id, goal=spec), actor))
        self._changed(goal_id)
        return self.get(goal_id)

    def _check_stack(self, subject):
        """A mistyped stack would only wait, for pull requests that never come."""
        if subject['stack'] is None:
            return
        facts = self.app.project_facts(subject['project'])
        if facts['status'] == 'unavailable':
            return      # Then nobody knows.
        known = {s['id'] for s in facts['stacks']}
        known |= {o['subject']['stack'] for o in self._observations(subject['project']) if o['subject'] and o['subject'].get('stack')}
        for source in (self.app.sources.sources if self.app.sources else {}).values():
            known |= {stack for project, stack in getattr(source, 'stacks', ()) if project == subject['project']}
        if subject['stack'] not in known:
            raise HttpError(400, 'This project has no stack “' + subject['stack'] + '”. ' + (
                'It has: ' + ', '.join(sorted(known)) + '.' if known else 'It has none yet, so list the pull requests instead.'))

    def _find(self, project, rows):
        """Pull requests may be named the way their source names them, such as owner/name#41."""
        if not isinstance(rows, list) or not any(isinstance(r, str) for r in rows):
            return rows
        known = {o['external_id']: o['source'] for o in self._observations(project) if o['kind'] == 'pull_request'}
        for row in rows:
            if isinstance(row, str) and row not in known:
                raise HttpError(400, 'No source has read ' + row + ' for this project. Check its name and that a source watches it.')
        return [dict(source=known[r], external_id=r) if isinstance(r, str) else r for r in rows]

    def act(self, goal_id, action, body, actor=None):
        """Carry out one of ACTIONS for the person. Repeating one does no harm."""
        self._need_live()
        if action not in ACTIONS:
            raise HttpError(404, 'Unknown action')
        for last_try in (False, False, True):
            state = self._state(goal_id)
            if state['life'] in ('done', 'stopped'):
                raise HttpError(409, 'This goal has ended. Start a new one instead.')
            with _refusals():
                events = getattr(self, '_' + action)(state, body)
                try:
                    with self.store.transaction() as tx:
                        self._unchanged(tx, state)
                        for kind, key, payload in events:
                            tx.append(self._event(goal_id, state['subject'], kind, key + ':' + str(state['last_seq']), payload, actor))
                    break
                except Moved:       # The goal recorded something itself in between. Look again.
                    if last_try:
                        raise
        if action in ('pause', 'stop') and body.get('stop_agent') is True:
            self._stop_agents(goal_id, actor)
        if action == 'answer':
            self._problems.pop(goal_id, None)
        self._changed(goal_id)
        return self.get(goal_id)

    def _pause(self, state, body):
        return [] if state['life'] == 'paused' else [('paused', 'paused', dict(reason='You paused it.', stop_agent=body.get('stop_agent') is True))]

    def _resume(self, state, body):
        return [('resumed', 'resumed', {})] if state['life'] == 'paused' else []

    def _stop(self, state, body):
        return [('stopped', 'stopped', dict(reason='You stopped it.', stop_agent=body.get('stop_agent') is True))]

    def _check_now(self, state, body):
        return [('check_requested', 'check', {})]

    def _change(self, state, body):
        unknown = sorted(set(body) - {'title', 'note', 'guardrails', 'worker'} - ({'tasks'} if state['kind'] == states.BUILD else set()))
        if unknown:
            raise HttpError(400, 'Unknown fields: ' + ', '.join(unknown))
        changes = {}
        if 'title' in body:
            changes['title'] = _text(body, 'title', 500)
        if 'note' in body:
            changes['note'] = _text(body, 'note', LONGEST, required=False)
        if 'worker' in body:
            changes['worker'] = None if body['worker'] is None else contracts.identifier(body['worker'], 'worker')
        if 'guardrails' in body:
            changes['guardrails'] = states.guardrails(body['guardrails'], state['guardrails'], state['kind'])
        if 'tasks' in body:
            changes['tasks'], count = states.tasks(body['tasks']), goals_steps.begun(state)
            if changes['tasks'][:count] != state['tasks'][:count]:
                raise HttpError(409, 'An agent has already begun step ' + str(count) + ', so the steps up to there stay as they are. Nothing was changed.')
        return [('changed', 'changed', changes)] if changes else []

    def _merge_failed(self, state, body):
        """The person says that a merge failed, for a source that cannot see it."""
        name, detail = _text(body, 'pull_request', 300), _text(body, 'detail', LONGEST, required=False)
        stack = self.plan(state)['stack']
        key = next((k for k in stack.order if stack.found[k]['external_id'] == name), None)
        if key is None:
            raise HttpError(400, name + ' is not an open pull request of this goal.')
        head = stack.facts(key)['head']
        report = dict(id='told-' + contracts.digest([key, head, detail])[:16], key=key, head=head, detail=detail)
        return [('merge_failed', 'merge_failed', report)]

    def _answer(self, state, body):
        found = next((q for q in self.plan(state)['questions'] if q['id'] == body.get('question')), None)
        if found is None:
            raise HttpError(409, 'That question is no longer open. Nothing was done.')
        choice = body.get('choice')
        if choice not in [c['id'] for c in found['choices']]:
            raise HttpError(400, 'choice: one of ' + ', '.join(c['id'] for c in found['choices']))
        if choice in ('pause', 'stop'):
            return [(kind, key, dict(payload, delivery=body.get('delivery'))) for kind, key, payload in getattr(self, '_' + choice)(state, body)]
        note = _text(body, 'note', LONGEST, required=False)
        return [('answered', 'answered', dict(question=found['id'], title=found['title'], choice=choice, note=note, about=found['about'],
                                            delivery=body.get('delivery')))]

    def receive(self, card, text, actor, key):
        """An answer given on the goal's inbox card. The same key may arrive twice and counts once."""
        goal_id = next(e['external_id'] for e in card['evidence'] if e['source'] == 'goals')
        state, asked = self._state(goal_id), card['details']['facts'].get('question')
        if key in state['deliveries']:  # First, because a refusal means that this answer never arrived before.
            return
        found = next((q for q in self.plan(state)['questions'] if q['title'] == asked), None)
        if found is None:
            raise HttpError(409, 'The goal no longer asks this. Nothing was done.')
        choice, note = _choice(found, text)
        self.act(goal_id, 'answer', dict(question=found['id'], choice=choice, note=note, delivery=key), actor=actor)

    def _stop_agents(self, goal_id, actor):
        """Also finds an agent whose start this goal has not noted yet. One that starts later is stopped in _finish()."""
        runs = self._runs()
        for step in states.steps(self._state(goal_id)):
            run = runs.get(id_for(step['id']))
            if is_live(run) and 'stop' in run['actions']:
                self.app.runs.act(run['id'], 'stop', dict(attempt=run['attempts'][-1]['id']), actor=actor)

    def replaced(self, run):
        """Why this run must not be continued or started again, and the run in the way: an agent of a goal works on the same
        pull requests, or a newer one did. Runs.refusals asks."""
        every = [(state, step) for state in self._states().values() for step in states.steps(state)]
        owner, old = next(((state, step) for state, step in every if id_for(step['id']) == run['id']), (None, None))
        if old is None:
            return self._in_the_way(run)
        for state, step in every:
            if (step['started_at'] > old['started_at'] and step['id'] != old['id'] and step['result'] not in states.NOT_RUN
                    and (_keys(step) & _keys(old) or step['action'] == old['action'] == goals_steps.ACTION and old['id'] in state['steps'])):
                return 'The goal “' + state['title'] + '” has started a newer agent for this work. Two could undo each other.', id_for(step['id'])
        return self._in_the_way(run, owner, old)

    def _in_the_way(self, run, owner=None, old=None):
        """The same for one that is started from the card about a pull request, also for the first time, and for an old step of a goal."""
        world = self.look()     # Its runs must not be read here: showing them asks this.
        working = [(state, step) for state in world.states.values() for step in states.steps(state)
                   if (old is None or step['id'] != old['id']) and self._still_works(step)]
        about = from_card(world.observations(run['subject']['project']), run) if working and run['card_id'] else None
        touched = world.touched(owner, old) if working and old else {key_of(about)} if about else set()
        for state, step in working if touched else ():
            if touched & world.reach(owner or run, state, step):
                return ('An agent of the goal “' + state['title'] + '” is working on this or on something stacked with it. Two could undo each other. '
                        'To take over, stop that agent: the goal then asks you before it starts another. '
                        'If contact with it was lost, closing its run on the Agents page frees this.'), id_for(step['id'])
        return None

    def _still_works(self, step):
        """Whether the person must keep off for this step. Closing the run of a lost agent says that they know about it."""
        run = self._run_records().get(id_for(step['id']))
        if run is None:     # About to be started, or never handed over.
            return not step['ended_at'] and self.clock.now() - parse_time(step['started_at']) < LAUNCH
        return is_live(run) and not run['closed']

    def _run_records(self):
        """Every run as recorded now, folded again only if something was added."""
        with self._reading:
            new = self.store.events(kind='run', after=self._runs_read[0])
            if new:
                events = self._runs_read[1] + new
                self._runs_read = new[-1]['seq'], events, runs_state.fold(events)
            return self._runs_read[2]

    # Moving goals along

    def tick(self):
        """Do whatever is due for every active goal. Safe to call at any time and from several processes."""
        if not self.live or not self._ticking.acquire(blocking=False):
            return
        try:
            states_by_id = self._states()
            self._watching = {i: n for i, n in self._watching.items() if i in states_by_id and states_by_id[i]['life'] == 'active'}
            for state in states_by_id.values():
                if state['rule'] and state['life'] in ('active', 'paused'):
                    self._end_if_over(state)
            states_by_id = self._states()
            for state in states_by_id.values():
                try:
                    if state['life'] == 'active':
                        self._advance(state['id'])
                    else:
                        self._finish(state)
                    problem = None
                except Exception as error:   # One goal's trouble must not hold up the others. The next tick tries again.
                    problem = str(error) or type(error).__name__
                    if state['id'] not in self._problems and not isinstance(error, (StoreError, HttpError, SourceError)):
                        traceback.print_exc(file=sys.stderr)
                before = self._problems.get(state['id'], (None, self.clock.now()))
                if before[0] != problem:
                    if problem is None:
                        del self._problems[state['id']]
                    else:   # Since when nothing has worked, whatever the message says now.
                        self._problems[state['id']] = problem, before[1]
                    self._publish(state['id'])
            self.rule.begin()
            if self._news_outside():
                self.rule.begin()
        finally:
            self._ticking.release()

    def _end_if_over(self, state):
        why = self.rule.over(state, self.look())
        if why:
            with self.store.transaction() as tx:
                tx.append(self._superseded(state, why))
            self._publish(state['id'])

    def _superseded(self, state, why):
        return self._event(state['id'], state['subject'], 'stopped', 'superseded', dict(reason=why, superseded=True), 'goal')

    def _advance(self, goal_id):
        refreshed = set()
        for _ in range(MOST_AT_ONCE):
            world = self.look()
            state = world.states[goal_id]
            if state['life'] != 'active':
                return
            self._close_settled(state, world.runs)
            result = self.plan(state, world)
            new = [q for q in result['questions'] if q['id'] not in state['asked']]
            if new:
                self._record(state, [('asked', 'asked:' + q['id'], dict(question=q)) for q in new])
                continue
            wanted, now = self._due(state, result), self.clock.now()    # In this order: "now" must not be older than what is due.
            due = [name for name, when in wanted.items() if when <= now and name not in refreshed]
            if result['next'] and not (due and result['next'][0] == 'start'):   # Whatever is due may show that no agent is needed.
                known = (world,) if result['next'][0] == 'start' else ()
                getattr(self, '_do_' + result['next'][0])(state, *result['next'][1:], *known)
                continue
            due += [name for name in self._with_news(state, result, now) if name not in due and name not in refreshed]
            if not due:
                return
            refreshed.update(due)
            self._read(due, now)

    def _read(self, names, now):
        for name in names:
            self._tried[name] = format_time(now)
            try:
                self.app.sources.refresh(name)      # A read that fails is recorded by the source and tried again later.
            except SourceError:
                pass

    def _with_news(self, state, result, now):
        """Sources to read now because a cheap look shows a change, such as a merge. This is what starts the next agent."""
        external_ids = [result['stack'].found[key]['external_id'] for key in watched(result)]
        self._watching[state['id']] = len(external_ids)
        found, every, refreshes = [], self._look_every(), self.store.refreshes()
        # Every source is asked, because one can report the pull requests and another the merges that failed.
        for name in self._with_looks() if external_ids else []:
            when, before, times = self._looks.get((state['id'], name), (None, None, 0))
            if when and when > now or self._just_read(refreshes.get(name), every, now):
                continue
            said = self._ask_for_news(name, external_ids)
            times = times + 1 if said and said == before else 0
            if said and said is not SourceError:
                found.append(name)
            self._looks[state['id'], name] = now + max(every, _pause(times)), said, times
        return found

    def _news_outside(self):
        """Look at pull requests outside goals whose failed merge would get an agent. Returns whether anything was read.

        Goals come first. This uses what they leave of the shared allowance, for those that have waited longest.
        """
        now, goals = self.clock.now(), sum(self._watching.values())
        room = AT_ONCE - math.ceil(goals * LOOK / self._look_every())
        if not room or self._next_outside and now < self._next_outside or not self._with_looks():
            return False
        external_ids, refreshes, found = self.rule.watched(self.look()), self.store.refreshes(), []
        self._outside = {k: v for k, v in self._outside.items() if k[0] in external_ids}
        for name in self._with_looks():
            if self._just_read(refreshes.get(name), LOOK, now):
                continue
            never = now - timedelta(days=36500), now, None, 0
            last = {i: self._outside.get((i, name), never) for i in external_ids}
            due = sorted((i for i in external_ids if last[i][1] <= now), key=lambda i: last[i][0])[:room]
            if not due:
                continue
            self._next_outside = now + LOOK
            said = self._ask_for_news(name, due)
            times = max((last[i][3] + 1 for i in due if said and last[i][2] == said), default=0)
            if said and said is not SourceError and (not times or self._read_again(name, now)):
                found.append(name)
            # News that names one of them says nothing about the others.
            named = [i for i in due if said and said is not SourceError and i in said] or due
            for i in due:
                self._outside[i, name] = (now, now + _pause(times), said, times) if i in named else (now, now + LOOK, *last[i][2:])
        self._read(found, now)
        return bool(found)

    def _read_again(self, name, now):
        """Whether news that a read did not explain may cause another one. Many pull requests with such news share one pause."""
        until, times = self._repeats.get(name, (now, 0))
        if now < until:
            return False
        times = times + 1 if now - until < LONGEST_PAUSE else 0
        self._repeats[name] = now + _pause(times), times
        return True

    def _just_read(self, row, every, now):
        read = max((parse_time(t) for t in ((row or {}).get('last_success_at'), (row or {}).get('last_failure_at')) if t), default=None)
        return read is not None and timedelta(0) <= now - read < every

    def _ask_for_news(self, name, external_ids):
        """The news, None or SourceError."""
        try:
            return self.app.sources.news(name, external_ids) or None
        except SourceError:     # The next full read says what is wrong.
            return SourceError

    def _do_start(self, state, step, world=None):
        """Record the step before anything starts, so a crash can neither lose it nor start it twice."""
        about = state['subject']
        step, context = _fitting(state, step)
        request = dict(request_id=step['id'], project=about['project'], goal=step['title'][:LONGEST], context=context,
                       repeatable=False, origin='goal')
        if state['worker']:
            request['worker'] = state['worker']
        facts = self.app.project_facts(about['project'])
        if facts['status'] == 'available':
            request.update({k: about[k] for k, rows in (('stack', facts['stacks']), ('workstream', facts['workstreams']))
                            if about[k] in {r['id'] for r in rows}})
        self._record(state, [('step_started', step['id'], dict(step=dict(step, request=request)))], step, world or self.look())

    def _do_launch(self, state, step):
        """Hand over a recorded step. app.runs returns the same run if this happened before."""
        now = self._state(state['id'])
        if now['last_seq'] != state['last_seq'] or self.clock.now() - parse_time(step['started_at']) > LAUNCH:
            return      # The next look decides again.
        try:
            run = self.app.runs.start(step['request'], actor=state['actor'])
        except HttpError as error:
            if id_for(step['id']) not in self._runs():
                self._do_ended(state, step['id'], 'not_started', str(error))
            return
        self._do_launched(state, step['id'], run['id'])
        now = self._state(state['id'])
        if now['life'] != 'active':     # Paused or stopped while the agent was starting.
            self._finish(now)

    def _do_launched(self, state, step_id, run_id):
        """Note the run even if the goal has changed meanwhile, because the agent exists."""
        with self.store.transaction() as tx:
            known = states.fold(tx.events(stream=states.stream(state['id'])))
            if known['steps'][step_id]['run'] is None:
                tx.append(self._event(state['id'], state['subject'], 'step_launched', step_id + ':launched',
                                      dict(step=step_id, run=run_id), 'goal'))
        self._publish(state['id'])

    def _do_ended(self, state, step_id, result, summary):
        before = state['steps'][step_id]['ends']
        self._record(state, [('step_ended', step_id + ':ended' + (':' + str(before) if before else ''), dict(step=step_id, result=result, summary=summary))])

    def _do_checked(self, state, step_id, outcome):
        self._record(state, [('step_checked', step_id + ':checked:' + str(state['steps'][step_id]['ends']), dict(step=step_id, outcome=outcome))])

    def _do_done(self, state, reason='Every pull request has merged.'):
        self._record(state, [('done', 'done', dict(reason=reason))])

    def _finish(self, state):
        """What is still to do for a goal that is paused, stopped or done: follow the agents it started, and start none."""
        runs = self._runs()
        for step in states.steps(state):
            run = runs.get(id_for(step['id']))
            if step['run'] is None and step['ended_at'] is None:
                if run:
                    self._do_launched(state, step['id'], run['id'])
                elif self.clock.now() - parse_time(step['started_at']) > LAUNCH:
                    self._do_ended(state, step['id'], 'not_needed', 'No agent was started, because the goal was ' + state['life'] + '.')
            elif step['ended_at'] is None and run and not is_live(run):
                self._do_ended(self._state(state['id']), step['id'], *(goals_steps.ending(run) if state['kind'] == states.BUILD else ending(run)))
                self._read_all()    # Its last push, before anyone else's can be mistaken for it.
            if state['stop_agent'] and is_live(run) and 'stop' in run['actions']:
                self.app.runs.act(run['id'], 'stop', dict(attempt=run['attempts'][-1]['id']), actor=state['actor'])
        self._close_settled(state, runs)

    def _read_all(self):
        for name in self.app.sources.sources if self.app.sources else ():
            try:
                self.app.sources.refresh(name)
            except SourceError:
                pass

    def _close_settled(self, state, runs):
        """A failed or dead agent asks the person what to do. This goal checks the facts and decides instead, so it closes the run."""
        every = states.steps(state)
        for step in every:
            run = runs.get(step['run'])
            over = step['result'] in ('died', 'never_began') or step['result'] == 'failed' and step['outcome'] and (
                step is not every[-1] or step['outcome'] in ('worked', 'moot'))
            if over and run and run['status'] in ('lost', 'failed') and not is_live(run) and 'close' in run['actions']:
                self.app.runs.act(run['id'], 'close', dict(
                    attempt=run['attempts'][-1]['id'], outcome='abandoned',
                    note='The agent ended without a result. Its goal decides what is still to do.'))

    # Recording

    def _event(self, goal_id, subject, kind, key, payload, actor=None):
        return dict(key='goal:' + goal_id + ':' + key, kind='goal.' + kind, stream=states.stream(goal_id), subject=subject,
                    at=format_time(self.clock.now()), actor=actor or (self.app.config.actor if self.app.config else 'person'), payload=payload)

    def _unchanged(self, tx, state):
        """Whatever was decided holds only for the state it was decided from."""
        latest = tx.events(stream=states.stream(state['id']), after=state['last_seq'], limit=1)
        if latest:
            raise Moved(409, 'This goal changed at the same moment. Nothing was done. Try again.')

    def _record(self, state, events, starting=None, world=None):
        # A step of another goal that began after this decision was made may even have ended since.
        known = {s['id'] for s in world.every if s['run'] or s['ended_at']} if starting else set()
        ours = self._folder(state['worker'], state['subject']['project']) if starting else None
        try:
            with self.store.transaction() as tx:
                self._unchanged(tx, state)
                if starting and world.missed(state, starting, runs_state.fold(tx.events(kind='run'))):
                    raise Moved(409, 'The person is starting an agent for this.')
                for other in _all_states(tx).values() if starting else ():
                    # Another goal is starting an agent on the same branches at this moment, before any run shows it.
                    if other['id'] != state['id'] and any(
                            (s['id'] not in known or s['run'] is None and s['ended_at'] is None) and world.reach(state, other, s) & world.touched(state, starting)
                            for s in states.steps(other)):
                        raise Moved(409, 'Another goal is starting an agent for this.')
                    if ours and other['id'] != state['id'] and _take_turns(state, other) and any(
                            s['ended_at'] is None and self.clock.now() - parse_time(s['started_at']) < LAUNCH for s in states.steps(other)) and (
                                ours == self._folder(other['worker'], other['subject']['project'])):
                        raise Moved(409, 'Another goal is starting an agent in the same folder.')
                for kind, key, payload in events:
                    tx.append(self._event(state['id'], state['subject'], kind, key, payload, 'goal'))
        except Moved:
            return      # Another process or the person was faster. The next look decides again.
        self._publish(state['id'])

    def _publish(self, goal_id):
        self.app.live.publish('goals', dict(goal=goal_id))

    def _changed(self, goal_id):
        self._publish(goal_id)
        self._wake.set()

    def _need_live(self):
        if not self.live:
            raise HttpError(409, 'The app is replaying a fixed time, so goals do nothing.')

    # In the serving app

    def start(self):
        if self.live:
            self._thread = threading.Thread(target=self._work, daemon=True, name='goals')
            self._thread.start()

    def _work(self):
        while not self._closing.is_set():
            try:
                self.tick()
            except Exception:   # Such as a busy store. The next round tries again.
                traceback.print_exc(file=sys.stderr)
            self._wake.wait(TICK_SECONDS)
            self._wake.clear()

    def close(self):
        """Stop deciding. Agents that are working go on, and the goal catches up at the next start."""
        self._closing.set()
        self._wake.set()


def _how_to_answer(question):
    return 'Start your answer with ' + ' or '.join('“' + c['label'] + '”' for c in question['choices']) + '.'


def _choice(question, text):
    """The choice that a typed answer begins with, and the rest as a note. Unclear answers are refused, never guessed."""
    plain = ' '.join(text.replace('’', "'").split())
    for c in question['choices']:
        label = c['label'].replace('’', "'")
        if plain.casefold().startswith(label.casefold()) and not plain[len(label):len(label) + 1].isalnum():
            return c['id'], plain[len(label):].strip(' .,:;-') or None
    raise HttpError(400, 'Nothing was done, because the answer was not clear. ' + _how_to_answer(question))


def _pause(times):
    """News that a read did not take in must not cause a read at every look, but is not forgotten either."""
    return min(LOOK * 2 ** min(times, 10), LONGEST_PAUSE)


class _World:
    """One look at every goal and run, so that all decisions of one round rest on the same things."""

    def __init__(self, goals):
        self.goals, self.states = goals, goals._states()
        self._observations, self._covered, self._places = {}, {}, {}
        self.said = [dict(a, id=i) for state in self.states.values() for i, a in state['answers'].items()]

    @cached_property
    def runs(self):
        return self.goals._runs()

    @cached_property
    def every(self):
        """The steps of all goals, oldest first."""
        return sorted((self._as_it_is(s) for state in self.states.values() for s in state['steps'].values()), key=lambda s: s['started_at'])

    def _as_it_is(self, step):
        """The step, also ended if its agent has ended but its own goal has not noted that yet. Other goals may look first."""
        run = self.runs.get(id_for(step['id']))
        if step['ended_at'] or step['run'] is None and run is None:
            return step
        if run is None:     # Nothing can say any more how it went, so waiting for its end would never stop.
            return dict(step, ended_at=step['started_at'], result='died', summary='The record of this agent cannot be read.')
        gone = [a['at'] for a in self.said if a['choice'] == 'gone' and a['about'].get('attempt') == run['attempts'][-1]['id']]
        if is_live(run) and not gone:
            return step
        result, summary = ending(run)
        return dict(step, ended_at=gone[0] if is_live(run) else run['attempts'][-1]['ended']['at'], result=result, summary=summary)

    def observations(self, project):
        if project not in self._observations:
            self._observations[project] = list(self.goals._observations(project))
        return self._observations[project]

    def covered(self, state):
        """The pull requests that a goal's agents may work on, however the goal names them."""
        if state['id'] not in self._covered:
            self._covered[state['id']] = set() if state['kind'] == states.BUILD else covered(state, self.observations(state['subject']['project']), self.goals.app.is_actor)
        return self._covered[state['id']]

    def shared(self, state):
        """The title of an earlier goal for some of the same pull requests. Which ones a stack has can change at any time."""
        for other in self.states.values():
            if not other['rule'] and other['life'] in ('active', 'paused') and (other['created_at'], other['id']) < (state['created_at'], state['id']) and (
                    self.covered(state) & self.covered(other)):
                return other['title']
        return None

    def others(self, state):
        """(run, what it does, the pull requests it may get in the way of) for agents that this goal did not start."""
        return self._live_others(state, self.runs)

    def _live_others(self, state, runs):
        ours = {id_for(i) for i in state['steps']}
        steps = {id_for(i): (other, s) for other in self.states.values() for i, s in other['steps'].items()}
        return [(run, run['goal'], self.reach(state, *steps[run['id']]) if run['id'] in steps else self.reach_of_run(state['subject']['project'], run))
                for run in runs.values() if run['id'] not in ours and is_live(run)]

    def missed(self, state, step, runs):
        """Whether an attempt that began since this look may get in the way of this step. runs are those recorded now."""
        seen = {a['id'] for run in self.runs.values() for a in run['attempts']}
        new = {i: run for i, run in runs.items() if run['attempts'] and run['attempts'][-1]['id'] not in seen}
        touched = self.touched(state, step)
        return any(reach & touched for _, _, reach in self._live_others(state, new))

    def reach(self, state, other, step):
        """The pull requests in this goal's project that a step of another goal may get in the way of."""
        if step['action'] == goals_steps.ACTION:
            return self._anywhere(state['subject']['project'], other['subject'])
        return self._stacked_with(state['subject']['project'], _keys(step), other['subject'], step['targets'])

    def touched(self, state, step=None):
        """What an agent of this goal may change in this step. For a list, that is anything of its code stack."""
        return self._anywhere(state['subject']['project'], state['subject']) if state['kind'] == states.BUILD else _keys(step)

    def _anywhere(self, project, about):
        """Every pull request of a code stack and those that share a branch with one, and the stack itself, because one that
        was just opened may not have been read. Nothing without a stack."""
        place = _place(about)
        if about['stack'] is None or about['project'] != project:
            return set()
        if place not in self._places:
            keys = {key_of(o) for o in self.observations(project) if o['kind'] == 'pull_request' and _place(o['subject']) == place}
            self._places[place] = {place} | self._stacked_with(project, keys, about)
        return self._places[place]

    def reach_of_run(self, project, run):
        """The same for an agent that no goal started. Unless a card says which pull request it is for, it may be any of its code stack."""
        rows, about = [o for o in self.observations(project) if o['kind'] == 'pull_request'], run['subject']
        one = from_card(rows, run)
        if one:
            return self._stacked_with(project, {key_of(one)}, about)
        named = about['stack'] is not None or run['card_id']    # Otherwise nothing ties it to code.
        return self._anywhere(project, about) | {key_of(o) for o in rows if named and _place(o['subject']) == _place(about)}

    def _stacked_with(self, project, keys, about, targets=()):
        """These pull requests and all that share a branch with them, directly or through others.

        Where nothing says what a pull request is built on, that may be any of the same code stack.
        """
        rows = {key_of(o): (o['source'], o['external_id'], o['facts'], _place(o['subject'])) for o in self.observations(project) if o['kind'] == 'pull_request'}
        started = [(t['source'], t['external_id'], t, rows.get(t['key'], (_place(about),))[-1]) for t in targets]  # The agent may be moving them.
        known = {b for row in rows.values() for b in _branches(*row[:3], only='branch')}

        def unclear(row):
            return not row[2].get('branch') or not row[2].get('base') or not _branches(*row[:3], only='base') <= known
        found, place = set(keys), _place(about)

        def spread(touched, joins=lambda row, places: False):
            """These and all that share a branch with them, or that joins() says of the code stacks that they are in."""
            while True:
                branches, places = {b for row in touched for b in _branches(*row[:3])}, {place, *(row[3] for row in touched)}
                new = {k for k, row in rows.items() if k not in found and (_branches(*row[:3]) & branches or joins(row, places))}
                if not new:
                    return touched
                found.update(new)
                touched = touched + [rows[k] for k in new]
        touched = spread(started + [rows[k] for k in keys if k in rows])
        anywhere = {row[3] for row in touched if unclear(row)}
        # One that joins only because it is unclear itself says nothing about the others of its code stack.
        spread(touched, lambda row, places: row[3] in anywhere or row[3] in places and unclear(row))
        return found


def _all_states(tx):
    streams = {}
    for event in tx.events(kind='goal'):
        streams.setdefault(event['stream'], []).append(event)
    return {s['id']: s for s in map(states.fold, streams.values()) if s}


def _branches(source, external_id, facts, only=None):
    """The branches that tell what this pull request is stacked with. Main branches do not."""
    return {(source, external_id.rpartition('#')[0], facts[k]) for k in ((only,) if only else ('branch', 'base'))
            if facts.get(k) and facts[k] not in TRUNKS}


def _take_turns(state, other):
    """Whether agents of these goals must not share a folder. other is None for an agent that no goal started.

    The person never chose to let agents of the standing rule work beside others, nor to start two on one code stack.
    """
    return state['rule'] or other is not None and (other['rule'] or state['subject']['stack'] is not None and (
        _place(state['subject']) == _place(other['subject'])))


def _place(about):
    return about['project'], about['stack']


def _keys(step):
    return {t['key'] for t in step['targets']}


def _same_stack(new, other):
    a, b = new['subject'], other['subject']
    return states.BUILD not in (new['kind'], other['kind']) and new['pull_requests'] is None and other['pull_requests'] is None and (a['project'], a['stack']) == (b['project'], b['stack'])


def _fitting(state, step):
    """The step and its instructions. If they are too long, the pull requests at the top wait for the next step."""
    while True:
        try:
            return step, goals_brief.context(state, step)
        except goals_brief.TooLong:
            if not step['targets']:
                raise
            if len(step['targets']) == 1:
                return step, goals_brief.context(state, step, brief=True)
        rows = step['targets'][:-1]
        step = dict(step, targets=rows, title=title(step['action'], rows, step['why']))


def _text(body, field, longest=LONGEST, required=True):
    value = body.get(field)
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > longest or (required and not value.strip()):
        raise HttpError(400, field + ': text of up to ' + str(longest) + ' characters required')
    return value.strip() or None


@contextmanager
def _refusals():
    try:
        yield
    except contracts.ContractError as error:
        raise HttpError(400, str(error)) from error
    except Conflict as error:
        raise HttpError(409, 'This request was already used for something different. Nothing was done.') from error


def register(app):
    """app.goals stays None while nothing can start agents."""
    if app.runs is None:
        return
    goals = app.goals = Goals(app, app.settings('goals'), live=app.clock.mode == 'real')
    app.on_start.append(goals.start)
    app.on_close.append(goals.close)
    app.page('/goals', 'goals.html', title='Goals')
    app.router.get('/api/goals', lambda request: json_response(goals.view()))
    app.router.get('/api/goals/{goal}', lambda request: json_response(goals.get(request.params['goal'])))
    app.router.post('/api/goals', lambda request: json_response(goals.create(request.json())))
    app.router.post('/api/goals/{goal}/{action}', lambda request: json_response(
        goals.act(request.params['goal'], request.params['action'], request.json())))
    app.add_observation_provider('goals', goals.observations)
    if hasattr(app, 'add_answer_receiver'):
        app.add_answer_receiver('goals', goals.receive)


def main():
    parser = argparse.ArgumentParser(description='Move every goal along once and show where each stands. For scheduled jobs.')
    parser.add_argument('--inbox', type=Path, required=True, help='The same configuration file the dashboard uses')
    args = parser.parse_args()
    from dashboard import build_app
    try:
        app = build_app(None, inbox_config=args.inbox)
        if app.goals is None:
            raise ValueError('The configuration names no workers, so goals cannot run.')
        app.runs.refresh()
        app.runs.wait()
        app.goals.tick()
        app.runs.wait()
        for goal in app.goals.view()['goals']:
            if goal['status'] not in ('done', 'stopped'):
                print(goal['title'] + ': ' + goal['status'].replace('_', ' ') + '. ' + (goal['problem'] or goal['detail']))
    except (ValueError, OSError, HttpError) as error:
        raise SystemExit('Cannot continue: ' + str(error)) from error


if __name__ == '__main__':
    main()
