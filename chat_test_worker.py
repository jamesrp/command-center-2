"""A stand-in for the Claude Code and Codex programs. It speaks their protocols and calls no model.

What it does depends on words in the message: SLOW, TOOL <name> <json>, FAIL, CRASH, EMOJI, LATER, HANG,
REPLY <json text>.
A message that arrives during SLOW is taken in that turn, as the real programs do.
Anything else is answered by repeating what was sent, so tests can see it.
"""
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

lock = threading.Lock()


def write(message):
    with lock:
        print(json.dumps(message), flush=True)


def option(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def call_tool(url, name, arguments):
    request = urllib.request.Request(url, method='POST', headers={
        'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['COMMAND_CENTER_CHAT_TOKEN']},
        data=json.dumps(dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name=name, arguments=arguments))).encode())
    with urllib.request.urlopen(request, timeout=10) as r:
        result = json.load(r)['result']
    return result['content'][0]['text'], result['isError']


def record(what):
    if os.environ.get('CHAT_TEST_LOG'):
        with open(os.environ['CHAT_TEST_LOG'], 'a') as out:
            out.write(json.dumps(what) + '\n')


class Worker:
    def __init__(self):
        self.stopped, self.busy = threading.Event(), threading.Lock()
        self.slow, self.added = False, queue.SimpleQueue()

    def turn(self, accept, text):
        """Run in its own thread, so a stop can arrive meanwhile. One turn at a time, as in the real programs."""
        with self.busy:
            self.stopped.clear()
            self.slow = 'SLOW' in text.rsplit('</command-center-state>', 1)[-1]
            accept()
            self.answer(text)

    def answer(self, text):
        record(dict(pid=os.getpid(), text=text, folder=os.getcwd()))
        said = text.rsplit('</command-center-state>', 1)[-1].strip()
        tool = re.search(r'TOOL (\w+) (\{.*\})', said)
        if 'CRASH' in said:
            self.text('Half an ans')
            print('out of cheese', file=sys.stderr, flush=True)
            os._exit(3)
        if 'HANG' in said:
            time.sleep(60)
        if 'FAIL' in said:
            return self.done(error='The model refused')
        reply = re.search(r'REPLY (".*?(?<!\\)")', said)
        if tool:
            result, failed = self.use_tool(tool[1], json.loads(tool[2]))
            self.text(('Tool failed: ' if failed else 'Tool said: ') + result)
        elif reply:
            self.text(json.loads(reply[1]))
        elif 'SLOW' in said:
            for i in range(int(float(os.environ.get('CHAT_TEST_SLOW_SECONDS', '10')) / 0.05)):
                if self.stopped.wait(0.05):
                    return self.done(stopped=True)
                if not self.added.empty():
                    self.slow = False
                    self.text('\n')
                    return self.answer(self.added.get())
                self.text('word' + str(i) + ' ')
        elif 'EMOJI' in said:
            for piece in ('One 🎉', ' two 👩‍🚀', ' three'):
                self.text(piece)
                time.sleep(0.06)
        else:
            self.text('You said: ' + said)
        self.done()
        if 'LATER' in said:
            time.sleep(0.2)
            for word in ('Background', ' work', ' finished'):
                self.text(word)
                time.sleep(0.15)
            self.done()


