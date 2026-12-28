"""Works out what needs the person using the app, from every source and project.

cards(app) is what other pieces build on. Reading changes nothing. See docs/INBOX.md.
"""
import contracts
import goals_rule
from clock import format_time, parse_time
from config import LONG_WAIT_DAYS, PRIORITIES, safe_url
from inbox_rules import STALE_AFTER, Rules, relative
from inbox_signals import Signals, absorb
from sources import not_configured
from store import StoreError
from web import HttpError

LANE_ORDER = {lane: n for n, lane in enumerate(contracts.LANES)}


def cards(app):
    """Every card in rank order: Today, then Watch, then held back."""
    return read(app)['cards']


def read(app):
    """Cards, what was read and needs nothing, and everything that could not be read."""
    now, warnings = app.clock.now(), []
    projects = {pid: app.project_facts(pid) for pid in app.projects}
    for pid, facts in projects.items():
        if facts['status'] != 'available':
            warnings.append(dict(code='PROJECT_UNAVAILABLE', project_id=pid, detail=facts['problem']['message']))
    observations = _observations(app, projects, now, warnings)
    if app.runs is not None:
        warnings += _silent_machines(app)
    rules = Rules(now, app.is_actor, projects, observations, goals_rule.explainer(app), _answered(app), app.store.observation_history,
                  _seen(app), getattr(app.config, 'long_wait_days', LONG_WAIT_DAYS), {pid: p['priority'] for pid, p in app.projects.items()})
    drafts = list(rules.from_observations())
    drafts += rules.long_waits()
    recorded = list(rules.from_projects())
    warnings += rules.problems
    if app.config is not None:
        signals = Signals(app.config, projects, now, app.is_actor, rules.nothing_needed)
        noted = [n for n in signals.cards() if _valid(app, n, warnings)]     # Checked before one joins an approval.
        warnings += signals.warnings
        recorded = _join_approvals(recorded, noted)
        drafts += noted
    shown = {}
    for d in drafts + recorded:
        try:
            card = _card(app, d)
            if card['id'] in shown:
                raise contracts.ContractError('it has the same identity as “' + shown[card['id']]['title'] + '”')
            shown[card['id']] = card
        except contracts.ContractError as error:
            warnings.append(_invalid(d, error))
    result = sorted(shown.values(), key=lambda card: _rank(card, now))
    return dict(now=now, projects=projects, cards=result, quiet=rules.quiet, warnings=warnings)


def _observations(app, projects, now, warnings):
    try:
        observations, problems = app.observations()
        refreshes, ignored = app.store.refreshes(), not_configured(app)
    except StoreError as error:
        warnings.append(dict(code='STORE_UNAVAILABLE', project_id=None, detail='Sources and agent runs could not be read, so their cards are missing. ' + str(error)))
        return []
    for problem in problems:
        warnings.append(dict(code='PROVIDER_FAILED', project_id=None, detail=problem['provider'] + ' could not be read, so its cards are missing: '
                             + problem['message']))
    if app.sources is not None:
        for name, source in app.sources.sources.items():
            if name not in refreshes:
                warnings.append(dict(code='SOURCE_UNREAD', project_id=None, source=name, detail=str(getattr(source, 'title', None) or name) + ' has never been read, so its '
                                     'cards are missing. Read it on the Sources page.'))
    for source, state in refreshes.items():
        if source in ignored:
            continue    # No longer configured, so nobody can read it again.
        if not state['ok']:
            last = state['last_success_at']
            warnings.append(dict(code='SOURCE_FAILED', project_id=None, source=source, last_success_at=last, detail='The last refresh of '
                                 + source + ' failed: ' + state['error'] + (' Its cards show the last good read.' if last else
                                                                          ' It has never been read.')))
        elif now - parse_time(state['last_success_at']) > STALE_AFTER:
            warnings.append(dict(code='SOURCE_OLD', project_id=None, source=source, last_success_at=state['last_success_at'], detail=source
                                 + ' was last read ' + relative(now, parse_time(state['last_success_at'])) + ', so it may be missing things.'))
    latest = {}     # A live provider may report an item that is also stored. The newest read counts.
    for o in observations:
        key = (o['source'], o['external_id'], o['kind'])
        if key not in latest or o['observed_at'] >= latest[key]['observed_at']:
            latest[key] = o
    observations = list(latest.values())
    unknown = {}
    for o in observations:
        if o['subject'] and o['subject']['project'] not in projects:
            unknown[o['subject']['project']] = unknown.get(o['subject']['project'], 0) + 1
    for pid, count in sorted(unknown.items()):
        warnings.append(dict(code='PROJECT_NOT_CONFIGURED', project_id=pid, detail=str(count) + (' item is' if count == 1 else ' items are')
                             + ' not shown because this project is not in the configuration.'))
    return observations


def _answered(app):
    try:
        return app.actions.answered_reviews() if app.actions else []
    except StoreError:
        return []   # The cards say so themselves.


def _seen(app):
    try:
        return {e['payload']['result']: e['at'] for e in app.store.events(kind='inbox.seen')}
    except StoreError:
        return {}


def mark_seen(app, body):
    """Remember that the person has opened these cards: {"cards": [evidence keys]}. One that is not shown now is left out."""
    keys = body.get('cards')
    if set(body) != {'cards'} or not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise HttpError(400, 'cards: a list of evidence keys required')
    return dict(seen=results_seen(app, lambda c: c['evidence_key'] in keys))


