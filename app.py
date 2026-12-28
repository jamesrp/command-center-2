"""What every feature module shares: clock, store, projects, routes and facts."""
import sys
import traceback
from dataclasses import dataclass, field
import contracts
import project_facts
import pull_requests
from clock import format_time
from live import Live
from web import HttpError, Router, StreamResponse, file_response, json_response


@dataclass
class App:
    clock: object
    store: object
    projects: dict                 # id -> {id, priority, journal_dir, local_operations}
    config: object = None          # config.Config, or None when one project is open by itself
    router: Router = field(default_factory=Router)
    pages: list = field(default_factory=list)
    providers: dict = field(default_factory=dict)
    filters: dict = field(default_factory=dict)
    live: Live = field(default_factory=Live)
    runs: object = None            # What the runs, sources and goals features offer to the others, once registered.
    sources: object = None
    goals: object = None
    schedules: object = None
    actions: object = None         # What the person decided about cards. See docs/ACTIONS.md.
    chat: object = None
    answer_receivers: dict = field(default_factory=dict)
    on_start: list = field(default_factory=list)  # Called in order when the server is about to serve.
    on_close: list = field(default_factory=list)  # Called once each when the server stops.
    _adapters: dict = field(default_factory=dict)

    def page(self, path, file, title=None):
        """Serve web/<file> at path. A title adds it to the navigation on every page."""
        self.router.get(path, lambda request: file_response(file))
        if title:
            self.pages.append(dict(path=path, title=title))

    def settings(self, section):
        """This feature's own section of the configuration file."""
        return self.config.sections.get(section, {}) if self.config else {}

    def is_actor(self, name):
        return bool(self.config) and self.config.is_actor(name)

    def require_project(self, project_id):
        """The configured project, or a 404. Paths never come from a request."""
        if project_id not in self.projects:
            raise HttpError(404, 'Choose an explicitly configured project')
        return self.projects[project_id]

    def project_facts(self, project_id):
        return dict(project_facts.read(self.require_project(project_id), *self.stored_observations(project_id)), observed_at=format_time(self.clock.now()))

    def close(self):
        """Run every on_close function, newest first, even if one fails."""
        while self.on_close:
            try:
                self.on_close.pop()()
            except Exception:
                traceback.print_exc(file=sys.stderr)

    def add_adapter(self, kind, name, adapter):
        """Offer an implementation that a feature uses, such as a "source" or a "run" adapter."""
        if name in self._adapters.setdefault(kind, {}):
            raise ValueError('Adapter already registered: ' + kind + ' ' + name)
        self._adapters[kind][name] = adapter

    def adapters(self, kind):
        """name -> adapter. Extensions register before features, so a feature can read this in register()."""
        return dict(self._adapters.get(kind, {}))

    def add_observation_provider(self, name, provider):
        """provider(now) returns observations worked out live, such as the state of agent runs."""
        if name in self.providers:
            raise ValueError('Observation provider already registered: ' + name)
        self.providers[name] = provider

    def add_observation_filter(self, source, keep):
        """keep(observation) returns False for a stored item that the configuration no longer asks for."""
        if source in self.filters:
            raise ValueError('Observation filter already registered: ' + source)
        self.filters[source] = keep

    def add_answer_receiver(self, source, receive):
        """receive(card, text, actor, key) takes the person's answer to a question that this source asked.

        The answer is already saved. Raise HttpError if the question is no longer open. A key that was
        received before must change nothing and return normally.
        """
        if source in self.answer_receivers:
            raise ValueError('Answer receiver already registered: ' + source)
        self.answer_receivers[source] = receive

    def _wanted(self, stored, problems):
        failed = set()
        for observation in stored:
            source = observation['source']
            try:
                wanted = source not in self.filters or self.filters[source](observation)
            except Exception as error:
                wanted = True  # Showing too much is safer than hiding something.
                if source not in failed:
                    failed.add(source)
                    problems.append(dict(provider=source, message=str(error) or type(error).__name__))
            if wanted:
                yield observation

    def _named(self, stored, problems):
        stored = list(stored)
        try:
            return pull_requests.name_commits(stored, self.store.observation_history)
        except Exception as error:      # The commit is a detail. Without it the facts still stand.
            problems.append(dict(provider='store', message='Which commits failed to merge could not be worked out: ' + (str(error) or type(error).__name__)))
            return stored

    def stored_observations(self, project=None):
        """What sources last reported, without asking live providers, and what could not be read. Never raises for a bad store."""
        problems = []
        try:
            return self._named(self._wanted(self.store.observations(project=project), problems), problems), problems
        except Exception as error:  # A record that cannot be understood must not hide what the journals say.
            return [], [dict(provider='store', message=str(error) or type(error).__name__)]

    def observations(self, project=None):
        """Current observations from the store and live providers, and what could not be read.

        A failing provider is reported and does not hide the others.
        """
        problems = []
        result = self._named(self._wanted(self.store.observations(project=project), problems), problems)
        for name, provider in self.providers.items():
            try:
                live = [contracts.observation(o) for o in provider(self.clock.now())]
            except Exception as error:
                problems.append(dict(provider=name, message=str(error) or type(error).__name__))
                continue
            result += [o for o in live if project is None or o['subject'] is None or o['subject']['project'] == project]
        return result, problems


def register(app):
    """Routes that belong to no single feature."""
    app.router.get('/static/{file}', lambda request: file_response(request.params['file']))
    app.live.watch(app.store.path, dict(what='store'))
    for project in app.projects.values():
        app.live.watch(project['journal_dir'] / 'events.jsonl', dict(what='project', project=project['id']))
    if app.config:
        app.live.watch(app.config.signal_file, dict(what='signals'))
    app.router.get('/api/stream', lambda request: StreamResponse(
        app.live.stream(request.headers.get('Last-Event-ID') or request.one('after'))))
    app.router.get('/api/app', lambda request: json_response(dict(
        actor=app.config.actor if app.config else None,
        clock=dict(mode=app.clock.mode, now=format_time(app.clock.now())),
        pages=app.pages, sources=app.store.refreshes())))
