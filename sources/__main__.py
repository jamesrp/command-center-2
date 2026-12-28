"""Read the configured sources once, or prepare the demo.

  python3 -E -S -B -m sources refresh --inbox CONFIG   for a scheduled job; exits 1 if anything could not be read
  python3 -E -S -B -m sources demo --output FOLDER     a new folder with invented projects and recordings
"""
import argparse
import json
import shutil
import sys
from pathlib import Path
import dashboard
from sources import Sources
from sources.errors import SourceError
from tools.prepare_inbox import prepare

EXAMPLES = Path(__file__).resolve().parents[1] / 'examples' / 'sources'


def demo(output):
    path = prepare(output)
    config = json.loads(path.read_text())
    config.update(json.loads((EXAMPLES / 'config.json').read_text()))
    shutil.copytree(EXAMPLES / 'github', path.parent / 'github')
    path.write_text(json.dumps(config, indent=2) + '\n')
    return path


def refresh(config, as_of=None):
    """Returns True if every source was read in full."""
    app = dashboard.build_app(None, inbox_config=config, as_of=as_of)
    try:
        return _refresh_all(app)
    finally:
        app.close()


def _refresh_all(app):
    sources = Sources(app)
    if not sources.sources:
        raise ValueError('This configuration has no sources section')
    problem = app.store.check()
    if problem:
        raise ValueError(problem)
    complete = True
    for name in sources.sources:
        try:
            result = sources.refresh(name)
        except SourceError as error:
            result = dict(source=name, counts=None, problems=[str(error)])
        complete = complete and not result['problems']
        print(json.dumps(result), flush=True)
    return complete


def main():
    parser = argparse.ArgumentParser(prog='python3 -m sources', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    one = commands.add_parser('refresh')
    one.add_argument('--inbox', type=Path, required=True)
    one.add_argument('--as-of', help='Replay at this fixed ISO time')
    commands.add_parser('demo').add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'demo':
            print(demo(args.output))
        elif not refresh(args.inbox, args.as_of):
            sys.exit(1)
    except (ValueError, OSError) as error:
        raise SystemExit('Cannot continue: ' + str(error)) from error


if __name__ == '__main__':
    main()
