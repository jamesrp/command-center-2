#!/usr/bin/env python3
"""Prepare invented projects with stand-in agents on a laptop and on a pretend build box.

The box is this machine reached through commands, as a real one would be
through a start script and a check script. Real processes, invented work.
"""
import needs_python  # noqa: F401  Must come first.
import argparse
import json
import sys
from pathlib import Path
from runs_adapter import MailboxWorker, fake_command
from tools.prepare_inbox import prepare

ROOT = Path(__file__).resolve().parent


def configure(directory):
    """Create the demo in a new directory and return its configuration file."""
    path = Path(prepare(directory))
    config = json.loads(path.read_text())
    config.pop('as_of', None)  # Real processes need the real time.
    box = [sys.executable, '-E', '-S', '-B', str(ROOT / 'runs_demo.py'), 'box', str(path.parent / 'pretend-box')]
    config['runs'] = dict(workers=[
        dict(name='laptop', where='Laptop', fake=True),
        dict(name='laptop-sessions', where='Laptop', sessions='local'),
        dict(name='box', where='Build box (pretend)', commands={k: [*box, k] for k in ('start', 'check', 'list')})])
    path.write_text(json.dumps(config, indent=2) + '\n')
    return path


def box(root, command):
    """The pretend box's commands. Creating a file called "down" beside them makes the box unreachable."""
    if (root / 'down').exists():
        raise SystemExit('The box did not answer')
    worker, asked = MailboxWorker(root, command=fake_command(), heartbeat_seconds=2), json.load(sys.stdin)
    if command == 'start':
        worker.launch(asked)
        return {}
    if command == 'list':
        found = root / 'sessions.json'
        return json.loads(found.read_text()) if found.exists() else []
    return worker.poll(asked['attempt'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    commands.add_parser('prepare', help='Create the demo in a new directory').add_argument('directory', type=Path)
    pretend = commands.add_parser('box', help='Used by the demo itself')
    pretend.add_argument('root', type=Path)
    pretend.add_argument('command', choices=('start', 'check', 'list'))
    args = parser.parse_args()
    if args.mode == 'box':
        args.root.mkdir(parents=True, exist_ok=True)
        print(json.dumps(box(args.root, args.command)))
    else:
        path = configure(args.directory)
        print('Prepared. Now run: python3 -E -S -B dashboard.py --inbox ' + str(path))
        print('Then open the Agents page.')


if __name__ == '__main__':
    main()
