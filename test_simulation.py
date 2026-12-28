"""A short run of the simulator. docs/SIMULATION.md says how to do the long one.

Each story runs in a process of its own, because the simulator replaces the clock and the threads of the app.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# One quick story of each kind, chosen so that agents, answers, kills and two copies of the app take part.
STORIES = ('smooth:7 failed_merges:6 fixes_alone:6 reviews:7 questions:6 briefs:12 orders:8 dead_boxes:7 kills:14 disorder:3 everything:4 '
           'by_hand:2 beside:1 lists:4').split()
# A change to the app can change what happens in a story, so several get the chance to notice what is broken here.
BROKEN = """
from simulation import run
run.prepare(run.HERE)
%s
for seed in range(1, 21):
    row, lines = run.tell(%r, seed)
    if any(f['kind'] == %r for f in row['found']):
        print('noticed')
        break
"""


def python(*args, **env):
    return subprocess.run([sys.executable, '-S', '-B', *args], cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=600,
                          env=dict(os.environ, PYTHONHASHSEED='0', PYTHONIOENCODING='utf-8', **env))


class SimulationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)

    def test_nothing_gets_stuck_lost_or_doubled(self):
        done = python('-m', 'simulation.run', *STORIES, '--out', str(self.out))
        self.assertEqual(0, done.returncode, 'Replay with: python3 -B -m simulation.run KIND:SEED -v\n' + done.stdout + done.stderr)
        rows = [json.loads(x) for x in (self.out / 'results.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(sorted(STORIES), sorted('%s:%d' % (r['kind'], r['seed']) for r in rows))
        # Otherwise nothing was tested.
        self.assertGreater(sum(r['agents'] for r in rows), 20)
        self.assertGreater(sum(r['kills'] for r in rows), 0)
        for name in ('answers arrived', 'decisions answered', 'merges under a goal', 'failed merges under a goal', 'briefs', 'merge orders compared',
                     'ok: a daily brief did not start', 'ok: an accepted stop did not reach the agent'):
            self.assertGreater(sum(r['stats'].get(name, 0) for r in rows), 0, name)

    def test_a_story_is_the_same_each_time(self):
        def lines(**env):
            done = python('-m', 'simulation.run', 'kills:14', '-v', '--out', str(self.out), **env)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            return re.sub(r' in [\d.]+ s,', '', done.stdout)
        self.assertEqual(lines(), lines(SIMULATION_PLAIN='1'))      # Remembered reads are only faster.

    def assert_noticed(self, finding, kind, change):
        done = python('-c', BROKEN % (change, kind, finding))
        self.assertEqual((0, 'noticed'), (done.returncode, done.stdout.strip()), done.stderr)

    def test_it_notices_a_goal_that_misses_a_merge(self):
        self.assert_noticed('a goal did not notice a merge', 'smooth', 'import goals; goals.Goals._ask_for_news = lambda *_: None')

    def test_it_notices_lists_that_go_wrong(self):
        self.assert_noticed('two agents on stacked branches', 'lists', 'import goals; goals._World._anywhere = lambda *_: set()')
        self.assert_noticed('a step begins before the ones above it are done', 'lists',
                            'import goals_steps; goals_steps.settled = lambda state, n: "done" if goals_steps.tries(state, n) else None')

    def test_it_notices_an_answer_that_does_not_reach_the_agent(self):
        self.assert_noticed('an agent still waits on a question the person has answered', 'questions',
                            'import actions; actions.Actions._pass_on = actions.Actions._tell = lambda *_: True')


if __name__ == '__main__':
    unittest.main()
