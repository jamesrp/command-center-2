"""A pretend code host that lives in memory. It knows the truth about every commit, so a check can compare the app with it.

What a commit contains is modelled, not real code: which version of main it was built on, which commits of the pull
requests below it holds, whether its own work is broken, and which breaking changes on main it has been adapted to.
"""
import re
from datetime import timedelta
from urllib.parse import parse_qs, unquote, urlsplit
from sources.errors import NotAvailable, Unreachable

REPO = 'lantern/library'
ME = 'jmarsh'


def z(t):
    return t.strftime('%Y-%m-%dT%H:%M:%SZ')


class Host:
    def __init__(self, world, squash=True, dismiss='never', deletes_branches=True, retarget=(0, 90), check_minutes=(1, 12), reports='queue',
                 queue_minutes=(1, 10)):
        self.w, self.rng = world, world.rng
        self.squash, self.dismiss, self.deletes_branches, self.retarget = squash, dismiss, deletes_branches, retarget
        self.check_minutes, self.reports, self.queue_minutes = check_minutes, reports, queue_minutes
        self.main = [dict(sha='m0', effect={}, contains={})]    # Every version of main. contains: pull request -> its merged commit.
        self.commits, self.pulls, self.jobs, self.count = {}, {}, [], 0
        self.queue_runs = []
        self.down = False           # Nothing can be read.
        self.log = []               # (time, what, number): what happened, for the checks.

    # Building it up

    def open(self, n, author=ME, base=None, title=None, requested=(), broken=False, draft=False, checked=True):
        p = self.pulls[n] = dict(n=n, title=title or 'Part %d of the shelf work' % n, author=author, branch='%s/part-%d' % (author, n), base=base or 'main',
                                 state='open', draft=draft, auto=False, requested=list(requested), reviews=[], timeline=[], merged_at=None,
                                 updated=self.w.now(), queued=None, retarget=False)
        p['head'] = self._commit(n, broken=broken, adapted=())
        c = self.commits[p['head']]
        c['checks_at'] = self.w.now() - timedelta(hours=1) if checked else self._checks_at()
        return p

    def by_branch(self, branch):
        return next((p for p in self.pulls.values() if p['branch'] == branch), None)

    def below(self, p):
        return None if p['base'] == 'main' else self.by_branch(p['base'])

    def children(self, n):
        return [p for p in self.pulls.values() if p['base'] == self.pulls[n]['branch'] and p['state'] == 'open']

    def _commit(self, n, broken, adapted, base=None, main=None, chain=None):
        """A new commit of pull request n on the current tip of its base."""
        p, self.count = self.pulls[n], self.count + 1
        sha = 'c%06x' % (0xa00000 + self.count)
        below = self.below(p)
        if chain is None:
            if below is None:
                main, chain = len(self.main) - 1, {}
            else:
                c = self.commits[below['head']]
                main, chain = c['main'], {**c['chain'], below['n']: below['head']}
        self.commits[sha] = dict(sha=sha, n=n, main=main, chain=chain, broken=broken, adapted=set(adapted), flaky=False, checks_at=None, at=self.w.now())
        return sha

    def _checks_at(self):
        return self.w.now() + timedelta(minutes=self.rng.uniform(*self.check_minutes))

    # The truth about a commit

    def missing(self, sha, upto=None):
        """Breaking changes on main, up to that version, which this commit has not been adapted to: {kind: [version]}."""
        c, found = self.commits[sha], dict(conflict=[], breaks=[])
        chain = [c] + [self.commits[s] for s in c['chain'].values() if self.pulls[self.commits[s]['n']]['state'] == 'open']
        for i, m in enumerate(self.main[:len(self.main) if upto is None else upto + 1]):
            for x in chain:
                if m['effect'].get(x['n']) and i not in x['adapted'] and i not in c['adapted']:
                    found[m['effect'][x['n']]].append(i)
        return found

    def builds(self, sha):
        c = self.commits[sha]
        if c['flaky']:
            return False
        landed = self.main[c['main']]['contains'].values()
        if c['broken'] or any(self.commits[s]['broken'] for s in c['chain'].values() if s in self.commits and s not in landed):
            return False
        return not self.missing(sha, c['main'])['breaks']

    def checks(self, sha):
        c = self.commits[sha]
        if self.w.now() < c['checks_at']:
            return 'pending'
        return 'passing' if self.builds(sha) else 'failing'

    def behind(self, p):
        c, below = self.commits[p['head']], self.below(p)
        if below is None:
            return c['main'] < len(self.main) - 1
        return c['chain'].get(below['n']) != below['head']

    def merge_base(self, p):
        c, below = self.commits[p['head']], self.below(p)
        if below is not None:
            return c['chain'].get(below['n']) or 'm%d' % c['main']
        if not self.squash:     # A merge commit brings the very commits of the one below into main.
            for n in reversed(list(c['chain'])):
                if self.main[-1]['contains'].get(n) == c['chain'][n]:
                    return c['chain'][n]
        return self.main[c['main']]['sha']

    def old_copy(self, p):
        """Whether it still holds another version of something that main has by now, which the reviewer would see again."""
        c = self.commits[p['head']]
        done = self.main[-1]['contains']
        return [n for n, s in c['chain'].items() if n in done and done[n] != s]

    def mergeable(self, p):
        below = self.below(p)
        if below is not None:
            return p.get('conflicts_below') is not True
        return not self.missing(p['head'])['conflict'] and not self.old_copy(p)

    def healthy(self, p):
        """Whether merging it now would work."""
        return p['base'] == 'main' and self.mergeable(p) and not self.missing(p['head'])['breaks'] and self.checks(p['head']) == 'passing'

    def approved(self, p):
        latest = {}
        for r in p['reviews']:
            if r['state'] != 'COMMENTED':
                latest[r['user']] = r['state']
        return 'APPROVED' in latest.values() and 'CHANGES_REQUESTED' not in latest.values() and not p['requested']

    def verdicts(self, p):
        latest = {}
        for r in p['reviews']:
            latest[r['user']] = r
        return latest

    # What people and agents do here

    def _touch(self, p):
        p['updated'] = self.w.now()

    def note(self, what, n=None):
        self.log.append((self.w.now(), what, n))
        self.w.trace('host: %s %s' % (what, n if n is not None else ''))

    def push(self, n, who, lease=None, broken=None, adapt=True, stay=False, keep=1.0):
        """Rebase n on its base and push. Returns False if someone else had pushed meanwhile."""
        p = self.pulls[n]
        if p['state'] != 'open' or lease is not None and lease != p['head']:
            return False
        c = self.commits[p['head']]
        below = self.below(p)
        if below is not None and below['state'] != 'open':      # What an agent does with a branch whose base has merged.
            p['base'] = 'main'
            p['retarget'] = False
        kind = {}
        if stay:        # Commits on top, without a rebase.
            kind = dict(main=c['main'], chain=dict(c['chain']))
        p['head'] = self._commit(n, broken=c['broken'] if broken is None else broken, adapted=c['adapted'], **kind)
        new = self.commits[p['head']]
        if adapt:
            new['adapted'] |= {i for i in range(len(self.main)) if i <= new['main'] or stay}
        new['checks_at'] = self._checks_at()
        p.pop('conflicts_below', None)
        self._touch(p)
        p['timeline'].append(dict(event='head_ref_force_pushed', created_at=z(self.w.now())))
        if self.dismiss == 'always' or self.dismiss == 'content' and (stay or broken is not None):
            for r in p['reviews']:
                if r['state'] == 'APPROVED':
                    r['state'] = 'DISMISSED'
        if p['queued']:     # A push takes it out of the queue.
            self._leave_queue(p)
        self.note('push by ' + who, n)
        return True

    def review(self, n, who, state):
        p = self.pulls[n]
        p['requested'] = [r for r in p['requested'] if r != who]
        p['reviews'].append(dict(user=who, state=state, commit=p['head'], at=self.w.now()))
        self._touch(p)
        self.note(state.lower() + ' by ' + who, n)

    def request(self, n, who, instead_of=()):
        p = self.pulls[n]
        p['requested'] = sorted((set(p['requested']) - set(instead_of)) | {who})
        self._touch(p)
        self.note('review requested from ' + who, n)

    def move_main(self, effect=None):
        self.main.append(dict(sha='m%d' % len(self.main), effect=dict(effect or {}), contains=dict(self.main[-1]['contains'])))
        self.note('main moved, effect %s' % (effect or {}))

    def rerun(self, n):
        c = self.commits[self.pulls[n]['head']]
        c['flaky'], c['checks_at'] = False, self._checks_at()

    def close(self, n):
        self.pulls[n]['state'] = 'closed'
        self._touch(self.pulls[n])
        self.note('closed', n)

    # Merging. Only people and the host itself come here.

    def try_merge(self, n, by):
        """Ask for a merge. The answer comes at once, or later if there is a queue."""
        p = self.pulls[n]
        if p['state'] != 'open' or p['queued']:
            return
        self.note('merge asked by ' + by, n)
        p['queued'] = dict(at=self.w.now(), head=p['head'], id=len(self.jobs) + 1, main=len(self.main) - 1)
        self.jobs.append(dict(id='job-%d' % p['queued']['id'], pull=n, status='running', cause=None, message=None, commit=p['head'],
                              base=self.main[-1]['sha'], started=self.w.now(), finished=None))
        p['queued']['job'] = self.jobs[-1]
        if self.reports == 'queue':
            p['timeline'].append(dict(event='added_to_merge_queue', created_at=z(self.w.now())))
        ticket = p['queued']['id']
        self.w.after(self.rng.uniform(*self.queue_minutes) * 60, lambda: self._land(n, ticket), 'merge result')

    def _leave_queue(self, p, status='cancelled', cause=None, message=None):
        job, p['queued'] = p['queued']['job'], None
        job.update(status=status, cause=cause, message=message, finished=self.w.now())
        if self.reports == 'queue':
            p['timeline'].append(dict(event='removed_from_merge_queue', created_at=z(self.w.now())))

    def _land(self, n, ticket):
        p = self.pulls[n]
        if not p['queued'] or p['queued']['id'] != ticket:
            return
        why = None
        if p['base'] != 'main':
            why = 'other', 'The base branch is not main'
        elif not self.approved(p):
            why = 'other', 'It needs an approval'
        elif not self.mergeable(p):
            why = 'conflict', 'Merge conflict with main'
        elif self.missing(p['head'])['breaks'] or not self.builds(p['head']):
            why = 'checks', 'ModuleNotFoundError: No module named library.ids'
        if why:
            if self.reports == 'queue' and why[0] == 'checks':
                self.queue_runs.append(dict(created_at=z(self.w.now()), head_sha='q%05d%d' % (n, ticket),
                                            head_branch='gh-readonly-queue/main/pr-%d-x%d' % (n, ticket)))
            if self.reports == 'queue' and why[0] == 'conflict':
                self._touch(p)
            p['failed'] = dict(at=self.w.now(), cause=why[0], head=p['head'])
            self._leave_queue(p, 'failed', *why)
            self.note('merge failed (' + why[0] + ')', n)
            return
        now = self.w.now()
        contains = {**self.main[-1]['contains'], n: p['head']}
        self.main.append(dict(sha='m%d' % len(self.main), effect={}, contains=contains))
        p['timeline'].append(dict(event='merged', created_at=z(now)))
        self._leave_queue(p, 'merged')
        p.update(state='merged', merged_at=now)
        self._touch(p)
        self.note('merged', n)
        if self.deletes_branches:
            for child in self.children(n):
                child['retarget'] = True
                self.w.after(self.rng.uniform(*self.retarget), lambda c=child: self._retarget(c, p), 'retarget')

    def _retarget(self, child, below):
        if child['state'] == 'open' and child['base'] == below['branch']:
            child['base'], child['retarget'] = 'main', False
            self._touch(child)
            self.note('base moved to main', child['n'])

    def tick(self):
        for p in list(self.pulls.values()):
            if p['state'] == 'open' and p['auto'] and not p['queued'] and p['base'] == 'main' and self.approved(p) and self.checks(p['head']) == 'passing' \
                    and not p['draft'] and (not p.get('failed') or p['failed']['head'] != p['head']):
                self.try_merge(p['n'], 'the host, as asked before')


