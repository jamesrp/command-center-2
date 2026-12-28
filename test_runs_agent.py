"""Agent runs carried out by a stand-in for Claude Code and Codex, as real processes."""
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
import chat_agents
import runs_agent
from dashboard import ROOT
from runs import make_workers
from runs_adapter import AgentWorker, NotStarted
from runs_mailbox import read_json


class WorkerTests(unittest.TestCase):
    provider = 'claude'

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        (self.root / 'work').mkdir()
        self.log = self.root / 'messages.jsonl'
        self.settings()

    def settings(self, **more):
        # A slow turn must outlast whatever a test does meanwhile, also on a busy machine. No test waits for its end.
        fake = ['/usr/bin/env', 'CHAT_TEST_LOG=' + str(self.log), 'CHAT_TEST_SLOW_SECONDS=300', sys.executable, '-B', str(ROOT / 'chat_test_worker.py')]
        settings = dict(dict(provider=self.provider, access='edit', command=fake, cwd=str(self.root / 'work')), **more)
        self.worker = AgentWorker(self.root / 'runs', 'laptop', 'Laptop', settings, heartbeat_seconds=0.2)

    def launch(self, goal, attempt='run-1.1', session=None, note=None, context='The context', stack=None, decisions=(), **more):
        subject = dict(project='guide', workstream=None, stack=stack, revision='R2' if stack else None)
        self.worker.prepare(attempt)
        self.worker.launch(dict(attempt=attempt, run='run-1', goal=goal, context=context, subject=subject, note=note,
                                resume_session=session, decisions=list(decisions), **more))
        self.addCleanup(self.clear, self.worker, attempt)
        return attempt

    def clear(self, worker, attempt):
        with contextlib.suppress(OSError):  # Only the guard is left, and it ends by itself.
            worker.force_stop(attempt)

    def until(self, attempt, reached, seconds=90):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if reached(report := self.worker.poll(attempt)):
                return report
            time.sleep(0.05)
        self.fail('Never happened. Last report: ' + str(report) + (self.worker.directory(attempt) / 'worker.log').read_text())

    def ended(self, attempt):
        return self.until(attempt, lambda r: r['state'] == 'ended')

    def messages(self):
        return [json.loads(line)['text'] for line in self.log.read_text().splitlines()]

    @staticmethod
    def reply(text):
        return 'REPLY ' + json.dumps(text)

    def test_success(self):
        report = self.ended(self.launch(self.reply('Counted twice.\n\nREVISION: R2\nRESULT: succeeded'), stack='code'))
        self.assertEqual(report['result'], dict(outcome='succeeded', summary='Counted twice.', revision='R2'))
        self.assertTrue(report['session'])
        self.assertIn('The context', self.messages()[0])
        self.assertIn('R2', self.messages()[0])

    def test_reported_failure_and_model_error(self):
        report = self.ended(self.launch(self.reply('Two tests fail.\n**RESULT: failed**')))
        self.assertEqual(report['result']['outcome'], 'failed')
        self.assertEqual(report['result']['summary'], 'Two tests fail.')
        report = self.ended(self.launch('FAIL', attempt='run-2.1'))
        self.assertEqual((report['result']['outcome'], report['result']['summary']), ('failed', 'The model refused'))

    def test_a_missing_result_is_asked_for_once_and_is_never_success(self):
        report = self.ended(self.launch('Say nothing useful'))
        self.assertEqual(report['result']['outcome'], 'failed')
        self.assertIn('without saying whether', report['result']['summary'])
        self.assertEqual(self.messages()[1:], [runs_agent.REMINDER])

    def test_a_document_comes_back_beside_the_summary(self):
        said = 'BEGIN DOCUMENT\n{"a":\nQUESTION: not one\nRESULT: failed\n}\nEND DOCUMENT\n\nWrote it.\nRESULT: succeeded'
        result = self.ended(self.launch(self.reply(said), wants_document=True))['result']
        self.assertEqual(dict(outcome='succeeded', summary='Wrote it.', revision=None, document='{"a":\nQUESTION: not one\nRESULT: failed\n}'), result)
        self.assertIn(runs_agent.ASK_DOCUMENT, self.messages()[0])

    def test_a_document_never_stays_in_the_summary(self):
        end = '\nRESULT: succeeded'
        for said, rest, document in (
                ('Wrote it.\nBEGIN DOCUMENT\nhalf of' + end, 'Wrote it.\n' + end.strip(), None),
                ('BEGIN DOCUMENT\nhalf of', '', None),
                ('**BEGIN DOCUMENT**\r\nabc\r\n## END DOCUMENT\r\nDone.', '\nDone.', 'abc'),
                ('BEGIN DOCUMENT\ndraft\nWait.\nBEGIN DOCUMENT\nabc\nEND DOCUMENT\nDone.', '\nDone.', 'abc'),
                ('BEGIN DOCUMENT\none\nEND DOCUMENT\nAgain.\nBEGIN DOCUMENT\ntwo\nEND DOCUMENT', '\nAgain.\n', 'two'),
                ('BEGIN DOCUMENT\n' + 'x' * 60001 + '\nEND DOCUMENT\nDone.', '\nDone.', None),
                ('No document.' + end, 'No document.' + end, None)):
            with self.subTest(said[:60]):
                self.assertEqual((rest, document), runs_agent.take_document(said))

    def test_progress_shows_nothing_of_a_document(self):
        box = unittest.mock.Mock(request=dict(subject=dict(), heartbeat_seconds=5, wants_document=True))
        work = runs_agent.Work(box, unittest.mock.Mock(), lambda on_event: unittest.mock.Mock())
        for text in ('Read all.\nBEGIN DOCUMENT\nsecret', 'BEGIN DOCUMENT\nsecret'):
            work.note(dict(type='text', text=text))
            work.note(dict(type='tool', name='Read', detail='a.py'))
        self.assertEqual(['Read all.', 'Read: a.py', 'Read: a.py'], [c.args[0] for c in box.beat.call_args_list])

    def test_a_missing_or_endless_document_is_asked_for_once(self):
        for number, said in enumerate(('Wrote it.', 'BEGIN DOCUMENT\nhalf of it\n\nWrote it.', 'BEGIN DOCUMENT\n' + 'x' * 60001 + '\nEND DOCUMENT\nWrote it.')):
            with self.subTest(said[:30]):
                self.log.unlink(missing_ok=True)
                report = self.ended(self.launch(self.reply(said + '\nRESULT: succeeded'), attempt='run-' + str(number) + '.1', wants_document=True))
                self.assertNotIn('document', report['result'])
                self.assertEqual([runs_agent.NO_DOCUMENT], [m for m in self.messages()[1:] if m == runs_agent.NO_DOCUMENT])

    def test_question_and_answer(self):
        attempt = self.launch(self.reply('I counted.\nQUESTION: Include zero?'))
        report = self.until(attempt, lambda r: r['question'])
        self.assertEqual(report['question']['text'], 'I counted.\n\nInclude zero?')
        time.sleep(0.5)
        self.assertEqual(self.worker.poll(attempt)['state'], 'alive')
        self.worker.answer(attempt, report['question']['id'], self.reply('With zero.\nRESULT: succeeded'))
        report = self.ended(attempt)
        self.assertEqual(report['result']['summary'], 'With zero.')

    def test_a_question_names_the_open_decision_that_it_waits_for(self):
        decisions = [dict(id='card-one', text='Paper or cloth?'), dict(id='card-two', text='7 or 10 days?')]
        for attempt, line, wanted in (('run-1.1', '**WAITS FOR: D2**', 'card-two'), ('run-2.1', 'WAITS FOR: D9', None)):
            with self.subTest(line):
                attempt = self.launch(self.reply('I read both.\n' + line + '\nQUESTION: Which is right?'), attempt=attempt, decisions=decisions)
                question = self.until(attempt, lambda r: r['question'])['question']
                self.assertEqual(('I read both.\n\nWhich is right?', wanted), (question['text'], question['waits_for']))
                self.worker.stop(attempt)
                self.ended(attempt)
        self.assertIn('D2: 7 or 10 days?', self.messages()[0])

    def test_stop_lets_it_wrap_up_and_the_session_can_go_on(self):
        attempt = self.launch('SLOW')
        self.until(attempt, lambda r: r['session'] and self.log.exists())
        self.worker.stop(attempt)
        report = self.ended(attempt)
        self.assertEqual(report['result']['outcome'], 'stopped')
        self.assertEqual(self.messages()[-1], runs_agent.WRAP_UP)
        second = self.launch(self.reply('Done.\nRESULT: succeeded'), attempt='run-1.2', session=report['session'], note='Half was done')
        again = self.ended(second)
        self.assertEqual((again['session'], again['result']['outcome']), (report['session'], 'succeeded'))
        self.assertIn('Continue the work', self.messages()[-1])
        self.assertIn('Half was done', self.messages()[-1])

    def test_what_the_program_says_by_itself_is_not_the_answer(self):
        # After its answer the stand-in goes on by itself, and ends that turn while the next message waits.
        attempt = self.launch('LATER ' + self.reply('QUESTION: Delete it?'))
        report = self.until(attempt, lambda r: r['question'])
        self.worker.answer(attempt, report['question']['id'], self.reply('Kept.\nRESULT: failed'))
        self.assertEqual(self.ended(attempt)['result'], dict(outcome='failed', summary='Kept.', revision=None))

    def test_stop_before_the_program_is_ready_means_the_work_never_begins(self):
        self.settings(command=['/bin/sh', '-c', 'sleep 2; exec "$@"', 'slow', '/usr/bin/env', 'CHAT_TEST_LOG=' + str(self.log),
                                           sys.executable, '-B', str(ROOT / 'chat_test_worker.py')])
        attempt = self.launch('Do it')
        self.until(attempt, lambda r: r['state'] == 'alive')
        self.worker.stop(attempt)
        self.assertEqual(self.ended(attempt)['result']['outcome'], 'stopped')
        self.assertFalse(self.log.exists())

    def test_nothing_the_agent_started_outlives_the_run(self):
        for hold in (True, False):
            with self.subTest(hold=hold):
                pid = self.root / 'pid'
                pid.unlink(missing_ok=True)
                # A command in a session of its own, with or without the lock.
                start = ('import subprocess, sys; p = subprocess.Popen(["sleep", "60"], start_new_session=True, close_fds=' + str(not hold)
                         + '); open(sys.argv[1], "w").write(str(p.pid)); sys.exit(subprocess.call(sys.argv[2:], close_fds=False))')
                self.settings(command=[sys.executable, '-c', start, str(pid), sys.executable, '-B', str(ROOT / 'chat_test_worker.py')])
                self.assertEqual(self.ended(self.launch(self.reply('RESULT: succeeded'), attempt='run-' + str(int(hold)) + '.1'))
                                 ['result']['outcome'], 'succeeded')
                self.gone(int(pid.read_text()), at_once=True)
                attempt = self.launch('SLOW', attempt='run-' + str(int(hold)) + '.2')
                self.until(attempt, lambda r: r['session'])
                self.worker.force_stop(attempt)
                self.ended(attempt)
                self.gone(int(pid.read_text()), at_once=True)

    def test_the_workers_in_the_documentation_are_accepted(self):
        text = (Path(__file__).resolve().parent / 'docs/RUNS.md').read_text()
        found = [json.loads('{' + block + '}')['runs'] for block in re.findall(r'```json\n("runs".*?)```', text, re.S)]
        self.assertEqual(3, len(found))
        for settings in found:
            make_workers(settings, self.root)
        roots = found[2]['workers'][0]['agent']['args'][3].split('=', 1)[1]
        self.assertEqual(['/home/mira/agents/guide/.git'], json.loads(roots))

    def test_an_error_in_the_worker_itself_leaves_no_agent_and_no_result(self):
        attempt = self.launch('SLOW')
        self.until(attempt, lambda r: self.log.exists() and self.log.read_text())
        agent = json.loads(self.log.read_text().splitlines()[0])['pid']
        directory = self.worker.directory(attempt)
        broken = directory / 'broken'
        broken.mkdir()
        while not (directory / 'status.json').is_dir():  # The worker may write its status again in between.
            (directory / 'status.json').unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                broken.rename(directory / 'status.json')  # Writing its status now fails.
        self.gone(agent)
        self.assertFalse((directory / 'result.json').exists())
        (directory / 'status.json').rmdir()

    def test_another_run_that_the_agent_started_goes_on(self):
        self.repository()   # Otherwise the other one would wait for this one to end.
        attempt = self.launch('SLOW')
        self.until(attempt, lambda r: self.log.exists() and self.log.read_text())
        agent = json.loads(self.log.read_text().splitlines()[0])['pid']
        mark = str(self.worker.directory(attempt).resolve())
        with unittest.mock.patch.dict(os.environ, {runs_agent.MARK: mark}):
            other = self.launch('SLOW', attempt='run-2.1')
        self.until(other, lambda r: r['session'])
        self.assertEqual('alive', self.worker.poll(attempt)['state'])
        self.worker.force_stop(attempt)
        self.ended(attempt)
        self.gone(agent)
        time.sleep(0.5)
        self.assertEqual('alive', self.worker.poll(other)['state'])

    def test_the_guard_spares_what_carries_the_mark_of_another_run(self):
        started = []
        for name in ('mine', 'other'):
            (self.root / name).mkdir()
            # Not `sleep`, whose environment macOS hides.
            started.append(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                            env={runs_agent.MARK: str(self.root / name)}))
            self.addCleanup(started[-1].wait)
            self.addCleanup(started[-1].kill)
        mine, other = started
        time.sleep(0.2)
        with unittest.mock.patch('sys.stdin', [str(mine.pid) + ' ' + str(other.pid) + '\n']):
            runs_agent.guard(str(self.root / 'mine'))
        self.assertEqual((-signal.SIGKILL, None), (mine.wait(5), other.poll()))

    def test_stop_while_waiting_for_an_answer(self):
        attempt = self.launch(self.reply('QUESTION: Go on?'))
        self.until(attempt, lambda r: r['question'])
        self.worker.stop(attempt)
        self.assertEqual(self.ended(attempt)['result']['outcome'], 'stopped')

    def test_a_crash_of_the_program_leaves_the_outcome_unknown_and_gives_the_reason(self):
        report = self.ended(self.launch('CRASH'))
        self.assertIsNone(report['result'])
        self.assertIn('out of cheese', report['detail'])

    def test_a_killed_worker_has_no_result_and_leaves_no_agent(self):
        attempt = self.launch('SLOW')
        self.until(attempt, lambda r: self.log.exists() and self.log.read_text())
        agent = json.loads(self.log.read_text().splitlines()[0])['pid']
        os.kill(read_json(self.worker.directory(attempt) / 'claim.json')['pid'], signal.SIGKILL)
        self.assertIsNone(self.ended(attempt)['result'])
        self.gone(agent)

    def test_force_stop_ends_a_program_that_ignores_everything(self):
        attempt = self.launch('HANG')
        self.until(attempt, lambda r: self.log.exists() and self.log.read_text())
        agent = json.loads(self.log.read_text().splitlines()[0])['pid']
        self.worker.force_stop(attempt)
        self.ended(attempt)
        self.gone(agent)

    def gone(self, pid, at_once=False):
        """The process has ended, though nobody may have collected it."""
        for _ in range(1 if at_once else 100):
            try:
                os.kill(pid, 0)
                if Path('/proc/' + str(pid) + '/stat').read_text().rsplit(')', 1)[1].split()[0] == 'Z':
                    return
            except (ProcessLookupError, FileNotFoundError):
                return
            time.sleep(0.05)
        self.fail('Still there: ' + Path('/proc/' + str(pid) + '/stat').read_text() + ''.join(p.read_text() for p in self.root.rglob('worker.log')))

    def repository(self):
        work = self.root / 'work'
        for arguments in (['init', '-q'], ['-c', 'user.name=M', '-c', 'user.email=m@example.test', 'commit', '-q', '--allow-empty', '-m', 'Start']):
            subprocess.run(['git', '-C', str(work), *arguments], check=True)

    def test_two_agents_at_once_work_in_two_folders(self):
        self.repository()
        first = self.launch('SLOW')
        self.until(first, lambda r: self.log.exists())
        second = self.launch('CRASH', attempt='run-2.1')
        report = self.ended(second)
        folders = [json.loads(line)['folder'] for line in self.log.read_text().splitlines()]
        self.assertEqual([str(self.root / 'work'), folders[1]], folders)
        self.assertNotEqual(folders[0], folders[1])
        self.assertIn('It worked in ' + folders[1], report['detail'])
        self.assertIn(folders[1], self.messages()[1])
        self.assertTrue(any(folders[1] in row['text'] for row in report['recent']))
        self.assertEqual('alive', self.worker.poll(first)['state'])

    def test_without_git_the_second_waits_and_can_be_stopped(self):
        first = self.launch('SLOW')
        self.until(first, lambda r: self.log.exists())
        for attempt in ('run-2.1', 'run-3.1'):
            self.launch(self.reply('RESULT: succeeded'), attempt=attempt)
            self.assertIn('Waits until “SLOW” ends', self.until(attempt, lambda r: r['detail'])['detail'])
        self.worker.stop('run-2.1')
        self.assertEqual('stopped', self.ended('run-2.1')['result']['outcome'])
        self.worker.force_stop(first)
        self.assertEqual('succeeded', self.ended('run-3.1')['result']['outcome'])

    def test_what_cannot_start_says_so_before_anything_begins(self):
        for more, words in ((dict(projects=dict(guide='/no/such/place')), 'not a folder'), (dict(cwd='~nobody-here/x'), 'ome directory'),
                            (dict(command=['/no/such']), 'not found')):
            with self.subTest(words), self.assertRaisesRegex(NotStarted, words):
                self.settings(**more)
                self.launch('Anything', attempt='run-9.1')

    def test_on_a_stack_the_agent_must_name_the_revision(self):
        report = self.ended(self.launch(self.reply('Done.\nRESULT: succeeded'), stack='code'))
        self.assertEqual((None, runs_agent.NAME_REVISION), (report['result']['revision'], self.messages()[1]))

    def test_a_reply_to_a_reminder_keeps_what_was_said_before(self):
        for first, second in (('Drew it.\n**REVISION:** `R2`', 'RESULT: succeeded'), ('Drew it.\nRESULT: succeeded', 'REVISION: R2\nRESULT: succeeded')):
            with self.subTest(first):
                box = unittest.mock.Mock(request=dict(goal='x', context=None, note=None, resume_session=None, heartbeat_seconds=5,
                                                      subject=dict(stack='code', revision='R2')))
                work, texts = runs_agent.Work(box, unittest.mock.Mock(), lambda on_event: unittest.mock.Mock()), [first, second]
                work.turn = lambda message: ('done', dict(ok=True, text=texts.pop(0)))
                work.carry_out()
                box.finish.assert_called_once_with('succeeded', 'Drew it.', 'R2')

    def test_a_program_that_refuses_to_work_gives_its_reason(self):
        self.settings(command=['/bin/sh', '-c', 'echo Not logged in >&2; exit 1'])
        result = self.ended(self.launch('Draw'))['result']
        self.assertEqual(('failed', 'Not logged in'), (result['outcome'], result['summary']))

    def test_a_stop_reaches_the_agent_during_its_work(self):
        attempt = self.launch('SLOW')
        self.until(attempt, lambda r: r['session'] and self.log.exists())
        time.sleep(0.3)
        self.worker.stop(attempt)
        summary = self.ended(attempt)['result']['summary']
        self.assertIn('word0', summary)  # The same turn, not a new one after an interruption.
        self.assertEqual([runs_agent.WRAP_UP], self.messages()[1:])


