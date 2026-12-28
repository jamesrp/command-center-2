"""When a schedule is due and what has happened to it, rebuilt from its events. No reads or writes here.

A time that comes due has a label that never changes, such as 2042-03-10T08:30.
Whoever records the label first starts the run, so two processes, a restart or
another time zone cannot start the same one twice.
"""
from datetime import datetime, time, timedelta, timezone
from clock import format_time, parse_time
from contracts import ContractError, digest, identifier, text

KINDS = ('brief', 'run')
DAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
DAY_NAMES = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
IF_MISSED = ('run', 'skip')
SHORTEST, LONGEST = 15, 7 * 24 * 60     # Minutes between runs. Every run starts an agent.
PROMPT = timedelta(minutes=15)          # A start within this time is not worth calling late.
MOST_LATE = 0.5                         # Of the time until the next one.
FIELDS = {'title', 'goal', 'note', 'worker', 'times', 'if_missed', 'repeatable'}


def _need(condition, message):
    if not condition:
        raise ContractError(message)


def read_times(value):
    """Either {"at": "08:30", "days": ["mon", ...]} in the computer's own time, or {"every_minutes": 60}."""
    _need(isinstance(value, dict), 'times: object required')
    if set(value) == {'every_minutes'}:
        minutes = value['every_minutes']
        _need(type(minutes) is int and SHORTEST <= minutes <= LONGEST,
              'times.every_minutes: whole number from ' + str(SHORTEST) + ' to ' + str(LONGEST))
        return dict(every_minutes=minutes)
    _need(set(value) == {'at', 'days'}, 'times: give at and days, or every_minutes')
    try:
        at = datetime.strptime(value['at'], '%H:%M').strftime('%H:%M')
    except (TypeError, ValueError):
        raise ContractError('times.at: a time such as 08:30 required') from None
    days = value['days']
    _need(isinstance(days, list) and days and all(isinstance(d, str) and d in DAYS for d in days),
          'times.days: at least one of ' + ', '.join(DAYS))
    return dict(at=at, days=[d for d in DAYS if d in days])


