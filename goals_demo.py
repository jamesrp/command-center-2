#!/usr/bin/env python3
"""Try goals on a real Git repository with an invented project, a pretend code host and stand-in agents.

  prepare DIR          make the project, its stack of pull requests and a configuration file
  approve DIR N        approve pull request N, as a reviewer would
  move-main DIR        land a colleague's change that nobody notices breaks the stack
  merge DIR N          try to merge pull request N, as a merge button would
  comment DIR N        ask for changes on pull request N

Branches, builds, rebases and pushes are real. Nothing leaves the directory.
"""
import needs_python  # noqa: F401  Must come first.
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
import contracts
from clock import SystemClock, format_time
from runs_mailbox import Mailbox, write_json
from tools.prepare_inbox import prepare

ROOT = Path(__file__).resolve().parent
PYTHON = [sys.executable, '-E', '-S', '-B']
NAME, REPO, FIRST = 'pretend-host', 'club/field-guide', 41
CHECK = '''import importlib, pathlib, sys
sys.path.insert(0, '.')
for file in sorted(pathlib.Path('.').glob('part_*.py')):
    importlib.import_module(file.stem)
'''


def git(directory, *words, check=True):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_EDITOR='true', **{
        'GIT_' + who + '_' + what: value for who in ('AUTHOR', 'COMMITTER')
        for what, value in (('NAME', 'Robin Fields'), ('EMAIL', 'robin@example.invalid'))})
    done = subprocess.run(['git', *words], cwd=directory, env=env, capture_output=True, text=True)
    if check and done.returncode:
        raise RuntimeError('git ' + ' '.join(words) + ': ' + done.stderr.strip())
    return done.stdout.strip() if check else done


@contextmanager
def checkout(root, ref):
    """A separate working copy of one commit."""
    with tempfile.TemporaryDirectory() as place:
        git(place, 'clone', '-q', str(root / 'origin.git'), 'work')
        work = Path(place) / 'work'
        git(work, 'checkout', '-q', '--detach', ref if re.fullmatch('[0-9a-f]{40}', ref) else 'origin/' + ref)
        yield work


def build(work):
    """The project's own check: does every part still import? Returns None or the error."""
    done = subprocess.run([*PYTHON, 'check.py'], cwd=work, capture_output=True, text=True)
    return None if done.returncode == 0 else done.stderr.strip().splitlines()[-1]


class Host:
    """What a code host knows, in one file beside the repository."""

    def __init__(self, root):
        self.root, self.path = Path(root), Path(root) / 'host.json'
        self.state = json.loads(self.path.read_text()) if self.path.exists() else dict(pulls={}, attempts={}, builds={})

    def save(self):
        write_json(self.path, self.state)

    def head(self, branch):
        return git(self.root / 'origin.git', 'rev-parse', branch)

    def checks(self, commit):
        if commit not in self.state['builds']:
            with checkout(self.root, commit) as work:
                self.state['builds'][commit] = build(work)
            latest = Host(self.root)    # A command may have changed the file during the build, for example by an approval.
            latest.state['builds'][commit] = self.state['builds'][commit]
            latest.save()
        return self.state['builds'][commit]

    def merge(self, number):
        """Merge if the result still builds, and record the attempt either way."""
        pull, origin = self.state['pulls'][number], self.root / 'origin.git'
        head, base, reason, cause = self.head(pull['branch']), self.head('main'), None, None
        began = format_time(SystemClock().now())
        with checkout(self.root, 'main') as work:
            if git(work, 'merge', '-q', '--no-ff', '-m', 'Merge #' + number, head, check=False).returncode:
                reason, cause = 'The branches conflict', 'conflict'
            else:
                reason = build(work)
                cause = reason and 'checks'
            if reason is None:
                git(work, 'push', '-q', 'origin', 'HEAD:main')
        count = int(self.state['attempts'].get(number, dict(attempt='0'))['attempt']) + 1
        self.state['attempts'][number] = dict(
            pull_request=REPO + '#' + number, attempt=str(count), status='failed' if reason else 'merged', cause=cause, reason=reason,
            failing_checks=['build'] if cause == 'checks' else None, head=head, base='main', base_revision=base,
            started_at=began, finished_at=format_time(SystemClock().now()))
        if reason is None:
            pull['state'] = 'merged'
            for other in self.state['pulls'].values():
                if other['base'] == pull['branch']:
                    other['base'] = 'main'
        self.save()
        return reason


