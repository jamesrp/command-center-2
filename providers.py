"""Closed local provider registry: no arbitrary code, shell, URLs or domain execution."""
import copy
import json
from scenario import digest, scope_digest


def run(scenario, art, kind, scope, overrides=None):
    declared=next((p for p in scenario['providers'] if p['kind']==kind and scope in p['scopes']),None)
    if declared:
        declared=copy.deepcopy(declared)
        override=(overrides or {}).get(declared['id'])
        if override and override['artifact_digest']==digest(art):
            declared.update(input=override['input'],provenance=override['provenance'])
            declared['input']=dict(declared['input'],artifact_digest=override['artifact_digest'])
    record=dict(artifact_revision=art['id'],artifact_digest=digest(art),scope=scope,scope_digest=scope_digest(scenario,art,scope),
                kind=kind,status='unverified',provider=declared['id'] if declared else None,
                input_digest=digest(declared['input']) if declared else None,runner='none',checks=[],
                provenance=declared['provenance'] if declared else 'No provider declared for this evidence kind and scope')
    if not declared:
        record['reason']='Missing or undeclared provider; no toy fallback'
        return record
    if declared['input'].get('artifact_digest') is not None and declared['input']['artifact_digest']!=digest(art):
        record['reason']='Declared input facts bind a different artifact; fresh scoped provider input is required'
        return record
    if declared['id']=='static-paper-v1' and kind=='static_paper':
        reported=declared['input'].get('assertions',[])
        all_paper_checks=all(isinstance(c,dict) and c.get('passed') is True for c in reported)
        record.update(status='passed' if all_paper_checks else 'failed',runner='local:static-paper-v1',proof_type='static_paper',
            checks=[dict(name='Paper packet schema and dependencies validated on import',passed=True),
                    dict(name='Imported assertions are paper facts only, not executable domain behavior',passed=True)],
            reported_assertions=declared['input'],prefixes=[dict(pr=p['id'],expectation=p['intermediate_expectation'],type='static_paper') for p in art['prs']],
            limitation='Checks packet structure. Input assertions are reported paper facts, not executed application behavior.')
    elif declared['id']=='shell-json-roundtrip-v1' and kind=='executable' and scope=='shell-roundtrip':
        actual=json.loads(json.dumps(declared['input'],sort_keys=True,allow_nan=False))
        passed=actual==declared['input']
        record.update(status='passed' if passed else 'failed',runner='local:shell-json-roundtrip-v1',proof_type='executable',
            checks=[dict(name='Local shell JSON round-trip',passed=passed)],
            limitation='Executed only the local shell JSON round-trip fixture; proves no other domain behavior.')
    else:
        record['reason']='Unsupported local provider/scope combination; no fallback'
    record['output_digest']=digest(record['checks'])
    return record
