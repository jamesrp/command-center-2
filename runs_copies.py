"""Gives every agent that can write a working copy of its own.

The folder in a worker's settings is copy 0 and stays as it is found. While
another agent is in it, or unfinished work of one, a run gets a clone that is
made from it and used again later. All that is needed to decide is next to the
clones, so it holds for every worker of this app, also while the app is closed.
See docs/RUNS.md, "A working copy for each agent".
"""
import contextlib
import fcntl
import hashlib
import itertools
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from runs_mailbox import ended, read_json, write_json

KEEP = 8    # With this many copies, the oldest unfinished work is put away in Git to make room.
KEPT = 'refs/command-center/'   # What was put away, by attempt.
DAMAGED = 'damaged-'
SOURCE = 'refs/source/'          # In a copy: the branches and tags of the folder it was made from.


class Busy(Exception):
    """The run has to wait for another one. The text says for which."""


class GitError(Exception):
    pass


def git(folder, *arguments, tick=None, env=None, given=None, fine=(0,)):
    """What Git prints. Runs no hooks. tick is called about once a second while it works. given is its input."""
    command = ['git', '--no-optional-locks', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-C', str(folder), *arguments]
    clean = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL if given is None else subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=dict(clean, GIT_TERMINAL_PROMPT='0', **env or {}))
    except OSError as error:
        raise GitError('Git could not be started: ' + str(error)) from error
    try:
        while True:
            try:
                out, problem = process.communicate(None if given is None else os.fsencode(given), timeout=1)
                break
            except subprocess.TimeoutExpired:
                if tick:
                    tick()
    except BaseException:
        process.kill()
        # Not communicate(): a filter that Git started may hang and keep the pipes open. It is in the group of this run's
        # processes, not in one of its own, so that whatever ends the run ends it too.
        for pipe in filter(None, (process.stdin, process.stdout, process.stderr)):
            with contextlib.suppress(OSError):
                pipe.close()
        process.wait()
        raise
    if process.returncode not in fine:
        raise GitError('git ' + arguments[0] + ': ' + (problem.decode(errors='replace').strip()[-500:] or 'exit code ' + str(process.returncode)))
    return os.fsdecode(out)


def ask(folder, *arguments, tick=None):
    """git(), or None if it fails, for questions whose answer may be no."""
    try:
        return git(folder, *arguments, tick=tick).strip()
    except GitError:
        return None


