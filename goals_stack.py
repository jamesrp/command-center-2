"""Decides the next step for a goal that keeps a stack of pull requests moving.

Nothing here reads the clock, the store or the network, or changes anything.
The same facts and history always give the same answer. See docs/GOALS.md.
"""
from datetime import timedelta
from clock import format_time, parse_time
from contracts import digest
from goals_state import NOT_RUN, steps
from runs_state import never_started

FRESH = timedelta(minutes=10)       # An agent is started only on facts read this recently.
AFTERWARDS = timedelta(minutes=2)   # The last push of a stopped goal's agent is read this soon after it ends.
SETTLE = timedelta(minutes=1)       # A push takes a moment to show up, so "nothing changed" is not believed sooner.
RETARGET = timedelta(seconds=100)    # After a merge, a host may take a moment to move the one above to another base.
REGISTER = timedelta(minutes=15)    # How long checks or the conflict test may take to appear after a push.
CHECKS_STUCK = timedelta(hours=3)
AGAIN = timedelta(minutes=1)        # Before another start after one that no agent came of. It doubles each time.
FALSE_STARTS = 3                    # Of those in a row, before the person is asked.
LAUNCH = timedelta(minutes=1)       # A recorded step is handed over at once. One that was held up longer is decided again.
UNREADABLE = timedelta(hours=2)     # How long a goal waits for facts before it says so.
WEEK = timedelta(days=7)
# Fixes of the same problem in a week before the person is asked, although each one seemed to work.
REPEATS = dict(fix_checks=5, fix_conflicts=5, address_feedback=6, restack=20)
TRUNKS = ('main', 'master', 'trunk', 'develop')     # Nothing is stacked on a pull request from one of these.
DAY = timedelta(days=1)
MOST_WATCHED = 5                    # For one goal.
LARGEST_STEP = 20                   # Pull requests that one agent restacks. The rest follow in the next step.
CHOICES = dict(
    allow='Go ahead', leave='I’ll handle it', try_again='Try again', carry_on='Carry on', skip='Skip this step', pause='Pause the goal',
    drop='Leave it out', stop='Stop the goal', keep_waiting='Keep waiting', noted='I’ve asked for it',
    gone='It has stopped', answered='It’s answered', address='Start an agent')


def key_of(item):
    return item['source'] + ' ' + item['external_id']


def short(external_id):
    """'#41' for owner/name#41."""
    _, mark, number = external_id.rpartition('#')
    return mark + number if mark else external_id


def names(items):
    items = list(items)
    return items[0] if len(items) == 1 else ', '.join(items[:-1]) + ' and ' + items[-1] if items else ''


def is_live(run):
    """Whether an agent of this run may still change something.

    Only proof that every attempt ended rules that out. A person who closes a silent run says that they are done with it,
    not that its agent stopped.
    """
    return run is not None and any(a['ended'] is None for a in run['attempts'])


def ending(run):
    """(result, what the agent said, or why there is nothing) of a run that works no more. A person who closes one may leave a note, which is neither."""
    result = 'closed' if is_live(run) else 'died' if run['status'] == 'lost' else 'never_began' if (
        run['status'] == 'failed' and all(map(never_started, run['attempts']))) else run['status']
    return result, (run.get('result') or {}).get('summary') or (None if run['closed'] else run.get('detail'))


def is_open(run):
    """Whether this run is still expected to end by itself."""
    return not run['closed'] and run['attempts'][-1]['ended'] is None


def said_gone(state, run):
    """Whether the person has said that the agent of this run stopped, although nothing shows it."""
    return any(a['choice'] == 'gone' and a['about'].get('attempt') == run['attempts'][-1]['id'] for a in state['answers'].values())


def plain(value, longest=60):
    """Reported text on one line, shortened, so that it cannot look like something else."""
    line = ' '.join(''.join(c if c.isprintable() else ' ' for c in value).split())
    return line if len(line) <= longest else line[:longest - 1] + '…'


def quoted(values):
    """Reported names after a statement, such as ' (“build” and “lint”)'."""
    return ' (' + names('“' + plain(v).replace('“', '').replace('”', '') + '”' for v in values[:5]) + ')' if values else ''


def members(state, observations, is_actor):
    """(observations of pull requests by key, the keys the goal covers, the listed ones that no source has read)."""
    dropped = {a['about']['key'] for a in state['answers'].values() if a['choice'] == 'drop'}
    found = {key_of(o): o for o in observations if o['kind'] == 'pull_request'}
    if state['pull_requests'] is None:
        return found, [k for k, o in found.items() if k not in dropped and _belongs(state, o, is_actor)], []
    keys = [key_of(p) for p in state['pull_requests']]
    return (found, [k for k in keys if k in found and k not in dropped],
            [p for p in state['pull_requests'] if key_of(p) not in found and key_of(p) not in dropped])


def covered(state, observations, is_actor):
    """The pull requests that agents of this goal may work on."""
    found, listed, unread = members(state, observations, is_actor)
    return {k for k in listed if found[k]['facts']['state'] == 'open'} | {key_of(p) for p in unread}


def _belongs(state, o, is_actor):
    about, wanted = o['subject'], state['subject']
    if (about['project'], about['stack']) != (wanted['project'], wanted['stack']):
        return False
    if wanted['workstream'] and about['workstream'] != wanted['workstream']:
        return False
    # Work that ended before the goal began is not part of it.
    return is_actor(o['facts']['author']) and (o['facts']['state'] == 'open' or o['since'] > state['created_at'])


