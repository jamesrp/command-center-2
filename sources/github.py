"""Pull requests, their reviews and their merge attempts, read from GitHub. See docs/SOURCES.md.

Reports facts only. Whether a pull request needs the person is decided in inbox.py.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import quote, urlencode, urlsplit
import contracts
from clock import parse_time
from sources import github_changes
from sources.errors import NotAvailable, SourceError
from sources.readers import PAGE, GhReader, RecordedReader, login, pages
from store import CLOCK_SKEW

FIELDS = {'reader', 'recordings', 'watch'}
WATCH_FIELDS = {'repository', 'numbers', 'search', 'project', 'workstream', 'stack'}
MAX_FOUND = 50      # Per search. More than this is not something one person can follow.
PARALLEL_READS = 8
WAITS = (0, 1, 2)   # Seconds before each time we ask again whether a pull request has conflicts.
VERDICTS = {'APPROVED': 'approved', 'CHANGES_REQUESTED': 'changes_requested', 'DISMISSED': 'dismissed'}
ATTEMPT = ' merge'   # Added to a pull request's ID to name its latest merge attempt.
# What GitHub shows as unchanged is not asked for again until FULL_EVERY has passed. See _again().
FULL_EVERY = timedelta(minutes=30)
SETTLED = timedelta(minutes=1)          # GitHub's update times are whole seconds, and the clocks may differ.
CHECKS_SETTLED = timedelta(minutes=15)  # After a push, more checks may still be about to start.
NO_CHECKS_SETTLED = timedelta(hours=6)  # The first one can start much later than that.
SHOWN_NAMES = 3
SAME_MOMENT = timedelta(minutes=1)
FAILED = {'failure', 'timed_out', 'startup_failure', 'error'}  # Not cancelled, which is also what leaving a queue does.
PASSED = {'success', 'neutral', 'skipped'}


class GitHubSource:
    name, title = 'github', 'GitHub pull requests'

    def __init__(self, settings, app):
        _need(isinstance(settings, dict) and not set(settings) - FIELDS, 'only ' + ', '.join(sorted(FIELDS)) + ' allowed')
        self.base = app.config.github_base
        self.watches = _watches(settings.get('watch'), app.projects)
        self.reader = _reader(settings, app.config)
        self.live = self.reader.live
        self.waits = WAITS if self.live else ()
        self.projects = {w['subject']['project'] for w in self.watches}
        self.stacks = {(w['subject']['project'], w['subject']['stack']) for w in self.watches if w['subject']['stack']}
        self.reuse, self._answers = self.live, {}
        self._last_page = {}    # Pull request -> the last page of its timeline, so that news need not start at the first.

    def read(self, now, known):
        read_at, get = self.reader.start(now)
        attempts = {o['external_id']: o for o in known if o['kind'] == 'merge_attempt'}
        known = [o for o in known if o['kind'] == 'pull_request']
        problems = []       # (what could not be read, why)

        def attempt(name, job, *arguments):
            try:
                return job(*arguments)
            except SourceError as error:
                problems.append((name, str(error)))
            except (KeyError, TypeError, AttributeError, ValueError) as error:
                problems.append((name, 'GitHub sent an answer in an unexpected form (' + type(error).__name__ + ': ' + str(error) + ').'))
            return None

        with ThreadPoolExecutor(PARALLEL_READS) as pool:
            targets = self._targets(pool, get, known, problems)
            names = {_name(repository, number): place for place, (repository, number, _) in enumerate(targets)}
            self._answers = {key: answer for key, answer in self._answers.items() if key[0] in names}
            pulls = list(pool.map(lambda t: attempt(_name(*t[:2]), get, _path(*t[:2])), targets))
            found = [(t, pull) for t, pull in zip(targets, pulls) if pull is not None]
            tips = self._tips(pool, get, found)
            observed = [o for o in pool.map(lambda f: attempt(
                _name(*f[0][:2]), self._pull_request, get, read_at, *f[0], f[1], tips), found) if o]
            self._settle_conflicts(pool, get, observed, known, problems)
            merges = [o for o in pool.map(lambda o: attempt(
                o['external_id'] + ' merge attempts', self._merge_attempt, get, read_at, o, attempts.get(o['external_id'] + ATTEMPT)), observed) if o]
        problems.sort(key=lambda p: names.get(p[0].split(' ')[0], -1))     # Threads finish in any order.
        return read_at, observed + merges, _grouped(problems)

    def close(self):
        self.reader.close()

    def news(self, now, external_ids, known):
        """The first of these pull requests that merged, closed or moved to other commits or another base, or None.

        One request for each, and a second one where a merge may be under way, because the first does not show the merge
        queue. Comments, labels and reviews are not news. They wait for the next read.
        """
        _, get = self.reader.start(now)
        known = {o['external_id']: o for o in known}
        for name in external_ids:
            if name not in known:
                continue
            before, attempt, pull = known[name]['facts'], known.get(name + ATTEMPT), get(_path(*_split(name)))
            changed = [k + ' is now ' + str(v) for k, v in _where_it_stands(pull).items() if v != before[k]]
            if changed:
                return name + ': ' + ', '.join(changed)
            if before['state'] == 'open' and _may_be_merging(before, attempt):
                said = self._queue_news(get, name, attempt and attempt['facts'])
                if said:
                    return name + ' ' + said
        return None

    def since_review(self, now, external_id, person, revision, at):
        """What the author would ask this person to look at again. See sources/github_changes.py."""
        _, get = self.reader.start(now)
        return github_changes.read(get, self.base, *_split(external_id), person, revision, at)

    def _queue_news(self, get, name, attempt):
        """What the end of its timeline says about the merge queue that is not known yet, or None."""
        page = self._last_page.get(name, 1)
        events = _timeline(get, *_split(name), first=page)
        if not events and page > 1:     # It became shorter, because comments were deleted, or its last page is just full.
            page -= 1
            events = _timeline(get, *_split(name), first=page)
        self._last_page[name] = page + len(events) // PAGE
        entered, later = _entered_queue(events)
        if entered and (attempt is None or attempt['attempt'] != entered):
            return 'entered the merge queue at ' + entered
        # If it entered on an earlier page, everything here came later.
        left = next((e['created_at'] for e in (later if entered else events) if e['event'] == 'removed_from_merge_queue'), None)
        return 'left the merge queue at ' + left if left and attempt and attempt['status'] == 'running' else None

    def _again(self, name, part, key, now, fetch, settled):
        """An earlier answer to the same question, or a new one.

        key holds everything GitHub shows to change with the answer. settled(answer) says whether a new answer may be
        used again. Even so it is asked for anew after FULL_EVERY, in case GitHub changes something without showing it.
        """
        before = self._answers.get((name, part))
        if before and before[0] == key and timedelta(0) <= now - before[1] < FULL_EVERY:
            return before[2]
        answer = fetch()
        self._answers.pop((name, part), None)
        if self.reuse and settled(answer):
            self._answers[name, part] = key, now, answer
        return answer

    def _tips(self, pool, get, found):
        """(repository, branch) -> its newest commit, for the branches that pull requests merge into."""
        if not self.reuse:
            return {}
        tips, bases = {}, set()
        for (repository, _, _), pull in found:
            try:
                if pull['state'] != 'open':
                    continue
                bases.add((repository, pull['base']['ref']))
                if _branch(pull):
                    tips[repository, pull['head']['ref']] = pull['head']['sha']
            except (KeyError, TypeError, AttributeError):
                pass    # Reported when this pull request is looked at.

        def ask(base):
            try:
                return get('repos/' + base[0] + '/git/ref/heads/' + quote(base[1]))['object']['sha']
            except (SourceError, KeyError, TypeError):
                return None     # Then the two are compared again, which is only slower.
        missing = sorted(bases - set(tips))
        return {**tips, **dict(zip(missing, pool.map(ask, missing)))}

    def covers(self, observation):
        """Whether the configuration still asks for this pull request."""
        repository, number = _split(observation['facts'].get('pull_request') or observation['external_id'])
        return any(w['repository'] == repository and w['subject'] == observation['subject']
                   and (w['numbers'] is None or number in w['numbers']) for w in self.watches)

    def _targets(self, pool, get, known, problems):
        """Which pull requests to read, as (repository, number, subject). The first watch that matches one wins."""
        targets = {}
        still_open = [(_split(o['external_id']), o['subject']) for o in known if o['facts']['state'] == 'open']

        def find(watch):
            """Its pull request numbers, and why they are unknown."""
            if watch['search'] is None:
                return watch['numbers'], None
            try:
                return _search(get, watch['repository'], watch['search']), None
            except SourceError as error:
                return None, str(error)
        for watch, (numbers, problem) in zip(self.watches, list(pool.map(find, self.watches))):
            if problem:
                problems.append(('Search in ' + watch['repository'], problem))
                # Without an answer, what this watch found before stays with it and not with a later watch.
                numbers = [number for (repository, number), about in still_open
                           if (repository, about) == (watch['repository'], watch['subject'])]
            for number in numbers:
                targets.setdefault((watch['repository'], number), watch['subject'])
        # One that no watch finds any more may have merged or closed. Ask, because absence does not say.
        watched = {w['repository'] for w in self.watches}
        for (repository, number), about in still_open:
            if repository in watched:
                targets.setdefault((repository, number), about)
        return [(repository, number, about) for (repository, number), about in targets.items()]

    def _pull_request(self, get, read_at, repository, number, about, pull, tips):
        name, path = _name(repository, number), _path(repository, number)
        head, base, updated = pull['head']['sha'], pull['base']['ref'], parse_time(pull['updated_at'])
        if updated > read_at + CLOCK_SKEW:
            raise SourceError('changed after this computer says it was read. Check the clock on this computer.')
        author, is_open, quiet = login(pull['user']), pull['state'] == 'open', read_at - updated
        # Whatever changes the reviews also moves the update time.
        reviews = self._again(name, 'reviews', pull['updated_at'], read_at, lambda: pages(get, path + '/reviews'),
                              lambda _: quiet > SETTLED)
        # A finished check does not. Those that passed mostly stay as they are for the same commit.
        checks, failing = self._again(name, 'checks', (head, pull['updated_at']), read_at, lambda: _checks(get, 'repos/' + repository + '/commits/' + head),
                                      lambda answer: quiet > {'passing': CHECKS_SETTLED, None: NO_CHECKS_SETTLED}.get(answer[0], quiet))
        base_revision, behind = self._base(get, name, read_at, repository, pull['base'], head, tips) if is_open else (None, None)
        reviewers = _reviewers(pull, reviews, author, repository.split('/')[0], is_open)
        observation = dict(
            source=self.name, external_id=name, kind='pull_request',
            subject=about,
            facts=dict(
                _where_it_stands(pull), title=pull['title'], author=author, branch=_branch(pull),
                reviewers=reviewers, checks=checks,
                failing_checks=failing, mergeable=pull.get('mergeable'), base_revision=base_revision, behind_base=behind),
            asked='explicit' if any(r['state'] == 'requested' for r in reviewers) else None,
            link=dict(label=name, url=self.base + '/' + repository + '/pull/' + str(number)),
            # The update time does not move when a check finishes, so the content decides the version.
            changed_at=pull['updated_at'], observed_at=read_at.isoformat())
        return _versioned(observation)

    def _base(self, get, name, read_at, repository, base, head, tips):
        """The newest base commit that this head contains, and whether the base has moved on since."""
        base, is_default = base['ref'], base['ref'] == base['repo'].get('default_branch')
        tip = tips.get((repository, base))
        before = self._answers.get((name, 'base'))
        # The same two commits always compare the same. A default branch that has moved on does not move back, but
        # the branch of another pull request can, so there the tip decides.
        same = is_default and before and before[0][:2] == (head, base) and before[2][1]
        key = before[0] if same else (head, base, tip)
        return self._again(name, 'base', key, read_at, lambda: _compare(get, 'repos/' + repository, base, head),
                           lambda answer: tip is not None or is_default and answer[1])

    def _merge_attempt(self, get, read_at, pull, known):
        """The latest time this pull request was in GitHub's merge queue, or None if it never was."""
        facts, (repository, number) = pull['facts'], _split(pull['external_id'])
        # Nothing says that entering a queue moves the update time. So always look where a merge is under way or possible.
        likely = _may_be_merging(facts, known)
        events = self._again(
            pull['external_id'], 'timeline', (pull['changed_at'], bool(likely)), read_at,
            lambda: _timeline(get, repository, number),
            lambda _: not likely and read_at - parse_time(pull['changed_at']) > SETTLED)
        attempt, later = _entered_queue(events)
        if attempt is None:
            return None
        before = known['facts'] if known and known['facts']['attempt'] == attempt else {}
        when = {name: next((e['created_at'] for e in later if e['event'] == name), None)
                for name in ('removed_from_merge_queue', 'merged', 'head_ref_force_pushed')}
        left, merged = when['removed_from_merge_queue'], when['merged']
        # GitHub also reports leaving the queue after a merge. A merge well after leaving was made some other way.
        by_queue = merged and (not left or parse_time(merged) - parse_time(left) < SAME_MOMENT)
        found = dict(status='running', base=before.get('base') or facts['base'])
        if before.get('status') == 'failed':
            found.update({k: before[k] for k in ('status', 'cause', 'failing_checks', 'finished_at')})
        elif by_queue:
            found.update(status='merged', finished_at=merged)
        elif left:
            base, failing = _queue_failure(get, repository, number, attempt, left)
            found.update(status='ended', finished_at=left, base=base or found['base'])
            if failing:
                found.update(status='failed', cause='checks', failing_checks=failing)
        elif facts['state'] != 'open':
            found.update(status='ended')
        # The queue does not say which commit it tried, and the timeline does not say when a commit was pushed.
        # So name one only if it was seen in the queue, or if someone had already reviewed it by then.
        # Two reads in the queue that disagree leave it unknown, because a push may not end the attempt.
        entered_at, head = parse_time(attempt), before.get('head')
        in_time = entered_at <= parse_time(pull['observed_at']) and not when['head_ref_force_pushed']
        if found['status'] == 'running':
            head = facts['head'] if in_time and (not before or head == facts['head']) else None
        if head is None and in_time and any(
                r['revision'] == facts['head'] and r['at'] and parse_time(r['at']) <= entered_at for r in facts['reviewers']):
            head = facts['head']
        found['head'] = head
        return _versioned(dict(
            source=self.name, external_id=pull['external_id'] + ATTEMPT, kind='merge_attempt', subject=pull['subject'],
            facts=dict(found, pull_request=pull['external_id'], attempt=attempt, started_at=attempt),
            link=pull['link'], changed_at=found.get('finished_at') or attempt, observed_at=pull['observed_at']))

    def _settle_conflicts(self, pool, get, observations, known, problems):
        """Fill in whether each open pull request has conflicts, where GitHub did not say at first.

        GitHub works this out again after every change to the base, and only once someone asks.
        """
        def ask(observation):
            repository, number = _split(observation['external_id'])
            failed.pop(observation['external_id'], None)
            try:
                pull = get('repos/' + repository + '/pulls/' + str(number))
                return pull.get('mergeable') if pull['head']['sha'] == observation['facts']['head'] else None
            except SourceError as error:
                failed[observation['external_id']] = str(error)
            except (KeyError, TypeError, AttributeError):
                pass
            return None

        failed = {}
        unknown = [o for o in observations if o['facts']['state'] == 'open' and o['facts']['mergeable'] is None]
        for wait in self.waits:
            if not unknown:
                break
            time.sleep(wait)
            for observation, answer in zip(unknown, list(pool.map(ask, unknown))):
                _set_mergeable(observation, answer)
            unknown = [o for o in unknown if o['facts']['mergeable'] is None]
        # Still working it out is not news, so the last answer for the same commit and base branch stands.
        def key(observation):
            return observation['external_id'], observation['facts']['head'], observation['facts']['base']

        before = {key(o): o['facts']['mergeable'] for o in known}
        for observation in unknown:
            _set_mergeable(observation, before.get(key(observation)))
        problems += [(name + ' conflicts', message) for name, message in failed.items()]


