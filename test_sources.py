"""The pull request source through its configuration, readers, store and HTTP routes. All data is invented."""
import contextlib
import copy
import io
import json
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import contracts
import inbox
import web
from clock import format_time, parse_time
from dashboard import ROOT, build_app
from inbox_test_fixtures import prepare_case
from sources import Sources, not_configured
from sources.errors import NotAvailable, SourceError, Unreachable
from sources.readers import GhReader

SEARCH = dict(repository='club/guide', search='label:map', project='alpha')
PATH = 'repos/club/guide/pulls/7'


def at(time):
    return '2042-03-10T' + time + ':00Z'


def found(*numbers, repository='club/guide', terms='label:map', **changes):
    path = 'search/issues?' + urlencode(dict(q='repo:' + repository + ' is:pr is:open ' + terms, per_page=50))
    items = [dict(number=n, repository_url='https://git.example.test/api/v3/repos/' + repository) for n in numbers]
    return {path: dict(dict(total_count=len(items), incomplete_results=False, items=items), **changes)}


def run(name, conclusion):
    return dict(name=name, status='completed' if conclusion else 'in_progress', conclusion=conclusion)


def review(person, state, time, commit='h1'):
    return dict(user=dict(login=person) if person else None, state=state, commit_id=commit, submitted_at=at(time))


def pull(number=7, updated='08:00', head='h1', reviews=(), runs=(), behind=0, statuses=None, repository='club/guide',
         head_info=None, timeline=(), **changes):
    path, commit = 'repos/' + repository + '/pulls/' + str(number), 'repos/' + repository + '/commits/' + head
    body = dict(dict(number=number, title='Add star map', state='open', merged_at=None, draft=False, mergeable=True,
                     updated_at=at(updated), user=dict(login='robin'), base=dict(ref='main', repo=dict(full_name=repository, default_branch='main')),
                     head=dict(sha=head, ref='star-map', repo=dict(full_name=repository)),
                     requested_reviewers=[], requested_teams=[]), **changes)
    body['head'] = head_info or body['head']
    return {path: body, path + '/reviews?per_page=100&page=1': list(reviews),
            'repos/' + repository + '/issues/' + str(number) + '/timeline?per_page=100&page=1': list(timeline),
            commit + '/check-runs?per_page=100&page=1': dict(total_count=len(runs), check_runs=list(runs)),
            commit + '/status?per_page=100&page=1': statuses or dict(state='pending', total_count=0, statuses=[]),
            'repos/' + repository + '/compare/main...' + head + '?per_page=1&page=2':
                dict(behind_by=behind, merge_base_commit=dict(sha='b1'))}


class SourceCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = prepare_case(Path(tmp.name) / 'case')
        self.folder = self.config.parent / 'recordings'
        self.folder.mkdir()
        self.open(SEARCH)

    def open(self, *watch, **section):
        c = json.loads(self.config.read_text())
        c['sources'] = dict(github=dict(dict(reader='recorded', recordings='recordings', watch=list(watch)), **section))
        self.config.write_text(json.dumps(c))
        self.app = build_app(None, inbox_config=self.config)
        self.sources = Sources(self.app)

    def record(self, time, *responses, name='only', **extra):
        merged = {k: v for r in responses for k, v in r.items()}
        body = dict(dict(read_at=at(time)), **(extra or dict(responses=merged)))
        (self.folder / (name + '.json')).write_text(json.dumps(body))

    def refresh(self, time, *responses, **extra):
        """Replace the recording and read it."""
        self.record(time, *responses, **extra)
        return self.sources.refresh('github')

    def items(self):
        return {o['external_id']: o for o in self.app.store.observations(source='github')}

    def facts(self, **changes):
        """The facts reported for one pull request, read into an empty store."""
        self.app.store.path.unlink(missing_ok=True)
        result = self.refresh('09:00', found(7), pull(**changes))
        self.assertEqual([], result['problems'])
        return self.items()['club/guide#7']['facts']


