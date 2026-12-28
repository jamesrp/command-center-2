"""Goals that carry out a list of steps, which the person approved once."""
import unittest
from datetime import timedelta
import goals_brief
import inbox
from runs_mailbox import Mailbox
from runs_state import id_for
from test_goals import REPO, GoalCase

LIST = ['Read guides from a file', 'Show them offline', 'Say when they are old']


class StepsCase(GoalCase):
    def build(self, **fields):
        self.goal = self.goals.create(dict(dict(request_id='build', project='guide', title='Offline guides', tasks=LIST), **fields))
        self.goals.tick()
        return self.now()

    def states(self):
        return [t['state'] for t in self.now()['tasks']]

    def box(self):
        """The agent that was started last, at work until the test is over."""
        box = Mailbox(self.worker.directory(self.launches[-1]['attempt']), self.clock)
        self.addCleanup(box.close)
        self.assertTrue(box.begin('s'))
        return box


class GoingOnTests(StepsCase):
    def test_each_step_starts_when_the_one_before_is_done(self):
        shown = self.build()
        self.assertEqual((['Step 1 of 3: ' + LIST[0]], 'working', ['now', 'later', 'later']), (self.titles(), shown['status'], self.states()))
        self.later(3)
        self.assertEqual(1, len(self.launches))
        self.agent('Pushed guides-1 and opened a draft.')
        self.assertEqual(['Step 1 of 3: ' + LIST[0], 'Step 2 of 3: ' + LIST[1]], self.titles())
        self.assertIn('Pushed guides-1 and opened a draft.', self.launches[1]['context'])
        self.agent('Pushed guides-2.')
        self.assertEqual([], self.now()['questions'])
        self.agent('Pushed guides-3.')
        shown = self.now()
        self.assertEqual(('done', 'Every step is done.', 3, ['done'] * 3), (shown['status'], shown['detail'], len(self.launches), self.states()))
        self.assertEqual(['worked'] * 3, [s['outcome'] for s in shown['history']])

    def test_the_result_is_shown_once_at_the_end(self):
        self.build(tasks=LIST[:2])
        self.agent('First words')
        self.assertEqual([], [c for c in inbox.cards(self.app) if c['kind'] in ('goal', 'run')])
        self.agent('Last words')
        card, = [c for c in inbox.cards(self.app) if c['kind'] in ('goal', 'run')]
        self.assertEqual(('See what agents built: Offline guides', 'watch'), (card['title'], card['lane']))
        self.assertIn('Last words', card['why'])
        self.later(60 * 24 * 4)
        self.assertEqual([card['id']], [c['id'] for c in inbox.cards(self.app) if c['kind'] in ('goal', 'run')])

    def test_what_an_agent_is_told(self):
        self.build(stack='main', note='The guides are in Markdown.')
        context = self.launches[0]['context']
        for part in ('step 1 of 3', LIST[0], '3. ' + LIST[2], 'as a draft', 'do not mark a pull request as ready, ask for a review', 'Do not merge',
                     'sees only what you pushed', 'code stack main', 'The guides are in Markdown.'):
            self.assertIn(part, context)

    def test_the_longest_list_still_fits(self):
        rows = [str(n) + ' ' + 'x' * 1490 for n in range(30)]
        self.build(tasks=rows, note='n' * 4000)
        for n in range(30):
            context = self.launches[-1]['context']
            self.assertLessEqual(len(context), goals_brief.LIMIT)
            self.assertIn(rows[n], context)
            self.assertIn('n' * 4000, context)
            if n:
                self.assertIn('The agent of step ' + str(n) + ' said', context)
            self.agent('s' * 9000)
        self.assertEqual('done', self.now()['status'])      # Also: a list is not held up by the limit of agents in a day.

    def test_a_restart_neither_loses_nor_repeats_a_step(self):
        self.build()
        self.restart()
        self.goals.tick()
        self.agent('One')
        self.restart()
        self.goals.tick()
        self.assertEqual(2, len(self.launches))


