"""Keep the portable source free of external Python import dependencies."""
import unittest
from tools.check_imports import allowed, check, import_roots


class ImportGuardTests(unittest.TestCase):
    def test_all_source_imports_are_stdlib_or_local(self):
        files, errors = check()
        self.assertGreater(len(files), 10)
        self.assertEqual([], errors)

    def test_guard_recognizes_imports_and_rejects_unknown_dependency(self):
        self.assertEqual({'json', 'pathlib', 'unavailable_fixture_dependency'},
                         import_roots('import json\nfrom pathlib import Path\nimport unavailable_fixture_dependency.tools'))
        self.assertFalse(allowed('unavailable_fixture_dependency'))
        self.assertTrue(allowed('json'))
        self.assertTrue(allowed('center'))
        self.assertEqual({'json'}, import_roots("__import__('json')"))
        with self.assertRaisesRegex(ValueError, 'Computed dynamic import'):
            import_roots('__import__(name)')


if __name__ == '__main__':
    unittest.main()
