"""What changed in one GitHub pull request since one person reviewed it, read when someone asks. See docs/SOURCES.md.

Reports facts only: which commits are new, what each changes, and what the reviewer wrote. A branch that was rebased or
amended has new IDs for old work, so commits are compared by what they change.
"""
import difflib
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from clock import parse_time
from sources.errors import NotAvailable, SourceError
from sources.readers import login, pages

PARALLEL_READS = 8
MOST_COMMITS = 60           # On each side. More are listed without what they change.
MOST_LISTED = 250           # GitHub lists no more commits of one pull request than this.
MOST_FILES = 300            # GitHub sends this many with a commit. Others come only on further pages.
LONGEST_PATCH = 40000       # Characters for one file.
MOST_COMPARED = 5000        # Lines of one file, in both versions together.
CODE_LINES = 4              # Of the code that a comment is about, up to the line itself.


def read(get, web, repository, number, person, revision, at):
    path, issue, notes = 'repos/' + repository + '/pulls/' + str(number), 'repos/' + repository + '/issues/' + str(number), []
    with ThreadPoolExecutor(PARALLEL_READS) as pool:
        asked = [pool.submit(get, path), pool.submit(pages, get, path + '/commits'), pool.submit(pages, get, path + '/reviews'),
                 pool.submit(pages, get, path + '/comments'), pool.submit(pages, get, issue + '/comments')]
        try:
            pull, listed, reviews, inline, talk = [a.result() for a in asked]
            head, page = pull['head']['sha'], web + '/' + repository
            if not listed or listed[-1]['sha'] != head:
                notes.append('GitHub’s list of commits does not end at the newest one, so some may be missing here. Open the page again in a moment.'
                             if len(listed) < MOST_LISTED else 'GitHub lists only the first ' + str(MOST_LISTED) + ' commits of a pull request, so some are missing here.')
            before = _before(get, repository, pull['base']['ref'], revision)
            known = {c['sha'] for c in before or ()}
            new, old = [c for c in listed if c['sha'] not in known], []
            if before is not None:
                now = {c['sha'] for c in listed}
                old = [c for c in before if c['sha'] not in now]
            commits, same, left = _compared(pool, get, 'repos/' + repository, old, new)
            history = 'unknown' if before is None else 'rewritten' if old else 'added'
            gone = _not_in_base(get, repository, pull['base']['ref'], revision, left) if left else []
            comments = _comments(person, revision, at, reviews, inline, talk)
        except (KeyError, TypeError, AttributeError, IndexError) as error:
            raise SourceError('GitHub sent an answer in an unexpected form (' + type(error).__name__ + ': ' + str(error) + ').') from error
    where = page + '/pull/' + str(number)
    return dict(
        head=head, state='merged' if pull.get('merged_at') else pull['state'], history=history, url=where,
        # Two dots compare the two versions directly. Three would show everything since they parted.
        compare_url=None if history == 'unknown' or head == revision else page + '/compare/' + revision + ('...' if history == 'added' else '..') + head,
        commits=[dict(c, url=where + '/commits/' + c['id']) for c in commits], same=len([c for c in listed if c['sha'] in known]) + same,
        gone=gone, comments=comments, notes=notes)


def _before(get, repository, base, revision):
    """The commits of the version that was reviewed, or None if GitHub no longer has it or never named it."""
    if revision is None:
        return None
    try:
        return pages(get, 'repos/' + repository + '/compare/' + quote(base, safe='') + '...' + revision, 'commits')
    except NotAvailable:
        return None


def _not_in_base(get, repository, base, revision, left):
    """The first lines of those that the base branch did not gain meanwhile, for example because an earlier pull request merged.

    left: (commit, what it changes or None). A title alone proves nothing, so the changes must be the same too.
    """
    path, titles = 'repos/' + repository, {_first_line(c) for c, _ in left}
    try:
        gained = [get(path + '/commits/' + c['sha']) for c in pages(get, path + '/compare/' + revision + '...' + quote(base, safe=''), 'commits')
                  if _first_line(c) in titles][:MOST_COMMITS]
    except SourceError:
        gained = []
    return [_first_line(c) for c, full in left if not any(_first_line(g) == _first_line(c) and _same(g, full) for g in gained)]


