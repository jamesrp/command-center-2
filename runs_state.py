"""What a run's events and its worker's latest report add up to. No reads or writes here.

A run is one goal. An attempt is one execution of it. Only the newest attempt
that nobody has set aside can finish a run.
"""
import hashlib
from datetime import timedelta
import contracts
from clock import parse_time

NEEDS_PERSON = ('waiting_for_person', 'lost', 'failed')


def stream(run_id):
    return 'run:' + run_id


def id_for(request_id):
    """The run that a request starts, so whoever asked can find it again after a crash."""
    return 'run-' + contracts.digest(request_id)[:12]


def _light(payload):
    """An ending without its document, which is long and often quotes others. Runs.document() reads it."""
    return {k: v for k, v in payload.items() if k != 'document'} | (dict(has_document=True) if payload.get('document') else {})


def fold(events):
    """Rebuild every run from run.* events, oldest first."""
    runs = {}
    for e in events:
        kind, p, run_id = e['kind'], e['payload'], e['stream'].split(':', 1)[1]
        if kind == 'run.created':
            runs[run_id] = dict(id=run_id, subject=e['subject'], goal=p['goal'], repeatable=p['repeatable'],
                                origin=p['origin'], card_id=p['card_id'], decisions=p.get('decisions', []), wants_document=p.get('wants_document', False),
                                created_at=e['at'], created_by=e['actor'], changed_at=e['at'],
                                attempts=[], closed=None)
            continue
        run = runs[run_id]
        if kind != 'run.question_taken':    # Not a change that a person should look at.
            run['changed_at'] = e['at']
        if kind == 'run.attempt_started':
            run['attempts'].append(dict(
                id=p['attempt'], number=p['number'], worker=p['worker'], where=p['where'], remote=p['remote'],
                resume_session=p['resume_session'], note=p['note'],
                started_at=e['at'], began_at=None, stop_requested_at=None, force_requested_at=None, set_aside_at=None,
                quiet=False, quiet_periods=0, quiet_at=None, quiet_heartbeat=None,
                questions={}, ended=None, late=[]))
            continue
        if kind == 'run.closed':
            run['closed'] = dict(p, at=e['at'], by=e['actor'])
            continue
        attempt = find_attempt(run, p['attempt'])
        if kind == 'run.attempt_began':
            attempt['began_at'] = e['at']
        elif kind == 'run.stop_requested':
            attempt['stop_requested_at'] = attempt['stop_requested_at'] or e['at']
            if p['force']:
                attempt['force_requested_at'] = e['at']
        elif kind == 'run.attempt_set_aside':
            attempt['set_aside_at'] = e['at']
        elif kind == 'run.went_quiet':
            attempt.update(quiet=True, quiet_periods=attempt['quiet_periods'] + 1, quiet_at=e['at'],
                           quiet_heartbeat=p['heartbeat'])
        elif kind == 'run.heard_again':
            attempt['quiet'] = False
        elif kind == 'run.question_asked':
            attempt['questions'][p['question']] = dict(id=p['question'], worker_id=p['worker_id'], text=p['text'],
                                                      waits_for=p.get('waits_for'), asked_at=e['at'], answer=None,
                                                      answered_at=None, taken=False)
        elif kind == 'run.question_answered':
            attempt['questions'][p['question']].update(answer=p['answer'], answered_at=e['at'])
        elif kind == 'run.question_taken':
            attempt['questions'][p['question']]['taken'] = True
        elif kind == 'run.attempt_ended':
            attempt['ended'] = dict(_light(p), at=e['at'])
        elif kind == 'run.result_ignored':
            attempt['late'].append(dict(p, at=e['at']))
    return runs


def find_attempt(run, attempt_id):
    return next((a for a in run['attempts'] if a['id'] == attempt_id), None)


def question_id(attempt, question):
    """The ID a question has here. A worker that uses one ID for two texts asks two questions, so neither gets the other's answer."""
    known = attempt['questions'].get(question['id'])
    if known is None or known['text'] == question['text']:
        return question['id']
    return question['id'] + '~' + hashlib.sha256(question['text'].encode()).hexdigest()[:8]


def asked_now(attempt, report):
    """The question the worker last asked, also when it is too new to be in the record."""
    question = report and report['question']
    if not question:
        return next(reversed(attempt['questions'].values()), None)
    key = question_id(attempt, question)
    return attempt['questions'].get(key) or dict(
        id=key, worker_id=question['id'], text=question['text'], waits_for=question.get('waits_for'), asked_at=None, answer=None,
        answered_at=None, taken=False)


