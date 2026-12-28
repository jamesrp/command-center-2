"""The agent programs' protocols, without a server."""
import os
import sys
import threading
import unittest
import unittest.mock
import chat_agents
from dashboard import ROOT


class AgentTests(unittest.TestCase):
    def options(self, **more):
        return dict(command=[sys.executable, '-B', str(ROOT / 'chat_test_worker.py')], cwd=ROOT, env=dict(os.environ),
                    instructions='Be brief', **more)

    def start(self, provider, on_event, **more):
        agent = chat_agents.start(provider, self.options(**more), on_event=on_event)
        self.addCleanup(agent.close)
        return agent.begin()

    def test_a_listener_may_hold_its_own_lock_while_sending(self):
        for provider in chat_agents.PROVIDERS:
            with self.subTest(provider):
                lock, done, sending = threading.Lock(), threading.Event(), threading.Event()

                def on_event(agent, event):
                    sending.wait(5)
                    with lock:
                        if event['type'] == 'done':
                            done.set()
                agent = self.start(provider, on_event)
                with lock:
                    sending.set()
                    threading.Event().wait(0.3)  # Let "ready" arrive and wait for the lock.
                    agent.send('Hello')
                self.assertTrue(done.wait(5))

    def test_ending_a_wrapper_ends_the_program_inside_it(self):
        for provider in chat_agents.PROVIDERS:
            with self.subTest(provider):
                ended, answered = threading.Event(), threading.Event()
                options = self.options()
                options['command'] = ['/bin/sh', '-c', '"$@"; exit 0', 'wrapper', *options['command']]
                agent = chat_agents.start(provider, options, on_event=lambda a, e: {'exit': ended, 'text': answered}.get(
                    e['type'], threading.Event()).set()).begin()
                agent.send('SLOW')
                self.assertTrue(answered.wait(5))
                agent.kill()
                self.assertTrue(ended.wait(5))

    def test_a_late_stop_does_not_reach_the_next_message(self):
        for provider in chat_agents.PROVIDERS:
            with self.subTest(provider):
                results, done = [], threading.Event()

                def on_event(agent, event):
                    if event['type'] == 'done':
                        results.append(event['stopped'])
                        done.set()
                agent = self.start(provider, on_event)
                agent.send('One')
                self.assertTrue(done.wait(5))
                done.clear()
                agent.interrupt()
                threading.Event().wait(0.1)
                agent.send('Two')
                self.assertTrue(done.wait(5))
                self.assertEqual([False, False], results)

    def test_an_unreadable_message_does_not_end_the_conversation(self):
        for provider in chat_agents.PROVIDERS:
            with self.subTest(provider):
                done, printed = threading.Event(), unittest.mock.patch('traceback.print_exc')
                agent = self.start(provider, lambda a, e: e['type'] == 'done' and done.set())
                translate, seen = agent.translate, []

                def broken_once(message):
                    if not seen:
                        seen.append(message)
                        translate(message)
                        raise KeyError('new field')
                    translate(message)
                with printed:
                    agent.translate = broken_once
                    agent.send('Hello')
                    self.assertTrue(done.wait(5))

    def test_the_token_is_never_on_the_command_line(self):
        for provider in chat_agents.PROVIDERS:
            with self.subTest(provider):
                options = self.options(tools_url='http://127.0.0.1:1/x', model='some-model')
                options['env'][chat_agents.TOKEN_VARIABLE] = 'secret-token'
                agent = chat_agents.start(provider, options)
                self.addCleanup(agent.close)
                agent.begin()
                self.assertNotIn('secret-token', ' '.join(agent.arguments()))
                self.assertIn(chat_agents.TOKEN_VARIABLE, ' '.join(agent.arguments()))


if __name__ == '__main__':
    unittest.main()