class StoppingTests(StepsCase):
    def test_a_failed_step_is_tried_again_and_then_asked_about(self):
        self.build()
        self.agent('The tests need a server.', 'failed')
        self.assertEqual(['Step 1 of 3: ' + LIST[0]] * 2, self.titles())
        self.assertIn('An earlier agent began your step', self.launches[1]['context'])
        self.assertIn('The tests need a server.', self.launches[1]['context'])
        self.agent('Still no server.', 'failed')
        shown = self.now()
        self.assertEqual(('needs_person', 2), (shown['status'], len(self.launches)))
        self.assertRegex(shown['questions'][0]['why'], '2 agents tried and did not finish it. The steps after it wait. The last one said: Still no server')
        card, = [c for c in inbox.cards(self.app) if c['kind'] in ('goal', 'run')]
        self.assertEqual('today', card['lane'])
        self.answer('try_again', note='Use the one on port 9.')
        self.assertIn('Use the one on port 9.', self.launches[2]['context'])
        self.agent('Done')
        self.assertNotIn('Use the one on port 9.', self.launches[3]['context'])

    def test_a_step_can_be_skipped(self):
        self.build(guardrails=dict(attempts=1))
        self.agent('No', 'failed')
        self.answer('skip')
        self.assertEqual((['skipped', 'now', 'later'], 'Step 2 of 3: ' + LIST[1]), (self.states(), self.titles()[-1]))
        self.assertIn(LIST[0] + ' (skipped by the person)', self.launches[-1]['context'])
        self.agent()
        self.agent()
        self.assertEqual('Every step is done, except 1, which you skipped.', self.now()['detail'])

    def test_an_agent_that_asks_holds_the_list(self):
        self.build()
        self.box().beat(question=dict(id='q', text='Which folder?'))
        self.later(1)
        shown = self.now()
        self.assertEqual(('waiting', 1), (shown['status'], len(self.launches)))
        self.assertIn('waiting for an answer', shown['detail'])
        self.assertEqual(['run'], [c['kind'] for c in inbox.cards(self.app) if c['kind'] in ('goal', 'run')])

    def test_after_the_person_stops_an_agent_nothing_starts(self):
        self.build()
        self.agent('Half of it is pushed.', 'stopped')
        self.assertEqual(('stopped', 1), (self.now()['questions'][0]['kind'], len(self.launches)))
        self.answer('carry_on')
        self.assertEqual(['Step 1 of 3: ' + LIST[0]] * 2, self.titles())
        self.agent('No', 'failed')                      # The stopped one was no failure, so there is one more try.
        self.assertEqual(3, len(self.launches))

    def test_paused_and_resumed(self):
        self.build()
        self.act('pause')
        self.agent('One')
        self.later(60)
        self.assertEqual((1, 'paused'), (len(self.launches), self.now()['status']))
        self.act('resume')
        self.assertEqual(['done', 'now', 'later'], self.states())
        self.assertEqual(2, len(self.launches))

    def test_an_agent_that_never_began_is_no_try(self):
        self.build(guardrails=dict(attempts=1))
        self.later(4)
        self.assertEqual('never_began', self.now()['history'][0]['result'])
        self.assertEqual(['now', 'later', 'later'], self.states())
        self.later(1)
        self.assertEqual(2, len(self.launches))

    def test_a_step_that_was_given_up_too_early_is_not_done_again(self):
        self.build()
        box = self.box()
        self.later(10)
        run = self.app.runs.get(id_for(self.now()['history'][0]['id']))
        self.assertEqual('lost', run['status'])
        self.app.runs.act(run['id'], 'close', dict(attempt=run['attempts'][-1]['id'], outcome='abandoned', note='No sign of it'))
        self.act('pause')
        self.act('resume')
        self.answer('gone')
        self.assertEqual(['Step 1 of 3: ' + LIST[0]] * 2, self.titles())
        self.act('pause')
        self.agent('I found it done already.', 'failed')
        box.finish('succeeded', 'I had only lost contact.', 'B')
        box.close()
        self.app.runs.refresh()
        self.act('resume')
        self.assertEqual((['done', 'now', 'later'], 'Step 2 of 3: ' + LIST[1]), (self.states(), self.titles()[-1]))
        self.assertIn('I had only lost contact.', self.launches[-1]['context'])

    def test_a_run_that_the_person_closes_as_done_counts(self):
        self.build()
        self.box()
        self.later(10)
        run = self.app.runs.get(id_for(self.now()['history'][0]['id']))
        self.app.runs.act(run['id'], 'close', dict(attempt=run['attempts'][-1]['id'], outcome='done', note='I finished it myself.'))
        self.goals.tick()
        self.answer('gone')
        self.assertEqual(['done', 'now', 'later'], self.states())

    def test_a_failed_run_that_the_person_closes_as_done_settles_the_question(self):
        self.build(guardrails=dict(attempts=1))
        self.agent('No', 'failed')
        run = self.app.runs.get(id_for(self.now()['history'][0]['id']))
        self.app.runs.act(run['id'], 'close', dict(attempt=run['attempts'][-1]['id'], outcome='done', note='I finished it myself.'))
        self.goals.tick()
        self.assertEqual((['done', 'now', 'later'], []), (self.states(), self.now()['questions']))
        self.assertIn('I finished it myself.', self.launches[-1]['context'])

    def test_a_step_whose_agent_the_person_resumed_counts(self):
        self.build(guardrails=dict(attempts=1))
        self.agent('Out of tokens.', 'failed')
        run, asked = id_for(self.now()['history'][0]['id']), self.now()['questions'][0]['kind']
        self.assertEqual('gave_up', asked)
        self.clock.advance(self.clock.now() + timedelta(minutes=5))
        self.app.runs.act(run, 'resume', dict(attempt=self.app.runs.get(run)['attempts'][-1]['id']))
        self.goals.tick()
        self.assertEqual([], self.now()['questions'])
        self.agent('Now it is done.')
        self.assertEqual(['done', 'now', 'later'], self.states())
        self.assertIn('Now it is done.', self.launches[-1]['context'])
        self.assertRegex(self.goals.replaced(self.app.runs.get(run))[0], 'started a newer agent')


