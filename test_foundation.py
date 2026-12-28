"""Server, route table, configuration, clock and damaged data through the real entry points."""
import contextlib
import io
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import app as application
import config
import project_facts
import web
from center import Center
from clock import ReplayClock, SystemClock
from dashboard import ROOT, build_app
from inbox_test_fixtures import prepare_case, wait_signal
from replay import Journal, JournalDamaged
from store import Store
from tools import new_project


class RouterTests(unittest.TestCase):
    def dispatch(self, router, path, method='GET'):
        return router.dispatch(web.Request(method, path, {}, {}, None))

    def test_collisions_are_refused_and_fixed_paths_win(self):
        router = web.Router()
        router.get('/item/{id}', lambda r: r.params['id'])
        router.get('/item/new', lambda r: 'fixed')
        router.post('/item/{id}', lambda r: 'post')
        with self.assertRaisesRegex(ValueError, 'already registered'):
            router.get('/item/{name}', lambda r: None)
        self.assertEqual(['fixed', 'a b', 'post', 'x'], [
            self.dispatch(router, '/item/new'), self.dispatch(router, '/item/a%20b'),
            self.dispatch(router, '/item/new', 'POST'), self.dispatch(router, '/item/x/')])
        for path in ('/item', '/item/a/b', '/itemXnew'):
            with self.subTest(path), self.assertRaises(web.HttpError):
                self.dispatch(router, path)

    def test_only_page_files_are_served(self):
        self.assertEqual('text/javascript; charset=utf-8', web.file_response('common.js').content_type)
        for name in ('../store.py', '..', 'missing.js', 'common.js/..', '/etc/passwd', '.hidden.js'):
            with self.subTest(name), self.assertRaises(web.HttpError):
                web.file_response(name)


class ServerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = prepare_case(Path(tmp.name) / 'case')

    def edit(self, **changes):
        c = json.loads(self.config.read_text())
        c.update(changes)
        self.config.write_text(json.dumps({k: v for k, v in c.items() if v is not None}))

    def start(self, app=None):
        self.app = app or build_app(None, inbox_config=self.config)
        server = web.make_server(self.app.router, 0)
        server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = 'http://127.0.0.1:' + str(server.server_port)

    def get(self, path, data=None):
        request = Request(self.base + path, data=data, headers={'Content-Type': 'application/json'} if data else {})
        try:
            with urlopen(request) as r:
                return r.status, r.headers, r.read()
        except HTTPError as r:
            with r:
                return r.code, r.headers, r.read()

    def json(self, path, data=None):
        status, _, body = self.get(path, data)
        return status, json.loads(body)


