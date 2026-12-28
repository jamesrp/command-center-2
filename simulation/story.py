"""A world with projects, goals, plans and schedules in it, the two halves of a run (trouble, then calm), and the checks.

A check never asks the app whether it is right. It compares what the app shows or does with what is true on the code host,
in the agents' folders and in the person's own memory. Time only counts against the app while it could have acted: while it
is open, the computer is awake, and what it has to read or reach can be read or reached.
"""
import re
from collections import Counter
from datetime import timedelta
from clock import format_time
from .host import Host, ME, REPO
from .people import Person, Reviewers
from .world import World

LIMIT = 200         # Seconds that something may take to show or arrive while the app is able to see it.
WORKING = ('queued', 'starting', 'running', 'waiting_for_person', 'lost')
R = REPO + '#'


def paper(i, title, before):
    return dict(id=i, title=title, intent=title, patch='See the pull request', prerequisites=before, after_merge='Nothing visible yet',
                intermediate_expectation='Old holds keep working')


def journal(pid, stacks):
    made = [dict(id=i, title=i.title(), owner='J Marsh', workstream='service', artifact=dict(id='r1', author='J Marsh', default_enabled=False,
                 scope_revisions={'code': '1'}, scope_prs={'code': [x['id'] for x in papers]}, prs=papers), scopes=[dict(id='code', title=i)],
                 requirements=[dict(id='code-review', scope='code', seat='code-owner', approval_type='paper', evidence_kind='static_paper')],
                 providers=[dict(id='static-paper-v1', kind='static_paper', scopes=['stack', 'code'], input={'assertions': []}, provenance='Structure only')])
            for i, papers in stacks]
    return dict(schema_version=3, synthetic=True, provenance='Invented',
                project=dict(id=pid, title=pid.title(), objective='A reader can collect a hold anywhere'),
                workstreams=[dict(id='service', title='Service', due=None)], work_items=[dict(id='W1', title='Plan', workstream='service', dependencies=[])],
                reviewers=[dict(id='code-owner', reviewer_id='dwhit', generation=1)], stacks=made, plans=[], merge_links=[],
                planning=dict(day=0, units='days', milestones=dict(code_complete=None, launch=None), stakeholders=[], dependencies=[], contracts={},
                              tasks=[dict(id='W1', title='Plan')], capacity=dict(status='proposed', owner='nobody', offer_id='none', latest_confirmation=1,
                              window=dict(start=1, end=2, scope='none'))))


