"""Local command center: record facts and review readiness, never execute release."""
import copy
import functools
from pathlib import Path
from replay import Journal, JournalDamaged
import legacy_reader
import merge_order
import planning
import providers
import pull_requests
from scenario import Invalid, digest, need, scope_digest, stack_list, token, validate, validate_artifact, validate_links, validate_planning, validate_reviewers, validate_stack

Rejected=Invalid
# Commands about one code stack. The rest concern the whole project.
STACK_COMMANDS={'verify','declare_provider_input','reviewability','respond','supersede','make_packet','record_approval',
                'record_merge','reshape','edit_revision','record_launch_observation','close_stack','reopen_stack'}
ROOT=Path(__file__).resolve().parent


def _provenance(value, synthetic):
    need(isinstance(value,dict), 'Provenance object required')
    for k in ('source','observer','observed_at'):
        need(isinstance(value.get(k),str) and value[k].strip(), 'Provenance '+k+' required')
    kind='synthetic_external_observation' if synthetic else 'external_observation'
    need(value.get('classification')==kind, 'Provenance classification must be '+kind+' in this project')
    return copy.deepcopy(value)


def _import(scenario):
    """Validate a whole scenario, including the plans that merge_order.py checks."""
    checked=validate(scenario)
    if checked['schema_version']==3:
        plans=checked.get('plans',[])
        need(isinstance(plans,list),'plans: list required')
        plans=checked['plans']=[merge_order.validate_plan(p) for p in plans]
        need(len({p['id'] for p in plans})==len(plans),'plans: duplicate IDs')
        merge_order.validate_containers({p['id'] for p in plans},{x['id'] for x in checked['stacks']})
        links=checked.setdefault('merge_links',[])
        need(isinstance(links,list),'merge_links: list required')
        for link in links:
            need(isinstance(link,dict) and set(link)=={'before','after','reason'},'merge_links: before, after and reason required')
            merge_order.reference(link['before'],'merge_links.before');merge_order.reference(link['after'],'merge_links.after')
            _reason(link)
    return checked


def _known(base, ref):
    """Whether ref names a recorded stack, plan, or an item in one."""
    container,_,item=ref.partition('/')
    if container in base['all_stacks']:
        t=base['all_stacks'][container];ids={p['id'] for p in t['artifacts'][t['current_revision']]['prs']}
    elif container in base['plans']:ids={i['id'] for i in base['plans'][container]['items']}
    else:return False
    return not item or item in ids


def _reason(payload):
    need(isinstance(payload.get('reason'),str) and bool(payload['reason'].strip()),'Reason required')


def _ran_out(cap, day):
    """Whether an offered or confirmed block of review time has passed. cap is None when nobody offered one."""
    return cap is not None and (cap['status'] in {'proposed','offered'} and day>cap['latest_confirmation'] or cap['status']=='confirmed' and day>cap['window']['end'])


def damage_if_unreadable(read):
    """Records that parse as JSON but do not fit together are damage, not a crash."""
    @functools.wraps(read)
    def checked(*args,**named):
        try:
            return read(*args,**named)
        except (KeyError,TypeError,AttributeError,IndexError) as error:
            raise JournalDamaged('This project\'s journal holds a record that does not make sense ('+type(error).__name__+': '+str(error)+'). The file was not changed.') from error
    return checked