class DamagedDataTests(ServerCase):
    def test_half_written_journal_line_gives_a_clear_answer_and_hides_nothing_else(self):
        journal = self.config.parent / 'alpha' / 'events.jsonl'
        with journal.open('a') as out:
            out.write('{"seq": 3, "events": [{"ki')
        before = journal.read_bytes()
        self.start()
        status, body = self.json('/api/state?project=alpha')
        self.assertEqual((503, 'JOURNAL_DAMAGED'), (status, body['code']))
        self.assertRegex(body['error'], 'Line 3 of .*events.jsonl is incomplete or damaged')
        self.assertEqual(200, self.json('/api/state?project=beta')[0])
        status, inbox = self.json('/api/inbox')
        self.assertEqual(200, status)
        self.assertIn('Line 3', inbox['warnings'][0]['detail'])
        facts = self.app.project_facts('alpha')
        self.assertEqual(('unavailable', 'JOURNAL_DAMAGED'), (facts['status'], facts['problem']['code']))
        with self.assertRaises(JournalDamaged):
            Center(self.config.parent / 'alpha', create=False)
        self.assertEqual(before, journal.read_bytes())

    def test_valid_json_that_is_not_a_record_and_a_gap_are_damage(self):
        journal = self.config.parent / 'alpha' / 'events.jsonl'
        good = journal.read_text()
        for line in ('5', '{"seq": 3}', '{"seq": 3, "events": [{"kind": "cc_v2_draft"}]}', '{"seq": 3, "events": [7]}', '{"seq": 9, "events": []}'):
            with self.subTest(line):
                journal.write_text(good + line + '\n')
                with self.assertRaisesRegex(JournalDamaged, r'(?i)line 3 of .*events\.jsonl'):
                    Journal(journal.parent).read()

    def test_records_that_do_not_fit_together_only_affect_their_own_project(self):
        journal = self.config.parent / 'alpha' / 'events.jsonl'
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        good = rows[0]['events'][0]['scenario']
        self.start()
        for scenario in (None, dict(good, planning=None), dict(good, reviewers=[]), dict(good, project=5), 7):
            with self.subTest(scenario=str(scenario)[:20]):
                rows[0]['events'][0]['scenario'] = scenario
                journal.write_text(''.join(json.dumps(r) + '\n' for r in rows))
                self.assertEqual('unavailable', self.app.project_facts('alpha')['status'])
                status, body = self.json('/api/state?project=alpha')
                self.assertEqual((503, 'JOURNAL_DAMAGED'), (status, body['code']))
                status, inbox = self.json('/api/inbox')
                self.assertEqual((200, ['alpha']), (status, [w['project_id'] for w in inbox['warnings']]))

    def test_store_from_a_newer_program_is_explained_while_running(self):
        self.start()
        self.app.store.record_refresh('forge', [])
        with contextlib.closing(sqlite3.connect(self.app.store.path)) as db:
            db.execute('PRAGMA user_version=99')
        status, body = self.json('/api/app')
        self.assertEqual((503, 'STORE_UNAVAILABLE'), (status, body['code']))
        self.assertIn('version 99', body['error'])

    def test_missing_final_newline_does_not_join_two_records(self):
        directory = self.config.parent / 'alpha'
        journal = directory / 'events.jsonl'
        journal.write_text(journal.read_text().rstrip('\n'))
        center = Center(directory, create=False)
        version = center.state()['version']
        center.command('restart', {}, version)
        self.assertEqual(version + 1, Center(directory, create=False).state()['version'])

    def test_damaged_store_is_reported_at_startup_and_while_running(self):
        store = self.config.parent / 'command-center.replay.sqlite3'
        self.start()
        store.write_bytes(b'not a database ' * 100)
        status, body = self.json('/api/app')
        self.assertEqual((503, 'DATA_DAMAGED'), (status, body['code']))
        self.assertEqual(200, self.json('/api/inbox')[0])
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'dashboard.py'), '--inbox', str(self.config), '--port', '0'],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(1, done.returncode)
        self.assertIn('Cannot start: ' + str(store.resolve()), done.stderr)
        self.assertNotIn('Traceback', done.stderr)

    def test_unexpected_error_still_gets_an_answer(self):
        app = build_app(None, inbox_config=self.config)
        app.router.get('/api/broken', lambda request: 1 / 0)
        self.start(app)
        with contextlib.redirect_stderr(io.StringIO()) as log:
            status, body = self.json('/api/broken')
        self.assertEqual((500, 'INTERNAL'), (status, body['code']))
        self.assertIn('ZeroDivisionError', log.getvalue())
        self.assertNotIn('ZeroDivisionError', json.dumps(body))


