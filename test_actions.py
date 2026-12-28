"""What the person decides about a card, and when the card comes back."""
import contextlib
import io
import json
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from datetime import timedelta
from pathlib import Path
import contracts
import inbox
from clock import format_time
from dashboard import build_app
from inbox_test_fixtures import decision_signal, prepare_case, review_signal
from test_foundation import ServerCase
from test_inbox import ME, InboxCase, away, decision, observe, pull
from store import StoreBusy
from web import HttpError


class FakeRuns:
    """The parts of app.runs that card actions use."""

    def __init__(self, now):
        self.now = now
        self.started, self.runs, self.answered, self.refuse = [], {}, [], None

    def start(self, request, actor=None):
        if self.refuse:
            raise HttpError(409, self.refuse)
        self.started.append(request)
        run = 'run-' + contracts.digest(request['request_id'])[:12]
        self.runs.setdefault(run, dict(id=run, goal=request['goal'], status='running', detail='Reading', result=None, answers=[], problem=None, card_id=request['card_id'],
                                       question=None, created_at=format_time(self.now()), attempts=[dict(id=run + '.1')]))
        return self.runs[run]

    def view(self, watched=True):
        return dict(live=True, workers=[dict(name='test', starts=True)], runs=list(self.runs.values())[::-1])

    def silent_machines(self):
        return []

    def get(self, run_id):
        return self.runs[run_id]

    def act(self, run_id, action, body, actor=None):
        self.answered.append((run_id, action, body, actor))
        self.runs[run_id]['question']['answer'] = body['answer']


class ActionCase(InboxCase):
    count = 0

    def find(self, card_id):
        return next((c for c in self.app.actions.cards() if c['id'] == card_id), None)

    def seen(self, *observations):
        """Store these, and return the card of the first one with decisions applied."""
        self.store(*observations)
        o = observations[0]
        return next(c for c in self.app.actions.cards() if c['evidence'][0]['external_id'] == o['external_id'])

    def act(self, card, action, **body):
        ActionCase.count += 1
        base = dict(request_id='r' + str(self.count), evidence_key=card['evidence_key'])
        if card['decision']:
            base['decision'] = card['decision']['key']
        return self.app.actions.act(card['id'], action, dict(base, **body))['card']

    def refused(self, status, *args, **body):
        with self.assertRaises(HttpError) as caught:
            self.act(*args, **body)
        self.assertEqual(status, caught.exception.status, str(caught.exception))
        return caught.exception

    def events(self):
        return self.app.store.events(kind='card')

    def later(self, **time):
        self.app.clock.advance(self.app.clock.now() + timedelta(**time))
        return format_time(self.app.clock.now())


class DecidingTests(ActionCase):
    def test_each_action_takes_the_card_out_of_today_and_undo_brings_it_back(self):
        card = self.seen(observe('decision', decision(requester='Robin')))
        until = '2042-03-10T13:00:00Z'
        for action, body, text in [
                ('answer', dict(text='Two colours'), 'You answered: Two colours'), ('done', {}, 'You marked this done'),
                ('defer', dict(until=until), 'You put this off'), ('not_mine', dict(note='Ask the printer'), 'You said this is not yours'),
                ('hand_off', dict(to='Sam'), 'You handed this to Sam')]:
            with self.subTest(action):
                after = self.act(card, action, **body)
                self.assertEqual(('set_aside', text), (after['lane'], after['decision']['text']))
                self.assertEqual('today', next(c for c in inbox.cards(self.app) if c['id'] == card['id'])['lane'])
                card = self.act(after, 'undo')
                self.assertEqual(('today', None, None), (card['lane'], card['decision'], card['earlier']))
        event = self.events()[0]
        self.assertEqual(('card.answered', ME, card['id'], card['evidence_key']),
                         (event['kind'], event['actor'], event['payload']['card_id'], event['payload']['evidence_key']))

    def test_deciding_again_replaces_the_decision_and_the_card_stays_aside(self):
        card = self.seen(observe('decision', decision()))
        for action, body in (('defer', dict(until='2042-03-10T13:00:00Z')), ('hand_off', dict(to='Sam')), ('answer', dict(text='Sam says yes'))):
            card = self.act(card, action, **body)
            self.assertEqual(('set_aside', action), (card['lane'], card['decision']['action']))
        self.later(hours=4)
        self.assertEqual('set_aside', self.find(card['id'])['lane'])
        self.assertFalse(self.app.actions.packet(card['id'])['handed'][0]['out_of_date'])
        self.assertEqual('today', self.act(self.find(card['id']), 'undo')['lane'])

    def test_decisions_survive_a_restart(self):
        card = self.seen(observe('decision', decision()))
        self.act(card, 'answer', text='Yes')
        self.app = build_app(None, inbox_config=self.config)
        self.assertEqual('set_aside', self.find(card['id'])['lane'])

    def test_an_answer_clears_one_decision_and_a_newer_version_stays_visible(self):
        first = observe('decision', decision(), external_id='one')
        other = observe('decision', decision('Use thick paper?'), external_id='two')
        card = self.seen(first, other)
        self.act(card, 'answer', text='Yes')
        self.assertEqual(['two'], [c['evidence'][0]['external_id'] for c in self.app.actions.cards() if c['kind'] == 'decision' and c['lane'] == 'today'])
        again = self.seen(observe('decision', decision(due='2042-03-10T20:00:00Z'), external_id='one', observed_at='2042-03-10T09:45:00Z'))
        self.assertEqual((card['id'], 'today', None), (again['id'], again['lane'], again['decision']))
        self.assertEqual(('You answered: Yes', 'Since then: one changed (due).'), (again['earlier']['text'], again['earlier']['returned_because']))

    def test_reading_the_same_facts_again_does_not_bring_a_card_back(self):
        self.act(self.seen(observe('decision', decision())), 'done')
        self.assertEqual('set_aside', self.seen(observe('decision', decision(), observed_at='2042-03-10T09:50:00Z'))['lane'])

    def test_a_base_branch_that_moved_is_not_news(self):
        waiting = pull(reviewers=[('Robin', 'requested', None)])
        self.act(self.seen(observe('pull_request', waiting)), 'defer', until='2042-03-10T13:00:00Z')
        moved = self.seen(observe('pull_request', dict(waiting, behind_base=True, base_revision='b2'), observed_at='2042-03-10T09:45:00Z'))
        self.assertEqual('set_aside', moved['lane'])

    def test_a_return_to_an_earlier_state_is_news(self):
        """The same failure twice is two failures."""
        broken, fixed = pull(checks='failing', reviewers=[('Robin', 'approved', 'h2')]), pull(reviewers=[('Robin', 'approved', 'h2')])
        self.act(self.seen(observe('pull_request', broken)), 'done')
        self.store(observe('pull_request', fixed, observed_at='2042-03-10T09:40:00Z'))
        self.assertEqual(['Merge or schedule “Add the index”'], [c['title'] for c in self.app.actions.cards() if c['lane'] == 'today'
                                                               and c['kind'] in ('fix', 'merge')])
        self.assertEqual('today', self.seen(observe('pull_request', broken, observed_at='2042-03-10T09:50:00Z'))['lane'])

    def test_a_new_code_revision_brings_back_an_ask_about_the_code(self):
        about = dict(project='alpha', stack='main', revision='C')
        card = self.seen(observe('decision', decision(), about))
        self.act(card, 'answer', text='Yes')
        self.assertEqual('set_aside', self.find(card['id'])['lane'])
        self.command('alpha', 'reshape', new_revision='D', reason='Easier to review')
        again = self.find(card['id'])
        self.assertEqual(('today', 'You answered: Yes'), (again['lane'], again['earlier']['text']))

    def test_put_off_until_a_time_or_until_something_changes(self):
        card = self.seen(observe('decision', decision()))
        self.refused(400, card, 'defer', until='2042-03-10T10:00:00Z')
        self.refused(400, card, 'defer', until='tomorrow')
        self.act(card, 'defer', until='2042-03-10T13:00:00+01:00')
        self.later(minutes=119)
        self.assertEqual('set_aside', self.find(card['id'])['lane'])
        self.later(minutes=1)
        back = self.find(card['id'])
        self.assertEqual(('today', 'That time is up.'), (back['lane'], back['earlier']['returned_because']))

    def test_a_wait_that_becomes_your_step_returns_unless_it_is_not_yours(self):
        waiting = observe('dependency', dict(question='Is paper in stock?', status='waiting', holder='Sam', requester=ME, nudge_at='2042-03-10T12:00:00Z'))
        for action, lane in (('not_mine', 'set_aside'), ('done', 'today')):
            with self.subTest(action):
                card = self.seen(waiting)
                self.assertEqual('watch', card['lane'])
                self.act(card, action)
                clock, self.app.clock = self.app.clock, type(self.app.clock)(format_time(self.app.clock.now() + timedelta(hours=3)))
                self.assertEqual(lane, self.find(card['id'])['lane'])
                self.app.clock = clock
                if lane == 'set_aside':
                    self.act(self.find(card['id']), 'undo')

    def test_a_group_that_shrinks_keeps_its_decision_and_one_that_grows_does_not(self):
        def stack(*numbers, state='open'):
            return [observe('pull_request', pull('Part ' + n, reviewers=[('Robin', 'requested', None)]), CODE, external_id=n) for n in numbers]
        CODE = dict(project='alpha', stack='main')
        card = self.seen(*stack('1', '2'), away('Robin'))
        self.act(card, 'hand_off', to='Sam')
        self.store(observe('pull_request', pull('Part 1', state='merged'), CODE, external_id='1', observed_at='2042-03-10T09:40:00Z'))
        self.assertEqual('set_aside', self.find(card['id'])['lane'])
        self.store(*stack('3'))
        self.assertEqual(('today', 'Since then: 3 is new.'), (self.find(card['id'])['lane'], self.find(card['id'])['earlier']['returned_because']))


