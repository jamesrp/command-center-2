"""The hand-written signal file: strict reading, grouping and what a new revision does to it."""
import json
import tempfile
import unittest
from pathlib import Path
import inbox
from center import Center
from config import load
from dashboard import build_app
from inbox_signals import reference
from inbox_test_fixtures import (bounded_signal, check_signal, decision_signal, prepare_case, redirect_signal, review_signal,
                                 signal, wait_signal)
from tools.prepare_inbox import prepare

STALE = dict(observed_at='2042-03-09T09:00:00Z', expires_at='2042-03-09T10:00:00Z')


class SignalCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = prepare_case(Path(tmp.name) / 'case')

    def edit_config(self, **changes):
        self.path.write_text(json.dumps(dict(json.loads(self.path.read_text()), **changes)))

    def view(self, *signals, as_of=None):
        """The inbox for these signals, without the fixture's own project approvals."""
        (self.path.parent / 'signals.json').write_text(json.dumps(dict(version=1, signals=signals)))
        state = inbox.view(build_app(None, inbox_config=self.path, as_of=as_of))
        for lane in ('today', 'watch', 'held'):
            state[lane] = [c for c in state[lane] if 'signal_ids' in c['details']]
        return state

    def one(self, lane, *signals, **options):
        state = self.view(*signals, **options)
        found = [(name, c) for name in ('today', 'watch', 'held') for c in state[name]]
        self.assertEqual([lane], [name for name, _ in found], state)
        return found[0][1]


class ReadingTests(SignalCase):
    def test_the_owner_decides_the_lane(self):
        for make in (review_signal, decision_signal, bounded_signal, redirect_signal):
            with self.subTest(make.__name__):
                self.assertEqual('you', self.one('today', make())['holder']['is'])
                self.assertEqual('Kim', self.one('watch', dict(make(), owner='Kim'))['holder']['name'])

    def test_titles_name_the_thing(self):
        self.assertEqual('Choose paper or cloth for v1.2 maps', self.one('today', dict(
            decision_signal(), next_move='Choose paper or cloth for v1.2 maps; ask nobody else. Then print.'))['title'])
        self.assertEqual('Own title', self.one('today', dict(decision_signal(), title='Own title'))['title'])
        self.assertEqual('Find another reviewer for shell-roundtrip in alpha test project', self.one('today', review_signal())['title'])

    def test_refused_signals_are_never_silent(self):
        good = decision_signal()
        bad = [dict(good, id='a', owner=''), dict(good, id='b', kind='plugin'), dict(good, id='c', project_id='elsewhere'), dict(good, id='d', evidence=[]),
               dict(good, id='e', observed_at='soon'), dict(good, id='f', facts=[]), dict(good, id='g', ask_origin='maybe'), dict(id='h'),
               dict(check_signal(), id='i', facts=dict(status='stalled', material=True))]
        state = self.view(good, *bad, 7, dict(good, id=None))
        self.assertEqual(['scope-question'], [c['details']['signal_ids'][0] for c in state['today']])
        self.assertEqual(['INVALID_SIGNAL'] * 11, [w['code'] for w in state['warnings']])
        self.assertEqual(['DUPLICATE_SOURCE_ID'], [w['code'] for w in self.view(good, good)['warnings']])

    def test_expired_and_future_signals_only_ask_for_a_check(self):
        for times in (STALE, dict(observed_at='2042-03-11T09:00:00Z', expires_at='2042-03-11T10:00:00Z')):
            card = self.one('watch', dict(review_signal(), **times))
            self.assertIn('Check whether this is still current', card['title'])
            self.assertIn('facts', card['uncertainty'][0])

    def test_finished_and_idle_signals_need_nothing(self):
        for x in (dict(wait_signal(), facts=dict(status='answered'), **STALE), dict(redirect_signal(), facts=dict(status='complete')),
                  dict(decision_signal(), facts=dict(status='resolved')), dict(check_signal(), facts=dict(status='idle', material=True)),
                  dict(check_signal(), facts=dict(status='possible_stall', material=False)), dict(review_signal(), facts={})):
            state = self.view(x)
            self.assertEqual(([], [], []), (state['today'], state['watch'], state['held']))
            self.assertIn(x['id'], [q['external_id'] for q in state['quiet']])

    def test_a_dependency_waits_for_its_nudge_time(self):
        x = dict(wait_signal(), expires_at='2042-03-10T20:00:00Z')
        self.assertEqual('wait', self.one('watch', x)['details']['action'])
        card = self.one('today', x, as_of='2042-03-10T16:00:00Z')
        self.assertEqual(('nudge', '2042-03-10T17:00:00.000000Z'), (card['details']['action'], card['due']))

    def test_a_stall_needs_evidence_and_materiality(self):
        facts = dict(status='stalled', stall_evidence='Worker log')
        self.assertEqual('Nobody has said whether this work matters now.', self.one('watch', dict(check_signal(), facts=facts))['uncertainty'][0])
        self.one('today', dict(check_signal(), facts=dict(facts, material=True)))

    def test_optional_nudges_come_after_delivery_and_unblocking(self):
        rows = [dict(make(), expires_at='2042-03-10T20:00:00Z') for make in (wait_signal, redirect_signal, bounded_signal, decision_signal)]
        for order in (rows, rows[::-1]):
            self.assertEqual(['scope-question', 'bounded-ask', 'quiet-dependency', 'contact-query'],
                             [c['details']['signal_ids'][0] for c in self.view(*order, as_of='2042-03-10T16:00:00Z')['today']])