class FactTests(SourceCase):
    def test_one_pull_request(self):
        self.refresh('09:00', found(7), pull(reviews=[review('sam', 'APPROVED', '07:30')], runs=[run('unit', 'success')],
                                             requested_reviewers=[dict(login='lee')]))
        o = self.items()['club/guide#7']
        self.assertEqual(dict(project='alpha', workstream=None, stack=None, revision=None), o['subject'])
        self.assertEqual(('https://git.example.test/club/guide/pull/7', 'explicit'), (o['link']['url'], o['asked']))
        self.assertEqual((parse_time(at('08:00')), parse_time(at('09:00'))),
                         (parse_time(o['changed_at']), parse_time(o['observed_at'])))
        facts = o['facts']
        self.assertEqual([('lee', 'requested', None), ('sam', 'approved', 'h1')],
                         [(r['person'], r['state'], r['revision']) for r in facts['reviewers']])
        self.assertEqual(('h1', 'passing', [], True, 'b1', False, None),
                         tuple(facts[k] for k in ('head', 'checks', 'failing_checks', 'mergeable', 'base_revision', 'behind_base',
                                                  'unresolved_threads')))

    def test_the_states_that_approval_alone_does_not_separate(self):
        def state(conclusion='success', **changes):
            facts = self.facts(reviews=[review('sam', 'APPROVED', '07:30')], runs=[run('unit', conclusion)], **changes)
            self.assertEqual('approved', facts['reviewers'][0]['state'])
            return tuple(facts[k] for k in ('checks', 'mergeable', 'behind_base'))
        self.assertEqual(('passing', True, False), state())
        self.assertEqual(('passing', True, True), state(behind=9))
        self.assertEqual(('failing', True, True), state('failure', behind=9))
        self.assertEqual(('passing', False, True), state(mergeable=False, behind=9))

    def test_a_build_that_breaks_at_the_same_revision_is_a_new_version(self):
        approved = [review('sam', 'APPROVED', '07:30')]
        self.refresh('09:00', found(7), pull(reviews=approved, runs=[run('unit', 'success')]))
        result = self.refresh('09:30', found(7), pull(reviews=approved, runs=[run('unit', 'failure')], behind=3))
        self.assertEqual(1, result['counts']['current'])
        now, before = self.app.store.observation_history('github', 'club/guide#7')
        self.assertEqual(('failing', ['unit'], 'passing'),
                         (now['facts']['checks'], now['facts']['failing_checks'], before['facts']['checks']))
        self.assertEqual(now['facts']['head'], before['facts']['head'])

    def test_more_commits_on_the_base_are_not_news(self):
        self.refresh('09:00', found(7), pull(behind=1))
        self.assertEqual(1, self.refresh('09:30', found(7), pull(behind=250))['counts']['refreshed'])

    def test_reviewers(self):
        rows = lambda **k: [(r['person'], r['state'], r['revision']) for r in self.facts(**k)['reviewers']]
        cases = [
            ('comment keeps verdict', [review('sam', 'APPROVED', '07:00', 'h0'), review('sam', 'COMMENTED', '07:30')], ('approved', 'h0')),
            ('verdict replaces comment', [review('sam', 'COMMENTED', '07:00', 'h0'), review('sam', 'APPROVED', '07:30')], ('approved', 'h1')),
            ('latest verdict wins', [review('sam', 'APPROVED', '07:30'), review('sam', 'CHANGES_REQUESTED', '07:00', 'h0')], ('approved', 'h1')),
            ('dismissed', [review('sam', 'DISMISSED', '07:00', 'h0')], ('dismissed', 'h0')),
            ('two comments', [review('sam', 'COMMENTED', '07:00', 'h0'), review('sam', 'COMMENTED', '07:30')], ('commented', 'h1'))]
        for name, reviews, expected in cases:
            with self.subTest(name):
                self.assertEqual([('sam', *expected)], rows(reviews=reviews))
        self.assertEqual([('sam', 'requested', None)], rows(
            reviews=[review('sam', 'CHANGES_REQUESTED', '07:00')], requested_reviewers=[dict(login='sam')]))
        self.assertEqual([('club/mappers', 'requested', None)], rows(requested_teams=[dict(slug='mappers')]))
        self.assertEqual([('ghost', 'approved', 'h1')], rows(reviews=[review(None, 'APPROVED', '07:00')]))
        self.assertEqual([], rows(reviews=[review('robin', 'COMMENTED', '07:00'), dict(user=dict(login='sam'), state='PENDING')]))

    def test_a_new_request_says_when_the_person_last_reviewed(self):
        row, = self.facts(reviews=[review('sam', 'CHANGES_REQUESTED', '07:00'), review('sam', 'COMMENTED', '07:30')], requested_reviewers=[dict(login='sam')])['reviewers']
        self.assertEqual(('requested', at('07:30')[:16]), (row['state'], row['at'][:16]))

    def test_the_branch_gives_the_order_of_a_stack(self):
        home = lambda name: dict(sha='h1', ref='star-map', repo=name and dict(full_name=name))
        self.assertEqual('star-map', self.facts()['branch'])
        renamed = dict(ref='main', repo=dict(full_name='club/handbook'))
        self.assertEqual('star-map', self.facts(head_info=home('club/handbook'), base=renamed)['branch'])
        for fork in ('lee/guide', None):
            self.assertIsNone(self.facts(head_info=home(fork))['branch'])

    def test_checks(self):
        status = lambda state: dict(state=state, total_count=1, statuses=[dict(context='deploy-preview', state=state)])
        cases = [
            ([], None, None, None),
            ([run('a', 'success'), run('b', 'skipped')], None, 'passing', []),
            ([run('a', 'success'), run('b', None)], None, 'pending', []),
            ([run('a', None), run('b', 'timed_out')], None, 'failing', ['b']),
            ([run('a', 'success')], status('pending'), 'pending', []),
            ([run('a', 'cancelled')], status('failure'), 'failing', ['a', 'deploy-preview']),
            ([], status('success'), 'passing', [])]
        for runs, statuses, word, failing in cases:
            with self.subTest(word=word, failing=failing):
                facts = self.facts(runs=runs, statuses=statuses)
                self.assertEqual((word, failing), (facts['checks'], facts['failing_checks']))

    def test_closed_and_merged_need_no_base_branch(self):
        for merged_at, state in ((at('07:00'), 'merged'), (None, 'closed')):
            answers = {k: v for k, v in pull(state='closed', merged_at=merged_at, mergeable=None).items() if '/compare/' not in k}
            self.app.store.path.unlink(missing_ok=True)
            self.assertEqual([], self.refresh('09:00', found(7), answers)['problems'])
            facts = self.items()['club/guide#7']['facts']
            self.assertEqual((state, None, None), (facts['state'], facts['mergeable'], facts['behind_base']))

    def test_conflicts_are_asked_about_again_until_github_knows(self):
        source, answers, asked = self.sources.sources['github'], {**found(7), **pull(mergeable=None)}, []

        def get(path):
            asked.append(path)
            body = copy.deepcopy(answers[path])
            if path == PATH and asked.count(PATH) == 3:
                body.update(mergeable=False, head=dict(sha=later_head))
            return body
        source.reader = type('Reader', (), dict(live=False, start=lambda self, now: (now, get)))()
        source.waits = (0, 0, 0)
        for later_head, expected, times in (('h1', False, 3), ('h2', None, 4)):
            with self.subTest(later_head):
                asked.clear()
                o, = source.read(parse_time(at('09:00')), [])[1]
                self.assertEqual((expected, times), (o['facts']['mergeable'], asked.count(PATH)))
                self.assertEqual(contracts.content_version(o), o['version'])

    def test_still_working_out_conflicts_is_not_news(self):
        self.refresh('08:10', found(7), pull(mergeable=True))
        first = self.items()['club/guide#7']
        self.assertEqual(1, self.refresh('08:20', found(7), pull(mergeable=None))['counts']['refreshed'])
        self.assertEqual(1, self.refresh('08:30', found(7), pull(mergeable=True))['counts']['refreshed'])
        now = self.items()['club/guide#7']
        self.assertEqual((first['version'], first['since']), (now['version'], now['since']))
        moved = {k.replace('/main...', '/next...'): v for k, v in pull(mergeable=None, base=dict(ref='next', repo=dict(full_name='club/guide'))).items()}
        self.refresh('08:35', found(7), moved)
        self.assertIsNone(self.items()['club/guide#7']['facts']['mergeable'])
        self.refresh('08:40', found(7), pull(mergeable=False))
        self.assertIs(False, self.items()['club/guide#7']['facts']['mergeable'])
        self.refresh('08:50', found(7), pull(mergeable=None, head='h2', updated='08:45'))
        self.assertIsNone(self.items()['club/guide#7']['facts']['mergeable'])

    def test_nobody_owes_a_review_after_the_end(self):
        self.refresh('09:00', found(7), pull(state='closed', merged_at=at('08:00'), requested_reviewers=[dict(login='sam')],
                                             reviews=[review('sam', 'APPROVED', '07:00')]))
        o = self.items()['club/guide#7']
        self.assertEqual((None, ['approved']), (o['asked'], [r['state'] for r in o['facts']['reviewers']]))

    def test_long_lists_are_read_to_the_end(self):
        path = 'repos/club/guide/commits/h1/check-runs?per_page=100&page='
        many = [run('ok' + str(n), 'success') for n in range(100)]
        self.refresh('09:00', found(7), pull(), {path + '1': dict(check_runs=many), path + '2': dict(check_runs=[run('last', 'failure')])})
        self.assertEqual(['last'], self.items()['club/guide#7']['facts']['failing_checks'])


def event(name, time=None, **extra):
    return dict(extra, event=name, **(dict(created_at=at(time)) if time else {}))


