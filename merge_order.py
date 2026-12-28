"""One merge order from every code stack and every owner's plan.

A plan is a short list of pull requests that someone else, or the person using
the app, intends to merge. Plans that disagree are normal, so a loop or an
unknown prerequisite is reported as a problem to settle, never rejected or hidden.
When a source reports an item's pull request, that status is used and the typed
one is kept beside it. Nothing here merges anything.
"""
import copy
import heapq
from collections import Counter
from clock import parse_time
from pull_requests import Reported, is_address, key, names
from scenario import Invalid, digest, need, text, token, unique

STATUSES = ('planned', 'open', 'approved', 'merged', 'absorbed', 'closed')
CHECKS = ('passing', 'failing', 'pending')
ITEM_FIELDS = {'id', 'title', 'owner', 'reviewer', 'status', 'checks', 'depends_on', 'absorbed_by', 'url', 'pull_request'}
ENDED = ('merged', 'absorbed', 'closed')


def validate_plan(raw):
    """A plan has an id, title, owner, optional as_of time and up to 200 items. Returns a normalized copy."""
    plan = copy.deepcopy(raw)
    need(isinstance(plan, dict) and set(plan) <= {'id', 'title', 'owner', 'as_of', 'items'},
         'plan: only id, title, owner, as_of and items are allowed')
    token(plan.get('id'), 'plan.id')
    _name(plan.get('title'), 'plan.title')
    _name(plan.get('owner'), 'plan.owner')
    if plan.get('as_of') is not None:
        _time(plan['as_of'])
    unique(plan.get('items'), 'plan.items')
    for item in plan['items']:
        name = 'plan item ' + item['id']
        need(set(item) <= ITEM_FIELDS, name + ': unknown fields ' + ', '.join(sorted(set(item) - ITEM_FIELDS)))
        _name(item.get('title'), name + ' title')
        for key in ('owner', 'reviewer'):
            if item.get(key) is not None:
                _name(item[key], name + ' ' + key)
        item.setdefault('status', 'planned')
        need(item['status'] in STATUSES, name + ' status: one of ' + ', '.join(STATUSES))
        need(item.get('checks') in (None, *CHECKS), name + ' checks: one of ' + ', '.join(CHECKS))
        need(isinstance(item.setdefault('depends_on', []), list), name + ' depends_on: list required')
        for ref in item['depends_on']:
            reference(ref, name + ' depends_on')
        need(item.get('absorbed_by') is None or item['status'] == 'absorbed', name + ': only an absorbed item has absorbed_by')
        if item.get('absorbed_by') is not None:
            reference(item['absorbed_by'], name + ' absorbed_by')
        if item.get('url') is not None:
            text(item['url'], name + ' url')
        if item.get('pull_request') is not None:
            _name(item['pull_request'], name + ' pull_request')
    return plan


def _name(value, field):
    text(value, field)
    need(bool(value.strip()), field + ': nonempty string required')


def _time(value):
    try:
        return parse_time(value, 'plan.as_of')
    except (ValueError, OverflowError) as error:
        raise Invalid(str(error)) from None


def reference(value, field):
    """item, or container/item, where the container is a stack or a plan."""
    need(isinstance(value, str) and value.count('/') <= 1, field + ': item or container/item required')
    for part in value.split('/'):
        token(part, field)
    return value


def validate_replacement(old, new, accept_unmerged):
    """An older or stale copy of a plan must not quietly undo what is known to be merged."""
    if old.get('as_of') and new.get('as_of'):
        need(_time(new['as_of']) >= _time(old['as_of']), 'This copy of the plan is older than the one already recorded')
    merged = {i['id'] for i in old['items'] if i['status'] == 'merged'}
    lost = sorted(merged - {i['id'] for i in new['items'] if i['status'] == 'merged'})
    need(not lost or accept_unmerged, 'Already recorded as merged but not in this copy: ' + ', '.join(lost)
         + '. Confirm that these are no longer merged to replace the plan')


def keep_links(old, new):
    """An owner's new copy seldom says which pull request each item is, so what was recorded here stays
    unless the copy gives the address of another one."""
    known = {i['id']: i for i in old['items'] if i.get('pull_request')}
    for item in new['items']:
        before, url = known.get(item['id']), item.get('url')
        if before and 'pull_request' not in item and (not url or url == before.get('url') or not is_address(url)):
            item['pull_request'] = before['pull_request']
    return new


def validate_containers(plans, stacks):
    need(not set(plans) & set(stacks), 'A plan and a code stack cannot share an ID: ' + ', '.join(sorted(set(plans) & set(stacks))))


