"""What an agent says it did about each comment of a reviewer: how it is asked for, and how it is read from its summary."""
import re

ASK = '''In your summary, account for each comment, one line for each, just like this:
COMMENT 1234: done | what you changed | first line of the commit that has the change
COMMENT 1234: not done | why | the reply you suggest
The number is the one at the end of the comment's address. If a review has a text of its own, account for that too. Use “not done” also if you changed nothing because the code was right already. Keep each line short. If you rewrote a commit, give the first line that it has now. These lines are for the person only: do not put them in the code, in commit messages or on the pull request.'''
LINE = re.compile(r'^[ \t*_`#>-]*COMMENT[*_`]*[ \t]+([#r]?\d+(?:(?:[ \t]*,|[ \t]+and)[ \t]*[#r]?\d+)*)[*_`]*[ \t]*:[ \t*_`]*(not done|done)\b[*_`]*[ \t]*\|?(.*)$', re.IGNORECASE | re.MULTILINE)
DECISION = re.compile(r'^[ \t*_`>-]*(Decision|Instead of|Because|Cost)[*_`]*:[ \t*_`]*(.*)$', re.IGNORECASE)
NAMES = {'decision': 'title', 'instead of': 'instead_of', 'because': 'why', 'cost': 'cost'}


def read(summary):
    """(the summary without these lines, {comment number: dict(done, what, commits, reply)}). Several lines for one comment count together."""
    found = {}
    for numbers, state, rest in LINE.findall(summary):
        what, _, last = (part.strip() for part in rest.partition('|'))
        done = state.lower() == 'done'
        for number in re.findall(r'\d+', numbers):
            claim = found.setdefault(number, dict(done=True, what=[], commits=[], reply=[]))
            claim['done'] = claim['done'] and done
            for name, said in (('what', what), ('commits', done and last.strip('`“”"')), ('reply', not done and last)):
                if said and said not in claim[name]:
                    claim[name].append(said)
    return re.sub(r'\n{3,}', '\n\n', LINE.sub('', summary)).strip(), {n: dict(c, what='; '.join(c['what']), reply='; '.join(c['reply']) or None) for n, c in found.items()}


def decisions(message):
    """The decisions noted in a commit message, as [dict(title, instead_of, why, cost)]. A line can go on in the next."""
    found, name = [], None
    for line in message.splitlines():
        match = DECISION.match(line)
        if match:
            name = NAMES[match[1].lower()]
            if name == 'title':
                found.append(dict(title='', instead_of='', why='', cost=''))
            if found:
                found[-1][name] = match[2].strip()
        elif name and found and line.strip() and not re.match(r'^[A-Za-z][A-Za-z-]+: ', line):
            found[-1][name] += ' ' + line.strip()
        else:
            name = None
    return found
