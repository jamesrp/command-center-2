import contextlib
import io
import types
from unittest import mock
import shell
from test_foundation import ServerCase


class ShellTests(ServerCase):
    def test_panel_says_the_same_as_the_pages(self):
        self.start()
        status, shell = self.json('/api/shell')
        inbox = self.json('/api/inbox')[1]
        self.assertEqual(200, status)
        self.assertEqual([dict(id=c['id'], title=c['title']) for c in inbox['today']], shell['today']['items'])
        self.assertEqual([p['id'] for p in inbox['projects']], [p['id'] for p in shell['today']['projects']])
        self.assertIn(dict(path='/', title='Today'), shell['pages'])
        self.assertEqual(dict(rows=[], unreachable=[]), shell['agents'])

    def test_a_run_on_a_machine_without_contact_is_not_shown_as_working(self):
        self.start()
        run = lambda where: dict(id=where, goal='Try it', where=where, status='running', question=None, progress_text='Half way')
        view = dict(runs=[run('box-1'), run('laptop')], sessions=[], workers=[dict(where='box-1', problem='No answer'), dict(where='laptop', problem=None)])
        self.app.runs = types.SimpleNamespace(view=lambda: view, silent_machines=lambda *a: [])
        agents = self.json('/api/shell')[1]['agents']
        self.assertEqual([('box-1', 'no_contact'), ('laptop', 'working')], [(r['id'], r['state']) for r in agents['rows']])
        self.assertEqual(['box-1'], agents['unreachable'])

    def test_a_session_that_waits_for_the_person_comes_first(self):
        self.start()
        session = lambda name, **facts: dict(dict(id=name, title=name, where='laptop', state='alive', cut_off=False, quiet=False, idle=True,
                                                  needs_person=False, detail=None), **facts)
        view = dict(runs=[], sessions=[session('a', idle=False), session('b', needs_person=True)], workers=[])
        self.app.runs = types.SimpleNamespace(view=lambda: view, silent_machines=lambda *a: [])
        self.assertEqual([('b', 'asks'), ('a', 'working')], [(r['id'], r['state']) for r in self.json('/api/shell')[1]['agents']['rows']])

    def test_one_unreadable_part_does_not_empty_the_panel(self):
        self.start()
        self.app.chat = object()  # It has no chats to list.
        with contextlib.redirect_stderr(io.StringIO()) as log:
            status, shell = self.json('/api/shell')
        self.assertEqual((200, None), (status, shell['chats']))
        self.assertIn('AttributeError', log.getvalue())
        self.assertIsNotNone(shell['today'])

    def test_search_box_offers_everything_and_says_what_it_could_not_read(self):
        self.start()
        found = self.json('/api/find')[1]
        inbox = self.json('/api/inbox')[1]
        cards = [i['title'] for i in found['items'] if i['kind'] == 'card']
        self.assertEqual([c['title'] for lane in ('today', 'held', 'watch', 'set_aside') for c in inbox[lane]], cards)
        self.assertEqual(['/project/' + p['id'] for p in inbox['projects']], [i['href'] for i in found['items'] if i['kind'] == 'project'])
        self.assertEqual(([], False), (found['missing'], found['ask']))
        self.app.goals = object()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(['goals'], self.json('/api/find')[1]['missing'])

    def test_search_box_opens_a_pull_request_only_at_an_allowed_address(self):
        self.start()
        def pull(number, host):
            return dict(source='code', external_id='lantern/library#' + str(number), kind='pull_request', link=dict(url='https://' + host + '/' + str(number)),
                        facts=dict(title='Add holds', author='tove', draft=True, state='open'))
        host = sorted(self.app.config.hosts)[0]
        with mock.patch.object(type(self.app.store), 'observations', lambda *a, **k: [pull(1, host), pull(2, 'elsewhere.example.test')]):
            pulls = shell._pulls(self.app)
            self.app.add_observation_filter('code', lambda o: False)
            no_longer_wanted = shell._pulls(self.app)
        self.assertEqual([dict(kind='pull request', title='library#1 Add holds', note='tove · draft', href='https://' + host + '/1', rank=2)], pulls)
        self.assertEqual([], no_longer_wanted)

    def test_search_box_says_that_the_store_could_not_be_read(self):
        self.start()
        with mock.patch.object(type(self.app.store), 'observations', side_effect=ValueError('Damaged')), contextlib.redirect_stderr(io.StringIO()):
            self.assertIn('sources', self.json('/api/find')[1]['missing'])

    def test_every_page_has_the_panel(self):
        self.start()
        for page in self.app.pages + [dict(path='/project/alpha'), dict(path='/packet')]:
            with self.subTest(page['path']):
                body = self.get(page['path'])[2].decode()
                self.assertIn('<div id="shell"></div>', body)
                self.assertIn('/static/shell.js', body)
