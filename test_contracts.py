import copy
import unittest
import contracts
from contracts import ContractError


def card(**changes):
    return dict(dict(
        id=contracts.card_id('review', dict(project='alpha', stack='main', revision='r1'), 'club/guide#7'),
        kind='review', title='Review the star map labels', subject=dict(project='alpha', stack='main', revision='r1'),
        priority='P0', lane='today', holder={'is': 'you'}, why='Robin asked for a review', consequence='Printing waits',
        evidence=[dict(source='forge', external_id='club/guide#7', version='a', observed_at='2042-03-10T09:00:00Z')]), **changes)


class SubjectTests(unittest.TestCase):
    def test_only_a_code_stack_has_a_revision(self):
        self.assertEqual(dict(project='alpha', workstream='legal', stack=None, revision=None),
                         contracts.subject(dict(project='alpha', workstream='legal')))
        with self.assertRaisesRegex(ContractError, 'only a code stack'):
            contracts.subject(dict(project='alpha', revision='r1'))
        for bad in (None, {}, dict(project='../x'), dict(project='alpha', branch='x')):
            with self.subTest(bad), self.assertRaises(ContractError):
                contracts.subject(bad)


class ObservationTests(unittest.TestCase):
    BASE = dict(source='forge', external_id='club/guide#7', version='a', kind='pull_request',
                subject=dict(project='alpha', stack='main'), observed_at='2042-03-10T11:00:00+02:00',
                facts=dict(title='Add star map', state='open', author='robin'))

    def test_unreported_facts_are_none_and_times_are_utc(self):
        o = contracts.observation(self.BASE)
        self.assertIsNone(o['facts']['checks'])
        self.assertEqual('2042-03-10T09:00:00.000000Z', o['observed_at'])
        self.assertEqual(o, contracts.observation(o), 'checking twice changes nothing')

    def test_advice_and_misspellings_are_refused(self):
        with self.assertRaisesRegex(ContractError, 'unknown next_move'):
            contracts.observation(dict(self.BASE, next_move='Nudge Robin'))
        for facts, message in ((dict(cheks='passing'), 'unknown cheks'), (dict(checks='green'), 'facts.checks'),
                               (dict(draft='no'), 'facts.draft'), (dict(title=None), 'facts.title'),
                               (dict(reviewers=[dict(person='kim', state='maybe')]), 'reviewers.state')):
            with self.subTest(facts), self.assertRaisesRegex(ContractError, message):
                contracts.observation(dict(self.BASE, facts=dict(self.BASE['facts'], **facts)))

    def test_goal_lists_what_it_handles_and_its_next_check_is_not_news(self):
        goal = dict(self.BASE, kind='goal', facts=dict(title='Keep the maps moving', status='working', choices=['Wait', 'Retry'], next_check='2042-03-10T10:00:00Z',
                                                       handles=[dict(source='forge', external_id='club/guide#7', action='fix')]))
        later = dict(goal, facts=dict(goal['facts'], next_check='2042-03-10T11:00:00Z'))
        self.assertEqual(contracts.content_version(goal), contracts.content_version(later))
        self.assertEqual(['Wait', 'Retry'], contracts.observation(goal)['facts']['choices'])
        with self.assertRaisesRegex(ContractError, 'facts.choices'):
            contracts.observation(dict(goal, facts=dict(goal['facts'], choices=['Wait', ' '])))
        with self.assertRaisesRegex(ContractError, 'handles.action'):
            contracts.observation(dict(goal, facts=dict(goal['facts'], handles=[dict(goal['facts']['handles'][0], action='merge')])))
        answer = dict(source='forge', external_id='club/guide#7', person='Kim', by='agent')
        self.assertEqual([dict(answer, revision=None, at=None)], contracts.observation(
            dict(goal, facts=dict(goal['facts'], answered=[answer])))['facts']['answered'])
        with self.assertRaisesRegex(ContractError, 'answered.by'):
            contracts.observation(dict(goal, facts=dict(goal['facts'], answered=[dict(answer, by='robot')])))

    def test_merge_attempt_keeps_the_reason_and_refuses_an_unknown_outcome(self):
        attempt = dict(self.BASE, source='merges', kind='merge_attempt', facts=dict(
            pull_request='club/guide#7', attempt='12', status='failed', cause='checks', failing_checks=['build'],
            reason='maps.py: name not found', finished_at='2042-03-10T10:00:00+02:00'))
        facts = contracts.observation(attempt)['facts']
        self.assertEqual((['build'], '2042-03-10T08:00:00.000000Z', None), (facts['failing_checks'], facts['finished_at'], facts['started_at']))
        for bad in (dict(status='broken'), dict(cause='weather'), dict(pull_request=None)):
            with self.subTest(bad), self.assertRaises(ContractError):
                contracts.observation(dict(attempt, facts=dict(attempt['facts'], **bad)))

    def test_only_availability_spans_projects(self):
        with self.assertRaisesRegex(ContractError, 'only availability'):
            contracts.observation(dict(self.BASE, subject=None))

    def test_content_version_follows_the_facts_and_not_the_time(self):
        version = contracts.content_version(self.BASE)
        self.assertEqual(version, contracts.content_version(dict(self.BASE, observed_at='2042-03-11T00:00:00Z')))
        run = dict(self.BASE, kind='run', facts=dict(goal='Count', status='running', attempt='1', last_heartbeat='2042-03-10T09:00:00Z'))
        beat = dict(run, facts=dict(run['facts'], last_heartbeat='2042-03-10T09:01:00Z'))
        self.assertEqual(contracts.content_version(run), contracts.content_version(beat))
        changed = dict(self.BASE, facts=dict(self.BASE['facts'], checks='failing'))
        self.assertNotEqual(version, contracts.content_version(changed))


