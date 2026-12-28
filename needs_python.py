"""Import this before anything else in a file that a person starts. It stops an older Python with one clear line.

It must itself run on old versions. macOS comes with 3.9, which fails further on with an error that explains nothing.
"""
import shutil
import sys

OLDEST = (3, 10)


def problem(version, find=shutil.which):
    """What to tell the person, or None if this version is new enough."""
    if tuple(version[:2]) >= OLDEST:
        return None
    for minor in range(20, OLDEST[1] - 1, -1):
        name = 'python3.' + str(minor)
        if find(name):
            advice = 'You have a newer one: run the same command with ' + name + ' in place of python3.'
            break
    else:
        advice = ('Install a newer one from https://www.python.org/downloads/ or with "brew install python", '
                  'then open a new terminal and run the same command again.')
    return 'This needs Python 3.10 or newer, but it was started with ' + '.'.join(map(str, version[:3])) + '. ' + advice


if problem(sys.version_info):
    raise SystemExit(problem(sys.version_info))
