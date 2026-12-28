"""Keeps each conversation's program running and turns its events into saved replies.

A message is saved before anything is sent. A reply is saved when its turn
ends. Until then its text lives here and goes to the pages piece by piece.
"""
import threading
import time
import uuid
import chat_agents
import contracts
from chat_agents import AgentError
from chat_state import sealed
from clock import format_time
from store import StoreError
from web import HttpError

STOP_SECONDS = 5             # How long a stopped turn may take to end before its program is killed.
PIECE_SECONDS = 0.04         # Text that arrives faster than this is sent to the pages together.
HISTORY_LIMIT = 16000        # Characters of earlier conversation given to a program that has lost its own.
MAX_TEXT = 100000


def width(text):
    """Length as a browser counts it, so positions match when the text has emoji."""
    return len(text.encode('utf-16-le', 'surrogatepass')) // 2


def _place(messages, reply):
    """Put a reply after what it answers, before messages that were sent while it was being written."""
    answered = [i for i, m in enumerate(messages) if {m['id'], *m.get('reply_to', ())} & set(reply['reply_to'])]
    messages.insert(answered[-1] + 1 if answered else len(messages), reply)


class Turn:
    def __init__(self, reply_to):
        self.id, self.reply_to = uuid.uuid4().hex, reply_to
        self.text, self.sent, self.tools, self.notice = '', 0, [], None
        self.asked = time.monotonic()
        self.stopping = self.sent_to_program = self.accepted = False
        self.restarts = 0
        self.ready_ms = self.first_ms = None
        self.warm = False

    def elapsed(self):
        return round((time.monotonic() - self.asked) * 1000)

    def view(self):
        return dict(id=self.id, reply_to=self.reply_to, text=self.text, tools=[dict(t) for t in self.tools], notice=self.notice,
                    elapsed_ms=self.elapsed(), stopping=self.stopping)


class Conversation:
    def __init__(self, chat):
        self.chat, self.lock = chat, threading.RLock()
        self.agent, self.turn, self.waiting = None, None, []
        self.report = None           # What the program says by itself, about work it left in the background.
        self.text = None             # The person's words in this turn, in case the program never received them.
        self.state_digest = None
        self.used = time.monotonic()
        self.piece_timer = None
        self.unsaved = []