def _same(one, other):
    """Whether both change the same thing, as far as GitHub shows. Changing nothing proves nothing."""
    return bool(one and other and one.get('files') and _signature(one) is not None and _signature(one) == _signature(other))


def _compared(pool, get, path, old, new):
    """(the commits that the reviewer has not seen like this, how many only moved, those that are gone with what they changed)"""
    def details(rows):
        wanted = [c['sha'] for c in rows[:MOST_COMMITS] if not _is_merge(c)]
        return dict(zip(wanted, pool.map(lambda sha: get(path + '/commits/' + sha), wanted)))
    merges = [c for c in new if _is_merge(c)][:MOST_COMMITS]
    after, before, own = details(new), details(old), dict(zip((c['sha'] for c in merges), pool.map(lambda c: _of_its_own(get, path, c), merges)))
    left, partner, unmoved = list(old), {}, set()

    def pair(fits):
        for c in new:
            found = None if c['sha'] in partner else next((o for o in left if fits(o, c)), None)
            if found:
                partner[c['sha']] = found
                left.remove(found)

    def same_change(o, c):
        return _same(before.get(o['sha']), after.get(c['sha']))
    pair(lambda o, c: _message(o) == _message(c) and same_change(o, c))
    unmoved |= set(partner)
    pair(same_change)
    pair(lambda o, c: _first_line(o) == _first_line(c))
    unmoved |= {c['sha'] for c in new if c['sha'] in partner and own.get(c['sha']) == []}
    result = []
    for c in new:
        if c['sha'] in unmoved:
            continue
        was, full, author = partner.get(c['sha']), after.get(c['sha']), c['commit'].get('author') or {}
        files = own.get(c['sha']) if _is_merge(c) else None if full is None else _files(full, before.get(was['sha']) if was else None)
        result.append(dict(
            id=c['sha'], title=_first_line(c), message=_message(c), author=login(c.get('author')) if c.get('author') else author.get('name'),
            at=(c['commit'].get('committer') or author).get('date'), kind='merge' if _is_merge(c) else 'rewritten' if was else 'new',
            before=was and was['sha'], files=files, more_files=bool(full) and len(full.get('files') or ()) >= MOST_FILES))
    return result, len(unmoved), [(o, before.get(o['sha'])) for o in left if not _is_merge(o)]


def _of_its_own(get, path, merge):
    """What a merge changes besides bringing in the other branch, such as settled conflicts or edits made on the way. None if unknown.

    That is where the branch's own changes, seen from the other branch, are different before and after the merge.
    """
    ours, theirs = [p['sha'] for p in merge['parents'][:2]]
    try:
        before, after = (get(path + '/compare/' + theirs + '...' + sha + '?per_page=1&page=1') for sha in (ours, merge['sha']))
    except SourceError:
        return None
    if len(merge['parents']) > 2 or any(len(found.get('files') or ()) >= MOST_FILES for found in (before, after)):
        return None
    return _files(after, before)


def _is_merge(commit):
    return len(commit.get('parents') or ()) > 1


def _message(commit):
    return commit['commit']['message'].strip()


def _first_line(commit):
    return _message(commit).split('\n')[0].strip() or '(no message)'


def _lines(file):
    """Its patch without line numbers, which move with work beneath.

    The lines around a change stay, because the same line in another place is another change. Only a line feed ends a line here.
    """
    return [re.sub(r'^@@ [^@]* @@', '@@', line) for line in file['patch'].split('\n')] if file.get('patch') else []


