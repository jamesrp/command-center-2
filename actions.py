"""What the person decided about a card: answer, done, defer, not mine, hand off, start an agent, undo.

A decision covers one card with the evidence it had then. When that evidence
changes, the card comes back and says so. Nothing here sends a message, merges
or deploys. Only an answer to an agent or a goal is passed on, to the feature
that asked. See docs/ACTIONS.md.
"""
import re
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from datetime import timedelta
import inbox
import packet
import review_account
from clock import format_time, parse_time
from contracts import ContractError, digest, identifier
from inbox_rules import relative
from store import Conflict, StoreBusy, StoreError
from web import HttpError, json_response

LONGEST = 4000
CONTEXT_LIMIT = 15000       # What the runs feature accepts, with room to spare.
# The fields each action takes. True marks a required one.
FIELDS = {
    'answer': dict(text=True, also=False), 'done': dict(note=False), 'defer': dict(until=True, note=False), 'not_mine': dict(note=False),
    'hand_off': dict(to=True, note=False, until=False, packet=False),
    'start_agent': dict(goal=True, context=False, worker=False), 'undo': {}, 'retry': {}}
EVENTS = dict(answer='card.answered', done='card.done', defer='card.deferred', not_mine='card.not_mine', hand_off='card.handed_off',
              start_agent='card.agent_requested')
ACTION_OF = {kind: action for action, kind in EVENTS.items()}
WORKING = ('queued', 'running', 'waiting_for_person', 'lost')   # An agent may still be on it.
DECIDED = 'What you decided about this card changed in another window. Look at it again. Nothing was recorded.'
EVERYDAY = set('a an and any are as at be been but by can do does for from has have how i if in is it its me more my not of on one or our '
               'should so than that the their then there these they this to two use was we what when where which who why will with would you '
               'your after before'.split())
LONGEST_OFFERED, MOST_OFFERED = 500, 20     # The questions that a new agent is told about.
TRIES, PATIENCE = 3, 8      # When the store is busy: how often, and within how many seconds of a request. Each try waits up to five by itself.
MOST_ALIKE = 5      # How many questions that only read alike a card offers.
NOT_READ = ('An agent finished after this was last read, so the card may be out of date. You can start another agent once it has been read again. '
            'Refresh on Today does that now.')
PLACE = {'today': 0, 'watch': 1, 'held': 2, 'set_aside': 3}


def stream(card_id):
    return 'card:' + card_id


def fold(events):
    """The decision that stands for each card, or None.

    Something an agent already has, or may have, cannot be taken back. Undoing a later decision returns to it.
    """
    return history(events)[0]


def history(events):
    """(what fold() returns, every decision there ever was by key)"""
    standing, passed, known = {}, {}, {}
    for e in events:
        cid, p = e['payload']['card_id'], e['payload']
        if e['kind'] in ACTION_OF:
            standing[cid] = known[e['key']] = dict(p, key=e['key'], action=ACTION_OF[e['kind']], subject=e['subject'], at=e['at'], by=e['actor'],
                                                   delivered=not p['deliver'], sending=[], lapsed=None, run=None)
            continue
        decision, is_standing = known[p['decision']], (standing.get(cid) or {}).get('key') == p['decision']
        if e['kind'] == 'card.undone' and is_standing:
            standing[cid] = passed.get(cid)
        elif e['kind'] == 'card.lapsed':
            decision['lapsed'] = decision['lapsed'] or p['because']
        elif e['kind'] == 'card.delivery_started':
            decision['sending'].append(p['attempt'])
        elif e['kind'] == 'card.delivery_refused' and p['attempt'] in decision['sending']:
            settled = decision['sending'].index(p['attempt']) + 1
            decision['sending'] = decision['sending'][settled:] if p['never_taken'] else [a for a in decision['sending'] if a != p['attempt']]
        elif e['kind'] == 'card.delivered':
            decision.update(delivered=True, run=p.get('run'))
            passed[cid] = decision
            standing[cid] = standing.get(cid) or decision
    return standing, known


def words(text):
    """What a question is about: its numbers, and the beginnings of its less common words."""
    return {w if w.isdigit() else w.rstrip('s')[:5] for w in re.findall(r'\w+', text.casefold()) if w.isdigit() or len(w) > 1 and w not in EVERYDAY}


def alike(one, other):
    """Whether two questions may be the same. This is only good enough to ask the person, never to pass an answer on."""
    a, b = words(one), words(other)
    numbers = [{w for w in side if w.isdigit()} for side in (a, b)]
    if all(numbers) and numbers[0].isdisjoint(numbers[1]):
        return False
    least = min(len(a), len(b))
    return least > 0 and len(a & b) >= max(min(2, least), 0.6 * least)


LIMIT = threading.local()


@contextmanager
def within(seconds):
    """Everything inside shares this much time for more tries. An outer limit stands."""
    outer = getattr(LIMIT, 'until', None)
    LIMIT.until = time.monotonic() + seconds if outer is None else outer
    try:
        yield
    finally:
        LIMIT.until = outer


def patiently(job):
    """Do something that is safe to repeat. The person should not have to press again because another program was writing."""
    for tried in range(1, TRIES + 1):
        try:
            return job()
        except StoreBusy:
            if tried == TRIES or time.monotonic() >= LIMIT.until:
                raise
            time.sleep(0.1)


def question_of(card):
    return (card['details'].get('facts') or {}).get('question')


def rows(evidence):
    return [[e['source'], e['external_id'], e['version'], e['since']] for e in evidence]


