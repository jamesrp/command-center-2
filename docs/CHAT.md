# Main chat

A place to ask anything and get work started. It sits beside the dashboard and uses the same saved state, so nothing important lives only in the conversation.

## Turn it on

The chat runs the official Claude Code or Codex program that is installed and signed in on this machine. It stays off until the configuration file names one:

```json
{"chat": {"provider": "codex"}}
```

| Setting | Meaning |
|---|---|
| `provider` | `claude` or `codex` |
| `command` | How to start it, if it is not [found](RUNS.md#where-the-program-is-found). A list, such as `["/opt/tools/claude"]` |
| `cwd` | The folder it works in and whose settings it loads. Default: the folder of the configuration file |
| `model`, `args` | Passed to the program |
| `allow` | Claude only: extra permission rules, such as `["Bash(git log *)"]` |
| `warm` | Start programs before they are needed. Default true |
| `max_live` | How many conversations keep a program running. Default 4. The one used longest ago is closed first, and work it still had in the background ends with it |

The program loads your own settings, hooks and tool servers, as it does in a terminal. Check that your plan allows running it this way. Claude Code run with `-p` uses whichever account or API key it is signed in with.

## What it knows and may do

Each message carries a short summary of the current state when that has changed. For more, the model calls these tools, served by the app itself at an address that needs a token:

| Tool | Effect |
|---|---|
| `overview`, `project`, `merge_order`, `inbox`, `list_runs`, `get_run`, `list_goals` | Read |
| `remember` | Saves a note that later conversations see |
| `start_run` | Starts an agent run if you allowed that for the project. Otherwise it asks you with a card |
| `act_on_run` | Asks you, every time, before it answers, stops, resumes or restarts a run. To repeat work that vanished, it must say what was already done |
| `act_on_card` | Asks you before it answers, finishes, puts off, declines or hands off an [inbox card](ACTIONS.md), or starts an agent on it. If the card changes before you approve, nothing happens |
| `set_goal` | Asks you to approve a [goal](GOALS.md), with its pull requests and every limit spelled out. A goal for a code stack also covers your pull requests that join it later. Agents then push within those limits without asking again. For work in several steps, it shows you the list, and agents do one after the other once you approve |
| `act_on_goal` | Asks you before it answers, pauses, resumes or stops a goal, or tells it that a merge failed. If the goal changes before you approve, nothing happens. It can have a goal look again without asking |
| `suggest_direction` | Asks you to accept a new aim or new guardrails |

"Direction and limits" on the page holds each project's aim, its guardrails and whether the chat may start runs without asking. A project uses the choice for all projects until you set its own. Only you can change it. If it changed elsewhere while you were writing, for example in another tab, saving is refused, and the page shows what changed. A suggestion that you approve cannot replace words you wrote after it was made. Guardrails are instructions to the model. The permission to start runs is checked by the app.

Claude runs in `dontAsk` mode: anything that neither its own rules nor `allow` permit is refused. Codex runs in its read-only sandbox, which limits commands and not the tools of your plugins and tool servers. Commands that your Codex rules allow run outside it. Local programs can call the app's address, so a model that you allow to run any shell command could also press the app's buttons. Keep `allow` narrow.

The app gives the model no way to merge, deploy or message anyone. Your own settings and tool servers still apply, so what you allow there stays possible here. Text from outside sources can reach the model, which is why it cannot widen its own limits.

## Agents that do the work

The [Agents page](RUNS.md#claude-code-and-codex-on-this-machine) runs Claude Code or Codex for a goal, and the chat can start such runs. The side panel on every page lists the agents at work and the other chats. The model also sees the latest five that ended.

## Speed

A new program loads settings and waits for its tool servers before it answers. So each conversation keeps its program running, and one spare waits for the next new chat. A message then goes straight to a session that is ready.

Measured on Linux with Claude Code 2.1.356 and a local stand-in for the model, from sending to the session being ready:

| Case | Seconds |
|---|---|
| New program, no tool servers | 0.65 |
| New program, one tool server that takes 8 s to start | 8.1 |
| New program, one tool server that never starts | 30.1 |
| Program already running, in any of these cases | 0.02 |

On a Mac with Codex 0.180.0 and a real model, the first words of an answer came after 1.3 seconds in a running session.

The time the model takes comes on top. Point at the time under an answer to see how long its first output took, and how much of that was starting up. A slow answer shows it at once. To see where a slow launch spends its time on your machine:

```sh
python3 -E -S -B tools/time_agent.py claude
```

For Codex this asks no model anything. Claude Code opens its session only when it gets a message, so the tool sends one short question and ends the program as soon as the session is ready. Add `--answer` to time real answers too.

## When something goes wrong

- A message is saved before it is sent, and a reply when its turn ends. Sending the same message ID twice sends it once.
- If the app stops during an answer, the text so far is kept, and that message and any waiting ones get a button to send them again. Nothing is resent automatically, because work may already have started.
- After a restart the conversation continues in the same session. If that session is gone, a new one gets the end of the saved conversation.
- If the program crashes, the text so far is kept with the error, and the next message starts a new one. If it had not yet taken the message, the app starts another program and sends it there.
- Work that the program left in the background can report later. That becomes a message of its own.
- Messages sent during an answer wait, and go in together when it ends.
- An approval that was cut short can be repeated. Nothing is done twice. An approval for a goal that was cut short is not repeated. The chat tells you to look at the goal instead.

## Code

| File | Part |
|---|---|
| `chat_agents.py` | Drives either program and turns its protocol into one set of events. Usable without the chat |
| `chat_sessions.py` | Running programs, turns, queue, saved replies |
| `chat_state.py` | Direction, notes, proposals and the state summary |
| `chat_tools.py` | The tools and the standing instructions |
| `chat.py` | Settings and routes |
| `chat_test_worker.py` | A stand-in for both programs, for tests |

The page follows the `chat` topic of the shared live stream. `text` messages carry a position counted as a browser counts characters. `turn`, `message`, `finished` and `state` say what to show or reload.
