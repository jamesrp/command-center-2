"""Where GitHub answers come from: the official gh program, or a folder of recordings.

Both have start(now), which returns (read_at, get). read_at is when the answers
are from. get(path) returns the decoded JSON for one API path, or raises SourceError.
"""
import json
import os
import re
import signal
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlencode
from clock import parse_time
from sources.errors import NotAvailable, SourceError, Unreachable

TIMEOUT_SECONDS = 30
REFUSALS = 3            # Connections refused in a row before the rest of a read is given up.
PAGE = 100
MAX_PAGES = 10
CLOSING = 'The app is closing.'
NOT_SIGNED_IN = 4       # What gh exits with then.


class NoAnswer(SourceError):
    """The connection failed, which may be about this one request."""


def _refusal(message, code):
    status = re.search(r'\(HTTP (\d+)\)', message)
    if code == NOT_SIGNED_IN or status and (status[1] in ('401', '429') or 'rate limit' in message.lower()):
        return Unreachable(message)
    if status is None:      # The address differs for each request, and the rest does not.
        return NoAnswer(re.sub(r'\w+ "https?://[^"]*": ', '', message))
    return (NotAvailable if status[1] in ('403', '404') else SourceError)(message)


def _stop(process):
    """Also what it started, in case gh is a script around the real program."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass    # It has just ended.


class GhReader:
    """Uses the person's own signed-in gh program. It only ever sends GET requests."""
    live = True

    def __init__(self, host, program='gh', timeout=TIMEOUT_SECONDS):
        self.host, self.program, self.timeout = host, program, timeout
        self.closed, self._running, self._lock = False, set(), threading.Lock()

    def close(self):
        """Make a read that is under way end soon."""
        with self._lock:
            self.closed = True
            for process in self._running:
                _stop(process)

    def start(self, now):
        """One read. Once GitHub cannot be reached, everything left in it fails at once with the same message."""
        lock, state = threading.Lock(), dict(problem=None, failures=0)

        def get(path):
            if self.closed:
                raise Unreachable(CLOSING)
            if state['problem']:
                raise Unreachable(state['problem'])
            try:
                answer = self.get(path)
            except Unreachable as error:
                with lock:
                    state['problem'] = state['problem'] or str(error)
                raise Unreachable(state['problem']) from error
            except NoAnswer as error:
                with lock:
                    state['failures'] += 1
                    if state['failures'] >= REFUSALS:
                        state['problem'] = state['problem'] or str(error)
                raise
            except SourceError:
                raise   # GitHub did answer, about this one address.
            state['failures'] = 0
            return answer
        return now, get

    def get(self, path):
        command = [self.program, 'api', '--method', 'GET', '--hostname', self.host, path]
        try:
            code, output, errors = self._run(command)
        except FileNotFoundError:
            raise Unreachable('The gh program was not found. Install GitHub CLI and sign in with "gh auth login".') from None
        except subprocess.TimeoutExpired:
            raise Unreachable('GitHub did not answer within ' + str(self.timeout) + ' seconds.') from None
        except OSError as error:
            raise Unreachable('The gh program could not be started: ' + str(error)) from error
        if code:
            if self.closed:
                raise Unreachable(CLOSING)
            lines = errors.decode('utf-8', 'replace').strip().splitlines()
            message = (lines[0] if lines else 'gh stopped with code ' + str(code))[:300]
            raise _refusal(message, code)
        try:
            return json.loads(output)
        except ValueError:
            raise SourceError('GitHub sent an answer that is not JSON.') from None

    def _run(self, command):
        """Like subprocess.run, but close() can stop it."""
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                              env=dict(os.environ, GH_PROMPT_DISABLED='1', NO_COLOR='1')) as process:
            with self._lock:
                self._running.add(process)
                if self.closed:
                    _stop(process)
            try:
                output, errors = process.communicate(timeout=self.timeout)
            except BaseException:
                _stop(process)
                raise
            finally:
                with self._lock:
                    self._running.discard(process)
        return process.returncode, output, errors


class RecordedReader:
    """Replays saved answers. Uses the newest recording made at or before the current time.

    Each file holds read_at and either responses (API path to answer) or error,
    which replays a read that failed.
    """
    live = False

    def __init__(self, folder):
        self.folder = Path(folder)

    def close(self):
        pass

    def start(self, now):
        found = [r for r in self._recordings() if r[0] <= now]
        if not found:
            raise SourceError('No recording in ' + self.folder.name + ' was made at or before this time.')
        read_at, name, recording = max(found, key=lambda r: r[:2])
        if 'error' in recording:
            raise SourceError(str(recording['error']))

        def get(path):
            if path not in recording['responses']:
                raise NotAvailable('Recording ' + name + ' has no answer for ' + path + '.')
            return recording['responses'][path]
        return read_at, get

    def _recordings(self):
        for path in sorted(self.folder.glob('*.json')):
            try:
                recording = json.loads(path.read_text())
                if not isinstance(recording, dict) or not (isinstance(recording.get('responses'), dict) or 'error' in recording):
                    raise ValueError('responses or error required')
                yield parse_time(recording.get('read_at'), 'read_at'), path.name, recording
            except (OSError, ValueError) as error:
                raise SourceError('Recording ' + path.name + ' cannot be used: ' + str(error)) from error


def pages(get, path, key=None, first=1, **query):
    """Every row of a list that GitHub returns in pages, from the first one asked for."""
    rows = []
    for page in range(first, first + MAX_PAGES):
        answer = get(path + '?' + urlencode(dict(query, per_page=PAGE, page=page)))
        batch = answer if key is None else answer[key]
        rows += batch
        if len(batch) < PAGE:
            return rows
    raise SourceError('has more than ' + str(MAX_PAGES * PAGE) + ' entries in one list, so it was not read.')


def login(user):
    return user['login'] if user else 'ghost'  # GitHub's own name for a deleted account.
