"""Real servers, real agent processes and real time: two browser windows answer and click while the servers are killed.

python3 -B -m simulation.servers --seeds 1-24

The moment of a kill depends on the machine, so a seed repeats the plan of a story and not every detail.
"""
import argparse
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .run import HERE, MEMORY, seeds

HOST = 'https://git.example.test'
OVER = 'succeeded', 'failed', 'ended', 'stopped', 'not_started', 'start_unknown'


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class Servers:
    """One or two servers on the same files, their agents, and everyone who uses them."""

    def __init__(self, app, seed, root):
        self.app, self.r, self.root = Path(app), random.Random(seed), Path(root)
        self.found, self.stats, self.answered = [], Counter(), {}
        self.lock, self.finished = threading.Lock(), threading.Event()
        self.log = self.root / 'agents.jsonl'
        self.goals = ['Work %d%s' % (i, ' ' + '?' * self.r.choice((0, 1, 1, 2))) for i in range(self.r.randint(3, 7))]
        self.ports, self.running = [free_port() for _ in range(2 if seed % 3 == 0 else 1)], {}
        self.write_files()
        self.errors = open(self.root / 'stderr', 'ab')

    def write_files(self):
        import center
        from .story import journal, paper
        center.Center(self.root / 'state', scenario=journal('holds', [('core', [paper('H1', 'Part 1', [])])]))
        self.log.touch()
        agent = [sys.executable, '-B', str(HERE / 'simulation' / 'servers_agent.py'), str(self.log)]
        (self.root / 'signals.json').write_text('{"version":1,"signals":[]}')
        (self.root / 'config.json').write_text(json.dumps(dict(
            version=1, actor='J Marsh', github_base=HOST, allowed_link_hosts=['git.example.test'], signal_file='signals.json',
            projects=[dict(id='holds', journal_dir='state', priority='P0', local_operations=True)],
            runs=dict(workers=[dict(name='laptop', command=agent)]))))

    def start(self, port):
        self.running[port] = subprocess.Popen(
            [sys.executable, '-B', str(self.app / 'dashboard.py'), '--inbox', str(self.root / 'config.json'), '--port', str(port)],
            env=dict(os.environ, PYTHONPATH=str(self.app)), stdout=subprocess.DEVNULL, stderr=self.errors, start_new_session=True)

    def call(self, method, path, body=None):
        """(status, answer), or (None, None) if nobody knows what became of the request."""
        port = self.r.choice(self.ports)
        here = 'http://127.0.0.1:%d' % port
        request = urllib.request.Request(here + path, None if body is None else json.dumps(body).encode(),
                                         {'Content-Type': 'application/json', 'Origin': here}, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as error:
            text = error.read().decode()
            if error.code == 500:
                self.found.append(('internal error', path + ' ' + text[:300]))
            return error.code, text
        except (OSError, ValueError):
            return None, None
        except Exception as error:      # The connection ended in the middle of an answer.
            if type(error).__module__ == 'http.client':
                return None, None
            raise

    def until_taken(self, *request):
        """Like a person: press again when nobody knows whether it arrived."""
        for _ in range(60):
            status, answer = self.call(*request)
            if status not in (None, 503):
                return status, answer
            time.sleep(0.5)
        self.found.append(('the server does not come back', str(request)[:200]))
        return None, None

    def window(self):
        """A browser window that answers whatever it sees. There are two, so both may answer the same question."""
        while not self.finished.is_set():
            status, view = self.call('GET', '/api/runs')
            for run in view['runs'] if status == 200 else ():
                q = run.get('question')
                if not q or 'answer' not in run['actions']:
                    continue
                text = 'answer %s from %s' % (q['text'], threading.current_thread().name)
                body = dict(attempt=run['attempts'][-1]['id'], question=q['id'], answer=text)
                if self.call('POST', '/api/runs/%s/answer' % run['id'], body)[0] == 200:
                    with self.lock:
                        self.answered.setdefault((run['id'], q['text']), set()).add(text)
            time.sleep(0.3)

    def killer(self, until):
        while time.time() < until:
            time.sleep(self.r.uniform(0.3, 4))
            port = self.r.choice(self.ports)
            self.running[port].kill()
            self.running[port].wait()
            self.stats['kills'] += 1
            time.sleep(self.r.choice((0, 0.2, 2)))
            self.start(port)

    def tell(self):
        for port in self.ports:
            self.start(port)
        until = time.time() + self.r.uniform(12, 25)
        threads = [threading.Thread(target=self.window, name='window %d' % i) for i in (1, 2)] + [threading.Thread(target=self.killer, args=(until,))]
        try:
            for t in threads:
                t.start()
            with ThreadPoolExecutor(8) as pool:     # Every run is asked for three times at once, as by impatient clicks.
                asked = [(g, pool.submit(self.until_taken, 'POST', '/api/runs', dict(request_id='run-%d' % i, project='holds', goal=g, worker='laptop')))
                         for i, g in enumerate(self.goals) for _ in range(3)]
                for g, f in asked:
                    status, body = f.result()
                    if status != 200:
                        self.found.append(('a run was refused', '%s %s %s' % (g, status, str(body)[:300])))
            runs = self.wait(until)
            time.sleep(0.5)
        finally:
            self.finished.set()
            for t in threads:
                t.join(30)
            for s in self.running.values():
                s.kill()
                s.wait()
            self.errors.close()
        self.check(runs)

    def wait(self, until):
        limit, runs = time.time() + 90, []
        while time.time() < limit:
            status, view = self.call('GET', '/api/runs')
            runs = view['runs'] if status == 200 else runs
            if status == 200 and time.time() > until and len(runs) == len(self.goals) and all(x['status'] in OVER for x in runs):
                return runs
            time.sleep(0.5)
        self.found.append(('a run never ended', str([(x['goal'], x['status'], x.get('question'), sorted(x['actions'])) for x in runs])[:600]))
        return runs

    def check(self, runs):
        """Compare what the app says and accepted with what the agents noted themselves."""
        found = self.found
        for x in runs:
            self.stats['run ' + x['status']] += 1
        rows = [json.loads(x) for x in self.log.read_text().splitlines()]
        began = Counter(x['goal'] for x in rows if x['what'] == 'began')
        for g in self.goals:
            if began[g] > 1:
                found.append(('one request started two agents', g))
            if not began[g] and any(x['goal'] == g and x['status'] == 'succeeded' for x in runs):
                found.append(('a run is shown as done and never began', g))
        answers = [x for x in rows if x['what'] == 'answer']
        self.stats['answers'] += len(answers)
        for x in answers:
            if x['question'] not in x['answer']:
                found.append(('an answer reached another question', str(x)))
        for (run, q), texts in self.answered.items():
            got = [x['answer'] for x in answers if x['run'] == run and x['question'] == q]
            if len(got) != 1 or got[0] not in texts:
                found.append(('an accepted answer was lost or changed', '%s %s: accepted %s, arrived %s' % (run, q, texts, got)))
            if len(texts) > 1:
                found.append(('two different answers were both accepted', '%s: %s, arrived %s' % (q, texts, got)))
        text = (self.root / 'stderr').read_text()
        if 'Traceback' in text:
            found.append(('unexpected error', text[text.index('Traceback'):][:1500]))


def tell(app, seed):
    with tempfile.TemporaryDirectory(prefix='simulation-', dir=MEMORY if MEMORY.is_dir() else None, ignore_cleanup_errors=True) as root:
        s = Servers(app, seed, root)
        s.tell()
    return seed, len(s.goals), len(s.ports), s


def main():
    a = argparse.ArgumentParser(prog='python3 -B -m simulation.servers', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument('--app', default=str(HERE), help='another checkout of the app')
    a.add_argument('--seeds', default='1-12', type=seeds)
    a.add_argument('--jobs', type=int, default=4)
    a = a.parse_args()
    sys.path[:0] = [a.app, str(HERE)]
    from . import story as _     # Loaded before the threads need it.
    total, bad = Counter(), 0
    with ThreadPoolExecutor(a.jobs) as pool:
        for seed, runs, servers, s in pool.map(lambda x: tell(a.app, x), a.seeds):
            total.update(s.stats)
            bad += bool(s.found)
            print('servers %d: %d runs, %d of the app, %d kills. %s' % (seed, runs, servers, s.stats['kills'], 'Found:' if s.found else 'Nothing found.'),
                  *('   %s: %s' % f for f in s.found), sep='\n' if s.found else '', flush=True)
    print('\n%d stories, %d with findings. %s' % (len(a.seeds), bad, ', '.join('%s %d' % x for x in total.most_common())))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