class SafetyTests(ActionCase):
    def test_a_repeat_changes_nothing_even_after_the_card_is_gone(self):
        card = self.seen(observe('decision', decision()))
        body = dict(request_id='same', evidence_key=card['evidence_key'], text='Yes')
        first = self.app.actions.act(card['id'], 'answer', body)
        self.assertEqual(first, self.app.actions.act(card['id'], 'answer', body))
        self.store(observe('decision', decision(status='resolved'), observed_at='2042-03-10T09:45:00Z'))
        self.assertIsNone(self.app.actions.act(card['id'], 'answer', body)['card'])
        self.assertIsNone(self.app.actions.act(card['id'], 'answer', dict(body, decision=self.events()[0]['key']))['card'])
        self.assertEqual(1, len(self.events()))
        with self.assertRaisesRegex(HttpError, 'already used for something different'):
            self.app.actions.act(card['id'], 'answer', dict(body, text='No'))

    def test_an_old_view_cannot_decide(self):
        card = self.seen(observe('decision', decision()))
        self.act(card, 'done')
        self.assertEqual('DECISION_CHANGED', self.refused(409, card, 'answer', text='Yes').body['code'])
        self.store(observe('decision', decision(due='2042-03-10T20:00:00Z'), observed_at='2042-03-10T09:45:00Z'))
        self.assertEqual('CARD_CHANGED', self.refused(409, card, 'done').body['code'])
        self.store(observe('decision', decision(status='resolved'), observed_at='2042-03-10T09:50:00Z'))
        self.assertEqual('CARD_GONE', self.refused(409, card, 'done').body['code'])
        self.assertEqual(['card.done', 'card.lapsed'], [e['kind'] for e in self.events()])

    def test_two_windows_at_the_same_moment_record_one_decision(self):
        card = self.seen(observe('decision', decision()))
        service, current = self.app.actions, self.app.actions._current

        def slow(card_id, request):     # The other window decides after this one has read the card.
            found = current(card_id, request)
            service._current = current
            self.act(card, 'answer', text='Yes')
            return found
        service._current = slow
        self.assertEqual('DECISION_CHANGED', self.refused(409, card, 'done').body['code'])
        self.assertEqual(['card.answered'], [e['kind'] for e in self.events()])

    def test_bad_requests_record_nothing(self):
        card = self.seen(observe('decision', decision()))
        for status, action, body in [(404, 'merge', {}), (400, 'answer', {}), (400, 'answer', dict(text=' ')), (400, 'answer', dict(text=3)),
                                     (400, 'done', dict(until='x')), (400, 'hand_off', dict(to=ME)), (400, 'done', dict(request_id='a b')),
                                     (400, 'hand_off', dict(to='Sam', packet=dict(other='x'))), (409, 'start_agent', dict(goal='Do it')),
                                     (409, 'undo', {}), (409, 'retry', {})]:
            with self.subTest(action=action, body=body):
                self.refused(status, card, action, **body)
        self.assertEqual([], self.events())

    def test_done_on_an_approval_does_not_approve(self):
        self.command('alpha', 'replace_reviewer', seat='owner', new_reviewer_id=ME, expected_generation=1, reason='Cover')
        card = next(c for c in self.app.actions.cards() if c['details'].get('gate', [None])[0] == 'alpha')
        before = self.app.project_facts('alpha')['stacks']
        after = self.act(card, 'done')
        self.assertIn('did not approve anything', after['decision']['reminder'])
        self.assertEqual(before, self.app.project_facts('alpha')['stacks'])

    def test_an_unreadable_store_shows_every_card_and_says_so(self):
        self.command('alpha', 'replace_reviewer', seat='owner', new_reviewer_id=ME, expected_generation=1, reason='Cover')
        self.app.store.path.write_bytes(b'not a database, but long enough to be read as one' * 40)
        view = inbox.view(self.app)
        self.assertTrue(view['today'])
        self.assertIn('DECISIONS_UNAVAILABLE', [w['code'] for w in view['warnings']])


class LongWaitTests(ActionCase):
    def on(self, day, *waits, **facts):
        """The card about what waits for Lee, whom the person asked on these days about pull requests of the same numbers."""
        self.app.clock.advance('2042-03-' + day + 'T10:00:00Z')
        self.store(*[dict(observe('pull_request', pull('Part ' + str(n), branch='part-' + str(n), reviewers=[('Lee', 'requested', None)], **facts), dict(project='alpha'),
                                  external_id='club/guide#' + str(n), observed_at='2042-03-' + day + 'T09:00:00Z'), changed_at='2042-03-0' + str(n) + 'T08:00:00Z') for n in waits])
        return next((c for c in self.app.actions.cards() if c['kind'] == 'ask'), None)

    def test_a_card_that_was_dealt_with_returns_after_a_week_of_silence(self):
        for action, body in (('done', {}), ('hand_off', dict(to='Sam'))):
            with self.subTest(action):
                self.setUp()
                self.act(self.on('10', 3, 4, 5), action, **body)
                self.assertEqual('set_aside', self.on('12', 4, 5)['lane'])
                self.assertEqual('set_aside', self.on('16', 3, 4, 5)['lane'])
                back = self.on('17', 3, 4, 5)
                self.assertEqual(('today', 'Another 7 days have passed without an answer.'), (back['lane'], back['earlier']['returned_because']))
                self.act(back, 'done')
                self.assertEqual('set_aside', self.on('20', 3, 4, 5)['lane'])

    def test_a_card_that_was_put_off_waits_for_its_time_or_a_new_wait(self):
        self.act(self.on('10', 3, 4), 'defer', until='2042-03-20T09:00:00Z')
        self.assertEqual('set_aside', self.on('19', 3, 4)['lane'])
        self.assertEqual('today', self.on('20', 3, 4)['lane'])
        self.act(self.on('20', 3, 4), 'defer', until='2042-03-28T09:00:00Z')
        self.assertEqual('today', self.on('21', 3, 4, 5)['lane'])

    def test_a_card_stays_dealt_with_while_the_waits_come_and_go(self):
        self.act(self.on('10', 3, 4), 'done')
        for day, checks in (('11', 'failing'), ('12', 'passing'), ('13', 'failing'), ('14', 'passing')):
            card = self.on(day, 3, checks=checks)
            self.assertEqual(None if checks == 'failing' else 'set_aside', card and card['lane'], day)