class Copies:
    def __init__(self, root, folder, tick=None):
        """root is where the app keeps the files of its runs. folder is the one that the worker's settings name.

        tick is called about once a second while anything takes time. It may raise to give up.
        """
        self.tick = tick or (lambda: None)
        self.asked = Path(folder).resolve()
        self.top = self._repository() or self.asked
        self.names = self._names(Path(folder))
        self.cloneable = self.top != self.asked or (self.top / '.git').exists()
        self.cloneable = self.cloneable and self.ask(self.top, 'rev-parse', '--verify', 'HEAD') is not None
        # Submodules would be empty in a clone, and filling them needs the network.
        self.cloneable = self.cloneable and not (self.top / '.gitmodules').exists()
        root = Path(root).resolve()
        self.place = root / 'copies' / (self.top.name + '-' + hashlib.sha256(os.fsencode(self.top)).hexdigest()[:8])
        self.beside = root.relative_to(self.top) if self.top in root.parents else None  # It changes all the time.

    def git(self, folder, *arguments, **more):
        return git(folder, *arguments, tick=self.tick, **more)

    def ask(self, folder, *arguments):
        return ask(folder, *arguments, tick=self.tick)

    def _repository(self):
        """The top folder of the repository that this one belongs to, if Git knows anything in it."""
        top = self.ask(self.asked, 'rev-parse', '--show-toplevel')
        if top and (Path(top) == self.asked or self.ask(self.asked, 'ls-files', '--', '.')):
            return Path(top)
        return None

    def _names(self, given):
        """Every way in which the settings may write the top folder."""
        names, within = {str(self.top)}, len(self.asked.relative_to(self.top).parts)
        above = Path(*given.parts[:len(given.parts) - within])
        if above.resolve() == self.top:     # Named through a link, as /tmp is on macOS.
            names.add(str(above))
        home = Path.home()
        return names | {'~/' + str(Path(n).relative_to(home)) for n in names if home in Path(n).parents}

    def folder(self, number):
        return self.place / str(number) / self.top.name if number else self.top

    def record(self, number):
        """attempt: the directory of the attempt that took this copy last. ready: it was made completely.
        owner: the attempt whose work is in it, with its run. before: what was there when that run began. head: its commit then.
        clearing: the owner's work is being put away."""
        return read_json(self.place / (str(number) + '.json')) or {}

    def write(self, number, record):
        write_json(self.place / (str(number) + '.json'), record)

    def leftovers(self, number):
        """What is only in this copy: a list with a different entry for every change, unpushed commit and stash.

        In the folder of the settings, commits do not count without a remote, because nobody can push them.
        """
        folder, found = self.folder(number), []
        for row in changes(folder, self.git, None if number else self.beside):
            try:
                facts = os.lstat(folder / row[3:])
                row += ' %d %d' % (facts.st_size, facts.st_mtime_ns)    # More work on a file that was already changed.
            except OSError:     # Deleted.
                pass
            found.append(row)
        if number or self.ask(folder, 'for-each-ref', '--count=1', 'refs/remotes'):
            born = ['HEAD'] if self.ask(folder, 'rev-parse', '--verify', '-q', 'HEAD') else []
            found += self.git(folder, 'rev-list', *born, '--branches', '--not', *KNOWN).split()
        found += self.git(folder, 'stash', 'list', '--format=%H').split()
        return [hashlib.sha256(row.encode(errors='surrogateescape')).hexdigest()[:16] for row in found]

    def take(self, directory, request, resume):
        """Reserve a copy for the attempt with this directory, which has begun. Returns a Copy to prepare, or raises Busy."""
        directory = Path(directory).resolve()
        self.place.mkdir(parents=True, exist_ok=True)
        with (self.place / 'lock').open('a') as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:     # Another run is choosing.
                    self.tick()
                    time.sleep(0.05)
            number = self._choose(directory, request['run'], resume)
            record = dict(self.record(number), attempt=str(directory))
            self.write(number, record)
            write_json(directory / 'copy.json', dict(number=number, folder=str(self.folder(number))))
        return Copy(self, number, record, directory, request)

    def _choose(self, directory, run, resume):
        own = self._own(directory)
        if own is not None:
            record = self.record(own)
            if resume and self._live(record):   # Its session and its work are there.
                raise Busy(self._waits(record))
            if resume or _run(record) == run and not self._live(record):
                return own
        first = self.record(0)
        if not self._live(first) and not self.unfinished(0, first):
            return 0
        if not self.cloneable:
            raise Busy(self._waits(first))
        records = {int(p.stem): self.record(p.stem) for p in self.place.glob('*.json') if p.stem != '0'}
        free = [n for n in sorted(records) if not self._live(records[n])]
        for number in free:
            if records[number].get('clearing') or not records[number].get('ready') or not self.unfinished(number, records[number]):
                return number
        if free and len(records) >= KEEP:
            return min(free, key=lambda n: (self.place / (str(n) + '.json')).stat().st_mtime)
        return max(records, default=0) + 1

    @staticmethod
    def _own(directory):
        """The copy that the newest earlier attempt of this run worked in. Before there were copies, all worked in 0."""
        began = False
        for number in range(int(directory.name) - 1, 0, -1):
            earlier = directory.with_name(str(number))
            found = read_json(earlier / 'copy.json')
            if found:
                return found['number']
            began = began or (read_json(earlier / 'claim.json') or {}).get('by') == 'worker'
        return 0 if began else None

    @staticmethod
    def _live(record):
        """Whether an agent is in there: the attempt that took it last still holds its lock, or something it started does."""
        directory = record.get('attempt') and Path(record['attempt'])
        return bool(directory) and directory.is_dir() and not ended(directory)

    def unfinished(self, number, record):
        """Whether an agent left work there that is nowhere else. What it finished in the folder of the settings is for the person
        and the next agent to go on from, as they expect."""
        if not record.get('owner') or not self.cloneable or not self.folder(number).is_dir():
            return False
        if not number and _outcome(record['owner']) == 'succeeded':
            return False
        try:
            return bool(set(self.leftovers(number)) - set(record.get('before', ())))
        except GitError:
            return bool(number)     # A damaged copy may hold something. The other folder is the person's to look after.

    @staticmethod
    def _waits(record):
        request = read_json(Path(record['attempt']) / 'request.json') or {}
        return 'Waits until “' + ' '.join(str(request.get('goal')).split())[:80] + '” ends, because it works in the same folder'


