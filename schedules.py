#!/usr/bin/env python3
"""Runs that start by themselves at the times the person set, and the daily brief of each project. See docs/SCHEDULES.md.

A schedule records that a time is taken, and only then starts the run. app.runs
owns the runs, and the inbox owns what needs the person.
"""
import needs_python  # noqa: F401  Must come first.
import argparse
import plistlib
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import timedelta
from functools import cached_property
from pathlib import Path
import actions
import contracts
import schedules_brief as briefs
import schedules_state as states
from clock import format_time, parse_time
from config import safe_url
from runs_state import id_for
from sources.errors import SourceError
from store import Conflict, StoreBusy, StoreError
from web import HttpError, json_response

ACTIONS = ('run_now', 'pause', 'resume', 'change', 'remove')
ACTOR = 'schedule'
TICK_SECONDS = 5
ASLEEP = timedelta(seconds=60)      # A round that took this long means that the computer slept.
NETWORK_SECONDS = 30                # What it gets to find its network again before an agent starts.
LAUNCH = timedelta(minutes=10)      # A start that a crash interrupted is tried again for this long.
FRESH = timedelta(minutes=10)       # Sources read within this time are not read again for a brief.
OLD_BRIEF = timedelta(hours=24)
FORGET_ASK = timedelta(days=7)      # After the person dealt with it.
CLOSED = ('answered', 'resolved', 'complete', 'merged', 'closed')
OWN = ('briefs', 'schedules', 'runs', 'goals')
SHOWN_HISTORY = 20
LIVE = ('queued', 'running', 'waiting_for_person', 'lost')
BECAUSE = dict(closed='The app was closed or the computer was asleep.', busy='The run before it was still going.')


class Moved(HttpError):
    """Someone else recorded something about schedules first."""


class _Look:
    """Every schedule and every ask as they stood after one event."""

    def __init__(self, states_by_id, seen):
        self.states, self.seen = states_by_id, seen
        self.asks = states.fold_asks(sorted((b for s in states_by_id.values() for b in s['briefs']), key=lambda b: b['seq']))

    @cached_property
    def runs(self):
        """run ID -> (schedule, label)."""
        return {id_for(states.request_id(s, label)): (s, label) for s in self.states.values() for label in s['starts']}


