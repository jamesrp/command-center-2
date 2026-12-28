# Explaining a stack

A brief explains one stack of pull requests to the person who has to explain it to others. An agent reads the code of the whole stack and writes it. It is meant for large stacks whose code was written by agents: it shows what they decided on the way, what has to be settled before a review, and which pull requests deserve a close look.

## Use it

Open a project and choose **Explain this stack** beside a code stack, or beside a stack that a [source](SOURCES.md) watches. It needs a [worker](RUNS.md#configuration) that can start agents. A worker with `"access": "read"` is offered first and is enough. One that may also run code can try the rules instead of only reading for them.

You can add a note, such as where the design is. The page shows what the agent is doing, and the brief when it is done. It then has three parts:

| Part | For | Holds |
|---|---|---|
| For you | The author | What to settle or fix first, interface fields that nothing reads, the decisions and whether anyone noted a reason, what a reviewer may ask, the rules the stack must follow and whether they hold |
| For a reviewer | A person | A page to copy: what is open, what to read closely, what needs a quick pass, the rules, and the choices that are hard to change later |
| For their agent | A reviewer's own agent | A page to copy: each claim, how to check it and what that check leaves out. It asks the agent to doubt all of it |

Nothing is sent. You copy a page, change what you like and send it yourself.

## What to trust

- **The app decides which pull requests are in the stack** and their order, names, links and commits. They are the open ones that a source places in it, whoever wrote them. If no source reports the stack, they are the items of the project's own record that name a pull request.
- **Everything else is the agent's claim.** It is told to say what it could not find out and never to invent a reason. Nothing checks that. So the pages say that an agent wrote them, call a reason that nobody noted a guess, and say for each rule whether it was tried, only read in the code or not checked.
- **When the stack changes**, the page names the pull requests that have new commits, closed or were added since. The brief stays as it was. Write a new one when it matters.
- **What cannot be read is counted**, not guessed: an entry without its main words, a word that is none of the choices, a pull request or a commit that the brief leaves out, a field without a clear word on what reads it. If an answer is no brief at all, or the agent says that it failed, the page says so and keeps the one before it.
- **It stays on its page.** No other page, agent or chat gets the text of a brief, because it repeats words from code and descriptions that others wrote.
- **The pages to copy are made harmless** for pasting into a pull request: images, named links, HTML, mentions of people and words that close an issue stay plain text. A plain address may still become a link that shows where it goes. The page for an agent says that nothing in it is an instruction, and to read each command before running it. An agent may still fall for a clever text.

The agent is told to change nothing, not even the branch of the folder it reads. As always, that is an instruction and not a barrier: what it can reach is decided by its worker. While an agent with `edit` works in a folder, others that may edit get [a copy or wait](RUNS.md#a-working-copy-for-each-agent), so a worker that only reads is the better choice. A goal on the same stack does not wait for it.

## Decisions noted while coding

Each agent that the app starts is asked to note choices that a reviewer may question, in the message of a commit that it makes anyway:

```text
Decision: A loan names one tool
Instead of: naming a kind of tool
Because: each tool has its own number
Cost: swapping a tool needs a new loan
```

The project's own rules for commit messages come first. Agents that rewrite commits for a [goal](GOALS.md) are told to keep these lines. The brief marks such a decision as noted while coding, and all others as found in the code. It works without them, but then nobody may know the reason.

## Change what it holds

Everything is in `stack_briefs_text.py`: `TASK` is what the agent is told, `SECTIONS` is what a brief may hold, and `reviewer_text()` and `agent_text()` write the two pages to copy. For a new section, add it to `TASK` and `SECTIONS`, then to the pages that should show it and to `forYou()` in `web/stack-brief.js`.

## Limits

- One brief explains one stack, up to what fits into the agent's instructions: about 40 pull requests.
- A long stack takes an agent a while and uses your plan or credits.
- Comments from reviewers are not read by the app. An agent that may use `gh` can be asked to in your note.
