#!/usr/bin/env python3
"""List the Claude Code and Codex sessions on one machine, read one, or pass a message to one. Prints JSON.

Listing and reading start nothing and call no model. A message goes through the
way that each program offers for it, so a session is never written to behind its back.

This file imports nothing from the rest of the program, so it can be sent to
another machine as it is:  ssh box python3 -I - < runs_sessions.py

Claude's own `claude agents --json` says what is live. For Codex, and for the
time of the last activity, this reads session files whose layout may change
between versions. Anything it does not recognize is left out, not guessed.

The program that sends this file may put REQUEST = '{"do": "read", ...}' in front of it.
"""
import contextlib
import fcntl
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

FINISHED_FOR = 3600     # Show a session that ended normally for an hour,
CUT_OFF_FOR = 86400     # and one that ended in the middle of its work for a day.
JUST_WRITTEN = 60
LATEST = 40             # Entries to read from one session,
LONGEST = 2000          # and characters of each.
USUAL_PLACES = ('~/.local/bin', '/opt/homebrew/bin', '/usr/local/bin')
# The ChatGPT app for macOS brings its own Codex, which no PATH names. Not documented, so it comes last.
CODEX_PLACES = tuple(folder + '/ChatGPT.app/Contents/Resources/codex-cli/bin' for folder in ('/Applications', '~/Applications'))
PEER = 'Another Claude session sent a message:'  # How Claude Code introduces a message that nobody typed there.


def main():
    request = json.loads(globals().get('REQUEST') or '{"do": "list"}')
    answer = dict(list=list_sessions, read=read_session, send=send_message)[request.pop('do')](**request)
    print(json.dumps(dict(answer, now=datetime.now(timezone.utc).isoformat())))


def list_sessions():
    sessions, problems = [], []
    for find in (claude_sessions, codex_sessions):
        try:
            sessions += find(time.time())
        except Exception as error:
            problems.append(find.__name__.split('_')[0].capitalize() + ': ' + (str(error) or type(error).__name__))
    return dict(sessions=sessions, problems=problems)


def read_session(tool, session):
    """The latest things that were said and done in a session, oldest first."""
    path = (claude_path if tool == 'Claude' else codex_path)(session)
    if path is None:
        raise SystemExit('This session has no file to read yet.')
    found = claude_entries if tool == 'Claude' else codex_entries
    entries = found(last_lines(path, lambda lines: len(found(lines)) > LATEST))
    return dict(entries=[dict(e, text=shorten(e['text'], LONGEST, lines=True)) for e in entries[-LATEST:]], more=len(entries) > LATEST)


def send_message(tool, session, text, look_for):
    """Pass on a message once, and say what is known about its arrival.

    refused: certainly not sent.  held: it waits for the person's approval in that session's own terminal.
    waiting: the session has it and has not read it.  read: it is part of the conversation.
    unknown: it was sent, and nothing shows what became of it after look_for seconds.
    """
    try:
        return dict(zip(('outcome', 'detail'), (send_to_claude if tool == 'Claude' else send_to_codex)(session, text, look_for)))
    except Refused as error:
        return dict(outcome='refused', detail=str(error))


class Refused(Exception):
    """The message was certainly not sent."""


def proof(find_path, before, look, seconds):
    """Watch what is added to a session's file. look(lines) returns an outcome. Prefer one that is final."""
    until, seen = time.monotonic() + seconds, None
    while True:
        path = find_path()
        if path is not None:
            with path.open('rb') as file:
                file.seek(before)
                seen = look(list(json_lines(file.read()))) or seen
        if seen in ('read', 'held') or time.monotonic() > until:
            return seen
        time.sleep(0.25)


def same(a, b):
    return isinstance(a, str) and a.split() == b.split()


def find_program(name):
    """Where it is installed, or None. A job or an ssh command often has a shorter PATH than a terminal."""
    places = USUAL_PLACES + (CODEX_PLACES if name == 'codex' else ())
    return shutil.which(name) or next((found for p in places if (found := shutil.which(name, path=os.path.expanduser(p)))), None)


def program(name):
    found = find_program(name)
    if found is None:
        raise ValueError('the ' + name + ' command was not found')
    return found


