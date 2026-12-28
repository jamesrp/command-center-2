"""Tell many stories in which scripts use the real app, and report what got stuck, lost, doubled or was wrong.

python3 -B -m simulation.run --seeds 1-40                                   every kind of story, 40 seeds each
python3 -B -m simulation.run kills:3 -v                                      one story again, told while it happens
python3 -B -m simulation.run --show simulation-results                       the summary of an earlier run

docs/SIMULATION.md explains the kinds, the checks and what is not covered.
"""
import argparse
import json
import os
import sys
import tempfile
import time
import traceback
from collections import Counter
from multiprocessing import get_context
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
MEMORY = Path('/dev/shm')       # The app writes its files thousands of times in a story, so a disk in memory helps where there is one.
OUT = None                      # Where the text of a story goes if something was found in it.


def tell(kind, seed, verbose=False):
    """One story, from beginning to end. Returns what happened as plain data, and the story's lines."""
    from . import scenarios, story      # They load the app, so prepare() has to say first where it is.
    began = time.time()
    with tempfile.TemporaryDirectory(prefix='simulation-', dir=MEMORY if MEMORY.is_dir() else None) as directory:
        w = story.Story(seed, scenarios.make(kind, seed), Path(directory) / 'app', verbose)
        try:
            w.run()
        except Exception as error:      # A mistake of the simulator, or something in the app that it does not know yet.
            w.bug('simulator: ' + type(error).__name__, traceback.format_exc()[-1800:])
        finally:
            w.finish()
    pulls = w.host.pulls.values()
    return dict(kind=kind, seed=seed, found=list(w.found.values()), hours=round(w.minutes() / 60, 1), took=round(time.time() - began, 1),
                agents=len(w.agents), kills=w.crashes, races=w.races, stats=dict(w.stats), questions=w.asked_kinds, unknown=w.person.unknown,
                merged=sum(p['state'] == 'merged' for p in pulls), pulls=len(pulls), steps=w.steps), w.lines


def prepare(app, out=None):
    """Load the app from this checkout, or from another one. Changes this process for good."""
    global OUT
    OUT = out
    sys.path[:0] = [str(app), str(HERE)]
    os.environ['TZ'] = 'UTC'    # Schedules follow the computer's own time zone, and a story must not.
    time.tzset()
    from . import world
    world.install()


def tell_one(job):
    row, lines = tell(*job)
    if OUT and row['found']:
        Path(OUT, '%s-%d.txt' % (row['kind'], row['seed'])).write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return row


def line(row):
    return '%s:%d: %.1f hours in %.1f s, %d agents, %d of %d merged. %s' % (
        row['kind'], row['seed'], row['hours'], row['took'], row['agents'], row['merged'], row['pulls'],
        'Found: ' + '; '.join(f['kind'] for f in row['found']) if row['found'] else 'Nothing found.')


def summary(rows):
    """What was found, the most frequent first, with stories that show it, and how often each check had something to check."""
    lines = ['%d stories, %d with findings. %d agents, %d kills of the app, %d moments with two copies of it at work.' % (
        len(rows), sum(bool(r['found']) for r in rows), *(sum(r[k] for r in rows) for k in ('agents', 'kills', 'races')))]
    found = {}
    for r in rows:
        for f in r['found']:
            found.setdefault(f['kind'], []).append((r, f))
    for kind, cases in sorted(found.items(), key=lambda x: -len(x[1])):
        lines += ['', '%d  %s' % (len(cases), kind), '   Replay: ' + ' '.join('%s:%d' % (r['kind'], r['seed']) for r, _ in cases[:6]),
                  '   ' + cases[0][1]['detail'][:600].replace('\n', '\n   ')]
    for title, key in ('Counted', 'stats'), ('Questions of goals', 'questions'), ('Cards the person did not know', 'unknown'):
        total = Counter()
        for r in rows:
            total.update(r[key] if key != 'unknown' else list(r[key]))
        if total:
            lines += ['', title + ': ' + ', '.join('%s %d' % x for x in total.most_common(40))]
    return '\n'.join(lines)


def seeds(text):
    low, _, high = text.partition('-')
    return range(int(low), int(high or low) + 1)


def same_order_always():
    """Start again with fixed hashes. Python otherwise walks through a set in another order each time, and so would the app."""
    if sys.flags.hash_randomization:
        os.execve(sys.executable, [sys.executable, '-S', '-B', '-m', 'simulation.run', *sys.argv[1:]],
                  dict({k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}, PYTHONHASHSEED='0', PYTHONPATH=str(HERE)))


def main():
    a = argparse.ArgumentParser(prog='python3 -B -m simulation.run', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument('stories', nargs='*', metavar='KIND:SEED', help='only these stories')
    a.add_argument('--app', default=str(HERE), help='another checkout of the app, for example of an older version')
    a.add_argument('--kinds', help='such as smooth,reviews. All of them without this')
    a.add_argument('--seeds', default='1-20', type=seeds, help='such as 7 or 1-40')
    a.add_argument('--jobs', type=int, default=os.cpu_count() or 1, help='how many stories at the same time')
    a.add_argument('--out', default='simulation-results', help='a folder for the results and the text of each story with a finding')
    a.add_argument('--show', metavar='FOLDER', help='only show the summary of an earlier run')
    a.add_argument('-v', '--verbose', action='store_true', help='tell the stories while they happen, one after another')
    a = a.parse_args()
    if a.show:
        return print(summary([json.loads(x) for x in Path(a.show, 'results.jsonl').read_text(encoding='utf-8').splitlines()]))
    from .scenarios import KINDS
    if a.stories:
        jobs = [(k, int(s), a.verbose) for k, _, s in (x.partition(':') for x in a.stories)]
    else:
        jobs = [(k, s, a.verbose) for s in a.seeds for k in (a.kinds.split(',') if a.kinds else KINDS)]
    if {k for k, _, _ in jobs} - set(KINDS):
        raise SystemExit('Unknown kind. These exist: ' + ', '.join(KINDS))
    out, rows = Path(a.out), []
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob('*-*.txt'):
        old.unlink()
    with open(out / 'results.jsonl', 'w', encoding='utf-8') as results:
        def note(row):
            rows.append(row)
            print(json.dumps(row), file=results, flush=True)
            if row['found'] or len(jobs) < 50:
                print(line(row), flush=True)
        if a.verbose or a.jobs == 1 or len(jobs) == 1:
            prepare(a.app, out)
            for job in jobs:
                note(tell_one(job))
        else:
            with get_context('spawn').Pool(min(a.jobs, len(jobs)), prepare, (a.app, out)) as pool:
                for row in pool.imap_unordered(tell_one, jobs):
                    note(row)
    print('\n' + summary(rows))
    return 1 if any(r['found'] for r in rows) else 0


if __name__ == '__main__':
    same_order_always()
    sys.exit(main())
