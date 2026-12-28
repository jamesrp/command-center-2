"""Starting with a project of your own that holds nothing yet."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
import config as configuration
import project_facts
from center import Center, Rejected
from dashboard import build_app
from scenario import empty_project
from test_projects import seen, tour
from test_projects_merge_order import item, plan
from tools.new_project import create


class NewProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'mine/config.json'

    def make(self, project='maps', **more):
        return create(self.path, project, 'Trail maps', 'Every trail has a map', **more)

    def act(self, action, **payload):
        return self.center.command(action, payload, self.center.state()['version'])

    def test_one_command_makes_a_configuration_and_the_next_adds_to_it(self):
        self.make(actor='Robin Vale')
        settings = json.loads(self.path.read_text())
        settings.update(actor_aliases=['robin'])
        self.path.write_text(json.dumps(settings))
        self.make('signs')
        loaded = configuration.load(self.path)
        self.assertEqual((['maps', 'signs'], True), (list(loaded.projects), loaded.is_actor('robin')))
        app = build_app(None, inbox_config=self.path)
        self.addCleanup(app.close)
        facts = app.project_facts('maps')
        self.assertEqual(('available', [], [], 0), (facts['status'], facts['stacks'], facts['workstreams'], facts['merge_order']['remaining']))

    def test_nothing_is_replaced_or_half_made(self):
        self.assertRaises(ValueError, self.make)
        self.assertFalse(self.path.parent.exists())
        self.make(actor='Robin Vale')
        before = self.path.read_text()
        for bad in (dict(), dict(project='../x'), dict(project='..'), dict(project='signs', actor='Someone else')):
            self.assertRaises(ValueError, self.make, **bad)
        self.assertRaises(ValueError, create, self.path, 'signs', '', 'Something')
        self.assertEqual((before, ['config.json', 'projects', 'signals.json'], ['maps']),
                         (self.path.read_text(), sorted(p.name for p in self.path.parent.iterdir()), [p.name for p in (self.path.parent / 'projects').iterdir()]))

    def test_a_failure_leaves_everything_as_it_was_and_privacy_is_kept(self):
        self.make(actor='Robin Vale')
        self.path.chmod(0o600)
        other = self.path.with_name('config.json.new')
        other.write_text('mine')
        with mock.patch('tools.new_project.os.replace', side_effect=OSError('disk')):
            self.assertRaises(OSError, self.make, 'signs')
        self.make('signs')
        self.assertEqual((0o600, 'mine'), (self.path.stat().st_mode & 0o777, other.read_text()))
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda n: self.make('p' + str(n)), range(6)))
        self.assertEqual(8, len(configuration.load(self.path).projects))
        self.assertEqual([], [p.name for p in self.path.parent.iterdir() if p.name.startswith('config.json.') and p != other])

    def test_an_empty_project_can_be_read_planned_and_given_a_stack(self):
        self.center = Center(self.path.parent, scenario=empty_project('maps', 'Trail maps', 'Every trail has a map', '2044-01-05'))
        state = self.center.view()
        self.assertEqual((None, [], [], 'no_code'), (state['stack'], state['stacks'], state['planning_view']['heads_up'], state['code_status']))
        for action in ('verify', 'record_merge', 'close_stack', 'capacity_confirm', 'capacity_withdraw'):
            self.assertRaisesRegex(Rejected, 'no code stack|No reviewer', self.act, action)
        self.act('planning_tick', day=3)
        planning = self.center.state()['planning']
        planning['stakeholders'] = [dict(id='Q1', question='Which scale?', needed_by=2, expected_by=5, touch_sent=0, status='waiting')]
        self.act('update_planning', planning=planning, reason='Asked')
        answer = dict(dependency='Q1', answer='1:25,000')
        self.assertRaises(Rejected, self.act, 'record_answer', provenance=seen(), **answer)
        self.act('record_answer', provenance=dict(seen(), classification='external_observation'), **answer)
        self.act('import_plan', plan=plan('mine', 'Robin Vale', item('1'), item('2', '1')), reason='Mine')
        self.assertEqual(2, len(self.center.view()['merge_order']['items']))
        self.act('capacity_offer', owner='Lee', offer_id='o1', window=dict(start=4, end=5, scope='all'), latest_confirmation=4, reason='Offered')
        definition = next(s for s in tour()['stacks'] if s['id'] == 'catalog')
        definition = {k: v for k, v in definition.items() if k != 'workstream'}
        definition['requirements'] = [{k: v for k, v in r.items() if k != 'request_link'} for r in definition['requirements']]
        self.act('add_stack', definition=definition, reviewers=tour()['reviewers'], reason='Started')
        self.assertEqual('catalog', self.center.view()['stack'])
        facts = project_facts.read(dict(id='maps', journal_dir=self.path.parent))
        self.assertEqual(('available', 1), (facts['status'], len(facts['stacks'])))

    def test_estimates_without_a_reviewer_block_give_one_range(self):
        scenario = empty_project('maps', 'Trail maps', 'Every trail has a map', '2044-01-05')
        times = dict(owner_wait=[0, 1], reviewer_wait=[1, 2], revision_wait=[0, 1], hands_on_hours=[4, 8])
        scenario['planning']['estimates'] = dict(agent_ready=1, hours_per_day=8, launch_prep_days=1, ordinary=times, accelerated=times)
        forecast = Center(self.path.parent, scenario=scenario).view()['planning_view']['forecast']
        self.assertEqual((forecast['ordinary'], 'unavailable'), (forecast['accelerated'], forecast['condition']['status']))


if __name__ == '__main__':
    unittest.main()