def covers(decision, card):
    """Whether a decision still answers what the card asks now.

    New or changed evidence is a new question. So is a wait that has become the person's own step.
    Less evidence is not: a group of pull requests shrinks when one of them merges.
    """
    if any(row not in decision['evidence'] for row in rows(card['evidence'])):
        return False
    before, lane = decision['card'], card.get('inbox_lane', card['lane'])
    if decision['action'] == 'not_mine' or lane != 'today':
        return True
    return before['lane'] == 'today' and before['action'] == card['details'].get('action')


class NeverTaken(HttpError):
    """The receiver refused. It knows every key it took, so it did not take an earlier attempt either."""


class Actions:
    def __init__(self, app):
        self.app = app
        self._followed = set()      # Answers to agents that were compared with their decision. Only saves work.

    # Reading

    def cards(self, watched=True):
        """inbox.cards(app) with the person's decisions applied. Cards they dealt with come last, in lane "set_aside".

        watched=False if no person is looking.
        """
        return self.apply(inbox.cards(self.app), watched)[0]

    def apply(self, cards, watched=True):
        """Returns (cards, warnings). Without the decisions, every card is shown."""
        now, warnings = self.app.clock.now(), []
        try:
            decisions, ever = history(self.app.store.events(kind='card'))
        except StoreError as error:
            decisions, ever = {}, {}
            warnings.append(dict(code='DECISIONS_UNAVAILABLE', project_id=None, detail='What you decided about cards could not be read, so '
                                 'cards you already dealt with are shown again. ' + str(error)))
        runs, may_start, by_id = self._runs(warnings, watched)
        groups = {}
        for d in ever.values():
            groups.setdefault(d.get('because') or d['key'], []).append(d)
        shown = [self._show(card, decisions.get(card['id']), runs.get(card['id'], []), may_start, now, groups, by_id) for card in cards]
        self._find_same(shown, by_id)
        return sorted(self._fold_runs(shown, runs), key=lambda c: PLACE[c['lane']]), warnings    # A stable sort keeps the inbox's own order.

    def _runs(self, warnings, watched):
        """The runs started from each card, newest first, whether a worker can start another, and every run by ID."""
        if self.app.runs is None:
            return {}, False, {}
        try:
            view, found = self.app.runs.view(watched), {}
            for run in view['runs']:
                if run['card_id']:
                    found.setdefault(run['card_id'], []).append(dict(
                        id=run['id'], goal=run['goal'], status=run['status'], detail=run['detail'], created_at=run['created_at'],
                        ended_at=run.get('ended_at'), summary=run['result']['summary'] if run['result'] else None))
            return found, view['live'] and any(w['starts'] for w in view['workers']), {run['id']: run for run in view['runs']}
        except Exception as error:
            warnings.append(dict(code='RUNS_UNAVAILABLE', project_id=None, detail='Agents started from cards could not be read: '
                                 + (str(error) or type(error).__name__)))
            return {}, False, {}

    def answered_reviews(self):
        """Requested changes that an agent answered after the person started it to fix that card, in the form of a goal's facts.

        The agent was told of the request and succeeded, and the code is known to have changed while it worked.
        A request that came later is not in it.
        """
        events = self.app.store.events(kind='card')
        started = [d for d in history(events)[1].values() if d['action'] == 'start_agent' and d['run'] and d['card']['action'] == 'fix']
        runs = {r['id']: r for r in self.app.runs.view(watched=False)['runs']} if started and self.app.runs else {}
        still_open = {(o['source'], o['external_id']) for o in self.app.store.observations()
                      if o['kind'] == 'pull_request' and o['facts']['state'] == 'open'} if started else ()
        found = []
        for d in started:
            run = runs.get(d['run'])
            if not run or run['status'] != 'succeeded' or not run['result']:
                continue
            for source, external_id, version, since in d['evidence']:
                if (source, external_id) not in still_open:
                    continue
                past = self.app.store.observation_history(source, external_id)
                told = next((o for o in past if (o['version'], o['since']) == (version, since)), None)
                if told is None or past[0]['facts']['head'] == told['facts']['head']:
                    continue
                # If it was first read later, only the source's own time can tell that the push was not someone else's, afterwards.
                pushed = [o for o in past if o['since'] > told['since'] and o['facts']['head'] != told['facts']['head']]
                if not any(min(o['since'], o['changed_at'] or o['since']) <= run['ended_at'] for o in pushed):
                    continue
                found += [dict(source=source, external_id=external_id, person=r['person'], revision=r['revision'], at=r['at'], by='agent')
                          for r in told['facts']['reviewers'] or () if r['state'] == 'changes_requested' and (r['at'] or r['revision'])]
        return found

    def _show(self, card, decision, runs, may_start, now, groups, by_id):
        card = dict(card, inbox_lane=card['lane'], decision=None, earlier=None, runs=runs)
        working = [r['id'] for r in runs if r['status'] in WORKING]
        if decision:
            returned = None if decision['run'] in working else self._returned(decision, card, now)
            if returned:
                card['earlier'] = dict(self._describe(decision, now), returned_because=returned)
                if not decision['lapsed'] and not covers(decision, card):
                    self._lapse(decision, returned)
            else:
                card['decision'] = dict(self._describe(decision, now), shared=self._shared(card, decision, groups, by_id))
        if working or card['decision'] and decision['delivered']:
            card['lane'] = 'set_aside'
        card['actions'] = self._possible(card, may_start)
        card['no_agent_yet'] = NOT_READ if may_start and card['actions'] != ['retry'] and not self._at_work(card) and self._unread_work(card) else None
        return card

    def _shared(self, card, decision, groups, by_id):
        """The other cards that got this answer, and agents that got another one for the same decision."""
        found = {}
        for d in groups.get(decision.get('because') or decision['key'], ()):
            if d['card_id'] != card['id']:
                run_id = next((external for source, external, *_ in d['evidence'] if source == 'runs'), None)
                found[run_id or d['card_id']] = self._reached(d, run_id, by_id.get(run_id))
        if card['kind'] in ('run', 'goal') or decision['action'] != 'answer':
            return list(found.values())
        named, opened = dict(id=card['id'], text=question_of(card)), self._opened(card)
        for run in by_id.values():
            given, asks = next((a for a in run['answers'] if a['waits_for'] == named), None), run['question']
            if (given is None and asks and asks['waits_for'] == named and asks['answer'] is None and run['problem'] and not run['ended_at']
                    and run['id'] not in found):    # catch_up() passes the answer on when the machine is back.
                found[run['id']] = dict(card=None, run=run['id'], title=run['goal'], agent=True, where=run['where'],
                                        answer=decision['text'], state='held')
            if given is None or found.get(run['id'], {}).get('state', 'refused') != 'refused':
                continue
            same, now = given['answer'] == decision['text'], given['answered_at'] >= opened
            if not now and (same or run['ended_at']):
                continue        # It belongs to an earlier time that this was asked.
            found[run['id']] = dict(card=None, run=run['id'], title=run['goal'], agent=True, where=run['where'], answer=given['answer'],
                                    state=self._progress(run, given) if same else 'differs' if now else 'earlier')
        return list(found.values())

    @staticmethod
    def _opened(card):
        """Since when the card asks what it asks now."""
        return max(e['since'] or e['observed_at'] for e in card['evidence'])

    @staticmethod
    def _progress(run, given):
        """What became of an answer that was sent. Only an agent that was seen to go on has it for certain.

        cut_off means that the last try to reach its machine failed. Until one works, the answer may not even be there.
        """
        over = run['ended_at'] or not given['id'] == (run['question'] or {}).get('id')
        return 'arrived' if given['taken'] else 'sent' if over else 'cut_off' if run['problem'] else 'on_its_way'

    def _reached(self, decision, run_id, run):
        """Another card that got the same answer, and what became of it there."""
        given = next((a for a in reversed(run['answers'] if run else []) if (a['text'], a['answer']) == (decision.get('question'), decision.get('text'))), None)
        if run_id is None:
            state = 'settled'
        elif not decision['delivered']:
            state = 'unknown' if decision['sending'] else 'refused'
        else:
            state = self._progress(run, given) if given else 'sent'
        return dict(card=decision['card_id'], run=run_id, title=run['goal'] if run else decision['card']['title'], agent=run_id is not None,
                    where=run and run['where'], answer=decision.get('text'), state=state)

    # One answer for every agent that waits for it

    @staticmethod
    def _about(card, by_id):
        """What is asked, as [card ID, question]. An agent that waits for a decision asks the same as that decision's card.

        That holds only while the decision still has the words that the agent was told.
        """
        run = by_id.get(card['evidence'][0]['external_id']) if card['kind'] == 'run' else None
        named = run and run['question'] and run['question']['text'] == question_of(card) and run['question'].get('waits_for')
        return [named['id'], named['text']] if named else [card['id'], question_of(card)]

    def _find_same(self, cards, by_id):
        """Note on each open question who else asks it: "linked" if the agent named it, otherwise it only reads alike.

        What fits one project may not fit another, so across projects it is only ever offered, and says which project it is from.
        """
        titles = {}

        def elsewhere(other, card):
            project = other['subject']['project']
            if project == card['subject']['project']:
                return None
            if project not in titles:
                titles[project] = self.app.project_facts(project).get('title') or project
            return titles[project]
        asks, answered = [], []
        for card in cards:
            card.update(same_question=[], answered_before=[], about=None)
            if card['kind'] == 'goal' or not question_of(card):     # A goal takes only its own choices.
                continue
            card['about'] = self._about(card, by_id)
            if 'answer' in card['actions']:
                asks.append(card)
            if card['decision'] and card['decision']['action'] == 'answer':
                answered.append(card)
        asks.sort(key=self._opened, reverse=True)       # The newest first, wherever only some are shown.
        answered.sort(key=lambda c: c['decision']['at'], reverse=True)
        for card in asks:
            for other in asks:
                if other is card or not self._is_open(other) or 'run' not in (card['kind'], other['kind']):
                    continue
                linked = card['about'] == other['about'] and card['subject']['project'] == other['subject']['project']
                if linked or alike(card['about'][1], other['about'][1]) or alike(question_of(card), question_of(other)):
                    run = by_id.get(other['evidence'][0]['external_id']) if other['kind'] == 'run' else None
                    card['same_question'].append(dict(card=other['id'], evidence_key=other['evidence_key'], question=question_of(other),
                                                      agent=run and run['goal'], where=run and run['where'],
                                                      linked=linked, project=elsewhere(other, card)))
            card['same_question'] = [s for s in card['same_question'] if s['linked']] + sorted(
                (s for s in card['same_question'] if not s['linked']), key=lambda s: s['project'] is not None)[:MOST_ALIKE]
            if card['kind'] == 'run' and not card['decision']:
                run = by_id.get(card['evidence'][0]['external_id'])
                follows = ((run and run['question'] or {}).get('follows') or {}).get('id')
                before = [a for a in answered if a is not card and (a['id'] == follows or alike(question_of(a), question_of(card)))]
                before.sort(key=lambda a: (a['id'] != follows, a['subject']['project'] != card['subject']['project']))
                card['answered_before'] = [dict(question=question_of(a), answer=a['decision']['answer'], project=elsewhere(a, card))
                                           for a in before[:MOST_ALIKE]]

    def open_decisions(self, project):
        """The questions that a new agent in this project may turn out to need as well. First the one that it is started from."""
        found = [c for c in self.cards()
                 if c['subject']['project'] == project and c['kind'] not in ('run', 'goal') and question_of(c)
                 and c['details'].get('action') in ('answer', 'decide') and (c['decision'] or {}).get('action') in (None, 'defer', 'start_agent')
                 and len(question_of(c)) <= LONGEST_OFFERED and all(e['source'] != 'signals' for e in c['evidence'])]
        found.sort(key=lambda c: not (c['decision'] and c['decision']['action'] == 'start_agent'))
        return [dict(id=c['id'], text=question_of(c)) for c in found[:MOST_OFFERED]]

    def _pass_on(self, decision, actor):
        """Give an answer to every other card that asks the same: those that say so, and those that the person picked.

        Returns False if the store was in the way. Then it stops, because the others would have to wait as well.
        """
        picked = [(a['card'], a['evidence_key']) for a in decision.get('also') or ()]
        for card in self.cards():
            if (card['id'] != decision['card_id'] and card['about'] and self._is_open(card)
                    and (card['about'] == decision['about'] and card['subject']['project'] == decision['subject']['project'] or (card['id'], card['evidence_key']) in picked)):
                if not self._copy(card, decision['text'], decision['key'], actor, (decision['card_id'], decision['key'])):
                    return False
        return True

    def _copy(self, card, text, because, actor, source=None):
        """Record the answer on one more card. If that fails, the card stays in Today and says so itself.

        source is the (card ID, decision key) that it is copied from. Nothing is copied once that decision was taken back.
        Returns False if only the store was in the way, so that another try can help.
        """
        body = dict(text=text, evidence_key=card['evidence_key'], origin='same-question',
                    request_id='same-' + digest([because, card['id'], card['evidence_key']])[:20])
        if card['decision']:
            body['decision'] = card['decision']['key']
        try:
            self.act(card['id'], 'answer', body, actor, because=because, source=source)
        except Conflict:
            return True
        except StoreError:
            return False
        except HttpError as error:
            return error.status != 503
        return True

    def catch_up(self, view):
        """Answer agents that began to wait after the person had decided, and decisions that were settled on the Agents page.

        Each copy is made once, so nothing is repeated after an undo. If the store is in the way, the rest waits for the next round:
        this runs on the thread that watches all agents.
        """
        with within(0):
            self._catch_up(view)

    def _catch_up(self, view):
        for run in view['runs']:
            for given in run['answers']:
                if given['waits_for'] and (run['id'], given['attempt'], given['id']) not in self._followed:
                    if not self._settle(run, given):
                        return
                    self._followed.add((run['id'], given['attempt'], given['id']))
            question = run['question']
            if question and question['waits_for'] and question['answer'] is None and not run['ended_at'] and self._decided(question['waits_for']):
                if not self._tell(run, question['waits_for']):
                    return

    def _settle(self, run, given):
        """Take an answer that an agent got as the answer to the decision that it named. Returns False if it has to be tried again."""
        found = inbox.read(self.app)
        cards, warnings = self.apply(found['cards'], watched=False)
        if any(w['code'] in ('STORE_UNAVAILABLE', 'DECISIONS_UNAVAILABLE') for w in found['warnings'] + warnings):
            return False
        decided = self._find(cards, given['waits_for'])
        # An answer from before the decision was opened, or was last decided on, does not settle it.
        if decided and self._is_open(decided) and given['answered_at'] >= max(self._opened(decided), (decided['decision'] or {}).get('at', '')):
            return self._copy(decided, given['answer'], self._answered_by(run, given), None)
        return True

    def _tell(self, run, named):
        """Give an agent that waits now the answer to the decision that it named. Returns False if the store was in the way."""
        cards = self.cards(watched=False)
        decided = self._find(cards, named)
        card = next((c for c in cards if c['kind'] == 'run' and c['evidence'][0]['external_id'] == run['id']), None)
        given = decided and decided['decision']
        if given and given['action'] == 'answer' and card and self._is_open(card) and card['about'] == decided['about']:
            return self._copy(card, given['answer'], given['because'] or given['key'], given['by'], (decided['id'], given['key']))
        return True

    @staticmethod
    def _find(cards, named):
        return next((c for c in cards if c['id'] == named['id'] and question_of(c) == named['text']), None)

    def _decided(self, named):
        """Whether the person answered this decision, as far as its own record tells."""
        decision = fold(self.app.store.events(stream=stream(named['id']))).get(named['id'])
        return bool(decision) and decision['action'] == 'answer' and decision.get('question') == named['text'] and not decision['lapsed']

    def _answered_by(self, run, question):
        """The key of the decision that answered this run, or a name for an answer from the Agents page."""
        for d in history(self.app.store.events(kind='card'))[1].values():
            if d['action'] == 'answer' and d.get('question') == question['text'] and ['runs', run['id']] in [row[:2] for row in d['evidence']]:
                return d.get('because') or d['key']
        return 'run:' + run['id'] + ':' + question['id']

    @staticmethod
    def _is_open(card):
        """Nobody answered it yet. One that was put off still waits."""
        return 'answer' in card['actions'] and not (card['decision'] and card['decision']['action'] == 'answer')

    def _returned(self, decision, card, now):
        """Why the card needs the person again in spite of this decision, or None."""
        if not covers(decision, card):
            return self._news(decision, card)
        if decision['lapsed']:
            return decision['lapsed']
        if decision['run']:
            return 'The agent is no longer working on it.' if self.app.runs else 'Agent runs cannot be read now.'
        if decision.get('until') and parse_time(decision['until']) <= now:
            return 'That time is up.'
        again = card['details'].get('ask_again')
        if again and decision['action'] in ('done', 'hand_off') and not decision.get('until') and parse_time(decision['at']) + timedelta(days=again) <= now:
            return 'Another ' + str(again) + ' days have passed without an answer.'
        return None

    def _lapse(self, decision, because):
        """Remember that the card came back, so the decision does not hide it again if the news goes away."""
        try:
            with self.app.store.transaction() as tx:
                now = fold(tx.events(stream=stream(decision['card_id']))).get(decision['card_id'])
                if now and now['key'] == decision['key'] and not now['lapsed']:
                    self._note(tx, decision, 'lapsed', decision['key'] + ':lapsed', because=because)
        except StoreError:
            pass        # The card is shown either way. The next read tries again.

    def _note(self, tx, decision, kind, key, actor=None, **extra):
        """Record what happened to a decision."""
        tx.append(dict(key=key, kind='card.' + kind, stream=stream(decision['card_id']), subject=decision['subject'], at=format_time(tx.now),
                       actor=actor or decision['by'],
                       payload=dict(card_id=decision['card_id'], decision=decision['key'], evidence_key=decision['evidence_key'], **extra)))

    def _describe(self, d, now):
        what = dict(answer='You answered: ' + d.get('text', ''), done='You marked this done', defer='You put this off',
                    not_mine='You said this is not yours', hand_off='You handed this to ' + d.get('to', ''),
                    start_agent='You started an agent on this')[d['action']]
        if not d['delivered']:
            answer, maybe = d['action'] == 'answer', bool(d['sending'])
            what = ('Your answer may not have arrived: ' if maybe else 'Your answer is saved, but was not accepted: ') + d['text'] if answer else \
                'You asked for an agent, and it is not known whether it started' if maybe else 'You asked for an agent, but it has not started'
        return dict(key=d['key'], action=d['action'], text=what, ago=relative(now, parse_time(d['at'])).replace('now', 'just now'), at=d['at'],
                    note=d.get('note'), to=d.get('to'), until=d.get('until'), run=d['run'], delivered=d['delivered'],
                    passed_on=d['deliver'] and d['delivered'], maybe_sent=bool(d['sending']) and not d['delivered'], reminder=d['reminder'],
                    origin=d['origin'], has_packet=bool(d.get('packet')), answer=d.get('text'), question=d.get('question'), because=d.get('because'), by=d['by'])

    def _news(self, decision, card):
        """What is different from the evidence the person decided on."""
        before = {(source, external): (version, since) for source, external, version, since in decision['evidence']}
        news = []
        for e in card['evidence']:
            known = before.get((e['source'], e['external_id']))
            if known == (e['version'], e['since']):
                continue
            changed = self._changed_facts(e, known) if known else None
            line = e['external_id'] + (' is new' if known is None else ' changed' + (' (' + ', '.join(changed) + ')' if changed else ''))
            if line not in news:
                news.append(line)
        if not news:
            return 'It now needs a different step from you.'
        more = len(news) - 3
        return 'Since then: ' + '; '.join(news[:3]) + ('; and ' + str(more) + ' more' if more > 0 else '') + '.'

    def _changed_facts(self, row, known):
        try:
            history = self.app.store.observation_history(row['source'], row['external_id'])
        except StoreError:
            return None
        old, new = (next((o['facts'] for o in history if o['version'] == version), None) for version in (known[0], row['version']))
        if old is None or new is None or known[0] == row['version']:
            return None
        return [name.replace('_', ' ') for name in new if new[name] != old.get(name)]

    def _receiver(self, card):
        return next((self.app.answer_receivers[e['source']] for e in card['evidence'] if e['source'] in self.app.answer_receivers), None)

    def _possible(self, card, may_start):
        """The actions that make sense for this card now, in the order a page should offer them."""
        action, from_agent = card['details'].get('action'), card['kind'] in ('run', 'goal')
        asks_for_agent = from_agent and action == 'answer'
        result, decision = [], card['decision']
        if decision and decision['maybe_sent']:
            return ['retry']        # Anything else could contradict what the agent already has.
        if decision and decision['passed_on'] and decision['action'] == 'answer':
            return []
        if decision and any(s['agent'] and s['state'] not in ('refused', 'earlier', 'held') for s in decision['shared']):
            return []       # The same holds when the answer went to an agent that asks this too.
        if decision and not decision['delivered']:
            result.append('retry')
        if action in ('answer', 'decide') and (not from_agent or self._receiver(card)):
            result.append('answer')
        if not asks_for_agent:
            result.append('done')       # Hiding an agent's question would leave it waiting unseen.
        result.append('defer')
        if not from_agent:
            result.append('not_mine')
        result.append('hand_off')
        if may_start and not from_agent and not self._at_work(card) and not self._unread_work(card):
            result.append('start_agent')
        if decision and not decision['passed_on']:      # An agent cannot forget an answer or a goal.
            result.append('undo')
        return result

    @staticmethod
    def _at_work(card):
        """Whether an agent does what this card asks for."""
        return bool(card['details'].get('agents')) or any(r['status'] in WORKING for r in card['runs'])

    @staticmethod
    def _unread_work(card):
        """Whether an agent may have done what this card asks for, because the facts are from before the end of its work."""
        read = max(e['observed_at'] for e in card['evidence'])
        return bool(card['details'].get('action') == 'fix' or card['details'].get('answered')) and any(
            r['status'] == 'succeeded' and (r['ended_at'] or '') > read for r in card['runs'])

    @staticmethod
    def _fold_runs(cards, runs):
        """The result of an agent started from a card belongs on that card, not on one of its own as well.

        Once that card is gone, the newest result stands for all: the earlier ones were on the card when the next agent was started.
        """
        replaced = {older['id'] for found in runs.values() for older, newer in zip(found[1:], found)
                    if older['ended_at'] and older['ended_at'] <= newer['created_at']}
        origin = {run['id']: (card, run) for card in cards for run in card['runs'] if run['status'] not in WORKING}

        def on_its_card(card):
            run_id = card['evidence'][0]['external_id'] if card['kind'] == 'run' else None
            home, run = origin.get(run_id, (None, None))
            if home is None:
                return run_id in replaced
            if home['lane'] == 'set_aside':     # Only a decision made after the end was made knowing the result.
                return bool(home['decision'] and run['ended_at'] and home['decision']['at'] >= run['ended_at'])
            return PLACE[home['lane']] <= PLACE[card['lane']]
        return [card for card in cards if not on_its_card(card)]

    # Deciding

    def act(self, card_id, action, body, actor=None, because=None, source=None):
        """Record one decision. Repeating a request_id changes nothing and returns the same answer.

        body needs request_id and the evidence_key that was shown, and decision if one was standing.
        because is the key of the decision that this one copies, for an answer that settles several cards.
        source is the (card ID, key) of a decision that must still stand.
        """
        with within(PATIENCE):
            return self._act(card_id, action, body, actor, because, source)

    def _act(self, card_id, action, body, actor, because, source):
        if action not in FIELDS:
            raise HttpError(404, 'Unknown action')
        request = self._check(action, body)
        actor = actor or (self.app.config.actor if self.app.config else 'person')
        key = stream(card_id) + ':' + request.pop('request_id')
        earlier = next((e for e in self.app.store.events(stream=stream(card_id)) if e['key'] == key), None)
        if action == 'retry':
            card = self._current(card_id, request)
            if 'retry' not in card['actions']:
                raise HttpError(409, 'There is nothing to send again.')
            return self._finish(card_id, card['decision']['key'], actor)
        if earlier is None:
            earlier = patiently(lambda: self._record(card_id, action, request, key, actor, because, source))
            self._know_results(card_id)
        elif earlier['payload']['request'] != self._digest(action, request):
            raise HttpError(409, 'This request was already used for something different. Nothing was done.')
        return self._finish(card_id, key, actor) if action != 'undo' else self._result(card_id)

    def _finish(self, card_id, key, actor):
        try:
            return self._pass_to(card_id, key, actor)
        except StoreBusy as error:      # The decision itself was saved before.
            raise HttpError(503, 'Your decision is saved, but another program kept the store busy, so it may not have reached every agent that '
                            'waits for it. What is still open stays in Today.', code='NOT_DELIVERED') from error

    def _know_results(self, card_id):
        """Whoever decides about a card has seen what agents reported on it."""
        try:
            inbox.results_seen(self.app, lambda card: card['id'] == card_id)
        except Exception:
            traceback.print_exc()   # The decision stands, and an answer must still be passed on. The result only stays longer.

    def _check(self, action, body):
        fields = FIELDS[action]
        unknown = sorted(set(body) - set(fields) - {'request_id', 'evidence_key', 'decision', 'origin'})
        if unknown:
            raise HttpError(400, 'Unknown fields: ' + ', '.join(unknown))
        request = {}
        for name, required in dict(fields, request_id=True, evidence_key=True, decision=False, origin=False).items():
            value = body.get(name)
            if value is None and not required:
                continue
            if name == 'packet':
                request[name] = packet.check_words(value)
                continue
            if name == 'also':
                if not isinstance(value, list) or not all(
                        isinstance(a, dict) and set(a) == {'card', 'evidence_key'} and all(isinstance(v, str) for v in a.values()) for a in value):
                    raise HttpError(400, 'also: a list of objects with card and evidence_key required')
                request[name] = value
                continue
            if not isinstance(value, str) or not value.strip() or len(value) > LONGEST:
                raise HttpError(400, name + ': text of up to ' + str(LONGEST) + ' characters required')
            request[name] = value.strip()
        try:
            identifier(request['request_id'], 'request_id')
            identifier(request.get('origin', 'inbox'), 'origin')
            if 'until' in request:
                request['until'] = format_time(parse_time(request['until'], 'until'))
        except (ContractError, ValueError, OverflowError) as error:
            raise HttpError(400, str(error)) from error
        return request

    @staticmethod
    def _to_know(card):
        """What an agent has to know before it changes code that a reviewer asked to have changed."""
        details = card['details']
        if details.get('action') not in ('fix', 'nudge') or not any(r['state'] == 'changes_requested' for r in (details.get('facts') or {}).get('reviewers') or ()):
            return None
        return (('The person read the commits that answer this review and wants something changed before the reviewer looks again. The goal says what. '
                 'Leave the rest as it is, and push to the branch of this pull request.\n\n' if details.get('answered') else '')
                + 'Do not ask the reviewer for another look, and post nothing. The person does that.\n\n' + review_account.ASK)

    @staticmethod
    def _digest(action, request):
        """What was asked for. A repeat may have seen a newer page, because the first try can have changed it."""
        return digest(dict({k: v for k, v in request.items() if k in FIELDS[action]}, action=action))

    def _current(self, card_id, request):
        card = next((c for c in self.cards() if c['id'] == card_id), None)
        if card is None:
            raise HttpError(409, 'This card is no longer open. Nothing was recorded.', code='CARD_GONE')
        if card['evidence_key'] != request['evidence_key']:
            raise HttpError(409, 'This card changed after you opened it. Look at it again. Nothing was recorded.', code='CARD_CHANGED')
        self._same_decision(card['decision'], request)
        return card

    @staticmethod
    def _same_decision(standing, request):
        if (standing and standing['key']) != request.get('decision'):
            raise HttpError(409, DECIDED, code='DECISION_CHANGED')

    def _record(self, card_id, action, request, key, actor, because=None, source=None):
        now = self.app.clock.now()
        card = self._current(card_id, request)
        if action not in card['actions']:
            raise HttpError(409, 'That is not possible for this card now. Nothing was recorded.')
        if 'until' in request and parse_time(request['until']) <= now:
            raise HttpError(400, 'Choose a time in the future.')
        if action == 'hand_off' and self.app.is_actor(request['to']):
            raise HttpError(400, 'Name someone else to hand this to.')
        offered = [(s['card'], s['evidence_key']) for s in card['same_question']]
        if any((a['card'], a['evidence_key']) not in offered for a in request.get('also', ())):
            raise HttpError(409, 'Another question that you wanted to answer with this has changed. Look at it again. Nothing was recorded.',
                            code='CARD_CHANGED')
        base = dict(card_id=card_id, evidence_key=card['evidence_key'], request=self._digest(action, request))
        if action == 'undo':
            payload, kind = dict(base, decision=card['decision']['key']), 'card.undone'
        else:
            passed_on = action == 'answer' and self._receiver(card) is not None
            payload, kind = dict(
                base, **{k: v for k, v in request.items() if k in FIELDS[action]}, evidence=rows(card['evidence']),
                card=dict(kind=card['kind'], title=card['title'], lane=card['inbox_lane'], action=card['details'].get('action')),
                origin=request.get('origin', 'inbox'), deliver=passed_on or action == 'start_agent',
                reminder=None if passed_on else reminder(action, card, request)), EVENTS[action]
            if action == 'answer':
                payload.update(question=question_of(card), about=card['about'], because=because)
            if action == 'hand_off':
                page = packet.build(self.app, card, request.get('packet'), to=request['to'], note=request.get('note'))
                payload['packet'] = packet.as_text(page)      # Exactly what was handed over, whatever changes later.
            if action == 'start_agent':
                about = '\n\n'.join([packet.as_text(packet.build(self.app, card, dict(decision=''))), 'Why it came up: ' + card['why'] + ' '
                                     + card['consequence'], *card['uncertainty']])
                payload['context'] = '\n\n'.join(filter(None, [request.get('context', '').strip(), self._to_know(card), 'What is known about this:', about]))[:CONTEXT_LIMIT]
        event = dict(key=key, kind=kind, stream=stream(card_id), subject=card['subject'], at=format_time(now), actor=actor, payload=payload)
        seen = card['decision'] or card['earlier']
        with self.app.store.transaction() as tx:
            events = tx.events(stream=stream(card_id))
            standing = fold(events).get(card_id)
            repeated = any(e['key'] == key for e in events)
            # Another window may have decided since the card was read. The same request arriving twice is harmless.
            state = lambda d, sending: d and (d['key'], bool(d['delivered']), bool(sending) and not d['delivered'])
            if (state(standing, standing and standing['sending']) != state(seen, seen and seen['maybe_sent'])
                    and not repeated):
                raise HttpError(409, DECIDED, code='DECISION_CHANGED')
            if source and not repeated and (fold(tx.events(stream=stream(source[0]))).get(source[0]) or {}).get('key') != source[1]:
                raise HttpError(409, DECIDED, code='DECISION_CHANGED')
            if card['decision'] and not repeated and self._agent_has(tx, standing):     # Since the card was read.
                raise HttpError(409, DECIDED, code='DECISION_CHANGED')
            return tx.append(event)[0]

    @staticmethod
    def _agent_has(tx, decision):
        """Whether an agent has, or may have, a copy of this answer."""
        if decision['action'] != 'answer':
            return False
        root = decision['because'] or decision['key']
        return any(d.get('because') == root and d['key'] != decision['key'] and d['deliver'] and (d['delivered'] or d['sending'])
                   for d in history(tx.events(kind='card'))[1].values())

    def _pass_to(self, card_id, key, actor):
        """Pass a saved decision on if someone waits for it. Safe to repeat."""
        attempt, unsure = uuid.uuid4().hex, []

        def start():
            with self.app.store.transaction() as tx:
                decision = fold(tx.events(stream=stream(card_id))).get(card_id)
                waiting = decision is not None and decision['key'] == key and not decision['delivered']
                if waiting:     # From here on the agent may have it, so it cannot be taken back.
                    self._note(tx, decision, 'delivery_started', key + ':started:' + attempt, actor, attempt=attempt)
                return decision, waiting

        def note(kind, name, **extra):
            with self.app.store.transaction() as tx:
                self._note(tx, decision, kind, key + name, actor, **extra)

        def deliver():
            try:
                return self._deliver(card_id, decision, actor)     # Whoever gets it knows it by its key or words.
            except StoreBusy:
                unsure.append(True)     # It may have been taken just before.
                raise
        decision, waiting = patiently(lambda: fold(self.app.store.events(stream=stream(card_id))).get(card_id)), False
        if decision and decision['key'] == key and not decision['delivered']:
            decision, waiting = patiently(start)
        if waiting:
            try:
                extra = patiently(deliver)
            except HttpError as error:
                never = isinstance(error, NeverTaken)
                saved = 'An earlier try may have arrived. Sending it again failed: ' if decision['sending'] or unsure and not never else \
                    'Your answer is saved, but it was not accepted: ' if decision['action'] == 'answer' else 'The agent did not start: '
                if error.status < 500 and (never or not unsure):
                    patiently(lambda: note('delivery_refused', ':refused:' + attempt, attempt=attempt, never_taken=never))
                raise HttpError(error.status, saved + str(error), code='NOT_DELIVERED') from error
            except StoreBusy:
                raise
            except Exception as error:
                traceback.print_exc(file=sys.stderr)
                raise HttpError(500, 'It is saved, but something went wrong while passing it on, so it may not have arrived. You can send it '
                                'again. The terminal running the server has the details.', code='NOT_DELIVERED') from error
            patiently(lambda: note('delivered', ':delivered', **extra))
        if decision and decision['key'] == key and decision['action'] == 'answer' and decision.get('about') and not decision['because']:
            if not self._pass_on(decision, actor):
                raise StoreBusy('Not every agent that waits for this answer got it.')
        return self._result(card_id)

    def _deliver(self, card_id, decision, actor):
        card = next((c for c in inbox.cards(self.app) if c['id'] == card_id), None)
        if card is None or not covers(decision, card):
            raise HttpError(409, 'The question changed or is no longer open.')
        if decision['action'] == 'answer':
            receive = self._receiver(card)
            if receive is None:
                raise HttpError(409, 'The part of the app that asked is not running.')
            try:
                receive(card, decision['text'], actor, decision['key'])
            except HttpError as error:
                if error.status >= 500 or card['kind'] == 'run':    # Runs can refuse before they look for an earlier try.
                    raise
                raise NeverTaken(error.status, str(error)) from error
            return {}
        if self.app.runs is None:
            raise HttpError(409, 'No worker that can start agents is configured.')
        about = {k: v for k, v in card['subject'].items() if v is not None}
        details = card['details']
        if details.get('current_revision'):
            about['revision'] = details['current_revision']     # The ask is older than the code. The agent works on the code.
        # The same key and saved words, so a repeat after a crash finds the first run instead of starting a second.
        run = self.app.runs.start(dict(
            about, request_id=decision['key'], goal=decision['goal'], context=decision['context'], card_id=card_id, origin='card',
            **({'worker': decision['worker']} if decision.get('worker') else {})), actor=actor)
        return dict(run=run['id'])

    # Review packets

    def packet(self, card_id):
        """The packet as it would be now, and every packet already handed over for this card."""
        card = next((c for c in self.cards() if c['id'] == card_id), None)
        handed = [dict(key=e['key'], to=e['payload']['to'], at=e['at'], text=e['payload']['packet'],
                       out_of_date=card is None or not covers(dict(e['payload'], action='hand_off'), card))
                  for e in self.app.store.events(stream=stream(card_id), kind='card.handed_off')]
        if card is None and not handed:
            raise HttpError(404, 'This card is no longer open, and nothing was handed over for it.')
        page = packet.build(self.app, card) if card else None
        return dict(card=card and {k: card[k] for k in ('id', 'title', 'evidence_key', 'actions', 'decision')}, sections=page and page['sections'],
                    text=page and packet.as_text(page), names=packet.SECTIONS, handed=handed[::-1])

    def preview(self, card_id, body):
        if set(body) - {'to', 'note', 'packet'} or not all(isinstance(body.get(k) or '', str) for k in ('to', 'note')):
            raise HttpError(400, 'Only to, note and packet are accepted')
        card = next((c for c in self.cards() if c['id'] == card_id), None)
        if card is None:
            raise HttpError(409, 'This card is no longer open.')
        page = packet.build(self.app, card, packet.check_words(body.get('packet') or {}), body.get('to'), body.get('note'))
        return dict(text=packet.as_text(page), evidence_key=card['evidence_key'])

    def _result(self, card_id):
        card = next((c for c in self.cards() if c['id'] == card_id), None)
        return dict(card=card and inbox.with_safe_links(card, self.app))