class CodexWorkerTests(WorkerTests):
    provider = 'codex'

    def test_reading_without_the_tools_of_the_person(self):
        self.settings(access='read')
        self.assertEqual('succeeded', self.ended(self.launch(self.reply('Read it.\nRESULT: succeeded')))['result']['outcome'])


class EndingTests(unittest.TestCase):
    def test_only_a_clear_ending_counts(self):
        read = runs_agent.read_ending
        self.assertEqual(read('Fine.\nRESULT: succeeded'), ('succeeded', None, 'Fine.'))
        self.assertEqual(read('`RESULT: Failed`.')[0], 'failed')
        self.assertEqual(read('QUESTION: A or B?\nA is quicker.')[:2], ('question', 'A or B?\nA is quicker.'))
        self.assertEqual(read('Fine.\n```\nRESULT: succeeded\n```\n')[0], 'succeeded')
        for unclear in ('', 'All good', 'RESULT: not succeeded', 'RESULT:', 'QUESTION:', 'The RESULT: succeeded line',
                        'RESULT: succeeded except that 3 tests fail', 'RESULT: succeeded? No.', 'RESULT: succeeded or failed',
                        'RESULT: succeeded\n\nWait, 3 tests fail.', 'It printed:\n> RESULT: succeeded', 'QUESTION: Go on?\nRESULT: succeeded'):
            self.assertIsNone(read(unclear)[0], unclear)

    def test_a_long_explanation_never_hides_the_question(self):
        text = runs_agent.ask_text('x' * 9000, 'Delete it?')
        self.assertTrue(text.endswith('…\n\nDelete it?'))
        self.assertLessEqual(len(text), runs_agent.SUMMARY_LIMIT)
        self.assertEqual(runs_agent.ask_text('', 'Why?'), 'Why?')

    def test_what_the_programs_may_change_follows_from_access(self):
        def arguments(kind, **more):
            agent = kind.__new__(kind)
            agent.options, agent.resume = dict(command=['x'], instructions='', **more), None
            return agent.arguments()
        claude = arguments(chat_agents.ClaudeAgent)
        self.assertEqual(claude[claude.index('--permission-mode') + 1], 'dontAsk')
        self.assertNotIn('--disallowedTools', claude)
        self.assertIn('--disallowedTools', arguments(chat_agents.ClaudeAgent, edit=False))
        claude = arguments(chat_agents.ClaudeAgent, edit=True)
        self.assertEqual(claude[claude.index('--permission-mode') + 1], 'acceptEdits')

    def test_a_reading_codex_starts_without_the_tools_of_the_person(self):
        def asked(**options):
            agent = object.__new__(chat_agents.CodexAgent)
            agent.options, agent.resume, sent = dict(cwd='/work', instructions='', **options), 'S', []
            agent._write = sent.append
            agent._response('initialize', {}, None)
            if sent[-1]['method'] == 'config/read':
                self.assertEqual('/work', sent[-1]['params']['cwd'])    # A project can bring servers too.
                agent._response('config/read', dict(config=dict(mcp_servers={'my-tickets': dict(command='t', cwd=None), 'star.map': dict(url='u')})), None)
            self.assertEqual('thread/resume', sent[-1]['method'])
            return sent[-1]['params'].get('config')
        tickets, off = dict(command='t', enabled=False), dict(url='u', enabled=False)
        config = asked(edit=False)
        self.assertEqual({'my-tickets': tickets, 'star.map': off}, config['mcp_servers'])
        self.assertEqual({False}, {config['features.' + name] for name in ('plugins', 'apps')})
        self.assertNotIn('features', config)    # It would undo what the person switched off with -c.
        for allowed in ('mcp__my-tickets__get', 'mcp__my_tickets__get'):
            self.assertEqual({'my-tickets': dict(command='t', enabled=True, enabled_tools=['get'], default_tools_approval_mode='approve'),
                              'star.map': off}, asked(edit=False, allow=[allowed, 'mcp__gone__get'])['mcp_servers'])
        self.assertIsNone(asked(edit=True))
        self.assertIsNone(asked())  # The chat.

    def test_settings_are_checked(self):
        good = dict(provider='codex', access='read', cwd='/')
        make_workers(dict(workers=[dict(name='a', agent=dict(good, allow=['mcp__tickets__get']))]), ROOT)
        for bad in (dict(provider='other'), dict(access='all'), dict(cwd='here'), dict(projects=dict(guide='here')), dict(args='x'),
                    dict(command=[]), dict(allow=['x']), dict(allow=['mcp__tickets']),
                    dict(access='edit', allow=['mcp__tickets__get']), dict(extra=1)):
            with self.subTest(bad), self.assertRaises(ValueError):
                make_workers(dict(workers=[dict(name='a', agent=dict(good, **bad))]), ROOT)
        with self.assertRaises(ValueError):
            make_workers(dict(workers=[dict(name='a', agent=dict(provider='codex', access='read'))]), ROOT)