def row(tool, session_id, title, directory, written, state='alive', idle=False, cut_off=False, detail=None, waits=False, takes=None,
        takes_note=None):
    return dict(id=session_id, title=shorten(title) or tool + ' session', state=state, idle=idle, cut_off=cut_off, waits=waits,
                detail=shorten(detail), takes=takes, takes_note=takes_note,
                heartbeat=None if written is None else datetime.fromtimestamp(written, timezone.utc).isoformat(),
                tool=tool, directory=directory)


def shorten(text, longest=200, lines=False):
    text = text if isinstance(text, str) else ''
    text = text.strip() if lines else ' '.join(text.split())
    return text if len(text) <= longest else text[:longest - 1] + '…'


def json_lines(data):
    for line in data.splitlines():
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            yield value


def first_lines(path):
    with path.open('rb') as file:
        return list(json_lines(file.read(524288)))


def last_lines(path, enough):
    """The newest lines, reading further back until enough(lines) or the whole file is read."""
    size = 65536
    with path.open('rb') as file:
        end = file.seek(0, os.SEEK_END)
        while True:
            file.seek(max(0, end - size))
            lines = list(json_lines(file.read(size)))
            if size >= end or enough(lines):
                return lines
            size *= 4


def modified(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def modified_or_never(path):
    return modified(path) or 0


def recent(paths, now, seconds):
    return [p for p in paths if now - (modified(p) or 0) <= seconds]


# Claude Code

def claude_home():
    return Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')


def claude_path(session):
    return next(iter(sorted((claude_home() / 'projects').glob('*/' + session + '.jsonl'), key=modified_or_never, reverse=True)), None)


def claude_inbox(session):
    """The socket that Claude Code opens for messages to a session, as it notes for itself in sessions/PID.json."""
    found = []
    for path in (claude_home() / 'sessions').glob('*.json'):
        try:
            s = json.loads(path.read_text())
            if s['sessionId'] == session and s.get('messagingSocketPath'):
                os.kill(int(s['pid']), 0)
                info = os.stat(s['messagingSocketPath'])
                if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid():
                    found.append((s.get('startedAt') or 0, s['messagingSocketPath'], s.get('status')))
        except (OSError, ValueError, KeyError, TypeError):  # It closed just now, or belongs to another version.
            continue
    return max(found)[1:] if found else (None, None)


def send_to_claude(session, text, look_for):
    inbox, status = claude_inbox(session)
    if inbox is None:
        raise Refused(NO_INBOX)
    path = claude_path(session)
    before = path.stat().st_size if path else 0
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        try:
            connection.connect(inbox)
        except OSError:
            raise Refused('The session closed before the message was sent.') from None
        connection.sendall((json.dumps(dict(type='user', message=dict(role='user', content=text))) + '\n').encode())
        connection.shutdown(socket.SHUT_WR)

    def look(lines):
        outcome = None
        for line in lines:
            kind, content = line.get('type'), line.get('content')
            if kind == 'system' and isinstance(content, str) and is_held(content, text):
                outcome = 'held'
            elif kind == 'queue-operation' and line.get('operation') == 'enqueue' and same(content, text):
                outcome = 'waiting'
            elif any(e['who'] == 'message' and same(e['text'], text) for e in claude_entries([line])):
                return 'read'
        return outcome
    outcome = proof(lambda: claude_path(session), before, look, look_for)
    if outcome == 'held':
        return outcome, 'That session holds messages until you approve them. Approve it in its terminal within 5 minutes.'
    if outcome == 'waiting':
        return outcome, ('It reads this after you answer the question in its terminal.' if status == 'waiting'
                         else 'It reads this as soon as its current step ends.')
    return (outcome, None) if outcome else ('unknown', 'Nothing in the session shows that it arrived. Look in its terminal.')


def is_held(note, text):
    """Whether Claude Code's note about a held message is about this one. It quotes the beginning between « and »."""
    quoted = re.match(r'Held peer message.*?«(.*?)»', note, re.DOTALL)
    start = ' '.join(quoted[1].rstrip('…').split()) if quoted else ''
    return bool(start) and ' '.join(re.sub('[«»]', '', text).split()).startswith(start)  # It leaves these two out.


NO_INBOX = 'This session has no inbox for messages. Claude Code has one since version 2.1.224, unless it is turned off.'


def claude_sessions(now):
    home = claude_home()
    if not home.is_dir():
        return []
    done = subprocess.run([program('claude'), 'agents', '--json'], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    if done.returncode:
        raise ValueError('"claude agents --json" failed. It needs a recent version of Claude Code')
    live = {s['sessionId']: s for s in json.loads(done.stdout) if s.get('sessionId')}
    transcripts = {p.stem: p for p in (home / 'projects').glob('*/*.jsonl')}
    rows = []
    for session_id, s in live.items():
        path, status = transcripts.get(session_id), s.get('status')
        title, detail, _ = claude_transcript(path) if path else (None, None, False)
        directory, name = s.get('cwd') or '', s.get('name') or ''
        chosen = name and not re.fullmatch(re.escape(Path(directory).name) + r'-[0-9a-z]{2}', name)  # Not one it made up.
        inbox, note = claude_inbox(session_id)[0], None
        waits = status == 'waiting' or s.get('state') == 'blocked'
        if inbox is None:
            note = NO_INBOX
        elif waits:
            note = 'It is waiting for you in its own terminal, and reads a message only after that.'
        if waits:
            detail = 'Waiting for you: ' + (s.get('waitingFor') or 'it has a question')
        rows.append(row('Claude', session_id, name if chosen else title or name, directory, path and modified(path),
                        idle=status != 'busy' and s.get('state') != 'working', detail=detail, waits=waits,
                        takes=inbox and 'soon', takes_note=note))
    for path in recent([p for i, p in transcripts.items() if i not in live], now, CUT_OFF_FOR):
        title, detail, unfinished = claude_transcript(path)
        written = modified(path)
        # A session that has just begun may not be listed yet.
        if title and now - written > JUST_WRITTEN / 6 and (unfinished or now - written <= FINISHED_FOR):
            rows.append(row('Claude', path.stem, title, claude_folder(path), written, 'ended', cut_off=unfinished, detail=detail))
    return rows


def claude_folder(path):
    """Where the session began, which is the only folder that "claude --resume" finds it from."""
    return next((line['cwd'] for line in first_lines(path) if isinstance(line.get('cwd'), str)), None)


def claude_transcript(path):
    """The first request, the latest activity, and whether it stops in the middle of a turn."""
    def message(line):
        m = line.get('message')
        return m if line.get('type') in ('user', 'assistant') and isinstance(m, dict) and not is_claude_note(line) else None

    def text(m):
        content = m.get('content')
        parts = [content] if isinstance(content, str) else [
            p.get('text') for p in content or () if isinstance(p, dict) and p.get('type') == 'text']
        return next((from_peer(p) or p for p in parts if isinstance(p, str) and p.strip()), None)

    def typed(m):
        return m['role'] == 'user' and text(m) and not text(m).lstrip().startswith('<')  # Tags are the program's own notes.

    def relevant(line):
        m = message(line)
        return m and m.get('role') in ('user', 'assistant') and (m['role'] == 'assistant' or text(m) is None or typed(m))

    title = next((text(message(line)) for line in first_lines(path) if relevant(line) and typed(message(line))
                  and not line.get('isMeta')), None)
    lines = [message(line) for line in last_lines(path, lambda found: any(map(relevant, found))) if relevant(line)]
    if not lines:
        return title, None, False
    last, detail = lines[-1], None
    for m in reversed(lines):
        if m['role'] == 'assistant':
            tool = next((p.get('name') for p in m.get('content') or ()
                         if isinstance(p, dict) and p.get('type') == 'tool_use'), None)
            detail = text(m) or tool and 'Using ' + tool
            break
    if last['role'] == 'assistant':
        unfinished = last.get('stop_reason') == 'tool_use'
    else:
        unfinished = not (text(last) or '').startswith('[Request interrupted')
    return title, detail, unfinished


def is_claude_note(line):
    """Whether the program wrote it for itself. It marks a message from outside in the same way, though that is part of the conversation."""
    content = line['message'].get('content')
    return bool(line.get('isMeta')) and not (isinstance(content, str) and from_peer(content))


def from_peer(text):
    """What a message to this session says, without the words that Claude Code puts around it. None if it is no message."""
    if not text.startswith(PEER):
        return None
    return text[len(PEER):].split('\n\nThis came from another Claude session', 1)[0].strip()


def claude_entries(lines):
    entries = []

    def add(line, who, text):
        if isinstance(text, str) and text.strip():
            entries.append(dict(at=line.get('timestamp'), who=who, text=text))
    for line in lines:
        m, extra = line.get('message'), line.get('attachment')
        if line.get('type') == 'attachment' and isinstance(extra, dict) and extra.get('type') == 'queued_command':
            origin = extra.get('origin')
            add(line, 'message' if isinstance(origin, dict) and origin.get('kind') == 'peer' else 'person', extra.get('prompt'))
        if line.get('type') not in ('user', 'assistant') or not isinstance(m, dict) or is_claude_note(line) or line.get('isSidechain'):
            continue
        content = m.get('content')
        for part in [dict(type='text', text=content)] if isinstance(content, str) else content or ():
            if not isinstance(part, dict):
                continue
            text = part.get('text')
            if part.get('type') == 'tool_use':
                add(line, 'tool', tool_text(part.get('name'), part.get('input')))
            elif part.get('type') == 'text' and isinstance(text, str):
                if m.get('role') == 'assistant':
                    add(line, 'agent', text)
                elif from_peer(text):
                    add(line, 'message', from_peer(text))
                elif not text.lstrip().startswith('<'):
                    add(line, 'person', text)
    return entries


def tool_text(name, given):
    """One line for one use of a tool: its name and the part of its input that says most."""
    given = given if isinstance(given, dict) else {}
    about = next((given[k] for k in ('command', 'cmd', 'file_path', 'path', 'pattern', 'url', 'query', 'description') if given.get(k)), '')
    if isinstance(about, list):
        about = ' '.join(map(str, about))
    return str(name) + (': ' + shorten(str(about), 300) if about else '')


# Codex

def codex_home():
    return Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')


def codex_path(session):
    return next(iter((codex_home() / 'sessions').glob('*/*/*/rollout-*' + session + '.jsonl')), None)


def codex_takes(meta, live, interrupted):
    """(when it reads a message, why it takes none)."""
    if not live:
        return None, None
    if meta.get('source') == 'exec':  # Its queue is read only as it closes, and then the answer is cut off.
        return None, 'codex exec works through one request and closes, so a message would not reach it in time.'
    if interrupted:
        return None, 'Its last turn was interrupted. Codex then reads no messages until you type something in its terminal.'
    return 'after_turn', None


def send_to_codex(session, text, look_for):
    path = codex_path(session)
    lock = codex_home() / 'thread-writer-locks' / (session + '.lock')
    if path is None or not (lock.exists() and held(lock)):
        raise Refused('The session is not open any more.')
    meta = codex_meta(first_lines(path)) or {}
    takes, note = codex_takes(meta, True, codex_activity(path)[2])
    if not takes:
        raise Refused(note)
    before, started = path.stat().st_size, time.time()
    try:
        done = subprocess.run([program('codex'), 'queue', '--thread=' + session, '--message=' + text],
                              capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 'unknown', 'codex queue did not answer in time. Look in the session before you send this again.'
    if done.returncode:
        reason = next((line for line in done.stderr.splitlines() if line.lower().startswith('error')), 'it needs a recent version of Codex')
        raise Refused('codex queue failed: ' + shorten(reason))
    outcome = proof(lambda: path, before, lambda lines: 'read' if any(
        same(said, text) and (queued_at(p) or 0) >= started - 0.01 for p, said in codex_user_messages(lines)) else None, look_for)
    return (outcome, None) if outcome else (
        'waiting', 'Codex reads it when its current turn ends. If you interrupt that turn, it waits until you type something there.')


def codex_user_messages(lines):
    """(item, text) for each one that Codex noted when it took it up."""
    for line in lines:
        p = line.get('payload')
        item = p.get('item') if isinstance(p, dict) and p.get('type') == 'item_completed' else None
        if isinstance(item, dict) and item.get('type') == 'UserMessage':
            yield item, ''.join(c['text'] for c in item.get('content') or () if isinstance(c, dict) and isinstance(c.get('text'), str))


def queued_at(item):
    """When a message was put in the queue of Codex, or None if it was typed.

    The ID from "codex queue" is a UUID of version 7, which begins with the time. What is typed gets one of version 4.
    """
    found = re.fullmatch(r'([0-9a-f]{8})-([0-9a-f]{4})-7[0-9a-f-]+', str(item.get('client_id')))
    return int(found[1] + found[2], 16) / 1000 if found else None


def codex_meta(lines):
    return next((r['payload'] for r in lines if r.get('type') == 'session_meta' and isinstance(r.get('payload'), dict)), None)


def codex_entries(lines):
    entries = []
    for line in lines:
        p = line.get('payload')
        for item, text in codex_user_messages([line]):
            said = next((e for e in reversed(entries) if e['who'] == 'person' and same(e['text'], text)), None)
            if said and queued_at(item):
                said['who'] = 'message'
        if line.get('type') != 'response_item' or not isinstance(p, dict):
            continue
        if p.get('type') == 'message' and p.get('role') in ('user', 'assistant'):
            for part in p.get('content') or ():
                text = part.get('text') if isinstance(part, dict) else None
                if isinstance(text, str) and text.strip() and (p['role'] == 'assistant' or not is_codex_note(text)):
                    entries.append(dict(at=line.get('timestamp'), who='agent' if p['role'] == 'assistant' else 'person', text=text))
        elif p.get('type') in ('function_call', 'custom_tool_call', 'local_shell_call'):
            given = p.get('arguments') or p.get('action')
            with contextlib.suppress(ValueError, RecursionError):
                given = json.loads(given) if isinstance(given, str) else given
            entries.append(dict(at=line.get('timestamp'), who='tool', text=tool_text(p.get('name') or 'shell', given)))
    return entries


def is_codex_note(text):
    return text.lstrip().startswith(('<', '# AGENTS.md'))


def codex_sessions(now):
    home = codex_home()
    if not (home / 'sessions').is_dir():
        return []
    locks = {p.stem: p for p in (home / 'thread-writer-locks').glob('[0-9a-f]*.lock')}
    rows = []
    for path in (home / 'sessions').glob('*/*/*/rollout-*.jsonl'):
        session_id, written = path.stem[-36:], modified(path) or 0
        if session_id not in locks and now - written > CUT_OFF_FOR:
            continue
        lines = first_lines(path)
        meta = codex_meta(lines)
        if meta is None or isinstance(meta.get('source'), dict):  # An agent that another session started.
            continue
        detail, working, interrupted = codex_activity(path)
        # Codex holds a lock while a session is open. A lock left behind by a killed one is free.
        # Recent writing is proof enough, and avoids touching a lock that Codex may be taking right now.
        locked = session_id in locks
        if now - written <= JUST_WRITTEN and working:
            live = True
        else:
            live = locked = locked and held(locks[session_id])
        takes, note = codex_takes(meta, locked, interrupted)
        if live or now - written <= (CUT_OFF_FOR if working else FINISHED_FOR):
            rows.append(row('Codex', session_id, codex_title(lines), meta.get('cwd'), written, 'alive' if live else 'ended',
                            idle=live and not working, cut_off=working and not live, detail=detail, takes=takes, takes_note=note))
    return rows


def held(lock):
    try:
        with lock.open() as file:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def codex_title(lines):
    for line in lines:
        p = line.get('payload')
        if line.get('type') == 'response_item' and isinstance(p, dict) and p.get('role') == 'user':
            for part in p.get('content') or ():
                text = part.get('text') if isinstance(part, dict) else None
                if text and not is_codex_note(text):
                    return text
    return None


def codex_activity(path):
    """The latest activity, whether a turn is under way, and whether the last one was interrupted."""
    turn = {'task_started': True, 'task_complete': False, 'turn_aborted': False}

    def kind(line):
        p = line.get('payload')
        return p.get('type') if isinstance(p, dict) else None

    lines = last_lines(path, lambda found: any(kind(line) in turn for line in found))
    last = next((kind(line) for line in reversed(lines) if kind(line) in turn), None)
    working, interrupted = turn.get(last, False), last == 'turn_aborted'
    for line in reversed(lines):
        p = line.get('payload')
        if line.get('type') != 'response_item' or not isinstance(p, dict):
            continue
        if p.get('type') == 'function_call':
            return 'Using ' + str(p.get('name')), working, interrupted
        if p.get('type') == 'message' and p.get('role') == 'assistant':
            return next((c['text'] for c in p.get('content') or () if isinstance(c, dict) and c.get('text')), None), working, interrupted
    return None, working, interrupted


if __name__ == '__main__':
    main()
