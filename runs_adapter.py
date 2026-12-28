"""How the app reaches workers. A private adapter extends Worker; see docs/RUNS.md.

A worker's reports are facts, not decisions. runs.py alone decides whether a
result counts.
"""
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
import runs_agent
import runs_copies
from clock import SystemClock, format_time, parse_time
from runs_mailbox import LONGEST_DOCUMENT, create_json, ended, holders, read_json, read_progress, write_json

STATES = ('starting', 'alive', 'ended', 'unreachable')
OUTCOMES = ('succeeded', 'failed', 'stopped')
LONGEST_TEXT = 4000
CLOCKS_AGREE = timedelta(seconds=5)  # A smaller difference is mostly the time the answer took.


class NotStarted(Exception):
    """The launch failed and certainly no work was done."""


def report(attempt, state, *, started=True, heartbeat=None, session=None, question=None, detail=None, progress=None,
           recent=(), result=None):
    """What a worker is known to be doing. Raises ValueError for a malformed report.

    starting:    no sign of the worker yet
    alive:       it has not ended
    ended:       proof that it is over. Without a result, nobody knows what it finished
    unreachable: nothing could be learned this time

    heartbeat is the last sign of progress the worker or its output gave, such
    as the time of its newest log line. None means that nothing shows it.
    """
    if state not in STATES:
        raise ValueError('state: one of ' + ', '.join(STATES))
    if type(started) is not bool:
        raise ValueError('started: true or false required')
    if question is not None:
        question = dict(id=_id(_part(question, 'question', 'id'), 'question id'),
                        text=_text(_part(question, 'question', 'text'), 'question', True),
                        waits_for=_text(question.get('waits_for'), 'waits_for'))
    if result is not None:
        if _part(result, 'result', 'outcome') not in OUTCOMES:
            raise ValueError('outcome: one of ' + ', '.join(OUTCOMES))
        document = _document(result.get('document'))
        result = dict(outcome=result['outcome'], summary=_text(result.get('summary'), 'summary'),
                      revision=_text(result.get('revision'), 'revision'), **(dict(document=document) if document else {}))
    if progress is not None:
        done, total = _part(progress, 'progress', 'done'), progress.get('total')
        if type(done) is not int or done < 0 or not (total is None or type(total) is int and total >= done):
            raise ValueError('progress: whole numbers done and total required')
        progress = dict(done=done, total=total)
    if not isinstance(recent, (list, tuple)):
        raise ValueError('recent: list required')
    recent = [dict(at=_time(_part(r, 'recent', 'at'), 'recent.at'), text=_text(_part(r, 'recent', 'text'), 'recent.text', True))
              for r in recent[-20:]]
    if session is not None and not (isinstance(session, str) and re.fullmatch(r'[A-Za-z0-9_.:][A-Za-z0-9_.:-]{0,199}', session)):
        raise ValueError('session: letters, digits and _ . : - required')  # It may end up on a command line.
    return dict(attempt=attempt, state=state, started=started, session=session, question=question,
                heartbeat=None if heartbeat is None else _time(heartbeat, 'heartbeat'), progress=progress, recent=recent,
                detail=_text(detail, 'detail'), result=result)


def _part(value, field, key):
    if not isinstance(value, dict):
        raise ValueError(field + ': object required')
    return value.get(key)


def _time(value, field):
    return format_time(parse_time(value, field))


def _document(value):
    """One that cannot be used counts as missing. It must not keep the result from being read, and half of one is of no use."""
    value = value.encode(errors='replace').decode().strip() if isinstance(value, str) else ''
    return value if 0 < len(value) <= LONGEST_DOCUMENT else None


def _text(value, field, required=False):
    if value is not None and not isinstance(value, str):
        raise ValueError(field + ': text required')
    # Half a character, as left by a careless cut, cannot be stored.
    value = (value or '').encode(errors='replace').decode().strip()[:LONGEST_TEXT]
    if required and not value:
        raise ValueError(field + ': text required')
    return value or None


