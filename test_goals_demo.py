"""The whole path on a real Git repository: a merge that fails, a real agent process, real pushes."""
import contextlib
import io
import shutil
import tempfile
import time
import unittest
from pathlib import Path
import goals_demo as demo
from dashboard import build_app


@unittest.skipUnless(shutil.which('git'), 'git is needed')
class DemoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with contextlib.redirect_stdout(io.StringIO()):
            self.config = demo.make(Path(tmp.name) / 'demo', size=3)
        self.app = build_app(None, inbox_config=self.config)
        self.addCleanup(self.app.close)
        demo.approve(self.host(), '41')

    def host(self):
        return demo.Host(self.config.parent / 'pretend-host')

    def until(self, wanted, seconds=60):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.app.goals.tick()
            goal = self.app.goals.view()['goals'][0]
            if wanted(goal):
                return goal
            time.sleep(0.1)
        self.fail('Still ' + goal['status'] + ': ' + goal['detail'] + ' ' + str(goal['history']))

    def test_a_break_found_only_by_merging_is_repaired_and_carried_up(self):
        goal = self.app.goals.create(dict(request_id='demo', project='field-guide', title='Land the offline guide', stack='main'))
        self.until(lambda g: len(g['pull_requests']) == 3)
        demo.move_main(self.host())
        before = {n: self.host().head('part-' + n) for n in ('41', '42', '43')}
        self.assertIn('trails', self.host().merge('41'))
        self.app.goals.act(goal['id'], 'check_now', {})
        goal = self.until(lambda g: len(g['history']) == 2 and g['history'][0]['outcome'])
        self.assertEqual([('restack', 'worked'), ('fix_merge', 'worked')], [(s['action'], s['outcome']) for s in goal['history']])
        self.assertTrue(all(self.host().head('part-' + n) != head for n, head in before.items()))
        self.assertIsNone(self.host().merge('41'))
        self.app.goals.act(goal['id'], 'check_now', {})
        self.until(lambda g: g['status'] == 'waiting')
        for number in ('42', '43'):
            self.assertIsNone(self.host().merge(number))
        self.app.goals.act(goal['id'], 'check_now', {})
        self.until(lambda g: g['status'] == 'done')

    def test_a_list_of_steps_is_built_on_pushed_work_alone(self):
        self.app.goals.create(dict(request_id='build', project='field-guide', title='Offline pages', tasks=['Read a file', 'Show it', 'Say when it is old']))
        goal = self.until(lambda g: g['status'] == 'done')
        self.assertEqual(['done'] * 3, [t['state'] for t in goal['tasks']])
        host = self.host()
        self.assertEqual([('main', True), ('step-1', True), ('step-2', True)], [(host.state['pulls'][n]['base'], host.state['pulls'][n]['draft']) for n in ('44', '45', '46')])
        self.assertIsNone(host.checks(host.head('step-3')))
        with demo.checkout(host.root, 'step-3') as work:
            self.assertEqual(3, len(list(work.glob('part_step_*.py'))))


if __name__ == '__main__':
    unittest.main()