def _may_be_merging(facts, attempt):
    return (facts['auto_merge'] or any(r['state'] == 'approved' for r in facts['reviewers'])
            or attempt is not None and attempt['facts']['status'] == 'running')


def _where_it_stands(pull):
    return dict(state='merged' if pull.get('merged_at') else pull['state'], draft=pull.get('draft'),
                auto_merge=bool(pull.get('auto_merge')), base=pull['base']['ref'], head=pull['head']['sha'])


def _timeline(get, repository, number, first=1):
    return pages(get, 'repos/' + repository + '/issues/' + str(number) + '/timeline', first=first)


def _entered_queue(events):
    """(when it last entered the merge queue, the events after that), or (None, []) if it never did."""
    entered = next((i for i in reversed(range(len(events))) if events[i]['event'] == 'added_to_merge_queue'), None)
    return (None, []) if entered is None else (events[entered]['created_at'], events[entered + 1:])


def _name(repository, number):
    return repository + '#' + str(number)


def _path(repository, number):
    return 'repos/' + repository + '/pulls/' + str(number)


def _grouped(problems):
    """One sentence for each different reason, however many pull requests it is about."""
    reasons = {}
    for name, reason in problems:
        names = reasons.setdefault(reason, [])
        if name not in names:   # Two searches can be in one repository.
            names.append(name)
    result = []
    for reason, names in reasons.items():
        more = len(names) - SHOWN_NAMES
        end = '' if reason.endswith(('.', '!', '?')) else '.'
        result.append(names[0] + ': ' + reason if len(names) == 1 else reason + end + ' This affects ' + str(len(names)) + ' reads: '
                      + ', '.join(names[:SHOWN_NAMES]) + (' and ' + str(more) + ' more.' if more > 0 else '.'))
    return result


