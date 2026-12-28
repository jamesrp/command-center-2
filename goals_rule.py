"""The standing rule for failed merges: the person's own pull requests outside goals get an agent too.

Each one becomes a goal of its own that may only fix the failed merge. So everything that
holds for goals holds here: nothing starts twice, the facts are the judge, and what is not
trivial comes back to the person. See docs/GOALS.md.
"""
import sys
import traceback
from datetime import timedelta
import contracts
import goals_state as states
from clock import parse_time
from goals_stack import FRESH, Stack, key_of, plain, problems, short
from web import HttpError

NAME = 'failed_merge'       # The state's `rule`, for a goal that this rule made.
LEFT = 'No agent tries to fix it first, because '
RECENT = timedelta(days=1)  # An older failure may be one that the person has long dealt with.
NOT_SET_UP = LEFT + 'no worker is set up to push to {}. The section “Failed merges outside goals” in docs/GOALS.md says how to do that.'


def settings(value, runs):
    """repository -> the worker that may push to it."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('goals.failed_merges: an object of repositories, such as {"owner/name": "worker"}, required')
    workers = [w.name for w in runs.workers.values() if w.starts] if runs else []
    for repository, worker in value.items():
        if repository.count('/') != 1 or not all(repository.split('/')):
            raise ValueError('goals.failed_merges: ' + repository + ' must have the form owner/name')
        if worker not in workers:
            raise ValueError('goals.failed_merges.' + repository + ': one of these workers required: ' + ', '.join(workers))
    return dict(value)


def explainer(app):
    """A function that says why no agent tries first to fix this pull request's failed merge, or None if one does.

    For the inbox. It must not lose a card because of trouble here.
    """
    if app.clock.mode != 'real' and not getattr(app.goals, 'live', False):
        return lambda o: None       # A replay starts nothing, so there is nothing to explain.
    looks = []

    def why(o):
        if app.goals is None:
            return NOT_SET_UP.format(repository(o))
        try:
            looks[:] = looks or [app.goals.look()]
            return app.goals.rule.decide(o, looks[0])[1]
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return None
    return why


def from_card(pull_requests, run, kinds=('fix', 'merge', 'review')):
    """The pull request that this run was started for from a card about it, or None."""
    return next((o for o in pull_requests if run['card_id'] and o['kind'] == 'pull_request' and any(
        run['card_id'] == contracts.card_id(kind, about, ':'.join([o['source'], o['external_id'], kind]))
        for kind in kinds for about in (o['subject'], run['subject']))), None)    # It may have moved to another code stack since.


def repository(o):
    return o['external_id'].rpartition('#')[0]


class FailedMerges:
    def __init__(self, goals, workers):
        self.goals, self.workers = goals, workers

    @property
    def on(self):
        return self.goals.defaults['fix_merge'] in ('allow', 'ask')

    def begin(self):
        """Make a goal for each failed merge that has none."""
        if not self.on or not self.workers:
            return
        world = self.goals.look()
        for project in self.goals.app.projects:
            failed = {o['facts']['pull_request'] for o in world.observations(project)
                      if o['kind'] == 'merge_attempt' and o['facts']['status'] == 'failed'}
            for o in world.observations(project) if failed else ():
                if o['kind'] == 'pull_request' and o['external_id'] in failed and self.decide(o, world)[0]:
                    try:
                        self._create(o, world)
                    except HttpError:       # Someone set a goal for it at this moment. The next round looks again.
                        pass
                    world = self.goals.look()

    def watched(self, world):
        """The pull requests outside goals that may merge soon, or fail to, where an agent may fix that."""
        found = []
        for project in self.goals.app.projects if self.on and self.workers else ():
            taken = {k for s in world.states.values() if s['life'] in ('active', 'paused') for k in world.covered(s)}
            ours = {key_of(o): o for o in world.observations(project) if o['kind'] == 'pull_request' and o['facts']['state'] == 'open'
                    and repository(o) in self.workers and key_of(o) not in taken and self.goals.app.is_actor(o['facts']['author'])}
            # Without branches, those of one list would count as built on each other.
            lists = [[o for o in ours.values() if o['facts'].get('branch')]] + [[o] for o in ours.values() if not o['facts'].get('branch')]
            for rows in filter(None, lists):
                stack = self._stack(dict(self._goal(rows[0]), pull_requests=[
                    dict(source=o['source'], external_id=o['external_id']) for o in rows]), world)
                found += [ours[k]['external_id'] for k in stack.lowest() if k in ours and (stack.merging(k) or stack.may_be_next(k))]
        return sorted(set(found))

    def decide(self, o, world):
        """(whether to make a goal for it now, why the person must look at it instead)."""
        f, key, now = o['facts'], key_of(o), self.goals.clock.now()
        if not self.on or f['state'] != 'open' or not self.goals.app.is_actor(f['author']):
            return False, None
        covering = [s for s in world.states.values() if key in world.covered(s)]
        active = next((s for s in covering if s['life'] in ('active', 'paused')), None)
        if active:
            return False, self._held_up(active, world)
        stack = self._stack(self._goal(o), world)
        failed = stack.failure(key)
        if failed is None or failed['status'] != 'failed' or failed['head'] != f['head']:
            return False, None
        about = dict(key=key, head=f['head'], action='fix_merge')
        if any(a['choice'] == 'leave' and a['about'] == about for a in world.said):
            return False, LEFT + 'you said that you would handle it.'
        tried = stack.tries(key, 'fix_merge')
        if tried:
            return False, 'An agent has already tried to fix this, so no other one starts by itself.' + (
                ' It said: ' + plain(tried[-1]['summary'], 500) if tried[-1]['summary'] else '')
        if any(s['life'] == 'stopped' and not s['superseded'] and (s['rule'] or s['changed_at'] >= failed['at']) for s in covering):
            return False, LEFT + 'you stopped a goal that covered it.'
        if failed['cause'] == 'conflict' or f['mergeable'] is False:
            return False, LEFT + 'it has a merge conflict.'
        if repository(o) not in self.workers:
            return False, NOT_SET_UP.format(repository(o))
        if failed['cause'] == 'other' and not stack.approvals(key):
            return False, LEFT + 'nobody has approved it, and that may be all it lacks.'
        if [a for a, _ in problems(stack, key)] != ['fix_merge'] or f['unresolved_threads'] or f['checks'] == 'failing':
            return False, LEFT + 'it has other problems too.'
        if not failed['head_known']:
            return False, LEFT + 'nothing says which commit failed to merge.'
        if now - parse_time(failed['at']) > RECENT:
            return False, LEFT + 'the merge failed more than a day ago.'
        limit = self.goals.defaults['runs_per_day']
        if sum(now - parse_time(s['created_at']) < timedelta(days=1) for s in world.states.values() if s['rule']) >= limit:
            return False, LEFT + str(limit) + ' failed merges got one in the last 24 hours, which is the limit.'
        others = (p for p in world.observations(o['subject']['project']) if p['source'] == o['source'] and p['kind'] == 'pull_request')
        if f['mergeable'] is None and any(p['facts']['mergeable'] is not None for p in (*others, *stack.history(o))):
            return False, None      # The source is still working out whether it has conflicts.
        if stack.unsettled(key) or stack.merging(key) or stack.missing or self._has_agent(o, world):
            return False, None
        seen = max(parse_time(x['observed_at']) for x in (o, stack.attempts[o['external_id']]))
        return now - seen <= FRESH, None    # Older facts are read again first, for example after the app was closed.

    def over(self, state, world):
        """Why a goal of this rule has nothing left to do although it did not finish, or None."""
        if any(s['life'] in ('active', 'paused') and not s['rule'] and world.covered(state) & world.covered(s) for s in world.states.values()):
            return 'Another goal covers it now.'
        keys = {key_of(p) for p in state['pull_requests']}
        if any(key_of(o) in keys and o['kind'] == 'pull_request' and o['facts']['state'] == 'closed'
               for o in world.observations(state['subject']['project'])):
            return 'The pull request was closed.'
        return None

    def view(self):
        return dict(on=self.on, repositories=sorted(self.workers))

    def _stack(self, goal, world):
        return Stack(dict(goal, id='', answers={}, steps={}, merge_reports={}), world.observations(goal['project']), self.goals.history(),
                     self.goals.app.is_actor, self.goals.clock.now(), self.goals.store.refreshes(), world.every, world.said)

    def _goal(self, o):
        about, defaults = o['subject'], self.goals.defaults
        limits = {a: 'elsewhere' if defaults[a] == 'elsewhere' else 'never' for a in states.ACTIONS if a != 'fix_merge'}
        return dict(project=about['project'], workstream=about['workstream'], stack=about['stack'], subject=about,
                    title='Fix the failed merge of ' + short(o['external_id']) + ' “' + plain(o['facts']['title'], 80) + '”',
                    pull_requests=[dict(source=o['source'], external_id=o['external_id'])], guardrails=dict(defaults, **limits),
                    worker=self.workers.get(repository(o)))

    def _create(self, o, world):
        request = {k: v for k, v in self._goal(o).items() if k != 'subject'}
        count = sum(s['rule'] == NAME and key_of(s['pull_requests'][0]) == key_of(o) for s in world.states.values())
        # Two processes that see the same failure name the same goal, so only one comes to be.
        self.goals.create(dict(request, request_id=' '.join([NAME, o['subject']['project'], key_of(o), str(count)])), actor='goal', rule=NAME)

    def _held_up(self, state, world):
        """Why a goal of this rule has not sent its agent for a long time, or None."""
        shown = self.goals.plan(state, world) if state['rule'] and state['life'] == 'active' else None
        held = shown and shown['status'] == 'waiting' and shown['run'] is None and not shown['handles']
        return 'An agent has not started yet. ' + shown['detail'] if held else None

    @staticmethod
    def _has_agent(o, world):
        """Whether the person has started an agent from its Fix card."""
        return any(from_card([o], r, ['fix']) and r['status'] in ('queued', 'running', 'waiting_for_person', 'lost') for r in world.runs.values())
