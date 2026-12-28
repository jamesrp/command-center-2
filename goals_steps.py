"""Decides the next step for a goal that carries out a list of steps, which the person approved once.

Agents do them one after the other. Whether a step is done is for its agent to say, because no source can.
Nothing here reads the clock, the store or the network, or changes anything. See docs/GOALS.md.
"""
import goals_stack
from clock import parse_time
from contracts import digest
from goals_stack import LAUNCH, NEVER_BEGAN, Stack, follow, give_way, held_question, is_live, names, plain, question, too_soon
from goals_state import NOT_RUN, steps

ACTION = 'build'


def lead(number):
    return 'task:' + str(number)


def tries(state, number):
    """The steps whose agent worked on this task, or may have."""
    return [s for s in steps(state) if s['lead'] == lead(number) and s['result'] not in NOT_RUN]


def settled(state, number):
    """done, skipped or None."""
    if any(s['outcome'] == 'worked' for s in tries(state, number)):
        return 'done'
    return 'skipped' if any(a['choice'] == 'skip' and a['about'].get('key') == lead(number) for a in state['answers'].values()) else None


def current(state):
    """The number of the first task that is not settled, counted from 1, or None."""
    return next((n for n in range(1, len(state['tasks']) + 1) if not settled(state, n)), None)


def begun(state):
    """How many tasks from the top can no longer be changed, because an agent was given them."""
    return max((n for n in range(1, len(state['tasks']) + 1) if settled(state, n) or tries(state, n)), default=0)


def plan(state, runs, now, in_the_way=()):
    """What the goal is doing, and the single next thing to record or start, in the form that goals_stack.plan gives it.

    in_the_way are (run, what it works on, ...) for agents that did not come from this goal and may change the same code stack.
    """
    every, number = steps(state), current(state)
    # It rests on no facts about pull requests, so it asks for none and shows none.
    result = dict(status='waiting', detail='', next=None, questions=[], handles=[], facts=None, step=None, run=None, rows=[],
                  stack=Stack(dict(state, pull_requests=[]), [], None, None, now), tasks=_tasks(state, number))

    def done(**changes):
        result.update(changes)
        return result

    if state['life'] != 'active':
        working = [s for s in every if is_live(runs.get(s['id']))]
        run = runs[working[-1]['id']] if working else None
        rest = run and ('Its agent is being stopped.' if run['attempts'][-1]['stop_requested_at'] else
                        'Its agent is still working and finishes its step.')
        return done(status=state['life'], detail=' '.join(filter(None, (state['reason'], rest))), step=working[-1] if working else None, run=run)

    last = every[-1] if every else None
    if last and last['run'] is None and last['ended_at'] is None:
        run, held_up = runs.get(last['id']), now - parse_time(last['started_at']) > LAUNCH
        return done(status='working', detail='Starting an agent.', step=last, next=(
            ('launched', last['id'], run['id']) if run else ('launch', last) if not held_up else
            ('ended', last['id'], 'not_needed', 'No agent was started, because the start was held up.')))
    for step in reversed(every):
        run = runs.get(step['id'])
        found = follow(state, step, run, 'working on ' + _name(state, step))
        if found:
            if 'next' in found:
                found['next'] = ('ended', step['id'], *ending(run))
            return done(**dict(found, facts=None))
    for step in reversed(every):
        if step['outcome'] is None and step['result'] not in NOT_RUN:
            return done(status='working', detail='An agent has finished.', step=step,
                        next=('checked', step['id'], 'worked' if step['result'] == 'succeeded' else 'not_done'))
        if _news(step, runs.get(step['id']), step is last):
            return done(status='working', detail='An agent has finished.', step=step, next=('ended', step['id'], *ending(runs[step['id']])))
    if number is None:
        skipped = [str(n) for n in range(1, len(state['tasks']) + 1) if settled(state, n) == 'skipped']
        reason = 'Every step is done' + (', except ' + names(skipped) + ', which you skipped' if skipped else '') + '.'
        return done(status='done', detail=reason, next=('done', reason))
    asked = held_question(state, last) or _gave_up(state, number)
    if asked:
        return done(status='needs_person', questions=[asked], detail=asked['why'])
    if in_the_way:
        found = give_way(in_the_way)
        return done(**found)
    if too_soon(state, now):
        return done(detail=NEVER_BEGAN)
    step = _step(state, number)
    return done(status='working', next=('start', step), step=step, detail=step['title'])