def _split(external_id):
    repository, _, number = external_id.rpartition('#')
    return repository, int(number)


def _versioned(observation):
    return contracts.observation(dict(observation, version=contracts.content_version(observation)))


def _set_mergeable(observation, value):
    observation['facts']['mergeable'] = value
    observation['version'] = contracts.content_version(observation)


def _need(condition, message):
    if not condition:
        raise ValueError('sources.github: ' + message)


def _reader(settings, config):
    kind = settings.get('reader')
    _need(kind in ('gh', 'recorded'), 'reader must be gh or recorded')
    if kind == 'gh':
        _need('recordings' not in settings, 'recordings are only for the recorded reader')
        return GhReader(urlsplit(config.github_base).hostname)
    folder = settings.get('recordings')
    _need(isinstance(folder, str) and folder.strip(), 'recordings must name a folder')
    return RecordedReader((config.path.parent / folder).resolve())


def _watches(rows, projects):
    _need(isinstance(rows, list) and rows, 'watch must list at least one entry')
    result = []
    for row in rows:
        _need(isinstance(row, dict) and not set(row) - WATCH_FIELDS,
              'each watch entry allows only ' + ', '.join(sorted(WATCH_FIELDS)))
        repository, numbers, search = row.get('repository'), row.get('numbers'), row.get('search')
        _need(isinstance(repository, str) and re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', repository)
              and repository.split('/')[1] not in ('.', '..'), 'repository must be owner/name')
        _need((numbers is None) != (search is None), repository + ' needs either numbers or search')
        _need(numbers is None or (isinstance(numbers, list) and numbers and all(type(n) is int and n > 0 for n in numbers)),
              repository + ' numbers must be a list of pull request numbers')
        _need(search is None or isinstance(search, str), repository + ' search must be text')
        _need(isinstance(row.get('project'), str) and row['project'] in projects, repository + ' project must be a configured project')
        about = contracts.subject({k: row.get(k) for k in ('project', 'workstream', 'stack')})
        result.append(dict(repository=repository, numbers=numbers, search=search, subject=about))
    return result


