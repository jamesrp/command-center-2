# Foundation

What the feature modules share, and who owns which file. Change a contract here only when every module that uses it agrees.

## How it fits together

```text
sources/ ──observations──▶ store.py ──┐
runs.py ──live observations───────────┼─▶ inbox.py ──cards──▶ pages, actions.py
center.py ──project_facts.read()──────┘                            │
runs.py, actions.py ──events──▶ store.py ◀─────────────────────────┘
```

Sources report facts. Only `inbox.py` decides what a fact means for the person. Project journals keep their own format and rules; the store holds everything new.

## Files

| Area | Files |
|---|---|
| Shared | `app.py`, `clock.py`, `config.py`, `contracts.py`, `dashboard.py`, `extensions.py`, `live.py`, `needs_python.py`, `store.py`, `web.py`, `web/common.*`, this document, `docs/CONFIGURATION.md`, `README.md` |
| Inbox | `inbox.py`, `inbox_rules.py`, `inbox_signals.py`, `inbox_pages.py`, `web/inbox.*`, `tools/prepare_inbox.py`, `examples/inbox-*`, `docs/INBOX.md`, `inbox_test_fixtures.py`, `test_inbox*.py` |
| Interface frame | `shell.py`, `web/shell.js`, `test_shell.py` |
| Agent runs | `runs.py`, new `runs_*.py`, `web/runs.*`, `docs/RUNS.md`, `test_runs*.py` |
| Projects | `center.py`, `scenario.py`, `planning.py`, `merge_order.py`, `providers.py`, `replay.py`, `legacy_reader.py`, `project_facts.py`, `project_pages.py`, `tools/new_project.py`, `web/project.*`, other `examples/`, `docs/CONTRACT.md`, `test_center.py`, `test_deadline.py`, `test_replay.py`, `test_tpm.py`, `test_projects*.py` |
| Sources | `sources/`, `web/sources.*`, `examples/sources/`, `docs/SOURCES.md`, `test_sources*.py` |
| Main chat | `chat.py`, new `chat_*.py`, `web/chat.*`, `docs/CHAT.md`, `test_chat*.py` |
| Goals | `goals.py`, new `goals_*.py`, `web/goals.*`, `docs/GOALS.md`, `test_goals*.py` |
| Schedules and briefs | `schedules.py`, new `schedules_*.py`, `web/schedules.*`, `web/brief.js`, `docs/SCHEDULES.md`, `test_schedules*.py` |
| Explaining a stack | `stack_briefs.py`, `stack_briefs_text.py`, `web/stack-brief.*`, `docs/STACK-BRIEFS.md`, `test_stack_briefs.py` |
| Card actions | `actions.py`, `packet.py`, `new_commits.py`, `review_account.py`, `web/new-commits.*`, `test_new_commits.py`, `web/actions.*`, `web/packet.*`, `docs/ACTIONS.md`, `test_actions*.py` |

## Adding a feature

`dashboard.py` calls `register(app)` in each feature module. The modules for runs, sources, chat, goals, schedules and actions already exist, so filling one in touches no shared file.

```python
def register(app):
    app.page('/runs', 'runs.html', title='Agents')          # serves web/runs.html and adds it to the navigation
    app.router.get('/api/runs', lambda request: json_response(list_runs(app)))
    app.router.post('/api/runs/{run}/stop', stop)            # request.params['run'], request.json()
    app.add_observation_provider('runs', lambda now: run_observations(app.store, now))
```

