"""Projects with several code stacks: isolation, one shared week view, and stacks that end without merging."""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import project_facts
import web
from center import Center, Rejected
from dashboard import ROOT, build_app
from replay import Journal
from scenario import digest


def tour():
    return json.loads((ROOT / 'examples/several-stacks.json').read_text())


def shell():
    return json.loads((ROOT / 'examples/shell.json').read_text())


def seen():
    return dict(source='invented test note', observer='fictional observer', observed_at='Day 2',
                classification='synthetic_external_observation')


class ProjectCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def open(self, scenario=None, name='state'):
        self.center = Center(self.tmp / name, scenario=scenario or tour())
        return self.center

    def act(self, action, **payload):
        return self.center.command(action, payload, self.center.state()['version'])

    def facts(self):
        return project_facts.read(dict(id=self.center.state()['project']['id'], journal_dir=self.center.directory))

    def approve(self, stack, scope, seat):
        """Check, prepare and approve one scope, then return the project."""
        evidence = list(self.act('verify', stack=stack, kind='static_paper', scope=scope)['evidence'])[-1]
        packet = list(self.act('make_packet', stack=stack, scope=scope, seat=seat, evidence_ids=[evidence])['packets'])[-1]
        reviewer = self.center.state()['reviewers'][seat]
        return self.act('record_approval', stack=stack, scope=scope, packet_id=packet, reviewer_id=reviewer['reviewer_id'],
                        reviewer_generation=reviewer['generation'], approval_type='paper', status='approved', reason='Reads well',
                        provenance=seen())


class StackTests(ProjectCase):
    def test_a_new_revision_or_approval_touches_one_stack_only(self):
        self.open()
        self.approve('player', 'playback', 'player-owner')
        before = {s['id']: s for s in self.facts()['stacks']}
        self.act('reshape', stack='catalog', new_revision='c2', reason='Smaller first step')
        after = {s['id']: s for s in self.facts()['stacks']}
        self.assertEqual(before['player'], after['player'])
        self.assertEqual(('c1', 'c2'), (before['catalog']['revision'], after['catalog']['revision']))
        self.assertEqual(['satisfied', 'blocked'], [g['status'] for g in after['player']['gates']])
        self.assertEqual({}, self.center.view('catalog')['evidence'])

    def test_two_stacks_may_use_the_same_names_without_sharing_proof(self):
        sc = tour()
        twin = copy.deepcopy(sc['stacks'][1])
        twin.update(id='archive', title='Old catalog')
        sc['stacks'].append(twin)
        sc['planning']['stack_estimates'].pop('player')
        self.open(sc)
        self.approve('catalog', 'record', 'catalog-owner')
        gates = {s['id']: s['gates'][0]['status'] for s in self.facts()['stacks'][1:]}
        self.assertEqual(dict(catalog='satisfied', archive='blocked'), gates)
        packet = next(iter(self.center.state('catalog')['packets']))
        with self.assertRaisesRegex(Rejected, 'packet is required'):
            self.act('record_approval', stack='archive', scope='record', packet_id=packet)

    def test_commands_about_code_must_name_the_stack(self):
        self.open()
        with self.assertRaisesRegex(Rejected, 'name the stack'):
            self.act('verify', kind='static_paper')
        with self.assertRaisesRegex(Rejected, 'Unknown code stack'):
            self.act('verify', stack='greenhouse', kind='static_paper')
        with self.assertRaisesRegex(Rejected, 'Unknown artifact revision'):
            self.act('verify', stack='player', revision='c1', kind='static_paper')
        self.act('planning_tick', day=3)

    def test_replacing_a_shared_reviewer_reopens_every_stack_they_covered(self):
        sc = tour()
        sc['stacks'][1]['requirements'][0]['seat'] = 'player-owner'
        self.open(sc)
        self.approve('player', 'playback', 'player-owner')
        self.approve('catalog', 'record', 'player-owner')
        self.act('replace_reviewer', seat='player-owner', expected_generation=1, new_reviewer_id='Noor Haddad', reason='Away this week')
        self.assertEqual({'blocked'}, {g['status'] for s in self.facts()['stacks'] for g in s['gates']})

    def test_a_project_that_began_with_one_stack_can_gain_another(self):
        self.open(shell())
        original = self.center.view()
        extra = tour()['stacks'][1]
        extra.pop('workstream')
        with self.assertRaisesRegex(Rejected, 'scope/seat unknown'):
            self.act('add_stack', definition=extra, reason='The catalog needs its own reviews')
        seats = [dict(id='catalog-owner', reviewer_id='Sam Okoro', generation=1)]
        for bad, message in ((dict(definition=dict(extra, id='main')), 'already exists'), (dict(definition=dict(extra, surprise=1)), 'unknown fields'), (dict(definition=dict(extra, title=' ')), 'blank'),
                             (dict(definition=extra, reviewers=[dict(seats[0], id='owner')]), 'seat already exists')):
            with self.subTest(message), self.assertRaisesRegex(Rejected, message):
                self.act('add_stack', **dict(dict(reviewers=seats, reason='x'), **bad))
        self.act('add_stack', definition=extra, reviewers=seats, reason='The catalog needs its own reviews')
        self.assertEqual(['main', 'catalog'], [s['id'] for s in self.center.view()['stacks']])
        now = self.center.view('main')
        self.assertEqual((original['scenario_digest'], original['launch_review']), (now['scenario_digest'], now['launch_review']))
        self.approve('catalog', 'record', 'catalog-owner')

    def test_records_written_before_stacks_existed_still_apply(self):
        self.open(shell())
        self.act('verify', kind='executable', scope='shell-roundtrip')
        journal = self.center.directory / 'events.jsonl'
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual('main', rows[1]['events'][0].pop('stack'))
        expected = self.center.view()
        journal.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        self.assertEqual(expected, Center(self.center.directory, create=False).view())

    def test_invalid_stacks_and_plans_are_refused_before_anything_is_written(self):
        cases = {
            'stacks: duplicate': lambda s: s['stacks'].append(s['stacks'][0]),
            'At least one stack': lambda s: s.update(stacks=[]),
            'Unknown top-level': lambda s: s.update(artifact=s['stacks'][0]['artifact']),
            'Stack player: unknown workstream': lambda s: s['stacks'][0].update(workstream='gift-shop'),
            'names an unknown stack': lambda s: s['planning']['tasks'][0].update(stack='gift-shop'),
            'stack_estimates names': lambda s: s['planning']['stack_estimates'].update({'gift-shop': {}}),
            'not both': lambda s: s['planning'].update(estimates=s['planning']['stack_estimates']['player']),
            'window names': lambda s: s['planning']['capacity']['window'].update(stacks=['gift-shop']),
            'cannot share an ID': lambda s: s['plans'][0].update(id='player'),
            'plans: duplicate': lambda s: s['plans'].append(s['plans'][0]),
            'needed_at': lambda s: s['planning']['stakeholders'][0].update(needed_at='Tuesday'),
        }
        for message, change in cases.items():
            sc = tour()
            change(sc)
            with self.subTest(message), self.assertRaisesRegex(Rejected, message):
                self.open(sc, 'bad')
            self.assertFalse((self.tmp / 'bad').exists())


