"""What a source reports about pull requests, in the words a merge plan uses.

A plan item names its pull request, or carries its address. While a source reports
that pull request, nobody has to type its status. Nothing here reads a source or
decides which of two differing statuses to use: merge_order.py does that.
"""
import re
from collections import Counter
from clock import parse_time
from inbox_rules import Bases, base_ended, lacked_approval, latest_attempt  # Both pieces must believe the same report.

PULL = r'https?://[^/?#]+/[^/?#]+/[^/?#]+/pull/\d+(?![^/?#])'


def names(values):
    values = list(values)
    return values[0] if len(values) == 1 else ', '.join(values[:-1]) + ' and ' + values[-1]


def is_address(url):
    return re.match(PULL, url.strip(), re.I) is not None


def _address(url):
    """One form for every address of the same pull request, such as its list of files."""
    found = re.match(PULL, url.strip(), re.I)
    return (found.group() if found else url.strip().split('#')[0].rstrip('/')).casefold()


def same(name):
    """One form for a pull request, whether it is named or given by its address."""
    if not is_address(name):
        return name.strip().casefold()
    owner, repository, _, number = _address(name).split('/')[3:]
    return owner + '/' + repository + '#' + number


def same_pull_request(entry, item):
    """Whether a stack entry and something else mean one pull request. In each, a name outranks an address."""
    linked, name, url = entry.get('pull_request') or entry.get('url'), item.get('pull_request') or item.get('url'), item.get('url')
    if not linked or not name:
        return False
    if is_address(linked):      # The address also says which host. A name does not.
        address = name if is_address(name) else url
        if address and is_address(address):
            return _address(linked) == _address(address)
    return same(linked) == same(name)


def names_for(row):
    """Every form under which a row with a pull_request and a url may be known."""
    return {same(x) if is_address(x) or x is row['pull_request'] else _address(x) for x in (row['pull_request'], row['url']) if x}


def is_one(a, b):
    """Whether two such rows mean one pull request. Two addresses decide it, because a name does not say which host."""
    addresses = [next((_address(x) for x in (row['url'], row['pull_request']) if x and is_address(x)), None) for row in (a, b)]
    return addresses[0] == addresses[1] if all(addresses) else bool(names_for(a) & names_for(b))


def key(row):
    """What one reported pull request is known by, whatever each source calls it."""
    return _address(row['url']) if row['url'] else row['pull_request'].casefold()


def _by_number(name):
    """Sorts #2 before #10."""
    return [(0, int(part), '') if part.isdecimal() else (1, 0, part) for part in re.split(r'([0-9]+)', name)]


class Reported:
    """The pull requests in a list of observations. An empty list reports nothing."""

    def __init__(self, observations=()):
        attempts, self.by_id, self.by_address = {}, {}, {}
        oldest_first = sorted(observations, key=lambda o: (o['observed_at'], o['changed_at'] or ''))
        for o in oldest_first:
            if o['kind'] == 'merge_attempt':
                attempts.setdefault(o['facts']['pull_request'].casefold(), []).append(o)
        pulls = [o for o in oldest_first if o['kind'] == 'pull_request']
        bases = Bases(pulls)
        for o in pulls:
            row = _status(o, attempts.get(o['external_id'].casefold(), ()), bases)
            self.by_id[o['external_id'].casefold()] = row
            if row['url']:
                self.by_address[_address(row['url'])] = row

    def uncovered(self, items):
        """Open pull requests that no plan or stack names, so that they are not mistaken for nothing to do. Those placed in a stack come first."""
        named, addresses = set(), set()
        for i in items:
            if i['pull_request'] and not is_address(i['pull_request']):
                named.add(same(i['pull_request']))
            elif i['pull_request'] or i['url']:
                addresses.add(_address(i['pull_request'] or i['url']))
            row = self.by_id.get(i['pull_request'].casefold()) if i['source'] else None
            if row and row['url']:  # Another source may report it under another name.
                addresses.add(_address(row['url']))
        by_name = named | {same(a) for a in addresses}

        def covered(row):
            if not row['url']:  # A name does not say which host, so it is enough.
                return same(row['pull_request']) in by_name
            return same(row['pull_request']) in named or same(row['url']) in named or _address(row['url']) in addresses
        return [{k: row[k] for k in ('pull_request', 'title', 'author', 'stack', 'url', 'source', 'status', 'checks', 'reviewers', 'draft', 'blocker', 'note')}
                for name, row in sorted(self.by_id.items(), key=lambda pair: (pair[1]['stack'] is None, _by_number(pair[0]))) if row['status'] in ('open', 'approved') and not covered(row)]

    def in_stack(self, stack):
        """What sources place in one code stack, by a name that is the same for every source that gives one address."""
        return {key(row): row for row in self.by_id.values() if row['stack'] == stack}

    def other_stacks(self, recorded):
        """Stacks that sources name and the project's own record does not, with how many pull requests are open in each."""
        opened = Counter(row['stack'] for row in self.by_id.values() if row['stack'] and row['stack'] not in recorded and row['status'] in ('open', 'approved'))
        return [dict(id=stack, open=count) for stack, count in sorted(opened.items())]

    def find(self, item):
        """What is reported about a pull request in a plan or stack, or None. A named pull request outranks an address."""
        if item.get('pull_request'):
            named = item['pull_request']
            return self.by_address.get(_address(named)) if is_address(named) else self.by_id.get(named.strip().casefold())
        return self.by_address.get(_address(item['url'])) if item.get('url') else None


