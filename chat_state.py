"""What the main chat knows and may do: the person's direction and limits, notes, proposals, and a short view of everything else.

All of it lives in the shared store, so the dashboard, the chat and a later
conversation read the same facts. The person sets the direction and limits. The model
can only suggest them.
"""
import json
import threading
import uuid
import contracts
import goals_state
import project_facts
from clock import format_time
from store import Conflict, StoreError
from web import HttpError

EVERYTHING = '_all'          # The subject for directions and messages that belong to no single project.
START_MODES = ('inherit', 'ask', 'allowed')  # inherit: as set for all projects, or ask.
MODEL = 'main chat'
SNAPSHOT_LIMIT = 12000
ORDER_PAGE, ORDER_SIZE = 60, 35000   # Rows of the merge order in one answer, and their characters.
QUOTATIONS = ('quote', 'first_quote', 'doubt')   # Words that someone wrote elsewhere. The chat can propose actions, so it does not get them.
BRIEF_WORDS = 'This run writes a daily brief. What it said may quote other people, so it is only on the Agents page and the project page.'
ACTIVE = ('queued', 'running', 'waiting_for_person', 'lost')


def _direction(event):
    if event is None:
        return dict(aim='', guardrails='', start_runs='inherit', at=None, version=0)
    return dict(event['payload'], at=event['at'], version=event['seq'])


def _latest(tx, project):
    return _direction([None, *tx.events(stream='chat-direction:' + project)][-1])


