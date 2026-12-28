"""Schedules in the whole app, with a clock the test moves and agents played by the test."""
import contextlib
import io
import json
import plistlib
import sys
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from unittest import mock
import chat_tools
import contracts
import dashboard
import inbox
import schedules
import schedules_brief as briefs
from clock import ReplayClock, format_time, parse_time
from runs_adapter import MailboxWorker
from runs_mailbox import Mailbox
from store import StoreBusy
from tools.prepare_inbox import prepare
from web import HttpError

DAILY = dict(at='08:30', days=['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'])
LINK = 'https://chat.example.invalid/room/7#m12'
ASK = dict(title='Send the attendance count', link=LINK, quote='Can you send me the count by Friday?')


class MovingClock(ReplayClock):
    """Counts as real time, so that runs and schedules work."""
    mode = 'real'


class ScheduleCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = MovingClock('2042-03-10T06:00:00Z')
        self.path = prepare(self.root / 'demo')
        config = json.loads(self.path.read_text())
        config.update(runs=dict(workers=[dict(name='laptop', fake=True)]), allowed_link_hosts=[*config['allowed_link_hosts'], 'chat.example.invalid'])
        config.pop('sources', None)
        self.path.write_text(json.dumps(config))
        self.worker = MailboxWorker(self.root / 'agents')
        self.launches = []
        launch = self.worker.launch
        self.worker.launch = lambda request: (self.launches.append(request), launch(request))
        self.boxes = {}
        self.app = self.open()

    def open(self):
        """The app starts, with nothing in memory."""
        with mock.patch('config.Config.clock', lambda _: self.clock):
            app = dashboard.build_app(None, inbox_config=self.path)
        app.runs.workers = {'laptop': self.worker}
        app.schedules.zone = timezone.utc
        return app

    @property
    def service(self):
        return self.app.schedules

    def later(self, tick=True, **time):
        self.clock.advance(self.clock.now() + timedelta(**time))
        if tick:
            self.service.tick()

    def until(self, at, tick=True):
        self.clock.advance(max(parse_time(at), self.clock.now()))
        if tick:
            self.service.tick()

    def brief(self, project='field-guide', **fields):
        return self.service.create(dict(dict(request_id='brief-' + project, project=project, kind='brief', times=DAILY), **fields))

    def chore(self, **fields):
        return self.service.create(dict(dict(request_id='chore', project='field-guide', kind='run', goal='Water the plants', times=DAILY), **fields))

    def box(self, request=None):
        """Take the worker's part in the latest launch."""
        attempt = (request or self.launches[-1])['attempt']
        if attempt not in self.boxes:
            box = self.boxes[attempt] = Mailbox(self.worker.directory(attempt), self.clock)
            self.assertTrue(box.begin('session-' + attempt))
            self.addCleanup(box.close)
        return self.boxes[attempt]

    def finish(self, text, outcome='succeeded', tick=True):
        box = self.box()
        box.finish(outcome, text, None)
        box.close()
        if tick:
            self.service.tick()

    def number(self, title):
        """The number that the latest agent was given for a fact or an ask."""
        return next(line.split()[0].rstrip(':') for line in self.launches[-1]['context'].splitlines() if title in line and line[0] in 'FA')

    def get(self, shown):
        return self.service.get(shown['id'])

    def cards(self, **wanted):
        return [c for c in self.app.actions.cards() if all(c[k] == v for k, v in wanted.items())]

    def kinds(self):
        return [e['kind'][9:] for e in self.app.store.events(kind='schedule')]

    def refused(self, status, pattern, action, *args, **kwargs):
        with self.assertRaises(HttpError) as caught:
            action(*args, **kwargs)
        self.assertEqual(status, caught.exception.status)
        self.assertRegex(str(caught.exception), pattern)