class Claude(Worker):
    def __init__(self):
        super().__init__()
        self.session = option('--resume') or option('--session-id') or str(uuid.uuid4())
        if os.environ.get('CHAT_TEST_LOST') == self.session:
            sys.exit('No conversation found with session ID: ' + self.session)
        config = option('--mcp-config')
        self.url = json.loads(config)['mcpServers']['command_center']['url'] if config else None
        time.sleep(float(os.environ.get('CHAT_TEST_START_SECONDS', '0')))

    def stream(self, **event):
        write(dict(type='stream_event', parent_tool_use_id=None, event=event))

    def text(self, text):
        self.stream(type='content_block_delta', index=0, delta=dict(type='text_delta', text=text))

    def use_tool(self, name, arguments):
        block = dict(type='tool_use', id='t1', name='mcp__command_center__' + name, input={})
        self.stream(type='content_block_start', index=0, content_block=block)
        write(dict(type='assistant', parent_tool_use_id=None, message=dict(content=[dict(block, input=arguments)])))
        text, failed = call_tool(self.url, name, arguments)
        write(dict(type='user', parent_tool_use_id=None,
                   message=dict(content=[dict(type='tool_result', tool_use_id='t1', is_error=failed)])))
        return text, failed

    def done(self, error=None, stopped=False):
        if stopped:
            write(dict(type='result', subtype='error_during_execution', is_error=True, errors=['aborted']))
        else:
            write(dict(type='result', subtype='success', is_error=bool(error), result=error or 'ok'))

    def run(self):
        for line in sys.stdin:
            m = json.loads(line)
            if m['type'] == 'control_request':
                write(dict(type='control_response', response=dict(subtype='success', request_id=m['request_id'])))
                self.stopped.set()
                continue
            if self.slow and self.busy.locked():
                self.added.put(m['message']['content'])
                continue
            write(dict(type='system', subtype='init', session_id=self.session, mcp_servers=[
                dict(name='command_center', status='connected'), dict(name='other', status='failed')]))
            accept = lambda m=m: write(dict(type='user', uuid=m['uuid'], isReplay=True, message=m['message']))
            threading.Thread(target=self.turn, args=(accept, m['message']['content']), daemon=True).start()


class Codex(Worker):
    session, number = None, 0

    def note(self, method, **params):
        write(dict(method=method, params=dict(params, threadId=self.session)))

    def accept(self, request_id):
        self.number += 1
        turn = dict(id='turn' + str(self.number), items=[], status='inProgress')
        write(dict(id=request_id, result=dict(turn=turn)))
        self.note('turn/started', turn=turn)

    def text(self, text):
        self.note('item/agentMessage/delta', itemId='a' + str(self.number), delta=text)

    def use_tool(self, name, arguments):
        item = dict(type='mcpToolCall', id='t1', tool=name, arguments=arguments)
        self.note('item/started', item=item)
        url = next(json.loads(a.split('=', 1)[1]) for a in sys.argv if a.startswith('mcp_servers.command_center.url='))
        text, failed = call_tool(url, name, arguments)
        self.note('item/completed', item=dict(item, status='failed' if failed else 'completed'))
        return text, failed

    def done(self, error=None, stopped=False):
        self.note('turn/completed', turn=dict(id='turn' + str(self.number), items=[], error=dict(message=error) if error else None,
                                              status='interrupted' if stopped else 'failed' if error else 'completed'))

    def run(self):
        for line in sys.stdin:
            m = json.loads(line)
            method, params = m.get('method'), m.get('params', {})
            if method == 'initialize':
                write(dict(id=m['id'], result={}))
            elif method == 'config/read':
                write(dict(id=m['id'], result=dict(config=dict(mcp_servers=dict(tickets=dict(command='tickets'))))))
            elif method == 'thread/resume' and params['threadId'] == os.environ.get('CHAT_TEST_LOST'):
                write(dict(id=m['id'], error=dict(code=-32600, message='no rollout found')))
            elif method in ('thread/start', 'thread/resume'):
                self.session = params.get('threadId') or str(uuid.uuid4())
                write(dict(id=m['id'], result=dict(thread=dict(id=self.session))))
            elif method == 'turn/start':
                threading.Thread(target=self.turn, args=(lambda m=m: self.accept(m['id']), params['input'][0]['text'],), daemon=True).start()
            elif method == 'turn/steer':
                write(dict(id=m['id'], result=dict(turnId=params['expectedTurnId'])))
                self.added.put(params['input'][0]['text'])
            elif method == 'turn/interrupt':
                write(dict(id=m['id'], result={}))
                self.stopped.set()


if __name__ == '__main__':
    (Codex if 'app-server' in sys.argv else Claude)().run()
