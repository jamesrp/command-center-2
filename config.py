"""Reads and checks the inbox configuration file."""
import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from clock import ReplayClock, SystemClock, parse_time

PRIORITIES = {'P0': 0, 'P1': 1, 'ancillary': 2, 'personal': 3}
SECTIONS = ('runs', 'sources', 'chat', 'goals')  # Each feature checks its own.
FIELDS = {'version', 'actor', 'actor_aliases', 'as_of', 'github_base', 'allowed_link_hosts', 'signal_file',
          'store_file', 'projects', 'extensions', 'long_wait_days', *SECTIONS}
PROJECT_FIELDS = {'id', 'priority', 'journal_dir', 'local_operations'}
LONG_WAIT_DAYS = 3      # Working days that someone may take before Today suggests asking them.
SECRET_KEYS = {'token', 'access_token', 'password', 'key', 'auth', 'api_key', 'secret', 'authorization'}


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', value) is not None


def safe_url(value, hosts):
    """Return value if it is a plain HTTPS address on an allowed host, else None."""
    if not isinstance(value, str):
        return None
    try:
        u = urlsplit(value)
        if (u.scheme != 'https' or not u.hostname or u.hostname.lower() not in hosts or u.username is not None
                or u.password is not None or u.port not in (None, 443)
                or any(c.isspace() or ord(c) < 32 for c in value) or '\\' in value
                or any(k.lower() in SECRET_KEYS for k, _ in parse_qsl(u.query))):
            return None
        return value
    except (ValueError, TypeError):
        return None


@dataclass
class Config:
    path: Path
    actor: str
    aliases: frozenset
    as_of: str | None
    hosts: set
    github_base: str
    signal_file: Path
    store_file: Path
    projects: dict
    sections: dict = field(default_factory=dict)
    extensions: list = field(default_factory=list)
    long_wait_days: float = LONG_WAIT_DAYS

    def clock(self):
        """A fixed replay time when as_of is set, otherwise the real clock."""
        return ReplayClock(self.as_of) if self.as_of is not None else SystemClock()

    def is_actor(self, name):
        """Whether a name from a source means the person using this inbox."""
        return isinstance(name, str) and name.strip().casefold() in self.aliases


def load(path):
    path = Path(path).resolve()
    try:
        return check(_read(path), path)
    except ValueError as error:
        raise ValueError(str(path) + ': ' + str(error)) from error


def _read(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_no_repeats)
    except json.JSONDecodeError as error:
        raise ValueError('This is not valid JSON. ' + str(error) + '. Look for a missing or extra comma, quote or bracket '
                         'there or just before it. JSON has no comments') from error


def _no_repeats(pairs):
    # Python would keep only the last one, and a section pasted twice would vanish without a word.
    names = [name for name, _ in pairs]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(', '.join(map(json.dumps, repeated)) + ' appears twice in the same object. Merge the two')
    return dict(pairs)


def _known(given, fields, where=''):
    unknown = sorted(set(given) - fields)
    if unknown:
        near = difflib.get_close_matches(unknown[0], sorted(fields), 1)
        raise ValueError(where + 'unknown ' + ', '.join(map(json.dumps, unknown)) + '. ' + ('Did you mean ' + json.dumps(near[0]) + '? ' if near else '')
                         + 'The valid fields are ' + ', '.join(sorted(fields)))


def check(c, path):
    """The settings in c as a Config. Relative paths start from the folder of path, which need not exist yet."""
    if not isinstance(c, dict):
        raise ValueError('The configuration must be one JSON object')
    _known(c, FIELDS)
    if c.get('version') != 1:
        raise ValueError('version must be 1')
    if not nonempty(c.get('actor')):
        raise ValueError('actor must be your name')
    aliases = c.get('actor_aliases', [])
    if not isinstance(aliases, list) or not all(nonempty(a) for a in aliases):
        raise ValueError('actor_aliases must be a list of names')
    if c.get('as_of') is not None:
        parse_time(c['as_of'], 'as_of')
    hosts = c.get('allowed_link_hosts', [])
    if not isinstance(hosts, list) or not all(isinstance(h, str) and re.fullmatch(r'[A-Za-z0-9.-]+', h) for h in hosts):
        raise ValueError('allowed_link_hosts must be a list of host names, such as github.com')
    hosts = {h.lower() for h in hosts}
    github_base = c.get('github_base', 'https://github.com')
    if not safe_url(github_base, hosts) or urlsplit(github_base).query or urlsplit(github_base).fragment:
        raise ValueError('github_base must be an https address whose host is in allowed_link_hosts')
    long_wait_days = c.get('long_wait_days', LONG_WAIT_DAYS)
    if type(long_wait_days) not in (int, float) or not 0 < long_wait_days <= 365:
        raise ValueError('long_wait_days must be a number of working days, from more than 0 to 365')
    if not isinstance(c.get('projects'), list):
        raise ValueError('projects must be a list')
    projects = {}
    for p in c['projects']:
        if not isinstance(p, dict) or not identifier(p.get('id')):
            raise ValueError('projects: each one needs an id of letters, digits, dots, dashes and underscores')
        where = 'projects: ' + p['id'] + ': '
        _known(p, PROJECT_FIELDS, where)
        if p['id'] in projects:
            raise ValueError(where + 'it is listed twice')
        if not isinstance(p.get('priority'), str) or p['priority'] not in PRIORITIES:
            raise ValueError(where + 'priority must be one of ' + ', '.join(PRIORITIES))
        if not nonempty(p.get('journal_dir')):
            raise ValueError(where + 'journal_dir must name its folder')
        if type(p.get('local_operations', False)) is not bool:
            raise ValueError(where + 'local_operations must be true or false')
        projects[p['id']] = dict(p, journal_dir=(path.parent / p['journal_dir']).resolve(),
                                 local_operations=p.get('local_operations', False))
    if not nonempty(c.get('signal_file')):
        raise ValueError('signal_file must name a local file, such as signals.json')
    if not nonempty(c.get('store_file', 'command-center.sqlite3')):
        raise ValueError('store_file must be a local path')
    sections = {name: c.get(name, {}) for name in SECTIONS}
    if not all(isinstance(s, dict) for s in sections.values()):
        raise ValueError(', '.join(SECTIONS) + ' must be objects')
    extensions = c.get('extensions', [])
    if not isinstance(extensions, list) or not all(
            isinstance(e, dict) and set(e) <= {'path', 'settings'} and nonempty(e.get('path'))
            and isinstance(e.get('settings', {}), dict) for e in extensions):
        raise ValueError('extensions must be a list of objects with a path and optional settings')
    extensions = [dict(path=(path.parent / Path(e['path']).expanduser()).resolve(), settings=e.get('settings', {}))
                  for e in extensions]
    return Config(path=path, actor=c['actor'], aliases=frozenset(a.strip().casefold() for a in [c['actor'], *aliases]),
                  as_of=c.get('as_of'), hosts=hosts, github_base=github_base.rstrip('/'),
                  signal_file=(path.parent / c['signal_file']).resolve(),
                  store_file=(path.parent / c.get('store_file', 'command-center.sqlite3')).resolve(),
                  projects=projects, sections=sections, extensions=extensions, long_wait_days=long_wait_days)