def _latest_reviews(rows):
    """One row for each person. A review that is owed outranks a verdict, and a comment never withdraws one."""
    weight = {'requested': 2, 'commented': 0}
    latest = {}
    for row in rows:
        key, rank = row['person'].strip().casefold(), (weight.get(row['state'], 1), row['at'] or '')
        if key not in latest or rank >= latest[key][0]:
            latest[key] = rank, row
    return [row for _, row in latest.values()]


def name_commits(observations, history):
    """The same observations. A failed merge that names no commit gets the earlier one, if that was certainly not the current one.

    history(source, external_id) returns every version of an item. If the pull request still had another
    commit after the merge failed, the commit it has now came later and has not failed. Without a time, nothing is certain.
    """
    unnamed = [o for o in observations if o['kind'] == 'merge_attempt' and o['facts']['status'] == 'failed' and not o['facts']['head']]
    if not unnamed:
        return observations
    pulls = {}
    for o in observations:
        if o['kind'] == 'pull_request' and o['facts']['head'] and o['facts']['state'] == 'open':
            pulls.setdefault(o['external_id'].casefold(), []).append(o)

    def earlier(attempt):
        over, known = attempt['facts']['finished_at'] or attempt['changed_at'], pulls.get(attempt['facts']['pull_request'].casefold(), ())
        # Several sources may report one pull request, and all must agree. Those on another host are not the same one.
        if not over or len({o['facts']['head'] for o in known}) != 1 or len({_address(o['link']['url']) for o in known if o['link'] and o['link']['url']}) > 1:
            return None
        now, over = known[0]['facts']['head'], parse_time(over)
        rows = [h for o in known for h in history(o['source'], o['external_id']) if h['facts']['head']]
        if any(h['facts']['head'] == now and parse_time(h['since']) <= over for h in rows):
            return None         # It was there before the failure too.
        first = min((h for h in rows if parse_time(h['observed_at']) >= over), key=lambda h: h['since'], default=None)
        return first['facts']['head'] if first and first['facts']['head'] != now else None
    return [dict(o, facts=dict(o['facts'], head=earlier(o))) if o in unnamed else o for o in observations]


def _status(o, attempts, bases):
    f = o['facts']
    # The code may have changed after an attempt, but a closed pull request has no newer code to wait for.
    attempt = latest_attempt(attempts, f['head'] if f['state'] == 'open' else None)
    latest, attempt = attempt, attempt and attempt['facts']
    result = dict(pull_request=o['external_id'], title=f['title'], author=f['author'], stack=o['subject']['stack'], source=o['source'], url=(o['link'] or {}).get('url'), observed_at=o['observed_at'],
                  # Facts that go away and come back begin again, so this never repeats.
                  version=[o['external_id'], o['since'], *([a['external_id'], a['since']] for a in attempts)], status=f['state'], checks=None, reviews_known=f['reviewers'] is not None, reviewers=[], draft=False,
                  merging=False, blocker=None, note=None)
    if f['state'] == 'closed' and attempt and attempt['status'] == 'merged':
        return dict(result, status='merged', note='closed by the merge system that landed it')
    if f['state'] != 'open':
        return result
    head, rows = f['head'], _latest_reviews(f['reviewers'] or ())
    tried = attempt['status'] if attempt else None
    if tried == 'merged':
        return dict(result, status='merged', note='merged, although ' + o['source'] + ' still shows it as open')
    # A new commit alone may be a rebase, so a requested change stays open until its reviewer is asked again or answers.
    blocking = [r['person'] for r in rows if r['state'] == 'changes_requested']
    waiting = [r['person'] for r in rows if r['state'] == 'requested']
    approvals = [r for r in rows if r['state'] == 'approved']
    approved = bool(approvals) and not waiting and not blocking and not f['draft']
    blockers, notes = [], []
    if blocking:
        blockers.append(names(blocking) + ' asked for changes')
    if f['checks'] == 'failing':
        blockers.append('checks are failing' + (': ' + names(f['failing_checks']) if f['failing_checks'] else ''))
    if f['mergeable'] is False:
        blockers.append('it has merge conflicts')
    if f['unresolved_threads']:
        blockers.append('review threads are open: ' + str(f['unresolved_threads']))
    if tried == 'failed' and lacked_approval(latest, f):
        notes.append('the last merge attempt failed when it lacked an approval')
    elif tried == 'failed':
        cause = (names(attempt['failing_checks']) if attempt['failing_checks'] else
                 {'conflict': 'a conflict', 'checks': 'its checks'}.get(attempt['cause']))
        blockers.append('the last merge attempt failed' + (' on ' + cause if cause else ''))
    ended = bases.ended(o)
    if ended and approved:
        blockers.append(base_ended(ended, bases.settled(o, ended)))
        result['version'].append([ended['external_id'], ended['since']])
    if blockers and waiting:
        notes.append('also waiting for a review from ' + names(waiting))
    if f['draft']:
        notes.append('still a draft')
    if approved and any(r['revision'] and head and r['revision'] != head for r in approvals):
        notes.append('an approval was given for an older version')
    merging = not blockers and (tried == 'running' or approved and bool(f['auto_merge']) and tried is None)
    if merging:
        notes.append('being merged now' if tried == 'running' else 'set to merge by itself')
    elif tried in ('cancelled', 'ended'):
        notes.append('the last merge attempt was cancelled' if tried == 'cancelled' else 'the last merge attempt stopped, no reason given')
    return dict(result, status='approved' if approved else 'open', checks=f['checks'], reviewers=waiting, draft=bool(f['draft']),
                merging=merging, blocker=names(blockers) if blockers else None, note='; '.join(notes) or None)
