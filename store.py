"""SQLite store for events and observations. Project journals stay where they are.

Reading never creates the file; the first write does. Every write is one
transaction, so an interrupted write leaves nothing behind.
"""
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path
import contracts
from clock import format_time, parse_time

SCHEMA_VERSION = 1
APPLICATION_ID = 0x434D4443  # "CMDC": refuse another program's database.
CLOCK_SKEW = timedelta(minutes=5)

SCHEMA = '''
CREATE TABLE events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  stream TEXT NOT NULL,
  project TEXT NOT NULL,
  at TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  body TEXT NOT NULL
);
CREATE INDEX events_stream ON events (stream, seq);
CREATE INDEX events_project ON events (project, seq);
CREATE TRIGGER events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;

CREATE TABLE observations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  external_id TEXT NOT NULL,
  version TEXT NOT NULL,
  changed_at TEXT,
  first_observed_at TEXT NOT NULL,
  last_observed_at TEXT NOT NULL,
  body TEXT NOT NULL
);
CREATE INDEX observations_item ON observations (source, external_id);
CREATE TRIGGER observations_no_delete BEFORE DELETE ON observations BEGIN SELECT RAISE(ABORT, 'observations are append-only'); END;

CREATE TABLE refreshes (
  source TEXT PRIMARY KEY,
  last_success_at TEXT,
  last_failure_at TEXT,
  last_error TEXT
);
'''

# The latest honest read wins. The rest only settles reads made at the same instant, whatever order they arrive in.
NEWEST = "last_observed_at DESC, COALESCE(changed_at, '') DESC, version DESC, body DESC, id DESC"


class StoreError(ValueError):
    pass


class StoreDamaged(StoreError):
    """The file cannot be trusted. Nothing repairs or replaces it automatically."""


class StoreBusy(StoreError):
    """Another process held the write lock too long. Retrying is safe."""


class Conflict(StoreError):
    """The same event key arrived again with different content."""


def path_for(path, clock):
    """Replays write to a file of their own, so invented times never mix with real ones."""
    path = Path(path)
    return path.with_name(path.stem + '.replay' + (path.suffix or '.sqlite3')) if clock.mode == 'replay' else path


