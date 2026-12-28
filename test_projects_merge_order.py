"""Several owners' plans in one merge order, at the size of a real project, with invented work."""
import json
import random
import time
import unittest
from center import Rejected
from scenario import digest
from test_projects import ProjectCase, seen, tour


def item(name, *needs, status='planned', **more):
    return dict(id=name, title='Step ' + name, status=status, depends_on=list(needs), **more)


def plan(name, owner, *items, **more):
    return dict(id=name, title=name + ' plan', owner=owner, items=list(items), **more)


def large_plans():
    """Three owners with 40 items each. The first ten of each are merged, and later items cross between plans."""
    pick, plans = random.Random(7), []
    names = ['beds', 'paths', 'signs']
    for name, owner in zip(names, ('Ana Ruiz', 'Ben Holt', 'Cho Lin')):
        items = []
        for n in range(1, 41):
            needs = [str(n - 1)] if n % 5 != 1 else []
            if n > 10 and n % 4 == 0:
                needs.append(pick.choice(names) + '/' + str(pick.randrange(1, n)))
            status = 'merged' if n <= 10 else 'approved' if n <= 12 else 'open' if n <= 20 else 'planned'
            items.append(item(str(n), *needs, status=status, reviewer='Reviewer ' + str(n % 3)))
        plans.append(plan(name, owner, *items))
    return plans