class Schedules:
    """Every rule about schedules. The pages, the inbox and the command line all go through here."""

    def __init__(self, app, live=True, zone=None):
        self.app, self.store, self.clock, self.live, self.zone = app, app.store, app.clock, live, zone
        self._ticking, self._wake, self._closing, self._thread = threading.Lock(), threading.Event(), threading.Event(), None
        self._reading, self._events, self._folded, self._latest = threading.Lock(), {}, {}, _Look({}, 0)
        self._over, self._preparing, self._problems = set(), {}, {}     # Runs that need no more looks; starts under way; by schedule.
        self._not_now = {}      # By schedule: the last event before a “Run now” that failed, and why it did.
        app.runs.refusals.append(self.replaced)
        app.runs.settled.append(self.settles)

    # Reading. Nothing below changes anything.

    def look(self):
        """Reads only the events that are new since last time."""
        with self._reading:
            new = self.store.events(kind='schedule', after=self._latest.seen)
            for event in new:
                self._events.setdefault(event['stream'], []).append(event)
            for stream in {e['stream'] for e in new}:
                self._folded[stream] = states.fold(self._events[stream])
            if new:
                self._latest = _Look({s['id']: s for s in self._folded.values()}, new[-1]['seq'])
            return self._latest

    def _need(self, look, schedule_id):
        state = look.states.get(schedule_id)
        if state is None or state['life'] == 'removed':
            raise HttpError(404, 'Unknown schedule')
        return state

    def _run(self, state, label):
        """The run for one time, or None if none was started."""
        try:
            return self.app.runs.get(id_for(states.request_id(state, label)))
        except HttpError:
            return None

    def _find(self, run):
        """(schedule, label) that a run belongs to, or (None, None)."""
        return self.look().runs.get(run['id'], (None, None)) if run['origin'] == ACTOR else (None, None)

    def writes_brief(self, run_id):
        """Whether this run's own words may quote messages from elsewhere, which no other agent should be told."""
        state, _ = self.look().runs.get(run_id, (None, None))
        return state is not None and state['kind'] == 'brief'

    def _later(self, state, label):
        """Labels of later runs that did start."""
        labels = list(state['starts'])
        return [n for n in labels[labels.index(label) + 1:] if not state['starts'][n]['failed']]

    def replaced(self, run):
        """Why this run must not be continued or started again, and the run in the way. Runs.refusals asks."""
        state, label = self._find(run)
        later = self._later(state, label) if state else []
        return ('Its schedule has started a newer run since.', id_for(states.request_id(state, later[-1]))) if later else None

    def settles(self, run):
        """Why nobody needs to look at the result of this ended run, or None. Runs.settled asks."""
        state, label = self._find(run)
        if state is None:
            return None
        brief = state['starts'][label]['brief']
        if state['kind'] == 'brief' and run['status'] == 'succeeded':
            return 'The project page says that it held no brief.' if brief and brief['empty'] else 'Its result is the brief on the project page.'
        for later in self._later(state, label):
            ended = self.store.events(stream='run:' + id_for(states.request_id(state, later)), kind='run.attempt_ended')
            if any(e['payload']['outcome'] == 'succeeded' and not e['payload']['ignored'] for e in ended):
                return 'A newer run of its schedule has succeeded. The Schedules page still shows this one.'
        return None

    def _title(self, project):
        try:
            return self.app.project_facts(project)['title']
        except HttpError:
            return project

    def _show(self, state, runs, titles):
        now, project = self.clock.now(), state['project']
        if project not in titles:
            titles[project] = self._title(project)
        waiting, following = states.due(state, now, self.zone) if state['life'] == 'active' and self.live else ([], None)
        history = [self._show_start(state, s, runs) for s in list(state['starts'].values())[-SHOWN_HISTORY:]]
        last = history[-1] if history else None
        history += [dict(kind='missed', seq=m['seq'], at=m['last'], first=m['first'], count=m['count'], why=BECAUSE[m['because']]) for m in state['missed'][-SHOWN_HISTORY:]]
        history.sort(key=lambda h: h.pop('seq'), reverse=True)
        missed = next((h for h in history[:1] if h['kind'] == 'missed'), None)
        working = bool(last and last['status'] in LIVE)
        problem = None if project in self.app.projects else 'This project is no longer in the configuration, so nothing is started.'
        if state['life'] == 'paused':
            status = 'paused'
        elif problem or last and last['status'] == 'not_started':
            status = 'problem'
        elif state['id'] in self._preparing or working:
            status = 'working'
        else:
            status = 'waiting'
        return dict(
            {k: state[k] for k in ('id', 'kind', 'title', 'goal', 'note', 'worker', 'times', 'if_missed', 'repeatable', 'life', 'created_at')},
            project=project, project_title=titles[project], times_text=states.times_text(state['times']), status=status,
            next=format_time(following[1]) if following and not problem else None,
            overdue=dict(at=format_time(waiting[-1][1]), why=BECAUSE['busy'] if working else None) if waiting else None,
            last=last, missed=missed, history=history[:SHOWN_HISTORY], more=len(state['starts']) + len(state['missed']) > SHOWN_HISTORY,
            preparing=state['id'] in self._preparing, problem=problem or self._problems.get(state['id']) or self._refused_now(state),
            actions=self._actions(state, working, problem) if self.live else [])

    def _refused_now(self, state):
        """Why the last “Run now” started nothing, until anything else happens to the schedule."""
        seq, why = self._not_now.get(state['id'], (None, None))
        return why if seq == state['last_seq'] else None

    def _actions(self, state, working, problem):
        run = [] if working or problem or state['id'] in self._preparing else ['run_now']
        return run + ['resume' if state['life'] == 'paused' else 'pause', 'change', 'remove']

    def _show_start(self, state, start, runs):
        run = runs.get(id_for(states.request_id(state, start['label'])))
        late = parse_time(start['at']) - parse_time(start['due'])
        return dict(
            kind='run', seq=start['seq'], at=start['at'], due=None if start['by_hand'] else start['due'], by_hand=start['by_hand'],
            late=not start['by_hand'] and late > states.PROMPT, run=run and run['id'],
            status=run['status'] if run else 'not_started' if start['failed'] else 'queued',
            ended_at=run and run['ended_at'], where=run and run['where'],
            detail=(run['detail'] or run['progress_text']) if run else start['failed'], brief=start['brief'] is not None)

    def _runs(self):
        return {r['id']: r for r in self.app.runs.view()['runs']}

    def view(self):
        look, runs, titles = self.look(), self._runs(), {}
        shown = [self._show(s, runs, titles) for s in look.states.values() if s['life'] != 'removed']
        shown.sort(key=lambda s: (s['project_title'].casefold(), s['kind'] != 'brief', s['title'].casefold(), s['id']))
        return dict(now=format_time(self.clock.now()), live=self.live, schedules=shown,
                    workers=[dict(name=n, access=self._access(n)) for n in self._workers()], defaults={k: self._default(k) for k in states.KINDS},
                    projects=[dict(id=p, title=titles.get(p) or self._title(p)) for p in self.app.projects])

    def _workers(self):
        return [w['name'] for w in self.app.runs.view()['workers'] if w['starts']]

    def _access(self, name):
        """read or edit, or None if the app cannot know what this worker may do."""
        return getattr(self.app.runs.workers[name], 'settings', {}).get('access')

    def _default(self, kind):
        """The worker for a schedule that names none. A brief only reads, so one that can do no more comes first."""
        names = self._workers()
        return next((n for n in names if kind == 'brief' and self._access(n) == 'read'), next(iter(names), None))

    def get(self, schedule_id):
        return self._show(self._need(self.look(), schedule_id), self._runs(), {})

    # What the inbox reads

    def _decided(self):
        """ask ID -> when the person dealt with it."""
        result = {}
        for d in actions.fold(self.store.events(kind='card')).values():
            for source, external_id, _, since in d['evidence'] if d and d['action'] in ('done', 'not_mine', 'answer') else ():
                if source == 'briefs':
                    result[external_id] = max(d['at'], result.get(external_id, ''))
        return result

    def _open_asks(self, look, project=None):
        """Every ask the inbox still knows, the newest first. One that changed after the person dealt with it is open again."""
        decided, result = self._decided(), []
        for ask in look.asks.values():
            at = decided.get(ask['id'])
            settled = bool(at and at >= ask['since'])
            if ask['project'] in self.app.projects and project in (None, ask['project']) and not (
                    settled and self.clock.now() - parse_time(at) > FORGET_ASK):
                # Whatever agents say about a settled ask later is no news, so it stays as it was when the person settled it.
                doubt = next((why for since, why in reversed(ask['doubts']) if since <= at), None) if settled else ask['doubt']
                result.append(dict(ask, settled=settled, doubt=doubt))
        return sorted(result, key=lambda a: (not a['settled'], a['seen_at'], a['since']), reverse=True)

    def found_asks(self, now):
        """Asks from places the app cannot read, as requests that an agent inferred."""
        hosts, result = self.app.config.hosts, []
        for ask in self._open_asks(self.look()):
            place = dict(label='Where it was asked', url=ask['link'])
            if safe_url(ask['link'], hosts) is None:
                place['id'] = ask['link'] + ' (allowed_link_hosts in the configuration does not list this host)'
            o = dict(source='briefs', external_id=ask['id'], version='unset', kind='request', asked='inferred', link=place,
                     subject=dict(project=ask['project']), observed_at=min(ask['seen_at'], format_time(now)), since=ask['since'],
                     facts=dict(title=ask['title'], status='unknown' if ask['doubt'] else 'pending', holder=ask['holder'],
                                requester=ask['requester'], due=ask['due'], quote=ask['quote'],
                                first_quote=ask['quotes'][0] if ask['quotes'][0] != ask['quote'] else None,
                                found_by='An agent that wrote the daily brief', doubt=ask['doubt']))
            result.append(dict(o, version=contracts.content_version(o)))
        return result

    def not_starting(self, now):
        """Schedules whose latest run could not be started. The runs that did start speak for themselves."""
        result = []
        for state in self.look().states.values():
            start = next(reversed(state['starts'].values()), None)
            if state['life'] != 'active' or not start or not start['failed'] or state['project'] not in self.app.projects or self._run(state, start['label']):
                continue
            o = dict(source='schedules', external_id=state['id'], version='unset', kind='work', subject=dict(project=state['project']),
                     observed_at=format_time(now), since=start['at'], link=dict(label='Schedule', id=state['id']),
                     facts=dict(title='Schedule: ' + state['title'], status='stalled', material=True, holder=self.app.config.actor,
                                detail='Its latest run could not start. ' + start['failed']))
            result.append(dict(o, version=contracts.content_version(o)))
        return result

    # Asking for something

    def create(self, request, actor=None):
        """Add a schedule. The same request_id returns the first one."""
        self._need_live()
        with _refusals():
            request_id = contracts.identifier(request.get('request_id'), 'request_id')
            project = contracts.identifier(request.get('project'), 'project')
            self.app.require_project(project)
            spec = states.specification({k: v for k, v in request.items() if k not in ('request_id', 'project')})
            schedule_id = states.schedule_id(request_id)

            def decide(look):
                known = look.states.get(schedule_id)
                if known is None:
                    self._check_worker(spec['worker'])
                    if spec['kind'] == 'brief' and any(s['kind'] == 'brief' and s['project'] == project and s['life'] != 'removed'
                                                       for s in look.states.values()):
                        raise HttpError(409, 'This project already has a brief. Change that one instead.')
                return dict(id=schedule_id, project=project), [('created', 'created', dict(id=schedule_id, schedule=spec))]
            self._decide(decide, actor)
        return self.get(schedule_id)

    def _check_worker(self, name):
        choices = self._workers()
        if not choices or name is not None and name not in choices:
            raise HttpError(400, 'Choose one of these workers: ' + ', '.join(choices) if choices else
                            'No worker that can start agents is configured. See docs/RUNS.md.')

    def act(self, schedule_id, action, body, actor=None):
        """Carry out one of ACTIONS for the person. Repeating one does no harm."""
        self._need_live()
        if action not in ACTIONS:
            raise HttpError(404, 'Unknown action')
        with _refusals():
            if action == 'run_now':
                return self._run_now(schedule_id, contracts.identifier(body.get('request_id'), 'request_id'), actor)

            def decide(look):
                state = self._need(look, schedule_id)
                if action == 'change':
                    changes = {k: v for k, v in states.changes(body, state['kind']).items() if state[k] != v}
                    if changes.get('worker'):
                        self._check_worker(changes['worker'])
                    for name in ('title', 'goal'):
                        if name in changes and not changes[name]:
                            raise HttpError(400, 'schedule.' + name + ': text required')
                    events = [('changed', changes)] if changes else []
                elif action == 'remove':
                    events = [('removed', {})]
                else:
                    wanted = dict(pause='paused', resume='active')[action]
                    events = [] if state['life'] == wanted else [(dict(pause='paused', resume='resumed')[action], {})]
                return state, [(kind, kind + ':' + str(state['last_seq']), payload) for kind, payload in events]
            self._decide(decide, actor)
        return dict(id=schedule_id, removed=True) if action == 'remove' else self.get(schedule_id)

    def _decide(self, decide, actor):
        """decide(look) returns (schedule, events). It is asked again if something was recorded meanwhile."""
        for last_try in (False, False, True):
            look = self.look()
            try:
                return self._record(look, *decide(look), actor)
            except Moved:
                if last_try:
                    raise

    def _run_now(self, schedule_id, request_id, actor):
        label, look = 'now:' + request_id, self.look()
        state = self._need(look, schedule_id)
        if label not in state['starts'] and self._preparing.get(schedule_id) != label:
            if state['project'] not in self.app.projects:
                raise HttpError(409, 'This project is no longer in the configuration.')
            state, busy = self._follow(state)
            if busy or schedule_id in self._preparing:
                raise HttpError(409, 'Nobody knows whether its last run has ended. Decide about that one on the Agents page first.'
                                if busy and busy['status'] == 'lost' else
                                'Its last run waits for your answer. Give it on the Agents page, or stop the run there first.'
                                if busy and busy['status'] == 'waiting_for_person' else
                                'Its last run is still going. Wait for it, or stop it on the Agents page first.')
            self._preparing[schedule_id] = label
            self._not_now.pop(schedule_id, None)

            def job():
                try:
                    for last_try in (False, False, True):
                        now = self._need(self.look(), schedule_id)
                        if label in now['starts'] or self._follow(now)[1]:
                            return      # Its time came while the sources were read, or the same press arrived twice.
                        try:
                            return self._start(now, label, format_time(self.clock.now()), (), actor)
                        except Moved:
                            if last_try:
                                raise
                except Exception as error:
                    self._not_now[schedule_id] = (self.look().states[schedule_id]['last_seq'], 'It could not be started: ' + (str(error) or type(error).__name__))
                    traceback.print_exc(file=sys.stderr)
                finally:
                    self._preparing.pop(schedule_id, None)
                    self._publish(schedule_id)
            if state['kind'] == 'brief' and self._old_sources():    # Reading them can take a while, and the person should not wait.
                threading.Thread(target=job, daemon=True, name='schedule-now').start()
            else:
                job()
        return self.get(schedule_id)

    # Moving along

    def tick(self):
        """One look at every schedule. Safe to run in several processes at once."""
        if not self.live or not self._ticking.acquire(blocking=False):
            return
        try:
            if hasattr(time, 'tzset'):
                time.tzset()    # The computer may have travelled.
            for schedule_id in self.look().states:
                if schedule_id in self._preparing:
                    continue
                try:
                    self._advance(self.look().states[schedule_id])
                    self._problems.pop(schedule_id, None)
                except (Moved, StoreBusy):
                    pass        # Another process or the person was faster. The next round decides again.
                except Exception as error:
                    self._problems[schedule_id] = str(error) or type(error).__name__
                    traceback.print_exc(file=sys.stderr)
        finally:
            self._ticking.release()

    def late(self):
        """Whether something came due a while ago, for example while the computer slept."""
        now = self.clock.now()
        return any(now - at > timedelta(minutes=2) for s in self.look().states.values() if s['life'] == 'active'
                   for _, at in states.due(s, now, self.zone)[0])

    def _follow(self, state):
        """Deal with the latest run. Returns the schedule as it is then, and that run if it is still going."""
        start = next(reversed(state['starts'].values()), None)
        if start is None or states.request_id(state, start['label']) in self._over:
            return state, None
        run = self._run(state, start['label'])
        if run is None:
            if start['failed'] is None:
                self._launch(state['id'], start['label'])
                state = self.look().states[state['id']]
                run = self._run(state, start['label'])
            if run is None:
                return state, None
        if run['status'] in LIVE:
            return state, run
        if state['kind'] == 'brief' and start['brief'] is None and run['status'] == 'succeeded':
            self._read_brief(state, start, run)
            state = self.look().states[state['id']]
        if run['status'] == 'succeeded' or run['closed']:     # The person may still start a failed one again.
            self._over.add(states.request_id(state, start['label']))
        return state, None

    def _advance(self, state):
        state, going = self._follow(state)
        look = self.look()
        if look.states[state['id']]['last_seq'] != state['last_seq']:
            raise Moved(409, 'This schedule changed at the same moment.')
        if state['life'] != 'active' or state['project'] not in self.app.projects:
            return
        waiting, following = states.due(state, self.clock.now(), self.zone)
        if not waiting:
            return
        label, at = waiting[-1]
        if not states.may_start(state, at, following[1], self.clock.now()):
            self._record(look, state, [self._missed(state, waiting, going)], ACTOR)
        elif going is None:
            self._start(state, label, format_time(at), waiting[:-1], None)
        elif state['kind'] == 'brief':      # An old brief is worth nothing once the next is due, and it changes nothing.
            self.app.runs.give_up(going['id'], going['attempts'][-1]['id'], 'The next brief is due.', ACTOR)     # The next round starts that one.

    def _missed(self, state, waiting, going=None):
        """One record for every time that passed without a run."""
        before = next(reversed(state['starts'].values()), None)
        run = going or before and self._run(state, before['label'])
        first = format_time(waiting[0][1])
        busy = going or run and run['created_at'] <= first and (run['ended_at'] or '') >= first
        label, last = waiting[-1]
        return 'missed', 'missed:' + label, dict(last_label=label, last=format_time(last), first=first, count=len(waiting),
                                                 because='busy' if busy else 'closed')

    def _start(self, state, label, due, older, actor):
        """Record that this time is taken, with all that the run needs, and then start it. state is what the decision was based on."""
        if state['kind'] == 'brief':
            for name in self._old_sources():
                try:
                    self.app.sources.refresh(name)
                except SourceError:
                    pass        # The brief says how old each source is.
        look = self.look()
        if look.states[state['id']]['last_seq'] != state['last_seq']:
            raise Moved(409, 'This schedule changed at the same moment. Nothing was started. Try again.')
        start = dict(label=label, due=due, by_hand=label.startswith('now:'), request=None, refs={}, basis=[], today={})
        events = [self._missed(state, older)] if older else []
        try:
            start.update(self._request(look, state, label))
            events.append(('started', 'started:' + label, start))
        except (HttpError, ValueError) as error:
            events += [('started', 'started:' + label, start), ('not_started', 'not_started:' + label, dict(label=label, reason=str(error)))]
        self._record(look, state, events, actor or ACTOR)
        if start['request']:
            self._launch(state['id'], label)

    def _request(self, look, state, label):
        """What app.runs is asked for, and for a brief also what its numbers mean and what it was written from."""
        worker = state['worker'] or self._default(state['kind'])
        common = dict(request_id=states.request_id(state, label), project=state['project'], origin=ACTOR, repeatable=state['repeatable'],
                      **({'worker': worker} if worker else {}))
        if state['kind'] == 'run':
            words = 'The schedule “' + state['title'] + '” started this run (' + states.times_text(state['times']) + '). The person may not be there.'
            return dict(request=dict(common, goal=state['goal'], context=words + ('\n\n' + state['note'] if state['note'] else '')))
        basis = self._sources()
        earlier = max((b for s in look.states.values() for b in s['briefs'] if s['project'] == state['project'] and not b['brief']['empty']),
                      key=lambda b: b['seq'], default=None)
        cards = self.app.actions.cards()
        told = [c for c in cards if not any(e['source'] == 'runs' and self.writes_brief(e['external_id']) for e in c['evidence'])]
        text, refs = briefs.write_context(self.app, state, told, self.clock.now(), self.zone, basis, self._open_asks(look, state['project']), earlier,
                                          self._unused_answers(state))
        return dict(request=dict(common, goal=briefs.GOAL.format(title=self._title(state['project'])[:200]), context=text), refs=refs, basis=basis,
                    today={c['id']: c['evidence_key'] for c in cards if c['subject']['project'] == state['project'] and c['lane'] == 'today'})

    def _unused_answers(self, state):
        """[(question, answer)] that the person gave to agents which then wrote no brief, the newest first."""
        decisions, result = [d for d in actions.fold(self.store.events(kind='card')).values() if d and d['action'] == 'answer'], {}
        for start in list(reversed(state['starts'].values()))[:SHOWN_HISTORY]:
            if start['brief'] and not start['brief']['empty']:
                break
            run = self._run(state, start['label'])
            if run is None:
                continue
            # An answer from Today may have come too late for the agent. Its decision still holds it.
            given = [(d['question'], d['text'], d['at']) for d in decisions if ['runs', run['id']] in [row[:2] for row in d['evidence']]]
            given += [(a['text'], a['answer'], a['answered_at']) for a in run['answers']]
            for question, answer, _ in sorted(given, key=lambda g: g[2], reverse=True):
                result.setdefault(question, answer)
        return list(result.items())

    def _launch(self, schedule_id, label):
        """Hand over a recorded start. app.runs returns the same run if this happened before."""
        state = self.look().states[schedule_id]
        start = state['starts'][label]
        if start['failed'] or not start['request']:
            return
        if state['life'] == 'removed' or self.clock.now() - parse_time(start['at']) > LAUNCH:
            reason = 'The app stopped before the agent started.'
        else:
            try:
                self.app.runs.start(start['request'], actor=ACTOR)
                return self._publish(schedule_id)
            except HttpError as error:
                reason = str(error)
        if self._run(state, label) is None:
            try:
                self._record(self.look(), state, [('not_started', 'not_started:' + label, dict(label=label, reason=reason))], ACTOR)
            except Moved:
                pass    # The next round finds it again.

    def _read_brief(self, state, start, run):
        look, project = self.look(), state['project']
        try:
            reader = briefs.Reader(project, start['refs'], self._known_asks(look), self._followed(), self.app.is_actor, self.app.config.actor, self.zone)
            brief = reader.read((run['result'] or {}).get('summary') or '')
        except StoreError:
            raise       # Nothing is wrong with the answer. The next round reads it.
        except Exception as error:      # Someone else's words may have shaped the answer. It must not stop the schedule.
            traceback.print_exc(file=sys.stderr)
            brief = briefs.Reader.unreadable(type(error).__name__)
        self._record(look, state, [('brief_written', 'brief:' + start['label'], dict(
            label=start['label'], project=project, run=run['id'], read_at=run['ended_at'], brief=brief))], ACTOR)

    def _known_asks(self, look):
        """Every ask found for any project, by ID. One message can matter to several, and has its card where it was found first."""
        decided = self._decided()
        return {k: dict(a, settled=decided.get(k, '') >= a['since']) for k, a in look.asks.items() if a['project'] in self.app.projects}

    def _followed(self):
        """Every address that something open here already points to, in any project."""
        seen = [o for o in self.app.observations()[0] if o['source'] not in OWN and (o['facts'].get('status') or o['facts'].get('state')) not in CLOSED]
        links = [e['link'] for e in seen + [e for c in self.app.actions.cards() for e in c['evidence'] if e['source'] not in OWN]]
        return {briefs.address(link['url']) for link in links if link and link['url']} - {None}

    def _sources(self):
        reads, names = self.store.refreshes(), self.app.sources.sources if self.app.sources else {}
        return [dict(name=n, title=str(getattr(s, 'title', None) or n), last=(reads.get(n) or {}).get('last_success_at'),
                     failed=n in reads and not reads[n]['ok']) for n, s in names.items()]

    def _old_sources(self):
        now = self.clock.now()
        return [s['name'] for s in self._sources() if self.app.sources.sources[s['name']].live
                and (s['last'] is None or now - parse_time(s['last']) > FRESH)]

    # Recording

    def _record(self, look, state, events, actor=None):
        """What was decided holds only if nothing about schedules was recorded since. Another schedule may have found the same ask."""
        if not events:
            return
        with self.store.transaction() as tx:
            keys = ['schedule:' + state['id'] + ':' + key for _, key, _ in events]
            if tx.events(kind='schedule', after=look.seen, limit=1):
                raise Moved(409, 'A schedule changed at the same moment. Nothing was done. Try again.')
            for (kind, _, payload), key in zip(events, keys):
                tx.append(dict(key=key, kind='schedule.' + kind, stream=states.stream(state['id']), subject=dict(project=state['project']),
                               at=format_time(self.clock.now()), actor=actor or self.app.config.actor, payload=payload))
        self._publish(state['id'])
        self._wake.set()

    def _publish(self, schedule_id):
        self.app.live.publish('schedules', dict(schedule=schedule_id))

    def _need_live(self):
        if not self.live:
            raise HttpError(409, 'The app is replaying a fixed time, so schedules do nothing.')

    # In the serving app

    def start(self):
        if self.live:
            self._thread = threading.Thread(target=self._work, daemon=True, name='schedules')
            self._thread.start()

    def _work(self):
        while not self._closing.is_set():
            try:
                self.tick()
            except Exception:   # Such as a busy store. The next round tries again.
                traceback.print_exc(file=sys.stderr)
            self._wake.clear()
            before = self.clock.now()
            self._wake.wait(TICK_SECONDS)
            if self.clock.now() - before > ASLEEP:
                self._closing.wait(NETWORK_SECONDS)

    def close(self):
        """Start nothing more. Agents that are working go on, and the next start of the app picks up their results."""
        self._closing.set()
        self._wake.set()