class ClockAndConfigTests(ServerCase):
    def test_replay_time_is_fixed_and_the_real_clock_is_the_default(self):
        self.assertEqual('replay', build_app(None, inbox_config=self.config).clock.mode)
        self.assertIsInstance(build_app(None, inbox_config=self.config, as_of='2042-03-10T16:00:00Z').clock, ReplayClock)
        self.edit(as_of=None)
        self.assertIsInstance(build_app(None, inbox_config=self.config).clock, SystemClock)

    def test_a_dependency_becomes_due_while_the_app_is_open(self):
        (self.config.parent / 'signals.json').write_text(json.dumps(dict(version=1, signals=[
            dict(wait_signal(), expires_at='2042-03-10T20:00:00Z')])))
        self.start()
        lanes = lambda: [sum(c['kind'] == 'dependency' for c in self.json('/api/inbox')[1][lane]) for lane in ('today', 'watch')]
        self.assertEqual([0, 1], lanes())
        self.app.clock.advance('2042-03-10T15:30:00Z')
        self.assertEqual([1, 0], lanes())

    def test_aliases_and_feature_sections(self):
        self.edit(actor_aliases=['Coordinator-Login'], runs=dict(limit=2))
        app = build_app(None, inbox_config=self.config)
        self.assertTrue(app.is_actor('coordinator-login') and app.is_actor('test coordinator'))
        self.assertFalse(app.is_actor('Reviewer alpha') or app.is_actor(None))
        self.assertEqual((dict(limit=2), {}), (app.settings('runs'), app.settings('sources')))
        for bad in (dict(actor_aliases='me'), dict(runs=[]), dict(as_of='today'), dict(store_file=''), dict(surprise=1)):
            with self.subTest(bad):
                self.edit(**dict(dict(actor_aliases=[], runs={}, as_of='2042-03-10T10:00:00Z', store_file='s'), **bad))
                with self.assertRaises(ValueError):
                    config.load(self.config)
                c = json.loads(self.config.read_text())
                c.pop('surprise', None)
                self.config.write_text(json.dumps(c))

    def test_a_mistake_in_the_file_is_named(self):
        whole = json.loads(self.config.read_text())
        project = whole['projects'][0]
        cases = {
            '{"version": 1,}': 'not valid JSON.*line 1',
            '{"runs": {}, "runs": {}}': '"runs" appears twice',
            '[]': 'one JSON object',
            json.dumps(dict(whole, source={})): 'unknown "source". Did you mean "sources".*valid fields.*signal_file',
            json.dumps(dict(whole, version=2)): 'version must be 1',
            json.dumps(dict(whole, actor='')): 'actor must',
            json.dumps(dict(whole, projects=[dict(project, local_operation=True)])): project['id'] + ': unknown "local_operation"',
            json.dumps(dict(whole, projects=[dict(project, priority='P9')])): project['id'] + ': priority must',
            json.dumps(dict(whole, projects=[dict(project, priority=[])])): project['id'] + ': priority must',
            json.dumps(dict(whole, projects=[project, project])): project['id'] + ': it is listed twice'}
        for text, expected in cases.items():
            with self.subTest(expected):
                self.config.write_text(text)
                with self.assertRaisesRegex(ValueError, '^' + re.escape(str(self.config.resolve())) + ': .*' + expected):
                    config.load(self.config)

    def test_a_port_in_use_is_named(self):
        self.start()
        port = self.base.rsplit(':', 1)[1]
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'dashboard.py'), '--inbox', str(self.config), '--port', port],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(1, done.returncode)
        self.assertIn('Cannot start: Port ' + port + ' is already in use', done.stderr)
        self.assertIn('--port', done.stderr)
        self.assertNotIn('Traceback', done.stderr)

    def test_the_complete_example_loads_with_every_feature(self):
        text = (ROOT / 'docs/CONFIGURATION.md').read_text()
        example = json.loads(re.search(r'```json\n(.*?)```', text, re.S).group(1))
        path = self.config.parent / 'own' / 'config.json'
        new_project.create(path, 'trail-maps', 'Trail maps', 'Every trail has a map', actor=example['actor'])
        self.assertEqual(json.loads(path.read_text())['projects'], example['projects'])
        path.write_text(json.dumps(example))
        app = build_app(None, inbox_config=path)
        self.addCleanup(app.close)
        self.assertEqual(['github'], list(app.sources.sources))
        self.assertEqual(['trail-maps', 'laptop-sessions', 'box-1-sessions'], [w['name'] for w in app.runs.view()['workers']])
        self.assertIsNotNone(app.goals)
        self.assertEqual('codex', app.settings('chat')['provider'])