@damage_if_unreadable
def project(events):
    first=next((e for e in events if e['kind']=='cc_scenario_imported'),None)
    if first is None:
        old=legacy_reader.project(events)
        old.update(read_only=True,legacy=True,code_status='merged' if old.get('artifacts') and len(old['merges'].get(old['current_revision'],[]))==len(old['artifacts'][old['current_revision']]['prs']) else 'not_merged',
                   launch_review=dict(status='blocked',reasons=['Legacy untyped records are historical only; import a v2 scenario into a fresh directory']),
                   rollout=dict(status='not_launched',basis='No typed external launch observation. Legacy mock activation is not a launch fact.'),discrepancies=[])
        return old
    sc=copy.deepcopy(first['scenario'])
    s=dict(version=len(events),legacy=False,read_only=False,imported_scenario=sc,scenario_digest=digest(sc),project=sc['project'],
           reviewers={r['id']:copy.deepcopy(r) for r in sc['reviewers']},planning=copy.deepcopy(sc['planning']),
           sessions={},attempts={},draft=None,plans={p['id']:p for p in copy.deepcopy(sc.get('plans',[]))},merge_links=[dict(l,id=first['id']) for l in sc.get('merge_links',[])],plan_events={},
           all_stacks={x['id']:new_stack(x) for x in stack_list(sc)})
    only=next(iter(s['all_stacks']),None)
    s['dependency_versions']={x['id']:first['id'] for x in s['planning'].get('stakeholders',[])}
    for e in events:
        k=e['kind']
        # Records from before a project could hold several stacks do not name one.
        t=s['all_stacks'].get(e.get('stack',only))
        if k=='cc_v2_provider_input': t['provider_inputs'].setdefault(e['revision'],{}).setdefault(e['scope'],{})[e['provider_id']]=copy.deepcopy(e)
        elif k=='cc_v2_evidence': t['evidence'][e['evidence']['id']]=copy.deepcopy(e['evidence'])
        elif k=='cc_v2_reviewability': t['reviewability'][e['revision']]=copy.deepcopy(e['review'])
        elif k=='cc_v2_artifact': t['artifacts'][e['artifact']['id']]=copy.deepcopy(e['artifact']);t['current_revision']=e['artifact']['id'];t['links']=copy.deepcopy(e.get('links',{}))
        elif k=='cc_v2_pull_requests':
            t['links'].update(e['links']);s['plan_events'].update({e['stack']+'/'+x:e['id'] for x in e['links']})
        elif k=='cc_v2_paper_response':
            t['decisions'][e['decision']]['status']=e['response']
            if e['response']=='approved': t['paper_approvals'][e['revision']]=copy.deepcopy(e)
        elif k=='cc_v2_supersession':
            t['decisions'][e['old']].update(status='superseded',replacement=e['decision']['id'],reason=e['reason'])
            t['decisions'][e['decision']['id']]=copy.deepcopy(e['decision'])
        elif k=='cc_v2_packet': t['packets'][e['packet']['id']]=copy.deepcopy(e['packet'])
        elif k=='cc_v2_approval': t['approvals'].append(copy.deepcopy(e['approval']))
        elif k=='cc_v2_merge_fact': t['merges'].setdefault(e['revision'],{})[e['pr']]=copy.deepcopy(e)
        elif k=='cc_v2_launch_fact': t['observations'].append(copy.deepcopy(e))
        elif k=='cc_v2_stack':
            s['all_stacks'][e['definition']['id']]=new_stack(copy.deepcopy(e['definition']))
            s['reviewers'].update({r['id']:copy.deepcopy(r) for r in e['reviewers']})
        elif k=='cc_v2_stack_closed': t['closed']=dict(outcome=e['outcome'],absorbed_by=e['absorbed_by'],reason=e['reason'])
        elif k=='cc_v2_stack_reopened': t.update(closed=None,reopened=e['id'])
        elif k=='cc_v2_plan':
            pid=e['plan']['id'];old=s['plans'].get(pid,{});known={i['id']:i for i in old.get('items',[])}
            for item in e['plan']['items']:
                if known.get(item['id'])!=item or old['owner']!=e['plan']['owner']:s['plan_events'][pid+'/'+item['id']]=e['id']
            s['plans'][pid]=copy.deepcopy(e['plan'])
        elif k=='cc_v2_plan_items':
            for item in s['plans'][e['plan']]['items']:
                if item['id'] in e['items']:item.update(copy.deepcopy(e['changes']));s['plan_events'][e['plan']+'/'+item['id']]=e['id']
        elif k=='cc_v2_merge_link':
            s['plan_events'][e['after']]=e['id']
            s['merge_links']=[x for x in s['merge_links'] if (x['before'],x['after'])!=(e['before'],e['after'])]
            if not e['removed']:s['merge_links'].append(dict(before=e['before'],after=e['after'],reason=e['reason'],id=e['id']))
        elif k=='cc_v2_reviewer': s['reviewers'][e['reviewer']['id']]=copy.deepcopy(e['reviewer'])
        elif k=='cc_v2_planning':
            old={x['id']:x for x in s['planning'].get('stakeholders',[])}
            s['planning']=copy.deepcopy(e['planning'])
            # The event that last changed a dependency, so asking again after an answer counts as new.
            s['dependency_versions'].update({x['id']:e['id'] for x in s['planning'].get('stakeholders',[]) if x!=old.get(x['id'])})
        elif k=='cc_v2_draft': s['draft']=copy.deepcopy(e['draft'])
        elif k=='cc_v2_session': s['sessions'][e['session']['id']]=copy.deepcopy(e['session'])
        elif k=='cc_v2_attempt': s['attempts'][e['attempt']['id']]=copy.deepcopy(e['attempt'])
        elif k=='cc_v2_attempt_observation': s['attempts'][e['attempt']].update(copy.deepcopy(e['observation']))
    return s


def new_stack(definition):
    """One code stack's own state. Nothing recorded for one stack can count for another."""
    a=definition['artifact'];did=definition.get('decision_id','D1')
    return dict(definition=definition,closed=None,reopened=0,links={},artifacts={a['id']:a},current_revision=a['id'],
                evidence={},provider_inputs={},reviewability={},approvals=[],paper_approvals={},packets={},merges={},observations=[],
                decisions={did:dict(id=did,revision=a['id'],type='paper',status='pending')})


# Where a stack's state would be, in a project that has none yet.
NO_STACK=dict(stack=None,stack_title=None,owner=None,closed=None,artifacts={},current_revision=None,evidence={},provider_inputs={},reviewability={},approvals=[],
              paper_approvals={},packets={},merges={},observations=[],decisions={},discrepancies=[],code_status='no_code',code_basis='No code stack is recorded yet',
              launch_review=dict(status='no_code',reasons=[],gates=[]),rollout=dict(status='not_launched',observation=None,basis='No code stack is recorded yet'))


def focus(s, stack=None):
    """The project with one stack's state at the top level: the shape that review rules work on."""
    if s.get('legacy'):return s
    if not s['all_stacks'] and stack is None:return dict(s,**NO_STACK,scenario=dict(s['imported_scenario'],reviewers=list(s['reviewers'].values())))
    first=next(iter(s['all_stacks']),None)
    if stack is None:stack=next((k for k,v in s['all_stacks'].items() if not v['closed']),first)
    need(isinstance(stack,str) and stack in s['all_stacks'],'Unknown code stack')
    own=s['all_stacks'][stack];definition=own['definition'];sc=s['imported_scenario']
    if stack!=first or sc['schema_version']!=2:
        sc=dict({k:v for k,v in sc.items() if k!='stacks'},reviewers=list(s['reviewers'].values()),
                **{k:definition[k] for k in ('artifact','scopes','requirements','providers')})
    return dict(s,stack=stack,stack_title=definition['title'],owner=definition.get('owner') or definition['artifact']['author'],scenario=sc,**{k:v for k,v in own.items() if k!='definition'})


