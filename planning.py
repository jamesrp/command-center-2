"""Configured forecast/intervention projection. Illustrative, never an executor."""
import copy
from scenario import digest, scope_digest


LABEL='Illustrative configured ranges; not calibrated percentiles or a delivery promise'


def view(raw, contexts=(), merge_problems=()):
    """raw is the project's planning record. contexts holds one reviewed state per code stack, in order."""
    p=copy.deepcopy(raw)
    day=p['day'];cap=p['capacity']
    active=cap is not None and cap['status']=='confirmed' and day <= cap['window']['end']
    p['capacity_active']=active
    p['working_mode']='accelerated' if active else 'ordinary'
    closed={c['stack'] for c in contexts if c['closed']}
    p['exposure']=_exposure(p,closed)
    p['dependency_views']=[_dependency(x,day) for x in p.get('stakeholders',[])]
    p['forecast']=_forecast(p,contexts)
    p['slips']=_slips(p,contexts)
    p['slip_basis']=_slip_basis(p)
    ordinary=_ordinary_heads(p,merge_problems)
    ranked=_ranked_heads(p,[c for c in contexts if not c['closed']],ordinary) if contexts else ordinary
    # One for today and up to three more for the week. The rest are counted, never silently dropped.
    p['heads_up']=ranked[:4]
    p['heads_total']=len(ranked)
    return p


def _exposure(p, closed):
    """Which tasks used a shared interface that has since changed, and what waits behind them."""
    titles={t['id']:t for t in p['tasks']};consumers=[]
    for e in p.get('dependencies',[]):
        if titles[e['target']].get('stack') in closed:continue
        if e['type']=='can_build_against' and e['speculative'] and str(e['consumed_revision']) != str(p['contracts'][e['contract']]):
            consumers.append(dict(task=e['target'],title=titles[e['target']].get('title') or e['target'],stack=titles[e['target']].get('stack'),
                                  source=e['source'],contract=e['contract'],consumed_revision=e['consumed_revision'],
                                  current_revision=str(p['contracts'][e['contract']])))
    direct={c['task'] for c in consumers};reached=set(direct);frontier=set(direct)
    while frontier:
        new={e['target'] for e in p['dependencies'] if e['type']=='must_land_before' and e['source'] in frontier}-reached
        reached|=new;frontier=new
    return dict(rework_exposed=sorted(direct),downstream_waiting=sorted(reached-direct),
                unaffected=sorted(set(titles)-reached-{c['source'] for c in consumers}),consumers=consumers)


def _dependency(x, day):
    """A question for someone outside the code, and how late its answer is expected to be."""
    expected=max(day,x['expected_by'])
    return dict(x,late_by=max(0,expected-x['needed_by']) if x['status']=='waiting' else 0,overdue=x['status']=='waiting' and day>x['needed_by'],
                needed_label=x.get('needed_by_label') or amount(x['needed_by']),
                expected_label=str(x.get('expected_by_label') or '') or amount(x['expected_by']),missed=x['status']=='waiting' and day>x['expected_by'])


def amount(value):
    return format(round(value,2),'g')


def _covered(p, stack):
    """Whether the named reviewer block includes this stack. A block that lists none covers the project."""
    if p['capacity'] is None:return False
    return 'stacks' not in p['capacity']['window'] or stack in p['capacity']['window']['stacks']


def _ranges(p, est, delay, covered=True):
    day=p['day'];cap=p['capacity'];plans={}
    for mode in ('ordinary','accelerated'):
        m=est[mode] if covered else est['ordinary']
        base=max(cap['window']['end'],est['agent_ready']) if mode=='accelerated' and covered else max(day,est['agent_ready'])
        cc=[base+sum(m[k][i] for k in ('owner_wait','reviewer_wait','revision_wait'))+m['hands_on_hours'][i]/est['hours_per_day'] for i in (0,1)]
        plans[mode]=dict(code_complete=cc,launch=[v+est['launch_prep_days']+delay for v in cc])
    return plans


