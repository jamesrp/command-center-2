"""Small independent normalized inputs for rule tests, separate from the demo."""
import json
from pathlib import Path
from center import Center
ROOT=Path(__file__).resolve().parent

def prepare_case(output):
    out=Path(output);out.mkdir(parents=True,exist_ok=False)
    config=dict(version=1,actor='Test coordinator',as_of='2042-03-10T10:00:00Z',github_base='https://git.example.test',allowed_link_hosts=['git.example.test','docs.example.test','threads.example.test'],signal_file='signals.json',projects=[])
    for pid,priority in [('alpha','P0'),('beta','ancillary'),('gamma','ancillary'),('delta','P1')]:
        sc=json.loads((ROOT/'examples/shell.json').read_text());sc['project'].update(id=pid,title=pid+' test project')
        sc['planning'].update(stakeholders=[],dependencies=[],contracts={});sc['reviewers'][0]['reviewer_id']='Reviewer '+pid
        center=Center(out/pid,scenario=sc)
        center.command('verify',dict(kind='executable',scope='shell-roundtrip'),center.state()['version'])
        config['projects'].append(dict(id=pid,priority=priority,journal_dir=pid,local_operations=False))
    (out/'config.json').write_text(json.dumps(config));(out/'signals.json').write_text(json.dumps(dict(version=1,signals=[])))
    return out/'config.json'

def signal(kind,sid,project='alpha',origin='inferred',facts=None,gate=False):
    row=dict(id=sid,kind=kind,project_id=project,revision='C',owner='Test coordinator',ask_origin=origin,observed_at='2042-03-10T09:30:00Z',expires_at='2042-03-10T12:00:00Z',why_now='A supplied test condition requires inspection.',consequence='The scoped test question remains open.',next_move='Inspect the exact test evidence.',facts=facts or {},evidence=[dict(kind='thread',id=sid+'-receipt')])
    if gate:row.update(requirement_id='shell-functional',scope='shell-roundtrip',seat='owner')
    return row

def review_signal():
    row=signal('review','review-notice',facts=dict(primary_reviewer_out=True),gate=True)
    row.update(decision_identity='review-round',reviewer_id='Reviewer alpha',reviewer_generation=1)
    return row

def decision_signal():return signal('build_decision','scope-question',origin='explicit',facts=dict(status='pending'))
def bounded_signal():return signal('bounded_review','bounded-ask',project='beta',origin='explicit',facts=dict(status='unstarted',unblocks_team=True),gate=True)
def redirect_signal():return signal('redirect','contact-query',project='gamma',origin='explicit',facts=dict(status='pending'))
def wait_signal():return signal('dependency','quiet-dependency',facts=dict(status='waiting',nudge_at='2042-03-10T15:00:00Z',latest_useful='2042-03-10T17:00:00Z',required_response=False))
def check_signal():return signal('work_check','conditional-check',facts=dict(status='possible_stall',material=None))
