"""The checked starting point of a project, invented or your own. No importable code."""
import copy
import hashlib
import json
import math
import re
from clock import parse_time


class Invalid(ValueError):
    pass


def need(condition, message):
    if not condition:
        raise Invalid(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def text(value, field):
    need(isinstance(value, str) and 0 < len(value) <= 16000, field + ': nonempty string required')


def token(value, field):
    need(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', value) is not None, field + ': invalid identifier')


def number(value, field):
    need(type(value) in (int, float) and abs(value) <= 1e12, field + ': finite number required')


def unique(rows, field):
    need(isinstance(rows, list) and (field=='workstreams' or len(rows) <= 200), field + ': list required, at most 200 entries')
    for row in rows:
        need(isinstance(row, dict), field + ': object required')
        token(row.get('id'), field + '.id')
    ids = [x['id'] for x in rows]
    need(len(ids) == len(set(ids)), field + ': duplicate IDs')
    return set(ids)


def dag(ids, edges, label):
    graph = {k:set() for k in ids}
    for source, target in edges:
        need(source in ids and target in ids, label + ': unknown dependency')
        graph[target].add(source)
    done = set()
    while len(done) < len(ids):
        ready = {x for x in ids-done if graph[x] <= done}
        need(bool(ready), label + ': dependency cycle')
        done |= ready


def validate_artifact(art, scope_ids):
    need(isinstance(art, dict), 'artifact: object required')
    token(art.get('id'), 'artifact.id')
    text(art.get('author'), 'artifact.author')
    need(art.get('default_enabled') is False, 'artifact.default_enabled must be false (descriptive default)')
    ids = unique(art.get('prs'), 'artifact.prs')
    need(bool(ids), 'artifact requires at least one paper PR')
    for pr in art['prs']:
        for key in ('title','intent','patch','after_merge','intermediate_expectation'):
            text(pr.get(key), 'PR.' + key)
        need(isinstance(pr.get('prerequisites'),list), 'PR prerequisites list required')
    dag(ids, [(d,p['id']) for p in art['prs'] for d in p['prerequisites']], 'PRs')
    need(set(art.get('scope_revisions',{})) == scope_ids, 'artifact scope_revisions must cover declared scopes exactly')
    need(set(art.get('scope_prs',{})) == scope_ids, 'artifact scope_prs must cover declared scopes exactly')
    covered=set()
    for scope in scope_ids:
        text(art['scope_revisions'][scope], 'scope revision')
        selected=art['scope_prs'][scope]
        need(isinstance(selected,list) and selected and set(selected) <= ids, 'scope_prs requires valid PR IDs')
        covered.update(selected)
    need(covered == ids, 'Every PR must belong to a scope')


def validate_links(art):
    """Apart from validate_artifact, because older journals may hold anything here."""
    for pr in art['prs']:
        for key in ('pull_request','url'):
            if pr.get(key) is not None:
                text(pr[key], 'PR.' + key)
                need(bool(pr[key].strip()), 'PR.' + key + ' must not be blank')


FIELDS = {'schema_version','synthetic','project','workstreams','work_items','reviewers','planning','provenance'}
STACK_CONTENT = {'artifact','scopes','requirements','providers','decision_id'}
MAIN = 'main'  # The only stack of a schema_version 2 scenario.


def validate(raw):
    """Check a scenario. Version 2 describes one code stack; version 3 lists several under "stacks"."""
    s=copy.deepcopy(raw)
    need(isinstance(s,dict), 'Scenario object required')
    several=s.get('schema_version') == 3
    allowed=FIELDS | ({'stacks','plans','merge_links'} if several else STACK_CONTENT)
    need(set(s) <= allowed, 'Unknown top-level scenario fields: ' + str(set(s)-allowed))
    need(s.get('schema_version') in (2, 3) and type(s['schema_version']) is int and (s.get('synthetic') is True or several and s.get('synthetic') is False),
         'Only schema_version 2 or 3 is accepted, and version 2 must be synthetic')
    empty=s['synthetic'] is False  # Your own project may start with nothing in it.
    need(len(json.dumps(s,allow_nan=False).encode()) <= 1048576, 'Scenario exceeds 1 MiB')
    need(isinstance(s.get('project'),dict), 'project required')
    token(s['project'].get('id'), 'project.id')
    for key in ('title','objective'):
        text(s['project'].get(key), 'project.' + key)
    text(s.get('provenance'), 'scenario.provenance')
    ws=unique(s.get('workstreams'), 'workstreams')
    need(bool(ws) or empty, 'At least one workstream required')
    for w in s['workstreams']:
        text(w.get('title'),'workstream.title')
    items=unique(s.get('work_items'), 'work_items')
    for item in s['work_items']:
        text(item.get('title'),'work item title')
        need(item.get('workstream') in ws, 'Unknown workstream')
        need(isinstance(item.get('dependencies'),list), 'Work item dependencies required')
    dag(items, [(d,w['id']) for w in s['work_items'] for d in w['dependencies']], 'work items')
    validate_reviewers(s.get('reviewers'))
    if several:
        stacks=unique(s.get('stacks'), 'stacks')
        need(bool(stacks) or empty, 'At least one stack required')
        validate_planning(s.get('planning'),stacks)
        for stack in s['stacks']:
            validate_stack(stack,s['project']['id'],ws,s['reviewers'],s['planning'])
    else:
        validate_review_contract(s,s['reviewers'])
        validate_planning(s.get('planning'),{MAIN})
        validate_request_links(s,s['project']['id'],s['planning'])
    return s


def empty_project(pid, title, objective, today):
    """A project of your own with nothing in it yet. Plans, stacks and dates are added later."""
    return dict(schema_version=3,synthetic=False,provenance='Created empty on '+today,project=dict(id=pid,title=title,objective=objective),
                workstreams=[],work_items=[],reviewers=[],stacks=[],
                planning=dict(day=0,units='Days since '+today,milestones=dict(code_complete=None,launch=None),stakeholders=[],
                              capacity=None,contracts={},tasks=[],dependencies=[]))


def validate_reviewers(reviewers):
    unique(reviewers, 'reviewers')
    for reviewer in reviewers:
        text(reviewer.get('reviewer_id'),'reviewer identity')
        need(type(reviewer.get('generation')) is int and reviewer['generation'] >= 1, 'Reviewer generation must be positive')


def validate_stack(stack, project_id, workstreams, reviewers, planning):
    """Check one entry of "stacks": a title, an optional workstream and its own review contract."""
    need(isinstance(stack,dict), 'stack: object required')
    token(stack.get('id'),'stack.id')
    try:
        unknown=set(stack)-STACK_CONTENT-{'id','title','workstream','owner'}
        need(not unknown, 'unknown fields: '+', '.join(sorted(map(str,unknown))))
        text(stack.get('title'),'title')
        need(bool(stack['title'].strip()), 'title must not be blank')
        if stack.get('owner') is not None:
            text(stack['owner'],'owner')
            need(bool(stack['owner'].strip()), 'owner must not be blank')
        need(stack.get('workstream') is None or stack['workstream'] in workstreams, 'unknown workstream')
        validate_review_contract(stack,reviewers)
        validate_request_links(stack,project_id,planning)
    except Invalid as error:
        raise Invalid('Stack '+stack['id']+': '+str(error)) from None


def validate_review_contract(part, reviewers):
    """The artifact, scopes, requirements and providers of one stack."""
    scopes=unique(part.get('scopes'), 'scopes')
    need(bool(scopes), 'At least one scope required')
    seats={r['id'] for r in reviewers}
    validate_artifact(part.get('artifact'),scopes)
    validate_links(part['artifact'])
    unique(part.get('requirements'), 'requirements')
    for req in part['requirements']:
        need(req.get('scope') in scopes and req.get('seat') in seats, 'Requirement scope/seat unknown')
        need(req.get('approval_type') in {'paper','functional'}, 'Requirement approval_type must be paper or functional')
        need(req.get('evidence_kind') in {'static_paper','executable'}, 'Requirement evidence kind invalid')
        need(req['approval_type'] != 'functional' or req['evidence_kind']=='executable', 'Functional approval requires executable evidence')
    unique(part.get('providers'), 'providers')
    for p in part['providers']:
        need(p.get('kind') in {'static_paper','executable'}, 'Provider evidence kind invalid')
        need(isinstance(p.get('scopes'),list) and p['scopes'] and set(p['scopes']) <= scopes|{'stack'}, 'Provider scopes invalid')
        need(isinstance(p.get('input'),dict), 'Provider inline JSON input required; no paths or code')
        text(p.get('provenance'),'provider provenance')
    if 'decision_id' in part:
        token(part['decision_id'],'decision_id')


def validate_request_links(part, project_id, planning):
    for req in part['requirements']:
        if 'request_link' not in req:continue
        link=req['request_link']
        need(isinstance(link,dict) and set(link)=={'project_id','stakeholder_id','scope','revision'}, 'request_link requires exact project_id, stakeholder_id, scope, revision')
        for key,value in link.items():token(value,'request_link.'+key)
        need(link['project_id']==project_id, 'request_link cross-project binding')
        need(link['scope']==req['scope'], 'request_link scope mismatch')
        need(link['revision']==part['artifact']['id'], 'request_link revision mismatch')
        matches=[x for x in planning.get('stakeholders',[]) if x['id']==link['stakeholder_id']]
        need(len(matches)==1, 'request_link stakeholder missing or ambiguous')
        text(matches[0].get('requester'),'linked stakeholder.requester')
        need(bool(matches[0]['requester'].strip()), 'linked stakeholder.requester must be explicit')


def stack_list(scenario):
    """The stacks of a validated scenario, in one shape whatever its version."""
    if scenario['schema_version']==3:
        return copy.deepcopy(scenario['stacks'])
    return [dict({k:copy.deepcopy(scenario[k]) for k in STACK_CONTENT if k in scenario},
                 id=MAIN,title=scenario['project']['title'],workstream=None)]


def validate_planning(p, stacks, recorded=None):
    """stacks holds the IDs of the project's code stacks, which tasks, estimates and capacity may name.

    recorded is the planning already in the journal. What it holds was accepted by the rules of its time,
    so newer rules apply only to what changes.
    """
    recorded=recorded or {}
    need(isinstance(p,dict), 'planning object required')
    number(p.get('day'),'planning.day')
    text(p.get('units'),'planning.units')
    need(isinstance(p.get('milestones'),dict) and {'code_complete','launch'} <= set(p['milestones']), 'Explicit code_complete and launch milestones required (null means unset)')
    for key in ('code_complete','launch'):
        if p.get('milestones',{}).get(key) is not None:
            number(p['milestones'][key], 'milestone.'+key)
    for x in p.get('stakeholders',[]):
        token(x.get('id'),'stakeholder.id')
        text(x.get('question'),'stakeholder.question')
        if 'requester' in x:
            text(x['requester'],'stakeholder.requester')
            need(bool(x['requester'].strip()), 'stakeholder.requester must be explicit')
        if x.get('needed_by_label') is not None:
            text(x['needed_by_label'],'stakeholder.needed_by_label')
            need(bool(x['needed_by_label'].strip()), 'stakeholder.needed_by_label must be explicit')
        if x.get('expected_by_label') is not None and x not in recorded.get('stakeholders',[]):
            text(x['expected_by_label'],'stakeholder.expected_by_label')
        for k in ('needed_by','expected_by','touch_sent'):
            number(x.get(k),'stakeholder.'+k)
        need(x.get('status') in {'waiting','answered'}, 'Stakeholder status invalid')
        for k in ('holder','answer'):
            if x.get(k) is not None:
                text(x[k],'stakeholder.'+k)
                need(bool(x[k].strip()), 'stakeholder.'+k+' must be explicit')
        if x.get('needed_at') is not None:
            try:
                parse_time(x['needed_at'],'stakeholder.needed_at')
            except (ValueError,OverflowError) as error:
                raise Invalid(str(error)) from None
    need('capacity' in p, 'planning.capacity required (null means none)')
    cap=p['capacity']
    if cap is not None:
        validate_capacity(cap,stacks)
    need(isinstance(p.get('contracts',{}),dict), 'planning.contracts: object required')
    for name,revision in p.get('contracts',{}).items():
        if recorded.get('contracts',{}).get(name)!=revision:text(revision,'contract revision of '+name)
    tasks=unique(p.get('tasks'), 'planning.tasks')
    accepted=[(t['id'],t.get('stack')) for t in recorded.get('tasks',[])]
    for task in p['tasks']:
        need(task.get('stack') is None or (task['id'],task['stack']) in accepted or isinstance(task['stack'],str) and task['stack'] in stacks, 'Planning task names an unknown stack')
    for e in p.get('dependencies',[]):
        need(e.get('source') in tasks and e.get('target') in tasks, 'Planning edge names unknown task')
        need(e.get('type') in {'can_build_against','must_land_before'}, 'Planning edge type invalid')
        need(type(e.get('speculative')) is bool, 'Planning edge must declare speculation')
        if e['speculative']:
            need(e.get('contract') in p.get('contracts',{}), 'Speculative edge requires configured contract')
            text(e.get('consumed_revision'),'consumed contract revision')
    dag(tasks, [(e['source'],e['target']) for e in p.get('dependencies',[]) if e['type']=='must_land_before'], 'planning land dependencies')
    # Forecast inputs are optional; absence produces no forecast rather than toy defaults.
    if p.get('estimates') is not None:
        need(not p.get('stack_estimates'), 'Give either estimates for the whole project or stack_estimates, not both')
        validate_estimates(p['estimates'])
    if p.get('stack_estimates') is not None:
        need(isinstance(p['stack_estimates'],dict) and set(p['stack_estimates']) <= set(stacks), 'stack_estimates names an unknown stack')
        for est in p['stack_estimates'].values():
            validate_estimates(est)


def validate_capacity(cap, stacks):
    """A block of time that a named reviewer offered."""
    need(isinstance(cap,dict), 'planning.capacity: object or null required')
    need(cap.get('status') in {'proposed','offered','confirmed','withdrawn','missed'}, 'Capacity status invalid')
    text(cap.get('owner'),'capacity owner')
    text(cap.get('offer_id'),'capacity offer_id')
    number(cap.get('latest_confirmation'),'capacity latest confirmation')
    window=cap.get('window',{})
    for k in ('start','end'):
        number(window.get(k),'capacity window '+k)
    need(window['start'] < window['end'], 'Window start must precede end')
    text(window.get('scope'),'capacity scope')
    if 'stacks' in window:
        need(isinstance(window['stacks'],list) and window['stacks'] and all(isinstance(x,str) and x in stacks for x in window['stacks']), 'Capacity window names an unknown stack')


def validate_estimates(est):
    need(isinstance(est,dict), 'estimates: object required')
    for k in ('agent_ready','hours_per_day','launch_prep_days'):
        number(est.get(k),'estimate.'+k)
    need(est['hours_per_day'] > 0, 'hours_per_day must be positive')
    for mode in ('ordinary','accelerated'):
        need(isinstance(est.get(mode),dict), 'Explicit mode estimates required')
        for key in ('owner_wait','reviewer_wait','revision_wait','hands_on_hours'):
            r=est[mode].get(key)
            need(isinstance(r,list) and len(r)==2, 'Estimate ranges require two values')
            for n in r: number(n,'estimate range')
            need(0 <= r[0] <= r[1], 'Estimate ranges must be ordered and nonnegative')


def scope_digest(scenario, art, scope):
    if scope=='stack':
        return digest(art)
    return digest(dict(project=scenario['project']['id'],scope=scope,revision=art['scope_revisions'][scope],
                       prs=[p for p in art['prs'] if p['id'] in art['scope_prs'][scope]]))
