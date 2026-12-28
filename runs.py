#!/usr/bin/env python3
"""Agent runs: start them, see what every machine is doing, and recover the ones that fail.

The store holds what was decided and what was proved. Workers hold their own
progress. Closing the app loses neither. See docs/RUNS.md.
"""
import needs_python  # noqa: F401  Must come first.
import argparse
import json
import re
import sys
import threading
import time
import traceback
from contextlib import contextmanager, suppress
from pathlib import Path
import contracts
import runs_state as state
from clock import format_time, parse_time
from inbox_rules import clip, relative
from runs_adapter import AgentWorker, CommandWorker, MailboxWorker, NotStarted, SessionWatcher, Worker, fake_command
from runs_known import Known
from runs_outside import Outside
from store import Conflict
from web import HttpError, json_response

ACTIONS = ('answer', 'stop', 'force_stop', 'resume', 'start_again', 'close')
LONGEST = 4000
SESSION_QUIET = state.seconds(900)  # One long command writes nothing for minutes, so silence means less here.
WATCH_SECONDS = 1
LOOKED_LATELY = 180  # Seconds after which sessions started elsewhere are listed less often, because nobody looks.
UNWATCHED_EVERY = 60  # Seconds between those lists. They go on, because a machine can die while nobody looks.
SAVE_EVERY = 10  # Seconds between writes of what was last known.
AGAIN = ('resume', 'start_again')
KILL_AFTER = 10  # Seconds that a worker gets to wrap up before the app offers to kill it.
CHECKS_AT_ONCE = 4  # Per worker. An ssh server refuses connections when too many arrive together.


