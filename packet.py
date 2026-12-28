"""The review packet: one page that lets someone answer without knowing the project.

It says what is known and names what is not. The person can write or correct
any section before handing it over. Nothing here is sent.
"""
from clock import format_time, parse_time
from config import safe_url
from inbox_rules import clip, names
from pull_requests import is_address, same_pull_request
from web import HttpError

SECTIONS = dict(decision='What I need from you', why='Why this exists', changed='What changed', unchanged='What did not change',
                before='What must be true first', after='What happens after it merges')
CODE_ONLY = ('changed', 'unchanged', 'before', 'after')
LONGEST = 4000


def check_words(value):
    """The person's own wording of some sections. An empty one leaves that section out."""
    if not isinstance(value, dict) or set(value) - set(SECTIONS):
        raise HttpError(400, 'packet: an object with any of ' + ', '.join(SECTIONS) + ' required')
    for name, words in value.items():
        if not isinstance(words, str) or len(words) > LONGEST:
            raise HttpError(400, 'packet.' + name + ': text of up to ' + str(LONGEST) + ' characters required')
    return {name: words.strip() for name, words in value.items()}


def build(app, card, words=None, to=None, note=None):
    """Everything on the page, from what the app knows and what the person wrote."""
    details = card['details']
    facts = details.get('facts') or {}
    project = app.project_facts(card['subject']['project'])
    stack, gate = _gate(project, details.get('gate'))
    changes = _changes(card, project, stack, gate)
    revision = stack['revision'] if stack else None
    about_code = bool(gate or card['kind'] == 'fix' or details.get('pull_requests') or 'author' in facts or changes)
    own_note = all(e['source'] == 'signals' for e in card['evidence']) and not gate
    sections = dict(
        # A note in the signal file is written for the person alone, so its words are never passed on.
        decision=None if own_note else _decision(card, facts, stack, gate),
        why=_lines(changes, 'intent') or project.get('objective'),
        changed=_lines(changes, 'patch'), unchanged=_lines(changes, 'intermediate_expectation'),
        before=_prerequisites(changes),
        after=_lines(changes, 'after_merge'))
    sections.update({name: text or None for name, text in (words or {}).items()})
    wanted = [name for name in SECTIONS if about_code or name not in CODE_ONLY]
    return dict(
        title='A question about ' + (project.get('title') or project['project']) if own_note else _title(card, facts, stack, gate),
        project=project.get('title') or project['project'], to=to, note=note,
        sender=app.config.actor if app.config else None, due=card['due'], as_of=format_time(app.clock.now()),
        version=('Revision ' + revision if revision else 'Commit ' + facts['head'] if facts.get('head') else None),
        sections={name: sections[name] for name in wanted}, missing=[name for name in wanted if not sections[name] and (words or {}).get(name) != ''],
        standing=_standing(facts, gate, details), evidence=_evidence(app, card, gate))


def as_text(page):
    """The page as Markdown, to paste wherever the other person will read it."""
    lines = ['# ' + page['title'], '']
    facts = [('For', page['to']), ('From', page['sender']), ('Project', page['project']), ('Version', page['version']),
             ('Needed by', _when(page['due']) if page['due'] else None)]
    lines += ['- ' + label + ': ' + ' '.join(value.split()) for label, value in facts if value]
    for name, text in page['sections'].items():
        if text:
            lines += ['', '## ' + SECTIONS[name], '', text]
        if name == 'decision' and page['note']:
            lines += ['', page['note']]
    if page['standing']:
        lines += ['', '## Where it stands', ''] + ['- ' + line for line in page['standing']]
    if page['evidence']:
        lines += ['', '## Evidence', '']
    for row in page['evidence']:
        label = ' '.join(row['label'].split())
        lines.append('- ' + ('[' + label.replace('[', '(').replace(']', ')') + '](' + row['href'] + ')' if row['href'] else label)
                     + (', as of ' + _when(row['observed_at']) if row['observed_at'] else ''))
    if page['missing']:
        lines += ['', 'Not recorded: ' + ', '.join(SECTIONS[name][0].lower() + SECTIONS[name][1:] for name in page['missing']) + '.']
    return '\n'.join(lines) + '\n'


def _gate(project, path):
    if path:
        for stack in project['stacks']:
            for gate in stack.get('gates', ()):
                if [stack['id'], gate['id']] == path[1:]:
                    return stack, gate
    return None, None