class SharingTests(StepsCase):
    """Other agents on the same code stack."""

    def test_a_repair_gets_its_turn_between_two_steps(self):
        self.build(stack='main')
        self.agent('One')
        steps, self.goal = self.goal, self.goals.create(dict(request_id='land', project='guide', title='Land it', stack='main'))
        box = self.box()
        self.hub.approve(41)
        self.hub.merge_fails(41)
        self.later(15)
        self.assertEqual(2, len(self.launches))         # The repair waits for the step.
        self.assertIn('Another agent is working', self.now()['detail'])
        box.finish('succeeded', 'Two', 'B')
        box.close()
        for _ in range(4):
            self.later(1)
        self.assertRegex(self.titles()[-1], 'Fix the failed merge of #41')
        self.assertEqual(3, len(self.launches))
        self.assertIn('Another agent is working', self.goals.get(steps['id'])['detail'])
        self.agent('Fixed', work=lambda: self.hub.push(41))
        for _ in range(12):
            self.later(1)
        self.assertEqual('Step 3 of 3: ' + LIST[2], next(t for t in self.titles() if t.startswith('Step 3')))

    def repair(self):
        """A goal for the stack whose agent is at work on a failed merge."""
        self.goal = self.goals.create(dict(request_id='land', project='guide', title='Land it', stack='main'))
        self.hub.approve(41)
        self.hub.merge_fails(41)
        self.later(15)

    def assert_cannot_go_on(self, goal):
        run = self.app.runs.get(id_for(self.goals.get(goal['id'])['history'][0]['id']))
        self.assertTrue({'resume', 'start_again'}.isdisjoint(run['actions']))
        for action in ('resume', 'start_again'):
            self.refused(409, 'Two could undo each other', self.app.runs.act, run['id'], action, dict(attempt=run['attempts'][-1]['id']))

    def test_the_run_of_a_step_is_not_resumed_beside_a_repair(self):
        self.build(stack='main', guardrails=dict(attempts=1))
        self.agent('No', 'failed')
        steps = self.goal
        self.repair()
        self.assertRegex(self.titles()[-1], 'Fix the failed merge')
        self.box()
        self.assert_cannot_go_on(steps)

    def test_nor_a_repair_beside_a_step_or_one_list_beside_another(self):
        self.repair()
        self.agent('No', 'failed')
        self.later(1)
        self.act('pause')
        land = self.goal
        self.build(stack='main', guardrails=dict(attempts=1))
        self.assertEqual(2, len(self.launches))
        self.box().finish('failed', 'No', 'B')
        self.goals.tick()
        first = self.goal
        self.build(request_id='b', title='B', stack='main')
        self.box()
        self.assert_cannot_go_on(land)
        self.assert_cannot_go_on(first)

    def test_no_agent_from_a_card_beside_a_resumed_one(self):
        self.build(stack='main', guardrails=dict(attempts=1))
        self.agent('No', 'failed')
        self.later(1)
        run = self.app.runs.get(id_for(self.now()['history'][0]['id']))
        self.app.runs.act(run['id'], 'resume', dict(attempt=run['attempts'][-1]['id']))
        self.box()
        self.hub.merge_fails(41)
        self.hub.refresh('hub')
        card = next(c for c in inbox.cards(self.app) if '#41' in c['title'])
        self.refused(409, 'Two could undo each other', self.app.runs.start,
                     dict(request_id='c', project='guide', goal='Fix it', stack='main', card_id=card['id']))

    def test_a_pull_request_that_is_only_linked_by_its_branch_counts(self):
        self.hub.pulls[50] = dict(self.hub.pulls[41], title='Outside', base='part-44', branch='outside', head='c50.1')
        row = self.hub._row

        def outside(kind, external_id, facts):
            found = row(kind, external_id, facts)
            return dict(found, subject=dict(project='guide', stack=None)) if external_id.endswith('#50') else found
        self.hub._row = outside
        self.hub.approve(50)
        self.hub.merge_fails(50)
        self.hub.refresh('hub')
        self.build(stack='main')
        self.box()
        self.goal = self.goals.create(dict(request_id='land', project='guide', title='Land 50', pull_requests=[REPO + '#50']))
        self.goals.tick()
        self.assertEqual(1, len(self.launches))
        self.assertIn('Another agent is working', self.now()['detail'])

    def test_a_restack_after_a_long_repair_still_goes_first(self):
        self.build(stack='main')
        self.box().finish('succeeded', 'One', 'B')
        self.hub.approve(41)
        self.hub.merge_fails(41)
        self.hub.refresh('hub')
        self.goals.create(dict(request_id='land', project='guide', title='Land it', stack='main'))
        for _ in range(4):
            self.later(1)
        self.assertRegex(self.titles()[-1], 'Fix the failed merge')
        box = self.box()
        for _ in range(12):
            self.later(1)
        self.hub.push(41)
        box.finish('succeeded', 'Fixed', 'B')
        box.close()
        for _ in range(20):
            self.clock.advance(self.clock.now() + timedelta(seconds=10))
            self.goals.tick()
        self.assertRegex(self.titles()[2], 'Restack')

    def test_today_does_not_offer_what_the_goal_repairs_next(self):
        self.build(stack='main')
        box = self.box()
        self.repair()

        def lane():
            return next(c['lane'] for c in inbox.cards(self.app) if '#41' in c['title'])
        self.assertEqual('watch', lane())
        box.finish('succeeded', 'One', 'B')
        box.close()
        self.goals.tick()
        self.assertIn('Waiting a moment to see what the last agent did', self.now()['detail'])
        self.assertEqual('watch', lane())
        self.hub.down = True        # Then nothing can start, and the goal must not keep that to itself.
        for _ in range(26):
            self.later(5)
        self.assertEqual(['unreadable'], [q['kind'] for q in self.now()['questions']])
        self.hub.down = False
        self.later(10)
        self.assertEqual([], self.now()['questions'])
        self.assertRegex(self.titles()[-1], 'Fix the failed merge')

    def test_a_quiet_goal_beside_it_costs_little_time(self):
        self.begin()
        first, self.goal = self.goal, None
        self.build(stack='main')
        for _ in range(3):
            self.later(1)
        self.agent('One')
        for _ in range(4):
            self.later(1)
        self.assertEqual('Step 2 of 3: ' + LIST[1], self.titles()[-1])
        self.assertEqual('waiting', self.goals.get(first['id'])['status'])

    def test_two_lists_on_one_stack_take_turns_and_without_one_they_do_not(self):
        self.build(stack='main')
        self.build(request_id='b', title='B', stack='main')
        self.assertEqual(1, len(self.launches))
        self.assertIn('Another agent is working', self.now()['detail'])
        self.build(request_id='c', title='C')
        self.assertEqual(2, len(self.launches))

    def test_an_agent_that_the_person_started_on_the_stack_goes_first(self):
        self.app.runs.start(dict(request_id='mine', project='guide', goal='Try something', stack='main'))
        self.build(stack='main')
        self.assertEqual(1, len(self.launches))
        self.agent()
        self.assertEqual(2, len(self.launches))