@contextmanager
def _refusals():
    try:
        yield
    except contracts.ContractError as error:
        raise HttpError(400, str(error)) from error
    except Conflict as error:
        raise HttpError(409, 'This request was already used for something different. Nothing was done.') from error


# The brief on a project's page

def project_brief(app, project):
    """The latest brief with every item as it is now, and what the app itself would put first."""
    app.require_project(project)
    service, now = app.schedules, app.clock.now()
    everything = app.actions.cards()
    cards = [c for c in everything if c['subject']['project'] == project]
    current = [c for c in cards if c['lane'] in ('today', 'watch')]
    result = dict(now=format_time(now), can_schedule=bool(service and service.live), workers=service._workers() if service else [], schedule=None, brief=None, unread=None,
                  old=True, counts={lane: sum(c['lane'] == lane for c in cards) for lane in ('today', 'watch')},
                  picked=[_card_item(c) for c in current[:1 + briefs.WEEK]], new=[])
    if service is None:
        return result
    look = service.look()
    mine = [s for s in look.states.values() if s['project'] == project and s['kind'] == 'brief']
    state = next((s for s in mine if s['life'] != 'removed'), None)
    if state:
        result['schedule'] = service._show(state, service._runs(), {})
    rows = sorted(((s, b) for s in mine for b in s['briefs']), key=lambda pair: pair[1]['seq'])
    if rows and rows[-1][1]['brief']['empty']:
        last = rows[-1][1]
        result['unread'] = dict(at=last['read_at'], run=last['run'], problems=last['brief']['problems'])
    written = next((pair for pair in reversed(rows) if not pair[1]['brief']['empty']), None)
    if written is None:
        return result
    owner, row = written
    start, brief, resolve = owner['starts'][row['label']], row['brief'], _Resolver(app, project, everything)
    asks = brief['asks']
    reported = {a['id'] for a in asks['new']} | {*asks['seen'], *asks['doubt'], *asks['changed']}

    def is_news(card):
        """Whether this needs the person now and did not, or not for this reason, when the agent was given its facts."""
        return card['lane'] == 'today' and start['today'].get(card['id']) != card['evidence_key'] and not any(
            e['source'] == 'briefs' and e['external_id'] in reported for e in card['evidence'])
    result.update(
        old=now - parse_time(row['read_at']) > OLD_BRIEF,
        new=[_card_item(c) for c in current if is_news(c)],
        brief=dict(written_at=row['read_at'], facts_at=start['at'], run=row['run'], status=brief['status'], text=brief['text'],
                   nothing=brief['today']['why'] if brief['today'] and brief['today']['kind'] == 'none' else None,
                   today=resolve(brief['today']) if brief['today'] and brief['today']['kind'] != 'none' else None,
                   week=[resolve(i) for i in brief['week']], read=brief['read'], problems=brief['problems'], basis=start['basis'],
                   facts=sum(r['kind'] != 'ask' for r in start['refs'].values()),
                   asks={k: len(v) for k, v in asks.items()}))
    return result


