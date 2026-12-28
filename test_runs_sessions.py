"""Reading Claude Code and Codex session files, in the layout seen in versions 2.1.356 and 0.179.0. Invented content."""
import fcntl
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
import chat_agents
import inbox
import runs_sessions
from clock import SystemClock
from dashboard import build_app
from runs import Runs
from runs_adapter import SessionWatcher
from runs_outside import WRAP_UP
from store import Store
from web import HttpError, Request, respond

IDS = ['01a2a08a-56c5-7633-8697-ae494b5dd8%02d' % n for n in range(10)]


def codex_line(kind, **payload):
    return json.dumps(dict(timestamp='2042-03-10T10:00:00Z', type=kind, payload=payload))


def codex_message(role, text):
    return codex_line('response_item', type='message', role=role, content=[dict(type='input_text', text=text)])


def codex_said(text, queued=None):
    """How Codex notes a message that it takes up. queued is when it was put in the queue, in seconds."""
    number = '%012x' % int(queued * 1000) if queued else 'ceb0f2c20e2c'
    client = number[:8] + '-' + number[8:] + ('-7571-aa20-5566950ff1f0' if queued else '-4570-abe7-49bfb0edfaeb')
    item = dict(type='UserMessage', client_id=client, content=[dict(type='text', text=text)])
    return codex_message('user', text) + '\n' + codex_line('event_msg', type='item_completed', item=item)


def claude_line(role, content, **message):
    return json.dumps(dict(type=role, message=dict(role=role, content=content, **message)))


