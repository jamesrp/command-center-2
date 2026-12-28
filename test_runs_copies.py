"""Working copies for agents that can write, with real Git repositories."""
import contextlib
import fcntl
import os
import subprocess
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
import runs_copies
from runs_adapter import AgentWorker
from runs_copies import KEEP, Busy, Copies, git
from runs_mailbox import Mailbox, write_json


class CopyTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root, self.boxes = Path(root.name).resolve(), []
        self.host, self.folder = self.root / 'host.git', self.root / 'work' / 'atlas'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.host)], check=True)
        self.folder.mkdir(parents=True)
        self.git('init', '-q', '-b', 'main')
        for key, value in (('user.name', 'Mira'), ('user.email', 'mira@example.test'), ('core.editor', 'true')):
            self.git('config', key, value)
        self.git('remote', 'add', 'origin', str(self.host))
        self.write(self.folder, 'stars.txt', 'Vega\n')
        self.write(self.folder, '.gitignore', 'built\n')
        self.commit(self.folder, 'Stars')
        self.git('push', '-q', '-u', 'origin', 'main')
        self.git('switch', '-q', '-c', 'moons')
        self.write(self.folder, 'moons.txt', 'Io\n')
        self.commit(self.folder, 'Moons')
        self.git('push', '-q', '-u', 'origin', 'moons')
        self.git('switch', '-q', 'main')

    def git(self, *arguments, at=None):
        return git(at or self.folder, *arguments).strip()

    @staticmethod
    def write(folder, name, text):
        (folder / name).write_text(text)

    def commit(self, folder, message):
        self.git('add', '-A', at=folder)
        self.git('commit', '-q', '-m', message, at=folder)

    def begin(self, attempt, session=None, folder=None, **subject):
        """An attempt that has its copy. It lives until its box is closed."""
        run, number = attempt.rsplit('.', 1)
        directory = self.root / 'runs' / run / number
        directory.mkdir(parents=True, exist_ok=True)
        write_json(directory / 'request.json', dict(attempt=attempt, run=run, goal='Draw ' + run, subject=dict(project='p', **subject),
                                                    resume_session=session))
        box = Mailbox(directory)
        self.assertTrue(box.begin(session))
        self.addCleanup(box.close)
        self.boxes.append(box)
        copy = self.copies(folder).take(directory, box.request, session)
        copy.prepare()
        return copy, box

    def copies(self, folder=None):
        return Copies(self.root / 'runs', folder or self.folder)

    def test_the_first_agent_gets_the_folder_as_it_is(self):
        self.write(self.folder, 'notes.txt', 'mine')
        copy, box = self.begin('a.1')
        self.assertEqual((0, self.folder, None), (copy.number, copy.folder, copy.note))
        box.finish('succeeded', 'Done')
        self.assertIsNone(copy.ending())
        self.assertEqual(0, self.begin('b.1')[0].number)    # What it finished there is what the next goes on from.
        self.assertEqual('mine', (self.folder / 'notes.txt').read_text())

    def test_a_second_agent_gets_a_clone_that_works_with_the_same_host(self):
        self.begin('a.1')
        self.git('switch', '-q', 'moons')   # The first agent does what agents do.
        copy, box = self.begin('b.1')
        self.assertNotEqual(self.folder, copy.folder)
        self.assertIn(str(copy.folder), copy.note)
        self.assertEqual(self.git('rev-parse', 'main'), self.git('rev-parse', 'HEAD', at=copy.folder))     # As it was before the first.
        self.assertFalse((copy.folder / 'moons.txt').exists())
        self.assertEqual(str(self.host), self.git('remote', 'get-url', 'origin', at=copy.folder))
        self.assertEqual('true', self.git('config', 'core.editor', at=copy.folder))
        self.git('switch', '-q', 'moons', at=copy.folder)   # Also open in the folder. A linked worktree would refuse.
        self.write(copy.folder, 'moons.txt', 'Io\nEuropa\n')
        self.commit(copy.folder, 'Europa')
        self.assertIn('What it did not push is in ' + str(copy.folder), copy.ending())
        self.git('push', '-q', 'origin', 'moons', at=copy.folder)
        self.assertIsNone(copy.ending())
        self.assertEqual('Io\n', (self.folder / 'moons.txt').read_text())
        self.assertNotEqual(copy.folder, self.begin('c.1')[0].folder)

    def test_a_copy_is_used_again_with_what_was_built_and_without_old_branches(self):
        self.begin('a.1')
        copy, box = self.begin('b.1')
        self.git('switch', '-q', 'moons', at=copy.folder)
        self.git('config', 'core.editor', 'false', at=copy.folder)
        self.write(copy.folder, 'built', 'slow to make')
        box.finish('succeeded', 'Done')
        again, _ = self.begin('c.1')
        self.assertEqual(copy.folder, again.folder)
        self.assertEqual('slow to make', (again.folder / 'built').read_text())
        self.assertEqual('', self.git('for-each-ref', 'refs/heads', at=again.folder))
        self.assertEqual('true', self.git('config', 'core.editor', at=again.folder))
        self.assertFalse((again.folder / 'moons.txt').exists())

    def test_nobody_gets_a_folder_with_unfinished_work_but_the_same_run(self):
        copy, box = self.begin('a.1')
        self.write(self.folder, 'stars.txt', 'half')
        box.close()     # It crashed.
        other, theirs = self.begin('b.1')
        self.assertEqual(1, other.number)
        self.write(other.folder, 'stars.txt', 'half too')
        theirs.finish('stopped', 'Half done')
        self.assertEqual(2, self.begin('c.1')[0].number)
        for attempt, session, number in (('a.2', None, 0), ('b.2', 'S', 1)):
            again, _ = self.begin(attempt, session)
            self.assertEqual(number, again.number)
            self.assertIn('half', (again.folder / 'stars.txt').read_text())

    def test_unpushed_commits_count_as_unfinished(self):
        _, box = self.begin('a.1')
        self.git('switch', '-q', '--detach')
        self.write(self.folder, 'stars.txt', 'Deneb\n')
        self.commit(self.folder, 'Deneb')
        box.finish('failed', 'No')
        self.assertEqual(1, self.begin('b.1')[0].number)
        self.git('push', '-q', 'origin', 'HEAD:refs/heads/deneb')
        self.git('fetch', '-q')
        self.assertEqual(0, self.begin('c.1')[0].number)

    def test_with_many_copies_the_oldest_unfinished_work_is_put_away_and_can_be_brought_back(self):
        self.begin('a.1')
        made = []
        for n in range(1, KEEP + 1):
            copy, box = self.begin('r%d.1' % n)
            self.git('switch', '-q', 'moons', at=copy.folder)
            self.write(copy.folder, 'moons.txt', 'commit %d\n' % n)
            self.commit(copy.folder, 'Unpushed')
            self.write(copy.folder, 'new.txt', 'loose %d' % n)
            (copy.folder / '.git' / 'index.lock').touch()   # As a killed Git leaves it.
            box.close()
            made.append(copy.folder)
        copy, box = self.begin('b.1')
        self.assertEqual(made[0], copy.folder)
        self.assertEqual(('', False), (self.git('status', '--porcelain', at=copy.folder), (copy.folder / 'moons.txt').exists()))
        with self.assertRaisesRegex(Busy, 'Waits until “Draw b” ends'):
            self.begin('r1.2', 'S')
        box.finish('succeeded', 'Done')
        back, _ = self.begin('r1.3', 'S')
        self.assertEqual(made[0], back.folder)
        self.assertIn('refs/command-center/r1.1/changes', back.note)
        self.git('checkout', '-q', 'refs/command-center/r1.1/changes', at=back.folder)
        self.assertEqual(('commit 1\n', 'loose 1'), tuple((back.folder / n).read_text() for n in ('moons.txt', 'new.txt')))
        self.assertEqual(self.git('rev-parse', 'HEAD~1', at=back.folder),
                         self.git('rev-parse', 'refs/command-center/r1.1/branches/moons', at=back.folder))

    def test_a_copy_that_was_never_finished_is_made_again(self):
        self.begin('a.1')
        copy, box = self.begin('b.1')
        write_json(copy.root.parent.with_name('1.json'), {k: v for k, v in copy.record.items() if k != 'ready'})
        self.write(copy.folder, 'stars.txt', 'torn')
        box.close()
        again, _ = self.begin('c.1')
        self.assertEqual((1, 'Vega\n'), (again.number, (again.folder / 'stars.txt').read_text()))

    def test_a_damaged_copy_is_set_aside(self):
        self.begin('a.1')
        with unittest.mock.patch.object(runs_copies, 'KEEP', 1):
            copy, box = self.begin('b.1')
            self.write(copy.folder, 'stars.txt', 'half')
            (copy.folder / '.git' / 'HEAD').write_text('torn')
            box.close()
            again, _ = self.begin('c.1')
        self.assertEqual((copy.folder, 'Vega\n'), (again.folder, (again.folder / 'stars.txt').read_text()))
        kept, = copy.root.parent.parent.glob('damaged-b.1-*')
        self.assertEqual('half', (kept / copy.root.name / 'stars.txt').read_text())

    def test_a_folder_without_git_is_waited_for(self):
        plain = self.root / 'plain'
        plain.mkdir()
        _, box = self.begin('a.1', folder=plain)
        with self.assertRaisesRegex(Busy, 'Draw a'):
            self.begin('b.1', folder=plain)
        box.close()
        self.assertEqual(plain, self.begin('b.2', folder=plain)[0].folder)

    def test_a_part_of_a_repository_and_paths_in_the_settings(self):
        (self.folder / 'maps').mkdir()
        self.write(self.folder / 'maps', 'north.txt', 'N')
        self.commit(self.folder, 'Maps')
        link = self.root / 'link'
        link.symlink_to(self.root / 'work')
        self.begin('a.1')
        copy, _ = self.begin('b.1', folder=link / 'atlas' / 'maps')     # The same repository, so the same copies.
        self.assertEqual((1, 'maps', True), (copy.number, copy.folder.name, (copy.folder / 'north.txt').exists()))
        new = str(copy.root)
        self.assertEqual([new + '/.git"]', new, str(self.folder) + '-2', new + '/maps'], copy.adapt(
            [str(self.folder) + '/.git"]', str(link / 'atlas'), str(self.folder) + '-2', str(link / 'atlas' / 'maps')]))

    def test_a_clone_is_made_while_git_tidies_up_the_folder(self):
        def torn(folder, *arguments, **more):
            if '--local' in arguments and arguments[0] == 'clone':
                (Path(arguments[-1]) / 'part').mkdir(parents=True)
                raise runs_copies.GitError('failed to create link')
            return git(folder, *arguments, **more)
        self.begin('a.1')
        with unittest.mock.patch.object(runs_copies, 'git', torn):
            copy, _ = self.begin('b.1')
        self.assertEqual('Vega\n', (copy.folder / 'stars.txt').read_text())

    def crowd(self):
        """One agent is in the folder, and b.1 is in the first clone."""
        self.begin('a.1')
        return self.begin('b.1')

    def test_nothing_that_git_status_may_hide_is_lost(self):
        self.git('config', 'status.showUntrackedFiles', 'no')
        copy, box = self.crowd()
        self.write(copy.folder, 'new.txt', 'mine')
        self.assertIn('did not push', copy.ending())
        box.close()
        self.assertEqual(2, self.begin('c.1')[0].number)
        self.assertEqual('mine', (copy.folder / 'new.txt').read_text())

    def test_a_stash_a_tag_and_commits_without_a_remote_are_unfinished_work(self):
        def stash(folder):
            self.write(folder, 'stars.txt', 'x')
            self.git('stash', '-q', at=folder)

        def tag(folder):
            self.git('switch', '-q', '-c', 'try', at=folder)
            self.write(folder, 'stars.txt', 'y')
            self.commit(folder, 'Try')
            self.git('tag', 'backup', at=folder)
        self.begin('a.1')
        for n, work in enumerate((stash, tag, tag), 1):
            if n == 3:
                self.git('remote', 'remove', 'origin')
            copy, box = self.begin('r%d.1' % n)
            work(copy.folder)
            self.assertIn(str(copy.root), copy.ending())
            box.finish('succeeded', 'Done')
            self.assertEqual(n, copy.number)
        with unittest.mock.patch.object(runs_copies, 'KEEP', 1):
            self.begin('c.1')[1].close()
            self.begin('d.1')
        kept = self.git('for-each-ref', '--format=%(refname)', 'refs/command-center', at=self.copies().folder(1))
        self.assertEqual('refs/command-center/r1.1/stash', kept)
        self.assertEqual('', self.git('stash', 'list', at=self.copies().folder(1)))

    def test_more_work_on_a_file_that_was_already_changed_is_noticed(self):
        self.write(self.folder, 'stars.txt', 'mine')
        _, box = self.begin('a.1')
        self.write(self.folder, 'stars.txt', 'mine and half')
        box.close()
        self.assertEqual(1, self.begin('b.1')[0].number)

    def test_a_resumed_run_hears_of_the_work_that_another_left_in_the_folder(self):
        _, box = self.begin('a.1')
        box.finish('stopped', 'Later')
        _, box = self.begin('b.1')
        self.write(self.folder, 'stars.txt', 'half of b')
        box.close()
        copy, box = self.begin('a.2', 'S')
        self.assertEqual(0, copy.number)
        self.assertIn('refs/command-center/b.1/', copy.note)
        self.assertEqual('half of b', (self.folder / 'stars.txt').read_text())
        self.write(self.folder, 'stars.txt', 'a')
        box.finish('succeeded', 'Done')
        self.assertIn('refs/command-center/b.1/changes', self.begin('b.2', 'S')[0].note)
        self.assertEqual('half of b', self.git('show', 'refs/command-center/b.1/changes:stars.txt'))

    def test_a_preparation_that_is_cut_off_anywhere_loses_nothing_and_no_owner(self):
        class Cut(Exception):
            pass
        real, first, step = git, self.begin('a.1'), 0
        while True:
            step += 1
            copy, box = self.begin('w%d.1' % step)
            self.git('switch', '-q', '-C', 'try', at=copy.folder)
            self.write(copy.folder, 'stars.txt', 'commit')
            self.commit(copy.folder, 'Try')
            self.write(copy.folder, 'new.txt', 'loose')
            box.close()
            left, done = step, []

            def cut(*arguments, **more):
                nonlocal left
                if arguments[1] in ('update-ref', 'reset', 'clean', 'checkout') or arguments[1:3] == ('stash', 'clear'):
                    left -= 1
                    if not left:
                        raise Cut
                done.append(arguments)
                return real(*arguments, **more)
            with unittest.mock.patch.object(runs_copies, 'KEEP', 1):
                with unittest.mock.patch.object(runs_copies, 'git', cut), contextlib.suppress(Cut):
                    self.begin('x%d.1' % step)
                for box in list(self.boxes):
                    if box is not first[1]:
                        box.close()
                back, box = self.begin('w%d.2' % step, 'S')
            kept = 'refs/command-center/w%d.1/' % step
            self.assertIn(kept + 'changes', back.note)
            self.assertEqual(('commit', 'loose'), tuple(self.git('show', kept + name, at=back.folder) for name in ('branches/try:stars.txt', 'changes:new.txt')))
            box.close()
            if left > 0:
                break
        self.assertGreater(step, 5)

    def test_a_git_that_hangs_can_be_stopped_and_does_not_block_the_others(self):
        class Stop(Exception):
            pass

        def tick():
            raise Stop
        self.begin('a.1')
        directory = self.root / 'runs' / 'b' / '1'
        directory.mkdir(parents=True)
        self.git('config', 'alias.hang', '!sleep 30')
        began = time.monotonic()
        with self.assertRaises(Stop):
            git(self.folder, 'hang', tick=tick)
        self.assertLess(time.monotonic() - began, 10)
        with (self.copies().place / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(Stop):
                Copies(self.root / 'runs', self.folder, tick).take(directory, dict(run='b'), None)

    def test_files_that_only_the_agents_own_rules_ignored_are_put_away(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                run = 'c' if committed else 'b'
                if not committed:
                    self.begin('a.1')
                with unittest.mock.patch.object(runs_copies, 'KEEP', 1):
                    copy, box = self.begin(run + '.1')
                    built = (copy.folder / '.gitignore').read_text()
                    self.write(copy.folder, '.gitignore', built + 'secret.env\nresults\nmoons.txt\n')
                    if committed:
                        self.commit(copy.folder, 'Ignore more')
                    (copy.folder / 'results' / 'deep').mkdir(parents=True)
                    self.write(copy.folder / 'results' / 'deep', '.gitignore', 'more')
                    for name in ('secret.env', 'results/data [1]', 'results/deep/more', built.split()[0]):
                        self.write(copy.folder, name, 'hours')
                    box.close()
                    again, box = self.begin(run + 'x.1')
                    box.close()
                self.assertEqual(copy.folder, again.folder)
                self.assertEqual('', self.git('status', '--porcelain', '--untracked-files=all', at=again.folder))
                self.assertFalse((again.folder / 'results').exists() or (again.folder / 'secret.env').exists())
                self.assertTrue((again.folder / built.split()[0]).exists())
                for name in ('secret.env', 'results/data [1]', 'results/deep/more'):
                    self.assertEqual('hours', self.git('show', 'refs/command-center/' + run + '.1/changes:' + name, at=again.folder))
                self.assertEqual([], list(copy.root.parent.parent.glob('damaged*')))

    def test_an_ignored_file_is_put_away_if_the_next_commit_has_one_of_that_name(self):
        copy, box = self.crowd()
        self.write(copy.folder, '.gitignore', 'stars.txt\n')
        self.git('rm', '-q', '--cached', 'stars.txt', at=copy.folder)
        self.commit(copy.folder, 'Keep the stars out')
        self.write(copy.folder, 'stars.txt', 'my own')
        box.close()
        with unittest.mock.patch.object(runs_copies, 'KEEP', 1):
            again, _ = self.begin('c.1')
        self.assertEqual('Vega\n', (again.folder / 'stars.txt').read_text())
        self.assertEqual('my own', self.git('show', 'refs/command-center/b.1/changes:stars.txt', at=again.folder))

    def test_a_clone_starts_from_where_the_folder_was(self):
        self.begin('a.1')
        before = self.git('rev-parse', 'HEAD')
        self.write(self.folder, 'stars.txt', 'x')
        self.commit(self.folder, 'By the first agent')
        self.assertEqual(before, self.git('rev-parse', 'HEAD', at=self.begin('b.1')[0].folder))

    def test_a_worktree_of_a_bare_repository(self):
        tree = self.root / 'tree'
        self.git('worktree', 'add', '-q', str(tree), 'main', at=self.host)
        self.begin('a.1', folder=tree)
        copy, _ = self.begin('b.1', folder=tree)
        self.assertEqual('', self.git('status', '--porcelain', at=copy.folder))

    def test_a_repository_inside_has_the_whole_copy_set_aside(self):
        copy, box = self.crowd()
        self.git('switch', '-q', '--orphan', 'fresh', at=copy.folder)
        self.write(copy.folder, 'new.txt', 'mine')
        (copy.folder / 'inner').mkdir()
        self.git('init', '-q', at=copy.folder / 'inner')
        self.write(copy.folder / 'inner', 'deep.txt', 'deep')
        box.close()
        with unittest.mock.patch.object(runs_copies, 'KEEP', 1):
            self.assertEqual(copy.folder, self.begin('c.1')[0].folder)
        aside, = copy.root.parent.parent.glob('damaged-b.1-*')
        self.assertEqual(('mine', 'deep'), tuple((aside / 'atlas' / n).read_text() for n in ('new.txt', 'inner/deep.txt')))
        self.assertFalse((copy.folder / 'inner').exists())

    def test_the_files_of_an_unborn_branch_are_put_away(self):
        copy, box = self.crowd()
        self.git('switch', '-q', '--orphan', 'fresh', at=copy.folder)
        self.write(copy.folder, 'new.txt', 'mine')
        box.close()
        with unittest.mock.patch.object(runs_copies, 'KEEP', 1):
            self.assertEqual(copy.folder, self.begin('c.1')[0].folder)
        self.assertEqual('mine', self.git('show', 'refs/command-center/b.1/changes:new.txt', at=copy.folder))
        self.assertEqual([], list(copy.root.parent.parent.glob('damaged*')))

    def test_a_link_to_a_part_of_a_repository_does_not_change_other_paths(self):
        (self.folder / 'maps').mkdir()
        self.write(self.folder / 'maps', 'north.txt', 'N')
        self.commit(self.folder, 'Maps')
        (self.root / 'maps').symlink_to(self.folder / 'maps')
        with unittest.mock.patch.dict(os.environ, HOME=str(self.root)):
            self.assertEqual({str(self.folder), '~/work/atlas'}, self.copies(self.root / 'maps').names)

    def test_a_stack_revision_is_checked_out(self):
        self.begin('a.1')
        revision = self.git('rev-parse', 'moons')
        copy, _ = self.begin('b.1', stack='code', revision=revision)
        self.assertEqual(revision, self.git('rev-parse', 'HEAD', at=copy.folder))

    def test_goals_wait_only_where_no_clone_can_be_made(self):
        plain = self.root / 'plain'
        plain.mkdir()
        settings = dict(provider='codex', access='edit', projects=dict(atlas=str(self.folder), notes=str(plain)))
        worker = AgentWorker(self.root / 'runs', 'laptop', 'Laptop', settings)
        self.assertEqual([None, str(plain), None], [worker.shared_folder(p) for p in ('atlas', 'notes', 'gone')])
        self.write(self.folder, '.gitmodules', '')
        self.assertEqual(str(self.folder), worker.shared_folder('atlas'))
        self.assertIsNone(AgentWorker(self.root / 'runs', 'reader', 'Laptop', dict(settings, access='read')).shared_folder('notes'))

    def test_without_a_remote_only_uncommitted_files_count(self):
        self.git('remote', 'remove', 'origin')
        self.assertEqual([], self.copies().leftovers(0))
        self.write(self.folder, 'stars.txt', 'x')
        self.assertTrue(self.copies().leftovers(0))


if __name__ == '__main__':
    unittest.main()
