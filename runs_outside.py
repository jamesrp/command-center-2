"""Sessions that a person started by hand: the project each belongs to, and what was sent to it from here.

They are not the app's own. It reads them and passes messages on, but it never
stops one and never starts one again. See "Sessions started elsewhere" in docs/RUNS.md.
"""
import sys
import traceback
from datetime import timedelta
import contracts
from clock import format_time, parse_time
from runs_adapter import CLOCKS_AGREE
from web import HttpError

NO_PROJECT = '_all'  # The subject of what belongs to no single project, as in the chat.
APPROVE_WITHIN = timedelta(minutes=5)  # Claude Code drops a held message after that.
SHOWN = 5            # Latest messages shown with a session.
LONGEST = 16000
CONTINUE = dict(Claude='claude --resume ', Codex='codex resume ')
WRAP_UP = ('Please wrap up now and pause. Finish or undo the step you are in, and start nothing new. Leave the files in a state '
           'that is safe to leave. Then say in a few lines what is done, what is not, and how to go on later.')


class Outside:
    """Belongs to one Runs, which knows the workers and what they last listed."""
    def __init__(self, runs):
        self.runs, self.store = runs, runs.store
        self._events, self._sending = [], set()

    def _recorded(self):
        """By session: its project, the folder it was placed from, and every message, oldest first."""
        with self.runs._lock:
            self._events += self.store.events(kind='session', after=self._events[-1]['seq'] if self._events else 0)
            return _fold(self._events)

    def add_to(self, rows):
        """Complete the rows that a page shows."""
        known, folders = self._recorded(), {}
        for r in sorted((r for r in known.values() if r['folder'] and r['project_id']), key=lambda r: r['placed_at']):
            folders[r['folder']] = r['project_id']
        for row in rows:
            mine, worker = known.get(_session(row), _nothing()), self.runs.workers[row['worker']]
            row.update(project_id=mine['project_id'], suggested_project_id=None if mine['placed_at'] else folders.get(_folder(row)),
                       opens=worker.opens and not self.runs._is_silent(row['worker']),
                       messages=[self._message(row, m) for m in mine['messages'][-SHOWN:]],
                       continue_with=CONTINUE[row['tool']] + _session(row) if row['state'] == 'ended' and row['tool'] in CONTINUE else None)
            row['takes'], row['takes_note'] = self._takes(row, worker)
        return rows

    def _takes(self, row, worker):
        if row['state'] == 'ended':
            return None, 'It has ended, so nothing reads a message there.'
        if not worker.opens:
            return None, 'The app can only list the sessions on ' + row['where'] + '.'
        if row['state'] == 'unreachable' or self.runs._is_silent(row['worker']):
            return None, row['where'] + ' does not answer now.'
        return row['takes'], row['takes_note'] or (None if row['takes'] else 'Nothing shows that this session can take a message.')

    def _message(self, row, m):
        """How to show a message. unread: it arrived there, and its time to be read has passed."""
        if m['outcome'] is None:
            m = dict(m, outcome='sending') if (_session(row), m['id']) in self._sending else dict(
                m, outcome='unknown', detail='The app was closed while it was on its way. Look in the session before you send it again.')
        elif m['outcome'] == 'held' and self.runs.clock.now() - parse_time(m['at']) > APPROVE_WITHIN:
            m = dict(m, outcome='unread', detail='It was held for your approval. If you did not give it within 5 minutes, it was dropped.')
        elif m['outcome'] in ('waiting', 'held') and row['state'] == 'ended':
            m = dict(m, outcome='unread', detail='The session ended first.' + (
                ' Codex may still read it if you continue the session.' if row['tool'] == 'Codex' else ''))
        return {k: m[k] for k in ('id', 'text', 'wrap_up', 'at', 'by', 'outcome', 'detail')}

    def _row(self, row_id):
        row = next((r for r in self.runs.view()['sessions'] if r['id'] == row_id), None)
        if row is None:
            raise HttpError(404, 'This session is not in the list any more.')
        return row

    def read(self, row_id):
        """What was said and done there lately. Asks the machine now."""
        self.runs._need_live()
        row = self._row(row_id)
        if not row['opens']:
            raise HttpError(409, row['where'] + ' does not answer now.' if self.runs.workers[row['worker']].opens
                            else 'The app can only list the sessions on ' + row['where'] + '.')
        try:
            with self.runs._checks[row['worker']]:
                found = self.runs.workers[row['worker']].read_session(row['tool'], _session(row))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise HttpError(502, 'It could not be read. ' + str(error)) from error
        self._find_messages(row, found['entries'])
        return found

    def _find_messages(self, row, entries):
        """A message that had not been read when it was sent may be part of the conversation by now. One entry proves one message."""
        slack = CLOCKS_AGREE if self.runs.workers[row['worker']].remote else timedelta()
        free = [(parse_time(e['at']), e['text']) for e in entries if e['who'] == 'message' and e['at']]
        messages = [m for m in self._recorded().get(_session(row), _nothing())['messages'] if m['outcome'] != 'refused']
        for m in sorted(messages, key=lambda m: ('read', 'waiting', 'held', 'unknown', None).index(m['outcome'])):
            latest = parse_time(m['known_at']) + slack if m['outcome'] == 'read' else None
            mine = next((f for f in free if _is_text(f[1], m['text']) and f[0] >= parse_time(m['at']) - slack
                         and (latest is None or f[0] <= latest)), None)
            if mine is None:
                continue
            free.remove(mine)
            if m['outcome'] in ('waiting', 'held', 'unknown'):
                with self.store.transaction() as tx:
                    self._append(tx, row, 'message_result', 'read:' + m['id'], dict(message=m['id'], outcome='read', detail=None),
                                 row['project_id'], 'worker')

    def place(self, row_id, project, actor=None):
        """Put a session in a project, or in none. This is a note of the app and changes nothing in the session."""
        self.runs._need_live()
        row = self._row(row_id)
        if project is not None:
            if not isinstance(project, str):
                raise HttpError(400, 'project: a project ID or null required')
            self.runs.project_facts(project)  # Raises for one that is not configured.
        with self.runs._refusals(), self.store.transaction() as tx:
            events = tx.events(stream=_stream(row))
            if _fold(events).get(_session(row), _nothing())['project_id'] != project:
                self._append(tx, row, 'placed', 'placed:' + str(len(events)), dict(project=project, folder=_folder(row)),
                             project or row['project_id'], actor)
        return self._row(row_id)

    def send(self, row_id, body, actor=None):
        """Pass on a message once. Repeating a request with the same request_id sends nothing."""
        self.runs._need_live()
        request_id, wrap_up = self.runs._text(body, 'request_id', 200), body.get('wrap_up', False)
        if type(wrap_up) is not bool:
            raise HttpError(400, 'wrap_up: true or false required')
        text = WRAP_UP if wrap_up else self.runs._text(body, 'text', LONGEST)
        if '\0' in text:
            raise HttpError(400, 'text: it holds a character that cannot be sent. Nothing was sent.')
        row, key = self._row(row_id), 'message:' + request_id
        with self.runs._refusals(), self.store.transaction() as tx:
            earlier = next((e for e in tx.events(stream=_stream(row)) if e['key'] == _key(row, key)), None)
            if earlier:
                if earlier['payload']['text'] != text:
                    raise HttpError(409, 'This request was already used for a different message. Nothing was sent.')
                return row
            if not row['takes']:
                raise HttpError(409, row['takes_note'] + ' Nothing was sent.')
            if any(m['outcome'] == 'sending' for m in row['messages']):
                raise HttpError(409, 'Another message is still on its way there. Nothing was sent.')
            if not row['idle'] and any(m['outcome'] == 'waiting' and m['text'] == text for m in row['messages']):
                raise HttpError(409, 'The same message is still waiting to be read there. Nothing was sent.')
            self._append(tx, row, 'message_requested', key, dict(message=request_id, text=text, wrap_up=wrap_up), row['project_id'], actor)
            self._sending.add((_session(row), request_id))  # Before anyone can see the message. _deliver() removes it.
        self.runs._in_background(('message', _session(row), request_id), lambda: self._deliver(row, request_id, text))
        return self._row(row_id)

    def _deliver(self, row, request_id, text):
        worker = self.runs.workers[row['worker']]
        try:
            with self.runs._checks[row['worker']]:
                result = worker.send_session(row['tool'], _session(row), text)
        except Exception as error:  # It may have arrived before the trouble began, so it is never sent again.
            result = dict(outcome='unknown', detail='Look in the session before you send it again. ' + (str(error) or type(error).__name__))
        try:
            with self.store.transaction() as tx:
                self._append(tx, row, 'message_result', 'result:' + request_id, dict(message=request_id, **result), row['project_id'], 'worker')
        except Exception:  # Without a record, it counts as unknown.
            traceback.print_exc(file=sys.stderr)
        finally:
            self._sending.discard((_session(row), request_id))
            self.runs._checked.pop(('list', worker.name), None)  # The session probably began to work.

    def _append(self, tx, row, kind, key, payload, project, actor):
        tx.append(dict(key=_key(row, key), kind='session.' + kind, stream=_stream(row), subject=dict(project=project or NO_PROJECT),
                       at=format_time(tx.now), actor=actor or self.runs.actor, payload=payload))