def _id(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or value != _text(value, field):
        raise ValueError(field + ': text of up to 200 characters required')
    return value


class Worker:
    """What the app needs from one place where agents run. Only launch and poll are required,
    or only sessions if starts is False.

    Any method may raise. The app then shows the message and tries again later.
    stop, force_stop and answer are repeated until the worker reacts, so
    repeating them for the same attempt must be harmless. launch is called once
    per attempt.
    """
    name = None        # Set by the app.
    where = None       # The machine, as the person calls it. The name is used if this is None.
    remote = True      # Whether that is a different machine from the app's.
    slow = True        # Whether calls may take more than a few milliseconds. They then run in the background.
    starts = True      # False for one that only shows sessions started elsewhere.
    problem = None     # Why sessions() found less than everything, if it did.
    opens = False      # Whether it can read a session from sessions(), and send it messages.
    can = frozenset()  # Any of stop, force_stop, answer and resume. Nothing is offered that is not listed.

    def prepare(self, attempt):
        """Called just before the attempt is recorded and launched. Must be quick."""

    def shared_folder(self, project):
        """Where one agent of this worker could disturb another on this project. None if each gets a place of its own.
        A worker that does not know is taken to use one place for everything."""
        return self.name

    def launch(self, request):
        """Start request['attempt'] and return. Raise NotStarted if it certainly did not start."""
        raise NotImplementedError

    def poll(self, attempt):
        """Ask now and return report(...). Raise if the machine or worker could not be asked."""
        raise NotImplementedError

    def cancel_start(self, attempt):
        """True only if the attempt never began and now never can."""
        return False

    def stop(self, attempt):
        raise NotImplementedError

    def force_stop(self, attempt):
        raise NotImplementedError

    def answer(self, attempt, question_id, text):
        raise NotImplementedError

    def sessions(self):
        """Work that this app did not start: session(...) for each."""
        return []

    def read_session(self, tool, session_id):
        """What was said and done there lately: {"entries": [{"at", "who", "text"}], "more"}, oldest first. who is one of SAYS."""
        raise NotImplementedError

    def send_session(self, tool, session_id, text):
        """Pass a message on, once: {"outcome", "detail"}. outcome is one of OUTCOMES_OF_SENDING. Raise if it may have been sent."""
        raise NotImplementedError


TAKES = (None, 'soon', 'after_turn')
SAYS = ('person', 'message', 'agent', 'tool')
OUTCOMES_OF_SENDING = ('refused', 'held', 'waiting', 'read', 'unknown')


def session(session_id, title, state, project=None, tool=None, directory=None, idle=False, cut_off=False, waits=False,
            takes=None, takes_note=None, **facts):
    """Something that was started another way, such as by hand in a terminal. facts are as for report().

    idle means open but not working. cut_off means it ended in the middle of its work.
    waits means that it is open and asks the person something, such as for a permission.
    takes is when it reads a message: soon (between two steps), after_turn, or None if it takes none.
    takes_note is why it takes none, or what the person should know before sending one.
    """
    if takes not in TAKES:
        raise ValueError('takes: one of soon, after_turn or null')
    if any(type(flag) is not bool for flag in (idle, cut_off, waits)):
        raise ValueError('idle, cut_off and waits: true or false required')
    return dict(report(_text(session_id, 'id', True), state, **facts), title=_text(title, 'title', True),
                project=_text(project, 'project'), tool=_text(tool, 'tool'), directory=_text(directory, 'directory'),
                idle=idle, cut_off=cut_off, waits=waits, takes=takes, takes_note=_text(takes_note, 'takes_note'))


def read_sessions(answer, source):
    """Sessions from a list, or from {"now", "sessions"} by a machine whose clock may differ from this one's."""
    rows, ahead = answer, timedelta()
    if isinstance(answer, dict):
        rows, ahead = answer.get('sessions'), _ahead(answer, source)
    if not isinstance(rows, list):
        raise ValueError(source + ' must print a JSON list of sessions')
    found = []
    for row in rows:
        try:
            row = dict(row)
            s = session(row.pop('id', None), **row)
            s['heartbeat'] = s['heartbeat'] and _our_time(s['heartbeat'], ahead)
            found.append(s)
        except (TypeError, ValueError) as error:
            raise ValueError(source + ' printed an unusable session: ' + str(error)) from None
    return found


def _ahead(answer, source):
    """How far the other machine's clock is ahead of this one's."""
    if answer.get('now') is None:
        return timedelta()
    return parse_time(answer['now'], source + ': now') - SystemClock().now()


def _our_time(value, ahead):
    return value if abs(ahead) <= CLOCKS_AGREE else format_time((parse_time(value) - ahead).replace(microsecond=0))


class MailboxWorker(Worker):
    """Starts one local process per attempt and talks to it through files.

    Without a command nothing is started: a test or a rehearsal plays the
    worker itself, using runs_mailbox.Mailbox and its own clock.
    """
    remote = False
    slow = False  # Reading files is quick enough to do while a page waits.

    def __init__(self, root, name='laptop', where=None, command=None, heartbeat_seconds=5):
        self.root, self.name, self.where, self.command = Path(root), name, where or name, command
        self.can = frozenset({'stop', 'resume', 'answer'} | ({'force_stop'} if command else set()))
        self.heartbeat_seconds = heartbeat_seconds

    def directory(self, attempt):
        run, number = attempt.rsplit('.', 1)
        return self.root / run / number

    def prepare(self, attempt):
        self.directory(attempt).mkdir(parents=True, exist_ok=True)

    def launch(self, request):
        """Start one attempt. NotStarted means it certainly did not start; any other error leaves that unknown."""
        directory = self.directory(request['attempt'])
        try:
            directory.mkdir(parents=True, exist_ok=True)
            write_json(directory / 'request.json', dict(request, heartbeat_seconds=self.heartbeat_seconds))
            if self.command is None:
                return
            with (directory / 'worker.log').open('ab') as log:
                process = subprocess.Popen([*self.command, str(directory)], cwd=directory, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=log, start_new_session=True,
                                           # Not the mark of the run that an agent starts this one from.
                                           env={**os.environ, runs_agent.MARK: str(directory.resolve())})
        except OSError as error:
            raise NotStarted('The worker could not be started: ' + str(error)) from error
        threading.Thread(target=process.wait, daemon=True).start()  # Collect the exit status; the lock is the proof.

    def poll(self, attempt):
        directory = self.directory(attempt)
        if not directory.is_dir():  # prepare() made it, so this proves nothing about the worker.
            raise OSError('The files of this attempt are no longer in ' + str(directory))
        claim = read_json(directory / 'claim.json')
        if claim is None:
            return report(attempt, 'starting', started=False)
        if claim['by'] == 'app':
            return report(attempt, 'ended', started=False)
        over = ended(directory)  # Before reading the files, so a finished worker's last words are all there.
        try:
            status = read_json(directory / 'status.json') or {}
            known = dict(heartbeat=status.get('at'), session=status.get('session'), progress=status.get('progress'),
                         recent=read_progress(directory))
            current = report(attempt, 'alive', question=status.get('question'), detail=status.get('detail'), **known)
            if not over:
                return current
        except ValueError as error:
            if not over:
                raise
            known = dict(detail='Its last status could not be read: ' + str(error))
        try:
            result = read_json(directory / 'result.json')
            if result is not None and result.get('attempt') != attempt:
                raise ValueError('it names another attempt')
            if result is None:
                known.update(detail=status.get('detail'))  # The last that is known of it.
            return report(attempt, 'ended', result=result, **known)
        except ValueError as error:
            return report(attempt, 'ended', **dict(known, detail='Its result could not be used: ' + str(error)))

    def cancel_start(self, attempt):
        """True if the attempt never began and now never can."""
        return create_json(self.directory(attempt) / 'claim.json', dict(by='app'))

    def stop(self, attempt):
        """Ask the worker to stop. The answer arrives through poll()."""
        if not self.cancel_start(attempt):
            create_json(self.directory(attempt) / 'stop.json', {})

    def force_stop(self, attempt):
        """Kill the worker and its children.

        A process that holds the attempt's lock proves whose group it is in. The
        number of a worker that has died proves nothing: a stranger may have it now.
        """
        directory = self.directory(attempt)
        if self.cancel_start(attempt) or ended(directory):
            return
        pid = read_json(directory / 'claim.json')['pid']
        found = holders(directory) - {os.getpid()}
        if any(_group(p) == pid for p in found) and pid != os.getpgid(0):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            return
        for _ in range(10):  # A supervisor outside the group may be clearing up after a worker that has just died.
            if ended(directory):
                return
            time.sleep(0.05)
        else:
            raise OSError('The worker left its process group, so it was not killed. Its processes: '
                          + (', '.join(map(str, sorted(found))) or 'unknown'))

    def answer(self, attempt, question_id, text):
        write_json(self.directory(attempt) / 'answer.json', dict(question=question_id, text=text))


def _group(pid):
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def run_json(command, text, timeout, what):
    """Give text to a command and read the JSON it prints. OSError means that it could not do its work."""
    try:
        done = subprocess.run(command, input=text, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise OSError(what + ' took longer than ' + str(timeout) + ' seconds') from None
    if done.returncode:
        reason = done.stderr.strip().splitlines()[-1:] or ['exit code ' + str(done.returncode)]
        raise OSError(what + ' failed: ' + reason[0][:500])
    try:
        return json.loads(done.stdout or '{}')
    except (ValueError, RecursionError):
        raise ValueError(what + ' did not print JSON') from None


class AgentWorker(MailboxWorker):
    """Runs Claude Code or Codex on this machine, through runs_agent.py."""

    def __init__(self, root, name, where, settings, heartbeat_seconds=5):
        self.settings = runs_agent.read_settings(settings)
        super().__init__(root, name, where, [*_python('runs_agent.py'), json.dumps(settings)], heartbeat_seconds)

    def launch(self, request):
        """Find what would certainly fail before anything starts, so that trying again needs no check."""
        try:
            runs_agent.directory_for(self.settings, request['subject']['project'])
        except ValueError as error:
            raise NotStarted('The agent has no place to work: ' + str(error)) from error
        program = runs_agent.command_of(self.settings)[0]
        if shutil.which(program) is None:
            raise NotStarted('This program was not found: ' + program)
        super().launch(request)

    def shared_folder(self, project):
        if self.settings['access'] == 'read':
            return None
        try:
            copies = runs_copies.Copies(self.root, runs_agent.directory_for(self.settings, project))
        except ValueError:
            return None     # Nothing starts without a folder.
        return None if copies.cloneable else str(copies.top)

    def poll(self, attempt):
        found = super().poll(attempt)
        if found['state'] == 'ended' and found['started'] and found['result'] is None:  # It vanished, so nothing else says where its work is.
            copy = read_json(self.directory(attempt) / 'copy.json')
            if copy and copy['number']:
                found['detail'] = (found['detail'].rstrip('.') + '. ' if found['detail'] else '') + 'It worked in ' + copy['folder'] + '.'
        return found


class CommandWorker(Worker):
    """Reaches a worker through commands you already have, such as a start script and a check script.

    Each command gets one JSON object on standard input and prints one JSON
    object. Only start and check are required: nothing assumes that the loop can
    stop, resume, answer or show progress. The laptop asks; it never waits for
    the other machine to report.
    """
    def __init__(self, name, where=None, commands=None, resumes=False, timeout=20, remote=True):
        self.remote = remote
        self.name, self.where, self.commands, self.timeout = name, where or name, commands, timeout
        self.can = frozenset({k for k in ('stop', 'answer', 'force_stop') if k in commands} | ({'resume'} if resumes else set()))

    def _run(self, name, value):
        return run_json(self.commands[name], json.dumps(value), self.timeout, 'The ' + name + ' command')

    def launch(self, request):
        try:
            answer = self._run('start', request)
        except FileNotFoundError as error:
            raise NotStarted('The start command could not be run: ' + str(error)) from error
        if isinstance(answer, dict) and answer.get('started') is False:
            raise NotStarted(_text(answer.get('detail'), 'detail') or 'The start command said that nothing was started.')

    def poll(self, attempt):
        answer = self._run('check', dict(attempt=attempt))
        if not isinstance(answer, dict) or answer.pop('attempt', attempt) != attempt:
            raise ValueError('The check command answered about another attempt')
        try:
            return report(attempt, **answer)
        except TypeError as error:
            raise ValueError('The check command printed an unusable report: ' + str(error)) from None

    def stop(self, attempt):
        self._run('stop', dict(attempt=attempt))

    def force_stop(self, attempt):
        self._run('force_stop', dict(attempt=attempt))

    def answer(self, attempt, question_id, text):
        self._run('answer', dict(attempt=attempt, question=question_id, text=text))

    def sessions(self):
        if 'list' not in self.commands:
            return []
        return read_sessions(self._run('list', {}), 'The list command')


class SessionWatcher(Worker):
    """Shows the Claude Code and Codex sessions on this machine, or on another one that a command such as ssh reaches.
    It reads them and passes messages on, but never stops one: they are not the app's own.

    The reader is sent along each time, so nothing has to be installed there but Python.
    """
    starts, opens = False, True
    look_for = 8  # Seconds in which a sent message may show up in the session's file.

    def __init__(self, name, where=None, through=None, timeout=20):
        self.name, self.where, self.remote, self.timeout = name, where or name, through is not None, timeout
        # -I: whatever lies in the directory this runs in must not be imported.
        self.command = [*through, 'python3', '-I', '-'] if through else [sys.executable, '-I', '-S', '-B', '-']

    def sessions(self):
        answer = self._ask('Listing sessions', self.timeout, do='list')
        found = read_sessions(answer, 'The session reader')
        self.problem = '; '.join(answer.get('problems') or ()) or None
        return found

    def read_session(self, tool, session_id):
        answer = self._ask('Reading the session', self.timeout, do='read', tool=tool, session=session_id)
        ahead, entries = _ahead(answer, 'The session reader'), []
        for e in answer['entries']:
            if e['who'] not in SAYS:
                raise ValueError('who: one of ' + ', '.join(SAYS))
            entries.append(dict(at=e['at'] and _our_time(_time(e['at'], 'at'), ahead), who=e['who'], text=_text(e['text'], 'text', True)))
        return dict(entries=entries, more=bool(answer['more']))

    def send_session(self, tool, session_id, text):
        # Longer than anything that it does, so a message is not reported as lost while it is still on its way.
        answer = self._ask('Sending the message', self.timeout + 30, do='send', tool=tool, session=session_id, text=text, look_for=self.look_for)
        if answer.get('outcome') not in OUTCOMES_OF_SENDING:
            raise ValueError('outcome: one of ' + ', '.join(OUTCOMES_OF_SENDING))
        return dict(outcome=answer['outcome'], detail=_text(answer.get('detail'), 'detail'))

    def _ask(self, what, timeout, **request):
        reader = (Path(__file__).resolve().parent / 'runs_sessions.py').read_text()
        return run_json(self.command, 'REQUEST = ' + repr(json.dumps(request)) + '\n' + reader, timeout, what)


def fake_command():
    return _python('runs_fake.py')


def _python(name):
    return [sys.executable, '-E', '-S', '-B', str(Path(__file__).resolve().parent / name)]