def queue_run(conclusion='failure', number=7, commit='q1', base='main'):
    """What GitHub Actions shows for a merge queue between 08:10 and 08:20."""
    path = 'repos/club/guide/commits/' + commit
    query = urlencode(dict(event='merge_group', created=at('08:10') + '..' + at('08:20'), per_page=100, page=1))
    return {'repos/club/guide/actions/runs?' + query: dict(workflow_runs=[
                dict(head_branch='gh-readonly-queue/' + base + '/pr-' + str(number) + '-b2', head_sha=commit, created_at=at('08:11'))]),
            path + '/check-runs?per_page=100&page=1': dict(check_runs=[run('unit', conclusion)]),
            path + '/status?per_page=100&page=1': dict(state='pending', total_count=0, statuses=[])}


class MergeAttemptTests(SourceCase):
    ENTERED, LEFT = event('added_to_merge_queue', '08:10'), event('removed_from_merge_queue', '08:20')
    GREEN = dict(reviews=[review('sam', 'APPROVED', '07:30')], runs=[run('unit', 'success')])

    def attempt(self, time, *extra, timeline, **changes):
        result = self.refresh(time, found(7), pull(timeline=timeline, **dict(self.GREEN, **changes)), *extra)
        self.assertEqual([], result['problems'])
        o = self.items().get('club/guide#7 merge')
        return o and o['facts']

    def test_a_failure_that_only_the_merge_shows(self):
        facts = self.attempt('09:00', queue_run(), timeline=[self.ENTERED, self.LEFT])
        self.assertEqual(('failed', 'checks', ['unit'], 'h1', 'club/guide#7'),
                         tuple(facts[k] for k in ('status', 'cause', 'failing_checks', 'head', 'pull_request')))
        ready = self.items()['club/guide#7']['facts']
        self.assertEqual(('open', 'passing', True), (ready['state'], ready['checks'], ready['mergeable']))
        self.assertEqual([True, True], [i['watched'] for i in self.sources.view()['sources'][0]['items']])

    def test_no_attempt_no_item(self):
        self.assertIsNone(self.attempt('09:00', timeline=[event('labeled', '08:00')]))

    def test_the_cause_is_unknown_without_a_failed_check_of_its_own(self):
        for name, extra in (('no Actions', {}), ('other pull request', queue_run(number=70)), ('checks passed', queue_run('success')),
                            ('taken out by hand, which cancels its checks', queue_run('cancelled'))):
            with self.subTest(name):
                self.app.store.path.unlink(missing_ok=True)
                facts = self.attempt('09:00', extra, timeline=[self.ENTERED, self.LEFT])
                self.assertEqual(('ended', None, None), (facts['status'], facts['cause'], facts['failing_checks']))

    def test_running_then_merged(self):
        self.assertEqual('running', self.attempt('08:15', timeline=[self.ENTERED])['status'])
        merged = [self.ENTERED, self.LEFT, event('merged', '08:20')]
        self.assertEqual('merged', self.attempt('08:30', timeline=merged, state='closed', merged_at=at('08:20'))['status'])

    def test_a_failure_stays_a_failure_and_keeps_the_commit_that_was_tried(self):
        self.attempt('08:15', timeline=[self.ENTERED])
        self.attempt('08:30', queue_run(), timeline=[self.ENTERED, self.LEFT])
        before = self.items()['club/guide#7 merge']
        # The run is no longer listed, and a fix was pushed.
        pushed = [self.ENTERED, self.LEFT, event('committed', sha='h2')]
        facts = self.attempt('09:00', timeline=pushed, head='h2', updated='08:50')
        self.assertEqual(('failed', 'h1'), (facts['status'], facts['head']))
        self.assertEqual(before['version'], self.items()['club/guide#7 merge']['version'])
        again = self.attempt('09:30', timeline=[*pushed, event('added_to_merge_queue', '09:20')], head='h2', updated='09:20')
        self.assertEqual(('running', 'h2', at('09:20')), (again['status'], again['head'], again['attempt']))
        self.assertEqual(3, len(self.app.store.observation_history('github', 'club/guide#7 merge')))

    def test_the_commit_is_named_only_with_evidence_from_before_the_attempt(self):
        both = [self.ENTERED, self.LEFT]
        cases = [('reviewed before', {}, both, 'h1'), ('no review', dict(reviews=[]), both, None),
                 ('reviewed after', dict(reviews=[review('sam', 'APPROVED', '08:30')]), both, None),
                 ('pushed late, listed early', dict(head='h2'), [event('committed', sha='h2'), *both], None),
                 ('forced since', {}, [*both, event('head_ref_force_pushed', '08:40')], None)]
        for name, changes, timeline, expected in cases:
            with self.subTest(name):
                self.app.store.path.unlink(missing_ok=True)
                self.assertEqual(expected, self.attempt('09:00', timeline=timeline, **changes)['head'])

    def test_entering_the_queue_during_the_read_does_not_fix_the_commit(self):
        self.assertIsNone(self.attempt('08:05', timeline=[self.ENTERED])['head'])
        self.assertIsNone(self.attempt('08:15', timeline=[self.ENTERED], head='h2', updated='08:09')['head'])

    def test_two_reads_in_the_queue_that_disagree_leave_the_commit_unknown(self):
        self.assertEqual('h1', self.attempt('08:12', timeline=[self.ENTERED])['head'])
        self.assertIsNone(self.attempt('08:15', timeline=[self.ENTERED], head='h2', updated='08:14')['head'])
        both = [self.ENTERED, self.LEFT]
        self.assertIsNone(self.attempt('08:30', queue_run(), timeline=both, head='h2', updated='08:14')['head'])

    def test_a_retargeted_pull_request_keeps_the_base_it_failed_on(self):
        answers = pull(timeline=[self.ENTERED, self.LEFT], base=dict(ref='next', repo=dict(full_name='club/guide')))
        self.refresh('09:00', found(7), {k.replace('/main...', '/next...'): v for k, v in answers.items()}, queue_run(base='release/2'))
        facts = self.items()['club/guide#7 merge']['facts']
        self.assertEqual(('failed', 'release/2'), (facts['status'], facts['base']))

    def test_a_later_merge_by_hand_does_not_change_what_the_attempt_was(self):
        by_hand = dict(timeline=[self.ENTERED, self.LEFT, event('merged', '08:50')], state='closed', merged_at=at('08:50'))
        self.assertEqual('failed', self.attempt('09:00', queue_run(), **by_hand)['status'])
        self.app.store.path.unlink()
        self.attempt('08:30', queue_run(), timeline=[self.ENTERED, self.LEFT])
        self.assertEqual('failed', self.attempt('09:00', **by_hand)['status'])

    def test_an_outage_while_looking_for_the_cause_is_reported(self):
        source, answers = self.sources.sources['github'], {**found(7), **pull(timeline=[self.ENTERED, self.LEFT])}

        def get(path):
            if '/actions/' in path:
                raise SourceError('gh: Bad Gateway (HTTP 502)')
            return copy.deepcopy(answers[path])
        source.reader = type('Reader', (), dict(live=False, start=lambda self, now: (now, get)))()
        _, observations, problems = source.read(parse_time(at('09:00')), [])
        self.assertEqual((['pull_request'], ['club/guide#7 merge attempts: gh: Bad Gateway (HTTP 502)']),
                         ([o['kind'] for o in observations], problems))

    def test_an_unreadable_timeline_does_not_hide_the_pull_request(self):
        result = self.refresh('09:00', found(7), pull(timeline=[dict(event='added_to_merge_queue')]))
        self.assertIn('club/guide#7 merge attempts: GitHub sent an answer in an unexpected form', result['problems'][0])
        self.assertEqual(['club/guide#7'], list(self.items()))

    def test_automatic_merging(self):
        self.assertEqual((False, True), (self.facts()['auto_merge'], self.facts(auto_merge=dict(merge_method='squash'))['auto_merge']))