class EndedStackTests(ProjectCase):
    def test_absorbed_stack_stops_asking_and_its_work_moves(self):
        self.open()
        self.act('record_merge', stack='player', pr='PLAY', provenance=seen())
        for bad, message in ((dict(outcome='failed'), 'Choose whether'), (dict(outcome='absorbed', absorbed_by='player/SHOW'), 'absorb itself'),
                             (dict(outcome='absorbed', absorbed_by='nowhere'), 'Nothing recorded'), (dict(outcome='closed', absorbed_by='signage'), 'Only absorbed'),
                             (dict(outcome='closed', reason=' '), 'Reason')):
            with self.subTest(message), self.assertRaisesRegex(Rejected, message):
                self.act('close_stack', stack='player', **dict(dict(reason='Replaced'), **bad))
        view = self.act('close_stack', stack='player', outcome='absorbed', absorbed_by='signage/S2', reason='The printed code opens the recording itself')
        player = self.facts()['stacks'][0]
        self.assertEqual(('absorbed', 'signage/S2', [], 'closed'), (player['state'], player['absorbed_by'], player['gates'], player['review_status']))
        self.assertFalse([h for h in view['planning_view']['heads_up'] if h['stack'] == 'player' or h['id'] == 'contract-exposure'])
        self.assertNotIn('player', view['planning_view']['forecast']['stacks'])
        finished = {i['ref']: i['status'] for i in view['merge_order']['finished']}
        self.assertEqual(('merged', 'absorbed'), (finished['player/PLAY'], finished['player/SHOW']))
        self.assertEqual([], view['merge_order']['problems'])
        self.assertEqual('catalog', self.center.view()['stack'], 'an ended stack is not the one shown first')
        with self.assertRaisesRegex(Rejected, 'reopen it first'):
            self.act('verify', stack='player', kind='static_paper')

    def test_reopening_restores_reviews_and_counts_as_new(self):
        self.open()
        self.approve('player', 'playback', 'player-owner')
        before = self.facts()['stacks'][0]['gates']
        self.act('close_stack', stack='player', outcome='closed', reason='Not wanted now')
        self.act('reopen_stack', stack='player', reason='Wanted after all')
        after = self.facts()['stacks'][0]['gates']
        self.assertEqual([g['status'] for g in before], [g['status'] for g in after])
        self.assertFalse({g['version'] for g in before} & {g['version'] for g in after})

    def test_every_stack_may_end(self):
        self.open()
        for stack in ('player', 'catalog'):
            view = self.act('close_stack', stack=stack, outcome='closed', reason='The garden chose printed guides')
        self.assertIsNone(view['planning_view']['forecast'])
        self.assertEqual('available', self.facts()['status'])


