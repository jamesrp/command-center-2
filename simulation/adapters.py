"""Machines where agents run, the merge bot and the desk, as the app reaches them."""
from clock import format_time
import contracts
from runs_adapter import MailboxWorker, NotStarted
from .agents import Agent


class Machine(MailboxWorker):
    slow = False    # Asked in turn and not on a thread, so that a seed always gives the same story.

    def __init__(self, world, name, remote):
        super().__init__(world.dir / 'machines' / name, name)
        self.world, self.machine, self.remote = world, name, remote
        self.can = frozenset({'stop', 'force_stop', 'resume', 'answer'})

    def _reach(self):
        if self.machine in self.world.workers_down:
            raise OSError('ssh: connect to host ' + self.machine + ' port 22: No route to host')

    def prepare(self, attempt):
        if not self.remote:
            super().prepare(attempt)

    def launch(self, request):
        w = self.world
        try:
            w.interrupt('launch')
        except BaseException:
            if self.remote:     # An app that is killed here cannot know later whether the other machine got it.
                w.unsure.add(request['attempt'])
            raise
        if self.machine in w.workers_down:
            w.unsure.add(request['attempt'])        # The app cannot know whether it arrived.
        self._reach()
        if w.rng.random() < w.p.get('launch_refused', 0):
            raise NotStarted('The worker could not be started: Resource temporarily unavailable')
        super().prepare(request['attempt'])
        super().launch(request)
        w.launched.setdefault(request['attempt'], 0)
        w.launched[request['attempt']] += 1
        if w.launched[request['attempt']] > 1:
            w.bug('one attempt started twice', request['attempt'])
        if request['attempt'] not in w.agents:
            w.agents[request['attempt']] = Agent(w, self, request)
        w.interrupt('launch')
        if self.remote and w.rng.random() < w.p.get('launch_reply_lost', 0):
            raise OSError('ssh: connection closed by remote host')

    def poll(self, attempt):
        self._reach()
        return super().poll(attempt)

    def stop(self, attempt):
        self._reach()
        return super().stop(attempt)

    def force_stop(self, attempt):
        self._reach()
        if not self.cancel_start(attempt):
            agent = self.world.agents.get(attempt)
            if agent:
                agent.die('killed')

    def answer(self, attempt, question_id, text):
        self._reach()
        return super().answer(attempt, question_id, text)


class LandingBot:
    name, title, live = 'landing-bot', 'Landing bot', True

    def __init__(self, settings, app, world):
        self.w = world

    def _latest(self):
        if self.w.landing_down:
            from sources.errors import SourceError
            raise SourceError('The landing bot does not answer')
        latest = {}
        for j in self.w.host.jobs:
            latest['lantern/library#%d' % j['pull']] = j
        return latest

    def read(self, now, known):
        rows = []
        for name, j in self._latest().items():
            about = self.w.subject_of(j['pull'])
            if about is None:
                continue
            facts = dict(pull_request=name, attempt=j['id'], status=j['status'], cause=j['cause'], reason=j['message'], base='main', base_revision=j['base'],
                         head=j['commit'] if self.w.p.get('bot_names_commit', True) else None, failing_checks=['build'] if j['cause'] == 'checks' else None,
                         started_at=format_time(j['started']), finished_at=j['finished'] and format_time(j['finished']))
            rows.append(dict(source=self.name, external_id=name, version=j['id'] + j['status'], kind='merge_attempt', subject=about,
                             observed_at=format_time(now), facts=facts, link=dict(label='Log', url='https://git.example.test/landing/' + j['id'])))
        if self.w.p.get('shuffled'):
            self.w.rng.shuffle(rows)
        return now, rows, []

    def news(self, now, external_ids, known):
        seen = {o['external_id']: o['version'] for o in known}
        latest = self._latest()
        for i in external_ids:
            j = latest.get(i)
            if j and seen.get(i) != j['id'] + j['status']:
                return i + ' ' + j['id'] + ' ' + j['status']


class Desk:
    name, title, live = 'desk', 'Calendar and messages', True

    def __init__(self, settings, app, world):
        self.w = world

    def read(self, now, known):
        rows = []
        for i, o in self.w.desk.items():
            row = dict(source=self.name, external_id=i, version='unset', kind=o['kind'], subject=o['subject'], facts=dict(o['facts']), asked=o.get('asked'),
                       observed_at=format_time(now), link=dict(label='Message', url='https://docs.example.test/' + i))
            rows.append(dict(row, version=contracts.content_version(row)))
        return now, rows, []


def register(app, world):
    app.add_adapter('source', 'landing-bot', lambda s, a: LandingBot(s, a, world))
    app.add_adapter('source', 'desk', lambda s, a: Desk(s, a, world))
    for name, remote in world.p['machines']:
        app.add_adapter('run', name, Machine(world, name, remote))
