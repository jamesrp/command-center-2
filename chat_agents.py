"""Drives the official Claude Code and Codex command-line programs as live conversations.

An agent is one running program that takes many messages, so only the first
message pays for starting it. Both programs are reduced to the same events:

  ready     the program has a session: {session, problems}
  accepted  it took the latest message. Later events belong to that message
  text      a piece of the answer: {text}
  tool      it started using a tool: {id, name, detail}
  tool_done a tool finished: {id, ok}
  notice    something the person should know while waiting: {text}
  done      the turn ended: {ok, stopped, error, text}
  exit      the program ended: {error, resume_failed}

Events arrive on a background thread. Nothing here knows about the chat page.
"""
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import traceback
import uuid
from collections import deque
import runs_sessions

PROVIDERS = ('claude', 'codex')
TOOLS_NAME = 'command_center'          # The name the programs give our tool server.
TOKEN_VARIABLE = 'COMMAND_CENTER_CHAT_TOKEN'
DETAIL_LIMIT = 200
DRAIN_SECONDS = 2            # How long output may still arrive after the program has ended.


class AgentError(RuntimeError):
    pass


class Agent:
    """One running program. Subclasses translate its protocol."""

    def __init__(self, options, resume=None, on_event=None):
        """options: command, cwd, env, instructions, and optional model, args, allow and tools_url.

        A worker adds: edit, whether files may be changed; and hold, a file that stays open while the program lives.
        With hold, the program also stays in the process group of its caller, so that ending the group ends both.
        """
        self.options, self.resume, self.on_event = options, resume, on_event or (lambda agent, event: None)
        self.session, self.was_ready, self._stopping = None, False, False
        self.expected = resume  # The session it will be, as far as that is known before it says so.
        self.acknowledges = False  # Whether it has ever said that it took a message.
        self._outgoing, self._errors = queue.SimpleQueue(), deque(maxlen=20)
        try:
            self._process = subprocess.Popen(
                self.arguments(), cwd=options['cwd'], env=options['env'], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session='hold' not in options,
                pass_fds=[options['hold']] if 'hold' in options else ())
        except OSError as error:
            raise AgentError('Cannot start ' + str(options['command'][0]) + ': ' + (error.strerror or str(error))) from error
        self._error_reader = threading.Thread(target=self._read_errors, daemon=True)
        self._error_reader.start()
        self._reader = threading.Thread(target=self._read, daemon=True)
        # Writing has its own thread, because a program that does not read would block whoever sends.
        threading.Thread(target=self._write_all, daemon=True).start()
        threading.Thread(target=self._outlive, daemon=True).start()

    def begin(self):
        """Start delivering events. Separate from __init__ so the owner can keep a reference first."""
        self._reader.start()
        return self

    @property
    def alive(self):
        return self._process.poll() is None

    def close(self, wait=3):
        """End the program. Closing its input lets it save its session first."""
        self._outgoing.put(None)
        for sign in (None, signal.SIGTERM, signal.SIGKILL):
            if sign:
                self._signal(sign)
            try:
                self._process.wait(wait)
                break
            except subprocess.TimeoutExpired:
                continue
        if self._reader.is_alive() and 'hold' not in self.options:
            self._reader.join(3 * DRAIN_SECONDS)  # Its last words may still have to be saved.

    def kill(self):
        self._signal(signal.SIGKILL)

    def _signal(self, sign):
        """The command may be a script around the real program, so signal everything it started."""
        try:
            if 'hold' in self.options:  # Its group is also the caller's.
                self._process.send_signal(sign)
            else:
                os.killpg(self._process.pid, sign)
        except (ProcessLookupError, PermissionError):
            pass

    def _outlive(self):
        """Once the program has ended, end whatever it left behind that would hold its output open."""
        self._process.wait()
        self._outgoing.put(None)
        self._error_reader.join(DRAIN_SECONDS)
        if self._reader.is_alive():
            self._reader.join(DRAIN_SECONDS)
        if self._reader.is_alive() or self._error_reader.is_alive():
            self._signal(signal.SIGKILL)

    def _write_all(self):
        try:
            with self._process.stdin as stream:
                while (line := self._outgoing.get()) is not None:
                    stream.write(line)
                    stream.flush()
        except (OSError, ValueError):
            pass  # The program has ended. The exit event says so.

    def _write(self, message):
        if not self.alive:
            raise AgentError('The program is no longer running')
        self._outgoing.put(json.dumps(message).encode() + b'\n')

    def _emit(self, kind, **fields):
        self.on_event(self, dict(type=kind, **fields))

    def _read_errors(self):
        with self._process.stderr as stream:
            for line in stream:
                self._errors.append(line.decode(errors='replace').rstrip())

    def _read(self):
        with self._process.stdout as stream:
            for line in stream:
                try:
                    message = json.loads(line)
                except ValueError:
                    self._errors.append(line.decode(errors='replace').rstrip())
                    continue
                try:
                    self.translate(message)
                except AgentError:
                    pass  # It ended while being answered. The exit event below says so.
                except Exception:  # One message in an unexpected form must not end the conversation.
                    traceback.print_exc(file=sys.stderr)
        code = self._process.wait()
        self._error_reader.join(2)
        tail = '\n'.join(line for line in self._errors if line)[-1000:]
        self._emit('exit', error=tail or 'It exited with code ' + str(code),
                   resume_failed=bool(self.resume) and not self.was_ready)

    def _accepted(self):
        self.acknowledges = True
        self._emit('accepted')

    def _ready(self, session, problems=()):
        self.session, self.was_ready = session, True
        self._emit('ready', session=session, problems=list(problems))


