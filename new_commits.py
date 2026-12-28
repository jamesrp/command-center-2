"""What the person would send out by asking a reviewer to look again: the commits since that review, the reviewer's comments, and
what agents say they did about them. See docs/INBOX.md, "Before you ask a reviewer again".

It is read when the page opens, so it can be newer than Today. The app asks no reviewer. Only the person does.
"""
import review_account
from actions import WORKING, history
from clock import parse_time
from config import safe_url
from sources.errors import SourceError
from web import HttpError, json_response


class NewCommits:
    def __init__(self, app):
        self.app = app

    def view(self, card_id, person=None):
        card = next((c for c in self.app.actions.cards() if c['id'] == card_id), None)
        people = card['details'].get('new_code_for') if card else None
        if not people:
            raise HttpError(404, 'This card is no longer open, or no longer about commits that a reviewer has not seen. Look at Today again.')
        person = person or people[0]
        if person not in people:
            raise HttpError(404, person + ' did not ask for changes that the code may answer now. Look at Today again.')
        about = card['evidence'][0]
        pull = next(o for o in self.app.store.observations(source=about['source']) if o['external_id'] == about['external_id'])
        review = next((r for r in pull['facts']['reviewers'] or () if (r['person'], r['state']) == (person, 'changes_requested')), None)
        if review is None:
            raise HttpError(409, 'The pull request was read again just now. Reload the page.')
        found, problem = self._read(pull, review)
        agents = self._agents(pull, review)
        said = {number: dict(claim, run=a['run'], began=a['started_at']) for a in agents for number, claim in a.pop('account').items()}
        result = dict(
            card=dict(id=card_id, title=card['title'], may_send_back='start_agent' in card['actions'], no_agent_yet=card['no_agent_yet']), person=person, people=people,
            pull_request=dict(name=pull['external_id'], title=pull['facts']['title'], href=self._safe((pull['link'] or {}).get('url'))),
            reviewed=dict(revision=review['revision'], at=review['at']), checks=pull['facts']['checks'], failing_checks=pull['facts']['failing_checks'],
            agents=agents, answered=person in (card['details'].get('answered') or ()), problem=problem, changes=None)
        if found:
            result['changes'] = self._explained(found, said, agents, pull['facts']['head'])
        return result

    def _read(self, pull, review):
        """(what its source says about the commits since then, why it says nothing)"""
        source = self.app.sources.sources.get(pull['source']) if self.app.sources else None
        if source is None or not hasattr(source, 'since_review'):
            return None, 'The source of this pull request cannot list its commits and comments here. Look at them where it is reviewed.'
        if source.live and self.app.clock.mode == 'replay':
            return None, source.title + ' reads the present, but this app is replaying a fixed time.'
        try:
            return source.since_review(self.app.clock.now(), pull['external_id'], review['person'], review['revision'], review['at']), None
        except SourceError as error:
            return None, 'The commits and comments could not be read: ' + str(error)

    def _agents(self, pull, review):
        """The agents that this app started for this pull request and that ended after the review, oldest first."""
        about, runs = (pull['source'], pull['external_id']), {r['id']: r for r in self.app.runs.view(watched=False)['runs']} if self.app.runs else {}
        started = {d['run'] for d in history(self.app.store.events(kind='card'))[1].values()
                   if d['action'] == 'start_agent' and d['run'] and about in {(e[0], e[1]) for e in d['evidence']}}
        if self.app.goals:
            started |= self.app.goals.agents_on(*about)
        found = []
        for run in sorted((runs[r] for r in started if r in runs), key=lambda r: r['created_at']):
            if review['at'] and run.get('ended_at') and parse_time(run['ended_at']) < parse_time(review['at']):
                continue
            summary, account = review_account.read(run['result']['summary'] if run['result'] else '')
            found.append(dict(run=run['id'], goal=run['goal'], status=run['status'], working=run['status'] in WORKING and not run.get('closed'),
                              started_at=run['created_at'], ended_at=run.get('ended_at'), summary=summary or None, account=account))
        return found

    def _explained(self, found, said, agents, head):
        """Put each comment beside what an agent said about it, and check that against the commits."""
        commits = [dict(c, decisions=review_account.decisions(c['message']), href=self._safe(c['url']), answers=[]) for c in found['commits']]
        last_began = max((parse_time(a['started_at']) for a in agents), default=None)
        comments = []
        for number, c in enumerate(found['comments'], 1):
            claim = next((said[i] for i in reversed(c['ids']) if i in said), None)
            named = [k for k in commits if any(_called(k, name) for name in claim['commits'])] if claim else []
            touching = [k['id'] for k in commits if c['path'] and any(c['path'] in (f['name'], f['was']) for f in k['files'] or ())]
            for k in named:
                k['answers'].append(number)
            comments.append(dict(
                c, number=number, href=self._safe(c['url']), claim=claim, commits=[k['id'] for k in named], touching=touching,
                doubts=self._doubts(c, claim, named, touching, commits, found['same']),
                # An agent that began before the person wrote here last can hardly have read it.
                later=last_began is not None and parse_time(c['at']) > (parse_time(claim['began']) if claim else last_began)))
        unread = [k for k in commits if k['files'] is None]
        return dict(
            {k: found[k] for k in ('history', 'same', 'gone', 'notes', 'state', 'head')}, commits=commits, compare_href=self._safe(found['compare_url']),
            comments=comments, unread=len(unread), newer=found['head'] != head)

    @staticmethod
    def _doubts(comment, claim, named, touching, commits, same):
        if not claim or not claim['done']:
            return None
        if not claim['commits']:
            return 'It names no commit.'
        missing = [name for name in claim['commits'] if not any(_called(k, name) for k in named)]
        if missing:
            return ('No commit since the review is called “' + '” or “'.join(missing) + '”.'
                    + (' It may be one that has not changed since then.' if same else ''))
        known = all(k['files'] is not None for k in named)
        if comment['path'] and known and not {k['id'] for k in named} & set(touching):
            return 'That commit does not change ' + comment['path'] + ', where the comment is.'
        return None

    def _safe(self, url):
        return safe_url(url, self.app.config.hosts) if url else None


def _called(commit, name):
    """Whether an agent means this commit. It may have given the ID, or cut a long first line short."""
    name, title = ' '.join(name.split()).casefold().rstrip('….'), ' '.join(commit['title'].split()).casefold().rstrip('….')
    return bool(name) and (name == title or len(name) >= 20 and title.startswith(name) or len(name) >= 7 and commit['id'].startswith(name))


def register(app):
    if app.config is None:
        return
    service = NewCommits(app)
    app.page('/new-commits', 'new-commits.html')
    app.router.get('/api/cards/{card}/new-commits', lambda request: json_response(service.view(request.params['card'], request.one('person'))))
