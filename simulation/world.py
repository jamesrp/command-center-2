"""One simulated world: a clock that only moves when told, the real app on it, and everything the app talks to.

Nothing here waits. Threads that the app would use for its rounds are called in turn instead, in a random order, so
that a seed always gives the same story. The app itself is not changed: its real store, files, rules and routes run.
"""
import contextlib
import heapq
import io
import json
import os
import random
import re
import shutil
import sys
import traceback
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path


class Crash(BaseException):
    """The app's process dies here. Not an Exception, so nothing in the app can catch it."""


class SimClock:
    mode = 'real'

    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t


CURRENT = None      # The world that is running in this process. The extension file and the patches ask for it.


class Serial:
    """Stands in for a thread pool, so that the order of answers never depends on the machine."""
    def __init__(self, *_):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def map(self, job, *rows):
        return [job(*r) for r in zip(*rows)]


class InlineThread:
    def __init__(self, target, args=(), **_):
        self.job = lambda: target(*args)

    def start(self):
        self.job()


def quick_copy(real):
    """copy.deepcopy for plain data, many times faster. The app copies its journals all the time."""
    import marshal

    def deepcopy(value, memo=None):
        if memo is None and type(value) in (dict, list):
            try:
                return marshal.loads(marshal.dumps(value))
            except ValueError:
                pass
        return real(value, memo)
    return deepcopy


