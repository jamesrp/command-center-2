"""Read-only sources. A source reads facts from somewhere else and never writes back.

A source is an object with:
  name    the source name used in the store and in the configuration
  title   what the page calls it
  live    whether it reads the present, so it cannot be used with a replay clock
  read(now, known) -> (read_at, observations, problems)

`known` is what the store currently holds for this source. read_at is when the
source itself was read. Problems are messages for a person. A source may also have
covers(observation), which says whether the configuration still asks for an item.
Other features no longer see items that it does not cover. projects, a set of
project IDs, says whose agent runs make it worth reading again. stacks, a set of
(project ID, stack ID), says for which stacks it may report something, so that a
goal can be set before the first pull request is there. close() makes a
read that is under way end soon.

news(now, external_ids, known) is a cheap look at a few pull requests, for example
one request for each. It returns a text that names what differs from `known`, such
as "club/field-guide#41 merged", and that changes with every further change, or
None. It can be asked about ones it does not know. It decides nothing: news only
leads to a read. With it, a goal notices a merge, or a merge that failed, in
about half a minute instead of 15.

The class is called with its section of the configuration and the app. One kept
outside this checkout uses app.add_adapter('source', name, TheClass).
"""
import needs_python  # noqa: F401  Must come first.
import sys
import threading
import traceback
from datetime import timedelta
import contracts
from clock import format_time, parse_time
from config import safe_url
from sources.errors import SourceError
from sources.github import GitHubSource
from sources.readers import CLOSING
from store import StoreError
from web import HttpError, json_response

SOURCES = {'github': GitHubSource}
SHOWN_PROBLEMS = 5
EVERY_SETTING = 'read_every_minutes'
EVERY = 15              # Minutes between reads while the app is open, unless the configuration says otherwise.
RUN_ENDED = 'run.attempt_ended'
SETTLE = timedelta(minutes=2)    # New work takes a moment to show up in a search. Also the least time between reads after runs.
LOOK_SECONDS = 5        # How often to check whether a source is due. This asks only the local store.
AFTER_FAILURE = timedelta(minutes=2)    # When nothing could be read, such as just after a laptop wakes up.


def _available(app):
    """The built-in sources and those from private adapters."""
    added = app.adapters('source')
    if set(added) & set(SOURCES):
        raise ValueError('sources: a private adapter cannot use the name ' + ', '.join(sorted(set(added) & set(SOURCES))))
    return {**SOURCES, **added}


class Closing(SourceError):
    pass