def _changes(card, project, stack, gate):
    """What the project's code stacks record about the pull requests this card is about, with prerequisites named."""
    if gate:
        return [_named(change, stack) for change in gate.get('changes') or ()]
    details = card['details']
    facts = details.get('facts') or {}
    if details.get('pull_requests'):
        links = {e['external_id']: (e['link'] or {}).get('url') for e in card['evidence']}
        about = [dict(title=p['title'], pull_request=p['external_id'], url=links.get(p['external_id'])) for p in details['pull_requests']]
    elif details.get('items'):
        about = details['items']
    elif facts.get('pull_request'):     # A merge attempt. Its link leads to the attempt.
        about = [dict(title=facts['pull_request'], pull_request=facts['pull_request'])]
    elif facts.get('author') and card['evidence'][0]['source'] != 'signals':
        lead = card['evidence'][0]
        about = [dict(title=facts['title'], pull_request=lead['external_id'], url=(lead['link'] or {}).get('url'))]
    else:
        return []       # A question may link to a pull request without being about its code.
    active_first = sorted(project['stacks'], key=lambda s: s.get('state') != 'active')
    recorded = [(s, change) for s in active_first for change in s.get('pull_requests') or ()]
    found = [next((_named(change, s) for s, change in recorded if item.get('ref') == s['id'] + '/' + change['id']), None)
             or next((_named(change, s) for s, change in recorded if same_pull_request(change, item)), None) for item in about]
    # In a group, one that no stack records is a gap to name.
    return [change or dict(title=item['title']) for item, change in zip(about, found)] if any(found) else []


def _named(change, stack):
    """An ID means something only within its own stack, and nothing to the person who reads the packet."""
    if not change.get('prerequisites'):
        return change
    known = {p['id']: p for p in stack.get('pull_requests') or ()}

    def called(item):
        name = known.get(item, {}).get('pull_request')
        return known.get(item, {}).get('title', item) + (' (' + name + ')' if name and not is_address(name) else '')
    return dict(change, prerequisites=[called(p) for p in change['prerequisites']])


def _what(gate):
    return gate.get('title') or gate.get('scope') or gate['id']


def _decision(card, facts, stack, gate):
    """The exact question for the other person. The card's own title speaks to the person using the app."""
    action, pulls = card['details'].get('action'), card['details'].get('pull_requests')
    if gate and gate.get('disposition') == 'withheld':
        return ('Settle what holds back “' + _what(gate) + '” in ' + stack['title'] + ' at revision ' + stack['revision'] + '. '
                + gate['reviewer']['name'] + ' held it back' + (': ' + gate['reason'] if gate.get('reason') else ' without a recorded reason.'))
    if gate and action != 'prove':
        return 'Approve “' + _what(gate) + '” in ' + stack['title'] + ' at revision ' + stack['revision'] + ', or hold it back and say why.'
    if gate:
        return 'Produce passing evidence for “' + _what(gate) + '” in ' + stack['title'] + ' at revision ' + stack['revision'] + '.'
    if pulls and len(pulls) > 1:
        return ('Review these pull requests, and approve each one or ask for changes:\n\n'
                + '\n'.join('- ' + p['title'] + ' (' + p['external_id'] + _at(p['head']) + ')' for p in pulls))
    if action in ('review', 'route', 'wait', 'check') and facts.get('author'):
        return 'Review “' + facts['title'] + '”' + _at(facts.get('head')) + ', and approve it or ask for changes.'
    items = card['details'].get('items') or ()
    if len(items) > 1:
        return card['title'] + ':\n\n' + '\n'.join('- ' + i['title'] + ' (' + i['ref'] + ')' for i in items)
    if card['kind'] == 'plan':
        return card['title'] + ('' if card['why'] in card['title'] else '.\n\n' + card['why'])
    if facts.get('question'):
        return facts['question']
    if card['kind'] == 'request' and facts.get('title'):
        return facts['title']
    return card['title']


def _at(head):
    return ' at commit ' + head if head else ''


def _title(card, facts, stack, gate):
    if gate:
        return clip(_what(gate) + ' in ' + stack['title'])
    pulls = card['details'].get('pull_requests') or ()
    if len(pulls) > 1:
        return str(len(pulls)) + ' pull requests to review'
    return clip(facts.get('title') or facts.get('question') or facts.get('goal') or card['title'])