TOOL = [dict(type='tool_use', id='t1', name='Bash', input={})]
DONE = [dict(type='text', text='The chart is ready.')]


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.claude, self.codex, self.bin = (self.root / d for d in ('claude', 'codex', 'bin'))
        for d in (self.claude / 'projects/-guide', self.codex / 'sessions/2042/03/10', self.codex / 'thread-writer-locks', self.bin):
            d.mkdir(parents=True)
        (self.codex / 'thread-writer-locks/.coordination.lock').touch()
        self.live([])
        self.addCleanup(setattr, SessionWatcher, 'look_for', SessionWatcher.look_for)
        SessionWatcher.look_for = 1
        for name, value in (('CLAUDE_CONFIG_DIR', self.claude), ('CODEX_HOME', self.codex),
                            ('PATH', str(self.bin) + os.pathsep + os.environ['PATH'])):
            self.addCleanup(os.environ.__setitem__ if name in os.environ else lambda k, v: os.environ.pop(k), name, os.environ.get(name))
            os.environ[name] = str(value)

    def live(self, sessions, code=0):
        program = self.bin / 'claude'
        program.write_text('#!/bin/sh\ncat <<"END"\n' + json.dumps(sessions) + '\nEND\nexit ' + str(code) + '\n')
        program.chmod(0o755)

    def write(self, path, lines, age=300):
        path.write_text('\n'.join(lines) + '\n{"half": ')
        os.utime(path, (time.time() - age,) * 2)

    def claude_file(self, number, *lines, **options):
        self.write(self.claude / 'projects/-guide' / (IDS[number] + '.jsonl'), lines, **options)

    def codex_file(self, number, *lines, source='exec', **options):
        meta = codex_line('session_meta', id=IDS[number], cwd='/work/guide', source=source)
        context = codex_message('user', '<environment_context>noise</environment_context>')
        self.write(self.codex / 'sessions/2042/03/10' / ('rollout-2042-03-10T10-00-00-' + IDS[number] + '.jsonl'),
                   [meta, codex_line('event_msg', type='task_started'), context, *lines], **options)

    def read(self):
        self.watcher = SessionWatcher('here')
        return {s['attempt']: s for s in self.watcher.sessions()}

    def test_claude_sessions(self):
        self.live([dict(sessionId=IDS[0], cwd='/work/guide', name='guide-3f', status='busy', kind='interactive'),
                   dict(sessionId=IDS[1], cwd='/work/guide', name='Star labels', status='waiting', waitingFor='permission prompt'),
                   dict(sessionId=IDS[2], cwd='/work/guide', name='guide-aa', status='idle')])
        ask = claude_line('user', 'Draw the chart')
        self.claude_file(0, claude_line('user', '<command-name>/x</command-name>'), ask, claude_line('assistant', TOOL, stop_reason='tool_use'))
        self.claude_file(3, json.dumps(dict(type='system', cwd='/work/guide')), json.dumps(dict(type='system', cwd='/work')), ask, claude_line('assistant', TOOL, stop_reason='tool_use'))
        self.claude_file(4, ask, claude_line('assistant', DONE, stop_reason='end_turn'), claude_line('user', '<command-name>/exit</command-name>'))
        self.claude_file(5, ask, claude_line('user', [dict(type='text', text='[Request interrupted by user]')]))
        self.claude_file(6, ask, claude_line('assistant', DONE, stop_reason='end_turn'), age=7200)
        found = self.read()
        self.assertEqual(('Draw the chart', 'alive', False, 'Using Bash', '/work/guide'),
                         tuple(found[IDS[0]][k] for k in ('title', 'state', 'idle', 'detail', 'directory')))
        self.assertEqual(('Star labels', 'Waiting for you: permission prompt'), (found[IDS[1]]['title'], found[IDS[1]]['detail']))
        self.assertEqual([False, True, False], [found[IDS[n]]['waits'] for n in range(3)])
        self.assertEqual('/work/guide', found[IDS[3]]['directory'])
        self.assertTrue(found[IDS[2]]['idle'])
        self.assertEqual({3: True, 4: False, 5: False}, {n: found[IDS[n]]['cut_off'] for n in (3, 4, 5)})
        self.assertNotIn(IDS[6], found)

    def test_codex_sessions(self):
        ask, tool = codex_message('user', 'Count the moons'), codex_line('response_item', type='function_call', name='exec_command')
        done = codex_line('event_msg', type='task_complete')
        for number, lines in ((0, [ask, tool]), (1, [ask, tool, done]), (2, [ask, tool]), (3, [ask, done])):
            self.codex_file(number, *lines)
        self.codex_file(4, ask, tool, source=dict(subagent='review'))
        self.codex_file(5, ask, codex_line('event_msg', type='turn_aborted'))
        self.codex_file(6, ask, tool, age=5)
        for number in (0, 1, 2):
            lock = (self.codex / 'thread-writer-locks' / (IDS[number] + '.lock')).open('w')
            self.addCleanup(lock.close)
            if number < 2:
                fcntl.flock(lock, fcntl.LOCK_EX)
        found = self.read()
        self.assertEqual({0: ('alive', False, False), 1: ('alive', True, False), 2: ('ended', False, True), 3: ('ended', False, False),
                          5: ('ended', False, False), 6: ('alive', False, False)},
                         {IDS.index(i): (s['state'], s['idle'], s['cut_off']) for i, s in found.items()})
        self.assertEqual(('Count the moons', 'Using exec_command', 'Codex'), tuple(found[IDS[0]][k] for k in ('title', 'detail', 'tool')))

    def test_long_turns_are_followed_back_to_their_start(self):
        noise = codex_line('response_item', type='function_call_output', output='x' * 1000)
        self.codex_file(0, codex_message('user', 'Count'), *[noise] * 700)
        self.assertTrue(self.read()[IDS[0]]['cut_off'])

    def test_one_broken_program_does_not_hide_the_other(self):
        self.live([], code=1)
        self.codex_file(0, codex_message('user', 'Count'), codex_line('event_msg', type='task_complete'))
        self.assertEqual([IDS[0]], list(self.read()))
        self.assertIn('Claude', self.watcher.problem)

    def test_another_machine_needs_only_python(self):
        """The reader arrives on standard input, as it would through ssh."""
        self.codex_file(0, codex_message('user', 'Count'), codex_line('event_msg', type='task_complete'))
        self.assertEqual([IDS[0]], [s['attempt'] for s in SessionWatcher('box', through=['env']).sessions()])
        (self.root / 'json.py').write_text('raise SystemExit("imported from the working directory")')
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.root)
        for through in (['env'], None):
            self.assertEqual([IDS[0]], [s['attempt'] for s in SessionWatcher('box', through=through).sessions()])
        with self.assertRaisesRegex(OSError, 'Listing sessions failed'):
            SessionWatcher('box', through=['sh', '-c', 'echo no route >&2; exit 255']).sessions()

    def test_a_machine_out_of_reach_turns_its_sessions_quiet(self):
        self.live([dict(sessionId=IDS[0], cwd='/work/guide', name='Star labels', status='busy')])
        self.claude_file(0, claude_line('user', 'Draw'))
        watcher = SessionWatcher('here')
        clock = SystemClock()
        runs = Runs(Store(self.root / 's.sqlite3', clock), clock, [watcher], lambda p: None, check_every=0.001)
        runs.view()
        runs.wait()
        self.assertEqual([False], [s['quiet'] for s in runs.view()['sessions']])
        runs.wait()
        watcher.command = ['false']
        time.sleep(0.01)
        runs.view()
        runs.wait()
        view = runs.view()
        self.assertEqual([True], [s['quiet'] for s in view['sessions']])
        self.assertIn('failed', view['workers'][0]['problem'])

    def test_today_names_a_machine_that_stopped_answering(self):
        box = self.root / 'box.py'
        box.write_text('import sys; exec(sys.stdin.read())')
        (self.root / 'signals.json').write_text('{"version": 1, "signals": []}')
        (self.root / 'inbox.json').write_text(json.dumps(dict(
            version=1, actor='Mira', allowed_link_hosts=['github.com'], projects=[], signal_file='signals.json',
            runs=dict(check_every_seconds=0.05, lost_after_seconds=0.2, heartbeat_seconds=0.05, workers=[
                dict(name='box-sessions', where='box-1', sessions=[sys.executable, str(box)])]))))
        self.live([dict(sessionId=IDS[0], cwd='/work/guide', name='Star labels', status='busy')])
        self.claude_file(0, claude_line('user', 'Draw'))

        def until(app, reached):
            end = time.monotonic() + 20
            while not reached(found := inbox.view(app)['warnings']):
                self.assertLess(time.monotonic(), end, found)
                time.sleep(0.05)
            return found
        app = build_app(None, inbox_config=self.root / 'inbox.json')
        app.runs.watch()
        until(app, lambda w: app.runs.view()['sessions'])
        box.write_text('import sys; sys.exit("No route to host")')
        until(app, lambda w: w)
        app.runs.close()
        app = build_app(None, inbox_config=self.root / 'inbox.json')     # As after a restart, with the machine still gone.
        self.addCleanup(app.runs.close)
        app.runs.watch()
        warning, = until(app, lambda w: w)
        self.assertEqual('MACHINE_SILENT', warning['code'])
        for part in ('box-1', '1 working', 'No route to host'):
            self.assertIn(part, warning['detail'])
        self.assertEqual(['Star labels'], [s['title'] for s in app.runs.view()['sessions']])

    # Doing something with a session

    def inbox(self, number, behave=lambda text: None, **facts):
        """A Claude Code session with an inbox, as it notes it for itself. behave(text) plays what it does with a message."""
        path, received = self.root / ('inbox-%d' % number), []
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(path))
        server.listen()

        def serve():
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                with connection, connection.makefile() as file:
                    text = json.loads(file.readline())['message']['content']
                    received.append(text)
                    behave(text)
        threading.Thread(target=serve, daemon=True).start()
        (self.claude / 'sessions').mkdir(exist_ok=True)
        (self.claude / 'sessions' / ('%d.json' % number)).write_text(json.dumps(dict(
            dict(pid=os.getpid(), sessionId=IDS[number], messagingSocketPath=str(path), startedAt=1, status='idle'), **facts)))
        return received

    def adds(self, number, *lines):
        """What a session does with a message: write these to its transcript. MESSAGE stands for the text."""
        def behave(text):
            with (self.claude / 'projects/-guide' / (IDS[number] + '.jsonl')).open('a') as file:
                file.writelines('\n' + json.dumps(line).replace('MESSAGE', json.dumps(text)[1:-1]) + '\n' for line in lines)
        return behave

    def service(self, *workers, **options):
        clock = SystemClock()

        def facts(project):
            if project not in ('guide', 'charts'):
                raise HttpError(404, 'Unknown project')
        self.runs = Runs(Store(self.root / 's.sqlite3', clock), clock, workers or [SessionWatcher('here', 'Laptop')], facts,
                         check_every=0, **options)  # Every look lists again, however soon it comes.
        return self.rows()

    def rows(self):
        self.runs.view()
        self.runs.wait()
        found = {s['id'].split(':', 1)[1]: s for s in self.runs.view()['sessions']}
        self.runs.wait()  # Looking starts another list. It must not end after the test has changed something.
        return found

    def send(self, number, request_id='m1', **body):
        self.runs.outside.send('here:' + IDS[number], dict(body, request_id=request_id))
        self.runs.wait()
        return self.rows()[IDS[number]]['messages'][-1]

    def claude_session(self, number, *lines, status='idle', **options):
        self.live([dict(sessionId=IDS[number], cwd='/work/guide', name='Star labels', status=status)])
        self.claude_file(number, *(lines or [claude_line('user', 'Draw')]), **options)

    PEER = ('Another Claude session sent a message:\nMESSAGE\n\nThis came from another Claude session, not typed by your user.')

    def test_a_message_reaches_an_idle_claude_session_once(self):
        self.claude_session(0)
        received = self.inbox(0, self.adds(0, dict(type='queue-operation', operation='enqueue', content='MESSAGE'),
                                           dict(type='user', isMeta=True, timestamp='2042-03-10T10:00:01Z', message=dict(role='user', content=self.PEER))))
        self.assertEqual('soon', self.service()[IDS[0]]['takes'])
        text = 'Which files did you change?\nSay “none” if none.'
        self.assertEqual(('read', text), tuple(self.send(0, text=text)[k] for k in ('outcome', 'text')))
        self.send(0, text=text)
        self.assertEqual([text], received)
        with self.assertRaisesRegex(HttpError, 'different message'):
            self.send(0, text='Something else')
        self.assertEqual([text], received)
        self.assertEqual(('message', text), tuple(self.runs.outside.read('here:' + IDS[0])['entries'][-1][k] for k in ('who', 'text')))
        self.assertEqual('Star labels', self.rows()[IDS[0]]['title'])

    def test_a_busy_claude_session_reads_it_later(self):
        self.claude_session(0, status='busy')
        self.inbox(0, self.adds(0, dict(type='queue-operation', operation='enqueue', content='MESSAGE')), status='busy')
        self.service()
        message = self.send(0, wrap_up=True)
        self.assertEqual(('waiting', WRAP_UP, True), tuple(message[k] for k in ('outcome', 'text', 'wrap_up')))
        self.adds(0, dict(type='attachment', timestamp='2999-01-01T00:00:00Z', attachment=dict(
            type='queued_command', prompt='MESSAGE', origin=dict(kind='peer'))))(WRAP_UP)
        self.runs.outside.read('here:' + IDS[0])
        self.assertEqual('read', self.rows()[IDS[0]]['messages'][-1]['outcome'])

    def test_a_held_message_is_not_reported_as_delivered(self):
        self.claude_session(0)
        self.inbox(0, self.adds(0, dict(type='system', subtype='informational', content='Held peer message — from an unidentified session; preview: «Hello there» — not delivered')))
        self.service()
        message = self.send(0, text='Hello «there»')
        self.assertEqual('held', message['outcome'])
        self.assertIn('approve', message['detail'])
        now = self.runs.clock.now()
        self.runs.clock = SimpleNamespace(now=lambda: now + timedelta(minutes=6), mode='real')
        self.assertEqual('unread', self.runs.outside._row('here:' + IDS[0])['messages'][0]['outcome'])

    def test_another_message_that_is_held_proves_nothing(self):
        self.claude_session(0)
        self.inbox(0, self.adds(0, dict(type='system', content='Held peer message — from x; preview: «Something else» — not delivered')))
        self.service()
        self.assertEqual('unknown', self.send(0, text='Hello')['outcome'])

    def test_one_sign_proves_one_message(self):
        self.claude_session(0, status='busy')
        self.inbox(0, self.adds(0, dict(type='queue-operation', operation='enqueue', content='MESSAGE')), status='busy')
        self.service()
        self.send(0, text='continue')
        with self.assertRaisesRegex(HttpError, 'still waiting'):
            self.send(0, 'm2', text='continue')
        self.live([dict(sessionId=IDS[0], cwd='/work/guide', name='Star labels', status='idle')])
        self.rows()
        self.send(0, 'm2', text='continue')

        def outcomes(*lines):
            self.adds(0, *lines)('continue')
            self.runs.outside.read('here:' + IDS[0])
            return [m['outcome'] for m in self.rows()[IDS[0]]['messages']]
        self.assertEqual(['waiting'] * 2, outcomes(dict(type='user', timestamp='2999-01-01T00:00:00Z', message=dict(role='user', content='continue'))))
        read = dict(type='user', isMeta=True, timestamp='2999-01-01T00:00:00Z', message=dict(role='user', content=self.PEER))
        self.assertEqual(['read', 'waiting'], outcomes(read))
        self.assertEqual(['read', 'read'], outcomes(dict(read, timestamp='2999-01-01T00:00:01Z')))

    def test_a_session_without_an_inbox_says_why(self):
        self.claude_session(0)
        self.assertIn('no inbox', self.service()[IDS[0]]['takes_note'])
        with self.assertRaisesRegex(HttpError, 'Nothing was sent'):
            self.send(0, text='Hello')
        self.assertEqual([], self.rows()[IDS[0]]['messages'])
        self.inbox(0, pid=2 ** 22 + 1)  # Of a process that is gone.
        self.assertIsNone(self.rows()[IDS[0]]['takes'])

    def test_a_program_outside_the_path_is_found_in_its_usual_places(self):
        home = self.root / 'home'
        own, app = (home / '.local/bin/codex', home / 'Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex')
        with unittest.mock.patch.dict(os.environ, HOME=str(home), PATH=str(self.root / 'empty')), \
                unittest.mock.patch.multiple(
                    runs_sessions, USUAL_PLACES=runs_sessions.USUAL_PLACES[:1], CODEX_PLACES=runs_sessions.CODEX_PLACES[1:]):
            self.assertIsNone(runs_sessions.find_program('codex'))
            self.assertEqual(['codex'], chat_agents.command_for('codex'))
            for program in (app, own):  # The one that you installed wins over the one inside the ChatGPT app.
                program.parent.mkdir(parents=True)
                program.write_text('#!/bin/sh\n')
                self.assertNotEqual(str(program), runs_sessions.find_program('codex'))  # It cannot be run yet.
                program.chmod(0o755)
                self.assertEqual([str(program)], chat_agents.command_for('codex'))
            self.assertIsNone(runs_sessions.find_program('claude'))

    def codex_program(self, script):
        program = self.bin / 'codex'
        program.write_text('#!/bin/sh\n' + script)
        program.chmod(0o755)

    def codex_open(self, number, *lines, **options):
        self.codex_file(number, *(lines or [codex_message('user', 'Count the moons'), codex_line('event_msg', type='task_complete')]),
                        **options)
        lock = (self.codex / 'thread-writer-locks' / (IDS[number] + '.lock')).open('w')
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock

    def test_codex_takes_a_message_through_its_queue(self):
        self.codex_open(0, source='cli')
        file = next((self.codex / 'sessions').glob('*/*/*/*.jsonl'))
        self.codex_program('printf "%s\\n" "$@" > ' + str(self.root / 'args') + '\nprintf "\\n%s\\n" \''
                           + codex_said('--help me', time.time() + 60).replace('2042', '2999').replace('\n', "' '") + "' >> " + str(file))
        self.assertEqual('after_turn', self.service()[IDS[0]]['takes'])
        self.assertEqual('read', self.send(0, text='--help me')['outcome'])
        self.assertEqual(['queue', '--thread=' + IDS[0], '--message=--help me'], (self.root / 'args').read_text().splitlines())
        self.assertEqual(('message', '--help me'), tuple(self.runs.outside.read('here:' + IDS[0])['entries'][-1][k] for k in ('who', 'text')))

    def test_the_same_words_typed_in_codex_prove_nothing(self):
        self.codex_open(0, source='cli')
        file = next((self.codex / 'sessions').glob('*/*/*/*.jsonl'))
        self.codex_program('printf "\\n%s\\n" \'' + codex_said('continue').replace('2042', '2999').replace('\n', "' '") + "' >> " + str(file))
        self.service()
        self.assertEqual('waiting', self.send(0, text='continue')['outcome'])
        self.assertEqual('person', self.runs.outside.read('here:' + IDS[0])['entries'][-1]['who'])
        self.assertEqual('waiting', self.rows()[IDS[0]]['messages'][0]['outcome'])

    def test_codex_reads_nothing_after_an_interruption(self):
        self.codex_open(0, codex_message('user', 'Count'), codex_line('event_msg', type='turn_aborted'), source='cli')
        self.codex_program('exit 0')
        row = self.service()[IDS[0]]
        self.assertEqual((None, True), (row['takes'], 'interrupted' in row['takes_note']))
        self.assertEqual('refused', SessionWatcher('here').send_session('Codex', IDS[0], 'Hello')['outcome'])

    def test_what_codex_cannot_take(self):
        self.codex_open(0, source='exec')
        closed = self.codex_open(1, source='cli')
        self.codex_program('echo "error: unrecognized subcommand" >&2; exit 2')
        found = self.service()
        self.assertEqual((None, True), (found[IDS[0]]['takes'], 'codex exec' in found[IDS[0]]['takes_note']))
        message = self.send(1, text='Hello')
        self.assertEqual(('refused', True), (message['outcome'], 'unrecognized subcommand' in message['detail']))
        closed.close()
        self.assertEqual('refused', SessionWatcher('here').send_session('Codex', IDS[1], 'Hello')['outcome'])
        found = self.rows()[IDS[1]]
        self.assertEqual((None, 'codex resume ' + IDS[1]), (found['takes'], found['continue_with']))

    def test_trouble_on_the_way_never_sends_twice(self):
        self.claude_session(0)
        received = self.inbox(0)
        self.service()
        worker = self.runs.workers['here']
        worker.command = ['sh', '-c', 'echo connection reset >&2; exit 255']
        message = self.send(0, text='Hello')
        self.assertEqual(('unknown', True), (message['outcome'], 'connection reset' in message['detail']))
        del worker.command
        worker.__init__('here')
        self.send(0, text='Hello')
        self.assertEqual([], received)

    def test_a_message_that_a_restart_interrupted_is_unknown(self):
        self.claude_session(0)
        self.inbox(0)
        self.service()
        self.runs._in_background = lambda *_: None
        self.runs.outside.send('here:' + IDS[0], dict(request_id='m1', text='Hello'))
        self.assertEqual('sending', self.runs.outside._row('here:' + IDS[0])['messages'][0]['outcome'])
        with self.assertRaisesRegex(HttpError, 'still on its way'):
            self.runs.outside.send('here:' + IDS[0], dict(request_id='m2', text='Again'))
        self.assertEqual('unknown', self.service()[IDS[0]]['messages'][0]['outcome'])

    def test_reading_a_session(self):
        self.claude_session(0, claude_line('user', '<command-name>/x</command-name>'), claude_line('user', 'Draw the chart'),
                            claude_line('assistant', [dict(type='text', text='I will.'), dict(type='tool_use', name='Bash', input=dict(command='make chart'))]),
                            claude_line('user', [dict(type='tool_result', content='secret output')]),
                            claude_line('assistant', [dict(type='text', text='x' * 5000)]))
        self.codex_file(1, codex_message('user', 'Count'), codex_line('response_item', type='function_call', name='exec_command',
                                                                      arguments='{"cmd": "ls"}'), codex_message('assistant', 'Four.'))
        self.codex_file(2, *[codex_message('assistant', 'Step %d' % n) for n in range(60)])
        self.service()
        read = lambda number: self.runs.outside.read('here:' + IDS[number])
        found = [(e['who'], e['text']) for e in read(0)['entries']]
        self.assertEqual([('person', 'Draw the chart'), ('agent', 'I will.'), ('tool', 'Bash: make chart')], found[:-1])
        self.assertEqual(2000, len(found[-1][1]))
        self.assertEqual([('person', 'Count'), ('tool', 'exec_command: ls'), ('agent', 'Four.')], [(e['who'], e['text']) for e in read(1)['entries']])
        self.assertEqual((40, 'Step 59', True), (len(read(2)['entries']), read(2)['entries'][-1]['text'], read(2)['more']))
        with self.assertRaisesRegex(HttpError, 'not in the list'):
            self.runs.outside.read('here:../../secrets')

    def test_a_session_keeps_its_project(self):
        self.live([dict(sessionId=IDS[n], cwd='/work/guide', name='Part %d' % n, status='idle') for n in (0, 1)])
        self.service()
        place = lambda number, project: self.runs.outside.place('here:' + IDS[number], project)
        projects = lambda rows: [(rows[IDS[n]]['project_id'], rows[IDS[n]]['suggested_project_id']) for n in (0, 1)]
        self.assertEqual('guide', place(0, 'guide')['project_id'])
        place(0, 'guide')
        self.assertEqual(1, len(self.runs.store.events(kind='session')))
        self.assertEqual([('guide', None), (None, 'guide')], projects(self.service()))  # As after a restart.
        place(1, 'charts')
        place(1, None)
        self.assertEqual([('guide', None), (None, None)], projects(self.rows()))
        with self.assertRaisesRegex(HttpError, 'Unknown project'):
            place(1, 'moon')

    def test_a_silent_machine_takes_no_messages(self):
        self.claude_session(0)
        self.inbox(0)
        self.service()
        self.runs.workers['here'].command = ['false']
        row = self.rows()[IDS[0]]
        self.assertEqual((None, 'Laptop does not answer now.', False), (row['takes'], row['takes_note'], row['opens']))
        with self.assertRaisesRegex(HttpError, 'does not answer'):
            self.runs.outside.read('here:' + IDS[0])

    def test_a_session_that_waits_needs_the_person_while_its_machine_answers(self):
        self.claude_session(0, status='waiting')
        self.assertTrue(self.service()[IDS[0]]['needs_person'])
        self.runs.workers['here'].command = ['false']
        self.assertEqual((False, True), tuple(self.rows()[IDS[0]][k] for k in ('needs_person', 'quiet')))

    def test_the_sessions_behind_the_chat_are_not_the_persons(self):
        self.live([dict(sessionId=IDS[n], cwd='/work', name='Part %d' % n, status='idle') for n in (0, 1)])
        self.service()
        self.runs.not_outside.append(lambda: {IDS[0]})
        self.assertEqual([IDS[1]], list(self.rows()))

    def test_routes(self):
        self.claude_session(0)
        (self.root / 'signals.json').write_text('{"version": 1, "signals": []}')
        (self.root / 'inbox.json').write_text(json.dumps(dict(
            version=1, actor='Mira', allowed_link_hosts=['github.com'], projects=[], signal_file='signals.json',
            runs=dict(workers=[dict(name='here', sessions='local')]))))
        app = build_app(None, inbox_config=self.root / 'inbox.json')
        app.runs.view()
        app.runs.wait()

        def call(method, path, **body):
            data = json.dumps(body).encode()
            answer = respond(app.router, Request(method, '/api/sessions/here%3A' + IDS[0] + path, {}, {
                'Content-Type': 'application/json', 'Content-Length': str(len(data))}, io.BytesIO(data)))
            return answer.status, json.loads(answer.body)
        self.assertEqual((200, 'Draw'), (lambda a: (a[0], a[1]['entries'][0]['text']))(call('GET', '')))
        self.assertEqual(404, call('POST', '/project', project='moon')[0])
        self.assertEqual(400, call('POST', '/message', request_id='m1')[0])
        self.assertEqual(400, call('POST', '/message', request_id='m1', text='a\0b')[0])
        self.assertEqual(409, call('POST', '/message', request_id='m1', text='Hello')[0])


if __name__ == '__main__':
    unittest.main()
