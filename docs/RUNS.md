# Agent runs

The Agents page shows every agent that is working, on this machine and on others, with its latest progress. It can start agents, answer their questions, stop them, and recover the ones that are lost. The laptop asks each machine; it never waits for one to report.

Try it with invented work and real processes:

```sh
python3 -E -S -B runs_demo.py prepare .demo-runs
python3 -E -S -B dashboard.py --inbox .demo-runs/inbox-config.json
```

Words in a goal make the stand-in agent misbehave: `[ask]`, `[fail]`, `[crash]`, `[hang]`, `[stale]`, `[long]`. Create a file `.demo-runs/pretend-box/down` to cut off the pretend build box.

## Rules

A **run** is one goal. An **attempt** is one execution of it. Recovery adds an attempt to the same run.

| Status | Meaning |
|---|---|
| `queued` | Recorded and launched, but the worker has not begun |
| `running` | Working |
| `waiting_for_person` | It asked a question |
| `lost` | The outcome is unknown: silence, no contact, or an end without a result |
| `failed` | It reported failure, never started, or its result does not count |
| `stopped` | It ended after being asked to stop, or the person closed the run |
| `succeeded` | It reported success for the right revision, or the person closed the run as done |

1. **Silence proves nothing.** A silent worker is lost, not dead. It is running again as soon as it is heard from.
2. **Nothing starts by itself.** The app never retries. It says what is known and offers what is safe.
3. **Work that is not safe to repeat is not repeated blindly.** Another attempt needs proof that the last one ended. If that one vanished, it also needs a note on what it had already done. Starting over always needs the note, unless no attempt ever began. An attempt that never started passes the note on. A session that is open somewhere, because you continued it by hand, is not resumed without a note either. A person may mark a run `repeatable` when doing it twice, even at the same time, does no harm.
4. **Only the newest attempt can finish a run.** Once an attempt is set aside, its result is kept and shown but does not count. The same goes for a second, different result.
5. **A result counts only for the run's revision.** A worker on a code stack must say which revision it worked from. If the stack has moved on since, the run says so.
6. **Once seen working, never "never started".** The app records the first sign of an agent. After that, missing files or a worker that does not know the attempt mean that the outcome is unknown.
7. **Silence is measured with the laptop's clock.** What counts is when a heartbeat last changed, so a machine whose clock is wrong is judged correctly. Only the first check of an attempt has to trust the heartbeat's own time.
8. **Stop, then kill.** Killing is offered 10 seconds after a stop, and only a process that provably belongs to the attempt is killed.
9. **A silent machine is named.** While it is open, the app asks every machine for its sessions, once a minute if nobody looks. When one fails twice in a row and has been silent for `lost_after_seconds`, Today warns: which machine, since when, and how many sessions were open. A machine where nothing was open gives no warning. If you gave one up, remove its worker from the configuration.
10. **Record first, then act.** A crash between the two leaves a request that is sent again (stop, kill, answer) or an attempt that is proved never to have started (launch).

The last known progress and sessions are written every 10 seconds to a file next to the store, `*.last-known.json`, so a restart does not forget them. This includes the last attempt of a run that ended without success, until you close the run or start again. Only you can read it, and it may be deleted. It describes what is silent and is never taken for a sign of life.

A run is one `run` observation for the inbox, whatever happens to it. It never makes a card itself.

## Configuration

```json
"runs": {
  "workers": [
    {"name": "laptop", "where": "Laptop", "agent": {"provider": "codex", "access": "edit", "projects": {"guide": "~/work/guide"}}},
    {"name": "laptop-sessions", "where": "Laptop", "sessions": "local"},
    {"name": "box-1", "commands": {"start": ["box-start"], "check": ["box-check"], "stop": ["box-stop"]}},
    {"name": "box-1-sessions", "where": "box-1", "sessions": ["ssh", "-o", "BatchMode=yes", "box-1"]}
  ]
}
```

Without workers or a private adapter, the feature is off. `where` groups workers on the page and defaults to the name. Each worker has one of:

