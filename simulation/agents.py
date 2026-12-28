"""Scripted coding agents. They follow the instructions they get literally, and misbehave when the dice say so."""
import json
import re
from datetime import timedelta
from runs_mailbox import Mailbox

ACTIONS = {'Fix the failed merge of': 'fix_merge', 'Resolve the conflicts of': 'fix_conflicts', 'Restack': 'restack', 'Fix the build of': 'fix_checks',
           'Address the review of': 'address_feedback'}


class Agent:
    def __init__(self, world, machine, request):
        self.w, self.machine, self.request, self.id = world, machine, request, request['attempt']
        self.box, self.over, self.working, self.silent_until, self.detail = None, None, False, None, 'Starting'
        self.asking, self.asked_at, self.queue, self.stopping = None, None, [], False
        self.created = world.now()
        p, rng = world.p.get('agent', {}), world.rng
        self.goal, self.context = request['goal'], (request.get('context') or '') + '\n' + (request.get('note') or '')
        self.action = next((a for words, a in ACTIONS.items() if self.goal.startswith(words)), None)
        self.rows = []          # (pull request, the commit it must still be at)
        if self.action:
            self.rows = [(int(n), head) for n, head in re.findall(
                r'^- \S+#(\d+): branch \S+, now at commit (\S+?),', request.get('context') or '', re.M)]
        if not self.action:
            m = re.match(r'Work on #(\d+)', self.goal)
            self.rows = [(int(m[1]), None)] if m else []
        self.step = self.goal.partition(': ')[2] if re.match(r'Step \d+ of \d+: ', self.goal) else None     # Of a list that the person approved.
        if self.step:
            self.action = 'build'
        self.brief = self.goal.startswith('Write the daily brief')
        good = world.calm
        chances = dict(good=10, crash=0, hang=0, fail=0, never=0, half=0)
        chances.update({k: p[k] for k in chances if k in p})
        self.manner = 'good' if good else rng.choices(list(chances), list(chances.values()))[0]
        self.names = rng.random() < p.get('names', 0.5)
        self.pauses = [] if good else self._questions(p)
        self.w.trace('agent %s on %s (%s): %s' % (self.id[-7:], machine.name, self.manner, self.goal[:90]))
        if self.manner != 'never':
            self._later(rng.uniform(1, 20) if good else rng.choice((2, 10, rng.uniform(1, 60))), self._begin)

    def _questions(self, p):
        rng, n = self.w.rng, 0
        while rng.random() < p.get('ask', 0) and n < 3:
            n += 1
        found = []
        for i in range(n):
            topic = rng.choice(self.w.topics) if self.w.topics and rng.random() < p.get('shared_topic', 0.6) else None
            text = topic['agent'] if topic else 'Which of the two spellings on shelf %d is right?' % rng.randint(1, 999)
            found.append(dict(id='q%d' % (i + 1), text=text, topic=topic and topic['id']))
        return found

    def _later(self, seconds, job):
        def run():
            if self.over:
                return
            if self.w.asleep and not self.machine.remote:       # The laptop is asleep, and so is everything on it.
                return self._later(60, job)
            job()
        self.w.after(seconds, run, 'agent')

    # Life

    def _begin(self):
        self.box = Mailbox(self.machine.directory(self.id), self.w.clock)
        if not self.box.begin('s-' + self.id.replace('.', '-')):
            self.over = 'called off'
            return
        self.working = True
        self.began = self.w.now()
        self._alone()
        if self.step:
            self.w.builds(self, self.step)
        self._next()

    def _alone(self):
        place = lambda agent: {(self.w.subject_of(n) or {}).get('stack') for n, _ in agent.rows} - {None} or (
            {agent.request['subject'].get('stack')} - {None} if agent.step else set())
        for other in self.w.agents.values():
            if other is self or not other.working:
                continue
            both = {n for n, _ in self.rows} & {n for n, _ in other.rows}
            by_goals = bool(self.action) + bool(other.action)
            if both:
                kind = 'two agents on one branch'
            elif by_goals and place(self) & place(other):       # Two that the person started side by side are their choice.
                kind = 'two agents on stacked branches'
            else:
                continue
            self.w.bug(kind + ('' if by_goals == 2 else ' (one from a card)'), '%s and %s: “%s” and “%s”' % (
                self.id, other.id, self.goal[:80], other.goal[:80]))

    def _next(self):
        """The next question, or the work."""
        if self._stop():
            return
        if self.pauses:
            q = self.pauses.pop(0)
            named = next((d['id'] for d in self.request.get('decisions') or [] if self.names and q['topic'] and
                          d['text'] == self.w.topic(q['topic'])['decision']), None)
            self.asking, self.asked_at = dict(q, waits_for=named), self.w.now()
            self.w.trace('agent %s asks: %s%s' % (self.id[-7:], q['text'], ' (waits for the decision)' if named else ''))
            return
        rng = self.w.rng
        length = rng.uniform(30, 600) if self.w.calm else rng.choice((rng.uniform(20, 300), rng.uniform(300, 2400)))
        if self.manner == 'crash':
            return self._later(length * rng.random(), lambda: self.die('crashed'))
        if self.manner == 'hang':
            quiet = rng.choice((180, 900, 7200, 10**7))
            self._later(length / 2, lambda: self._hang(quiet))
        self._later(length, self._work)

    def _hang(self, seconds):
        self.silent_until = self.w.now() + timedelta(seconds=seconds)
        self.w.trace('agent %s falls silent for %d minutes' % (self.id[-7:], seconds / 60))

    def silent(self):
        return self.silent_until is not None and self.w.now() < self.silent_until

    def beat(self):
        """Called before each round of the app, as if it had reported every few seconds."""
        if not self.working or self.silent() or self.w.asleep and not self.machine.remote:
            return
        if self.asking:
            answer = self.box.answer(self.asking['id'])
            if answer is not None:
                q, self.asking = self.asking, None
                self.w.arrived(self, q, answer)
                self.box.beat('Going on')
                return self._later(5, self._next)
            question = dict(id=self.asking['id'], text=self.asking['text'])
            if self.asking['waits_for']:
                question['waits_for'] = self.asking['waits_for']
            self.box.beat('Waiting for an answer', question)
        else:
            self.box.beat(self.detail)
        self._stop()

    def _stop(self):
        if self.working and not self.stopping and self.box.stop_requested():
            self.stopping, self.asking = True, None
            self._later(self.w.rng.uniform(2, 50), lambda: self.finish('stopped', 'Stopped as asked. Nothing is half done.'))
        return self.stopping

    # Work

    def _work(self):
        if self.stopping:
            return
        if self.silent():
            return self._later(60, self._work)
        h, rng = self.w.host, self.w.rng
        if self.manner == 'fail':
            return self.finish('failed', 'I could not run the tests: the tool is missing.')
        if self.brief:
            return self._write_brief()
        if self.step:
            if self.manner == 'half':
                return self.die('crashed half way')
            self.w.built[self.step] = self.id
            return self.finish('succeeded', 'Built, pushed and opened as a draft.')
        if not self.rows:
            return self.finish('succeeded', 'Nothing had to change.')
        rows = self.rows
        if self.manner == 'half':
            rows = rows[:max(1, len(rows) // 2)]
        elif len(rows) > 1 and not self.w.calm and rng.random() < 0.3:      # It pushes one after another, with time in between.
            return self._one_by_one(list(rows))
        said = None
        for i, row in enumerate(rows):
            ok, said = self._one(*row, first=i == 0)
            if not ok:
                return self.finish('failed' if i else 'succeeded', said)
        if self.manner == 'half':
            return self.die('crashed half way')
        self.finish('succeeded', said or 'Every branch builds.')

    def _one_by_one(self, rows, first=True):
        if self.stopping:
            return
        ok, said = self._one(*rows[0], first=first)
        if not ok:
            return self.finish('failed', said)
        if len(rows) == 1:
            return self.finish('succeeded', said)
        self._later(self.w.rng.uniform(10, 240), lambda: self._one_by_one(rows[1:], False))

    def _one(self, n, lease, first):
        """(went well, what to say about it)"""
        h, w = self.w.host, self.w
        p = h.pulls[n]
        c = h.commits[p['head']]
        who = 'agent ' + self.id
        if p['state'] != 'open':
            return False, '#%d is not open any more, so I pushed nothing.' % n
        if lease and p['head'] != lease:
            return False, '#%d is at another commit than I was told. Someone else changed it, so I pushed nothing.' % n
        w.before_push(self, p)
        action = self.action or 'any'
        able = w.calm or w.rng.random() < w.p.get('trivial', 0.8) or 'From the person' in self.context
        if action == 'fix_merge':
            if (p.get('failed') or {}).get('cause') == 'other':
                return False, 'It only lacks an approval. I pushed nothing.'
            if not h.missing(p['head'])['breaks'] and not c['broken'] and not h.missing(p['head'])['conflict']:
                return False, 'I found no failure. I pushed nothing.'
            if not able:
                return False, 'The way shelves are named changed on main. Someone must choose. I pushed nothing.'
            h.push(n, who, lease, broken=False)
            return True, 'The import had moved. One line changed.'
        if action == 'fix_checks':
            if c['flaky']:
                return False, 'The check itself is flaky. I pushed nothing.'
            if not able:
                return False, 'I tried and the test still fails. I pushed nothing.'
            h.push(n, who, lease, broken=False)
            return True, 'The test found a real mistake, now corrected.'
        if action == 'address_feedback':
            h.push(n, who, lease, stay=True)
            p['addressed'] = True
            return True, 'Changed what the reviewer asked for.'
        if action == 'any':
            h.push(n, who, broken=False)
            p['addressed'] = True
            return True, 'Repaired and pushed.'
        h.push(n, who, lease)
        return True, 'Restacked. Every branch builds.'

    def _write_brief(self):
        facts = re.findall(r'^(F\d+) \(', self.context, re.M)
        lines = ['STATUS: Work goes on.', 'TODAY: ' + (facts[0] + ' | It holds up the rest.' if facts else 'none | Nothing is open.')]
        lines += ['WEEK: %s | Soon.' % f for f in facts[1:3]]
        if self.w.rng.random() < 0.4:
            k = self.w.rng.randint(1, 4)
            lines.append('ASK: ' + json.dumps(dict(title='Send the count for shelf %d' % k, to='me', quote='Can you send the count for shelf %d?' % k,
                                                   link='https://docs.example.test/room#m%d' % k, **{'from': 'Tove Lind'})))
        self.finish('succeeded', '\n'.join(lines) if self.manner == 'good' else 'I had no time.')

    def finish(self, outcome, said):
        if self.over:
            return
        revision = self.request['subject'].get('revision')
        self.over, self.working, self.asking = outcome, False, None
        self.box.finish(outcome, said, revision)
        self.w.trace('agent %s %s: %s' % (self.id[-7:], outcome, said[:80].replace('\n', ' / ')))
        self.w.ended(self)

    def die(self, why):
        if self.over:
            return
        self.over, self.working, self.asking = why, False, None
        if self.box:
            self.box.close()
        self.w.trace('agent %s ended without a word: %s' % (self.id[-7:], why))

    def release(self):
        if self.box and not self.over:
            self.box.close()