class Stack:
    """The goal's pull requests from the bottom up, and what is wrong with each."""

    def __init__(self, state, observations, history, is_actor, now, reads=None, every=None, said=None):
        self.every = steps(state) if every is None else every    # Also the steps of other goals, in the order they started.
        self.said = [dict(a, id=i) for i, a in state['answers'].items()] if said is None else said     # Also the answers to them.
        self.state, self.history, self.is_actor, self.now = state, history, is_actor, now
        found, self.listed, self.unread = members(state, observations, is_actor)
        self.found = found
        self._made = {}
        self.held = {}          # Pull requests that agents must not push to now -> why.
        self.stages = {}        # Pull requests with a problem -> the stage that the page colors.
        self.branches = {}
        for key, o in found.items():
            if o['facts'].get('branch'):
                self.branches.setdefault((o['source'], o['external_id'].rpartition('#')[0], o['facts']['branch']), []).append(key)
        self.attempts = {}      # The latest attempt to merge each pull request, whoever reported it.
        for o in observations:
            if o['kind'] == 'merge_attempt':
                name, earlier = o['facts']['pull_request'], self.attempts.get(o['facts']['pull_request'])
                if earlier is None or _began(o) > _began(earlier):
                    self.attempts[name] = o
        self.parents, self.moved = {}, {}
        for key in self.listed:
            if found[key]['facts']['state'] == 'open':
                self.parents[key], self.moved[key] = self._parent(key)
        self.order = self._in_order()
        # Open ones that later reads of their source no longer mention.
        self.missing = [k for k in self.order if self._read_since(reads or {}, found[k]) > FRESH]

    def _read_since(self, reads, o):
        last = (reads.get(o['source']) or {}).get('last_success_at')
        return parse_time(last) - parse_time(o['observed_at']) if last else timedelta(0)

    def _beneath(self, key):
        """Every pull request whose branch is the base of this one."""
        o = self.found[key]
        if o['facts']['base'] in TRUNKS:
            return []
        base = (o['source'], o['external_id'].rpartition('#')[0], o['facts']['base'])
        return [k for k in self.branches.get(base, ()) if k != key]

    def _parent(self, key):
        """(the open pull request this one builds on, whether it still holds commits of one that has merged)."""
        o = self.found[key]
        # Someone else's work is not part of the stack, even if this one is built on it.
        below = [k for k in self._beneath(key) if k in self.listed or self.facts(k)['author'] == o['facts']['author']]
        open_below = [k for k in below if self.found[k]['facts']['state'] == 'open']
        if open_below:
            return open_below[0], False
        if any(self.found[k]['facts']['state'] == 'merged' for k in below):
            return None, True
        earlier = self._listed_below(key)
        if o['facts'].get('branch') is None and earlier:
            if self.found[earlier]['facts']['state'] == 'open':
                return earlier, False
        if o['facts']['behind_base']:
            # GitHub moves a pull request to the main branch when the one below it merges. Until its own branch
            # is updated too, it may still hold an old copy of those commits. Approved work that merges cleanly is left
            # alone, because a push could cost it the approval.
            before = next((h for h in self.history(o) if h['facts']['base'] != o['facts']['base']), None)
            if before is not None and before['facts']['head'] == o['facts']['head']:
                return None, not self._already_in_base(o, before) and not (self.approvals(key) and o['facts']['mergeable'])
        return None, False

    def _already_in_base(self, o, before):
        """Whether the pull request below was merged with its own commits, so this branch needs no change."""
        below = self.branches.get((o['source'], o['external_id'].rpartition('#')[0], before['facts']['base']), ())
        return any(self.found[k]['facts']['head'] == o['facts']['base_revision'] for k in below)

    def _listed_below(self, key):
        """The one listed just before, for a source that does not report branches."""
        if self.state['pull_requests'] is None:
            return None
        place = self.listed.index(key)
        return next((k for k in reversed(self.listed[:place]) if self.found[k]['facts']['state'] != 'closed'), None)

    def _in_order(self):
        def number(key):
            text = key.rpartition('#')[2]
            return (0, int(text), key) if text.isdecimal() else (1, 0, key)
        open_keys = [k for k in self.listed if k in self.parents]
        roots = [k for k in open_keys if self.parents[k] not in self.parents]
        if self.state['pull_requests'] is None:
            roots.sort(key=number)
        order = []
        waiting = list(reversed(roots))
        while waiting:
            key = waiting.pop()
            if key in order:
                continue
            order.append(key)
            waiting += sorted((k for k in open_keys if self.parents[k] == key), key=number, reverse=True)
        return order + [k for k in open_keys if k not in order]     # Two that name each other as their base.

    def facts(self, key):
        return self.found[key]['facts']

    def label(self, key):
        return self.number(key) + ' “' + plain(self.facts(key)['title'], 80) + '”'

    def number(self, key):
        return plain(short(self.found[key]['external_id']))

    def mine(self, key):
        return self.is_actor(self.facts(key)['author'])

    def approvals(self, key):
        return [r['person'] for r in self.facts(key)['reviewers'] or () if r['state'] == 'approved']

    def below(self, key):
        """Every open pull request underneath, nearest first."""
        result, key = [], self.parents.get(key)
        while key in self.parents and key not in result:
            result.append(key)
            key = self.parents[key]
        return result

    def above(self, key):
        """This one and everything built on it, stopping at someone else's branch and at one that is left alone for now."""
        result = [key]
        for k in self.order:
            if k not in result and self.parents[k] in result and self.mine(k) and k not in self.held:
                result.append(k)
        return result

    def made(self, key):
        """The commits before the current one that agents of goals replaced, newest first, each with its step.

        A step may push more than once. It ends at the first commit that came from somewhere else.
        """
        if key not in self._made:
            commits = []        # (commit, when it was first seen), newest first
            for h in self.history(self.found[key]):
                if commits and commits[-1][0] == h['facts']['head']:
                    commits.pop()
                commits.append((h['facts']['head'], h['since']))
            mine = [(s, t['head']) for s in self.every for t in s['targets'] if t['key'] == key and t['head']]
            chain, place = [], 0
            while place is not None:
                place, step = self._pushed_by(commits, place, mine)
                chain += [(step, commit) for commit, _ in commits[len(chain) + 1:(place or 0) + 1]]
            self._made[key] = chain
        return self._made[key]

    def _pushed_by(self, commits, place, mine):
        """(where the step began that led to this commit, the step), or (None, None) if no step did."""
        for step, start in reversed(mine):
            for i in range(place, len(commits) - 1):
                if not step['started_at'] <= commits[i][1] <= (self._judged(step) or commits[i][1]):
                    break
                if commits[i + 1][0] == start:
                    return i + 1, step
        return None, None

    def _judged(self, step):
        """Until when a new commit counts as this step's, or None while it may still push."""
        if step['checked_at'] or step['ended_at'] is None or step['id'] in self.state['steps']:
            return step['checked_at']
        return format_time(parse_time(step['ended_at']) + AFTERWARDS)   # Its goal was stopped, so nobody judged it.

    def replaced(self, key):
        """Those steps, without any that this goal has yet to judge or that still go on."""
        return [step for step, _ in self.made(key) if (step['outcome'] if step['id'] in self.state['steps'] else step['ended_at'])]

    def tries(self, key, action):
        """The steps for this problem that are over, since the person last said to try again.

        A failed merge gets one agent, so there the steps of every goal count: another goal does not make it a new problem.
        """
        again = max((a['at'] for a in self.said
                     if a['choice'] == 'try_again' and (a['about'].get('key'), a['about'].get('action')) == (key, action)), default='')
        same, own = [s for s in self.every if (s['lead'], s['action']) == (key, action) and s['started_at'] > again], self.state['steps']
        if action != 'fix_merge':
            return [s for s in same if s['id'] in own and s['outcome'] not in (None, 'moot')]
        return [s for s in same if s['result'] not in NOT_RUN and (s['outcome'] if s['id'] in own else s['ended_at'])]

    def failed_attempts(self, key, action):
        """Steps in a row that did not solve this problem, since it was last solved or the person said to try again."""
        count = 0
        for step in self.tries(key, action):
            # A merge that fails again after a fix is not a new problem.
            count = 0 if step['outcome'] == 'worked' and action != 'fix_merge' else count + 1
        return count

    def unread_push(self, key):
        """Whether an agent of another goal ended so recently that its last push may not have been read."""
        seen = parse_time(self.found[key]['observed_at'])
        return any(s['ended_at'] and s['result'] not in NOT_RUN and s['id'] not in self.state['steps'] and seen - parse_time(s['ended_at']) < SETTLE
                   for s in self.every if any(t['key'] == key for t in s['targets']) or s.get('place') == _place_of(self.found[key]))

    # Merging

    def merging(self, key):
        """Whether a merge is being attempted now. Nothing may be pushed to it meanwhile."""
        o = self.attempts.get(self.found[key]['external_id'])
        return o is not None and o['facts']['status'] in ('running', 'merged') and self.facts(key)['state'] == 'open' and (
            o['facts']['head'] in (None, self.facts(key)['head']))

    def failure(self, key):
        """The latest failed attempt to merge this, from a source or from the person, or None."""
        o, told = self.attempts.get(self.found[key]['external_id']), self.state['merge_reports'].get(key)
        if o is not None and (told is None or (o['facts']['finished_at'] or _began(o)) > told['at']):
            f = o['facts']
            if f['status'] not in ('failed', 'ended'):
                return None
            at = f['finished_at'] or _began(o)
            return dict(id=f['attempt'], at=at, head=f['head'] or self._head_at(key, at), head_known=bool(f['head']), status=f['status'],
                        reason=f['reason'], cause=f['cause'],
                        failing_checks=f['failing_checks'], base_revision=f['base_revision'], link=o['link'])
        if told is not None:
            return dict(id=told['id'], at=told['at'], head=told['head'], head_known=True, reason=told['detail'], status='failed', cause=None, failing_checks=None,
                        base_revision=None, link=None)
        return None

    def read_before_failure(self, key):
        """Whether a merge failed since this was read, and nothing says on which commit.

        Reading it once more before an agent pushes shows that the failure was on the commit from before, so nobody asks for a fix of the new one.
        """
        failed = self.failure(key)
        return failed is not None and not failed['head_known'] and parse_time(self.found[key]['observed_at']) < parse_time(failed['at']) <= self.now

    def _head_at(self, key, at):
        before = [h for h in self.history(self.found[key]) if h['since'] <= at]
        return before[0]['facts']['head'] if before else self.facts(key)['head']

    def ready_to_merge(self, key):
        return self._nothing_open_beneath(key) and self.ended_base(key) is None

    def _nothing_open_beneath(self, key):
        f = self.facts(key)
        return (bool(self.approvals(key)) and self.parents[key] is None and not f['draft'] and f['checks'] != 'failing'
                and not any(self.facts(k)['state'] == 'open' for k in self._beneath(key)))

    def ended_base(self, key):
        """The merged or closed pull request whose branch this one would merge into, instead of the main branch, or None."""
        beneath = self._beneath(key)
        if any(self.facts(k)['state'] == 'open' for k in beneath):
            return None
        return max(beneath, key=lambda k: (self.found[k]['since'], k), default=None)

    def lowest(self):
        """The ones that can be merged next, because nothing open is beneath them. Those that are ready come first.

        That can be one outside the goal, which the goal rests on.
        """
        found = []
        for key in self.order:
            if key in self.missing or self.parents[key] in self.parents:
                continue
            passed = []
            while key is not None and key not in passed:
                passed.append(key)
                key = self.parents[key] if key in self.parents else next(
                    (k for k in self._beneath(key) if self.facts(k)['state'] == 'open'), None)
            if passed[-1] not in found:
                found.append(passed[-1])
        return sorted(found, key=lambda k: not (self.approvals(k) or self.facts(k).get('auto_merge')))

    def settling(self, key):
        """Whether the one below merged so recently that the host may still move this one to another base.

        Until then it looks as if it needed a restack, and pushing one could cost it an approval. Counted between the
        two reads, so that newer facts decide and not only the time.
        """
        o = self.found[key]
        merged = [parse_time(self.found[k]['since']) for k in self._beneath(key) if self.facts(k)['state'] == 'merged']
        return self.moved[key] and bool(merged) and parse_time(o['observed_at']) - max(merged) < RETARGET

    def may_merge(self):
        """Whether someone may try to merge one of them soon."""
        return any(map(self.may_be_next, self.order))

    def may_be_next(self, key):
        # Also one on the branch of a merged one: the host moves its base soon, or someone merges it all the same.
        return self._nothing_open_beneath(key) or bool(self.facts(key).get('auto_merge') and self.parents[key] is None)

    # What is wrong with one pull request

    def needs(self, key, action):
        """Why this action is needed, in words, or None."""
        f = self.facts(key)
        failed = self.failure(key) if action in ('fix_merge', 'fix_conflicts') else None
        if action == 'fix_conflicts':
            if self.needs(key, 'restack'):
                return None     # The change below explains it, and moving the branch settles both.
            if f['mergeable'] is False or (failed and failed['cause'] == 'conflict' and failed['head'] == f['head']):
                return 'it has merge conflicts'
        elif action == 'fix_merge':
            if failed and failed['cause'] != 'conflict' and failed['head'] == f['head']:
                return 'its merge failed' + quoted(failed['failing_checks'])
            # However late they fail, the fix was not right, so this is not an ordinary broken build.
            if f['checks'] == 'failing' and any(s['action'] == 'fix_merge' for s in self.replaced(key)):
                return 'its merge failed, and checks fail after the fix' + quoted(f['failing_checks'])
        elif action == 'restack':
            if self.moved[key]:
                return 'the pull request below it has merged'
            if f['behind_base'] and self.parents[key] is not None:
                return self.number(self.parents[key]) + ' below it has changed'
        elif action == 'fix_checks':
            if f['checks'] == 'failing' and not f['draft']:
                return 'checks are failing' + quoted(f['failing_checks'])
        elif action == 'address_feedback':
            asking = self._change_requests(key)
            if asking:
                return names(plain(r['person']) for r in asking) + ' asked for changes'
        return None

    def _change_requests(self, key):
        """Requests for changes that an agent should address."""
        return self._requests(key)[0]

    def unclear_requests(self, key):
        """(question ID, request) for those whose commit someone else replaced, so nobody can tell if they were answered."""
        return self._requests(key)[1]

    def _requests(self, key):
        """A request stays open until its reviewer acts or an agent has addressed it. A new commit alone is no answer."""
        still, unclear = [], []
        for r in self.facts(key)['reviewers'] or ():
            if r['state'] != 'changes_requested':
                continue
            unanswered = [self.facts(key)['head']]
            for step, commit in self.made(key):
                if _was_told(step, key, r['person']):
                    break
                unanswered.append(commit)       # Replaced for another reason, such as a restack.
            if r['revision'] and r['revision'] in unanswered:
                still.append(r)
            elif self._addressed(key, r):
                continue
            elif not r['revision']:
                still.append(r)
            else:
                name = question_id('answered', key, r['person'], r['revision'])
                said = self.state['answers'].get(name)
                if said is None:
                    unclear.append((name, r))
                elif said['choice'] == 'address':
                    still.append(r)
        return still, unclear

    def answered(self, key):
        """[(request, who settled it)] for those that need no agent, but whose reviewer has not looked again."""
        still, unclear = self._requests(key)
        asked = still + [r for _, r in unclear]
        return [(r, 'agent' if self._addressed(key, r) else 'person') for r in self.facts(key)['reviewers'] or ()
                if r['state'] == 'changes_requested' and r not in asked]

    def _addressed(self, key, request):
        """Whether an agent that was told about this request finished its work and the commit changed.

        One that failed or was stopped may have pushed only a part.
        """
        pushed = {step['id'] for step, _ in self.made(key)}
        return any(_was_told(s, key, request['person']) and s['result'] == 'succeeded' and (s['outcome'] == 'worked' or s['id'] in pushed)
                   and s['started_at'] >= self._asked_at(key, request) for s in self.every)

    def _asked_at(self, key, request):
        if request['at']:
            return request['at']
        first = self.found[key]['since']
        for h in self.history(self.found[key]):
            if not any((r['person'], r['state'], r['revision']) == (request['person'], request['state'], request['revision'])
                       for r in h['facts']['reviewers'] or ()):
                break
            first = h['since']
        return first

    def unsettled(self, key):
        """Checks are running, or have not appeared yet after a push."""
        o = self.found[key]
        if o['facts']['checks'] == 'pending':
            return True
        return (o['facts']['checks'] is None and self.now - parse_time(o['since']) < REGISTER
                and any(h['facts']['checks'] for h in self.history(o)))

    def text(self, key):
        return self.stands(key)[1]

    def stands(self, key):
        """Where a pull request stands when no agent is needed: a stage for the page to color, and words."""
        f = self.facts(key)
        if f['state'] != 'open':
            return f['state'], f['state']
        if not self.mine(key):
            return 'theirs', 'written by ' + f['author'] + ', so agents leave it alone'
        if self.merging(key):
            return 'approved', 'being merged'
        if f['mergeable'] is False:
            return 'conflicts', 'has merge conflicts'
        failed = self.failure(key)
        if failed and failed['head'] == f['head']:
            return 'merge_failed', 'its merge failed' + quoted(failed['failing_checks'])
        if self.unsettled(key):
            return 'running', 'checks are running'
        if f['draft']:
            return 'draft', 'draft'
        if f['checks'] == 'failing':
            return 'failing', 'checks are failing'
        still, unclear = self._requests(key)
        asked = still + [r for _, r in unclear]
        if asked:
            return 'changes', 'changes requested by ' + names(plain(r['person']) for r in asked)
        answered = [plain(r['person']) for r in f['reviewers'] or () if r['state'] == 'changes_requested']
        if answered:
            return 'review', 'waiting for ' + names(answered) + ' to look again'
        if self.approvals(key) and not any(r['state'] in ('requested', 'changes_requested') for r in f['reviewers']):
            below = self.ended_base(key)
            if below:
                return 'approved', 'approved, but its base is still the branch of ' + self.number(below) + ', which ' + (
                    'has merged' if self.facts(below)['state'] == 'merged' else 'was closed')
            if f.get('auto_merge'):
                return 'approved', 'approved, merges by itself'
            return ('ready', 'approved, ready to merge') if self.ready_to_merge(key) else ('approved', 'approved')
        return 'review', 'waiting for review'