class AgentTests(ActionCase):
    def setUp(self):
        super().setUp()
        self.app.runs = self.runs = FakeRuns(lambda: self.app.clock.now())
        self.received, self.refuse = [], None
        self.app.add_answer_receiver('goals', self.receive)

    def receive(self, card, text, actor, key):
        if self.refuse:
            raise HttpError(409, self.refuse)
        self.received.append((card['details']['facts']['question'], text, actor, key))

    def goal(self, question='Rename the file?', **extra):
        return self.seen(observe('goal', dict(title='Finish the guide', status='needs_person', question=question), source='goals', **extra))

    def run_card(self, run, status, observed_at='2042-03-10T09:59:00Z', **facts):
        """What the runs feature would report for this run."""
        self.store(observe('run', dict(goal=run['goal'], status=status, attempt=run['id'] + '.1', **facts), external_id=run['id'],
                           source='runs', observed_at=observed_at))

    def test_an_answer_is_saved_and_then_passed_on_once(self):
        card = self.goal()
        self.assertEqual(['answer', 'defer', 'hand_off'], card['actions'])
        after = self.act(card, 'answer', text='Yes, rename it')
        self.assertEqual(('set_aside', True), (after['lane'], after['decision']['passed_on']))
        self.assertNotIn('undo', after['actions'])
        (question, text, actor, key), = self.received
        self.assertEqual(('Rename the file?', 'Yes, rename it', ME, after['decision']['key']), (question, text, actor, key))

    def test_an_answer_that_did_not_arrive_stays_in_today_and_can_be_sent_again(self):
        self.refuse, card = 'The goal is busy.', self.goal()
        error = self.refused(409, card, 'answer', text='Yes')
        self.assertEqual(('NOT_DELIVERED', 'Your answer is saved, but it was not accepted: The goal is busy.'), (error.body['code'], str(error)))
        waiting = self.find(card['id'])
        self.assertEqual(('today', False, 'retry'), (waiting['lane'], waiting['decision']['delivered'], waiting['actions'][0]))
        self.refuse = None
        self.assertEqual('set_aside', self.act(waiting, 'retry')['lane'])
        self.assertEqual([waiting['decision']['key']], [r[3] for r in self.received])

    def test_a_crash_after_saving_leaves_the_answer_visible_and_a_repeat_uses_the_same_key(self):
        card, service = self.goal(), self.app.actions
        body = dict(request_id='one', evidence_key=card['evidence_key'], text='Yes')
        deliver, service._deliver = service._deliver, lambda *args: (_ for _ in ()).throw(KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            service.act(card['id'], 'answer', body)
        service._deliver = deliver
        stuck = self.find(card['id'])
        self.assertEqual(('today', ['retry']), (stuck['lane'], stuck['actions']))      # The agent may have it, so nothing may contradict it.
        self.assertIn('may not have arrived', stuck['decision']['text'])
        service.act(card['id'], 'answer', body)
        service.act(card['id'], 'answer', body)
        self.assertEqual(1, len(self.received))
        self.assertEqual(['card.answered', 'card.delivery_started', 'card.delivery_started', 'card.delivered'], [e['kind'] for e in self.events()])

    def busy(self, first, last):
        """Another program holds the store at these writes, counted from now."""
        write, count = self.app.store.transaction, iter(range(1, 1000))

        def transaction():
            if first <= next(count) <= last:
                raise StoreBusy('Another process is writing. Try again.')
            return write()
        return mock.patch.object(self.app.store, 'transaction', transaction)

    def test_a_store_that_is_busy_for_a_moment_costs_the_person_nothing(self):
        for at in range(1, 5):
            with self.subTest(at=at):
                self.app.store.path.unlink(missing_ok=True)
                self.received.clear()
                card = self.goal()
                with mock.patch('actions.time.sleep'), self.busy(at, at + 1):
                    self.assertEqual('set_aside', self.act(card, 'answer', text='Yes')['lane'])
                self.assertEqual(1, len(self.received))
                self.assertEqual(['card.answered', 'card.delivery_started', 'card.delivered'], [e['kind'] for e in self.events()])

    def test_a_store_that_stays_busy_loses_no_decision_and_says_what_was_saved(self):
        for at, kinds in ((1, []), (3, ['card.answered']), (4, ['card.answered', 'card.delivery_started'])):
            with self.subTest(at=at):
                self.app.store.path.unlink(missing_ok=True)
                self.received.clear()
                card = self.goal()
                with mock.patch('actions.time.sleep'), self.busy(at, 1000), self.assertRaises((HttpError, StoreBusy)) as caught:
                    self.act(card, 'answer', text='Yes')
                self.assertEqual(kinds, [e['kind'] for e in self.events()])
                if not kinds:
                    self.assertIsInstance(caught.exception, StoreBusy)
                    self.assertEqual('set_aside', self.act(card, 'answer', text='Yes')['lane'])
                    continue
                self.assertEqual((503, 'NOT_DELIVERED'), (caught.exception.status, caught.exception.body['code']))
                self.assertIn('is saved', str(caught.exception))
                stuck = self.find(card['id'])
                self.assertEqual('today', stuck['lane'])
                self.assertIn('retry', stuck['actions'])
                self.assertEqual('set_aside', self.act(stuck, 'retry')['lane'])
                self.assertEqual(1, len({r[3] for r in self.received}))

    def test_only_a_refusal_by_the_receiver_proves_that_an_earlier_try_never_arrived(self):
        card, receive = self.goal(), self.app.answer_receivers['goals']

        def crash(*args):
            receive(*args)
            raise KeyboardInterrupt
        self.app.answer_receivers['goals'] = crash
        with self.assertRaises(KeyboardInterrupt):
            self.act(card, 'answer', text='Yes')
        del self.app.answer_receivers['goals']
        self.assertIn('may have arrived', str(self.refused(409, self.find(card['id']), 'retry')))
        stuck = self.find(card['id'])
        self.assertEqual((['retry'], True), (stuck['actions'], stuck['decision']['maybe_sent']))
        self.app.answer_receivers['goals'], self.refuse = receive, 'Busy.'
        self.refused(409, stuck, 'retry')
        self.assertIn('undo', self.find(card['id'])['actions'])

    def test_an_agent_that_may_have_started_stays_unknown_when_no_worker_answers(self):
        card = self.seen(observe('request', dict(title='Tidy the captions', status='pending', holder=ME), asked='explicit'))
        start = self.runs.start
        self.runs.start = lambda *args, **more: (_ for _ in ()).throw(KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.act(card, 'start_agent', goal='Tidy')
        self.runs.start, self.runs.refuse = start, 'No worker.'
        self.refused(409, self.find(card['id']), 'retry')
        self.assertEqual(['retry'], self.find(card['id'])['actions'])

    def test_a_late_answer_never_reaches_a_newer_question(self):
        self.refuse, card = 'Busy.', self.goal()
        self.refused(409, card, 'answer', text='Yes')
        self.refuse = None
        newer = self.goal('Delete the file?', observed_at='2042-03-10T09:45:00Z')
        self.assertEqual((None, 'today'), (newer['decision'], newer['lane']))
        self.assertNotIn('retry', newer['actions'])
        self.assertEqual([], self.received)

    def test_an_answer_arrives_although_the_runs_cannot_be_read(self):
        card = self.goal()
        with mock.patch.object(self.runs, 'view', side_effect=RuntimeError('No answer')), contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(self.act(card, 'answer', text='Yes')['decision']['passed_on'])
        self.assertEqual(1, len(self.received))

    def test_no_receiver_means_no_answer_button(self):
        del self.app.answer_receivers['goals']
        self.assertEqual(['defer', 'hand_off'], self.goal()['actions'])

    def test_an_agent_started_from_a_card_holds_it_and_returns_its_result(self):
        card = self.seen(observe('request', dict(title='Tidy the captions', status='pending', holder=ME), asked='explicit'))
        after = self.act(card, 'start_agent', goal='Tidy every caption', context='Keep the names')
        self.assertEqual(('set_aside', 'You started an agent on this'), (after['lane'], after['decision']['text']))
        self.assertNotIn('start_agent', after['actions'])
        request, = self.runs.started
        self.assertEqual(('alpha', card['id'], 'card'), (request['project'], request['card_id'], request['origin']))
        self.assertTrue(request['context'].startswith('Keep the names'))
        self.assertIn('Tidy the captions', request['context'])
        run, = self.runs.runs.values()
        # Changes that arrive while the agent works do not return the card.
        self.store(observe('request', dict(title='Tidy the captions', status='pending', holder=ME, due='2042-03-11T09:00:00Z'), asked='explicit',
                           observed_at='2042-03-10T09:45:00Z'))
        self.assertEqual('set_aside', self.find(card['id'])['lane'])
        run.update(status='succeeded', result=dict(summary='Tidied 12 captions'), ended_at='2042-03-10T09:59:00.000000Z')
        self.run_card(run, 'succeeded')
        cards = self.app.actions.cards()
        back = next(c for c in cards if c['id'] == card['id'])
        self.assertEqual(('today', 'Tidied 12 captions'), (back['lane'], back['runs'][0]['summary']))
        self.assertNotIn('run', [c['kind'] for c in cards])     # One card, not two.
        self.assertEqual('set_aside', self.act(back, 'done')['lane'])
        self.assertNotIn('run', [c['kind'] for c in self.app.actions.cards()])

    def test_a_result_read_on_the_card_it_came_from_is_not_new_later(self):
        for number, known in enumerate((None, 'opened', 'decided')):
            with self.subTest(known):
                title = 'Tidy page ' + str(number)
                ask = lambda status, minute: observe('request', dict(title=title, status=status, holder=ME), external_id=title, asked='explicit', observed_at='2042-03-10T09:%d:00Z' % minute)
                card = self.seen(ask('pending', 30))
                self.act(card, 'start_agent', goal=title)
                run = list(self.runs.runs.values())[-1]
                run.update(status='succeeded', result=dict(summary='Tidied'), ended_at='2042-03-10T09:59:00.000000Z')
                self.run_card(run, 'succeeded')
                if known == 'opened':
                    inbox.mark_seen(self.app, dict(cards=[card['evidence_key']]))
                if known == 'decided':
                    self.act(self.find(card['id']), 'done')
                self.store(ask('complete', 45))
                shown = [c for c in self.app.actions.cards() if c['kind'] == 'run' and title in c['title']]
                self.assertEqual([known is not None], [c['details']['result']['seen'] for c in shown])

    def test_no_second_agent_is_offered_until_the_work_of_the_first_is_read(self):
        def at(clock):
            return '2042-03-10T' + clock + ':00.000000Z'

        def code(head, read, changed=None):
            return dict(observe('pull_request', pull(head=head, reviewers=[('Kim', 'changes_requested', 'h1')]), external_id='club/guide#7',
                                source='forge'), observed_at=at(read), changed_at=changed and at(changed))
        for name, head, read, changed, action, offered in (
                ('not read since', 'h1', '09:45', None, 'fix', False), ('it pushed nothing', 'h1', '10:05', None, 'fix', True),
                ('it pushed', 'h2', '10:05', '09:58', 'nudge', True), ('its push was read at once', 'h2', '09:50', None, 'nudge', False),
                ('someone else pushed afterwards', 'h2', '10:05', '10:01', 'fix', True), ('whose push is unknown', 'h2', '10:05', None, 'fix', True)):
            with self.subTest(name):
                self.app.store.path.unlink(missing_ok=True)
                self.runs.runs.clear()
                card = self.seen(code('h1', '09:40'))
                self.assertIn('start_agent', card['actions'])
                self.act(card, 'start_agent', goal='Answer Kim')
                run, = self.runs.runs.values()
                run.update(status='succeeded', result=dict(summary='Renamed it'), ended_at=at('09:59'))
                self.store(code(head, read, changed))
                back = self.find(card['id'])
                self.assertEqual(('today', action, offered), (back['lane'], back['details']['action'], 'start_agent' in back['actions']))

    def test_an_agent_that_was_to_find_another_reviewer_answers_no_review(self):
        def code(head, at):
            return dict(observe('pull_request', pull(head=head, reviewers=[('Kim', 'changes_requested', 'h1'), ('Lee', 'requested', None)]),
                                external_id='club/guide#7', source='forge'), observed_at=at)
        self.store(code('h1', '2042-03-10T09:40:00.000000Z'), away('Lee'))
        cards = {c['details']['action']: c for c in self.app.actions.cards()}
        self.act(cards['route'], 'start_agent', goal='Find someone else')
        run, = self.runs.runs.values()
        run.update(status='succeeded', result=dict(summary='Sam can do it'), ended_at='2042-03-10T09:55:00.000000Z')
        self.store(code('h2', '2042-03-10T09:50:00.000000Z'))
        self.assertEqual('fix', self.find(cards['fix']['id'])['details']['action'])

    def test_no_agent_is_offered_for_what_a_goal_is_fixing(self):
        broken = observe('pull_request', pull(checks='failing'), external_id='club/guide#7', source='forge')
        self.assertIn('start_agent', self.seen(broken)['actions'])
        self.store(observe('goal', dict(title='Land it', status='working', handles=[dict(source='forge', external_id='club/guide#7', action='fix')]), source='goals'))
        self.assertNotIn('start_agent', self.seen(broken)['actions'])

    def test_an_agent_that_fails_after_the_card_was_dealt_with_is_still_shown(self):
        card = self.seen(observe('request', dict(title='Tidy the captions', status='pending', holder=ME), asked='explicit'))
        self.act(self.act(card, 'start_agent', goal='Tidy'), 'done')
        run, = self.runs.runs.values()
        self.later(minutes=10)
        run.update(status='failed', ended_at=format_time(self.app.clock.now()))
        self.run_card(run, 'failed')
        shown = {c['kind']: c['lane'] for c in self.app.actions.cards() if c['kind'] != 'approval'}
        self.assertEqual({'request': 'set_aside', 'run': 'today'}, shown)

    def test_two_results_of_a_card_that_is_gone_are_one_card(self):
        request = dict(title='Tidy the captions', status='pending', holder=ME)
        card = self.seen(observe('request', request, asked='explicit'))
        for goal in ('Tidy', 'Tidy the rest'):
            self.act(self.find(card['id']), 'start_agent', goal=goal)
            self.later(minutes=1)
            run = list(self.runs.runs.values())[-1]
            run.update(status='succeeded', result=dict(summary='Done'), ended_at=format_time(self.app.clock.now()))
            self.run_card(run, 'succeeded', run['ended_at'])
            self.later(minutes=1)
        self.store(observe('request', dict(request, status='complete'), asked='explicit', observed_at=format_time(self.app.clock.now())))
        cards = self.app.actions.cards()
        self.assertNotIn(card['id'], [c['id'] for c in cards])
        self.assertEqual([run['id']], [c['evidence'][0]['external_id'] for c in cards if c['kind'] == 'run'])

    def test_an_unexpected_failure_says_that_the_answer_is_saved(self):
        card = self.goal()
        self.app.answer_receivers['goals'] = lambda *args: {}['missing']
        with contextlib.redirect_stderr(io.StringIO()):
            error = self.refused(500, card, 'answer', text='x' * 3000)
        self.assertIn('It is saved', str(error))
        stuck = self.find(card['id'])
        self.assertEqual(['retry'], stuck['actions'])
        self.assertIn('x' * 3000, stuck['decision']['text'])

    def test_a_delivered_answer_cannot_be_replaced_or_forgotten(self):
        card = self.act(self.goal(), 'answer', text='Yes')
        self.assertEqual([], card['actions'])
        for action, body in (('answer', dict(text='No')), ('undo', {}), ('defer', dict(until='2042-03-10T13:00:00Z'))):
            self.refused(409, card, action, **body)
        self.assertEqual(['Yes'], [r[1] for r in self.received])

    def test_nothing_can_be_undone_while_an_answer_is_on_its_way(self):
        card, tried = self.goal(), []

        def receive(*args):
            now = self.find(card['id'])
            tried.append((now['actions'], self.refused(409, now, 'undo').status))
        self.app.answer_receivers['goals'] = receive
        self.assertEqual('set_aside', self.act(card, 'answer', text='Yes')['lane'])
        self.assertEqual([(['retry'], 409)], tried)

    def test_an_undo_that_races_with_delivery_loses(self):
        self.refuse, card = 'Busy.', self.goal()
        self.refused(409, card, 'answer', text='Yes')
        self.refuse, stuck = None, self.find(card['id'])
        self.assertIn('undo', stuck['actions'])
        service, current = self.app.actions, self.app.actions._current

        def slow(card_id, request):
            found = current(card_id, request)
            service._current = current
            self.act(stuck, 'retry')
            return found
        service._current = slow
        self.refused(409, stuck, 'undo')
        self.assertEqual('set_aside', self.find(card['id'])['lane'])

    def test_a_decision_that_lapsed_does_not_hide_the_card_again(self):
        """A goal takes on a failure that was marked done, and then gives up."""
        broken = observe('pull_request', pull(checks='failing'), external_id='club/guide#7')
        goal = lambda status, at, handles: observe('goal', dict(title='Finish', status=status, handles=handles), source='goals', external_id='g', observed_at=at)
        fix = lambda: next(c for c in self.app.actions.cards() if c['kind'] == 'fix')
        self.store(broken)
        self.act(fix(), 'done')
        self.assertEqual('set_aside', fix()['lane'])
        self.store(goal('working', '2042-03-10T09:40:00Z', [dict(source='notes', external_id='club/guide#7', action='fix')]))
        self.assertEqual('watch', fix()['lane'])
        self.store(goal('stopped', '2042-03-10T09:50:00Z', []))
        self.assertEqual(('today', 'Since then: g is new.'), (fix()['lane'], fix()['earlier']['returned_because']))

    def test_a_lost_agent_shows_its_own_card_and_a_failed_one_is_never_hidden_in_watch(self):
        card = self.seen(observe('dependency', dict(question='Is paper in stock?', status='waiting', holder='Sam', requester=ME)))
        self.assertEqual('watch', card['lane'])
        self.act(card, 'start_agent', goal='Look at the shop page')
        run, = self.runs.runs.values()
        for status, lane in (('lost', 'set_aside'), ('failed', 'watch')):
            with self.subTest(status):
                run['status'] = status
                self.run_card(run, status, '2042-03-10T09:5' + str(len(status)) + ':00Z')
                self.assertEqual((lane, ['today']), (self.find(card['id'])['lane'],
                                                     [c['lane'] for c in self.app.actions.cards() if c['kind'] == 'run']))

    def test_an_agent_that_did_not_start_leaves_the_card_in_today(self):
        card = self.seen(observe('request', dict(title='Tidy the captions', status='pending', holder=ME), asked='explicit'))
        self.runs.refuse = 'No worker.'
        self.refused(409, card, 'start_agent', goal='Tidy')
        stuck = self.find(card['id'])
        self.assertEqual(('today', 'You asked for an agent, but it has not started'), (stuck['lane'], stuck['decision']['text']))
        self.runs.refuse = None
        self.assertEqual('set_aside', self.act(stuck, 'retry')['lane'])

    def test_a_run_gets_the_answer_only_for_the_question_that_was_shown(self):
        from actions import answer_run
        receive = answer_run(self.app)
        run = self.runs.start(dict(request_id='x', goal='Tidy', card_id=None))
        run['question'] = dict(id='q1', text='Which size?', answer=None)
        self.run_card(run, 'waiting_for_person', question='Which size?')
        card = next(c for c in inbox.cards(self.app) if c['kind'] == 'run')
        receive(card, 'Large', ME, 'k')
        receive(card, 'Large', ME, 'k')
        self.assertEqual([(run['id'], 'answer', dict(attempt=run['id'] + '.1', question='q1', answer='Large'), ME)], self.runs.answered)
        run['question'] = dict(id='q2', text='Which colour?', answer=None)
        with self.assertRaisesRegex(HttpError, 'no longer open'):
            receive(card, 'Large', ME, 'k2')


class PacketTests(ActionCase):
    def test_a_replacement_reviewer_gets_the_exact_decision_and_only_the_routing_ask_clears(self):
        title = 'Add the index'
        card = self.seen(observe('pull_request', pull(title, checks='failing', reviewers=[('Robin', 'requested', None)]),
                                 external_id='club/guide#7', link=dict(label='club/guide #7', url='https://git.example.test/club/guide/pull/7')),
                         away('Robin', link=dict(label='Calendar', id='cal')))
        mine = [c for c in self.app.actions.cards() if c['evidence'][0]['external_id'] == 'club/guide#7']
        route, fix = (next(c for c in mine if c['kind'] == kind) for kind in ('route', 'fix'))
        self.act(route, 'hand_off', to='Sam', note='You know this area.', packet=dict(why='Readers cannot find a constellation.', after=''))
        self.assertEqual(('set_aside', 'today'), (self.find(route['id'])['lane'], self.find(fix['id'])['lane']))
        found = self.app.actions.packet(route['id'])
        text = found['handed'][0]['text']
        for part in ('- For: Sam', '- From: ' + ME, 'Review “Add the index” at commit h2, and approve it or ask for changes.', 'You know this area.',
                     '## Why this exists\n\nReaders cannot find a constellation.', '[club/guide #7](https://git.example.test/club/guide/pull/7)',
                     'Checks: failing', 'Not recorded: what changed, what did not change, what must be true first.'):
            self.assertIn(part, text)
        for private in ('away', 'Calendar', 'P0', 'Find another reviewer'):
            self.assertNotIn(private, text)
        self.assertFalse(found['handed'][0]['out_of_date'])
        self.store(observe('pull_request', pull(title, head='h3', checks='failing', reviewers=[('Robin', 'requested', None)]),
                           external_id='club/guide#7', observed_at='2042-03-10T09:45:00Z'))
        found = self.app.actions.packet(route['id'])
        self.assertTrue(found['handed'][0]['out_of_date'])
        self.assertEqual(text, found['handed'][0]['text'])
        self.assertIn('at commit h3', found['text'])

    def test_a_project_approval_uses_what_the_project_recorded(self):
        facts = self.app.project_facts('alpha')
        gate = facts['stacks'][0]['gates'][0]
        change = dict(id='A', title='Add the index', intent='Readers need one', patch='One new page', prerequisites=['PARSER'],
                      after_merge='Nothing visible', intermediate_expectation='Old pages stay as they are')
        gate.update(changes=[change], evidence=[dict(id='e1', kind='executable', summary='It opens', observed_at='D2')])
        self.app.project_facts = lambda pid: facts
        card = next(c for c in self.app.actions.cards() if c['details'].get('gate'))
        text = self.app.actions.packet(card['id'])['text']
        for part in ('at revision C, or hold it back and say why.', 'Readers need one', 'One new page', 'Old pages stay as they are',
                     'Add the index: needs PARSER first', 'Nothing visible', 'executable: It opens, as of D2'):
            self.assertIn(part, text)
        self.assertNotIn('Not recorded', text)

    def test_a_pull_request_packet_uses_what_the_linked_stack_entry_records(self):
        facts = self.app.project_facts('alpha')
        entry = lambda name, title, **said: dict(dict(id=name, title=title, intent=None, patch=None, prerequisites=None, after_merge=None,
                                                      intermediate_expectation=None, pull_request=None, url=None), **said)
        facts['stacks'][0]['pull_requests'] = [
            entry('PARSER', 'Read the entries', pull_request='club/guide#6'),
            entry('INDEX', 'Add the index', intent='Readers need one', patch='One new page', prerequisites=['PARSER'], after_merge='Nothing visible',
                  intermediate_expectation='Old pages stay as they are')]
        self.app.project_facts = lambda pid: facts if pid == 'alpha' else dict(facts, project=pid, stacks=[], merge_order=None)
        link = lambda n: dict(label='club/guide #' + n, url='https://git.example.test/club/guide/pull/' + n)
        waiting = lambda n, title, author='Robin', reviewer=ME: observe('pull_request', pull(title, author=author, reviewers=[(reviewer, 'requested', None)]),
                                           external_id='club/guide#' + n, link=link(n))
        for linked in (dict(pull_request='Club/Guide#7'), dict(pull_request=link('7')['url'] + '/files'), dict(url=link('7')['url'])):
            with self.subTest(linked):
                facts['stacks'][0]['pull_requests'][1].update(dict(pull_request=None, url=None), **linked)
                text = self.app.actions.packet(self.seen(waiting('7', 'Add the index'))['id'])['text']
                for part in ('Readers need one', 'One new page', 'Add the index: needs Read the entries (club/guide#6) first',
                             'Nothing visible', 'Old pages stay as they are'):
                    self.assertIn(part, text)
                self.assertNotIn('ot recorded', text)
        group = self.seen(*(dict(waiting(n, title, ME, 'Robin'), observed_at='2042-03-10T09:45:00Z') for n, title in (('7', 'Add the index'), ('8', 'Add the map'))))
        text = self.app.actions.packet(group['id'])['text']
        self.assertIn('- Add the index: One new page\n- Add the map: not recorded', text)

    def test_a_packet_never_borrows_from_another_stack_or_pull_request(self):
        facts, link = self.app.project_facts('alpha'), lambda n: 'https://git.example.test/club/guide/pull/' + n
        entry = lambda name, title, **said: dict(dict(id=name, title=title, intent='Why ' + title, patch=None, prerequisites=None, after_merge=None,
                                                      intermediate_expectation=None, pull_request=None, url=None), **said)
        first = facts['stacks'][0]
        first['pull_requests'] = [entry('P1', 'the parser', pull_request='club/guide#1'), entry('P2', 'the index', pull_request='club/guide#7', url=link('8'), prerequisites=['P1']),
                                  entry('P4', 'elsewhere', url='https://other.example.test/club/guide/pull/9')]
        other = dict(first, id='other', gates=[], pull_requests=[entry('P1', 'the wrong parser', pull_request='club/guide#2'), entry('P3', 'the map', url=link('8'))])
        facts['stacks'] = [first, other]
        self.app.project_facts = lambda pid: facts if pid == 'alpha' else dict(facts, project=pid, stacks=[], merge_order=None)

        def text(o):
            return self.app.actions.packet(self.seen(o)['id'])['text']

        def reviewed(n):
            return text(observe('pull_request', pull('Part ' + n, author='Robin', reviewers=[(ME, 'requested', None)]), external_id='club/guide#' + n,
                                link=dict(label='it', url=link(n))))
        self.assertIn('needs the parser (club/guide#1) first', reviewed('7'))
        self.assertIn('Why the map', reviewed('8'))
        self.assertNotIn('Why elsewhere', reviewed('9'))
        self.assertNotIn('Why the index', text(observe('decision', decision('Who pays for paper?'), link=dict(label='it', url=link('7')))))
        first['gates'][0]['changes'] = first['pull_requests'][1:2]
        gate = next(c for c in self.app.actions.cards() if c['details'].get('gate'))
        self.assertIn('needs the parser (club/guide#1) first', self.app.actions.packet(gate['id'])['text'])

        item = lambda ref, **more: dict(dict(ref=ref, title=ref, owner=ME, step='merge', person=ME, status='approved', checks='passing', unblocks=0,
                                             url=None, pull_request=None), **more)
        facts['merge_order'] = dict(remaining=3, problems=[], next=[item(first['id'] + '/P4'), item('plan/x', pull_request='club/guide#1'), item('plan/y')])
        card = next(c for c in self.app.actions.cards() if c['kind'] == 'next')
        self.assertIn('- elsewhere: Why elsewhere\n- the parser: Why the parser\n- plan/y: not recorded', self.app.actions.packet(card['id'])['text'])

    def test_an_unsafe_link_is_not_passed_on(self):
        card = self.seen(observe('decision', decision(), link=dict(label='Notes', url='https://elsewhere.example/x')))
        self.assertNotIn('elsewhere', self.app.actions.packet(card['id'])['text'])


    def test_private_notes_and_reasons_never_reach_the_packet(self):
        note = dict(decision_signal(), next_move='Tell Sam quietly that this is late.', why_now='Private reason.',
                    evidence=[dict(kind='thread', id='private-thread')])
        gone = dict(review_signal(), expires_at='2042-03-10T09:45:00Z', evidence=[dict(kind='doc', id='private-calendar', label='Calendar of Robin')])
        (self.config.parent / 'signals.json').write_text(json.dumps(dict(version=1, signals=[note, gone])))
        self.seen(observe('pull_request', pull(author='Robin', reviewers=[('team/web', 'requested', None)])))
        cards = self.app.actions.cards()
        self.assertTrue(any('quietly' in c['title'] for c in cards))
        text = '\n'.join(self.app.actions.packet(c['id'])['text'] for c in cards)
        for private in ('quietly', 'Private', 'private-', 'Calendar', 'actor_aliases'):
            self.assertNotIn(private, text)

    def test_a_hold_is_settled_and_not_approved_and_gaps_are_named(self):
        facts = self.app.project_facts('alpha')
        gate = facts['stacks'][0]['gates'][0]
        change = lambda title, **said: dict(dict(id=title, title=title, intent=None, patch=None, prerequisites=None, after_merge=None,
                                                 intermediate_expectation=None), **said)
        gate.update(disposition='withheld', reason='No large print', evidence=[], changes=[change('One', intent='Readers ask'), change('Two', prerequisites=[])])
        self.app.project_facts = lambda pid: facts
        text = self.app.actions.packet(next(c for c in self.app.actions.cards() if c['details'].get('gate'))['id'])['text']
        self.assertIn('Settle what holds back', text)
        self.assertIn('held it back: No large print', text)
        self.assertNotIn('Approve', text)
        self.assertIn('- One: Readers ask\n- Two: not recorded', text)
        self.assertIn('- One: not recorded\n- Two: needs no other pull request', text)

    def test_a_review_of_older_code_is_not_shown_as_one_of_this_code(self):
        reviews = [('Robin', 'approved', 'h1'), ('Kim', 'approved', 'h2'), ('Lee', 'changes_requested', None)]
        card = self.seen(observe('pull_request', pull(checks='failing', reviewers=reviews)))
        text = self.app.actions.packet(card['id'])['text']
        self.assertIn('Approved by: Robin (for older code, at commit h1) and Kim\n', text)
        self.assertIn('Changes asked for by: Lee (it is not known for which version of the code)', text)

    def test_merge_order_steps_are_named(self):
        facts = self.app.project_facts('alpha')
        item = lambda ref: dict(ref=ref, title='Part ' + ref, owner=ME, step='merge', person=ME, status='approved', checks='passing', unblocks=0, url=None)
        facts['merge_order'] = dict(remaining=2, problems=[], next=[item('a'), item('b')])
        self.app.project_facts = lambda pid: facts if pid == 'alpha' else dict(facts, project=pid, merge_order=None, stacks=[])
        card = next(c for c in self.app.actions.cards() if c['kind'] == 'next')
        self.assertIn('- Part a (a)\n- Part b (b)', self.app.actions.packet(card['id'])['text'])


class RealAgentTests(unittest.TestCase):
    def test_an_agent_started_from_a_card_asks_on_today_and_returns_its_result(self):
        with tempfile.TemporaryDirectory() as directory:
            config = prepare_case(Path(directory) / 'case')
            settings = json.loads(config.read_text())
            del settings['as_of']
            settings['runs'] = dict(heartbeat_seconds=0.05, workers=[dict(name='laptop', fake=True)])
            config.write_text(json.dumps(settings))
            app = build_app(None, inbox_config=config)
            self.addCleanup(app.close)
            count = iter(range(100))

            def act(card, action, **body):
                extra = {'decision': card['decision']['key']} if card['decision'] else {}
                app.actions.act(card['id'], action, dict(body, request_id='r' + str(next(count)), evidence_key=card['evidence_key'], **extra))

            def wait(found):
                for _ in range(400):
                    card = next((c for c in app.actions.cards() if found(c)), None)
                    if card:
                        return card
                    time.sleep(0.05)
                self.fail('Nothing happened in time')
            card = app.actions.cards()[0]
            act(card, 'start_agent', goal='Look into it [ask]')
            act(wait(lambda c: c['kind'] == 'run' and 'answer' in c['actions']), 'answer', text='Go on')
            back = wait(lambda c: c['id'] == card['id'] and c['lane'] != 'set_aside')
            self.assertEqual('succeeded', back['runs'][0]['status'])
            self.assertIn('Go on', back['runs'][0]['summary'])
            self.assertNotIn('run', [c['kind'] for c in app.actions.cards()])


class SameQuestionTests(unittest.TestCase):
    """One answer for every agent that waits for it, with real stand-in agents."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = prepare_case(Path(directory.name) / 'case')
        settings = json.loads(config.read_text())
        del settings['as_of']
        settings['runs'] = dict(heartbeat_seconds=0.05, workers=[dict(name='laptop', fake=True)])
        config.write_text(json.dumps(settings))
        self.config, self.count, self.agents = config, 0, []
        begin = subprocess.Popen

        def remember(*args, **kwargs):
            self.agents.append(begin(*args, **kwargs))
            return self.agents[-1]
        patch = mock.patch('runs_adapter.subprocess.Popen', remember)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.end_agents)
        self.open()
        self.decide()

    def open(self):
        self.app = build_app(None, inbox_config=self.config)
        self.addCleanup(self.app.close)

    def end_agents(self):
        """Agents outlive the app, and may write until their process is gone. What the app shows of them does not prove that."""
        self.app.runs.wait()
        for agent in self.agents:
            agent.kill()
            agent.wait()

    def decide(self, question='Expire the loans after 7 or 10 days?', **facts):
        o = observe('decision', decision(question, **facts), external_id='expiry', observed_at=format_time(self.app.clock.now()))
        self.app.store.record_refresh('notes', [o])

    def slow_agents(self):
        """Agents ask only after a second, so that a test can do something before."""
        self.app.close()
        self.config.write_text(self.config.read_text().replace('"heartbeat_seconds": 0.05', '"heartbeat_seconds": 1'))
        self.open()

    def start(self, goal, project='alpha'):
        self.count += 1
        return self.app.runs.start(dict(request_id='run' + str(self.count), project=project, goal=goal))['id']

    def wait(self, found):
        for _ in range(400):
            result = found()
            if result:
                return result
            time.sleep(0.05)
        self.fail('Nothing happened in time')

    def asked(self, run):
        """The card of this run, once it waits for the person."""
        return self.wait(lambda: next((c for c in self.app.actions.cards() if c['kind'] == 'run' and c['evidence'][0]['external_id'] == run
                                       and 'answer' in c['actions']), None))

    def ended(self, run):
        return self.wait(lambda: (self.app.runs.get(run)['result'] or {}).get('summary'))

    def card(self):
        return next(c for c in self.app.actions.cards() if c['evidence'][0]['external_id'] == 'expiry')

    def act(self, card, action, **body):
        self.count += 1
        extra = {'decision': card['decision']['key']} if card['decision'] else {}
        return self.app.actions.act(card['id'], action, dict(body, request_id='r' + str(self.count), evidence_key=card['evidence_key'], **extra))['card']

    def test_an_answer_reaches_every_agent_that_waits_for_the_decision_and_no_other(self):
        waiting, other = [self.start('Loans [decision]'), self.start('Notices [decision]')], self.start('Count [ask]')
        far = self.start('Elsewhere [ask]', 'beta')
        for run in (*waiting, other, far):
            self.asked(run)
        self.assertEqual([True, True], [s['linked'] for s in self.card()['same_question']])
        after = self.act(self.card(), 'answer', text='10 days')
        self.assertEqual(('set_aside', []), (after['lane'], after['actions']))      # Two agents have it, so it cannot be taken back.
        for run in waiting:
            self.assertIn('Answer used: 10 days', self.ended(run))
        self.assertEqual({'arrived'}, {s['state'] for s in self.card()['decision']['shared']})
        self.assertEqual({'Loans [decision]', 'Notices [decision]'}, {s['title'] for s in self.card()['decision']['shared']})
        self.assertIsNone(self.app.runs.get(other)['question']['answer'])
        self.assertIsNone(self.app.runs.get(far)['question']['answer'])

    def test_answering_one_agent_settles_the_decision_and_the_other_agents(self):
        for from_page in (False, True):
            with self.subTest(from_page=from_page):
                self.decide('Expire the ' + ('cards' if from_page else 'loans') + ' after 7 or 10 days?')
                first, second = self.start('Loans [decision]'), self.start('Notices [decision]')
                card = self.asked(first)
                self.asked(second)
                if from_page:
                    run = self.app.runs.get(first)
                    self.app.runs.act(first, 'answer', dict(attempt=run['attempts'][-1]['id'], question='q1', answer='10 days'))
                    for _ in range(2):
                        self.app.actions.catch_up(self.app.runs.view())
                else:
                    self.act(card, 'answer', text='10 days')
                self.assertEqual('You answered: 10 days', self.card()['decision']['text'])
                self.assertIn('Answer used: 10 days', self.ended(second))

    def test_an_agent_that_asks_after_the_decision_gets_the_answer_once_even_after_a_restart(self):
        self.slow_agents()
        run = self.start('Loans [decision]')
        self.act(self.card(), 'answer', text='10 days')
        self.app.close()
        self.open()
        self.asked(run)
        for _ in range(3):
            self.app.actions.catch_up(self.app.runs.view())
        self.assertIn('Answer used: 10 days', self.ended(run))
        self.assertEqual(2, len(self.app.store.events(kind='card.answered')))

    def test_an_answer_that_was_taken_back_is_not_passed_on_later(self):
        self.slow_agents()
        run = self.start('Loans [decision]')
        self.act(self.act(self.card(), 'answer', text='10 days'), 'undo')
        self.asked(run)
        self.app.actions.catch_up(self.app.runs.view())
        self.assertIsNone(self.app.runs.get(run)['question']['answer'])

    def test_a_decision_with_other_words_is_another_question(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        self.decide('Delete the old loans?')
        self.assertEqual([], self.card()['same_question'])
        self.act(self.card(), 'answer', text='Yes')
        self.app.actions.catch_up(self.app.runs.view())
        self.assertIsNone(self.app.runs.get(run)['question']['answer'])

    def test_a_question_that_only_reads_alike_gets_the_answer_only_if_the_person_says_so(self):
        run = self.start('Count [ask]')
        self.asked(run)
        self.decide('Does the count include zero?')
        offer, = self.card()['same_question']
        self.assertEqual((False, 'Should the count include zero?', 'Count [ask]'), (offer['linked'], offer['question'], offer['agent']))
        with self.assertRaises(HttpError) as caught:
            self.act(self.card(), 'answer', text='Yes', also=[dict(card=offer['card'], evidence_key='older')])
        self.assertEqual('CARD_CHANGED', caught.exception.body['code'])
        self.assertEqual([], self.app.store.events(kind='card'))
        after = self.act(self.card(), 'answer', text='Yes')
        self.assertIsNone(self.app.runs.get(run)['question']['answer'])
        self.assertEqual([dict(question='Does the count include zero?', answer='Yes', project=None)], self.asked(run)['answered_before'])
        self.act(after, 'undo')
        self.act(self.card(), 'answer', text='No', also=[dict(card=offer['card'], evidence_key=offer['evidence_key'])])
        self.assertIn('Answer used: No', self.ended(run))

    def test_an_agent_that_refuses_the_answer_keeps_its_own_card(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        receive, self.app.answer_receivers['runs'] = self.app.answer_receivers['runs'], lambda *args: (_ for _ in ()).throw(HttpError(409, 'Busy.'))
        after = self.act(self.card(), 'answer', text='10 days')
        self.assertEqual((['refused'], 'set_aside'), ([s['state'] for s in after['decision']['shared']], after['lane']))
        self.app.answer_receivers['runs'] = receive
        card = self.asked(run)
        self.assertEqual(('today', 'retry'), (card['lane'], card['actions'][0]))
        self.act(card, 'retry')
        self.assertIn('Answer used: 10 days', self.ended(run))

    def test_a_card_that_was_put_off_still_gets_the_answer(self):
        run = self.start('Loans [decision]')
        self.act(self.asked(run), 'defer', until='2999-01-01T00:00:00Z')
        self.act(self.card(), 'answer', text='10 days')
        self.assertIn('Answer used: 10 days', self.ended(run))

    def answer_on_agents_page(self, run, text):
        shown = self.wait(lambda: self.app.runs.get(run) if (self.app.runs.get(run)['question'] or {}).get('asked_at') else None)
        self.app.runs.act(run, 'answer', dict(attempt=shown['attempts'][-1]['id'], question=shown['question']['id'], answer=text))
        self.catch_up()

    def test_an_answer_from_the_agents_page_settles_the_decision_even_if_the_store_was_busy(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        self.app.runs.act(run, 'answer', dict(attempt=self.app.runs.get(run)['attempts'][-1]['id'], question='q1', answer='10 days'))
        self.ended(run)
        view = self.app.runs.view()
        with mock.patch('actions.time.sleep'), mock.patch.object(self.app.store, 'transaction', side_effect=StoreBusy('Busy.')):
            self.app.actions.catch_up(view)
        self.assertIsNone(self.card()['decision'])
        self.app.actions.catch_up(view)
        self.assertEqual('You answered: 10 days', self.card()['decision']['text'])

    def test_an_agent_that_has_the_answer_is_not_said_to_have_refused_it(self):
        run = self.start('Count [ask]')
        card, act = self.asked(run), self.app.runs.act

        def then_busy(*args, **more):
            act(*args, **more)
            raise StoreBusy('Busy.')
        with mock.patch('actions.time.sleep'), mock.patch.object(self.app.runs, 'act', then_busy), self.assertRaises(HttpError) as caught:
            self.act(card, 'answer', text='Yes')
        self.assertIn('may have arrived', str(caught.exception))
        self.assertEqual(['card.answered', 'card.delivery_started'], [e['kind'] for e in self.app.store.events(kind='card')])

    def test_a_busy_store_holds_up_neither_the_person_nor_the_watch_for_long(self):
        for goal in ('Loans [decision]', 'Notices [decision]', 'Fees [decision]'):
            self.asked(self.start(goal))
        tries, record = [], self.app.actions._record

        def busy_for_copies(*args):
            if args[5] is None:     # Not a copy.
                return record(*args)
            tries.append(args[0])
            raise StoreBusy('Busy.')
        with mock.patch('actions.time.sleep'), mock.patch.object(self.app.actions, '_record', busy_for_copies):
            with self.assertRaises(HttpError) as caught:
                self.act(self.card(), 'answer', text='10 days')
            self.assertEqual((503, 3, 1), (caught.exception.status, len(tries), len(set(tries))))
            self.assertIn('is saved', str(caught.exception))
            tries.clear()
            self.app.actions.catch_up(self.app.runs.view())
            self.assertEqual(1, len(tries))
        self.catch_up()
        for run in self.app.runs.view()['runs']:
            self.assertIn('Answer used: 10 days', self.ended(run['id']))

    def test_an_answer_goes_to_another_project_only_if_the_person_says_so(self):
        run = self.start('Count [ask]', 'beta')
        self.asked(run)
        self.decide('Does the count include zero?')
        title = self.app.project_facts('beta')['title']
        offer, = self.card()['same_question']
        self.assertEqual((False, title), (offer['linked'], offer['project']))
        after = self.act(self.card(), 'answer', text='Yes')
        self.catch_up()
        self.assertIsNone(self.app.runs.get(run)['question']['answer'])
        card = self.asked(run)
        self.assertEqual(('today', [dict(question='Does the count include zero?', answer='Yes', project=self.app.project_facts('alpha')['title'])]),
                         (card['lane'], card['answered_before']))
        self.act(after, 'undo')
        self.act(self.card(), 'answer', text='No', also=[dict(card=offer['card'], evidence_key=offer['evidence_key'])])
        self.assertIn('Answer used: No', self.ended(run))

    def test_only_the_nearest_and_newest_that_read_alike_are_offered(self):
        now, asked = self.app.clock.now(), 'Does the count include zero on shelf '
        rows = [observe('decision', decision(asked + 'A?'), external_id='near', observed_at=format_time(now - timedelta(hours=9)))]
        rows += [observe('decision', decision(asked + name + '?'), dict(project='beta'), external_id=name, observed_at=format_time(now - timedelta(hours=age)))
                 for age, name in enumerate('BCDEFGH', 1)]
        self.app.store.record_refresh('notes', rows)
        card = self.asked(self.start('Count [ask]'))
        self.assertEqual([asked + name + '?' for name in 'ABCDE'], [s['question'] for s in card['same_question']])
        for name in 'near', *'BCDEFGH':
            self.act(next(c for c in self.app.actions.cards() if c['evidence'][0]['external_id'] == name), 'answer', text='Yes for ' + name)
        card = self.asked(card['evidence'][0]['external_id'])
        self.assertEqual(['Yes for ' + name for name in ('near', *'HGFE')], [a['answer'] for a in card['answered_before']])

    def catch_up(self):
        for _ in range(2):
            self.app.actions.catch_up(self.app.runs.view())

    def test_a_decision_answers_an_agent_once_and_what_it_asks_next_reaches_the_person(self):
        run = self.start('Loans [again]')
        self.asked(run)
        self.act(self.card(), 'answer', text='10 days')
        self.wait(lambda: self.app.runs.get(run)['question']['id'] == 'q2')
        self.catch_up()
        card = self.asked(run)
        self.assertEqual(('today', 'And which copies does that cover?', None), (card['lane'], card['details']['facts']['question'], card['decision']))
        self.assertEqual(['10 days'], [a['answer'] for a in card['answered_before']])
        self.assertEqual(['arrived'], [s['state'] for s in self.card()['decision']['shared']])
        self.act(card, 'answer', text='All of them')
        self.ended(run)
        self.assertEqual('You answered: 10 days', self.card()['decision']['text'])

    def test_a_quick_next_question_does_not_keep_the_decision_open(self):
        run = self.start('Loans [again]')
        self.asked(run)
        with mock.patch.object(self.app.actions, 'catch_up'):
            shown = self.app.runs.get(run)
            self.app.runs.act(run, 'answer', dict(attempt=shown['attempts'][-1]['id'], question='q1', answer='10 days'))
            self.wait(lambda: self.app.runs.get(run)['question']['id'] == 'q2')
        self.catch_up()
        self.assertEqual('You answered: 10 days', self.card()['decision']['text'])
        self.assertIsNone(self.asked(run)['decision'])

    def test_an_older_answer_does_not_settle_a_decision_that_is_asked_again(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        self.decide(status='resolved')
        self.answer_on_agents_page(run, '10 days')
        self.ended(run)
        self.decide()
        self.app.close()
        self.open()
        self.catch_up()
        self.assertEqual(('today', None), (self.card()['lane'], self.card()['decision']))

    def test_a_decision_settled_on_the_agents_page_cannot_be_changed_either(self):
        for put_off in (False, True):
            with self.subTest(put_off=put_off):
                self.decide('Expire the ' + ('cards' if put_off else 'loans') + ' after 7 or 10 days?')
                if put_off:
                    self.act(self.card(), 'defer', until='2999-01-01T00:00:00Z')
                run = self.start('Loans [decision]')
                self.answer_on_agents_page(run, '10 days')
                card = self.card()
                self.assertEqual(('You answered: 10 days', []), (card['decision']['text'], card['actions']))
                self.ended(run)
                self.assertEqual([('Loans [decision]', 'arrived')], [(s['title'], s['state']) for s in self.card()['decision']['shared']])

    def test_an_agent_that_got_another_answer_is_named(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        pass_on, self.app.actions._pass_on = self.app.actions._pass_on, lambda *args: True
        self.act(self.card(), 'answer', text='7 days')
        self.answer_on_agents_page(run, '10 days')
        self.app.actions._pass_on = pass_on
        shared, = self.card()['decision']['shared']
        self.assertEqual(('differs', '10 days'), (shared['state'], shared['answer']))

    def test_an_answer_that_the_agent_never_read_has_not_arrived(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        self.app.runs.workers['laptop'].answer = lambda *args: None
        self.act(self.card(), 'answer', text='10 days')
        attempt = self.app.runs.get(run)['attempts'][-1]['id']
        self.app.runs.deliver(dict(attempt=attempt, state='ended', started=True, session=None, question=None, heartbeat=None, detail='It died.',
                                   progress=None, recent=[], result=None))
        self.app.runs.act(run, 'close', dict(attempt=attempt, outcome='done', note='Done by hand'))
        self.assertEqual(['sent'], [s['state'] for s in self.card()['decision']['shared']])

    def test_an_answer_waits_visibly_for_a_machine_that_is_cut_off(self):
        for before in (False, True):     # Whether the answer was given before the app noticed.
            with self.subTest(before=before):
                self.decide('Expire the ' + ('cards' if before else 'loans') + ' after 7 or 10 days?')
                run = self.start('Loans [decision]')
                self.asked(run)
                worker = self.app.runs.workers['laptop']
                away = mock.Mock(side_effect=OSError('No route to host'))
                with mock.patch.multiple(worker, answer=away, **({} if before else {'poll': away})):
                    if not before:      # Then the run is lost, and its card asks nothing.
                        lost = self.app.runs.lost_after
                        self.app.runs.lost_after = timedelta(0)
                        self.wait(lambda: self.app.runs.get(run)['status'] == 'lost')
                    self.act(self.card(), 'answer', text='10 days')
                    self.app.runs.get(run)
                    self.catch_up()
                    self.assertEqual(['cut_off' if before else 'held'], [s['state'] for s in self.card()['decision']['shared']])
                    self.assertEqual(not before, 'undo' in self.card()['actions'])
                    if not before:
                        self.app.runs.lost_after = lost
                self.asked_or_answered(run)
                self.assertIn('Answer used: 10 days', self.ended(run))
                self.assertEqual(['arrived'], [s['state'] for s in self.card()['decision']['shared']])

    def asked_or_answered(self, run):
        def answered():
            self.catch_up()
            return self.app.runs.get(run)['question']['answer']
        self.wait(answered)

    def test_an_agent_started_from_the_decision_is_told_of_it(self):
        run = self.act(self.card(), 'start_agent', goal='Loans [decision]')['runs'][0]['id']
        self.answer_on_agents_page(run, '10 days')
        self.assertIn('Answer used: 10 days', self.ended(run))
        self.assertEqual('You answered: 10 days', self.card()['decision']['text'])

    def test_an_ended_agent_costs_nothing_and_checking_is_not_looking(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        self.app.runs.act(run, 'stop', dict(attempt=self.app.runs.get(run)['attempts'][-1]['id']))
        self.wait(lambda: self.app.runs.get(run)['ended_at'])
        self.act(self.card(), 'answer', text='10 days')
        view, self.app.runs._asked = self.app.runs.view(), 0
        with mock.patch.object(self.app.actions, 'cards') as cards:
            self.app.actions.catch_up(view)
        cards.assert_not_called()
        self.app.actions.cards(watched=False)
        self.assertEqual(0, self.app.runs._asked)

    def test_an_answer_taken_back_before_it_was_passed_on_goes_nowhere(self):
        run = self.start('Loans [decision]')
        self.asked(run)
        copy = self.app.actions._copy

        def undo_first(*args):
            self.app.actions._copy = copy
            self.act(self.card(), 'undo')
            return copy(*args)
        self.app.actions._copy = undo_first
        self.act(self.card(), 'answer', text='10 days')
        self.assertIsNone(self.app.runs.get(run)['question']['answer'])
        self.assertEqual('today', self.card()['lane'])

    def test_private_notes_are_not_told_to_agents(self):
        note = dict(decision_signal(), observed_at=format_time(self.app.clock.now()), expires_at='2999-01-01T00:00:00Z')
        (self.config.parent / 'signals.json').write_text(json.dumps(dict(version=1, signals=[note])))
        self.assertEqual(['Expire the loans after 7 or 10 days?'], [d['text'] for d in self.app.actions.open_decisions('alpha')])
        self.assertEqual([], self.app.actions.open_decisions('beta'))


class HTTPTests(ServerCase):
    def test_a_card_is_answered_and_handed_off_through_the_server(self):
        self.start()
        self.app.store.record_refresh('notes', [observe('decision', decision())])
        card = next(c for c in self.json('/api/inbox')[1]['today'] if c['kind'] == 'decision')
        path = '/api/cards/' + card['id']
        body = dict(request_id='web-1', evidence_key=card['evidence_key'], text='Yes')
        status, answer = self.json(path + '/answer', json.dumps(body).encode())
        self.assertEqual((200, 'set_aside'), (status, answer['card']['lane']))
        view = self.json('/api/inbox')[1]
        self.assertEqual([card['id']], [c['id'] for c in view['set_aside']])
        self.assertEqual(409, self.json(path + '/done', json.dumps(dict(request_id='web-2', evidence_key=card['evidence_key'])).encode())[0])
        self.assertEqual(200, self.get('/packet?card=' + card['id'])[0])
        self.assertIn('Print in colour?', self.json(path + '/packet')[1]['text'])
        status, shown = self.json(path + '/packet', json.dumps(dict(to='Sam', packet=dict(why='It costs more'))).encode())
        self.assertIn('It costs more', shown['text'])
        self.assertEqual(404, self.json('/api/cards/card-none/packet')[0])
        self.assertEqual(404, self.json(path + '/merge', json.dumps(body).encode())[0])


if __name__ == '__main__':
    unittest.main()
