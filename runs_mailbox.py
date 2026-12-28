"""The files through which the app and one worker process talk. See docs/RUNS.md.

Each attempt has its own directory, so a worker outlives the app and nothing it
reports is lost while the app is closed. Local disks only: the proof that a
worker has ended is a file lock that the operating system releases.
"""
import fcntl
import json
import os
import subprocess
import tempfile
from pathlib import Path
from clock import SystemClock, format_time

LONGEST_DOCUMENT = 60000  # What a run may give back besides its summary, if it was asked to.


def write_json(path, value):
    """Replace path in one step, so a reader never sees half a file."""
    temporary = _temporary(path, value)
    os.replace(temporary, path)
    _sync_directory(path.parent)


def create_json(path, value):
    """Create path in one step. Returns False if it already exists."""
    temporary = _temporary(path, value)
    try:
        os.link(temporary, path)
    except FileExistsError:
        return False
    finally:
        os.unlink(temporary)
    _sync_directory(path.parent)
    return True


def _temporary(path, value):
    handle, name = tempfile.mkstemp(prefix='.writing-', dir=path.parent)
    with os.fdopen(handle, 'w') as out:
        json.dump(value, out)
        out.flush()
        os.fsync(out.fileno())
    return name


def _sync_directory(path):
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def read_json(path):
    """The JSON object in path, or None if it is missing. Raises ValueError if it is damaged."""
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except RecursionError:
        raise ValueError(path.name + ' is nested too deeply') from None
    if not isinstance(value, dict):
        raise ValueError(path.name + ' is not a JSON object')
    return value


def read_progress(directory, limit=20):
    """The newest progress lines, oldest first. A half-written line is left out."""
    try:
        with (directory / 'progress.jsonl').open('rb') as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 65536))
            lines = log.read().decode(errors='replace').splitlines()
    except FileNotFoundError:
        return []
    found = []
    for line in lines[-limit - 1:]:
        try:
            row = json.loads(line)
            found.append(dict(at=row['at'], text=row['text']))
        except (ValueError, KeyError, TypeError):
            continue
    return found[-limit:]


def ended(directory):
    """Whether the worker that claimed this directory is gone. Only meaningful once a claim exists."""
    with (directory / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)  # Shared, so that two readers do not see each other.
        except BlockingIOError:
            return False
        return True


def holders(directory):
    """The processes that have this attempt's lock open: the worker, and children it passed lock_handle to."""
    lock = directory / 'lock'
    if not Path('/proc/self/fd').is_dir():  # macOS
        found = subprocess.run(['lsof', '-t', str(lock)], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        return {int(line) for line in found.stdout.split()}
    wanted, found = os.stat(lock), set()
    for process in Path('/proc').glob('[0-9]*'):
        try:
            if any(_is(handle, wanted) for handle in (process / 'fd').iterdir()):
                found.add(int(process.name))
        except OSError:  # It ended meanwhile, or belongs to someone else.
            continue
    return found


def _is(path, wanted):
    try:
        return os.path.samestat(wanted, path.stat())
    except OSError:  # Closed meanwhile.
        return False


class Mailbox:
    """The worker's side. A worker calls begin() before doing anything else."""
    def __init__(self, directory, clock=None):
        self.directory, self.clock = Path(directory), clock or SystemClock()
        self.request = read_json(self.directory / 'request.json')
        self.session, self._lock, self._detail, self._asked = None, None, None, {}

    def begin(self, session):
        """True if this process may do the work. False means another process has it, or the app called it off."""
        self._lock = (self.directory / 'lock').open('a')
        fcntl.flock(self._lock, fcntl.LOCK_EX)
        # The lock comes first: a claim whose lock is free can only belong to a worker that has ended.
        if not create_json(self.directory / 'claim.json', dict(by='worker', pid=os.getpid())):
            self.close()
            return False
        self.session = session
        self.beat()
        return True

    @property
    def lock_handle(self):
        """Pass this to child processes (pass_fds) that do the work, or the attempt looks ended when only they remain."""
        return self._lock.fileno()

    def beat(self, detail=None, question=None, done=None, total=None):
        """Say that the work is alive. question is dict(id=..., text=...) while waiting for the person.

        Each question needs its own ID, or it would get the answer to the earlier one. With waits_for, the ID of one of
        request['decisions'], it gets the person's answer to that decision without being asked separately.
        """
        if question and self._asked.setdefault(question['id'], question['text']) != question['text']:
            raise ValueError('question: the ID ' + question['id'] + ' was already used for another question')
        at = format_time(self.clock.now())
        if detail and detail != self._detail:
            with (self.directory / 'progress.jsonl').open('a') as log:
                log.write(json.dumps(dict(at=at, text=detail)) + '\n')
        self._detail = detail
        write_json(self.directory / 'status.json', dict(
            at=at, session=self.session, detail=detail, question=question,
            progress=None if done is None else dict(done=done, total=total)))

    def answer(self, question_id):
        """The person's answer, or None if there is none yet."""
        found = read_json(self.directory / 'answer.json')
        return found['text'] if found and found['question'] == question_id else None

    def stop_requested(self):
        return (self.directory / 'stop.json').exists()

    def finish(self, outcome, summary, revision=None, document=None):
        """outcome is succeeded, failed or stopped. revision is the one the work really started from.

        document is the longer text that a run may ask for with wants_document.
        """
        write_json(self.directory / 'result.json', dict(
            attempt=self.request['attempt'], outcome=outcome, summary=summary, revision=revision, session=self.session,
            **(dict(document=document) if document else {})))
        self.close()

    def close(self):
        self._lock.close()