def _place_of(o):
    """The code stack that a pull request is in. A step that builds something names it, because its pull requests are not known."""
    about = o['subject']
    return [about['project'], about['stack']] if about['stack'] else 'nowhere'


def question_id(kind, *identity):
    return 'question-' + digest([kind, *identity])[:16]


def question(kind, title, why, choices, about, *identity):
    return dict(id=question_id(kind, *identity), kind=kind, title=title, why=why, about=about,
                choices=[dict(id=c, label=CHOICES[c]) for c in choices])


def _was_told(step, key, person):
    return (step['lead'], step['action']) == (key, 'address_feedback') and person in step['reviewers']


def _began(o):
    return o['facts']['started_at'] or o['since']


STAGES = dict(fix_merge='merge_failed', fix_conflicts='conflicts', restack='below', fix_checks='failing', address_feedback='changes')
WORDS = dict(
    fix_merge=('Fix the failed merge of', 'fixing the failed merge of', 'an agent is fixing its failed merge'),
    fix_conflicts=('Resolve the conflicts of', 'resolving the conflicts of', 'an agent is resolving its conflicts'),
    restack=('Restack', 'restacking', 'an agent is restacking it'), fix_checks=('Fix the build of', 'fixing the build of', 'an agent is fixing its build'),
    address_feedback=('Address the review of', 'addressing the review of', 'an agent is addressing its review'))