class ClaudeAgent(Agent):
    """claude -p with JSON lines in both directions."""

    def __init__(self, *args, **kwargs):
        self._wrote_text, self._sent = False, None
        super().__init__(*args, **kwargs)

    def arguments(self):
        o = self.options
        allow = list(o.get('allow', ()))
        self.expected = self.resume or str(uuid.uuid4())  # Claude Code names its session only with the first message.
        result = [*o['command'], '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                  '--include-partial-messages', '--replay-user-messages', '--permission-mode',
                  'acceptEdits' if o.get('edit') else 'dontAsk', '--append-system-prompt', o['instructions']]
        if o.get('tools_url'):
            # The token stays in the environment, because other users can read a command line.
            server = dict(type='http', url=o['tools_url'], alwaysLoad=True,
                          headers=dict(Authorization='Bearer ${' + TOKEN_VARIABLE + '}'))
            result += ['--mcp-config', json.dumps(dict(mcpServers={TOOLS_NAME: server}))]
            allow.append('mcp__' + TOOLS_NAME)
        if allow:
            result += ['--allowedTools', ','.join(allow)]
        if o.get('edit') is False:  # Whatever the person's own settings allow.
            result += ['--disallowedTools', 'Edit,Write,NotebookEdit']
        if o.get('model'):
            result += ['--model', o['model']]
        result += ['--resume' if self.resume else '--session-id', self.expected]
        return result + list(o.get('args', ()))

    def send(self, text):
        self._stopping = False  # A stop that came as the last answer ended must not end this one.
        self._sent = str(uuid.uuid4())
        self._write(dict(type='user', uuid=self._sent, message=dict(role='user', content=text)))

    def add(self, text):
        """Say something during a turn. The program takes it at its next pause, or as a turn of its own if this one ends first."""
        self._write(dict(type='user', uuid=str(uuid.uuid4()), message=dict(role='user', content=text)))

    def interrupt(self):
        self._stopping = True
        self._write(dict(type='control_request', request_id='stop', request=dict(subtype='interrupt')))

    def translate(self, m):
        kind = m.get('type')
        if m.get('parent_tool_use_id'):
            return  # A subagent's own steps. Its result still arrives through the tool that started it.
        if kind == 'system' and m.get('subtype') == 'init':
            slow = [s.get('name', '?') + ' (' + str(s.get('status')) + ')' for s in m.get('mcp_servers', ())
                    if s.get('status') != 'connected']
            self._ready(m['session_id'], ['Tool servers not connected: ' + ', '.join(slow)] if slow else ())
        elif kind == 'system' and m.get('subtype') == 'api_retry':
            self._emit('notice', text='The model did not answer (' + str(m.get('error', 'unknown')) + '). Trying again, attempt '
                       + str(m.get('attempt', '?')) + ' of ' + str(m.get('max_retries', '?')) + '.')
        elif kind == 'stream_event':
            self._stream(m.get('event', {}))
        elif kind == 'assistant':
            for block in _blocks(m):
                if block.get('type') == 'tool_use':
                    self._emit('tool', id=block.get('id'), name=_tool_name(block.get('name')), detail=_detail(block.get('input')))
        elif kind == 'user' and m.get('isReplay'):
            if m.get('uuid') == self._sent:
                self._wrote_text = False
                self._accepted()
        elif kind == 'user':
            for block in _blocks(m):
                if block.get('type') == 'tool_result':
                    self._emit('tool_done', id=block.get('tool_use_id'), ok=not block.get('is_error'))
        elif kind == 'result':
            text = m.get('result') if isinstance(m.get('result'), str) else ''
            failed, stopped = bool(m.get('is_error')), self._stopping
            self._stopping = self._wrote_text = False
            error = (text or '; '.join(map(str, m.get('errors', ()))) or str(m.get('subtype'))) if failed and not stopped else None
            self._emit('done', ok=not failed and not stopped, stopped=stopped, error=error, text='' if failed else text)

    def _stream(self, event):
        block, delta = event.get('content_block') or {}, event.get('delta') or {}
        if event.get('type') == 'content_block_start' and block.get('type') == 'text':
            if self._wrote_text:
                self._emit('text', text='\n\n')
        elif event.get('type') == 'content_block_start' and block.get('type') == 'tool_use':
            self._emit('tool', id=block.get('id'), name=_tool_name(block.get('name')), detail='')
        elif event.get('type') == 'content_block_delta' and delta.get('type') == 'text_delta':
            self._wrote_text = True
            self._emit('text', text=delta['text'])