class Reader:
    """Answers the addresses that sources/github.py asks for. The app can only read here."""
    live = True

    def __init__(self, host):
        self.h, self.closed = host, False

    def close(self):
        self.closed = True

    def start(self, now):
        return now, self.get

    def get(self, path):
        h = self.h
        if h.down:
            raise Unreachable('dial tcp: i/o timeout')
        u = urlsplit(path)
        q = parse_qs(u.query)
        page = int(q.get('page', ['1'])[0])
        path = u.path
        if path == 'search/issues':
            terms = dict(t.split(':', 1) for t in q['q'][0].split())
            rows = [p for p in h.pulls.values() if p['state'] == 'open' and terms.get('author', p['author']) == p['author']
                    and p['branch'].startswith(terms.get('head', '')) and h.w.now() - p.get('opened', p['updated']) >= timedelta(0)]
            return dict(total_count=len(rows), incomplete_results=False, items=[
                dict(number=p['n'], repository_url='https://git.example.test/api/v3/repos/' + REPO) for p in rows[:50]])
        path = path[len('repos/' + REPO + '/'):]
        m = re.fullmatch(r'pulls/(\d+)(/reviews)?', path)
        if m:
            p = h.pulls.get(int(m[1]))
            if p is None:
                raise NotAvailable('Not Found (HTTP 404)')
            if m[2]:
                return [dict(user=dict(login=r['user']), state=r['state'], commit_id=r['commit'], submitted_at=z(r['at']))
                        for r in p['reviews']] if page == 1 else []
            return dict(number=p['n'], title=p['title'], state='open' if p['state'] == 'open' else 'closed', merged_at=p['merged_at'] and z(p['merged_at']),
                        draft=p['draft'], user=dict(login=p['author']), auto_merge=dict(x=1) if p['auto'] and p['state'] == 'open' else None,
                        head=dict(sha=p['head'], ref=p['branch'], repo=dict(full_name=REPO)),
                        base=dict(ref=p['base'], repo=dict(full_name=REPO, default_branch='main')),
                        mergeable=h.mergeable(p) if p['state'] == 'open' else None, updated_at=z(p['updated']),
                        requested_reviewers=[dict(login=r) for r in p['requested']], requested_teams=[])
        m = re.fullmatch(r'commits/(\w+)/(check-runs|status)', path)
        if m:
            if m[2] == 'status' or page > 1:
                return dict(statuses=[], check_runs=[])
            word = 'failing' if m[1].startswith('q') else h.checks(m[1])
            return dict(check_runs=[dict(name='build', status='in_progress' if word == 'pending' else 'completed',
                                         conclusion=dict(pending=None, passing='success', failing='failure')[word])])
        m = re.fullmatch(r'compare/(.+)\.\.\.(\w+)', path)
        if m:
            p = next(p for p in h.pulls.values() if p['n'] == h.commits[m[2]]['n'])
            return dict(merge_base_commit=dict(sha=h.merge_base(p)), behind_by=int(h.behind(p)))
        m = re.fullmatch(r'git/ref/heads/(.+)', path)
        if m:
            branch = unquote(m[1])
            p = h.by_branch(branch)
            if branch != 'main' and (p is None or p['state'] == 'merged' and h.deletes_branches and not any(c['retarget'] for c in h.children(p['n']))):
                raise NotAvailable('Not Found (HTTP 404)')
            return dict(object=dict(sha=h.main[-1]['sha'] if branch == 'main' else p['head']))
        m = re.fullmatch(r'issues/(\d+)/timeline', path)
        if m:
            rows = h.pulls[int(m[1])]['timeline']
            return rows[(page - 1) * 100:page * 100]
        if path == 'actions/runs':
            low, high = q['created'][0].split('..')
            rows = [r for r in h.queue_runs if low <= r['created_at'] <= high]
            return dict(workflow_runs=rows[(page - 1) * 100:page * 100])
        raise AssertionError('The app asked the code host for something new: ' + path)