def _forecast(p, contexts):
    """Ordinary and accelerated ranges side by side, for the project and for each stack with estimates."""
    if not p.get('estimates') and not p.get('stack_estimates'):return None
    day=p['day'];delay=max([0]+[x['late_by'] for x in p['dependency_views']])
    stacks={};missing=[]
    if p.get('stack_estimates'):
        status={c['stack']:c['code_status'] for c in contexts}
        for stack,est in p['stack_estimates'].items():
            if status.get(stack)=='closed':continue
            if status.get(stack)=='merged':
                done=dict(code_complete=[day,day],launch=[day+est['launch_prep_days']+delay]*2)
                stacks[stack]=dict(ordinary=done,accelerated=done,working=done,covered=False,merged=True)
            else:
                covered=_covered(p,stack);plans=_ranges(p,est,delay,covered)
                stacks[stack]=dict(plans,working=plans[p['working_mode']],covered=covered,merged=False)
        missing=[c['stack'] for c in contexts if c['stack'] not in stacks and c['code_status']=='not_merged']
        if not stacks:return None
        # The project is done when its slowest stack is.
        plans={mode:{key:[max(s[mode][key][i] for s in stacks.values()) for i in (0,1)] for key in ('code_complete','launch')}
               for mode in ('ordinary','accelerated')}
    else:
        plans=_ranges(p,p['estimates'],delay,p['capacity'] is not None)
    return dict(plans,working=plans[p['working_mode']],stacks=stacks,unforecast_stacks=missing,condition=_condition(p),label=LABEL)


def _condition(p):
    """What the accelerated range depends on. Only a named person's confirmed block makes it the working plan."""
    cap=p['capacity']
    if cap is None:return dict(status='unavailable',owner=None,text='Not available: no reviewer has offered a block.')
    window=amount(cap['window']['start'])+'–'+amount(cap['window']['end'])
    if p['capacity_active']:
        return dict(status='confirmed',owner=cap['owner'],text=cap['owner']+' confirmed '+window+'.')
    if cap['status'] in {'proposed','offered'} and p['day']<=cap['latest_confirmation']:
        return dict(status='needs_confirmation',owner=cap['owner'],
                    text='Only if '+cap['owner']+' confirms '+window+' by '+amount(cap['latest_confirmation'])+'.')
    status='missed' if cap['status']=='confirmed' or cap['status'] in {'proposed','offered'} else cap['status']
    return dict(status='unavailable',owner=cap['owner'],text='Not available: the block with '+cap['owner']+' was '+status+'.')


def _slips(p, contexts):
    """Recorded facts that point past a recorded date, likeliest first.

    certain means even the best recorded case is late. Nothing here is a probability.
    """
    slips=[dict(kind='dependency',id=x['id'],title=x['question'],holder=x.get('holder'),stack=None,certain=True,late=[x['late_by']]*2,
                text=('The answer was expected at '+x['expected_label']+' and has not arrived. It is already ' if x['missed'] else
                      'The answer is expected at '+x['expected_label']+', ')+amount(x['late_by'])+' after it is needed at '+x['needed_label']+'.')
           for x in p['dependency_views'] if x['late_by']>0]
    forecast=p['forecast']
    if forecast:
        titles={c['stack']:c['stack_title'] for c in contexts}
        rows=[(k,titles.get(k,k),v) for k,v in forecast['stacks'].items() if not v['merged']] or ([] if forecast['stacks'] else [(None,'All code',forecast)])
        found=[s for stack,title,plan in rows for s in [_milestone_slip(p,'code_complete',stack,title+' code complete',plan)] if s]
        slips+=found
        launch=_milestone_slip(p,'launch',None,'Launch',forecast)
        # Launch usually follows from the causes above, so list it only when none of them is as late.
        if launch and not any(s['late'][1]>=launch['late'][1] and s['certain']>=launch['certain'] for s in slips):slips.append(launch)
    return sorted(slips,key=lambda s:(not s['certain'],-s['late'][1]))


