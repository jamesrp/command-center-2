import copy
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request,urlopen
from center import Center,Rejected
from dashboard import ROOT,make_server
from replay import Journal
from scenario import validate,digest


def sample(): return json.loads((ROOT/'examples/shell.json').read_text())
def prov(): return dict(source='isolated unit fixture',observer='fictional reviewer',observed_at='D1',classification='synthetic_external_observation')


class CenterTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'state';self.c=Center(self.path,scenario=sample())
    def act(self,action,**payload): return self.c.command(action,payload,self.c.state()['version'])
    def evidence(self,kind='executable',scope='shell-roundtrip'):
        result=self.act('verify',kind=kind,scope=scope)
        return list(result['evidence'])[-1]
    def packet(self,eids,scope='shell-roundtrip'):
        result=self.act('make_packet',seat='owner',scope=scope,evidence_ids=eids)
        return list(result['packets'])[-1]
    def disposition(self,packet,status='approved',kind='functional',**extra):
        owner=self.c.state()['reviewers']['owner']
        return self.act('record_approval',scope='shell-roundtrip',packet_id=packet,reviewer_id=owner['reviewer_id'],reviewer_generation=owner['generation'],
                        approval_type=kind,status=status,reason='Exact unit disposition',provenance=prov(),**extra)
    def ready(self):
        eid=self.evidence();packet=self.packet([eid]);self.disposition(packet)
        self.act('record_merge',pr='CORE',provenance=prov());return packet

    def test_validated_import_and_no_overwrite(self):
        original=self.c.state()['scenario_digest']
        self.assertEqual(original,Center(self.path,scenario=sample()).state()['scenario_digest'])
        bad=sample();bad['project']['id']='another'
        with self.assertRaisesRegex(Rejected,'overwritten'): Center(self.path,scenario=bad)
        self.assertEqual(original,self.c.state()['scenario_digest'])
        for mutate in [lambda s:s.update(synthetic=False),lambda s:s['artifact']['prs'][0].update(prerequisites=['MISSING']),
                       lambda s:s['artifact']['scope_prs'].update({'shell-roundtrip':['MISSING']}),lambda s:s.update(schema_version=3)]:
            bad=sample();mutate(bad);dest=Path(self.temp.name)/'invalid'
            with self.assertRaises((Rejected,ValueError)): Center(dest,scenario=bad)
            self.assertFalse(dest.exists())

    def test_dag_and_scope_validation(self):
        s=sample();s['artifact']['prs'][0]['prerequisites']=['CORE']
        with self.assertRaisesRegex(Rejected,'cycle'):validate(s)
        s=sample();s['requirements'][0]['evidence_kind']='static_paper'
        with self.assertRaisesRegex(Rejected,'Functional'):validate(s)

    def test_missing_and_unknown_provider_never_falls_back_to_toy(self):
        s=sample();s['providers']=[];c=Center(Path(self.temp.name)/'missing',scenario=s)
        result=c.command('verify',dict(kind='executable',scope='shell-roundtrip'),c.state()['version'])
        ev=list(result['evidence'].values())[-1];self.assertEqual('unverified',ev['status']);self.assertEqual([],ev['checks'])
        s=sample();s['providers'][1]['id']='undeclared-domain-engine'
        c=Center(Path(self.temp.name)/'unsupported',scenario=s)
        result=c.command('verify',dict(kind='executable',scope='shell-roundtrip'),c.state()['version'])
        self.assertEqual('unverified',list(result['evidence'].values())[-1]['status'])
        with self.assertRaisesRegex(Rejected,'explicitly'):self.act('verify')

    def test_provider_type_provenance_and_input_artifact_digests(self):
        eid=self.evidence();ev=self.c.state()['evidence'][eid]
        self.assertEqual('executable',ev['proof_type']);self.assertEqual('local:shell-json-roundtrip-v1',ev['runner'])
        self.assertEqual(digest(sample()['providers'][1]['input']),ev['input_digest'])
        self.assertEqual(digest(self.c.state()['artifacts']['C']),ev['artifact_digest'])
        static=self.evidence('static_paper');paper=self.c.state()['evidence'][static]
        self.assertEqual('static_paper',paper['proof_type']);self.assertIn('not executed',paper['limitation'])
        self.assertNotEqual(ev['kind'],paper['kind'])

    def test_generic_paper_cannot_satisfy_named_functional_signoff(self):
        self.act('reviewability');self.evidence('static_paper','stack')
        self.act('respond',decision='D1',response='approved')
        eid=self.evidence('static_paper');packet=self.packet([eid]);self.disposition(packet,kind='paper')
        self.act('record_merge',pr='CORE',provenance=prov())
        self.assertEqual('blocked',self.c.view()['launch_review']['status'])
        with self.assertRaisesRegex(Rejected,'executable'):self.disposition(packet,kind='functional')
        self.assertEqual('not_launched',self.c.view()['rollout']['status'])

    def test_positive_readiness_is_not_launch_and_later_hold_revokes(self):
        packet=self.ready();self.assertEqual('ready',self.c.view()['launch_review']['status'])
        self.assertEqual('merged',self.c.view()['code_status']);self.assertEqual('not_launched',self.c.view()['rollout']['status'])
        self.disposition(packet,status='withheld')
        self.assertEqual('blocked',self.c.view()['launch_review']['status'])
        self.assertEqual(2,len(self.c.state()['approvals']))

    def test_replacement_invalidates_old_approval_and_requires_fresh_packet(self):
        packet=self.ready()
        self.act('replace_reviewer',seat='owner',expected_generation=1,new_reviewer_id='Replacement fictional owner',reason='Explicit handoff')
        self.assertEqual('blocked',self.c.view()['launch_review']['status'])
        with self.assertRaisesRegex(Rejected,'Stale reviewer'):self.disposition(packet)
        eid=list(self.c.state()['evidence'])[0];newpacket=self.packet([eid]);self.disposition(newpacket)
        self.assertEqual('ready',self.c.view()['launch_review']['status'])
        self.assertEqual(2,self.c.state()['reviewers']['owner']['generation'])

    def test_scoped_evidence_and_reshape_keep_new_gates_closed(self):
        self.ready();old=self.c.state();eid=list(old['evidence'])[0]
        with self.assertRaisesRegex(Rejected,'authorization'):self.act('reshape',new_revision='I',reason='New revision')
        new=self.act('reshape',new_revision='I',reason='Preserve this exact scenario',authorize_new_generation=True)
        self.assertEqual(old['scenario_digest'],new['scenario_digest'])
        self.assertEqual(old['artifacts']['C']['prs'],new['artifacts']['I']['prs'])
        self.assertEqual(old['artifacts']['C'],new['artifacts']['C'])
        self.assertEqual('C',new['decisions']['D1']['revision'])
        self.assertEqual('blocked',new['launch_review']['status'])
        with self.assertRaisesRegex(Rejected,'stale'):self.act('make_packet',seat='owner',scope='shell-roundtrip',evidence_ids=[eid])
        with self.assertRaisesRegex(Rejected,'Wrong revision'):self.act('respond',decision='D1',response='approved')
        self.act('supersede',decision='D1',new_decision='D2',reason='Explicit replacement for I')
        self.assertEqual('C',self.c.state()['decisions']['D1']['revision'])
        with self.assertRaisesRegex(Rejected,'paper evidence'):
            self.act('reviewability');self.act('respond',decision='D2',response='approved')

    def test_wrong_scope_and_identity_fail(self):
        eid=self.evidence('static_paper','stack')
        with self.assertRaisesRegex(Rejected,'another scope'):self.packet([eid])
        eid=self.evidence();packet=self.packet([eid])
        with self.assertRaisesRegex(Rejected,'identity'):
            self.act('record_approval',scope='shell-roundtrip',packet_id=packet,reviewer_id='generic human',reviewer_generation=1,approval_type='functional',status='approved',reason='No',provenance=prov())

    def test_external_launch_fact_records_discrepancy_instead_of_being_blocked(self):
        before=self.c.view();self.assertEqual('blocked',before['launch_review']['status'])
        with self.assertRaisesRegex(Rejected,'Provenance'):self.act('record_launch_observation',status='launched')
        result=self.act('record_launch_observation',status='launched',provenance=prov())
        self.assertEqual('launched',result['rollout']['status']);self.assertTrue(result['discrepancies'])
        self.assertEqual('blocked',result['launch_review']['status'])
        result=self.act('record_launch_observation',revision='external-unknown',status='launched',provenance=prov())
        self.assertTrue(any('unknown revision' in x for x in result['discrepancies']))
        self.assertEqual(2,len(result['observations']))

    def test_withheld_and_missing_replacement_wording_remain_distinct(self):
        self.assertIn('missing functional approval',self.c.view()['launch_review']['gates'][0]['approval_summary'])
        eid=self.evidence();packet=self.packet([eid]);self.disposition(packet,status='withheld')
        held=self.c.view()['launch_review']
        self.assertIn('withheld functional approval',held['gates'][0]['approval_summary'])
        self.assertTrue(any('withheld functional approval' in reason and 'Exact unit disposition' in reason for reason in held['reasons']))
        self.assertFalse(any('missing functional approval' in reason for reason in held['reasons']))
        self.act('replace_reviewer',seat='owner',expected_generation=1,new_reviewer_id='Replacement reviewer',reason='Explicit synthetic handoff')
        current=self.c.view()['launch_review']['gates'][0]
        self.assertIn('missing functional approval from Replacement reviewer generation 2',current['approval_summary'])
        self.assertEqual('withheld',self.c.state()['approvals'][0]['status'])
    def test_observation_requires_deliberate_status_and_preserves_provenance(self):
        content=(self.path/'events.jsonl').read_bytes()
        for payload in ({},{'status':''},{'status':None}):
            with self.assertRaisesRegex(Rejected,'explicit observed launch status'):
                self.act('record_launch_observation',provenance=prov(),**payload)
            self.assertEqual(content,(self.path/'events.jsonl').read_bytes())
        s=self.act('record_launch_observation',status='unknown',provenance=prov())
        self.assertEqual('unknown',s['rollout']['status']);self.assertEqual(prov(),s['rollout']['observation']['provenance'])
        self.assertEqual('blocked',s['launch_review']['status'])

    def test_executor_commands_are_removed_and_stale_responses_fail(self):
        before=self.c.state()['version']
        for command in ('mock_activate','activate','deploy','launch','mock_merge'):
            with self.assertRaisesRegex(Rejected,'No release'):self.act(command)
        self.assertEqual(before,self.c.state()['version'])
        self.act('restart')
        with self.assertRaisesRegex(Rejected,'Stale response'):self.c.command('restart',{},before)

    def test_d1_survives_revision_arrival_and_restart(self):
        self.act('reshape',new_revision='I',reason='Worker supplied a revised paper stack')
        self.assertEqual(self.c.state(),Center(self.path).state())
        self.assertEqual('C',self.c.state()['decisions']['D1']['revision'])
        self.assertEqual('pending',self.c.state()['decisions']['D1']['status'])

    def test_old_session_records_stay_readable_but_the_commands_are_gone(self):
        with Journal(self.path).transaction(0) as tx:
            tx.emit('cc_v2_draft',draft=dict(goal='Old draft'))
            tx.emit('cc_v2_session',session=dict(id='S1',scope='project',workstream=None,goal='Old session'))
            tx.emit('cc_v2_attempt',attempt=dict(id='A1',session='S1',status='running'))
            tx.emit('cc_v2_attempt_observation',attempt='A1',observation=dict(status='idle'))
        s=self.c.view()
        self.assertEqual(('Old draft','Old session','idle'),(s['draft']['goal'],s['sessions']['S1']['goal'],s['attempts']['A1']['status']))
        for command in ('save_draft','start_session','observe_attempt'):
            with self.assertRaisesRegex(Rejected,'Unknown'):self.act(command,session_scope='project',goal='x',attempt='A1',status='idle')

    def test_reported_provider_facts_cannot_be_rebound_after_reshape(self):
        sc=sample();sc['providers'][0]['input']['artifact_digest']=digest(sc['artifact'])
        c=Center(Path(self.temp.name)/'paper',scenario=sc)
        def act(action,**p):return c.command(action,p,c.state()['version'])
        first=act('verify',kind='static_paper',scope='stack')
        self.assertEqual('passed',list(first['evidence'].values())[-1]['status'])
        act('reshape',new_revision='I2',reason='New exact paper revision')
        new=act('verify',kind='static_paper',scope='stack')
        self.assertEqual('unverified',list(new['evidence'].values())[-1]['status'])
        with self.assertRaisesRegex(Rejected,'stale/mismatched'):
            act('declare_provider_input',provider_id='static-paper-v1',scope='stack',artifact_digest='stale',input={},provenance=prov())
        art=new['artifacts']['I2']
        act('declare_provider_input',provider_id='static-paper-v1',scope='stack',artifact_digest=digest(art),input={'assertions':[]},provenance=prov())
        fresh=act('verify',kind='static_paper',scope='stack')
        self.assertEqual('passed',list(fresh['evidence'].values())[-1]['status'])
        self.assertEqual('static_paper',list(fresh['evidence'].values())[-1]['kind'])
        self.assertEqual('blocked',fresh['launch_review']['status'])

    def test_legacy_read_only_no_journal_change_or_false_launch(self):
        path=Path(self.temp.name)/'legacy';path.mkdir();a=sample()['artifact']
        with Journal(path).transaction(0) as tx:
            tx.emit('cc_project_created',project={'id':'old','title':'Old demo'},workstreams={},work_items={},sessions={},attempts={},references={})
            tx.emit('cc_artifact_proposed',artifact=a,reason='Old fixture')
            tx.emit('cc_mock_activated',revision='C')
        before=(path/'events.jsonl').read_bytes();c=Center(path)
        self.assertTrue(c.view()['read_only']);self.assertEqual('not_launched',c.view()['rollout']['status'])
        with self.assertRaisesRegex(Rejected,'read-only'):c.command('restart',{},c.state()['version'])
        self.assertEqual(before,(path/'events.jsonl').read_bytes())

    def test_cli_import_inspect_and_apply_against_real_isolated_state(self):
        dest=Path(self.temp.name)/'cli'
        result=subprocess.run([sys.executable,'-E','-S','-B',str(ROOT/'dashboard.py'),'--scenario',str(ROOT/'examples/shell.json'),'--data',str(dest),'--inspect'],capture_output=True,text=True,check=True)
        s=json.loads(result.stdout);self.assertEqual('local-shell',s['project']['id'])
        command=Path(self.temp.name)/'command.json';command.write_text(json.dumps(dict(action='reviewability',payload={},expected_version=s['version'])))
        result=subprocess.run([sys.executable,'-E','-S','-B',str(ROOT/'dashboard.py'),'--data',str(dest),'--apply',str(command)],capture_output=True,text=True,check=True)
        self.assertEqual('packet_complete',json.loads(result.stdout)['reviewability']['C']['status'])


