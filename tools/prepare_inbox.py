"""Prepare a fresh, invented inbox demo. Never overwrites an existing output."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import needs_python  # noqa: F401  Must come first.
import config as configuration
import contracts
from center import Center
from store import Store, path_for

COORDINATOR = 'Field-guide coordinator (fictional)'
# Project: title, the one thing to approve, and who approves it.
PROJECTS = {
    'field-guide': ('Astronomy club offline field guide', 'large-print-sky-map', COORDINATOR),
    'volunteer-handout': ('Volunteer diagram handout', 'moon-diagram', 'Rowan'),
    'translation-proof': ('Translation proof', 'translated-labels', 'Ines'),
}


def scenario(pid):
    title, scope, reviewer = PROJECTS[pid]
    s = json.loads((ROOT / 'examples/shell.json').read_text())
    s['project'].update(id=pid, title=title, objective='Fictional astronomy club paper planning; no remote operations')
    s['workstreams'] = [dict(id='paper-review', title='Human paper review', due=None)]
    s['work_items'] = [dict(id='W1', title='Inspect the invented paper packet', workstream='paper-review', dependencies=[])]
    s['planning'].update(stakeholders=[], dependencies=[], contracts={}, tasks=[dict(id='W1', title='Human paper review')])
    s['reviewers'][0]['reviewer_id'] = reviewer
    s['scopes'] = [dict(id=scope, title='Invented packet structure; human review still required')]
    s['artifact'].update(scope_revisions={scope: '1'}, scope_prs={scope: ['CORE']})
    s['artifact']['prs'][0].update(
        title=title + ' packet', intent='Request human paper review only',
        patch='Invented paper packet summary; it proves nothing about astronomy, legibility or alt text',
        after_merge='No merge performed; paper planning only', intermediate_expectation='Default behavior unchanged; human paper review remains required')
    s['requirements'] = [dict(id='paper-review', scope=scope, seat='owner', approval_type='paper', evidence_kind='static_paper')]
    s['providers'] = [dict(id='static-paper-v1', kind='static_paper', scopes=['stack', scope], input={'assertions': []},
                           provenance='Invented packet structure check only; no legibility or alt-text verification')]
    return s


def prepare(output, observations=False):
    """Projects and configuration, and on request the invented observations that fill the inbox demo."""
    out = Path(output).resolve()
    if out.exists():
        raise ValueError('Refuse existing output directory')
    out.mkdir(parents=True)
    for name in ('inbox-config.json', 'inbox-signals.json'):
        (out / name).write_text((ROOT / 'examples' / name).read_text())
    config = configuration.load(out / 'inbox-config.json')
    for pid, project in config.projects.items():
        center = Center(project['journal_dir'], scenario=scenario(pid))
        # A structure check only. The human decision stays open.
        center.command('verify', dict(kind='static_paper', scope=PROJECTS[pid][1]), center.state()['version'])
    if observations:
        _observe(config)
    return out / 'inbox-config.json'


def _observe(config):
    clock = config.clock()
    store, by_source = Store(path_for(config.store_file, clock), clock), {}
    for o in json.loads((ROOT / 'examples/inbox-observations.json').read_text())['observations']:
        by_source.setdefault(o['source'], []).append(dict(o, version=contracts.content_version(o)))
    for source, observations in by_source.items():
        store.record_refresh(source, observations)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    print(prepare(parser.parse_args().output, observations=True))
