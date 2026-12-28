"""Live messages from the server to every open page, over one server-sent event stream.

Features publish small JSON messages by topic. The files that other processes
write are watched while a page is open, so their changes arrive too.
"""
import json
import secrets
import threading
from collections import deque

KEEPALIVE_SECONDS = 15
WATCH_SECONDS = 0.25


class Live:
    def __init__(self, keep=2000, keepalive=KEEPALIVE_SECONDS):
        self._boot = secrets.token_hex(4)  # IDs from an earlier server run must not look current.
        self._messages = deque(maxlen=keep)
        self._last = 0
        self._ready = threading.Condition()
        self._watched, self._seen = {}, {}
        self._watcher, self._open = None, 0
        self._keepalive = keepalive

    def publish(self, topic, data):
        """Send data to every open page. Safe from any thread; never waits for a page."""
        text = json.dumps(dict(topic=topic, data=data), allow_nan=False)
        with self._ready:
            self._last += 1
            self._messages.append((self._last, text))
            self._ready.notify_all()

    def watch(self, path, data):
        """Publish data on the "changed" topic whenever this file changes."""
        self._seen[path] = _signature(path)
        self._watched[path] = data  # Last, because the watching thread reads this one first.

    def stream(self, after=None):
        """Yield (id, text), or None as a keepalive. after is the last ID the page received.

        Starts with a "missed" message unless every message since then is still held.
        """
        with self._ready:
            self._open += 1
            if self._watcher is None and self._watched:
                self._watcher = threading.Thread(target=self._watch, daemon=True, name='live-watch')
                self._watcher.start()
            position = self._position(after)
            resumed = position is not None
            if not resumed:
                position = self._last
        try:
            if not resumed:
                yield self._id(position), json.dumps(dict(topic='missed', data=None))
            while True:
                with self._ready:
                    if not self._ready.wait_for(lambda: self._last > position, self._keepalive):
                        waiting = None
                    else:
                        waiting = [m for m in self._messages if m[0] > position]
                        if waiting[0][0] != position + 1:  # This page fell too far behind.
                            waiting = [(self._last, json.dumps(dict(topic='missed', data=None)))]
                if waiting is None:
                    yield None
                    continue
                for position, text in waiting:
                    yield self._id(position), text
        finally:
            with self._ready:
                self._open -= 1

    def _id(self, position):
        return self._boot + '-' + str(position)

    def _position(self, after):
        boot, _, number = (after or '').partition('-')
        if boot != self._boot or not number.isdecimal() or int(number) > self._last:
            return None
        oldest = self._messages[0][0] if self._messages else self._last + 1
        return int(number) if int(number) + 1 >= oldest else None

    def _watch(self):
        pause = threading.Event()
        while True:
            for path, data in list(self._watched.items()):
                signature = _signature(path)
                if signature != self._seen[path]:
                    self._seen[path] = signature
                    self.publish('changed', data)
            with self._ready:
                if self._open == 0:
                    self._watcher = None
                    return
            pause.wait(WATCH_SECONDS)


def _signature(path):
    try:
        found = path.stat()
        return found.st_ino, found.st_size, found.st_mtime_ns
    except OSError:
        return None