def remember_reads(store, project_facts):
    """Answer a repeated read from memory while nothing was written. Every answer is a fresh copy, as from the disk.

    The app reads its store hundreds of times a second here, because hours pass in seconds. No outcome depends on this: the
    same seed tells the same story with SIMULATION_PLAIN=1, which switches it off.
    """
    import marshal
    known, writing = {}, []
    real_transaction = store.Store.transaction

    @contextlib.contextmanager
    def transaction(self):
        writing.append(1)
        known.clear()
        try:
            with real_transaction(self) as tx:
                yield tx
        finally:
            writing.pop()
            known.clear()
    store.Store.transaction = transaction

    def remembered(real, key_of):
        def read(*args, **options):
            if writing:
                return real(*args, **options)
            try:
                key = real.__name__, marshal.dumps(key_of(*args, **options))
                if key not in known:
                    known[key] = marshal.dumps(real(*args, **options))
                return marshal.loads(known[key])
            except ValueError:
                return real(*args, **options)
        return read

    for name in ('events', 'observations', 'observation_history', 'refreshes'):
        setattr(store.Store, name, remembered(getattr(store.Store, name), lambda self, *args, **options: (str(self.path), args, options)))

    def journal(configured, *rest, **options):
        files = sorted((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in Path(configured['journal_dir']).glob('*'))
        return configured['id'], files, rest, options
    project_facts.read = remembered(project_facts.read, journal)


def install():
    """Load the app and make its clock, its threads and its chances to be interrupted ours. Only for a process that does nothing else."""
    import copy
    copy.deepcopy = quick_copy(copy.deepcopy)
    import config, dashboard, schedules, store, runs_mailbox, project_facts
    if not os.environ.get('SIMULATION_PLAIN'):
        remember_reads(store, project_facts)
    from sources import github
    config.SystemClock = dashboard.SystemClock = lambda: CURRENT.clock
    github.ThreadPoolExecutor, github.WAITS = Serial, ()
    schedules.threading = types.SimpleNamespace(Lock=schedules.threading.Lock, Event=schedules.threading.Event, Thread=InlineThread)
    runs_mailbox.os = types.SimpleNamespace(**{**vars(os), 'fsync': lambda h: None})      # The disk is memory here.
    real = store.Store.transaction

    @contextlib.contextmanager
    def transaction(self):
        world = CURRENT
        world.interrupt('before')
        with real(self) as tx:
            yield tx
            world.interrupt('inside')
        world.interrupt('after')
    store.Store.transaction = transaction


class World:
    def __init__(self, seed, params, directory, verbose=False):
        global CURRENT
        CURRENT = self
        self.seed, self.p, self.dir, self.verbose = seed, params, Path(directory), verbose
        self.rng = random.Random(seed)
        self.clock = SimClock(datetime(2042, 3, 10, 9, 0, tzinfo=timezone.utc))
        self.start_time = self.clock.t
        self.heap, self.serial = [], 0
        self.app, self.second, self.asleep, self.calm = None, None, False, False
        self.plan, self.in_app, self.nested, self.crashes, self.races = None, False, False, 0, 0
        self.lines, self.found, self.counts = [], {}, {}
        self.agents, self.launched, self.unsure = {}, {}, set()
        self.workers_down = set()
        self.desk, self.landing_down = {}, False
        self.stderr = io.StringIO()
        self.steps, self.busy = 0, 0
        self.app_since = self.clock.t

    # Time and stories

    def now(self):
        return self.clock.t

    def minutes(self):
        return (self.clock.t - self.start_time).total_seconds() / 60

    def after(self, seconds, job, name='event'):
        self.serial += 1
        heapq.heappush(self.heap, (self.clock.t + timedelta(seconds=seconds), self.serial, job, name))

    def trace(self, text):
        self.lines.append('%7.1f  %s' % (self.minutes(), text))
        if self.verbose:
            print(self.lines[-1], flush=True)

    def bug(self, kind, detail, **facts):
        """Something that should never happen. One of a kind is enough for one story."""
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if kind not in self.found:
            self.found[kind] = dict(kind=kind, detail=detail, minute=round(self.minutes(), 1), **facts)
            self.trace('!!! ' + kind + ': ' + detail)

    # Interrupting the app

    def interrupt(self, where):
        """Called around every write of the app. This is where it may die, or where another process gets in between."""
        if not self.in_app or self.plan is None:
            return
        kind, count, at = self.plan
        if at != where:
            return
        if count > 0:
            self.plan = kind, count - 1, at
            return
        self.plan = None
        if kind == 'crash':
            self.crashes += 1
            self.trace('app: killed ' + where + ' a write')
            raise Crash
        if kind == 'race' and not self.nested and self.second is not None:
            self.races += 1
            self.nested = True
            try:
                self.trace('app: another process runs a full round ' + where + ' a write')
                self.round(self.second, everything=True)
            finally:
                self.nested = False
        if kind == 'busy':
            from store import StoreBusy
            self.trace('app: the store is busy')
            self.busy += 1
            raise StoreBusy('Another process is writing. Try again.')

    # The app

    def write_config(self, extra=None):
        import config
        self.dir.mkdir(parents=True, exist_ok=True)
        here = Path(__file__).resolve().parent
        github = dict(reader='gh', watch=self.p['watch'])
        c = dict(version=1, actor='J Marsh', actor_aliases=['jmarsh'], github_base='https://git.example.test',
                 allowed_link_hosts=['git.example.test', 'docs.example.test'],
                 signal_file='signals.json', projects=[dict(id=i, journal_dir='state/' + i, priority=q, local_operations=True) for i, q in self.p['projects']],
                 extensions=[dict(path=str(here / 'extension.py'))], sources={'github': github, 'desk': {}}, runs={})
        if self.p['reports'] == 'landing':
            c['sources']['landing-bot'] = {}
        if self.p.get('goals'):
            c['goals'] = self.p['goals']
        (self.dir / 'config.json').write_text(json.dumps(c))
        (self.dir / 'signals.json').write_text('{"version":1,"signals":[]}')

    def build(self):
        import dashboard
        app = dashboard.build_app(None, inbox_config=self.dir / 'config.json')
        if app.sources:
            from .host import Reader
            app.sources.sources['github'].reader = Reader(self.host)
        app.runs._announced = 0
        return app

    def guarded(self, job):
        """Run a piece of the app. Returns its answer, or None if it died."""
        if self.nested:
            return job()
        self.in_app = True
        try:
            with contextlib.redirect_stderr(self.stderr):
                return job()
        except Crash:
            self.app, self.second = None, None
            wait = self.rng.choice((1, 5, 20, 90, 600, 3600)) if not self.calm else 5
            self.after(wait, self.open_app, 'app opens again')
            return None
        finally:
            self.in_app = False
            self.read_errors()

    def open_app(self):
        if self.app is None:
            self.app = self.build()
            self.second = self.build() if self.p.get('two') else None
            self.app_since = self.now()
            self.trace('app: opened')

    def close_app(self, seconds):
        """Closed in good order, or the computer sleeps."""
        if self.app is None:
            return
        self.app.close()
        self.app = None
        self.trace('app: closed for %d minutes' % (seconds / 60))
        self.after(seconds, self.open_app, 'app opens again')

    def read_errors(self):
        text = self.stderr.getvalue()
        if text:
            self.stderr.seek(0)
            self.stderr.truncate()
            for part in text.split('Traceback (most recent call last):')[1:]:
                line = next((x for x in part.splitlines() if x and not x.startswith(' ')), '?')     # What it was, after the indented places.
                if 'StoreBusy' in line:
                    continue
                places = [l.strip() for l in part.splitlines() if l.strip().startswith('File ')]
                self.bug('unexpected error: ' + line[:120], '\n'.join(part.strip().splitlines()[-14:]), place=places[-1] if places else None)

    def round(self, app, everything=False):
        """What the app's own threads do in a few seconds: look after runs, goals, schedules and sources, in any order."""
        def runs():
            view = app.runs._look()
            app.runs._announce(view)
            for follow in getattr(app.runs, 'after_look', ()):
                follow(view)
            if everything or self.steps % 3 == 0:
                app.runs._save()

        def sources():
            for name, source in app.sources.sources.items():
                if source.live and app.sources.due(name):
                    try:
                        app.sources.refresh(name)
                    except Exception as error:
                        if type(error).__name__ not in ('SourceError', 'StoreBusy'):
                            raise
        jobs = [runs, app.goals.tick, app.schedules.tick, sources]
        self.rng.shuffle(jobs)
        for job in jobs:
            try:
                job()
            except Exception as error:      # The real threads log it and go on.
                if type(error).__name__ != 'StoreBusy':
                    traceback.print_exc(file=sys.stderr)

    def call(self, method, path, body=None, query=None):
        """One request from the browser. Returns (status, answer), or (None, None) if the app died or is closed."""
        from web import Request, respond
        if self.app is None or self.asleep:
            return None, None
        data, busy = json.dumps(body or {}).encode(), self.busy
        headers = {'Content-Type': 'application/json', 'Content-Length': str(len(data))}
        request = Request(method, path, {k: [v] for k, v in (query or {}).items()}, headers, io.BytesIO(data))
        response = self.guarded(lambda: respond(self.app.router, request))
        if response is None:
            return None, None
        answer = json.loads(response.body)
        if response.status == 500:
            self.bug('internal error on %s %s' % (method, re.sub(r'(cards|goals|runs|schedules)/[^/]+', r'\1/*', path)), str(answer)[:300])
        if response.status == 503 and 'busy' in answer.get('error', '') and self.busy == busy:
            self.bug('the app says that something is busy and nothing is', '%s %s: %s' % (method, path, answer.get('error')))
        return response.status, answer

    # The main loop

    def step(self, longest):
        """Move on to the next thing that happens, or by a moment, and let the app do its round."""
        self.steps += 1
        soon = self.heap[0][0] if self.heap else self.now() + timedelta(seconds=longest)
        busy = any(a.working for a in self.agents.values())
        moment = self.now() + timedelta(seconds=min(longest, self.rng.uniform(5, 25) if busy else self.rng.uniform(10, longest)))
        self.clock.t = max(self.now(), min(soon, moment))
        while self.heap and self.heap[0][0] <= self.now():
            _, _, job, name = heapq.heappop(self.heap)
            job()
        self.host.tick()
        for a in list(self.agents.values()):
            a.beat()
        if self.app is not None and not self.asleep:
            app = self.app
            if self.guarded(lambda: self.round(app) or True):
                if self.second is not None and self.rng.random() < 0.15 and self.second is not None:
                    second = self.second
                    self.guarded(lambda: self.round(second, everything=True) or True)

    def finish(self):
        if self.app is not None:
            self.app.close()
        for a in self.agents.values():
            a.release()
        shutil.rmtree(self.dir, ignore_errors=True)