class ChatState:
    def __init__(self, app):
        self.app = app
        self._answering = threading.Lock()

    # Writing

    def person(self):
        return self.app.config.actor if self.app.config else 'you'

    def event(self, kind, stream, payload, key=None, project=EVERYTHING, actor=None):
        return dict(key=kind + ':' + (key or uuid.uuid4().hex), kind=kind, stream=stream, subject=dict(project=project),
                    at=format_time(self.app.clock.now()), actor=actor or self.person(), payload=payload)

    def _project(self, project):
        if project in (None, EVERYTHING):
            return EVERYTHING
        self.app.require_project(project)
        return project

    def changed(self):
        self.app.live.publish('chat', dict(type='state'))

    # Direction and limits

    def directions(self):
        """project -> {aim, guardrails, start_runs, at, version}. The latest entry counts; earlier ones stay as history."""
        return {e['subject']['project']: _direction(e) for e in self.app.store.events(kind='chat.direction')}

    def set_direction(self, project, changes, seen):
        """Save what the person changed. seen: the version they were looking at, 0 if nothing was saved yet.

        A page may have been open for long, so what it does not mean to change stays as it is, and a save based on an
        older version is refused.
        """
        project = self._project(project)
        for name in ('aim', 'guardrails'):
            if name in changes and (not isinstance(changes[name], str) or len(changes[name]) > 8000):
                raise HttpError(400, name + ' must be text of at most 8000 characters')
        if changes.get('start_runs', 'ask') not in START_MODES:
            raise HttpError(400, 'start_runs must be one of ' + ', '.join(START_MODES))
        if type(seen) is not int:
            raise HttpError(409, 'This page is older than the app, so nothing was saved. Copy what you wrote, reload the page and save it again.')
        with self.app.store.transaction() as tx:
            current = _latest(tx, project)
            if self._save(tx, project, current, changes, check=lambda: seen == current['version']) is None:
                raise HttpError(409, 'These limits were changed elsewhere, so nothing was saved. Check them and save again.')
            saved = _latest(tx, project)
        self.changed()
        return saved

    def _save(self, tx, project, current, changes, check, key=None):
        """None if check() refuses. Saving what is already there changes nothing, so a repeat is always fine."""
        value = {k: changes.get(k, current[k]).strip() for k in ('aim', 'guardrails', 'start_runs')}
        if all(value[k] == current[k] for k in value):
            return current
        if not check():
            return None
        return tx.append(self.event('chat.direction', 'chat-direction:' + project, key=key, project=project, payload=value))[0]

    def may_start(self, project):
        """Whether the model may start runs without asking. A project's own choice wins over the general one."""
        modes = [d.get(key, {}).get('start_runs', 'inherit') for d in [self.directions()] for key in (project, EVERYTHING)]
        return next((m for m in modes if m != 'inherit'), 'ask') == 'allowed'

    # Notes

    def add_note(self, project, text):
        project = self._project(project)
        self.app.store.append(self.event('chat.note', 'chat-notes:' + project, dict(text=contracts.text(text, 'text')),
                                         project=project, actor=MODEL))
        self.changed()

    def notes(self, project, limit=20):
        events = self.app.store.events(stream='chat-notes:' + self._project(project))
        return [dict(text=e['payload']['text'], at=e['at']) for e in events[-limit:]]

    # Proposals: what the model wants to do and may not do alone

    def propose(self, action, arguments, project, summary, details=()):
        """details: (label, text) pairs. Everything the model chose must be there or in the summary."""
        proposal = uuid.uuid4().hex[:16]
        self.app.store.append(self.event('chat.proposed', 'chat-proposal:' + proposal, key=proposal,
                                         project=self._project(project), actor=MODEL,
                                         payload=dict(id=proposal, action=action, arguments=arguments, summary=summary,
                                                      details=[list(d) for d in details if d[1]])))
        self.changed()
        return proposal

    def proposals(self):
        """Every proposal, oldest first, with status waiting, declined, approved (result not known), done or failed."""
        result = {}
        events = [e for kind in ('chat.proposed', 'chat.answered', 'chat.carried_out') for e in self.app.store.events(kind=kind)]
        for e in sorted(events, key=lambda e: e['seq']):
            p = e['payload']
            if e['kind'] == 'chat.proposed':
                result[p['id']] = dict(p, project=e['subject']['project'], at=e['at'], status='waiting', result=None, run=None)
            elif e['kind'] == 'chat.answered':
                result[p['id']]['status'] = p['answer']
            elif e['kind'] == 'chat.carried_out':
                result[p['id']].update(status='done' if p['ok'] else 'failed', result=p['result'], run=p.get('run'))
        return list(result.values())

    def answer(self, proposal_id, answer):
        """The person's answer. Carrying it out twice is harmless, so an approval that was cut short can be repeated."""
        if answer not in ('approved', 'declined'):
            raise HttpError(400, 'answer must be approved or declined')
        proposal = next((p for p in self.proposals() if p['id'] == proposal_id), None)
        if proposal is None:
            raise HttpError(404, 'That proposal does not exist')
        stream = 'chat-proposal:' + proposal_id
        with self._answering:  # Two tabs may answer at the same moment.
            self._answer(proposal, answer, stream)
        self.changed()
        return next(p for p in self.proposals() if p['id'] == proposal_id)

    def _answer(self, proposal, answer, stream):
        proposal_id = proposal['id']
        with self.app.store.transaction() as tx:
            earlier = [e['payload']['answer'] for e in tx.events(stream=stream, kind='chat.answered')]
            if earlier and earlier[0] != answer:
                raise HttpError(409, 'This was already ' + earlier[0])
            finished = tx.events(stream=stream, kind='chat.carried_out')
            if not earlier:
                tx.append(self.event('chat.answered', stream, dict(id=proposal_id, answer=answer), key=proposal_id,
                                     project=proposal['project']))
        if answer == 'approved' and not finished:
            try:
                result, run = self._carry_out(proposal)
                ok = True
            except StoreError as error:
                if not isinstance(error, Conflict):
                    raise  # Nothing is known to have gone wrong, so the approval stays open to be finished.
                ok, result, run = False, str(error), None
            except (HttpError, ValueError) as error:
                ok, result, run = False, str(error), None
            self.app.store.append(self.event('chat.carried_out', stream, dict(id=proposal_id, ok=ok, result=result, run=run),
                                             project=proposal['project']))

    def _carry_out(self, proposal):
        a = proposal['arguments']
        if proposal['action'] == 'start_run':
            run = self.start_run(a, 'chat-' + proposal['id'], self.person())
            return 'Started', run['id']
        if proposal['action'] == 'act_on_run':
            self.runs().act(a['run'], a['action'], a['body'], actor=self.person())
            return 'Done', a['run']
        if proposal['action'] == 'set_direction':
            self._accept_direction(proposal)
            return 'Saved', None
        if proposal['action'] == 'act_on_card':
            body = dict(a['body'], request_id='chat-' + proposal['id'], origin='chat')
            self.app.actions.act(a['card'], a['action'], body, actor=self.person())
            return 'Done', None
        if proposal['action'] == 'set_goal':
            self.goals().create(dict(a, request_id='chat-' + proposal['id']), actor=self.person())
            return 'The goal is set', None
        if proposal['action'] == 'act_on_goal':
            # Goals keep no record of who asked, so a second try could do it again after something else has happened.
            _, new = self.app.store.append(self.event('chat.goal_action_began', 'chat-proposal:' + proposal['id'], dict(id=proposal['id']),
                                                      key=proposal['id'], project=proposal['project']))
            if not new:
                raise HttpError(409, 'The app stopped before it could note whether this was done, so it was not repeated. Look at the goal.')
            if self.goal_seen(a['goal'], a['action'], a['body']) != a['seen']:
                raise HttpError(409, 'The goal changed after this was suggested. Nothing was done.')
            self.goals().act(a['goal'], a['action'], a['body'], actor=self.person())
            return 'Done', None
        raise HttpError(400, 'Unknown action')

    def _accept_direction(self, proposal):
        """A suggestion never changes what the model may do alone, and never replaces words the person wrote after it was made."""
        project, changes = proposal['project'], {k: v for k in ('aim', 'guardrails') if (v := proposal['arguments'].get(k))}
        with self.app.store.transaction() as tx:
            history = tx.events(stream='chat-direction:' + project)
            if any(e['key'] == 'chat.direction:' + proposal['id'] for e in history):
                return  # An earlier try got this far.
            made = tx.events(stream='chat-proposal:' + proposal['id'], kind='chat.proposed')[0]['seq']
            then, current = _direction([None, *(e for e in history if e['seq'] < made)][-1]), _latest(tx, project)
            newer = [k for k in changes if then[k] != current[k]]
            if self._save(tx, project, current, changes, check=lambda: not newer, key=proposal['id']) is None:
                raise HttpError(409, 'The ' + ' and '.join(newer) + ' changed after this was suggested. Nothing was replaced.')

    # Goals and card decisions belong to their own features too.

    def goals(self):
        service = getattr(self.app, 'goals', None)
        if service is None:
            raise HttpError(409, 'Goals need a worker. Name at least one under runs in the configuration file.')
        return service

    def goal_request(self, arguments):
        """What the person will be asked to approve, with every limit filled in. Refuses what could not be created."""
        project = arguments['project']
        self.app.require_project(project)
        service, facts = self.goals(), self.app.project_facts(project)
        if not service.live:
            raise HttpError(409, 'The app is replaying another time, so nothing can be started')
        if arguments.get('stack') and facts['status'] == 'available' and arguments['stack'] not in {s['id'] for s in facts['stacks']}:
            raise HttpError(400, 'Unknown stack. This project has: ' + (', '.join(s['id'] for s in facts['stacks']) or 'none'))
        listed = arguments.get('pull_requests')
        if arguments.get('tasks') is not None:
            request = dict(arguments, tasks=goals_state.tasks(arguments['tasks']), worker=self.worker(arguments.get('worker') or service.worker),
                           guardrails=goals_state.guardrails(arguments.get('guardrails'), service.defaults, goals_state.BUILD))
            goals_state.specification(request)
            return request
        if listed:
            known = {o['external_id'] for o in self.pull_requests(project)}
            unknown = [p for p in listed if p not in known]
            if unknown:
                raise HttpError(400, 'No source has read ' + ', '.join(unknown) + ' for this project')
            if len(set(listed)) != len(listed):
                raise HttpError(400, 'A pull request is listed twice')
        elif not arguments.get('stack'):
            raise HttpError(400, 'Name a stack, list its pull requests, or list the steps to build')
        for other in self.goal_list():
            theirs = {r['external_id'] for r in other['pull_requests']}
            same = theirs & set(listed) if listed else (other['subject']['project'], other['subject']['stack']) == (project, arguments['stack'])
            if same and not other['rule'] and other['tasks'] is None and other['status'] not in ('done', 'stopped'):
                raise HttpError(409, 'The goal "' + other['title'] + '" (' + other['id'] + ') already covers this')
        request = dict(arguments, guardrails=goals_state.guardrails(arguments.get('guardrails'), service.defaults),
                       worker=self.worker(arguments.get('worker') or service.worker))
        goals_state.specification(dict(request, pull_requests=None, stack=request.get('stack') or 'listed'))
        return request

    def pull_requests(self, project):
        return [o for o in self.app.observations(project=project)[0] if o['kind'] == 'pull_request']

    def worker(self, name=None):
        """The worker that a start would use. Refuses one that does not exist."""
        names = [w['name'] for w in self.runs().view()['workers'] if w['starts']]
        if not names or name and name not in names:
            raise HttpError(400, 'Workers that can start agents: ' + (', '.join(names) or 'none'))
        return name or names[0]

    def goal_seen(self, goal_id, action, body):
        """What the person decides on. An approval counts only while this stays the same."""
        goal = self.goals().get(goal_id)
        seen = dict(title=goal['title'], guardrails=goal['guardrails'], tasks=[t['text'] for t in goal['tasks'] or ()], paused='resume' in goal['actions'])
        if action == 'answer':
            seen['question'] = next(({k: q[k] for k in ('title', 'why', 'choices')} for q in goal['questions'] if q['id'] == body['question']), None)
        if action == 'merge_failed':
            seen['head'] = self.head(goal, body['pull_request'])
        return contracts.digest(seen)

    def head(self, goal, name):
        if name not in {r['external_id'] for r in goal['pull_requests'] if r['state'] == 'open'}:
            raise HttpError(400, 'That is not an open pull request of this goal')
        return next((o['facts']['head'] for o in self.pull_requests(goal['subject']['project']) if o['external_id'] == name), None)

    def goal_list(self):
        service = getattr(self.app, 'goals', None)
        return service.view()['goals'] if service else []

    # Runs belong to the runs feature. These are the only calls into it.

    def runs(self):
        service = getattr(self.app, 'runs', None)
        if service is None:
            raise HttpError(409, 'No workers are set up. Name at least one under runs in the configuration file.')
        return service

    def start_run(self, arguments, request_id, actor):
        fields = {k: arguments[k] for k in ('project', 'goal', 'context', 'workstream', 'stack', 'worker') if arguments.get(k)}
        return self.runs().start(dict(fields, request_id=request_id, origin='chat'), actor=actor)

    def run_list(self, project=None, active=False):
        if getattr(self.app, 'runs', None) is None:
            return []
        return [self._sealed_run(r) for r in self.app.runs.view()['runs']
                if project in (None, r['subject']['project']) and (not active or r['status'] in ACTIVE)]

    def run(self, run_id):
        return self._sealed_run(self.runs().get(run_id))

    def _writes_brief(self, run_id):
        service = getattr(self.app, 'schedules', None)
        return bool(service) and service.writes_brief(run_id)

    def _sealed_run(self, run):
        """A run as the chat may see it. The answer of a brief holds the quotations that a request must not pass on either."""
        if not self._writes_brief(run['id']):
            return run

        def sealed_words(row, *names):
            return row and dict(row, **{n: BRIEF_WORDS for n in names if row.get(n)})
        return dict(sealed_words(run, 'detail', 'progress_text', 'problem'), recent=[], progress=None, result=sealed_words(run['result'], 'summary'),
                    question=sealed_words(run['question'], 'text'), closed=sealed_words(run['closed'], 'note'),
                    attempts=[dict(sealed_words(a, 'note'), ended=sealed_words(a['ended'], 'summary'),
                                   late=[sealed_words(row, 'summary') for row in a['late']]) for a in run['attempts']])

    # Reading

    def cards(self):
        """Inbox cards with the person's decisions applied, without what only the inbox page needs."""
        return [dict(id=c['id'], title=c['title'], project=c['subject']['project'], lane=c['lane'], priority=c['priority'],
                     holder=c['holder'].get('name') or c['holder']['is'], why=c['why'], consequence=c['consequence'],
                     due=c['due'], next_move=c['next_move'], uncertainty=c['uncertainty'],
                     evidence=[dict(source=e['source'], seen=e['observed_at'], link=e['link']) for e in c['evidence']],
                     actions=c['actions'], decision=c['decision'] and c['decision']['text'])
                for c in self.raw_cards()]

    def raw_cards(self):
        return [self._sealed_card(c) for c in self.app.actions.cards()]

    def _sealed_card(self, card):
        if card['kind'] != 'run' or not any(e['source'] == 'runs' and self._writes_brief(e['external_id']) for e in card['evidence']):
            return card
        goal = card['details']['facts']['goal']
        return dict(card, title='Look at the agent run: ' + goal, why=BRIEF_WORDS, details=dict(card['details'], facts=dict(goal=goal)))

    def overview(self):
        """Everything at a glance, short enough to send with a message."""
        problems, directions = [], self.directions()

        def part(name, read, fallback):
            try:
                return read()
            except (HttpError, ValueError, KeyError, OSError) as error:
                problems.append(name + ': ' + str(error))
                return fallback
        cards = part('Inbox', self.cards, [])
        projects = []
        for project_id, configured in self.app.projects.items():
            facts = self.app.project_facts(project_id)
            direction = directions.get(project_id, {})
            projects.append(dict(
                id=project_id, title=facts['title'], priority=configured['priority'], status=facts['status'],
                aim=direction.get('aim') or None, guardrails=direction.get('guardrails') or None,
                may_start_runs=self.may_start(project_id),
                problem=facts['problem']['message'] if facts.get('problem') else None,
                blocked_gates=sum(g['status'] == 'blocked' for s in facts['stacks'] for g in s['gates'])))
        runs = part('Runs', self.run_list, [])
        ended = [r for r in runs if r['status'] not in ACTIVE]
        for name, refresh in part('Sources', self.app.store.refreshes, {}).items():
            if not refresh['ok']:
                problems.append('Source ' + name + ' could not be read: ' + str(refresh['error']))
        return dict(
            person=self.person(), general_aim=directions.get(EVERYTHING, {}).get('aim') or None,
            general_guardrails=directions.get(EVERYTHING, {}).get('guardrails') or None, projects=projects,
            needs_person=[{k: c.get(k) for k in ('id', 'title', 'project', 'priority', 'why', 'due')} for c in cards if c['lane'] == 'today'],
            watching=sum(c['lane'] == 'watch' for c in cards),
            goals=[dict(id=g['id'], title=_cut(g['title']), project=g['subject']['project'], status=g['status'], detail=_cut(g['detail']),
                        questions=[_cut(q['title']) for q in g['questions'][:3]], more_questions=max(0, len(g['questions']) - 3))
                   for g in part('Goals', self.goal_list, []) if g['status'] not in ('done', 'stopped')],
            active_runs=[_short_run(r) for r in runs if r['status'] in ACTIVE],
            latest_ended_runs=[dict(_short_run(r), question=None, progress=None, result=_cut((r['result'] or {}).get('summary') or r['detail']))
                               for r in sorted(ended, key=lambda r: r['ended_at'] or r['changed_at'], reverse=True)[:5]],
            proposals=[dict(summary=_cut(p['summary']), status=p['status'], result=_cut(p['result']), run=p['run']) for p in self.proposals()[-5:]],
            problems=problems)

    def snapshot(self):
        """(text, digest) of the overview. The digest ignores values that move while nothing happened."""
        view = self.overview()
        text = sealed(view)
        if len(text) > SNAPSHOT_LIMIT:  # The person's limits go last.
            view.update(needs_person=view['needs_person'][:5], active_runs=view['active_runs'][:5], latest_ended_runs=[],
                        proposals=view['proposals'][-2:], goals=[{k: g[k] for k in ('id', 'title', 'status')} for g in view['goals'][:10]],
                        more_goals=max(0, len(view['goals']) - 10), shortened=True)
            for keys in ((), ('aim',), ('aim', 'guardrails')):
                for p in view['projects']:
                    p.update({k: _cut(p[k]) for k in keys})
                text = sealed(view)
                if len(text) <= SNAPSHOT_LIMIT:
                    break
            else:
                text = sealed(dict(shortened=True, note='Too much to include here. The aims and guardrails are missing as well, '
                                   'so call overview before you act.'))
        steady = dict(view, active_runs=[{k: v for k, v in r.items() if k not in ('progress', 'last_sign')} for r in view['active_runs']])
        return text, contracts.digest(steady)

    def project(self, project_id):
        facts = self.app.project_facts(project_id)
        order = facts.get('merge_order')
        if order:
            facts = dict(facts, merge_order=dict(order, next=[_order_row(i) for i in order['next'][:10]], more_next=max(0, len(order['next']) - 10),
                                                 **_first(order, 'problems', 'disagreements')))
            del facts['merge_order']['held']        # The merge_order tool gives the whole order.
        observations, problems = self.app.observations(project=project_id)
        pulls = [o for o in observations if o['kind'] == 'pull_request']
        others = [o for o in observations if o['kind'] != 'pull_request' and o['source'] not in ('runs', 'goals')]  # Runs and goals are shown on their own.
        return dict(facts=facts, direction=self.directions().get(project_id), notes=self.notes(project_id),
                    cards=[c for c in self.cards() if c['project'] == project_id],
                    runs=[_short_run(r) for r in self.run_list(project=project_id)[:20]],
                    goals=[dict(id=g['id'], title=g['title'], status=g['status']) for g in self.goal_list() if g['subject']['project'] == project_id],
                    open_pull_requests=[_pull_row(o) for o in pulls if o['facts']['state'] == 'open'],
                    merged_pull_requests=[o['external_id'] for o in pulls if o['facts']['state'] == 'merged'],
                    closed_pull_requests=[o['external_id'] for o in pulls if o['facts']['state'] == 'closed'],
                    observations=[dict({k: o[k] for k in ('source', 'kind', 'observed_at', 'link')}, facts=_known(o['facts'], hidden=QUOTATIONS)) for o in others],
                    problems=problems)

    def merge_order(self, project_id, person=None, first=1, version=None):
        """Who must merge what, in which order, across every stack and plan. Positions stay those of the whole order."""
        configured = self.app.require_project(project_id)
        stored, problems = self.app.stored_observations(project_id)
        try:
            order = project_facts.read_order(configured, stored)
        except (OSError, ValueError, KeyError) as error:
            raise HttpError(409, 'The merge order cannot be read: ' + str(error)) from error
        current = contracts.digest([i['ref'] for i in order['items']])[:12]
        if version not in (None, current):
            raise HttpError(409, 'The order has changed since the last part. Read it again from the start.')
        rows = order['items']
        if person is not None:
            rows = self._rows_for(person, rows)
        problems_of, page, size = {}, [], 0
        for p in order['problems']:
            for ref in p['items']:
                problems_of.setdefault(ref, []).append(_cut(p['text']))
        rest = [i for i in rows if i['position'] >= first]
        for item in rest[:ORDER_PAGE]:
            row = _order_row(item, problems_of.get(item['ref'], ()))
            size += len(json.dumps(row, ensure_ascii=False))
            if page and size > ORDER_SIZE:
                break
            page.append(row)
        rest = rest[len(page):]
        general = [_cut(p['text']) for p in order['problems'] if not p['items']]
        return dict(
            version=current, remaining=len(order['items']), ended=len(order['finished']), matching=len(rows), items=page,
            continue_at=rest[0]['position'] if rest else None, owners=order['owners'], plans=order['plans'],
            problem_count=len(order['problems']), problems_of_no_item=general[:20],
            disagreement_count=len(order['disagreements']), disagreements=[_cut(p['text']) for p in order['disagreements'][:20]],
            unread=[p['message'] for p in problems])

    def _rows_for(self, person, rows):
        """What someone owns or must act on. An unknown name is an error, because an empty answer would read as "nothing to do"."""
        names = {i['owner'] for i in rows} | {p for i in rows for p in i['people']}
        same = lambda name: name.strip().casefold() == person.strip().casefold() or self.app.is_actor(person) and self.app.is_actor(name)
        wanted = {n for n in names if same(n)}
        if not wanted and not self.app.is_actor(person):
            raise HttpError(404, 'Nobody by that name owns or must act on anything in this order. Names in it: ' + ', '.join(sorted(names)[:100]))
        return [i for i in rows if i['owner'] in wanted or set(i['people']) & wanted]


