import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import contracts
from clock import ReplayClock, SystemClock, format_time, parse_time
from store import Conflict, Store, StoreBusy, StoreDamaged, StoreError, path_for

ROOT = Path(__file__).resolve().parent
NOON = '2042-03-10T12:00:00Z'


def event(key='run-1:started', kind='run.started', **changes):
    return dict(dict(key=key, kind=kind, stream='run:run-1', subject=dict(project='alpha'), at=NOON, actor='tester',
                     payload=dict(goal='Count the stars')), **changes)


def pull_request(version, observed_at, changed_at=None, external_id='club/guide#7', **facts):
    return dict(source='forge', external_id=external_id, version=version, kind='pull_request',
                subject=dict(project='alpha', stack='main', revision='abc'), changed_at=changed_at, observed_at=observed_at,
                facts=dict(dict(title='Add star map', state='open', author='robin'), **facts))


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'store.sqlite3'
        self.clock = ReplayClock(NOON)
        self.store = Store(self.path, self.clock)


class EventTests(StoreCase):
    def test_reading_never_creates_the_file(self):
        self.assertEqual([], self.store.events())
        self.assertEqual([], self.store.observations())
        self.assertEqual({}, self.store.refreshes())
        self.assertIsNone(self.store.check())
        self.assertFalse(self.path.exists())

    def test_repeat_is_harmless_and_the_first_time_stands(self):
        first, added = self.store.append(event())
        again, added_again = self.store.append(event(at='2042-03-10T12:05:00Z'))
        self.assertEqual((True, False), (added, added_again))
        self.assertEqual(first, again)
        self.assertEqual([first], self.store.events())

    def test_same_key_with_different_content_is_refused(self):
        self.store.append(event())
        for change in (dict(payload=dict(goal='Other')), dict(kind='run.stopped'), dict(subject=dict(project='beta'))):
            with self.subTest(change=change), self.assertRaises(Conflict):
                self.store.append(event(**change))
        self.assertEqual(1, len(self.store.events()))

    def test_filters(self):
        self.store.append(event())
        self.store.append(event('b', 'run.stopped', stream='run:run-2'))
        self.store.append(event('c', 'card.deferred', stream='card:x', subject=dict(project='beta')))
        keys = lambda **k: [e['key'] for e in self.store.events(**k)]
        self.assertEqual(['run-1:started', 'b'], keys(kind='run'))
        self.assertEqual(['b'], keys(kind='run.stopped'))
        self.assertEqual([], keys(kind='ru'))
        self.assertEqual(['c'], keys(project='beta'))
        self.assertEqual(['b'], keys(stream='run:run-2'))
        self.assertEqual(['b'], keys(after=1, limit=1))

    def test_exception_undoes_every_write_in_the_transaction(self):
        with self.assertRaisesRegex(RuntimeError, 'changed my mind'):
            with self.store.transaction() as tx:
                tx.append(event())
                self.assertEqual(1, len(tx.events()))
                raise RuntimeError('changed my mind')
        self.assertEqual([], self.store.events())

    def test_events_cannot_be_changed_or_deleted(self):
        self.store.append(event())
        with closing(sqlite3.connect(self.path)) as db:
            for statement in ("UPDATE events SET kind='run.other'", 'DELETE FROM events'):
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'append-only'):
                    db.execute(statement)

    def test_separate_processes_agree_on_one_winner(self):
        script = '''
import sys
from store import Store
from clock import SystemClock
store = Store(sys.argv[1], SystemClock(), timeout=30)
for n in range(20):
    with store.transaction() as tx:
        if not tx.events(stream='claim:%d' % n):
            tx.append(dict(key='claim:%d:%s' % (n, sys.argv[2]), kind='run.claimed', stream='claim:%d' % n,
                           subject=dict(project='alpha'), at='2042-03-10T12:00:00Z', actor=sys.argv[2]))
'''
        workers = [subprocess.Popen([sys.executable, '-B', '-c', script, str(self.path), 'w%d' % i], cwd=ROOT) for i in range(4)]
        self.assertEqual([0] * 4, [w.wait(60) for w in workers])
        streams = [e['stream'] for e in self.store.events()]
        self.assertEqual(20, len(streams))
        self.assertEqual(20, len(set(streams)))

    def test_locked_store_reports_busy(self):
        self.store.append(event())
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with self.assertRaises(StoreBusy):
                Store(self.path, self.clock, timeout=0).append(event('second'))