def plan(state, observations, history, runs, is_actor, now, others=(), shared=None, reads=None, every=None, said=None):
    """What the goal is doing, and the single next thing to record or start.

    runs maps a step ID to its run as app.runs shows it. others are (run, what it works on, the pull requests that it
    may get in the way of) for agents that did not come from this goal. shared is the title of an earlier
    goal that covers the same work.
    reads says when each source was last read, and every and said have the steps and the answers of all goals. The result's `next` is None or one of ('ended', step ID, result, summary),
    ('checked', step ID, outcome), ('launched', step ID, run ID), ('launch', step), ('start', step), ('done',). `facts` says how soon newer facts are wanted: 'now', 'soon', 'merging', 'later' or None.
    """
    stack = Stack(state, observations, history, is_actor, now, reads, every, said)
    history_of_steps = steps(state)
    result = dict(status='waiting', detail='', next=None, questions=[], handles=[], facts='later', step=None, run=None, rows=[])
    result['stack'] = stack
    working = {}

    def done(**changes):
        result.update(changes)
        if state['life'] == 'active' and result['questions'] and result['status'] != 'done':
            result['status'] = 'needs_person'   # Even while an agent works on something else.
        result['rows'] = _rows(stack, working, result)
        return result

    if state['life'] != 'active':
        for step in history_of_steps:
            if is_live(runs.get(step['id'])):
                result.update(step=step, run=runs[step['id']])
        rest = result['run'] and ('Its agent is being stopped.' if result['run']['attempts'][-1]['stop_requested_at'] else
                                  'Its agent is still working and finishes its step.')
        return done(status=state['life'], facts=None, detail=' '.join(filter(None, (state['reason'], rest))))

    ready = _look_ahead(stack, state, result, working, now, reads)
    settling = [k for k in stack.order if k not in stack.missing and stack.settling(k)]
    pushed = [k for k in stack.order if k not in stack.missing and stack.mine(k) and stack.unread_push(k)]
    asking = 'now' if settling or pushed else 'merging' if stack.may_merge() else 'later'     # A merge may fail while a question waits.

    def being_worked_on(step):
        """Questions about what a step is changing now would be out of date before they are answered."""
        result['questions'] = [q for q in result['questions'] if q['about'].get('key') != step['lead']]

    # A step that was recorded but may not have been handed over, then any run that can still change something.
    last = history_of_steps[-1] if history_of_steps else None
    if last and last['run'] is None and last['ended_at'] is None:
        being_worked_on(last)
        run = runs.get(last['id'])
        next_ = (('launched', last['id'], run['id']) if run else ('launch', last) if _still_wanted(stack, last, now) else
                 ('ended', last['id'], 'not_needed', 'No agent was started, because the start was held up and the facts may have changed.'))
        return done(status='working', detail='Starting an agent.', next=next_, step=last, facts=None)
    for step in reversed(history_of_steps):
        run = runs.get(step['id'])
        about = WORDS[step['action']][1] + ' ' + names([t['name'] for t in step['targets']][:3] + (['others'] if len(step['targets']) > 3 else []))
        found = follow(state, step, run, about)
        if found:
            being_worked_on(step)
            for k in step['targets']:
                working[k['key']] = WORDS[step['action']][2]
            result['questions'][:0] = found.pop('questions')
            return done(**found)

    # Judge finished work by the facts, not by what the agent said.
    if last and last['outcome'] is None and last['result'] not in NOT_RUN:
        verdict = _verdict(stack, last, now)
        being_worked_on(last)
        if verdict is None:
            for k in last['targets']:
                working[k['key']] = 'checking the result'
            return done(status='working', step=last, facts='soon', detail='The agent has finished. Waiting for newer facts to show whether it worked.')
        return done(status='working', next=('checked', last['id'], verdict), step=last, detail='Checking the result.')

    held = held_question(state, last)
    if held:
        return done(status='needs_person', questions=[held], detail=held['why'], facts=asking)
    if shared:
        q = question('shared', 'Stop “' + state['title'] + '”, or the other goal for the same pull requests?',
                     'The goal “' + plain(shared, 200) + '” covers some of the same pull requests, and two goals could start two agents on '
                     'one branch. That one goes on. This one starts nothing until only one of them covers each pull request.',
                     ['pause', 'stop'], dict(shared=True), state['id'], shared)
        return done(status='needs_person', questions=[q], detail=q['why'], facts='later')

    if stack.unread:
        missing = names(short(p['external_id']) for p in stack.unread)
        result['detail'] = 'Nothing has been read about ' + missing + ' yet. Check that a source watches it.'
        if now - parse_time(state['created_at']) > UNREADABLE:
            first = stack.unread[0]
            result['questions'].append(question(
                'unread', 'Leave ' + plain(first['external_id'], 200) + ' out of the goal? No source has read it',
                result['detail'], ['drop', 'pause'], dict(key=key_of(first)), key_of(first)))
    if not stack.order and not stack.unread:
        closed = [k for k in stack.listed if stack.facts(k)['state'] == 'closed']
        if any(stack.facts(k)['state'] == 'merged' for k in stack.listed) and not closed:
            return done(status='done', detail='Every pull request has merged.', next=('done',), facts=None)
        if not stack.listed:
            detail = ('No open pull requests of yours have been read for this stack yet. Check that a source watches it, '
                      'and that your login is in actor_aliases.')
            q = question('empty', 'Check the stack of “' + state['title'] + '”: it has no pull requests of yours', detail,
                         ['keep_waiting', 'stop'], dict(empty=True), state['id'])
            if now - parse_time(state['created_at']) > UNREADABLE and q['id'] not in state['answers']:
                result['questions'].append(q)
            return done(facts='merging', detail=detail)

    others = [o for o in others if not said_gone(state, o[0])]
    in_the_way = {(key, action): [o for o in others if o[2] & set(_targets(stack, key, action))] for key, action, _ in ready}
    free = [r for r in ready if not in_the_way[r[:2]]]
    if ready and not free:
        found = give_way(in_the_way[ready[0][:2]])
        result['questions'][:0] = found.pop('questions')
        return done(**found, facts=asking)
    if ready and too_soon(state, now):
        return done(detail=NEVER_BEGAN, facts='later')
    if ready:
        limit = _limit(state, history_of_steps, now)
        if limit:
            result['questions'].append(limit)
        else:
            step, stale = _step(stack, state, free, now)
            if stale:
                silent = _unreadable(stack, stale, reads or {}, now)
                if silent and silent['id'] not in state['answers']:
                    result['questions'].append(silent)
                return done(facts='now',
                            detail='The facts about ' + names(stack.number(k) for k in stale[:3]) + ' are too old to act on. Reading them again.')
            working.update({t['key']: 'about to start' for t in step['targets']})
            return done(status='working', next=('start', step), step=step, detail=step['title'] + '.')
    # These wait for a fresh read before anything can start, so they must not wait without end for a source that is down.
    left = _left(stack, state)
    held_up = [k for k in stack.order if k in settling + pushed and stack.mine(k)
               and any(state['guardrails'][a] != 'elsewhere' and a not in left[k] for a, _ in problems(stack, k))]
    silent = _unreadable(stack, held_up, reads or {}, now)
    if silent and silent['id'] not in state['answers']:
        result['questions'].append(silent)
    if result['questions']:
        return done(status='needs_person', detail=result['questions'][0]['why'], facts=asking)
    merging = [k for k in stack.order if stack.merging(k)]
    if merging:
        return done(facts='soon', detail='Waiting for the merge of ' + _some(stack, merging) + '.')
    if settling:
        return done(facts='now', detail='Waiting a moment to see whether ' + _some(stack, settling) + ' moves to another base after the merge below.')
    if pushed:
        return done(facts='now', detail='Waiting a moment to see what the last agent did on ' + _some(stack, pushed) + '.')
    running = [k for k in stack.order if stack.unsettled(k)]
    if running:
        return done(facts='soon', detail='Waiting for checks on ' + _some(stack, running) + '.')
    if not result['detail']:
        waiting = {}
        for k in stack.order:
            waiting.setdefault(working.get(k) or stack.text(k), []).append(k)
        result['detail'] = 'No agent is needed now. ' + ' '.join(
            _some(stack, keys) + ': ' + text + '.' for text, keys in waiting.items())
    # Passing checks stay passing until someone pushes. What can still go wrong is the merge, so look when one may happen.
    return done(facts=asking)