class NewsTests(SourceCase):
    def news(self, time, *responses, about='club/guide#7'):
        self.record(time, *responses)
        return self.sources.news('github', [about])

    def test_a_merge_is_news_until_it_is_read(self):
        self.refresh('09:00', found(7), pull())
        self.assertIsNone(self.news('09:01', pull()))
        merged = pull(updated='09:01', state='closed', merged_at=at('09:01'))
        self.assertIn('club/guide#7', self.news('09:02', merged))
        self.refresh('09:02', found(), merged)
        self.assertEqual('merged', self.items()['club/guide#7']['facts']['state'])
        self.assertIsNone(self.news('09:03', merged))

    def test_the_merge_queue_need_not_move_the_update_time(self):
        green, entered, left = MergeAttemptTests.GREEN, MergeAttemptTests.ENTERED, MergeAttemptTests.LEFT
        self.refresh('08:05', found(7), pull(**green))
        self.assertIsNone(self.news('08:06', pull(**green)))
        for time, timeline, expected in (('08:11', [entered], 'entered'), ('08:21', [entered, left], 'left')):
            now = pull(timeline=timeline, **green)
            self.assertIn(expected + ' the merge queue', self.news(time, now))
            self.refresh(time, found(7), now)
            self.assertIsNone(self.news(time, now))

    def test_comments_are_no_news_and_only_the_end_of_a_long_timeline_is_read(self):
        old = [event('commented', '07:00') for _ in range(100)]
        green, entered, left = MergeAttemptTests.GREEN, MergeAttemptTests.ENTERED, MergeAttemptTests.LEFT
        first, second = ('repos/club/guide/issues/7/timeline?per_page=100&page=%d' % n for n in (1, 2))
        self.refresh('08:05', found(7), pull(timeline=old, **green), {second: []})
        now = pull(updated='08:06', timeline=old, **green)
        self.assertIsNone(self.news('08:06', now, {second: []}))
        self.refresh('08:15', found(7), now, {second: [entered]})
        self.assertIsNone(self.news('08:16', {PATH: now[PATH], second: [entered]}))
        self.assertIn('left', self.news('08:21', {PATH: now[PATH], second: [entered, left]}))
        # Comments were deleted, so everything fits on the first page again.
        self.assertIn('left', self.news('08:22', {PATH: now[PATH], second: [], first: [entered, left]}))
        self.assertIn('left', self.news('08:23', {PATH: now[PATH], first: [entered, left]}))

    def test_only_one_request_and_only_about_what_it_reports(self):
        self.refresh('09:00', found(7), pull())
        self.assertIsNone(self.news('09:01', {PATH: pull()[PATH]}))
        self.assertIsNone(self.news('09:01', {}, about='club/other#1'))
        with self.assertRaises(SourceError):
            self.news('09:01', {})

    def test_a_mistake_in_a_private_source_is_an_ordinary_failure(self):
        self.sources.sources['github'].news = lambda *a: 1 / 0
        with self.assertRaisesRegex(SourceError, 'ZeroDivisionError'):
            self.sources.news('github', ['club/guide#7'])


class FreshnessTests(SourceCase):
    A = dict(updated='08:00', title='A')
    B = dict(updated='08:30', title='B', head='h2')

    def title(self):
        return self.items()['club/guide#7']['facts']['title']

    def test_a_b_a_never_shows_a_as_current(self):
        self.assertEqual(1, self.refresh('08:10', found(7), pull(**self.A))['counts']['current'])
        self.assertEqual(1, self.refresh('08:40', found(7), pull(**self.B))['counts']['current'])
        self.assertEqual(1, self.refresh('08:10', found(7), pull(**self.A))['counts']['outdated'])
        self.assertEqual('B', self.title())

    def test_a_stale_answer_read_later_does_not_win(self):
        self.refresh('08:10', found(7), pull(**self.A))
        self.refresh('08:40', found(7), pull(**self.B))
        self.assertEqual(1, self.refresh('09:30', found(7), pull(**self.A))['counts']['outdated'])
        self.assertEqual('B', self.title())
        # Nothing was learned, so the source is no fresher.
        self.assertEqual(parse_time(at('08:40')), parse_time(self.app.store.refreshes()['github']['last_success_at']))

    def test_older_check_results_do_not_win_although_the_update_time_is_the_same(self):
        pending, passing = [pull(runs=[run('unit', c)]) for c in (None, 'success')]
        self.refresh('08:10', found(7), pending)
        self.refresh('08:40', found(7), passing)
        self.refresh('08:10', found(7), pending)
        self.assertEqual('passing', self.items()['club/guide#7']['facts']['checks'])
        self.refresh('08:50', found(7), pending)  # A real second run.
        self.assertEqual('pending', self.items()['club/guide#7']['facts']['checks'])

    def test_a_real_change_back_is_current(self):
        self.refresh('08:10', found(7), pull(**self.A))
        self.refresh('08:40', found(7), pull(**self.B))
        self.refresh('09:10', found(7), pull(**dict(self.A, updated='09:00')))
        self.assertEqual('A', self.title())

    def test_a_failed_read_keeps_the_last_facts_and_their_age(self):
        self.refresh('08:10', found(7), pull(**self.A))
        before = self.items()
        self.app.clock.advance(at('11:00'))
        result = self.refresh('10:30', error='gh: Service Unavailable (HTTP 503)')
        self.assertEqual((None, ['gh: Service Unavailable (HTTP 503)']), (result['counts'], result['problems']))
        self.assertEqual(before, self.items())
        status = self.app.store.refreshes()['github']
        self.assertFalse(status['ok'])
        self.assertIn('503', status['error'])
        self.assertEqual(parse_time(at('08:10')), parse_time(status['last_success_at']))

    def test_one_unreadable_pull_request_does_not_block_the_rest(self):
        broken = pull(8)
        del broken['repos/club/guide/pulls/8']['head']
        result = self.refresh('09:00', found(7, 8, 9), pull(), broken)
        self.assertEqual(['club/guide#7'], list(self.items()))
        self.assertEqual(1, result['counts']['current'])
        self.assertRegex(result['problems'][0], 'club/guide#8: GitHub sent an answer in an unexpected form')
        self.assertRegex(result['problems'][1], 'club/guide#9: Recording only.json has no answer')

    def test_a_slow_computer_clock_is_explained(self):
        result = self.refresh('08:00', found(7), pull(updated='08:30'))
        self.assertIn('Check the clock on this computer', result['problems'][0])
        self.assertEqual({}, self.items())