class Runs:
    """Every rule about runs. Pages, the inbox, card actions and the command line all go through here."""
    def __init__(self, store, clock, workers, project_facts, actor='person', lost_after=60, start_within=180,
                 check_every=10, live=True, publish=None):
        self.store, self.clock, self.project_facts, self.actor = store, clock, project_facts, actor
        self.workers = {w.name: w for w in workers}
        self.lost_after, self.start_within = state.seconds(lost_after), state.seconds(start_within)
        self.kill_after = state.seconds(KILL_AFTER)
        self.check_every = check_every
        self.live = live  # False while real workers exist but the app replays another time.
        self._publish, self._published = publish, {}
        # Functions of other features. Each takes a run and returns why it must not be continued or started again, or None.
        # They are also asked before the first start from a card.
        self.refusals = []  # Functions of a run that give None, or why it must not start now and the ID of the run in the way, if any.
        # Each takes an ended run and returns why nobody needs to look at its result, naming where it can be seen, or None.
        self.settled = []
        # Functions of other features. Each returns the IDs of sessions that the app itself opened for something else than a run.
        self.not_outside = []
        # A function of the card actions: the questions of a project that wait for the person, as [{id, text}].
        self.open_decisions = lambda project: []
        # Functions of other features, called with view() after every round of checks.
        self.after_look = []
        self._watcher, self._closing, self._asked = None, threading.Event(), float('-inf')
        self._lock = threading.Lock()
        self._reporting = threading.Lock()  # An attempt's report, heartbeat and contact change together.
        self._events = []
        self._reports, self._contacts, self._problems = {}, {}, {}   # Last known, by attempt. Rebuilt after a restart.
        self._heartbeats = {}  # By attempt: the newest heartbeat as the worker wrote it, and when that was by our clock.
        self._sessions, self._listed, self._checked = {}, {}, {}
        self._failures = {}  # By worker: how many times in a row its sessions could not be listed.
        self._busy, self._launching = set(), set()
        self._checks = {name: threading.Semaphore(CHECKS_AT_ONCE) for name in self.workers}
        self._known, self._saved_at, self._saving = Known(store.path.with_name(store.path.stem + '.last-known.json')), 0, threading.Lock()
        self._remembered, self._unconfirmed = {}, set()  # From before a restart: reports by attempt, and workers not listed since.
        self.outside = Outside(self)  # What the person may do with sessions that they started by hand.
        if live:
            self._remember()

    def _remember(self):
        """Take up what was known before a restart. It describes silence, and is never taken for a new sign of life."""
        attempts, sessions = self._known.load(self.clock.now())
        for aid, a in attempts.items():
            self._remembered[aid] = a['report']
            if a['contact']:
                self._contacts[aid] = a['contact']
                if a['heartbeat']:
                    self._heartbeats[aid] = a['heartbeat']
        for name in sessions.keys() & {w.name for w in self.workers.values() if w.slow}:  # Others are never listed again.
            self._listed[name], self._sessions[name] = sessions[name]['listed'], sessions[name]['found']
            self._unconfirmed.add(name)

    def _save(self):
        with self._saving:
            self._saved_at = time.monotonic()
            over = {a['id'] for run in self._recorded().values() for a in run['attempts']
                    if a['ended'] and (run['closed'] or a is not run['attempts'][-1] or a['ended']['outcome'] == 'succeeded')}
            with self._reporting:
                reports = {**self._remembered, **self._reports}
                attempts = {aid: dict(report=r, contact=self._contacts.get(aid), heartbeat=self._heartbeats.get(aid))
                            for aid, r in reports.items() if aid not in over}
            with self._lock:
                sessions = {name: dict(listed=self._listed[name], found=found) for name, found in self._sessions.items()}
            self._known.save(attempts, sessions)

    def _last(self, aid):
        return self._reports.get(aid) or self._remembered.get(aid) or {}

    # Reading

    def view(self, watched=True):
        """Every run and outside session, as pages show them. watched=False if no person is looking."""
        if watched:
            self._asked = time.monotonic()
        return self._look()

    def _look(self):
        runs, now, facts = self.refresh(), self.clock.now(), {}
        return dict(
            now=format_time(now), live=self.live, lost_after_seconds=int(self.lost_after.total_seconds()),
            runs=[self._show(run, now, facts) for run in reversed(runs.values())],
            sessions=self.outside.add_to(self._outside(now, runs)),
            workers=[self._show_worker(w) for w in self.workers.values()])

    def _show_worker(self, w):
        problem, listed = self._problems.get(('list', w.name)), self._listed.get(w.name)
        return dict(name=w.name, where=w.where or w.name, starts=w.starts, can=sorted(w.can), problem=problem or w.problem,
                    last_listed=format_time(listed) if problem and listed else None)

    def _recorded(self):
        """Every run as recorded, reading only the events that are new since last time."""
        with self._lock:
            self._events += self.store.events(kind='run', after=self._events[-1]['seq'] if self._events else 0)
            return state.fold(self._events)

    def get(self, run_id):
        return self._show(self._need(self.refresh(), run_id), self.clock.now(), {})

    def document(self, run_id):
        """The longer text of a run that was started with wants_document and succeeded, or None. Other places only learn that there is one."""
        for e in reversed(self.store.events(stream=state.stream(run_id), kind='run.attempt_ended')):
            if e['payload'].get('document') and e['payload']['outcome'] == 'succeeded' and not e['payload']['ignored']:
                return e['payload']['document']
        return None

    def observations(self, now):
        """One observation per run, so a run never makes more than one card."""
        facts, result = {}, []
        for run in self.refresh().values():
            try:
                shown = self._show(run, now, facts)
            except Exception:  # One run's trouble must not hide the others.
                traceback.print_exc(file=sys.stderr)
                continue
            detail = shown['detail']
            if shown['moved_to'] and shown['status'] != 'stopped':
                detail = state.join(detail, 'It works from revision ' + run['subject']['revision']
                                    + '. The stack is now at ' + shown['moved_to'])
            question = shown['question']['text'] if shown['status'] == 'waiting_for_person' else None
            o = dict(source='runs', external_id=run['id'], version='unset', kind='run', subject=run['subject'],
                     observed_at=format_time(now), since=run['changed_at'],
                     link=dict(label='Agent run', id=run['id']),
                     facts=dict(goal=run['goal'], status=shown['status'], attempt=shown['attempts'][-1]['id'], detail=detail,
                                question=question, location=shown['where'], remote=shown['remote'], progress=shown['progress_text'],
                                last_heartbeat=shown['last_sign'], settled=self._settled(shown)))
            result.append(dict(o, version=contracts.content_version(o)))
        return result

    def _settled(self, shown):
        if shown['status'] not in ('succeeded', 'failed'):
            return None
        return next(filter(None, (settles(shown) for settles in self.settled)), None)

    def silent_machines(self):
        """Warnings for the inbox: machines that stopped answering while sessions were open there.

        Runs of this app have cards of their own. A session started elsewhere has none, because most have no project.
        """
        if not self.live:
            return []
        now, result = self.clock.now(), []
        rows = self._outside(now, self.refresh())
        for name, worker in self.workers.items():
            problem, listed = self._problems.get(('list', name)), self._listed.get(name)
            # One failure can be a hiccup, or a laptop that has just woken up.
            if not problem or self._failures.get(name, 0) < 2 or listed and now - listed <= self.lost_after:
                continue
            left = [s for s in rows if s['worker'] == name and s['state'] != 'ended']
            if listed and not left:
                continue
            working = sum(not s['idle'] for s in left)
            counts = [str(n) + ' ' + what for n, what in ((working, 'working'), (len(left) - working, 'open but not working')) if n]
            detail = 'The sessions on ' + (worker.where or name) + ' cannot be read. ' + (
                'They were last seen ' + relative(now, listed) + ': ' + ', '.join(counts) + '. Nothing shows whether they still run.'
                if listed else 'They have never been seen.')
            result.append(dict(code='MACHINE_SILENT', project_id=None, detail=detail + ' The last try said: ' + clip(problem)))
        return result

    def _show(self, run, now, facts):
        attempt = run['attempts'][-1]
        worker, found = self.workers.get(attempt['worker']), self._assess(run, now)
        closed = run['closed']
        ended, report = attempt['ended'], self._last(attempt['id'])
        actions, blocked = self._allowed(run, found['status'], now) if self.live else ({}, None)
        return dict(
            {k: run[k] for k in ('id', 'subject', 'goal', 'repeatable', 'origin', 'card_id', 'created_at', 'created_by',
                                 'changed_at', 'closed')},
            **found, ended_at=closed['at'] if closed else ended and ended['at'],
            result=dict(summary=ended['summary'], revision=ended['revision']) if ended and not ended['ignored'] else None,
            needs_person=found['status'] in state.NEEDS_PERSON,
            worker=attempt['worker'], where=attempt['where'], remote=attempt['remote'],
            question=state.show_question(run, attempt, report), answers=state.answers(run), moved_to=self._moved_to(run['subject'], facts),
            last_sign=report.get('heartbeat'),
            progress_text=None if ended else report.get('detail'), progress=None if ended else report.get('progress'),
            recent=report.get('recent', []), problem=None if ended else self._problems.get(attempt['id']),
            attempts=[{k: a[k] for k in ('id', 'number', 'worker', 'where', 'started_at', 'stop_requested_at', 'set_aside_at',
                                         'ended', 'late', 'note')} for a in run['attempts']],
            actions=actions, blocked=blocked and dict(why=blocked[0], run=blocked[1]))

    def _allowed(self, run, status, now):
        """The actions that are possible now, and what keeps the run from going on although it could, or None."""
        worker = self.workers.get(run['attempts'][-1]['worker'])
        actions = state.allowed(run, status, worker.can if worker else None, now, self.kill_after, self._elsewhere(run))
        blocked = None if actions.keys().isdisjoint(AGAIN) else self._refusal(run)
        if blocked:
            actions = {name: rule for name, rule in actions.items() if name not in AGAIN}
        return actions, blocked

    def _refusal(self, run):
        return next(filter(None, (refuse(run) for refuse in self.refusals)), None)

    def _elsewhere(self, run):
        """The machine where the session that this run would resume is open, for example because a person continued it by hand."""
        source = state.resumable(run)
        for name, found in list(self._sessions.items()) if source else ():
            if self._listed[name] > parse_time(source['ended']['at']):  # An older list may still show the attempt itself.
                if any(s['attempt'] == source['ended']['session'] and s['state'] != 'ended' for s in found):
                    return self.workers[name].where or name
        return None

    def _assess(self, run, now):
        attempt = run['attempts'][-1]
        report, contact = self._reports.get(attempt['id']), self._contacts.get(attempt['id'])
        if self.live and attempt['worker'] not in self.workers:
            report, contact = self._silence(attempt['id']), None
        return state.assess(run, report, now, self.lost_after, self.start_within, contact)

    def _silence(self, aid):
        """The report to use when a worker could not be asked: what it last said, now out of reach."""
        earlier = self._last(aid)
        return dict(attempt=aid, state='unreachable', started=True, question=None, detail=earlier.get('detail'), result=None,
                    recent=earlier.get('recent', []), **{k: earlier.get(k) for k in ('session', 'heartbeat', 'progress')})

    def _moved_to(self, subject, cache):
        """The stack's current revision if it is no longer the one this run started from."""
        if subject['revision'] is None:
            return None
        project = subject['project']
        if project not in cache:
            cache[project] = self._facts(project)
        stack = next((s for s in cache[project]['stacks'] if s['id'] == subject['stack']), None) if cache[project] else None
        return stack['revision'] if stack and stack['revision'] != subject['revision'] else None

    def _facts(self, project):
        try:
            facts = self.project_facts(project)
        except HttpError:
            return None  # The project was removed from the configuration. Its runs stay visible.
        return facts if facts['status'] == 'available' else None

    def _outside(self, now, runs):
        """Sessions that no run here is working in, once each even if two workers see the same machine."""
        attempts = [a for run in runs.values() for a in run['attempts']]
        shown = {s for a in attempts if not a['ended']
                 for s in (self._last(a['id']).get('session'), a['resume_session'])}
        shown.update(*(own() for own in self.not_outside))
        over = {}
        for a in attempts:
            if a['ended'] and a['ended']['session']:
                over[a['ended']['session']] = max(over.get(a['ended']['session'], ''), a['ended']['at'])
        rows = []
        # A worker that answers knows better than one that does not, and one that can open a session is of more use.
        for name, found in sorted(list(self._sessions.items()), key=lambda i: (self._is_silent(i[0]), not self.workers[i[0]].opens)):
            for s in found:
                ended_at = over.get(s['attempt'])  # Open again after its run ended: a person went on with it by hand.
                if s['attempt'] in shown or ended_at and (s['state'] == 'ended' or self._listed[name] <= parse_time(ended_at)):
                    continue
                shown.add(s['attempt'])
                silent = s['heartbeat'] is not None and not s['idle'] and now - parse_time(s['heartbeat']) > SESSION_QUIET
                unreachable = s['state'] == 'unreachable' or self._is_silent(name)
                rows.append(dict(
                    {k: s[k] for k in ('title', 'project', 'progress', 'recent', 'detail', 'tool', 'directory', 'idle', 'cut_off', 'takes',
                                       'takes_note')},
                    id=name + ':' + s['attempt'],
                    last_sign=s['heartbeat'], worker=name, where=self.workers[name].where or name, state=s['state'],
                    quiet=s['state'] != 'ended' and (silent or unreachable),
                    needs_person=s['waits'] and s['state'] != 'ended' and not unreachable))
        return rows

    def _is_silent(self, name):
        return ('list', name) in self._problems or name in self._unconfirmed

    def _need(self, runs, run_id):
        if run_id not in runs:
            raise HttpError(404, 'Unknown run')
        return runs[run_id]

    # Checking on workers

    def refresh(self):
        """Ask about every attempt that has not ended, record what is new, and return all runs."""
        runs = self._recorded()
        if not self.live:
            return runs
        changed = False
        for run in runs.values():
            for attempt in run['attempts']:
                worker = self.workers.get(attempt['worker'])
                if attempt['ended'] or worker is None or self._is_launching(attempt):
                    continue
                if worker.slow:
                    self._in_background(attempt['id'], lambda w=worker, a=attempt['id']: self._check_slowly(w, a), self.check_every)
                else:
                    changed |= self._check(worker, run, attempt)
        looking = time.monotonic() - self._asked < LOOKED_LATELY
        for worker in self.workers.values():
            if worker.slow and (looking or self._watcher is not None):  # A command that starts one run must not wait for other machines.
                often = looking or self._failures.get(worker.name)  # Find out soon whether a failure lasts.
                self._in_background(('list', worker.name), lambda w=worker: self._list(w),
                                    self.check_every if often else max(self.check_every, UNWATCHED_EVERY))
        return self._recorded() if changed else runs

    def watch(self):
        """Keep checking and publish what changes until close(). The app starts this when it begins to serve.

        This machine notices silence by itself. Nothing waits for another machine to report.
        """
        if self.live and self._watcher is None:
            self._watcher = threading.Thread(target=self._watch, daemon=True, name='runs-watch')
            self._watcher.start()

    def _watch(self):
        while not self._closing.wait(WATCH_SECONDS):
            try:
                view = self._look()
                self._announce(view)
                for follow in self.after_look:
                    follow(view)
                if time.monotonic() - self._saved_at >= SAVE_EVERY:
                    self._save()
            except Exception:  # Such as a busy store. The next round tries again.
                traceback.print_exc(file=sys.stderr)

    def _announce(self, view):
        """Publish each run, and the list of outside sessions, whenever it looks different from last time."""
        items = {run['id']: dict(run=run) for run in view['runs']}
        items['sessions'] = dict(sessions=view['sessions'], workers=view['workers'])
        for key, item in items.items():
            text = json.dumps(item, sort_keys=True)
            if self._published.get(key) != text:
                self._published[key] = text
                self._publish(dict(item, now=view['now']))

    def close(self):
        """Stop checking. Workers are left alone: they are meant to outlive the app."""
        self._closing.set()
        if self._watcher is not None:
            self._save()

    def _in_background(self, key, job, every=0):
        """Run job on its own thread unless the same one is running or ran less than `every` seconds ago."""
        with self._lock:
            if key in self._busy or (every and time.monotonic() - self._checked.get(key, float('-inf')) < every):
                return
            self._busy.add(key)

        def work():
            try:
                job()
            except Exception as error:
                self._problems[key] = str(error) or type(error).__name__
            finally:
                with self._lock:
                    self._checked[key] = time.monotonic()
                    self._busy.discard(key)
        threading.Thread(target=work, daemon=True).start()

    def wait(self, seconds=60):
        """Wait for background checks and launches, so that a short-lived command does not leave one half done."""
        until = time.monotonic() + seconds
        while self._busy and time.monotonic() < until:
            time.sleep(0.02)

    def _is_launching(self, attempt):
        """Until its own launch returns, a worker may truthfully say that it does not know the attempt."""
        return (attempt['id'] in self._launching
                and self.clock.now() - parse_time(attempt['started_at']) <= self.start_within)

    def _list(self, worker):
        asked = self.clock.now()
        with self._checks[worker.name]:
            try:
                found = worker.sessions()
            except Exception:
                self._failures[worker.name] = self._failures.get(worker.name, 0) + 1
                raise
        with self._lock:
            self._listed[worker.name] = asked
            self._sessions[worker.name] = found
        self._failures.pop(worker.name, None)
        self._unconfirmed.discard(worker.name)
        self._problems.pop(('list', worker.name), None)

    def _check_slowly(self, worker, aid):
        with self._checks[worker.name]:
            run = self._recorded()[aid.rsplit('.', 1)[0]]  # The record may have grown while this waited.
            self._check(worker, run, state.find_attempt(run, aid))

    def _check(self, worker, run, attempt):
        """Poll one attempt. Returns whether something new was recorded. Never raises, so one worker's trouble does not hide the others."""
        aid, now = attempt['id'], self.clock.now()
        try:
            report = worker.poll(aid)
            if (report['state'] == 'starting' and not attempt['began_at']
                    and now - parse_time(attempt['started_at']) > self.start_within and worker.cancel_start(aid)):
                report = dict(worker.poll(aid), detail='It did not start in time.')
            self._problems.pop(aid, None)
            recorded = self.deliver(report, newest=True)
        except Exception as error:
            self._problems[aid] = str(error) or type(error).__name__
            try:
                return self.deliver(self._silence(aid), newest=True)
            except Exception:  # The store refused it too. The problem above is shown with the run.
                return False
        self._repeat_requests(worker, run, attempt, report)
        return recorded

    def deliver(self, report, newest=False):
        """Take one report about an attempt, in any order and any number of times. Returns whether it recorded something.

        This is the only way a result enters the record, so a late, repeated or
        mistaken one is judged here and nowhere else. newest means that it
        certainly is newer than every report before it.
        """
        aid = report['attempt']
        run_id = aid.rsplit('.', 1)[0]
        events = self.store.events(stream=state.stream(run_id))
        run = state.fold(events).get(run_id)
        attempt = state.find_attempt(run, aid) if run else None
        if attempt is None:
            raise HttpError(404, 'Unknown attempt')
        if not attempt['ended']:
            if attempt['began_at'] and (report['state'] == 'starting' or not report['started']):
                if not newest:
                    return False
                # It lost its files, or was asked in the wrong place. Neither shows that the agent ended.
                self._problems[aid] = 'The worker does not know this attempt any more, but the agent was seen working.'
                report = self._silence(aid)
            with self._reporting:
                known = self._heartbeats.get(aid)
                if known and not newest and report['state'] == 'alive' and (report['heartbeat'] or '') < known[0]:
                    return False
                report = self._by_our_clock(attempt, report)
                self._reports[aid] = report
                if report['state'] != 'unreachable':
                    self._contacts[aid] = self.clock.now()
        if not self._news(run, attempt, report):
            return False
        with self.store.transaction() as tx:
            run = state.fold(tx.events(stream=state.stream(run_id)))[run_id]
            news = self._news(run, state.find_attempt(run, aid), report)
            for kind, key, payload in news:
                self._append(tx, run, kind, key, payload, actor='worker')
        return bool(news)

    def _by_our_clock(self, attempt, report):
        """The report with its heartbeat in this machine's time, because the other machine's clock may be wrong.

        A heartbeat that changed since the last contact was given between then and now, whatever it says.
        """
        aid, now, written = attempt['id'], self.clock.now(), report['heartbeat']
        if report['state'] == 'unreachable':
            return dict(report, heartbeat=self._last(aid).get('heartbeat'))
        if written is None:
            return report
        known = self._heartbeats.get(aid)
        if known and known[0] == written:
            at = known[1]
        elif not known and attempt['quiet'] and attempt['quiet_heartbeat'] == written:  # The same silence as before the app closed.
            at = min(parse_time(written), parse_time(attempt['quiet_at']) - self.lost_after - state.seconds(1))
        else:
            earliest = self._contacts[aid] if known else parse_time(attempt['started_at'])
            at = min(max(parse_time(written), earliest), now)
        self._heartbeats[aid] = written, at
        return dict(report, heartbeat=format_time(at))

    def _news(self, run, attempt, report):
        """What this report adds to the record, as (kind, key, payload)."""
        aid = attempt['id']
        if attempt['ended']:
            result, end = report['result'], attempt['ended']
            if report['state'] != 'ended' or result is None:
                return []
            told = ('outcome', 'summary', 'revision')
            same = all(end[k] == result[k] for k in told)
            payload = dict(attempt=aid, reason='This attempt had already ended.', **{k: result[k] for k in told})
            known = any(all(late[k] == result[k] for k in told) for late in attempt['late'])
            return [] if same or known else [('result_ignored', aid + ':late:' + contracts.digest({k: result[k] for k in told})[:20], payload)]
        news = [('question_taken', aid + ':taken:' + contracts.digest(question)[:20], dict(attempt=aid, question=question))
                for question in state.taken(attempt, report)]
        if report['state'] == 'ended':
            return [*news, ('attempt_ended', aid + ':ended', state.ending(run, attempt, report))]
        question = report['question']
        if report['state'] == 'alive' and not attempt['began_at']:  # From now on nothing can show that it never started.
            news.append(('attempt_began', aid + ':began', dict(attempt=aid)))
        if question and state.question_id(attempt, question) not in attempt['questions']:
            key = state.question_id(attempt, question)
            news.append(('question_asked', aid + ':question:' + contracts.digest(key)[:20],
                         dict(attempt=aid, question=key, worker_id=question['id'], text=question['text'],
                              waits_for=question.get('waits_for'))))
        # Recording when silence began and ended lets the inbox tell a second silence from the first.
        if attempt is run['attempts'][-1] and not run['closed']:
            lost, period = self._assess(run, self.clock.now())['status'] == 'lost', attempt['quiet_periods']
            if lost and not attempt['quiet']:
                written = self._heartbeats.get(aid, (None,))[0]
                news.append(('went_quiet', aid + ':quiet:' + str(period + 1), dict(attempt=aid, heartbeat=written)))
            elif attempt['quiet'] and not lost and report['state'] == 'alive':
                news.append(('heard_again', aid + ':heard:' + str(period), dict(attempt=aid)))
        return news

    def _repeat_requests(self, worker, run, attempt, report):
        """Send a recorded stop or answer again if the worker has not acted on it. The app may have closed in between."""
        if report['state'] in ('ended', 'unreachable'):
            return
        aid = attempt['id']
        try:
            if attempt['force_requested_at'] and 'force_stop' in worker.can:
                worker.force_stop(aid)
            elif 'stop' in worker.can and (attempt['stop_requested_at'] or attempt['set_aside_at']):
                worker.stop(aid)
            question = report['question'] and state.asked_now(attempt, report)
            if question and question['answer'] is not None and 'answer' in worker.can:
                worker.answer(aid, question['worker_id'], question['answer'])
        except Exception as error:
            self._problems[aid] = str(error) or type(error).__name__

    # Acting. Each action is recorded first and carried out second, so a crash in between is noticed and never repeated blindly.

    def start(self, request, actor=None):
        """Start a run. Repeating a request with the same request_id returns the first run."""
        allowed = {'request_id', 'project', 'workstream', 'stack', 'revision', 'goal', 'context', 'repeatable', 'worker', 'card_id',
                   'origin', 'wants_document'}
        unknown = sorted(set(request) - allowed)
        if unknown:
            raise HttpError(400, 'Unknown fields: ' + ', '.join(unknown))
        self._need_live()
        request_id, goal = self._text(request, 'request_id', 200), self._text(request, 'goal')
        context = self._text(request, 'context', 16000, required=False)
        repeatable, origin = request.get('repeatable', False), request.get('origin', 'person')
        if type(repeatable) is not bool:
            raise HttpError(400, 'repeatable: true or false required')
        if type(request.get('wants_document', False)) is not bool:
            raise HttpError(400, 'wants_document: true or false required')
        choices = [w.name for w in self.workers.values() if w.starts]
        name = request.get('worker') or next(iter(choices), None)
        if name not in choices:
            raise HttpError(400, 'Choose one of these workers: ' + ', '.join(choices) if choices else
                            'No worker that can start agents is configured. See docs/RUNS.md.')
        worker = self.workers[name]
        run_id = state.id_for(request_id)
        aid = run_id + '.1'
        with self._refusals():
            contracts.identifier(origin, 'origin')
            if request.get('card_id') is not None:
                contracts.identifier(request['card_id'], 'card_id')
            subject = contracts.subject({k: request[k] for k in contracts.SUBJECT_FIELDS if request.get(k) is not None})
            earlier = state.fold(self.store.events(stream=state.stream(run_id))).get(run_id)
            subject = self._place(subject, earlier)
            created = dict(goal=goal, context=context, repeatable=repeatable, card_id=request.get('card_id'), origin=origin)
            decisions = earlier['decisions'] if earlier else self._open_decisions(subject['project'])
            if decisions:
                created['decisions'] = decisions
            if request.get('wants_document'):
                created['wants_document'] = True
            with self.store.transaction() as tx:
                run = dict(id=run_id, subject=subject)
                # In here, so that whoever else starts an agent at this moment has recorded it, or sees this one.
                refusal = self._refusal(dict(created, **run)) if created['card_id'] and not earlier else None
                if refusal:
                    raise HttpError(409, refusal[0])
                _, new = self._append(tx, run, 'created', 'created', created, actor)
                if new:
                    self._attempt(tx, run, 1, worker, actor=actor)
        if new:
            self._launch(worker, run, created, aid)
        return self.get(run_id)

    def _open_decisions(self, project):
        try:
            return self.open_decisions(project)
        except Exception:  # The run can do without them: it then asks for itself.
            traceback.print_exc(file=sys.stderr)
            return []

    def _place(self, subject, earlier):
        """Check that the subject exists, and pin a stack to its current revision."""
        if earlier:
            asked, was = subject['revision'], earlier['subject']
            return dict(subject, revision=was['revision'] if asked is None else asked)
        facts = self.project_facts(subject['project'])
        if facts['status'] != 'available':
            if subject['workstream'] or subject['stack']:
                raise HttpError(409, 'The project cannot be read, so its workstreams and stacks are unknown: '
                                + facts['problem']['message'])
            return subject
        if subject['workstream'] and subject['workstream'] not in {w['id'] for w in facts['workstreams']}:
            raise HttpError(400, 'Unknown workstream: ' + subject['workstream'])
        if subject['stack'] is None:
            return subject
        stack = next((s for s in facts['stacks'] if s['id'] == subject['stack']), None)
        if stack is None:
            raise HttpError(400, 'Unknown stack: ' + subject['stack'])
        if subject['revision'] not in (None, stack['revision']):
            raise HttpError(409, 'The stack moved from ' + subject['revision'] + ' to ' + stack['revision']
                            + '. Check the goal, then start from the new revision.')
        return dict(subject, revision=stack['revision'])

    def act(self, run_id, action, body, actor=None):
        """Carry out one of ACTIONS. body names the attempt the person was looking at."""
        self._need_live()
        if action not in ACTIONS:
            raise HttpError(404, 'Unknown action')
        note = self._text(body, 'note', required=False)
        self._need(self.refresh(), run_id)
        with self._refusals(), self.store.transaction() as tx:
            events = tx.events(stream=state.stream(run_id))
            run = state.fold(events)[run_id]
            attempt = run['attempts'][-1]
            aid = attempt['id']
            worker = self.workers.get(attempt['worker'])  # None if it left the configuration; then only close is allowed.
            now = self.clock.now()
            if body.get('attempt') != aid:
                raise HttpError(409, 'This run changed while you were looking at it. Nothing was done.')
            status = self._assess(run, now)['status']
            actions, blocked = self._allowed(run, status, now)
            rule = actions.get(action)
            if rule is None:
                raise HttpError(409, blocked[0] if blocked and action in AGAIN else state.why_not(run, action, status, worker.can if worker else None))
            if rule.get('needs_check') and not note:
                raise HttpError(409, rule.get('why') or 'This work is not safe to repeat. Check what the last attempt finished, '
                                     'and say what you found.')
            follow_up = getattr(self, '_' + action)(tx, run, attempt, worker, body, note, actor)
        for job in follow_up:
            job()
        return self.get(run_id)

    def _answer(self, tx, run, attempt, worker, body, note, actor):
        aid, answer = attempt['id'], self._text(body, 'answer')
        question = body.get('question')
        current = state.asked_now(attempt, self._reports.get(aid))
        if (not isinstance(question, str) or not current or current['id'] != question
                or attempt['questions'].get(question, {}).get('answer', '') is not None):
            raise HttpError(409, 'That question is no longer open. Nothing was sent.')
        self._append(tx, run, 'question_answered', aid + ':answer:' + question,
                     dict(attempt=aid, question=question, answer=answer), actor)
        return [self._send(worker, aid, 'answer', lambda: worker.answer(aid, current['worker_id'], answer))]

    def _stop(self, tx, run, attempt, worker, body, note, actor):
        aid = attempt['id']
        self._append(tx, run, 'stop_requested', aid + ':stop', dict(attempt=aid, force=False), actor)
        return [self._send(worker, aid, 'stop', lambda: worker.stop(aid))]

    def _force_stop(self, tx, run, attempt, worker, body, note, actor):
        aid = attempt['id']
        self._append(tx, run, 'stop_requested', aid + ':force', dict(attempt=aid, force=True), actor)
        return [self._send(worker, aid, 'force_stop', lambda: worker.force_stop(aid))]

    def _resume(self, tx, run, attempt, worker, body, note, actor):
        return self._next(tx, run, attempt, worker, note, actor, state.resumable(run)['ended']['session'])

    def _start_again(self, tx, run, attempt, worker, body, note, actor):
        return self._next(tx, run, attempt, worker, note, actor, None)

    def _next(self, tx, run, attempt, worker, note, actor, session):
        jobs = self._set_aside(tx, run, attempt, worker, actor)
        number, carried = attempt['number'] + 1, state.carried_note(run)
        note = '\n'.join(dict.fromkeys(n for n in (carried, note) if n)) or None
        self._attempt(tx, run, number, worker, note, session, actor)
        created = tx.events(stream=state.stream(run['id']), kind='run.created')[0]['payload']
        aid = run['id'] + '.' + str(number)
        return jobs + [lambda: self._launch(worker, run, created, aid, note, session)]

    def _close(self, tx, run, attempt, worker, body, note, actor):
        outcome = body.get('outcome')
        if outcome not in ('done', 'abandoned'):
            raise HttpError(400, 'outcome: done or abandoned required')
        if outcome == 'done' and not note:
            raise HttpError(400, 'Say how you know the work is done.')
        jobs = self._set_aside(tx, run, attempt, worker, actor)
        self._append(tx, run, 'closed', 'closed', dict(outcome=outcome, note=note), actor)
        return jobs

    def give_up(self, run_id, attempt_id, note, actor):
        """Close a run that changes nothing, because a newer one is due. Returns whether it is closed.

        Only one that is lost, waits for an answer or was asked to stop and did not. An answer that arrived first
        makes it a working run again, so that is decided in the same transaction. The agent is asked to stop.
        """
        self._need_live()
        self._need(self.refresh(), run_id)
        with self._refusals(), self.store.transaction() as tx:
            run = state.fold(tx.events(stream=state.stream(run_id)))[run_id]
            attempt, now = run['attempts'][-1], self.clock.now()
            if run['closed'] or attempt['id'] != attempt_id:
                return bool(run['closed'])
            asked_to_stop = attempt['stop_requested_at']
            if self._assess(run, now)['status'] not in ('lost', 'waiting_for_person') and not (
                    asked_to_stop and not attempt['ended'] and now - parse_time(asked_to_stop) >= self.kill_after):
                return False
            jobs = self._close(tx, run, attempt, self.workers.get(attempt['worker']), dict(outcome='abandoned'), note, actor)
        for job in jobs:
            job()
        return True

    def _set_aside(self, tx, run, attempt, worker, actor):
        """From here on nothing this attempt reports can finish the run. If it still runs, ask it to stop."""
        if attempt['ended']:
            return []
        aid = attempt['id']
        self._append(tx, run, 'attempt_set_aside', aid + ':aside', dict(attempt=aid), actor)
        return [self._send(worker, aid, 'stop', lambda: worker.stop(aid))] if worker and 'stop' in worker.can else []

    def _attempt(self, tx, run, number, worker, note=None, session=None, actor=None):
        aid = run['id'] + '.' + str(number)
        self._launching.add(aid)  # Before anyone can see the attempt. _launch() removes it.
        with suppress(OSError):  # If this fails, so does the launch, and that tells the person.
            worker.prepare(aid)
        self._append(tx, run, 'attempt_started', aid + ':started',
                     dict(attempt=aid, number=number, worker=worker.name, where=worker.where or worker.name, remote=worker.remote,
                          resume_session=session, note=note), actor)

    def _append(self, tx, run, kind, key, payload, actor=None):
        return tx.append(dict(key='run:' + run['id'] + ':' + key, kind='run.' + kind, stream=state.stream(run['id']),
                              subject=run['subject'], at=format_time(tx.now), actor=actor or self.actor, payload=payload))

    def _launch(self, worker, run, created, aid, note=None, session=None):
        request = dict(attempt=aid, run=run['id'], goal=created['goal'], context=created['context'], subject=run['subject'],
                       note=note, resume_session=session, decisions=created.get('decisions', []),
                       **(dict(wants_document=True) if created.get('wants_document') else {}))

        def job():
            try:
                worker.launch(request)
            except NotStarted as error:
                self.deliver(dict(attempt=aid, state='ended', started=False, session=None, question=None, heartbeat=None,
                                  progress=None, recent=[], detail=str(error), result=None))
            except Exception as error:  # Whether it started is unknown. Checking on it will tell, or it becomes lost.
                self._problems[aid] = str(error) or type(error).__name__
            finally:
                self._launching.discard(aid)
        if worker.slow:
            self._in_background(('launch', aid), job)
        else:
            job()

    def _send(self, worker, aid, kind, job):
        """A request that refresh() repeats until it is acted on, so a failure here only delays it."""
        def attempt():
            try:
                job()
            except Exception as error:
                self._problems[aid] = str(error) or type(error).__name__
        return (lambda: self._in_background((kind, aid), attempt)) if worker.slow else attempt

    def _need_live(self):
        if not self.live:
            raise HttpError(409, 'The app is replaying a fixed time, so it does not contact workers.')

    @contextmanager
    def _refusals(self):
        """Turn a shape or duplicate problem into an answer the person can act on."""
        try:
            yield
        except contracts.ContractError as error:
            raise HttpError(400, str(error)) from error
        except Conflict as error:
            raise HttpError(409, 'This request was already used for something different. Nothing was done.') from error

    def _text(self, body, field, longest=LONGEST, required=True):
        value = body.get(field)
        if value is None and not required:
            return None
        if not isinstance(value, str) or len(value) > longest or (required and not value.strip()):
            raise HttpError(400, field + ': text of up to ' + str(longest) + ' characters required')
        return value.strip() or None