class MergeOrderTests(ProjectCase):
    def setUp(self):
        super().setUp()
        sc = tour()
        sc.update(plans=[], merge_links=[])
        self.open(sc)

    def order(self, **parts):
        for p in parts.get('plans', ()):
            self.act('import_plan', plan=p, reason='Sent by its owner')
        return self.center.view()['merge_order']

    def row(self, ref):
        return next(i for i in self.center.view()['merge_order']['items'] if i['ref'] == ref)

    def test_three_plans_of_forty_become_one_order_that_respects_every_prerequisite(self):
        order = self.order(plans=large_plans())
        rows = [i for i in order['items'] if i['kind'] == 'plan']
        self.assertEqual((90, 30, []), (len(rows), len([i for i in order['finished'] if i['kind'] == 'plan']), order['problems']))
        place, merged = {i['ref']: i['position'] for i in order['items']}, {i['ref'] for i in order['finished']}
        for row in order['items']:
            for need in row['depends_on']:
                self.assertTrue(need in merged or place[need] < row['position'], (need, row['ref']))
            self.assertEqual(row['ready'], not row['waiting_on'])
            self.assertEqual([], [r for r in row['waiting_on'] if r in merged])
        owners = {o['owner']: o for o in order['owners']}
        self.assertEqual((30, 10), (owners['Ana Ruiz']['remaining'], owners['Ana Ruiz']['merged']))
        self.assertTrue(all(o['can_merge'] for name, o in owners.items() if name != 'Tour lead'))
        started = time.perf_counter()
        view = self.center.view()
        self.assertLess(time.perf_counter() - started, 1)
        self.assertEqual(order, view['merge_order'], 'the same records always give the same order')
        self.assertLess(len(json.dumps(view)), 200_000)

    def test_longest_chain_goes_first_and_names_what_it_holds_up(self):
        self.order(plans=[plan('beds', 'Ana', item('alone'), item('a'), item('b', 'a'), item('c', 'b'))])
        self.assertLess(self.row('beds/a')['position'], self.row('beds/alone')['position'])
        self.assertEqual((2, 1, 3), (self.row('beds/a')['unblocks'], self.row('beds/a')['wave'], self.row('beds/c')['wave']))

    def test_conflicting_plans_are_kept_and_reported_until_settled(self):
        order = self.order(plans=[plan('beds', 'Ana', item('a', 'paths/x'), item('b', 'a')), plan('paths', 'Ben', item('x', 'beds/a'), item('y'))])
        loop, = order['problems']
        self.assertEqual(('loop', {'beds/a', 'paths/x'}), (loop['kind'], set(loop['items'])))
        self.assertTrue(self.row('paths/y')['ready'])
        self.assertEqual((None, False), (self.row('beds/b')['wave'], self.row('beds/b')['ready']))
        self.assertIn('merge-order', [h['id'] for h in self.center.view()['planning_view']['heads_up']])
        self.assertEqual(1, len(self.facts()['merge_order']['problems']))
        self.order(plans=[plan('paths', 'Ben', item('x'), item('y'))])
        self.assertEqual([], self.center.view()['merge_order']['problems'])

    def test_two_separate_loops_are_both_named(self):
        order = self.order(plans=[plan('beds', 'Ana', item('a', 'b'), item('b', 'a'), item('c', 'd'), item('d', 'c'), item('e', 'a'))])
        self.assertEqual([{'beds/a', 'beds/b'}, {'beds/c', 'beds/d'}], [set(p['items']) for p in order['problems']])

    def test_unknown_or_dropped_prerequisites_are_never_treated_as_done(self):
        order = self.order(plans=[plan('beds', 'Ana', item('a', 'ghost'), item('b', 'gone'), item('gone', status='closed'),
                                       item('c', 'lost'), item('lost', status='absorbed'))])
        self.assertEqual({'beds/a', 'beds/b', 'beds/c'}, {i for p in order['problems'] for i in p['items']})
        self.assertFalse(any(self.row('beds/' + n)['ready'] for n in 'abc'))

    def test_absorbed_work_hands_its_dependents_to_the_replacement(self):
        self.order(plans=[plan('trial', 'Ana', item('t1'), item('t2', 't1')), plan('paths', 'Ben', item('x', 'trial/t1'), item('y', 'trial/t2'))])
        self.act('update_plan_items', plan='trial', items=['t1', 't2'], changes=dict(status='absorbed', absorbed_by='paths/x'), reason='Ben took it over')
        self.assertEqual(([], True), (self.row('paths/x')['waiting_on'], self.row('paths/x')['ready']), 'it does not wait for itself')
        self.assertEqual(['paths/x'], self.row('paths/y')['waiting_on'])
        self.act('close_stack', stack='catalog', outcome='absorbed', absorbed_by='paths', reason='Ben took this over too')
        self.act('order_items', before='catalog', after='player/PLAY', reason='The player reads the catalog')
        self.assertEqual({'paths/x', 'paths/y'}, set(self.row('player/PLAY')['waiting_on']))
        self.assertEqual([], self.center.view()['merge_order']['problems'])

    def test_a_replacement_keeps_its_own_order_and_ignores_its_dropped_items(self):
        self.act('order_items', before='catalog/FIELD', after='player/PLAY', reason='The player reads the catalog')
        self.act('close_stack', stack='catalog', outcome='absorbed', absorbed_by='player', reason='One stack is simpler')
        self.assertEqual([], self.center.view()['merge_order']['problems'])
        self.assertEqual(([], ['player/PLAY']), (self.row('player/PLAY')['waiting_on'], self.row('player/SHOW')['waiting_on']))
        self.order(plans=[plan('z', 'Ana', item('1', status='merged'), item('2', status='closed')), plan('w', 'Ben', item('x'))])
        order = self.act('order_items', before='z', after='w/x', reason='Agreed')['merge_order']
        self.assertEqual(([], True), (order['problems'], self.row('w/x')['ready']))

    def test_a_rule_about_absorbed_work_moves_to_its_replacement(self):
        self.order(plans=[plan('beds', 'Ana', item('a')), plan('paths', 'Ben', item('x'), item('y'))])
        self.act('order_items', before='beds/a', after='paths/x', reason='Agreed')
        self.act('update_plan_items', plan='paths', items=['x'], changes=dict(status='absorbed', absorbed_by='y'), reason='Combined')
        self.assertEqual(['beds/a'], self.row('paths/y')['waiting_on'])

    def test_a_merged_item_stays_merged_when_the_rest_of_its_stack_is_revised(self):
        self.act('record_merge', stack='player', pr='PLAY', provenance=seen())
        revised = self.center.state('player')['artifacts']['p1']
        revised['prs'][1]['patch'] = 'Synthetic patch summary: a smaller panel'
        self.act('reshape', stack='player', new_revision='p2', reason='Review feedback', artifact=revised, authorize_new_generation=True)
        self.assertEqual([], self.row('player/SHOW')['waiting_on'])
        self.assertEqual(1, self.center.view()['stacks'][0]['merged'])
        revised['prs'][0]['patch'] = 'Synthetic patch summary: two buttons'
        self.act('reshape', stack='player', new_revision='p3', reason='A new idea', artifact=revised, authorize_new_generation=True)
        self.assertEqual(['player/PLAY'], self.row('player/SHOW')['waiting_on'], 'changed content is new work')

    def test_a_very_long_chain_of_absorbed_work_is_followed(self):
        chain = lambda p, last: [item(str(n), status='absorbed', absorbed_by=str(n + 1) if n < 199 else last) for n in range(200)]
        plans = [plan('p' + str(p), 'Ana', *chain(p, 'p' + str(p + 1) + '/0')) for p in range(6)] + [plan('p6', 'Ana', item('0')), plan('q', 'Ben', item('x', 'p0/0'))]
        self.order(plans=plans)
        self.assertEqual(['p6/0'], self.row('q/x')['waiting_on'])

    def test_absorption_that_goes_in_a_circle_is_reported(self):
        order = self.order(plans=[plan('beds', 'Ana', item('a', status='absorbed', absorbed_by='b'), item('b', status='absorbed', absorbed_by='a'), item('c', 'a'))])
        self.assertIn('points back to itself', order['problems'][0]['text'])

    def test_order_rules_join_plans_and_can_be_removed(self):
        self.order(plans=[plan('beds', 'Ana', item('a')), plan('paths', 'Ben', item('x'))])
        for before, after, message in (('beds/a', 'beds/z', 'Nothing recorded'), ('beds/a', 'beds/a', 'two different')):
            with self.assertRaisesRegex(Rejected, message):
                self.act('order_items', before=before, after=after, reason='Agreed')
        self.act('order_items', before='beds/a', after='paths/x', reason='Agreed on Tuesday')
        self.assertEqual(['beds/a'], self.row('paths/x')['waiting_on'])
        with self.assertRaisesRegex(Rejected, 'already ordered'):
            self.act('order_items', before='beds/a', after='paths/x', reason='Again')
        self.act('unorder_items', before='beds/a', after='paths/x', reason='No longer needed')
        self.assertTrue(self.row('paths/x')['ready'])

    def test_approved_work_with_a_failing_build_is_not_ready_to_merge(self):
        self.order(plans=[plan('beds', 'Ana', item('a', status='approved', checks='failing'), item('b', status='approved'), item('c', status='open', reviewer='Cho'))])
        self.assertEqual([('fix_checks', 'Ana'), ('merge', 'Ana'), ('review', 'Cho')],
                         [(self.row('beds/' + n)['step'], self.row('beds/' + n)['person']) for n in 'abc'])
        self.assertEqual(1, next(o for o in self.center.view()['merge_order']['owners'] if o['owner'] == 'Ana')['can_merge'])
        facts = {i['ref']: i for i in self.facts()['merge_order']['next']}
        self.assertEqual('fix_checks', facts['beds/a']['step'])

    def test_a_stack_item_is_approved_only_when_every_review_covering_it_is(self):
        self.assertEqual(('review', 'Robin Vale'), (self.row('player/PLAY')['step'], self.row('player/PLAY')['person']))
        self.approve('player', 'playback', 'player-owner')
        self.assertEqual(['merge', 'review'], [self.row('player/' + n)['step'] for n in ('PLAY', 'SHOW')])

    def test_an_old_copy_of_a_plan_cannot_quietly_undo_a_merge(self):
        self.order(plans=[plan('beds', 'Ana', item('a', status='merged'), item('b'), as_of='2041-05-02T09:00:00Z')])
        before = digest(self.center.view())
        for change, message in ((dict(as_of='2041-05-01T09:00:00Z'), 'older'), (dict(as_of='2041-05-03T09:00:00Z'), 'no longer merged')):
            with self.subTest(message), self.assertRaisesRegex(Rejected, message):
                self.act('import_plan', plan=plan('beds', 'Ana', item('a'), item('b'), **change), reason='Sent again')
        self.assertEqual(before, digest(self.center.view()))
        self.act('import_plan', plan=plan('beds', 'Ana', item('a'), item('b')), accept_unmerged=True, reason='It was reverted')
        self.assertTrue(self.row('beds/a')['ready'])

    def test_stack_merges_count_and_bad_plans_are_refused(self):
        self.order(plans=[plan('beds', 'Ana', item('a', 'player/PLAY'))])
        self.act('record_merge', stack='player', pr='PLAY', provenance=seen())
        self.assertTrue(self.row('beds/a')['ready'])
        bad = [(plan('player', 'Ana', item('a')), 'cannot share'), (plan('p', ' ', item('a')), 'owner'), (plan('p', 'Ana', item('a'), item('a')), 'duplicate'),
               (plan('p', 'Ana', item('a', 'x/y/z')), 'container/item'), (plan('p', 'Ana', item('a', status='done')), 'status'),
               (plan('p', 'Ana', item('a', absorbed_by='b')), 'only an absorbed'), (plan('p', 'Ana', item('a', surprise=1)), 'unknown fields'), ([], 'plan')]
        for value, message in bad:
            with self.subTest(message), self.assertRaisesRegex(Rejected, message):
                self.act('import_plan', plan=value, reason='Sent')
        with self.assertRaisesRegex(Rejected, 'Name items'):
            self.act('update_plan_items', plan='beds', items=['z'], changes=dict(status='merged'), reason='Seen')


if __name__ == '__main__':
    unittest.main()