class WatchTests(SourceCase):
    def test_a_pull_request_that_leaves_the_search_is_followed_to_its_end(self):
        self.refresh('08:10', found(7), pull())
        self.refresh('08:40', found(), pull(updated='08:30', state='closed', merged_at=at('08:30')))
        self.assertEqual('merged', self.items()['club/guide#7']['facts']['state'])
        # Finished ones are not asked for again, so an answer is no longer needed.
        self.assertEqual([], self.refresh('09:00', found())['problems'])

    def test_known_ones_are_still_read_when_the_search_fails_but_not_after_the_watch_is_removed(self):
        self.refresh('08:10', found(7), pull())
        result = self.refresh('08:40', pull(updated='08:30', title='New title'))
        self.assertIn('Search in club/guide', result['problems'][0])
        self.assertEqual('New title', self.items()['club/guide#7']['facts']['title'])
        self.open(dict(SEARCH, repository='club/other'))
        self.assertEqual([], self.refresh('09:00', found(repository='club/other'))['problems'])
        self.assertEqual([False], [i['watched'] for i in self.sources.view()['sources'][0]['items']])
        self.assertEqual(([], []), self.app.observations())

    def test_a_failed_search_does_not_move_its_pull_requests_to_a_later_entry(self):
        second = dict(repository='club/guide', search='label:all', project='beta')
        self.open(SEARCH, second)
        project = lambda: self.items()['club/guide#7']['subject']['project']
        self.refresh('08:10', found(7), found(7, terms='label:all'), pull())
        self.refresh('08:20', found(7, terms='label:all'), pull())
        self.assertEqual('alpha', project())
        self.refresh('08:30', found(), found(7, terms='label:all'), pull())
        self.assertEqual('beta', project())

    def test_changing_an_entry_does_not_leave_its_pull_requests_open_for_ever(self):
        self.refresh('08:10', found(7), pull())
        self.open(dict(SEARCH, stack='maps'))
        shown = lambda: self.sources.view()['sources'][0]['items'][0]
        self.refresh('08:20', found(), pull())
        self.assertEqual(('open', False), (shown()['facts']['state'], shown()['watched']))
        self.refresh('08:30', found(), pull(updated='08:25', state='closed', merged_at=at('08:25')))
        self.assertEqual('merged', shown()['facts']['state'])
        self.open(dict(repository='club/guide', numbers=[8], project='alpha'))
        self.assertFalse(shown()['watched'])

    def test_first_matching_entry_wins_and_moving_projects_takes_effect(self):
        numbers = dict(repository='club/guide', numbers=[7], project='beta', workstream='maps', stack='maps')
        self.refresh('08:10', found(7), pull())
        self.open(numbers, SEARCH)
        self.refresh('08:20', found(7), pull())
        self.assertEqual(dict(project='beta', workstream='maps', stack='maps', revision=None), self.items()['club/guide#7']['subject'])

    def test_searches_that_would_mislead_are_refused(self):
        cases = [(found(7, total_count=51), 'Narrow the search'), (found(7, incomplete_results=True), 'only part'),
                 ({k: v for (k, _), v in zip(found().items(), found(7, repository='else/where').values())}, 'other repositories'),
                 (found(7, items=[{}]), 'unexpected form')]
        for search, message in cases:
            with self.subTest(message):
                result = self.refresh('09:00', search, pull())
                self.assertIn(message, result['problems'][0])
                self.assertIsNone(result['counts'])

    def test_a_mistake_in_the_configuration_is_refused_at_startup(self):
        bad = [dict(watch=[]), dict(watch=[dict(SEARCH, project='gone')]), dict(watch=[dict(SEARCH, repository='../x')]),
               dict(watch=[dict(SEARCH, repository='club/..')]), dict(watch=[dict(SEARCH, numbers=[7])]),
               dict(watch=[dict(repository='club/guide', numbers=[True], project='alpha')]), dict(watch=[dict(SEARCH, colour='red')]),
               dict(watch=[dict(SEARCH, stack='a b')]), dict(reader='curl'), dict(recordings=None), dict(reader='gh'), dict(token='x')]
        for section in bad:
            with self.subTest(section), self.assertRaises(ValueError):
                self.open(SEARCH, **section)

    def test_the_newest_recording_up_to_now_is_used(self):
        self.record('09:00', found(7), pull(title='Nine'), name='z')
        self.record('09:30', found(7), pull(title='Half past'), name='a')
        self.record('11:00', found(7), pull(title='Later'), name='m')
        self.sources.refresh('github')
        self.assertEqual('Half past', self.items()['club/guide#7']['facts']['title'])
        (self.folder / 'bad.json').write_text('{')
        self.assertIn('bad.json cannot be used', self.sources.refresh('github')['problems'][0])


DIARY = """
class Diary:
    name, title, live = 'diary', 'Club diary', False

    def __init__(self, settings, app):
        self.day = settings['day']

    def read(self, now, known):
        return now, [dict(source='diary', external_id=self.day, version='1', kind='decision', subject=dict(project='beta'),
                          observed_at=now.isoformat(), facts=dict(question='Which hall?', status='pending'))], ['Page 2 is torn.']


def register(app, settings):
    app.add_adapter('source', settings['name'], Diary)
"""