def evidence_ok(s,e,revision,scope,kind):
    a=s['artifacts'][revision]
    return bool(e and e['status']=='passed' and e['kind']==kind and e['scope']==scope and e['artifact_revision']==revision
                and e['artifact_digest']==digest(a) and e['scope_digest']==scope_digest(s['scenario'],a,scope)
                and e.get('runner','none')!='none')


def _gate_version(s, revision, req, status, reviewer, dispositions):
    """Changes when this gate does, and never repeats: approvals, evidence and generations only accumulate."""
    evidence=sorted(e['id'] for e in s['evidence'].values()
                    if e['artifact_revision']==revision and e['scope']==req['scope'] and e['kind']==req['evidence_kind'])
    parts=[revision,req['id'],status,reviewer,dispositions[-1]['id'] if dispositions else None,evidence]
    return digest(parts+([s['reopened']] if s['reopened'] else []))[:20]


def readiness(s, revision=None):
    rev=revision or s['current_revision'];a=s['artifacts'][rev];reasons=[];gates=[]
    if len(s['merges'].get(rev,{}))!=len(a['prs']): reasons.append('Code merge observations are incomplete for '+rev)
    for req in s['scenario']['requirements']:
        active=s['reviewers'][req['seat']];valid=[]
        candidates=[ap for ap in s['approvals'] if ap['revision']==rev and ap['scope']==req['scope'] and ap['seat']==req['seat']
                    and ap['approval_type']==req['approval_type'] and ap['reviewer_id']==active['reviewer_id'] and ap['reviewer_generation']==active['generation']]
        if candidates:
            ap=candidates[-1]  # A later withheld disposition revokes an earlier approval.
            packet=s['packets'].get(ap['packet_id'],{})
            if (ap['status']=='approved' and packet.get('reviewer_generation')==active['generation']
                and packet.get('scope_digest')==scope_digest(s['scenario'],a,req['scope'])
                and any(evidence_ok(s,s['evidence'].get(eid),rev,req['scope'],req['evidence_kind']) for eid in ap['evidence_ids'])):
                valid.append(ap)
        evidence=any(evidence_ok(s,e,rev,req['scope'],req['evidence_kind']) for e in s['evidence'].values())
        status='satisfied' if valid else 'blocked'
        disposition=candidates[-1]['status'] if candidates else 'missing'
        approval_wording=('withheld '+req['approval_type']+' approval' if disposition=='withheld' else
                          'missing '+req['approval_type']+' approval' if disposition=='missing' else
                          req['approval_type']+' approval not valid for exact scoped evidence')
        approval_summary=(req['approval_type']+' approval satisfied' if valid else approval_wording)+' from '+active['reviewer_id']+' generation '+str(active['generation'])+' for '+req['scope']+' @ '+rev
        if not valid:
            reasons.append(req['id']+': '+approval_summary+('; reason: '+candidates[-1]['reason'] if disposition=='withheld' else ''))
        if not evidence: reasons.append(req['id']+': missing exact '+req['evidence_kind']+' evidence for '+req['scope'])
        gates.append(dict(req,version=_gate_version(s,rev,req,status,active,candidates),status=status,approval_summary=approval_summary,active_reviewer=copy.deepcopy(active),evidence_present=evidence,latest_disposition=candidates[-1]['status'] if candidates else 'missing',latest_reason=candidates[-1]['reason'] if candidates else '',latest_approval_id=candidates[-1]['id'] if candidates else None))
    return dict(status='blocked' if reasons else 'ready',reasons=reasons,gates=gates,
                meaning='Local launch-review readiness only; not authorization to deploy and not an external rollout fact')


def _change(c, pr):
    keys=('id','title','intent','patch','prerequisites','after_merge','intermediate_expectation')
    return dict({k:pr[k] for k in keys},**merge_order.linked(c,pr))


def _gate_contents(c, gate):
    """The pull requests in a gate's scope, and the results that count for it now. Nothing records when a check ran."""
    art=c['artifacts'][c['current_revision']]
    return dict(changes=[_change(c,pr) for pr in art['prs'] if pr['id'] in art['scope_prs'][gate['scope']]],
                evidence=[dict(id=e['id'],kind=e['kind'],observed_at=None,summary=' '.join([*(x['name']+'.' for x in e['checks']),e.get('limitation') or '']).strip())
                          for e in c['evidence'].values() if evidence_ok(c,e,c['current_revision'],gate['scope'],gate['evidence_kind'])])


def _summary(c, plan, merged):
    rev=c['current_revision']
    return dict(id=c['stack'],title=c['stack_title'],owner=c['owner'],closed=c['closed'],workstream=c['all_stacks'][c['stack']]['definition'].get('workstream'),revision=rev,
                code_status=c['code_status'],merged=merged,prs=len(c['artifacts'][rev]['prs']),
                review_status=c['launch_review']['status'],gates=c['launch_review']['gates'],rollout_status=c['rollout']['status'],
                discrepancies=c['discrepancies'],
                changed_interfaces=[x for x in plan['exposure']['consumers'] if x['stack']==c['stack']])