def _tasks(state, number):
    """The list for the page."""
    rows = []
    for n, words in enumerate(state['tasks'], 1):
        over = settled(state, n)
        rows.append(dict(number=n, text=words, state=over or ('now' if n == number and state['life'] in ('active', 'paused') else 'later'),
                         begun=n <= begun(state)))
    return rows


def _name(state, step):
    number = step['task']
    return 'step ' + str(number) + ' of ' + str(len(state['tasks'])) + ' (“' + plain(state['tasks'][number - 1], 100) + '”)'


def ending(run):
    """(result, summary) as goals_stack.ending() gives them, but for a run that the person closed, what they or the agent said about it counts."""
    said = run['attempts'][-1]['ended']
    if run['closed'] and run['closed']['outcome'] == 'done':
        return 'succeeded', run['closed']['note'] or said and said['summary']
    if run['closed'] and said and said['outcome'] == 'succeeded':
        return 'succeeded', said['summary']
    return goals_stack.ending(run)


def _news(step, run, is_last):
    """Whether the end that the goal noted is out of date."""
    if run is None or step['outcome'] == 'worked' or step['result'] in NOT_RUN:
        return False
    if is_last and run['attempts'][-1]['started_at'] > step['ended_at']:    # The person resumed it, and it has ended again.
        return True
    # The person closed its run as done, or gave it up while its machine did not answer and now it turns out that it had finished.
    return bool(run['closed']) and ending(run)[0] == 'succeeded'


def _gave_up(state, number):
    """The question to ask after several agents did not finish a task, since the person last said to try again."""
    answered = [a['at'] for a in state['answers'].values() if a['choice'] == 'try_again' and a['about'].get('key') == lead(number)]
    failed = [s for s in tries(state, number) if s['started_at'] > max(answered, default='') and s['result'] != 'stopped']
    if len(failed) < state['guardrails']['attempts']:
        return None
    last, total = failed[-1], len(state['tasks'])
    return question(
        'gave_up', 'Decide how to continue with step ' + str(number) + ' of “' + state['title'] + '”: ' + plain(state['tasks'][number - 1], 200),
        ('An agent tried' if len(failed) == 1 else str(len(failed)) + ' agents tried') + ' and did not finish it.'
        + (' The steps after it wait.' if number < total else '') + (' The last one said: ' + last['summary'] if last['summary'] else ''),
        ['try_again', 'skip', 'pause'], dict(key=lead(number), action=ACTION), last['id'], last['ended_at'])


def _step(state, number):
    before, count, about = tries(state, number), len(state['steps']) + 1, state['subject']
    notes = [a for a in state['answers'].values() if a['note'] and a['about'].get('key') == lead(number)]
    return dict(
        id='step-' + digest([state['id'], count])[:16], number=count, action=ACTION, lead=lead(number), task=number, targets=[],
        title='Step ' + str(number) + ' of ' + str(len(state['tasks'])) + ': ' + plain(state['tasks'][number - 1], 300),
        why='it is the next step that you approved', attempt=len(before) + 1, reviewers=[],
        place=[about['project'], about['stack']] if about['stack'] else None,   # Its agent may touch any pull request there.
        previous=dict(result=before[-1]['result'], summary=before[-1]['summary']) if before else None,
        note=max(notes, key=lambda a: a['at'])['note'] if notes else None)
