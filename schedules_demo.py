#!/usr/bin/env python3
"""Try schedules and briefs with an invented project, a pretend code host and a stand-in agent.

The stand-in reads the numbered facts it was given and an invented chat room, and writes the lines that a brief
consists of. Real processes, real times, no model. Nothing leaves the directory.
"""
import needs_python  # noqa: F401  Must come first.
import argparse
import json
import re
import sys
import time
from pathlib import Path
import goals_demo
from runs_mailbox import Mailbox

ROOT = Path(__file__).resolve().parent
ROOM = 'https://chat.example.invalid/rooms/field-guide'
MESSAGES = [
    dict(link=ROOM + '#m18', by='Ines', text='Robin, can you tell the printer how many copies we need by Friday?', ask='Tell the printer how many copies we need', to='me'),
    dict(link=ROOM + '#m21', by='Rowan', text='Someone should check that the pond walk is still open in March.', ask='Check that the pond walk is open in March', to=None)]


def write_brief(box, pause=0.7):
    """Follows its instructions literally: choose among the facts, look into the room, and name the source of every ask."""
    context = box.request['context']
    box.begin('demo-' + box.request['attempt'])
    facts = re.findall(r'^(F\d+) \((\w+)\): "((?:[^"\\]|\\.)*)"', context, re.M)
    known = dict((link, ref) for ref, link in re.findall(r'^(A\d+): .*?"link": "([^"]+)"', context, re.M))
    for step in ('Reading ' + str(len(facts)) + ' facts', 'Reading the invented chat room', 'Writing the brief'):
        if box.stop_requested():
            return box.finish('stopped', 'Stopped while ' + step.lower(), None)
        box.beat(step)
        time.sleep(pause)
    lines = ['STATUS: The guide moves when its lowest pull request does. ' + str(len(facts)) + ' things are open, and the room is quiet apart from '
             + str(len(MESSAGES)) + ' messages.']
    reasons = ('Everything above it waits for this one.', 'It is small, and others ask about it.', 'It can go on by itself, but look at it before Friday.')
    chosen = [ref for ref, _, _ in facts[:3]] + [known.get(MESSAGES[0]['link'], 'N1')]
    lines += [('TODAY: ' if n == 0 else 'WEEK: ') + ref + ' | ' + (reasons[n] if n < len(reasons) else 'The printer needs an answer this week.')
              for n, ref in enumerate(chosen)]
    if not facts:
        lines[1:] = ['TODAY: none | Nothing is open here.']
    lines.append('READ: The invented room field-guide, back to Monday')
    for m in MESSAGES:
        if m['link'] in known:
            lines.append('SEEN: ' + known[m['link']])
        else:
            lines.append('ASK: ' + json.dumps({k: v for k, v in dict(title=m['ask'], to=m['to'], quote=m['text'], link=m['link'], **{'from': m['by']}).items() if v}))
    box.finish('succeeded', '\n'.join(lines), None)


def prepare(directory):
    """Create the demo in a new directory and return its configuration file."""
    path = goals_demo.make(directory, size=4)
    config = json.loads(path.read_text())
    config['actor_aliases'] = sorted({*config['actor_aliases'], 'Robin'})
    config['allowed_link_hosts'] = [*config['allowed_link_hosts'], 'chat.example.invalid']
    config['runs']['workers'][0]['command'] = [*goals_demo.PYTHON, str(ROOT / 'schedules_demo.py'), 'agent', str(path.parent / 'pretend-host')]
    path.write_text(json.dumps(config, indent=2) + '\n')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('prepare', 'agent'))
    parser.add_argument('directory', type=Path)
    parser.add_argument('run', nargs='?', help='Used by the demo itself')
    args = parser.parse_args()
    if args.command == 'agent':
        box = Mailbox(args.run)
        if box.request['goal'].startswith('Write the daily brief'):
            return write_brief(box)
        return goals_demo.agent(box, args.directory) if '- ' in box.request['context'] and 'now at commit' in box.request['context'] else (
            box.begin('demo-' + box.request['attempt']) and box.finish('succeeded', 'Pretended to: ' + box.request['goal'], None))
    path = prepare(args.directory)
    print('Prepared. Now run: python3 -E -S -B dashboard.py --inbox ' + str(path))
    print('Then open the Schedules page, add a brief, and press “Run now”.')
    return None


if __name__ == '__main__':
    sys.exit(main())