def _lines(changes, key):
    """One paragraph if every change says the same, otherwise one line for each, with the gaps named."""
    said = [c.get(key) or None for c in changes]
    if not any(said):
        return None
    if len(set(said)) == 1:
        return said[0]
    return '\n'.join('- ' + c['title'] + ': ' + (text or 'not recorded') for c, text in zip(changes, said))


def _prerequisites(changes):
    if all(c.get('prerequisites') is None for c in changes):
        return None
    if not any(c.get('prerequisites') for c in changes) and all(c.get('prerequisites') is not None for c in changes):
        return 'No other pull request is recorded as a prerequisite.'
    return '\n'.join('- ' + c['title'] + ': ' + ('not recorded' if c.get('prerequisites') is None else
                                                  'needs ' + names(c['prerequisites']) + ' first' if c['prerequisites'] else 'needs no other pull request')
                     for c in changes)


def _which_code(review, head):
    """An approval of older code must not read as one of the code to review."""
    if review['state'] not in ('approved', 'changes_requested') or review['revision'] and review['revision'] == head:
        return ''
    if review['revision'] and head:
        return ' (for older code, at commit ' + review['revision'] + ')'
    return ' (it is not known for which version of the code)'


def _standing(facts, gate, details):
    lines = []
    if facts.get('checks'):
        failing = facts.get('failing_checks')
        lines.append('Checks: ' + facts['checks'] + (' (' + names(failing) + ')' if failing else ''))
    reviewers = {}
    for row in facts.get('reviewers') or ():
        reviewers.setdefault(row['state'], []).append(row['person'] + _which_code(row, facts.get('head')))
    lines += [label + ': ' + names(reviewers[state]) for state, label in
              (('approved', 'Approved by'), ('changes_requested', 'Changes asked for by'), ('requested', 'Review asked of')) if state in reviewers]
    if facts.get('base'):
        lines.append('It merges into the branch ' + facts['base'] + '.')
    if facts.get('behind_base'):
        lines.append('That branch has moved on since this one was updated.')
    if facts.get('mergeable') is False:
        lines.append('It has merge conflicts.')
    if gate:
        lines.append('Named reviewer in the project: ' + gate['reviewer']['name'])
        lines.append('Passing evidence is recorded.' if gate.get('evidence_present') else 'No passing evidence is recorded.')
        if gate.get('disposition') == 'withheld':
            lines.append('Approval was held back' + (': ' + gate['reason'] if gate.get('reason') else '.'))
    if details.get('checked_revision'):
        lines.append('The question was first asked about revision ' + details['checked_revision'] + '.')
    lines += ['Also open: ' + question for question in details.get('questions') or ()]
    return lines


def _evidence(app, card, gate):
    hosts, result = app.config.hosts if app.config else set(), []
    for row in (gate or {}).get('evidence') or ():
        result.append(dict(label=row['kind'].replace('_', ' ') + ': ' + (row['summary'] or row['id']), href=None,
                           observed_at=row['observed_at']))
    for row in _about_the_work(card, gate):
        link = row['link']
        href = safe_url(link['url'], hosts) if link and link['url'] else None
        label = link['label'] + ('' if href or not link['id'] or link['id'] == link['label'] else ' (' + link['id'] + ')') if link else \
            row['external_id']
        result.append(dict(label=label, href=href, observed_at=row['observed_at']))
    if not result and gate:
        result = [dict(label='The project record', href=None, observed_at=card['evidence'][0]['observed_at'])]
    return result


def _about_the_work(card, gate):
    """Leaves out why the card is the person's problem, such as a colleague's calendar."""
    details, evidence = card['details'], card['evidence']
    pulls = [p['external_id'] for p in details.get('pull_requests') or ()]
    if pulls:
        return [e for e in evidence if e['external_id'] in pulls]
    if gate:
        return []       # A signal that joined the approval may be about the reviewer. The project's own evidence is listed.
    evidence = [e for e in evidence if e['source'] != 'signals']
    return evidence[:1] if details.get('waiting_on') else evidence


def _when(value):
    """Journal times may be a day label instead of a real time."""
    try:
        return parse_time(value).strftime('%Y-%m-%d %H:%M UTC')
    except ValueError:
        return str(value)