def _search(get, repository, terms):
    query = ' '.join(['repo:' + repository, 'is:pr', 'is:open', terms]).strip()
    found = get('search/issues?' + urlencode(dict(q=query, per_page=MAX_FOUND)))
    try:
        if found['total_count'] > MAX_FOUND:
            raise SourceError(str(found['total_count']) + ' pull requests match. Narrow the search to at most '
                              + str(MAX_FOUND) + '.')
        if found.get('incomplete_results'):
            raise SourceError('GitHub returned only part of the results. Try again.')
        numbers = []
        for item in found['items']:
            if not item['repository_url'].casefold().endswith('/repos/' + repository.casefold()):
                raise SourceError('the search reaches other repositories. Remove any repo: or OR term.')
            numbers.append(int(item['number']))
        return numbers
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        if isinstance(error, SourceError):
            raise
        raise SourceError('GitHub sent an answer in an unexpected form.') from error


def _branch(pull):
    """Its own branch, or None for a fork, whose branch names mean nothing in this repository."""
    home = pull['head'].get('repo')  # None once a fork is deleted.
    # GitHub answers for a renamed repository under its new name, so compare its own two answers.
    return pull['head']['ref'] if home and home['full_name'] == pull['base']['repo']['full_name'] else None


def _reviewers(pull, reviews, author, owner, is_open):
    """One row per person: the review they owe now, else their latest verdict, else that they commented."""
    rows, latest = {}, {}
    for review in sorted((r for r in reviews if r['state'] != 'PENDING'), key=lambda r: r['submitted_at']):
        person, state = login(review['user']), VERDICTS.get(review['state'], 'commented')
        latest[person] = review['submitted_at']
        # A later comment does not withdraw a verdict. Replies by the author are not reviews.
        if person == author or (state == 'commented' and rows.get(person, {}).get('state', state) != state):
            continue
        rows[person] = dict(person=person, state=state, revision=review.get('commit_id'), at=review['submitted_at'])
    requested = ([login(u) for u in pull.get('requested_reviewers') or []]
                 + [owner + '/' + t['slug'] for t in pull.get('requested_teams') or []])
    for person in requested if is_open else ():  # Nobody owes a review once it has merged or closed.
        # GitHub does not say when it was requested, but it was after their last review.
        rows[person] = dict(person=person, state='requested', revision=None, at=latest.get(person))
    return [rows[person] for person in sorted(rows)]