def _qualify(ref, container):
    return ref if '/' in ref else container + '/' + ref


def unchanged(pr, other):
    """Whether two versions are the same work. Naming the real pull request later is no change, but naming another one is."""
    links = ('pull_request', 'url')
    content = lambda x: {k: v for k, v in x.items() if k not in ('prerequisites', *links)}
    return content(pr) == content(other) and all(not pr.get(k) or not other.get(k) or pr[k] == other[k] for k in links)


def landed(c):
    """Pull requests of the current revision that are merged, including ones merged unchanged in an earlier revision."""
    current = c['artifacts'][c['current_revision']]['prs']
    merged = [pr for rev, done in c['merges'].items() for pr in c['artifacts'][rev]['prs'] if pr['id'] in done]
    return {pr['id'] for pr in current if any(unchanged(pr, m) for m in merged) or pr['id'] in c['merges'].get(c['current_revision'], {})}


def linked(c, pr):
    """The real pull request behind one in a stack. What was linked or unlinked later counts for more than its own content."""
    if pr['id'] in c['links']:
        return dict(pull_request=c['links'][pr['id']], url=None)
    own = {k: pr[k] if isinstance(pr.get(k), str) and pr[k].strip() else None for k in ('pull_request', 'url')}
    if not any(own.values()):
        own['pull_request'] = c.get('matched', {}).get(pr['id'])
    return own


def match(contexts, reported):
    """Find the pull requests of stack items that nobody linked. Sets matched on each context: item ID to pull request.

    A match is certain only if a source places the pull request in this very stack, and its title is the item's
    title and that of no other item or pull request there. The title must never have been another item's, as after
    a split. Work that changed since the stack was recorded may not be in a merged pull request, so only an
    unchanged item is matched to one. A pull request that was closed may have been replaced under another title.
    Anything less stays unknown until a person links it. Nothing is recorded, so a link that a person makes or
    removes always counts for more.
    """
    for c in contexts:
        c['matched'] = {}
    links = [(c, pr, linked(c, pr)) for c in contexts for pr in c['artifacts'][c['current_revision']]['prs']]
    taken = {key(found) for _, _, link in links if (found := reported.find(link))}
    placed = Counter(k for c in contexts for k in reported.in_stack(c['stack']))
    for c in contexts:
        items, rows, holders = {}, {}, {}
        for artifact in c['artifacts'].values():
            for pr in artifact['prs']:
                holders.setdefault(_plain(pr['title']), set()).add(pr['id'])
        for owner, pr, link in links:
            if owner is c and not any(link.values()):
                items.setdefault(_plain(pr['title']), []).append(pr)
        for k, row in reported.in_stack(c['stack']).items():
            if k not in taken and row['status'] != 'closed':
                rows.setdefault(_plain(row['title']), []).append((row, placed[k]))
        for title, prs in items.items():
            found = rows.get(title, [])
            if len(prs) != 1 or len(found) != 1 or len(holders[title]) != 1 or prs[0]['id'] in c['links']:
                continue
            (row, stacks), pr = found[0], prs[0]
            if stacks == 1 and (row['status'] != 'merged' or _never_changed(c, pr)):
                c['matched'][pr['id']] = row['pull_request']


def _never_changed(c, pr):
    versions = [next((p for p in artifact['prs'] if p['id'] == pr['id']), None) for artifact in c['artifacts'].values()]
    return all(v is not None and unchanged(pr, v) for v in versions)


def _plain(title):
    return ' '.join(title.split()).casefold()


