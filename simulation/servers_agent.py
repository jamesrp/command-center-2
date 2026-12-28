"""A scripted agent as a real process, for servers.py. Notes every start and every answer in a log outside the app."""
import json
import random
import sys
import time
from pathlib import Path
from runs_mailbox import Mailbox

box = Mailbox(sys.argv[-1])
log = Path(sys.argv[1])
attempt = box.request['attempt']


def note(**row):
    with log.open('a') as f:
        f.write(json.dumps(dict(row, attempt=attempt, run=box.request['run'], goal=box.request['goal'])) + '\n')


time.sleep(random.random())
if not box.begin('s' + attempt.replace('.', '-')):
    sys.exit()
note(what='began')
for i in range(box.request['goal'].count('?')):
    question = dict(id='q%d' % i, text='Question %d of %s?' % (i, box.request['goal'].strip('? ')))
    while True:
        box.beat('Waiting', question)
        answer = box.answer(question['id'])
        if answer is not None:
            note(what='answer', question=question['text'], answer=answer)
            break
        if box.stop_requested():
            note(what='stopped')
            box.finish('stopped', 'Stopped', None)
            sys.exit()
        time.sleep(0.2)
for _ in range(random.randint(1, 8)):
    box.beat('Working')
    time.sleep(0.5)
note(what='finished')
box.finish('succeeded', 'Done', None)
