"""The person who uses the app, and the colleagues around them. All of them are scripts.

The person knows only what the app shows. They look at Today, do what each card says on the code host or in the app,
and never press "Check now". What a careful person would find out by looking (did that agent really stop?) they do find out.
"""
import re
from datetime import timedelta
from .host import ME

NOTE = 'I looked: nothing was pushed twice, and it is safe to go on.'


def number_of(card):
    for e in card['evidence']:
        m = re.search(r'#(\d+)', e['external_id'])
        if m:
            return int(m[1])
    return None


class Reviewers:
    """Colleagues who review what they are asked to, after a while."""

    def __init__(self, world):
        self.w, self.away = world, {}
        self.seen = {}

    def tick(self):
        w, h = self.w, self.w.host
        for p in h.pulls.values():
            if p['state'] != 'open' or p['draft']:
                continue
            for who in list(p['requested']):
                if who == ME or self.away.get(who, w.now()) > w.now():
                    continue
                key = p['n'], who, p['head']
                if key in self.seen:
                    continue
                self.seen[key] = True
                wait = w.rng.uniform(1, 10) if w.calm else w.rng.choice((2, 20, 90, 240)) * w.rng.random()
                w.after(wait * 60, lambda p=p, who=who: self.review(p, who), 'review')

    def review(self, p, who):
        h, w = self.w.host, self.w
        if p['state'] != 'open' or who not in p['requested'] or self.away.get(who, w.now()) > w.now():
            self.seen = {k: v for k, v in self.seen.items() if k[:2] != (p['n'], who)}
            return
        if h.checks(p['head']) != 'passing':
            w.after(600, lambda: self.review(p, who), 'review')
            return
        self.seen = {k: v for k, v in self.seen.items() if k[:2] != (p['n'], who)}     # They look again when asked again.
        if not w.calm and p.get('rounds', 0) < 2 and w.rng.random() < w.p.get('picky', 0.2):
            p['rounds'] = p.get('rounds', 0) + 1
            p['addressed'] = False
            return h.review(p['n'], who, 'CHANGES_REQUESTED')
        h.review(p['n'], who, 'APPROVED')