class ChangingTests(StepsCase):
    def test_what_has_not_begun_can_change(self):
        self.build()
        self.agent('One')
        self.act('change', tasks=[*LIST[:2], '  Something\n else ', 'And more'])
        self.assertEqual([*LIST[:2], 'Something else', 'And more'], [t['text'] for t in self.now()['tasks']])
        self.refused(409, 'already begun step 2', self.goals.act, self.goal['id'], 'change', dict(tasks=[LIST[0], 'Other']))
        self.refused(409, 'already begun step 2', self.goals.act, self.goal['id'], 'change', dict(tasks=LIST[:1]))

    def test_refusals(self):
        self.hub.refresh('hub')

        def create(**fields):
            self.goals.create(dict(dict(request_id='x', project='guide', title='T', tasks=LIST), **fields))
        self.refused(400, 'list 1 to 30', create, tasks=[])
        self.refused(400, 'list 1 to 30', create, tasks=['a'] * 31)
        self.refused(400, 'nonempty', create, tasks=['a', ' '])
        self.refused(400, '1500 characters', create, tasks=['a' * 1501])
        self.refused(400, 'not both', create, pull_requests=[REPO + '#41'])
        self.refused(400, 'only attempts', create, guardrails=dict(fix_merge='ask'))
        self.begin()
        self.refused(400, 'Unknown fields', self.goals.act, self.goal['id'], 'change', dict(tasks=LIST))

    def test_a_goal_for_the_stack_can_stand_beside_it(self):
        self.begin()
        self.build(stack='main')
        self.assertEqual({'pull_request_stack', 'build'}, {g['kind'] for g in self.goals.view()['goals']})


if __name__ == '__main__':
    unittest.main()
