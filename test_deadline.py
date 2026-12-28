"""Exact, opt-in request links add context to existing gates, never urgency/ranking."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from center import Center
from dashboard import ROOT
from scenario import Invalid, validate

def sample():return json.loads((ROOT/'examples/request-review.json').read_text())
def prov():return dict(source='isolated linked-request test',observer='fictional observer',observed_at='J0',classification='synthetic_external_observation')
def heads(c):return c.view()['planning_view']['heads_up']
def linked(c):return next(x for x in heads(c) if x.get('requirement_id')=='helper-review')

class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.c=Center(Path(self.tmp.name)/'state',scenario=sample())
    def act(self,action,**p):return self.c.command(action,p,self.c.state()['version'])
    def update(self,change):
        p=copy.deepcopy(self.c.state()['planning']);change(p)
        return self.act('update_planning',planning=p,reason='Explicit isolated test update')
    def test_exact_link_has_explicit_requester_and_authoritative_label_only(self):
        request=linked(self.c)['request_context']
        self.assertEqual(('available','Requester A','J0 10:40','waiting'),(request['status'],request['requester'],request['useful_by_label'],request['request_status']))
        self.assertEqual(dict(project_id='review-assist',stakeholder_id='answer',scope='review',revision='v1'),request['link'])
        self.assertNotIn('request_context',next(x for x in heads(self.c) if x['requirement_id']=='team-review'))
        sc=sample();del sc['requirements'][0]['request_link']
        other=Center(Path(self.tmp.name)/'unlinked',scenario=sc)
        stripped=[{k:v for k,v in x.items() if k!='request_context'} for x in heads(self.c)]
        self.assertEqual(heads(other),stripped)  # Same cards, order, rank, asks and gates.
    def test_no_label_does_not_borrow_numeric_or_nearby_deadline(self):
        for label in [None,'ABSENT']:
            with self.subTest(label=label):
                sc=sample();request=sc['planning']['stakeholders'][0]
                if label=='ABSENT':del request['needed_by_label']
                else:request['needed_by_label']=None
                c=Center(Path(self.tmp.name)/('unknown-'+str(label)),scenario=sc)
                self.assertIsNone(linked(c)['request_context']['useful_by_label'])
        sc=sample();del sc['requirements'][0]['request_link'];del sc['planning']['stakeholders'][0]['requester']
        c=Center(Path(self.tmp.name)/'no-link',scenario=sc)
        self.assertTrue(all('request_context' not in h for h in heads(c)))
    def test_nullable_label_survives_overdue_tick_without_inventing_review_date(self):
        self.update(lambda p:p['stakeholders'][0].update(needed_by_label=None,expected_by_label=None))
        s=self.act('planning_tick',day=41)
        requests=[h for h in s['planning_view']['heads_up'] if h['id']=='answer']
        self.assertEqual(1,len(requests))
        self.assertIn('usable answer expected 20, needed 40',requests[0]['changed'])
        h=linked(self.c)
        self.assertIsNone(h['request_context']['useful_by_label'])
        self.assertNotIn('J0 10:40',json.dumps(h['request_context']))
        self.assertEqual('waiting',h['request_context']['request_status'])
        self.assertEqual(s,Center(self.c.directory,create=False).view())
    def test_invalid_import_bindings_and_ambiguous_aliases_fail(self):
        mutations=[lambda s:s['requirements'][0]['request_link'].update(project_id='other-project'),
                   lambda s:s['requirements'][0]['request_link'].update(scope='other-scope'),
                   lambda s:s['requirements'][0]['request_link'].update(revision='v2'),
                   lambda s:s['requirements'][0]['request_link'].update(stakeholder_id='missing'),
                   lambda s:s['requirements'][0]['request_link'].update(extra='alias'),
                   lambda s:s['requirements'][0].update(request_link=None),
                   lambda s:s['planning']['stakeholders'].append(copy.deepcopy(s['planning']['stakeholders'][0])),
                   lambda s:s['planning']['stakeholders'][0].pop('requester')]
        for mutate in mutations:
            sc=sample();mutate(sc)
            with self.subTest(scenario=sc):
                with self.assertRaises(Invalid):validate(sc)
    def test_same_local_ids_in_other_project_cannot_borrow_request(self):
        sc=sample();sc['project']['id']='other-project'
        with self.assertRaisesRegex(Invalid,'cross-project'):validate(sc)
        sc['requirements'][0]['request_link']['project_id']='other-project'
        sc['planning']['stakeholders'][0].update(requester='Different fictional requester',needed_by_label='Other own clock')
        other=Center(Path(self.tmp.name)/'other',scenario=sc)
        self.assertEqual('Other own clock',linked(other)['request_context']['useful_by_label'])
        self.assertEqual('J0 10:40',linked(self.c)['request_context']['useful_by_label'])
    def test_reshape_keeps_explicit_old_binding_unavailable_without_date(self):
        self.act('reshape',new_revision='v2',reason='New exact revision, no inferred carryover')
        r=linked(self.c)['request_context'];self.assertEqual('unavailable',r['status'])
        self.assertEqual('v1',r['link']['revision']);self.assertNotIn('useful_by_label',r);self.assertNotIn('requester',r)
        self.assertEqual('v1',self.c.state()['scenario']['requirements'][0]['request_link']['revision'])
    def test_updated_deleted_ambiguous_or_requesterless_request_is_unavailable(self):
        original=copy.deepcopy(self.c.state()['planning']['stakeholders'])
        for requests in [[],original+original,[{k:v for k,v in original[0].items() if k!='requester'}]]:
            self.update(lambda p:p.update(stakeholders=requests))
            r=linked(self.c)['request_context'];self.assertEqual('unavailable',r['status'])
            self.assertNotIn('useful_by_label',r);self.assertNotIn('requester',r)
        self.update(lambda p:p.update(stakeholders=original))
        self.assertEqual('available',linked(self.c)['request_context']['status'])
    def test_answered_withheld_retains_hold_completed_approval_adds_no_head(self):
        self.act('verify',kind='static_paper',scope='review');s=self.c.state();eid=list(s['evidence'])[-1]
        self.act('make_packet',seat='helper',scope='review',evidence_ids=[eid]);packet=list(self.c.state()['packets'])[-1]
        payload=dict(packet_id=packet,scope='review',reviewer_id='Coordinator',reviewer_generation=1,approval_type='paper',reason='Explicit bounded review; unrelated functional proof stays unverified',provenance=prov())
        self.act('record_approval',status='withheld',**payload)
        self.update(lambda p:p['stakeholders'][0].update(status='answered'))
        h=linked(self.c);self.assertEqual('withheld',h['approval_state']);self.assertIn(payload['reason'],h['move'])
        self.assertEqual('answered',h['request_context']['request_status'])
        self.act('record_approval',status='approved',**payload)
        self.assertFalse(any(x.get('requirement_id')=='helper-review' for x in heads(self.c)))
        self.assertTrue(all('request_context' not in x for x in heads(self.c)))


if __name__=='__main__':unittest.main()