def reminder(action, card, request):
    """What the person still has to do, because the app only recorded the decision."""
    details = card['details']
    if details.get('gate') and action in ('done', 'answer'):
        return 'This did not approve anything. Record the approval on the project page.'
    if action == 'hand_off':
        text = 'Nothing was sent. Give ' + request['to'] + ' the review packet yourself.'
        if details.get('gate'):
            text += ' The project keeps its current reviewer until you change it on the project page.'
        return text
    if action == 'not_mine':
        return 'Nobody was told.'
    if action == 'answer':
        requester = (details.get('facts') or {}).get('requester')
        return 'The app tells no person. Tell ' + (requester if isinstance(requester, str) else 'whoever asked') + ' yourself.'
    return None


def answer_run(app):
    """The runs feature takes answers by question ID, so check that the question is still the one that was shown."""
    def receive(card, text, actor, key):
        run_id = next(e['external_id'] for e in card['evidence'] if e['source'] == 'runs')
        run = app.runs.get(run_id)
        question = run['question']
        if question is None or question['text'] != (card['details'].get('facts') or {}).get('question'):
            raise HttpError(409, 'That question is no longer open.')
        if question.get('answer') is not None:
            if question['answer'] == text:
                return      # It arrived, but the app stopped before noting that.
            raise HttpError(409, 'That question already has another answer.')
        app.runs.act(run_id, 'answer', dict(attempt=run['attempts'][-1]['id'], question=question['id'], answer=text), actor=actor)
    return receive


def register(app):
    app.actions = service = Actions(app)
    if app.runs is not None and 'runs' not in app.answer_receivers:
        app.add_answer_receiver('runs', answer_run(app))
    if app.runs is not None:
        app.runs.open_decisions = service.open_decisions
        app.runs.after_look.append(service.catch_up)

    def act(request):
        try:
            return json_response(service.act(request.params['card'], request.params['action'], request.json()))
        except Conflict as error:
            raise HttpError(409, 'This request was already used for something different. Nothing was done.') from error

    if app.config is None:
        return      # Without a configuration there is no inbox to act on.
    app.page('/packet', 'packet.html')
    app.router.get('/api/cards/{card}/packet', lambda request: json_response(service.packet(request.params['card'])))
    app.router.post('/api/cards/{card}/packet', lambda request: json_response(service.preview(request.params['card'], request.json())))
    app.router.post('/api/cards/{card}/{action}', act)