def _some(stack, keys):
    return names([stack.number(k) for k in keys[:4]] + ([str(len(keys) - 4) + ' more'] if len(keys) > 4 else []))


def follow(state, step, run, about):
    """What to say while the agent of a step may still change something or has just ended, and None after that."""
    live, found = is_live(run) and not said_gone(state, run), dict(step=step, run=run, questions=[])
    if not live and not (step['run'] and step['ended_at'] is None):
        return None
    if live and not is_open(run):
        asked = _is_it_gone(run, about)
        return dict(found, status='needs_person', detail=asked['why'], questions=[asked])
    if not live and run is not None:
        return dict(found, status='working', detail='An agent has finished.', next=('ended', step['id'], *ending(run)))
    detail = {'lost': 'Contact was lost with the agent ' + about + '. It may still be working, so no other agent starts.',
              'waiting_for_person': 'The agent ' + about + ' is waiting for an answer.'}.get(run['status'] if run else None, 'An agent is ' + about + '.')
    if run is None:
        detail = 'The record of the agent ' + about + ' cannot be read. No other agent starts.'
    status = 'waiting' if run is None or run['status'] in ('lost', 'waiting_for_person') else 'working'
    return dict(found, status=status, detail=detail, facts='later')


def give_way(others):
    """What to say while agents that this goal did not start, as in plan(), keep it from starting one."""
    run, what, _ = min(others, key=lambda o: is_open(o[0]))
    if not is_open(run):
        asked = _is_it_gone(run, 'working on “' + plain(what, 100) + '”')
        return dict(status='needs_person', detail=asked['why'], questions=[asked])
    return dict(questions=[], detail='Another agent is working on the same branches or on ones stacked with them: ' + plain(what, 100) + '. ' + (
        'Contact with it was lost, and it may still push. Look at it on the Agents page.' if run['status'] == 'lost' else
        'This goal continues when it ends.'))