| Field | Use |
|---|---|
| `sessions` | Shows Claude Code and Codex sessions that were started by hand or by another program. `"local"`, or a command that reaches a machine with Python 3 |
| `commands` | Uses commands you already have for a remote machine |
| `agent` | Runs Claude Code or Codex on this machine |
| `command` | Starts a local program of your own that reports through files |
| `fake` | `true` for the stand-in agent |

Optional settings, in seconds: `heartbeat_seconds` (5), `lost_after_seconds` (60), `start_within_seconds` (180) and `check_every_seconds` (10, for other machines). `lost_after_seconds` must be at least twice each of the others that repeat. `directory` holds the files of local attempts and must be on a local disk.

To run something at set times, use [a schedule](SCHEDULES.md). The command line uses the same configuration, so jobs that you schedule yourself are recorded too. It works while the app is closed.

```sh
python3 runs.py --inbox CONFIG list
python3 runs.py --inbox CONFIG start --request-id "tidy-$(date +%F)" --project guide --goal "Tidy the notes"
```

## Claude Code and Codex on this machine

An `agent` worker starts the official program that is installed and signed in here, one for each attempt. It goes on while the app is closed.

| Setting | Meaning |
|---|---|
| `provider` | `claude` or `codex` |
| `access` | `read`, or `edit` to let it change files. It must be named, because nobody watches a run. `read` still has [exceptions](#what-read-allows) |
| `projects`, `cwd` | The folder for each project ID, and one for all others. Full paths. A run without a folder does not start |
| `command` | How to start the program, if it is not [found](#where-the-program-is-found). A list of words |
| `model`, `args` | Passed to the program |
| `allow` | For Claude, extra permission rules, such as `["Bash(make test)"]`. For Codex with `read`, the tools of your tool servers that it may use, such as `["mcp__tickets__get_ticket"]` |

<a id="where-the-program-is-found"></a>The program is looked for in your `PATH`, then in `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`. The ChatGPT app for macOS brings its own Codex, which is used if there is no other. A Codex or Claude Code installed with `npm` also needs `node` in the `PATH`. If a run fails with `node: No such file or directory`, add its folder to the `PATH` or name another program in `command`.

Check that your plan allows running Claude Code this way.

- **Permissions.** What is not allowed is refused, never asked. With `edit`, Codex runs in its `workspace-write` sandbox, where it cannot commit or use the network. Claude runs in `acceptEdits` mode, where most commands still need a rule in `allow` or in your own settings. So neither can push unless you [grant it](#an-agent-that-can-push).
- **Result.** The agent must end with a line that says whether it succeeded, failed or has a question. If that is missing or unclear, it is asked once more, and then the run counts as failed. On a code stack it must also name the revision it started from. Nothing else checks what it claims.
- **Decisions.** It is asked to note choices that a reviewer may question in the messages of its commits. See [explaining a stack](STACK-BRIEFS.md#decisions-noted-while-coding).
- **Question.** The program stays open, and your answer goes into the same session. The agent is told which questions in the project already wait for you, and can say that it [waits for one of them](ACTIONS.md#one-answer-for-every-agent-that-waits-for-it).
- **Stop.** The agent is asked to leave things in order and to say what is done. The request reaches it during its work, at the next pause. After a minute it is interrupted and asked once more. If it still says nothing, the outcome is unknown.
- **End.** Commands that the agent started end with it, also when it is killed. A run that the agent started through the app goes on. A command left running in the background may be missed on macOS, or if it keeps starting new ones within a few milliseconds.
- **Silence.** An agent that gives no sign of work for 15 minutes is shown as lost until it does.

### A working copy for each agent

Agents with `edit` never work in the same folder at the same time, whoever started them.

- **The first one works in the folder you named**, as it finds it. While it is there, another gets a clone of that folder, with the same remotes, settings and hooks. It is made from the files on this disk, which takes a second or two for 50,000 files. Paths of the folder in `args` and `allow` follow the clone.
- **What a clone starts from:** the commit that the folder was at before the agent there began, or the revision of the code stack. Uncommitted changes in the folder, ignored files and settings that a program keeps by folder, such as Claude Code's own tool servers for one project, are not in it. `.claude/settings.local.json` is copied.
- **Unfinished work stays.** If an agent stops, fails or crashes and left something uncommitted or unpushed, no other run gets that folder. Resuming the run or starting it again goes on there. The folder you named is free again once what the agent left there is committed and pushed, or discarded. A stash counts too. One exception: a run is always resumed where it worked. If another run has left unfinished work in the folder you named since, a copy of that is put away in Git first, and both agents are told.
- **Clones are used again**, with their ignored files, so a second build is quick. They are in `agent-runs/copies` next to the configuration, or in the `directory` you set. When there are 8, the oldest unfinished work is put away in Git and its clone is cleared. Files that only the agent's own `.gitignore` hid are put away too; files that the next agent's `.gitignore` hides as well, such as built ones, stay. A resumed agent is told where to find it: `git for-each-ref refs/command-center` in the clone. The app never clears or resets the folder you named. A clone that Git can no longer read is renamed to `damaged-…` instead. You may delete a clone when no agent is in it and you need nothing from it.
- **Where to look:** the result says so if a clone has something that was not pushed, or anything new if there is no remote. So does a run that vanished.
- **Without Git**, or with submodules, no clone can be made. Then the second run waits, says for which, and goes on when the first has ended. That includes the time in which the first waits for your answer.

Agents with `read` work in the folder itself and may see it change. A clone shares the disk space of old commits with the original, so a program that rewrites files inside `.git` could damage both. Two installations of this app do not know of each other, so give each its own folder. The same goes for workers that you connect with commands of your own.

### What `read` allows

The agent gets no tools for changing files, and what your own settings do not allow is refused. But your own settings still count, and nobody watches:

- **Codex** runs in its `read-only` sandbox, which limits commands and not tools. So the app starts it without your plugins, your connected apps and your tool servers, which can bring a browser or control of the computer. Only the tools in `allow` remain, and those are used without asking. What the server offers to read as a resource comes with them. They must belong to a server in your Codex settings or the project's, not to a plugin. **Commands that your Codex rules allow still run outside the sandbox**, also those you once chose to always allow. See `~/.codex/rules/` and `.codex/rules/` in the project. Your hooks run too, and so does a `notify` command after each turn.
- **Codex can still reach the web.** Its own web search and image generation stay on. To switch them off, give the worker `"args": ["-c", "web_search=\"disabled\"", "-c", "features.image_generation=false"]`.
- **Claude** can still use the commands and the tools of tool servers that your own settings or the project's allow. Your hooks run too.

With `edit`, both programs load all your tools, as in a terminal.

### An agent that can push

A [goal](GOALS.md) needs an agent that can fetch, rebase, commit and push. `"access": "edit"` alone does not allow that. Give agents a clone that you do not work in yourself, because they switch branches, and never a linked worktree, whose Git data is elsewhere. One is enough, also for several agents [at once](#a-working-copy-for-each-agent):

```sh
git clone git@github.com:example/guide.git /home/mira/agents/guide
git -C /home/mira/agents/guide config core.editor true
```

The second line lets `git rebase --continue` finish without an editor. Then use one of these workers. Replace the paths, the test command and the project ID.

```json
"runs": {
  "workers": [
    {"name": "guide-claude", "where": "Laptop", "agent": {
      "provider": "claude", "access": "edit", "projects": {"guide": "/home/mira/agents/guide"},
      "allow": [
        "Bash(git fetch *)", "Bash(git switch *)", "Bash(git checkout *)", "Bash(git rebase *)", "Bash(git reset *)",
        "Bash(git cherry-pick *)", "Bash(git add *)", "Bash(git commit *)", "Bash(git push --force-with-lease=*)",
        "Bash(gh pr view *)", "Bash(gh pr checks *)", "Bash(gh run view *)", "Bash(gh pr edit * --base *)",
        "Bash(gh pr create --draft *)",
        "Bash(gh api repos/*/pulls/*/comments)", "Bash(gh api repos/*/pulls/*/comments --paginate)",
        "Bash(gh api --paginate repos/*/pulls/*/comments)", "Bash(gh api --paginate repos/*/pulls/*/reviews)",
        "Bash(make test)"
      ]}}
  ]
}
```

```json
"runs": {
  "workers": [
    {"name": "guide-codex", "where": "Laptop", "agent": {
      "provider": "codex", "access": "edit", "projects": {"guide": "/home/mira/agents/guide"},
      "args": [
        "-c", "sandbox_workspace_write.network_access=true",
        "-c", "sandbox_workspace_write.writable_roots=[\"/home/mira/agents/guide/.git\"]"
      ]}}
  ]
}
```

- **Claude** may run commands that match a rule, commands that only read, and simple file commands such as `rm` inside the clone. Refused are, for example, a plain `git push`, `gh pr merge`, `git -C` and `git worktree add`, so it works in the clone itself. The `gh` rules are there to read reviews and failed checks, to change the base of a pull request, and to open a draft. Only a goal that [builds something](GOALS.md#build-something-in-steps) needs the last one. Agents are told to name no reviewers, but that rule would let them. Add a rule for each command that builds or tests your project.
- **Codex** may run any command, but write only to the clone and to temporary folders. Codex keeps `.git` read-only even in a folder it may write to, so `.git` must be named. For several projects, name each one. The network is open to every command, not only to Git, so your signed-in `gh` can do whatever your account may.
- **Neither is a barrier.** The rules prevent slips, not a determined or misled agent. They match the text of a command, and `*` stands for anything, so a rule allows more than its purpose. A push with a lease can name a second branch and overwrite it, `gh api` can be made to write or merge, and `git rebase --exec` and your tests can run any command.
- **Let the code host refuse what must never happen.** Protect the main branch against pushes, and require a review before a merge. An account or token for agents that cannot merge is safer than your own.
- **Leave the clone to the agent.** An agent that can write to `.git` can leave a setting there that names a program. Git would run it without any sandbox when you use that folder yourself. The app runs Git there too, to see what is left and to make other clones. It runs no hooks, but filters that the settings name.

To see whether Codex can reach your code host, run this in the clone. It asks no model and pushes nothing:

```sh
codex sandbox -c 'sandbox_mode="workspace-write"' -c sandbox_workspace_write.network_access=true \
  -c "sandbox_workspace_write.writable_roots=[\"$PWD/.git\"]" git push --dry-run origin HEAD:refs/heads/access-check
```

Both workers were tried on Linux with the real programs, Claude Code 2.1.357 and Codex 0.179.0, a pretend model and a local Git server. Signing in to a real code host from the sandbox was not tried, nor was either worker on macOS.

## Sessions started elsewhere

`runs_sessions.py` lists them. It is sent to the other machine each time, so nothing is installed there. It starts no agent and calls no model.

| | Claude Code | Codex |
|---|---|---|
| Is it open? | `claude agents --json`, which is documented for this use and includes `claude -p` | The lock it holds in `thread-writer-locks` |
| Is it working? | `status` in the same output | A turn that began and did not end in its session file |
| Last activity | When its transcript was last written | When its session file was last written |
| Cut off in the middle | A transcript that stops during a turn, with no open session | The same, with a free lock |

Only the first is a documented interface. The rest was checked with Claude Code 2.1.356 and Codex 0.179.0 and may change. A session that ended normally is shown for an hour, and one that was cut off for a day. A Claude Code session that waits for you, such as for a permission, stands under "Needs you" and first in the side panel. Codex does not note that it waits, so it looks as if it were working. A working session that writes nothing for 15 minutes is shown as quiet, because one long command can be silent for a while.

Open a session on the Agents page to do something with it. The app did not start it, so it never stops it, never starts it again and never writes to its files.

- **Put it in a project.** This is only a note of the app. The session then appears on the project's page. The next session from the same folder gets that project as a suggestion.
- **Read it.** Shows the latest 40 things that were typed, said or run, read from its session file while the row is open. Output of commands is left out. Nothing of it is stored.
- **Send it a message, or ask it to wrap up.** The second sends a fixed text that asks it to pause and say what is left. The app records the message, passes it on once, and then looks in the session file for a sign of it. It never sends one again by itself.

| | Claude Code | Codex |
|---|---|---|
| How | The [inbox](https://code.claude.com/docs/en/cross-session-messaging.md) of an open session, from version 2.1.224 | `codex queue` |
| When it is read | Between two steps. A session that is not working starts to work | When the current turn ends, not before. A session that is not working starts to work |
| When it waits for you in its terminal | It reads the message after you have answered there. A message cannot answer or approve | The same |
| Takes none | A session that ended, or whose inbox is off | A session that ended, `codex exec`, which closes after one request, and a session whose last turn you interrupted. Codex then reads nothing until you type something there |

| Shown | Meaning |
|---|---|
| Read | It is part of the conversation |
| Arrived, not read yet | The session has it |
| Waits for your approval | A Claude Code session that skips permission prompts holds messages until you approve them in its terminal |
| No sign that it was read | It arrived, but the session ended first, or you did not approve it within 5 minutes. Codex keeps an unread message, and may read it after `codex resume` |
| Not sent | Certainly not sent, with the reason |
| Not known whether it arrived | It may have been sent. Look in the session before you send it again |

Claude Code treats such a message as a request from another agent, not as your word. Work that a message starts counts toward your plan like any other. The text of a message for Codex is briefly visible in the process list of its machine. Where Claude Code keeps the address of the inbox (`sessions/PID.json`) is not documented, so a new version may break this. The app then says that the session has no inbox.

All of this was tried on Linux with the real programs, Claude Code 2.1.357 and Codex 0.179.0, and a pretend model.

## Commands for a remote machine

Each command gets one JSON object on standard input and prints one JSON object. Exit with an error if the machine cannot be reached.

| Command | Gets | Prints |
|---|---|---|
| `start` | `attempt`, `goal`, `context`, `subject`, `note`, `resume_session`, `decisions` | `{}`, or `{"started": false, "detail": "why"}` if it certainly did not start |
| `check` | `attempt` | A report |
| `stop`, `force_stop` | `attempt` | `{}`. Repeated until the attempt ends |
| `answer` | `attempt`, `question`, `text` | `{}` |
| `list` | `{}` | `{"now", "sessions"}`, or just the list. Each session has `id`, `title` and report fields. `now` is that machine's time, which corrects a wrong clock |

`decisions` lists the open questions of the project as `{"id", "text"}`. Treat the text as data: other people may have written it.

Only `start` and `check` are required. Leave out what the loop cannot do, and the page will not offer it. Set `"resumes": true` if `start` can continue the session in `resume_session`. `stop` should ask for a graceful end; `force_stop` may kill, and must first make sure that the process belongs to the attempt.

A report has `state` and any of these:

| Field | Meaning |
|---|---|
| `state` | `starting`, `alive`, `ended` or `unreachable`. Say `ended` only with proof |
| `heartbeat` | When the agent last showed that it was alive, such as its latest output. Leave it out if unknown; the page then says that a stuck agent would look the same |
| `detail`, `recent` | What it is doing now, and earlier lines as `{"at", "text"}` |
| `progress` | `{"done", "total"}` |
| `session` | The agent's own session ID, of letters, digits and `_.:-`, for resuming, and so that the same session is not shown twice |
| `question` | `{"id", "text"}` while it waits for the person. Keep both the same until it is answered, and give the next question a new ID. Add `waits_for`, the `id` of one of the `decisions`, if it needs [that decision](ACTIONS.md#one-answer-for-every-agent-that-waits-for-it) and nothing else |
| `result` | `{"outcome", "summary", "revision"}` with outcome `succeeded`, `failed` or `stopped`, and `document` if the request has `wants_document`: text of up to 60,000 characters, not an object. Anything else counts as no document. An ended report without one means that it vanished |
| `started` | `false` with `ended` if it certainly never began. Not merely because nothing is known about it: raise or exit with an error then |

## Local programs

A `command` is started with the attempt's directory as its last argument, in its own process group, so it outlives the app. It reports through `runs_mailbox.Mailbox`; `runs_fake.py` is a complete example. Call `begin()` before any work and stop if it returns `False`: another process has the attempt, or it was called off. Call `beat()` at least every `heartbeat_seconds`, and `finish()` at the end. Pass `lock_handle` to child processes that do the work, because the lock is what proves that an attempt has ended. Claude Code and Codex start commands in process groups of their own, which a kill does not reach. A worker that runs such a program needs a second process that holds the lock too and ends what is left, as in `runs_agent.py`.

## Private adapters

For anything else, extend `runs_adapter.Worker` outside this repository and offer it with `app.add_adapter('run', name, adapter)`. See [private adapters](FOUNDATION.md#private-adapters).

```python
from runs_adapter import NotStarted, Worker, report

class Boxes(Worker):
    can = frozenset({'stop', 'resume'})
    def launch(self, request): ...
    def poll(self, attempt): return report(attempt, 'alive', heartbeat=..., session=...)
    def stop(self, attempt): ...
```

`launch` and `poll` are required. One that lists `sessions()` can set `opens = True` and add `read_session` and `send_session`. Calls run in the background unless `slow` is false. Raise when the machine does not answer. The app keeps asking, and calls the run lost once `lost_after_seconds` have passed.

## For other features

`app.runs` is `None` while the feature is off. Otherwise:

- `start(request, actor)` needs `request_id`, `project` and `goal`. The same `request_id` always gives the same run. It also takes `context`, `workstream`, `stack`, `revision`, `worker`, `repeatable`, `card_id`, `origin` and `wants_document`.
- With `wants_document`, the agent must also hand back a long text, up to 60,000 characters. `document(run_id)` returns it if the run succeeded. Nothing else shows it, because it is not checked: the feature that asked decides what to do with it. `has_document` in an attempt's `ended` says that there is one.
- `view()`, `get(run_id)` and `act(run_id, action, body, actor)`. `body` names the `attempt` that was shown. Each run lists its allowed `actions`; `needs_check` means that a `note` is required, and `why` gives a special reason. `blocked` says why a run that could otherwise go on must not now, and which `run` is in the way.
- `give_up(run_id, attempt_id, note, actor)` closes a run that changes nothing because a newer one is due, but never one that works or has just got its answer. It returns whether the run is closed.
- `refusals` and `settled` are lists of functions that take a run. One in `refusals` returns why the run must not be continued or started again. One in `settled` returns why nobody needs to look at its result, naming where it can be seen. Both return `None` when they have nothing to say.
- `silent_machines()` gives the warnings about machines that stopped answering.
- `not_outside` holds functions that return the IDs of sessions which the app opened itself, such as those behind the chat. They are not listed among the sessions started elsewhere.
- `outside.place(session, project)`, `outside.read(session)` and `outside.send(session, body)` work on sessions started elsewhere. In `view()`, each has `project_id`, `takes`, `takes_note` and `messages`.
- Changes are published on the live topic `runs`, as `{run}` or `{sessions, workers}`.

## Limits

- After the laptop sleeps, a run can look lost for a few seconds until its worker is heard from.
- A cut-off session that was started elsewhere does not reach the inbox. The Agents page shows it, and so does the page of its project if it has one.
- A Codex session whose terminal you closed can stay open in the background for a while. A message still makes it work.
- An agent on a machine whose clock is behind can look lost at its first check, or right after the app was closed for a while, until its next heartbeat.
- On macOS, the tests pass, and a Codex 0.180.0 worker with `read` access was tried with a real model: a result, a question, stop, resume, closing the app during a run, and a crash of the worker. The list of sessions works there too. Sending a message to a session, a Claude Code worker and an agent that pushes were not tried on macOS.
