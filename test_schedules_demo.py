"""The demo with a real agent process: a brief that names facts of this moment and files what it found."""
import shutil
import tempfile
import time
import unittest
from pathlib import Path
import schedules
import schedules_demo as demo
from dashboard import build_app


@unittest.skipUnless(shutil.which('git'), 'git is needed')
class DemoTests(unittest.TestCase):
    def test_a_stand_in_agent_writes_a_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = build_app(None, inbox_config=demo.prepare(Path(tmp) / 'demo'))
            self.addCleanup(app.close)
            made = app.schedules.create(dict(request_id='b', project='field-guide', kind='brief', times=dict(at='08:30', days=['mon'])))
            app.schedules.act(made['id'], 'run_now', dict(request_id='r'))
            end = time.monotonic() + 60
            while time.monotonic() < end and not schedules.project_brief(app, 'field-guide')['brief']:
                app.schedules.tick()
                time.sleep(0.1)
            shown = schedules.project_brief(app, 'field-guide')
            self.assertEqual((2, []), (shown['brief']['asks']['new'], shown['brief']['problems']))
            self.assertIn(shown['brief']['today']['title'], [c['title'] for c in app.actions.cards()])
            self.assertEqual({'you', 'unknown'}, {c['holder']['is'] for c in app.actions.cards() if c['kind'] == 'request'})


if __name__ == '__main__':
    unittest.main()
