"""The shapes that pieces of the command center exchange. See docs/FOUNDATION.md.

Each function checks a plain dict and returns a normalized copy, or raises
ContractError with the field that is wrong. Unknown fields are rejected so a
misspelled one cannot be silently ignored.
"""
import copy
import hashlib
import json
import re
from clock import format_time, parse_time


class ContractError(ValueError):
    pass


def _need(condition, message):
    if not condition:
        raise ContractError(message)


def _object(value, field, required, optional=()):
    _need(isinstance(value, dict), field + ': object required')
    missing = [k for k in required if k not in value]
    _need(not missing, field + ': missing ' + ', '.join(missing))
    unknown = sorted(str(k) for k in set(value) - set(required) - set(optional))
    _need(not unknown, field + ': unknown ' + ', '.join(unknown))


def text(value, field):
    _need(isinstance(value, str) and value.strip() and len(value) <= 16000, field + ': nonempty text required')
    return value


def identifier(value, field):
    _need(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', value) is not None,
          field + ': identifier of letters, digits, _ . - required')
    return value


def _time(value, field):
    try:
        return format_time(parse_time(value, field))
    except (ValueError, OverflowError) as error:
        raise ContractError(str(error)) from None


def _json(value, field):
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        raise ContractError(field + ': plain JSON required') from None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


# Subject: what something is about.

SUBJECT_FIELDS = ('project', 'workstream', 'stack', 'revision')


def subject(value):
    """project, then optional workstream, stack and revision. Absent parts are None."""
    _object(value, 'subject', ('project',), SUBJECT_FIELDS[1:])
    result = {k: value.get(k) for k in SUBJECT_FIELDS}
    identifier(result['project'], 'subject.project')
    for key in ('workstream', 'stack'):
        if result[key] is not None:
            identifier(result[key], 'subject.' + key)
    if result['revision'] is not None:
        text(result['revision'], 'subject.revision')
        _need(result['stack'] is not None, 'subject.revision: only a code stack has a revision')
    return result


# Observation: a fact that a source reported. No advice and no judgment.

class _Fact:
    def __init__(self, check, required=False):
        self.check, self.required = check, required


def _one_of(*values):
    def check(value, field):
        _need(isinstance(value, str) and value in values, field + ': one of ' + ', '.join(values))
        return value
    return check


def _boolean(value, field):
    _need(type(value) is bool, field + ': true or false required')
    return value


def _count(value, field):
    _need(type(value) is int and value >= 0, field + ': whole number required')
    return value


def _names(value, field):
    _need(isinstance(value, list), field + ': list required')
    return [text(v, field) for v in value]


def _reviewers(value, field):
    _need(isinstance(value, list), field + ': list required')
    result = []
    for row in value:
        _object(row, field, ('person', 'state'), ('revision', 'at'))
        result.append(dict(
            person=text(row['person'], field + '.person'),
            state=_one_of('requested', 'commented', 'approved', 'changes_requested', 'dismissed')(row['state'], field + '.state'),
            revision=None if row.get('revision') is None else text(row['revision'], field + '.revision'),
            at=None if row.get('at') is None else _time(row['at'], field + '.at')))
    return result


def _handles(value, field):
    """Items that a goal is already dealing with, so the person is not asked to as well."""
    _need(isinstance(value, list), field + ': list required')
    result = []
    for row in value:
        _object(row, field, ('source', 'external_id', 'action'))
        result.append(dict(source=identifier(row['source'], field + '.source'),
                           external_id=text(row['external_id'], field + '.external_id'),
                           action=_one_of('fix', 'working')(row['action'], field + '.action')))
    return result


def _answered(value, field):
    """Requested changes that were answered, although their reviewer has not looked again. The request is named as its source reports it."""
    _need(isinstance(value, list), field + ': list required')
    result = []
    for row in value:
        _object(row, field, ('source', 'external_id', 'person', 'by'), ('revision', 'at'))
        result.append(dict(
            source=identifier(row['source'], field + '.source'), external_id=text(row['external_id'], field + '.external_id'),
            person=text(row['person'], field + '.person'), by=_one_of('agent', 'person')(row['by'], field + '.by'),
            revision=None if row.get('revision') is None else text(row['revision'], field + '.revision'),
            at=None if row.get('at') is None else _time(row['at'], field + '.at')))
    return result