class RevisionAndApprovalTests(SignalCase):
    def reshape(self):
        c = Center(self.path.parent / 'alpha', create=False)
        c.command('reshape', dict(new_revision='I', reason='An unrelated split'), c.state()['version'])

    def test_a_new_revision_hides_no_ask(self):
        """The failure this replaces: one unrelated code split emptied the whole project."""
        signals = [dict(wait_signal(), owner='Kim'), decision_signal(), review_signal()]
        self.assertEqual((2, 1, 0), tuple(len(self.view(*signals)[lane]) for lane in ('today', 'watch', 'held')))
        self.reshape()
        state = self.view(*signals)
        self.assertEqual((2, 1, 0), tuple(len(state[lane]) for lane in ('today', 'watch', 'held')))
        marks = {c['kind']: any('new revision I' in u for u in c['uncertainty']) for lane in ('today', 'watch') for c in state[lane]}
        self.assertEqual(dict(dependency=False, decision=False, approval=True), marks)

    def test_work_checks_on_old_code_are_held_back(self):
        self.reshape()
        self.assertIn('now at revision I', self.one('held', check_signal())['held_reason'])

    def test_a_newer_notice_for_the_same_decision_replaces_the_old_revisions(self):
        self.reshape()
        old, new = review_signal(), dict(review_signal(), id='new-notice', revision='I')
        state = self.view(old, new)
        self.assertEqual([['new-notice']], [c['details']['signal_ids'] for c in state['today']])
        self.assertFalse(state['held'])
        self.assertIn('new-notice is shown', next(q['reason'] for q in state['quiet'] if q['external_id'] == 'review-notice'))

    def test_an_approval_that_does_not_exist_is_held_back(self):
        for key, value in (('seat', 'someone-else'), ('scope', 'other'), ('requirement_id', 'absent')):
            self.assertIn('no approval', self.one('held', dict(review_signal(), **{key: value}))['held_reason'])
        self.assertIn('does not name', self.one('held', signal('review', 'loose', origin='explicit'))['held_reason'])

    def test_an_unreadable_project_holds_reviews_and_keeps_other_asks(self):
        (self.path.parent / 'alpha' / 'events.jsonl').write_text('{')
        state = self.view(review_signal(), decision_signal())
        self.assertEqual((1, 0, 1), tuple(len(state[lane]) for lane in ('today', 'watch', 'held')))
        self.assertIn('Line 1', state['warnings'][0]['detail'])

    def test_a_replaced_reviewer_clears_the_routing_ask_and_not_a_fix(self):
        for change in (dict(reviewer_id='Old reviewer'), dict(reviewer_generation=0)):
            routing = dict(review_signal(), **change)
            self.assertFalse(self.view(routing)['today'])
            self.assertIn('since been replaced', next(q['reason'] for q in self.view(routing)['quiet'] if q['source'] == 'signals'))
            fix = dict(routing, facts=dict(primary_reviewer_out=True, critical_fixups=True))
            self.assertEqual('fix', self.one('today', fix)['details']['action'])

    def test_an_approval_and_its_signal_are_one_card(self):
        app = lambda: build_app(None, inbox_config=self.path)
        about_alpha = lambda: [c for c in inbox.cards(app()) if c['details'].get('gate', [None])[0] == 'alpha']
        self.view(review_signal())
        card, = about_alpha()
        self.assertEqual({'signals', 'project'}, {e['source'] for e in card['evidence']})
        self.view(dict(review_signal(), **STALE))
        card, = about_alpha()
        self.assertEqual('watch', card['lane'])


