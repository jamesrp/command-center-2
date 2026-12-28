"""Plan statuses filled from what a source reports, with invented pull requests."""
import copy
import unittest
from unittest import mock
import contracts
import project_facts
from center import Rejected
from pull_requests import Reported
from store import StoreError
from test_projects import ProjectCase, ServedCase, seen, tour
from test_projects_merge_order import item, plan

AT = '2025-05-02T09:00:00Z'
PROJECT = tour()['project']['id']


def review(person, state, revision='c1'):
    return dict(person=person, state=state, revision=None if state == 'requested' else revision, at=None)


def pr(number, state='open', project=PROJECT, at=AT, **facts):
    name = 'club/garden#' + str(number)
    facts = dict(dict(title='Step ' + str(number), state=state, author='ana', head='c1', reviewers=[], checks='passing'), **facts)
    value = dict(source='github', external_id=name, observed_at=at, kind='pull_request', facts=facts, subject=dict(project=project),
                 link=dict(label=name, url='https://github.com/club/garden/pull/' + str(number)))
    return contracts.observation(dict(value, version=contracts.content_version(value)))


def attempt(number, status, at=AT, **facts):
    facts = dict(dict(pull_request='club/garden#' + str(number), attempt=at, status=status, head='c1'), **facts)
    return contracts.observation(dict(source='merger', external_id=facts['pull_request'] + '@' + at, version=status, observed_at=at,
                                      kind='merge_attempt', facts=facts, subject=dict(project=PROJECT), link=None))


def linked(name, number, *needs, **more):
    return item(name, *needs, pull_request='club/garden#' + str(number), **more)


