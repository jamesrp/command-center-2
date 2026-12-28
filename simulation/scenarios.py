"""Which stories are told. Each kind stresses one thing. The seed chooses everything else, so a kind and a seed name a story."""
import random

REVIEWERS = ['dwhit', 'ksato', 'mcole']
# What an agent asks -> the same question as someone put it to the person. Some share most words, some do not.
TOPICS = [
    ('Is a hold overdue after 7 or 10 days?', 'Expire shared holds after 7 or 10 days?', '10 days'),
    ('Should the pickup notice go by mail or by text message?', 'Send the pickup notice by mail or by text message?', 'By text message'),
    ('May the old shelf names be removed now?', 'Can we remove the old shelf names now?', 'Yes, remove them'),
    ('Which branch keeps the last copy, North or Harbour?', 'Which branch should keep the last copy, North or Harbour?', 'Harbour')]


def topics(r, n):
    return [dict(id='t%d' % i, agent=a, decision=d, answer=x) for i, (a, d, x) in enumerate(r.sample(TOPICS, n))]


def decision(t, project, r, due=None):
    return dict(id='dec-' + t['id'], kind='decision', project=project, asked='explicit', facts=dict(
        question=t['decision'], status='pending', holder='jmarsh', requester='Tove Lind', due=due if due is not None else r.choice((60, 180, 600))))


def base(r, stacks=1, size=(2, 6), goal=True, projects=1, machines=None):
    names, p = ['holds', 'signs', 'desk-tools'][:projects], {}
    reports = r.choice(('queue', 'landing'))
    p.update(projects=[(n, q) for n, q in zip(names, ('P0', 'P1', 'ancillary'))], reviewers=REVIEWERS[:r.randint(1, 3)], reports=reports,
             machines=machines or [('laptop', False)], hours=r.choice((3, 6, 9)), topics=topics(r, 2),
             host=dict(squash=r.random() < 0.7, dismiss=r.choice(('never', 'never', 'content', 'always')), deletes_branches=r.random() < 0.8,
                       retarget=r.choice(((0, 5), (0, 90), (60, 600))), reports=reports, queue_minutes=r.choice(((0.2, 1), (2, 15)))),
             agent=dict(good=1, ask=0, names=0.5), trivial=1, picky=0, looks=r.choice(((2, 5), (3, 10, 40), (30, 90))), stacks=[], events=[])
    first = 201
    for i in range(stacks):
        n = r.randint(*size)
        pulls = list(range(first, first + n))
        first += 20
        p['stacks'].append(dict(id=['core', 'quick', 'notice', 'kiosk'][i], project=names[i % projects], pulls=pulls,
                                goal=r.choice(('stack', 'stack', 'listed')) if goal else None,
                                approved=r.randint(1, n), facts={}, worker=r.choice(p['machines'])[0]))
    return p


def pulls(p):
    return [n for s in p['stacks'] for n in s['pulls']]


def main_moves(p, r, n, effects=0.5):
    for _ in range(n):
        effect = {m: r.choice(('breaks', 'conflict')) for m in pulls(p) if r.random() < effects / len(pulls(p)) * 2}
        p['events'].append((r.uniform(1, p['hours'] * 60), 'main moves', effect))


def smooth(r):
    """A stack with a goal, and nothing goes wrong."""
    return base(r)


def failed_merges(r):
    """Main keeps moving, so merges fail. Some repairs are trivial, some are not."""
    p = base(r)
    p.update(trivial=r.choice((1, 0.7, 0.3)), hours=r.choice((6, 9)))
    main_moves(p, r, r.randint(2, 6), 1.2)
    if r.random() < 0.25:
        p['bot_names_commit'] = False
    return p


def reviews(r):
    """Reviewers ask for changes, are away, or lose their approval to a push."""
    p = base(r)
    p.update(picky=0.6, trivial=0.9)
    p['host']['dismiss'] = r.choice(('content', 'always'))
    for who in p['reviewers']:
        if r.random() < 0.5:
            p['events'].append((r.uniform(0, 120), 'away', who, r.choice((60, 300, 1200))))
    p['stacks'][0]['approved'] = r.randint(0, 2)
    if r.random() < 0.5:
        p['events'].append((r.uniform(20, 200), 'someone pushes', r.choice(pulls(p))))
    main_moves(p, r, r.randint(0, 2))
    return p


def questions(r):
    """Agents ask. Often the person is asked the same thing by a colleague, sometimes something that only sounds alike."""
    p = base(r, projects=r.randint(1, 2), stacks=r.randint(1, 2))
    p['agent'].update(ask=0.7, names=r.choice((0, 0.5, 1)), shared_topic=0.8)
    p['decides_late'] = True
    p['desk'] = [decision(t, r.choice(p['projects'])[0], r) for t in p['topics'] if r.random() < 0.7]
    for t in p['topics']:
        if all(d['id'] != 'dec-' + t['id'] for d in p['desk']):
            d = decision(t, r.choice(p['projects'])[0], r)
            d['facts']['due'] = '2042-03-1%dT17:00:00Z' % r.randint(0, 3)
            p['events'].append((r.uniform(10, 240), 'desk', d))
    main_moves(p, r, 6, 1.5)
    return p