NEVER_BEGAN = 'The last agent never began, so nothing was done. Another one starts soon.'


def too_soon(state, now):
    """Whether to wait before another start, because no agent came of the last one."""
    failed = _false_starts(state)
    return bool(failed) and now < parse_time(failed[0]['ended_at']) + AGAIN * 2 ** (len(failed) - 1)


def _still_wanted(stack, step, now):
    """Whether what a step was recorded for still holds. The app may have closed, slept or been paused in between."""
    return (now - parse_time(step['started_at']) <= LAUNCH
            and all(t['key'] in stack.parents and stack.facts(t['key'])['head'] == t['head'] for t in step['targets'])
            and stack.needs(step['lead'], step['action']) is not None)


def _is_it_gone(run, about):
    """The person set this run aside while nothing showed that its agent had ended."""
    return question('gone', 'Make sure that the agent ' + about + ' has stopped',
                    'Its run was closed, but nothing shows that the agent itself ended' + (' on ' + run['where'] if run['where'] else '')
                    + '. It may still push. No other agent starts on these branches until it ends or you say that it stopped.',
                    ['gone', 'pause'], dict(run=run['id'], attempt=run['attempts'][-1]['id']), run['attempts'][-1]['id'])


def _unreadable(stack, stale, reads, now):
    """A source that has given nothing new for a long time, although it was asked."""
    for name in dict.fromkeys(stack.found[k]['source'] for k in stale):
        read = reads.get(name) or {}
        good, bad = read.get('last_success_at'), read.get('last_failure_at')
        if bad and (not good or bad > good) and now - parse_time(good or stack.state['created_at']) > UNREADABLE:
            return question('unreadable', 'Look at the source ' + name + ', which “' + stack.state['title'] + '” cannot read',
                            'An agent is needed, but the facts are too old to start one, and reading them again fails: '
                            + plain(read.get('error') or 'no reason was given', 300), ['keep_waiting', 'pause'],
                            dict(source=name), stack.state['id'], name, good)
    return None


def _verdict(stack, step, now):
    """worked, still_broken, unchanged or moot, or None while the facts cannot say yet."""
    key, ended = step['lead'], parse_time(step['ended_at'])
    o = stack.found.get(key)
    if o is None or key not in stack.listed or o['facts']['state'] == 'closed':
        return 'moot'
    if o['facts']['state'] == 'merged':
        return 'worked'
    seen = parse_time(o['observed_at'])
    if seen <= ended:
        return None
    if step['action'] == 'address_feedback':    # Whoever else asked meanwhile gets a step of their own.
        wrong = any(r['person'] in step['reviewers'] for r in stack._change_requests(key))
    else:
        wrong = stack.needs(key, step['action'])
    if wrong:
        if o['facts']['head'] != step['targets'][0]['head']:
            return 'still_broken'
        return 'unchanged' if seen - ended >= SETTLE else None
    if step['action'] == 'address_feedback' and any(r['person'] in step['reviewers'] for _, r in stack.unclear_requests(key)):
        return 'still_broken'
    waiting = now - ended < REGISTER
    if step['action'] in ('fix_merge', 'fix_checks') and (stack.unsettled(key) or (waiting and o['facts']['checks'] is None)):
        return None
    if step['action'] in ('restack', 'fix_conflicts') and waiting and o['facts']['mergeable'] is None:
        return None
    return 'worked'


def held_question(state, last):
    """After a stop by a person, or a start that was refused, nothing starts until they say so."""
    if last is None or (state['resumed_at'] and last['ended_at'] and state['resumed_at'] > last['ended_at']):
        return None
    if last['result'] == 'stopped':
        q = question('stopped', 'Carry on with “' + state['title'] + '” after you stopped its agent?',
                     'The agent was stopped: ' + last['title'] + '. No other agent starts until you answer.',
                     ['carry_on', 'pause'], dict(step=last['id']), last['id'])
    elif last['result'] == 'not_started':
        q = question('not_started', 'Try again to start an agent for “' + state['title'] + '”?',
                     'It was refused: ' + (last['summary'] or 'no reason was given'), ['try_again', 'pause'],
                     dict(step=last['id']), last['id'])
    elif len(_false_starts(state)) >= FALSE_STARTS:
        q = question('not_started', 'Try again to start an agent for “' + state['title'] + '”?',
                     str(FALSE_STARTS) + ' agents in a row never began, so nothing was done. Look at the machine they run on. '
                     'The last one said: ' + (last['summary'] or 'no reason was given'), ['try_again', 'pause'], dict(step=last['id']), last['id'])
    else:
        return None
    return None if q['id'] in state['answers'] else q


def _false_starts(state):
    """The latest steps in a row whose agent never began, since the person last said to go on."""
    since = max([a['at'] for a in state['answers'].values() if a['choice'] == 'try_again' and 'step' in a['about']] + [state['resumed_at'] or ''])
    found = []
    for step in reversed(steps(state)):
        if step['result'] != 'never_began' or step['started_at'] <= since:
            break
        found.append(step)
    return found


def _limit(state, history_of_steps, now):
    raised = max((a['at'] for a in state['answers'].values() if a['about'].get('limit')), default='')
    recent = [s for s in history_of_steps if s['result'] not in NOT_RUN and s['started_at'] > raised
              and now - parse_time(s['started_at']) < DAY]
    allowed = state['guardrails']['runs_per_day']
    if len(recent) < allowed:
        return None
    return question('limit', 'Let “' + state['title'] + '” start more agents today?',
                    'It has started ' + str(len(recent)) + ' in 24 hours, which is its limit. It continues by itself '
                    'when the day has passed.', ['carry_on', 'pause'], dict(limit=True), recent[-1]['id'])