class Sessions:
    def __init__(self, app, state, provider, options, warm=True, max_live=4):
        """options(): what a new program needs. Called each time, because the server's address is learned late."""
        self.app, self.state, self.provider, self.options = app, state, provider, options
        self.warm, self.max_live = warm, max_live
        self._lock, self._conversations = threading.Lock(), {}
        self._spare, self._closed = None, False
        self._saved, self._saved_until = set(), 0

    # What pages ask for

    def view(self, chat):
        """The whole conversation. Read the live part first: a reply that finishes in between then shows up twice, never not at all."""
        conversation = self._conversation(chat, create=False)
        turn, report, waiting, unsaved = None, None, [], []
        if conversation:
            with conversation.lock:
                turn = conversation.turn and conversation.turn.view()
                report = conversation.report and conversation.report.view()
                waiting, unsaved = [m['id'] for m in conversation.waiting], list(conversation.unsaved)
        events = self.app.store.events(stream='chat:' + chat)
        messages, answered = [], {}
        for e in events:
            if e['kind'] == 'chat.message':
                messages.append(dict(id=e['payload']['id'], role='person', text=e['payload']['text'], at=e['at']))
            elif e['kind'] == 'chat.reply':
                _place(messages, dict(e['payload'], role='assistant', at=e['at']))
        for u in unsaved:
            _place(messages, u)
        for m in messages:
            answered.update({i: m['status'] for i in m.get('reply_to', ())})
        saved = {m['id'] for m in messages}
        turn, report = (None if t and t['id'] in saved else t for t in (turn, report))
        for m in messages:
            if m['role'] == 'person':
                m['status'] = ('running' if turn and m['id'] in turn['reply_to'] else 'waiting' if m['id'] in waiting
                               else 'answered' if answered.get(m['id']) in ('done', 'stopped') else 'unanswered')
        return dict(id=chat, messages=messages, turn=turn, report=report)

    def list(self):
        with self._lock:
            running = {c.chat for c in self._conversations.values() if c.turn or c.report}
        chats = [dict(id=e['stream'][5:], title=e['payload']['title'], at=e['at'], running=e['stream'][5:] in running)
                 for e in self.app.store.events(kind='chat.created')]
        return chats[::-1]

    def send(self, chat, message_id, text):
        contracts.identifier(chat, 'chat')
        contracts.identifier(message_id, 'id')
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise HttpError(400, 'Write a message of at most ' + str(MAX_TEXT) + ' characters')
        stream = 'chat:' + chat
        with self.app.store.transaction() as tx:
            if not tx.events(stream=stream, kind='chat.created'):
                title = ' '.join(text.split())
                tx.append(self.state.event('chat.created', stream, dict(title=title if len(title) <= 60 else title[:59] + '…'), key=chat))
            _, new = tx.append(self.state.event('chat.message', stream, dict(id=message_id, text=text), key=message_id))
        if new:
            self.app.live.publish('chat', dict(type='message', chat=chat, id=message_id))
            self._queue(chat, [dict(id=message_id, text=text)])
        return dict(saved=True, new=new)

    def retry(self, chat, message_id):
        """Send a saved message that never got an answer. Only on the person's request: work may already have happened."""
        with self._conversation(chat).lock:  # Pressing twice must not send twice.
            message = next((m for m in self.view(chat)['messages'] if m['id'] == message_id and m['role'] == 'person'), None)
            if message is None:
                raise HttpError(404, 'That message does not exist')
            if message['status'] != 'unanswered':
                raise HttpError(409, 'This message is already ' + message['status'])
            self._queue(chat, [dict(id=message_id, text=message['text'])])

    def stop(self, chat, turn_id):
        conversation = self._conversation(chat, create=False)
        if not conversation:
            raise HttpError(409, 'Nothing is running')
        with conversation.lock:
            turn = next((t for t in (conversation.turn, conversation.report) if t and t.id == turn_id), None)
            agent = conversation.agent
            if turn is None:
                raise HttpError(409, 'That answer has already ended')
            turn.stopping = True
            if agent is None:
                return  # Still starting. The turn ends as soon as the program is there.
            try:
                agent.interrupt()
            except AgentError:
                return  # It has ended by itself, and its last event is on the way.

        def give_up():
            with conversation.lock:
                stuck = turn in (conversation.turn, conversation.report) and conversation.agent is agent
            if stuck:
                agent.kill()
        timer = threading.Timer(STOP_SECONDS, give_up)
        timer.daemon = True
        timer.start()

    def prepare(self, chat):
        """Have programs running before they are needed. Starting one uses no model time."""
        if self.warm:
            threading.Thread(target=self._prepare, args=(chat,), daemon=True).start()

    def own(self):
        """The Claude Code or Codex sessions behind this chat, now and earlier, so that nobody takes them for the person's own."""
        with self._lock:
            for e in self.app.store.events(kind='chat.session', after=self._saved_until):
                self._saved.add(e['payload']['session'])
                self._saved_until = e['seq']
            agents = [c.agent for c in self._conversations.values()] + [self._spare]
            for a in filter(None, agents):  # Kept, because a program that has just ended is still listed for a while.
                self._saved.update(filter(None, (a.session, a.expected)))
            return set(self._saved)

    def close(self):
        with self._lock:
            self._closed = True
            agents = [c.agent for c in self._conversations.values()] + [self._spare]
            self._spare = None
        closers = [threading.Thread(target=a.close) for a in agents if a]
        for c in closers:
            c.start()
        for c in closers:
            c.join()

    # Programs

    def _conversation(self, chat, create=True):
        with self._lock:
            if create and chat not in self._conversations:
                self._conversations[chat] = Conversation(chat)
            return self._conversations.get(chat)

    def _saved_session(self, chat):
        events = self.app.store.events(stream='chat:' + chat, kind='chat.session')
        last = events[-1]['payload'] if events else {}
        return last.get('session') if last.get('provider') == self.provider else None

    def _prepare(self, chat):
        try:
            conversation = self._conversation(chat)
            session = self._saved_session(chat)
            with conversation.lock:
                if session and conversation.agent is None and conversation.turn is None:
                    self._attach(conversation, session)
            self._refill()
        except (AgentError, StoreError):
            pass  # Sending a message runs into the same problem and reports it.

    def _refill(self):
        """Keep one program without a conversation, so a new chat starts at once."""
        with self._lock:
            if not self.warm or self._closed or (self._spare and self._spare.alive):
                return
            self._spare = chat_agents.start(self.provider, self.options()).begin()

    def _attach(self, conversation, session=None):
        """Give the conversation a running program. Returns True if one was already waiting. Hold its lock."""
        spare = None
        with self._lock:
            if self._closed:
                raise AgentError('The command center is closing')
            if not session and self._spare and self._spare.alive:
                spare, self._spare = self._spare, None
        on_event = lambda agent, event: self._event(conversation, agent, event)
        if spare:
            spare.on_event = on_event
            conversation.agent = spare
        else:
            conversation.agent = chat_agents.start(self.provider, self.options(), session, on_event)
            conversation.agent.begin()
            if self._closed:  # close() may have looked for programs just before this one started.
                conversation.agent.kill()
                raise AgentError('The command center is closing')
        conversation.state_digest, conversation.used = None, time.monotonic()
        self._trim(conversation)
        return bool(spare)

    def _trim(self, keep=None):
        """End the programs of the conversations used longest ago. They resume from their saved session."""
        with self._lock:
            running = [c for c in self._conversations.values() if c.agent]
            idle = sorted((c for c in running if c is not keep and not c.turn and not c.report), key=lambda c: c.used)
            extra = idle[:max(0, len(running) - self.max_live)]
        for c in extra:
            if c.lock.acquire(blocking=False):  # Busy means it is in use after all.
                try:
                    if c.agent and not c.turn and not c.report:
                        threading.Thread(target=c.agent.close, daemon=True).start()
                        c.agent = None
                finally:
                    c.lock.release()

    # Turns

    def _queue(self, chat, messages):
        conversation = self._conversation(chat)
        with conversation.lock:
            conversation.waiting += messages
            if conversation.turn is None:
                self._begin(conversation)

    def _begin(self, conversation):
        """Start a turn with everything that is waiting. Hold the conversation's lock."""
        messages, conversation.waiting = conversation.waiting, []
        turn = conversation.turn = Turn([m['id'] for m in messages])
        conversation.used = time.monotonic()
        self._publish_turn(conversation, turn)
        threading.Thread(target=self._run, args=(conversation, turn, '\n\n'.join(m['text'] for m in messages)), daemon=True).start()

    def _run(self, conversation, turn, text, fresh=False):
        try:
            session = None if fresh else self._saved_session(conversation.chat)
            with conversation.lock:
                if conversation.turn is not turn:
                    return
                if conversation.agent is not None and conversation.agent.alive:
                    turn.warm, continuing = True, True
                else:
                    if conversation.report:  # Its program has died, but has not said so yet.
                        self._finish(conversation, conversation.report, error='The program ended before this was finished')
                    turn.warm, continuing = self._attach(conversation, session), bool(session)
                if turn.stopping:
                    self._finish(conversation, turn, stopped=True)
                    return
                conversation.text = text
                conversation.agent.send(self._compose(conversation, turn, text, continuing))
                turn.sent_to_program = True
        except (AgentError, StoreError) as error:
            with conversation.lock:
                if conversation.turn is turn:
                    self._finish(conversation, turn, error=str(error))
        self._refill_quietly()

    def _refill_quietly(self):
        try:
            self._refill()
        except AgentError:
            pass

    def _compose(self, conversation, turn, text, continuing):
        parts = []
        if not continuing:
            history = self._history(conversation.chat, turn)
            if history:
                parts.append('<earlier-conversation>\n' + sealed(history) + '\n</earlier-conversation>')
        state, digest = self.state.snapshot()
        if digest != conversation.state_digest:
            parts.append('<command-center-state as-of="' + format_time(self.app.clock.now()) + '">\n' + state + '\n</command-center-state>')
            conversation.state_digest = digest
        return '\n\n'.join([*parts, text])

    def _history(self, chat, turn):
        said, size = [], 0
        for m in reversed(self.view(chat)['messages']):
            if m['id'] not in turn.reply_to and m['text']:
                size += len(m['text'])
                if size > HISTORY_LIMIT:
                    break
                said.insert(0, {'person' if m['role'] == 'person' else 'you': m['text']})
        return said

    def _event(self, conversation, agent, event):
        with conversation.lock:
            if conversation.agent is not agent:
                return  # From a program that this conversation no longer uses.
            turn, kind = conversation.turn, event['type']
            if kind == 'exit':
                self._ended(conversation, agent, turn, event)
            elif kind == 'ready':
                self._ready(conversation, turn, event)
            elif kind == 'accepted':
                if turn and turn.sent_to_program:
                    turn.accepted = True
                if conversation.report:  # The program goes on with the person's message in the same breath.
                    self._finish(conversation, conversation.report)
            else:
                # Until the program says it took the message, it may still be talking about earlier work.
                if not (turn and turn.sent_to_program and (turn.accepted or not agent.acknowledges)):
                    turn = conversation.report
                    if turn is None:
                        if kind not in ('text', 'tool'):
                            return
                        turn = conversation.report = Turn([])
                        turn.warm = True
                        self._publish_turn(conversation, turn)
                self._progress(conversation, turn, event)

    def _ended(self, conversation, agent, turn, event):
        conversation.agent = None
        if conversation.report:
            self._finish(conversation, conversation.report, error=event['error'])
        if turn is None or not turn.sent_to_program:
            return  # Nobody is waiting, or _run is about to start another program.
        undelivered = not turn.accepted and (agent.acknowledges or not agent.was_ready)
        if undelivered and not turn.stopping and not self._closed and turn.restarts < 2 and (event['resume_failed'] or not turn.restarts):
            # No model has seen this message, so it is safe to start over.
            turn.restarts += 1
            turn.sent_to_program = False
            threading.Thread(target=self._run, args=(conversation, turn, conversation.text, event['resume_failed']), daemon=True).start()
        else:
            self._finish(conversation, turn, stopped=turn.stopping, error=None if turn.stopping else event['error'])

    def _progress(self, conversation, turn, event):
        kind = event['type']
        if kind == 'text':
            self._first(turn)
            turn.text += event['text']
            turn.notice = None
            self._piece(conversation, turn)
        elif kind == 'tool':
            self._first(turn)
            known = next((t for t in turn.tools if t['id'] == event['id']), None)
            if known:
                known['detail'] = event['detail'] or known['detail']
            else:
                turn.tools.append(dict(id=event['id'], name=event['name'], detail=event['detail'], status='running', at=len(turn.text)))
            self._publish_turn(conversation, turn)
        elif kind == 'tool_done':
            for t in turn.tools:
                if t['id'] == event['id']:
                    t['status'] = 'done' if event['ok'] else 'failed'
            self._publish_turn(conversation, turn)
        elif kind == 'notice':
            turn.notice = event['text']
            self._publish_turn(conversation, turn)
        elif kind == 'done':
            turn.text = turn.text or event['text']
            self._finish(conversation, turn, stopped=turn.stopping and not event['ok'], error=None if turn.stopping else event['error'])

    def _ready(self, conversation, turn, event):
        if turn and turn.ready_ms is None:
            turn.ready_ms = turn.elapsed()
        if event['problems'] and turn:
            turn.notice = '. '.join(event['problems'])
            self._publish_turn(conversation, turn)

    @staticmethod
    def _first(turn):
        if turn.first_ms is None:
            turn.first_ms = turn.elapsed()

    def _finish(self, conversation, turn, stopped=False, error=None):
        """Save the reply, then tell the pages. Hold the conversation's lock."""
        for t in turn.tools:
            if t['status'] == 'running':
                t['status'] = 'unknown'
        agent = conversation.agent
        # Closing the app is not an answer. The message can be sent again after the next start.
        interrupted = self._closed and bool(turn.reply_to) and (stopped or bool(error))
        status = 'interrupted' if interrupted else 'stopped' if stopped else 'failed' if error else 'done'
        reply = dict(id=turn.id, reply_to=turn.reply_to, text=turn.text, status=status,
                     error=None if interrupted else error, tools=turn.tools,
                     timing=dict(warm=turn.warm, ready_ms=turn.ready_ms, first_ms=turn.first_ms, total_ms=turn.elapsed()))
        stream = 'chat:' + conversation.chat
        try:
            with self.app.store.transaction() as tx:
                tx.append(self.state.event('chat.reply', stream, reply, key=turn.id, actor=self.provider))
                if agent and agent.session:
                    last = tx.events(stream=stream, kind='chat.session')
                    current = dict(provider=self.provider, session=agent.session)
                    if not last or last[-1]['payload'] != current:
                        tx.append(self.state.event('chat.session', stream, current, actor=self.provider))
        except StoreError as problem:
            conversation.unsaved.append(dict(reply, role='assistant', at=format_time(self.app.clock.now()),
                                             error='This reply is not saved and will be lost when the server stops: ' + str(problem)))
        if turn is conversation.report:
            conversation.report = None
        else:
            conversation.turn = conversation.text = None
        self.app.live.publish('chat', dict(type='finished', chat=conversation.chat, id=turn.id))
        if conversation.waiting and conversation.turn is None and not self._closed:
            self._begin(conversation)
        self._trim()

    # Pages

    def _publish_turn(self, conversation, turn):
        self._flush(conversation, turn)
        view = turn.view()
        del view['text']  # Text is sent once, in pieces.
        self.app.live.publish('chat', dict(type='turn', chat=conversation.chat, turn=view))

    def _piece(self, conversation, turn):
        """Send the first words at once, then at most one piece per interval."""
        if conversation.piece_timer:
            return
        self._flush(conversation, turn)

        def later():
            with conversation.lock:
                conversation.piece_timer = None
                for turn in filter(None, (conversation.turn, conversation.report)):
                    self._flush(conversation, turn)
        conversation.piece_timer = threading.Timer(PIECE_SECONDS, later)
        conversation.piece_timer.daemon = True
        conversation.piece_timer.start()

    def _flush(self, conversation, turn):
        piece = turn.text[turn.sent:]
        if piece:
            self.app.live.publish('chat', dict(type='text', chat=conversation.chat, id=turn.id,
                                               offset=width(turn.text[:turn.sent]), text=piece))
            turn.sent = len(turn.text)
