"""Runs with real processes that are killed, frozen and restarted, through the HTTP server and the command line."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import web
from dashboard import ROOT, build_app
from inbox_test_fixtures import prepare_case
from runs_adapter import MailboxWorker, Worker, report

BOX = '''
import json, sys
from pathlib import Path
sys.path.insert(0, ROOT)
from runs_adapter import MailboxWorker, fake_command
root = Path(HERE)
if (root / 'down').exists():
    sys.exit('no route to box')
asked = json.load(sys.stdin)
worker = MailboxWorker(root, command=fake_command(), heartbeat_seconds=0.05)
if sys.argv[1] == 'start':
    if 'refuse' in asked['goal']:
        print(json.dumps(dict(started=False, detail='The box is full')))
    else:
        worker.launch(asked)
elif sys.argv[1] == 'check':
    print(json.dumps(worker.poll(asked['attempt'])))
else:
    print(json.dumps([dict(id='s-9', title='Tidy notes', state='alive', idle=True)]))
'''


class ProcessCase(unittest.TestCase):
    lost_after_seconds = 1

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = prepare_case(self.root / 'case')
        script = self.root / 'box.py'
        (self.root / 'box').mkdir()
        script.write_text(BOX.replace('ROOT', repr(str(ROOT))).replace('HERE', repr(str(self.root / 'box'))))
        config = json.loads(self.config.read_text())
        del config['as_of']
        config['runs'] = dict(
            heartbeat_seconds=0.05, lost_after_seconds=self.lost_after_seconds, start_within_seconds=5, check_every_seconds=0.05,
            workers=[dict(name='laptop', fake=True),
                     dict(name='box', commands={k: [sys.executable, '-B', str(script), k] for k in ('start', 'check', 'list')})])
        self.config.write_text(json.dumps(config))
        self.addCleanup(self.kill_workers)
        self.open()

    def open(self):
        self.app = build_app(None, inbox_config=self.config)
        self.server = web.make_server(self.app.router, 0)
        self.server.RequestHandlerClass.log_message = lambda *args: None
        for begin in self.app.on_start:
            begin()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = 'http://127.0.0.1:' + str(self.server.server_port)
        self.addCleanup(self.shut)

    def shut(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.app.close()
            self.app.runs.wait(20)
            self.server = None

    def claims(self):
        for claim in [*self.root.glob('case/agent-runs/*/*/claim.json'), *self.root.glob('box/*/*/claim.json')]:
            pid = json.loads(claim.read_text()).get('pid')
            if pid:
                yield pid

    def kill_workers(self):
        for pid in self.claims():
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        try:
            with urlopen(Request(self.base + path, data=data, headers={'Content-Type': 'application/json'})) as r:
                return r.status, json.loads(r.read())
        except HTTPError as r:
            with r:
                return r.code, json.loads(r.read())

    def start(self, goal, **fields):
        status, run = self.call('/api/runs', dict(dict(request_id=goal, project='alpha', goal=goal), **fields))
        self.assertEqual(200, status, run)
        return run

    def act(self, run, action, **body):
        return self.call('/api/runs/' + run['id'] + '/' + action, dict(attempt=run['attempts'][-1]['id'], **body))

    def until(self, run, *statuses, also=lambda run: True):
        end = time.monotonic() + 90
        while time.monotonic() < end:
            run = self.call('/api/runs/' + run['id'])[1]
            if run['status'] in statuses and also(run):
                return run
            time.sleep(0.02)
        self.fail('still ' + run['status'] + ': ' + str(run['detail']))

    def effects(self, run):
        found = next(self.root.glob('*/**/' + run['id'] + '/effects.txt'), None)
        return found.read_text().split('\n')[:-1] if found else []     # Running, but it has not done anything yet.

    def pid(self, run):
        return json.loads((self.root / 'case/agent-runs' / run['id'] / '1/claim.json').read_text())['pid']


class RecoveryTests(ProcessCase):
    def test_kill_the_worker_restart_the_app_and_resume_without_repeating_work(self):
        run = self.start('Chart the comets [long]')
        while len(self.effects(self.until(run, 'running'))) < 3:
            time.sleep(0.02)
        os.kill(self.pid(run), signal.SIGKILL)
        self.shut()
        self.open()
        run = self.until(run, 'lost')
        self.assertIn('ended without a result', run['detail'])
        status, body = self.act(run, 'resume')
        self.assertEqual(409, status)
        self.assertIn('not safe to repeat', body['error'])
        status, run = self.act(run, 'resume', note='Three charts are there')
        self.assertEqual(200, status)
        before = len(self.effects(run))
        while len(self.effects(self.until(run, 'running'))) < before + 3:
            time.sleep(0.02)
        self.act(run, 'stop')
        run = self.until(run, 'stopped')
        done = self.effects(run)
        self.assertEqual(['step ' + str(n + 1) for n in range(len(done))], done)

    def test_work_goes_on_while_the_app_is_closed(self):
        run = self.start('Count the moons', stack='main')
        self.shut()
        time.sleep(0.5)
        self.open()
        run = self.until(run, 'succeeded')
        self.assertEqual(5, len(self.effects(run)))
        self.assertEqual(run['subject']['revision'], run['result']['revision'])

    def test_a_frozen_worker_is_lost_but_alive_until_it_is_killed(self):
        run = self.until(self.start('Sort photos [hang]'), 'lost')
        self.assertIn('has not ended', run['detail'])
        self.assertEqual({'stop', 'close'}, set(run['actions']))
        run = self.act(run, 'stop')[1]
        self.assertIn('few seconds', self.act(run, 'force_stop')[1]['error'])
        self.app.runs.kill_after = timedelta()
        self.assertEqual(200, self.act(run, 'force_stop')[0])
        self.assertIn('partly done', self.until(run, 'stopped')['detail'])

    def test_two_workers_for_one_attempt_do_the_work_once(self):
        run = self.start('Count the stars')
        worker = self.app.runs.workers['laptop']
        directory = str(worker.directory(run['id'] + '.1'))
        others = [subprocess.Popen([*worker.command, directory]) for _ in range(3)]
        self.until(run, 'succeeded')
        self.assertEqual([0, 0, 0], [p.wait(10) for p in others])
        self.assertEqual(5, len(self.effects(run)))

    def test_questions_failures_and_wrong_revisions(self):
        run = self.until(self.start('Label the map [ask]'), 'waiting_for_person')
        status, run = self.act(run, 'answer', question=run['question']['id'], answer='No')
        self.assertEqual(200, status)
        self.assertIn('Answer used: No', self.until(run, 'succeeded')['detail'])
        self.assertIn('did not add up', self.until(self.start('Add masses [fail]'), 'failed')['detail'])
        run = self.until(self.start('Draw [stale]', stack='main'), 'failed')
        self.assertEqual((None, True), (run['result'], 'some-other-revision' in run['detail']))


class KillTests(unittest.TestCase):
    """A leader that starts one child, passes it the lock and dies."""
    LEADER = """
