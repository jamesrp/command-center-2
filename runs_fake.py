#!/usr/bin/env python3
"""A stand-in for a coding agent: a real process that does invented work.

It counts through steps and writes each one to effects.txt, so a test can see
whether anything was done twice. Words in the goal make it misbehave:
[ask] waits for an answer, [decision] waits for the first open decision
it was told about, [again] asks one more thing about it, [fail] reports failure, [crash] dies without a word,
[hang] stays alive but goes silent, [stale] works from the wrong revision,
[long] takes 200 steps instead of 5.
"""
import os
import sys
import time
import uuid
from runs_mailbox import Mailbox


def work(box):
    request, goal = box.request, box.request['goal']
    run_directory = box.directory.parent
    resumed = request['resume_session'] is not None
    session = request['resume_session'] or 'session-' + uuid.uuid4().hex[:12]
    effects = run_directory / 'effects.txt'
    # What was done is also its only memory of it, so a kill cannot land between the two.
    done = int(effects.read_text().split()[-1]) if resumed and effects.exists() else 0
    pause = request['heartbeat_seconds']
    if not box.begin(session):
        return
    revision = 'some-other-revision' if '[stale]' in goal else request['subject']['revision']
    total = 200 if '[long]' in goal else 5

    def wait_for_answer(question):
        while box.answer(question['id']) is None:
            if box.stop_requested():
                return
            box.beat('Waiting for an answer', question, 1, total)
            time.sleep(pause)

    def ask():
        question = dict(id='q1', text='Should the count include zero?')
        if '[decision]' in goal or '[again]' in goal:
            decision = request['decisions'][0]
            question = dict(id='q1', text='I need this first: ' + decision['text'], waits_for=decision['id'])
        wait_for_answer(question)
        if '[again]' in goal:
            wait_for_answer(dict(question, id='q2', text='And which copies does that cover?'))

    for step in range(done + 1, total + 1):
        if any(word in goal for word in ('[ask]', '[decision]', '[again]')) and step == 2:
            ask()
        if box.stop_requested():
            return box.finish('stopped', 'Stopped after step ' + str(step - 1) + ' of ' + str(total), revision)
        box.beat('Step ' + str(step) + ' of ' + str(total), done=step - 1, total=total)
        with effects.open('a') as file:
            file.write('step ' + str(step) + '\n')
        if step == 3 and not resumed:
            if '[crash]' in goal:
                os._exit(1)
            if '[hang]' in goal:
                time.sleep(3600)
            if '[fail]' in goal:
                return box.finish('failed', 'Step 3 did not add up', revision)
        time.sleep(pause)
    answer = box.answer('q1')
    box.finish('succeeded', 'Counted to ' + str(total) + ('. Answer used: ' + answer if answer else ''), revision)


if __name__ == '__main__':
    work(Mailbox(sys.argv[1]))
