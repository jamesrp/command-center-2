"""An old Python is refused in one line, by every command that a person starts."""
import ast
import unittest
from pathlib import Path
from needs_python import problem

ROOT = Path(__file__).resolve().parent
COMMANDS = ('dashboard.py', 'runs.py', 'schedules.py', 'goals.py', 'replay.py', 'runs_demo.py', 'goals_demo.py', 'schedules_demo.py',
            'sources/__init__.py', 'tools/prepare_inbox.py', 'tools/new_project.py', 'tools/time_agent.py')


class NeedsPythonTests(unittest.TestCase):
    def test_the_message_names_the_version_and_what_to_do(self):
        self.assertIsNone(problem((3, 10, 0)))
        self.assertIsNone(problem((4, 0, 0)))
        nothing = problem((3, 9, 6), find=lambda name: None)
        self.assertIn('Python 3.10 or newer, but it was started with 3.9.6. Install', nothing)
        self.assertIn('python3.12 in place of python3', problem((3, 9, 6), find=lambda name: name in ('python3.10', 'python3.12')))
        self.assertNotIn('\n', nothing)

    def test_it_comes_before_every_other_local_import(self):
        for name in COMMANDS:
            with self.subTest(name):
                roots = []
                for node in ast.parse((ROOT / name).read_text(), feature_version=(3, 9)).body:
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        roots += [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module.split('.')[0]]
                local = [r for r in roots if (ROOT / (r + '.py')).exists() or (ROOT / r / '__init__.py').exists()]
                self.assertEqual('needs_python', local[0])


if __name__ == '__main__':
    unittest.main()
