"""What the person sees before they ask a reviewer to look again. All data is invented."""
import time
import unittest
import inbox
import new_commits
import review_account
from test_actions import ActionCase, FakeRuns
from test_inbox import ME
from test_sources import PATH, SEARCH, SourceCase, at, found, pull, review
from web import HttpError

REPO, ISSUE = 'repos/club/guide', 'repos/club/guide/issues/7'
FIRST = '?per_page=100&page=1'


def file(name='map.py', patch='@@ -1 +1 @@\n-old\n+new', **changes):
    return dict(dict(filename=name, status='modified', additions=1, deletions=1, sha='blob', patch=patch), **changes)


def commit(sha, message, *files, parents=1):
    """One commit with what it changes."""
    return dict(sha=sha, commit=dict(message=message, author=dict(name='Robin', date=at('08:30')), committer=dict(date=at('08:30'))),
                author=dict(login='robin'), parents=[dict(sha='p'), dict(sha='main')][:parents], files=list(files))


def said(number, body, time='08:00', person='kim', **changes):
    return dict(dict(id=number, user=dict(login=person), body=body, created_at=at(time), path='map.py', line=3, diff_hunk='@@ -1 +1 @@\n+new',
                     pull_request_review_id=1, html_url='https://git.example.test/club/guide/pull/7#discussion_r' + str(number)), **changes)


def answers(before, now, comments=(), talk=(), reviews=(), old='h1', gained=(), **changes):
    """What GitHub answers about pull request 7 once `before` was reviewed and `now` is there."""
    def listed(rows):
        return [{k: v for k, v in c.items() if k != 'files'} for c in rows]
    head = now[-1]['sha']
    result = pull(head=head, reviews=reviews or [dict(review('kim', 'CHANGES_REQUESTED', '08:00', old), id=1, body='', html_url=None)], **changes)
    result.update({PATH + '/commits' + FIRST: listed(now), PATH + '/comments' + FIRST: list(comments), ISSUE + '/comments' + FIRST: list(talk),
                   REPO + '/compare/' + old + '...main' + FIRST: dict(commits=listed(gained))})
    result.update({REPO + '/commits/' + c['sha']: c for c in [*(before or ()), *now, *gained]})
    if before is not None:
        result[REPO + '/compare/main...' + old + FIRST] = dict(commits=listed(before))
    return result