def _milestone_slip(p, key, stack, title, plan):
    due=p['milestones'].get(key)
    if due is None or plan['working'][key][1]<=due:return None
    late=[max(0,v-due) for v in plan['working'][key]]
    said=lambda late:'on time' if not late[1] else 'up to '+amount(late[1])+' late' if not late[0] else (
        amount(late[0]) if late[0]==late[1] else amount(late[0])+' to '+amount(late[1]))+' late'
    text='The '+p['working_mode']+' plan is '+said(late)+' against '+amount(due)+'.'
    condition=p['forecast']['condition']
    if condition['status']=='needs_confirmation' and plan['accelerated'][key]!=plan['ordinary'][key]:
        text+=' It would be '+said([max(0,v-due) for v in plan['accelerated'][key]])+' if '+condition['owner']+' confirms.'
    return dict(kind='milestone',id=(stack+':' if stack else '')+key,title=title,holder=None,stack=stack,certain=late[0]>0,late=late,text=text)


def _slip_basis(p):
    """What the absence of a slip does and does not mean."""
    missing=[]
    if p['milestones'].get('code_complete') is None:missing.append('no code-complete date is recorded')
    if not p['forecast']:missing.append('no review estimates are recorded')
    elif p['forecast']['unforecast_stacks']:missing.append('some stacks have no estimates')
    return 'Incomplete: '+' and '.join(missing)+'.' if missing else 'Based on every recorded date and estimate.'


def _ordinary_heads(p, merge_problems):
    day=p['day'];cap=p['capacity'];heads=[]
    if merge_problems:
        more=len(merge_problems)-1
        heads.append(dict(id='merge-order',holder=None,stack=None,changed='The combined merge order does not work yet. '+merge_problems[0]['text'],
            impact='Work behind this has no reliable place in the order.'+(' '+str(more)+' more to settle.' if more else ''),
            move='Agree with the owners which goes first, then record the order or correct the plan.',waiting='People may merge in conflicting orders.'))
    for x in p['dependency_views']:
        if x['late_by']>0:
            heads.append(dict(id=x['id'],holder=x.get('holder'),stack=None,
                changed=x['question']+'; usable answer expected '+x['expected_label']+', needed '+x['needed_label'],
                impact='Configured launch dependency is late; code/build and launch readiness remain separate.',move='Obtain the usable answer or explicitly change scope by the needed date.',waiting='A sent touch does not satisfy this dependency.'))
    if cap and not p['capacity_active']:
        heads.append(dict(id='capacity',holder=cap['owner'],stack=None,changed='Capacity '+cap['status']+': '+cap['owner'],impact='Ordinary queue remains the working plan.',
            move='Confirm offer '+cap['offer_id']+' for '+str(cap['window']['start'])+'–'+str(cap['window']['end'])+' by '+str(cap['latest_confirmation']) if day<=cap['latest_confirmation'] and cap['status'] not in {'withdrawn','missed'} else 'Use ordinary fallback; a new block would need a new explicit proposal.',
            waiting='Generic support or an expired/revoked block is not a booking.'))
    exposure=p['exposure']
    if exposure['consumers']:
        changed='; '.join(dict.fromkeys(c['contract']+' is now '+c['current_revision'] for c in exposure['consumers']))
        waiting=', '.join(exposure['downstream_waiting'])
        heads.append(dict(id='contract-exposure',holder=None,stack=None,changed='Shared interface changed: '+changed+'. Work to recheck: '+', '.join(exposure['rework_exposed']),
            impact='Only these consumers need reconciliation'+('; waiting behind them: '+waiting if waiting else '; nothing waits behind them')+'.',
            move='Review changed contracts in those scopes; independent work can continue.',waiting='Unreconciled consumed revisions do not clear land-before dependencies.'))
    return heads