import subprocess, os, sys
sys.path.insert(0, ROOT)
from runs_mailbox import Mailbox
box = Mailbox(sys.argv[1])
box.begin('s1')
child = subprocess.Popen(['sleep', '60'], pass_fds=[box.lock_handle], start_new_session=OWN)
(box.directory / 'child').write_text(str(child.pid))
os._exit(1)
"""

    def orphan(self, own_group):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / 'leader.py'
        script.write_text(self.LEADER.replace('ROOT', repr(str(ROOT))).replace('OWN', str(own_group)))
        worker = MailboxWorker(Path(tmp.name) / 'runs', command=[sys.executable, '-B', str(script)])
        worker.prepare('run-1.1')
        worker.launch(dict(attempt='run-1.1'))
        child, claim = (worker.directory('run-1.1') / name for name in ('child', 'claim.json'))
        while not child.exists() or not child.read_text():
            time.sleep(0.02)
        pid, leader = int(child.read_text()), json.loads(claim.read_text())['pid']
        self.addCleanup(self.kill, pid)
        while self.running(leader):
            time.sleep(0.02)
        self.assertEqual('alive', worker.poll('run-1.1')['state'])
        return worker, claim

    def running(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    def kill(self, pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_a_child_that_outlives_its_leader_is_killed(self):
        worker, _ = self.orphan(False)
        worker.force_stop('run-1.1')
        for _ in range(250):
            if worker.poll('run-1.1')['state'] == 'ended':
                return
            time.sleep(0.02)
        self.fail('still alive')

    def test_a_supervisor_outside_the_group_gets_time_to_clear_up(self):
        worker, claim = self.orphan(True)
        child = int((claim.parent / 'child').read_text())
        timer = threading.Timer(0.15, self.kill, [child])
        timer.start()
        self.addCleanup(timer.join)
        worker.force_stop('run-1.1')
        self.assertEqual('ended', worker.poll('run-1.1')['state'])

    def test_a_stranger_that_got_the_number_of_a_dead_leader_is_spared(self):
        worker, claim = self.orphan(True)
        stranger = subprocess.Popen(['sleep', '60'], start_new_session=True)
        self.addCleanup(stranger.wait)
        self.addCleanup(stranger.kill)
        claim.write_text(json.dumps(dict(by='worker', pid=stranger.pid)))
        with self.assertRaisesRegex(OSError, 'was not killed'):
            worker.force_stop('run-1.1')
        self.assertIsNone(stranger.poll())
        self.assertEqual('alive', worker.poll('run-1.1')['state'])


class CommandTests(ProcessCase):
    def test_progress_and_outcome_come_from_the_other_machine(self):
        run = self.start('Clean lenses', worker='box')
        self.assertEqual(('queued', 'box', True), (run['status'], run['where'], run['remote']))
        run = self.until(run, 'succeeded')
        self.assertEqual(5, len(self.effects(run)))
        self.assertEqual({}, self.act(run, 'stop')[1].get('actions', {}))
        failed = self.until(self.start('refuse this', worker='box'), 'failed')
        self.assertIn('The box is full', failed['detail'])

    def test_sessions_started_elsewhere_are_shown(self):
        for _ in range(500):
            view = self.call('/api/runs')[1]
            if view['sessions']:
                break
            time.sleep(0.02)
        self.assertEqual([('Tidy notes', 'box', True)], [(s['title'], s['where'], s['idle']) for s in view['sessions']])

    def test_command_line_starts_once_and_lists(self):
        def cli(*args):
            return subprocess.run([sys.executable, '-E', '-S', '-B', str(ROOT / 'runs.py'), '--inbox', str(self.config), *args],
                                  capture_output=True, text=True, timeout=30)
        for _ in range(2):
            done = cli('start', '--request-id', 'nightly-1', '--project', 'alpha', '--goal', 'Nightly tidy [long]')
            self.assertEqual((0, ''), (done.returncode, done.stderr))
        run, = self.call('/api/runs')[1]['runs']
        self.assertEqual(('schedule', 1), (run['origin'], len(run['attempts'])))
        self.assertIn('Nightly tidy', cli('list').stdout)
        done = cli('start', '--request-id', 'x', '--project', 'gone', '--goal', 'x')
        self.assertEqual(1, done.returncode)
        self.assertNotIn('Traceback', done.stderr)


class DownTests(ProcessCase):
    lost_after_seconds = 3

    def test_a_box_that_goes_down_is_noticed_and_never_assumed_dead(self):
        run = self.until(self.start('Clean mirrors [long]', worker='box'), 'running')
        while not self.call('/api/runs/' + run['id'])[1]['progress']:
            time.sleep(0.02)
        (self.root / 'box' / 'down').touch()
        # Each check starts a program. On a busy machine that alone can look like a short silence before.
        run = self.until(run, 'lost', also=lambda run: 'no route to box' in (run['problem'] or '') and 'cannot be reached' in run['detail'])
        self.assertIn('nothing confirms that it ended', run['detail'])
        self.assertEqual(['close'], list(run['actions']))
        (self.root / 'box' / 'down').unlink()
        self.until(run, 'running', 'succeeded')     # It worked on meanwhile, and may even be done.


class AppTests(ProcessCase):
    def test_changes_are_published_without_a_page_asking(self):
        stream = self.app.live.stream()
        self.addCleanup(stream.close)
        next(stream)
        run = self.start('Publish me')
        seen = set()
        while 'succeeded' not in seen:
            message = next(stream)
            data = json.loads(message[1]) if message else {}
            if data.get('topic') == 'runs' and data['data'].get('run', {}).get('id') == run['id']:
                seen.add(data['data']['run']['status'])

    def test_runs_reach_the_inbox_as_observations(self):
        run = self.until(self.start('Lose me [crash]'), 'lost')
        found, problems = self.app.observations(project='alpha')
        self.assertEqual([], problems)
        self.assertEqual([(run['id'], 'lost')], [(o['external_id'], o['facts']['status']) for o in found if o['kind'] == 'run'])

    def test_replay_time_and_no_workers(self):
        app = build_app(None, inbox_config=self.config, as_of='2042-03-10T10:00:00Z')
        self.addCleanup(app.close)
        self.assertEqual(([], False), (app.runs.view()['runs'], app.runs.view()['live']))
        with self.assertRaises(web.HttpError):
            app.runs.start(dict(request_id='x', project='alpha', goal='x'))
        config = json.loads(self.config.read_text())
        del config['runs']
        self.config.write_text(json.dumps(config))
        app = build_app(None, inbox_config=self.config)
        self.addCleanup(app.close)
        self.assertIsNone(app.runs)
        self.assertNotIn('Agents', [p['title'] for p in app.pages])

    def test_a_private_adapter_needs_only_launch_and_poll(self):
        config = json.loads(self.config.read_text())
        adapter = self.root / 'mine.py'
        adapter.write_text(
            'from runs_adapter import Worker, report\n'
            'class Mine(Worker):\n'
            '    started = []\n'
            '    def launch(self, request):\n        self.started.append(request["attempt"])\n'
            '    def poll(self, attempt):\n'
            '        if attempt not in self.started:\n            return report(attempt, "starting", started=False)\n'
            '        return report(attempt, "ended", result=dict(outcome="succeeded", summary="Mine did it"))\n'
            'def register(app, settings):\n    app.add_adapter("run", "mine", Mine())\n')
        config['extensions'] = [dict(path=str(adapter))]
        del config['runs']
        self.config.write_text(json.dumps(config))
        self.shut()
        self.open()
        run = self.start('Use mine')
        self.assertEqual('mine', run['where'])
        self.app.runs.wait()
        for _ in range(3):  # The first check may have run just before the launch.
            self.app.runs._checked.clear()
            self.app.runs.refresh()
            self.app.runs.wait()
        self.assertEqual('Mine did it', self.until(run, 'succeeded')['detail'])
        self.assertTrue(issubclass(type(self.app.runs.workers['mine']), Worker))
        self.assertEqual('alive', report('a.1', 'alive')['state'])

    def test_page_loads(self):
        with urlopen(self.base + '/runs') as r:
            page = r.read().decode()
        self.assertNotIn(' style=', page)
        self.assertEqual({'alpha', 'beta', 'gamma', 'delta'}, {p['id'] for p in self.call('/api/runs/projects')[1]})


if __name__ == '__main__':
    unittest.main()
