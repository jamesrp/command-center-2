"""When schedules are due, across sleep, clock changes and travel, and what the events add up to."""
import unittest
from datetime import timedelta
from itertools import islice
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import schedules_state as states
from clock import format_time, parse_time
from contracts import ContractError

DAILY = dict(at='08:30', days=list(states.DAYS))


def zone(name):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as error:      # Python has no time zones of its own on some systems.
        raise unittest.SkipTest('No time zone data here') from error


def created(times, at='2042-03-10T06:00:00Z', **fields):
    return [event(1, 'created', at, id='s1', schedule=states.specification(dict(dict(kind='brief', times=times), **fields)))]


def event(seq, kind, at, **payload):
    return dict(seq=seq, kind='schedule.' + kind, at=format_time(parse_time(at)), subject=dict(project='guide'), payload=payload)


def started(seq, label, due, at=None, by_hand=False):
    return event(seq, 'started', at or due, label=label, due=format_time(parse_time(due)), by_hand=by_hand)


class SpecificationTests(unittest.TestCase):
    def refused(self, pattern, **value):
        with self.assertRaisesRegex(ContractError, pattern):
            states.specification(value)

    def test_a_brief_needs_only_its_times(self):
        s = states.specification(dict(kind='brief', times=dict(at='8:05', days=['fri', 'mon', 'mon'])))
        self.assertEqual((dict(at='08:05', days=['mon', 'fri']), 'Daily brief', 'run', True), (s['times'], s['title'], s['if_missed'], s['repeatable']))

    def test_mistakes_are_named(self):
        self.refused('times', kind='brief')
        self.refused('at: a time', kind='brief', times=dict(at='25:00', days=['mon']))
        self.refused('at least one', kind='brief', times=dict(at='08:00', days=[]))
        self.refused('from 15', kind='brief', times=dict(every_minutes=5))
        self.refused('from 15', kind='brief', times=dict(every_minutes=True))
        self.refused('no goal of its own', kind='brief', times=DAILY, goal='Something')
        self.refused('goal: say what', kind='run', times=DAILY)
        self.refused('unknown when', kind='run', goal='Water', times=DAILY, when='now')
        self.refused('one of brief, run', kind='chat', times=DAILY)

    def test_the_times_in_words(self):
        for times, words in ((DAILY, 'Every day at 08:30'), (dict(at='08:30', days=['mon', 'tue', 'wed', 'thu', 'fri']), 'Weekdays at 08:30'),
                             (dict(at='08:30', days=['mon', 'sat']), 'Mon, Sat at 08:30'), (dict(every_minutes=60), 'Every hour'),
                             (dict(every_minutes=90), 'Every 90 minutes'), (dict(every_minutes=2880), 'Every 2 days')):
            self.assertEqual(words, states.times_text(states.read_times(times)))


