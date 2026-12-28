"""What a run may do next, judged with a worker played by the test and a clock the test moves."""
import contextlib
import io
import json
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
import contracts
from clock import ReplayClock, SystemClock, format_time, parse_time
from runs import Runs, make_workers, print_list
from runs_adapter import MailboxWorker, NotStarted, Worker, read_sessions, report, session
from runs_mailbox import Mailbox
from store import Store
from web import HttpError


class RunCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ReplayClock('2042-03-10T10:00:00Z')
        self.revision = 'B'
        self.launches = []
        self.worker = MailboxWorker(self.root / 'agent-runs')
        launch = self.worker.launch
        self.worker.launch = lambda request: (self.launches.append(request['attempt']), launch(request))
        self.restart()

    def facts(self, project):
        return dict(project=project, status='available', problem=None, workstreams=[dict(id='maps', title='Maps')],
                    stacks=[dict(id='main', title='Main', revision=self.revision)], dependencies=[])

    def restart(self):
        """A new service with nothing in memory, as after the app restarts."""
        self.runs = Runs(Store(self.root / 's.sqlite3', self.clock), self.clock, [self.worker], self.facts)

    def later(self, seconds):
        self.clock.advance(self.clock.now() + timedelta(seconds=seconds))

    def start(self, goal='Draw the star map', request_id='one', **fields):
        return self.runs.start(dict(dict(request_id=request_id, project='guide', goal=goal), **fields))

    def play(self, run, session='s1'):
        """Take the worker's part in the run's newest attempt."""
        box = Mailbox(self.worker.directory(run['attempts'][-1]['id']), self.clock)
        self.assertTrue(box.begin(session))
        self.addCleanup(box.close)
        return box

    def act(self, run, action, **body):
        return self.runs.act(run['id'], action, dict(dict(attempt=run['attempts'][-1]['id']), **body))

    def refused(self, status, pattern, action, *args, **kwargs):
        with self.assertRaises(HttpError) as caught:
            action(*args, **kwargs)
        self.assertEqual(status, caught.exception.status)
        self.assertRegex(str(caught.exception), pattern)

    def get(self, run):
        return self.runs.get(run['id'])

    def kinds(self, run):
        return [e['kind'][4:] for e in self.runs.store.events(stream='run:' + run['id'])]