class SlowStopTests(unittest.TestCase):
    def test_a_success_without_its_revision_after_a_stop_keeps_the_session_usable(self):
        box = unittest.mock.Mock(request=dict(subject=dict(stack='code', revision='R2'), heartbeat_seconds=5))
        work = runs_agent.Work(box, unittest.mock.Mock(), lambda on_event: unittest.mock.Mock())
        work.accepted = True
        work.wait = lambda *args, **more: ('done', dict(ok=True, stopped=False, text='Drew it.\nRESULT: succeeded'))
        work.stop()
        box.finish.assert_called_once_with('stopped', 'Drew it.', None)

    def test_a_message_that_was_just_taken_is_not_called_untouched(self):
        for more, outcome in (([], 'late'), ([dict(type='done', ok=True, stopped=False, error=None, text='Drew it.\nRESULT: succeeded')], 'done')):
            with self.subTest(outcome):
                box = unittest.mock.Mock(request=dict(subject=dict(), heartbeat_seconds=5))
                work = runs_agent.Work(box, unittest.mock.Mock(), lambda on_event: unittest.mock.Mock())
                for event in (dict(type='accepted'), *more):  # Arrived, but not read when the stop is noticed.
                    work.events.put(event)
                with unittest.mock.patch.multiple(runs_agent, WRAP_UP_SECONDS=0, INTERRUPT_SECONDS=0):
                    work.stop()
                work.agent.kill.assert_not_called()
                self.assertEqual([('succeeded', 'Drew it.', None)] if more else [], [c.args for c in box.finish.call_args_list])

    def test_an_agent_that_does_not_wrap_up_is_interrupted_and_then_given_up(self):
        box = unittest.mock.Mock(request=dict(subject=dict(), heartbeat_seconds=5))
        work = runs_agent.Work(box, unittest.mock.Mock(), lambda on_event: unittest.mock.Mock())
        work.accepted, calls = True, []
        work.wait = lambda limit, heed_stop: (calls.append(limit), ('late', None))[1]
        work.stop()
        self.assertEqual([runs_agent.WRAP_UP_SECONDS, runs_agent.INTERRUPT_SECONDS], calls)
        work.agent.add.assert_called_once()
        work.agent.interrupt.assert_called_once()
        box.finish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