class PlanStatusTests(ProjectCase):
    def setUp(self):
        super().setUp()
        sc = tour()
        sc.update(plans=[], merge_links=[])
        self.open(sc)

    def order(self, items=None, *observations):
        if items is not None:
            self.act('import_plan', plan=plan('beds', 'Ana Ruiz', *items), reason='Sent by its owner', accept_unmerged=True)
        self.center.reported = Reported(observations)
        return self.center.view()['merge_order']

    def one(self, observation, *more, **typed):
        order = self.order([linked('1', 1, **typed)], observation, *more)
        return next(i for i in order['items'] + order['finished'] if i['ref'] == 'beds/1'), [d['text'] for d in order['disagreements']]

    def test_a_reported_merge_lets_the_next_item_go_without_anyone_typing_it(self):
        items = [linked('1', 1, status='open'), linked('2', 2, '1'), item('3', '2')]
        before = {i['ref']: i['waiting_on'] for i in self.order(items)['items']}
        self.assertEqual(['beds/1'], before['beds/2'])
        order = self.order(None, pr(1, 'merged'), pr(2, reviewers=[review('Lee', 'approved')]))
        self.assertIn('beds/1', [i['ref'] for i in order['finished']])
        row = next(i for i in order['items'] if i['ref'] == 'beds/2')
        self.assertEqual(('approved', 'passing', 'merge', True, 'github', []),
                         (row['status'], row['checks'], row['step'], row['ready'], row['source'], order['disagreements']))
        self.assertEqual('planned', self.center.state()['plans']['beds']['items'][1]['status'])

    def test_an_address_also_names_a_pull_request_and_an_explicit_name_outranks_it(self):
        for url in ('https://github.com/club/garden/pull/1', 'https://GitHub.com/Club/garden/pull/1/files?w=1#top'):
            self.assertEqual('merged', self.order([item('1', url=url)], pr(1, 'merged'))['finished'][-1]['status'], url)
        other = item('1', url='https://github.com/club/garden/pull/1', pull_request='club/garden#9')
        for case in (other, item('1', url='https://github.com/club/garden/pull/11'), item('1')):
            row = next(i for i in self.order([case], pr(1, 'merged'))['items'] if i['ref'] == 'beds/1')
            self.assertEqual(('planned', None), (row['status'], row['source']))

    def test_what_the_source_says_becomes_the_next_step(self):
        lee = [review('Lee', 'approved')]
        cases = [
            (dict(reviewers=[review('Lee', 'requested'), review('Kim', 'requested')]), 'review', ['Lee', 'Kim'], None),
            (dict(reviewers=[*lee, review('Kim', 'requested')]), 'review', ['Kim'], None),
            (dict(reviewers=[review('Lee', 'requested'), *lee]), 'review', ['Lee'], None),
            (dict(reviewers=[]), 'review', [], None),
            (dict(reviewers=lee), 'merge', ['Ana Ruiz'], None),
            (dict(reviewers=[review('Lee', 'approved', 'c0')]), 'merge', ['Ana Ruiz'], None),
            (dict(reviewers=[review('Lee', 'changes_requested')]), 'fix', ['Ana Ruiz'], 'Lee asked for changes'),
            (dict(reviewers=[review('Lee', 'changes_requested', 'c0')]), 'fix', ['Ana Ruiz'], 'Lee asked for changes'),
            (dict(reviewers=[*lee, review('Lee', 'commented')]), 'merge', ['Ana Ruiz'], None),
            (dict(reviewers=lee, checks='failing', failing_checks=['build']), 'fix_checks', ['Ana Ruiz'], 'checks are failing: build'),
            (dict(reviewers=lee, mergeable=False), 'fix', ['Ana Ruiz'], 'it has merge conflicts'),
            (dict(reviewers=lee, draft=True), 'write', ['Ana Ruiz'], None),
            (dict(reviewers=lee, auto_merge=True), 'merging', [], None),
            (dict(auto_merge=True, reviewers=[review('Lee', 'requested')]), 'review', ['Lee'], None),
        ]
        for facts, step, people, blocker in cases:
            row, _ = self.one(pr(1, **facts))
            self.assertEqual((step, people, blocker), (row['step'], row['people'], row['blocker']), facts)

    def test_a_failed_merge_attempt_is_something_to_fix_until_the_code_changes(self):
        ready = dict(reviewers=[review('Lee', 'approved')])
        failed = attempt(1, 'failed', cause='checks', failing_checks=['build'])
        row, _ = self.one(pr(1, **ready), failed)
        self.assertEqual(('fix', 'the last merge attempt failed on build', 'approved'), (row['step'], row['blocker'], row['status']))
        self.assertEqual('merge', self.one(pr(1, **dict(ready, head='c2')), failed)[0]['step'])
        self.assertEqual('merging', self.one(pr(1, **ready), attempt(1, 'running', '2025-05-02T10:00:00Z'), failed)[0]['step'])
        row, _ = self.one(pr(1, auto_merge=True, **ready), attempt(1, 'cancelled'))
        self.assertEqual(('merge', 'the last merge attempt was cancelled'), (row['step'], row['note']))

    def test_a_base_whose_pull_request_has_ended_blocks_the_item(self):
        ready = dict(reviewers=[review('Lee', 'approved')], branch='two', base='one')
        order = self.order([linked('b', 2)], pr(1, state='merged', branch='one', base='main'), pr(2, **ready))
        row = order['items'][[i['container'] for i in order['items']].index('beds')]
        self.assertEqual('fix', row['step'])
        self.assertIn('still the branch of #1 “Step 1”, which has merged', row['blocker'])

    def test_a_failure_before_the_approval_is_a_note(self):
        late = dict(review('Lee', 'approved'), at='2025-05-02T10:00:00Z')
        order = self.order([linked('a', 1)], pr(1, reviewers=[late]), attempt(1, 'failed', cause='other', finished_at=AT))
        row = order['items'][[i['container'] for i in order['items']].index('beds')]
        self.assertEqual(('merge', None), (row['step'], row['blocker']))
        self.assertIn('lacked an approval', row['note'])

    def test_a_merge_reported_by_the_merge_system_counts_even_if_the_pull_request_looks_unmerged(self):
        for observed in (pr(1, 'closed'), pr(1, auto_merge=True)):
            row, told = self.one(observed, attempt(1, 'merged', '2025-05-02T10:00:00Z'), status='approved')
            self.assertEqual(('merged', []), (row['status'], told))
        self.assertEqual('open', self.one(pr(1, head='c2'), attempt(1, 'merged'))[0]['status'])

    def test_a_draft_or_unfinished_checks_never_say_merge(self):
        row, told = self.one(pr(1, draft=True, reviewers=None), status='approved')
        self.assertEqual(('write', True), (row['step'], 'as a draft' in told[0]))
        row, _ = self.one(pr(1, checks='pending', reviewers=[review('Lee', 'approved')]))
        self.assertEqual(('merge', 0), (row['step'], self.center.view()['merge_order']['owners'][-1]['can_merge']))

    def test_what_else_is_worth_knowing_stays_visible(self):
        row, _ = self.one(pr(1, checks='failing', reviewers=[review('Kim', 'requested')]))
        self.assertEqual(('fix_checks', 'also waiting for a review from Kim'), (row['step'], row['note']))
        order = self.order([linked('1', 1), linked('2', 2, '1')], pr(1), pr(2, auto_merge=True, reviewers=[review('Lee', 'approved')]))
        self.assertIn('it should wait for beds/1', next(i for i in order['items'] if i['ref'] == 'beds/2')['note'])

    def test_a_version_does_not_repeat_when_a_rule_or_a_replacement_brings_an_earlier_state_back(self):
        def versions(items, *states):
            self.order(items)
            for since, state in enumerate(states):
                order = self.order(None, dict(pr(1, state), since=str(since)))
                yield next(i for i in order['items'] if i['ref'] == 'beds/2')['version']
        self.order([item('1'), item('2')])
        self.act('order_items', before='beds/1', after='beds/2', reason='Invented')
        self.assertEqual(3, len(set(versions([linked('1', 1), item('2')], 'merged', 'open', 'merged'))))
        self.act('unorder_items', before='beds/1', after='beds/2', reason='Invented')
        replaced = [linked('1', 1), item('2', '3'), item('3', status='absorbed', absorbed_by='1')]
        self.assertEqual(3, len(set(versions(replaced, 'merged', 'open', 'merged'))))
        self.order([item('1'), item('2')])
        row = lambda: next(i['version'] for i in self.order()['items'] if i['ref'] == 'beds/2')
        before = row()
        self.act('order_items', before='beds/1', after='beds/2', reason='Invented')
        self.act('unorder_items', before='beds/1', after='beds/2', reason='Invented')
        self.assertNotEqual(before, row())

    def test_a_typed_status_that_cannot_be_right_is_shown_and_never_replaced(self):
        cases = [
            ('merged', pr(1), 'open', 'still open'), ('absorbed', pr(1), 'absorbed', 'still open'), ('closed', pr(1), 'closed', 'still open'),
            ('absorbed', pr(1, 'merged'), 'merged', 'was merged'), ('closed', pr(1, 'merged'), 'merged', 'was merged'),
            ('merged', pr(1, 'closed'), 'merged', 'without merging'), ('open', pr(1, 'closed'), 'closed', 'without merging'),
            ('approved', pr(1), 'open', 'does not show it as approved'),
        ]
        for typed, observed, used, text in cases:
            row, told = self.one(observed, status=typed)
            self.assertEqual((used, typed, 1), (row['status'], row['recorded']['status'], len(told)), (typed, observed['facts']['state']))
            self.assertIn(text, told[0])
            self.assertIn('treated as ' + used, told[0])
            self.assertEqual(typed, self.center.state()['plans']['beds']['items'][0]['status'])
            reported = self.center.view()['merge_order']['disagreements'][0]['reported']
            self.act('update_plan_items', plan='beds', items=['1'], changes=dict(status=reported), reason='Reported')
            self.assertEqual([], self.center.view()['merge_order']['disagreements'])

    def test_progress_and_facts_the_source_leaves_out_are_not_disagreements(self):
        for typed, observed, used in [('planned', pr(1), 'open'), ('open', pr(1, 'merged'), 'merged'), ('absorbed', pr(1, 'closed'), 'absorbed'),
                                      ('approved', pr(1, reviewers=None, checks=None), 'approved')]:
            row, told = self.one(observed, status=typed, checks='pending', reviewer='Robin Vale')
            self.assertEqual((used, []), (row['status'], told), typed)
        self.assertEqual(('pending', ['Robin Vale']), (row['checks'], row['reviewers']))

    def test_absorbed_work_keeps_its_replacement_while_its_pull_request_is_open(self):
        items = [linked('1', 1, status='absorbed', absorbed_by='2'), linked('2', 2), item('3', '1')]
        order = self.order(items, pr(1), pr(2))
        self.assertEqual((['beds/2'], 1), (next(i for i in order['items'] if i['ref'] == 'beds/3')['waiting_on'], len(order['disagreements'])))

    def test_a_link_is_for_one_item_and_survives_a_new_copy_of_the_plan(self):
        self.order([item('1'), item('2')])
        link = lambda *items: self.act('update_plan_items', plan='beds', items=list(items), changes=dict(pull_request='club/garden#1'), reason='Opened')
        self.assertRaises(Rejected, link, '1', '2')
        link('1')
        known = lambda: [i.get('pull_request') for i in self.center.state()['plans']['beds']['items']]
        self.order([item('1', status='open'), item('2')])
        self.assertEqual(['club/garden#1', None], known())
        self.order([item('1', url='https://tickets.example/7'), item('2')])
        self.assertEqual(['club/garden#1', None], known())
        self.order([item('1', pull_request=None), item('2', pull_request='club/garden#2')])
        self.assertEqual([None, 'club/garden#2'], known())

    def test_project_facts_carry_the_source_and_leave_gate_versions_alone(self):
        self.order([linked('1', 1)])
        configured = dict(id=PROJECT, journal_dir=self.center.directory)
        plain, filled = project_facts.read(configured), project_facts.read(configured, [pr(1, reviewers=[review('Lee', 'approved')])])
        versions = lambda f: [g['version'] for s in f['stacks'] for g in s['gates']] + [d['version'] for d in f['dependencies']]
        self.assertEqual(versions(plain), versions(filled))
        row = next(i for i in filled['merge_order']['next'] if i['ref'] == 'beds/1')
        self.assertEqual(('merge', 'github', 'club/garden#1', ['Ana Ruiz']), (row['step'], row['source'], row['pull_request'], row['people']))
        self.assertTrue(row['observed_at'].startswith('2025-05-02T09:00:00'))

    def test_project_facts_show_what_each_gate_covers_and_the_results_that_count(self):
        gate = lambda: next(g for s in self.facts()['stacks'] if s['id'] == 'catalog' for g in s['gates'])
        first = gate()
        self.assertEqual([], first['evidence'])
        self.assertEqual({'id', 'title', 'intent', 'patch', 'prerequisites', 'after_merge', 'intermediate_expectation',
                          'pull_request', 'url'}, set(first['changes'][0]))
        self.approve('catalog', first['scope'], first['seat'])
        self.assertEqual((1, None), (len(gate()['evidence']), gate()['evidence'][0]['observed_at']))
        self.assertTrue(gate()['evidence'][0]['summary'] and self.facts()['objective'])

    def test_open_pull_requests_that_nothing_names_are_listed(self):
        items = [linked('1', 1), item('2', url='https://github.com/club/garden/pull/2/files'), linked('3', 3, status='absorbed')]
        order = self.order(items, *(pr(n, title='Step ' + str(n)) for n in (1, 2, 3, 10, 4)), pr(6, 'merged'), pr(7, 'closed'), pr(8), attempt(8, 'merged'))
        self.assertEqual([('club/garden#4', 'Step 4', 'ana'), ('club/garden#10', 'Step 10', 'ana')],
                         [(r['pull_request'], r['title'], r['author']) for r in order['uncovered']])
        self.assertEqual([], self.order()['uncovered'])

    def test_a_planned_pull_request_is_covered_however_it_is_named(self):
        address = 'https://github.com/club/garden/pull/1'
        no_link, other = dict(pr(1), link=None), dict(pr(1), external_id='garden-1', source='notes')
        listed = lambda entry, *rows: [r['pull_request'] for r in self.order([entry], *rows)['uncovered']]
        for entry in (item('1', url=address), item('1', pull_request=address), item('1', pull_request='Club/Garden#1')):
            for rows in ([no_link], [pr(1), other], [other]):
                with self.subTest(entry=entry, rows=[r['external_id'] for r in rows]):
                    self.assertEqual([], listed(entry, *rows))
        self.assertEqual(['club/garden#1'], listed(item('1', url='https://git.example.test/club/garden/pull/1'), pr(1)))
        self.assertEqual(['club/garden#1'], listed(item('1', pull_request='club/garden#2', url=address), pr(1)))