# A fact that the source did not report is stored as None, never guessed.
FACTS = {
    'pull_request': dict(
        title=_Fact(text, True), state=_Fact(_one_of('open', 'merged', 'closed'), True), author=_Fact(text, True),
        draft=_Fact(_boolean), base=_Fact(text), branch=_Fact(text), head=_Fact(text), reviewers=_Fact(_reviewers),
        checks=_Fact(_one_of('passing', 'failing', 'pending')), unresolved_threads=_Fact(_count),
        failing_checks=_Fact(_names), mergeable=_Fact(_boolean), base_revision=_Fact(text), behind_base=_Fact(_boolean),
        auto_merge=_Fact(_boolean)),
    'merge_attempt': dict(
        pull_request=_Fact(text, True), attempt=_Fact(text, True),
        status=_Fact(_one_of('running', 'merged', 'failed', 'cancelled', 'ended'), True),
        cause=_Fact(_one_of('checks', 'conflict', 'other')), failing_checks=_Fact(_names), reason=_Fact(text),
        head=_Fact(text), base=_Fact(text), base_revision=_Fact(text), started_at=_Fact(_time), finished_at=_Fact(_time)),
    'availability': dict(
        person=_Fact(text, True), status=_Fact(_one_of('available', 'away', 'unknown'), True), until=_Fact(_time)),
    'dependency': dict(
        question=_Fact(text, True), status=_Fact(_one_of('waiting', 'answered', 'unknown'), True),
        holder=_Fact(text), requester=_Fact(text), nudge_at=_Fact(_time), due=_Fact(_time), answer=_Fact(text)),
    'decision': dict(
        question=_Fact(text, True), status=_Fact(_one_of('pending', 'resolved', 'unknown'), True),
        holder=_Fact(text), requester=_Fact(text), due=_Fact(_time), answer=_Fact(text)),
    'request': dict(
        title=_Fact(text, True), status=_Fact(_one_of('pending', 'complete', 'unknown'), True),
        holder=_Fact(text), requester=_Fact(text), due=_Fact(_time), unblocks=_Fact(text),
        found_by=_Fact(text), quote=_Fact(text), first_quote=_Fact(text), doubt=_Fact(text)),
    'work': dict(
        title=_Fact(text, True),
        status=_Fact(_one_of('active', 'idle', 'paused', 'waiting', 'possible_stall', 'stalled', 'complete', 'unknown'), True),
        holder=_Fact(text), material=_Fact(_boolean), detail=_Fact(text)),
    'run': dict(
        goal=_Fact(text, True),
        status=_Fact(_one_of('queued', 'running', 'waiting_for_person', 'lost', 'stopped', 'succeeded', 'failed'), True),
        attempt=_Fact(text, True), question=_Fact(text), detail=_Fact(text),
        location=_Fact(text), remote=_Fact(_boolean), progress=_Fact(text), last_heartbeat=_Fact(_time),
        settled=_Fact(text)),
    'goal': dict(
        title=_Fact(text, True),
        status=_Fact(_one_of('working', 'waiting', 'needs_person', 'paused', 'done', 'stopped'), True),
        question=_Fact(text), choices=_Fact(_names), detail=_Fact(text), next_check=_Fact(_time), handles=_Fact(_handles),
        answered=_Fact(_answered), result=_Fact(text), result_at=_Fact(_time), built=_Fact(_boolean)),
}

# Facts that move while nothing has happened. They never make an observation count as changed.
VOLATILE_FACTS = {'pull_request': {'behind_base', 'base_revision'}, 'run': {'last_heartbeat', 'progress'}, 'goal': {'next_check'}}


