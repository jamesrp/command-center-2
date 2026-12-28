"""Reads the hand-written signal file, format version 1. See docs/INBOX.md.

Sources report observations instead. This format stays for notes that carry
their own wording, and for exact resolutions of one decision.
"""
import json
import re
import contracts
from clock import parse_time
from config import identifier, nonempty, safe_url
from inbox_rules import clip, draft, ended_stack, hold, mark_revision, relative

STATUSES = dict(
    build_decision={'pending', 'unknown', 'resolved'}, bounded_review={'unstarted', 'in_progress', 'complete'},
    redirect={'pending', 'complete'}, dependency={'waiting', 'unknown', 'answered'},
    work_check={'possible_stall', 'stalled', 'unknown', 'idle', 'healthy', 'active', 'paused', 'planned_paused', 'waiting', 'ordinary_wait',
                'complete'})
KINDS = ('review', 'build_decision', 'bounded_review', 'redirect', 'work_check', 'dependency')
# Only these are about code, so only these can be out of date with it.
CODE_KINDS = {'review', 'bounded_review', 'work_check'}
REFERENCE_KINDS = {'github_pr', 'github_issue', 'doc', 'issue', 'thread', 'email', 'run'}
ACTIONS = dict(review='review', build_decision='decide', bounded_review='review', redirect='redirect', work_check='check', dependency='nudge')
FINISHED = {('dependency', 'answered'), ('bounded_review', 'complete'), ('redirect', 'complete'), ('build_decision', 'resolved')}


class Quiet(Exception):
    """This signal needs nothing from anyone, for the given reason."""


def reference(raw, config):
    """A safe copy of one evidence reference: an href, an opaque ID, or a reason why neither can be shown."""
    if not isinstance(raw, dict):
        return dict(kind='invalid', reason='REFERENCE_INVALID')
    if not isinstance(raw.get('kind'), str) or raw['kind'] not in REFERENCE_KINDS:
        return dict(kind='invalid', reason='REFERENCE_KIND_UNSUPPORTED')
    r = {k: raw[k] for k in ('kind', 'id', 'label', 'repository', 'number') if k in raw}
    url = raw.get('url')
    if 'url' in raw and not isinstance(url, str):
        return dict(r, reason='REFERENCE_URL_REJECTED')
    if url is None and r['kind'] in {'github_pr', 'github_issue'}:
        repository, number = r.get('repository'), r.get('number')
        if (isinstance(repository, str) and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository)
                and type(number) is int and number > 0):
            url = config.github_base + '/' + repository + ('/pull/' if r['kind'] == 'github_pr' else '/issues/') + str(number)
    if url is not None:
        href = safe_url(url, config.hosts)
        return dict(r, href=href) if href else dict(r, reason='REFERENCE_URL_REJECTED')
    return r if nonempty(r.get('id')) else dict(r, reason='REFERENCE_HAS_NO_DEEPLINK_OR_OPAQUE_ID')


def as_link(r):
    label = next((r[k] for k in ('label', 'id') if nonempty(r.get(k))), None)
    if label is None:
        label = r['kind'] + (' #' + str(r['number']) if type(r.get('number')) is int else '')
    shown = r['id'] if nonempty(r.get('id')) else None if 'href' in r else 'address missing or not allowed'
    return dict(label=label, url=r.get('href'), id=shown)


def evidence_rows(x, config):
    version = 'content-' + contracts.digest({k: v for k, v in x.items() if k not in ('observed_at', 'expires_at')})[:20]
    return [dict(source='signals', external_id=x['id'], version=version, observed_at=x['observed_at'],
                 link=as_link(reference(raw, config))) for raw in x['evidence']]


def canonical(x):
    """An order that does not depend on the file's order."""
    kind = x['kind']
    return KINDS.index(kind), -parse_time(x['observed_at']).timestamp(), x['facts'].get('primary_reviewer_out') is not True, x['id']


def decision_key(x, revision=True):
    """What makes two signals the same decision. Only code has a revision."""
    if not x.get('decision_identity'):
        return None
    return (x['kind'], x['project_id'], x['revision'] if revision and x['kind'] in CODE_KINDS else None, x.get('requirement_id'),
            x.get('scope'), x.get('seat'), x.get('stack'), x['decision_identity'])