def _session(row):
    return row['id'].split(':', 1)[1]


def _stream(row):
    return 'session:' + _session(row)


def _key(row, key):
    return _stream(row) + ':' + key


def _folder(row):
    """Sessions in one folder of one machine are probably about the same project."""
    return row['directory'] and contracts.digest([row['where'], row['directory']])


def _is_text(entry, text):
    """Whether an entry, which may be cut short, is this message."""
    entry, text = ' '.join(entry.split()), ' '.join(text.split())
    return entry == text or entry.endswith('…') and text.startswith(entry[:-1].rstrip())


def _nothing():
    return dict(project_id=None, folder=None, placed_at=None, messages=[])


def _fold(events):
    sessions = {}
    for e in events:
        s, p = sessions.setdefault(e['stream'].split(':', 1)[1], _nothing()), e['payload']
        if e['kind'] == 'session.placed':
            s.update(project_id=p['project'], folder=p['folder'], placed_at=e['seq'])
        elif e['kind'] == 'session.message_requested':
            s['messages'].append(dict(id=p['message'], text=p['text'], wrap_up=p['wrap_up'], at=e['at'], by=e['actor'],
                                      outcome=None, detail=None, known_at=None))
        elif e['kind'] == 'session.message_result':
            next(m for m in s['messages'] if m['id'] == p['message']).update(outcome=p['outcome'], detail=p['detail'], known_at=e['at'])
    return sessions