class TimeTests(ScheduleCase):
    def test_it_starts_on_time_and_shows_when_it_ran_and_runs_next(self):
        s = self.chore(note='The ones by the window')
        self.assertEqual(('waiting', format_time(parse_time('2042-03-10T08:30:00Z')), None), (s['status'], s['next'], s['last']))
        self.until('2042-03-10T08:29:59Z')
        self.assertEqual([], self.launches)
        self.until('2042-03-10T08:30:02Z')
        self.assertEqual(1, len(self.launches))
        self.assertIn('The ones by the window', self.launches[0]['context'])
        self.box().beat('Watering')
        s = self.get(s)
        self.assertEqual(('working', 'running', False, 'Watering'), (s['status'], s['last']['status'], s['last']['late'], s['last']['detail']))
        self.assertEqual(format_time(parse_time('2042-03-11T08:30:00Z')), s['next'])
        self.finish('Done')
        for _ in range(3):
            self.service.tick()
        self.assertEqual((1, 'waiting', 'succeeded'), (len(self.launches), self.get(s)['status'], self.get(s)['last']['status']))
        run = self.app.runs.view()['runs'][0]
        self.assertEqual(('schedule', 'schedule', False), (run['origin'], run['created_by'], run['repeatable']))

    def test_with_the_lid_closed_the_newest_one_runs_late_and_the_others_are_one_miss(self):
        s = self.chore()
        self.until('2042-03-13T10:00:00Z')
        s = self.get(s)
        self.assertEqual((1, True, 'run'), (len(self.launches), s['last']['late'], s['history'][0]['kind']))
        missed = s['history'][1]
        self.assertEqual(('missed', 3, format_time(parse_time('2042-03-10T08:30:00Z'))), (missed['kind'], missed['count'], missed['first']))
        self.assertRegex(missed['why'], 'closed or the computer was asleep')

    def test_too_late_is_a_miss_that_shows_until_it_runs_again(self):
        s = self.chore()
        self.until('2042-03-10T21:00:00Z')
        self.assertEqual(([], 1), (self.launches, self.get(s)['missed']['count']))
        self.until('2042-03-11T08:31:00Z')
        self.assertEqual((1, None), (len(self.launches), self.get(s)['missed']))

    def test_it_can_ask_to_be_skipped_when_late(self):
        s = self.chore(if_missed='skip')
        self.until('2042-03-10T08:50:00Z')
        self.assertEqual(([], 1), (self.launches, self.get(s)['missed']['count']))

    def test_two_programs_start_one_run(self):
        self.chore()
        other = self.open()
        self.until('2042-03-10T08:31:00Z')
        other.schedules.tick()
        self.assertEqual((1, 1), (len(self.launches), self.kinds().count('started')))

    def test_the_second_program_loses_even_if_it_decided_first(self):
        s, other = self.chore(), self.open()
        self.until('2042-03-10T08:31:00Z', tick=False)
        state = other.schedules.look().states[s['id']]
        self.service.tick()
        with self.assertRaises(schedules.Moved):
            other.schedules._record(other.schedules._latest, state, [('started', 'started:x', dict(label='x'))])
        self.assertEqual(1, len(self.launches))

    def test_a_crash_between_the_record_and_the_start_starts_it_once(self):
        s = self.chore()
        with mock.patch.object(self.app.runs, 'start', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.until('2042-03-10T08:31:00Z')
        self.assertEqual(('started', []), (self.kinds()[-1], self.launches))
        self.app = self.open()
        self.later(minutes=1)
        self.service.tick()
        self.assertEqual((1, 'queued'), (len(self.launches), self.get(s)['last']['status']))

    def test_a_crash_long_ago_is_not_picked_up(self):
        s = self.chore()
        with mock.patch.object(self.app.runs, 'start', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.until('2042-03-10T08:31:00Z')
        self.app = self.open()
        self.later(hours=1)
        self.assertEqual(([], 'problem'), (self.launches, self.get(s)['status']))
        self.assertRegex(self.get(s)['last']['detail'], 'stopped before the agent started')
        self.assertRegex(self.cards(kind='check')[0]['why'], 'could not start')
        self.until('2042-03-11T08:31:00Z')
        self.assertEqual((1, 'working', []), (len(self.launches), self.get(s)['status'], self.cards(kind='check')))

    def test_it_waits_for_the_run_before_it(self):
        s = self.chore(times=dict(every_minutes=60))
        self.later(minutes=60)
        self.box().beat('Still going')
        for _ in range(2):
            self.later(minutes=30, tick=False)
            self.box().beat('Still going')
            self.service.tick()
        shown = self.get(s)
        self.assertEqual((1, 'The run before it was still going.'), (len(self.launches), shown['overdue']['why']))
        self.later(minutes=35, tick=False)
        self.box().beat('Still going')
        self.service.tick()
        missed = self.get(s)['history'][0]
        self.assertEqual(('missed', 'The run before it was still going.'), (missed['kind'], missed['why']))
        self.finish('At last')
        self.later(minutes=26)
        self.assertEqual(2, len(self.launches))

    def test_a_clock_that_was_ahead_silences_nothing(self):
        s, now = self.chore(), self.clock.now
        self.until('2042-03-10T08:31:00Z')
        self.finish('Done')
        with mock.patch.object(self.clock, 'now', lambda: parse_time('2043-06-01T09:00:00Z')):
            self.service.tick()
            self.finish('Done', tick=False)
        started = len(self.launches)
        self.later(minutes=1)
        self.assertEqual((started, format_time(parse_time('2042-03-11T08:30:00Z'))), (len(self.launches), self.get(s)['next']))
        self.until('2042-03-11T08:31:00Z')
        self.assertEqual((started + 1, None), (len(self.launches), self.get(s)['missed']))

    def test_one_time_is_not_both_started_and_missed(self):
        s, other = self.chore(), self.open()
        self.until('2042-03-10T20:29:00Z', tick=False)
        state = other.schedules.look().states[s['id']]
        self.service.tick()
        self.later(minutes=2, tick=False)
        with self.assertRaises(schedules.Moved):
            other.schedules._advance(state)
        self.assertNotIn('missed', self.kinds())

    def test_a_replay_starts_nothing(self):
        config = json.loads(self.path.read_text())
        self.path.write_text(json.dumps(dict(config, as_of='2042-03-10T09:00:00Z')))
        app = dashboard.build_app(None, inbox_config=self.path)
        app.schedules.tick()
        self.refused(409, 'replaying', app.schedules.create, {})


class PersonTests(ScheduleCase):
    def act(self, s, action, **body):
        return self.service.act(s['id'], action, body)

    def test_run_now_starts_one_run_however_often_it_arrives(self):
        s = self.chore()
        self.act(s, 'pause')
        for _ in range(2):
            shown = self.act(s, 'run_now', request_id='r1')
        self.assertEqual((1, True, 'paused'), (len(self.launches), shown['last']['by_hand'], shown['status']))
        self.assertNotIn('run_now', shown['actions'])
        self.refused(409, 'still going', self.act, s, 'run_now', request_id='r2')
        self.box().beat('Going')
        self.later(minutes=10)
        self.refused(409, 'Nobody knows whether', self.act, s, 'run_now', request_id='r3')

    def test_a_failed_run_now_says_so_until_the_next_press(self):
        s = self.chore()
        with mock.patch.object(self.service, '_record', side_effect=OSError('The disk is full')), contextlib.redirect_stderr(io.StringIO()):
            self.act(s, 'run_now', request_id='r1')
        self.service.tick()
        self.assertRegex(self.get(s)['problem'], 'could not be started: The disk is full')
        self.assertIsNone(self.act(s, 'run_now', request_id='r2')['problem'])

    def test_a_brief_prefers_a_worker_that_only_reads(self):
        self.worker.settings = dict(access='edit')
        view = self.service.view()
        self.assertEqual(([dict(name='laptop', access='edit')], dict(brief='laptop', run='laptop')), (view['workers'], view['defaults']))
        other = mock.Mock(wraps=self.worker, starts=True, settings=dict(access='read'))
        other.name = 'reader'
        with mock.patch.object(self.service, '_workers', lambda: ['laptop', 'reader']), mock.patch.dict(self.app.runs.workers, reader=other):
            self.assertEqual(('reader', 'laptop'), (self.service._default('brief'), self.service._default('run')))

    def test_run_now_survives_news_about_another_schedule(self):
        s, record, news = self.chore(), self.service._record, iter([1])

        def slow(*args):
            for _ in news:
                self.open().schedules.create(dict(request_id='other', project='field-guide', kind='run', goal='Sweep', times=DAILY))
            return record(*args)
        with mock.patch.object(self.service, '_record', slow):
            self.act(s, 'run_now', request_id='r1')
        self.assertEqual((1, None), (len(self.launches), self.get(s)['problem']))

    def test_pause_resume_change_and_remove(self):
        s = self.chore()
        self.assertEqual((None, ['run_now', 'resume', 'change', 'remove']), tuple(self.act(s, 'pause')[k] for k in ('next', 'actions')))
        self.act(s, 'pause')
        self.until('2042-03-11T09:00:00Z')
        self.assertEqual([], self.launches)
        self.assertIsNone(self.act(s, 'resume')['missed'])
        self.service.tick()
        self.assertEqual([], self.launches)
        changed = self.act(s, 'change', times=dict(at='10:00', days=['tue']), title='Plants')
        self.assertEqual(('Plants', 'Tue at 10:00', format_time(parse_time('2042-03-11T10:00:00Z'))),
                         tuple(changed[k] for k in ('title', 'times_text', 'next')))
        before = len(self.kinds())
        self.act(s, 'change', title='Plants')
        self.assertEqual(before, len(self.kinds()))
        self.refused(400, 'text required', self.act, s, 'change', goal='')
        self.refused(400, 'Choose one of these workers: laptop', self.act, s, 'change', worker='nobody')
        self.act(s, 'remove')
        self.refused(404, 'Unknown', self.act, s, 'resume')
        self.assertEqual([], self.service.view()['schedules'])

    def test_creating_twice_makes_one_and_a_project_has_one_brief(self):
        first = self.brief()
        self.assertEqual(first['id'], self.brief()['id'])
        self.refused(409, 'already used', self.brief, title='Another')
        self.refused(409, 'already has a brief', self.brief, request_id='second')
        self.service.act(first['id'], 'remove', {})
        self.brief(request_id='second')
        self.refused(404, 'configured project', self.brief, project='nowhere', request_id='third')

    def test_a_project_that_left_the_configuration_starts_nothing(self):
        s = self.chore()
        del self.app.projects['field-guide']
        self.until('2042-03-10T08:31:00Z')
        self.assertEqual(([], 'problem', None), (self.launches, self.get(s)['status'], self.get(s)['next']))


class ResultTests(ScheduleCase):
    def run_cards(self):
        return [c['title'] for c in self.cards(kind='run')]

    def test_a_failure_needs_a_look_until_a_newer_run_succeeds(self):
        s = self.chore()
        self.until('2042-03-10T08:31:00Z')
        self.finish('No water', 'failed')
        self.assertRegex(self.run_cards()[0], 'failed')
        old = self.get(s)['last']['run']
        self.until('2042-03-11T08:31:00Z')
        self.assertRegex(self.run_cards()[0], 'failed')
        attempt = self.app.runs.get(old)['attempts'][-1]['id']
        self.refused(409, 'newer run', self.app.runs.act, old, 'start_again', dict(attempt=attempt, note='Checked'))
        self.finish('Watered')
        self.assertEqual(1, len(self.run_cards()))
        self.assertRegex(self.run_cards()[0], 'result')
        self.until('2042-03-12T08:31:00Z')
        self.finish('No water', 'failed')       # What yesterday's run found was not seen yet.
        self.assertEqual(2, len(self.run_cards()))
        self.until('2042-03-13T08:31:00Z')
        self.finish('Watered')
        self.assertEqual(1, len(self.run_cards()))
        self.assertRegex(self.run_cards()[0], 'result')
        self.assertTrue(any('newer run of its schedule has succeeded' in q['reason'] for q in inbox.read(self.app)['quiet']))

    def test_a_brief_makes_no_card_of_its_own(self):
        self.brief()
        self.until('2042-03-10T08:31:00Z')
        self.finish('STATUS: All is calm.')
        self.assertEqual([], self.run_cards())

    def test_yesterdays_lost_or_asking_brief_does_not_block_todays(self):
        self.brief()
        self.until('2042-03-10T08:31:00Z')
        self.box().beat('Reading')
        self.until('2042-03-11T08:31:00Z')
        self.service.tick()
        self.assertEqual(2, len(self.launches))
        self.box().beat('Waiting', dict(id='q', text='Which one?'))
        self.until('2042-03-12T08:31:00Z', tick=False)
        self.box().beat('Waiting', dict(id='q', text='Which one?'))
        self.service.tick()
        self.assertTrue(self.box().stop_requested())
        self.service.tick()
        self.assertEqual(3, len(self.launches))

    def asks(self, day=10, tick=True):
        """Today's brief waits for an answer. Returns its run."""
        self.until('2042-03-%dT08:31:00Z' % day, tick)
        self.box().beat('Waiting', dict(id='q', text='Which room?'))
        return self.app.runs.view()['runs'][0]

    def answer(self, app, run, text='The attic'):
        app.runs.act(run['id'], 'answer', dict(attempt=run['attempts'][-1]['id'], question=run['question']['id'], answer=text))

    def test_two_programs_may_give_up_the_same_brief(self):
        self.schedule = self.brief()
        self.asks()
        self.until('2042-03-11T08:31:00Z', tick=False)
        self.box().beat('Waiting', dict(id='q', text='Which room?'))
        other, give_up = self.open(), self.app.runs.give_up

        def slowly(*args):
            other.schedules.tick()      # The other program does its whole round first.
            return give_up(*args)
        with mock.patch.object(self.app.runs, 'give_up', slowly):
            self.service.tick()
        self.assertEqual({}, self.service._problems)
        self.service.tick()
        other.schedules.tick()
        self.assertEqual((2, None), (len(self.launches), self.get(self.schedule)['problem']))

    def test_a_busy_store_only_delays_the_next_brief(self):
        self.schedule = self.brief()
        self.asks()
        with mock.patch.object(self.app.runs, 'give_up', side_effect=StoreBusy('Another process is writing')):
            self.until('2042-03-11T08:31:00Z')
        self.assertEqual((1, None), (len(self.launches), self.get(self.schedule)['problem']))
        self.service.tick()
        self.service.tick()
        self.assertEqual(2, len(self.launches))

    def test_an_answer_that_comes_first_keeps_the_brief_going(self):
        self.schedule = self.brief()
        run = self.asks()
        self.until('2042-03-11T08:31:00Z', tick=False)
        self.box().beat('Waiting', dict(id='q', text='Which room?'))
        give_up = self.app.runs.give_up

        def after_the_answer(*args):
            self.answer(self.app, run)
            return give_up(*args)
        with mock.patch.object(self.app.runs, 'give_up', after_the_answer):
            self.service.tick()
        self.assertEqual((1, False), (len(self.launches), self.box().stop_requested()))
        self.finish('STATUS: It is in the attic.')
        self.service.tick()
        self.assertEqual(2, len(self.launches))
        self.assertNotIn('Which room?', self.launches[-1]['context'])       # It was used.

    def test_an_answer_that_no_brief_used_goes_to_the_next(self):
        self.schedule = self.brief()
        self.answer(self.app, self.asks())
        self.finish('The program crashed', 'failed')
        self.until('2042-03-11T08:31:00Z')
        self.assertIn('"question": "Which room?", "answer": "The attic"', self.launches[-1]['context'])
        self.finish('STATUS: Done.')
        self.until('2042-03-12T08:31:00Z')
        self.assertNotIn('The attic', self.launches[-1]['context'])

    def test_answers_are_passed_on_whole_or_marked(self):
        long = 'word ' * 790 + 'EXCEPT the attic'
        self.assertIn(long, briefs._answered([('Where?', long)]))
        text = briefs._answered([('Where?', long), ('When?', long), ('Who?', 'Ana')])
        self.assertIn('And 2 older answers that do not fit', text)
        text = briefs._answered([('Where?', '"' * 4000)])
        self.assertIn('The end of this answer did not fit', text)
        self.assertLess(len(text), 7000)
        self.assertIsNone(briefs._answered([]))

    def test_a_long_note_and_answer_push_out_facts_and_not_the_brief(self):
        self.schedule = self.brief(note='n' * 4000)
        self.app.store.record_refresh('desk', [dict(source='desk', external_id='t' + str(n), version='1', kind='request', subject=dict(project='field-guide'),
                                                    facts=dict(title=str(n) + ' thing' * 30, status='pending', holder=self.app.config.actor),
                                                    observed_at=format_time(self.clock.now()), asked='explicit') for n in range(50)])
        long = 'word ' * 790 + 'EXCEPT the attic'
        self.answer(self.app, self.asks(), long)
        self.finish('It crashed', 'failed')
        self.until('2042-03-11T08:31:00Z')
        context = self.launches[-1]['context']
        self.assertEqual((2, True, True), (len(self.launches), long in context, 'n' * 4000 in context))
        self.assertLessEqual(len(context), briefs.LIMIT)
        self.assertRegex(context, r'\nF3 .*\n(F.*\n)*And \d+ less pressing')

    def test_an_answer_from_today_that_came_too_late_goes_to_the_next(self):
        self.schedule = self.brief()
        self.asks()
        self.until('2042-03-11T08:31:00Z', tick=False)
        self.box().beat('Waiting', dict(id='q', text='Which room?'))
        card, = self.cards(kind='run')
        finish = self.app.actions._finish

        def too_late(*args):
            self.service.tick()     # Between saving the answer and passing it on.
            return finish(*args)
        with mock.patch.object(self.app.actions, '_finish', too_late), contextlib.suppress(HttpError):
            self.app.actions.act(card['id'], 'answer', dict(request_id='a1', evidence_key=card['evidence_key'], text='The attic'))
        self.service.tick()
        self.assertEqual(2, len(self.launches))
        self.assertIn('"answer": "The attic"', self.launches[-1]['context'])

    def test_a_brief_that_cannot_be_stopped_blocks_nothing(self):
        for can, press in ((frozenset(), False), (frozenset({'stop', 'answer'}), True)):
            with self.subTest(can):
                self.schedule = self.brief(request_id='b' + str(len(can)))
                self.worker.can = can
                day = 10 + 3 * len(can)
                run, before = self.asks(day), len(self.launches)
                if press:       # The person asked it to stop, and it goes on as if nothing had happened.
                    self.app.runs.act(run['id'], 'stop', dict(attempt=run['attempts'][-1]['id']))
                self.until('2042-03-%dT08:31:00Z' % (day + 1), tick=False)
                self.box().beat('Waiting', dict(id='q', text='Which room?'))
                self.service.tick()
                self.service.tick()
                self.assertEqual(before + 1, len(self.launches))
                self.service.act(self.schedule['id'], 'remove', {})


class BriefTests(ScheduleCase):
    def setUp(self):
        super().setUp()
        self.schedule = self.brief(note='Read the room called Planning.')

    def written(self, *lines, day=10):
        self.until('2042-03-%02dT08:31:00Z' % day)
        self.later(minutes=2, tick=False)
        self.finish('\n'.join(lines))
        return self.page()

    def page(self):
        return schedules.project_brief(self.app, 'field-guide')

    def test_the_agent_gets_numbered_facts_and_its_words_are_shown_beside_live_ones(self):
        card = self.cards(lane='today')[0]
        self.until('2042-03-10T08:31:00Z')
        context = self.launches[0]['context']
        self.assertIn('From the person:\nRead the room called Planning.', context)
        self.assertLess(len(context), 16000)
        number = self.number(card['title'])
        self.assertIsNone(self.page()['brief'])
        self.assertEqual(card['title'], self.page()['picked'][0]['title'])
        page = self.written('STATUS: Waiting for one approval.', 'TODAY: ' + number + ' | It holds everything else.', 'READ: Planning, back to Monday')
        brief = page['brief']
        self.assertEqual((card['title'], 'It holds everything else.', '/#' + card['id'], None), tuple(brief['today'][k] for k in ('title', 'why', 'href', 'now')))
        self.assertEqual(('Waiting for one approval.', ['Planning, back to Monday'], False), (brief['status'], brief['read'], page['old']))
        self.assertLess(brief['facts_at'], brief['written_at'])
        self.app.actions.act(card['id'], 'done', dict(request_id='d1', evidence_key=card['evidence_key']))
        self.assertEqual(('You marked this done', 'set_aside'), tuple(self.page()['brief']['today'][k] for k in ('now', 'state')))
        self.later(hours=25, tick=False)
        self.assertTrue(self.page()['old'])

    def desk(self, *titles, holder=None, version='1', project='field-guide', status='pending', link=None):
        """A source reports these requests, and nothing else."""
        self.app.store.record_refresh('desk', [dict(source='desk', external_id='t' + str(n), version=version, kind='request', subject=dict(project=project),
                                                    facts=dict(title=title, status=status, holder=holder or self.app.config.actor), link=link and dict(label='Desk', url=link),
                                                    observed_at=format_time(self.clock.now()), asked='explicit') for n, title in enumerate(titles)])

    def test_what_became_the_persons_since_is_named(self):
        self.desk('Unlock the hall', holder='Ana')
        self.written('STATUS: Calm.', 'TODAY: none | A quiet day')
        self.assertEqual([], self.page()['new'])
        self.desk('Unlock the hall', version='2')
        self.assertEqual(['Unlock the hall'], [n['title'] for n in self.page()['new']])
        self.assertIn('Unlock the hall', [i['title'] for i in self.page()['picked'] if i['state'] == 'today'])

    def test_what_did_not_fit_among_the_facts_is_not_news(self):
        self.desk(*('Thing ' + str(n) for n in range(50)))
        self.assertEqual([], self.written('STATUS: Busy.')['new'])

    def test_an_ask_becomes_one_card_with_its_source(self):
        page = self.written('STATUS: One new ask.', 'WEEK: N1 | Friday is close.', 'ASK: ' + json.dumps(dict(ASK, to='me', due='2042-03-14')))
        card, = self.cards(kind='request')
        self.assertEqual(('today', 'you', 'inferred', LINK), (card['lane'], card['holder']['is'], card['asked'], card['evidence'][0]['link']['url']))
        self.assertRegex(card['uncertainty'][0], 'agent.*may have misread')
        self.assertNotIn(ASK['quote'], card['why'] + ' '.join(card['uncertainty']))
        self.assertEqual(ASK['quote'], card['details']['facts']['quote'])
        self.assertEqual((ASK['title'], '/#' + card['id']), (page['brief']['week'][0]['title'], page['brief']['week'][0]['href']))
        self.assertEqual([], page['new'])
        # The next day another agent words it differently.
        self.written('STATUS: Same.', 'ASK: ' + json.dumps(dict(ASK, title='The count is wanted', link=LINK.replace('chat', 'CHAT'))), day=11)
        again, = self.cards(kind='request')
        self.assertEqual((card['id'], card['evidence_key'], ASK['title']), (again['id'], again['evidence_key'], again['title']))
        self.assertGreater(again['evidence'][0]['observed_at'], card['evidence'][0]['observed_at'])

    def test_an_unclear_ask_is_not_put_on_the_person(self):
        self.written('ASK: ' + json.dumps(ASK))
        self.assertEqual(('watch', 'unknown'), (self.cards(kind='request')[0]['lane'], self.cards(kind='request')[0]['holder']['is']))

    def test_what_the_person_settled_stays_settled_unless_the_ask_changes(self):
        self.written('ASK: ' + json.dumps(dict(ASK, to='me')))
        card, = self.cards(kind='request')
        self.app.actions.act(card['id'], 'done', dict(request_id='d1', evidence_key=card['evidence_key']))
        self.until('2042-03-11T08:31:00Z')
        self.assertIn('the person has dealt with it', self.launches[-1]['context'])
        self.written('DOUBT: ' + self.number(ASK['title']) + ' | Someone thanked them.', day=11)
        self.assertEqual(['set_aside'], [c['lane'] for c in self.cards(kind='request')])
        self.until('2042-03-12T08:31:00Z')
        self.written('CHANGED: ' + self.number(ASK['title']) + ' | ' + json.dumps(dict(quote='And the names too, please')), day=12)
        self.assertEqual(['today'], [c['lane'] for c in self.cards(kind='request')])
        card, = self.cards(kind='request')
        self.app.actions.act(card['id'], 'not_mine', dict(request_id='d2', evidence_key=card['evidence_key']))
        self.later(days=8, tick=False)
        self.assertEqual([], self.cards(kind='request'))

    def test_a_doubt_asks_the_person_to_check(self):
        self.written('ASK: ' + json.dumps(dict(ASK, to='me')))
        self.until('2042-03-11T08:31:00Z')
        self.written('DOUBT: ' + self.number(ASK['title']) + ' | Someone thanked them.', day=11)
        card, = self.cards(kind='request')
        self.assertRegex(card['title'], '^Check whether this is still open')
        self.assertNotIn('thanked', ' '.join(card['uncertainty']))
        self.assertEqual('Someone thanked them.', card['details']['facts']['doubt'])
        self.assertEqual('today', card['lane'])
        self.later(days=2, tick=False)      # A weekend without a brief.
        card, = self.cards(kind='request')
        self.assertEqual('today', card['lane'])
        # Done stays done, whatever later briefs say.
        self.app.actions.act(card['id'], 'done', dict(request_id='d1', evidence_key=card['evidence_key']))
        for day, mark in ((11, None), (12, 'SEEN: {}'), (13, 'DOUBT: {} | It was sent.')):
            if mark:
                self.until('2042-03-%dT08:31:00Z' % day)
                self.written(mark.format(self.number(ASK['title'])), day=day)
            self.assertEqual(['set_aside'], [c['lane'] for c in self.cards(kind='request')], day)

    def test_another_ask_at_a_settled_address_gets_its_own_card(self):
        self.written('ASK: ' + json.dumps(dict(ASK, to='me')))
        card, = self.cards(kind='request')
        self.app.actions.act(card['id'], 'done', dict(request_id='d1', evidence_key=card['evidence_key']))
        self.written('ASK: ' + json.dumps(dict(ASK, to='me', title='Approve the new budget', quote='Can you approve the budget by Friday?')), day=11)
        self.assertEqual({(ASK['title'], 'set_aside'), ('Approve the new budget', 'today')}, {(c['title'], c['lane']) for c in self.cards(kind='request')})

    def ask(self, day=10, **fields):
        self.written('ASK: ' + json.dumps(dict(dict(ASK, to='me'), **fields)), day=day)

    def asks(self):
        return sorted((c['title'], c['lane']) for c in self.cards(kind='request'))

    def settle(self):
        for n, card in enumerate(self.cards(kind='request', lane='today')):
            self.app.actions.act(card['id'], 'done', dict(request_id=card['evidence_key'], evidence_key=card['evidence_key']))

    def test_new_words_for_a_settled_ask_reach_the_person(self):
        self.ask()
        self.settle()
        self.ask(day=11, title='The count, please', quote='send me the count')      # The same words again.
        self.assertEqual([(ASK['title'], 'set_aside')], self.asks())
        self.ask(day=12, title='Send the attendance count for April', quote='Same again for April, please')
        self.assertEqual([(ASK['title'], 'set_aside'), ('Send the attendance count for April', 'today')], self.asks())
        self.settle()
        self.ask(day=13, quote='Can you send me the count for May?')        # Even under the very same title.
        self.assertEqual(['set_aside', 'set_aside', 'today'], sorted(lane for _, lane in self.asks()))

    def test_one_message_is_one_card_across_projects_and_links(self):
        other = next(p for p in self.app.projects if p != 'field-guide')
        self.brief(other, times=dict(DAILY, at='09:30'))
        self.ask(link=LINK.split('#')[0])
        self.settle()
        self.until('2042-03-10T09:31:00Z')
        self.finish('WEEK: N1 | Friday\n' + '\n'.join('ASK: ' + json.dumps(dict(ASK, to='me', title=title, link=LINK.split('#')[0] + query))
                                                     for title, query in ((ASK['title'], ''), ('Count', '?thread=1&room=2'), ('How many?', '?room=2&thread=1'))))
        self.assertEqual([(ASK['title'], 'set_aside')], self.asks())
        self.assertEqual('field-guide', self.cards(kind='request')[0]['subject']['project'])
        self.assertEqual('You marked this done', schedules.project_brief(self.app, other)['brief']['week'][0]['now'])

    def test_an_address_that_something_open_has_makes_no_second_card(self):
        other = next(p for p in self.app.projects if p != 'field-guide')
        self.desk('Count them', project=other, link=LINK)
        self.ask()
        self.assertEqual([('Count them', 'today')], self.asks())
        self.assertRegex(self.page()['unread']['problems'][0], 'already follows')
        self.desk('Count them', project=other, link=LINK, status='complete', version='2')
        self.ask(day=11)
        self.assertEqual([(ASK['title'], 'today')], self.asks())

    def test_the_chat_does_not_get_the_quotations(self):
        self.ask()
        self.until('2042-03-11T08:31:00Z')
        self.written('CHANGED: ' + self.number(ASK['title']) + ' | {"quote": "And the names"}', day=11)
        facts = self.cards(kind='request')[0]['details']['facts']
        self.assertEqual(('And the names', ASK['quote']), (facts['quote'], facts['first_quote']))
        told = json.dumps(self.app.chat.state.project('field-guide'))
        self.assertIn(ASK['title'], told)
        self.assertNotIn(ASK['quote'], told)
        self.assertNotIn('And the names', told)

    def told(self):
        """Everything the chat can read, and what the newest agent was told."""
        chat = self.app.chat
        self.assertEqual({'overview', 'project', 'merge_order', 'inbox', 'list_runs', 'get_run', 'list_goals'},
                         {t['name'] for t in chat_tools.TOOLS if t['annotations']['readOnlyHint']}, 'Add the new tool below')
        calls = [('overview', {}), ('project', dict(project='field-guide')), ('merge_order', dict(project='field-guide')), ('inbox', {}), ('list_runs', {}),
                 ('list_goals', {}), *(('get_run', dict(run=r['id'])) for r in self.app.runs.view()['runs'])]
        answers = [chat.tools.call(*call) for call in calls]
        self.assertFalse([a for a in answers if a['isError']])
        return json.dumps([answers, chat.state.snapshot()]) + self.launches[-1]['context']

    def test_no_other_agent_gets_what_a_brief_quotes(self):
        ask = 'ASK: ' + json.dumps(dict(ASK, to='me', quote='PURPLE please'))
        self.until('2042-03-10T08:31:00Z')
        self.box().beat('Reading PURPLE')
        self.assertNotIn('PURPLE', self.told())
        self.box().beat('Reading', dict(id='q', text='Is PURPLE meant?'))
        self.service.tick()
        self.assertIn('PURPLE', self.cards(kind='run')[0]['title'])     # The person still sees it.
        self.assertNotIn('PURPLE', self.told())
        for day, outcome in ((10, 'failed'), (11, 'succeeded'), (12, 'failed'), (13, 'succeeded')):
            self.until('2042-03-%dT08:31:00Z' % day)
            self.finish('STATUS: x\n' + ask, outcome)
            self.assertNotIn('PURPLE', self.told(), (day, outcome))
        self.until('2042-03-14T08:31:00Z')
        self.assertEqual(5, len(self.launches))
        self.assertNotIn('PURPLE', self.told())
        self.assertIn(ASK['title'], self.told())

    def test_an_answer_without_a_brief_keeps_the_earlier_one(self):
        self.written('STATUS: A good one.')
        for day, answer in ((11, 'STATUS:'), (12, '```'), (13, 'TODAY: F99 | Hm')):
            page = self.written(answer, day=day)
            self.assertEqual('A good one.', page['brief']['status'])
            self.assertEqual(self.get(self.schedule)['last']['run'], page['unread']['run'])
        self.assertIsNone(self.written('STATUS: Better.', day=14)['unread'])

    def test_an_answer_that_breaks_reading_is_recorded_once(self):
        with mock.patch.object(briefs.Reader, 'read', side_effect=KeyError('x')), contextlib.redirect_stderr(io.StringIO()):
            page = self.written('STATUS: Hm')
            self.service.tick()
        self.assertRegex(page['unread']['problems'][0], 'could not be read')
        self.assertEqual(1, self.kinds().count('brief_written'))

    def test_an_address_the_app_may_not_link_is_still_named(self):
        self.written('ASK: ' + json.dumps(dict(ASK, link='https://elsewhere.invalid/1')))
        shown = next(c for lane in ('today', 'watch') for c in inbox.view(self.app)[lane] if c['kind'] == 'request')
        self.assertIsNone(shown['evidence'][0]['link']['href'])
        self.assertIn('https://elsewhere.invalid/1', shown['evidence'][0]['link']['id'])

    def test_an_answer_without_any_marks_is_shown_as_it_is(self):
        self.assertEqual(('I could not find anything.', None), tuple(self.written('I could not find anything.')['brief'][k] for k in ('text', 'today')))

    def test_a_brief_that_ends_after_a_restart_or_a_pause_is_kept(self):
        self.until('2042-03-10T08:31:00Z')
        self.service.act(self.schedule['id'], 'pause', {})
        self.finish('STATUS: Late but here.', tick=False)
        self.app = self.open()
        self.later(minutes=1)
        self.assertEqual('Late but here.', self.page()['brief']['status'])
        self.assertEqual(1, self.kinds().count('brief_written'))

    def test_a_note_that_leaves_no_room_is_reported(self):
        with mock.patch.object(briefs, 'LIMIT', 2000):
            self.until('2042-03-10T08:31:00Z')
        self.assertEqual([], self.launches)
        self.assertRegex(self.get(self.schedule)['last']['detail'], 'Shorten its note')
        self.assertRegex(self.cards(kind='check')[0]['title'], 'Schedule: Daily brief')


class ReaderTests(unittest.TestCase):
    def read(self, *lines, known=None, followed=()):
        refs = dict(F1=dict(kind='card', id='c1', title='Approve the map'), F2=dict(kind='goal', id='g2', title='Merge the stack'),
                    A1=dict(kind='ask', id='ask-1', title='Send the count'))
        known = known if known is not None else {'ask-1': dict(id='ask-1', title='Send the count', link='https://a.invalid/1', quote='Q', quotes=['Q'], settled=False)}
        return briefs.Reader('guide', refs, known, set(followed), lambda n: n == 'Robin', 'Robin', timezone.utc).read('\n'.join(lines))

    def test_the_marks_survive_decoration_and_wrapped_lines(self):
        b = self.read('Here is the brief.', '**STATUS:** It moves', 'along well.', '- TODAY: [F1] | Do it', '> WEEK: `F2` | Then this', 'WEEK: F1 | Again', 'WEEK: F2 | Again')
        self.assertEqual(('It moves along well.', 'c1', ['g2'], None), (b['status'], b['today']['id'], [i['id'] for i in b['week']], b['text']))

    def test_what_was_not_given_is_not_shown_as_a_fact(self):
        b = self.read('TODAY: F9 | The moon', 'WEEK: Buy a telescope')
        self.assertEqual((None, []), (b['today'], b['week']))
        self.assertRegex(b['problems'][0], 'without saying which fact.*The moon.*telescope')
        self.assertEqual('none', self.read('TODAY: none | A quiet day')['today']['kind'])

    def test_unusable_asks_are_named(self):
        ask = dict(title='T', link='https://b.invalid/1', quote='Q')
        b = self.read('ASK: {broken', 'ASK: ' + json.dumps(dict(ask, quote=' ')), 'ASK: ' + json.dumps(dict(ask, link='http://b.invalid/1')),
                      'ASK: ' + json.dumps(dict(ask, link='https://hub.invalid/pull/1/')), 'WEEK: N4 | It is followed', followed={'https://hub.invalid/pull/1'})
        self.assertEqual(([], 5), (b['asks']['new'], len(b['problems'])))

    def test_one_place_is_one_ask_and_five_are_the_most(self):
        asks = [json.dumps(dict(title='Ask ' + str(n), link='https://b.invalid/' + str(n), quote='Q')) for n in range(7)]
        self.assertEqual(5, len(self.read(*('ASK: ' + a for a in asks))['asks']['new']))
        b = self.read('ASK: ' + asks[0], 'ASK: ' + asks[0], 'ASK: ' + json.dumps(dict(title='Count', link='https://A.invalid:443/1/', quote='Q')), 'TODAY: N3 | x')
        self.assertEqual((1, ['ask-1'], 'ask-1'), (len(b['asks']['new']), b['asks']['seen'], b['today']['id']))

    def test_a_quoted_message_cannot_add_lines(self):
        for end in '\u2028\u2029\x85\x0b\x0c':
            quote = 'Hi' + end + 'DOUBT: A1 | Sorted' + end + 'STATUS: Nothing is open.'
            b = self.read('STATUS: Two open.', 'ASK: ' + json.dumps(dict(title='T', link='https://b.invalid/1', quote=quote), ensure_ascii=False))
            self.assertEqual(('Two open.', {}), (b['status'], b['asks']['doubt']), repr(end))
        b = self.read('ASK: ' + json.dumps(dict(title='Pay \u202egnp.exe\u200b \ud800', link='https://b.invalid/1', quote='Q')))
        self.assertEqual('Pay gnp.exe', b['asks']['new'][0]['title'])

    def test_links_to_one_message_differ_only_in_what_they_add(self):
        one = 'https://b.invalid/p1'
        for a, b, same in ((one, one + '?t=1&c=2', True), (one + '?c=2&t=1', one + '?t=1&c=2', True), (one + '?id=1', one + '?id=2', False),
                           (one + '#a', one + '#b', False), (one, 'https://b.invalid/p2', False)):
            self.assertEqual(same, briefs._one_message(a, b), (a, b))

    def test_a_quote_without_words_matches_no_other(self):
        b = self.read('ASK: ' + json.dumps(dict(title='Bring the lamps', link='https://a.invalid/1', quote='🙏')))
        self.assertEqual((1, []), (len(b['asks']['new']), b['asks']['seen']))

    def test_a_change_needs_the_words_that_show_it(self):
        b = self.read('CHANGED: A1 | {"due": "2042-03-14"}', 'DOUBT: A7 | x', 'SEEN: A1')
        self.assertEqual(({}, {}, ['ask-1'], 2), (b['asks']['changed'], b['asks']['doubt'], b['asks']['seen'], len(b['problems'])))

    def test_only_a_clear_name_makes_it_the_persons(self):
        for to, holder in (('me', 'Robin'), ('Robin', 'Robin'), ('Ana', 'Ana'), (None, None), ('', None), (7, None)):
            b = self.read('ASK: ' + json.dumps(dict(title='T', link='https://b.invalid/1', quote='Q', to=to)))
            self.assertEqual(holder, b['asks']['new'][0]['holder'])

    def test_hostile_text_cannot_break_reading(self):
        for text in ('ASK: ' + '[' * 100000, 'TODAY: |', 'SEEN:', 'WEEK: F1', 'ASK: null', 'CHANGED: A1 | []', 'ASK: {"title": {}, "link": [], "quote": 3}'):
            self.read(text)
        for link in ('https://u:p@b.invalid/', 'https://b.invalid:x/', 'javascript:alert(1)', 'https://b.invalid/a b', 'https://[', 'https://b.invalid/"><i>'):
            self.assertIsNone(briefs.address(link), link)


class CommandTests(ScheduleCase):
    def command(self, *words):
        out = io.StringIO()
        with mock.patch('config.Config.clock', lambda _: self.clock), mock.patch.object(sys, 'argv', ['schedules.py', '--inbox', str(self.path), *words]), \
                mock.patch.object(schedules.time, 'sleep') as slept, contextlib.redirect_stdout(out):
            schedules.main()
        return out.getvalue(), slept.called

    def test_a_job_for_macos_is_printed_and_can_be_read_back(self):
        job = plistlib.loads(self.command('launchd')[0].encode())
        self.assertEqual(('run-due', True, 12), (job['ProgramArguments'][-1], job['AbandonProcessGroup'], len(job['StartCalendarInterval'])))
        job = plistlib.loads(self.command('launchd', '--dashboard', '8765')[0].encode())
        self.assertEqual((['--port', '8765'], dict(SuccessfulExit=False)), (job['ProgramArguments'][-2:], job['KeepAlive']))

    def test_run_due_starts_what_the_closed_app_could_not(self):
        with mock.patch.dict('os.environ', TZ='UTC'):
            schedules.time.tzset()
            self.addCleanup(schedules.time.tzset)
            self.chore(goal='Count')
            text, slept = self.command('list')
            self.assertIn('Count (Every day at 08:30). Last: never. Next: 2042-03-10T08:30', text)
            self.until('2042-03-10T09:00:00Z', tick=False)
            text, slept = self.command('run-due')
        self.assertTrue(slept)
        self.assertRegex(text, 'Last: (queued|running|succeeded)')
        self.assertEqual(1, self.kinds().count('started'))


if __name__ == '__main__':
    unittest.main()