class Store:
    def __init__(self, path, clock, timeout=5.0):
        self.path, self.clock, self.timeout = Path(path), clock, timeout

    def exists(self):
        return self.path.exists()

    @contextmanager
    def _errors(self):
        try:
            yield
        except sqlite3.OperationalError as error:
            if 'locked' in str(error) or 'busy' in str(error):
                raise StoreBusy('Another process is writing to ' + self.path.name + '. Try again.') from error
            raise StoreError('Cannot use ' + str(self.path) + ': ' + str(error)) from error
        except sqlite3.IntegrityError:
            raise
        except sqlite3.DatabaseError as error:
            raise StoreDamaged(str(self.path) + ' is damaged or is not a command center store (' + str(error)
                               + '). It was not changed. Restore a copy, or move it aside to start a new one.') from error

    def _connect(self, write):
        # Readers open read-write so SQLite can undo a write that a crash interrupted; query_only stops other changes.
        uri = self.path.resolve().as_uri() + ('?mode=rwc' if write else '?mode=rw')
        db = sqlite3.connect(uri, uri=True, timeout=self.timeout, isolation_level=None)
        db.row_factory = sqlite3.Row
        if not write:
            db.execute('PRAGMA query_only=ON')
        return db

    def _check_version(self, db):
        """True if the schema is present, False if the file is new."""
        application, version = (db.execute('PRAGMA ' + p).fetchone()[0] for p in ('application_id', 'user_version'))
        if application == 0 and version == 0 and not db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
            return False
        if application != APPLICATION_ID:
            raise StoreDamaged(str(self.path) + ' is not a command center store. It was not changed.')
        if version != SCHEMA_VERSION:
            raise StoreError(str(self.path) + ' uses store version ' + str(version) + '; this program reads version '
                             + str(SCHEMA_VERSION) + '. It was not changed.')
        return True

    def _read(self, query):
        """Run query(db) on a read-only connection, or return None if nothing is stored yet."""
        if not self.exists():
            return None
        with self._errors(), closing(self._connect(False)) as db:
            db.execute('BEGIN')
            return query(db) if self._check_version(db) else None

    @contextmanager
    def transaction(self):
        """One writer at a time. Read, decide and append inside it; an exception undoes everything."""
        with self._errors():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect(True)) as db:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                try:
                    if not self._check_version(db):
                        for statement in _statements(SCHEMA):
                            db.execute(statement)
                        db.execute('PRAGMA application_id=' + str(APPLICATION_ID))
                        db.execute('PRAGMA user_version=' + str(SCHEMA_VERSION))
                    yield Transaction(db, self.clock.now())
                    db.execute('COMMIT')
                finally:
                    if db.in_transaction:
                        db.execute('ROLLBACK')

    def check(self):
        """Look for damage, or a replay that has already passed the current time. Returns None or a message."""
        def quick_check(db):
            result = db.execute('PRAGMA quick_check(1)').fetchone()[0]
            if result != 'ok':
                return str(self.path) + ' is damaged: ' + result
            latest = db.execute('SELECT MAX(t) FROM (SELECT MAX(recorded_at) AS t FROM events UNION ALL '
                                'SELECT MAX(last_success_at) FROM refreshes UNION ALL SELECT MAX(last_failure_at) FROM refreshes)'
                                ).fetchone()[0]
            if self.clock.mode == 'replay' and latest is not None and latest > format_time(self.clock.now()):
                return ('This replay already reached ' + latest + '. Start at that time or later, or delete '
                        + str(self.path) + ' to begin again.')
            return None
        try:
            return self._read(quick_check)
        except StoreError as error:
            return str(error)

    def append(self, event):
        with self.transaction() as tx:
            return tx.append(event)

    def events(self, stream=None, project=None, kind=None, after=0, limit=None):
        return self._read(lambda db: _events(db, stream, project, kind, after, limit)) or []

    def observations(self, source=None, project=None):
        """The current observation of every source item."""
        return self._read(lambda db: _observations(db, source, project)) or []

    def observation_history(self, source, external_id):
        """Every retained version of one item, newest first."""
        return self._read(lambda db: [_observation(row) for row in db.execute(
            'SELECT * FROM observations WHERE source=? AND external_id=? ORDER BY ' + NEWEST, (source, external_id))]) or []

    def record_refresh(self, source, observations, read_at=None):
        """Store one successful read of a source, all or nothing. Returns a count for each outcome.

        read_at is when the source itself was read; without it, the latest observed_at is used.
        """
        contracts.identifier(source, 'source')
        checked = [contracts.observation(o) for o in observations]
        if any(o['source'] != source for o in checked):
            raise contracts.ContractError('observation.source: does not match the refreshed source')
        counts = dict(current=0, refreshed=0, duplicate=0, older=0)
        with self.transaction() as tx:
            now = format_time(tx.now)
            if read_at is None:
                read_at = max((o['observed_at'] for o in checked), default=now)
            read_at = min(format_time(parse_time(read_at, 'read_at')), now)
            for o in checked:
                counts[tx.observe(o)] += 1
            # Loading an old file neither makes the source look fresh nor clears a later failure.
            tx.db.execute('INSERT INTO refreshes (source, last_success_at) VALUES (?, ?) ON CONFLICT (source) DO UPDATE SET '
                          'last_success_at=MAX(COALESCE(last_success_at, excluded.last_success_at), excluded.last_success_at), '
                          'last_error=CASE WHEN last_failure_at > excluded.last_success_at THEN last_error END', (source, read_at))
        return counts

    def record_refresh_failure(self, source, message):
        """Keep the last good observations and remember why the refresh failed."""
        with self.transaction() as tx:
            tx.db.execute('INSERT INTO refreshes (source, last_failure_at, last_error) VALUES (?, ?, ?) ON CONFLICT (source) '
                          'DO UPDATE SET last_failure_at=excluded.last_failure_at, last_error=excluded.last_error',
                          (contracts.identifier(source, 'source'), format_time(tx.now), contracts.text(message, 'message')))

    def refreshes(self):
        """Per source: when it was last read, and the error if the latest attempt failed."""
        def query(db):
            return {row['source']: dict(ok=row['last_error'] is None, last_success_at=row['last_success_at'],
                                        last_failure_at=row['last_failure_at'], error=row['last_error'])
                    for row in db.execute('SELECT * FROM refreshes ORDER BY source')}
        return self._read(query) or {}