class SinceReviewTests(SourceCase):
    def since(self, *args, **changes):
        self.record('09:00', answers(*args, **changes))
        return self.sources.sources['github'].since_review(self.app.clock.now(), 'club/guide#7', 'kim', 'h1', at('08:00'))

    def test_commits_added_after_the_review(self):
        base = commit('h1', 'Add the map', file())
        result = self.since([base], [base, commit('h2', 'Name the stars', file('stars.py')), commit('m3', 'Merge main', parents=2)])
        self.assertEqual(('added', 1, []), (result['history'], result['same'], result['gone']))
        self.assertEqual([('h2', 'new', ['stars.py']), ('m3', 'merge', None)],
                         [(c['id'], c['kind'], c['files'] and [f['name'] for f in c['files']]) for c in result['commits']])
        self.assertEqual('https://git.example.test/club/guide/compare/h1...m3', result['compare_url'])

    def test_a_merge_shows_only_what_it_changes_itself(self):
        base = commit('h1', 'Add the map', file(patch='@@ -1 +1 @@\n-old\n+new'), file('same.py'))
        now = [base, commit('m3', 'Merge main', parents=2)]
        for name, files, expected in (('nothing', [file(patch='@@ -5 +5 @@\n-old\n+new'), file('same.py')], []),
                                      ('a hidden edit', [file(patch='@@ -5 +5 @@\n-old\n+newer'), file('same.py')], [('map.py', [['-', '+new'], ['+', '+newer']])]),
                                      ('not known', None, None)):
            with self.subTest(name):
                path = REPO + '/compare/main...%s?per_page=1&page=1'
                known = {path % 'p': dict(files=base['files']), path % 'm3': dict(files=files)} if files else {}
                self.record('09:00', answers([base], now), known)
                merge, = self.sources.sources['github'].since_review(self.app.clock.now(), 'club/guide#7', 'kim', 'h1', at('08:00'))['commits']
                self.assertEqual(expected, merge['files'] and [(f['name'], [d for d in f['difference'] if d[0] != ' ']) for f in merge['files']])

    def test_a_rewritten_branch_shows_only_what_differs(self):
        moved = '@@ -90 +90 @@\n-old\n+new'
        before = [commit('a1', 'Add the map', file()), commit('a2', 'Name the stars', file('stars.py', '@@ -1 +1 @@\n+x = 1\n+y = 2'), file('same.py')),
                  commit('a3', 'Try it out', file('try.py', '+a')), commit('a4', 'Earlier work', file('z.py', '+z')), commit('h1', 'Say more', file('n.py', '+n'))]
        now = [commit('b1', 'Add the map', file(patch=moved)), commit('b2', 'Name the stars', file('stars.py', '@@ -1 +1 @@\n+x = 1\n+y = 3'), file('same.py')),
               commit('b5', 'Say more\n\nDecision: Say it once', file('n.py', '+n'))]
        result = self.since(before, now, gained=[commit('c4', 'Earlier work', file('z.py', '+z'))])
        self.assertEqual(('rewritten', 1, ['Try it out']), (result['history'], result['same'], result['gone']))
        changed, reworded = result['commits']
        self.assertEqual(('b2', 'rewritten', 'a2', ['stars.py']), (changed['id'], changed['kind'], changed['before'], [f['name'] for f in changed['files']]))
        self.assertEqual([[' ', '@@'], [' ', '+x = 1'], ['-', '+y = 2'], ['+', '+y = 3']], changed['files'][0]['difference'])
        self.assertEqual(('b5', 'rewritten', []), (reworded['id'], reworded['kind'], reworded['files']))
        self.assertIn('/compare/h1..b5', result['compare_url'])

    def test_what_must_not_pass_for_a_commit_that_only_moved(self):
        place = '@@ -1,2 +1,3 @@ def %s\n def %s():\n+    if not member: return\n     go()'
        many = [file(str(n) + '.py') for n in range(300)]
        for name, old, new in (('another place', [file(patch=place % ('lend', 'lend'))], [file(patch=place % ('back', 'back'))]),
                               ('behind a line separator', [file(patch='@@ -1 +1 @@\n+a = 1\u2028b = 2')], [file(patch='@@ -1 +1 @@\n+a = 1\u2028b = evil()')]),
                               ('more files than GitHub sends', many, many)):
            with self.subTest(name):
                result = self.since([commit('h1', 'Check', *old)], [commit('b1', 'Check', *new)])
                self.assertEqual((0, ['rewritten']), (result['same'], [c['kind'] for c in result['commits']]))
                self.assertTrue(result['commits'][0]['files'] or result['commits'][0]['more_files'])

    def test_a_dropped_commit_is_not_hidden_by_another_of_that_name(self):
        base = commit('h0', 'Add the map', file())
        result = self.since([base, commit('h1', 'Fix tests', file('auth.py', '+check()'))], [base], gained=[commit('c1', 'Fix tests', file('x.py'))])
        self.assertEqual(['Fix tests'], result['gone'])

    def test_a_long_rewritten_file_is_compared_soon_or_not_at_all(self):
        def long(rows, word):
            return file(patch='@@ -1 +1 @@\n' + '\n'.join('+value_%d = compute(%s, %d)' % (n, word, n) for n in range(rows)))
        began = time.monotonic()
        for rows, compared in ((1000, True), (4000, False)):
            found, = self.since([commit('h1', 'Add', long(rows, 'one'))], [commit('b1', 'Add', long(rows, 'two'))])['commits']
            self.assertEqual(compared, found['files'][0]['difference'] is not None)
        self.assertLess(time.monotonic() - began, 5)

    def test_reviews_of_one_commit_count_as_one_and_long_words_stay_whole(self):
        reviews = [dict(review('kim', 'CHANGES_REQUESTED', time, 'h1'), id=n, body=body, html_url=None) for n, time, body in (
            (1, '07:00', 'x' * 9000 + ' And remove the key'), (2, '08:00', 'Also this'))]
        base = commit('h1', 'Add', file())
        found = self.since([base], [base, commit('h2', 'Next', file())], reviews=reviews)['comments']
        self.assertEqual([True, True], [c['current'] for c in found])
        self.assertTrue(found[0]['body'].endswith('remove the key'))

    def test_a_file_that_a_commit_no_longer_changes(self):
        result = self.since([commit('h1', 'Add the map', file(), file('extra.py', '+spare'))], [commit('b1', 'Add the map', file())])
        self.assertEqual([('extra.py', 'left out', [['-', '+spare']])], [(f['name'], f['status'], f['difference']) for f in result['commits'][0]['files']])

        picture = dict(filename='sky.png', status='added', additions=0, deletions=0, sha='blob')
        result = self.since([commit('h1', 'Add the map', file(), picture)], [commit('b1', 'Add the map', file())])
        self.assertEqual([('sky.png', None, None)], [(f['name'], f['patch'], f['difference']) for f in result['commits'][0]['files']])

    def test_files_without_a_patch_are_compared_whole(self):
        def picture(sha, blob):
            return commit(sha, 'Add a picture', dict(filename='sky.png', status='added', additions=0, deletions=0, sha=blob))
        self.assertEqual([], self.since([picture('h1', 'one')], [picture('b1', 'one')])['commits'])
        self.assertEqual([('sky.png', None)], [(f['name'], f['patch']) for f in self.since([picture('h1', 'one')], [picture('b1', 'two')])['commits'][0]['files']])

    def test_the_reviewed_version_is_gone(self):
        result = self.since(None, [commit('b1', 'Add the map', file())])
        self.assertEqual(('unknown', ['b1'], None), (result['history'], [c['id'] for c in result['commits']], result['compare_url']))

    def test_comments(self):
        reviews = [dict(review('kim', 'COMMENTED', '07:00', 'h0'), id=5, body='Nice idea', html_url=None),
                   dict(review('kim', 'CHANGES_REQUESTED', '08:00', 'h1'), id=1, body='Two things', html_url=None)]
        rows = [said(11, 'Rename this', '07:58'), said(12, 'Old one', '06:50', pull_request_review_id=5), said(13, 'By someone else', person='lee'),
                said(14, 'Will do', '08:20', person='robin', in_reply_to_id=11), said(15, 'And here', '08:40', in_reply_to_id=13, pull_request_review_id=9)]
        base = commit('h1', 'Add the map', file())
        result = self.since([base], [base, commit('h2', 'Next', file())], comments=rows, reviews=reviews,
                            talk=[said(20, 'One more', '08:50'), said(21, 'Me too', person='lee')])
        self.assertEqual([(['12'], False), (['5'], False), (['1'], True), (['11'], True), (['15'], True), (['20'], True)],
                         [(c['ids'], c['current']) for c in result['comments']])
        by = {c['ids'][0]: c for c in result['comments']}
        self.assertEqual(('lee', [dict(person='kim', body='And here')]), (by['15']['person'], by['15']['replies']))
        self.assertEqual(('map.py', 3, '@@ -1 +1 @@\n+new'), (by['11']['path'], by['11']['line'], by['11']['code']))
        self.assertEqual((None, 'conversation'), (by['20']['path'], by['20']['kind']))