class HostSource:
    """A read-only source for the pretend host."""
    name, title, live = NAME, 'Pretend code host', True

    def __init__(self, settings, app):
        self.root = Path(settings['root'])

    def read(self, now, known):
        host, rows, at = Host(self.root), [], format_time(now)
        origin = self.root / 'origin.git'
        for number, pull in host.state['pulls'].items():
            head = host.head(pull['branch'])
            failed, base = host.checks(head), pull['base']
            behind = git(origin, 'rev-list', '--count', head + '..' + base) != '0'
            clean = git(origin, 'merge-tree', '--write-tree', base, head, check=False).returncode == 0
            facts = {k: pull[k] for k in ('title', 'state', 'author', 'base', 'branch', 'reviewers')}
            facts.update(draft=pull.get('draft', False), head=head, checks='failing' if failed else 'passing', failing_checks=['build'] if failed else [],
                         behind_base=behind, mergeable=clean, base_revision=git(origin, 'merge-base', base, head), auto_merge=False)
            rows.append(self._row('pull_request', REPO + '#' + number, facts, at))
        rows += [self._row('merge_attempt', 'merge ' + f['pull_request'], f, at) for f in host.state['attempts'].values()]
        return now, rows, []

    def _row(self, kind, external_id, facts, at):
        o = dict(source=NAME, external_id=external_id, version='unset', kind=kind, facts=facts, observed_at=at,
                 subject=dict(project='field-guide', stack='main'))
        return dict(o, version=contracts.content_version(o))


def register(app, settings):
    """Loaded through the configuration's extensions, as a private adapter is."""
    app.add_adapter('source', NAME, HostSource)


def builder(box, root, number):
    """Does one step of a list: a page of its own on the branch of the step before, pushed and opened as a draft."""
    words, revision = box.request['goal'].partition(': ')[2], box.request['subject']['revision']
    below = re.search(r'The agent of step \d+ said: "Pushed (step-\d+)', box.request['context'])      # Only what was pushed can be used.
    base, branch = below[1] if below else 'main', 'step-' + str(number)
    box.beat('Writing ' + branch)
    with checkout(root, base) as work:
        git(work, 'checkout', '-q', '-b', branch)
        (work / ('part_' + branch.replace('-', '_') + '.py')).write_text(
            ('import part_' + base.replace('-', '_') + '\n' if below else '') + 'PAGE = ' + repr(words) + '\n')
        problem = build(work)
        if problem:
            return box.finish('failed', branch + ' does not build: ' + problem, revision)
        git(work, 'add', '.')
        git(work, 'commit', '-qm', words)
        git(work, 'push', '-q', '--force-with-lease=' + branch + ':', 'origin', branch)
    host = Host(root)
    pull = str(max(map(int, host.state['pulls']), default=FIRST - 1) + 1)
    host.state['pulls'][pull] = dict(title=words, state='open', author='robin-fields', base=base, branch=branch, reviewers=[], draft=True)
    host.save()
    return box.finish('succeeded', 'Pushed ' + branch + ' and opened the draft #' + pull + ' on ' + base + '. It builds.', revision)


def agent(box, root):
    """Follows its instructions literally: update each listed branch, repair the moved import, check, and push with a lease."""
    context = box.request['context']
    box.begin('demo-' + box.request['attempt'])
    step = re.match(r'This is step (\d+) of \d+ of the goal', context)
    if step:
        return builder(box, root, int(step[1]))
    rows = re.findall(r'^- \S+#\d+: branch (\S+), now at commit ([0-9a-f]{40}), base (\S+?),', context, re.M)
    with checkout(root, 'main') as work:
        previous = None     # (the branch beneath, the commit it was at, the commit it is at now)
        for branch, head, base in rows:
            box.beat('Updating ' + branch)
            if box.stop_requested():
                return box.finish('stopped', 'Stopped before ' + branch, box.request['subject']['revision'])
            git(work, 'checkout', '-q', '--detach', head)
            old = previous[1] if previous and previous[0] == base else head + '~' + git(
                work, 'rev-list', '--count', '--first-parent', head, '--', 'part_' + branch[5:] + '.py')
            git(work, 'rebase', '-q', '--onto', previous[2] if previous and previous[0] == base else 'origin/' + base, old)
            if not (work / 'trails.py').exists():
                for file in work.glob('part_*.py'):
                    file.write_text(file.read_text().replace('from trails import', 'from paths import'))
                if git(work, 'status', '--porcelain'):
                    git(work, 'commit', '-qa', '--amend', '--no-edit')
            problem = build(work)
            if problem:
                return box.finish('failed', branch + ' still does not build: ' + problem, box.request['subject']['revision'])
            git(work, 'push', '-q', '--force-with-lease=' + branch + ':' + head, 'origin', 'HEAD:' + branch)
            previous = (branch, head, git(work, 'rev-parse', 'HEAD'))
    return box.finish('succeeded', 'Updated ' + ', '.join(r[0] for r in rows) + '. The module trails is now called paths, so the imports moved. '
                      'Every branch builds.', box.request['subject']['revision'])


