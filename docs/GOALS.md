# Goals

You say what should happen and what agents may do. The app starts the agents, checks their work against fresh facts, and asks you only when it needs you.

There are two kinds of goal:

- **Keep pull requests moving** until every one has merged. Agents may push to the branches of a stack. Most of this page is about this kind.
- **[Build something in steps](#build-something-in-steps).** You approve a list once, and agents do one step after the other.

The app never merges, deploys, comments or messages anyone, and it never asks a reviewer for anything.

## Try it

This makes a real Git repository with invented code, a pretend code host and stand-in agents. Nothing leaves the folder.

```sh
python3 -E -S -B goals_demo.py prepare .demo/goals
python3 -E -S -B dashboard.py --inbox .demo/goals/inbox-config.json
```

Open http://127.0.0.1:8765/goals and set a goal for the stack `main`. Then break a merge:

```sh
python3 -E -S -B goals_demo.py approve .demo/goals 41
python3 -E -S -B goals_demo.py move-main .demo/goals
python3 -E -S -B goals_demo.py merge .demo/goals 41
```

The merge fails, although #41 is approved, green and free of conflicts. Choose **Check now**. One agent repairs #41, a second one restacks the pull requests above it, and the merge then works.

## Build something in steps

Write the steps, one on each line, on the Goals page. Or tell the chat what you want built. It proposes a list, and nothing starts before you approve it. Then an agent does the first step, and each next one starts when the agent before it has finished. You do not have to read a result to start the next step.

Agents push branches and open draft pull requests. They ask nobody for a review and mark nothing as ready, so other people see only what you send them.

**It comes to you when:**

- an agent has a question that is yours. That is a choice that changes what the list is for, is hard to undo, or concerns security, permissions, secrets, existing data or a new dependency. Agents settle the rest and say what they decided
- as many agents as `attempts` allows, by default 2, did not finish a step. You can try again with a hint, skip the step or pause
- you stopped an agent
- every step is done. *Finished by agents* on the Today page then has one card with what the last agent said. What each one said is on the Goals page.

To decide something in between, end a step with “Ask me before going on”.

**Each step gets a new agent.** It is told the whole list, its own step, your note and what the agents before it said. It sees only what they pushed, so agents are told to push everything, and to check first that what they find builds.

**You can change what comes next** while agents work: add, drop or rewrite steps that have not begun.

**On a code stack.** Name one if the steps change it. Then no other goal's agent works on that stack during a step, and an agent of yours can't be started from the card of a pull request there. Between two steps, a goal that keeps the stack moving goes first if it has something to repair. An agent that ended there cannot be resumed while another one works. For this, the source must say which code stack a new pull request is in, or it must build on one that is known. Without a code stack, the steps run beside everything else. That is right for new work that no other agent touches.

Two things differ from the other kind. Whether a step is done is what its agent says, because no source can tell. And of the guardrails only `attempts` counts, because the list itself is the limit: `runs_per_day` does not hold it up.

These agents need a worker that may also [open pull requests](RUNS.md#an-agent-that-can-push).

## What starts an agent

| Need | When | Setting |
|---|---|---|
| Fix a failed merge | A merge of the current commit was attempted and failed | `fix_merge` |
| Restack | The branch below changed, or merged as a copy | `restack` |
| Resolve conflicts | It conflicts with its base for another reason | `fix_conflicts` |
| Fix checks | Checks fail, and everything below is settled | `fix_checks` |
| Address feedback | A reviewer asked for changes, and no agent has addressed them yet | `address_feedback` |

Each goal has one agent at a time, on the lowest problem first. Agents of different goals can work on one code stack at the same time if their pull requests are not stacked with each other and each agent has [a working copy of its own](RUNS.md#a-working-copy-for-each-agent). A goal waits for an agent on the same branches or on ones stacked with them. It also waits for an agent that you started from the card of such a pull request, and while a goal's agent works there, no agent can be started from such a card. If contact with the goal's agent was lost, closing its run on the Agents page allows it again. If nothing says which branches are touched, as with an agent that you or the chat started on the same code stack, or with a source that reports no branches, the goal waits too. A pull request may also be stacked with others if it is built on a branch that is neither a main branch nor one of a pull request that a source has read, such as a release branch. An approved, green pull request is left alone, even when the main branch moves on.

**A failed merge.** The agent finds the reason and judges whether the fix is trivial. If so, it pushes the fix without asking. It comes to you when:

- the agent pushed nothing, because the fix is not trivial or it found no failure
- checks fail on the fix, however much later
- the merge fails again, because one pull request gets one agent for this, whichever goal sent it
- the merge was refused for another reason than checks or a conflict, and nobody has approved the pull request.

**After any push by an agent**, it comes to you if an earlier approval no longer counts.

**Requested changes** stay open until the reviewer approves, dismisses the request or is asked to review again, or until an agent that was told about them has finished its work and pushed. A new commit alone is no answer. A restack by an agent of any goal leaves the request open. The agent accounts for each comment, and you read that with the new commits [before you ask the reviewer again](INBOX.md#before-you-ask-a-reviewer-again). If you or another tool replaced the reviewed commit, or the agent ended without finishing, the goal cannot tell, so it asks you once instead of starting an agent.

**“I’ll handle it”** leaves a pull request to you until its commit changes. Agents do not push to it, not even as part of a restack from below. What is built on it waits.

If no source can see a failed merge, tell the goal on its page, or with the `merge_failed` action.

## Failed merges outside goals

An agent can also fix a failed merge of your pull requests that are in no goal. Name each repository where agents may push, and the worker that does it. The worker must be [able to push](RUNS.md#an-agent-that-can-push) there:

```json
"goals": {"failed_merges": {"example/guide": "guide-codex"}}
```

When a merge of one of your pull requests there fails, the app makes a goal for that one pull request. Its agents may only fix the failed merge, by the same rules as above: a trivial fix is pushed without asking, and anything else comes to you. The goal lasts until the pull request has merged.

- **You see what was done.** If the branch changed, Watch on the Today page has a card for a day with what the agent said. After that it stays on the Goals page.
- **It comes to you at once**, and the card says why no agent tries first, when no worker is set up for the repository, the pull request has a merge conflict, failing checks or other problems, nothing says which commit failed, the failure is more than a day old, an agent has already tried, you said that you would handle it or stopped a goal that covered it, or as many failed merges as `runs_per_day` got an agent in the last 24 hours. It also comes back to you when its agent could not start for half an hour.
- **Your own goals come first.** If you set a goal that covers the pull request, that goal takes over. A paused goal keeps agents away from it.
- **Several at once.** Each agent gets [a working copy of its own](RUNS.md#a-working-copy-for-each-agent), so such an agent disturbs no other. Where that is not possible, as with a worker that you connect with commands of your own, it waits until no other agent of that worker works on the project, and a goal of yours waits for it. Agents that you, the chat or a schedule start do not wait there.
- **To turn it off**, remove `failed_merges`. If `fix_merge` in the default guardrails is `ask`, you are asked first. With `never` or `elsewhere` nothing happens.
- **It is noticed within about a minute** by the same [cheap looks](#when-it-looks) that goals use, if the pull request is approved, set to merge by itself or merging, and nothing open is beneath it. Goals come first: these looks use what the goals leave of the shared allowance. With many such pull requests they come less often. Goals that this rule made count too while they wait for the next merge, so five of them can use it all. When nothing is left, or the source has no `news`, it takes until the next read, usually within 15 minutes.
- The pull requests stacked above are not restacked. Set a goal for the stack to have that done.

## Guardrails

Each setting above is `allow`, `ask` (you approve each step), `never` (left for you, and no agent pushes to that branch meanwhile) or `elsewhere` (another tool does it, so nobody is asked). All start as `allow`. There are three more:

- `push_to_approved`: `allow` or `ask`. It covers every step except `fix_merge`, which has its own setting.
- `attempts`: how many agents may try the same problem before you are asked. The default is 2. A failed merge always gets one.
- `runs_per_day`: the default is 12.

You are also asked when the same fix was needed again and again within a week (5 times for checks), even if it seemed to work each time.

To change the defaults or the worker, add this to the configuration file:

```json
"goals": {"worker": "laptop", "guardrails": {"fix_conflicts": "elsewhere"}}
```

Goals need at least one worker in `runs` that [can push](RUNS.md#an-agent-that-can-push), a source that reports pull requests, and your login in `actor_aliases`. Work by other authors is never touched.

The rules that an agent gets are in `goals_brief.py`. They are instructions, not a barrier: what an agent can reach is decided by the worker that runs it. They ask it to name the commit that each push replaces, so an agent that follows them does not overwrite work it has not seen.

## Nothing runs twice

- A step is recorded before its agent starts. After a crash the goal finds the run that it already has. If no agent had started, it hands the step over only within a minute and on unchanged facts. Otherwise it decides again.
- Two active goals cannot cover the same pull request, whether they name a stack or list it. If a stack grows into another goal's list, the newer goal stops starting agents and asks you.
- A goal waits for agents of any other goal, even a stopped one, that may push to its branches, and for any run on its stack.
- Everything a goal knows is in its events. A restart, a sleeping laptop or a second process continues from there. After a long sleep there is one check, not a burst.
- The agent's own word is not proof. A step counts as solved only when facts read after it ended show that.
- An agent that never began, for example because its machine was too slow or its program is missing, does not count as a try. The goal starts another after 1 minute, and after that one another after 2. After three in a row it asks you.
- An agent that goes silent is never replaced, because it may still push. Closing its run on the Agents page is no proof that it stopped, so the goal then asks you to make sure.
- An agent that is proved to have ended without a result is judged by what it pushed. If the problem remains, that counts as one attempt.
- After you stop an agent, nothing starts until you say so.
- A run cannot be continued or started again once a newer agent works on the same pull requests. The same holds for an agent that you start, continue or start again from a pull request's card while a goal's agent works on that pull request or one stacked with it. The Agents page names the agent in the way. To take over, stop that agent. The goal then asks you before it starts another.

## When it looks

**After you merge, you need to do nothing.** While a goal waits, it takes a cheap look every 30 seconds at the pull requests that can merge next, up to five of them. If all goals together watch more than five, the looks come less often, so that they do not use up what your code host allows. Once one has merged, closed, been pushed to, moved to another base, or failed to merge in the queue, the goal reads everything and starts the agent that is needed. Its page names the ones it watches. This works with the GitHub source, and with any other source that offers [`news`](SOURCES.md#news). Other changes, such as a review, wait for the next full read. The looks stop while an agent works and while the goal is paused.

After a merge, the host may need a moment to move the pull request above to the main branch. Until it has, or for about two minutes, no agent restacks that one, because the push could cost it an approval that it can keep.

Beyond that, facts are read through `app.sources`: every 5 minutes while checks or a merge are running, every 15 when a merge may happen, and otherwise every hour. **Check now** reads at once. An agent never starts on facts older than 10 minutes. If a merge failed and the merge system names no commit, the pull request is read once more before the agent starts. That shows which commit failed, so Today does not ask you to fix the new one. A failed read is tried again after 10 minutes.

A goal that cannot go on asks you instead of waiting quietly: when its source no longer mentions a pull request or cannot read it for two hours, when nothing could be read for two hours although an agent is needed, or when the same problem has kept it from acting for half an hour.

This happens while the dashboard is open. To cover the time when it is closed, run this from a scheduled job, or [keep the app open](SCHEDULES.md#while-the-app-is-closed):

```sh
python3 -E -S -B goals.py --inbox path/to/inbox-config.json
```

## For other features

```python
app.goals.create(dict(request_id=..., project=..., title=..., stack=...), actor=...)
app.goals.view()
app.goals.get(goal_id)
app.goals.act(goal_id, action, body, actor=...)
```

- `create` also takes `pull_requests` (listed from the bottom up, such as `owner/name#41`), `workstream`, `guardrails`, `worker` and `note`. For a goal that builds something it takes `tasks`, a list of up to 30 steps, instead of `pull_requests`. The same `request_id` returns the same goal. Two active goals cannot cover the same pull request.
- Actions are `pause`, `resume`, `stop`, `check_now`, `answer` (`question`, `choice`, optional `note`), `change` (`title`, `note`, `guardrails`, `worker`, and `tasks` with the steps that have begun unchanged at the top) and `merge_failed` (`pull_request`, `detail`). `pause` and `stop` leave a working agent alone unless `stop_agent` is true. The page offers both when you stop a goal.
- A refusal is an `HttpError` with a message for the person. `app.goals` is `None` when no worker is configured. The same calls are under `/api/goals`.
- The live topic `goals` carries `{"goal": ID}` when one changes.

The inbox gets one `goal` observation for each goal. `handles` lists the pull requests, merge attempts and finished runs that the goal deals with, so the inbox does not also ask about them. `answered` lists the requested changes that an agent answered, or that you said are answered, so Today asks you only to get another look.

## Files

`goals_state.py` rebuilds a goal from its events. `goals_stack.py` decides the next step from facts and history alone, and `goals_steps.py` does so for a list of steps. `goals.py` records, starts and reads. `goals_brief.py` holds what agents are told. `goals_rule.py` makes goals for failed merges outside goals.

## Limits

- **Nothing stops an agent on this computer from using the command center as you.** Any program that runs here can call its address, answer a question or widen a goal's guardrails, and that is recorded as yours. Agents are told not to. To rule it out, run them where they cannot reach it, such as on another machine.
- Agents of the chat and other features are noticed only if their run names the stack.
- Open review threads are not reported by the GitHub source, so feedback is noticed only when a reviewer requests changes.
- A push made after a step was judged, such as by a run that you resumed later on the Agents page, counts as yours and not as the goal's.
- The order of a stack comes from its branches. For a source that does not report branches, list the pull requests.
- It has been tried with stand-in agents, not yet with real ones or a real merge queue.