def _merged(contexts, order):
    """How many of each stack's pull requests are merged. When a source reports them, it decides whether the code is merged.

    Launch review still needs each merge recorded for the exact revision, so its reasons stay.
    """
    count={}
    for c in contexts:
        rows=[i for i in order['items']+order['finished'] if i['container']==c['stack']]
        count[c['stack']]=sum(i['status']=='merged' for i in rows);sources=sorted({i['source'] for i in rows if i['source']})
        if sources and not c['closed']:
            c['code_status']='merged' if count[c['stack']]==len(rows) else 'not_merged'
            c['code_basis']='Reported by '+' and '.join(sources)+'. Launch review counts only merges recorded here for the exact revision.'
    return count


class Center:
    def __init__(self,directory,scenario=None,create=True,observations=()):
        """observations are what sources report now. They fill plan items in view() and are never written to the journal."""
        self.reported=pull_requests.Reported(observations);self.directory=Path(directory);self.journal=Journal(self.directory)
        existing=self.journal.read() if self.directory.exists() else {'events':[]}
        if existing['events']:
            current=project(existing['events'])
            if scenario is not None:
                checked=_import(scenario)
                need(not current['legacy'] and digest(checked)==current['scenario_digest'], 'Existing run cannot be overwritten by another scenario')
            need(current.get('project') is not None, 'Not a dashboard journal; baseline replay remains separate')
            return
        need(create,'No saved dashboard state at this path')
        checked=_import(scenario if scenario is not None else __import__('json').loads((ROOT/'examples/shell.json').read_text()))
        self.directory.mkdir(parents=True,exist_ok=True)
        with self.journal.transaction(0) as tx:
            need(not tx.state['events'],'Run was initialized concurrently')
            tx.emit('cc_scenario_imported',scenario=checked,scenario_digest=digest(checked),contract='synthetic-v2' if checked['synthetic'] else 'own-v3')

    def state(self, stack=None):
        # Read-only projections do not create locks, migrate or append legacy records.
        return focus(project(self.journal.read()['events']),stack)

    def history(self, before=None, limit=100):
        """Newest records first, a page at a time. The rest of the state never carries them."""
        events=self.journal.read()['events']
        end=len(events) if before is None else max(0,min(before-1,len(events)))
        start=max(0,end-limit)
        rows=[dict(id=e['id'],kind=e['kind'],stack=e.get('stack'),revision=e['revision'] if isinstance(e.get('revision'),str) else None,
                   reason=e['reason'] if isinstance(e.get('reason'),str) else None) for e in reversed(events[start:end])]
        return dict(total=len(events),events=rows,before=rows[-1]['id'] if start else None)

    @damage_if_unreadable
    def view(self, stack=None, gate_contents=False):
        """The project with one stack in full, the others in summary. gate_contents adds what each gate's reviewer would read."""
        base=project(self.journal.read()['events']);s=focus(base,stack)
        if s['legacy']: return s
        contexts=[self._reviewed(focus(base,x)) for x in base['all_stacks']]
        s=next((c for c in contexts if c['stack']==s['stack']),s)
        s['merge_order']=merge_order.build(contexts,base['plans'],base['merge_links'],self.reported,base['plan_events'])
        merged=_merged(contexts,s['merge_order'])
        s['planning_view']=planning.view(s['planning'],contexts,s['merge_order']['problems'])
        s['stacks']=[_summary(c,s['planning_view'],merged[c['stack']]) for c in contexts]
        if gate_contents:
            for c,row in zip(contexts,s['stacks']):
                row['pull_requests']=[_change(c,pr) for pr in c['artifacts'][c['current_revision']]['prs']]
                row['gates']=[dict(g,**_gate_contents(c,g)) for g in row['gates']]
        s['workstreams']={w['id']:w for w in s['scenario']['workstreams']}
        s['work_items']={w['id']:w for w in s['scenario']['work_items']}
        s['evidence_views']=[dict(e,relationship='current exact content' if e['artifact_revision']==s['current_revision'] and e['artifact_digest']==digest(s['artifacts'][s['current_revision']]) else 'historical / stale for current revision') for e in s['evidence'].values()]
        del s['all_stacks'],s['imported_scenario'],s['plans'],s['merge_links'],s['plan_events']
        return s

    @staticmethod
    def _reviewed(s):
        """Add what the recorded facts mean for this stack: merged, ready for launch review, and launched are separate."""
        rev=s['current_revision'];a=s['artifacts'][rev]
        s['code_status']='merged' if len(s['merges'].get(rev,{}))==len(a['prs']) else 'not_merged'
        s['code_basis']='Merges recorded here'+(' as synthetic paper facts' if s['imported_scenario'].get('synthetic',True) else '')+'; this app merged nothing'
        s['launch_review']=readiness(s)
        if s['closed']:  # Ending a stack is not a failure, so it stops asking for merges and approvals.
            s['code_status']='closed'
            s['code_basis']='This stack was '+('absorbed by other work' if s['closed']['outcome']=='absorbed' else 'closed')+': '+s['closed']['reason']
            s['launch_review'].update(status='closed',reasons=[],gates=[])
        current=s['observations'][-1] if s['observations'] else None
        s['rollout']=dict(status=current['status'] if current else 'not_launched',observation=current,
            basis='Recorded external observation, not an application release command' if current else 'No external launch observation recorded; this does not prove an external launch could not have happened')
        s['discrepancies']=[]
        if current and current['status']=='launched':
            if current['revision']!=rev: s['discrepancies'].append('External launch observation names another or unknown revision: '+current['revision'])
            if s['launch_review']['status']!='ready': s['discrepancies'].append('External launch observed while local launch-review readiness is blocked')
            s['discrepancies']+=current.get('discrepancies_at_observation',[])
        return s

    def _kept_links(self, s, old, new):
        """Which links go on to a new revision. A changed pull request whose real one has already merged is new work, so it starts unlinked."""
        before={p['id']:p for p in old['prs']};kept={}
        for pr in new['prs']:
            was=before.get(pr['id'])
            if was is None or any(pr.get(k)!=was.get(k) for k in ('pull_request','url')):continue  # Its own content says which one it is.
            found=self.reported.find(merge_order.linked(s,was))
            if found and found['status']=='merged' and not merge_order.unchanged(pr,was):kept[pr['id']]=None
            elif pr['id'] in s['links']:kept[pr['id']]=s['links'][pr['id']]
        return kept

    def command(self,action,payload,expected_version):
        need(not self.state().get('read_only'), 'Legacy state is read-only; import a v2 scenario into a fresh run')
        need(action not in {'mock_activate','activate','deploy','launch','mock_merge'}, 'No release or merge executor exists. Record an external observation with provenance instead.')
        stack=payload.get('stack')
        with self.journal.transaction(0) as tx:
            base=project(tx.state['events']);s=focus(base,stack)
            need(type(expected_version) is int and expected_version==s['version'],'Stale response: the project changed first, so nothing was recorded. Check the latest facts and try again')
            stacks=base['all_stacks'];provenance=functools.partial(_provenance,synthetic=base['imported_scenario'].get('synthetic',True))
            if action in STACK_COMMANDS:
                need(bool(stacks),'This project has no code stack yet')
                need(stack is not None or len(stacks)==1,'This project has several code stacks; name the stack')
                need(not s['closed'] or action in {'reopen_stack','record_launch_observation'},'This stack is closed; reopen it first')
            emit=lambda kind,**data:tx.emit(kind,stack=s['stack'],**data)
            rev=payload.get('revision',s['current_revision'])
            if action=='record_launch_observation':
                need(isinstance(rev,str) and rev, 'Observed revision is required, even if unknown locally')
                need(payload.get('status') in {'launched','not_launched','unknown'}, 'Choose an explicit observed launch status: launched, not_launched or unknown')
                prov=provenance(payload.get('provenance'))
                discrepancy=[]
                if payload['status']=='launched' and (rev not in s['artifacts'] or readiness(s,rev)['status']!='ready'):
                    discrepancy=['Local readiness/evidence was missing when the external launch fact was recorded']
                emit('cc_v2_launch_fact',revision=rev,status=payload['status'],provenance=prov,discrepancies_at_observation=discrepancy)
            else:
                if action in STACK_COMMANDS:need(rev in s['artifacts'],'Unknown artifact revision')
                else:rev=s['current_revision']
                a=s['artifacts'].get(rev);sc=s['scenario'];scope=payload.get('scope','stack')
                need(action not in STACK_COMMANDS or scope=='stack' or scope in a['scope_revisions'],'Unknown relevant scope')
                if action=='verify':
                    kind=payload.get('kind')
                    need(kind in {'static_paper','executable'}, 'Declare static_paper or executable evidence explicitly')
                    ev=providers.run(sc,a,kind,scope,s['provider_inputs'].get(rev,{}).get(scope,{}));ev['id']='E'+str(s['version']+1)
                    emit('cc_v2_evidence',evidence=ev)
                elif action=='declare_provider_input':
                    decl=next((p for p in sc['providers'] if p['id']==payload.get('provider_id') and scope in p['scopes']),None)
                    need(decl is not None,'Provider must already be declared for this scope')
                    need(payload.get('artifact_digest')==digest(a),'Provider input names a stale/mismatched artifact')
                    need(isinstance(payload.get('input'),dict),'Inline JSON provider input required')
                    emit('cc_v2_provider_input',revision=rev,scope=scope,provider_id=decl['id'],input=copy.deepcopy(payload['input']),artifact_digest=digest(a),provenance=provenance(payload.get('provenance')))
                elif action=='reviewability':
                    packets=[{k:p[k] for k in ('id','title','intent','patch','prerequisites','after_merge','intermediate_expectation')} for p in a['prs']]
                    emit('cc_v2_reviewability',revision=rev,review=dict(status='packet_complete',artifact_digest=digest(a),packets=packets,
                        provenance='Local structural packet check only; no human endorsement or domain-specific rubric inferred from shape',issues=[]))
                elif action=='respond':
                    d=s['decisions'].get(payload.get('decision'))
                    need(d and d['revision']==rev,'Wrong revision: decision remains bound to its recorded artifact')
                    need(d['status']=='pending','Stale decision: already answered or superseded')
                    need(payload.get('response') in {'approved','rejected'},'Paper decision response invalid')
                    if payload['response']=='approved':
                        need(s['reviewability'].get(rev,{}).get('artifact_digest')==digest(a),'Exact reviewability packet is missing')
                        need(any(evidence_ok(s,e,rev,'stack','static_paper') for e in s['evidence'].values()),'Exact fresh static paper evidence is missing; no unrelated fallback')
                    emit('cc_v2_paper_response',decision=d['id'],revision=rev,response=payload['response'],approval_type='paper',reason=payload.get('reason','Explicit paper-only decision'))
                elif action=='supersede':
                    old=s['decisions'].get(payload.get('decision'))
                    need(old and old['status']!='superseded','Decision missing or already superseded')
                    need(rev==s['current_revision'] and rev!=old['revision'],'Replacement must name the new current revision')
                    need(bool(payload.get('reason','').strip()),'Explicit supersession reason required')
                    key=payload.get('new_decision','D'+str(s['version']+1));token(key,'new decision')
                    need(key not in s['decisions'],'Duplicate decision ID')
                    emit('cc_v2_supersession',old=old['id'],reason=payload['reason'],decision=dict(id=key,revision=rev,type='paper',status='pending'))
                elif action=='make_packet':
                    seat=s['reviewers'].get(payload.get('seat'));need(seat is not None,'Unknown reviewer seat')
                    need(scope!='stack','Named review packet must name a relevant scope')
                    ids=payload.get('evidence_ids',[]);need(isinstance(ids,list) and all(x in s['evidence'] for x in ids),'Unknown packet evidence IDs')
                    for eid in ids:
                        ev=s['evidence'][eid]
                        need(ev['artifact_revision']==rev and ev['scope']==scope and ev['scope_digest']==scope_digest(sc,a,scope),'Packet evidence is stale or from another scope/revision')
                    emit('cc_v2_packet',packet=dict(id='PK'+str(s['version']+1),revision=rev,scope=scope,scope_digest=scope_digest(sc,a,scope),seat=seat['id'],
                        reviewer_id=seat['reviewer_id'],reviewer_generation=seat['generation'],evidence_ids=ids,prs=[p for p in a['prs'] if p['id'] in a['scope_prs'][scope]],
                        ask='Review only this exact scoped revision and declare paper versus functional approval; missing executable proof remains a blocker'))
                elif action=='record_approval':
                    packet=s['packets'].get(payload.get('packet_id'));need(packet is not None,'A bounded current reviewer packet is required')
                    seat=s['reviewers'][packet['seat']]
                    need(packet['revision']==rev and packet['scope']==scope and packet['scope_digest']==scope_digest(sc,a,scope),'Wrong revision or scope in reviewer packet')
                    need(packet['reviewer_id']==seat['reviewer_id'] and packet['reviewer_generation']==seat['generation'],'Stale reviewer identity/generation; replacement needs a fresh packet')
                    need(payload.get('reviewer_id')==seat['reviewer_id'] and payload.get('reviewer_generation')==seat['generation'],'Named reviewer identity and generation must match')
                    kind=payload.get('approval_type');status=payload.get('status')
                    need(kind in {'paper','functional'} and status in {'approved','withheld'},'Typed named disposition required')
                    need(bool(payload.get('reason','').strip()),'Reviewer reason required')
                    prov=provenance(payload.get('provenance'))
                    if status=='approved':
                        evkind='executable' if kind=='functional' else 'static_paper'
                        need(any(evidence_ok(s,s['evidence'][eid],rev,scope,evkind) for eid in packet['evidence_ids']),'Missing exact scoped '+evkind+' proof; paper cannot satisfy functional approval')
                    emit('cc_v2_approval',approval=dict(id='AP'+str(s['version']+1),revision=rev,scope=scope,scope_digest=scope_digest(sc,a,scope),
                        seat=seat['id'],reviewer_id=seat['reviewer_id'],reviewer_generation=seat['generation'],packet_id=packet['id'],evidence_ids=packet['evidence_ids'],
                        approval_type=kind,status=status,reason=payload['reason'],provenance=prov))
                elif action=='replace_reviewer':
                    seat=s['reviewers'].get(payload.get('seat'));need(seat is not None,'Unknown reviewer seat')
                    need(payload.get('expected_generation')==seat['generation'],'Stale reviewer replacement')
                    need(bool(payload.get('new_reviewer_id','').strip()) and bool(payload.get('reason','').strip()),'Replacement identity and reason required')
                    tx.emit('cc_v2_reviewer',reviewer=dict(seat,reviewer_id=payload['new_reviewer_id'],generation=seat['generation']+1),reason=payload['reason'])
                elif action=='record_merge':
                    need(payload.get('pr') in {p['id'] for p in a['prs']},'Unknown observed PR')
                    need(payload['pr'] not in s['merges'].get(rev,{}),'Duplicate merge fact rejected')
                    emit('cc_v2_merge_fact',revision=rev,pr=payload['pr'],artifact_digest=digest(a),type='paper_mock_observation',provenance=provenance(payload.get('provenance')))
                elif action=='reshape':
                    need(rev==s['current_revision'],'Only reshape the current revision')
                    need(bool(payload.get('reason','').strip()),'Reshape reason required')
                    frozen=rev in s['paper_approvals'] or bool(s['merges'].get(rev)) or any(ap['revision']==rev and ap['status']=='approved' for ap in s['approvals'])
                    need(not frozen or payload.get('authorize_new_generation') is True,'Frozen approved/merged content requires new-generation authorization')
                    revised=copy.deepcopy(payload.get('artifact',a));new=payload.get('new_revision')
                    token(new,'new_revision');need(new not in s['artifacts'],'Revision already exists')
                    revised.update(id=new,parent=rev)
                    validate_artifact(revised,set(a['scope_revisions']))
                    if 'artifact' in payload:validate_links(revised)
                    emit('cc_v2_artifact',artifact=revised,links=self._kept_links(s,a,revised),reason=payload['reason'],new_generation_authorized=payload.get('authorize_new_generation') is True,scenario_digest=s['scenario_digest'])
                elif action=='edit_revision':
                    raise Rejected('Exact revisions are immutable; authorize a new revision instead')
                elif action=='update_planning':
                    p=copy.deepcopy(payload.get('planning'))
                    validate_planning(p,set(stacks),s['planning'])
                    need(p['capacity']==s['planning']['capacity'],'Planning edits cannot confirm/replace capacity; record a separate named offer/confirmation')
                    need(bool(payload.get('reason','').strip()),'Planning change reason required')
                    need(p['day']>=s['planning']['day'],'Planning clock cannot move backwards')
                    cap=p['capacity']
                    if _ran_out(cap,p['day']): cap['status']='missed'
                    tx.emit('cc_v2_planning',planning=p,reason=payload['reason'])
                elif action=='capacity_offer':
                    p=copy.deepcopy(s['planning'])
                    need(not p['capacity'] or p['capacity']['status']!='confirmed','Withdraw the current confirmed block explicitly before proposing another')
                    need(not p['capacity'] or payload.get('offer_id')!=p['capacity']['offer_id'],'New capacity proposal needs a new offer ID')
                    p['capacity']=dict(status='offered',owner=payload.get('owner'),offer_id=payload.get('offer_id'),window=copy.deepcopy(payload.get('window')),latest_confirmation=payload.get('latest_confirmation'))
                    validate_planning(p,set(stacks),s['planning'])
                    need(bool(payload.get('reason','').strip()),'Named capacity proposal reason required')
                    tx.emit('cc_v2_planning',planning=p,reason=payload['reason'])
                elif action in {'capacity_confirm','capacity_withdraw','planning_tick'}:
                    p=copy.deepcopy(s['planning']);cap=p['capacity']
                    need(cap or action=='planning_tick','No reviewer has offered a block')
                    if action=='planning_tick':
                        day=payload.get('day');need(type(day) in (int,float) and day>=p['day'],'Planning clock cannot move backwards')
                        p['day']=day
                        if _ran_out(cap,day): cap['status']='missed'
                    elif action=='capacity_confirm':
                        need(cap['status']=='offered' and p['day']<=cap['latest_confirmation'],'No current timely offered block')
                        need(payload.get('offer_id')==cap['offer_id'] and payload.get('owner')==cap['owner'] and payload.get('window')==cap['window'],'Exact configured owner, offer and window must match')
                        cap['status']='confirmed'
                    else:
                        need(cap['status']=='confirmed','Only confirmed capacity can be withdrawn');cap['status']='withdrawn'
                    validate_planning(p,set(stacks),s['planning'])
                    tx.emit('cc_v2_planning',planning=p,reason=action)
                elif action=='update_contract':
                    p=copy.deepcopy(s['planning']);contract=payload.get('contract');new=payload.get('revision')
                    need(isinstance(contract,str) and contract in p.get('contracts',{}),'Unknown shared interface')
                    need(isinstance(new,str) and 0<len(new.strip())<=100 and new!=p['contracts'][contract],'Give the new revision of this shared interface')
                    _reason(payload)
                    p['contracts'][contract]=new
                    tx.emit('cc_v2_planning',planning=p,reason=payload['reason'])
                elif action=='reconcile_contract':
                    p=copy.deepcopy(s['planning']);contract=payload.get('contract')
                    edges=[e for e in p.get('dependencies',[]) if e.get('contract')==contract and e['target']==payload.get('task') and e['type']=='can_build_against' and e['speculative']]
                    need(bool(edges),'This task does not use that shared interface')
                    need(payload.get('revision')==str(p['contracts'][contract]),'Recheck against the current revision of the shared interface')
                    need(any(str(e['consumed_revision'])!=payload['revision'] for e in edges),'This task already uses the current revision')
                    _reason(payload)
                    for e in edges:e['consumed_revision']=payload['revision']
                    tx.emit('cc_v2_planning',planning=p,reason=payload['reason'])
                elif action=='record_answer':
                    p=copy.deepcopy(s['planning'])
                    found=[x for x in p.get('stakeholders',[]) if x['id']==payload.get('dependency')]
                    need(len(found)==1,'Unknown or ambiguous dependency')
                    need(found[0]['status']=='waiting','This dependency is already answered')
                    need(isinstance(payload.get('answer'),str) and bool(payload['answer'].strip()),'Record what the answer was; a sent message is not an answer')
                    found[0].update(status='answered',answer=payload['answer'],answer_provenance=provenance(payload.get('provenance')))
                    validate_planning(p,set(stacks),s['planning'])
                    tx.emit('cc_v2_planning',planning=p,reason='Answered: '+found[0]['question'])
                elif action=='close_stack':
                    outcome=payload.get('outcome');into=payload.get('absorbed_by') or None
                    need(outcome in {'absorbed','closed'},'Choose whether this stack was absorbed by other work or closed')
                    need(outcome=='absorbed' or into is None,'Only absorbed work names what absorbed it')
                    if into is not None:
                        merge_order.reference(into,'absorbed_by')
                        need(into.split('/')[0]!=s['stack'],'A stack cannot absorb itself')
                        need(_known(base,into),'Nothing recorded is called '+into+'; leave it empty if the other work is not tracked here')
                    _reason(payload)
                    emit('cc_v2_stack_closed',outcome=outcome,absorbed_by=into,reason=payload['reason'])
                elif action=='reopen_stack':
                    need(s['closed'] is not None,'This stack is not closed');_reason(payload)
                    emit('cc_v2_stack_reopened',reason=payload['reason'])
                elif action=='import_plan':
                    plan=merge_order.validate_plan(payload.get('plan'));_reason(payload)
                    merge_order.validate_containers({plan['id']},stacks)
                    if plan['id'] in s['plans']:merge_order.validate_replacement(s['plans'][plan['id']],plan,payload.get('accept_unmerged') is True)
                    tx.emit('cc_v2_plan',plan=merge_order.keep_links(s['plans'][plan['id']],plan) if plan['id'] in s['plans'] else plan,reason=payload['reason'])
                elif action=='update_plan_items':
                    plan=s['plans'].get(payload.get('plan')) if isinstance(payload.get('plan'),str) else None
                    need(plan is not None,'Unknown plan')
                    items=payload.get('items');changes=payload.get('changes')
                    need(isinstance(items,list) and items and all(isinstance(i,str) for i in items) and set(items) <= {i['id'] for i in plan['items']},'Name items in this plan')
                    need(isinstance(changes,dict) and changes and set(changes) <= {'status','checks','owner','reviewer','absorbed_by','pull_request'},'Change status, checks, owner, reviewer, absorbed_by or pull_request')
                    need(changes.get('pull_request') is None or len(set(items))==1,'One pull request belongs to one item')
                    if 'status' in changes:changes=dict(dict(absorbed_by=None),**changes)
                    _reason(payload)
                    merge_order.validate_plan(dict(plan,items=[dict(i,**changes) if i['id'] in items else i for i in plan['items']]))
                    into=changes.get('absorbed_by')
                    if into is not None:
                        into=into if '/' in into else plan['id']+'/'+into
                        need(_known(base,into) and into not in {plan['id']+'/'+i for i in items},'Name other recorded work as what absorbed this')
                    tx.emit('cc_v2_plan_items',plan=plan['id'],items=items,changes=changes,reason=payload['reason'])
                elif action in {'order_items','unorder_items'}:
                    pair=[payload.get('before'),payload.get('after')];_reason(payload)
                    for ref in pair:
                        merge_order.reference(ref,'item')
                    recorded=any([x['before'],x['after']]==pair for x in s['merge_links'])
                    if action=='order_items':
                        for ref in pair:need(_known(base,ref),'Nothing recorded is called '+ref)
                        need(pair[0]!=pair[1] and not recorded,'Choose two different items that are not already ordered this way')
                    else:need(recorded,'No such ordering rule was recorded here')
                    tx.emit('cc_v2_merge_link',before=pair[0],after=pair[1],removed=action=='unorder_items',reason=payload['reason'])
                elif action=='link_pull_requests':
                    name=payload.get('container');links=payload.get('links');_reason(payload)
                    need(isinstance(name,str) and name in {**stacks,**s['plans']},'Name a code stack or a plan')
                    rows=stacks[name]['artifacts'][stacks[name]['current_revision']]['prs'] if name in stacks else s['plans'][name]['items']
                    need(isinstance(links,dict) and links,'Give the pull request of at least one item')
                    unknown=sorted(set(links)-{r['id'] for r in rows})
                    need(not unknown,'Not in '+name+': '+', '.join(unknown))
                    need(all(v is None or isinstance(v,str) and 0<len(v.strip())<=1000 for v in links.values()),'Name each pull request, such as owner/name#41, or give its address')
                    links={k:v and v.strip() for k,v in links.items()}
                    now={r['id']:merge_order.linked(stacks[name],r) if name in stacks else r for r in rows}
                    now={k:links[k] if k in links else v.get('pull_request') or v.get('url') for k,v in now.items()}
                    for k,v in links.items():
                        other=next((x for x,y in now.items() if x!=k and v and y and pull_requests.same(y)==pull_requests.same(v)),None)
                        need(other is None,'One pull request belongs to one item: '+str(v)+' is given for '+k+' and '+str(other))
                    if name in stacks:tx.emit('cc_v2_pull_requests',stack=name,links=links,reason=payload['reason'])
                    else:
                        for item,link in links.items():tx.emit('cc_v2_plan_items',plan=name,items=[item],changes=dict(pull_request=link) if link else dict(pull_request=None,url=None),reason=payload['reason'])
                elif action=='add_stack':
                    definition=copy.deepcopy(payload.get('definition'));seats=copy.deepcopy(payload.get('reviewers',[]))
                    validate_reviewers(seats)
                    need(not {r['id'] for r in seats} & set(s['reviewers']),'Reviewer seat already exists; use it or choose another ID')
                    validate_stack(definition,s['project']['id'],{w['id'] for w in sc['workstreams']},[*s['reviewers'].values(),*seats],s['planning'])
                    need(definition['id'] not in stacks,'Code stack already exists')
                    merge_order.validate_containers(s['plans'],{definition['id']})
                    _reason(payload)
                    tx.emit('cc_v2_stack',definition=definition,reviewers=seats,reason=payload['reason'])
                elif action=='restart':
                    tx.emit('cc_v2_reconstructed',decision_bindings={(k if len(stacks)==1 else x+'/'+k):d['revision'] for x,own in stacks.items() for k,d in own['decisions'].items()})
                else:
                    raise Rejected('Unknown observation/review command')
        return self.view(stack)