class NewCommitsTests(ActionCase):
    """The page, for a review that an agent answered."""
    setUp, open, record = SourceCase.setUp, SourceCase.open, SourceCase.record

    def refresh(self, time, *responses, **extra):
        self.record(time, *responses, **extra)
        return self.app.sources.refresh('github')

    def answered(self, summary, now, status='succeeded', **changes):
        """The card once the agent has ended with this summary."""
        self.app.runs = FakeRuns(self.app.clock.now)
        self.before = commit('h1', 'Add the map', file())
        self.refresh('08:40', found(7), answers([self.before], [self.before], user=dict(login=ME)))
        card, = [c for c in self.app.actions.cards() if c['kind'] == 'fix']
        self.act(card, 'start_agent', goal='Answer kim')
        run, = self.app.runs.runs.values()
        run.update(status=status, result=dict(summary=summary), created_at=at('08:45'), ended_at=at('09:10'))
        latest = answers([self.before], [self.before, *now], user=dict(login=ME), updated='09:05', **changes)
        self.refresh('09:20', found(7), latest)
        return next(c for c in self.app.actions.cards() if c['id'] == card['id'])

    def view(self, card, person=None):
        return new_commits.NewCommits(self.app).view(card['id'], person)

    def test_each_comment_beside_what_the_agent_says(self):
        new = [commit('h2', 'Name the stars\n\nDecision: One name each\nBecause: they repeat', file('stars.py')), commit('h3', 'Tidy', file('other.py'))]
        rows = [said(11, 'Rename this', path='stars.py'), said(12, 'Drop it'), said(13, 'Why?'), said(14, 'Test this'), said(15, 'One more', '08:50', pull_request_review_id=3),
                said(16, 'Forgotten')]
        card = self.answered('Renamed things.\nCOMMENT 11: done | renamed | Name the stars\nCOMMENT 12: not done | it is used | We need it for the index\n'
                             'COMMENT 13: done | explained | Tidy\nCOMMENT 14: done | tested | Test the stars', new, comments=rows)
        self.assertEqual(('nudge', ['kim']), (card['details']['action'], card['details']['new_code_for']))
        page = self.view(card)
        self.assertEqual('Renamed things.', page['agents'][0]['summary'])
        by = {c['ids'][0]: c for c in page['changes']['comments']}
        self.assertEqual((True, ['h2'], None), (by['11']['claim']['done'], by['11']['commits'], by['11']['doubts']))
        self.assertEqual((False, 'We need it for the index'), (by['12']['claim']['done'], by['12']['claim']['reply']))
        self.assertIn('does not change map.py', by['13']['doubts'])
        self.assertIn('called “Test the stars”', by['14']['doubts'])
        self.assertEqual([(None, True), (None, False)], [(by[i]['claim'], by[i]['later']) for i in ('15', '16')])
        named, tidy = page['changes']['commits']
        self.assertEqual(([1], 'One name each', 'they repeat'), (named['answers'], named['decisions'][0]['title'], named['decisions'][0]['why']))
        self.assertFalse(page['changes']['newer'])

    def test_an_account_does_not_cover_what_was_written_later(self):
        rows = [said(11, 'Rename this'), said(12, 'No, not like that', '09:15', in_reply_to_id=11, pull_request_review_id=4)]
        page = self.view(self.answered('COMMENT 11: done | renamed | Name', [commit('h2', 'Name', file())], comments=rows))
        thread, = page['changes']['comments']
        self.assertEqual((True, True), (thread['claim']['done'], thread['later']))

    def test_it_reads_afresh_and_says_when_today_is_behind(self):
        card = self.answered('Done', [commit('h2', 'Name the stars', file())])
        newer = answers([self.before], [self.before, commit('h2', 'Name the stars', file()), commit('h4', 'One more', file())], user=dict(login=ME))
        self.record('09:25', newer)
        page = self.view(card)
        self.assertEqual((True, ['h2', 'h4']), (page['changes']['newer'], [c['id'] for c in page['changes']['commits']]))

    def test_without_an_answer_from_the_source_the_agent_is_still_shown(self):
        card = self.answered('Done', [commit('h2', 'Name the stars', file())])
        self.record('09:25', error='Signed out')
        page = self.view(card)
        self.assertIsNone(page['changes'])
        self.assertIn('Signed out', page['problem'])
        self.assertEqual(['Done'], [a['summary'] for a in page['agents']])

    def test_an_agent_can_be_sent_back(self):
        card = self.answered('Done', [commit('h2', 'Name the stars', file())])
        self.assertTrue(self.view(card)['card']['may_send_back'])
        back = self.act(card, 'start_agent', goal='Keep the old name')
        self.assertEqual(('set_aside', None), (back['lane'], back['no_agent_yet']))
        first, second = self.app.runs.started
        for context in (first['context'], second['context']):
            self.assertIn('COMMENT 1234: done', context)
        self.assertIn('wants something changed before the reviewer looks again', second['context'])
        self.assertNotIn('wants something changed', first['context'])
        second = list(self.app.runs.runs.values())[1]
        second.update(status='succeeded', result=dict(summary='Kept it'), ended_at=at('09:30'))
        waiting = self.find(card['id'])
        self.assertNotIn('start_agent', waiting['actions'])
        self.assertIn('once it has been read again', waiting['no_agent_yet'])
        self.assertEqual(waiting['no_agent_yet'], self.view(card)['card']['no_agent_yet'])
        second.update(status='failed', result=dict(summary='Stuck'), ended_at=at('09:22'))
        again = self.find(card['id'])
        self.assertEqual(('today', 'nudge', None), (again['lane'], again['details']['action'], again['no_agent_yet']))
        self.assertEqual(['succeeded', 'failed'], [a['status'] for a in self.view(again)['agents']])

    def test_new_code_that_nobody_vouches_for(self):
        self.refresh('09:20', found(7), answers([commit('h1', 'Add', file())], [commit('h1', 'Add', file()), commit('h2', 'More', file())], user=dict(login=ME)))
        card, = [c for c in inbox.cards(self.app) if c['kind'] == 'fix']
        self.assertEqual(('fix', ['kim']), (card['details']['action'], card['details']['new_code_for']))
        page = self.view(card)
        self.assertEqual(([], False, ['h2']), (page['agents'], page['answered'], [c['id'] for c in page['changes']['commits']]))
        for wrong in ('lee', ME):
            with self.assertRaises(HttpError):
                self.view(card, wrong)

    def test_a_card_about_something_else(self):
        self.refresh('09:20', found(7), pull(user=dict(login=ME), reviews=[review('kim', 'CHANGES_REQUESTED', '08:00', 'h1')]))
        card, = [c for c in self.app.actions.cards() if c['kind'] == 'fix']
        for card_id in (card['id'], 'none'):
            with self.assertRaises(HttpError) as caught:
                self.view(dict(id=card_id))
            self.assertEqual(404, caught.exception.status)