def _identity(file):
    return (file['filename'], file.get('previous_filename'), file['status'], tuple(_lines(file)),
            None if file.get('patch') else file.get('sha'))     # Without a patch, only the whole content can tell.


def _signature(commit):
    """What it changes, or None if GitHub did not send all of it."""
    return None if len(commit.get('files') or ()) >= MOST_FILES else Counter(_identity(f) for f in commit.get('files') or ())


def _files(commit, before):
    """What it changes, or how that differs from the version that was reviewed. Files where nothing differs are left out."""
    found, old = [], {f['filename']: f for f in (before or {}).get('files') or ()}
    for f in commit.get('files') or ():
        was = old.pop(f['filename'], None)
        if was and _identity(was) == _identity(f):
            continue
        patch = f.get('patch')
        row = dict(name=f['filename'], was=f.get('previous_filename'), status=f['status'], added=f.get('additions'), removed=f.get('deletions'),
                   patch=patch and patch[:LONGEST_PATCH], cut=bool(patch) and len(patch) > LONGEST_PATCH, difference=None)
        if was and patch and was.get('patch'):
            row['difference'] = _difference(_lines(was), _lines(f))
        found.append(row)
    return found + [dict(name=f['filename'], was=None, status='left out', added=None, removed=None, patch=None, cut=False,
                         difference=[['-', line] for line in _lines(f)] or None) for f in old.values()]


def _difference(before, now):
    """Rows of a mark and a line, or None if comparing them would take too long."""
    if len(before) + len(now) > MOST_COMPARED:
        return None
    rows = []
    for what, a, b, c, d in difflib.SequenceMatcher(None, before, now).get_opcodes():
        rows += [[' ', line] for line in now[c:d]] if what == 'equal' else [['-', line] for line in before[a:b]] + [['+', line] for line in now[c:d]]
    return rows


def _comments(person, revision, at, reviews, inline, talk):
    """The threads that this person wrote in, oldest first. current: with the review that asks for changes, or later.

    Several reviews of the same commit count as one: the later ones do not say that the earlier ones were answered.
    """
    if at and revision:
        at = min([at, *(r['submitted_at'] for r in reviews if login(r['user']) == person and r.get('commit_id') == revision and r['state'] != 'PENDING')], key=parse_time)
    submitted = {r['id']: r.get('submitted_at') for r in reviews}
    rows, threads = [], {}
    for r in reviews:
        if login(r['user']) == person and (r.get('body') or '').strip() and r['state'] != 'PENDING':
            rows.append(_said([r], person, at, lambda r: r['submitted_at'], kind='review'))
    for c in inline:
        threads.setdefault(c.get('in_reply_to_id') or c['id'], []).append(c)
    for thread in threads.values():
        thread.sort(key=lambda c: (c['created_at'], c['id']))
        if any(login(c['user']) == person for c in thread):
            first = thread[0]
            rows.append(dict(
                _said(thread, person, at, lambda c: submitted.get(c.get('pull_request_review_id')) or c['created_at'], kind='code'),
                path=first['path'], line=first.get('line') or first.get('original_line'),
                code='\n'.join((first.get('diff_hunk') or '').split('\n')[-CODE_LINES:]) or None))
    for c in talk:
        if login(c['user']) == person:
            rows.append(_said([c], person, at, lambda c: c['created_at'], kind='conversation'))
    return sorted(rows, key=lambda r: (parse_time(r['at']), r['ids']))


def _said(thread, person, at, when, kind):
    first, theirs = thread[0], [c for c in thread if login(c['user']) == person]
    last = max(map(when, theirs), key=parse_time)
    return dict(ids=[str(c['id']) for c in theirs], kind=kind, person=login(first['user']), body=first.get('body') or '', url=first.get('html_url'),
                at=last, current=at is None or parse_time(last) >= parse_time(at), path=None, line=None, code=None,
                replies=[dict(person=login(c['user']), body=c.get('body') or '') for c in thread[1:]])
