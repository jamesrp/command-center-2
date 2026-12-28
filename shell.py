"""What every page offers: the side panel with what needs the person and what is running, and the search box."""
import sys
import traceback
import inbox
from clock import format_time
from config import safe_url
from web import json_response

RUNNING = {'queued': 'starting', 'running': 'working', 'waiting_for_person': 'asks', 'lost': 'lost'}
ORDER = ('asks', 'lost', 'cut_off', 'quiet', 'no_contact', 'working', 'starting', 'idle')


def register(app):
    app.router.get('/api/shell', lambda request: json_response(view(app)))
    app.router.get('/api/find', lambda request: json_response(find(app)))


def view(app):
    """Each part is None if it could not be read, so that one problem never empties the panel."""
    parts = dict(today=_today, agents=_agents, goals=_goals, chats=_chats, proposals=_proposals, sources=_sources) if app.config else {}
    return dict(now=format_time(app.clock.now()), clock=app.clock.mode, pages=app.pages,
                **{name: _attempt(read, app) for name, read in parts.items()})


def find(app):
    """Everything that the search box can open. The page filters it while the person types.

    `missing` names what could not be read, so that nothing is taken for absent.
    """
    parts = dict(today=_cards, agents=_runs, goals=_all_goals, chats=_all_chats, sources=_pulls) if app.config else {}
    read = {name: _attempt(part, app) for name, part in parts.items()}
    return dict(items=[item for part in read.values() for item in part or []], missing=[n for n, part in read.items() if part is None],
                ask=bool(app.chat and app.chat.settings['provider']))


def _entry(kind, title, note, href, rank):
    """rank: 0 needs the person, 1 is going on, 2 is there, 3 is over."""
    return dict(kind=kind, title=title, note=note, href=href, rank=rank)


def _cards(app):
    shown = inbox.view(app)
    lanes = (('today', 'Needs you', 0), ('held', 'Held back', 1), ('watch', 'To watch', 2), ('set_aside', 'Set aside', 3))
    return ([_entry('card', c['title'], label, '/#' + c['id'], rank) for lane, label, rank in lanes for c in shown[lane]]
            + [_entry('project', p['title'], p['priority'], '/project/' + p['id'], 1) for p in shown['projects']])


def _runs(app):
    if app.runs is None:
        return []
    shown = app.runs.view()
    return ([_entry('agent', r['goal'], r['where'], '/runs#' + r['id'], 1 if r['status'] in RUNNING else 3) for r in shown['runs']]
            + [_entry('agent', s['title'], s['where'], '/runs#' + s['id'], 0 if s['needs_person'] else 3 if s['state'] == 'ended' else 1) for s in shown['sessions']])


def _all_goals(app):
    return [_entry('goal', g['title'], '', '/goals#' + g['id'], 3 if g['status'] in ('done', 'stopped') else 1) for g in _goals(app)]


def _all_chats(app):
    return [_entry('chat', c['title'], '', '/chat?chat=' + c['id'], 2) for c in app.chat.sessions.list() if c['id'] != 'main'] if app.chat else []


def _pulls(app):
    """Pull requests open at their source. One whose address is not allowed has nothing to open."""
    observations, problems = app.stored_observations()
    if problems and not observations:  # The store could not be read. After any other problem, everything is still there.
        raise ValueError(problems[0]['message'])
    result = []
    for o in observations:
        href = o['kind'] == 'pull_request' and o['link'] and safe_url(o['link']['url'], app.config.hosts)
        if href:
            f = o['facts']
            result.append(_entry('pull request', o['external_id'].rpartition('/')[2] + ' ' + f['title'],
                                 ' · '.join([f['author'], 'draft' if f['draft'] and f['state'] == 'open' else f['state']]), href,
                                 2 if f['state'] == 'open' else 3))
    return result


def _attempt(read, app):
    try:
        return read(app)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return None


def _today(app):
    shown = inbox.view(app)
    return dict(items=[dict(id=c['id'], title=c['title']) for c in shown['today']], problems=len(shown['warnings']),
                projects=[dict(id=p['id'], title=p['title'], priority=p['priority']) for p in shown['projects']])


def _agents(app):
    """Runs and sessions that are not over, those that need a look first."""
    if app.runs is None:
        return dict(rows=[], unreachable=[])
    shown = app.runs.view()
    rows = [dict(id=r['id'], title=r['goal'], where=r['where'], state=RUNNING[r['status']],
                 text=(r['question'] or {}).get('text') or r['progress_text']) for r in shown['runs'] if r['status'] in RUNNING]
    for s in shown['sessions']:
        state = 'asks' if s['needs_person'] else 'cut_off' if s['cut_off'] else None if s['state'] == 'ended' else 'quiet' if s['quiet'] else 'idle' if s['idle'] else 'working'
        if state:
            rows.append(dict(id=s['id'], title=s['title'], where=s['where'], state=state, text=s['detail']))
    unreachable = sorted({w['where'] for w in shown['workers'] if w['problem']})
    for r in rows:
        if r['where'] in unreachable and r['state'] in ('working', 'starting'):
            r['state'] = 'no_contact'
    rows.sort(key=lambda r: ORDER.index(r['state']))
    return dict(rows=rows, unreachable=unreachable)


def _goals(app):
    return [dict(id=g['id'], title=g['title'], status=g['status']) for g in app.goals.view()['goals']] if app.goals else []


def _chats(app):
    return app.chat.sessions.list() if app.chat else []


def _proposals(app):
    """How many suggestions of the chat wait for the person."""
    return sum(p['status'] in ('waiting', 'approved') for p in app.chat.state.proposals()) if app.chat else 0


def _sources(app):
    reads = app.store.refreshes()
    names = app.sources.sources if app.sources else {}
    return [dict(name=n, title=str(getattr(s, 'title', None) or n), last=reads.get(n, {}).get('last_success_at'),
                 failed=n in reads and not reads[n]['ok']) for n, s in names.items()]