class WeekViewTests(ProjectCase):
    def test_stacks_and_the_outside_answer_show_separately(self):
        plan = self.open().view()['planning_view']
        self.assertEqual({'player', 'catalog'}, set(plan['forecast']['stacks']))
        self.assertEqual(['wording'], [d['id'] for d in plan['dependency_views']])
        self.assertLessEqual(len(plan['heads_up']), 4)
        self.assertGreater(plan['heads_total'], len(plan['heads_up']))
        self.assertEqual(('wording', 'Accessibility team'), (plan['slips'][0]['id'], plan['slips'][0]['holder']))

    def test_changing_an_interface_marks_only_the_work_that_used_it(self):
        sc = tour()
        sc['planning']['dependencies'][0]['consumed_revision'] = 'v2'
        self.open(sc)
        self.assertEqual([[], []], [s['changed_interfaces'] for s in self.facts()['stacks']])
        plan = self.act('update_contract', contract='stop-record', revision='v3', reason='Transcripts gained a language')['planning_view']
        self.assertEqual((['panel'], ['trial-walk'], ['codes']), tuple(
            plan['exposure'][k] for k in ('rework_exposed', 'downstream_waiting', 'unaffected')))
        player, catalog = self.facts()['stacks']
        self.assertEqual(([], 'v3'), (catalog['changed_interfaces'], player['changed_interfaces'][0]['current_revision']))
        with self.assertRaisesRegex(Rejected, 'current revision'):
            self.act('reconcile_contract', task='panel', contract='stop-record', revision='v2', reason='Checked')
        self.act('reconcile_contract', task='panel', contract='stop-record', revision='v3', reason='The panel ignores the language')
        self.assertEqual([], self.facts()['stacks'][0]['changed_interfaces'])

    def test_accelerated_forecast_needs_the_named_person_to_confirm(self):
        plan = self.open().view()['planning_view']
        forecast = plan['forecast']
        self.assertEqual(('ordinary', 'needs_confirmation', forecast['ordinary']),
                         (plan['working_mode'], forecast['condition']['status'], forecast['working']))
        self.assertIn('Robin Vale', forecast['condition']['text'])
        self.assertLess(forecast['accelerated']['code_complete'][1], forecast['ordinary']['code_complete'][1])
        catalog = forecast['stacks']['catalog']
        self.assertEqual(catalog['ordinary'], catalog['accelerated'], 'the block does not cover this stack')
        cap = self.center.state()['planning']['capacity']
        plan = self.act('capacity_confirm', owner=cap['owner'], offer_id=cap['offer_id'], window=cap['window'])['planning_view']
        self.assertEqual(plan['forecast']['accelerated'], plan['forecast']['working'])
        self.assertEqual(['wording'], [s['id'] for s in plan['slips']])
        plan = self.act('capacity_withdraw')['planning_view']
        self.assertEqual(('unavailable', 'ordinary'), (plan['forecast']['condition']['status'], plan['working_mode']))

    def test_a_missing_estimate_is_named_instead_of_looking_on_time(self):
        sc = tour()
        del sc['planning']['stack_estimates']['player']
        sc['planning']['stakeholders'] = []
        plan = self.open(sc).view()['planning_view']
        self.assertEqual((['player'], []), (plan['forecast']['unforecast_stacks'], plan['slips']))
        self.assertIn('some stacks have no estimates', plan['slip_basis'])
        plan = Center(self.tmp / 'plain', scenario=shell()).view()['planning_view']
        self.assertIn('no review estimates', plan['slip_basis'])

    def test_a_later_launch_is_not_hidden_behind_a_smaller_slip(self):
        sc = tour()
        sc['planning']['stack_estimates']['catalog']['launch_prep_days'] = 30
        slips = self.open(sc).view()['planning_view']['slips']
        self.assertEqual(('launch', True), (slips[0]['id'], slips[0]['certain']))

    def test_planning_that_could_not_be_shown_is_refused(self):
        self.open()
        for change in (lambda p: p.update(contracts={'stop-record': 2}), lambda p: p.update(contracts=[]), lambda p: p.update(day=10**400),
                       lambda p: p['stakeholders'][0].update(expected_by_label=6)):
            planning = self.center.state()['planning']
            change(planning)
            with self.assertRaises(Rejected):
                self.act('update_planning', planning=planning, reason='Odd values')
        planning = self.center.state()['planning']
        del planning['dependencies']
        self.assertEqual([], self.act('update_planning', planning=planning, reason='None left')['planning_view']['exposure']['consumers'])

    def test_older_planning_records_keep_working_under_the_newer_rules(self):
        self.open(shell())
        journal = self.center.directory / 'events.jsonl'
        row = json.loads(journal.read_text())
        planning = row['events'][0]['scenario']['planning']
        planning['contracts'] = dict(contract=7)
        planning['tasks'][0]['stack'] = 'ui'
        journal.write_text(json.dumps(row) + '\n')
        self.act('planning_tick', day=2.5)
        view = self.act('reconcile_contract', task='consumer', contract='contract', revision='7', reason='Still fits')
        self.assertEqual([], view['planning_view']['exposure']['consumers'])

    def test_an_answer_needs_content_and_clears_only_its_own_question(self):
        self.open()
        before = self.facts()
        with self.assertRaisesRegex(Rejected, 'not an answer'):
            self.act('record_answer', dependency='wording', answer=' ', provenance=seen())
        self.act('record_answer', dependency='wording', answer='Yes, unless a sound is named', provenance=seen())
        after = self.facts()
        dependency = after['dependencies'][0]
        self.assertEqual(('answered', 'Yes, unless a sound is named', 'Accessibility team'),
                         (dependency['status'], dependency['answer'], dependency['holder']))
        self.assertNotEqual(before['dependencies'][0]['version'], dependency['version'])
        self.assertEqual(before['stacks'], after['stacks'])
        with self.assertRaisesRegex(Rejected, 'already answered'):
            self.act('record_answer', dependency='wording', answer='No', provenance=seen())