class SharedFactsTests(ServerCase):
    def test_project_facts_come_from_the_journal_and_never_raise(self):
        app = build_app(None, inbox_config=self.config)
        facts = app.project_facts('alpha')
        self.assertEqual(('available', 'alpha test project'), (facts['status'], facts['title']))
        stack, = facts['stacks']
        self.assertEqual('C', stack['revision'])
        gate = next(g for g in stack['gates'] if g['status'] == 'blocked')
        self.assertEqual(dict(name='Reviewer alpha', generation=1), gate['reviewer'])
        missing = project_facts.read(dict(id='gone', journal_dir=self.config.parent / 'gone'))
        self.assertEqual('unavailable', missing['status'])
        self.assertFalse((self.config.parent / 'gone').exists())
        with self.assertRaises(web.HttpError):
            app.project_facts('../alpha')

    def test_versions_follow_one_gate_or_dependency_and_never_repeat(self):
        center = Center(self.config.parent / 'solo', scenario=json.loads((ROOT / 'examples/shell.json').read_text()))
        project = dict(id=center.state()['project']['id'], journal_dir=center.directory)

        def versions():
            facts = project_facts.read(project)
            return {r['id']: r['version'] for r in facts['stacks'][0]['gates'] + facts['dependencies']}

        def answer(status):
            planning = center.state()['planning']
            planning['stakeholders'][0]['status'] = status
            center.command('update_planning', dict(planning=planning, reason='test'), center.state()['version'])
            return versions()
        first = versions()
        asked = center.state()['planning']['stakeholders'][0]
        center.command('restart', {}, center.state()['version'])
        self.assertEqual(first, versions(), 'an unrelated event changes nothing')
        other = 'answered' if asked['status'] == 'waiting' else 'waiting'
        self.assertNotEqual(first, answer(other))
        again = answer(asked['status'])
        self.assertEqual([asked['id']], [k for k in first if first[k] != again[k]])
        seat = next(iter(center.state()['reviewers'].values()))
        center.command('replace_reviewer', dict(seat=seat['id'], expected_generation=seat['generation'],
                                                new_reviewer_id='Kim', reason='away'), center.state()['version'])
        self.assertEqual(again[asked['id']], versions()[asked['id']])
        self.assertNotEqual(again, versions())

    def test_a_failing_provider_does_not_hide_the_others(self):
        clock = ReplayClock('2042-03-10T10:00:00Z')
        app = application.App(clock=clock, store=Store(self.config.parent / 's.sqlite3', clock), projects={})
        run = lambda project: dict(source='runs', external_id=project, version='1', kind='run', subject=dict(project=project),
                                   observed_at='2042-03-10T10:00:00Z', facts=dict(goal='Count', status='lost', attempt='1'))
        app.add_observation_provider('runs', lambda now: [run('alpha'), run('beta')])
        app.add_observation_provider('broken', lambda now: [dict(source='x')])
        observations, problems = app.observations(project='alpha')
        self.assertEqual(['alpha'], [o['external_id'] for o in observations])
        self.assertEqual('broken', problems[0]['provider'])
        with self.assertRaisesRegex(ValueError, 'already registered'):
            app.add_observation_provider('runs', lambda now: [])

    def test_items_no_longer_asked_for_are_left_out_and_a_broken_filter_hides_nothing(self):
        app = build_app(None, inbox_config=self.config)
        item = lambda source, external_id: dict(
            source=source, external_id=external_id, version='1', kind='work', subject=dict(project='alpha'),
            observed_at='2042-03-10T09:00:00Z', facts=dict(title='Print maps', status='active'))
        app.store.record_refresh('forge', [item('forge', 'kept'), item('forge', 'dropped')])
        app.store.record_refresh('other', [item('other', 'a'), item('other', 'b')])
        app.add_observation_filter('forge', lambda o: o['external_id'] == 'kept')
        self.assertEqual(['kept', 'a', 'b'], [o['external_id'] for o in app.observations()[0]])
        app.add_observation_filter('other', lambda o: o['missing'])
        observations, problems = app.observations()
        self.assertEqual(['kept', 'a', 'b'], [o['external_id'] for o in observations])
        self.assertEqual(['other'], [p['provider'] for p in problems])
        self.assertEqual(4, len(app.store.observations()))

    def test_pages_have_no_inline_code_and_every_file_loads(self):
        self.start()
        for path in ('/', '/project/alpha'):
            _, headers, body = self.get(path)
            self.assertNotIn('unsafe-inline', headers['Content-Security-Policy'])
            page = body.decode()
            self.assertNotIn('<style', page)
            self.assertNotIn(' style=', page)
            assets = [part.split('"')[0] for part in page.replace('src="', 'href="').split('href="')[1:]]
            self.assertGreaterEqual(len(assets), 3)
            for asset in assets:
                self.assertEqual(200, self.get(asset)[0], asset)
        status, shared = self.json('/api/app')
        self.assertEqual((200, 'replay', dict(path='/', title='Today')), (status, shared['clock']['mode'], shared['pages'][0]))


if __name__ == '__main__':
    unittest.main()