def _items(contexts, plans, reported, events):
    """Every pull request, as container/item, in the order it was declared."""
    items = {}

    def add(container, title, kind, row):
        ref = container + '/' + row['id']
        items[ref] = dict(ref=ref, container=container, container_title=title, kind=kind, reviewers=[], checks=None, url=None, pull_request=None, source=None,
                          observed_at=None, recorded=None, reported=None, blocker=None, note=None, draft=False, merging=False,
                          matched=False, unknown=False, version=None, **row)

    for c in contexts:
        revision, closed = c['current_revision'], c['closed']
        artifact, merges = c['artifacts'][revision], landed(c)
        for pr in artifact['prs']:
            gates = [g for g in c['launch_review']['gates'] if pr['id'] in artifact['scope_prs'][g['scope']]]
            waiting = [g['active_reviewer']['reviewer_id'] for g in gates if g['status'] == 'blocked']
            status = ('merged' if pr['id'] in merges else closed['outcome'] if closed else
                      'approved' if gates and not waiting else 'open')
            add(c['stack'], c['stack_title'], 'stack', dict(
                id=pr['id'], title=pr['title'], owner=c['owner'], status=status,
                absorbed_by=closed['absorbed_by'] if closed and status == 'absorbed' else None,
                depends_on=[_qualify(d, c['stack']) for d in pr['prerequisites']]))
            link = linked(c, pr)
            items[c['stack'] + '/' + pr['id']].update(**link, matched=pr['id'] in c.get('matched', {}), reviewers=list(dict.fromkeys(waiting)), version=[
                events.get(c['stack'] + '/' + pr['id']), revision, [g['version'] for g in gates], c['reopened'], closed, pr['id'] in merges])
            _use(items[c['stack'] + '/' + pr['id']], reported.find(link))
    for plan in plans.values():
        for i in plan['items']:
            absorbed = i.get('absorbed_by')
            row = dict(id=i['id'], title=i['title'], owner=i.get('owner') or plan['owner'], status=i['status'],
                       absorbed_by=absorbed and _qualify(absorbed, plan['id']),
                       depends_on=[_qualify(d, plan['id']) for d in i['depends_on']])
            add(plan['id'], plan['title'], 'plan', row)
            item = items[plan['id'] + '/' + i['id']]
            item.update(reviewers=[i['reviewer']] if i.get('reviewer') else [], checks=i.get('checks'), url=i.get('url'),
                        pull_request=i.get('pull_request'), version=[events.get(plan['id'] + '/' + i['id'])])
            _use(item, reported.find(i))
    for item in items.values():
        item['reviewer'] = ', '.join(item['reviewers']) or None
    return items


def _mark_unknown(items, reported, uncovered):
    """While sources report pull requests that may be a stack's, an item without one says nothing about the real work."""
    anywhere = any(row['stack'] is None for row in uncovered)
    for item in items.values():
        if (item['kind'] == 'stack' and item['status'] not in ENDED and not (item['pull_request'] or item['url'])
                and (anywhere or reported.in_stack(item['container']))):
            item.update(unknown=True, note='no pull request is linked to it, so it is not known whether it can merge')


def _use(item, found):
    if not found:
        return
    waiting = item['reviewers'] if item['kind'] == 'stack' and item['status'] == 'open' else []
    _fill(item, found)
    item['version'] += found['version']
    if waiting and item['status'] == 'approved':
        # The approval of the code and this project's own launch review are separate.
        item['note'] = '; '.join(filter(None, [item['note'], 'launch review still waits for ' + names(waiting)]))


def _fill(item, found):
    """Use what the source reports about an item, and keep what was typed.

    The source knows whether a pull request is open, approved or merged. It cannot know that other
    work absorbed one, so a typed ending stands until the source reports a merge or, for one typed
    as merged, that it is still open.
    """
    typed, actual = item['status'], found['status']
    item.update(recorded=dict(status=typed, checks=item['checks']), reported=dict(status=actual, checks=found['checks']), source=found['source'], observed_at=found['observed_at'],
                pull_request=found['pull_request'], url=found['url'] or item['url'])
    if typed in ('absorbed', 'closed') and actual != 'merged' or typed == 'merged' and actual == 'closed':
        return
    if typed == 'approved' and actual == 'open' and not found['reviews_known'] and not found['draft']:
        actual = 'approved'
    item.update(status=actual, absorbed_by=None, draft=found['draft'], merging=found['merging'], blocker=found['blocker'], note=found['note'])
    if found['checks'] or actual in ENDED:
        item['checks'] = found['checks']
    if actual not in ENDED and found['reviews_known']:
        item['reviewers'] = found['reviewers'] or ([] if actual == 'approved' else item['reviewers'])


def _disagreement(item):
    """Why a typed status cannot be right next to what the source says, or None. Ordinary progress is not a disagreement."""
    typed, actual, source = item['recorded']['status'], item['reported']['status'], item['source']
    stack = item['kind'] == 'stack'
    says = ('This project says ' if stack else 'The plan says ') + typed + ', but ' + source
    if typed in ENDED and actual in ('open', 'approved'):
        return (says + ' says it is still open. '
                + ('It is treated as open.' if typed == 'merged' else 'It is treated as ' + typed + '.'))
    if typed in ('absorbed', 'closed') and actual == 'merged':
        return says + ' says it was merged. It is treated as merged.'
    if typed == 'merged' and actual == 'closed':
        return says + ' says it was closed without merging. It is treated as merged.'
    if typed not in ENDED and actual == 'closed':
        return (says + ' says it was closed without merging. It is treated as closed. '
                + ('If other work replaced the stack, end it and name what absorbed it.' if stack else
                   'If other work replaced it, record what absorbed it.'))
    if typed == 'approved' and item['status'] == 'open' and not stack:  # A stack's own approval is its launch review.
        return says + (' shows it as a draft' if item['draft'] else ' does not show it as approved') + '. It is treated as open.'
    return None