class HostileInputTests(SignalCase):
    def test_one_bad_signal_never_hides_another(self):
        good = dict(decision_signal(), id='good')
        gate = {k: review_signal()[k] for k in ('requirement_id', 'scope', 'seat')}
        no_revision = dict(decision_signal(), id='bad', **gate)
        del no_revision['revision']
        for bad in (no_revision, dict(decision_signal(), id='bad', facts=dict(status='pending', extra=float('nan'))),
                    *(dict(check_signal(), id='bad', facts=dict(status=s, material=True)) for s in ([], {}, None, 'Stalled ')),
                    *(dict(make(), id='bad', facts={}) for make in (bounded_signal, redirect_signal, check_signal)),
                    dict(review_signal(), id='bad', reviewer_id=['x']), dict(review_signal(), id='bad', reviewer_generation=None)):
            with self.subTest(bad):
                state = self.view(good, bad)
                self.assertEqual([['good']], [c['details']['signal_ids'] for c in state['today']])
                self.assertEqual(['INVALID_SIGNAL'], [w['code'] for w in state['warnings']])

    def test_odd_references_keep_their_card(self):
        url = 'https://git.example.test/a/b/pull/1'
        for raw in (dict(kind='github_pr', url=url, repository='a/b'), dict(kind='github_pr', url=url, repository=['a']), dict(kind=['doc'])):
            self.assertTrue(self.one('today', dict(decision_signal(), evidence=[raw]))['evidence'][0]['link']['label'])

    def test_a_current_check_is_not_replaced_by_one_for_old_code(self):
        now = dict(check_signal(), decision_identity='stall', facts=dict(status='possible_stall', material=True))
        old = dict(now, id='old', revision='OLD', observed_at='2042-03-10T09:40:00Z')
        self.assertEqual(['conditional-check'], self.one('today', now, old)['details']['signal_ids'])

    def test_an_expired_notice_for_new_code_does_not_replace_a_current_one(self):
        fresh = dict(review_signal(), revision='OLD')
        self.assertEqual(['review-notice'], self.one('today', fresh, dict(review_signal(), id='expired', **STALE))['details']['signal_ids'])

    def test_a_signal_that_cannot_be_shown_does_not_take_the_approval_with_it(self):
        self.view(dict(bounded_signal(), evidence=[dict(kind='doc', id='x' * 17000)]))
        state = inbox.view(build_app(None, inbox_config=self.path))
        self.assertIn('beta', [c['details'].get('gate', [None])[0] for c in state['watch']])
        self.assertEqual(['CARD_INVALID'], [w['code'] for w in state['warnings']])

    def test_someone_elses_old_notice_does_not_replace_yours(self):
        yours = dict(bounded_signal(), decision_identity='pick', **STALE)
        self.assertEqual('you', self.one('watch', yours, dict(yours, id='old', revision='B', owner='Kim', expires_at='2042-03-10T12:00:00Z'))['holder']['is'])

    def test_an_id_and_a_decision_name_never_collide(self):
        self.assertEqual(2, len(self.view(dict(decision_signal(), id='same'), dict(decision_signal(), id='x', decision_identity='same'))['today']))