class DueTests(unittest.TestCase):
    def due(self, events, now, where='UTC'):
        waiting, following = states.due(states.fold(events), parse_time(now), zone(where))
        return [label for label, _ in waiting], following[0]

    def test_nothing_before_it_was_made_counts(self):
        self.assertEqual(([], '2042-03-11T08:30'), self.due(created(DAILY, at='2042-03-10T09:00:00Z'), '2042-03-10T10:00:00Z'))

    def test_every_time_that_passed_is_found_once(self):
        events = created(DAILY)
        self.assertEqual((['2042-03-10T08:30', '2042-03-11T08:30'], '2042-03-12T08:30'), self.due(events, '2042-03-11T09:00:00Z'))
        events.append(started(2, '2042-03-11T08:30', '2042-03-11T08:30:00Z'))
        self.assertEqual(([], '2042-03-12T08:30'), self.due(events, '2042-03-11T09:00:00Z'))

    def test_a_run_by_hand_takes_no_time(self):
        events = created(DAILY) + [started(2, 'now:x', '2042-03-10T07:00:00Z', by_hand=True)]
        self.assertEqual((['2042-03-10T08:30'], '2042-03-11T08:30'), self.due(events, '2042-03-10T08:31:00Z'))

    def test_travel_never_repeats_or_loses_a_day(self):
        events = created(DAILY) + [started(2, '2042-03-10T08:30', '2042-03-10T07:30:00Z')]     # 8:30 in Paris
        self.assertEqual(([], '2042-03-11T08:30'), self.due(events, '2042-03-10T17:00:00Z', 'America/Los_Angeles'))
        self.assertEqual((['2042-03-11T08:30'], '2042-03-12T08:30'), self.due(events, '2042-03-11T00:00:00Z', 'Asia/Tokyo'))

    def test_the_hour_that_is_skipped_or_comes_twice(self):
        paris = zone('Europe/Paris')
        spring = states._due_after(dict(at='02:30', days=list(states.DAYS)), None, parse_time('2042-03-29T12:00:00Z'), paris)
        self.assertEqual([('2042-03-30T02:30', parse_time('2042-03-30T01:30:00Z')), ('2042-03-31T02:30', parse_time('2042-03-31T00:30:00Z'))],
                         list(islice(spring, 2)))
        autumn = states._due_after(dict(at='02:30', days=list(states.DAYS)), None, parse_time('2042-10-25T12:00:00Z'), paris)
        self.assertEqual([('2042-10-26T02:30', parse_time('2042-10-26T00:30:00Z')), ('2042-10-27T02:30', parse_time('2042-10-27T01:30:00Z'))],
                         list(islice(autumn, 2)))

    def test_an_interval_counts_from_when_it_was_set(self):
        events = created(dict(every_minutes=60), at='2042-03-10T06:10:00Z')
        labels, following = self.due(events, '2042-03-10T08:20:00Z')
        self.assertEqual((2, '2042-03-10T09:10:00.000000Z'), (len(labels), following))

    def test_a_pause_and_new_times_forget_what_came_before(self):
        paused = created(DAILY) + [event(2, 'paused', '2042-03-10T07:00:00Z'), event(3, 'resumed', '2042-03-12T09:00:00Z')]
        self.assertEqual(([], '2042-03-13T08:30'), self.due(paused, '2042-03-12T10:00:00Z'))
        changed = created(DAILY) + [started(2, '2042-03-10T08:30', '2042-03-10T08:30:00Z'),
                                    event(3, 'changed', '2042-03-10T09:00:00Z', times=dict(at='10:00', days=['mon']))]
        self.assertEqual((['2042-03-10T10:00'], '2042-03-17T10:00'), self.due(changed, '2042-03-10T10:01:00Z'))
        renamed = created(DAILY) + [event(2, 'changed', '2042-03-10T09:00:00Z', title='Morning')]
        self.assertEqual(['2042-03-10T08:30'], self.due(renamed, '2042-03-10T10:01:00Z')[0])

    def test_how_late_is_still_worth_it(self):
        at = parse_time('2042-03-10T08:30:00Z')
        following = at + timedelta(days=1)
        for if_missed, hours, expected in (('run', 11, True), ('run', 13, False), ('skip', 0.2, True), ('skip', 0.3, False)):
            state = states.fold(created(DAILY, if_missed=if_missed))
            self.assertEqual(expected, states.may_start(state, at, following, at + timedelta(hours=hours)), (if_missed, hours))


class AskTests(unittest.TestCase):
    def fold(self, *rows):
        """Each row is (day, what the brief said about asks)."""
        return states.fold_asks([dict(project='guide', at=day, read_at=day, brief=dict(asks=dict(dict(new=[], seen=[], doubt={}, changed={}), **said)))
                                 for day, said in rows])['a1']

    def test_since_moves_only_when_the_ask_changes(self):
        new = (1, dict(new=[dict(id='a1', title='Send the count', quote='Please', due=None)]))
        self.assertEqual((1, 2, None), tuple(self.fold(new, (2, dict(seen=['a1'])))[k] for k in ('since', 'seen_at', 'doubt')))
        doubted = self.fold(new, (2, dict(doubt=dict(a1='It looks sent'))), (3, dict(doubt=dict(a1='Seems sent'))))
        self.assertEqual((1, 3, 'It looks sent'), tuple(doubted[k] for k in ('since', 'seen_at', 'doubt')))
        changed = (3, dict(changed=dict(a1=dict(quote='By Monday', due='x'))))
        self.assertEqual((3, 'By Monday', None), tuple(self.fold(new, (2, dict(doubt=dict(a1='Hm'))), changed)[k] for k in ('since', 'quote', 'doubt')))
        self.assertEqual(3, self.fold(new, changed, (4, dict(changed=dict(a1=dict(quote='By Monday')))))['since'])


if __name__ == '__main__':
    unittest.main()
