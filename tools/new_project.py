"""Create an empty project of your own and add it to your configuration.

It never changes an existing project. If the configuration does not exist yet,
name yourself with --actor and it is created too.
"""
import argparse
import fcntl
import json
import os
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import needs_python  # noqa: F401  Must come first.
import config as configuration
from center import Center
from scenario import empty_project, validate


def create(config_path, project, title, objective, actor=None, priority='P1', today=None):
    """Returns the folder that holds the project's journal. After a failure, everything is as it was."""
    path = Path(config_path).expanduser().resolve()
    if not configuration.identifier(project) or not project.strip('.'):
        raise ValueError('The project ID may have letters, digits, dots, dashes and underscores')
    scenario = validate(empty_project(project, title, objective, today or date.today().isoformat()))
    if not path.exists() and actor is None:
        raise ValueError('There is no configuration at ' + str(path) + ' yet. Add --actor with your name to create it')
    path.parent.mkdir(parents=True, exist_ok=True)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)  # Two of these at once must not lose each other's project.
        return _add(path, project, scenario, actor, priority)
    finally:
        os.close(folder)


def _add(path, project, scenario, actor, priority):
    exists = path.exists()
    if exists:
        configuration.load(path)  # Refuse a broken configuration before creating anything.
        settings = json.loads(path.read_text())
        if actor is not None and actor != settings['actor']:
            raise ValueError('This configuration already belongs to ' + settings['actor'])
    else:
        settings = dict(version=1, actor=actor, actor_aliases=[], github_base='https://github.com', allowed_link_hosts=['github.com'],
                        signal_file='signals.json', projects=[])
    if any(p['id'] == project for p in settings['projects']):
        raise ValueError('This configuration already has a project called ' + project)
    journal = path.parent / 'projects' / project
    if journal.exists():
        raise ValueError('Refuse existing folder ' + str(journal))
    settings['projects'].append(dict(id=project, priority=priority, journal_dir='projects/' + project, local_operations=True))
    handle, draft = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)  # Readable only by you.
    draft = Path(draft)
    try:
        with os.fdopen(handle, 'w') as f:
            f.write(json.dumps(settings, indent=2, ensure_ascii=False) + '\n')
        if exists:
            shutil.copymode(path, draft)
        configuration.check(settings, path)
        Center(journal, scenario=scenario)
        signals = path.parent / 'signals.json'
        if not exists and not signals.exists():
            signals.write_text('{"version": 1, "signals": []}\n')
        os.replace(draft, path)
    except BaseException:
        shutil.rmtree(journal, ignore_errors=True)  # It did not exist before this call.
        raise
    finally:
        draft.unlink(missing_ok=True)
    return journal


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', help='A short ID, such as field-guide')
    parser.add_argument('--title', required=True)
    parser.add_argument('--objective', required=True, help='What is true when it is done')
    parser.add_argument('--inbox', type=Path, required=True, help='Your configuration file')
    parser.add_argument('--actor', help='Your name, to create the configuration')
    parser.add_argument('--priority', choices=list(configuration.PRIORITIES), default='P1')
    args = parser.parse_args()
    try:
        folder = create(args.inbox, args.project, args.title, args.objective, args.actor, args.priority)
    except (ValueError, OSError) as error:
        raise SystemExit('Not created: ' + str(error)) from error
    print('Created ' + str(folder))
    print('Restart the dashboard with: python3 -E -S -B dashboard.py --inbox ' + str(args.inbox))


if __name__ == '__main__':
    main()