def _look_ahead(stack, state, result, working, now, reads):
    """Fill in questions and handles, and return the (key, action) pairs an agent may start on, lowest first."""
    rules, answers = state['guardrails'], state['answers']
    ready, blocking = [], {}
    for k in stack.listed:
        if stack.facts(k)['state'] == 'closed':
            result['questions'].append(question(
                'closed', stack.label(k) + ' was closed without merging. Leave it out of the goal?',
                'The goal cannot finish while a closed pull request is part of it.', ['drop', 'stop'], dict(key=k), k,
                stack.found[k]['since']))
    left = _left(stack, state)
    stack.held = {**dict.fromkeys(k for k in left if left[k]), **dict.fromkeys(stack.missing)}
    noted = {a['id'] for a in stack.said}
    for q in _lost_approvals(stack):
        if q['id'] not in noted:
            result['questions'].append(q)
    for key in stack.order:
        lower = [k for k in stack.below(key) if k in blocking]
        if key in stack.missing:
            blocking[key] = True
            o = stack.found[key]
            read = (reads or {}).get(o['source']) or {}
            if not read.get('ok'):      # It may still be there.
                working[key], stack.stages[key] = 'its source could not read it', 'unread'
                q = question('unread', 'Look at ' + stack.label(key) + ', which its source cannot read',
                             'No agent touches it or anything built on it meanwhile. The last read said: '
                             + plain(read.get('error') or 'no reason was given', 300), ['keep_waiting', 'drop', 'pause'],
                             dict(key=key), key, o['observed_at'])
                if now - parse_time(o['observed_at']) > UNREADABLE and q['id'] not in answers:
                    result['questions'].append(q)
                continue
            working[key], stack.stages[key] = 'its source no longer mentions it', 'unread'
            result['questions'].append(question(
                'missing', 'Leave ' + stack.label(key) + ' out of the goal? Its source no longer mentions it',
                'It may have been closed, moved or hidden. No agent touches it or anything built on it until it is back or left out.',
                ['drop', 'pause'], dict(key=key), key, stack.found[key]['observed_at']))
            continue
        if not stack.mine(key):
            if stack.unsettled(key) or stack.facts(key)['checks'] == 'failing' or stack.facts(key)['mergeable'] is False:
                blocking[key] = True
            continue
        head = stack.facts(key)['head']
        about = dict(key=key, head=head)
        if stack.merging(key):
            blocking[key] = True
            continue
        wrong, mine = problems(stack, key), left[key]
        if wrong and not mine and not stack.facts(key)['unresolved_threads']:
            result['handles'].append(dict(source=stack.found[key]['source'], external_id=stack.found[key]['external_id'], action='fix'))
            tried = stack.attempts.get(stack.found[key]['external_id'])
            if tried and any(x in ('fix_merge', 'fix_conflicts') for x, _ in wrong):
                result['handles'].append(dict(source=tried['source'], external_id=tried['external_id'], action='fix'))
        # Today must not offer what is wrong meanwhile, so this comes after the goal has said that it deals with it.
        if stack.settling(key):
            blocking[key], working[key] = True, 'the one below it has just merged, so its base may change'
            continue
        if stack.unread_push(key):
            blocking[key], working[key] = True, 'checking what the last agent did'
            continue
        if stack.unsettled(key):
            blocking[key] = True
            stuck = now - parse_time(stack.found[key]['since'])
            if stack.facts(key)['checks'] == 'pending' and stuck > CHECKS_STUCK:
                q = question('checks_stuck', 'Look at the checks on ' + stack.label(key) + ': nothing has changed for '
                             + str(int(stuck.total_seconds() // 3600)) + ' hours', 'They still say they are running. An agent cannot '
                             'tell a slow check from a stuck one.', ['keep_waiting', 'pause'], about, key, stack.found[key]['since'])
                if q['id'] not in answers:
                    result['questions'].append(q)
        unclear = stack.unclear_requests(key) if rules['address_feedback'] in ('allow', 'ask') else []
        for _, r in unclear:
            who, about_it = plain(r['person']), 'changes in ' + stack.label(key)
            result['questions'].append(question(
                'answered', 'Has the request of ' + who + ' for ' + about_it + ' been answered?',
                'The code has changed since the review, and nothing shows whether that answers it. ' + who[:1].upper() + who[1:]
                + ' has not looked again.',
                ['answered', 'address'], about, key, r['person'], r['revision']))
        if unclear and not wrong:
            working[key] = names(plain(r['person']) for _, r in unclear) + ' asked for changes to an earlier commit'
            stack.stages[key] = 'changes'
            result['handles'].append(dict(source=stack.found[key]['source'], external_id=stack.found[key]['external_id'], action='fix'))
        if not wrong:
            continue
        if any(a not in mine or a != 'address_feedback' for a, _ in wrong):
            blocking[key] = True
        action, why = next(((a, w) for a, w in wrong if a not in mine), (None, None))
        stack.stages[key] = STAGES[action or wrong[0][0]]
        if action is None:
            working[key] = wrong[0][1] + '; left for you'
            continue
        if rules[action] == 'elsewhere':
            working[key] = why + '; handled outside this app'
            continue
        # A broken pull request usually breaks everything above it, so the lowest one is settled first.
        if action != 'address_feedback' and lower:
            working[key] = why + '; waits for ' + stack.number(lower[0])
            continue
        if (action == 'fix_checks' and stack.unsettled(key)) or mine:
            working[key] = why + ('; other problems are left for you' if mine else '')
            continue
        about = dict(about, action=action)
        working[key] = why
        said = _gave_up(stack, state, key, action, why, now)
        if said:
            result['questions'].append(question(
                'gave_up', 'Decide how to continue with ' + stack.label(key) + ': ' + why, said, ['try_again', 'leave'], about,
                stack.tries(key, action)[-1]['id'], head))
            continue
        failed = stack.failure(key) if action == 'fix_merge' else None
        if failed and failed['cause'] == 'other' and failed['head'] == head and not stack.approvals(key):
            q = question('refused', 'Look at the failed merge of ' + stack.label(key) + '. Nobody has approved it',
                         'The merge did not fail because of its checks or a conflict, so it may only need an approval.'
                         + (' It reported: ' + plain(failed['reason'], 300) if failed['reason'] else ''), ['allow', 'leave'], about,
                         key, failed['id'])
            if q['id'] not in answers:
                result['questions'].append(q)
                continue
        # A failed merge concerns approved code by definition, so its own permission decides.
        approved = [k for k in _targets(stack, key, action) if action != 'fix_merge' and stack.approvals(k)]
        agreed = action == 'address_feedback' and any(a['choice'] == 'address' and a['about'] == dict(key=key, head=head)
                                                      for a in answers.values())
        if rules[action] == 'ask' and not agreed or (approved and rules['push_to_approved'] == 'ask'):
            q = question('permission', WORDS[action][0] + ' ' + stack.label(key) + '?', why[0].upper() + why[1:] + '.' + (
                ' This changes ' + names(stack.number(k) for k in approved) + ', already approved, so a new approval may be needed.'
                if approved else ''), ['allow', 'leave'], about, key, action, head)
            if q['id'] not in answers:
                result['questions'].append(q)
                continue
        ready.append((key, action, why))
    return ready


def problems(stack, key):
    """What is wrong with a pull request as (action, why), in the order to settle it."""
    found = [(a, why) for a in ('fix_conflicts', 'restack', 'fix_merge', 'fix_checks', 'address_feedback') if (why := stack.needs(key, a))]
    return [p for p in found if p[0] != 'fix_checks'] if any(a == 'fix_merge' for a, _ in found) else found


def _left(stack, state):
    """key -> the actions that are left to the person, who may be working on that branch now."""
    def said(key, action):
        about = dict(key=key, head=stack.facts(key)['head'], action=action)
        # What was left to the person about a failed merge stays with them, whichever goal asked.
        answers = stack.said if action == 'fix_merge' else state['answers'].values()
        return any(a['choice'] == 'leave' and {k: a['about'].get(k) for k in about} == about for a in answers)
    return {key: {a for a, _ in problems(stack, key) if state['guardrails'][a] == 'never' or said(key, a)}
            for key in stack.order if stack.mine(key)}


def _gave_up(stack, state, key, action, why, now):
    """Why no further agent should try this by itself, or None."""
    done, failed = stack.tries(key, action), stack.failed_attempts(key, action)
    if failed >= (1 if action == 'fix_merge' else state['guardrails']['attempts']):
        last = done[-1]
        unfinished = last['result'] in ('died', 'failed', 'closed')
        if action != 'fix_merge':
            said = ('An agent tried' if failed == 1 else str(failed) + ' agents tried') + ' and it is still not solved.' + (
                ' The last one ended without finishing.' if unfinished else '')
        elif last['result'] == 'stopped':
            said = 'You stopped the last agent before it finished.'
        elif last['outcome'] == 'unchanged' or last['outcome'] != 'worked' and stack.facts(key)['head'] == last['targets'][0]['head']:
            said = ('An agent ended without finishing and pushed no fix, so nothing is known about the fix yet.' if unfinished else
                    'An agent looked and pushed no fix, so it is probably not a trivial one.')
        elif 'checks fail after the fix' in why:
            said = 'An agent pushed a fix, and checks fail on it.'
        else:
            said = 'The merge failed again after an agent fixed it.'
        return said + (' The last one said: ' + last['summary'] if last['summary'] else '')
    recent = [s for s in done if now - parse_time(s['started_at']) < WEEK]
    if len(recent) >= REPEATS.get(action, len(recent) + 1):
        return ('Agents have done this ' + str(len(recent)) + ' times in a week. It seemed to work each time and then came back, '
                'so something else may be wrong.')
    return None


def _lost_approvals(stack):
    """Approvals that did not survive a push by an agent of a goal. Someone thought that the change needs a new look."""
    lost = {}
    for key in stack.order:
        for step in stack.replaced(key):
            target = next(t for t in step['targets'] if t['key'] == key)
            if not target['approved_by']:
                continue
            answered = {r['person'] for r in stack.facts(key)['reviewers'] or () if r['state'] in ('approved', 'changes_requested')}
            people = [p for p in target['approved_by'] if p not in answered]
            if people:
                lost.setdefault(step['id'], (step, []))[1].append((key, people))
            break
    for step, rows in lost.values():
        people = names(plain(p) for p in dict.fromkeys(p for _, group in rows for p in group))
        about = stack.label(rows[0][0]) if len(rows) == 1 else _some(stack, [k for k, _ in rows])
        yield question('approval_lost', 'Ask ' + people + ' to approve ' + about + ' again',
                       ('An agent fixed its failed merge' if step['action'] == 'fix_merge' and len(rows) == 1 else
                        'An agent pushed to ' + about + ' while ' + WORDS[step['action']][1] + ' ' + step['targets'][0]['name'])
                       + ', and the earlier approval no longer counts.' + (' The agent said: ' + step['summary'] if step['summary'] else ''),
                       ['noted'], dict(key=rows[0][0], step=step['id']), step['id'])


def _targets(stack, key, action):
    return stack.above(key)[:LARGEST_STEP] if action in ('restack', 'fix_conflicts') else [key]


def title(action, targets, why):
    return WORDS[action][0] + ' ' + (names(t['name'] for t in targets) if len(targets) <= 3 else
                                     targets[0]['name'] + ' and ' + str(len(targets) - 1) + ' above it') + ' because ' + why


def _step(stack, state, ready, now):
    """The step for the lowest problem, or the pull requests whose facts are too old to start it."""
    key, action, why = ready[0]
    targets = _targets(stack, key, action)
    below = [] if action == 'address_feedback' else stack.below(key)
    stale = [k for k in dict.fromkeys(below + targets) if now - parse_time(stack.found[k]['observed_at']) > FRESH or stack.read_before_failure(k)]
    if stale:
        return None, stale
    rows = [dict(key=k, source=stack.found[k]['source'], external_id=stack.found[k]['external_id'], name=stack.number(k),
                 title=stack.facts(k)['title'], branch=stack.facts(k)['branch'], base=stack.facts(k)['base'],
                 head=stack.facts(k)['head'], parent=stack.parents[k] and stack.number(stack.parents[k]),
                 approved_by=stack.approvals(k)) for k in targets]
    f, failed = stack.facts(key), stack.failure(key) if action == 'fix_merge' else None
    number = len(state['steps']) + 1
    before = [s for s in (stack.every if action == 'fix_merge' else steps(state))
              if (s['lead'], s['action']) == (key, action) and s['ended_at'] and s['result'] not in NOT_RUN]
    notes = [a for a in state['answers'].values() if a['note'] and a['about'].get('key') == key and a['about'].get('action') == action]
    return dict(
        id='step-' + digest([state['id'], number])[:16], number=number, action=action, lead=key, targets=rows,
        title=title(action, rows, why), why=why, attempt=stack.failed_attempts(key, action) + 1,
        previous=before[-1]['summary'] if before and (before[-1]['outcome'] != 'worked' or action == 'fix_merge') else None,
        note=max(notes, key=lambda a: a['at'])['note'] if notes else None, failing_checks=f['failing_checks'],
        merge=failed, merged_below=stack.moved[key],
        reviewers=[r['person'] for r in stack._change_requests(key)]), []


def _rows(stack, working, result):
    rows = []
    targets = {t['key'] for t in (result['step'] or {}).get('targets', ())}
    merged = [k for k in stack.listed if stack.facts(k)['state'] != 'open']
    for key in merged + stack.order:
        o = stack.found[key]
        rows.append(dict(
            source=o['source'], external_id=o['external_id'], name=short(o['external_id']), title=o['facts']['title'], link=o['link'],
            state=o['facts']['state'], approved_by=stack.approvals(key), checks=o['facts']['checks'],
            text=working.get(key) or stack.text(key), stage='agent' if key in targets else stack.stages.get(key) or stack.stands(key)[0], agent=key in targets,
            observed_at=o['observed_at'], parent=short(stack.found[stack.parents[key]]['external_id']) if stack.parents.get(key) else None))
    return rows + [dict(source=p['source'], external_id=p['external_id'], name=short(p['external_id']), title=None, link=None,
                        state='unread', stage='unread', approved_by=[], checks=None, text='not read yet', agent=False, observed_at=None, parent=None)
                   for p in stack.unread]


def watched(result):
    """The pull requests to look at often, because a merge or a failed one lets the goal go on. None while an agent works."""
    return result['stack'].lowest()[:MOST_WATCHED] if result['facts'] and not result['run'] else []


def next_check(result, state, last_try, last_failed, now):
    """When one source should be read again for this goal, or None if it does not need newer facts."""
    if result['facts'] is None:
        return None
    if last_try is None:
        return now
    if state['check_requested_at'] and state['check_requested_at'] > last_try:
        return now
    wait = dict(now=2, soon=5, merging=15, later=60)[result['facts']]
    step = result['step']
    due = parse_time(last_try) + timedelta(minutes=10 if last_failed else wait)
    if result['facts'] == 'soon' and step and step['ended_at']:     # Look when an agent finishes, and once more soon after.
        ended = parse_time(step['ended_at'])
        due = min([due] + [t for t in (ended, ended + SETTLE) if parse_time(last_try) < t])
    return due