def _compare(get, path, branch, head):
    # The second page leaves out the changed files, which can be very large and are not needed.
    compared = get(path + '/compare/' + quote(branch, safe='') + '...' + head + '?per_page=1&page=2')
    return compared['merge_base_commit']['sha'], compared['behind_by'] > 0


def _queue_failure(get, repository, number, entered, left):
    """The base branch and the checks that failed while the queue tried this pull request. Either may be None.

    The queue tests a temporary branch. Its commit is only listed where GitHub Actions ran on it.
    """
    try:
        runs = pages(get, 'repos/' + repository + '/actions/runs', 'workflow_runs', event='merge_group',
                      created=entered + '..' + left)
    except NotAvailable:
        return None, None  # Actions is turned off here. That the attempt ended is still worth reporting.
    branch = re.compile('gh-readonly-queue/(.+)/pr-' + str(number) + '-[^/]*')
    ours = [(r['created_at'], r['head_sha'], branch.fullmatch(r['head_branch'])) for r in runs if branch.fullmatch(r['head_branch'])]
    if not ours:
        return None, None
    _, commit, match = max(ours, key=lambda r: r[:2])
    results = _results(get, 'repos/' + repository + '/commits/' + commit)
    return match[1], sorted({name for name, result in results if result in FAILED}) or None


def _results(get, path):
    """Every check and commit status on a commit, as (name, result). An unfinished one is pending."""
    results = [(run['name'], run['conclusion'] if run['status'] == 'completed' else 'pending')
               for run in pages(get, path + '/check-runs', 'check_runs')]
    return results + [(s['context'], s['state']) for s in pages(get, path + '/status', 'statuses')]


def _checks(get, path):
    """One word for all checks and commit statuses on a commit, and the names of those that fail. None if it has none."""
    results = _results(get, path)
    if not results:
        return None, None
    failing = sorted({name for name, result in results if result not in PASSED | {'pending'}})
    word = 'failing' if failing else 'pending' if any(result == 'pending' for _, result in results) else 'passing'
    return word, failing