class FewerRequestsTests(SourceCase):
    """What GitHub shows as unchanged is not asked for again."""

    def setUp(self):
        super().setUp()
        self.source = self.sources.sources['github']
        self.source.reuse, start = True, self.source.reader.start

        def counting(now):
            read_at, get = start(now)

            def count(path):
                self.asked.append(path)
                return get(path)
            return read_at, count
        self.source.reader.start = counting

    def read(self, time, tip='t1', **changes):
        """The parts that were asked for while reading one pull request."""
        self.asked, changes = [], dict(dict(runs=[run('unit', 'success')]), **changes)
        ref = {'repos/club/guide/git/ref/heads/main': dict(object=dict(sha=tip))}
        self.assertEqual([], self.refresh(time, found(7), pull(**changes), ref)['problems'])
        parts = dict(reviews='/reviews', checks='/check-runs', base='/compare/', timeline='/timeline')
        return {name for name, part in parts.items() if any(part in path for path in self.asked)}

    ALL = {'reviews', 'checks', 'base', 'timeline'}

    def test_nothing_new(self):
        self.assertEqual(self.ALL, self.read('09:00'))
        before = self.items()
        self.assertEqual(set(), self.read('09:20'))
        self.assertEqual(3, len(self.asked))
        self.assertEqual({k: o['facts'] for k, o in before.items()}, {k: o['facts'] for k, o in self.items().items()})
        self.assertEqual(self.ALL, self.read('09:30'))      # Now and then everything is read all the same.

    def test_what_changed_is_read(self):
        self.read('09:00')
        self.assertEqual({'reviews', 'checks', 'timeline'}, self.read('09:05', updated='09:02'))
        self.assertEqual(self.ALL, self.read('09:10', updated='09:09', head='h2'))

    def test_the_base_is_compared_until_it_has_moved_on(self):
        self.read('09:00')
        self.assertEqual({'base'}, self.read('09:05', tip='t2', behind=1))
        self.assertEqual(set(), self.read('09:10', tip='t3', behind=2))
        self.assertTrue(self.items()['club/guide#7']['facts']['behind_base'])

    def test_a_base_that_is_another_pull_request_can_move_back(self):
        stacked = dict(base=dict(ref='main', repo=dict(full_name='club/guide', default_branch='trunk')))
        self.read('09:00', behind=1, **stacked)
        self.assertEqual(set(), self.read('09:05', behind=1, **stacked))
        self.assertEqual({'base'}, self.read('09:10', tip='t0', behind=0, **stacked))
        self.assertFalse(self.items()['club/guide#7']['facts']['behind_base'])

    def test_a_check_that_starts_late_is_seen(self):
        self.read('09:00', updated='08:00', runs=[])
        self.read('09:05', updated='08:00', runs=[run('unit', 'failure')])
        self.assertEqual('failing', self.items()['club/guide#7']['facts']['checks'])

    def test_a_clock_that_was_ahead_does_not_keep_answers(self):
        self.source._again('club/guide#7', 'x', 1, parse_time(at('12:00')), lambda: 'old', lambda _: True)
        self.assertEqual('new', self.source._again('club/guide#7', 'x', 1, parse_time(at('10:00')), lambda: 'new', lambda _: True))

    def test_an_outage_while_asking_about_conflicts_is_reported(self):
        self.read('09:00')
        start, self.source.waits, asked = self.source.reader.start, (0,), []

        def failing(now):
            read_at, get = start(now)

            def one(path):
                asked.append(path)
                if path.endswith('/pulls/7') and asked.count(path) > 1:
                    raise Unreachable('GitHub is away.')
                return get(path)
            return read_at, one
        self.source.reader.start = failing
        self.assertEqual(['club/guide#7 conflicts: GitHub is away.'], self.refresh('09:05', found(7), pull(mergeable=None), {
            'repos/club/guide/git/ref/heads/main': dict(object=dict(sha='t1'))})['problems'])
        self.assertTrue(self.items()['club/guide#7']['facts']['mergeable'])

    def test_checks_that_may_still_change_are_read(self):
        for time, runs in (('09:00', [run('unit', None)]), ('09:05', [run('unit', 'failure')]), ('09:10', [run('unit', 'success')])):
            self.assertIn('checks', self.read(time, runs=runs))
        self.assertNotIn('checks', self.read('09:15', runs=[run('unit', 'success')]))

    def test_just_after_a_push_everything_may_still_change(self):
        self.read('09:00', updated='09:00')
        self.assertEqual({'reviews', 'checks', 'timeline'}, self.read('09:01', updated='09:00'))

    def test_a_possible_merge_is_always_looked_for(self):
        for changes in (dict(reviews=[review('sam', 'APPROVED', '07:30')]), dict(auto_merge=dict(merge_method='merge'))):
            self.app.store.path.unlink(missing_ok=True)
            self.source._answers.clear()
            self.read('09:00', **changes)
            self.assertEqual({'timeline'}, self.read('09:05', **changes))

    def test_a_failed_answer_is_not_kept(self):
        self.record('09:00', found(7), {k: v for k, v in pull().items() if '/reviews' not in k})
        self.asked = []
        self.assertEqual(1, len(self.sources.refresh('github')['problems']))
        self.assertIn('reviews', self.read('09:05'))

    def test_many_failures_with_one_reason_are_one_sentence(self):
        def get(path):
            if path.startswith('search/'):
                return found(*range(1, 7))[path]
            raise SourceError('GitHub is away.')
        self.source.reader.start = lambda now: (now, get)
        self.assertEqual(['GitHub is away. This affects 6 reads: club/guide#1, club/guide#2, club/guide#3 and 3 more.'],
                         self.sources.refresh('github')['problems'])


class SettableClock:
    mode = 'real'

    def __init__(self, time):
        self.time = parse_time(time)

    def now(self):
        return self.time


class AutomaticReadTests(SourceCase):
    """An open app keeps its live sources current."""

    def setUp(self):
        super().setUp()
        self.live()

    def live(self, **settings):
        c = json.loads(self.config.read_text())
        c['sources'].update(settings)
        self.config.write_text(json.dumps(c))
        self.app = build_app(None, inbox_config=self.config)
        self.sources, self.app.clock = self.app.sources, SettableClock(at('09:00'))
        self.app.store.clock = self.app.clock
        self.sources.sources['github'].live = True
        self.record('08:59', found(7), pull())

    def due(self, time):
        self.app.clock.time = parse_time(at(time))
        return self.sources.due('github')

    def end_run(self, time, project):
        self.app.clock.time = parse_time(at(time))
        self.app.store.append(dict(key='run:' + time + project, kind='run.attempt_ended', stream='run:' + project + time, at=at(time),
                                   subject=dict(project=project), actor='runner'))

    def test_an_old_or_empty_store_is_read_and_then_again_after_the_interval(self):
        self.assertTrue(self.due('09:00'))
        self.sources.refresh('github')      # Whoever asks for a read, it counts.
        self.assertFalse(self.due('09:13'))
        self.assertTrue(self.due('09:15'))

    def test_a_start_reads_with_the_new_configuration(self):
        self.sources.refresh('github')
        c = json.loads(self.config.read_text())
        c['sources']['github']['watch'][0]['project'] = 'beta'
        self.config.write_text(json.dumps(c))
        self.live()
        self.assertTrue(self.due('09:01'))
        self.record('09:01', found(7), pull())
        self.sources.refresh('github')
        self.assertEqual('beta', self.items()['club/guide#7']['subject']['project'])
        self.assertFalse(self.due('09:02'))

    def test_when_nothing_could_be_read_it_tries_again_sooner(self):
        self.record('08:59', error='GitHub is away.')
        self.sources.refresh('github')
        self.assertFalse(self.due('09:01'))
        self.assertTrue(self.due('09:02'))

    def test_a_run_that_ends_asks_for_a_read_and_a_second_look(self):
        self.sources.refresh('github')
        self.end_run('09:03', 'beta')
        self.assertFalse(self.due('09:05'))
        self.end_run('09:06', 'alpha')
        self.assertTrue(self.due('09:06'))
        self.app.clock.time += timedelta(seconds=5)
        self.record('09:06', found(7), pull())
        self.sources.refresh('github')
        self.assertFalse(self.sources.due('github'))
        self.assertFalse(self.due('09:08'))
        self.app.clock.time += timedelta(seconds=5)
        self.assertTrue(self.sources.due('github'))
        self.sources.refresh('github')
        self.assertFalse(self.due('09:11'))

    def test_many_runs_share_a_read(self):
        reads = 0
        for minute in range(10, 40):
            self.end_run('09:' + str(minute), 'alpha')
            if self.sources.due('github'):
                self.sources.refresh('github')
                reads += 1
        self.assertEqual(15, reads)

    def test_a_read_that_brings_nothing_newer_still_counts(self):
        self.sources.sources['github'].read = lambda now, known: (parse_time(at('05:00')), [], [])
        self.sources.refresh('github')
        self.assertFalse(self.due('09:14'))
        self.assertTrue(self.due('09:15'))

    def test_a_clock_that_was_ahead_does_not_stop_reading(self):
        self.app.clock.time = parse_time(at('15:00'))
        self.sources.refresh('github')
        self.assertTrue(self.due('10:00'))
        self.sources.refresh('github')
        self.assertFalse(self.due('10:14'))
        self.assertTrue(self.due('10:15'))

    def test_the_interval_is_a_setting(self):
        self.live(read_every_minutes=60)
        self.assertEqual(60, self.sources.view()['sources'][0]['every_minutes'])
        self.sources.refresh('github')
        self.assertFalse(self.due('09:40'))
        for bad in (-1, 0.5, True, '5', 9999):
            with self.subTest(bad), self.assertRaisesRegex(ValueError, 'read_every_minutes'):
                self.live(read_every_minutes=bad)

    def begin(self):
        """Start the app and return the threads that read."""
        for start in self.app.on_start:
            if getattr(start, '__self__', None) is self.sources:
                start()
        self.addCleanup(self.sources.close)
        return [t for t in threading.enumerate() if t.name == 'source-github']

    def test_the_open_app_reads_and_stops(self):
        thread, = self.begin()
        for _ in range(200):
            if self.items():
                break
            time.sleep(0.02)
        self.assertEqual(['club/guide#7'], list(self.items()))
        self.sources.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_who_does_not_read_by_itself(self):
        self.live(read_every_minutes=0)
        self.assertEqual([], self.begin())
        self.assertIsNone(self.sources.view()['sources'][0]['every_minutes'])
        self.live(read_every_minutes=15)
        self.app.clock.mode = 'replay'
        self.assertEqual([], self.begin())
        self.live()
        self.sources.sources['github'].live = False
        self.assertEqual([], self.begin())

    def test_a_read_cut_short_by_closing_is_not_an_error_of_the_source(self):
        source = self.sources.sources['github']
        source.read = lambda now, known: (self.sources.close(), (now, [], ['The app is closing.']))[1]
        with self.assertRaisesRegex(SourceError, 'closing'):
            self.sources.refresh('github')

        def interrupted(now, known):
            raise RuntimeError('cannot schedule new futures after shutdown')
        source.read = interrupted
        with self.assertRaisesRegex(SourceError, 'closing'):
            self.sources.refresh('github')
        self.assertEqual({}, self.app.store.refreshes())