class CardTests(unittest.TestCase):
    def test_id_survives_a_new_revision_but_not_another_stack(self):
        one = contracts.card_id('review', dict(project='alpha', stack='main', revision='r1'), 'x')
        self.assertEqual(one, contracts.card_id('review', dict(project='alpha', stack='main', revision='r2'), 'x'))
        self.assertNotEqual(one, contracts.card_id('review', dict(project='alpha', stack='other', revision='r1'), 'x'))

    def test_evidence_key_changes_with_a_new_version_only(self):
        first = contracts.card(card())
        seen_again, changed = copy.deepcopy(card()), copy.deepcopy(card())
        seen_again['evidence'][0]['observed_at'] = '2042-03-10T10:00:00Z'
        changed['evidence'][0]['version'] = 'b'
        self.assertEqual(first['evidence_key'], contracts.card(seen_again)['evidence_key'])
        self.assertNotEqual(first['evidence_key'], contracts.card(changed)['evidence_key'])
        self.assertEqual(first, contracts.card(first))

    def test_held_cards_say_why_and_other_holders_are_named(self):
        for changes, message in ((dict(lane='held'), 'held_reason'), (dict(held_reason='x'), 'held_reason'),
                                 (dict(holder={'is': 'other'}), 'holder.name'), (dict(evidence=[]), 'evidence')):
            with self.subTest(changes), self.assertRaisesRegex(ContractError, message):
                contracts.card(card(**changes))
        contracts.card(card(lane='held', held_reason='Check against the new revision'))


class EventTests(unittest.TestCase):
    def test_kind_prefix_and_plain_json_payload(self):
        good = dict(key='k', kind='card.deferred', stream='card:x', subject=dict(project='alpha'), at='2042-03-10T09:00:00Z', actor='me')
        self.assertEqual({}, contracts.event(good)['payload'])
        for changes in (dict(kind='deferred'), dict(kind='message.sent'), dict(payload=[1]), dict(payload=dict(x=float('nan'))),
                        dict(payload=dict(x={1, 2})), dict(at='today')):
            with self.subTest(changes), self.assertRaises(ContractError):
                contracts.event(dict(good, **changes))


if __name__ == '__main__':
    unittest.main()
