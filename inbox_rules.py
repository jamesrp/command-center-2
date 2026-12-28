"""Decides what each reported fact means for the person using the inbox.

Every rule answers the same questions: who has the ball, does it need this
person now, and what is uncertain. A rule returns drafts, which inbox.py ranks
and turns into cards, or records why nothing is needed.
"""
from collections import Counter
from datetime import timedelta
import contracts
from clock import parse_time
from config import LONG_WAIT_DAYS, PRIORITIES

STALE_AFTER = timedelta(hours=24)       # Facts read longer ago than this may have changed.
DUE_SOON = timedelta(hours=24)          # Without a nudge time, start chasing this long before the due time.
SEEN_RESULT_SHOWN = timedelta(hours=24)
UNSEEN_RESULT_SHOWN = timedelta(days=30)
ASK_AGAIN = 7       # Days after a decision on which a long wait comes up again, if nobody has answered.
WORTH_CHASING = {'P0', 'P1'}
# Suggestions the inbox worked out itself. On old facts they are not worth acting on.
SUGGESTIONS = {'nudge', 'route', 'check'}
TRUNKS = {'main', 'master', 'trunk', 'develop', 'development', 'dev', 'staging', 'production', 'release'}   # Nothing is stacked on a pull request from one of these.
# The next steps in a merge order that get a card: the title for one item, for several, and the action.
STEPS = dict(fix_checks=('Fix the failing checks on ', 'Fix the failing checks on {n} items', 'fix'),
             fix=('Fix ', 'Fix what blocks {n} items', 'fix'), merge=('Merge ', 'Merge {n} approved items', 'merge'),
             checks=('Waiting for checks on ', 'Waiting for checks on {n} approved items', 'wait'),
             review=('Review ', 'Review {n} items', 'review'),
             reviewer=('Choose a reviewer for ', 'Choose reviewers for {n} items', 'route'))


def relative(now, then):
    """'in 2 hours' or '3 days ago', so the text is right in every time zone."""
    seconds = (then - now).total_seconds()
    minutes = round(abs(seconds) / 60)
    if minutes < 1:
        return 'now'
    count, unit = (minutes, 'minute') if minutes < 60 else (round(minutes / 60), 'hour') if minutes < 48 * 60 else (
        round(minutes / 1440), 'day')
    length = str(count) + ' ' + unit + ('' if count == 1 else 's')
    return 'in ' + length if seconds > 0 else length + ' ago'


def clip(text, limit=180):
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def names(people):
    return people[0] if len(people) == 1 else ', '.join(people[:-1]) + ' and ' + people[-1]


def draft(kind, topic, subject, title, lane, holder, why, consequence, evidence, action, weight='deliver', **optional):
    """A card before ranking. holder is 'you', None if unknown, or {'name': someone else}."""
    details = dict(optional.pop('details', None) or {}, action=action, weight=weight)
    uncertainty = optional.pop('uncertainty', None) or ()
    return dict(
        kind=kind, topic=topic, subject=subject, title=clip(title), lane=lane,
        holder={'is': 'you'} if holder == 'you' else {'is': 'unknown'} if holder is None else {'is': 'other', 'name': clip(holder['name'], 200)},
        why=clip(why, 2000), consequence=clip(consequence, 2000), evidence=evidence, details=details,
        uncertainty=[clip(u, 500) for u in uncertainty], due=optional.pop('due', None),
        next_move=optional.pop('next_move', None), asked=optional.pop('asked', None),
        held_reason=optional.pop('held_reason', None), **optional)


def hold(card, reason):
    card.update(lane='held', held_reason=reason)
    return card