KNOWN = ('--remotes', '--glob=' + SOURCE + '*')     # Commits that are also elsewhere.


def changes(folder, run, beside=None, **more):
    """The lines of git status. Settings such as status.showUntrackedFiles must not hide anything. beside is a folder to leave out."""
    only = ['.', ':(exclude)' + str(beside)] if beside else ['.']
    rows = iter(run(folder, 'status', '--porcelain', '--untracked-files=all', '--no-renames', '-z', '--', *only, **more).split('\0'))
    return [row for row in rows if row]


def _run(record):
    return Path(record['owner']).parent.name if record.get('owner') else None


def _outcome(directory):
    try:
        return (read_json(Path(directory) / 'result.json') or {}).get('outcome')
    except ValueError:
        return None


class Copy:
    """One working copy, for as long as one attempt lasts."""

    def __init__(self, copies, number, record, directory, request):
        self.copies, self.number, self.record, self.directory, self.request = copies, number, record, directory, request
        self.git, self.ask = copies.git, copies.ask
        self.root = copies.folder(number)
        self.folder = self.root / copies.asked.relative_to(copies.top)
        self.note = None    # What the agent must know about it.

    def prepare(self):
        """Make the copy ready for the agent. May take as long as a checkout does, and may be cut off at any point."""
        run, last = self.request['run'], _run(self.record)
        mine = last == run and not self.record.get('clearing')
        if self.number:
            self._prepare_clone(mine)
            self.note = ('Your folder ' + str(self.folder) + ' is a clone of ' + str(self.copies.asked) + ' for you alone, because other '
                         'agents work at the same time. Stay in it.')
        elif not mine and self.copies.unfinished(0, self.record):   # Only a resumed run gets here. The files stay as they are.
            self._keep(Path(self.record['owner']))
            self.note = ('Your folder also has unfinished work of another agent, which you must not take for your own: compare with '
                         + KEPT + _id(Path(self.record['owner'])) + '/.')
        if not mine and self.request['resume_session'] and (last or self.number):
            self.note = ((self.note or '') + ' Another agent has used this folder since you did, so it may not look as you left it. '
                         + self._kept(run)).strip()
        if not mine:
            usable = self.copies.cloneable
            self.record.update(before=self.copies.leftovers(self.number) if usable else [],
                               head=self.ask(self.root, 'rev-parse', 'HEAD') if usable else None)
        self.record.update(owner=str(self.directory), ready=True)
        self.record.pop('clearing', None)
        self.copies.write(self.number, self.record)

    def _prepare_clone(self, mine):
        if not self.record.get('ready') or not self.root.is_dir():
            return self._make()
        self._unlock()
        if mine:
            return
        self.record['clearing'] = True      # From here on, not even its owner finds it as it was.
        self.copies.write(self.number, self.record)
        try:
            self._settings()
            target = self._target()
            self._keep(Path(self.record['owner']), target)
            self._clear()
            self._start(target)
            self._clean()
        except GitError:    # Damaged. It must not stop every later run, and may hold something, so it is set aside.
            self.root.parent.rename(self.root.parent.with_name(DAMAGED + _id(Path(self.record['owner'])) + '-' + str(time.time_ns())))
            self._make()

    def _kept(self, run):
        """What a resumed agent is told about the work that it had left."""
        refs = (self.ask(self.root, 'for-each-ref', '--format=%(refname)', KEPT) or '').split()
        mine = [ref for ref in refs if ref[len(KEPT):].split('/')[0].rsplit('.', 1)[0] == run]
        aside = [str(p) for p in self.copies.place.glob(DAMAGED + run + '.*')]
        told = []
        if mine:
            told.append('Your unpushed work was put away in these Git references: ' + ', '.join(mine) + '. One that ends in /changes is a '
                        'commit of the uncommitted files, on top of the commit you were at. Bring back what you still need.')
        if aside:
            told.append('Your old folder could not be put away in Git, so all of it was moved to ' + ', '.join(aside) + '.')
        return ' '.join(told) or 'You had left nothing unpushed.'

    def _make(self):
        top = self.copies.top
        for name in ('ready', 'clearing', 'owner'):
            self.record.pop(name, None)
        self.copies.write(self.number, self.record)
        if self.root.parent.exists():   # Only half made: no agent has ever been in it. Or someone deleted most of it.
            shutil.rmtree(self.root.parent)
        self.root.parent.mkdir(parents=True)
        kind = self.ask(top, 'rev-parse', '--show-ref-format')   # Newer versions of Git have two. The settings below say which.
        clone = ['clone', '-q', '--no-checkout', *(['--ref-format=' + kind] if kind in ('files', 'reftable') else [])]
        try:
            self.git(top, *clone, '--local', str(top), str(self.root))
        except GitError:    # Its files are linked one by one, which fails if Git tidies up there meanwhile. The other way is slower.
            shutil.rmtree(self.root, ignore_errors=True)
            self.git(top, *clone, '--no-local', str(top), str(self.root))
        # Its remote is the folder. It must be the code host instead, with the same settings and what was last fetched from there.
        for ref in self.git(self.root, 'for-each-ref', '--format=%(refname)', 'refs/remotes').split():
            self.git(self.root, 'update-ref', '--no-deref', '-d', ref)
        self._settings()
        self._fetch('+refs/remotes/*:refs/remotes/*')
        for row in self.git(top, 'for-each-ref', '--format=%(refname) %(symref)', 'refs/remotes').splitlines():
            name, target = row.split(' ')
            if target:  # origin/HEAD
                self.git(self.root, 'symbolic-ref', name, target)
        self._start(self._target())

    def _fetch(self, *references):
        self.git(self.root, 'fetch', '-q', '--no-tags', '--no-write-fetch-head', '--update-shallow', str(self.copies.top), *references)

    def _settings(self):
        """The settings and hooks of the folder, not what an earlier agent made of them. Runs no program that those name."""
        source = Path(self.git(self.copies.top, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip())
        target = self.root / '.git'
        for name in ('config', 'config.worktree', 'hooks', 'info'):
            if (target / name).is_dir():
                shutil.rmtree(target / name)
            else:
                (target / name).unlink(missing_ok=True)
            if (source / name).is_dir():
                shutil.copytree(source / name, target / name)
            elif (source / name).exists():
                shutil.copy2(source / name, target / name)
        # The folder may be a worktree of a repository without files of its own.
        for name in ('config', 'config.worktree'):
            for key in ('core.worktree', 'core.bare') if (target / name).exists() else ():
                self.ask(self.root.parent, 'config', '--file', str(target / name), '--unset-all', key)
        for row in (self.ask(self.root, 'config', '--local', '--get-regexp', r'^remote\..*\.(push)?url$') or '').splitlines():
            key, url = row.split(' ', 1)
            if url.startswith(('./', '../')):
                self.git(self.root, 'config', '--replace-all', key, str((self.copies.top / url).resolve()), '^' + re.escape(url) + '$')
        # Usually not under version control, but the agent has these permissions in the folder.
        local = Path('.claude/settings.local.json')
        if (self.copies.top / local).is_file() and self.ask(self.copies.top, 'check-ignore', '-q', str(local)) is not None:
            (self.root / local).parent.mkdir(exist_ok=True)
            shutil.copy2(self.copies.top / local, self.root / local)

    def _unlock(self):
        """Remove the lock files of a Git command that was killed. No agent is in here, so nothing uses them."""
        for lock in [*(self.root / '.git').glob('*.lock'), *(self.root / '.git' / 'refs').rglob('*.lock')]:
            lock.unlink(missing_ok=True)

    def _exposed(self, target):
        """Files that Git ignores now, but would replace, delete or show to the next agent once this commit is checked out."""
        ignored = [p for p in self.git(self.root, 'ls-files', '-z', '--others', '--ignored', '--exclude-standard').split('\0') if p]
        if not ignored:
            return []
        tracked = set()
        for commit in filter(None, (self.ask(self.root, 'rev-parse', '--verify', '-q', 'HEAD'), target)):
            tracked.update(self.git(self.root, 'ls-tree', '-r', '-z', '--name-only', commit).split('\0'))
        rules = self.directory / 'rules'     # Nothing but the ignore files of that commit, to ask Git about them.
        shutil.rmtree(rules, ignore_errors=True)
        rules.mkdir()
        try:
            of_target = {'GIT_INDEX_FILE': str(self.directory / 'rules-index')}
            self.git(self.root, 'read-tree', target, env=of_target)
            names = [n for n in self.git(self.root, 'ls-files', '-z', env=of_target).split('\0') if n.rsplit('/', 1)[-1] == '.gitignore']
            self.git(self.root, 'checkout-index', '-z', '--stdin', '--prefix=' + str(rules) + '/', env=of_target, given='\0'.join(names))
            still = set(self.git(rules, 'check-ignore', '--no-index', '-z', '--stdin', given='\0'.join(ignored), fine=(0, 1),
                                 env={**of_target, 'GIT_DIR': str(self.root / '.git'), 'GIT_WORK_TREE': str(rules)}).split('\0'))
        finally:
            shutil.rmtree(rules, ignore_errors=True)
            (self.directory / 'rules-index').unlink(missing_ok=True)
        folders = {str(above) for name in tracked for above in Path(name).parents}
        return [p for p in ignored if p not in still or p in folders or not tracked.isdisjoint([p, *map(str, Path(p).parents)])]

    def _keep(self, attempt, target=None):
        """Give everything that this attempt left here, and that is nowhere else, a name in Git. Changes no file.

        target is the commit that will be checked out here next, if one will.
        """
        kept, git, ask = KEPT + _id(attempt) + '/', self.git, self.ask

        def keep(name, commit):
            """Never in place of something else: an earlier try may have been cut off after it cleared a part."""
            for n in itertools.count(1):
                ref = kept + name + ('-' + str(n) if n > 1 else '')
                there = ask(self.root, 'rev-parse', '--verify', '-q', ref)
                if there is None:
                    git(self.root, 'update-ref', ref, commit)
                if there in (None, commit):
                    return
        born = ask(self.root, 'rev-parse', '--verify', '-q', 'HEAD')
        branches = [row.split(' ', 1) for row in git(self.root, 'for-each-ref', '--format=%(objectname) %(refname:lstrip=2)', 'refs/heads').splitlines()]
        for commit, name in [*([(born, 'head')] if born else []), *((c, 'branches/' + b) for c, b in branches)]:
            if git(self.root, 'rev-list', '-n1', commit, '--not', *KNOWN).strip():
                keep(name, commit)
        for commit in git(self.root, 'stash', 'list', '--format=%H').split():
            keep('stash', commit)
        exposed = self._exposed(target) if target else []
        if not exposed and not changes(self.root, git, None if self.number else self.copies.beside):
            return
        index = self.directory / 'index'    # A copy, so that what is staged stays as it is.
        current = Path(git(self.root, 'rev-parse', '--path-format=absolute', '--git-path', 'index').strip())
        if current.exists():
            shutil.copy2(current, index)
        who = {'GIT_INDEX_FILE': str(index), **{'GIT_' + role + '_' + key: value for role in ('AUTHOR', 'COMMITTER')
                                               for key, value in (('NAME', 'Command Center'), ('EMAIL', 'command-center@localhost'))}}
        with contextlib.suppress(GitError):     # It fails for a repository without a commit inside this one. The next lines notice.
            git(self.root, 'add', '-A', '--ignore-errors', env=who)
        if any(p.endswith('/') for p in exposed):
            raise GitError('A repository inside this one could not be put away.')
        if exposed:
            git(self.root, 'update-index', '--add', '--replace', '-z', '--stdin', env=who, given='\0'.join(exposed))
        lost = [row for row in changes(self.root, git, None if self.number else self.copies.beside, env=who)
                if row[1] != ' ' and (self.number or not row.endswith('/'))]    # Your folder is not cleared, so an inner repository stays.
        if lost:
            raise GitError('Not everything could be put away: ' + lost[0][3:])
        tree = git(self.root, 'write-tree', env=who).strip()
        if not born or tree != git(self.root, 'rev-parse', 'HEAD^{tree}').strip():
            keep('changes', git(self.root, 'commit-tree', tree, *(['-p', 'HEAD'] if born else []), '-m',
                                'Uncommitted files of ' + _id(attempt), env=who).strip())
        index.unlink(missing_ok=True)

    def _clear(self):
        for begun in ('rebase', 'cherry-pick', 'revert', 'am'):
            self.ask(self.root, begun, '--quit')
        self.git(self.root, 'reset', '-q', '--hard')
        self.git(self.root, 'stash', 'clear')
        if (self.root / '.git' / 'BISECT_LOG').exists():
            self.git(self.root, 'bisect', 'reset', 'HEAD')

    def _clean(self):
        """Ignored files stay, such as built ones."""
        for _ in range(9):  # Without an ignore file that it removes, it may find more.
            if not self.git(self.root, 'clean', '-nd'):
                return
            self.git(self.root, 'clean', '-fdq')
        raise GitError('Files of an earlier agent could not be removed.')

    def _target(self):
        """The commit that the agent would have found in the folder if it had been free."""
        self._fetch('--prune', '+refs/heads/*:' + SOURCE + 'heads/*', '+refs/tags/*:' + SOURCE + 'tags/*')
        wanted = [self.copies.record(0).get('head'), self.git(self.copies.top, 'rev-parse', 'HEAD').strip(), 'HEAD']
        if (self.request['subject'] or {}).get('stack'):
            wanted.insert(0, str(self.request['subject'].get('revision')))
        return next(found for name in wanted if name and not name.startswith('-')
                      and (found := self.ask(self.root, 'rev-parse', '--verify', '-q', name + '^{commit}')))

    def _start(self, commit):
        self.git(self.root, 'checkout', '-q', '--force', '--detach', commit)
        # An old branch would be taken for the current state of the code host's.
        for name in self.git(self.root, 'for-each-ref', '--format=%(refname)', 'refs/heads').split():
            self.git(self.root, 'update-ref', '-d', name)

    def adapt(self, words):
        """Arguments and rules that name the folder, such as the .git that Codex may write to, for this copy instead."""
        if not self.number:
            return words
        names = '|'.join(map(re.escape, sorted(self.copies.names, key=len, reverse=True)))
        return [re.sub('(?:' + names + r')(?![\w.-])', lambda _: str(self.root), word) for word in words]

    def ending(self):
        """Where the person finds what is only in this copy. None if all of it is pushed, or if it is in the usual folder."""
        if self.number:
            with contextlib.suppress(GitError):
                if set(self.copies.leftovers(self.number)) - set(self.record['before']):
                    return 'What it did not push is in ' + str(self.root) + '.'
        return None


def _id(attempt):
    return attempt.parent.name + '.' + attempt.name