class _Resolver:
    """Follows a prerequisite to the work that will really satisfy it."""

    def __init__(self, items):
        self.items, self.containers = items, {}
        for ref, item in items.items():
            self.containers.setdefault(item['container'], []).append(ref)

    def __call__(self, ref, home=None):
        """(items that satisfy ref, why it cannot be satisfied or None).

        home is the container of the item that asks. When its own container replaced the
        prerequisite, the siblings keep their own order and it does not wait for them.
        """
        found, why, inside, todo, seen = set(), None, False, [ref], set()
        while todo:
            ref = todo.pop()
            if ref in seen:
                continue
            seen.add(ref)
            if '/' not in ref and ref in self.containers:
                if ref == home:
                    inside = True
                    continue
                # Dropped items need nothing more, unless the whole container was dropped.
                wanted = [r for r in self.containers[ref] if self.items[r]['status'] != 'closed']
                why = why or (None if wanted else 'everything in ' + ref + ' was closed without a replacement')
                todo += wanted
                continue
            item = self.items.get(ref)
            if item is None:
                why = why or 'nothing recorded is called ' + ref
            elif item['status'] == 'closed':
                why = why or ref + ' was closed without a replacement'
            elif item['status'] != 'absorbed':
                found.add(ref)
            elif item['absorbed_by'] is None:
                why = why or ref + ' was absorbed by work that is not recorded here'
            else:
                todo.append(item['absorbed_by'])
        if not (found or why or inside):
            why = 'the absorbed work points back to itself'
        return found, why


def build(contexts, plans, links, reported=None, events=None):
    """events names the journal event that last changed each plan item, so that versions never repeat."""
    reported = reported or Reported()
    match(contexts, reported)
    items = _items(contexts, plans, reported, events or {})
    uncovered = reported.uncovered(items.values())
    _mark_unknown(items, reported, uncovered)
    resolve, problems = _Resolver(items), []
    active = [r for r, i in items.items() if i['status'] not in ENDED]
    position = {r: n for n, r in enumerate(active)}
    wanted = {r: list(i['depends_on']) for r, i in items.items()}
    rules = {r: [] for r in items}
    for link in links:
        # A rule about work that was absorbed applies to its replacement.
        for ref in sorted(resolve(link['after'], link['before'].split('/')[0])[0]):
            wanted[ref].append(link['before'])
            rules[ref].append(link['id'])
        missing = [r for r in (link['before'], link['after']) if r not in items and r not in resolve.containers]
        if missing:
            problems.append(dict(kind='unknown', items=[], version=link['id'], text='An ordering rule names ' + ' and '.join(missing) + ', which is not recorded.'))
    before = {}
    for ref in active:
        before[ref] = set()
        for want in dict.fromkeys(wanted[ref]):
            found, why = resolve(want, items[ref]['container'])
            if why:
                problems.append(dict(kind='prerequisite', items=[ref], text=ref + ' needs ' + want + ', but ' + why + '.'))
            # Work that absorbed its own prerequisite does not wait for itself.
            before[ref] |= {f for f in found if f in position and f != ref}
    troubled = {r for p in problems for r in p['items']}
    after = {r: [] for r in active}
    for ref, needs in before.items():
        for n in needs:
            after[n].append(ref)
    plain, stuck = _sort(active, before, after, lambda r: position[r])
    problems += [dict(kind='loop', items=loop, text='These wait for each other: ' + ' → '.join([*loop, loop[0]]) + '.')
                 for loop in _loops(stuck, before)]
    depth, reach = {}, {}
    for ref in reversed(plain):
        ahead = [a for a in after[ref] if a in depth]
        depth[ref] = 1 + max((depth[a] for a in ahead), default=0)
        reach[ref] = 0
        for a in ahead:  # One bit for each item, so 1,000 items stay quick.
            reach[ref] |= reach[a] | 1 << position[a]
    order, _ = _sort(active, before, after, lambda r: (-depth.get(r, 0), position[r]))
    rows, step = [], {}
    for ref in [*order, *stuck]:
        item, needs = items[ref], sorted(before[ref], key=position.get)
        if ref in depth:
            step[ref] = 1 + max((step[n] for n in needs), default=0)
        if item['merging'] and needs:
            item['note'] += ', although it should wait for ' + ', '.join(needs)
        rows.append(dict(item, position=len(rows) + 1, wave=step.get(ref), waiting_on=needs, ready=not needs and ref not in troubled,
                         unblocks=reach.get(ref, 0).bit_count(), **_next_step(item)))
    done = [i for i in items.values() if i['status'] in ENDED]
    versions = _versions(items, resolve.containers, wanted, rules, events or {})
    for row in rows:
        row['version'] = digest([versions[row['ref']], {k: row[k] for k in SAID}])[:20]
    for item in done:
        item['version'] = digest(versions[item['ref']])[:20]
    for p in problems:
        p['version'] = digest([p['text'], p.get('version'), [versions[r] for r in p['items']]])[:20]
    disagreements = [dict(ref=r, kind=i['kind'], container=i['container'], id=i['id'], text=text, reported=i['reported']['status'])
                     for r, i in items.items() if i['source'] and (text := _disagreement(i))]
    return dict(items=rows, finished=done, problems=problems, disagreements=disagreements, uncovered=uncovered, owners=_owners(items, rows), links=links,
                plans=[dict(id=p['id'], title=p['title'], owner=p['owner'], as_of=p.get('as_of'), items=len(p['items'])) for p in plans.values()])


