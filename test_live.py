import contextlib
import io
import json
import subprocess
import sys
import threading
import time
import unittest
from urllib.request import Request, urlopen
import web
from dashboard import ROOT, build_app
from live import Live
from test_foundation import ServerCase


class LiveTests(unittest.TestCase):
    def read(self, stream, count):
        return [(i, json.loads(text)) for i, text in (next(stream) for _ in range(count))]

    def test_resume_gives_exactly_what_was_missed(self):
        live = Live()
        first = live.stream()
        (_, hello), = self.read(first, 1)
        self.assertEqual('missed', hello['topic'])
        for n in range(3):
            live.publish('chat', n)
        got = self.read(first, 3)
        self.assertEqual([0, 1, 2], [m['data'] for _, m in got])
        again = live.stream(got[0][0])
        self.assertEqual([1, 2], [m['data'] for _, m in self.read(again, 2)])
        first.close()
        again.close()

    def test_old_unknown_and_slow_readers_are_told_they_missed_something(self):
        live = Live(keep=2)
        slow = live.stream()
        (start, _), = self.read(slow, 1)
        for n in range(5):
            live.publish('chat', n)
        for after in (start, 'other-3', 'nonsense', '', start.split('-')[0] + '-99'):
            with self.subTest(after):
                stream = live.stream(after)
                self.assertEqual('missed', self.read(stream, 1)[0][1]['topic'])
                live.publish('chat', 'next')
                self.assertEqual('next', self.read(stream, 1)[0][1]['data'])
                stream.close()
        self.assertEqual('missed', self.read(slow, 1)[0][1]['topic'])
        slow.close()

    def test_quiet_stream_sends_keepalives(self):
        stream = Live(keepalive=0.01).stream()
        next(stream)
        self.assertIsNone(next(stream))
        stream.close()


class StreamServerTests(ServerCase):
    def open(self, after=''):
        response = urlopen(Request(self.base + '/api/stream?after=' + after), timeout=10)
        self.addCleanup(response.close)
        return response

    def message(self, response):
        fields = {}
        for line in response:
            line = line.decode().rstrip('\n')
            if not line and 'data' in fields:
                return json.loads(fields['data'])
            name, _, value = line.partition(': ')
            fields[name] = value

    def test_published_and_file_changes_reach_an_open_page_while_requests_continue(self):
        self.start()
        response = self.open()
        self.assertTrue(response.headers['Content-Type'].startswith('text/event-stream'))
        self.assertIsNone(response.headers['Content-Length'])
        self.assertEqual('missed', self.message(response)['topic'])
        self.app.live.publish('chat', dict(text='line one\nline two'))
        self.assertEqual(dict(topic='chat', data=dict(text='line one\nline two')), self.message(response))
        self.app.store.record_refresh('forge', [])
        self.assertEqual(dict(topic='changed', data=dict(what='store')), self.message(response))
        journal = self.config.parent / 'alpha' / 'events.jsonl'
        journal.write_text(journal.read_text() + ' ')
        self.assertEqual(dict(what='project', project='alpha'), self.message(response)['data'])
        self.assertEqual(200, self.json('/api/inbox')[0])

    def test_leaving_closes_the_stream(self):
        app = build_app(None, inbox_config=self.config)
        closed = threading.Event()

        def endless():
            try:
                while not closed.wait(0.01):
                    yield None
            finally:
                closed.set()
        app.router.get('/api/endless', lambda request: web.StreamResponse(endless()))
        self.start(app)
        response = urlopen(self.base + '/api/endless', timeout=10)
        response.readline()
        response.close()
        self.assertTrue(closed.wait(10))

    def test_an_error_after_the_start_is_logged_and_ends_the_stream(self):
        app = build_app(None, inbox_config=self.config)

        def broken():
            yield 'x-1', '{}'
            raise RuntimeError('halfway')
        app.router.get('/api/halfway', lambda request: web.StreamResponse(broken()))
        self.start(app)
        with contextlib.redirect_stderr(io.StringIO()) as log:
            with urlopen(self.base + '/api/halfway', timeout=10) as response:
                self.assertIn(b'data: {}', response.read())
        self.assertIn('halfway', log.getvalue())


class CloseTests(ServerCase):
    def test_stopping_the_server_runs_every_close_function(self):
        (self.config.parent / 'closing.py').write_text(
            'from pathlib import Path\n'
            'def fail():\n    raise RuntimeError("no")\n'
            'def register(app, settings):\n'
            '    app.on_start.append(lambda: Path(settings["note"] + "-started").write_text("yes"))\n'
            '    app.on_close += [lambda: Path(settings["note"]).write_text("closed"), fail]\n')
        note = self.config.parent / 'note'
        self.edit(extensions=[dict(path='closing.py', settings=dict(note=str(note)))])
        build_app(None, inbox_config=self.config)
        started = note.with_name('note-started')
        self.assertFalse(started.exists(), 'building the app must not start background work')
        server = subprocess.Popen([sys.executable, '-B', str(ROOT / 'dashboard.py'), '--inbox', str(self.config), '--port', '0'],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        while 'Ctrl-C' not in server.stdout.readline():
            self.assertIsNone(server.poll())
        time.sleep(0.2)
        server.terminate()
        _, errors = server.communicate(timeout=20)
        self.assertEqual(0, server.returncode, errors)
        self.assertTrue(started.exists())
        self.assertEqual('closed', note.read_text())


class ExtensionTests(ServerCase):
    def test_private_adapters_load_from_outside_the_repository(self):
        package = self.config.parent / 'private'
        package.mkdir()
        (package / 'names.py').write_text("PREFIX = 'box-'\n")
        (package / '__init__.py').write_text(
            'from .names import PREFIX\n'
            "def register(app, settings):\n    app.add_adapter('example', 'boxes', PREFIX + settings['pool'])\n")
        (self.config.parent / 'one.py').write_text("def register(app, settings):\n    app.add_adapter('source', 'one', settings)\n")
        self.edit(extensions=[dict(path='private', settings=dict(pool='blue')), dict(path=str(self.config.parent / 'one.py'))])
        app = build_app(None, inbox_config=self.config)
        self.assertEqual({'boxes': 'box-blue'}, app.adapters('example'))
        self.assertEqual({'one': {}}, app.adapters('source'))
        self.assertEqual({}, app.adapters('other'))

    def test_a_broken_extension_is_named(self):
        (self.config.parent / 'bad.py').write_text('import a_module_that_is_missing\n')
        for path in ('bad.py', 'absent.py'):
            with self.subTest(path):
                self.edit(extensions=[dict(path=path)])
                with self.assertRaisesRegex(ValueError, path + ' could not be loaded'):
                    build_app(None, inbox_config=self.config)
        self.edit(extensions=['bad.py'])
        with self.assertRaisesRegex(ValueError, 'extensions must be'):
            build_app(None, inbox_config=self.config)


del ServerCase  # Its own module already runs it.

if __name__ == '__main__':
    unittest.main()