class PrivateAdapterTests(SourceCase):
    def configure(self, name, section='diary'):
        (self.config.parent / 'diary.py').write_text(DIARY)
        c = json.loads(self.config.read_text())
        c.update(extensions=[dict(path='diary.py', settings=dict(name=name))], sources={section: dict(day='monday')})
        self.config.write_text(json.dumps(c))
        return Sources(build_app(None, inbox_config=self.config))

    def test_a_private_source_shares_storage_errors_and_the_page(self):
        opened = self.configure('diary')
        self.assertEqual(['Page 2 is torn.'], opened.refresh('diary')['problems'])
        shown, = opened.view()['sources']
        self.assertEqual(('Page 2 is torn.', None, ['monday']),
                         (shown['refresh']['error'], shown['items'][0]['link'], [i['external_id'] for i in shown['items']]))
        opened.sources['diary'].day = None
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIn('stopped unexpectedly (ContractError: observation.external_id', opened.refresh('diary')['problems'][0])
        self.assertEqual(shown['items'], opened.view()['sources'][0]['items'])

    def test_unknown_and_clashing_names_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'unknown source diary'):
            self.configure('other')
        with self.assertRaisesRegex(ValueError, 'The two names must match'):
            self.configure('other', section='other')
        with self.assertRaisesRegex(ValueError, 'cannot use the name github'):
            self.configure('github')


