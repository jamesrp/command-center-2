"""Complete-snapshot typed resolutions; no retained history or human gate approval."""
import copy
import json
import random
import tempfile
import unittest
from pathlib import Path
from center import Center
from inbox import Inbox
from inbox_test_fixtures import prepare_case, review_signal, decision_signal, bounded_signal

class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=prepare_case(Path(self.tmp.name)/'fresh');self.i=Inbox(self.path)
        self.payload=json.loads(self.i.app.config.signal_file.read_text())
        self.action=review_signal();self.payload['signals']=[copy.deepcopy(self.action)]
        self.action['decision_identity']='decision-alpha'
        self.marker=copy.deepcopy(self.action)
        self.marker.update(id='resolution-decision-alpha',observed_at='2042-03-10T09:45:00Z',facts=dict(status='substitute_accepted',primary_reviewer_out=False,critical_fixups=False),resolution=dict(status='resolved',authoritative=True,authority='Explicit synthetic source receipt',reason='Alternate accepted for this exact decision'))
    def run_signals(self,signals):
        self.i.app.config.signal_file.write_text(json.dumps(dict(version=1,signals=signals)))
        return self.signals_only(self.i.view())
    def signals_only(self,state):
        """Leave out the fixture's own project approvals."""
        for lane in ('today','watch','held'):state[lane]=[c for c in state[lane] if 'signal_ids' in c['details']]
        state['quiet']=[q for q in state['quiet'] if q['source']=='signals']
        return state
    def test_newer_authoritative_marker_suppresses_exact_action_with_receipt(self):
        s=self.run_signals([self.action,self.marker]);self.assertFalse(s['today']+s['watch'])
        self.assertFalse(s['held']);row,=s['quiet'];self.assertEqual('review-notice',row['external_id'])
        self.assertIn(self.marker['resolution']['reason'],row['reason']);self.assertIn(self.marker['resolution']['authority'],row['reason'])
    def test_untyped_substitute_accepted_does_not_clear_old_action(self):
        marker=copy.deepcopy(self.marker);del marker['resolution']
        s=self.run_signals([marker,self.action]);self.assertEqual(1,len(s['today']))
        self.assertEqual('route',s['today'][0]['details']['action'])
    def test_invalid_authority_common_validation_or_no_identity_never_clears(self):
        changes=[lambda m:m['resolution'].update(authoritative=False),lambda m:m['resolution'].update(authoritative=1),
                 lambda m:m['resolution'].update(authority=' '),lambda m:m['resolution'].update(reason=''),
                 lambda m:m.update(resolution=None),lambda m:m.pop('decision_identity'),lambda m:m.update(evidence=[]),
                 lambda m:m.pop('ask_origin'),lambda m:m.pop('owner'),lambda m:m.update(evidence=[{}]),
                 lambda m:m.update(evidence=[None]),lambda m:m.update(evidence=[dict(kind='doc',url={'bad':'URL'})])]
        for change in changes:
            marker=copy.deepcopy(self.marker);change(marker)
            s=self.run_signals([marker,self.action]);self.assertEqual(1,len(s['today']))
            self.assertTrue(s['warnings'])
    def test_expired_or_future_markers_do_not_clear(self):
        for observed,expires in [('2042-03-09T09:00:00Z','2042-03-09T10:00:00Z'),('2042-03-11T09:00:00Z','2042-03-11T12:00:00Z')]:
            marker=copy.deepcopy(self.marker);marker.update(observed_at=observed,expires_at=expires)
            s=self.run_signals([self.action,marker]);self.assertEqual(1,len(s['today']));self.assertTrue(s['warnings'])
    def test_equal_or_older_resolution_keeps_action_with_visible_conflict(self):
        for t in ['2042-03-10T09:30:00Z','2042-03-10T09:29:00Z']:
            marker=copy.deepcopy(self.marker);marker['observed_at']=t
            s=self.run_signals([marker,self.action]);self.assertEqual(1,len(s['today']))
            self.assertIn('A resolution of this decision exists',s['today'][0]['uncertainty'][0]);self.assertTrue(any(w['code']=='RESOLUTION_CONFLICT' for w in s['warnings']))
    def test_wrong_project_revision_gate_scope_seat_identity_or_reviewer_never_clears(self):
        for key,value in [('project_id','beta'),('revision','new-revision'),('requirement_id','other'),('scope','other'),('seat','other'),('decision_identity','decision-beta'),('reviewer_id','Other reviewer'),('reviewer_generation',2)]:
            marker=copy.deepcopy(self.marker);marker[key]=value
            s=self.run_signals([self.action,marker]);self.assertEqual(1,len(s['today']),(key,s))
    def test_new_other_decision_and_newer_same_decision_action_survive_without_reviving_old_notice(self):
        newer=copy.deepcopy(self.action);newer.update(id='new-fix',observed_at='2042-03-10T09:50:00Z',facts=dict(critical_fixups=True),next_move='Resolve the new fix')
        other_decision=copy.deepcopy(newer);other_decision.update(id='decision-beta-fix',decision_identity='decision-beta')
        s=self.run_signals([self.action,newer,self.marker,other_decision]);self.assertEqual(2,len(s['today']))
        self.assertFalse(any('review-notice' in c['details']['signal_ids'] for c in s['today']))
        self.assertTrue(any('decision-beta-fix' in c['details']['signal_ids'] for c in s['today']))
        self.assertTrue(s['warnings'])
    def test_complete_snapshot_permutations_repeat_and_old_replay_are_deterministic(self):
        signals=copy.deepcopy(self.payload['signals']);signals[0]=copy.deepcopy(self.action);signals.append(copy.deepcopy(self.marker))
        expected=self.run_signals(signals)
        for n in range(12):
            random.Random(n).shuffle(signals);self.assertEqual(expected,self.run_signals(signals))
        self.assertEqual(expected,self.signals_only(self.i.view()))
        old=self.run_signals([self.action]);self.assertEqual(1,len(old['today']))
        self.assertEqual(old,self.run_signals([self.action]))
    def test_duplicate_conflicting_source_id_rejects_all_and_warns_not_first_wins(self):
        collision=copy.deepcopy(self.action);collision['resolution']=copy.deepcopy(self.marker['resolution']);collision['observed_at']=self.marker['observed_at']
        a=self.run_signals([self.action,collision]);b=self.run_signals([collision,self.action])
        self.assertEqual(a,b);self.assertFalse(a['today']);self.assertTrue(any(w['code']=='DUPLICATE_SOURCE_ID' for w in a['warnings']))
    def test_current_replacement_reviewer_not_cleared_by_prior_generation_marker(self):
        c=Center(self.i.app.projects['alpha']['journal_dir'],create=False)
        c.command('replace_reviewer',dict(seat='owner',expected_generation=1,new_reviewer_id='New fictional reviewer',reason='Explicit fixture replacement'),c.state()['version'])
        action=copy.deepcopy(self.action);action.update(reviewer_id='New fictional reviewer',reviewer_generation=2)
        s=self.run_signals([action,self.marker]);self.assertEqual(1,len(s['today']));self.assertTrue(s['warnings'])
    def test_all_gate_bound_markers_require_current_reviewer_generation(self):
        c=Center(self.i.app.projects['beta']['journal_dir'],create=False)
        c.command('replace_reviewer',dict(seat='owner',expected_generation=1,new_reviewer_id='Replacement beta reviewer',reason='Explicit independent handoff'),c.state()['version'])
        action=bounded_signal()
        action['decision_identity']='beta-current-ask'
        self.assertNotIn('reviewer_id',action)
        marker=copy.deepcopy(action);marker.update(id='beta-resolution',observed_at='2042-03-10T09:45:00Z',resolution=copy.deepcopy(self.marker['resolution']),reviewer_id='Reviewer beta',reviewer_generation=1)
        for who,generation in [('Reviewer beta',1),('Replacement beta reviewer',1),('Replacement beta reviewer',True),('Replacement beta reviewer','2')]:
            marker.update(reviewer_id=who,reviewer_generation=generation)
            s=self.run_signals([action,marker]);self.assertEqual(1,len(s['today']))
            self.assertTrue(any('does not name the current reviewer' in w['detail'] for w in s['warnings']))
        marker.update(reviewer_id='Replacement beta reviewer',reviewer_generation=2)
        s=self.run_signals([action,marker]);self.assertFalse(s['today']+s['watch'])
        self.assertIn('Resolved: ',s['quiet'][0]['reason'])
    def test_malformed_optional_binding_keys_are_locally_rejected_in_both_passes(self):
        valid=copy.deepcopy(self.action)
        question=decision_signal()
        question['decision_identity']='decision-alpha'
        for key in ('scope','seat','requirement_id'):
            for bad in ([],{},['alias'],{'id':'alias'},None,42,True):
                for resolution in (False,True):
                    malformed=copy.deepcopy(question);malformed[key]=bad
                    if resolution:
                        malformed['resolution']=copy.deepcopy(self.marker['resolution'])
                        malformed['observed_at']=self.marker['observed_at']
                    s=self.run_signals([malformed,valid])
                    self.assertEqual(1,len(s['today']));self.assertEqual('review-notice',s['today'][0]['details']['signal_ids'][0])
                    self.assertTrue(any(w['code']=='INVALID_SIGNAL' for w in s['warnings']))
                    self.assertFalse(s['quiet'])
                    if resolution:self.assertTrue(s['warnings'])
    def test_real_current_revision_reshape_is_not_closed_by_previous_revision_marker(self):
        c=Center(self.i.app.projects['alpha']['journal_dir'],create=False)
        before=c.state()
        c.command('reshape',dict(new_revision='I',reason='New exact artifact with independently open fix'),before['version'])
        action=copy.deepcopy(self.action);action.update(id='current-I-fix',revision='I',facts=dict(critical_fixups=True))
        s=self.run_signals([self.marker,action]);self.assertEqual(1,len(s['today']))
        self.assertEqual(('I','decision-alpha'),(s['today'][0]['subject']['revision'],s['today'][0]['details']['decision_identity']))
        self.assertFalse(s['quiet'])
        current=c.view();self.assertEqual('blocked',current['launch_review']['status'])
        self.assertEqual(before['approvals'],current['approvals']);self.assertEqual(before['merges'],current['merges']);self.assertEqual(before['observations'],current['observations'])
        self.assertEqual('not_launched',current['rollout']['status'])
    def test_valid_other_gate_seat_and_project_resolutions_do_not_clear_shared_alias(self):
        original_center=Center(self.i.app.projects['alpha']['journal_dir'],create=False)
        scenario=original_center.state()['scenario']
        scenario['reviewers'].append(dict(id='other-seat',reviewer_id='Other legitimate reviewer',generation=1))
        requirement=copy.deepcopy(scenario['requirements'][0]);requirement.update(id='other-gate',seat='other-seat')
        scenario['requirements'].append(requirement)
        two_gate_path=self.path.parent/'legitimate-two-gates';Center(two_gate_path,scenario=scenario)
        config=json.loads(self.path.read_text());config['projects'][0]['journal_dir']='legitimate-two-gates';self.path.write_text(json.dumps(config));self.i=Inbox(self.path)
        own_gate_marker=copy.deepcopy(self.marker);own_gate_marker.update(id='other-gate-resolution',requirement_id='other-gate',seat='other-seat',reviewer_id='Other legitimate reviewer')
        own_project_marker=copy.deepcopy(self.marker);own_project_marker.update(id='other-project-resolution',project_id='beta',reviewer_id='Reviewer beta')
        for marker in [own_gate_marker,own_project_marker]:
            # Both markers are valid for their own existing reviewer/gate, not merely rejected aliases.
            target_action=copy.deepcopy(marker);target_action.pop('resolution');target_action.update(id='own-target-action',observed_at=self.action['observed_at'],facts=dict(critical_fixups=True))
            s=self.run_signals([self.action,marker,target_action])
            self.assertEqual(1,len(s['today']));self.assertEqual('review-notice',s['today'][0]['details']['signal_ids'][0])
            closed=[row for row in s['quiet'] if row['reason'].startswith('Resolved: ')]
            self.assertEqual(['own-target-action'],[row['external_id'] for row in closed])
            self.assertFalse(s['warnings'])
    def test_read_only_journals_and_project_gates_remain_unchanged(self):
        before={str(p):p.read_bytes() for p in self.path.parent.rglob('events.jsonl')}
        c=Center(self.i.app.projects['alpha']['journal_dir'],create=False);state=c.state()
        self.run_signals([self.marker,self.action]);self.i.view()
        self.assertEqual(state,c.state());self.assertEqual(before,{str(p):p.read_bytes() for p in self.path.parent.rglob('events.jsonl')})
        self.assertEqual('blocked',c.view()['launch_review']['status']);self.assertEqual('not_launched',c.view()['rollout']['status'])

if __name__=='__main__':unittest.main()
