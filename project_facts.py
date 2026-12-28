"""The one way other pieces read project state. Pages use Center.view() instead.

read() never raises for a missing or damaged project: it returns
status "unavailable" with the reason, so one bad journal cannot hide the rest.
"""
import contracts
from center import Center, damage_if_unreadable
from clock import format_time, parse_time
from pull_requests import is_one, names_for
from scenario import digest


def read(configured, observations=(), problems=()):
    """observations fill plan items. problems say why some could not be read; the journal's own facts stand without them."""
    pid = configured['id']
    try:
        return contracts.project_facts(_available(_view(configured, observations, gate_contents=True), problems))
    except (OSError, ValueError, KeyError) as error:
        code = getattr(error, 'code', 'PROJECT_UNAVAILABLE')
        return contracts.project_facts(dict(project=pid, title=pid, status='unavailable', stacks=[], workstreams=[],
                                            dependencies=[], problem=dict(code=code, message=str(error))))


def read_order(configured, observations=()):
    """The full merge order, of which read() gives only what can move now. Raises ValueError or OSError if it cannot be read."""
    return _view(configured, observations)['merge_order']


def _view(configured, observations, **options):
    state = Center(configured['journal_dir'], create=False, observations=observations).view(**options)
    if state.get('legacy'):
        raise ValueError('This journal predates typed records and can only be viewed as history')
    if state['project']['id'] != configured['id']:
        raise ValueError('The journal at this path belongs to another project')
    return state


@damage_if_unreadable
def _available(state, unread):
    order = state['merge_order']
    return dict(
        project=state['project']['id'], title=state['project']['title'], objective=state['project']['objective'], status='available', problem=None,
        stacks=[_stack(s) for s in state['stacks']],
        workstreams=[dict(id=w['id'], title=w['title'], due=w.get('due')) for w in state['scenario']['workstreams']],
        dependencies=[dict(id=d['id'], version='event-' + str(state['dependency_versions'][d['id']]), question=d['question'], status=d['status'], requester=d.get('requester'),
                           holder=d.get('holder'), answer=d.get('answer'), due_label=d.get('needed_by_label'),
                           due=format_time(parse_time(d['needed_at'])) if d.get('needed_at') else None)
                      for d in state['planning_view']['dependency_views']],
        # What nothing else holds back, and the pull requests that must wait. The project page has the full order.
        merge_order=dict(
            remaining=len(order['items']), problems=[p['text'] for p in order['problems']],
            problems_version=digest(sorted(p['version'] for p in order['problems']))[:20],
            disagreements=[p['text'] for p in order['disagreements']], unread=[p['message'] for p in unread],
            next=[{k: i[k] for k in ('ref', 'version', 'title', 'owner', 'step', 'person', 'people', 'status', 'checks', 'blocker', 'note', 'unblocks', 'url',
                                   'pull_request', 'source', 'observed_at')}
                  for i in order['items'] if i['ready']],
            held=_held(order)))


def _held(order):
    """Items with a pull request that the order does not let merge yet, and what comes first."""
    rows, twins = {i['ref']: i for i in order['items']}, _same_pull_request(order['items'])
    unsettled = {ref for p in order['problems'] for ref in p['items']}
    result = []
    for i in order['items']:
        if i['ready'] or i['ref'] not in twins:
            continue
        # One pull request can stand in two places, and never waits for itself.
        first = [rows[ref] for ref in i['waiting_on'] if ref not in twins[i['ref']]]
        if not first and i['ref'] not in unsettled:
            continue
        # What nothing reports comes first, because the list is cut.
        first.sort(key=lambda row: row['source'] is not None)
        result.append(dict({k: i[k] for k in ('ref', 'version', 'title', 'pull_request', 'url')}, waits_for=len(first),
                           unsettled=i['ref'] in unsettled or _waits_for_itself(i['ref'], rows, twins),
                           waiting_on=[dict(ref=row['ref'], title=row['title'], unknown=row['source'] is None) for row in first[:3]]))
    return result


def _same_pull_request(items):
    """For each item with a pull request, every item that has the same one, itself included."""
    places = {}
    for i in items:
        for name in names_for(i):
            places.setdefault(name, []).append(i)
    return {i['ref']: {x['ref'] for name in names for x in places[name] if is_one(i, x)} for i in items if (names := names_for(i))}


def _waits_for_itself(ref, rows, twins):
    """Whether other work it waits for waits for the same pull request in another place. The order sees no loop there."""
    if len(twins[ref]) == 1:
        return False
    todo, seen = [w for x in twins[ref] for w in rows[x]['waiting_on'] if w not in twins[ref]], set()
    while todo:
        at = todo.pop()
        if at in twins[ref]:
            return True
        if at not in seen:
            seen.add(at)
            todo += [w for x in twins.get(at, {at}) for w in rows[x]['waiting_on']]
    return False


def _stack(s):
    """A closed stack keeps its place but has no gates, because nobody needs to approve it."""
    return dict(
        id=s['id'], title=s['title'], workstream=s['workstream'], owner=s['owner'], revision=s['revision'],
        state=s['closed']['outcome'] if s['closed'] else 'active',
        absorbed_by=s['closed']['absorbed_by'] if s['closed'] else None,
        code_status=s['code_status'], review_status=s['review_status'], rollout_status=s['rollout_status'],
        changed_interfaces=[{k: c[k] for k in ('task', 'title', 'contract', 'consumed_revision', 'current_revision')}
                            for c in s['changed_interfaces']],
        pull_requests=s['pull_requests'],
        gates=[dict(id=g['id'], version=g['version'], status=g['status'], scope=g['scope'], seat=g['seat'], approval_type=g['approval_type'],
                    reviewer=dict(name=g['active_reviewer']['reviewer_id'], generation=g['active_reviewer']['generation']),
                    evidence_present=g['evidence_present'], evidence=g['evidence'], changes=g['changes'], disposition=g['latest_disposition'], reason=g['latest_reason'])
               for g in s['gates']])