def briefs(r):
    """Daily briefs and frequent ones, with the laptop asleep at the time, agents that fail and a person who runs one by hand."""
    p = base(r, projects=2, size=(1, 3))
    p.update(hours=r.choice((26, 50)), looks=(60, 120))
    p['agent'].update(good=6, fail=1, crash=1, half=0, never=0.5, hang=0.5)
    daily = dict(at='08:30', days=['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'])
    p['schedules'] = [dict(request_id='brief-' + i, project=i, kind='brief', worker=p['machines'][0][0],
                           times=r.choice((daily, dict(every_minutes=r.choice((60, 180))))))
                      for i, _ in p['projects']]
    for _ in range(r.randint(1, 4)):
        p['events'].append((r.uniform(60, p['hours'] * 55), r.choice(('asleep', 'app closes')), r.choice((20, 200, 600))))
    if r.random() < 0.6:
        p['events'].append((r.uniform(30, 600), 'run now'))
    return p


def orders(r):
    """Plans of three people that depend on each other, linked to pull requests."""
    p = base(r, stacks=2, goal=r.random() < 0.5)
    p['others'] = {'tlind': {n: {} for n in range(301, 301 + r.randint(2, 4))}, 'ravi-a': {n: {} for n in range(401, 401 + r.randint(1, 3))}}
    for who in p['others'].values():
        for n in who:
            who[n] = dict(requested=[r.choice(('jmarsh', p['reviewers'][0]))])
    pid = p['projects'][0][0]
    mine, tove = pulls(p), list(p['others']['tlind'])
    item = lambda letter, n, needs: dict(id='%s%d' % (letter, n), title='Part %d' % n, status='open', pull_request='lantern/library#%d' % n, depends_on=needs)
    a = [item('M', n, ['M%d' % mine[i - 1]] if i and r.random() < 0.6 else []) for i, n in enumerate(mine)]
    b = [item('N', n, ['mine/M%d' % r.choice(mine)] if r.random() < 0.4 else []) for n in tove]
    p['plans'] = [dict(project=pid, plan=dict(id='mine', title='Holds', owner='J Marsh', items=a)),
                  dict(project=pid, plan=dict(id='notify', title='Notices', owner='Tove Lind', items=b))]
    main_moves(p, r, 2)
    return p


def dead_boxes(r):
    """Agents run on machines that go away, crash, hang or never start."""
    p = base(r, stacks=r.randint(1, 2), machines=[('box-1', True), ('box-2', True), ('laptop', False)])
    p['agent'].update(good=4, crash=2, hang=2, fail=1, never=1, half=2)
    p.update(launch_refused=r.choice((0, 0.2)), launch_reply_lost=r.choice((0, 0.3)))
    main_moves(p, r, 5, 1.5)
    for _ in range(r.randint(1, 4)):
        p['events'].append((r.uniform(5, p['hours'] * 60), 'box down', r.choice(('box-1', 'box-2')), r.choice((2, 30, 240)), r.random() < 0.5))
    if r.random() < 0.4:
        p['events'].append((r.uniform(30, 300), 'stop agent'))
    return p


def kills(r):
    """The app dies in the middle of what it does, again and again."""
    p = base(r, stacks=r.randint(1, 2))
    p['agent'].update(ask=0.3)
    main_moves(p, r, 4, 1.5)
    for _ in range(r.randint(6, 16)):
        p['events'].append((r.uniform(1, p['hours'] * 60), 'crash', r.randint(0, 8), r.choice(('before', 'inside', 'after', 'after', 'launch'))))
    return p


def disorder(r):
    """Late, repeated and mixed-up news, a code host that does not answer, a laptop that sleeps."""
    p = base(r, stacks=r.randint(1, 2))
    p.update(shuffled=True, double=0.6)
    main_moves(p, r, 4, 1.2)
    p['agent'].update(ask=0.2)
    for _ in range(r.randint(2, 6)):
        p['events'].append((r.uniform(1, p['hours'] * 60), r.choice(('host down', 'bot down', 'asleep', 'app closes')), r.choice((2, 20, 120))))
    if r.random() < 0.4:
        p['events'].append((r.uniform(20, 300), 'check breaks', r.choice(pulls(p))))
    if r.random() < 0.3:
        p['events'].append((r.uniform(20, 300), 'closed', r.choice(pulls(p))))
    p['events'].append((r.uniform(20, 200), 'pause', r.random() < 0.5, r.choice((10, 100)))) if r.random() < 0.4 else None
    p['auto_merge'] = r.choice((0, 0.5))
    return p