# What a row tells the person. Its place in the order may move without being news about it.
SAID = ('title', 'owner', 'status', 'checks', 'step', 'people', 'blocker', 'note', 'ready', 'waiting_on')


def _versions(items, containers, wanted, rules, events):
    """For each item, everything recorded or reported that decides what is said about it: its own facts,
    its ordering rules, and whatever its prerequisites lead to."""
    own = {r: digest(i['version']) for r, i in items.items()}
    whole = {c: digest([own[r] for r in refs]) for c, refs in containers.items()}
    result = {}
    for ref, item in items.items():
        todo, seen = list(wanted[ref]), {}
        while todo:
            need = todo.pop()
            if need in seen:
                continue
            seen[need] = own.get(need) or whole.get(need)
            if need in items and items[need]['absorbed_by']:
                todo.append(items[need]['absorbed_by'])
        # Removing a rule leaves no rule behind, so the event that removed it counts too.
        result[ref] = [own[ref], sorted(seen.items(), key=lambda s: s[0]), rules[ref], events.get(ref), events.get(item['container'])]
    return result


def _sort(refs, before, after, rank):
    """Prerequisites first, then by rank. Also returns what a loop holds back."""
    left = {r: len(before[r]) for r in refs}
    heap = [(rank(r), r) for r in refs if not left[r]]
    heapq.heapify(heap)
    order = []
    while heap:
        ref = heapq.heappop(heap)[1]
        order.append(ref)
        for a in after[ref]:
            left[a] -= 1
            if not left[a]:
                heapq.heappush(heap, (rank(a), a))
    placed = set(order)
    return order, [r for r in refs if r not in placed]


def _loops(stuck, before):
    """Name each separate loop among items that could not be placed."""
    left, loops = dict.fromkeys(stuck), []
    while left:
        free = [r for r in left if not any(n in left for n in before[r])]
        if free:  # Only waits behind a loop that is already named.
            for r in free:
                del left[r]
            continue
        path, ref = [], next(iter(left))
        while ref not in path:
            path.append(ref)
            ref = min(n for n in before[ref] if n in left)
        loop = path[path.index(ref):][::-1]
        loops.append(loop)
        for r in loop:
            del left[r]
    return loops


def _next_step(item):
    """What moves this item forward and who does it. Being ready to merge is a separate question."""
    step, people = 'write', [item['owner']]
    if item['unknown']:
        step, people = 'link', []
    elif item['merging']:
        step, people = 'merging', []
    elif item['checks'] == 'failing':
        step = 'fix_checks'
    elif item['blocker']:
        step = 'fix'
    elif item['status'] == 'approved':
        step = 'merge'
    elif item['status'] == 'open' and not item['draft']:
        step, people = 'review', item['reviewers']
    return dict(step=step, people=people, person=', '.join(people) or None)


def _owners(items, rows):
    owners = {}
    for item in items.values():
        o = owners.setdefault(item['owner'], dict(owner=item['owner'], remaining=0, merged=0, can_merge=0, unknown=0, next=None))
        o['merged'] += item['status'] == 'merged'
    for row in rows:
        o = owners[row['owner']]
        o['remaining'] += 1
        o['can_merge'] += row['ready'] and row['step'] == 'merge' and row['checks'] != 'pending'
        o['unknown'] += row['unknown']
        o['next'] = o['next'] or row['ref']
    return list(owners.values())