# Configuration

def make_workers(settings, base):
    """The workers in the configuration's "runs" section. base is the directory that relative paths start from."""
    def need(condition, message):
        if not condition:
            raise ValueError('runs: ' + message)

    unknown = set(settings) - {'workers', 'directory', 'heartbeat_seconds', 'lost_after_seconds', 'start_within_seconds',
                               'check_every_seconds'}
    need(not unknown, 'unknown ' + ', '.join(sorted(unknown)))
    for key in ('heartbeat_seconds', 'lost_after_seconds', 'start_within_seconds', 'check_every_seconds'):
        value = settings.get(key, 1)
        need(type(value) in (int, float) and 0 < value <= 86400, key + ' must be a positive number of seconds')
    heartbeat, lost_after = settings.get('heartbeat_seconds', 5), settings.get('lost_after_seconds', 60)
    need(lost_after >= 2 * heartbeat, 'lost_after_seconds must be at least twice heartbeat_seconds')
    need(lost_after >= 2 * settings.get('check_every_seconds', 10), 'lost_after_seconds must be at least twice check_every_seconds')
    directory = settings.get('directory', 'agent-runs')
    need(isinstance(directory, str) and directory.strip(), 'directory must be a local path')
    entries = settings.get('workers', [])
    need(isinstance(entries, list) and (entries or 'workers' not in settings), 'workers must be a list with at least one entry')
    workers = []
    for entry in entries:
        need(isinstance(entry, dict), 'each worker must be an object')
        name, where = entry.get('name'), entry.get('where', entry.get('name'))
        need(isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', name), 'each worker needs a name')
        need(name not in {w.name for w in workers}, 'two workers are called ' + name)
        need(isinstance(where, str) and where.strip(), name + ': where must name a machine')
        kind = [k for k in ('agent', 'fake', 'command', 'commands', 'sessions') if k in entry]
        need(len(kind) == 1, name + ': give one of agent, fake, command, commands or sessions')
        allowed = {'name', 'where', *kind} | ({'resumes', 'timeout_seconds', 'remote'} if kind == ['commands'] else set())
        need(set(entry) <= allowed, name + ': unknown ' + ', '.join(sorted(set(entry) - allowed)) + '. Next to ' + kind[0] + ' it may have '
             + ', '.join(sorted(allowed - set(kind))))
        if kind == ['agent']:
            try:
                workers.append(AgentWorker(base / directory, name, where, entry['agent'], heartbeat))
            except ValueError as error:
                raise ValueError('runs: ' + name + ': agent: ' + str(error)) from None
        elif kind == ['sessions']:
            need(entry['sessions'] == 'local' or _is_command(entry['sessions']),
                 name + ': sessions must be "local", or the words of a command that reaches the machine')
            workers.append(SessionWatcher(name, where, None if entry['sessions'] == 'local' else entry['sessions']))
        elif kind == ['commands']:
            commands = entry['commands']
            need(isinstance(commands, dict) and {'start', 'check'} <= set(commands)
                 <= {'start', 'check', 'stop', 'force_stop', 'answer', 'list'} and all(map(_is_command, commands.values())),
                 name + ': commands needs start and check, and may have stop, force_stop, answer and list')
            timeout = entry.get('timeout_seconds', 20)
            need(all(type(entry.get(k, False)) is bool for k in ('resumes', 'remote')),
                 name + ': resumes and remote must be true or false')
            need(type(timeout) in (int, float) and 0 < timeout <= 600, name + ': timeout_seconds must be from 0 to 600')
            workers.append(CommandWorker(name, where, commands, entry.get('resumes', False), timeout,
                                         entry.get('remote', True)))
        else:
            need(entry['fake'] is True if kind == ['fake'] else _is_command(entry['command']),
                 name + ': fake must be true, and command must be a list of words')
            workers.append(MailboxWorker(base / directory, name, where, entry.get('command') or fake_command(), heartbeat))
    return workers


def _is_command(value):
    return isinstance(value, list) and bool(value) and all(isinstance(part, str) and part for part in value)


def build(app):
    """The run service for this app, or None if its configuration names no workers."""
    settings = app.settings('runs')
    adapters = app.adapters('run')
    if 'workers' not in settings and not adapters:
        return None
    options = {k: settings[k + '_seconds'] for k in ('lost_after', 'start_within', 'check_every') if k + '_seconds' in settings}
    workers = make_workers(settings, app.store.path.parent)
    for name, adapter in adapters.items():
        if name in {w.name for w in workers}:
            raise ValueError('runs: two workers are called ' + name)
        if not isinstance(adapter, Worker):
            raise ValueError('runs: the adapter ' + name + ' must extend runs_adapter.Worker')
        adapter.name = name
        workers.append(adapter)
    return Runs(app.store, app.clock, workers, app.project_facts, app.config.actor if app.config else 'person',
                live=app.clock.mode == 'real', publish=lambda data: app.live.publish('runs', data), **options)


def register(app, service=None):
    """Card actions use app.runs, which is None while no workers are configured."""
    app.runs = service or build(app)
    if app.runs is None:
        return

    def projects():
        rows = []
        for project in app.projects:
            facts = app.project_facts(project)
            rows.append(dict(id=project, title=facts['title'], problem=facts['problem'],
                             workstreams=[dict(id=w['id'], title=w['title']) for w in facts['workstreams']],
                             stacks=[dict(id=s['id'], title=s['title'], revision=s['revision']) for s in facts['stacks']]))
        return rows

    def act(request):
        return json_response(app.runs.act(request.params['run'], request.params['action'], request.json()))

    def session(action):
        """A route about a session that was started elsewhere."""
        return lambda request: json_response(action(request.params['session'], request))

    app.on_start.append(app.runs.watch)
    app.on_close.append(app.runs.close)
    app.page('/runs', 'runs.html', title='Agents')
    app.router.get('/api/runs', lambda request: json_response(app.runs.view()))
    app.router.get('/api/runs/projects', lambda request: json_response(projects()))
    app.router.get('/api/runs/{run}', lambda request: json_response(app.runs.get(request.params['run'])))
    app.router.post('/api/runs', lambda request: json_response(app.runs.start(request.json())))
    app.router.post('/api/runs/{run}/{action}', act)
    app.router.get('/api/sessions/{session}', session(lambda sid, _: app.runs.outside.read(sid)))
    app.router.post('/api/sessions/{session}/project', session(lambda sid, r: app.runs.outside.place(sid, r.json().get('project'))))
    app.router.post('/api/sessions/{session}/message', session(lambda sid, r: app.runs.outside.send(sid, r.json())))
    app.add_observation_provider('runs', app.runs.observations)


# Command line, for scheduled jobs and a quick look without the browser.

def main():
    parser = argparse.ArgumentParser(description='Start agent runs or see what is running, without the browser.')
    parser.add_argument('--inbox', type=Path, required=True, help='The same configuration file the dashboard uses')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='Show everything that is running or needs you')
    start = commands.add_parser('start', help='Start one run, for example from a scheduled job')
    start.add_argument('--request-id', required=True,
                       help='The same ID never starts a second run, so include the date in a daily job')
    start.add_argument('--project', required=True)
    start.add_argument('--goal', required=True)
    for name in ('workstream', 'stack', 'worker', 'context'):
        start.add_argument('--' + name)
    start.add_argument('--repeatable', action='store_true', help='Running the work twice, even at the same time, does no harm')
    args = parser.parse_args()
    from dashboard import build_app
    try:
        service = build_app(None, inbox_config=args.inbox).runs
        if service is None:
            raise ValueError('The configuration names no workers. See docs/RUNS.md.')
        if args.command == 'list':
            print_list(service)
        else:
            fields = ('request_id', 'project', 'goal', 'workstream', 'stack', 'worker', 'context', 'repeatable')
            request = {k: getattr(args, k) for k in fields if getattr(args, k) is not None}
            run = service.start(dict(request, origin='schedule'), actor='schedule')
            service.wait()
            run = service.get(run['id'])
            print(run['id'] + ': ' + run['status'].replace('_', ' '))
    except (ValueError, OSError, HttpError) as error:
        raise SystemExit('Cannot continue: ' + str(error)) from error


def print_list(service):
    service.view()
    service.wait()
    view = service.view()
    rows = [(r['where'], r['status'].replace('_', ' '), r['goal'], r['detail']) for r in view['runs']
            if r['needs_person'] or r['status'] in ('queued', 'running')]
    rows += [(s['where'], 'waiting for you' if s['needs_person'] else 'cut off' if s['cut_off'] else 'quiet' if s['quiet'] else 'open' if s['idle'] else 'working',
              s['title'], s['detail']) for s in view['sessions'] if s['cut_off'] or s['state'] != 'ended']
    for where, status, title, detail in sorted(rows, key=lambda r: r[:3]):
        print(_plain(where + '  ' + status + '  ' + title.splitlines()[0][:100] + ('  (' + detail + ')' if detail else '')))
    for worker in view['workers']:
        if worker['problem']:
            print(_plain(worker['where'] + '  could not list sessions: ' + worker['problem']))
    if not rows:
        print('Nothing is running and nothing needs you.')


def _plain(text):
    """One line without control characters. Another machine's text must not forge a line or steer the terminal."""
    return ''.join(c if c.isprintable() else ' ' for c in text)


if __name__ == '__main__':
    main()
