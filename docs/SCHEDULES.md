# Schedules and daily briefs

A schedule starts an agent at the times you set. Its first use is a daily brief for each project: the one thing to do first today, up to four for the week, where the project stands, and links to the facts behind it.

## Try it

This uses an invented project, a pretend code host and a stand-in agent. No model is called and nothing leaves the folder.

```sh
python3 -E -S -B schedules_demo.py prepare .demo/schedules
python3 -E -S -B dashboard.py --inbox .demo/schedules/inbox-config.json
```

Open http://127.0.0.1:8765/schedules, add a brief, and choose **Run now**. The brief appears on the project's page.

## When something runs

The Schedules page appears once a [worker](RUNS.md#configuration) is configured. It shows when each schedule last ran, when it runs next, and what it missed. You can run one now, pause it, change it or remove it.

Times are the computer's own: once a day on the days you choose, or at an interval from 15 minutes to 7 days.

| Situation | What happens |
|---|---|
| The computer slept or the app was closed at the time | The run starts late, until halfway to the next time. A brief for 8:30 every day still starts at 11:00, but not at 21:00 |
| Too late, or set to be skipped when late | It counts as missed, and the page says why. With “skip”, that is after 15 minutes |
| Several times passed | Only the newest one runs. The others are one missed entry |
| The last run is still going | The next waits for it, then counts as late or missed. A brief that is lost, waits for an answer or does not stop when asked is given up when the next one is due, because it changes nothing. If you answer just before that, it goes on and the next one waits |
| You pause and resume | What came due in between is neither run nor counted as missed |
| You travel | Times follow the computer's clock. A day that was dealt with does not come again |
| Summer time begins or ends | A time that is skipped runs an hour later by the new clock. One that comes twice runs the first time |
| It cannot start, for example because the note is too long | Nothing is retried until the next time. A card in Today says so |

**The same time never starts twice.** The app records that a time is taken, in one transaction, before it starts the agent. The agent's run has an ID made from the schedule and that time. So a restart, a crash in between or a second program finds the first run instead of starting another. After a crash the start is tried again for 10 minutes.

A run that failed has its card in Today until a newer run of the same schedule succeeds. What a run found stays in Watch for a day in the same way.

If the clock was once far ahead, what happened then does not hold up the times before it.

## The brief

**What the agent gets.** A numbered list of what the app knows about the project: open inbox cards, goals and the next steps in the merge order. Sources that were last read more than 10 minutes ago are read again first. It also gets your note, the last brief's status, and the asks found earlier. In your note, say where else to look, such as chat rooms or a ticket board, and what matters to you.

If an earlier agent asked you something and then wrote no brief, for example because it crashed, the next one gets that question with your answer. If all of it does not fit, the least pressing facts are left out first. An answer that still does not fit is marked as cut, and the brief should say so. Words that you type after a question has gone stay on the page, marked as not sent. If they still matter, put them into the schedule's note.

**What it may say.** It picks items by their number and gives a reason for each. The page shows the item's title, link and state as they are now, not as the agent described them. So an item that you dealt with is crossed out. A card that needs you now, and did not when the agent got its facts or has changed since, is listed below. If the agent put nothing first, or you have dealt with that, the first card of your inbox stands beside it. The status sentences, the choice and the reasons are the agent's own, and the page says so.

**Where it comes from.** Under each brief: when it was written, how many facts it was given and when, how old each source was, and what the agent says it read elsewhere. Nothing checks that last part.

Without a brief, or once it is more than a day old, the page shows what the app itself would put first, in the order of the inbox. An old brief stays below, folded. If an answer holds no brief, the page says so and keeps the one before it.

### Asks that the app cannot see

The agent can report an ask that it found in a place the app does not read. It needs the exact address and the words that ask for it. Each becomes an inbox card that says an agent found it and may have misread it, with a link to the source and the quote.

- **No duplicates.** The same address with a similar title or quote is the same ask, in whichever project it was found first. Links to one message that differ only in what they add count as the same address if the quote is the same. A different ask at that address, such as a second one in the same ticket, gets its own card. An address that something open in the inbox already has is left out, and the page says so. A brief may add five.
- **It is yours only if the words clearly ask you.** Otherwise the card is in Watch, and says that it is not known who has it.
- **Only you close it.** What the next brief does not mention stays open. If the agent thinks that an ask is settled, the card asks you to check, and stays where it was. Once you marked it done, it comes back only if the agent says that it changed and quotes the words. Other new words at that address get a card of their own.
- **Its words are someone else's.** The quotes and the agent's doubt are shown only as quotations on the card. They never reach another agent or the chat, and neither does anything else that a brief's run says in its own words: the chat gets a pointer to the page instead. The one exception is a question that you answered, for the next brief. The title and the name of who asks do reach an agent that you start from the card, in the wording of the agent that found it. The card shows both first.
- **Links** are only made to hosts in `allowed_link_hosts`. For others the card shows the address as text.

### A worker for briefs

A brief only reads, so give it a worker that cannot change files. A brief that names no worker takes the first one with `"access": "read"`, and the form warns if there is none. Asks need a tool that can search the other place. Name each reading tool of an MCP server that is already set up for that folder. This works with Claude Code and Codex:

```json
{"name": "reader", "where": "Laptop", "agent": {
  "provider": "claude", "access": "read", "cwd": "/home/mira/agents/reader",
  "allow": ["mcp__chat__search_messages", "mcp__tickets__get_ticket"]}}
```

Name single tools, not the whole server, which may also be able to send. What the agent reads was written by others and may try to mislead it. It is told to treat that as information, but only its permissions limit what it can do. `"access": "read"` does not take away [what your own settings allow](RUNS.md#what-read-allows).

If all your briefs start at the same time, that many agents run at once. Give them different times if that is too much.

## While the app is closed

Schedules move while the dashboard is open. On macOS, `launchd` can help in one of two ways. Each command prints a job, which you save and load yourself:

```sh
# Keep the dashboard itself open, from login on and after a crash
python3 -E -S -B schedules.py --inbox CONFIG launchd --dashboard 8765 > ~/Library/LaunchAgents/command-center.dashboard.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/command-center.dashboard.plist

# Or only start what is due, every 5 minutes
python3 -E -S -B schedules.py --inbox CONFIG launchd > ~/Library/LaunchAgents/command-center.schedules.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/command-center.schedules.plist
```

To remove one, run `launchctl bootout gui/$(id -u)/command-center.schedules` (or `command-center.dashboard`), then delete the file.

- `launchd` does not wake the computer. After sleep it runs the second job once, and then the rules above decide.
- The job uses the `PATH` of the terminal where you printed it, so print it where `claude`, `codex` and `gh` work.
- macOS may refuse such a job access to `~/Documents`, `~/Desktop` and `~/Downloads`. Keep the configuration and this folder elsewhere.
- With the second job, a finished brief is added to the page at the next round or when the app opens.

Anywhere else, let your own scheduler run `schedules.py --inbox CONFIG run-due`. It may run beside the open app. `schedules.py --inbox CONFIG list` shows every schedule.

## For other features

`app.schedules` is `None` when no worker is configured. Refusals are an `HttpError`.

```python
app.schedules.create(dict(request_id=..., project=..., kind='brief', times=dict(at='08:30', days=['mon', 'tue'])), actor=...)
app.schedules.act(schedule_id, action, body, actor=...)     # run_now (request_id), pause, resume, change, remove
app.schedules.view()
schedules.project_brief(app, project)                       # /api/brief/{project}, also without a worker
```

- `kind` is `brief`, one for each project, or `run`, which needs a `goal`. Both take `title`, `note`, `worker` and `if_missed` (`run` or `skip`). `times` is either `at` with `days`, or `every_minutes`. A `run` may be `repeatable`.
- The live topic `schedules` carries `{"schedule": ID}` when one changes.
- The inbox gets a `request` from source `briefs` for each ask, and a `work` item from source `schedules` for each schedule that could not start.

`schedules_state.py` works out when a schedule is due and what its events add up to. `schedules_brief.py` holds what the agent is told and reads its answer. `schedules.py` records, starts and serves.

## Limits

- Tried with stand-in agents only, not with a real model. How well a real one follows the format is unknown. An answer without any of the marks is shown as plain text.
- The `launchd` jobs were not tried on a Mac.
- An ask that is asked again elsewhere, at another address, becomes a second card. One that you settled and that is asked again at the same address in exactly the same words is not noticed.
- A scheduled run is about a whole project, not one code stack. For a stack of pull requests, set a [goal](GOALS.md).