def check(x, projects):
    """Refuse a signal whose meaning would have to be guessed. Returns a normalized copy."""
    if x.get('project_id') not in projects or x.get('kind') not in KINDS:
        raise ValueError('Unconfigured project or signal kind')
    if x['kind'] in CODE_KINDS | {'build_decision'} and 'requirement_id' in x and not nonempty(x.get('revision')):
        raise ValueError('Exact revision required for an approval')
    if any(not nonempty(x.get(k)) for k in ('owner', 'why_now', 'consequence', 'next_move')):
        raise ValueError('Owner/why_now/consequence/next_move required')
    if x.get('ask_origin') not in ('explicit', 'inferred'):
        raise ValueError('Explicit ask_origin required')
    for key in ('decision_identity', 'requirement_id', 'scope', 'seat', 'stack'):
        if key in x and not identifier(x[key]):
            raise ValueError('Invalid identifier: ' + key)
    if x['kind'] in CODE_KINDS and not nonempty(x.get('revision')):
        raise ValueError('Exact revision required for a code signal')
    if parse_time(x.get('observed_at'), 'observed_at') > parse_time(x.get('expires_at'), 'expires_at'):
        raise ValueError('Invalid freshness interval')
    if not isinstance(x.get('evidence'), list) or not x['evidence']:
        raise ValueError('Evidence references required')
    facts = x.get('facts', {})
    if not isinstance(facts, dict):
        raise ValueError('facts object required')
    for key in ('primary_reviewer_out', 'critical_fixups', 'unblocks_team', 'required_response'):
        if key in facts and type(facts[key]) is not bool:
            raise ValueError(key + ' must be boolean')
    if facts.get('material') is not None and type(facts['material']) is not bool:
        raise ValueError('material must be boolean or null')
    if x['kind'] in STATUSES and not (isinstance(facts.get('status'), str) and facts['status'] in STATUSES[x['kind']]):
        raise ValueError('facts.status must be one of ' + ', '.join(sorted(STATUSES[x['kind']])))
    if facts.get('primary_reviewer_out') and not (nonempty(x.get('reviewer_id')) and type(x.get('reviewer_generation')) is int):
        raise ValueError('reviewer_id and reviewer_generation must name the reviewer who is out')
    if x['kind'] == 'work_check' and facts.get('status') == 'stalled' and not nonempty(facts.get('stall_evidence')):
        raise ValueError('Recorded stall requires explicit stall_evidence')
    if x['kind'] == 'dependency' and facts.get('status') == 'waiting':
        if parse_time(facts.get('nudge_at'), 'nudge_at') > parse_time(facts.get('latest_useful'), 'latest_useful'):
            raise ValueError('Nudge threshold after latest useful time')
    if facts.get('latest_useful') is not None:
        parse_time(facts['latest_useful'], 'latest_useful')
    return dict(x, facts=facts)