class Person:
    def __init__(self, world):
        self.w, self.serial, self.refused = world, 0, {}
        self.acted = {}         # card ID -> evidence key last acted on, so that a careful person does not do things twice.
        self.did = {}
        self.unknown = {}

    def new_id(self):
        self.serial += 1
        return 'bot-%d-%d' % (self.w.seed, self.serial)

    # Looking

    def look(self):
        w = self.w
        status, inbox = w.call('GET', '/api/inbox')
        if inbox is None:
            return False
        if status != 200:
            if status != 503:
                w.bug('Today cannot be read', '%s %s' % (status, str(inbox)[:300]))
            return False
        w.saw(inbox)
        did = False
        cards = [c for c in inbox['today']]
        if not w.calm:      # Not everything at once.
            w.rng.shuffle(cards)
            if w.p.get('decides_late') and w.rng.random() < 0.7:        # The decision before the agent's question.
                cards.sort(key=lambda c: c['kind'] != 'decision')
            cards = cards[:w.rng.randint(1, 6)]
        for card in cards:
            before = len(w.host.log), w.writes()
            self.handle(card)
            if (len(w.host.log), w.writes()) != before:
                did = True
            if w.app is None:
                return True
        return did

    def act(self, card, action, **body):
        """Press a button on a card, with all the ways in which people press buttons."""
        w = self.w
        request = dict(body, request_id=self.new_id(), evidence_key=card['evidence_key'])
        if card.get('decision'):
            request['decision'] = card['decision']['key']
        path = '/api/cards/%s/%s' % (card['id'], action)
        status, answer = w.call('POST', path, request)
        if action == 'answer':
            w.sent(card, body['text'], status, answer, self.ticked(card, body))
        if action == 'retry' and card['decision']['action'] == 'answer':
            w.sent(card, card['decision']['answer'], status, answer)
        said = ' (%s)' % body.get('text', body.get('until', ''))[:40] if body else ''
        self.count(card['id'], '%s on “%s”' % (action, card['title'][:100]), status, answer)
        w.trace('person: %s on “%s”%s -> %s%s' % (action, card['title'][:70], said, status,
                                                '' if status == 200 else ' ' + str((answer or {}).get('error'))[:160]))
        if status in (None, 503, 500):      # The page says that it is not known whether it arrived, so they press again later.
            w.after(120, lambda: self._again(card, path, request, action), 'press again')
        elif status == 200 and action != 'retry' and w.rng.random() < w.p.get('double', 0.1):
            again, _ = w.call('POST', path, request)
            if again not in (200, None, 503):
                w.bug('a repeated press was refused', '%s on “%s”: %s %s' % (action, card['title'][:80], again, str(_)[:200]))
        return status, answer

    def count(self, where, what, status, answer):
        """While all is calm, nothing that the app offers may fail again and again."""
        if status is None or not self.w.calm:
            return
        self.refused[where] = 0 if status == 200 else self.refused.get(where, 0) + 1
        if self.refused[where] >= 4:
            self.w.bug('a button that keeps failing', '%s: %s' % (what, answer.get('error')))

    def ticked(self, card, body):
        """The questions of other agents that this answer was given to with a tick."""
        picked = {a['card'] for a in body.get('also') or ()}
        return [s['question'] for s in card.get('same_question') or () if s['card'] in picked]

    def _again(self, card, path, request, action):
        status, answer = self.w.call('POST', path, request)
        self.count(card['id'], '%s on “%s”' % (action, card['title'][:100]), status, answer)
        self.w.trace('person: pressed %s again -> %s %s' % (action, status, '' if status == 200 else str((answer or {}).get('error'))[:120]))
        if action == 'answer':
            self.w.sent(card, request['text'], status, answer, self.ticked(card, request))

    def post(self, path, body, what):
        status, answer = self.w.call('POST', path, body)
        self.count(path, what, status, answer)
        if status == 200 and re.fullmatch(r'/api/runs/[^/]+/(force_)?stop', path):
            self.w.stop_asked([body['attempt']])
        self.w.trace('person: %s -> %s%s' % (what, status, '' if status == 200 else ' ' + str((answer or {}).get('error'))[:160]))
        return status, answer

    # Doing what a card says

    def handle(self, card):
        w, d = self.w, card['details']
        if 'retry' in card['actions']:      # “Send again”: it is not known whether the answer arrived.
            return self.act(card, 'retry')
        if not w.calm and w.rng.random() < w.p.get('puts_off', 0.05) and 'defer' in card['actions']:
            from clock import format_time
            return self.act(card, 'defer', until=format_time(w.now() + timedelta(minutes=w.rng.choice((30, 120)))))
        if card['kind'] == 'goal':
            return self.goal(card)
        if card['kind'] == 'run':
            return self.run(card)
        action = d.get('action')
        n = number_of(card) if card['kind'] in ('fix', 'merge', 'review', 'route', 'wait') else None
        if action == 'merge' and card['kind'] == 'merge':
            return self.merge(n, card)
        if action == 'merge':
            for i in d.get('items', ()):
                m = re.search(r'#(\d+)', i.get('pull_request') or '')
                if m:
                    self.merge(int(m[1]), card)
            return None
        asked = re.match(r'Ask (.+) to look at', card['title'])
        if n and asked:      # An agent answered the review, so the reviewer has to look again.
            if not self._just_did(n) and w.host.pulls[n]['state'] == 'open':
                for who, r in w.host.verdicts(w.host.pulls[n]).items():
                    if r['state'] == 'CHANGES_REQUESTED':
                        w.host.request(n, who)
            return None
        if action == 'fix' and n:
            return self.fix(card, n)
        if action == 'route' and n:
            return self.route(card)
        if action == 'review' and card['kind'] == 'review':
            return w.host.review(n, ME, 'APPROVED')
        if action in ('decide', 'answer') and 'answer' in card['actions']:
            return self.decide(card)
        if action in ('nudge', 'route', 'find_owner') and card['kind'] in ('dependency', 'decision', 'request'):
            return self.nudge(card)
        if action == 'do':
            status, _ = self.act(card, 'done')
            if status == 200:
                w.settle_desk(card)
            return None
        if action == 'check' and 'done' in card['actions']:
            return self.act(card, 'done')
        if 'done' in card['actions']:
            self.unknown[card['title'][:60]] = action
            return self.act(card, 'done', note='Dealt with elsewhere')
        self.unknown[card['title'][:60]] = action
        return None

    def merge(self, n, card):
        w, p = self.w, self.w.host.pulls[n]
        if p['state'] == 'open' and not p['queued']:
            if p['base'] != 'main':
                below = w.host.below(p)
                w.told_to_merge(card, p, below)
                if below['state'] != 'open':        # A careful person sees it, moves the base and rebases.
                    w.host.push(n, 'the person')
                return None
            if w.rng.random() < w.p.get('auto_merge', 0):
                p['auto'] = True
                w.host._touch(p)
                return w.host.note('set to merge by itself', n)
            w.host.try_merge(n, 'the person')

    def fix(self, card, n):
        """A pull request of theirs that no goal looks after: start an agent, or do it by hand."""
        w, h, p = self.w, self.w.host, self.w.host.pulls[n]
        if p['state'] != 'open' or p['queued'] or self._just_did(n):
            return None
        if 'start_agent' in card['actions'] and (w.p.get('delegates', 0.5) > w.rng.random()) and not card['runs']:
            return self.act(card, 'start_agent', goal='Work on #%d: %s' % (n, card['title'][:200]))
        if any(r['status'] in ('queued', 'running', 'waiting_for_person', 'lost') for r in card['runs']):
            return None
        return self.repair(n, card['title'])

    def _just_did(self, n):
        """Pull requests are read every 15 minutes, so a card may lag. Nobody does the same thing twice within that."""
        if self.w.now() - self.did.get(n, self.w.start_time - timedelta(days=1)) < timedelta(minutes=20):
            return True
        self.did[n] = self.w.now()
        return False

    def repair(self, n, title=''):
        """By hand, and correctly."""
        w, h, p = self.w, self.w.host, self.w.host.pulls[n]
        if p['state'] != 'open' or p['queued']:
            return None
        asked = [who for who, r in h.verdicts(p).items() if r['state'] == 'CHANGES_REQUESTED']
        c = h.commits[p['head']]
        if w.now() - max(p['updated'], c['checks_at']) < timedelta(minutes=20):
            title = ''      # The app reads the code host every 15 minutes, so its card may be about an earlier state.
        if c['flaky']:
            h.rerun(n)
        elif not h.healthy(p) or asked and not p.get('addressed'):
            if any(n == m for a in self.w.agents.values() if a.working for m, _ in a.rows):
                return None
            h.push(n, 'the person', broken=False)
        elif not h.approved(p) and not p['requested'] and not asked:
            if title:
                w.bug('a card says to fix what is fixed, and not that nobody is asked to approve it',
                      '“%s”. #%d passes, merges cleanly, and lost its approval' % (title, n))
            h.request(n, w.rng.choice([r for r in h.verdicts(p) if h.verdicts(p)[r]['state'] == 'DISMISSED'] or w.p['reviewers']))
        elif h.healthy(p) and h.approved(p):
            if title:
                w.bug('a card says to fix what is fixed, and not that it can be merged', '“%s”. #%d is approved, passes and merges cleanly' % (title, n))
            h.try_merge(n, 'the person')
        for who in asked:
            h.request(n, who)
        return None

    def route(self, card):
        w, d = self.w, card['details']
        gone = {who.casefold() for who, until in w.reviewers.away.items() if until > w.now()}
        here = [r for r in w.p['reviewers'] if r not in gone]
        for row in d.get('pull_requests') or [dict(external_id='#%d' % number_of(card))]:
            n = int(row['external_id'].rpartition('#')[2])
            p = w.host.pulls[n]
            if p['state'] == 'open' and here and not self._just_did(n):
                before = [r for r in w.host.verdicts(p) if r in here]
                w.host.request(n, (before or [w.rng.choice(here)])[0], instead_of=gone)

    def decide(self, card):
        w = self.w
        topic = next((t for t in w.topics if t['decision'] == card['details']['facts'].get('question')), None)
        waiting = topic and any(a.asking and a.asking['topic'] == topic['id'] for a in w.agents.values())
        if w.p.get('decides_late') and not w.calm and not waiting and w.minutes() < 300:
            return None
        text = '%s (said %d)' % (topic['answer'] if topic else 'Yes', self.serial)
        body = dict(text=text)
        same = card.get('same_question') or []
        ticked = [s for s in same if not s['linked'] and topic and s['question'] == topic['agent']]
        if ticked:
            body['also'] = [dict(card=s['card'], evidence_key=s['evidence_key']) for s in ticked]
        status, _ = self.act(card, 'answer', **body)
        if status == 200:
            w.settle_desk(card)

    def nudge(self, card):
        w = self.w
        item = next((i for i, o in w.desk.items() if any(e['external_id'] == i for e in card['evidence'])), None)
        self.act(card, 'defer', until=w.soon(60))
        if item:
            w.after(w.rng.uniform(5, 50) * 60, lambda: w.answer_desk(item, 'They answered'), 'a colleague answers')

    # Agents and goals

    def run(self, card):
        w = self.w
        run_id = card['evidence'][0]['external_id']
        if card['details'].get('action') == 'answer':
            question = card['details']['facts'].get('question')
            topic = next((t for t in w.topics if t['agent'] == question), None)
            before = card.get('answered_before') or []
            told = topic and any(s['decision'] and s['topic'] == topic['id'] and s['status'] == 200 for s in w.sent_answers)
            if told and not before and not w.calm:
                return None         # “I have answered that already.”
            text = before[0]['answer'] if before and topic and before[0]['question'] == topic['decision'] else '%s (said %d)' % (
                topic['answer'] if topic else 'The first one', self.serial)
            if w.rng.random() < 0.3:        # On the Agents page instead.
                status, view = w.call('GET', '/api/runs/' + run_id)
                if status == 200 and view['question'] and 'answer' in view['actions']:
                    body = dict(attempt=view['attempts'][-1]['id'], question=view['question']['id'], answer=text)
                    status, answer = self.post('/api/runs/%s/answer' % run_id, body, 'answers on the Agents page')
                    w.sent(card, text, status, answer)
                return None
            return self.act(card, 'answer', text=text)
        status, run = w.call('GET', '/api/runs/' + run_id)
        if status != 200:
            return None
        agent = w.agents.get(run['attempts'][-1]['id'])
        actions, body = run['actions'], dict(attempt=run['attempts'][-1]['id'])
        alive = agent is not None and not agent.over
        for name in ('force_stop', 'stop'):
            if alive and name in actions and agent.silent():
                return self.post('/api/runs/%s/%s' % (run_id, name), body, name + ' for a silent agent')
        if alive:
            return None         # It may come back by itself.
        for name in ('resume', 'start_again'):
            if name in actions and w.rng.random() < 0.7:
                return self.post('/api/runs/%s/%s' % (run_id, name), dict(body, note=NOTE), name + ' “' + run['goal'][:50] + '”')
        if 'close' in actions:
            return self.post('/api/runs/%s/close' % run_id, dict(body, outcome='abandoned', note=NOTE), 'closes “' + run['goal'][:50] + '”')
        if 'done' in card['actions']:
            return self.act(card, 'done')
        return None

    def goal(self, card):
        w = self.w
        goal_id = next(e['external_id'] for e in card['evidence'] if e['source'] == 'goals')
        status, goal = w.call('GET', '/api/goals/' + goal_id)
        if status != 200 or not goal['questions']:
            return None
        q = goal['questions'][0]
        ids = [c['id'] for c in q['choices']]
        w.asked_kinds[q['kind']] = w.asked_kinds.get(q['kind'], 0) + 1
        choice, after = self.choose(q, goal)
        if choice is None:
            return None
        if choice not in ids:
            choice = ids[0]
        label = next(c['label'] for c in q['choices'] if c['id'] == choice)
        note = 'Use the new name everywhere.' if choice == 'try_again' else None
        if w.rng.random() < 0.6 and not card.get('by_page'):
            status, _ = self.act(card, 'answer', text=label + ('. ' + note if note else ''))
        else:
            body = dict(question=q['id'], choice=choice)
            if note:
                body['note'] = note
            status, _ = self.post('/api/goals/%s/answer' % goal_id, body, 'answers “%s” with %s' % (q['title'][:70], label))
        if status == 200 and after:
            after()

    def may_have_begun(self, run):
        """Whether an agent worked on this run, or nobody could know because its machine did not answer when it was started."""
        w = self.w
        agents = [a for a in w.agents.values() if a.request['run'] == run]
        if any(a.box and a.over != 'called off' for a in agents):
            return True
        if any(attempt.startswith(run + '.') for attempt in w.unsure):
            w.stats['gave up, start unknown'] += 1
            return True
        return False

    def choose(self, q, goal):
        """(choice, what the person does besides), as the question suggests."""
        w, h, kind = self.w, self.w.host, q['kind']
        n = next((int(m) for m in re.findall(r'#(\d+)', q['title'])), None)
        if kind == 'gave_up':
            tried = [s for s in goal['history'] if s['action'] == q['about']['action'] and s['run']][:goal['guardrails']['attempts']]
            if tried and not any(self.may_have_begun(s['run']) for s in tried):
                w.bug('a goal gives up on work that no agent has begun', '“%s” %s (%s)' % (q['title'], q['why'], ', '.join(s['run'] for s in tried)))
            if goal['kind'] == 'build':
                left = next(t['text'] for t in goal['tasks'] if t['state'] == 'now')
                return ('try_again', None) if w.rng.random() < 0.7 else ('skip', lambda: w.skipped.add(left))
            p = h.pulls[n]
            if h.commits[p['head']]['flaky']:
                return 'leave', lambda: h.rerun(n)
            if w.rng.random() < 0.6:
                return 'try_again', None
            return 'leave', lambda: w.after(w.rng.uniform(1, 30) * 60, lambda: self.repair(n), 'the person repairs it')
        if kind == 'approval_lost':
            def ask():
                for m in {int(x) for x in re.findall(r'#(\d+)', q['title'])}:
                    p = h.pulls[m]
                    if p['state'] == 'open' and not h.approved(p):
                        for who in [r for r, v in h.verdicts(p).items() if v['state'] == 'DISMISSED']:
                            h.request(m, who)
            return 'noted', ask
        if kind == 'refused':
            def ask():
                p = h.pulls[n]
                if not h.approved(p) and p['state'] == 'open':
                    for who in h.verdicts(p) or [w.p['reviewers'][0]]:
                        h.request(n, who)
            return 'leave', ask
        if kind == 'gone':
            agent = w.agents.get(q['about'].get('attempt')) if q.get('about') else None
            if agent and not agent.over:
                agent.die('the person ended it by hand')
            return 'gone', None
        if kind == 'answered':
            p = h.pulls[n]
            if not p.get('addressed'):
                return 'address', None

            def ask():
                for who, r in h.verdicts(p).items():
                    if r['state'] == 'CHANGES_REQUESTED':
                        h.request(n, who)
            return 'answered', ask
        if kind == 'checks_stuck':
            return 'keep_waiting', lambda: h.rerun(n)
        return dict(stopped='carry_on', not_started='try_again', limit='carry_on', closed='drop', missing='drop', permission='allow', unread='keep_waiting',
                    unreadable='keep_waiting', problem='try_again', shared='stop', empty='keep_waiting').get(kind), None