class Rules:
    def __init__(self, now, is_actor, projects, observations, why_no_agent=lambda o: None, answered=(), history=lambda source, external_id: (),
                 seen=None, long_wait_days=LONG_WAIT_DAYS, priorities=()):
        """projects maps an ID to its project facts. why_no_agent(o) says why a failed merge is left to the person.
        answered lists requested changes that agents answered, as a goal's facts do.
        history(source, external_id) returns every version of an item, newest first. seen says when the person
        looked at results, by the key that result() gives them. priorities maps a project's ID to its priority."""
        self.priorities = dict(priorities)
        self.why_no_agent, self.history, self.seen, self.long_wait_days = why_no_agent, history, seen or {}, long_wait_days
        self.waits = {}     # What the person waits for from each person, whose name is the key.
        self.now, self.is_actor, self.projects = now, is_actor, projects
        self.observations = observations
        self.quiet = []     # What was read and needs nothing, with the reason.
        self.problems = []  # What could not be understood. One bad item must not hide the others.
        self.handled = {}   # What a goal's agents are fixing now, and the goal's observation.
        self.pull_requests = {o['external_id'] for o in observations if o['kind'] == 'pull_request' and o['subject']['project'] in projects}
        self.reported = {}      # Each reported pull request, by every name a plan may use for it.
        self.carded = set()     # The names of those with a card that is not held back.
        for o in observations:
            if o['kind'] == 'pull_request' and o['subject']['project'] in projects:
                self.reported.update(dict.fromkeys(names_of(o), o))
        self.stack = Stack([o for o in observations if o['kind'] == 'pull_request' and o['subject']['project'] in projects
                            and o['facts']['state'] == 'open'])
        self.bases = Bases(o for o in observations if o['kind'] == 'pull_request' and o['subject']['project'] in projects)
        self.blamed, self.carries = {}, {}      # Failures left to a pull request further down, and the other way round.
        for o in self.stack.items:
            cause = self.find_failing_below(o)
            if cause:
                self.blamed[Stack.key(o)] = cause
                self.carries.setdefault(Stack.key(cause), []).append(o)
        self.answered = {}      # By pull request: the requested changes that were answered, and by whom.
        import pull_requests    # It imports this module.
        self.held = {}          # What a project's merge order lets nobody merge yet, by project and each name of the pull request.
        for pid, project in projects.items():
            # Of two places for one pull request, the one with a doubt is used, so that it stays in sight.
            for item in sorted((project.get('merge_order') or {}).get('held', ()), key=lambda i: not i['unsettled'] and not any(x['unknown'] for x in i['waiting_on'])):
                for name in pull_requests.names_for(item):
                    self.held.setdefault((pid, name), []).append(item)
        self.follows = set()    # The names of pull requests that wait for one below them.
        self.attempts = {}      # Every report about merging each pull request.
        self.people = {}
        for row in [*answered, *(row for o in observations if o['kind'] == 'goal' for row in o['facts']['answered'] or ())]:
            self.answered.setdefault((row['source'], row['external_id']), {})[row['person'], row['revision'], row['at']] = row['by']
        for o in observations:
            active = o['kind'] == 'goal' and o['facts']['status'] in ('working', 'waiting', 'needs_person')
            for item in (o['facts']['handles'] or ()) if o['kind'] == 'goal' else ():
                # A goal that ended or paused fixes nothing more, but its own ended runs still need no separate look.
                # An agent that still works on something does so whatever became of its goal.
                if item['action'] == 'working' or (not self.stale(o) if active else item['source'] == 'runs'):
                    self.handled[item['source'], item['external_id'], 'fix'] = o
            if o['kind'] == 'merge_attempt':
                self.attempts.setdefault(o['facts']['pull_request'], []).append(o)
            if o['kind'] == 'availability':
                known = self.people.get(o['facts']['person'].strip().casefold())
                if known is None or o['observed_at'] > known['observed_at']:
                    self.people[o['facts']['person'].strip().casefold()] = o

    # Shared questions

    def away(self, name):
        """The observation that says this person is away now, or None."""
        o = self.people.get(name.strip().casefold()) if name else None
        if o is None or o['facts']['status'] != 'away':
            return None
        until = o['facts']['until']
        current = parse_time(until) > self.now if until else self.now - parse_time(o['observed_at']) <= STALE_AFTER
        return o if current else None

    def away_text(self, name, away):
        until = away['facts']['until']
        age = ' (last read ' + relative(self.now, parse_time(away['observed_at'])) + ')' if self.stale(away) else ''
        return name + ' is away' + (', back ' + relative(self.now, parse_time(until)) if until else ', with no return time given') + age

    def stale(self, o):
        return not -timedelta(minutes=5) <= self.now - parse_time(o['observed_at']) <= STALE_AFTER

    def attempt(self, what, project, rule, *args):
        try:
            return list(rule(*args))
        except Exception as error:
            self.problems.append(dict(code='ITEM_UNREADABLE', project_id=project, detail=what + ' could not be understood, so it is not shown: '
                                      + type(error).__name__ + ' ' + clip(str(error))))
            return []

    def due_text(self, due):
        if due is None:
            return ''
        when = parse_time(due)
        return ' It was due ' + relative(self.now, when) + '.' if when <= self.now else ' It is due ' + relative(self.now, when) + '.'

    def nothing_needed(self, project, title, reason, source, external_id):
        self.quiet.append(dict(project=project, title=clip(title), reason=reason, source=source, external_id=external_id))
        return []

    def from_observations(self):
        rules = dict(pull_request=self.pull_request, dependency=self.question, decision=self.question,
                     request=self.question, work=self.work, run=self.run, goal=self.goal,
                     merge_attempt=self.merge_attempt)
        together = {}
        for o in self.observations:
            if o['kind'] in rules and o['subject']['project'] in self.projects:
                cards = self.attempt(clip(o['source'] + ' ' + o['external_id']), o['subject']['project'], self.observed, rules[o['kind']], o)
                if o['kind'] == 'pull_request' and any(c['lane'] != 'held' for c in cards):
                    self.carded |= names_of(o)
                for card in cards:
                    if 'pull_requests' in card['details']:
                        about = card['subject']
                        key = (about['project'], about['workstream'], about['stack'], card['kind'], card['topic'])
                        together.setdefault(key, []).append(card)
                    else:
                        yield card
        for cards in together.values():
            yield join(cards)

    def observed(self, rule, o):
        return [self.check_revision(o, self.check_age(o, self.check_finder(o, card))) for card in rule(o)]

    @staticmethod
    def check_finder(o, card):
        """An ask that an agent found somewhere is only as good as its reading. The quote and the doubt stay facts, because they may read like instructions."""
        if o['facts'].get('found_by'):
            card['uncertainty'].append(o['facts']['found_by'] + ' found this, and may have misread it. Open the source before you act on it.')
        return card

    def quiet_observation(self, o, reason):
        if self.stale(o):
            reason += ' Last read ' + relative(self.now, parse_time(o['observed_at'])) + '.'
        facts = o['facts']
        title = named(o, '') if o['kind'] == 'pull_request' else facts.get('title') or facts.get('question') or facts.get('goal') or facts.get('pull_request')
        return self.nothing_needed(o['subject']['project'], title, reason, o['source'], o['external_id'])

    def card(self, o, kind, title, lane, holder, why, consequence, action, role=None, also=(), **optional):
        optional.setdefault('asked', o['asked'])
        details = dict(optional.pop('details', None) or {}, facts={k: v for k, v in o['facts'].items() if v is not None})
        return draft(kind, ':'.join([o['source'], o['external_id']] + ([role] if role else [])), o['subject'], title, lane,
                     holder, why, consequence, [evidence(x) for x in (o, *also)], action, details=details, **optional)

    def review_card(self, o, kind, people, many, title, *args, **optional):
        """A card that is shared by every pull request in the stack that waits for the same people."""
        details = dict(optional.pop('details', None) or {}, many=many, pull_requests=[dict(
            title=o['facts']['title'], source=o['source'], external_id=o['external_id'], head=o['facts']['head'])])
        card = self.card(o, kind, title, *args, details=details, asked='inferred', **optional)
        card['topic'] = 'reviewers:' + ('+'.join(sorted(p.strip().casefold() for p in people)) or 'nobody')
        return card

    def check_age(self, o, card):
        if self.stale(o):
            card['uncertainty'].append('Last read ' + relative(self.now, parse_time(o['observed_at'])) + ', so this may have changed.')
            # An agent's doubt about an ask must not hide it, however long ago it was read.
            if card['lane'] == 'today' and card['details']['action'] in SUGGESTIONS and not o['facts'].get('doubt'):
                card['lane'] = 'watch'
        return card

    def ended(self, o):
        """Why the stack this is about needs no more work, or None."""
        about = o['subject']
        return ended_stack(next((s for s in self.projects[about['project']]['stacks'] if s['id'] == about['stack']), None))

    def check_revision(self, o, card):
        """Only something about a code stack names a revision, so only that can be out of date with the code."""
        about = o['subject']
        project = self.projects[about['project']]
        ended = self.ended(o)
        if ended and o['kind'] in ('run', 'goal'):
            card['uncertainty'].append(ended)       # Agents may still be working on it.
        elif ended:
            return hold(card, ended + (' The pull request is still open.' if o['kind'] == 'pull_request' else ''))
        if about['revision'] is None:
            return card
        if project['status'] != 'available':
            card['uncertainty'].append('This is about revision ' + about['revision'] + '. The project cannot be read, so '
                                       'whether that is still the current code is unknown.')
            return card
        stack = next((s for s in project['stacks'] if s['id'] == about['stack']), None)
        if stack is None:
            card['uncertainty'].append('The project has no stack called ' + about['stack'] + ', so the revision could not be checked.')
        elif stack['revision'] != about['revision']:
            if o['kind'] == 'work':
                return hold(card, 'This check was about revision ' + about['revision'] + '. The code is now at revision '
                            + stack['revision'] + ', and nothing newer has been reported.')
            mark_revision(card, about['revision'], stack['revision'])
            # New code is news about this ask, so an action taken on the old code does not hide it.
            card['evidence'].append(self.project_evidence(project, stack['id'], 'revision', version=stack['revision']))
        return card

    # One rule per kind of fact

    def question(self, o):
        """Decisions, dependencies and requests: something someone must answer."""
        f, kind = o['facts'], o['kind']
        if f['status'] in ('answered', 'resolved', 'complete'):
            return self.quiet_observation(o, 'Already ' + f['status'] + '.')
        ask, holder, requester, due = f.get('question') or f['title'], f['holder'], f['requester'], f['due']
        request = kind == 'request'
        mine, unblocks = self.is_actor(holder), f.get('unblocks')
        by = ' asked for this.' if request else ' is waiting for the answer.'
        source_line = (requester + by if requester and not self.is_actor(requester) else
                       'You asked for this.' if requester else 'The source does not say who asked.')
        consequence = (unblocks + ' stays blocked until this is done.' if unblocks else
                       'The request stays open.' if request else 'The question stays open.')
        weight = 'unblock' if unblocks else 'deliver'
        common = dict(due=due, weight=weight)
        due_soon = due is not None and self.now + DUE_SOON >= parse_time(due)
        if f['status'] == 'unknown':
            return [self.card(o, kind, 'Check whether this is still open: ' + ask, 'today' if mine and (due_soon or f.get('doubt')) else 'watch',
                              'you' if mine else {'name': holder} if holder else None,
                              source_line + self.due_text(due), consequence, 'check',
                              uncertainty=['The agent saw something that suggests this is settled.' if f.get('doubt') else 'The source does not know whether this is still open.'],
                              **common)]
        if holder is None:
            urgent = o['asked'] == 'explicit' or due_soon
            return [self.card(o, kind, 'Find out who has this: ' + ask, 'today' if urgent else 'watch', None,
                              source_line + self.due_text(due), consequence, 'find_owner',
                              uncertainty=['The source does not say who should answer.'], **common)]
        if mine:
            title = ask if request else 'Decide: ' + ask if kind == 'decision' else 'Answer: ' + ask
            return [self.card(o, kind, title, 'today', 'you', source_line + self.due_text(due), consequence,
                              'do' if request else 'decide' if kind == 'decision' else 'answer', **common)]
        away = self.away(holder)
        nudge_at = f.get('nudge_at')
        time_to_nudge = due_soon or (nudge_at is not None and self.now >= parse_time(nudge_at))
        until = away['facts']['until'] if away else None
        misses_due = bool(away and due and (until is None or until >= due))
        also = [away] if away else []
        waiting = ' ' + self.away_text(holder, away) + '.' if away else ''
        if (requester is None or self.is_actor(requester)) and (time_to_nudge or misses_due):
            if not due_soon and not misses_due:
                common['weight'] = 'optional'   # A good moment to ask, but nothing is late yet.
            title = ('Find someone other than ' + holder + ' for: ' if away else 'Ask ' + holder + ' about: ') + ask
            why = holder + ' has not answered.' + waiting + self.due_text(due)
            return [self.card(o, kind, title, 'today', 'you', why, consequence, 'route' if away else 'nudge', also=also,
                              details=dict(waiting_on=holder), **common)]
        if not nudge_at and not due and (requester is None or self.is_actor(requester)):
            asked = lambda x: x['facts']
            self.wait_for(holder, o, None, lambda x: (asked(x)['holder'], asked(x)['status']) == (holder, f['status']) and not asked(x).get('nudge_at')
                          and not asked(x).get('due') and (asked(x).get('requester') is None or self.is_actor(asked(x)['requester'])))
        why = source_line + waiting + self.due_text(due)
        if nudge_at and not time_to_nudge:
            why += ' It is worth a nudge ' + relative(self.now, parse_time(nudge_at)) + '.'
        return [self.card(o, kind, 'Waiting for ' + holder + ': ' + ask, 'watch', {'name': holder}, why, consequence, 'wait',
                          also=also, details=dict(waiting_on=holder), **common)]

    def latest_reviews(self, rows):
        """One row for each person, counting every name of yours as one. A pending request outranks a verdict, and a comment never withdraws one."""
        latest = {}
        for row in rows or ():
            key = None if self.is_actor(row['person']) else row['person'].strip().casefold()
            known = latest.get(key)
            weight = {'requested': 2, 'commented': 0}.get(row['state'], 1), row['at'] or ''
            if known is None or weight >= ({'requested': 2, 'commented': 0}.get(known['state'], 1), known['at'] or ''):
                latest[key] = row
        return list(latest.values())

    def find_failing_below(self, o):
        """Your lowest pull request under this one where the same checks fail, or None. Its code is part of this one.

        Whatever this returns has a Fix card of its own, so nothing is left to a card that nobody sees.
        """
        f, found = o['facts'], None
        if f['checks'] != 'failing' or f['draft'] or not self.is_actor(f['author']):
            return None
        mine = set(f.get('failing_checks') or ())
        for x in self.stack.below(o):
            theirs = set(x['facts'].get('failing_checks') or ())
            if x['facts']['checks'] == 'passing' or x['facts']['checks'] == 'failing' and not (mine <= theirs and bool(mine) == bool(theirs)):
                break       # It contains the same code without this failure, so the cause is further up.
            if (x['facts']['checks'] == 'failing' and not x['facts']['draft'] and self.is_actor(x['facts']['author'])
                    and not self.ended(x) and (self.stale(o) or not self.stale(x))):
                found = x
        return found

    def pull_request(self, o):
        f = o['facts']
        head = f['head']
        if f['state'] != 'open':
            return self.quiet_observation(o, 'Already ' + f['state'] + '.')
        title, author, rows = named(o), f['author'], self.latest_reviews(f['reviewers'])

        def older(row):
            """True if this review was of an older version, None if that is unknown."""
            return None if row['revision'] is None or head is None else row['revision'] != head

        if not self.is_actor(author):
            mine = next((r for r in rows if self.is_actor(r['person'])), None)
            if mine and mine['state'] == 'requested':
                return [self.card(o, 'review', 'Review ' + title, 'today', 'you', author + '’s pull request needs your review.',
                                  author + ' cannot finish this pull request without it.', 'review', role='review', asked='explicit',
                                  uncertainty=['It is still marked as a draft.'] if f['draft'] else [])]
            if mine and mine['state'] == 'changes_requested' and older(mine) is not False:
                return [self.card(o, 'review', 'Check the changes you asked for in ' + title, 'today', 'you',
                                  'You asked for changes, and ' + author + ' has updated the code since.' if older(mine) else
                                  'You asked for changes.', 'Your change request still blocks this pull request.', 'review',
                                  role='review', asked='inferred', uncertainty=[] if older(mine) else [
                                      'The source does not say whether the code changed after your review.'])]
            teams = [r['person'] for r in rows if r['state'] == 'requested' and '/' in r['person']]
            if teams:
                return [self.card(o, 'review', 'Check whether you should review ' + title, 'watch', None,
                                  author + ' asked for a review from ' + names(teams) + '.', 'It waits until someone there takes it.',
                                  'check', role='review', asked='inferred', uncertainty=['You may not be in that team. If it means '
                                                                    'you, add it to actor_aliases.'])]
            if f['reviewers'] is None:
                return [self.card(o, 'review', 'Check whether you should review ' + title, 'watch', None, author + ' wrote it and it is open.',
                                  'If your review is wanted, it waits for you.', 'check', role='review', asked='inferred',
                                  uncertainty=['The source does not say who was asked to review it.'])]
            return self.quiet_observation(o, 'No review is requested from you.')

        cards = []
        # New code alone answers nothing: it may be a plain rebase. The request stands until its reviewer acts or is asked again.
        # If someone is known to have answered it, what is left is to ask for another look.
        known = self.answered.get((o['source'], o['external_id']), {})
        replies = {r['person']: known[r['person'], r['revision'], r['at']] for r in rows
                   if r['state'] == 'changes_requested' and (r['person'], r['revision'], r['at']) in known}
        blocking = [r['person'] for r in rows if r['state'] == 'changes_requested' and r['person'] not in replies]
        moved = [r['person'] for r in rows if r['person'] in blocking and older(r)]
        requested = [r['person'] for r in rows if r['state'] == 'requested']
        approved = [r for r in rows if r['state'] == 'approved']
        problems = []
        if blocking:
            problems.append(names(blocking) + ' asked for changes' + (', and the code has changed since' if len(moved) == len(blocking) else ''))
        failing_below, carried = self.blamed.get(Stack.key(o)), []
        if not f['draft']:
            if f['checks'] == 'failing' and not failing_below:
                failing = f.get('failing_checks')
                problems.append('checks are failing' + (' (' + names(failing) + ')' if failing else ''))
            if f['mergeable'] is False:
                problems.append('it has merge conflicts')
        attempt = latest_attempt(self.attempts.get(o['external_id'], ()), head)
        tried = attempt['facts'] if attempt else None
        failed = tried is not None and tried['status'] == 'failed'
        unapproved = []         # Said wherever this failure is not something to fix.
        if failed and lacked_approval(attempt, f):
            failed = False
            unapproved = ['The last merge attempt failed when it lacked an approval that ' + ('it has now' if approved else 'it still needs')
                          + '. That may be why.' + (' The merge system said: ' + tried['reason'] if tried['reason'] else '')]
        if failed:
            problems.append(failed_merge(tried))
        ended_base = self.bases.ended(o)
        left_behind = ended_base is not None and not f['draft'] and (bool(approved) or bool(problems)) and self.bases.settled(o, ended_base)
        if left_behind:
            problems.append(base_ended(ended_base))
        threads = f['unresolved_threads'] if not f['draft'] else None
        if threads:
            threads = str(threads) + (' review thread is open' if threads == 1 else ' review threads are open')
        if threads and (problems or not replies):   # Those of an answered review are for its reviewer to close.
            problems.append(threads)
        goal = self.handled.get((o['source'], o['external_id'], 'fix')) or (
            attempt and self.handled.get((attempt['source'], attempt['external_id'], 'fix')))
        agents = 'Agents on “' + goal['facts']['title'] + '”' if goal else None
        lane, holder = ('watch', {'name': agents}) if goal else ('today', 'you')
        held = dict(waiting_on=agents, agents=True) if goal else {}
        settled = ' '.join(('An agent that was told of the changes that {} asked for has finished, and the code has changed.' if by == 'agent' else
                            'You said that the code answers the changes that {} asked for.').format(names([p for p in replies if replies[p] == by]))
                           for by in dict.fromkeys(replies.values()))
        if replies and not problems and not f['draft']:
            who, unsure = names(list(replies)), []
            why = ' '.join([settled] + [self.away_text(p, a) + '.' for p in replies if (a := self.away(p))])
            if failing_below:
                why += ' Its checks also fail, probably because it is stacked on ' + named(failing_below) + '.'
            if threads:
                unsure.append(threads[0].upper() + threads[1:] + '.')
            if f['checks'] == 'pending':
                unsure.append('Checks on the new code are still running.')
            cards.append(self.card(o, 'fix', 'Ask ' + who + ' to look at ' + title + ' again', lane, holder, why,
                                   'It cannot merge until ' + who + (' looks' if len(replies) == 1 else ' look') + ' again. No new request for that review is reported.', 'nudge', role='fix', asked='inferred',
                                   uncertainty=unsure, also=[goal] if goal else (), details=dict(held, answered=list(replies), new_code_for=list(replies))))
        if problems:
            text, unsure = names(problems), []
            if any(older(r) is None for r in rows if r['person'] in blocking):
                unsure.append('The source does not say whether the code changed after that review.')
            if moved:
                unsure.append('Nothing shows whether the new code answers ' + names(moved) + '. If it does, ask for another look.')
            why = text[0].upper() + text[1:] + '.'
            carried = self.carries.get(Stack.key(o), []) if f['checks'] == 'failing' and not f['draft'] else []
            if carried:
                why += ' Checks also fail on ' + str(len(carried)) + (' pull request' if len(carried) == 1 else ' pull requests') + (
                    ' stacked on it, probably for the same reason.')
            if failing_below:
                why += ' Its checks also fail, probably because it is stacked on ' + named(failing_below) + '.'
            if approved:
                why = 'Approved by ' + names([r['person'] for r in approved]) + '. ' + why
                unsure += approval_doubts(approved, older)
            if f['checks'] == 'failing' and f.get('behind_base'):
                unsure.append('The base branch has moved since this branch was updated. That may be why the checks fail, but nothing '
                              'here proves it.')
            if left_behind:
                why += ' A merge now would put it into “' + f['base'] + '”, not into the main branch.'
                if self.bases.was_beneath(o, ended_base, self.history):
                    why += ' Change its base first.'
                else:
                    unsure.append('If “' + f['base'] + '” is a shared branch that is still in use, its base is right.')
            unsure += unapproved
            if failed and tried['reason']:
                why += ' The merge system said: ' + tried['reason']
            if failed and not (tried['head'] and head):
                unsure.append('The source does not say which version of the code ' + ('is current' if tried['head'] else 'failed to merge')
                              + ', so this may already be fixed.')
            left = self.why_no_agent(o) if failed and not goal else None
            if left:
                why += ('' if why[-1] in '.!?' else '.') + ' ' + left
            if settled:
                why += ('' if why[-1] in '.!?' else '.') + ' ' + settled + ' Ask for another look once this is fixed.'
            cards.append(self.card(o, 'fix', 'Fix ' + title + ': ' + text, lane, holder, why,
                                   'It is approved, but cannot merge until this is fixed.' if approved else
                                   'It cannot merge until this is fixed.', 'fix', role='fix', asked='explicit' if blocking else 'inferred',
                                   uncertainty=unsure, also=[x for x in (attempt, ended_base if left_behind else None, goal) if x],
                                   details=dict(held, approved_by=[r['person'] for r in approved], new_code_for=moved + list(replies))))
            # Another one that fails is news, so a decision about this card does not hide it. Its other changes are not.
            cards[-1]['evidence'] += [dict(evidence(x), since=None, version='checks-' + contracts.digest(
                sorted(x['facts'].get('failing_checks') or ()))[:20]) for x in carried]
        if requested and not problems and not f['draft'] and not failing_below:
            for person in requested:
                self.wait_for(person, o, next(r['at'] for r in rows if r['person'] == person), lambda x, person=person: x['facts']['state'] == 'open' and not x['facts']['draft'] and any(
                    r['state'] == 'requested' and r['person'] == person for r in x['facts']['reviewers'] or ()))
        if requested:
            gone = {p: a for p in requested if (a := self.away(p))}
            here = [p for p in requested if p not in gone]
            why = ' '.join(self.away_text(p, a) + '.' for p, a in gone.items())
            if gone and not here:
                who = names(list(gone))
                cards.append(self.review_card(o, 'route', gone, 'Find another reviewer for {these}, waiting for ' + who,
                                              'Find another reviewer for ' + title, 'today', 'you', why,
                                              'The review does not start until someone else takes it or ' + who + ' returns.', 'route',
                                              also=list(gone.values()), details=dict(waiting_on=who)))
            else:
                who = names(here)
                cards.append(self.review_card(o, 'wait', here, 'Waiting for ' + who + ' to review {these}',
                                              'Waiting for ' + who + ' to review ' + title, 'watch', {'name': who},
                                              ('You asked for a review. ' + why).strip(),
                                              'It cannot merge without the review.', 'wait', also=list(gone.values()), uncertainty=unapproved,
                                              details=dict(waiting_on=who)))
        if cards:
            return cards
        if f['draft']:
            return self.quiet_observation(o, 'Still a draft.' + (' ' + settled + ' ' + names(list(replies)) + (
                ' has' if len(replies) == 1 else ' have') + ' to look again.' if replies else ''))
        if failing_below:
            self.follows |= names_of(o)
            return self.quiet_observation(o, 'Its checks also fail on ' + named(failing_below) + ', which it is stacked on. Fix that one first.')
        unknown = [text for fact, text in ((f['checks'], 'whether the checks pass'), (f['mergeable'], 'whether it can merge cleanly'),
                                          (f['reviewers'], 'who is reviewing it')) if fact is None]
        unsure = (['The source does not say ' + names(unknown) + '.'] if unknown else []) + unapproved
        if approved:
            unsure += approval_doubts(approved, older)
            # A base branch that moved is not news: passing checks stand until a merge is tried and fails.
            if tried and tried['status'] == 'running':
                return self.quiet_observation(o, 'It is approved and being merged now.')
            if tried and tried['status'] == 'merged':
                if parse_time(o['observed_at']) <= attempt_time(attempt) + timedelta(minutes=5):
                    return self.quiet_observation(o, 'A merge was reported at about the time the pull request was read.')
                unsure.append('It was reported as merged, but the pull request still shows as open.')
            if ended_base:
                return [self.card(o, 'merge', 'Merge ' + title + ' once its base has moved', 'watch', None,
                                  'It is approved, but when it was last read its base was still the branch of ' + named(ended_base) + ', which had just merged.',
                                  'A merge now would not reach the main branch.', 'wait', role='merge', asked='inferred', uncertainty=unsure, also=[ended_base])]
            held = self.held_item(o['subject']['project'], o['external_id'], (o['link'] or {}).get('url'))
            if held:
                return self.held_merge(o, held, title, unsure)
            below = self.stack.below(o)[:1]
            if below:
                first = below[0]
                doubt = ('It was last read ' + relative(self.now, parse_time(first['observed_at'])) + ', so it may have merged.'
                         if self.stale(first) and not self.stale(o) else self.ended(first) or (
                             'If “' + f['base'] + '” is a shared branch and not a step in a stack, you can merge this now.'
                             if not self.is_actor(first['facts']['author']) or self.stack.branches_out(first) else None))
                if doubt:
                    return [self.card(o, 'merge', 'Merge ' + title + ' after ' + named(first), 'watch', None,
                                      'It is approved, and its base branch belongs to ' + named(first) + ', which is still open.',
                                      'Finished work stays unmerged.', 'wait', role='merge', asked='inferred', uncertainty=unsure + [doubt])]
                self.follows |= names_of(o)
                return self.quiet_observation(o, 'It is approved. Its base branch belongs to ' + named(first) + ', which is still open, so that one merges first.')
            above = [x for x in self.stack.above(o) if self.is_actor(x['facts']['author'])]
            follow = '' if not above else ' ' + str(len(above)) + (
                ' more of your pull requests is stacked on it.' if len(above) == 1 else ' more of your pull requests are stacked on it.')
            stopped = tried and tried['status'] in ('cancelled', 'ended')
            if stopped:
                unsure.append('The last merge attempt was cancelled.' if tried['status'] == 'cancelled' else
                              'The last merge attempt stopped, and the source does not say why.')
                if f['auto_merge'] and parse_time(o['observed_at']) >= parse_time(tried['finished_at'] or attempt['observed_at']):
                    return [self.card(o, 'merge', 'Waiting for ' + title + ' to merge by itself', 'watch', None,
                                      'It is approved and was still set to merge by itself after that.', 'It stays unmerged if that does not happen.', 'wait',
                                      role='merge', asked='inferred', uncertainty=unsure, also=[attempt])]
            elif f['auto_merge']:
                return self.quiet_observation(o, 'It is approved and set to merge by itself.')
            if f['checks'] == 'pending':
                return [self.card(o, 'merge', 'Waiting for checks on ' + title, 'watch', None, 'It is approved and checks are running.',
                                  'It can merge once they pass.', 'wait', role='merge', asked='inferred', uncertainty=unsure)]
            if self.bases.unexplained(o):
                unsure.append('It merges into “' + f['base'] + '”, and nothing reports what that branch is. Check that it is the right one.')
            return [self.card(o, 'merge', 'Merge or schedule ' + title, 'today', 'you',
                              names([r['person'] for r in approved]) + ' approved it and nothing reported is blocking it.' + follow,
                              'Finished work stays unmerged.', 'merge', role='merge', asked='inferred', uncertainty=unsure, also=[attempt] if attempt else (),
                              details=dict(approved_by=[r['person'] for r in approved]))]
        if f['reviewers'] is None:
            return [self.card(o, 'wait', 'Check the review of ' + title, 'watch', None, 'It is open and you wrote it.',
                              'It may be waiting for something nobody can see here.', 'check', role='wait', asked='inferred',
                              uncertainty=unsure)]
        others = [r['person'] for r in rows if not self.is_actor(r['person'])]
        if others:
            return [self.card(o, 'route', 'Get an approval for ' + title, 'today', 'you', names(others) + ' reviewed it, but no approval '
                              'stands and no review is pending.', 'It cannot merge without an approval.', 'route', role='approve', asked='inferred',
                              uncertainty=unsure, weight='optional')]
        return [self.review_card(o, 'route', (), 'Choose reviewers for {these}', 'Choose a reviewer for ' + title, 'today', 'you',
                                 'It is open and nobody has been asked to review it.', 'It waits until someone is asked.', 'route',
                                 uncertainty=unsure, weight='optional')]

    def held_item(self, project, pull_request, url):
        """The item of the merge order that says this pull request must wait, or None."""
        import pull_requests
        row = dict(pull_request=pull_request, url=url)
        return next((item for name in sorted(pull_requests.names_for(row)) for item in self.held.get((project, name), ()) if pull_requests.is_one(row, item)), None)

    def held_merge(self, o, held, title, unsure):
        """An approved pull request that the recorded order does not let merge yet."""
        first, more = ['“' + clip(x['title']) + '”' for x in held['waiting_on']], held['waits_for'] - len(held['waiting_on'])
        order = 'the merge order puts ' + names(first + ([str(more) + ' more'] if more else [])) + ' before it' if first else 'its place in the merge order is not settled'
        # One that is stacked on another merges into that one, not into the main branch.
        early = o['facts']['auto_merge'] and not self.stack.below(o)
        unknown = [name for name, x in zip(first, held['waiting_on']) if x['unknown']]
        if early:
            doubt = 'It is set to merge by itself, which does not wait for the merge order.'
        elif held['unsettled']:
            doubt = 'The merge order has a conflict about it. Fix that to see what comes first.'
        elif unknown:
            doubt = 'Nothing reports whether ' + names(unknown) + (' has' if len(unknown) == 1 else ' have') + ' merged. If so, link the pull request or record the merge.'
        else:
            return self.quiet_observation(o, 'It is approved, but ' + order + '.')
        card = self.card(o, 'merge', 'Merge ' + title + ' when the merge order allows it', 'watch', None, 'It is approved, but ' + order + '.',
                         'Finished work stays unmerged.', 'wait', role='merge', asked='inferred', uncertainty=unsure + [doubt])
        # Setting this aside must not hide the merge itself later.
        card['evidence'].append(self.project_evidence(self.projects[o['subject']['project']], 'held', held['ref'], version=held['version']))
        return [card]

    def work(self, o):
        """Quiet or paused work is not a problem. A possible stall matters only if the work does."""
        f = o['facts']
        status, holder = f['status'], f['holder']
        if status == 'waiting' and self.is_actor(holder):
            return [self.card(o, 'check', '“' + f['title'] + '” is waiting, and you have it', 'watch', 'you', f['detail'] or 'Reported as waiting.',
                              'It may be waiting for you.', 'check', uncertainty=['The source does not say what it is waiting for.'])]
        if status not in ('possible_stall', 'stalled', 'unknown'):
            return self.quiet_observation(o, 'Reported as ' + status + '.')
        if f['material'] is False:
            return self.quiet_observation(o, 'May have stalled, but is recorded as not mattering now.')
        certain = status == 'stalled'
        today = f['material'] is True and status != 'unknown'
        why = ('Recorded as stalled.' if certain else 'It may have stalled; nothing proves it.' if status == 'possible_stall'
               else 'The source does not know how it is going.') + (' ' + f['detail'] if f['detail'] else '')
        unsure = [] if f['material'] else ['Nobody has said whether this work matters now.']
        return [self.card(o, 'check', 'Check on “' + f['title'] + '”', 'today' if today else 'watch',
                          'you' if today or self.is_actor(holder) else {'name': holder} if holder else None, why,
                          'It may not move until someone looks.' if today else 'Checking costs time and may not change anything.', 'check',
                          uncertainty=unsure, details=dict(waiting_on=holder) if holder else None)]

    def run(self, o):
        f = o['facts']
        status, goal, detail = f['status'], clip(f['goal'], 120), ' ' + f['detail'] if f['detail'] else ''
        owner = self.handled.get((o['source'], o['external_id'], 'fix'))
        if owner and status in ('succeeded', 'failed'):
            return self.quiet_observation(o, 'It ' + status + '. The goal “' + clip(owner['facts']['title']) + '” checks the result' + {
                'paused': ', and is paused.', 'done': ', and is done.', 'stopped': ', and was stopped.'}.get(owner['facts']['status'], '.'))
        if f['settled'] and status in ('succeeded', 'failed'):
            return self.quiet_observation(o, 'It ' + status + '. ' + f['settled'])
        if status == 'waiting_for_person':
            question = f['question']
            return [self.card(o, 'run', 'Answer the agent' + (': ' + question if question else ' working on: ' + goal), 'today', 'you',
                              'The agent stopped to ask you.' + detail + (' Its task: ' + goal if question else ''), 'The agent does nothing until you answer.', 'answer',
                              uncertainty=[] if question else ['The question was not reported.'])]
        if status == 'lost':
            beat = f['last_heartbeat']
            return [self.card(o, 'run', 'Decide what to do about the lost agent: ' + goal, 'today', 'you',
                              ('Last heard from ' + relative(self.now, parse_time(beat)) + '.' if beat else 'Contact was lost.') + detail,
                              'Its work may be unfinished, or still going.', 'recover',
                              uncertainty=['Losing contact does not prove that it stopped.'])]
        if status == 'failed':
            return [self.card(o, 'run', 'Look at the failed agent run: ' + goal, 'today', 'you', 'The run failed.' + detail,
                              'The work is not done, and nothing retries it.', 'recover')]
        if status == 'succeeded':
            return self.result(o, f['attempt'], o['changed_at'] or o['observed_at'], self.card(
                o, 'run', 'Look at the agent’s result: ' + goal, 'watch', 'you', 'The agent finished.' + detail, 'Nobody has checked the result here.', 'review'))
        return self.quiet_observation(o, dict(queued='Waiting to start.', running='The agent is working.', stopped='Stopped on purpose.')[status])

    def result(self, o, which, at, card):
        """What an agent finished stays until a day after the person has seen it. which tells this result from the item's others."""
        key = contracts.digest([o['source'], o['external_id'], which])[:20]
        seen = self.seen.get(key)
        if seen and o['kind'] == 'run' and o['changed_at'] and parse_time(seen) < parse_time(o['changed_at']):
            seen = None     # The same attempt finished again since.
        if self.now - parse_time(seen or at) <= (SEEN_RESULT_SHOWN if seen else UNSEEN_RESULT_SHOWN):
            card['details']['result'] = dict(seen=seen is not None, key=key)
            return [card]
        return self.quiet_observation(o, 'You saw its result more than a day ago.' if seen else 'Finished more than 30 days ago.')

    def merge_attempt(self, o):
        """Part of its pull request's card. It stands alone only if nothing reports that pull request."""
        f = o['facts']
        if f['pull_request'] in self.pull_requests:
            return []
        latest = latest_attempt([x for x in self.attempts[f['pull_request']] if x['subject']['project'] in self.projects])
        if latest is not o:
            return self.quiet_observation(o, 'Another report about merging it counts instead, which says ' + latest['facts']['status'] + '.')
        if f['status'] != 'failed':
            return self.quiet_observation(o, 'Merge attempt reported as ' + f['status'] + '.')
        goal = self.handled.get((o['source'], o['external_id'], 'fix'))
        text = failed_merge(f)
        agents = 'Agents on “' + goal['facts']['title'] + '”' if goal else None
        return [self.card(o, 'fix', 'Fix ' + f['pull_request'] + ': ' + text, 'watch' if goal else 'today', {'name': agents} if goal else None,
                          text[0].upper() + text[1:] + '.' + (' The merge system said: ' + f['reason'] if f['reason'] else ''),
                          'It is not merged.', 'fix', role='fix', asked='inferred', also=[goal] if goal else (),
                          details=dict(waiting_on=agents, agents=True) if goal else None,
                          uncertainty=['No source reports this pull request, so whose it is and whether it changed since are unknown.'])]

    def goal(self, o):
        """Something agents keep working on. It needs the person only when it says so."""
        f = o['facts']
        if f['built']:
            card = self.card(o, 'goal', 'See what agents built: ' + f['title'], 'watch', 'you', (f['detail'] or 'Every step is done.') + ' The last agent said: ' + f['result'],
                             'Agents open pull requests as drafts and ask nobody to review them, so that is up to you.', 'review')
            return self.result(o, f['result_at'], f['result_at'], card)
        if f['status'] != 'needs_person' and f['result_at'] and self.now - parse_time(f['result_at']) <= UNSEEN_RESULT_SHOWN:
            card = self.card(o, 'goal', 'See what an agent did by itself: ' + f['title'], 'watch', 'you', 'It worked on this without asking you, and the '
                             'branch has changed since. It said: ' + f['result'], 'The merge can be tried again. Nobody else has looked at the change here.', 'review')
            # Only another fix is news, not what the goal does next.
            card['evidence'][0].update(version='fixed-' + contracts.digest(f['result_at'])[:20], since=None)
            return self.result(o, f['result_at'], f['result_at'], card)
        if f['status'] != 'needs_person':
            return self.quiet_observation(o, 'Reported as ' + f['status'] + '.')
        question = f['question']
        return [self.card(o, 'goal', question or 'Answer the agents working on “' + f['title'] + '”', 'today', 'you',
                          'The agents working on “' + f['title'] + '” need you.' + (' ' + f['detail'] if f['detail'] else ''),
                          'They cannot finish this without you.', 'answer', uncertainty=[] if question else ['The question was not reported.'])]

    # People who keep the person's work waiting

    def wait_for(self, person, o, since, still):
        """Note that something of the person's waits for someone. It did not begin before since, if that is known.

        still(o) says whether an earlier version of it waited too.
        """
        if self.priorities.get(o['subject']['project']) not in WORTH_CHASING or self.stale(o) or self.away(person) or self.ended(o):
            return
        begin = self.waiting_since(o, still)
        if since:
            begin = max(begin, parse_time(since))
        if working_days(begin, self.now) >= self.long_wait_days:
            self.waits.setdefault(person.strip().casefold(), []).append((begin, person, o))

    def waiting_since(self, o, still):
        """The latest time it can have begun. It was already so when a version that shows it was last changed."""
        first = o
        for x in self.history(o['source'], o['external_id']):
            if not still(x):
                break
            first = x
        return min(parse_time(t) for t in (first['changed_at'], first['since'], first['observed_at']) if t)

    def long_waits(self):
        """One card for each person who has kept something waiting for too long. Call it after from_observations()."""
        for person, waits in self.waits.items():
            yield from self.attempt('What waits for ' + waits[0][1], waits[0][2]['subject']['project'], self.long_wait, person, waits)

    def long_wait(self, key, waits):
        waits.sort(key=lambda w: (w[0], w[2]['external_id'], w[2]['source']))
        known, once = set(), []     # Two sources may report the same pull request.
        for wait in waits:
            called = names_of(wait[2]) if wait[2]['kind'] == 'pull_request' else set()
            if not called & known:
                once.append(wait)
            known |= called
        waits = once
        person, pulls = waits[0][1], [w for w in waits if w[2]['kind'] == 'pull_request']
        others, mine = len(waits) - len(pulls), {o['external_id'] for _, _, o in pulls}
        behind = {x['external_id'] for _, _, o in pulls for x in self.stack.above(o) if self.is_actor(x['facts']['author'])} - mine
        days = lambda begin: count((self.now - begin).days, 'day') if (self.now - begin).days else 'less than a day'
        what = lambda o: named(o) if o['kind'] == 'pull_request' else '“' + clip(o['facts'].get('question') or o['facts']['title'], 100) + '”'
        about = what(waits[0][2]) if len(waits) == 1 else names([count(n, word) for n, word in ((len(pulls), 'pull request'), (others, 'other question' if pulls else 'question')) if n])
        why = 'Waiting for ' + names([what(o) + ' (' + days(begin) + ')' for begin, _, o in waits[:3]] + ([str(len(waits) - 3) + ' more'] if len(waits) > 3 else [])) + '.'
        if behind:
            why += ' ' + count(len(behind), 'more pull request') + ' of yours ' + ('is' if len(behind) == 1 else 'are') + ' stacked on ' + ('it.' if len(pulls) == 1 else 'these.')
        failed = [o for begin, _, o in pulls if any(x['facts']['checks'] == 'failing' and parse_time(x['observed_at']) > begin for x in self.history(o['source'], o['external_id']))]
        if failed:
            why += ' The checks of ' + names([named(o) for o in failed[:3]] + ([str(len(failed) - 3) + ' more'] if len(failed) > 3 else [])) + ' failed for part of that time.'
        lead = min((o for _, _, o in waits), key=lambda o: PRIORITIES[self.priorities[o['subject']['project']]])
        # Only a new wait is news, not what else changes about the work. ask_again brings a card back that was dealt with.
        rows = [dict(evidence(o), since=None, version='waits-' + contracts.digest([key, begin.isoformat()])[:20]) for begin, _, o in waits]
        yield draft('ask', 'person:' + key, dict(project=lead['subject']['project']), 'Ask ' + person + ' about ' + about + ', waiting ' + days(waits[0][0]),
                    'today', 'you', why, 'This waits until ' + person + ' answers. Nothing here asks for you.', rows, 'nudge', 'optional', asked='inferred', about=dict(project='any'), details=dict(    # It stays the same card when the lead project changes.
                        waiting_on=person, ask_again=ASK_AGAIN, questions=[what(o) for _, _, o in waits if o['kind'] != 'pull_request'], holds_up=len(waits) + len(behind), pull_requests=[dict(
                            title=o['facts']['title'], source=o['source'], external_id=o['external_id'], head=o['facts']['head']) for _, _, o in pulls]))

    # Facts recorded in a project

    def from_projects(self):
        for project in self.projects.values():
            for stack in project['stacks']:
                for gate in stack.get('gates', ()):
                    yield from self.attempt('Approval ' + gate['id'], project['project'], self.approval, project, stack, gate)
            yield from self.attempt('The merge order', project['project'], self.next_in_order, project)
            for dependency in project['dependencies']:
                yield from self.attempt('Dependency ' + dependency['id'], project['project'], self.project_dependency, project, dependency)

    def project_evidence(self, project, *path, version):
        return dict(source='project', external_id='/'.join([project['project'], *path]), version=version, since=None,
                    observed_at=project['observed_at'], link=None)

    def approval(self, project, stack, gate):
        reviewer = gate['reviewer']['name']
        what = gate.get('title') or gate.get('scope') or gate['id']
        where = what + ' in ' + stack['title']
        path = (project['project'], stack['id'], gate['id'])
        if gate['status'] == 'satisfied':
            return self.nothing_needed(project['project'], 'Approval of ' + where, reviewer + ' approved it.', 'project', '/'.join(path))
        basis = self.project_evidence(project, *path[1:], version=gate['version'])
        about = dict(project=project['project'], workstream=stack.get('workstream'), stack=stack['id'], revision=stack['revision'])
        mine, withheld = self.is_actor(reviewer), gate.get('disposition') == 'withheld'
        reason = gate.get('reason')

        def card(title, lane, holder, why, action, kind='approval', also=(), **optional):
            optional['details'] = dict(optional.get('details') or {}, gate=list(path), scope=gate.get('scope'), reviewer=gate['reviewer'])
            return [draft(kind, 'gate:' + gate['id'], about, title, lane, holder, why,
                          'The launch review stays blocked.', [basis, *map(evidence, also)], action, asked='inferred', **optional)]

        if withheld and mine:
            return card('You are holding back approval of ' + where, 'watch', 'you', reason or 'You recorded no reason.', 'wait')
        if withheld:
            return card('Resolve ' + reviewer + '’s hold on ' + where, 'today', 'you',
                        reviewer + ' withheld approval' + (': ' + reason if reason else ' without a recorded reason.'), 'fix',
                        details=dict(waiting_on=reviewer))
        if gate.get('evidence_present') is False:
            # Before the code is merged this is ordinary unfinished work. After that, it is all that is left.
            merged = stack.get('code_status') == 'merged'
            return card('Get passing evidence for ' + where, 'today' if merged else 'watch', 'you' if merged else None,
                        ('The code is merged, but no' if merged else 'No') + ' passing evidence is recorded, so '
                        + ('you' if mine else reviewer) + ' cannot approve it yet.', 'prove', details=dict(waiting_on=reviewer),
                        uncertainty=[] if merged else ['The project does not say who will produce the evidence.'])
        if mine:
            return card('Approve or hold back ' + where, 'today', 'you', 'You are the named reviewer and the evidence is ready.', 'review')
        away = self.away(reviewer)
        if away:
            return card('Find another reviewer for ' + where, 'today', 'you', self.away_text(reviewer, away) + '.', 'route', kind='route',
                        also=[away], details=dict(waiting_on=reviewer))
        return card('Waiting for ' + reviewer + ' to approve ' + where, 'watch', {'name': reviewer},
                    'The evidence is ready and ' + reviewer + ' is the named reviewer.', 'wait', details=dict(waiting_on=reviewer))

    def project_dependency(self, project, row):
        """The same rules as a dependency from any other source."""
        facts = {k: row.get(k) for k in ('question', 'status', 'requester', 'holder', 'due', 'answer')}
        basis = self.project_evidence(project, 'dependency', row['id'], version=row['version'])
        cards = self.question(dict(basis, kind='dependency', subject=dict(project=project['project']), facts=facts, asked='inferred'))
        if row.get('due_label') and not row.get('due'):
            for card in cards:
                card['why'] += ' The plan needs it by ' + clip(row['due_label']) + '.'
        return cards

    def next_in_order(self, project):
        """What nothing recorded holds back and this person can move. The project page shows everyone's."""
        order = project.get('merge_order') or {}
        steps = {}
        in_review = {s['id'] + '/' + c['id'] for s in project['stacks'] for g in s.get('gates', ())
                     if g['status'] != 'satisfied' for c in g.get('changes', ())}
        for item in order.get('next', ()):
            step = item['step']
            if step == 'review' and item['ref'] in in_review:
                continue        # It already has an approval card.
            people = item.get('people') or [item['person']]
            if step == 'review' and not any(people) and self.is_actor(item['owner']):
                step = 'reviewer'
            elif not any(self.is_actor(p) for p in people):
                continue
            known = {item.get('pull_request'), web_address(item.get('url'))} - {None}
            if step == 'merge' and self.held_item(project['project'], item.get('pull_request'), item.get('url')):
                self.nothing_needed(project['project'], item['title'], 'The merge order holds the same pull request back in another place.',
                                    'project', project['project'] + '/next/' + item['ref'])
                continue
            report = next((self.reported[k] for k in sorted(known) if k in self.reported), None)
            # What the pull request says now counts for more than the plan, if it can say what this person must do.
            if report and (step == 'review' or self.is_actor(report['facts']['author']) or report['facts']['state'] != 'open'):
                if known & self.carded:
                    continue
                if not self.stale(report) and not self.ended(report):
                    self.nothing_needed(project['project'], item['title'], 'The plan says that you have the next step, but its pull request '
                                        + ('is stacked on another one that comes first.' if known & self.follows else 'needs nothing from you.'), 'project', project['project'] + '/next/' + item['ref'])
                    continue
            if step == 'merge' and item['checks'] == 'pending':
                step = 'checks'
            if step in STEPS:
                steps.setdefault(step, []).append(item)
            else:
                self.nothing_needed(project['project'], item['title'], {
                    'merging': 'It is merging by itself.', 'write': 'It still has to be written.'}.get(step, 'Its next step is recorded as ' + str(step) + '.'),
                    'project', project['project'] + '/next/' + item['ref'])
        for step, items in steps.items():
            one, many, action = STEPS[step]
            waits, later = step == 'checks', max(i['unblocks'] for i in items)
            it = 'it' if len(items) == 1 else 'them'
            why = ('Nobody is recorded as the reviewer.' if step == 'reviewer' else 'Approved, with checks running.' if waits else
                   ' '.join(dict.fromkeys(i['blocker'].rstrip('.') + '.' for i in items if i.get('blocker'))) or 'Something blocks ' + it + ', and the plan does not say what.' if step == 'fix' else
                   'The recorded plan puts nothing else before ' + it + '.')
            if later:
                why += ' ' + str(later) + (' later item waits' if later == 1 else ' later items wait') + ' for ' + (
                    'it.' if len(items) == 1 else 'one of them.')
            unknown = [i for i in items if i['checks'] is None] if step == 'merge' else []
            yield draft('next', 'next:' + step, dict(project=project['project']),
                        one + '“' + items[0]['title'] + '”' if len(items) == 1 else many.replace('{n}', str(len(items))),
                        'watch' if waits else 'today', None if waits else 'you', why.strip(),
                        'Later work keeps waiting.' if later else 'This part of the plan stays unfinished.',
                        [self.project_evidence(project, 'next', i['ref'], version=i.get('version') or 'content-' + contracts.digest(
                            [i['ref'], i['status'], i['checks'], i['person'], i.get('blocker')])[:20]) for i in items],
                        action, 'optional' if step == 'reviewer' else 'deliver', asked='inferred', details=dict(items=items), uncertainty=[
                            'The plan does not say whether the checks pass' + (
                                '.' if len(items) == 1 else ' for ' + str(len(unknown)) + ' of them.')] if unknown else [])
        problems = order.get('problems') or ()
        if problems:
            yield draft('plan', 'plan-conflicts', dict(project=project['project']), 'Fix the merge order: ' + problems[0] if len(problems) == 1 else
                        'Fix ' + str(len(problems)) + ' conflicts in the merge order', 'today', 'you', ' '.join(problems),
                        'The order after these points cannot be trusted.', [self.project_evidence(
                            project, 'merge-order', version=order.get('problems_version') or 'content-' + contracts.digest(sorted(problems))[:20])], 'plan', 'optional', asked='inferred')


