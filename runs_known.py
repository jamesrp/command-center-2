"""What the app last knew about agents and sessions, kept in a file so that a restart does not forget it.

Heartbeats change every few seconds, so they do not belong in the record. This
file only helps to describe a machine that does not answer. Losing it loses nothing else.
"""
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path
from clock import format_time, parse_time
from runs_adapter import report, session

VERSION = 1
REPORT = ('session', 'heartbeat', 'progress', 'recent', 'detail')


class Known:
    def __init__(self, path):
        self.path, self._saved = Path(path), None

    def load(self, now):
        """(attempts, sessions). An attempt has a report, contact and heartbeat; a worker's sessions have listed and found.

        No time is later than now. If this clock was set back, a later one would hide silence until the clock caught up.
        """
        def past(value):
            return min(parse_time(value), now)

        def attempt(aid, a):
            known = report(aid, 'unreachable', **a['report'])
            if known['heartbeat']:
                known['heartbeat'] = format_time(past(known['heartbeat']))
            return dict(report=known, contact=a['contact'] and past(a['contact']),
                        heartbeat=a['heartbeat'] and (a['heartbeat'][0], past(a['heartbeat'][1])))
        try:
            text = self.path.read_text()
            data = json.loads(text)
            if data['version'] != VERSION:
                return {}, {}
            attempts = {aid: attempt(aid, a) for aid, a in data['attempts'].items()}
            sessions = {name: dict(listed=past(s['listed']), found=[_session(row) for row in s['found']])
                        for name, s in data['sessions'].items()}
        except FileNotFoundError:
            return {}, {}
        except Exception:  # The app works without it, so a damaged file must not stop the app.
            traceback.print_exc(file=sys.stderr)
            return {}, {}
        self._saved = text
        return attempts, sessions

    def save(self, attempts, sessions):
        """Replace the file in one step, if anything changed. Only this user can read it."""
        text = json.dumps(dict(
            version=VERSION,
            attempts={aid: dict(report={k: a['report'][k] for k in REPORT}, contact=a['contact'] and format_time(a['contact']),
                                heartbeat=a['heartbeat'] and (a['heartbeat'][0], format_time(a['heartbeat'][1])))
                      for aid, a in attempts.items()},
            sessions={name: dict(listed=format_time(s['listed']), found=s['found']) for name, s in sessions.items()}))
        if text == self._saved:
            return
        handle, name = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + '.')
        try:
            with os.fdopen(handle, 'w') as file:
                file.write(text)
            os.replace(name, self.path)
        except BaseException:
            os.unlink(name)
            raise
        self._saved = text


def _session(row):
    row = dict(row)
    return session(row.pop('attempt'), **row)