class Transaction:
    def __init__(self, db, now):
        self.db, self.now = db, now

    def events(self, stream=None, project=None, kind=None, after=0, limit=None):
        return _events(self.db, stream, project, kind, after, limit)

    def observations(self, source=None, project=None):
        return _observations(self.db, source, project)

    def append(self, event):
        """Returns (stored event, True), or (the earlier event, False) for a repeat of the same key."""
        e = contracts.event(event)
        row = self.db.execute('SELECT * FROM events WHERE key=?', (e['key'],)).fetchone()
        if row is not None:
            earlier = _event(row)
            # A retry may carry a later "at"; the first one stands.
            if any(earlier[k] != e[k] for k in ('kind', 'stream', 'subject', 'actor', 'payload')):
                raise Conflict('Event key ' + e['key'] + ' was already used for something different')
            return earlier, False
        cursor = self.db.execute(
            'INSERT INTO events (key, kind, stream, project, at, recorded_at, body) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (e['key'], e['kind'], e['stream'], e['subject']['project'], e['at'], format_time(self.now),
             _dump({k: e[k] for k in ('subject', 'actor', 'payload')})))
        return _event(self.db.execute('SELECT * FROM events WHERE seq=?', (cursor.lastrowid,)).fetchone()), True

    def observe(self, value):
        """Store one observation. Returns current, refreshed, duplicate or older."""
        o = contracts.observation(value)
        latest = format_time(self.now + CLOCK_SKEW)
        if o['observed_at'] > latest:
            raise contracts.ContractError('observation.observed_at: is in the future')
        if o['changed_at'] is not None and parse_time(o['changed_at']) > parse_time(o['observed_at']) + CLOCK_SKEW:
            raise contracts.ContractError('observation.changed_at: is after observed_at')
        rows = self.db.execute('SELECT * FROM observations WHERE source=? AND external_id=? ORDER BY ' + NEWEST,
                               (o['source'], o['external_id'])).fetchall()
        body = _dump({k: o[k] for k in ('kind', 'subject', 'facts', 'asked', 'link')})
        said = contracts.content(o)
        same = [r for r in rows if r['version'] == o['version'] and contracts.content(json.loads(r['body'])) == said]
        if any(r['first_observed_at'] <= o['observed_at'] <= r['last_observed_at'] for r in same):
            return 'duplicate'
        if rows and rows[0] in same and o['observed_at'] > rows[0]['last_observed_at']:
            # Nothing new was said. Our own mapping of the item may have changed, so keep the latest.
            self.db.execute('UPDATE observations SET last_observed_at=?, changed_at=?, body=? WHERE id=?',
                            (o['observed_at'], o['changed_at'], body, rows[0]['id']))
            return 'refreshed'
        cursor = self.db.execute(
            'INSERT INTO observations (source, external_id, version, changed_at, first_observed_at, last_observed_at, body) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (o['source'], o['external_id'], o['version'], o['changed_at'], o['observed_at'], o['observed_at'], body))
        newest = self.db.execute('SELECT id FROM observations WHERE source=? AND external_id=? ORDER BY ' + NEWEST + ' LIMIT 1',
                                 (o['source'], o['external_id'])).fetchone()['id']
        return 'current' if newest == cursor.lastrowid else 'older'


def _statements(script):
    """Split the schema without executescript, which would commit the transaction."""
    statement = ''
    for line in script.splitlines():
        statement += line + '\n'
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ''


def _dump(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _event(row):
    return dict(seq=row['seq'], key=row['key'], kind=row['kind'], stream=row['stream'], at=row['at'],
                recorded_at=row['recorded_at'], **json.loads(row['body']))


def _events(db, stream, project, kind, after, limit):
    where, values = ['seq > ?'], [after]
    for column, value in (('stream', stream), ('project', project)):
        if value is not None:
            where.append(column + ' = ?')
            values.append(value)
    if kind is not None:  # "run" matches every run.* event; "run.started" matches one kind.
        where.append('(kind = ? OR substr(kind, 1, ?) = ?)')
        values += [kind, len(kind) + 1, kind + '.']
    return [_event(row) for row in db.execute(
        'SELECT * FROM events WHERE ' + ' AND '.join(where) + ' ORDER BY seq LIMIT ?', values + [-1 if limit is None else limit])]


def _observation(row):
    body = json.loads(row['body'])
    body['facts'] = {**{k: None for k in contracts.FACTS[body['kind']]}, **body['facts']}
    return dict(source=row['source'], external_id=row['external_id'], version=row['version'], changed_at=row['changed_at'],
                since=row['first_observed_at'], observed_at=row['last_observed_at'], **body)


def _observations(db, source, project):
    rows = db.execute('SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY source, external_id ORDER BY ' + NEWEST
                      + ') AS place FROM observations) WHERE place = 1 AND (? IS NULL OR source = ?) ORDER BY source, external_id',
                      (source, source))
    result = [_observation(row) for row in rows]
    # Availability has no project, so it is relevant to each one.
    return [o for o in result if project is None or o['subject'] is None or o['subject']['project'] == project]
