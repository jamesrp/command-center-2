#!/usr/bin/env python3
"""Local browser dashboard. No dependencies, outbound calls or build step."""
import needs_python  # noqa: F401  Must come first.
import argparse
import errno
import json
import signal
from pathlib import Path
import actions
import app as application
import chat
import config as configuration
import extensions
import goals
import inbox_pages
import new_commits
import project_pages
import runs
import schedules
import shell
import sources
import stack_briefs
import web
from center import Center
from clock import ReplayClock, SystemClock
from store import Store, path_for

ROOT = Path(__file__).resolve().parent
# Each module adds its own routes and pages, in this order. Only this list knows them all.
FEATURES = (application, extensions, inbox_pages, project_pages, runs, sources, goals, schedules, stack_briefs, actions, new_commits, chat, shell)


def build_app(directory, scenario=None, inbox_config=None, as_of=None):
    if inbox_config is not None:
        # Inbox startup never initializes a project or appends to its journal.
        config = configuration.load(inbox_config)
        clock = ReplayClock(as_of) if as_of else config.clock()
        app = application.App(clock=clock, store=Store(path_for(config.store_file, clock), clock), projects=config.projects, config=config)
    else:
        project = Center(directory, scenario=scenario).state()['project']['id']
        clock = ReplayClock(as_of) if as_of else SystemClock()
        app = application.App(clock=clock, store=Store(path_for(Path(directory) / 'command-center.sqlite3', clock), clock),
                              projects={project: dict(id=project, priority='P0', journal_dir=Path(directory), local_operations=True)})
    for feature in FEATURES:
        feature.register(app)
    return app


def make_server(directory, port=8765, scenario=None, inbox_config=None, as_of=None):
    return web.make_server(build_app(directory, scenario, inbox_config, as_of).router, port)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data', type=Path, default=ROOT / 'runs' / 'control-center-v2')
    parser.add_argument('--inspect', action='store_true', help='Print reconstructed state or configured inbox and exit')
    parser.add_argument('--scenario', type=Path, help='Validate/import a synthetic v2 scenario into a fresh data directory')
    parser.add_argument('--apply', type=Path, help='Apply one local project command JSON with expected_version')
    parser.add_argument('--inbox', type=Path, help='Read configured project states and normalized JSON signals; no inbox writes')
    parser.add_argument('--as-of', help='Replay at this fixed ISO time instead of the configured or real clock')
    args = parser.parse_args()
    if args.inbox and (args.scenario or args.apply):
        parser.error('--inbox is read-only; use explicit scoped local project operations')
    try:
        run(args)
    except (ValueError, OSError) as error:
        raise SystemExit('Cannot start: ' + str(error)) from error


def run(args):
    if args.inbox and args.inspect:
        from inbox import Inbox
        print(json.dumps(Inbox(args.inbox, ReplayClock(args.as_of) if args.as_of else None).view(), indent=2, sort_keys=True))
        return
    scenario = json.loads(args.scenario.read_text()) if args.scenario else None
    if args.inspect or args.apply:
        selected = Center(args.data, scenario=scenario, create=scenario is not None)
        if args.apply:
            request = json.loads(args.apply.read_text())
            selected.command(request['action'], request.get('payload', {}), request['expected_version'])
        print(json.dumps(selected.view(), indent=2, sort_keys=True))
        return
    app = build_app(args.data, scenario, args.inbox, args.as_of)
    try:
        problem = app.store.check()
        if problem:
            raise ValueError(problem)
        serve(app, args)
    finally:
        app.close()


def serve(app, args):
    try:
        server = web.make_server(app.router, args.port)
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        raise ValueError('Port ' + str(args.port) + ' is already in use, perhaps by a dashboard that is still open. Stop that program, '
                         'or choose another port with --port, such as --port ' + str(args.port + 1 if args.port < 65535 else 8765)) from error
    print('Dashboard: http://127.0.0.1:' + str(server.server_port), flush=True)
    print('Configured Today inbox; aggregation is read-only.' if args.inbox
          else 'Append-only records: ' + str(args.data.resolve() / 'events.jsonl'), flush=True)
    print('Clock: ' + ('replay at ' + app.clock.now().isoformat() if app.clock.mode == 'replay' else 'real time'), flush=True)
    print('Foreground local observer; Ctrl-C stops it. No release executor.', flush=True)
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # Stop as Ctrl-C does, so on_close runs.
    try:
        for start in app.on_start:
            start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