def _card_item(card, why=None):
    return dict(kind='card', title=card['title'], why=why or card['why'], href='/#' + card['id'], state=card['lane'], due=card['due'], now=None)


class _Resolver:
    """Shows each item of a brief as the app knows it now. The brief gives only the choice and the reason."""

    def __init__(self, app, project, cards):
        self.app, self.cards = app, {c['id']: c for c in cards}
        self.asks = {e['external_id']: c for c in cards for e in c['evidence'] if e['source'] == 'briefs'}
        self.goals = {g['id']: g for g in app.goals.view()['goals']} if app.goals else {}
        self.steps = {i['ref']: i for i in (app.project_facts(project).get('merge_order') or {}).get('next', ())}

    def __call__(self, item):
        kind, found = item['kind'], None
        if kind in ('card', 'ask'):
            found = (self.cards if kind == 'card' else self.asks).get(item['id'])
            if found:
                shown = _card_item(found, item['why'])
                return dict(shown, kind=kind, now=(found['decision'] or {}).get('text') or 'An agent is working on it' if found['lane'] == 'set_aside' else None)
        elif kind == 'goal' and item['id'] in self.goals:
            goal = self.goals[item['id']]
            over = goal['status'] in ('done', 'stopped')
            return dict(kind=kind, title=goal['title'], why=item['why'], href='/goals#' + goal['id'], due=None, state='gone' if over else 'goal',
                        now='This goal is ' + goal['status'] if over else None)
        elif kind == 'step' and item['id'] in self.steps:
            step = self.steps[item['id']]
            return dict(kind=kind, title=step['title'], why=item['why'], href=safe_url(step['url'], self.app.config.hosts) or '#next', due=None, state='step', now=None)
        return dict(kind=kind, title=item['title'], why=item['why'], href=None, state='gone', due=None, now='No longer open here')


