# Simulated days

Scripts play everyone who uses or feeds the app: the person, reviewers, agents, their machines and the code host. The real app runs in between, with its real store, files, rules and routes. No model is called, nothing leaves the computer, and all names and pull requests are invented.

A story has two halves. First comes trouble, such as failed merges, dead machines or an app that is killed in the middle of a write. Then all is calm: machines answer, reviewers review, and the person deals with every card in Today. Whatever still does not finish is reported as stuck.

## Run it

```sh
python3 -B -m simulation.run --seeds 1-40            # every kind of story, 40 seeds each: about 10 minutes on 4 cores
python3 -B -m simulation.run kills:3 -v              # one story again, told while it happens
python3 -B -m simulation.run --show simulation-results    # the summary of the last run
python3 -B -m simulation.servers --seeds 1-24        # real servers that are killed while two browsers use them
```

The normal tests run one short story of each kind (`test_simulation.py`). Do the long run after a change to goals, runs, actions, the inbox or sources, also with seeds that nobody has used yet, such as `--seeds 5001-5040`.

A kind and a seed tell the same story each time on the same version of the app. After a change to the app or to the simulator, the same seed can tell another story, so a finding that is gone is not proof of a fix. Write a normal test for the fix.

`simulation-results/KIND-SEED.txt` has the text of each story with a finding. A line with `!!!` marks the moment. Times are in minutes from the start. `--app FOLDER` uses another checkout, for example to see whether an older version had the same problem.

| Kind | What it stresses |
|---|---|
| `smooth` | A stack with a goal, and nothing goes wrong |
| `failed_merges` | Main keeps moving, so merges fail. Some repairs are trivial, some are not |
| `fixes_alone` | No goal, and the app repairs trivial merge failures by itself |
| `reviews` | Requested changes, reviewers who are away, approvals lost to a push |
| `questions` | Agents ask, often what a colleague also asks the person |
| `briefs` | Scheduled briefs, a sleeping laptop, agents that fail |
| `orders` | Plans of two people that depend on each other |
| `dead_boxes` | Machines go away. Agents crash, hang or never start |
| `kills` | The app dies before, in and after its writes |
| `disorder` | Late, repeated and mixed-up news, and a code host that does not answer |
| `everything` | All of it, with two copies of the app on the same files |
| `lists` | Lists of steps that agents build one after the other, while machines, agents and the app fail |
| `by_hand` | No goal: agents started from cards, work put off |
| `beside` | A goal looks after a part of a stack, and the person starts agents from cards for the rest |

## What is checked

A check never asks the app whether it is right. It compares what the app shows or does with what is true on the pretend code host, in the agents' folders and in the person's memory. Time counts against the app only while it could have acted: it is open, the computer is awake, and what it needs can be reached.

- A goal notices a merge, and a failed one, within 200 seconds.
- An answer that the app accepted reaches its agent, and no other question. (`servers.py` also checks that it arrives once.) It also reaches agents that wait on the same question in that project. In another project it is offered and never passed on by itself.
- A stop that the app accepted reaches its agent.
- An agent or a goal that waits for the person has a card, and a goal does not say that an agent works when none does.
- No attempt starts twice, and no schedule starts twice for one time or not at all.
- No two agents work on one branch, or on stacked ones if a goal started one of them.
- Nothing merges unless the person, or the code host at their request, asked for it.
- No card offers a merge into a branch that has ended, a fix for what is fixed, or anything about finished work. The merge order offers nothing whose prerequisite is open.
- A goal does not give up on work that no agent has begun, unless nobody could know that.
- In the calm half no press keeps failing, and the app never calls its store busy when it is not.
- Nothing ends in an unexpected error.

## When something is found

First read the story. The scripts can be wrong too: a new kind of card that the scripted person does not know (`people.py`, `handle`) makes a story look stuck, and so does a request to the code host that it does not answer (`host.py`, `Reader`). Teach it to them in the same change.

| File | What is in it |
|---|---|
| `host.py` | The code host, which knows the truth about every commit |
| `world.py` | The clock, and how the app runs on it |
| `story.py` | A story from beginning to end, and most checks |
| `people.py` | The person and the reviewers |
| `agents.py`, `adapters.py`, `extension.py` | Agents, their machines, and how the app reaches them |
| `scenarios.py` | What happens in each kind of story |
| `run.py` | The long run and its summary |
| `servers.py`, `servers_agent.py` | Real servers, agents as real processes, and real time |

`world.py` replaces the app's clock, threads and thread pools, so it depends on names inside the app. If one of them changes, `install()` or `round()` has to follow.

## What it does not cover

- The pages themselves, the chat, the real Claude Code and Codex, real GitHub, and SSH.
- Threads: the app's rounds run in turn, in a random order. `servers.py` covers real threads, but only for agents and their questions.
- A card that misleads and does no harm, because the scripted person does what the cards say.
- Speed. Repeated reads of the store are answered from memory, which `SIMULATION_PLAIN=1` switches off.
