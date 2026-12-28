"""Static import check: only stdlib or checkout-local roots are permitted.

Run with -E -S -B. This checks source imports, not arbitrary dynamic loading,
transitive third-party code, or operating-system isolation.
"""
import ast
import importlib.util
import sys
import sysconfig
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def import_roots(source):
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split('.')[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == '__import__':
            if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                raise ValueError('Computed dynamic import requires manual dependency review')
            roots.add(node.args[0].value.split('.')[0])
    return roots


def allowed(name):
    if (ROOT / (name + '.py')).is_file() or (ROOT / name / '__init__.py').is_file():
        return True
    if name in sys.builtin_module_names:
        return True
    spec = importlib.util.find_spec(name)
    if spec is None:
        return False
    if spec.origin in {'built-in', 'frozen'}:
        return True
    if not spec.origin:
        return False
    origin = Path(spec.origin).resolve()
    if any(part in {'site-packages', 'dist-packages'} for part in origin.parts):
        return False
    for key in ('stdlib', 'platstdlib'):
        try:
            origin.relative_to(Path(sysconfig.get_path(key)).resolve())
            return True
        except ValueError:
            pass
    return False


def check():
    files = sorted(path for pattern in ('*.py', 'tools/**/*.py', 'sources/**/*.py', 'simulation/**/*.py') for path in ROOT.glob(pattern))
    errors = []
    for path in files:
        for name in sorted(import_roots(path.read_text())):
            if not allowed(name):
                errors.append(str(path.relative_to(ROOT)) + ': ' + name)
    return files, errors


if __name__ == '__main__':
    files, errors = check()
    if errors:
        raise SystemExit('Non-stdlib/local imports:\n' + '\n'.join(errors))
    print('Static import guard passed: ' + str(len(files)) + ' Python files')