class HTTPTests(unittest.TestCase):
    def test_actual_entry_point_observer_api_and_no_activation_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            server=make_server(tmp,0,scenario=sample());thread=threading.Thread(target=server.serve_forever);thread.start()
            base='http://127.0.0.1:'+str(server.server_port)
            try:
                with urlopen(base+'/') as r:page=r.read().decode()
                with urlopen(base+'/static/project.js') as r:page+=r.read().decode()
                self.assertNotIn('data-action="mock_activate"',page);self.assertIn('It is not launched',page)
                with urlopen(base+'/api/state') as r:s=json.load(r)
                req=Request(base+'/api/action',data=json.dumps(dict(action='mock_activate',payload={},expected_version=s['version'])).encode(),headers={'Content-Type':'application/json'})
                with self.assertRaises(HTTPError) as error:urlopen(req)
                self.assertEqual(409,error.exception.code);error.exception.close()
                req=Request(base+'/api/action',data=json.dumps(dict(action='restart',payload={},expected_version=0)).encode(),headers={'Content-Type':'application/json'})
                with self.assertRaises(HTTPError) as error:urlopen(req)
                self.assertEqual(409,error.exception.code);error.exception.close()
            finally:server.shutdown();thread.join();server.server_close()

if __name__=='__main__':unittest.main()
