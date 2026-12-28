# Command Center

A local app for one person who runs several projects with coding agents. It shows what needs you now across projects, follows pull requests and agent runs, and records what you decide. Everything it stores stays in files on your machine.

It is a prototype. Every example in this repository is invented; your own projects live outside it.

Requires Python 3.10+ on macOS or Linux (the journal uses POSIX file locking). The `python3` that comes with Apple's command line tools can be 3.9, so on a Mac check `python3 --version` first. If it is too old, install a newer one from [python.org](https://www.python.org/downloads/) or with `brew install python`. Uses the standard library; no install or build step.

## Try the demo

```sh
python3 -E -S -B tools/prepare_inbox.py --output .demo
python3 -E -S -B dashboard.py --inbox .demo/inbox-config.json --port 8765
```

The demo follows a fictional astronomy club preparing an offline field guide: six Today items, three on Watch and one held back. They include a decision due in two hours, an approved pull request whose build fails, and two pull requests waiting for an absent reviewer. Its clock, people, observations and reserved example links are invented. The Chat page stays off until you name a provider; see the [main chat](docs/CHAT.md). Individual policy cases live in separate regression fixtures.

Open http://127.0.0.1:8765/. Preparation creates new synthetic project states and refuses to overwrite an existing directory. Later starts need only the second command. Stop with Ctrl-C. Add `--as-of 2044-09-16T17:00:00Z` to replay a different time.

For the single-project interface with local synthetic operations:

```sh
python3 -E -S -B dashboard.py --data .state --port 8766
```

## Use it for your own work

```sh
python3 -E -S -B tools/new_project.py trail-maps --title "Trail maps" --objective "Every trail has a map" --inbox ~/my-projects/config.json --actor "Your name"
python3 -E -S -B dashboard.py --inbox ~/my-projects/config.json
```

The first command creates an empty project and a configuration file beside it. Run it again, without `--actor`, to add another project. Nothing existing is replaced. Keep the folder outside this repository.

A new configuration has only the project, an empty signal file, Today and a chat page that is still off. To have agents keep your pull requests moving, continue in this order, and restart the dashboard after each change to the configuration file:

1. Add your pull requests with a [`sources`](docs/SOURCES.md#configure-it) section, and your GitHub login to `actor_aliases`.
2. Add a worker that can run agents with a [`runs`](docs/RUNS.md#configuration) section. For goals it must be [able to push](docs/RUNS.md#an-agent-that-can-push), which needs more than `"access": "edit"`. The Goals page does not exist without a worker.
3. Open Goals and [set a goal](docs/GOALS.md).
4. Open Schedules and add [a daily brief](docs/SCHEDULES.md) of each project, or anything else an agent should do at set times.

[A complete configuration](docs/CONFIGURATION.md) shows a file with all of this in place, to copy and adapt. These are the sections you can add:

| Section | What you get | Needs |
|---|---|---|
| [`sources`](docs/SOURCES.md#configure-it) | Your pull requests, their reviews and failed merges | `gh`, signed in |
| [`runs`](docs/RUNS.md#configuration) | Agents on this machine and others: start, watch, stop and recover them | Claude Code or Codex, or commands you already have |
| [`chat`](docs/CHAT.md#turn-it-on) | A main chat that knows the current state | Claude Code or Codex, signed in |
| [`goals`](docs/GOALS.md#guardrails) | Different default limits and worker for goals. Goals work without this section | The three steps above |
| [`extensions`](docs/FOUNDATION.md#private-adapters) | Your own adapters for other tools, kept outside this repository | A Python module you write |

For a large stack that you have to explain to its reviewers, let an agent [write a brief on it](docs/STACK-BRIEFS.md).

To see who is waiting for what across owners, add each owner's [plan](docs/CONTRACT.md#merge-order) to the project.

## Test

```sh
python3 -E -S -B -W error::ResourceWarning -m unittest -v
```

The suite includes a static import guard for standard-library and checkout-local imports; it is a dependency check, not a sandbox for arbitrary code.

Tests use temporary synthetic state and require no accounts, saved journals or external services. A deterministic fake-worker safety replay is also available: `python3 -E -S -B replay.py demo`.

The suite also tells one short simulated story of each kind, in which scripts play the person, reviewers, agents and code host. [Simulated days](docs/SIMULATION.md) explains how to run hundreds, which finds what gets stuck when things go wrong together.

## Boundaries

The app never merges, deploys, approves or messages anyone, and its sources only read. With a GitHub source it reads the pull requests you listed through `gh`, by itself while it is open. Acting on a card [saves your decision](docs/ACTIONS.md) and sends nothing, except an answer to an agent or goal that asked.

Agents are different: they are the programs you configured, with the access you gave them. One starts when you start it, when you let the chat start runs for a project, when a [goal](docs/GOALS.md) you set needs a step that its limits allow, or at the times of a [schedule](docs/SCHEDULES.md) you added. Agents working for a goal may push to its branches.

Changing a project from its page is off unless its configuration entry has `local_operations`. The command above turns it on for the projects it creates.

In the signal file, only an explicit, newer resolution of exactly the same decision clears an ask, and putting an old file back brings back its asks. Observations do not have that problem: the latest read counts. Code merged, review readiness and observed rollout remain independent; this is not a release executor.

See the [foundation](docs/FOUNDATION.md) for how the modules fit together, the shared contracts and where data is stored. The [project contract](docs/CONTRACT.md) and [inbox contract](docs/INBOX.md) cover those two areas. The app is for one user on localhost and has no sign-in. Goals and schedules move while it is open. For the time when it is closed, [macOS can keep it open or run what is due](docs/SCHEDULES.md#while-the-app-is-closed).
