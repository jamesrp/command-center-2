"""What a goal is and what has happened to it, rebuilt from its events.

Every change is an event in the stream goal:<id>. Nothing else is remembered,
so a restart, a sleeping laptop or a second process always sees the same state.
"""
import contracts
from contracts import ContractError, digest, identifier, text

KIND = 'pull_request_stack'     # Keep pull requests moving until they have merged.
BUILD = 'build'                 # Carry out a list of steps that the person approved.
LONGEST_LIST, LONGEST_TASK = 30, 1500
ACTIONS = ('fix_merge', 'restack', 'fix_conflicts', 'fix_checks', 'address_feedback')
# elsewhere: something outside this app does it, so neither an agent nor the person needs to.
PERMISSIONS = ('allow', 'ask', 'never', 'elsewhere')
DEFAULT_GUARDRAILS = dict({a: 'allow' for a in ACTIONS}, push_to_approved='allow', attempts=2, runs_per_day=12)
# Results of a step that no agent worked on: the start was refused, was not needed any more, or no agent came of it.
NOT_RUN = ('not_started', 'not_needed', 'never_began')
LIMITS = dict(attempts=(1, 5), runs_per_day=(1, 100))
SPEC_FIELDS = {'request_id', 'project', 'title', 'stack', 'workstream', 'pull_requests', 'guardrails', 'worker', 'note',
               'tasks'}


def _need(condition, message):
    if not condition:
        raise ContractError(message)


def guardrails(value, base=None, kind=KIND):
    """What the goal's agents may do without asking. Missing settings keep their current or default value."""
    value = {} if value is None else value
    _need(isinstance(value, dict), 'guardrails: object required')
    if kind == BUILD:   # The list itself says what may be done, and how much.
        _need(not set(value) - {'attempts'}, 'guardrails: for a list of steps, only attempts can be set')
        return dict(attempts=guardrails(value, dict(DEFAULT_GUARDRAILS, **(base or {})))['attempts'])
    unknown = sorted(set(value) - set(DEFAULT_GUARDRAILS))
    _need(not unknown, 'guardrails: unknown ' + ', '.join(unknown))
    result = dict(base or DEFAULT_GUARDRAILS, **value)
    for name in ACTIONS:
        _need(result[name] in PERMISSIONS, 'guardrails.' + name + ': one of ' + ', '.join(PERMISSIONS))
    _need(result['push_to_approved'] in ('allow', 'ask'), 'guardrails.push_to_approved: allow or ask')
    for name, (low, high) in LIMITS.items():
        _need(type(result[name]) is int and low <= result[name] <= high,
              'guardrails.' + name + ': whole number from ' + str(low) + ' to ' + str(high))
    return result


def tasks(value):
    """The steps that a goal is to carry out, each on one line."""
    _need(isinstance(value, list) and 1 <= len(value) <= LONGEST_LIST, 'goal.tasks: list 1 to ' + str(LONGEST_LIST) + ' steps')
    rows = [' '.join(text(row, 'goal.tasks').split()) for row in value]
    _need(all(len(row) <= LONGEST_TASK for row in rows), 'goal.tasks: up to ' + str(LONGEST_TASK) + ' characters for one step. Put the rest in the note')
    return rows


def specification(value, defaults=None):
    """Check a request for a new goal and fill in the defaults."""
    _need(isinstance(value, dict), 'goal: object required')
    unknown = sorted(str(k) for k in set(value) - SPEC_FIELDS)
    _need(not unknown, 'goal: unknown ' + ', '.join(unknown))
    about = contracts.subject({k: value.get(k) for k in ('project', 'workstream', 'stack')})
    pulls, listed = value.get('pull_requests'), value.get('tasks')
    if listed is not None:
        _need(pulls is None, 'goal: give steps or pull requests, not both')
    if pulls is not None:
        _need(isinstance(pulls, list) and pulls, 'goal.pull_requests: list the pull requests from the bottom up')
        for row in pulls:
            _need(isinstance(row, dict) and set(row) == {'source', 'external_id'}, 'goal.pull_requests: source and external_id required')
            identifier(row['source'], 'goal.pull_requests.source')
            text(row['external_id'], 'goal.pull_requests.external_id')
        _need(len({(r['source'], r['external_id']) for r in pulls}) == len(pulls), 'goal.pull_requests: listed twice')
    _need(pulls is not None or listed is not None or about['stack'] is not None, 'goal: name a stack or list its pull requests')
    kind = KIND if listed is None else BUILD
    return dict({} if listed is None else dict(tasks=tasks(listed)), kind=kind, title=text(value.get('title'), 'goal.title'), subject=about,
                pull_requests=pulls, guardrails=guardrails(value.get('guardrails'), defaults, kind),
                worker=None if value.get('worker') is None else identifier(value['worker'], 'goal.worker'),
                note=None if value.get('note') in (None, '') else text(value['note'], 'goal.note'))


def stream(goal_id):
    return 'goal:' + goal_id


def goal_id(request_id):
    return 'goal-' + digest(['goal', request_id])[:16]


def fold(events):
    """The state after these events, oldest first, or None if the goal was never created."""
    state = None
    for event in events:
        kind, data = event['kind'], event['payload']
        if kind == 'goal.created':
            state = dict(dict(rule=None, tasks=None), **data['goal'], id=data['id'], created_at=event['at'], actor=event['actor'], life='active', reason=None,
                         steps={}, answers={}, asked={}, merge_reports={}, resumed_at=None, check_requested_at=event['at'],
                         stop_agent=False, superseded=False, deliveries=[])
        elif state is None:
            continue
        if data.get('delivery'):
            state['deliveries'].append(data['delivery'])
        if kind == 'goal.changed':
            state.update(data)
        elif kind in ('goal.paused', 'goal.resumed', 'goal.stopped', 'goal.done'):
            state['life'] = dict(paused='paused', resumed='active', stopped='stopped', done='done')[kind[5:]]
            state['reason'] = data.get('reason')
            state['stop_agent'] = data.get('stop_agent', False)
            state['superseded'] = data.get('superseded', False)     # It ended because its work went away, not because the person said so.
            if kind == 'goal.resumed':
                state['resumed_at'] = state['check_requested_at'] = event['at']
        elif kind == 'goal.check_requested':
            state['check_requested_at'] = event['at']
        elif kind == 'goal.merge_failed':
            state['merge_reports'][data['key']] = dict(data, at=event['at'])
        elif kind == 'goal.asked':
            state['asked'][data['question']['id']] = event['at']
        elif kind == 'goal.answered':
            state['answers'][data['question']] = dict(choice=data['choice'], note=data.get('note'), at=event['at'], about=data['about'])
        elif kind == 'goal.step_started':
            state['steps'][data['step']['id']] = dict(data['step'], started_at=event['at'], run=None, ended_at=None, result=None,
                                                      summary=None, outcome=None, checked_at=None, ends=0)
        elif kind == 'goal.step_launched':
            state['steps'][data['step']]['run'] = data['run']
        elif kind == 'goal.step_ended':
            step = state['steps'][data['step']]     # It can end again, if the person resumed its agent.
            step.update(ended_at=event['at'], result=data['result'], summary=data.get('summary'), outcome=None, checked_at=None, ends=step['ends'] + 1)
        elif kind == 'goal.step_checked':
            state['steps'][data['step']].update(outcome=data['outcome'], checked_at=event['at'])
        state['last_seq'], state['changed_at'] = event['seq'], event['at']
    return state


def steps(state):
    return list(state['steps'].values())    # In the order they started.