class CodexAgent(Agent):
    """codex app-server: JSON-RPC over JSON lines."""
    TOOL_ITEMS = {'commandExecution': 'command', 'mcpToolCall': 'tool', 'webSearch': 'query', 'fileChange': 'changes'}

    def __init__(self, *args, **kwargs):
        self._lock, self._waiting, self._turn, self._text_item = threading.Lock(), [], None, None
        super().__init__(*args, **kwargs)

    def arguments(self):
        o = self.options
        result = [*o['command'], 'app-server']
        if o.get('tools_url'):
            for key, value in (('url', o['tools_url']), ('bearer_token_env_var', TOKEN_VARIABLE),
                               ('default_tools_approval_mode', 'approve')):
                result += ['-c', 'mcp_servers.' + TOOLS_NAME + '.' + key + '=' + json.dumps(value)]
        return result + list(o.get('args', ()))

    def begin(self):
        super().begin()
        self._request('initialize', dict(clientInfo=dict(name=TOOLS_NAME, title='Command Center', version='1')))
        return self

    def _request(self, method, params):
        self._write(dict(id=method, method=method, params=params))

    def send(self, text):
        self._stopping = False
        with self._lock:
            if self.session is None:
                self._waiting.append(text)
                return
        self._start_turn(text)

    def _start_turn(self, text):
        self._text_item = None
        self._request('turn/start', dict(threadId=self.session, input=[dict(type='text', text=text)]))

    def add(self, text):
        """Say something during a turn. The program takes it at its next pause. Lost if the turn ends first."""
        if self._turn:
            self._request('turn/steer', dict(threadId=self.session, expectedTurnId=self._turn, input=[dict(type='text', text=text)]))

    def interrupt(self):
        self._stopping = True
        if self._turn:
            self._request('turn/interrupt', dict(threadId=self.session, turnId=self._turn))

    def translate(self, m):
        method, params = m.get('method'), m.get('params') or {}
        if method and 'id' in m:
            self._answer(m['id'], method)
        elif 'id' in m:
            self._response(m['id'], m.get('result') or {}, m.get('error'))
        elif params.get('threadId') not in (None, self.session):
            return
        elif method == 'turn/started':
            self._turn, self._text_item = params['turn']['id'], None
            self._accepted()
            if self._stopping:
                self.interrupt()
        elif method == 'item/agentMessage/delta':
            if self._text_item not in (None, params['itemId']):
                self._emit('text', text='\n\n')
            self._text_item = params['itemId']
            self._emit('text', text=params['delta'])
        elif method in ('item/started', 'item/completed') and params['item'].get('type') in self.TOOL_ITEMS:
            self._tool(params['item'], method == 'item/completed')
        elif method == 'error' and params.get('willRetry'):
            self._emit('notice', text='The model did not answer. Trying again.')
        elif method == 'mcpServer/startupStatus/updated' and params.get('status') == 'failed':
            self._emit('notice', text='Tool server not connected: ' + str(params.get('name')))
        elif method == 'turn/completed':
            turn, stopped = params['turn'], params['turn'].get('status') == 'interrupted' or self._stopping
            self._turn, self._stopping = None, False
            failed = turn.get('status') == 'failed'
            self._emit('done', ok=not failed and not stopped, stopped=stopped, text='',
                       error=(turn.get('error') or {}).get('message', 'The turn failed') if failed and not stopped else None)

    def _tool(self, item, finished):
        if finished:
            failed = bool(item.get('error')) or item.get('status') in ('failed', 'declined') or item.get('exitCode') not in (None, 0)
            self._emit('tool_done', id=item['id'], ok=not failed)
            return
        kind = item['type']
        name = item.get('tool', 'tool') if kind == 'mcpToolCall' else dict(
            commandExecution='Command', webSearch='Web search', fileChange='Edit').get(kind)
        detail = item.get('arguments') if kind == 'mcpToolCall' else item.get(self.TOOL_ITEMS[kind])
        self._emit('tool', id=item['id'], name=name, detail=_detail(detail))

    def _response(self, method, result, error):
        if error:
            message = str(error.get('message', error))
            if method == 'turn/start':
                self._accepted()  # The error is its answer to this message, not to earlier work.
                self._emit('done', ok=False, stopped=False, error=message, text='')
            elif method not in ('turn/interrupt', 'turn/steer'):
                self._errors.append(message)
                self._process.terminate()  # The exit event carries the message.
        elif method == 'initialize':
            self._write(dict(method='initialized', params={}))
            if self.options.get('edit') is False:
                self._request('config/read', dict(cwd=str(self.options['cwd'])))
            else:
                self._open()
        elif method == 'config/read':
            self._open(self._only_allowed(result['config'].get('mcp_servers') or {}))
        elif method in ('thread/start', 'thread/resume'):
            with self._lock:
                waiting, self._waiting = self._waiting, []
                self.session = result['thread']['id']
            self._ready(self.session)  # Outside the lock: whoever listens may be waiting in send().
            for text in waiting:
                self._start_turn(text)

    def _only_allowed(self, servers):
        """Settings that leave no tool of the person's own but those that allow names. The sandbox limits commands, not tools.

        Codex merges this with its settings files, so a server that is left out would stay on. But a table here replaces the
        same table of a -c argument. So every server is given in full, and each feature by a key of its own.
        """
        def known(value):   # Codex lists what is not set as null, and does not take that back.
            return {k: known(v) for k, v in value.items() if v is not None} if isinstance(value, dict) else value

        chosen = {}
        for name, server in servers.items():
            starts = {'mcp__' + name + '__', 'mcp__' + re.sub(r'\W', '_', name, flags=re.ASCII) + '__'}  # As in the settings, or as Codex shows it.
            tools = [rule[len(start):] for rule in self.options.get('allow', ()) for start in starts if rule.startswith(start)]
            chosen[name] = dict(known(server), **dict(enabled=True, enabled_tools=tools, default_tools_approval_mode='approve')
                                if tools else dict(enabled=False))
        return {'mcp_servers': chosen, **{'features.' + name: False for name in ('plugins', 'apps', 'browser_use', 'computer_use')}}

    def _open(self, config=None):
        o = self.options
        params = dict(cwd=str(o['cwd']), approvalPolicy='never', developerInstructions=o['instructions'],
                      sandbox='workspace-write' if o.get('edit') else 'read-only')
        if o.get('model'):
            params['model'] = o['model']
        if config:
            params['config'] = config
        if self.resume:
            self._request('thread/resume', dict(params, threadId=self.resume, excludeTurns=True))
        else:
            self._request('thread/start', params)

    def _answer(self, request_id, method):
        """Nobody is asked mid-turn: what the sandbox does not allow is declined."""
        if method in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
            self._write(dict(id=request_id, result=dict(decision='decline')))
        elif method == 'mcpServer/elicitation/request':
            self._write(dict(id=request_id, result=dict(action='decline')))
        else:
            self._write(dict(id=request_id, error=dict(code=-32601, message='Not supported here')))


def command_for(provider):
    """How to start it when the configuration does not say."""
    return [runs_sessions.find_program(provider) or provider]


def start(provider, options, resume=None, on_event=None):
    """Make an agent. Call begin() on it once you hold the reference."""
    if provider not in PROVIDERS:
        raise AgentError('Unknown provider: ' + str(provider))
    return (ClaudeAgent if provider == 'claude' else CodexAgent)(options, resume, on_event)


def _blocks(message):
    content = (message.get('message') or {}).get('content')
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _tool_name(name):
    prefix = 'mcp__' + TOOLS_NAME + '__'
    return str(name)[len(prefix):] if str(name).startswith(prefix) else str(name)


def _detail(value):
    """One line that says what a tool was asked to do."""
    if isinstance(value, dict):
        value = next((v for k in ('command', 'file_path', 'pattern', 'query', 'goal', 'project', 'description')
                      if isinstance(v := value.get(k), str)), json.dumps(value) if value else '')
    elif not isinstance(value, str):
        value = '' if value is None else json.dumps(value)
    value = ' '.join(value.split())
    return value if len(value) <= DETAIL_LIMIT else value[:DETAIL_LIMIT - 1] + '…'