class StartTests(RunCase):
    def test_a_run_goes_from_queued_to_running_to_succeeded(self):
        run = self.start(workstream='maps', stack='main', card_id='card-1')
        self.assertEqual(('queued', 'B', 'card-1'), (run['status'], run['subject']['revision'], run['card_id']))
        box = self.play(run)
        box.beat('Plotting', done=1, total=4)
        shown = self.get(run)
        self.assertEqual(('running', 'Plotting', dict(done=1, total=4)), (shown['status'], shown['progress_text'], shown['progress']))
        self.assertEqual(['Plotting'], [r['text'] for r in shown['recent']])
        box.finish('succeeded', 'Map drawn', 'B')
        self.assertEqual(('succeeded', 'Map drawn', {}), tuple(self.get(run)[k] for k in ('status', 'detail', 'actions')))

    def test_a_document_is_kept_for_whoever_asks_and_shown_nowhere_else(self):
        run = self.start(wants_document=True)
        request = json.loads((self.worker.directory(run['id'] + '.1') / 'request.json').read_text())
        self.assertTrue(request['wants_document'])
        self.assertIsNone(self.runs.document(run['id']))
        self.play(run).finish('succeeded', 'Wrote it', document='The long text')
        shown = self.get(run)
        self.assertTrue(shown['attempts'][0]['ended']['has_document'])
        self.assertNotIn('The long text', json.dumps([shown, self.runs.view(), self.runs.observations(self.clock.now())]))
        self.restart()
        self.assertEqual('The long text', self.runs.document(run['id']))
        self.assertFalse(self.runs.deliver(self.worker.poll(run['id'] + '.1')))    # The same ending again is no news.
        self.refused(400, 'wants_document', self.start, request_id='two', wants_document='yes')

    def test_a_document_that_cannot_be_used_does_not_hold_up_the_result(self):
        for n, (wants, document, kept) in enumerate(((True, dict(about='x'), None), (True, 'x' * 60001, None), (True, ' ', None), (False, 'Not asked for', None), (True, 'x' * 60000, 'x' * 60000))):
            with self.subTest(n):
                run = self.start(request_id=str(n), wants_document=wants)
                self.runs.deliver(report(run['id'] + '.1', 'ended', result=dict(outcome='succeeded', summary='Done', document=document)))
                self.assertEqual(('succeeded', kept), (self.get(run)['status'], self.runs.document(run['id'])))
                self.assertEqual(kept is not None, 'has_document' in self.get(run)['attempts'][0]['ended'])

    def test_the_same_request_starts_one_run_even_when_sent_at_once(self):
        threads = [threading.Thread(target=self.start) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(1, len(self.launches))
        self.assertEqual(1, len(self.runs.view()['runs']))
        self.refused(409, 'something different', self.start, goal='Another goal')
        self.revision = 'C'  # A repeat still finds the first run after the stack moved.
        self.assertEqual(1, len(self.start()['attempts']))

    def test_bad_requests_record_nothing(self):
        for status, fields in ((400, dict(goal=' ')), (400, dict(workstream='gone')), (400, dict(stack='gone')),
                               (400, dict(repeatable='yes')), (400, dict(worker='gone')), (400, dict(surprise=1)),
                               (400, dict(project='../x')), (409, dict(stack='main', revision='A'))):
            with self.subTest(fields):
                self.refused(status, '.', self.start, **fields)
        self.assertFalse(self.runs.store.exists())

    def test_a_crash_between_recording_and_launching_does_nothing_and_says_so(self):
        self.worker.launch = lambda request: (_ for _ in ()).throw(RuntimeError('app closed here'))
        run = self.start()
        self.restart()
        self.assertEqual('queued', self.get(run)['status'])
        self.later(181)
        shown = self.get(run)
        self.assertEqual('failed', shown['status'])
        self.assertIn('nothing was done', shown['detail'])
        self.assertFalse(shown['actions']['start_again']['needs_check'])
        # A worker that turns up after that finds the door closed.
        (self.worker.directory(run['id'] + '.1') / 'request.json').write_text('{}')
        self.assertFalse(Mailbox(self.worker.directory(run['id'] + '.1'), self.clock).begin('late'))


class SilenceTests(RunCase):
    def test_silence_is_unknown_and_goes_away_when_the_worker_returns(self):
        run = self.start()
        box = self.play(run)
        self.get(run)
        self.later(61)
        shown = self.get(run)
        self.assertEqual('lost', shown['status'])
        self.assertIn('has not ended', shown['detail'])
        self.assertNotIn('start_again', shown['actions'])
        self.refused(409, 'could do the work twice', self.act, run, 'start_again', note='I looked')
        self.restart()
        self.assertEqual('lost', self.get(run)['status'])
        box.beat('Back')
        self.assertEqual('running', self.get(run)['status'])
        self.later(61)
        self.get(run)
        self.get(run)
        self.assertEqual(['attempt_began', 'went_quiet', 'heard_again', 'went_quiet'], self.kinds(run)[2:])

    def test_a_dead_machine_is_noticed_without_it_reporting(self):
        run = self.start()
        self.play(run)
        self.get(run)
        self.worker.poll = lambda attempt: (_ for _ in ()).throw(OSError('no route'))
        shown = self.get(run)
        self.assertEqual(('running', 'no route'), (shown['status'], shown['problem']))
        self.later(61)
        shown = self.get(run)
        self.assertEqual('lost', shown['status'])
        self.assertIn('nothing confirms that it ended', shown['detail'])
        o, = self.runs.observations(self.clock.now())
        self.restart()
        self.assertEqual([(o['version'], o['since'])], [(p['version'], p['since']) for p in self.runs.observations(self.clock.now())])

    def test_a_check_that_hangs_says_nothing_about_the_agent(self):
        run = self.start()
        self.play(run)
        self.later(50)
        self.get(run)       # It has been quiet for 50 seconds, which is no reason to worry.
        self.runs._check = lambda *args: False      # From now on no check comes back.
        self.later(20)
        self.assertEqual('running', self.get(run)['status'])
        self.later(41)
        shown = self.get(run)
        self.assertEqual('lost', shown['status'])
        self.assertIn('nothing confirms that it ended', shown['detail'])

    def test_repeatable_work_may_start_again_and_the_old_result_does_not_count(self):
        run = self.start(repeatable=True)
        old = self.play(run)
        self.later(61)
        run = self.act(self.get(run), 'start_again')
        self.assertEqual(2, len(run['attempts']))
        self.assertTrue(old.stop_requested())
        new = self.play(run, 's2')
        old.finish('succeeded', 'Old map')
        shown = self.get(run)
        self.assertEqual('running', shown['status'])
        self.assertIn('set aside', shown['attempts'][0]['ended']['ignored'])
        new.finish('succeeded', 'New map')
        self.assertEqual('New map', self.get(run)['detail'])

    def test_a_worker_missing_from_the_configuration_is_lost_and_can_only_be_closed(self):
        run = self.start()
        self.worker = MailboxWorker(self.root / 'agent-runs', 'other')
        self.restart()
        self.later(181)
        shown = self.get(run)
        self.assertEqual(('lost', ['close']), (shown['status'], list(shown['actions'])))
        self.assertEqual('stopped', self.act(run, 'close', outcome='abandoned')['status'])


class EndingTests(RunCase):
    def die(self, run):
        self.play(run).close()

    def test_a_worker_that_vanished_needs_a_check_before_unrepeatable_work_goes_on(self):
        run = self.start()
        self.die(run)
        shown = self.get(run)
        self.assertEqual('lost', shown['status'])
        self.assertIn('partly done', shown['detail'])
        for action in ('resume', 'start_again'):
            self.refused(409, 'not safe to repeat', self.act, run, action)
        run = self.act(run, 'resume', note='Two of four charts exist')
        request = json.loads((self.worker.directory(run['attempts'][-1]['id']) / 'request.json').read_text())
        self.assertEqual(('s1', 'Two of four charts exist'), (request['resume_session'], request['note']))

    def test_two_people_or_tabs_cannot_start_the_next_attempt_twice(self):
        run = self.start(repeatable=True)
        self.die(run)
        run = self.get(run)
        self.act(run, 'start_again')
        self.refused(409, 'changed while you were looking', self.act, run, 'start_again')
        self.assertEqual(2, len(self.launches))

    def test_a_planned_stop_is_not_a_failure(self):
        run = self.start()
        box = self.play(run)
        self.assertIn('Asked to stop', self.act(run, 'stop')['detail'])
        self.assertTrue(box.stop_requested())
        box.finish('stopped', 'Halfway')
        shown = self.get(run)
        self.assertEqual(('stopped', False), (shown['status'], shown['needs_person']))
        self.assertFalse(shown['actions']['resume']['needs_check'])

    def test_a_stop_before_the_worker_begins_prevents_it(self):
        run = self.act(self.start(), 'stop')
        self.assertEqual('stopped', run['status'])
        self.assertFalse(Mailbox(self.worker.directory(run['id'] + '.1'), self.clock).begin('late'))

    def test_success_for_another_or_unnamed_revision_does_not_count(self):
        for number, (revision, words) in enumerate((('A', 'for revision A'), (None, 'did not say'))):
            with self.subTest(revision):
                run = self.start(request_id=str(number), stack='main')
                self.play(run).finish('succeeded', 'Done', revision)
                shown = self.get(run)
                self.assertEqual('failed', shown['status'])
                self.assertIn(words, shown['detail'])
                self.assertNotIn('resume', shown['actions'])

    def test_a_result_for_a_revision_that_was_replaced_says_so(self):
        run = self.start(stack='main')
        self.play(run).finish('succeeded', 'Done', 'B')
        self.revision = 'C'
        o, = self.runs.observations(self.clock.now())
        self.assertEqual(('B', 'succeeded'), (o['subject']['revision'], o['facts']['status']))
        self.assertIn('now at C', o['facts']['detail'])

    def test_repeated_and_contradictory_results_change_nothing(self):
        run = self.start()
        self.play(run).finish('failed', 'No ink')
        self.get(run)
        aid = run['id'] + '.1'
        same = report(aid, 'ended', result=dict(outcome='failed', summary='No ink'))
        other = report(aid, 'ended', result=dict(outcome='succeeded', summary='Found ink'))
        self.assertEqual([False, True, False, False], [
            self.runs.deliver(same), self.runs.deliver(other), self.runs.deliver(other), self.runs.deliver(report(aid, 'alive'))])
        shown = self.get(run)
        self.assertEqual(('failed', ['Found ink']), (shown['status'], [r['summary'] for r in shown['attempts'][0]['late']]))
        self.refused(404, 'Unknown attempt', self.runs.deliver, report('run-other.1', 'alive'))

    def test_closing_settles_the_run_and_a_late_result_does_not_reopen_it(self):
        run = self.start()
        box = self.play(run)
        self.refused(409, 'not possible', self.act, run, 'close', outcome='done', note='x')
        self.later(61)
        self.get(run)
        self.refused(400, 'how you know', self.act, run, 'close', outcome='done')
        self.assertEqual('succeeded', self.act(run, 'close', outcome='done', note='I drew it by hand')['status'])
        box.finish('failed', 'Too late')
        shown = self.get(run)
        self.assertEqual(('succeeded', 'I drew it by hand', {}), (shown['status'], shown['detail'], shown['actions']))
        self.refused(409, 'closed', self.act, run, 'start_again')

    def test_a_damaged_result_is_not_a_success(self):
        for number, content in enumerate(('{"outcome": "succ', '[]', '{"attempt": "run-x.1", "outcome": "succeeded"}',
                                          '{"attempt": "ID", "outcome": "great"}')):
            with self.subTest(content):
                run = self.start(request_id=str(number))
                box = self.play(run)
                aid = run['id'] + '.1'
                (box.directory / 'result.json').write_text(content.replace('ID', aid))
                box.close()
                shown = self.get(run)
                self.assertEqual('lost', shown['status'])
                self.assertIn('could not be used', shown['detail'])


    def test_a_worker_that_vanished_leaves_its_last_words(self):
        run = self.start()
        box = self.play(run)
        box.beat('Drawing the third chart')
        box.close()
        self.assertIn('Drawing the third chart', self.get(run)['detail'])


class QuestionTests(RunCase):
    def test_a_question_waits_for_one_answer(self):
        run = self.start()
        box = self.play(run)
        box.beat('Waiting', dict(id='q1', text='North up?'))
        shown = self.get(run)
        self.assertEqual(('waiting_for_person', 'North up?'), (shown['status'], shown['question']['text']))
        first, = self.runs.observations(self.clock.now())
        self.later(5)
        box.beat('Waiting', dict(id='q1', text='North up?'))
        second, = self.runs.observations(self.clock.now())
        self.assertEqual([first[k] for k in ('version', 'since')], [second[k] for k in ('version', 'since')])
        for question in ('q2', None, ['q1']):
            self.refused(409, 'no longer open', self.act, run, 'answer', question=question, answer='Yes')
        self.assertEqual('running', self.act(run, 'answer', question='q1', answer='Yes')['status'])
        self.assertEqual('Yes', box.answer('q1'))
        self.refused(409, 'not possible', self.act, run, 'answer', question='q1', answer='No')

    def test_an_answer_lost_in_a_crash_is_sent_again(self):
        run = self.start()
        box = self.play(run)
        box.beat('Waiting', dict(id='q1', text='North up?'))
        self.get(run)
        send, self.worker.answer = self.worker.answer, lambda *args: (_ for _ in ()).throw(OSError('app closed here'))
        self.act(run, 'answer', question='q1', answer='Yes')
        self.assertIsNone(box.answer('q1'))
        self.worker.answer = send
        self.restart()
        self.get(run)
        self.assertEqual('Yes', box.answer('q1'))


class ContractTests(RunCase):
    def test_every_status_makes_one_valid_observation(self):
        self.start(request_id='queued')
        for outcome in ('succeeded', 'failed', 'stopped'):
            self.play(self.start(request_id=outcome)).finish(outcome, 'x' * 9000)
        self.play(self.start(request_id='lost')).close()
        self.play(self.start(request_id='running')).beat('Drawing')
        self.play(self.start(request_id='asks')).beat('Waiting', dict(id='q', text='Which?'))
        found = [contracts.observation(o) for o in self.runs.observations(self.clock.now())]
        self.assertEqual(7, len({o['external_id'] for o in found}))
        self.assertEqual({'queued', 'succeeded', 'failed', 'stopped', 'lost', 'running', 'waiting_for_person'},
                         {o['facts']['status'] for o in found})
        self.assertEqual({'laptop'}, {o['facts']['location'] for o in found})

    def test_reports_are_checked(self):
        for bad in (dict(state='fine'), dict(state='alive', heartbeat='noon'), dict(state='alive', question='Which?'),
                    dict(state='alive', progress=dict(done=3, total=2)), dict(state='alive', recent=['x']),
                    dict(state='ended', result=dict(outcome='great')), dict(state='alive', started='no'),
                    dict(state='alive', session='--flag'), dict(state='alive', session='a b'),
                    dict(state='alive', question=dict(id='\ud800', text='Hm?'))):
            with self.subTest(bad), self.assertRaises(ValueError):
                report('a.1', **bad)
        self.assertEqual('Half a ?', report('a.1', 'alive', detail='Half a \ud83d')['detail'])

    def test_settings_are_checked(self):
        fake = dict(name='laptop', fake=True)
        self.assertEqual('laptop', make_workers(dict(workers=[fake]), self.root)[0].where)
        for bad in (dict(workers=[]), dict(workers=[fake, fake]), dict(workers=[dict(name='x')]), dict(workers=[fake], extra=1),
                    dict(workers=[fake], heartbeat_seconds=50), dict(workers=[fake], check_every_seconds=50), dict(workers=[fake], lost_after_seconds=True),
                    dict(workers=[dict(fake, surprise=1)]), dict(workers=[dict(name='x', command='echo hi')]),
                    dict(workers=[dict(name='x', commands=dict(start=['a']))]), dict(workers=[dict(name='x', fake=False)]),
                    dict(workers=[dict(name='x', where=3, fake=True)])):
            with self.subTest(bad), self.assertRaises(ValueError):
                make_workers(bad, self.root)



class Box(Worker):
    """Another machine, played by the test. says holds what it reports for each attempt."""
    name, slow = 'box', False
    can = frozenset({'stop', 'force_stop', 'resume', 'answer'})

    def __init__(self):
        self.says, self.calls, self.full = {}, [], False

    def launch(self, request):
        self.calls.append(('launch', request['resume_session'], request['note']))
        if self.full:
            raise NotStarted('The box is full')

    def poll(self, attempt):
        return report(attempt, **self.says.get(attempt, dict(state='starting', started=False)))

    def stop(self, attempt):
        self.calls.append(('stop',))

    def force_stop(self, attempt):
        self.calls.append(('force_stop',))

    def answer(self, attempt, question_id, text):
        self.calls.append(('answer', question_id, text))


class BoxCase(RunCase):
    def setUp(self):
        super().setUp()
        self.use(Box())

    def use(self, box):
        self.worker = self.box = box
        self.restart()

    def says(self, run, state='alive', ahead=0, **facts):
        """The box reports. ahead is how many seconds its clock is ahead of ours."""
        if state == 'alive':
            facts = dict(dict(heartbeat=format_time(self.clock.now() + timedelta(seconds=ahead))), **facts)
        self.box.says[run['attempts'][-1]['id']] = dict(facts, state=state)
        return self.get(run)

    def stopped(self, run, **facts):
        return self.says(run, 'ended', result=dict(outcome='stopped', summary='3 of 5 done'), **facts)

    def checks(self, run):
        return {name: rule['needs_check'] for name, rule in run['actions'].items() if 'needs_check' in rule}


class RepeatTests(BoxCase):
    def test_an_attempt_that_never_started_does_not_hide_what_an_earlier_one_did(self):
        run = self.stopped(self.start(), session='S')
        self.assertEqual(dict(resume=False, start_again=True), self.checks(run))
        self.box.full = True
        run = self.act(run, 'resume')
        self.assertEqual(('failed', dict(resume=False, start_again=True)), (run['status'], self.checks(run)))
        self.assertNotIn('nothing was done', run['detail'])
        self.refused(409, 'not safe to repeat', self.act, run, 'start_again')
        self.box.full = False
        self.act(run, 'resume')
        self.assertEqual(('launch', 'S', None), self.box.calls[-1])

    def test_a_note_is_needed_once_and_reaches_the_attempt_that_starts(self):
        run = self.says(self.start(), 'ended', session='S')
        self.refused(409, 'not safe to repeat', self.act, run, 'resume')
        self.box.full = True
        run = self.act(run, 'resume', note='Two charts exist')
        self.assertEqual(dict(resume=False, start_again=False), self.checks(run))
        self.box.full = False
        run = self.act(run, 'resume')
        self.assertEqual(('launch', 'S', 'Two charts exist'), self.box.calls[-1])
        run = self.says(run, 'ended', session='S')
        self.assertEqual(dict(resume=True, start_again=True), self.checks(run))

    def test_an_older_session_does_not_know_what_a_later_attempt_did(self):
        run = self.act(self.stopped(self.start(), session='S'), 'start_again', note='Nothing usable')
        run = self.stopped(run)
        self.assertTrue(run['actions']['resume']['needs_check'])

    def test_a_working_agent_is_never_called_not_started(self):
        run = self.says(self.start())
        for answer in (dict(state='starting', started=False), dict(state='ended', started=False)):
            self.box.says[run['id'] + '.1'] = answer
            shown = self.get(run)
            self.assertEqual('running', shown['status'])
            self.assertIn('seen working', shown['problem'])
        self.later(61)
        shown = self.get(run)
        self.assertEqual(('lost', {}), (shown['status'], self.checks(shown)))

    def test_a_moved_directory_proves_nothing(self):
        for seen in (True, False):
            with self.subTest(seen=seen):
                self.use(MailboxWorker(self.root / 'agent-runs'))
                run = self.start(request_id=str(seen))
                box = self.play(run)
                if seen:
                    self.get(run)
                self.use(MailboxWorker(self.root / 'moved'))
                self.later(181)
                shown = self.get(run)
                self.assertEqual(('lost', {}), (shown['status'], self.checks(shown)))
                self.assertIn('no longer in', shown['problem'])
                self.use(MailboxWorker(self.root / 'agent-runs'))
                box.beat('Still here')
                self.assertEqual('running', self.get(run)['status'])

    def test_a_worker_missing_after_the_end_leaves_only_closing(self):
        run = self.says(self.start(), 'ended', session='S')
        other = Box()
        other.name = 'other'
        self.use(other)
        shown = self.get(run)
        self.assertEqual({'close': {}}, shown['actions'])
        self.refused(409, 'no longer in the configuration', self.act, run, 'start_again', note='x')

    def test_a_session_continued_by_hand_is_shown_and_not_resumed_blindly(self):
        for repeatable in (False, True):
            with self.subTest(repeatable=repeatable):
                self.restart()
                run = self.start(request_id=str(repeatable), repeatable=repeatable)
                self.says(run, session='S')
                self.box.sessions = lambda: [session('S', 'By hand', 'alive', heartbeat=format_time(self.clock.now()))]
                self.runs._list(self.box)
                self.assertEqual([], self.runs.view()['sessions'])
                self.stopped(run, session='S')
                self.assertEqual([], self.runs.view()['sessions'])  # That list is older than the end.
                self.later(5)
                self.runs._list(self.box)
                self.assertEqual(['By hand'], [s['title'] for s in self.runs.view()['sessions']])
                self.assertIn('open on box', self.get(run)['actions']['resume']['why'])
                self.refused(409, 'open on box', self.act, run, 'resume')
                self.box.sessions = lambda: [session('S', 'By hand', 'ended')]
                self.runs._list(self.box)
                self.assertEqual(([], False), (self.runs.view()['sessions'], self.checks(self.get(run))['resume']))


class ReportTests(BoxCase):
    def test_one_unusable_report_does_not_hide_the_other_runs(self):
        for slow in (False, True):
            with self.subTest(slow=slow):
                self.use(Box())
                self.box.slow, self.runs.check_every = slow, 0
                good, bad = self.start(request_id='good%s' % slow), self.start(request_id='bad%s' % slow)
                self.runs.wait()
                self.box.says[good['id'] + '.1'] = dict(state='alive')
                self.box.poll = lambda attempt, poll=self.box.poll: (
                    dict(poll(attempt), question=dict(id='\ud800', text='Hm?')) if attempt.startswith(bad['id']) else poll(attempt))
                self.box.says[bad['id'] + '.1'] = dict(state='alive')
                self.runs.view()
                self.runs.wait()
                found = {r['id']: r['status'] for r in self.runs.view()['runs']}
                self.assertEqual('running', found[good['id']])
                self.assertIn(good['id'], [o['external_id'] for o in self.runs.observations(self.clock.now())])
                self.runs.wait()

    def test_a_question_newer_than_the_record_is_shown(self):
        run = self.start()
        before = self.runs._recorded()
        self.says(run, question=dict(id='q1', text='North up?'))
        self.runs.refresh = lambda: before
        o, = self.runs.observations(self.clock.now())
        self.assertEqual(('waiting_for_person', 'North up?'), (o['facts']['status'], o['facts']['question']))
        self.assertEqual('q1', self.runs.view()['runs'][0]['question']['id'])

    def test_an_answer_is_never_sent_to_another_question_with_the_same_id(self):
        run = self.says(self.start(), question=dict(id='q1', text='Rename the file?'))
        self.act(run, 'answer', question='q1', answer='Yes')
        self.box.calls.clear()
        shown = self.says(run, question=dict(id='q1', text='Delete the old charts?'))
        self.assertEqual(('waiting_for_person', 'Delete the old charts?', []),
                         (shown['status'], shown['question']['text'], self.box.calls))
        self.refused(409, 'no longer open', self.act, run, 'answer', question='q1', answer='Yes')
        self.act(run, 'answer', question=shown['question']['id'], answer='No')
        self.assertEqual(('answer', 'q1', 'No'), self.box.calls[0])
        self.use(MailboxWorker(self.root / 'agent-runs'))
        mailbox = self.play(self.start(request_id='two'))
        mailbox.beat('Waiting', dict(id='q1', text='Rename the file?'))
        with self.assertRaisesRegex(ValueError, 'already used'):
            mailbox.beat('Waiting', dict(id='q1', text='Delete the old charts?'))

    def test_silence_is_judged_by_this_machines_clock(self):
        for ahead in (8 * 3600, -120, 0):
            with self.subTest(ahead=ahead):
                self.restart()
                run = self.start(request_id=str(ahead))
                for _ in range(20):
                    self.later(10)
                    shown = self.says(run, ahead=ahead)
                    self.assertEqual('running', shown['status'])
                    self.assertLessEqual(shown['last_sign'], format_time(self.clock.now()))
                self.later(61)
                self.assertEqual('lost', self.get(run)['status'])
                self.restart()
                self.assertEqual('lost', self.get(run)['status'])
                self.assertEqual(['attempt_began', 'went_quiet'], self.kinds(run)[2:])

    def test_a_check_that_hangs_does_not_keep_an_agent_running(self):
        run = self.says(self.start(), heartbeat=None)
        self.assertEqual('running', run['status'])
        self.runs.refresh = self.runs._recorded  # Checks no longer return.
        self.later(61)
        self.assertEqual('lost', self.get(run)['status'])

    def test_two_first_checks_at_once_do_not_make_a_healthy_agent_lost(self):
        run = self.says(self.start())
        self.restart()
        translate, second = self.runs._by_our_clock, threading.Thread(target=self.runs.refresh)

        def interrupted(attempt, report):
            found = translate(attempt, report)
            if second.ident is None:  # The first check is halfway when the second one finds a newer heartbeat.
                self.later(1)
                self.box.says[run['id'] + '.1'] = dict(state='alive', heartbeat=format_time(self.clock.now()))
                second.start()
                second.join(0.2)
            return found
        self.runs._by_our_clock = interrupted
        self.runs.refresh()
        second.join()
        self.assertEqual({}, self.runs._problems)
        self.assertNotIn('went_quiet', self.kinds(run))

    def test_an_older_report_changes_nothing(self):
        run = self.start()
        old = report(run['id'] + '.1', 'alive', heartbeat=format_time(self.clock.now()), detail='Old')
        self.later(300)
        self.says(run, detail='New')
        self.assertFalse(self.runs.deliver(old))
        self.assertFalse(self.runs.deliver(report(run['id'] + '.1', 'starting', started=False)))
        shown = self.runs._show(self.runs._recorded()[run['id']], self.clock.now(), {})
        self.assertEqual(('running', 'New'), (shown['status'], shown['progress_text']))

    def test_other_machines_can_correct_the_time_of_their_sessions(self):
        clock = SystemClock()
        row = dict(id='s', title='x', state='alive', heartbeat=format_time(clock.now() + timedelta(hours=8, seconds=-60)))
        found, = read_sessions(dict(now=format_time(clock.now() + timedelta(hours=8)), sessions=[row]), 'test')
        self.assertAlmostEqual(60, (clock.now() - parse_time(found['heartbeat'])).total_seconds(), delta=5)

    def test_the_terminal_list_shows_no_control_characters(self):
        self.box.sessions = lambda: [session('s', 'Evil \x1b[2J', 'alive', detail='One\nlaptop  working  Forged', heartbeat=None)]
        self.runs._list(self.box)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print_list(self.runs)
        self.assertEqual(1, len(out.getvalue().splitlines()))
        self.assertNotIn('\x1b', out.getvalue())


class MemoryTests(BoxCase):
    """What is known about a machine that does not answer, also after the app restarts."""

    def cut_off(self):
        def unreachable(*args):
            raise OSError('No route to host')
        self.box.poll = self.box.sessions = unreachable

    def listing(self, *found):
        self.box.sessions = lambda: [session(i, 'Chart ' + i, 'alive', idle=idle, detail='Page 3',
                                             heartbeat=format_time(self.clock.now())) for i, idle in found]
        self.runs._list(self.box)

    def fail(self, times=1):
        for _ in range(times):
            with self.assertRaises(OSError):
                self.runs._list(self.box)
            self.runs._problems[('list', 'box')] = 'No route to host'   # As the background thread does.

    def warnings(self):
        return [w['detail'] for w in self.runs.silent_machines()]

    def test_a_machine_that_stops_answering_is_named_with_what_was_open_there(self):
        self.listing(('a', False), ('b', True), ('c', False))
        self.cut_off()
        self.later(300)
        self.fail()
        self.assertEqual([], self.warnings())   # Once can be a hiccup.
        self.fail()
        text, = self.warnings()
        for part in ('box', '5 minutes ago', '2 working, 1 open but not working', 'No route to host'):
            self.assertIn(part, text)
        self.listing(('a', False))
        self.assertEqual([], self.warnings())

    def test_a_short_silence_or_an_empty_machine_is_no_news(self):
        self.listing(('a', False))
        self.cut_off()
        self.later(30)
        self.fail(3)
        self.assertEqual([], self.warnings())
        self.listing()
        self.cut_off()
        self.later(3000)
        self.fail(3)
        self.assertEqual([], self.warnings())

    def test_a_machine_that_never_answered_is_named(self):
        self.cut_off()
        self.fail(2)
        self.assertIn('never been seen', self.warnings()[0])

    def test_machines_are_asked_while_nobody_looks(self):
        self.box.slow, asked = True, []
        self.box.sessions = lambda: asked.append(1) or []
        self.runs.refresh()
        self.runs.wait()
        self.assertEqual([], asked)     # A command that starts one run does not wait for every machine.
        self.runs._watcher = object()
        self.runs.refresh()
        self.runs.wait()
        self.assertEqual([1], asked)

    def test_a_machine_that_another_worker_still_sees_is_not_called_silent(self):
        self.listing(('a', False))
        other = Box()
        other.name, other.sessions = 'other', self.box.sessions
        self.runs.workers['other'] = other
        self.runs._checks['other'] = threading.Semaphore(1)
        self.cut_off()
        self.later(300)
        self.runs._list(other)
        self.fail(2)
        self.assertEqual([], self.warnings())
        self.assertEqual([('other', False)], [(s['worker'], s['quiet']) for s in self.runs.view()['sessions']])

    def test_a_restart_keeps_the_sessions_and_the_warning(self):
        self.listing(('a', False))
        self.runs._save()
        self.restart()
        self.assertEqual([], self.runs.view()['sessions'])  # Nothing would ever list this worker again.
        self.box.slow = True
        self.restart()
        self.box.slow = False   # The test lists by itself from here on.
        self.cut_off()
        shown, = self.runs.view()['sessions']
        self.assertEqual(('Chart a', 'Page 3', True), (shown['title'], shown['detail'], shown['quiet']))    # Not confirmed yet.
        self.assertEqual([], self.warnings())
        self.later(120)
        self.fail(2)
        self.assertIn('2 minutes ago', self.warnings()[0])
        self.assertIsNotNone(self.runs.view()['workers'][0]['last_listed'])
        self.listing(('a', False))
        self.assertEqual([False], [s['quiet'] for s in self.runs.view()['sessions']])

    def test_a_restart_keeps_the_last_step_of_a_run_that_is_then_lost(self):
        run = self.says(self.start(), detail='Drawing page 3', progress=dict(done=3, total=5), session='S')
        seen = run['last_sign']
        self.runs._save()
        self.restart()
        self.cut_off()
        self.later(600)
        run = self.get(run)
        self.assertEqual(('lost', 'Drawing page 3', dict(done=3, total=5), seen),
                         (run['status'], run['progress_text'], run['progress'], run['last_sign']))

    def test_what_was_remembered_is_no_sign_of_life(self):
        run = self.says(self.start(), heartbeat='2042-03-10T09:00:00Z')     # Its clock is an hour behind.
        self.assertEqual('running', run['status'])
        self.runs._save()
        self.restart()
        self.later(600)
        self.assertEqual('lost', self.get(run)['status'])
        self.assertEqual('running', self.says(run)['status'])

    def test_a_clock_that_was_set_back_does_not_hide_silence(self):
        run = self.says(self.start())
        self.runs._save()
        self.clock = ReplayClock('2042-03-10T05:00:00Z')
        self.restart()
        self.cut_off()
        self.get(run)
        self.later(120)
        self.assertEqual('lost', self.get(run)['status'])

    def test_a_restart_keeps_the_last_sign_of_a_run_that_vanished(self):
        run = self.says(self.start(), detail='Drawing page 3', recent=[dict(at=None, text='Page 2')])
        seen = run['last_sign']
        self.later(5)
        self.assertEqual('lost', self.says(run, 'ended', heartbeat=seen, recent=run['recent'])['status'])
        for _ in range(2):
            self.runs._save()
            self.restart()
            shown = self.get(run)
            self.assertEqual(('lost', seen, run['recent']), (shown['status'], shown['last_sign'], shown['recent']))
        self.act(run, 'start_again', note='Nothing was drawn')
        self.runs._save()
        self.assertNotIn(run['attempts'][-1]['id'], (self.root / 's.last-known.json').read_text())

    def test_an_attempt_that_succeeded_is_forgotten_and_a_damaged_file_is_ignored(self):
        run = self.says(self.start(), detail='Drawing')
        self.runs._save()
        path = self.root / 's.last-known.json'
        self.assertIn(run['id'], path.read_text())
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        self.says(run, 'ended', result=dict(outcome='succeeded', summary='Drawn'))
        self.runs._save()
        self.assertNotIn(run['id'], path.read_text())
        for text in ('{"version": 1, "attempts"', '[]', '{"version": 1, "attempts": {"x.1": {}}, "sessions": {}}'):
            path.write_text(text)
            with contextlib.redirect_stderr(io.StringIO()):
                self.restart()
            self.assertEqual('succeeded', self.get(run)['status'])


class StopTests(BoxCase):
    def test_a_kill_is_offered_after_a_while_and_is_not_dropped_while_a_stop_is_on_its_way(self):
        run = self.says(self.start())
        self.box.slow, arrived = True, threading.Event()
        stop = self.box.stop
        self.box.stop = lambda attempt: (stop(attempt), arrived.wait(5))
        self.refused(409, 'few seconds', self.act, self.act(run, 'stop'), 'force_stop')
        self.later(11)
        self.says(run)
        self.act(run, 'force_stop')
        for _ in range(100):
            if ('force_stop',) in self.box.calls:
                break
            threading.Event().wait(0.02)
        self.assertIn(('force_stop',), self.box.calls)
        arrived.set()
        self.runs.wait()
        self.box.calls.clear()
        self.runs._checked.clear()
        self.runs.view()
        self.runs.wait()
        self.assertEqual([('force_stop',)], self.box.calls)

    def test_a_check_during_the_launch_cannot_end_the_run(self):
        self.box.slow, self.runs.check_every = True, 0
        go = threading.Event()
        self.box.launch = lambda request: go.wait(5)
        self.box.poll = lambda attempt: report(attempt, 'ended', started=False)
        run = self.start()
        for _ in range(3):
            self.runs.view()
        self.assertEqual({('launch', run['id'] + '.1'), ('list', 'box')}, self.runs._busy | {('list', 'box')})
        self.assertEqual('queued', self.get(run)['status'])
        go.set()
        self.runs.wait()


if __name__ == '__main__':
    unittest.main()