def results_seen(app, opened):
    """Remember that the person knows the results on the cards for which opened(card) is true. Returns how many are new.

    A card also shows the results of the agents that were started from it.
    """
    now, shown = format_time(app.clock.now()), cards(app)
    ids = {c['id'] for c in shown if opened(c)}
    runs = {r['id'] for r in app.runs.view(watched=False)['runs'] if r['card_id'] in ids} if app.runs is not None else ()
    new = [c for c in shown if c['details'].get('result') and not c['details']['result']['seen']
           and (c['id'] in ids or c['kind'] == 'run' and c['evidence'][0]['external_id'] in runs)]
    with app.store.transaction() as tx:
        for c in new:
            tx.append(dict(key='seen:' + c['details']['result']['key'] + ':' + now, kind='inbox.seen', stream='inbox:seen', subject=c['subject'], at=now,
                           actor=app.config.actor, payload=dict(result=c['details']['result']['key'])))
    return len(new)


def _silent_machines(app):
    try:
        return app.runs.silent_machines()
    except StoreError:
        return []   # Reading the observations has said so already.


def _join_approvals(recorded, noted):
    """An approval that a signal also describes is one card, led by whichever needs the person more."""
    result = []
    for own in recorded:
        gate = own['details'].get('gate')
        same = [n for n in noted if gate and n['details'].get('gate') == gate and n['lane'] != 'held']
        if not same:
            result.append(own)
            continue
        best = min(same, key=lambda n: LANE_ORDER[n['lane']])
        if LANE_ORDER[own['lane']] < LANE_ORDER[best['lane']]:
            absorb(own, best)
            noted.remove(best)
            result.append(own)
        else:
            absorb(best, own)
            best.update({k: own[k] for k in ('kind', 'topic', 'subject')})     # Joining must not change the approval's card ID.
    return result


def _card(app, d):
    d = dict(d)
    d['subject'] = contracts.subject(d['subject'])
    about = d.pop('about', None) or d['subject']
    return contracts.card(dict(d, id=contracts.card_id(d['kind'], about, d.pop('topic')), priority=app.projects[d['subject']['project']]['priority']))


def _valid(app, d, warnings):
    try:
        return bool(_card(app, d))
    except contracts.ContractError as error:
        warnings.append(_invalid(d, error))
        return False


def _invalid(d, error):
    return dict(code='CARD_INVALID', project_id=d['subject']['project'], detail='“' + d['title'] + '” could not be shown: ' + str(error))


def _tier(card, now):
    """Deliver the main project first, then unblock others, then late decisions, then optional nudges, then the rest."""
    priority, weight = card['priority'], card['details']['weight']
    if priority == 'P0' and weight != 'optional':
        return 0
    if weight == 'unblock':
        return 1
    if (priority == 'P1' and card['lane'] == 'today' and card['kind'] == 'decision' and card['details']['action'] == 'decide'
            and card['due'] and parse_time(card['due']) <= now):
        return 2        # A late decision costs more than a nudge that can wait.
    return 3 if priority == 'P0' else 3 + PRIORITIES[priority]


def _rank(card, now):
    due = card['due'] or '9999'     # Stored times are fixed-width UTC, so they sort as text.
    return (LANE_ORDER[card['lane']], _tier(card, now), PRIORITIES[card['priority']], due, not card['details'].get('approved_by'),
            card['asked'] != 'explicit', -card['details'].get('holds_up', 0), card['title'], card['id'])


def view(app):
    """What the page shows: the same cards with only safe links, and what the person decided about them."""
    state = read(app)
    cards, warnings = app.actions.apply(state['cards']) if app.actions else (state['cards'], [])
    shown = [with_safe_links(card, app) for card in cards]
    return dict(
        as_of=format_time(state['now']), clock=app.clock.mode, actor=app.config.actor if app.config else None,
        projects=[dict(id=pid, title=facts.get('title') or pid, status=facts['status'], priority=app.projects[pid]['priority'],
                       stacks=[dict(id=s['id'], title=s['title'], revision=s['revision']) for s in facts['stacks']])
                  for pid, facts in state['projects'].items()],
        sources=_sources(app), quiet=state['quiet'], warnings=state['warnings'] + warnings,
        **{lane: [card for card in shown if card['lane'] == lane] for lane in (*contracts.LANES, 'set_aside')})


def _sources(app):
    """When each source last answered, and whether it can be asked now."""
    if app.sources is None:
        return []
    try:
        refreshes = app.store.refreshes()
    except StoreError:
        return []   # A warning already says so.
    return [dict(name=name, title=str(getattr(source, 'title', None) or name), last=(refreshes.get(name) or {}).get('last_success_at'),
                 can_read=not (source.live and app.clock.mode == 'replay')) for name, source in app.sources.sources.items()]


def with_safe_links(card, app):
    hosts, rows = app.config.hosts if app.config else set(), []
    for row in card['evidence']:
        link = row['link']
        if link:
            link = dict(label=link['label'], id=link['id'], href=safe_url(link['url'], hosts))
            if link['href'] is None and link['id'] is None:
                link['id'] = 'address not allowed'
        rows.append(dict(row, link=link))
    return dict(card, evidence=rows)


class Inbox:
    """The inbox for one configuration file, without a server. dashboard.py --inspect prints it."""

    def __init__(self, config_path, clock=None):
        from dashboard import build_app     # dashboard.py imports the pages, which import this module.
        self.app = build_app(None, inbox_config=config_path, as_of=format_time(clock.now()) if clock else None)

    def view(self):
        return view(self.app)