def count(n, word):
    return str(n) + ' ' + word + ('' if n == 1 else 's')


def working_days(begin, end):
    """The days between two times without Saturdays and Sundays, in UTC. A part of a day counts as that part."""
    total, at = timedelta(0), begin
    while at < end:
        midnight = (at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if at.weekday() < 5:
            total += min(midnight, end) - at
        at = midnight
    return total / timedelta(days=1)


class Stack:
    """Which open pull requests are built on which others, from their branches."""

    def __init__(self, observations):
        self.items = observations
        branches = {}
        for o in observations:
            if '#' in o['external_id'] and o['facts']['branch'] and o['facts']['branch'] not in TRUNKS:
                branches.setdefault(self.place(o, 'branch'), []).append(o)
        # Two open pull requests from one branch do not say which of them the next one builds on.
        parents = {self.key(o): found[0] for o in observations if len(found := branches.get(self.place(o, 'base'), ())) == 1}
        self.children = Counter(self.key(x) for x in parents.values())
        self._below, self._above = {}, {}
        for o in observations:
            rows, seen, x = [], {self.key(o)}, o
            while (x := parents.get(self.key(x))) and self.key(x) not in seen:
                seen.add(self.key(x))
                rows.append(x)
            if x is o:
                rows = []       # A loop has no lowest one, so each stands alone.
            self._below[self.key(o)] = rows
            for x in rows:
                self._above.setdefault(self.key(x), []).append(o)

    @staticmethod
    def key(o):
        return o['source'], o['external_id']

    @staticmethod
    def place(o, end):
        return o['source'], o['external_id'].rpartition('#')[0], o['facts'][end]

    def below(self, o):
        """What it is built on, nearest first."""
        return self._below.get(self.key(o), [])

    def branches_out(self, o):
        """Several are built directly on it, as on a shared branch."""
        return self.children[self.key(o)] > 1

    def above(self, o):
        return self._above.get(self.key(o), [])


class Bases:
    """Pull requests whose base is the branch of another one that has ended. A code host may keep that branch, and the base with it."""

    def __init__(self, observations):
        self.open, self.gone, self.used, self.usual = set(), {}, Counter(), set()
        for o in observations:
            if '#' not in o['external_id']:
                continue
            if o['facts']['base'] in TRUNKS:
                self.usual.add((o['source'], o['external_id'].rpartition('#')[0]))
            if o['facts']['state'] == 'open' and o['facts']['base']:
                self.used[Stack.place(o, 'base')] += 1
            if o['facts']['branch'] and o['facts']['branch'] not in TRUNKS:
                if o['facts']['state'] == 'open':
                    self.open.add(Stack.place(o, 'branch'))
                else:
                    self.gone.setdefault(Stack.place(o, 'branch'), []).append(o)

    def ended(self, o):
        """The merged or closed pull request whose branch this one would merge into, or None."""
        if '#' not in o['external_id'] or not o['facts']['base'] or Stack.place(o, 'base') in self.open:
            return None
        return max(self.gone.get(Stack.place(o, 'base'), ()), key=lambda x: (x['changed_at'] or x['since'] or x['observed_at'], x['external_id']), default=None)

    @staticmethod
    def ended_at(ended):
        # A later comment moves changed_at, and the first read of an old merge sets since.
        return min((parse_time(t) for t in (ended['changed_at'], ended['since']) if t), default=None)

    def settled(self, o, ended):
        """Whether the host has had time to move the base by itself, as it does when it deletes a merged branch."""
        at = self.ended_at(ended)
        return ended['facts']['state'] != 'merged' or at is None or parse_time(o['observed_at']) - at > timedelta(minutes=5)

    def was_beneath(self, o, ended, history):
        """Whether the two were steps of one stack. Otherwise the branch may be one that lives on, such as a release branch."""
        place, at = Stack.place(o, 'base'), self.ended_at(ended)
        if len(self.gone[place]) > 1 or self.used[place] > 1 or ended['facts']['author'] != o['facts']['author'] or at is None:
            return False
        return any(h['facts']['base'] == o['facts']['base'] and parse_time(h['since']) <= at for h in history(o['source'], o['external_id']))

    def unexplained(self, o):
        """Whether the base is no usual main branch, although this repository has one, and nothing reported has that branch."""
        if '#' not in o['external_id'] or not o['facts']['base'] or o['facts']['base'] in TRUNKS:
            return False
        place = Stack.place(o, 'base')
        return place[:2] in self.usual and place not in self.open and place not in self.gone


def base_ended(ended, settled=True):
    if not settled:
        return 'its base was still the branch of ' + named(ended) + ' when it was last read, just after that one merged'
    return 'its base is still the branch of ' + named(ended) + ', which ' + ('has merged' if ended['facts']['state'] == 'merged' else 'was closed without merging')


def named(o, quote='“”'):
    """'#41 “Its title”', because titles in a long stack look alike."""
    _, mark, number = o['external_id'].rpartition('#')
    title = quote[:1] + o['facts']['title'] + quote[1:]
    return mark + number + ' ' + title if mark else title


def web_address(url):
    return url.rstrip('/') if url else None


def names_of(o):
    """How a plan may refer to this pull request."""
    return {o['external_id'], web_address(o['link'] and o['link']['url'])} - {None}


def ended_stack(stack):
    """Why a stack no longer needs work, or None if it does."""
    if stack is None or stack.get('state', 'active') == 'active':
        return None
    by = stack.get('absorbed_by')
    return stack['title'] + ' was ' + ('absorbed' + (' by ' + by if by else '') if stack['state'] == 'absorbed' else 'closed') + '.'


def attempt_time(o):
    f = o['facts']
    return parse_time(f['finished_at'] or f['started_at'] or o['changed_at'] or o['observed_at'])


def latest_attempt(reports, head=None):
    """The report to believe about merging one pull request at this commit, or None.

    Sources are read at different times and may describe the same try. So a known
    failure stands until another report is clearly about a later try.
    """
    rows = sorted((o for o in reports if not (head and o['facts']['head'] and o['facts']['head'] != head)),
                  key=lambda o: (attempt_time(o), o['source'], o['external_id']))
    failed = [o for o in rows if o['facts']['status'] == 'failed']
    if not failed:
        return rows[-1] if rows else None
    over = attempt_time(failed[-1])

    def later(o):
        started = o['facts']['started_at']
        if started or o['facts']['status'] in ('ended', 'cancelled'):     # With no start, it may be that same failure.
            return bool(started) and parse_time(started) > over
        return attempt_time(o) > over
    newer = [o for o in rows if o['facts']['status'] != 'failed' and later(o)]
    return newer[-1] if newer else failed[-1]


def lacked_approval(attempt, f):
    """Whether the merge system rules out the usual causes, and there was no approval then or there is none now that anyone was asked for."""
    if attempt['facts']['cause'] != 'other' or attempt['facts']['failing_checks'] or not f['reviewers']:
        return False        # Without a word about reviewers, nobody may have to review here.
    given = [r['at'] for r in f['reviewers'] if r['state'] == 'approved']
    if not given:
        return not any(r['state'] == 'requested' for r in f['reviewers'])
    return all(at and parse_time(at) > attempt_time(attempt) for at in given)


def failed_merge(f):
    detail = names(f['failing_checks']) if f['failing_checks'] else 'a conflict' if f['cause'] == 'conflict' else \
        'its checks' if f['cause'] == 'checks' else None
    return 'the last merge attempt failed' + (' on ' + detail if detail else '')


def approval_doubts(approved, older):
    if any(older(r) for r in approved):
        return ['An approval was given for an older version of the code.']
    return ['The source does not say which version was approved.'] if any(older(r) is None for r in approved) else []


def join(cards):
    """One reviewer holding up a long stack is one thing to do, not one for each pull request."""
    lead = min(cards, key=lambda c: c['lane'] != 'today')
    if len(cards) == 1:
        return lead
    details = dict(lead['details'], pull_requests=[p for c in cards for p in c['details']['pull_requests']])
    details.pop('facts')
    rows = []
    for row in (e for c in cards for e in c['evidence']):
        if row not in rows:
            rows.append(row)
    return dict(lead, title=clip(details['many'].replace('{these}', these(details['pull_requests']))), subject=dict(lead['subject'], revision=None),
                evidence=rows, details=details, uncertainty=list(dict.fromkeys(u for c in cards for u in c['uncertainty'])))


def these(pulls):
    """"#202 to #205", so that two cards about several pull requests do not look the same."""
    ids = [p['external_id'].rpartition('#') for p in pulls]
    if len({repository for repository, _, _ in ids}) > 1 or not all(mark and number.isdecimal() for _, mark, number in ids):
        return str(len(pulls)) + ' pull requests, such as “' + clip(pulls[0]['title'], 60) + '”'
    runs = []
    for n in sorted({int(number) for _, _, number in ids}):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    parts = ['#' + str(a) + ('' if a == b else (', #' if b == a + 1 else ' to #') + str(b)) for a, b in runs]
    return ', '.join(parts) if len(parts) <= 4 else ', '.join(parts[:3]) + ' and ' + str(sum(b - a + 1 for a, b in runs[3:])) + ' more'


def evidence(o):
    return {k: o[k] for k in ('source', 'external_id', 'version', 'since', 'observed_at', 'link')}


def mark_revision(card, old, new):
    card['uncertainty'].append('Check against new revision ' + new + '. This was about revision ' + old + '.')
    card['details']['checked_revision'], card['details']['current_revision'] = old, new