def _current_evidence(context, gate):
    revision=context['current_revision'];artifact=context['artifacts'][revision]
    return [e for e in context['evidence'].values()
            if e['artifact_revision']==revision and e['scope']==gate['scope'] and e['kind']==gate['evidence_kind']
            and e['artifact_digest']==digest(artifact)
            and e['scope_digest']==scope_digest(context['scenario'],artifact,gate['scope'])]


def _continuation(context):
    gates=context['launch_review']['gates']
    blocked={g['scope'] for g in gates if g['status']=='blocked'}
    satisfied={g['scope'] for g in gates if g['status']=='satisfied'}-blocked
    artifact=context['artifacts'][context['current_revision']]
    ids={pid for scope in satisfied for pid in artifact['scope_prs'][scope]}
    ordered=[p['id'] for p in artifact['prs'] if p['id'] in ids]
    return ('Can continue: paper-only packet preparation for '+', '.join(ordered)+
            ' without changing the reviewed revision.') if ordered else ''


def _capacity_relevant(plan, context):
    # Keep ordinary fallback visible in the capacity panel regardless. A heads-up
    # is warranted when configured ranges show it changes unfinished code work,
    # not merely because a historical block has expired.
    if not _covered(plan,context['stack']):return False
    forecast=plan.get('forecast')
    if forecast and forecast['stacks']:forecast=forecast['stacks'].get(context['stack'])
    if context['code_status']!='merged' and forecast:
        if any(forecast['ordinary'][key]!=forecast['accelerated'][key] for key in ('code_complete','launch')):
            return True
    # An explicit project link can make named review capacity a real dependency;
    # identity and an evidence-ready gate must also match. Never infer that a
    # generic co-builder can waive another person's independent approval.
    linked=set(plan['capacity']['window'].get('requirement_ids',[]))
    return any(g['id'] in linked and g['status']=='blocked' and g['evidence_present']
               and g['active_reviewer']['reviewer_id']==plan['capacity']['owner']
               for g in context['launch_review']['gates'])


def _request_context(plan, context, gate):
    # A date is an explicit request binding, never a nearest-metadata inference.
    link=gate['request_link'];project=context['scenario']['project']['id']
    unavailable=dict(status='unavailable',link=copy.deepcopy(link))
    if (not isinstance(link,dict) or set(link)!={'project_id','stakeholder_id','scope','revision'}
        or link['project_id']!=project or context['project']['id']!=project
        or link['scope']!=gate['scope'] or link['revision']!=context['current_revision']):
        return dict(unavailable,reason='Request binding does not match the current project, scope and artifact revision')
    matches=[x for x in plan.get('stakeholders',[]) if x['id']==link['stakeholder_id']]
    if len(matches)!=1:return dict(unavailable,reason='Linked request is missing or ambiguous in current planning')
    request=matches[0];requester=request.get('requester')
    if not isinstance(requester,str) or not requester.strip():
        return dict(unavailable,reason='Linked request has no explicit requester')
    label=request.get('needed_by_label')
    return dict(status='available',link=copy.deepcopy(link),requester=requester,
                request_status=request['status'],useful_by_label=label if isinstance(label,str) and label.strip() else None)


def _ranked_heads(plan, contexts, ordinary_heads):
    """Rank recorded facts across every stack; do not change readiness or execute work."""
    ranked=[row for context in contexts for row in _gate_heads(plan,context,several=len(contexts)>1)]
    for head in ordinary_heads:
        if head['id']=='capacity' and not any(_capacity_relevant(plan,c) for c in contexts):continue
        ranked.append((2 if head['id']=='contract-exposure' else 1,head))
    # Stable ties follow declared stack/gate/dependency order; no PR-count multiplier,
    # new capability claim, staffing assignment, approval or journal write.
    return [card for _,card in sorted(ranked,key=lambda item:item[0])]