def make(directory, size=6):
    """Create the demo in a new directory and return its configuration file."""
    path = Path(prepare(directory))
    root = path.parent / 'pretend-host'
    root.mkdir()
    git(root, 'init', '-q', '--bare', '-b', 'main', 'origin.git')
    host = Host(root)
    with tempfile.TemporaryDirectory() as place:
        git(place, 'clone', '-q', str(root / 'origin.git'), 'work')
        work = Path(place) / 'work'
        (work / 'trails.py').write_text('NAMES = ["North loop", "Pond walk"]\n')
        (work / 'check.py').write_text(CHECK)
        git(work, 'checkout', '-q', '-B', 'main')
        git(work, 'add', '.')
        git(work, 'commit', '-qm', 'Start the field guide')
        git(work, 'push', '-q', 'origin', 'main')
        base = 'main'
        for n in range(FIRST, FIRST + size):
            branch = 'part-' + str(n)
            git(work, 'checkout', '-q', '-b', branch)
            (work / ('part_' + str(n) + '.py')).write_text('from trails import NAMES\nPAGE = NAMES[' + str(n % 2) + ']\n')
            git(work, 'add', '.')
            git(work, 'commit', '-qm', 'Add page ' + str(n))
            git(work, 'push', '-q', 'origin', branch)
            host.state['pulls'][str(n)] = dict(title='Add page ' + str(n) + ' of the offline guide', state='open', author='robin-fields',
                                               base=base, branch=branch, reviewers=[])
            base = branch
    host.save()
    config = json.loads(path.read_text())
    config.pop('as_of', None)
    config.pop('sources', None)
    config['actor_aliases'] = sorted({*config.get('actor_aliases', []), 'robin-fields'})
    config['extensions'] = [dict(path=str(ROOT / 'goals_demo.py'))]
    config['sources'] = {NAME: dict(root=str(root))}
    config['runs'] = dict(workers=[dict(name='laptop', where='Laptop', command=[
        *PYTHON, str(ROOT / 'goals_demo.py'), 'agent', str(root)])], heartbeat_seconds=1)
    path.write_text(json.dumps(config, indent=2) + '\n')
    return path


def approve(host, number):
    host.state['pulls'][number]['reviewers'] = [dict(person='ana', state='approved', revision=host.head('part-' + number),
                                                     at=format_time(SystemClock().now()))]
    host.save()


def comment(host, number):
    host.state['pulls'][number]['reviewers'] = [dict(person='bo', state='changes_requested', revision=host.head('part-' + number),
                                                     at=format_time(SystemClock().now()))]
    host.save()


def move_main(host):
    """A colleague renames a module. It does not touch the stack's files, so there is no conflict to notice."""
    with checkout(host.root, 'main') as work:
        git(work, 'mv', 'trails.py', 'paths.py')
        git(work, 'commit', '-qm', 'Call trails paths')
        git(work, 'push', '-q', 'origin', 'HEAD:main')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('prepare', 'approve', 'move-main', 'merge', 'comment', 'agent'))
    parser.add_argument('directory', type=Path)
    parser.add_argument('extra', nargs='?')
    args = parser.parse_args()
    if args.command == 'agent':
        return agent(Mailbox(args.extra), args.directory)
    if args.command == 'prepare':
        path = make(args.directory)
        print('Prepared. Now run: python3 -E -S -B dashboard.py --inbox ' + str(path))
        print('Then open the Goals page and set a goal for the project field-guide and the stack main.')
        return None
    host = Host(args.directory / 'pretend-host')
    if args.command == 'move-main':
        move_main(host)
    elif args.extra not in host.state['pulls']:
        parser.error('Name one of the pull requests ' + ', '.join(host.state['pulls']))
    elif args.command == 'merge':
        reason = host.merge(args.extra)
        print('The merge failed: ' + reason if reason else 'Merged.')
    else:
        dict(approve=approve, comment=comment)[args.command](host, args.extra)
    return None


if __name__ == '__main__':
    main()