class ServedCase(ProjectCase):
    """The invented project behind a real server."""

    def setUp(self):
        super().setUp()
        self.app = build_app(self.tmp / 'state', scenario=tour())
        self.center = Center(self.tmp / 'state', create=False)
        server = web.make_server(self.app.router, 0)
        server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = 'http://127.0.0.1:' + str(server.server_port)

    def json(self, path, body=None):
        request = Request(self.base + path, data=json.dumps(body).encode() if body else None, headers={'Content-Type': 'application/json'})
        try:
            with urlopen(request) as r:
                return r.status, json.load(r)
        except HTTPError as r:
            with r:
                return r.code, json.load(r)


class ProjectPageTests(ServedCase):
    def test_state_does_not_grow_with_history_and_history_comes_in_pages(self):
        size = len(json.dumps(self.json('/api/state')[1]))
        with Journal(self.center.directory).transaction(0) as tx:
            for _ in range(2000):
                tx.emit('cc_v2_reconstructed', decision_bindings={}, reason='Invented filler')
        self.assertLess(len(json.dumps(self.json('/api/state')[1])) - size, 100)
        page = self.json('/api/history?limit=500')[1]
        self.assertEqual((2001, 2001, 500), (page['total'], page['events'][0]['id'], len(page['events'])))
        ids = [e['id'] for e in page['events']]
        while page['before']:
            page = self.json('/api/history?limit=500&before=' + str(page['before']))[1]
            ids += [e['id'] for e in page['events']]
        self.assertEqual(list(range(2001, 0, -1)), ids)
        for bad in ('limit=0', 'limit=501', 'before=0', 'before=x'):
            self.assertEqual(400, self.json('/api/history?' + bad)[0], bad)

    def test_stack_selection_and_refusals_keep_the_chosen_stack(self):
        self.assertEqual('catalog', self.json('/api/state?stack=catalog')[1]['stack'])
        status, body = self.json('/api/state?stack=greenhouse')
        self.assertEqual((404, 'UNKNOWN_STACK'), (status, body['code']))
        command = dict(action='verify', payload=dict(stack='catalog', kind='nonsense'), expected_version=1)
        status, body = self.json('/api/action', command)
        self.assertEqual((409, 'catalog'), (status, body['state']['stack']))
        command['payload']['stack'] = ['catalog']
        self.assertEqual(409, self.json('/api/action', command)[0])
        self.assertEqual(digest(self.center.view('player')['artifacts']), digest(self.json('/api/state')[1]['artifacts']))


if __name__ == '__main__':
    unittest.main()