class Signals:
    """One read of the signal file: cards, what needs nothing, and warnings."""

    def __init__(self, config, projects, now, is_actor, nothing_needed):
        self.config, self.projects, self.now, self.is_actor = config, projects, now, is_actor
        self.nothing_needed, self.warnings = nothing_needed, []

    def warn(self, code, detail, x=None, **extra):
        x = x if isinstance(x, dict) else {}
        self.warnings.append(dict(code=code, detail=detail, project_id=x.get('project_id'), id=x.get('id'), **extra))

    def finished(self, x, reason):
        self.nothing_needed(x['project_id'], self.title(x), reason, 'signals', x['id'])

    def title(self, x):
        """The signal's own title, or the first statement of its next move."""
        return x['title'] if nonempty(x.get('title')) else clip(re.split(r'(?<=[^.])[.;](?:\s|$)', x['next_move'].strip())[0], 140)

    def fresh(self, x):
        return parse_time(x['observed_at']) <= self.now <= parse_time(x['expires_at'])

    def load(self):
        try:
            payload = json.loads(self.config.signal_file.read_text())
            if not isinstance(payload, dict) or payload.get('version') != 1 or not isinstance(payload.get('signals'), list):
                raise ValueError('Signal envelope version 1/signals list required')
        except (OSError, ValueError, RecursionError) as error:
            self.warn('SIGNALS_UNAVAILABLE', 'The signal file could not be read: ' + str(error))
            return []
        counts, checked = {}, []
        for raw in payload['signals']:
            sid = raw.get('id') if isinstance(raw, dict) else None
            if not identifier(sid):
                self.warn('INVALID_SIGNAL', 'A signal without a valid ID was ignored.')
                continue
            counts[sid] = counts.get(sid, 0) + 1
            if counts[sid] == 1:
                checked.append(raw)
        result = []
        for raw in checked:
            sid = raw['id']
            if counts[sid] > 1:
                self.warn('DUPLICATE_SOURCE_ID', str(counts[sid]) + ' signals share the ID ' + sid + ', so none of them is used.', raw)
                continue
            try:
                result.append(check(raw, self.projects))
            except (ValueError, TypeError, OverflowError) as error:
                self.warn('INVALID_SIGNAL', 'Signal ' + sid + ' was ignored: ' + str(error), raw)
        return sorted(result, key=canonical)

    def cards(self):
        actions, markers = [], {}
        for x, (stack, gate, problem) in self.bound():
            if 'resolution' in x:
                problem = None if ended_stack(stack) else problem       # What was settled stays settled.
                problem = problem or self.resolution_problem(x, gate)
                if problem:
                    self.warn('RESOLUTION_IGNORED', 'Resolution ' + x['id'] + ' was not applied: ' + problem, x)
                else:
                    markers.setdefault(decision_key(x), []).append(x)
                continue
            try:
                actions.append((x, self.card(x, stack, gate, problem)))
            except Quiet as reason:
                self.finished(x, str(reason))
            except Exception as error:      # One bad signal must not hide the others.
                self.warn('INVALID_SIGNAL', 'Signal ' + x['id'] + ' was ignored: ' + type(error).__name__ + ' ' + clip(str(error)), x)
        return self.group([(x, card) for x, card in actions if not self.resolved(x, card, markers.get(decision_key(x)))])

    def bound(self):
        """Each signal with its stack filled in, so notices that name the stack match those that do not."""
        rows, matters = [], {}
        for x in self.load():
            found = self.binding(x)
            if found[0]:
                x = dict(x, stack=found[0]['id'])
            matters.setdefault(decision_key(dict(x, stack=None), revision=False), set()).add(x.get('stack'))
            rows.append((x, found))
        for x, found in rows:
            others = matters[decision_key(dict(x, stack=None), revision=False)] - {None}
            if 'stack' not in x and x.get('decision_identity') and len(others) == 1:
                x = dict(x, stack=min(others))      # Every other notice of this decision is about that stack.
                found = self.binding(x)
            yield x, found

    def binding(self, x):
        """The stack and approval this is about, and a problem if they cannot be established."""
        if x['kind'] not in CODE_KINDS and 'requirement_id' not in x:
            named = self.stacks(x) if 'stack' in x else []
            return (named[0], None, ended_stack(named[0])) if named else (None, None, None)
        project = self.projects[x['project_id']]
        if project['status'] != 'available':
            return None, None, 'The project cannot be read, so this cannot be checked against it.'
        stacks = self.stacks(x)
        live = [s for s in stacks if not ended_stack(s)]
        ended = [s for s in stacks if ended_stack(s) and ('stack' in x or s['revision'] == x.get('revision'))]
        if 'requirement_id' in x:
            named = [(stack, gate, None) for stack in live for gate in stack.get('gates', ())
                     if (x['requirement_id'], x.get('scope'), x.get('seat')) == (gate['id'], gate.get('scope'), gate.get('seat'))]
            if named:
                current = [n for n in named if n[0]['revision'] == x.get('revision')] or named
                return current[0] if len(current) == 1 else (None, None, 'This approval exists in several stacks. Name one with "stack".')
            if ended:
                return ended[0], None, ended_stack(ended[0])
            return None, None, 'The project has no approval ' + x['requirement_id'] + ' with this scope and seat.'
        if x['kind'] != 'work_check':
            return None, None, 'This review does not name the approval it is for.'
        current = [s for s in live if s['revision'] == x['revision']]
        if not current and ended:
            return ended[0], None, ended_stack(ended[0])
        current = current or live
        return current[0] if len(current) == 1 else None, None, None

    def stacks(self, x):
        """The project's stacks, or only the one that the signal names."""
        return [s for s in self.projects[x['project_id']]['stacks'] if x.get('stack') in (None, s['id'])]

    def resolution_problem(self, x, gate):
        r = x['resolution']
        if (not isinstance(r, dict) or set(r) != {'status', 'authoritative', 'authority', 'reason'} or r['status'] != 'resolved'
                or r['authoritative'] is not True or not nonempty(r['authority']) or not nonempty(r['reason'])
                or not x.get('decision_identity')):
            return 'it needs an explicit decision, authority and reason.'
        if any('reason' in reference(raw, self.config) for raw in x['evidence']):
            return 'its evidence has no usable reference.'
        if not self.fresh(x):
            return 'it is expired or from the future.'
        if gate and not self.names_current_reviewer(x, gate):
            return 'it does not name the current reviewer.'
        return None

    def names_current_reviewer(self, x, gate):
        return (x.get('reviewer_id') == gate['reviewer']['name'] and type(x.get('reviewer_generation')) is int
                and x['reviewer_generation'] == gate['reviewer']['generation'])

    def card(self, x, stack, gate, problem):
        kind, facts, status = x['kind'], dict(x['facts']), x['facts'].get('status')
        explicit = x['ask_origin'] == 'explicit'
        if (kind, status) in FINISHED:
            raise Quiet('Already ' + status + '.')
        if gate and gate['status'] == 'satisfied':
            raise Quiet(gate['reviewer']['name'] + ' approved it.')
        today, action, weight, title, unsure = True, ACTIONS[kind], 'deliver', self.title(x), []
        if kind == 'review':
            if facts.get('primary_reviewer_out') and gate and not self.names_current_reviewer(x, gate):
                facts['primary_reviewer_out'] = False
                if not facts.get('critical_fixups') and not explicit:
                    raise Quiet('This was about a reviewer who has since been replaced.')
            if facts.get('primary_reviewer_out'):
                action = 'route'
                if gate:
                    title = 'Find another reviewer for ' + (gate.get('title') or gate['scope']) + ' in ' + stack['title']
            elif facts.get('critical_fixups'):
                action = 'fix'
            elif not explicit:
                raise Quiet('It reports nothing to do.')
            elif gate and not self.is_actor(gate['reviewer']['name']):
                unsure.append('The project names ' + gate['reviewer']['name'] + ' as the reviewer.')
        elif kind == 'build_decision':
            today = status == 'pending'
            if not today:
                unsure.append('Nobody has said whether a decision is still needed.')
        elif kind == 'work_check':
            if status not in ('possible_stall', 'stalled', 'unknown'):
                raise Quiet('Reported as ' + str(status).replace('_', ' ') + '.')
            if facts.get('material') is False:
                raise Quiet('Recorded as not mattering now.')
            today = facts.get('material') is True and status != 'unknown'
            weight = 'deliver' if today else 'optional'
            if facts.get('material') is None:
                unsure.append('Nobody has said whether this work matters now.')
        elif kind == 'dependency':
            weight = 'deliver' if facts.get('required_response') else 'optional'
            today = status == 'waiting' and self.now >= parse_time(facts['nudge_at'])
            if status == 'unknown':
                unsure.append('The signal does not say whether this is still open.')
            elif not today:
                action = 'wait'
        elif kind == 'bounded_review':
            if status != 'unstarted':
                raise Quiet('Reported as ' + str(status).replace('_', ' ') + '.')
            today, weight = explicit, 'unblock' if facts.get('unblocks_team') else 'optional'
        elif status != 'pending':
            raise Quiet('Reported as ' + str(status).replace('_', ' ') + '.')
        mine, fresh = self.is_actor(x['owner']), self.fresh(x)
        if not fresh:
            today, action, title = False, 'check', 'Check whether this is still current: ' + title
            unsure.append('Its facts expired ' + relative(self.now, parse_time(x['expires_at'])) + '.'
                          if parse_time(x['expires_at']) < self.now else 'Its facts are dated in the future.')
        code = kind in CODE_KINDS
        details = dict(signal_ids=[x['id']], fresh=fresh, related_moves=[], facts=facts)
        details.update({k: x[k] for k in ('requirement_id', 'scope', 'seat', 'decision_identity') if k in x})
        if gate:
            details['gate'] = [x['project_id'], stack['id'], gate['id']]
        key = ('requirement_id', 'scope', 'seat')       # The subject names the stack.
        card = draft(
            'check' if kind == 'work_check' else 'decision' if kind == 'build_decision' else kind,
            'signal:' + contracts.digest([kind, *(x.get(k) for k in key), x.get('decision_identity'), None if x.get('decision_identity') else x['id']])[:20],
            dict(project=x['project_id'], stack=x.get('stack'), revision=x['revision'] if code and 'stack' in x else None),
            title, 'today' if today and mine else 'watch', 'you' if mine else {'name': x['owner']}, x['why_now'], x['consequence'],
            evidence_rows(x, self.config), action, weight, due=facts.get('latest_useful'), next_move=x['next_move'],
            asked=x['ask_origin'], uncertainty=unsure, details=details)
        if problem:
            return hold(card, problem)
        if code and stack and stack['revision'] != x['revision']:
            card['details'].update(checked_revision=x['revision'], current_revision=stack['revision'])
            if kind == 'work_check':
                return hold(card, 'This check was about revision ' + x['revision'] + '. The code is now at revision ' + stack['revision'] + '.')
            mark_revision(card, x['revision'], stack['revision'])
        elif code and not stack:
            card['uncertainty'].append('It is not clear which stack this is about. It names revision ' + x['revision'] + '.')
        elif 'stack' in x and not stack and self.projects[x['project_id']]['status'] == 'available':
            card['uncertainty'].append('The project has no stack called ' + x['stack'] + '.')
        return card

    def resolved(self, x, card, markers):
        """Only a strictly newer resolution of exactly the same decision clears a signal."""
        if not markers:
            return False
        latest = max(parse_time(m['observed_at']) for m in markers)
        current = [m for m in markers if parse_time(m['observed_at']) == latest]
        same_reviewer = all(x.get(k) in (None, m.get(k)) for m in current for k in ('reviewer_id', 'reviewer_generation'))
        if parse_time(x['observed_at']) < latest and same_reviewer:
            self.finished(x, 'Resolved: ' + '; '.join(m['resolution']['reason'] + ' (' + m['resolution']['authority'] + ')' for m in current))
            return True
        detail = 'A resolution of this decision exists, but this signal is as new or names another reviewer.'
        card['uncertainty'].append(detail)
        self.warn('RESOLUTION_CONFLICT', x['id'] + ': ' + detail, x, resolution_ids=[m['id'] for m in current])
        return False

    def group(self, actions):
        """Signals that name the same decision become one card, led by the most urgent current one."""
        groups, decisions = {}, {}
        for x, card in actions:
            groups.setdefault(decision_key(x) or ('', x['id']), []).append((x, card))
        for members in groups.values():
            x, lead = max(members, key=lambda m: (m[1]['lane'] == 'today', m[1]['lane'] != 'held', m[1]['details']['fresh'],
                                                  m[1]['asked'] == 'explicit'))
            for _, other in members:
                if other is not lead:
                    absorb(lead, other)
            if len({m[1]['details']['fresh'] for m in members}) > 1:
                lead['uncertainty'].append('Some of the notices about this are out of date.')
            decisions.setdefault(decision_key(x, revision=False) or ('', x['id']), []).append((x, lead))
        result = []
        for versions in decisions.values():
            kept, lead = max(versions, key=_leads)
            result.append(lead)
            for x, _ in versions:
                if x is not kept:
                    self.finished(x, 'Signal ' + kept['id'] + ' is shown for the same decision instead.')
        return result


def _leads(version):
    """The same decision for several revisions is one card: the current notice for the current code, else the one that needs you most."""
    x, card = version
    current = 'current_revision' not in card['details'] and card['lane'] != 'held'
    return (current and card['details']['fresh'], card['lane'] == 'today', card['holder']['is'] == 'you', current, parse_time(x['observed_at']))


def absorb(lead, other):
    """Add another card's evidence and next move to the card that is shown."""
    lead['evidence'] = lead['evidence'] + [e for e in other['evidence'] if e not in lead['evidence']]
    a, b = lead['details'], other['details']
    a['signal_ids'] = a.get('signal_ids', []) + b.get('signal_ids', [])
    if other['next_move'] != lead['next_move'] and b.get('fresh', True):
        moves = [other['next_move'] or other['title'], *b.get('related_moves', [])]
        a['related_moves'] = list(dict.fromkeys(a.get('related_moves', []) + moves))
    if other['asked'] == 'explicit' and b.get('fresh', True):
        lead['asked'] = 'explicit'
    if other['due'] and (not lead['due'] or parse_time(other['due']) < parse_time(lead['due'])) and b.get('fresh', True):
        lead['due'] = other['due']