def register(app):
    """app.schedules stays None while nothing can start agents. A project's page then shows what the app itself puts first."""
    if app.config is None:
        return
    app.router.get('/api/brief/{project}', lambda request: json_response(project_brief(app, request.params['project'])))
    if app.runs is None:
        return
    service = app.schedules = Schedules(app, live=app.clock.mode == 'real')
    app.on_start.append(service.start)
    app.on_close.append(service.close)
    app.page('/schedules', 'schedules.html', title='Schedules')
    app.router.get('/api/schedules', lambda request: json_response(service.view()))
    app.router.post('/api/schedules', lambda request: json_response(service.create(request.json())))
    app.router.post('/api/schedules/{schedule}/{action}', lambda request: json_response(
        service.act(request.params['schedule'], request.params['action'], request.json())))
    app.add_observation_provider('briefs', service.found_asks)
    app.add_observation_provider('schedules', service.not_starting)


# Command line

def launch_agent(inbox, port=None, minutes=5):
    """A launchd job for macOS: run what is due every few minutes or, with a port, keep the dashboard itself open."""
    import os
    here = Path(__file__).resolve().parent
    folder = inbox.resolve().parent
    name = 'command-center.' + ('dashboard' if port else 'schedules')
    job = dict(Label=name, WorkingDirectory=str(here), RunAtLoad=True,
               AbandonProcessGroup=True,        # Agents go on after the program that started them ends.
               EnvironmentVariables=dict(PATH=os.environ.get('PATH', '/usr/bin:/bin')),
               StandardOutPath=str(folder / (name + '.log')), StandardErrorPath=str(folder / (name + '.log')))
    if port:
        words = [here / 'dashboard.py', '--inbox', inbox.resolve(), '--port', port]
        job['KeepAlive'] = dict(SuccessfulExit=False)
    else:
        words = [here / 'schedules.py', '--inbox', inbox.resolve(), 'run-due']
        # Unlike StartInterval, calendar times that passed during sleep make it run once when the computer wakes up.
        job['StartCalendarInterval'] = [dict(Minute=m) for m in range(0, 60, minutes)]
    return dict(job, ProgramArguments=[sys.executable, '-E', '-S', '-B', *map(str, words)])