class StackStatusTests(ProjectCase):
    """Pull requests in a code stack also take their status from the source."""

    def setUp(self):
        super().setUp()
        self.open()
        self.ids = [p['id'] for p in self.center.view('player')['scenario']['artifact']['prs']]

    def link(self, container='player', **links):
        return self.act('link_pull_requests', container=container, links=links, reason='Opened')

    def seen(self, *observations):
        self.center.reported = Reported(observations)
        return self.center.view('player')

    def rows(self, view):
        order = view['merge_order']
        return {i['ref']: i for i in order['items'] + order['finished']}

    def test_reported_merges_release_what_waits_for_the_stack(self):
        self.link(**{x: 'club/garden#' + str(n) for n, x in enumerate(self.ids)})
        self.act('import_plan', plan=plan('beds', 'Ana Ruiz', item('1', 'player/' + self.ids[-1])), reason='Sent by its owner')
        self.assertFalse(self.rows(self.seen())['beds/1']['ready'])
        view = self.seen(*(pr(n, 'merged') for n in range(len(self.ids))))
        self.assertTrue(self.rows(view)['beds/1']['ready'])
        summary = next(s for s in view['stacks'] if s['id'] == 'player')
        self.assertEqual(('merged', len(self.ids), 'blocked'), (summary['code_status'], summary['merged'], summary['review_status']))
        self.assertIn('merge observations are incomplete', view['launch_review']['reasons'][0])
        self.assertEqual({}, self.center.state('player')['merges'])

    def test_an_approved_pull_request_says_merge_and_that_launch_review_still_waits(self):
        self.link(**{self.ids[0]: 'https://github.com/club/garden/pull/1/files'})
        view = self.seen(pr(1, reviewers=[review('Lee', 'approved')]))
        row = self.rows(view)['player/' + self.ids[0]]
        self.assertEqual(('approved', 'merge', 'club/garden#1', []), (row['status'], row['step'], row['pull_request'], view['merge_order']['disagreements']))
        self.assertIn('launch review still waits for', row['note'])
        self.assertEqual(['Kim'], self.rows(self.seen(pr(1, reviewers=[review('Kim', 'requested')])))['player/' + self.ids[0]]['people'])

    def test_a_merge_recorded_here_that_the_source_denies_is_shown(self):
        self.link(**{self.ids[0]: 'club/garden#1'})
        self.act('record_merge', stack='player', pr=self.ids[0], provenance=seen())
        view = self.seen(pr(1))
        found = view['merge_order']['disagreements'][0]
        self.assertEqual(('stack', 'open'), (found['kind'], self.rows(view)['player/' + self.ids[0]]['status']))
        self.assertTrue(found['text'].startswith('This project says merged'))

    def test_linking_changes_no_digest_approval_or_gate_and_a_new_revision_can_name_another(self):
        gate = self.center.view('catalog')['launch_review']['gates'][0]
        self.approve('catalog', gate['scope'], gate['seat'])
        before = self.center.view('catalog')
        first = before['scenario']['artifact']['prs'][0]['id']
        self.link('catalog', **{first: 'club/garden#1'})
        after = self.center.view('catalog')
        self.assertEqual(before['launch_review'], after['launch_review'])
        artifact = copy.deepcopy(after['artifacts'][after['current_revision']])
        self.act('reshape', stack='catalog', revision=after['current_revision'], new_revision='c8', reason='Split', authorize_new_generation=True)
        self.assertEqual('club/garden#1', self.rows(self.seen())['catalog/' + first]['pull_request'])
        artifact['prs'][0]['pull_request'] = 'club/garden#2'
        self.act('reshape', stack='catalog', revision='c8', new_revision='c9', artifact=artifact, reason='Reopened', authorize_new_generation=True)
        self.assertEqual('club/garden#2', self.rows(self.seen())['catalog/' + first]['pull_request'])

    def placed(self, number, item=0, stack='player', **facts):
        title = self.center.view(stack)['scenario']['artifact']['prs'][item]['title'] if type(item) is int else item
        return dict(pr(number, title=title, **facts), subject=contracts.subject(dict(project=PROJECT, stack=stack)))

    def player(self, *observations):
        rows = self.rows(self.seen(*observations))
        return [rows['player/' + x] for x in self.ids]

    def test_a_pull_request_in_the_stack_with_the_items_title_is_linked_by_itself(self):
        journal = len(self.center.journal.read()['events'])
        ready = [review('Lee', 'approved')]
        first = self.player(self.placed(1, reviewers=ready))[0]
        self.assertEqual(('club/garden#1', 'approved', 'merge', True, True, False),
                         tuple(first[k] for k in ('pull_request', 'status', 'step', 'ready', 'matched', 'unknown')))
        self.assertEqual([], self.center.view('player')['merge_order']['uncovered'])
        self.assertEqual('merged', self.player(self.placed(1, state='merged'))[0]['status'])
        self.assertEqual(journal, len(self.center.journal.read()['events']))
        spaced = '  ' + first['title'].upper().replace(' ', '  ')
        self.assertTrue(self.player(self.placed(1, spaced))[0]['matched'])
        closed = self.player(self.placed(1, state='closed'))[0]
        self.assertEqual((None, True, 'open'), (closed['pull_request'], closed['unknown'], closed['status']))
        replaced = self.player(self.placed(1, state='closed'), self.placed(2))[0]
        self.assertEqual('club/garden#2', replaced['pull_request'])
        gate = self.center.view('player', gate_contents=True)['stacks']
        self.assertIn('club/garden#2', [p['pull_request'] for s in gate for p in s['pull_requests']])

    def test_facts_name_the_pull_requests_that_must_wait_and_what_comes_first(self):
        two = self.placed(2, item=1)
        configured = dict(id=PROJECT, journal_dir=self.center.directory)
        read = lambda *rows: project_facts.read(configured, rows)['merge_order']
        first, second = self.player(two)[:2]
        held = {h['pull_request']: h for h in read(two)['held']}
        self.assertEqual({'club/garden#2'}, set(held))
        row = held['club/garden#2']
        self.assertEqual((second['ref'], second['version'], False, len(second['waiting_on'])), tuple(row[k] for k in ('ref', 'version', 'unsettled', 'waits_for')))
        self.assertIn(dict(ref=first['ref'], title=first['title'], unknown=True), row['waiting_on'])
        self.assertFalse({h['ref'] for h in read(two)['held']} & {n['ref'] for n in read(two)['next']})

    def test_anything_less_than_certain_is_not_linked_and_says_that_it_is_not_known(self):
        title = self.center.view('player')['scenario']['artifact']['prs'][0]['title']
        elsewhere = pr(1, title=title)
        cases = dict(two=[self.placed(1), self.placed(2)], similar=[self.placed(1, title + ' again')], other_stack=[self.placed(1, title, stack='catalog')], no_stack=[elsewhere])
        for name, rows in cases.items():
            with self.subTest(name):
                first = self.player(*rows)[0]
                self.assertEqual((None, False), (first['pull_request'], first['matched']))
                if name != 'other_stack':  # Nothing is reported about this stack, so what is recorded here stands.
                    self.assertEqual((True, 'link', []), (first['unknown'], first['step'], first['people']))
        self.assertFalse(any(i['unknown'] for i in self.player()))

    def test_what_a_person_linked_or_unlinked_counts_for_more_than_a_title(self):
        one, two = self.ids[:2]
        self.link(**{two: 'club/garden#1'})
        rows = self.player(self.placed(1))
        self.assertEqual([None, 'club/garden#1'], [r['pull_request'] for r in rows[:2]])
        self.link(**{two: None, one: None})
        rows = self.player(self.placed(1))
        self.assertEqual([(None, True)] * 2, [(r['pull_request'], r['unknown']) for r in rows[:2]])

    def test_work_that_changed_after_its_matched_pull_request_merged_is_not_merged(self):
        merged = self.placed(1, state='merged')
        view = self.seen(merged)
        artifact = copy.deepcopy(view['artifacts'][view['current_revision']])
        artifact['prs'][0]['patch'] = 'Invented work after the merge'
        self.act('reshape', stack='player', revision=view['current_revision'], new_revision='p8', artifact=artifact, reason='Changed', authorize_new_generation=True)
        first = self.player(merged)[0]
        self.assertEqual((None, True), (first['pull_request'], first['unknown']))

    def test_a_split_gives_the_old_title_no_pull_request_and_late_news_of_a_merge_does_not_cover_changed_work(self):
        view = self.seen()
        original = copy.deepcopy(view['artifacts'][view['current_revision']])
        title = original['prs'][0]['title']
        def revise(new, change):
            artifact = copy.deepcopy(original)
            change(artifact['prs'][0], artifact)
            self.act('reshape', stack='player', revision=self.center.view('player')['current_revision'], new_revision=new, artifact=artifact, reason='Changed', authorize_new_generation=True)
        revise('p8', lambda first, artifact: first.update(patch='Invented work while it is open'))
        self.assertEqual('club/garden#1', self.player(self.placed(1))[0]['pull_request'])
        self.assertEqual((None, True), tuple(self.player(self.placed(1, state='merged'))[0][k] for k in ('pull_request', 'unknown')))
        def swap(first, artifact):
            second = artifact['prs'][1]
            first['title'], second['title'] = title + ': table only', title
        revise('p9', swap)
        for state in ('open', 'merged'):
            rows = self.player(self.placed(1, title, state=state))
            self.assertEqual([(None, True)] * 2, [(r['pull_request'], r['unknown']) for r in rows[:2]], state)

    def test_one_pull_request_under_two_names_or_in_two_stacks_fills_one_item_at_most(self):
        one, two = self.ids[:2]
        title = self.center.view('player')['scenario']['artifact']['prs'][0]['title']
        other = dict(self.placed(1, title), external_id='garden-1', source='notes')
        self.link(**{two: 'garden-1'})
        self.assertEqual([None, 'garden-1'], [r['pull_request'] for r in self.player(self.placed(1, title), other)[:2]])
        self.link(**{two: None})
        self.assertTrue(self.player(self.placed(1, title), other)[0]['matched'])
        elsewhere = dict(other, subject=contracts.subject(dict(project=PROJECT, stack='catalog')))
        self.assertFalse(self.player(self.placed(1, title), elsewhere)[0]['matched'])

    def test_changed_work_does_not_count_as_merged_through_its_old_pull_request(self):
        one = self.ids[0]
        self.link(**{one: 'club/garden#1'})
        self.act('import_plan', plan=plan('beds', 'Ana Ruiz', item('1', 'player/' + one)), reason='Sent by its owner')
        view = self.seen(pr(1))
        artifact = copy.deepcopy(view['artifacts'][view['current_revision']])
        change = lambda new, **more: self.act('reshape', stack='player', revision=self.center.view('player')['current_revision'], new_revision=new,
                                              reason='Changed', authorize_new_generation=True, **more)
        artifact['prs'][0]['patch'] = 'An invented edit while it is open'
        change('p8', artifact=artifact)
        self.assertEqual('club/garden#1', self.rows(self.seen(pr(1, 'merged')))['player/' + one]['pull_request'])
        change('p9')
        self.assertEqual('merged', self.rows(self.seen(pr(1, 'merged')))['player/' + one]['status'])
        artifact['prs'][0]['patch'] = 'More invented work after the merge'
        change('p10', artifact=artifact)
        rows = self.rows(self.seen(pr(1, 'merged')))
        self.assertEqual((None, False), (rows['player/' + one]['pull_request'], rows['beds/1']['ready']))

    def test_a_link_outlasts_a_plain_revision_even_if_the_content_names_another(self):
        one, view = self.ids[0], self.center.view('player')
        artifact = copy.deepcopy(view['artifacts'][view['current_revision']])
        artifact['prs'][0]['pull_request'] = 'club/garden#1'
        self.act('reshape', stack='player', new_revision='p8', reason='Named', artifact=artifact)
        self.act('record_merge', stack='player', pr=one, provenance=seen())
        self.link(**{one: 'club/garden#2'})
        self.act('reshape', stack='player', new_revision='p9', reason='Copied', authorize_new_generation=True)
        row = lambda: self.rows(self.seen())['player/' + one]
        self.assertEqual(('club/garden#2', 'merged'), (row()['pull_request'], row()['status']))
        artifact['prs'][0]['pull_request'] = 'club/garden#3'
        self.act('reshape', stack='player', new_revision='p10', reason='Reopened as another', artifact=artifact, authorize_new_generation=True)
        self.assertEqual(('club/garden#3', 'open'), (row()['pull_request'], row()['status']))
        self.link(**{one: None})
        self.assertIsNone(row()['pull_request'])

    def test_one_pull_request_is_linked_once_in_a_stack_or_plan_however_it_is_written(self):
        one, two = self.ids[:2]
        self.link(**{one: 'club/garden#1'})
        for links in ({two: 'https://github.com/Club/garden/pull/1/files'}, {two: 'a/b#1', one: 'https://github.com/a/b/pull/1'}):
            self.assertRaisesRegex(Rejected, 'belongs to one item', self.link, **links)
        self.link(**{one: 'club/garden#2', two: 'club/garden#1'})
        self.act('import_plan', plan=plan('beds', 'Ana Ruiz', item('1', url='https://github.com/club/garden/pull/1')), reason='Sent by its owner')
        self.link('beds', **{'1': None})
        self.assertIsNone(self.rows(self.seen(pr(1, 'merged')))['beds/1']['source'])

    def test_links_are_checked_and_work_for_plans_too(self):
        one = self.ids[0]
        for container, links in (('nowhere', {one: 'a/b#1'}), ('player', {}), ('player', {'nope': 'a/b#1'}), ('player', {one: ' '}),
                                 ('player', {one: 7}), ('player', dict(zip(self.ids, ('a/b#1', 'A/b#1'))))):
            self.assertRaises(Rejected, self.act, 'link_pull_requests', container=container, links=links, reason='Opened')
        self.link('signage', S2='club/garden#2', S3='club/garden#3')
        rows = self.rows(self.seen(pr(3, 'merged')))
        self.assertEqual(('club/garden#2', 'merged'), (rows['signage/S2']['pull_request'], rows['signage/S3']['status']))
        self.link('signage', S3=None)
        self.assertIsNone(self.rows(self.seen(pr(3, 'merged')))['signage/S3']['source'])

    def test_project_facts_hold_what_each_pull_request_in_a_stack_says(self):
        self.link(**{self.ids[0]: 'club/garden#1'})
        row = next(s for s in self.facts()['stacks'] if s['id'] == 'player')['pull_requests'][0]
        self.assertEqual((self.ids[0], 'club/garden#1'), (row['id'], row['pull_request']))
        self.assertTrue(row['intent'] and row['patch'])