def observation(value):
    _object(value, 'observation', ('source', 'external_id', 'version', 'kind', 'subject', 'facts', 'observed_at'),
            ('changed_at', 'since', 'link', 'asked'))
    kind = value['kind']
    _need(isinstance(kind, str) and kind in FACTS, 'observation.kind: one of ' + ', '.join(FACTS))
    if value['subject'] is None:
        _need(kind == 'availability', 'observation.subject: only availability may span projects')
    schema, facts = FACTS[kind], value['facts']
    _object(facts, 'facts', [k for k, f in schema.items() if f.required], [k for k, f in schema.items() if not f.required])
    asked = value.get('asked')
    if asked is not None:
        _one_of('explicit', 'inferred')(asked, 'observation.asked')
    return dict(
        source=identifier(value['source'], 'observation.source'),
        external_id=text(value['external_id'], 'observation.external_id'),
        version=text(value['version'], 'observation.version'),
        kind=kind,
        subject=None if value['subject'] is None else subject(value['subject']),
        facts={k: None if facts.get(k) is None and not f.required else f.check(facts[k], 'facts.' + k)
               for k, f in schema.items()},
        changed_at=None if value.get('changed_at') is None else _time(value['changed_at'], 'observation.changed_at'),
        observed_at=_time(value['observed_at'], 'observation.observed_at'),
        since=None if value.get('since') is None else _time(value['since'], 'observation.since'),
        asked=asked,
        link=None if value.get('link') is None else link(value['link']))


def content(value):
    """What the source said. Leaves out our own mapping (subject, link), unreported and volatile facts, and times."""
    skip = VOLATILE_FACTS.get(value['kind'], ())
    return dict(kind=value['kind'], asked=value.get('asked'),
                facts={k: v for k, v in value['facts'].items() if v is not None and k not in skip})


def content_version(value):
    """A version for sources whose own version does not change with every fact that is reported."""
    return 'content-' + digest(content(observation(dict(value, version='unset'))))[:20]


def link(value):
    """A label and an address or opaque ID. The page still checks the host before linking."""
    _object(value, 'link', ('label',), ('url', 'id'))
    _need(value.get('url') is not None or value.get('id') is not None, 'link: url or id required')
    return dict(label=text(value['label'], 'link.label'),
                url=None if value.get('url') is None else text(value['url'], 'link.url'),
                id=None if value.get('id') is None else text(value['id'], 'link.id'))


# Card: what the attention engine concluded. Pages and card actions read it.

LANES = ('today', 'watch', 'held')
HOLDERS = ('you', 'other', 'unknown')


def card_id(kind, about, topic):
    """Stable across revisions and refreshes; topic is the source item or gate it concerns."""
    about = subject(about)
    return 'card-' + digest([kind, about['project'], about['workstream'], about['stack'], topic])[:20]


def evidence_key(evidence):
    """Changes when any evidence behind a card changes, but not when it is only seen again.

    since tells a second failure from the first when both have the same version.
    """
    return digest(sorted([e['source'], e['external_id'], e['version'], e.get('since') or ''] for e in evidence))[:20]