def times_text(times):
    if 'every_minutes' in times:
        minutes = times['every_minutes']
        count, unit = (minutes // 1440, 'day') if minutes % 1440 == 0 else (minutes // 60, 'hour') if minutes % 60 == 0 else (minutes, 'minute')
        return 'Every ' + (unit if count == 1 else str(count) + ' ' + unit + 's')
    days = times['days']
    names = {DAYS: 'Every day', DAYS[:5]: 'Weekdays', DAYS[5:]: 'Weekends'}
    return names.get(tuple(days), ', '.join(DAY_NAMES[DAYS.index(d)] for d in days)) + ' at ' + times['at']


def specification(value):
    """Check a request for a new schedule."""
    unknown = sorted(str(k) for k in set(value) - FIELDS - {'kind'})
    _need(not unknown, 'schedule: unknown ' + ', '.join(unknown))
    kind = value.get('kind')
    _need(kind in KINDS, 'schedule.kind: one of ' + ', '.join(KINDS))
    result = dict(kind=kind, title=None, goal=None, note=None, worker=None, if_missed='run', repeatable=kind == 'brief')
    result.update(changes(dict({k: v for k, v in value.items() if k != 'kind'}, times=value.get('times')), kind))
    if kind == 'run':
        _need(result['goal'] is not None, 'schedule.goal: say what the agent should do')
    result['title'] = result['title'] or ('Daily brief' if kind == 'brief' else ' '.join(result['goal'].split())[:120])
    return result


def changes(value, kind):
    """Check the fields of a change. Only those given are returned."""
    unknown = sorted(str(k) for k in set(value) - FIELDS)
    _need(not unknown, 'schedule: unknown ' + ', '.join(unknown))
    _need(kind == 'run' or not {'goal', 'repeatable'} & set(value), 'schedule: a brief has no goal of its own. Use note')
    result = {}
    for name, longest in dict(title=200, goal=4000, note=4000).items():
        if name in value:
            given = value[name] if value[name] not in (None, '') else None
            _need(given is None or len(text(given, 'schedule.' + name)) <= longest,
                  'schedule.' + name + ': at most ' + str(longest) + ' characters')
            result[name] = given and given.strip()
    if 'worker' in value:
        result['worker'] = None if value['worker'] in (None, '') else identifier(value['worker'], 'schedule.worker')
    if 'times' in value:
        result['times'] = read_times(value['times'])
    if 'if_missed' in value:
        _need(value['if_missed'] in IF_MISSED, 'schedule.if_missed: one of ' + ', '.join(IF_MISSED))
        result['if_missed'] = value['if_missed']
    if 'repeatable' in value:
        _need(type(value['repeatable']) is bool, 'schedule.repeatable: true or false required')
        result['repeatable'] = value['repeatable']
    return result


# Time

def _local(at, zone):
    return at.astimezone(zone).replace(tzinfo=None)


def _utc(local, zone):
    """A clock time that is skipped in spring counts from before the change, and one that comes twice in autumn is the first."""
    return (local.replace(tzinfo=zone) if zone else local).astimezone(timezone.utc)


def _due_after(times, anchor, after, zone):
    """Every (label, UTC time) later than after, without end. anchor is where a repeating interval counts from."""
    if 'every_minutes' in times:
        step = timedelta(minutes=times['every_minutes'])
        count = max(0, (after - anchor) // step) + 1
        while True:
            due = anchor + count * step
            yield format_time(due), due
            count += 1
    day, at = _local(after, zone).date() - timedelta(days=1), time.fromisoformat(times['at'])
    while True:
        if DAYS[day.weekday()] in times['days']:
            local = datetime.combine(day, at)
            due = _utc(local, zone)
            if due > after:
                yield local.isoformat(timespec='minutes'), due
        day += timedelta(days=1)


def due(state, now, zone=None):
    """([(label, time)] that came due and were not dealt with, oldest first, the next (label, time))."""
    since = parse_time(state['since'])
    # What was dealt with while the clock was ahead does not count until then.
    handled, after = next(((label, at) for label, at in ((n, parse_time(d)) for n, d in reversed(state['handled'])) if at <= now), (None, since))
    after, waiting = max(since, after), []
    for label, at in _due_after(state['times'], since, after, zone):
        # West of here the same clock time comes again on the same day. It was dealt with.
        if label in state['starts'] or handled and label <= handled:
            continue
        if at > now:
            return waiting, (label, at)
        waiting.append((label, at))


def may_start(state, at, following, now):
    """Whether a time that came due is still worth starting. A late one is, until halfway to the next."""
    longest = (following - at) * MOST_LATE
    return now - at <= (longest if state['if_missed'] == 'run' else min(longest, PROMPT))


# Events

def stream(schedule_id):
    return 'schedule:' + schedule_id


def schedule_id(request_id):
    return 'schedule-' + digest(['schedule', request_id])[:12]


def fold(events):
    """The schedule after these events, oldest first, or None if it was never created."""
    state = None
    for e in events:
        kind, p = e['kind'][9:], e['payload']
        if kind == 'created':
            state = dict(p['schedule'], id=p['id'], project=e['subject']['project'], created_at=e['at'], life='active', since=e['at'],
                         handled=[], starts={}, missed=[], briefs=[])
        elif kind == 'changed':
            if p.get('times', state['times']) != state['times']:
                state.update(since=e['at'], handled=[])
            state.update(p)
        elif kind == 'paused':
            state['life'] = 'paused'
        elif kind == 'resumed':     # What came due during the pause was not wanted.
            state.update(life='active', since=e['at'], handled=[])
        elif kind == 'removed':
            state['life'] = 'removed'
        elif kind == 'started':
            state['starts'][p['label']] = dict(p, at=e['at'], seq=e['seq'], failed=None, brief=None)
            if not p['by_hand']:
                state['handled'].append((p['label'], p['due']))
        elif kind == 'not_started':
            state['starts'][p['label']]['failed'] = p['reason']
        elif kind == 'missed':
            state['missed'].append(dict(p, at=e['at'], seq=e['seq']))
            state['handled'].append((p['last_label'], p['last']))
        elif kind == 'brief_written':
            state['starts'][p['label']]['brief'] = p['brief']
            state['briefs'].append(dict(p, at=e['at'], seq=e['seq']))
        state['last_seq'], state['changed_at'] = e['seq'], e['at']
    return state


def request_id(state, label):
    """The run that belongs to one time. The same words always name the same run."""
    return stream(state['id']) + ':' + label


def fold_asks(briefs):
    """Every ask that agents found, by ID. briefs are brief_written payloads in the order they were recorded.

    since moves only when the ask itself changed. doubts holds what agents doubted and since when, so that what the
    person settled can go on being shown as it was then. quotes holds the words that asked for it, the first ones first.
    """
    asks = {}

    def doubt(ask, why, at):
        if ask['doubt'] != why:
            ask['doubt'] = why
            ask['doubts'].append((at, why))
    for row in briefs:
        found = row['brief']['asks']
        for ask in found['new']:
            asks[ask['id']] = dict(ask, project=row['project'], quotes=[ask['quote']], doubt=None, doubts=[], since=row['at'], seen_at=row['read_at'])
        for one in found['seen']:
            doubt(asks[one], None, row['at'])
            asks[one]['seen_at'] = row['read_at']
        for one, why in found['doubt'].items():     # Another wording of the same doubt is not news.
            doubt(asks[one], asks[one]['doubt'] or why, row['at'])
            asks[one]['seen_at'] = row['read_at']
        for one, new in found['changed'].items():
            moved = any(asks[one][k] != v for k, v in new.items())
            doubt(asks[one], None, row['at'])
            if new['quote'] not in asks[one]['quotes']:
                asks[one]['quotes'].append(new['quote'])
            asks[one].update(new, seen_at=row['read_at'], since=row['at'] if moved else asks[one]['since'])
    return asks