class DamageTests(StoreCase):
    def test_killed_writer_leaves_no_partial_write(self):
        self.store.append(event())
        # A tiny cache makes SQLite write unfinished pages to the main file, which is the hard case to recover.
        script = '''
import os, signal, sys
from store import Store
from clock import SystemClock
with Store(sys.argv[1], SystemClock()).transaction() as tx:
    tx.db.execute('PRAGMA cache_size=1')
    for n in range(300):
        tx.append(dict(key='k%d' % n, kind='run.started', stream='s', subject=dict(project='alpha'),
                       at='2042-03-10T12:00:00Z', actor='w', payload=dict(text='x' * 3000)))
    os.kill(os.getpid(), signal.SIGKILL)
'''
        done = subprocess.run([sys.executable, '-B', '-c', script, str(self.path)], cwd=ROOT)
        self.assertEqual(-signal.SIGKILL, done.returncode)
        self.assertTrue(Path(str(self.path) + '-journal').exists(), 'the interrupted write should need recovery')
        self.assertEqual(['run-1:started'], [e['key'] for e in self.store.events()])
        self.assertIsNone(self.store.check())
        self.store.append(event('after'))
        self.assertEqual(2, len(self.store.events()))

    def test_damaged_file_is_named_and_left_alone(self):
        self.path.write_bytes(b'this is not a database, just some text that got here by mistake' * 40)
        before = self.path.read_bytes()
        self.assertIn('store.sqlite3', self.store.check())
        for use in (self.store.events, lambda: self.store.append(event())):
            with self.assertRaisesRegex(StoreDamaged, 'store.sqlite3.*not changed'):
                use()
        self.assertEqual(before, self.path.read_bytes())

    def test_overwritten_middle_is_found(self):
        for n in range(50):
            self.store.append(event('k%d' % n, payload=dict(text='x' * 500)))
        data = bytearray(self.path.read_bytes())
        data[8192:-4096] = b'\xff' * len(data[8192:-4096])
        self.path.write_bytes(data)
        self.assertIn('damaged', self.store.check())

    def test_another_programs_database_and_a_newer_version_are_refused(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE recipes (name TEXT)')
        with self.assertRaisesRegex(StoreDamaged, 'not a command center store'):
            self.store.append(event())
        newer = self.path.with_name('newer.sqlite3')
        store = Store(newer, self.clock)
        store.append(event())
        with closing(sqlite3.connect(newer)) as db:
            db.execute('PRAGMA user_version=99')
        with self.assertRaisesRegex(StoreError, 'version 99'):
            store.events()


class ObservationTests(StoreCase):
    A = pull_request('a', '2042-03-10T09:00:00Z', '2042-03-10T08:50:00Z')
    B = pull_request('b', '2042-03-10T10:00:00Z', '2042-03-10T09:50:00Z', state='merged')

    def current(self):
        return [(o['version'], o['observed_at'][11:16]) for o in self.store.observations()]

    def refresh(self, *observations):
        return {k: v for k, v in self.store.record_refresh('forge', observations).items() if v}

    def test_replaying_an_old_snapshot_does_not_make_it_current(self):
        self.assertEqual({'current': 1}, self.refresh(self.A))
        self.assertEqual({'current': 1}, self.refresh(self.B))
        self.assertEqual({'duplicate': 1}, self.refresh(self.A))
        self.assertEqual([('b', '10:00')], self.current())
        self.assertEqual(['b', 'a'], [o['version'] for o in self.store.observation_history('forge', 'club/guide#7')])

    def test_arrival_order_does_not_matter(self):
        self.refresh(self.B)
        self.assertEqual({'older': 1}, self.refresh(self.A))
        self.assertEqual([('b', '10:00')], self.current())

    def test_the_latest_read_wins_even_if_the_source_time_is_missing_or_went_back(self):
        self.refresh(dict(self.A, changed_at=None))
        self.assertEqual({'current': 1}, self.refresh(dict(self.B, changed_at='2042-03-10T08:00:00Z')))
        self.refresh(dict(self.A, version='c', observed_at='2042-03-10T11:00:00Z', changed_at='2042-03-10T07:00:00Z'))
        for minute in range(1, 6):
            again = dict(self.A, version='c', observed_at='2042-03-10T11:0%d:00Z' % minute, changed_at='2042-03-10T07:00:00Z')
            self.assertEqual({'refreshed': 1}, self.refresh(again))
        self.assertEqual([('c', '11:05')], self.current())
        self.assertEqual(3, len(self.store.observation_history('forge', 'club/guide#7')))

    def test_a_real_return_to_an_earlier_state_is_current(self):
        for name, extra in (('source has change times', dict(changed_at='2042-03-10T10:50:00Z')), ('source has none', {})):
            with self.subTest(name):
                self.path.unlink(missing_ok=True)
                rows = [self.A, self.B] if extra else [dict(self.A, changed_at=None), dict(self.B, changed_at=None)]
                self.refresh(*rows)
                self.assertEqual({'current': 1}, self.refresh(dict(rows[0], observed_at='2042-03-10T11:00:00Z', **extra)))
                self.assertEqual([('a', '11:00')], self.current())

    def test_seeing_the_same_version_again_only_updates_its_age(self):
        self.refresh(self.A)
        self.assertEqual({'refreshed': 1}, self.refresh(dict(self.A, observed_at='2042-03-10T11:30:00Z')))
        self.assertEqual([('a', '11:30')], self.current())
        self.assertEqual(1, len(self.store.observation_history('forge', 'club/guide#7')))

    def test_a_second_failure_is_told_from_the_first(self):
        keys = []
        for hour, checks in (('08', 'failing'), ('09', 'failing'), ('10', 'passing'), ('11', 'failing')):
            o = pull_request('unset', '2042-03-10T%s:00:00Z' % hour, checks=checks)
            self.refresh(dict(o, version=contracts.content_version(o)))
            keys.append(contracts.evidence_key(self.store.observations()))
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[3])
        self.assertEqual('2042-03-10T11:00:00.000000Z', self.store.observations()[0]['since'])

    def test_remapping_an_unchanged_item_moves_it_without_news(self):
        self.refresh(self.A)
        key = contracts.evidence_key(self.store.observations())
        moved = dict(self.A, observed_at=NOON, subject=dict(project='beta'), link=dict(label='Guide', id='7'))
        self.assertEqual({'refreshed': 1}, self.refresh(moved))
        self.assertEqual([], self.store.observations(project='alpha'))
        self.assertEqual('Guide', self.store.observations(project='beta')[0]['link']['label'])
        self.assertEqual(key, contracts.evidence_key(self.store.observations()))

    def test_changed_facts_count_even_if_the_source_reused_its_version(self):
        self.refresh(self.A)
        self.assertEqual({'current': 1}, self.refresh(pull_request('a', NOON, state='closed')))
        self.assertEqual('closed', self.store.observations()[0]['facts']['state'])

    def test_a_bad_batch_stores_nothing(self):
        with self.assertRaises(contracts.ContractError):
            self.refresh(self.A, pull_request('x', '2042-03-11T12:00:00Z', external_id='club/guide#8'))
        self.assertEqual([], self.current())

    def test_future_times_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'future'):
            self.refresh(pull_request('x', '2042-03-10T12:06:00Z'))
        with self.assertRaisesRegex(ValueError, 'after observed_at'):
            self.refresh(pull_request('x', '2042-03-10T10:00:00Z', '2042-03-10T11:00:00Z'))
        self.assertEqual({'current': 1}, self.refresh(pull_request('x', '2042-03-10T12:04:00Z')))

    def test_failed_refresh_keeps_the_last_good_data_and_says_why(self):
        self.refresh(self.A)
        self.clock.advance('2042-03-10T13:00:00Z')
        self.store.record_refresh_failure('forge', 'Sign-in expired')
        status = self.store.refreshes()['forge']
        self.assertEqual((False, 'Sign-in expired'), (status['ok'], status['error']))
        self.assertEqual(parse_time('2042-03-10T09:00:00Z'), parse_time(status['last_success_at']))
        self.assertEqual([('a', '09:00')], self.current())
        self.clock.advance('2042-03-10T14:00:00Z')
        self.refresh()
        self.assertEqual((True, None), (self.store.refreshes()['forge']['ok'], self.store.refreshes()['forge']['error']))

    def test_failure_right_after_a_success_is_not_hidden(self):
        self.refresh(dict(self.A, observed_at=NOON))
        self.store.record_refresh_failure('forge', 'Two items could not be read')
        self.assertEqual('Two items could not be read', self.store.refreshes()['forge']['error'])
        self.refresh(dict(self.A, observed_at=NOON))
        self.assertTrue(self.store.refreshes()['forge']['ok'])

    def test_loading_an_old_file_does_not_make_the_source_look_fresh(self):
        self.refresh(self.A)
        self.assertEqual('2042-03-10T09:00:00.000000Z', self.store.refreshes()['forge']['last_success_at'])
        self.store.record_refresh_failure('forge', 'Sign-in expired')
        self.store.record_refresh('forge', [], read_at='2042-03-01T00:00:00Z')
        status = self.store.refreshes()['forge']
        self.assertEqual(('2042-03-10T09:00:00.000000Z', 'Sign-in expired'), (status['last_success_at'], status['error']))

    def test_project_filter_keeps_availability(self):
        away = dict(source='calendar', external_id='robin', version='1', kind='availability', subject=None, observed_at=NOON,
                    facts=dict(person='robin', status='away'))
        self.refresh(self.A)
        self.store.record_refresh('calendar', [away])
        self.assertEqual(['availability', 'pull_request'], [o['kind'] for o in self.store.observations(project='alpha')])
        self.assertEqual(['availability'], [o['kind'] for o in self.store.observations(project='beta')])

    def test_a_fact_added_to_the_contract_later_does_not_conflict(self):
        old = dict(contracts.FACTS['pull_request'])
        del contracts.FACTS['pull_request']['mergeable']
        try:
            self.refresh(self.A)
        finally:
            contracts.FACTS['pull_request'] = old
        self.assertEqual({'refreshed': 1}, self.refresh(dict(self.A, observed_at=NOON)))
        self.assertIsNone(self.store.observations()[0]['facts']['mergeable'])


