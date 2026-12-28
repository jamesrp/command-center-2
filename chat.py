"""The main chat: ask anything, and get work started, on top of the same state as the dashboard."""
import os
import secrets
from pathlib import Path
import chat_agents
from chat_sessions import Sessions
from chat_state import EVERYTHING, ChatState
from chat_tools import INSTRUCTIONS, Tools
from web import HttpError, json_response

MAIN = 'main'
TOOLS_PATH = '/api/chat/tools'
SETTINGS = dict(provider=str, command=list, model=str, cwd=str, args=list, allow=list, warm=bool, max_live=int)


def read_settings(app):
    """This feature's section of the configuration, checked. provider is None until the person names one."""
    given = app.settings('chat')
    unknown = sorted(set(given) - set(SETTINGS))
    if unknown:
        raise ValueError('chat: unknown ' + ', '.join(unknown))
    for name, value in given.items():
        if type(value) is not SETTINGS[name] or (type(value) is list and not all(isinstance(v, str) for v in value)):
            raise ValueError('chat.' + name + ' has the wrong type')
    provider = given.get('provider')
    if provider is None and given:
        raise ValueError('chat.provider is required: ' + ' or '.join(chat_agents.PROVIDERS))
    if provider is not None and provider not in chat_agents.PROVIDERS:
        raise ValueError('chat.provider must be ' + ' or '.join(chat_agents.PROVIDERS))
    if given.get('command') == [] or given.get('max_live', 1) < 1:
        raise ValueError('chat.command and chat.max_live must not be empty')
    if provider == 'codex' and 'allow' in given:
        raise ValueError('chat.allow is only for claude. Codex runs in its read-only sandbox')
    base = app.config.path.parent if app.config else Path.cwd()
    try:
        cwd = (base / Path(given.get('cwd', '.')).expanduser()).resolve()
    except RuntimeError as error:
        raise ValueError('chat.cwd: ' + str(error)) from error
    if not cwd.is_dir():
        raise ValueError('chat.cwd is not a directory: ' + str(cwd))
    return dict(given, provider=provider, cwd=cwd)


class Chat:
    def __init__(self, app):
        self.app, self.settings = app, read_settings(app)
        self.state, self.token, self.address = ChatState(app), secrets.token_urlsafe(32), None
        self.tools = Tools(self.state, self.token)
        self.sessions = Sessions(app, self.state, self.settings['provider'], self.options,
                                 warm=self.settings.get('warm', True), max_live=self.settings.get('max_live', 4))

    def options(self):
        s = self.settings
        return dict(command=s.get('command') or chat_agents.command_for(s['provider']), cwd=s['cwd'], model=s.get('model'),
                    args=s.get('args', []), allow=s.get('allow', []),
                    instructions=INSTRUCTIONS, tools_url=self.address + TOOLS_PATH,
                    env={**os.environ, chat_agents.TOKEN_VARIABLE: self.token})

    def _learn_address(self, request):
        # The server has already checked that this header names itself, and only it knows the port.
        self.address = 'http://' + request.headers['Host']

    def _need_provider(self):
        if self.settings['provider'] is None:
            raise HttpError(409, 'The chat has no provider yet. See docs/CHAT.md.')

    def summary(self, request):
        """Everything around the conversation."""
        self._learn_address(request)
        state, proposals = self.state, self.state.proposals()
        return json_response(dict(
            provider=self.settings['provider'], person=state.person(), chats=self.sessions.list(),
            directions=state.directions(), everything=EVERYTHING,
            projects=[dict(id=p) for p in self.app.projects],
            proposals=[p for p in proposals if p['status'] in ('waiting', 'approved')]
            + [p for p in proposals if p['status'] in ('done', 'failed')][-5:],
            link_hosts=sorted(self.app.config.hosts) if self.app.config else [],
            workers=getattr(self.app, 'runs', None) is not None))

    def read(self, request):
        self._learn_address(request)
        chat = request.params['chat']
        if self.settings['provider']:
            self.sessions.prepare(chat)
        return json_response(self.sessions.view(chat))

    def send(self, request):
        self._need_provider()
        self._learn_address(request)
        body = request.json()
        return json_response(self.sessions.send(request.params['chat'], body.get('id'), body.get('text')))

    def retry(self, request):
        self._need_provider()
        self._learn_address(request)
        self.sessions.retry(request.params['chat'], request.json().get('id'))
        return json_response(dict(ok=True))

    def stop(self, request):
        self.sessions.stop(request.params['chat'], request.json().get('turn'))
        return json_response(dict(ok=True))

    def direction(self, request):
        body = request.json()
        changes = {k: body[k] for k in ('aim', 'guardrails', 'start_runs') if k in body}
        return json_response(self.state.set_direction(body.get('project'), changes, body.get('seen')))

    def answer(self, request):
        return json_response(self.state.answer(request.params['proposal'], request.json().get('answer')))

    @staticmethod
    def no_stream(request):
        raise HttpError(405, 'Only POST is supported')


def register(app):
    chat = app.chat = Chat(app)
    if app.runs is not None:
        app.runs.not_outside.append(chat.sessions.own)
    app.page('/chat', 'chat.html', title='Chat')
    get, post = app.router.get, app.router.post
    get('/api/chat', chat.summary)
    get(TOOLS_PATH, chat.no_stream)
    post(TOOLS_PATH, chat.tools.handle)
    post('/api/chat/directions', chat.direction)
    post('/api/chat/proposals/{proposal}', chat.answer)
    get('/api/chat/chats/{chat}', chat.read)
    post('/api/chat/chats/{chat}/messages', chat.send)
    post('/api/chat/chats/{chat}/retry', chat.retry)
    post('/api/chat/chats/{chat}/stop', chat.stop)
    app.on_close.append(chat.sessions.close)
    return chat