class GhReaderTests(unittest.TestCase):
    """A stand-in gh program, so nothing here reaches the network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.program = Path(tmp.name) / 'gh'

    def reader(self, script, **options):
        self.program.write_text('#!/bin/sh\n' + script)
        self.program.chmod(self.program.stat().st_mode | stat.S_IXUSR)
        return GhReader('git.example.test', program=str(self.program), **options)

    def test_only_a_get_request_is_sent(self):
        reader = self.reader('printf \'["%s","%s","%s","%s","%s","%s","%s","%s"]\' "$@" "$GH_PROMPT_DISABLED" "$#"')
        path = 'search/issues?q=a%20$(b)&per_page=1'
        self.assertEqual(['api', '--method', 'GET', '--hostname', 'git.example.test', path, '1', '6'], reader.get(path))

    def test_failures_are_explained(self):
        cases = [('echo \'{"message":"Not Found"}\'; echo "gh: Not Found (HTTP 404)" >&2; exit 1', 'Not Found .HTTP 404.'),
                 ('exit 4', 'stopped with code 4'), ('echo hello', 'not JSON'), ('exec sleep 5', 'did not answer within 0.2')]
        for script, message in cases:
            with self.subTest(message), self.assertRaisesRegex(SourceError, message):
                self.reader(script, timeout=0.2 if 'sleep' in script else 30).get('x')
        for text, kind in (('Not Found (HTTP 404)', NotAvailable), ('Forbidden (HTTP 403)', NotAvailable),
                           ('API rate limit exceeded (HTTP 403)', Unreachable), ('Bad credentials (HTTP 401)', Unreachable), ('Bad Gateway (HTTP 502)', SourceError)):
            with self.subTest(text), self.assertRaises(SourceError) as raised:
                self.reader('echo "gh: ' + text + '" >&2; exit 1').get('x')
            self.assertIs(kind, type(raised.exception))
        with self.assertRaisesRegex(SourceError, 'was not found'):
            GhReader('git.example.test', program=str(self.program) + '-missing').get('x')

    def test_one_timeout_ends_the_read(self):
        reader = self.reader('echo x >> "$0.calls"; exec sleep 5', timeout=0.2)
        _, get = reader.start(None)
        self.assertEqual({'GitHub did not answer within 0.2 seconds.'}, self.messages(get, 'x', 'y', 'z'))
        self.assertEqual(1, self.calls())

    def messages(self, get, *paths):
        found = set()
        for path in paths:
            with self.assertRaises(SourceError) as raised:
                get(path)
            found.add(str(raised.exception))
        return found

    def calls(self):
        return len(Path(str(self.program) + '.calls').read_text().splitlines())

    def test_quick_refusals_end_the_read_with_one_message(self):
        reader = self.reader('echo x >> "$0.calls"; echo "Get \\"https://git.example.test/$6\\": connection refused" >&2; exit 1')
        self.assertEqual({'connection refused'}, self.messages(reader.start(None)[1], *'abcdef'))
        self.assertEqual(3, self.calls())
        self.messages(reader.start(None)[1], 'a')       # The next read tries again.
        self.assertEqual(4, self.calls())

    def test_one_refusal_between_answers_does_not(self):
        _, get = self.reader('case $6 in bad*) echo reset >&2; exit 1;; esac; echo 1').start(None)
        for _ in range(4):
            self.messages(get, 'bad1', 'bad2')
            self.assertEqual(1, get('good'))

    def test_closing_ends_the_read(self):
        reader = self.reader('echo 1')
        _, get = reader.start(None)
        reader.close()
        self.assertEqual({'The app is closing.'}, self.messages(get, 'x'))

    def test_closing_stops_a_request_that_hangs(self):
        reader = self.reader('sleep 20; echo 1')      # The sleep is a program of its own.
        timer = threading.Timer(0.3, reader.close)
        timer.start()
        self.addCleanup(timer.join)
        began = time.monotonic()
        self.assertEqual({'The app is closing.'}, self.messages(reader.start(None)[1], 'x'))
        self.assertLess(time.monotonic() - began, 5)


class RouteTests(SourceCase):
    def start(self):
        server = web.make_server(self.app.router, 0)
        server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = 'http://127.0.0.1:' + str(server.server_port)

    def get(self, path, data=None, content_type='application/json'):
        try:
            with urlopen(Request(self.base + path, data=data, headers={'Content-Type': content_type} if data else {})) as r:
                return r.status, r.read()
        except HTTPError as r:
            with r:
                return r.code, r.read()

    def test_today_says_when_a_source_last_answered(self):
        shown = lambda: [(s['name'], s['last'], s['can_read']) for s in inbox.view(self.app)['sources']]
        self.assertEqual([('github', None, True)], shown())
        self.refresh('09:00', found(7), pull())
        read = [('github', format_time(parse_time(at('09:00'))), True)]
        self.assertEqual(read, shown())
        self.assertTrue(self.refresh('09:30', responses={})['problems'])
        self.assertEqual(read, shown(), 'A failed read tells nothing new.')

    def test_read_and_refresh(self):
        self.record('09:00', found(7), pull())
        self.assertEqual(['github'], list(self.app.sources.sources))
        self.start()
        page = self.get('/sources')[1].decode()
        for asset in ('/static/sources.js', '/static/sources.css'):
            self.assertIn(asset, page)
            self.assertEqual(200, self.get(asset)[0])
        before = json.loads(self.get('/api/sources')[1])['sources'][0]
        self.assertEqual((None, []), (before['refresh'], before['items']))
        self.assertFalse(self.app.store.exists())
        self.assertEqual(415, self.get('/api/sources/github/refresh', b'{}', 'text/plain')[0])
        self.assertEqual(404, self.get('/api/sources/other/refresh', b'{}')[0])
        status, body = self.get('/api/sources/github/refresh', b'{}')
        self.assertEqual((200, 1), (status, json.loads(body)['counts']['current']))
        item, = json.loads(self.get('/api/sources')[1])['sources'][0]['items']
        self.assertEqual('https://git.example.test/club/guide/pull/7', item['link']['url'])
        observations, problems = self.app.observations(project='alpha')
        self.assertEqual((['club/guide#7'], []), ([o['external_id'] for o in observations], problems))

    def test_live_reader_and_a_second_reader_are_refused(self):
        source = self.sources.sources['github']
        with self.sources._reading['github'], self.assertRaisesRegex(SourceError, 'already being read'):
            self.sources.refresh('github')
        source.live = True
        with self.assertRaisesRegex(SourceError, 'replaying a fixed time'):
            self.sources.refresh('github')
        self.assertFalse(self.app.store.exists())

    def warnings(self):
        return [w['code'] for w in inbox.read(self.app)['warnings'] if w.get('source') == 'github']

    def test_a_source_that_is_no_longer_configured_is_left_out(self):
        self.record('09:00', found(7), pull())
        self.app.sources.refresh('github')
        kept, = self.items().values()
        self.app.store.record_refresh_failure('github', 'GitHub is away.')
        self.assertEqual(['SOURCE_FAILED'], self.warnings())
        self.app.store.record_refresh('by-hand', [dict(kept, source='by-hand')])
        whole = self.config.read_text()
        self.assertEqual({'github', 'by-hand'}, {o['source'] for o in self.app.observations()[0]})
        for rest in ({}, dict(read_every_minutes=5)):
            c = json.loads(whole)
            c['sources'] = rest
            self.config.write_text(json.dumps(c))
            self.app = build_app(None, inbox_config=self.config)
            self.assertEqual(['by-hand'], [o['source'] for o in self.app.observations()[0]])
            self.assertEqual(['by-hand'], [o['source'] for o in self.app.stored_observations()[0]])
            self.assertEqual({'github'}, not_configured(self.app))
            self.assertEqual([], self.warnings())
        self.config.write_text(whole)
        self.app = build_app(None, inbox_config=self.config)
        self.assertEqual(set(), not_configured(self.app))
        self.assertEqual(2, len(self.app.observations()[0]))

    def test_no_page_without_configuration(self):
        c = json.loads(self.config.read_text())
        del c['sources']
        self.config.write_text(json.dumps(c))
        self.app = build_app(None, inbox_config=self.config)
        self.assertIsNone(self.app.sources)
        self.assertNotIn('/sources', [p['path'] for p in self.app.pages])


class DemoTests(unittest.TestCase):
    def test_the_documented_day_through_the_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            def command(*args):
                return subprocess.run([sys.executable, '-E', '-S', '-B', '-m', 'sources', *args], cwd=ROOT,
                                      capture_output=True, text=True, timeout=60)
            config = command('demo', '--output', str(Path(tmp) / 'demo')).stdout.strip()

            def day(time):
                done = command('refresh', '--inbox', config, '--as-of', '2044-09-16T' + time + ':00Z')
                app = build_app(None, inbox_config=config)
                return done.returncode, {o['external_id']: o['facts'] for o in app.store.observations(source='github')}
            code, facts = day('08:45')
            self.assertEqual((0, 'passing', 'open'), (code, facts['club/field-guide#41']['checks'], facts['club/field-guide#42']['state']))
            code, facts = day('14:00')
            ready, attempt = facts['club/field-guide#41'], facts['club/field-guide#41 merge']
            self.assertEqual((0, 'passing', True), (code, ready['checks'], ready['mergeable']))
            self.assertEqual(('failed', ['unit']), (attempt['status'], attempt['failing_checks']))
            self.assertEqual('merged', facts['club/field-guide#42']['state'])
            self.assertEqual((1, facts), day('15:20'))
            code, facts = day('16:30')
            self.assertEqual((0, 'requested'), (code, facts['club/field-guide#41']['reviewers'][0]['state']))
            self.assertEqual((1, facts), day('14:00'))  # A replay does not go back.


if __name__ == '__main__':
    unittest.main()