def main():
    parser = argparse.ArgumentParser(description='Start the scheduled runs that are due, or see every schedule, without the browser.')
    parser.add_argument('--inbox', type=Path, required=True, help='The same configuration file the dashboard uses')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='Show when each schedule last ran and runs next')
    commands.add_parser('run-due', help='Start what is due now, once. The open app does this by itself')
    launchd = commands.add_parser('launchd', help='Print a launchd job for macOS')
    launchd.add_argument('--dashboard', type=int, metavar='PORT', help='Keep the dashboard open on this port, instead of only running what is due')
    args = parser.parse_args()
    from dashboard import build_app
    try:
        service = build_app(None, inbox_config=args.inbox).schedules
        if service is None:
            raise ValueError('The configuration names no workers, so nothing can be scheduled. See docs/RUNS.md.')
        if args.command == 'launchd':
            sys.stdout.write(plistlib.dumps(launch_agent(args.inbox, args.dashboard)).decode())
            return
        if args.command == 'run-due':
            if service.late():
                time.sleep(NETWORK_SECONDS)     # The computer may have just woken up, without a network yet.
            service.app.runs.refresh()
            service.app.runs.wait()
            service.tick()
            service.app.runs.wait()
        for s in service.view()['schedules']:
            last = s['last']
            print(s['project_title'] + ': ' + s['title'] + ' (' + s['times_text'] + '). Last: ' + (
                last['status'].replace('_', ' ') + ' ' + last['at'] if last else 'never') + '. Next: ' + (s['next'] or s['status']) + '.')
    except (ValueError, OSError, HttpError) as error:
        raise SystemExit('Cannot continue: ' + str(error)) from error


if __name__ == '__main__':
    main()