def answers(run):
    """Every question of the run that was answered, oldest first, with its link to a decision."""
    return [dict(_linked(run, attempt, question), attempt=attempt['id']) for attempt in run['attempts'] for question in attempt['questions'].values()
            if question['answer'] is not None]


def show_question(run, attempt, report):
    """The question as others see it. taken means that the worker was seen to go on with the answer."""
    question = asked_now(attempt, report)
    return question and _linked(run, attempt, question)


def _linked(run, attempt, question):
    """waits_for is the open decision that the question needs, as the agent was told of it.

    A decision answers a run once. If the agent names it again after that, it asks something more, which only the
    person can answer. follows is then the decision.
    """
    decision = next((d for d in run['decisions'] if d['id'] == question['waits_for']), None)
    earlier = []
    for a in run['attempts']:
        for q in a['questions'].values():
            if a is attempt and q['id'] == question['id']:
                break
            if q['waits_for'] == question['waits_for'] and q['answer'] is not None and (a is attempt or q['taken']):
                earlier.append(q)
        if a is attempt:
            break
    return dict(question, waits_for=None if earlier else decision, follows=decision if earlier else None)


def taken(attempt, report):
    """The answered questions that this report shows to be behind the worker: it works on, asks something else, or succeeded."""
    if report['state'] == 'alive':
        asks = report['question'] and question_id(attempt, report['question'])
    elif report['state'] == 'ended' and report['result'] and report['result']['outcome'] == 'succeeded':
        asks = None
    else:
        return []
    return [q['id'] for q in attempt['questions'].values() if q['answer'] is not None and not q['taken'] and q['id'] != asks]


def never_started(attempt):
    return bool(attempt['ended']) and attempt['ended']['outcome'] == 'never_started'


def resumable(run):
    """The attempt whose session can be continued: the newest one that has a session. An attempt that never started changes nothing."""
    for attempt in reversed(run['attempts']):
        if not attempt['ended']:
            return None
        if not never_started(attempt) and (attempt['ended']['session'] or attempt['ended']['ignored']):
            return None if attempt['ended']['ignored'] else attempt
    return None


def ending(run, attempt, report):
    """The payload that records how an attempt ended, and whether its result counts for the run."""
    result = report['result']
    if not report['started']:
        outcome = 'never_started'
    elif result is not None:
        outcome = result['outcome']
    else:
        outcome = 'died'
    ignored, wanted = None, run['subject']['revision']
    if run['closed'] or attempt['set_aside_at'] or attempt is not run['attempts'][-1]:
        ignored = 'This attempt had already been set aside.'
    elif outcome == 'succeeded' and wanted is not None and result['revision'] != wanted:
        ignored = ('The worker did not say which revision it worked from.' if result['revision'] is None else
                   'The worker reported success for revision ' + result['revision'] + ', but this run is for ' + wanted + '.')
    return dict(attempt=attempt['id'], outcome=outcome, summary=result['summary'] if result else report['detail'],
                revision=result['revision'] if result else None, session=report['session'], ignored=ignored,
                **(dict(document=result['document']) if result and run['wants_document'] and result.get('document') else {}))


def assess(run, report, now, lost_after, start_within, contact=None):
    """The run's status, a factual detail and the last sign of life.

    report is None when only the record is known. contact is when the worker's
    machine last answered, which says nothing about whether the work progresses.
    Every time here is this machine's: another machine's clock may be wrong.
    Silence is never proof that a worker ended, only a reason to look.
    """
    def answer(status, detail=None):
        return dict(status=status, detail=detail)

    if run['closed']:
        return answer('succeeded' if run['closed']['outcome'] == 'done' else 'stopped', run['closed']['note'])
    attempt = run['attempts'][-1]
    end = attempt['ended']
    if end:
        if end['ignored']:
            return answer('failed', end['ignored'] + ' The result was not used.')
        if end['outcome'] == 'never_started':
            nothing = ('The agent never started, so nothing was done.' if all(map(never_started, run['attempts'])) else
                       'This attempt never started. An earlier one may have done part of the work.')
            return answer('stopped' if attempt['stop_requested_at'] else 'failed', join(end['summary'], nothing))
        if end['outcome'] == 'died':
            unfinished = 'The work may be partly done.'
            if attempt['stop_requested_at']:
                return answer('stopped', join(end['summary'], 'It ended without a report after it was asked to stop.', unfinished))
            return answer('lost', join(end['summary'], 'The agent ended without a result.', unfinished))
        return answer(end['outcome'], end['summary'])

    question = asked_now(attempt, report)
    starting = attempt['began_at'] is None and now - parse_time(attempt['started_at']) <= start_within
    if report is None:
        if starting:
            return answer('queued')
        if attempt['quiet']:
            return answer('lost', 'The agent was not responding when it was last checked.')
        return answer('waiting_for_person' if question and question['answer'] is None else 'running',
                      'This is the last recorded state. The worker has not been checked since.')
    seen = report['heartbeat']
    last = parse_time(seen or attempt['started_at'])
    # What was heard at the last contact. Since then it may have gone on: only a lost contact can be said to be missing.
    silent = contact is not None and contact - last > lost_after
    if report['state'] == 'starting':
        return answer('queued') if starting else answer('lost', 'Nothing confirms that the agent started.')
    # A check that hangs brings no report at all, so an old "alive" is worth no more than "unreachable".
    if contact is None or now - contact > lost_after:
        return answer('queued') if starting else answer(
            'lost', 'The agent cannot be reached, and nothing confirms that it ended.')
    if report['state'] == 'unreachable':
        return answer('running', 'The machine did not answer the last check. Trying again.')
    if seen and silent:
        return answer('lost', 'The agent stopped responding, but it has not ended.')
    if attempt['stop_requested_at']:
        return answer('running', 'Asked to stop. It has not stopped yet.')
    if report['question'] and question['answer'] is None:
        return answer('waiting_for_person')
    if not seen:
        return answer('running', join(report['detail'],
                                      'It reports no sign of progress, so a stuck agent looks the same as a working one.'))
    return answer('running', report['detail'])


