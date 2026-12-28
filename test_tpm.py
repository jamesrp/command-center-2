import copy
import json
import tempfile
import unittest
from pathlib import Path
from center import Center,Rejected
from dashboard import ROOT
from planning import view


def planning_sample():
    scenario=json.loads((ROOT/'examples/shell.json').read_text())
    p=scenario['planning']
    p.update(day=0,units='Synthetic scenario days',milestones=dict(code_complete=4,launch=5),estimates=None,
             capacity=dict(status='offered',owner='Engineer A',offer_id='engineer-a-block',latest_confirmation=2,window=dict(start=1,end=2,scope='Synthetic full-stack collaboration')),
             stakeholders=[dict(id='policy-answer',question='Usable scoped policy answer',expected_by=6,needed_by=3,touch_sent=0,status='waiting')],
             contracts={'contract':'v2'},tasks=[dict(id=t,title=t) for t in ['contract','consumer-a','consumer-b','integration','activation','independent-a','independent-b']],
             dependencies=[dict(source='contract',target=t,type='can_build_against',speculative=True,contract='contract',consumed_revision='v1') for t in ['consumer-a','consumer-b']]+[
                 dict(source=t,target='integration',type='must_land_before',speculative=False) for t in ['consumer-a','consumer-b']]+[
                 dict(source='integration',target='activation',type='must_land_before',speculative=False)])
    return scenario


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.sc=planning_sample()
        self.c=Center(Path(self.temp.name)/'state',scenario=self.sc)
    def act(self,action,**payload):return self.c.command(action,payload,self.c.state()['version'])
    def test_custom_identity_window_and_deadline_replace_toy_constants(self):
        c=self.sc['planning']['capacity']
        with self.assertRaisesRegex(Rejected,'Exact configured'):self.act('capacity_confirm',owner='Unconfigured engineer',offer_id=c['offer_id'],window=c['window'])
        s=self.act('capacity_confirm',owner=c['owner'],offer_id=c['offer_id'],window=c['window'])
        self.assertEqual('accelerated',s['planning_view']['working_mode'])
        self.assertEqual(c['window'],s['planning']['capacity']['window'])
        s=self.act('capacity_withdraw');self.assertEqual('ordinary',s['planning_view']['working_mode'])
    def test_expired_capacity_is_not_a_booking(self):
        for bad in (float('inf'),float('nan')):
            with self.assertRaises(Rejected):self.act('planning_tick',day=bad)
        s=self.act('planning_tick',day=3)
        self.assertEqual('missed',s['planning']['capacity']['status'])
        c=self.sc['planning']['capacity']
        with self.assertRaisesRegex(Rejected,'timely'):self.act('capacity_confirm',owner=c['owner'],offer_id=c['offer_id'],window=c['window'])
    def test_configured_exposure_milestones_useful_dates_and_no_toy_forecast(self):
        s=self.c.view()['planning_view']
        self.assertIsNone(s['forecast'])
        self.assertEqual({'code_complete':4,'launch':5},s['milestones'])
        self.assertEqual(['consumer-a','consumer-b'],s['exposure']['rework_exposed'])
        self.assertEqual(['activation','integration'],s['exposure']['downstream_waiting'])
        self.assertEqual(['independent-a','independent-b'],s['exposure']['unaffected'])
        words=json.dumps(s['heads_up'])
        self.assertEqual('Engineer A',s['capacity']['owner']);self.assertNotIn('B variant',words);self.assertNotIn('D4–D6',words)
        old=copy.deepcopy(self.sc['planning']);old['stakeholders'][0].update(expected_by=2,needed_by=3,touch_sent=-100)
        self.assertNotIn('policy-answer',[h['id'] for h in view(old)['heads_up']])
    def test_validated_planning_updates_and_new_offer_need_separate_confirmation(self):
        p=copy.deepcopy(self.sc['planning']);p['milestones']['launch']=8;p['stakeholders'][0]['expected_by']=7
        s=self.act('update_planning',planning=p,reason='Explicit observed useful-answer slip')
        self.assertEqual(8,s['planning_view']['milestones']['launch'])
        bad=copy.deepcopy(p);bad['capacity']['status']='confirmed'
        with self.assertRaisesRegex(Rejected,'cannot confirm'):self.act('update_planning',planning=bad,reason='Hoped-for capacity')
        s=self.act('capacity_offer',owner='Second fictional engineer',offer_id='second-offer',window=dict(start=7,end=9,scope='whole stack'),latest_confirmation=6,reason='New explicit synthetic block proposal')
        self.assertEqual('offered',s['planning']['capacity']['status'])
        self.assertEqual('ordinary',s['planning_view']['working_mode'])
        cap=s['planning']['capacity']
        s=self.act('capacity_confirm',owner=cap['owner'],offer_id=cap['offer_id'],window=cap['window'])
        self.assertEqual('accelerated',s['planning_view']['working_mode'])

    def test_explicit_illustrative_estimates_do_not_use_pr_count(self):
        p=copy.deepcopy(self.sc['planning']);p['estimates']=dict(agent_ready=3,hours_per_day=8,launch_prep_days=1,
            ordinary=dict(owner_wait=[1,2],reviewer_wait=[2,5],revision_wait=[1,3],hands_on_hours=[2,4]),
            accelerated=dict(owner_wait=[0,0],reviewer_wait=[.5,2],revision_wait=[0,0],hands_on_hours=[2,4]))
        one=view(p)['forecast'];p['pr_count']=12
        self.assertEqual(one,view(p)['forecast'])
        self.assertLessEqual(len(view(p)['heads_up']),4)
        self.assertEqual(len(p['tasks']),len(view(p)['tasks']))

if __name__=='__main__':unittest.main()
