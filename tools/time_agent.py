#!/usr/bin/env python3
"""Measures what a new agent spends its time on before it answers. Run it where launching feels slow.

  python3 -E -S -B tools/time_agent.py claude
  python3 -E -S -B tools/time_agent.py codex --answer

Codex is asked nothing unless you add --answer. Claude opens its session only when it
gets a message, so it gets one short question and is ended as soon as the session is
ready, usually before a model answers. Arguments after -- go to the program.
"""
import argparse
import os
import queue
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import needs_python  # noqa: F401  Must come first.
import chat_agents  # noqa: E402

QUESTION = 'Reply with the one word: ready'
LIMIT = 120


def program(command):
    """How long the program takes to do nothing at all."""
    started = time.monotonic()
    subprocess.run([*command, '--version'], capture_output=True, timeout=LIMIT)
    return time.monotonic() - started


def session(provider, command, cwd, extra, answer):
    """Seconds until the session is ready, and until the first words of two answers."""
    events, times, problems = queue.Queue(), {}, []
    options = dict(command=command, cwd=cwd, env=dict(os.environ), args=extra, instructions='Answer briefly.')
    started = time.monotonic()
    agent = chat_agents.start(provider, options, on_event=lambda a, e: events.put((time.monotonic(), e))).begin()

    def wait(kind):
        while True:
            at, event = events.get(timeout=LIMIT)
            if event['type'] == 'ready':
                problems.extend(event['problems'])
            if event['type'] == 'exit':
                raise chat_agents.AgentError(event['error'])
            if event['type'] == 'done' and event['error']:
                raise chat_agents.AgentError(event['error'])
            if event['type'] == kind:
                return at
    try:
        if answer or provider == 'claude':
            agent.send(QUESTION)  # Claude reports its session only once it has a message.
        times['ready'] = wait('ready') - started
        if answer:
            times['first words, new program'] = wait('text') - started
            wait('done')
            asked = time.monotonic()
            agent.send(QUESTION)
            times['first words, program already running'] = wait('text') - asked
            wait('done')
    finally:
        agent.kill()
        agent.close()
    return times, problems


def main():
    own, extra = sys.argv[1:], []
    if '--' in own:
        own, extra = own[:own.index('--')], own[own.index('--') + 1:]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('provider', choices=chat_agents.PROVIDERS)
    parser.add_argument('--cwd', type=Path, default=Path.cwd(), help='Folder whose settings the program loads')
    parser.add_argument('--answer', action='store_true', help='Also ask two short questions of a model')
    args = parser.parse_args(own)
    cases = [('With your settings', extra)]
    if args.provider == 'claude':
        cases += [('Without tool servers (MCP)', [*extra, '--strict-mcp-config']),
                  ('Without any customizations', [*extra, '--safe-mode'])]
    command = chat_agents.command_for(args.provider)
    try:
        print('{:<48}{:6.2f} s'.format('Program alone', program(command)))
        for name, more in cases:
            times, problems = session(args.provider, command, args.cwd, more, args.answer)
            for what, seconds in times.items():
                print('{:<48}{:6.2f} s'.format(name + ': ' + what, seconds), flush=True)
            for problem in problems:
                print('  ' + problem)
    except (OSError, chat_agents.AgentError, queue.Empty) as error:
        raise SystemExit('Could not measure: ' + (str(error) or 'no answer within ' + str(LIMIT) + ' seconds')) from None


if __name__ == '__main__':
    main()