class PlanStatusPageTests(ServedCase):
    def setUp(self):
        super().setUp()
        self.act('import_plan', plan=plan('beds', 'Ana Ruiz', linked('1', 1), linked('2', 2, '1')), reason='Sent by its owner')
        self.app.store.record_refresh('github', [pr(1, 'merged')])

    def test_the_page_and_project_facts_agree_and_a_command_answers_with_the_same_statuses(self):
        state = self.json('/api/state')[1]
        order = state['merge_order']
        self.assertIn('beds/1', [i['ref'] for i in order['finished']])
        self.assertEqual([('github', 1, None)], [(r['name'], r['items'], r['error']) for r in order['reads']])
        self.assertIn('beds/2', [i['ref'] for i in self.app.project_facts(PROJECT)['merge_order']['next']])
        body = dict(action='update_plan_items', expected_version=state['version'],
                    payload=dict(stack=state['stack'], plan='beds', items=['2'], changes=dict(status='open'), reason='Opened'))
        self.assertIn('beds/1', [i['ref'] for i in self.json('/api/action', body)[1]['state']['merge_order']['finished']])

    def test_the_marker_changes_with_the_news_and_not_with_each_read(self):
        first = self.json('/api/state')[1]
        self.app.store.record_refresh('github', [pr(1, 'merged', at='2025-05-02T10:00:00Z')])
        self.assertEqual(first['reported'], self.json('/api/state')[1]['reported'])
        self.app.store.record_refresh('github', [pr(1, 'closed', at='2025-05-02T11:00:00Z')])
        self.assertNotEqual(first['reported'], self.json('/api/state')[1]['reported'])

    def test_a_row_that_returns_to_an_earlier_state_is_news_again(self):
        def version(hour, checks):
            self.app.store.record_refresh('github', [pr(1, 'merged'), pr(2, checks=checks, at='2025-05-02T' + hour + ':00:00Z')])
            return next(i['version'] for i in self.app.project_facts(PROJECT)['merge_order']['next'] if i['ref'] == 'beds/2')
        seen = [version('10', 'failing'), version('11', 'failing'), version('12', 'passing'), version('13', 'failing')]
        self.assertEqual((seen[0], 3), (seen[1], len(set(seen))))
        self.act('update_plan_items', plan='beds', items=['1'], changes=dict(owner='Cho Lin'), reason='Handed over')
        problems = lambda: self.app.project_facts(PROJECT)['merge_order']['problems_version']
        self.act('order_items', before='beds/2', after='beds/1', reason='Invented')
        clear = problems()
        self.act('import_plan', plan=plan('paths', 'Ben Holt', item('1', '2'), item('2', '1')), reason='Sent by its owner')
        loop = problems()
        self.act('update_plan_items', plan='paths', items=['1'], changes=dict(status='merged'), reason='Invented')
        self.assertEqual(clear, problems())
        self.act('update_plan_items', plan='paths', items=['1'], changes=dict(status='planned'), reason='Invented')
        self.assertEqual(3, len({clear, loop, problems()}))

    def test_an_uncovered_pull_request_names_its_source_and_is_news(self):
        self.act('import_plan', plan=plan('beds', 'Ana Ruiz', item('1', pull_request=None)), reason='Emptied', accept_unmerged=True)
        before = self.json('/api/state')[1]
        self.assertEqual(([], []), (before['merge_order']['uncovered'], before['merge_order']['reads']))
        self.app.store.record_refresh('github', [pr(3)])
        after = self.json('/api/state')[1]
        reads = after['merge_order']['reads']
        self.assertEqual((['club/garden#3'], [('github', 0)]),
                         ([r['pull_request'] for r in after['merge_order']['uncovered']], [(r['name'], r['items']) for r in reads]))
        self.assertNotEqual(before['reported'], after['reported'])

    def test_a_source_that_was_never_read_is_named_until_its_first_read(self):
        never = lambda: [(r['name'], r['read_at'] is None) for r in self.json('/api/state')[1]['merge_order']['reads'] if r['name'] == 'forge']
        forge, other = mock.Mock(projects={PROJECT}), mock.Mock(projects={'elsewhere'})
        self.app.sources = mock.Mock(sources=dict(forge=forge, other=other, desk=object()))
        before = self.json('/api/state')[1]
        self.assertEqual(([('forge', True)], ['github', 'forge']), (never(), [r['name'] for r in before['merge_order']['reads']]))
        self.app.store.record_refresh('forge', [])
        self.assertEqual([], never())
        self.assertNotEqual(before['reported'], self.json('/api/state')[1]['reported'])

    def test_a_failed_read_is_shown_and_a_store_that_cannot_be_read_leaves_the_plan_as_written(self):
        self.app.store.record_refresh_failure('github', 'No answer')
        self.assertEqual('No answer', self.json('/api/state')[1]['merge_order']['reads'][0]['error'])
        busy, read = StoreError('The store is busy'), self.app.store.observations
        with mock.patch.object(self.app.store, 'observations', side_effect=[busy, read()]):
            self.assertEqual('The store is busy', self.json('/api/state')[1]['merge_order']['reads'][0]['error'])
        with mock.patch.object(self.app.store, 'observations', side_effect=KeyError('kind')):
            self.assertEqual((200, 'available'), (self.json('/api/state')[0], self.app.project_facts(PROJECT)['status']))
        with mock.patch.object(self.app.store, 'observations', side_effect=busy):
            status, state = self.json('/api/state')
            self.assertEqual((200, 'The store is busy'), (status, state['merge_order']['reads'][0]['error']))
            self.assertIn('beds/1', [i['ref'] for i in state['merge_order']['items']])
            facts = self.app.project_facts(PROJECT)
            self.assertEqual(('available', ['The store is busy']), (facts['status'], facts['merge_order']['unread']))


if __name__ == '__main__':
    unittest.main()