class StackTests(SignalCase):
    def test_a_signal_names_its_stack_when_several_could_match(self):
        c = Center(self.path.parent / 'alpha', create=False)
        s = c.state()['scenario']
        spike = {k: s[k] for k in ('artifact', 'scopes', 'requirements', 'providers')}
        c.command('add_stack', dict(definition=dict(spike, id='spike', title='Spike'), reviewers=[], reason='Test'), c.state()['version'])
        self.assertIn('several stacks', self.one('held', review_signal())['held_reason'])
        self.assertEqual('main', self.one('today', dict(review_signal(), stack='main'))['subject']['stack'])
        self.assertEqual('spike', self.one('today', dict(review_signal(), stack='spike'))['subject']['stack'])
        c.command('close_stack', dict(stack='spike', outcome='closed', absorbed_by=None, reason='Test'), c.state()['version'])
        self.assertIn('Spike was closed', self.one('held', dict(review_signal(), stack='spike'))['held_reason'])
        self.assertEqual('main', self.one('today', review_signal())['subject']['stack'])
        named = dict(review_signal(), id='again', stack='main')
        self.assertEqual({'again', review_signal()['id']}, set(self.one('today', review_signal(), named)['details']['signal_ids']))
        resolved = dict(review_signal(), id='done', observed_at='2042-03-10T09:40:00Z',
                        resolution=dict(status='resolved', authoritative=True, authority='Sam', reason='Settled'))
        self.assertEqual([], [c for c in self.view(named, resolved)['today'] if c['details'].get('signal_ids')])
        self.assertIn('Spike was closed', self.one('held', dict(decision_signal(), stack='spike'))['held_reason'])
        self.assertIn('no stack called gone', self.one('today', dict(decision_signal(), stack='gone'))['uncertainty'][-1])
        # A closed stack that stopped at an old revision does not take over an ask about the live one.
        c.command('reshape', dict(stack='main', new_revision='D', reason='Test'), c.state()['version'])
        moved = self.one('today', review_signal())
        self.assertEqual(('main', 'D'), (moved['subject']['stack'], moved['details']['current_revision']))

    def test_new_code_in_one_stack_keeps_notices_of_a_decision_together(self):
        c = Center(self.path.parent / 'alpha', create=False)
        s = c.state()['scenario']
        spike = {k: s[k] for k in ('artifact', 'scopes', 'requirements', 'providers')}
        c.command('add_stack', dict(definition=dict(spike, id='spike', title='Spike'), reviewers=[], reason='Test'), c.state()['version'])
        reshape = lambda stack, to: c.command('reshape', dict(stack=stack, new_revision=to, reason='Test'), c.state()['version'])
        reshape('main', 'D'), reshape('spike', 'E')
        notice = lambda sid, revision, **extra: dict(check_signal(), id=sid, revision=revision, decision_identity='stall',
                                                     facts=dict(status='stalled', stall_evidence='x', material=True), **extra)
        for old, new in ('ab', 'ba'):
            view = self.view(notice(old, 'C'), notice(new, 'D'))
            self.assertEqual([[new]], [x['details']['signal_ids'] for x in view['today'] if x['details'].get('signal_ids')])
            self.assertEqual([], view['warnings'])
        done = dict(notice('done', 'E', stack='spike'), observed_at='2042-03-10T09:40:00Z',
                    resolution=dict(status='resolved', authoritative=True, authority='Sam', reason='Settled'))
        for code in ('E', 'F'):
            view = self.view(notice('a', 'E'), done)
            self.assertFalse([x for x in view['today'] + view['held'] if x['details'].get('signal_ids')], code)
            reshape('spike', 'F' + code)

    def test_closing_a_stack_does_not_bring_back_what_was_settled(self):
        c = Center(self.path.parent / 'alpha', create=False)
        s = c.state()['scenario']
        spike = {k: s[k] for k in ('artifact', 'scopes', 'requirements', 'providers')}
        c.command('add_stack', dict(definition=dict(spike, id='spike', title='Spike'), reviewers=[], reason='Test'), c.state()['version'])
        c.command('close_stack', dict(stack='spike', outcome='closed', absorbed_by=None, reason='Test'), c.state()['version'])
        check = dict(check_signal(), stack='spike', decision_identity='stall', facts=dict(status='stalled', stall_evidence='x', material=True))
        done = dict(check, id='done', observed_at='2042-03-10T09:40:00Z',
                    resolution=dict(status='resolved', authoritative=True, authority='Sam', reason='Settled'))
        view = self.view(check, done)
        self.assertEqual([], view['held'])
        self.assertEqual([], view['warnings'])