class AccountTests(unittest.TestCase):
    def test_lines_are_read_however_they_are_dressed(self):
        summary, account = review_account.read('I did it.\n\n- **COMMENT 12: done** | renamed | `Name the stars`\nCOMMENT r34: Not done | out of scope\n\nComment 5 was odd.')
        self.assertEqual('I did it.\n\nComment 5 was odd.', summary)
        self.assertEqual(dict(done=True, what='renamed', commits=['Name the stars'], reply=None), account['12'])
        self.assertEqual(dict(done=False, what='out of scope', commits=[], reply=None), account['34'])

    def test_lines_for_several_comments_and_several_for_one(self):
        account = review_account.read('COMMENT 1, 2 and 3: done | a | X\nCOMMENT 2: not done | b | c')[1]
        self.assertEqual(['1', '2', '3'], sorted(account))
        self.assertEqual(dict(done=False, what='a; b', commits=['X'], reply='c'), account['2'])

    def test_decisions_in_a_commit_message(self):
        message = 'Name the stars\n\nDecision: One name each,\nnot two\nInstead of: a list\nBecause: they repeat\n\nDecision: No cache\nCost: slower\nSigned-off-by: Robin'
        self.assertEqual([dict(title='One name each, not two', instead_of='a list', why='they repeat', cost=''),
                          dict(title='No cache', instead_of='', why='', cost='slower')], review_account.decisions(message))
        self.assertEqual([], review_account.decisions('Because: no reason'))


if __name__ == '__main__':
    unittest.main()