class Sources:
    """The configured sources of one app."""

    def __init__(self, app):
        settings, available = dict(app.settings('sources')), _available(app)
        minutes = settings.pop(EVERY_SETTING, EVERY)
        if type(minutes) not in (int, float) or not (minutes == 0 or 1 <= minutes <= 1440):
            raise ValueError('sources: ' + EVERY_SETTING + ' must be 0 to turn it off, or 1 to 1440')
        self.every = timedelta(minutes=minutes) if minutes else None
        unknown = sorted(set(settings) - set(available))
        if unknown:
            raise ValueError('sources: unknown source ' + ', '.join(unknown))
        self.app = app
        self.sources = {name: available[name](section, app) for name, section in settings.items()}
        for name, source in self.sources.items():
            if source.name != name:
                raise ValueError('sources: ' + name + ' calls itself ' + str(source.name) + '. The two names must match')
        self._reading = {name: threading.Lock() for name in self.sources}
        self._closing, self._nothing_read, self._began = threading.Event(), set(), {}
        self._runs_lock, self._runs_seen, self._ended = threading.Lock(), 0, {}

    def refresh(self, name):
        """Read one source once and store the result. A failed read never removes what is already stored."""
        source, store = self.sources[name], self.app.store
        if source.live and self.app.clock.mode == 'replay':
            raise SourceError(source.title + ' reads the present, but this app is replaying a fixed time. Nothing was read.')
        if not self._reading[name].acquire(blocking=False):
            raise SourceError(source.title + ' is already being read.')
        try:
            known, counts, self._began[name] = store.observations(source=name), None, self.app.clock.now()
            try:
                read_at, observations, problems = source.read(self._began[name], known)
                if self._closing.is_set() and problems:
                    raise Closing(CLOSING)      # Cut short, which says nothing about the source.
                if observations or not problems:
                    observations = [contracts.observation(o) for o in observations]
                    fresh = _without_outdated(observations, known)
                    # Only outdated answers means that nothing was learned, so the source is no fresher than before.
                    counts = store.record_refresh(name, fresh, read_at=format_time(read_at)) if fresh or not observations else {}
                    counts['outdated'] = len(observations) - len(fresh)
            except Closing:
                raise
            except SourceError as error:
                problems = [str(error)]
            except StoreError:
                raise  # Not the source's fault, and there is nowhere to record it.
            except Exception as error:
                if self._closing.is_set():      # Python stops thread pools at exit, in the middle of a read.
                    raise Closing(CLOSING) from error
                # A mistake in one source, such as one kept outside this checkout, must not look like a good read.
                traceback.print_exc(file=sys.stderr)
                problems = [source.title + ' stopped unexpectedly (' + type(error).__name__ + ': ' + str(error) + ').']
            if problems:
                store.record_refresh_failure(name, _summary(problems))
            (self._nothing_read.add if counts is None else self._nothing_read.discard)(name)
            return dict(source=name, counts=counts, problems=problems)
        finally:
            self._reading[name].release()

    def has_news(self, name):
        """Whether this source can be asked for news. One that reads the present cannot, while the app replays a fixed time."""
        return self.app.clock.mode != 'replay' and self.sources[name].live and hasattr(self.sources[name], 'news')

    def news(self, name, external_ids):
        """What a cheap look at these pull requests shows to have changed since the last read, or None."""
        source = self.sources[name]
        try:
            return source.news(self.app.clock.now(), external_ids, self.app.store.observations(source=name))
        except SourceError:
            raise
        except Exception as error:
            raise SourceError(source.title + ' could not say whether there is news (' + type(error).__name__ + ': ' + str(error) + ').') from error

    def start(self):
        """Keep live sources current until close(). The app starts this when it begins to serve. A replay reads nothing."""
        if self.every and self.app.clock.mode == 'real':
            for name in [n for n, s in self.sources.items() if s.live]:     # Each on its own, so a slow one delays no other.
                threading.Thread(target=self._keep_current, args=(name,), daemon=True, name='source-' + name).start()

    def close(self):
        self._closing.set()
        for source in self.sources.values():
            if hasattr(source, 'close'):
                source.close()

    def _keep_current(self, name):
        while not self._closing.is_set():
            try:
                if self.due(name):
                    self.refresh(name)
            except SourceError:
                pass    # Someone else is reading it.
            except Exception:   # Such as a busy store. The next round tries again.
                traceback.print_exc(file=sys.stderr)
            self._closing.wait(LOOK_SECONDS)

    def due(self, name):
        """Whether it is time to read this source. Reads by goals, the page or another process count too."""
        if name not in self._began:
            return True     # The configuration may have changed since the last read, so what is stored may not fit it.
        ended, now = self._last_run_ended(name), self.app.clock.now()
        row = self.app.store.refreshes().get(name) or {}

        def latest(*times):     # One in the future is from before the computer's clock was put right.
            return max((t for t in times if t and t <= now), default=None)
        good, bad = (parse_time(row[k]) if row.get(k) else None for k in ('last_success_at', 'last_failure_at'))
        began = latest(self._began.get(name), good)
        # A read that was already under way may have missed what the run did, and so may one straight after it.
        # Many runs that end soon after each other share a read.
        if ended and (began is None or now - began >= SETTLE and any(began < t <= now for t in (ended, ended + SETTLE))):
            return True
        tried = latest(began, bad)
        wait = min(self.every, AFTER_FAILURE) if name in self._nothing_read else self.every
        return tried is None or now - tried >= wait

    def _last_run_ended(self, name):
        """When an agent run last ended in a project of this source."""
        with self._runs_lock:
            events = self.app.store.events(kind=RUN_ENDED, after=self._runs_seen)
            for event in events:
                self._runs_seen = event['seq']
                self._ended[event['subject']['project']] = parse_time(event['recorded_at'])
            projects = getattr(self.sources[name], 'projects', None)
            return max((t for p, t in self._ended.items() if projects is None or p in projects), default=None)

    def view(self):
        refreshes = self.app.store.refreshes()
        automatic = self.every and self.app.clock.mode == 'real'
        return dict(now=format_time(self.app.clock.now()),
                    sources=[dict(name=s.name, title=s.title, live=s.live,
                                  every_minutes=self.every / timedelta(minutes=1) if automatic and s.live else None,
                                  refresh=refreshes.get(s.name),
                                  items=[self._item(s, o) for o in self.app.store.observations(source=s.name)])
                             for s in self.sources.values()])

    def _item(self, source, observation):
        link = observation['link']
        url = safe_url(link['url'], self.app.config.hosts) if link else None
        covers = getattr(source, 'covers', None)
        return dict(observation, link=dict(link, url=url) if link else None,
                    watched=covers(observation) if covers else True)


def _without_outdated(observations, known):
    """Drop answers from a cache or an old file: the source itself had already reported a later change."""
    latest = {o['external_id']: o['changed_at'] for o in known if o['changed_at']}
    return [o for o in observations if not o['changed_at'] or o['changed_at'] >= latest.get(o['external_id'], '')]


def _summary(problems):
    unique = list(dict.fromkeys(problems))
    more = len(unique) - SHOWN_PROBLEMS
    return ' '.join(unique[:SHOWN_PROBLEMS]) + (' And ' + str(more) + ' more.' if more > 0 else '')


def not_configured(app):
    """Sources that this app could read but is not asked to. What they reported before no longer counts."""
    return set(_available(app)) - set(app.settings('sources')) if app.config else set()


def register(app):
    for name in not_configured(app):
        app.add_observation_filter(name, lambda observation: False)
    if not app.settings('sources'):
        return
    sources = app.sources = Sources(app)
    app.on_start.append(sources.start)
    app.on_close.append(sources.close)

    def refresh(request):
        request.json()
        name = request.params['source']
        if name not in sources.sources:
            raise HttpError(404, 'Choose a configured source')
        try:
            return json_response(sources.refresh(name))
        except SourceError as error:
            raise HttpError(409, str(error)) from error

    for name, source in sources.sources.items():
        if hasattr(source, 'covers'):
            app.add_observation_filter(name, source.covers)
    app.page('/sources', 'sources.html', title='Sources')
    app.router.get('/api/sources', lambda request: json_response(sources.view()))
    app.router.post('/api/sources/{source}/refresh', refresh)