def sealed(value):
    """JSON that cannot end the tag around it, whatever text an outside source put in."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c')


def _cut(text, limit=300):
    return text if not text or len(text) <= limit else text[:limit] + '… [cut off here]'


def _first(value, *names, count=10):
    """The start of each of these lists, with how many more there are."""
    result = {n: [_cut(v) for v in value[n][:count]] for n in names}
    return dict(result, **{'more_' + n: len(value[n]) - count for n in names if len(value[n]) > count})


def _known(facts, hidden=()):
    """Without what is unknown. False, 0 and an empty list are known, so they stay."""
    return {k: v for k, v in facts.items() if v is not None and k not in hidden}


def _pull_row(o):
    f = o['facts']
    row = {k: f.get(k) for k in ('title', 'author', 'draft', 'base', 'branch', 'checks', 'failing_checks', 'unresolved_threads', 'mergeable',
                                 'behind_base', 'auto_merge')}
    reviewers = None if f.get('reviewers') is None else [r['person'] + ': ' + r['state'] for r in f['reviewers']]
    return dict(id=o['external_id'], source=o['source'], url=o['link'] and o['link'].get('url'), observed_at=o['observed_at'],
                **_known(dict(row, stack=o['subject']['stack'], reviewers=reviewers)))


def _order_row(item, problems=()):
    keep = ('position', 'ref', 'title', 'owner', 'status', 'checks', 'step', 'people', 'ready', 'unblocks', 'blocker', 'note', 'pull_request', 'url')
    row = _known({k: item.get(k) for k in keep})
    waiting = item.get('waiting_on') or []
    if waiting:
        row['waiting_on'] = waiting[:20]
        if len(waiting) > 20:
            row['more_waiting_on'] = len(waiting) - 20
    return dict(row, problems=list(problems[:5])) if problems else row


def _short_run(run):
    question = run['question'] and dict(run['question'], text=_cut(run['question']['text'], 1000))
    return dict({k: run[k] for k in ('id', 'status', 'where', 'last_sign')}, goal=_cut(run['goal']), question=question,
                project=run['subject']['project'], progress=_cut(run['progress_text']))