class ReplayTests(StoreCase):
    def test_a_replay_cannot_reach_real_data_or_go_back(self):
        self.assertEqual(self.path, path_for(self.path, SystemClock()))
        self.assertEqual('store.replay.sqlite3', path_for(self.path, self.clock).name)
        self.store.append(event())
        self.assertIsNone(self.store.check())
        self.assertIsNone(Store(self.path, ReplayClock('2042-03-11T12:00:00Z')).check())
        self.assertIn('already reached 2042-03-10T12', Store(self.path, ReplayClock('2042-03-09T12:00:00Z')).check())


class ClockTests(unittest.TestCase):
    def test_times_need_an_offset_and_sort_as_text(self):
        for bad in ('2042-03-10T12:00:00', 'noon', None, 5):
            with self.subTest(bad), self.assertRaises(ValueError):
                parse_time(bad)
        early, late = parse_time('2042-03-10T12:00:00+02:00'), parse_time('2042-03-10T10:00:00.5Z'.replace('.5', '.500'))
        self.assertLess(format_time(early), format_time(late))

    def test_replay_clock_only_moves_forward_and_real_clock_moves(self):
        clock = ReplayClock(NOON)
        self.assertEqual(clock.now(), clock.now())
        clock.advance('2042-03-10T13:00:00Z')
        with self.assertRaises(ValueError):
            clock.advance(NOON)
        self.assertGreater(SystemClock().now(), parse_time('2020-01-01T00:00:00Z') + timedelta(days=1))


if __name__ == '__main__':
    unittest.main()