def card(value):
    required = ('id', 'kind', 'title', 'subject', 'priority', 'lane', 'holder', 'why', 'consequence', 'evidence')
    _object(value, 'card', required, ('due', 'next_move', 'asked', 'uncertainty', 'held_reason', 'evidence_key', 'details'))
    _object(value['holder'], 'card.holder', ('is',), ('name',))
    lane, holder = _one_of(*LANES)(value['lane'], 'card.lane'), value['holder']
    _one_of(*HOLDERS)(holder['is'], 'card.holder.is')
    _need(holder['is'] != 'other' or holder.get('name'), 'card.holder.name: required when someone else has the ball')
    _need((lane == 'held') == (value.get('held_reason') is not None), 'card.held_reason: required exactly when a card is held')
    _need(isinstance(value['evidence'], list) and value['evidence'], 'card.evidence: at least one item required')
    evidence = []
    for row in value['evidence']:
        _object(row, 'card.evidence', ('source', 'external_id', 'version', 'observed_at'), ('since', 'link'))
        evidence.append(dict(
            source=identifier(row['source'], 'card.evidence.source'),
            external_id=text(row['external_id'], 'card.evidence.external_id'),
            version=text(row['version'], 'card.evidence.version'),
            observed_at=_time(row['observed_at'], 'card.evidence.observed_at'),
            since=None if row.get('since') is None else _time(row['since'], 'card.evidence.since'),
            link=None if row.get('link') is None else link(row['link'])))
    uncertainty = value.get('uncertainty') or []
    _need(isinstance(uncertainty, list), 'card.uncertainty: list required')
    if value.get('asked') is not None:
        _one_of('explicit', 'inferred')(value['asked'], 'card.asked')
    key = evidence_key(evidence)
    _need(value.get('evidence_key') in (None, key), 'card.evidence_key: does not match the evidence')
    details = _json(value.get('details') or {}, 'card.details')
    _need(isinstance(details, dict), 'card.details: object required')
    return dict(
        id=identifier(value['id'], 'card.id'), kind=identifier(value['kind'], 'card.kind'),
        title=text(value['title'], 'card.title'), subject=subject(value['subject']),
        priority=_one_of('P0', 'P1', 'ancillary', 'personal')(value['priority'], 'card.priority'), lane=lane,
        holder={'is': holder['is'], 'name': None if holder.get('name') is None else text(holder['name'], 'card.holder.name')},
        due=None if value.get('due') is None else _time(value['due'], 'card.due'),
        why=text(value['why'], 'card.why'), consequence=text(value['consequence'], 'card.consequence'),
        next_move=None if value.get('next_move') is None else text(value['next_move'], 'card.next_move'),
        asked=value.get('asked'), uncertainty=[text(u, 'card.uncertainty') for u in uncertainty],
        held_reason=None if value.get('held_reason') is None else text(value['held_reason'], 'card.held_reason'),
        evidence=evidence, evidence_key=key, details=details)


# Event: something that happened here. Append-only.

EVENT_PREFIXES = ('card', 'run', 'session', 'project', 'chat', 'goal', 'schedule', 'stack_brief', 'inbox')


def event(value):
    """key makes a repeat harmless; stream groups the events of one card, run or project item."""
    _object(value, 'event', ('key', 'kind', 'stream', 'subject', 'at', 'actor'), ('payload',))
    kind = value['kind']
    _need(isinstance(kind, str) and re.fullmatch(r'(' + '|'.join(EVENT_PREFIXES) + r')\.[a-z_]{1,60}', kind) is not None,
          'event.kind: ' + ', '.join(p + '.*' for p in EVENT_PREFIXES) + ' required')
    payload = _json(value.get('payload') or {}, 'event.payload')
    _need(isinstance(payload, dict), 'event.payload: object required')
    return dict(key=text(value['key'], 'event.key'), kind=kind, stream=text(value['stream'], 'event.stream'),
                subject=subject(value['subject']), at=_time(value['at'], 'event.at'),
                actor=text(value['actor'], 'event.actor'), payload=payload)


# Project facts: the only view of project state that other pieces read.

def project_facts(value):
    """Checks the parts other pieces rely on. The projects piece may add fields."""
    value = copy.deepcopy(value)
    _need(isinstance(value, dict), 'project facts: object required')
    identifier(value.get('project'), 'project facts.project')
    _one_of('available', 'unavailable')(value.get('status'), 'project facts.status')
    if value['status'] == 'unavailable':
        _object(value.get('problem'), 'project facts.problem', ('code', 'message'))
    for key in ('stacks', 'workstreams', 'dependencies'):
        _need(isinstance(value.get(key), list), 'project facts.' + key + ': list required')
    for stack in value['stacks']:
        identifier(stack.get('id'), 'stack.id')
        text(stack.get('title'), 'stack.title')
        text(stack.get('revision'), 'stack.revision')
        for gate in stack.get('gates', ()):
            identifier(gate.get('id'), 'gate.id')
            text(gate.get('version'), 'gate.version')
            _one_of('satisfied', 'blocked')(gate.get('status'), 'gate.status')
            _object(gate.get('reviewer'), 'gate.reviewer', ('name', 'generation'))
    for dependency in value['dependencies']:
        identifier(dependency.get('id'), 'dependency.id')
        text(dependency.get('version'), 'dependency.version')
    return value