- Raise `HttpError(status, message)` for a problem the person can act on. Anything unexpected becomes a logged 500. Two features cannot claim the same route.
- Copy the structure of `web/runs.html`: an empty `<div id="shell"></div>` for the side panel, then `<div class="page">` with a `header` and a `main`. The page links `/static/common.css` and loads `/static/shell.js` and its own module script, which imports from `./common.js`. Inline scripts, inline styles and `style` attributes are blocked by the content security policy.
- `app.settings(name)` with `runs`, `sources`, `chat` or `goals` returns that feature's own section of the configuration file. The feature checks its contents.
- `app.clock.now()` is the only source of the current time. `app.is_actor(name)` says whether a name from a source means the person using the app.
- Start background work from a function appended to `app.on_start`, never in `register()`. It runs only when the app is really serving, so tests and `--inspect` stay quiet.
- Append a function to `app.on_close` to clean up when the server stops, such as ending a child process that should not outlive it.
- `app.add_answer_receiver(source, receive)` passes on what the person answers to a question from that source. See [card actions](ACTIONS.md#receiving-answers).
- `app.actions.cards()` is the inbox with the person's decisions applied, and `app.actions.act()` records one.
- `app.config` is `None` when one project is open by itself with `--data`.

## Drawing a page

- Use the colors in `web/common.css` by name, such as `var(--muted)`. They change with the light or dark setting of the computer. Page styles hold only what is special to that page.
- `morph(element, html)` changes only what differs, so a live update never takes away typed text, the cursor, an open section or selected text. Give each item of a list a `data-key`. Never replace `innerHTML` under a person who may be reading or typing.
- A list of things to look at uses `.rows` with one `.item` for each: a `.row` of one line with its main action, and a `.detail` that is drawn only when open. `drawSteady()` draws such a list without moving the item that the person is on, and keeps the keyboard's place when a pressed button goes away. At the very top of a page nothing is held, so something new comes into view.
- `guardPresses()` refuses a click on a button that appeared or moved in the last 0.7 seconds, because it was probably meant for what was there before. Draw through the function it returns.
- `web/strip.js` draws a stack of pull requests as one row of colored blocks, with what the colors mean.
- `web/words.js` keeps what the person types about something that can be settled elsewhere: across redraws, reloads and visits to other pages. It never sends the words for another question, and shows them if their question is gone. If a reply was lost, it says that it is not known whether they were sent. Its `keepForm()` does the same for a form that stands by itself, such as the one that starts an agent.
- `readFailed()` and `readWorked()` say that the page could not be read, and take that message away again after the next good read.
- `lastSeen(path)` and `keepSeen(path, data)` let a page show what this tab last loaded while the fresh answer is on its way.
- `toast(text, ['Undo', undo])` confirms something without moving the page.
- `/api/shell` is what the side panel shows. Each part is `null` if it could not be read.
- `/api/find` lists what the search box (Ctrl or Cmd with K) can open. The page filters it. A question typed there goes to the chat only when the person picks “Ask”.

## Live updates

Every page shares one server-sent event stream. Do not open another: browsers allow about six connections to one server.

```python
app.live.publish('chat', dict(message=message_id, offset=120, text='...'))   # from any thread
```

```js
import { subscribe } from './common.js';
subscribe('chat', { message: data => addText(data), missed: () => reload() });
```

- `missed` runs on the first connection, and whenever messages may have been lost, such as after a server restart. Load the full state there.
- Messages are not stored. Save anything that matters first, then publish. Never publish while a store transaction is open.
- Text sent in pieces must carry its position, so a piece that is already part of the loaded state can be ignored.
- The `changed` topic reports a change to the store, a project journal or the signal file within about a quarter of a second, even when another process made it. Its data is `{"what": "store"}`, `{"what": "project", "project": ID}` or `{"what": "signals"}`.
- Nothing is sent just because time passed. A page that shows ages or due times refreshes them itself.
- The stream closes while a tab is hidden and catches up when it is shown. After more than 30 seconds, `missed` runs as well, so ages and due times are right.
- At most four windows have a stream at a time. Any others call `missed` every five seconds until a place is free, so many open windows cannot block each other.

## Private adapters

Code for one person's or one company's systems stays outside this repository. The configuration file names it:

```json
{"extensions": [{"path": "~/my-adapters/build_boxes.py", "settings": {"pool": "blue"}}]}
```

Relative paths start from the configuration file. The path is a Python file, or a directory with `__init__.py`.

```python
def register(app, settings):
    app.add_adapter('run', 'build-boxes', BuildBoxes(settings))
```

A feature reads `app.adapters('run')` or `app.adapters('source')`, and its own document says what an adapter must provide. Extensions register before features. They can also add routes and observation providers. One that fails to load stops the start with a message. An extension runs with the same rights as the app, so list only code you trust.

## Contracts

`contracts.py` checks each shape and returns a normalized copy. Unknown fields are refused. Times are ISO 8601 with an offset, stored in UTC.

### Subject

`project`, then optional `workstream`, `stack` and `revision`. Only something about a code stack has a revision, and it is the stack's own revision, never a commit. A pull request's commit is its `head` fact. So a new code revision cannot affect a question about anything else.

### Observation

Written by sources and runs. Read through `app.observations(project=None)`, which returns `(observations, problems)`. `app.stored_observations(project=None)` returns the same without asking live providers, and never raises because of the store. Both fill in `head` for a failed merge attempt that names no commit, if the pull request certainly had an earlier commit when it failed. Project facts use it, so a live provider may read project facts.

| Field | Meaning |
|---|---|
| `source`, `external_id` | Which source, and its own ID for the item |
| `version` | Should change when the facts do. Use `contracts.content_version()` unless the source has a version that covers every reported fact |
| `changed_at` | When the source says this version came to be. Optional, and does not decide which read is current |
| `since` | When the current run of identical reads began. The store fills it in; a live provider sets it when a state can come back |
| `observed_at` | When the source was actually read. Never the time a saved file was loaded |
| `kind`, `facts` | One of the kinds in `contracts.FACTS`. A fact the source did not report is `None` |
| `subject` | `None` only for `availability`, which spans projects |
| `asked` | `explicit`, `inferred` or `None` |
| `link` | `label` with a `url` or opaque `id`. Pass a URL through `config.safe_url` before showing it as a link |

There is no field for advice. Kinds are `pull_request`, `merge_attempt`, `availability`, `dependency`, `decision`, `request`, `work`, `run` and `goal`.

`store.record_refresh(source, observations, read_at=None)` stores one successful read, all or nothing. Pass `read_at` when loading an empty or saved result, so its age is honest. The latest `observed_at` is current, so loading snapshots A, B and A again leaves B current. A source that can serve an outdated copy must notice that itself, by comparing `changed_at` with what `store.observations()` holds. Changing an item's `subject` or `link` moves it without counting as news. A run's `last_heartbeat` and latest `progress` do not count as news either, and nor does a base branch that moved (`behind_base` and `base_revision` of a pull request). An item missing from a refresh stays as it was: absence is not evidence that it closed. To leave out items that the configuration no longer asks for, call `app.add_observation_filter(source, keep)`, where `keep(observation)` returns false for them. They stay in the store and come back if they are asked for again. After a failed or partly failed read, call `store.record_refresh_failure(source, message)`; the last good data stays, and `store.refreshes()` gives its age and the error.

For a pull request, `checks`, `failing_checks` and `base_revision` describe the commit in `head`, and a reviewer's `revision` is the commit they reviewed. The `at` of a `requested` one is a time before which it was not requested, if that is known. `branch` is its own branch and `base` the one it merges into, which together give the order of a stack. `behind_base` says that the base branch has moved on, so passing checks may no longer hold. `auto_merge` means it merges by itself once its conditions are met. A `merge_attempt` is the latest try at merging one pull request, from any merge system. An approved pull request with passing checks can still fail here.

- `pull_request` has the form `owner/name#41`, the same as a GitHub pull request's `external_id`, so the two can be matched.
- `head` and `base_revision` are the commits that were tried together.
- `reason` is the merge system's own words. The observation's `link` points to the log.
- Status `ended` means it stopped without merging and the source did not say why.
- There is one item per pull request. Earlier attempts stay in the store's history.

For a run, `location` names the machine and `remote` says whether it is another one. For a goal, `handles` lists the items it is already fixing (`fix`) and those that an agent may be changing right now (`working`), so the inbox does not also ask the person to fix them, `answered` lists requested changes that were answered although the reviewer has not looked again, and `choices` lists short answers that it accepts to its `question`. `result` and `result_at` tell what its agent last did without asking the person, so that they hear of it. `built` is true when that was a whole list of steps.

These facts are for features that know more than the source. Each is optional:

| Fact | On | Meaning |
|---|---|---|
| `settled` | `run` | Why nobody needs to look at the result of an ended run, in a sentence that names where it can be seen. Runs fill it in from `app.runs.settled`. It counts only for `succeeded` and `failed` |
| `found_by`, `quote`, `first_quote` | `request` | Which agent found this ask in a place that the app cannot read, the words it read there and, if those changed, the ones it read first. Those are someone else's words. Show them as a quotation, and never put them into what an agent is told |
| `doubt` | `request` | What suggests that the ask is settled, as that agent put it. Its `status` is then `unknown`. Treat it like `quote` |

### Card

Written only by `inbox.py`. A card has a specific `title`, a `lane` (`today`, `watch` or `held`), a `holder` (`you`, `other` with a name, or `unknown`), `why`, `consequence`, `evidence`, and optional `due`, `next_move`, `asked`, `uncertainty` and `details`. A held card must give a `held_reason`.

- `card_id(kind, subject, topic)` stays the same when the code revision or evidence changes.
- `evidence_key` changes when any evidence changes, including a return to an earlier state, but not when the same state is seen again. Copy `version` and `since` from the observation into the card's evidence. An action on a card records both, so the card can return when something new happens.
- The inbox provides `inbox.cards(app)`, which returns every card in rank order, including held ones. Card actions build on that function.
- Evidence that comes from a project journal uses source `project`, the `version` of the gate or dependency, and the `observed_at` of the project facts.

### Event

Written by runs (`run.*`, and `session.*` for sessions started by hand), card actions (`card.*`), projects (`project.*`), chat (`chat.*`), goals (`goal.*`), schedules (`schedule.*`), briefs on a stack (`stack_brief.*`) and the inbox (`inbox.*`). Each needs a unique `key`, a `stream` that groups the events of one item, a `subject`, `at`, `actor` and a JSON `payload`.

Appending the same key and content again returns the first event. The same key with different content raises `Conflict`. To check a condition and then write, do both in one transaction:

```python
with app.store.transaction() as tx:
    if not finished(tx.events(stream='run:' + run_id)):
        tx.append(event)
```

Record changes of state as events. A heartbeat every few seconds does not belong in an append-only table.

A `card.*` payload includes `card_id` and `evidence_key`.

### Project facts

`app.project_facts(project_id)` is the only way another module reads project state. It never raises: a missing or damaged project has status `unavailable`, a `problem` and empty lists. The projects module may add fields.

| Field | Contents |
|---|---|
| `project`, `title`, `objective`, `status`, `problem`, `observed_at` | Which project, whether it could be read, and when |
| `stacks` | One entry for each code stack: `id`, `title`, `revision`, `state` (`active`, `absorbed` or `closed`), `absorbed_by`, `owner`, `workstream`, `code_status`, `review_status`, `rollout_status`, `changed_interfaces`, `gates` and `pull_requests`. Each entry in `pull_requests` has its `id`, `title`, `intent`, `patch`, `prerequisites`, `after_merge` and `intermediate_expectation` as recorded, and the real `pull_request` or `url` it is linked to, if any. A gate also lists the `changes` its reviewer would read and the `evidence` that counts now. A stack that has ended has no gates |
| `workstreams` | `id`, `title` and `due` |
| `dependencies` | `id`, `question`, `status`, `requester`, `holder`, `answer`, `due` (a time) and `due_label` (the project's own words) |
| `merge_order` | `remaining` (how many are left), `problems` to settle between plans, `next`, `held`, and more described below. Absent when the project is unavailable |

Every gate and dependency also has a `version`. It changes only when that item does and never repeats.

`merge_order` covers every stack and every owner's plan. `next` lists only what nothing else holds back.

| Field of a row in `next` | Meaning |
|---|---|
| `ref`, `title`, `owner`, `unblocks` | Which item, whose it is, and how many others wait for it |
| `step` | `review`, `merge`, `fix_checks`, `fix`, `write`, `merging` when it merges by itself, or `link` when its pull request is not known, so neither is what it needs. A step of `merge` with `checks` still `pending` waits for them. Ignore a step you do not know |
| `people` | Everyone the step waits for. `person` is the same as one text |
| `status`, `checks`, `blocker`, `note` | What is true now, what stops it, and what is worth knowing |
| `pull_request`, `source`, `observed_at` | The source's item ID, and which source gave the status and when. `source` is `None` when a person typed the status |
| `version` | Changes with what the row says or the facts behind it, and does not repeat when an earlier state returns |

`held` lists the items with a pull request that must not merge yet: `ref`, `version`, `title`, `pull_request` and `url` as above, `waits_for` (how many items come first), and `waiting_on`, up to three of those with `ref`, `title` and `unknown`, which is true when no source reports on that work, so it may have merged. `unsettled` is true when one of the `problems` is about the item, or when it waits for work that waits for the same pull request in another place.

`problems` lists what must be settled before the order is reliable, and `problems_version` works like `version`. `disagreements` lists typed statuses that a source contradicts. `unread` says why stored observations could not be read; the plan then stands as it was typed. Observations never change the version of a gate or dependency.

## Clock

Without `as_of` in the configuration the app uses the real time. With it, or with `--as-of`, the app replays that fixed time. Tests move a replay forward with `app.clock.advance()`.

## Storage and damage

The store is one SQLite file, `command-center.sqlite3`, beside the configuration file or in the `--data` directory. `store_file` in the configuration moves it. A replay writes to `command-center.replay.sqlite3` instead, so invented times never mix with real ones. It can continue from where it stopped, but not from an earlier time unless you delete that file. Reading never creates it. Several processes may write; each waits its turn for up to five seconds, then gets `StoreBusy`, which is safe to retry.

An interrupted write is undone the next time the store is opened. A damaged store, another program's database or a newer store version is refused with a message and left unchanged. A damaged journal line is reported with its file and line number. So is a record that parses but does not make sense. Only that project becomes unavailable, and nothing is repaired automatically.