def join(*parts):
    return ' '.join(p if p.endswith(('.', '?', '!')) else p + '.' for p in parts if p)


def allowed(run, status, can, now, kill_after, elsewhere=None):
    """The actions a person may take now. needs_check means they must first say what they found, and why gives the reason.

    can is None if the worker left the configuration. elsewhere names the
    machine where the session to resume is open right now.
    """
    if run['closed'] or status == 'succeeded':
        return {}
    attempt, actions = run['attempts'][-1], {}
    end, close = attempt['ended'], {'close': {}} if status in ('lost', 'failed') else {}
    if can is None:
        return close
    if status == 'waiting_for_person' and 'answer' in can:
        actions['answer'] = {}
    if not end:
        if 'stop' in can and not attempt['stop_requested_at']:
            actions['stop'] = {}
        # Time to wrap up comes first.
        if 'force_stop' in can and attempt['stop_requested_at'] and now - parse_time(attempt['stop_requested_at']) >= kill_after:
            actions['force_stop'] = {}
    # Every attempt that did something matters, not only the newest. A note still holds while nothing has begun since.
    checked = run['repeatable'] or (end and carried_note(run))
    source = resumable(run)
    if source and 'resume' in can:
        # A worker that ended by reporting knows what it did. One that vanished may have been halfway through something.
        # Nor does a session know what a later attempt did.
        later = not all(map(never_started, run['attempts'][source['number']:]))
        unknown = source['ended']['outcome'] == 'died' or later
        actions['resume'] = dict(needs_check=bool(unknown and not checked or elsewhere))
        if elsewhere:
            actions['resume']['why'] = ('This session is open on ' + elsewhere + '. Close it there first, '
                                        'because two agents in one session can undo each other. Then say what it did.')
    if end or (status == 'lost' and run['repeatable']):
        actions['start_again'] = dict(needs_check=not checked and not all(map(never_started, run['attempts'])))
    return dict(actions, **close)


def carried_note(run):
    """What the person found before an attempt that then never started. It is still true, and the next attempt needs it."""
    attempt = run['attempts'][-1]
    return attempt['note'] if never_started(attempt) else None


def why_not(run, action, status, can):
    """Why an action is refused, in words the person can act on."""
    if run['closed']:
        return 'This run is closed. Start a new one instead.'
    if status == 'succeeded':
        return 'This run already succeeded.'
    if can is None:
        return 'Its worker is no longer in the configuration, so the run can only be closed.'
    if action in ('start_again', 'resume') and not run['attempts'][-1]['ended']:
        return ('The current attempt has not been confirmed as ended, so starting another could do the work twice. '
                'Stop it first, or close the run.')
    if action == 'force_stop' and 'force_stop' in can and not run['attempts'][-1]['ended']:
        return 'Ask it to stop first, and give it a few seconds.'
    if action == 'stop' and run['attempts'][-1]['stop_requested_at'] and not run['attempts'][-1]['ended']:
        return 'It was already asked to stop.'
    return 'That is not possible while the run is ' + status.replace('_', ' ') + '.'


def seconds(value):
    return timedelta(seconds=value)