def _gate_heads(plan, context, several):
    ranked=[];revision=context['current_revision'];continuation=_continuation(context)
    merged=context['code_status']=='merged'
    gates=context['launch_review']['gates']
    for gate in gates:
        if gate['status']!='blocked':continue
        person=gate['active_reviewer']['reviewer_id'];disposition=gate['latest_disposition']
        reason=gate.get('latest_reason','')
        approval=('withheld '+gate['approval_type']+' approval' if disposition=='withheld' else
                  'missing '+gate['approval_type']+' approval' if disposition=='missing' else
                  gate['approval_type']+' approval not valid for this exact gate')
        binding=(context['stack_title']+': ' if several else '')+gate['scope']+' @ '+revision
        name=(context['stack']+':' if several else '')+gate['id']
        impact='Launch review is blocked at '+gate['id']+'. Code status and externally observed rollout remain separate.'
        if not gate['evidence_present']:
            current=_current_evidence(context,gate);latest=current[-1] if current else None
            evidence_state=latest['status'] if latest else 'missing'
            declared=next((p for p in context['scenario']['providers'] if p['kind']==gate['evidence_kind'] and gate['scope'] in p['scopes']),None)
            detail=(latest.get('reason') or latest.get('limitation') or 'No passing exact scoped proof recorded') if latest else (
                'No current exact scoped evidence recorded' if declared else 'No provider declared for this scope and evidence kind')
            provider=(latest.get('provider') if latest else declared['id'] if declared else None)
            meta=next(x for x in context['scenario']['scopes'] if x['id']==gate['scope'])
            owner=meta.get('proof_owner')
            owner=owner.strip() if isinstance(owner,str) and owner.strip() else None
            action=(owner+' owns the proof prerequisite. ' if owner else 'Proof owner unassigned; assign a proof-capability/coverage owner. ')
            action+='Resolve '+gate['evidence_kind']+' proof for '+binding+'. '
            action+=('Provider '+provider+': ' if provider else '')+detail+'. '
            action+='Then request '+gate['approval_type']+' review from '+person+'.'
            other_holds=[g for g in gates if g['id']!=gate['id'] and g['status']=='blocked' and g['latest_disposition']=='withheld']
            if other_holds:
                action+=' Related hold: '+'; '.join(g['active_reviewer']['reviewer_id']+' — '+g['approval_type']+' sign-off withheld for '+g['scope'] for g in other_holds)+'.'
            if continuation:action+=' '+continuation
            hard_gap=not declared or (latest is not None and latest['status'] in {'failed','unverified'})
            rank=0 if merged or hard_gap else 4
            card=dict(id='prerequisite:'+name,stack=context['stack'],holder=owner,changed='Resolve '+gate['evidence_kind']+' proof for '+binding+': '+evidence_state+'.',
                impact=impact,move=action,waiting=person+' has '+approval+('. Reason: '+reason if reason else '')+
                '. Waiting or reverting capacity does not produce the missing proof or clear the required review.',
                evidence_state=evidence_state,approval_state=disposition,proof_owner=owner,
                reviewer=person,reviewer_generation=gate['active_reviewer']['generation'],requirement_id=gate['id'],
                scope=gate['scope'],revision=revision,continues=continuation)
        else:
            rank=2 if disposition=='withheld' else 3
            card=dict(id='review:'+name,stack=context['stack'],holder=person,changed='Resolve '+approval+': '+person+' — '+binding+'.',
                impact=impact,move='Use the existing exact scoped evidence and ask '+person+' for the required '+gate['approval_type']+' disposition.'+
                    (' Current reason: '+reason if reason else '')+(' '+continuation if continuation else ''),
                waiting='A recorded answer or generic paper approval is not this named approval. Preserve the '+disposition+' disposition until a new valid response.',
                evidence_state='present',approval_state=disposition,reviewer=person,scope=gate['scope'],revision=revision,
                requirement_id=gate['id'],continues=continuation)
        if 'request_link' in gate:card['request_context']=_request_context(plan,context,gate)
        ranked.append((rank,card))
    return ranked