class GroupingTests(SignalCase):
    def test_signals_for_one_decision_are_one_card(self):
        fix = dict(review_signal(), id='fixup', facts=dict(critical_fixups=True), next_move='Fix the labels.')
        for order in ([review_signal(), fix], [fix, review_signal()]):
            card = self.one('today', *order)
            self.assertEqual(['review-notice', 'fixup'], card['details']['signal_ids'])
            self.assertEqual('route', card['details']['action'])
            self.assertIn('Fix the labels.', card['details']['related_moves'])

    def test_without_a_shared_decision_they_stay_apart(self):
        one = review_signal()
        del one['decision_identity']
        self.assertEqual(2, len(self.view(one, dict(one, id='two'))['today']))
        self.assertEqual(2, len(self.view(review_signal(), dict(review_signal(), id='two', project_id='beta', reviewer_id='Reviewer beta'))['today']))

    def test_the_same_alias_for_two_approvals_stays_apart(self):
        source = Center(self.path.parent / 'alpha', create=False).state()['scenario']
        source['reviewers'].append(dict(id='second-seat', reviewer_id='Second reviewer', generation=1))
        source['requirements'].append(dict(source['requirements'][0], id='other-gate', seat='second-seat'))
        Center(self.path.parent / 'two', scenario=source)
        projects = json.loads(self.path.read_text())['projects']
        projects[0]['journal_dir'] = 'two'
        self.edit_config(projects=projects)
        second = dict(review_signal(), id='second', requirement_id='other-gate', seat='second-seat', reviewer_id='Second reviewer')
        self.assertEqual({'shell-functional', 'other-gate'}, {c['details']['requirement_id'] for c in self.view(review_signal(), second)['today']})

    def test_a_current_explicit_ask_leads_and_a_stale_one_never_does(self):
        inferred, explicit = review_signal(), dict(review_signal(), id='explicit', ask_origin='explicit', facts={}, next_move='Answer the review.')
        stale = dict(explicit, id='stale', **STALE)
        for flip in (1, -1):
            card = self.one('today', *[inferred, explicit][::flip])
            self.assertEqual(('explicit', 'review'), (card['asked'], card['details']['action']))
            card = self.one('today', *[inferred, stale][::flip])
            self.assertEqual(('inferred', 'route'), (card['asked'], card['details']['action']))
            self.assertIn('out of date', card['uncertainty'][-1])
            self.assertEqual({'review-notice', 'stale'}, {e['external_id'] for e in card['evidence'] if e['source'] == 'signals'})


class ReferenceTests(SignalCase):
    def test_only_allowed_https_addresses_become_links(self):
        config = load(self.path)
        make = lambda **r: reference(dict(dict(kind='doc'), **r), config)
        self.assertEqual('https://git.example.test/synthetic/repo/pull/4', make(kind='github_pr', repository='synthetic/repo', number=4)['href'])
        given = dict(kind='github_pr', repository='synthetic/repo', number=3, url='https://git.example.test/source/repo/pull/99#exact')
        self.assertEqual(given['url'], make(**given)['href'])
        for url in ('javascript:alert(1)', 'data:text/plain,x', 'https://u:secret@git.example.test/x', 'https://evil.test/x',
                    'https://git.example.test:444/x', 'https://git.example.test/\\evil', None, 42, {}, [], True):
            self.assertNotIn('href', make(url=url))
        for key in ('token', 'access_token', 'password', 'key', 'auth', 'api_key', 'secret', 'authorization'):
            r = make(url='https://git.example.test/x?' + key + '=SECRET', href='javascript:bad', malicious='SECRET')
            self.assertNotIn('href', r)
            self.assertNotIn('SECRET', json.dumps(r))
        self.assertEqual(dict(kind='run', id='opaque'), make(kind='run', id='opaque'))

    def test_a_bad_reference_does_not_hide_its_card(self):
        for raw in (None, 7, {}, dict(kind='doc'), dict(kind='doc', url={}), dict(kind='doc', label=['x'], id=4)):
            link = self.one('today', dict(decision_signal(), evidence=[raw]))['evidence'][0]['link']
            self.assertIsNone(link['href'])

    def test_preparation_refuses_an_existing_directory(self):
        with self.assertRaises(ValueError):
            prepare(self.path.parent)


if __name__ == '__main__':
    unittest.main()