def everything(r):
    """All of it at once, with two copies of the app on the same files."""
    p = base(r, stacks=r.randint(2, 4), projects=r.randint(1, 3), machines=[('laptop', False), ('box-1', True)])
    p.update(two=True, picky=0.3, trivial=0.6, shuffled=True, double=0.3, puts_off=0.1, launch_reply_lost=0.1, launch_refused=0.05, auto_merge=0.2)
    p['agent'].update(good=8, crash=1, hang=1, fail=1, half=1, ask=0.4, names=0.5)
    p['desk'] = [decision(t, r.choice(p['projects'])[0], r) for t in p['topics']]
    main_moves(p, r, 6, 1.5)
    if r.random() < 0.5:
        p['schedules'] = [dict(request_id='brief-holds', project='holds', kind='brief', worker='laptop', times=dict(every_minutes=60))]
    for _ in range(r.randint(3, 10)):
        kind = r.choice(('race', 'race', 'crash', 'busy', 'box down', 'asleep', 'host down', 'app closes'))
        at = r.uniform(1, p['hours'] * 60)
        inside = dict(race=(r.randint(0, 8), 'before'), crash=(r.randint(0, 8), r.choice(('before', 'inside', 'after', 'launch'))),
                      busy=(r.randint(0, 5), 'before')).get(kind)
        rest = inside or (('box-1', r.choice((5, 60)), r.random() < 0.5) if kind == 'box down' else (r.choice((3, 40)),))
        p['events'].append((at, kind, *rest))
    return p


def by_hand(r):
    """No goal. The person starts agents from cards, hands work over and puts things off."""
    p = base(r, goal=False, stacks=r.randint(1, 2))
    p.update(picky=0.4, puts_off=0.15, delegates=0.7)
    p['agent'].update(good=6, crash=1, fail=1, ask=0.3)
    for s in p['stacks']:
        for n in s['pulls']:
            if r.random() < 0.2:
                s['facts'][n] = dict(broken=True)
    p['desk'] = [decision(t, p['projects'][0][0], r) for t in p['topics'][:1]]
    main_moves(p, r, 4, 1.2)
    return p


def beside(r):
    """A goal looks after one part of a stack. For the rest, the person starts agents from cards."""
    p = base(r, size=(3, 6))
    p.update(picky=0.5, delegates=0.9, trivial=0.8, looks=(2, 5))
    p['agent'].update(good=6, crash=1, half=1, ask=0.2)
    s = p['stacks'][0]
    cut = r.randint(1, len(s['pulls']) - 1)
    s.update(goal='listed', listed=s['pulls'][:cut] if r.random() < 0.5 else s['pulls'][cut:])
    for n in s['pulls']:
        if r.random() < 0.3:
            s['facts'][n] = dict(broken=True)
    main_moves(p, r, 5, 1.5)
    return p


def fixes_alone(r):
    """No goal, but the app may repair trivial merge failures by itself (setting goals.failed_merges, in the app since 2d0a71a)."""
    p = by_hand(r)
    p.update(goals=dict(failed_merges={'lantern/library': 'laptop'}), delegates=0.3, trivial=r.choice((1, 0.6)))
    main_moves(p, r, 3, 1.2)
    return p


def lists(r):
    """The person approves lists of steps once, and agents do them one after the other while everything goes wrong. Some work on a stack with a goal."""
    p = base(r, machines=[('laptop', False), ('box-1', True)])
    p['agent'].update(good=8, crash=1, hang=1, fail=2, never=1, half=1, ask=0.2)
    p.update(launch_refused=r.choice((0, 0.1)), launch_reply_lost=r.choice((0, 0.2)), two=r.random() < 0.3)
    p['lists'] = [dict(id=name, project=p['projects'][0][0], stack=p['stacks'][0]['id'] if r.random() < 0.6 else None, worker=r.choice(p['machines'])[0],
                       tasks=['%s, part %d' % (name.title(), n) for n in range(1, r.randint(2, 6) + 1)]) for name in ('atlas', 'opening hours')[:r.randint(1, 2)]]
    main_moves(p, r, 4, 1.5)
    for _ in range(r.randint(2, 8)):
        kind = r.choice(('crash', 'crash', 'box down', 'asleep', 'app closes', 'stop agent'))
        rest = dict(crash=(r.randint(0, 8), r.choice(('before', 'inside', 'after', 'launch'))), **{
            'box down': ('box-1', r.choice((5, 60)), r.random() < 0.5), 'stop agent': ()}).get(kind, (r.choice((3, 40)),))
        p['events'].append((r.uniform(1, p['hours'] * 60), kind, *rest))
    return p


KINDS = {f.__name__: f for f in (
    lists, fixes_alone, smooth, failed_merges, reviews, questions, briefs, orders, dead_boxes, kills, disorder, everything, by_hand, beside)}


def make(kind, seed):
    r = random.Random('%s:%d' % (kind, seed))
    return KINDS[kind](r)