class Story(World):
    def __init__(self, seed, p, directory, verbose=False):
        super().__init__(seed, p, directory, verbose)
        self.host = Host(self, **p.get('host', {}))
        self.topics = p.get('topics', [])
        self.asked_kinds, self.goal_ids, self.schedule_ids = {}, {}, {}
        self.scheduled_at, self.idle = {}, {}
        self.subjects, self.watches = {}, []
        self.built, self.skipped = {}, set()    # Steps of lists: what was built -> the agent that did it, and what the person left out.
        self.sent_answers = []          # Every answer the app accepted: dict(kind, about, text, at, arrived)
        self.today = []
        self.progress = self.now()
        self.stats, self.hidden, self.quiet, self.by_hand = Counter(), {}, {}, []
        self.reviewers, self.person = Reviewers(self), Person(self)
        self.next_look = self.now()
        self.back_at = {}         # Machine -> when it could be reached again.

    # Building

    def begin(self):
        import center
        p, h = self.p, self.host
        p['watch'] = []
        for pid, _ in p['projects']:
            stacks = [s for s in p['stacks'] if s['project'] == pid]
            shape = [(s['id'], [paper('H%d' % n, 'Part %d' % n, ['H%d' % (n - 1)] if i else []) for i, n in enumerate(s['pulls'])]) for s in stacks]
            (self.dir / 'state').mkdir(parents=True, exist_ok=True)
            made = center.Center(self.dir / 'state' / pid, scenario=journal(pid, shape or [('main', [paper('X1', 'Text', [])])]))
            getattr(made, 'close', lambda: None)()
            for s in stacks:
                p['watch'].append(dict(repository=REPO, search='head:%s/' % s['id'], project=pid, stack=s['id']))
        p['watch'] += [dict(repository=REPO, search='author:' + a, project=p['projects'][0][0]) for a in p.get('others', {})]
        for s in p['stacks']:
            below = None
            for i, n in enumerate(s['pulls']):
                who = p['reviewers'][(n + i) % len(p['reviewers'])]
                own = s.get('facts', {}).get(n, {})
                x = h.open(n, base=below, requested=[who], broken=own.get('broken', False), draft=False)
                x['branch'] = '%s/%d' % (s['id'], n)
                h.commits[x['head']]['flaky'] = own.get('flaky', False)
                if i < s.get('approved', 0):
                    h.review(n, who, 'APPROVED')
                below = x['branch']
                self.subjects[n] = dict(project=s['project'], stack=s['id'], workstream=None, revision=None)
        for author, rows in p.get('others', {}).items():
            for n, own in rows.items():
                h.open(n, author=author, requested=own.get('requested', [p['reviewers'][0]]))
                self.subjects[n] = dict(project=p['projects'][0][0], stack=None, workstream=None, revision=None)
        for item in p.get('desk', ()):
            self.desk[item['id']] = dict(kind=item['kind'], subject=dict(project=item['project']), asked=item.get('asked'),
                                         facts={k: self.soon(v) if k == 'due' else v for k, v in item['facts'].items()})
        self.write_config()
        self.open_app()

    def subject_of(self, n):
        return self.subjects.get(n)

    def topic(self, topic_id):
        return next(t for t in self.topics if t['id'] == topic_id)

    def soon(self, minutes):
        return format_time(self.now() + timedelta(minutes=minutes))

    def writes(self):
        return self.person.serial, len(self.sent_answers)

    def setup_through_app(self):
        """Goals, schedules and plans are made the way the person makes them. Repeated until the app took each."""
        for s in self.p['stacks']:
            if s.get('goal') and s['id'] not in self.goal_ids:
                body = dict(request_id='goal-' + s['id'], project=s['project'], title='Merge ' + s['id'])
                if s['goal'] == 'listed':
                    body['pull_requests'] = [R + str(n) for n in s.get('listed') or s['pulls']]
                else:
                    body['stack'] = s['id']
                body.update(worker=s.get('worker') or self.p['machines'][0][0], guardrails=s.get('guardrails', {}))
                status, answer = self.call('POST', '/api/goals', body)
                self.trace('person: starts the goal %s -> %s %s' % (s['id'], status, '' if status == 200 else answer))
                if status == 200:
                    self.goal_ids[s['id']] = answer['id']
        for x in self.p.get('lists', ()):
            if x['id'] not in self.goal_ids:
                body = dict(request_id='list-' + x['id'], title='Build ' + x['id'], **{k: x[k] for k in ('project', 'worker', 'stack', 'tasks') if x[k]})
                status, answer = self.call('POST', '/api/goals', body)
                self.trace('person: approves the list %s -> %s %s' % (x['id'], status, '' if status == 200 else answer))
                if status == 200:
                    self.goal_ids[x['id']] = answer['id']
        for x in self.p.get('schedules', ()):
            if x['request_id'] not in self.schedule_ids:
                status, answer = self.call('POST', '/api/schedules', {k: v for k, v in x.items() if k != 'minutes'})
                self.trace('person: adds the schedule %s -> %s %s' % (x['request_id'], status, '' if status == 200 else answer))
                if status == 400:
                    self.bug('simulator: refused schedule', str(answer))
                if status in (200, 400):
                    self.schedule_ids[x['request_id']], self.scheduled_at[x['request_id']] = answer.get('id'), self.now()
        for plan in self.p.get('plans', ()):
            if not plan.get('sent'):
                view = self.call('GET', '/api/state', query=dict(project=plan['project']))
                if view[0] != 200:
                    continue
                body = dict(action='import_plan', expected_version=view[1]['version'],
                            payload=dict(plan=plan['plan'], reason='Sent by its owner', accept_unmerged=True))
                status, answer = self.call('POST', '/api/action', body, query=dict(project=plan['project']))
                self.trace('person: records the plan %s -> %s %s' % (plan['plan']['id'], status, '' if status == 200 else answer.get('error')))
                plan['sent'] = status == 200

    def set_up(self):
        return (all(not s.get('goal') or s['id'] in self.goal_ids for s in self.p['stacks'])
                and all(x['id'] in self.goal_ids for x in self.p.get('lists', ()))
                and all(x['request_id'] in self.schedule_ids for x in self.p.get('schedules', ()))
                and all(x.get('sent') for x in self.p.get('plans', ())))

    # What the person remembers

    def sent(self, card, text, status, answer, ticked=()):
        """An answer was sent. If the app took it, it must arrive, once, where it was meant."""
        if status not in (200, None, 503, 500) and (answer or {}).get('code') != 'NOT_DELIVERED':
            return
        q = card['details']['facts'].get('question')
        run = card['evidence'][0]['external_id'] if card['kind'] == 'run' else None
        topic = next((t for t in self.topics if q in (t['decision'], t['agent'])), None)
        row = dict(run=run, question=q, topic=topic and topic['id'], decision=card['kind'] != 'run', text=text, status=status,
                   project=card['subject']['project'], ticked=ticked)
        self.sent_answers.append(row)
        if status == 200:
            if run:
                a = next((a for a in self.agents.values() if a.request.get('run') == run and a.asking and a.asking['text'] == q), None)
                if a:
                    self.expect('an accepted answer did not arrive', '“%s” for %s' % (text, a.id),
                                lambda a=a, q=a.asking: a.asking is not q, self.agent_reachable(a))
            elif topic:
                self.stats['decisions answered'] += 1
                for a in self.agents.values():
                    if a.asking and a.asking['topic'] == topic['id'] and not a.over:
                        self.stats['agents waiting on an answered decision'] += 1
                        same = card['subject']['project'] == a.request['subject'].get('project')
                        if not same:        # Not passed on by itself, on purpose. But the person must be offered it.
                            if not any(o['question'] == a.asking['text'] for o in card.get('same_question') or ()):
                                self.expect('nothing says that an agent asks what was answered in another project',
                                            '%s asks “%s”, answered as “%s”' % (a.id, a.asking['text'], q),
                                            lambda a=a, q=a.asking: a.asking is not q or self.offered(a), self.agent_reachable(a))
                            continue
                        self.expect('an agent still waits on a question the person has answered',
                                    '%s waits on “%s”, answered on Today as “%s”' % (a.id, a.asking['text'], q),
                                    lambda a=a, q=a.asking: a.asking is not q, self.agent_reachable(a))

    def offered(self, agent):
        """Whether the agent's own card, on Today or put off by the person, offers an answer given before."""
        status, inbox = self.call('GET', '/api/inbox')
        return status == 200 and any(c.get('answered_before') for lane in ('today', 'held', 'set_aside') for c in inbox.get(lane) or ()
                                     if c['kind'] == 'run' and c['evidence'][0]['external_id'] == agent.request.get('run'))

    def arrived(self, agent, question, answer):
        self.stats['answers arrived'] += 1
        run = agent.request.get('run')
        mine = [s for s in self.sent_answers if s['text'] == answer]
        if mine and all(s['project'] != agent.request['subject'].get('project') and s['run'] != run and question['text'] not in s['ticked'] for s in mine):
            self.bug('an answer crossed projects without a press', '%s asked “%s” and got “%s”' % (agent.id, question['text'], answer))
        fits = [s for s in self.sent_answers if s['text'] == answer and (
            s['run'] == run and s['question'] == question['text'] or s['decision'] and s['topic'] and s['topic'] == question['topic'])]
        if not fits:
            also = [s for s in self.sent_answers if s['text'] == answer]
            # A person who ticks another agent's question, or repeats an answer, sends the same words on purpose.
            if not (also and question['topic'] and any(s['topic'] == question['topic'] for s in also)):
                self.bug('an agent got an answer nobody gave to its question', '%s asked “%s” and got “%s”' % (agent.id, question['text'], answer))

    def ended(self, agent):
        self.progress = self.now()

    def builds(self, agent, words):
        """An agent begins a step of a list."""
        x = next(x for x in self.p['lists'] if words in x['tasks'])
        for other in self.agents.values():
            if other is not agent and other.working and other.step in x['tasks']:
                self.bug('two agents on one list', '%s and %s: %s' % (agent.id, other.id, words))
        if words in self.built:
            self.bug('a step is done twice', '%s, first by %s, now by %s' % (words, self.built[words], agent.id))
        early = [t for t in x['tasks'][:x['tasks'].index(words)] if t not in self.built and t not in self.skipped]
        if early:
            self.bug('a step begins before the ones above it are done', '%s before %s' % (words, early))

    def before_push(self, agent, pull):
        """What the person asked for must hold at the moment of the push."""
        if not agent.action:
            return
        h = self.host
        stack = next((s for s in self.p['stacks'] if pull['n'] in (s.get('listed') or s['pulls'])), None)
        if stack is None:
            self.bug('an agent of a goal works on a branch outside it', '%s on #%d' % (agent.id, pull['n']))
            return
        could_merge = h.healthy(pull) and h.approved(pull) and not h.behind(pull)
        if agent.rows and pull['n'] == agent.rows[0][0] and could_merge and agent.action in ('restack', 'fix_checks'):
            self.bug('an agent pushes to an approved pull request that could merge as it is', '#%d, %s: %s' % (pull['n'], agent.action, agent.goal[:120]))

    def told_to_merge(self, card, p, below):
        if below['state'] != 'merged' or self.now() - below['merged_at'] > timedelta(minutes=20):
            self.bug('a card says to merge into a branch that is not main',
                     '“%s” [%s]; its base %s is %s' % (card['title'], card['kind'], p['base'], below['state']))

    def settle_desk(self, card):
        for e in card['evidence']:
            self.answer_desk(e['external_id'], None)

    def answer_desk(self, item, words):
        if self.rng.random() < 0.5 or self.calm:       # Otherwise the calendar or room keeps saying the same.
            self.desk.pop(item, None)

    # Checks with a time limit

    def expect(self, kind, detail, done, able, limit=LIMIT):
        self.watches.append(dict(kind=kind, detail=detail, done=done, able=able, spent=0, limit=limit))

    def agent_reachable(self, a):
        return lambda: not a.over and not a.silent() and not a.stopping and a.machine.machine not in self.workers_down

    def goal_view(self, goal_id):
        try:
            return self.app.goals.get(goal_id)
        except Exception as error:
            if type(error).__name__ == 'StoreBusy':
                return None
            raise

    def after_events(self, start):
        """Set a limit for each thing that just happened on the code host and concerns a goal."""
        for at, what, n in self.host.log[start:]:
            stack = next((s for s in self.p['stacks'] if n in s['pulls']), None) if n else None
            goal = self.goal_ids.get(stack['id']) if stack and n in (stack.get('listed') or stack['pulls']) else None
            if what == 'merged' or what.startswith('merge failed') or what.startswith('push'):
                self.progress = self.now()
            if not goal:
                continue
            row = lambda g=goal, n=n: next((r for r in (self.goal_view(g) or dict(pull_requests=[]))['pull_requests'] if r['external_id'] == R + str(n)), None)
            able = lambda g=goal: not self.host.down and self.goal_free(g)
            if what == 'merged':
                self.stats['merges under a goal'] += 1
                self.expect('a goal did not notice a merge', '#%d merged and the goal did not see it for %d minutes' % (n, LIMIT // 60),
                            lambda row=row: (row() or {}).get('state') == 'merged', able)
            if what.startswith('merge failed') and self.p['reports'] and '(other)' not in what:
                self.stats['failed merges under a goal'] += 1
                failed = self.host.pulls[n]['failed']
                self.expect('a goal did not notice a failed merge', '%s of #%d' % (what, n),
                            lambda n=n, g=goal, failed=failed: self.noticed_failure(g, n, failed), lambda able=able: able() and not self.landing_down)

    def goal_free(self, goal_id):
        view = self.goal_view(goal_id)
        return view is not None and view['status'] in ('waiting',) and view['run'] is None

    def noticed_failure(self, goal_id, n, failed):
        p = self.host.pulls[n]
        if p['head'] != failed['head'] or p['state'] != 'open' or p.get('failed') is not failed or p['queued']:
            return True
        view = self.goal_view(goal_id)
        if view is None:
            return False
        row = next((r for r in view['pull_requests'] if r['external_id'] == R + str(n)), None)
        # A restack from below comes first, may wait for another agent, and settles or replaces what failed.
        return (bool(row) and row['stage'] in ('merge_failed', 'conflicts', 'agent', 'below') or view['status'] in ('paused', 'stopped', 'done')
                or any('#%d' % n in q['title'] for q in view['questions']))

    def check(self, seconds):
        """Called after every step, with the time that passed in it."""
        if self.app is None or self.asleep:
            return
        for w in list(self.watches):
            if w['done']():
                self.watches.remove(w)
                self.stats['ok: ' + w['kind']] += 1
            elif w['able']():
                w['spent'] += seconds
                if w['spent'] > w['limit']:
                    self.watches.remove(w)
                    self.bug(w['kind'], w['detail'])
        self.goals_at_work(seconds)
        for x in self.p.get('schedules', ()):
            if not self.schedule_ids.get(x['request_id']):
                continue
            if 'at' in x['times']:
                self.daily(x, seconds)
                continue
            every = x['times']['every_minutes'] * 60
            going = any(a.brief and not a.over and a.request['subject'].get('project') == x['project'] for a in self.agents.values())
            last = max((a.created for a in self.agents.values() if a.brief and a.request['subject'].get('project') == x['project']), default=None)
            state = self.quiet.setdefault(x['request_id'], dict(last=last, seconds=0))
            if state['last'] != last or going:
                state.update(last=last, seconds=0)
            else:
                state['seconds'] += seconds
                if state['seconds'] > 2 * every + 900:
                    self.bug('a schedule stopped running', '%s has not started for %d minutes with the app open' % (x['request_id'], state['seconds'] / 60))
        for attempt, times in self.launched.items():
            if times > 1:
                self.bug('one attempt started twice', attempt)

    def daily(self, x, seconds):
        """A time that came while the app was open, or not long before it opened, must have started a run."""
        hour, minute = map(int, x['times']['at'].split(':'))
        due = self.now().replace(hour=hour, minute=minute, second=0, microsecond=0)
        if due > self.now():
            due -= timedelta(days=1)
        mine = [a for a in self.agents.values() if a.brief and a.request['subject'].get('project') == x['project']]
        state = self.quiet.setdefault(x['request_id'], dict(due=None, seconds=0))
        if state['due'] != due:
            state.update(due=due, seconds=0)
        if due <= self.scheduled_at[x['request_id']] or self.now() - due > timedelta(hours=11):     # After half a day it counts as missed.
            return
        self.stats['ok: a daily brief did not start'] += state['seconds'] == 0 and any(a.created >= due for a in mine)
        if any(a.created >= due or not a.over for a in mine):
            state['seconds'] = -1       # It began, or the one before it still goes on.
            return
        state['seconds'] = max(state['seconds'], 0) + seconds
        if state['seconds'] > 2 * LIMIT:
            self.bug('a daily brief did not start', '%s was due at %s and the app has been open for %d minutes since' % (
                x['request_id'], due, state['seconds'] / 60))

    def goals_at_work(self, seconds):
        """A goal that says that an agent works, or that it checks the result, must not say so for long when no agent works."""
        for goal in self.goal_ids.values():
            if any(a.action and not a.over for a in self.agents.values()) or self.host.down or self.workers_down:
                self.idle[goal] = 0
                continue
            self.idle[goal] = self.idle.get(goal, 0) + seconds
            if self.idle[goal] <= 1200:     # Its next full read of the code host may take 15 minutes.
                continue
            view = self.goal_view(goal)
            if not view or view['status'] != 'working':
                self.idle[goal] = 0
            elif self.idle[goal] > 1200 + LIMIT:        # It may just be starting one.
                self.bug('a goal says that an agent works and none does', '“%s”: %s' % (view['title'], view['detail']))

    def stop_asked(self, attempts):
        """The app accepted a stop. It must reach the agents, unless they end before that."""
        for a in self.agents.values():
            if a.id in attempts and not a.over:
                self.expect('an accepted stop did not reach the agent', a.id, lambda a=a: a.over or a.box and a.box.stop_requested(),
                            lambda a=a: a.box and a.machine.machine not in self.workers_down)

    def saw(self, inbox):
        """Everything that waits on the person must be on the page they look at."""
        self.today = inbox['today']
        cards = [c for lane in ('today', 'held', 'set_aside') for c in inbox.get(lane) or ()]
        shown = {e['external_id'] for c in cards for e in c['evidence']} | {r['id'] for c in cards for r in c.get('runs') or ()}
        shown |= {h['external_id'] for c in cards for h in c['details'].get('facts', {}).get('handles') or ()}
        open_for = (self.now() - self.app_since).total_seconds()
        if open_for < LIMIT:
            return
        for a in self.agents.values():
            run = a.request.get('run')
            if not a.asking or a.over or not self.agent_reachable(a)() or a.box.stop_requested() or run in shown:
                continue
            if (self.now() - a.asked_at).total_seconds() > LIMIT and self.up_for(a.machine.machine) > LIMIT:
                self.bug('an agent waits for an answer and no card says so', '%s asks “%s”' % (a.id, a.asking['text']))

        for goal_id in self.goal_ids.values():
            v = self.goal_view(goal_id)
            if not v or v['status'] != 'needs_person' or not v['questions']:
                continue
            q = v['questions'][0]
            card = next(((lane, c) for lane in ('today', 'held', 'set_aside', 'watch') for c in inbox.get(lane) or ()
                         if c['kind'] == 'goal' and any(e['external_id'] == goal_id for e in c['evidence'])), None)
            put_off = card and card[1].get('decision') and card[1]['decision']['action'] != 'answer'
            if card and (card[0] in ('today', 'held') or put_off):
                self.hidden.pop(q['id'], None)
                continue
            since = self.hidden.setdefault(q['id'], self.now())
            if (self.now() - max(since, self.app_since)).total_seconds() > LIMIT:
                self.bug('a goal needs an answer and Today does not show it', '“%s” is in %s, with the decision %s' % (
                    q['title'], card and card[0], card and card[1].get('decision')))
                if self.calm:       # So that the rest of the story can still be told.
                    self.person.goal(dict(id=None, title=q['title'], evidence=[dict(source='goals', external_id=goal_id)], by_page=True))

    def up_for(self, machine):
        return (self.now() - self.back_at.get(machine, self.start_time)).total_seconds() if machine not in self.workers_down else 0

    # The run itself

    def move(self, longest=60):
        before, start = self.now(), len(self.host.log)
        self.step(longest)
        self.reviewers.tick()
        self.colleagues()
        if len(self.host.log) != start:
            self.after_events(start)
        self.check((self.now() - before).total_seconds())
        if self.app is not None and not self.asleep:
            if not self.set_up():
                self.setup_through_app()
            if self.now() >= self.next_look:
                wait = self.rng.uniform(2, 6) if self.calm else self.rng.choice(self.p['looks']) * self.rng.uniform(0.3, 1.2)
                self.next_look = self.now() + timedelta(minutes=wait)
                self.person.look()
                self.order_is_right()

    def order_is_right(self):
        """Nothing may be offered as next while something it needs is still open."""
        for plan in self.p.get('plans', ()):
            status, state = self.call('GET', '/api/state', query=dict(project=plan['project']))
            if status != 200 or not plan.get('sent'):
                continue
            ready = {i['ref'] for i in state['merge_order']['items'] if i['ready']}
            pulls = {q['plan']['id'] + '/' + i['id']: int(i['pull_request'].rpartition('#')[2]) for q in self.p['plans'] for i in q['plan']['items']}
            self.stats['merge orders compared'] += 1
            for i in plan['plan']['items']:
                ref = plan['plan']['id'] + '/' + i['id']
                needs = [d if '/' in d else plan['plan']['id'] + '/' + d for d in i['depends_on']]
                if ref in ready and any(self.host.pulls[pulls[d]]['state'] == 'open' for d in needs):
                    self.bug('the merge order offers work whose prerequisite is open', ref)

    def colleagues(self):
        """Other authors merge their own work once it is approved."""
        for p in self.host.pulls.values():
            if p['author'] != ME and p['state'] == 'open' and not p['queued'] and self.host.approved(p):
                if self.host.healthy(p):
                    self.host.try_merge(p['n'], p['author'])
                elif self.host.checks(p['head']) != 'pending':
                    self.host.push(p['n'], p['author'], broken=False)

    def trouble(self):
        """Put the events of this story on the clock."""
        r = self.rng
        for at, name, *args in self.p.get('events', ()):
            self.after(at * 60, lambda name=name, args=args: self.happen(name, *args), name)

    def happen(self, name, *a):
        h = self.host
        if self.calm:
            return
        if name == 'main moves':
            h.move_main({n: e for n, e in a[0].items() if h.pulls[n]['state'] == 'open'})
        elif name == 'someone pushes':
            if h.pulls[a[0]]['state'] == 'open':
                h.push(a[0], 'a colleague', stay=True)
        elif name == 'closed':
            if h.pulls[a[0]]['state'] == 'open' and not h.pulls[a[0]]['queued']:
                h.close(a[0])
        elif name == 'check breaks':
            p = h.pulls[a[0]]
            if p['state'] == 'open':
                h.commits[p['head']]['flaky'] = True
        elif name == 'app closes':
            self.close_app(a[0] * 60)
        elif name == 'asleep':
            self.asleep = True
            self.trace('laptop: asleep for %d minutes' % a[0])

            def wake():
                self.asleep, self.app_since = False, self.now()
                self.trace('laptop: awake')
            self.after(a[0] * 60, wake, 'wake')
        elif name == 'host down':
            h.down = True
            self.trace('host: not reachable for %d minutes' % a[0])
            self.after(a[0] * 60, lambda: setattr(h, 'down', False), 'host back')
        elif name == 'bot down':
            self.landing_down = True
            self.after(a[0] * 60, lambda: setattr(self, 'landing_down', False), 'bot back')
        elif name == 'box down':
            box, minutes, dead = a
            self.workers_down.add(box)
            self.trace('machine %s: not reachable for %d minutes%s' % (box, minutes, ', and it restarts' if dead else ''))
            for x in self.agents.values():
                if dead and x.machine.machine == box and not x.over:
                    x.die('its machine went down')
            self.after(minutes * 60, lambda: self.box_back(box), 'box back')
        elif name in ('crash', 'race', 'busy'):
            self.plan = name, a[0], a[1]
        elif name == 'away':
            back = self.reviewers.away[a[0]] = self.now() + timedelta(minutes=a[1])
            self.desk['away-' + a[0]] = dict(kind='availability', subject=None, asked=None, facts=dict(person=a[0], status='away', until=format_time(back)))
        elif name == 'pause':
            for goal in list(self.goal_ids.values())[:1]:
                status, _ = self.person.post('/api/goals/%s/pause' % goal, dict(stop_agent=a[0]), 'pauses the goal')
                view = self.goal_view(goal) if status == 200 and a[0] and self.app else None
                if view and view['run']:
                    self.stop_asked([x.id for x in self.agents.values() if x.request['run'] == view['run']['id']])
                self.after(a[1] * 60, lambda: self.resume(goal), 'resume')
        elif name == 'desk':
            item = a[0]
            self.desk[item['id']] = dict(kind=item['kind'], subject=dict(project=item['project']), asked=item.get('asked'), facts=item['facts'])
        elif name == 'stop agent':
            x = next((x for x in self.agents.values() if x.working), None)
            if x and self.app:
                self.person.post('/api/runs/%s/stop' % x.request['run'], dict(attempt=x.id), 'stops an agent')
        elif name == 'run now' and self.schedule_ids:
            self.by_hand.append(self.now())
            self.person.post('/api/schedules/%s/run_now' % list(self.schedule_ids.values())[0], dict(request_id=self.person.new_id()), 'runs the brief now')

    def resume(self, goal):
        status, answer = self.person.post('/api/goals/%s/resume' % goal, {}, 'resumes the goal')
        if status in (None, 503, 500):
            self.after(120, lambda: self.resume(goal), 'resume')

    def box_back(self, box):
        self.workers_down.discard(box)
        self.back_at = dict(self.back_at, **{box: self.now()})

    def finished(self):
        mine = [p for p in self.host.pulls.values() if p['author'] == ME]
        return all(p['state'] != 'open' for p in mine) and self.set_up() and all(self.goal_over(g) for g in self.goal_ids.values()) and not self.watches

    def goal_over(self, g):
        view = self.goal_view(g) if self.app else None
        return view is not None and view['status'] in ('done', 'stopped')

    def run(self):
        """Trouble first. Then calm: everything works, the person deals with every card. Whatever still does not finish is stuck."""
        self.begin()
        self.trouble()
        until = self.now() + timedelta(hours=self.p['hours'])
        while self.now() < until:
            self.move(60)
        self.calm, self.plan = True, None
        self.host.down = self.landing_down = self.asleep = False
        self.app_since = self.now()
        for box in list(self.workers_down):
            self.box_back(box)
        self.reviewers.away.clear()
        for i in [i for i in self.desk if i.startswith('away-')]:
            self.desk.pop(i)
        self.p.update(launch_refused=0, launch_reply_lost=0)
        self.open_app()
        self.trace('--- calm from here')
        self.progress, last = self.now(), self.now() + timedelta(days=4)
        while not self.finished() and self.now() < last:
            if self.now() - self.progress > timedelta(hours=6):
                self.stuck()
                break
            self.move(60 if self.watches or any(a.working for a in self.agents.values()) else 240)
        else:
            if not self.finished():
                self.stuck()
        self.final()

    def stuck(self):
        rows = []
        h = self.host
        for p in h.pulls.values():
            if p['author'] == ME and p['state'] == 'open':
                rows.append('#%d on %s, checks %s, %s, %s%s' % (
                    p['n'], p['base'], h.checks(p['head']), 'approved' if h.approved(p) else 'not approved, asked ' + (', '.join(p['requested']) or 'nobody'),
                    'can merge' if h.healthy(p) else 'cannot merge',
                    ', changes wanted' if any(r['state'] == 'CHANGES_REQUESTED' for r in h.verdicts(p).values()) else ''))
        for g in self.goal_ids.values():
            v = self.goal_view(g) if self.app else None
            if v and v['status'] not in ('done', 'stopped'):
                rows.append('goal %s: %s, %s; questions %s' % (v['title'], v['status'], v['detail'][:200], [q['title'] for q in v['questions']]))
        inbox = self.call('GET', '/api/inbox')[1] or {}
        self.lines += ['card in full: ' + lane + ' ' + str(c) for lane in ('today', 'watch', 'held', 'set_aside', 'quiet') for c in inbox.get(lane) or ()]
        rows += ['card %s: %s [%s] can %s' % (c['kind'], c['title'], c['details'].get('action'), c['actions']) for c in self.today]
        self.bug('stuck', '\n    '.join(rows[:14]))

    def final(self):
        """What must be true at the end."""
        h = self.host
        for name, g in self.goal_ids.items():
            v = self.goal_view(g) if self.app else None
            stack = next((s for s in self.p['stacks'] if s['id'] == name), None)
            if stack is None:
                x = next(x for x in self.p['lists'] if x['id'] == name)
                missing = [t for t in x['tasks'] if t not in self.built and t not in self.skipped]
                if v and v['status'] == 'done' and missing:
                    self.bug('a list says it is done while steps are missing', '%s: %s' % (v['title'], missing))
                self.stats['lists finished'] += bool(v) and v['status'] == 'done'
                continue
            if v and v['status'] == 'done':
                left = [n for n in stack.get('listed') or stack['pulls'] if h.pulls[n]['state'] == 'open']
                if left:
                    self.bug('a goal says it is done while work is open', '%s: %s' % (v['title'], left))
        for at, what, n in h.log:
            if what.startswith('merge asked by') and not re.search('the person|the host|' + '|'.join(self.p.get('others') or ['-']), what):
                self.bug('something merged by itself', '%s #%s' % (what, n))
        if 'stuck' in self.found:
            return
        self.leftovers()
        for a in self.agents.values():      # Nobody waits forever.
            if a.asking and not a.over and self.now() - a.asked_at > timedelta(minutes=30):
                self.bug('an agent is left waiting at the end', '%s asks “%s”' % (a.id, a.asking['text']))
        self.schedules()
        self.plans()

    def leftovers(self):
        until = self.now() + timedelta(minutes=45)
        while self.now() < until:
            self.move(120)
        status, inbox = self.call('GET', '/api/inbox')
        for c in (inbox or {}).get('today', ()) if status == 200 else ():
            ns = [int(m) for e in c['evidence'] for m in re.findall(r'#(\d+)$', e['external_id'])]
            if ns and all(self.host.pulls[n]['state'] != 'open' for n in ns):
                self.bug('a card stays about finished work', '%s (%s)' % (c['title'], c['kind']))
        if status == 200 and inbox['today']:
            self.stats['cards left'] += len(inbox['today'])

    def schedules(self):
        for x in self.p.get('schedules', ()):
            runs = {a.request['run'] for a in self.agents.values() if a.brief and a.request['subject'].get('project') == x['project']}
            self.stats['briefs'] += len(runs)
            first = {}
            for a in self.agents.values():
                if a.brief and a.request['subject'].get('project') == x['project']:
                    first.setdefault(a.request['run'], a.created if a.id.endswith('.1') else None)      # None: started again by the person.
            times = sorted(t for t in first.values() if t and not any(timedelta(0) <= t - b < timedelta(minutes=2) for b in self.by_hand))
            every = x['times'].get('every_minutes', 1440)
            for a, b in zip(times, times[1:]):
                if b - a < timedelta(minutes=every / 2 - 5):
                    self.bug('a schedule started twice for one time', '%s at %s and %s, every %d minutes' % (x['request_id'], a, b, every))

    def plans(self):
        for plan in self.p.get('plans', ()):
            status, state = self.call('GET', '/api/state', query=dict(project=plan['project']))
            if status != 200:
                continue
            order = state['merge_order'] if 'merge_order' in state else None
            if order is None:
                return self.bug('sim: no merge order in the state', str(list(state))[:300])
            left = {i['ref']: i for i in order['items']}
            for item in plan['plan']['items']:
                n = int(item['pull_request'].rpartition('#')[2]) if item.get('pull_request') else None
                ref = plan['plan']['id'] + '/' + item['id']
                if n and self.host.pulls[n]['state'] == 'merged' and ref in left:
                    self.bug('the merge order still lists merged work', '%s #%d' % (ref, n))
