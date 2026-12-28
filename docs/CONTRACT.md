# Project contract

Project state is an append-only local journal with rebuildable views. A project is either invented, with `synthetic: true`, or your own. Existing data is never overwritten by a different scenario, and older untyped journals are read-only.

## Start your own project

```sh
python3 -E -S -B tools/new_project.py trail-maps --title "Trail maps" --objective "Every trail has a map" --inbox ~/my-projects/config.json --actor "Your name"
python3 -E -S -B dashboard.py --inbox ~/my-projects/config.json
```

This creates an empty project and adds it to that configuration file, with changes from the page allowed. `--actor` is needed only when the file does not exist yet; it then gets the smallest settings that work. Nothing existing is replaced. Keep the file outside this repository.

An empty project needs no stacks, reviewers, dates or capacity. To follow pull requests, add each owner's [plan](#merge-order), your own included, and link its items to their pull requests. Set up a [source](SOURCES.md) once and their statuses stay current. Add a code stack only when its code needs a launch review recorded here.

## Import an invented project

```sh
python3 -E -S -B dashboard.py --scenario examples/shell.json --data .state-new --port 8766
python3 -E -S -B dashboard.py --data .state-new --inspect
```

A scenario has `synthetic` and a `schema_version`. With `synthetic: false` it must be version 3, and may have no `workstreams` or `stacks`. Version 2 describes one code stack. Version 3 describes several, as in `examples/several-stacks.json`. Both have:

- `project`: unique `id`, `title`, `objective`.
- `workstreams`: unique `id`, `title`, optional `due`.
- `work_items`: `id`, `title`, `workstream`, dependency IDs.
- `reviewers`: seats with named `reviewer_id` and integer `generation`. A seat may serve several stacks, so replacing its reviewer affects all of them.
- `planning`: explicit clock/units, milestones, stakeholder useful-answer dates, capacity (null when no reviewer has offered a block), tasks/dependencies, contracts and optional illustrative estimates.
- `provenance`: where the description came from.

A code stack has:

- `artifact`: exact `id`, `author`, `default_enabled: false`, paper PRs, `scope_revisions` and `scope_prs`.
- `scopes`: declared IDs.
- `requirements`: exact scope/seat, `approval_type` (`paper` or `functional`) and `evidence_kind` (`static_paper` or `executable`).
- `providers`: closed local provider IDs, kind, scopes, inline JSON input and provenance.
- optional `decision_id`.

Version 2 puts these fields at the top level, and its stack is called `main`. Version 3 puts them in each entry of `stacks`, with an `id`, a `title` and optional `workstream` and `owner`. It may also have `plans` and `merge_links`, described below.

Dependencies must be valid DAGs; every PR belongs to a declared scope. Each PR contains title, intent, patch summary, prerequisites, after-merge effect and intermediate expectation. It may name its real `pull_request` or `url`. Null milestones mean unset. Capacity is proposed or explicitly confirmed; hoped-for availability is not a booking. Forecast arithmetic is illustrative, not calibrated, and does not count PRs as review time.

An optional requirement `request_link` names exact `project_id`, `stakeholder_id`, `scope` and artifact `revision`. Requester and useful-by label come only from that linked stakeholder. Unknown labels remain unspecified; deleted, ambiguous or stale links remain unavailable. A reshape never silently rebinds a link. `examples/request-review.json` is a synthetic paper-review example.

## Several code stacks

Each stack has its own revisions, evidence, packets, approvals, decisions, merges and rollout observations. Nothing recorded for one counts for another, even when their revisions or scopes have the same names. Reviewer seats, planning and questions to other people belong to the project.

`add_stack` adds one to an existing project, including a version 2 one: `{"definition": {...}, "reviewers": [new seats], "reason": "..."}`.

`close_stack` ends a stack that will not merge: `{"stack": ID, "outcome": "absorbed" or "closed", "absorbed_by": ID or null, "reason": "..."}`. This is not a failure. The stack keeps its history but stops asking for merges and approvals. `reopen_stack` undoes it, and its gates then count as new.

## Merge order

The merge order covers the pull requests in every stack and every recorded plan. A plan is one owner's list of up to 200 items:

```json
{"id": "signage", "title": "Path signage plan", "owner": "Priya Lund", "as_of": "2041-05-02T09:00:00Z",
 "items": [{"id": "S2", "title": "Print a code for each stop", "status": "approved", "checks": "failing", "depends_on": ["S1", "player/PLAY"]}]}
```

- `status` is `planned`, `open`, `approved`, `merged`, `absorbed` or `closed`. Optional fields are `owner`, `reviewer`, `checks` (`passing`, `failing` or `pending`), `absorbed_by`, `pull_request` and `url`.
- A reference is an item in the same plan, or `container/item`, where the container is a stack or a plan. In `absorbed_by` of a stack and in an ordering rule, a container alone means everything in it that was not closed.
- Items come after their prerequisites, then in order of the longest chain they hold up. An item that nothing holds back is `ready`. It can merge now only if it is also approved and its checks are neither failing nor pending. A stack's item is approved when every requirement that covers it is satisfied.
- A stack's pull request that merged in an earlier revision still counts as merged here if its content is unchanged. Launch review still needs the merge recorded for the current revision.
- Work that depends on absorbed work waits for the replacement instead, and an ordering rule about it moves to the replacement. Items inside the replacement keep their own order.
- Plans may disagree. Loops, unknown prerequisites and prerequisites that closed without a replacement are listed as problems and are never treated as done.

| Command | Payload |
|---|---|
| `import_plan` | `plan`, `reason`. Replaces a plan with the same ID. An item without a `pull_request` or `url` keeps the pull request recorded for it. A copy with an older `as_of` is refused. So is one that no longer shows a merged item as merged, unless `accept_unmerged` is true |
| `update_plan_items` | `plan`, `items` (IDs), `changes` (any of `status`, `checks`, `owner`, `reviewer`, `absorbed_by`, `pull_request`), `reason`. A `pull_request` is for one item |
| `link_pull_requests` | `container` (a stack or plan), `links` (item ID to pull request or address, or null to unlink), `reason` |
| `order_items`, `unorder_items` | `before`, `after`, `reason` |

On the project page, **Merge order** then **Add a plan** also takes a plain list with one pull request on each line, such as `#41 Add the record`. The page shows what it understood, and sends it as `import_plan`. Linking works the same way: paste pull requests in order, or a range such as `owner/name#41 to #56`.

### Statuses from a source

An item gets its status from a [source](SOURCES.md) when that source reports its pull request for this project. Name it in `pull_request` as the source does, such as `club/garden#41`, or give its address in `url`. Nobody then has to type `status`, `checks` or `reviewer`.

- What was typed stays in the journal, and the source's facts are never written there. If the source stops reporting the pull request, the typed status counts again.
- It is approved when someone approved it and nobody still owes a review or has asked for changes. The source does not know whether every required approval is in.
- A requested change stays open until its reviewer answers or is asked again. A new commit alone may be a rebase.
- A failed merge attempt, conflicts, failing checks, open review threads and requested changes are things to fix. A new commit clears a failed attempt, if the source says which commit was tried.
- A merge attempt reported as merged counts as merged, even if the pull request itself was closed or not read again since.
- Ordinary progress, such as typed `open` and reported `merged`, is shown beside the item. A contradiction is listed in `disagreements`:

| Typed | Reported | Used |
|---|---|---|
| `merged` | open | open, so nothing is released too early |
| `merged` | closed without merging | merged, because some merge tools close a pull request that they landed and report nothing |
| `absorbed`, `closed` | open | as typed, because the source cannot know that other work replaced it |
| `absorbed`, `closed` | merged | merged |
| `approved` | not approved | open |
| `planned`, `open`, `approved` | closed without merging | closed |

A stack's item is linked by itself while a source places a pull request in that stack (`stack` in its `watch` entry), its title is exactly the item's title, and no other item or pull request there has that title. The title must not have been another item's in an earlier revision. A merged pull request is matched only to an item that never changed since the stack was recorded, and one that was closed without merging is not matched. Such a row has `matched`. Nothing is recorded, so linking or unlinking the item counts for more, and the link ends if the title changes.

While a source reports pull requests that may belong to a stack, an item of it without a link has `unknown` and the step `link`: nothing here says whether it is open, approved or merged.

Open pull requests that a source reports for this project, but that no plan or stack names, are listed in `uncovered` and on the page. They have no place in the order until a plan or stack names them.

A pull request inside a code stack works the same way once it is linked. Linking changes no revision, evidence or approval. A new revision keeps the links, unless its content names another pull request. If it changes work whose pull request the source reports as merged, that item starts unlinked, because the change has not merged. `--apply` cannot see sources, so make such a revision on the page.

- The stack's code counts as merged when the source reports all of it merged. Launch review still needs each merge recorded for the exact revision.
- An approval at the source and this project's launch review are separate. If only the source has approved, the next step is to merge, with a note that the launch review still waits.

`--inspect` and `--apply` on a project show only what is in its journal.

## Week view

`planning_view` in the project state holds one item for today and up to three more for the week (`heads_up`, with `heads_total`), and everything that points past a recorded date, likeliest first (`slips`). An item in `slips` is `certain` when even its best recorded case is late. `slip_basis` says what is missing, so an empty list is not read as "on time".

- `planning.stack_estimates` gives each stack its own estimates. Use it instead of `estimates`. The project finishes with its slowest stack. A stack without an estimate is named in `unforecast_stacks`.
- Ordinary and accelerated ranges appear side by side. The accelerated one becomes the working plan only while a named person's block is confirmed. `capacity.window.stacks` limits the block to some stacks.
- A planning task may name its `stack`. When a shared interface changes (`update_contract`: `contract`, `revision`, `reason`), only tasks that used an earlier revision are marked. `reconcile_contract` (`task`, `contract`, `revision`, `reason`) records that one still fits.
- A stakeholder may have a `holder`, who owes the answer, and `needed_at`, an ISO time. `record_answer` takes `dependency`, `answer` and `provenance`.

## Evidence and decisions

The only executable provider is an in-process JSON roundtrip for `shell-roundtrip`. It proves only that fixture property. Static paper checks are not executable application proof. Missing, unknown or wrong-scope providers remain unverified; no fallback manufactures a pass. Evidence binds exact artifact, scope and input digests, runner and provenance.

Named reviewer dispositions bind the exact revision/scope and current reviewer generation. A later withholding retains the hold; replacement invalidates predecessor authority. Generic paper approval cannot satisfy functional signoff. Approved revisions are immutable; changes require a new explicitly authorized generation and fresh evidence.

The independent states are:

- **Code merged**: recorded synthetic paper merge observations.
- **Launch-review readiness**: required evidence and named approvals satisfied.
- **Observed rollout**: an external fact recorded with provenance, not a release command.

An observed launch may coexist with blocked local readiness; the discrepancy stays visible. No merge, launch, flag or deployment executor exists.

## Local API

Read `GET /api/state`, with `stack=ID` to choose the stack shown in full; `stacks` summarizes all of them. The state leaves out the journal's records. Read those from `GET /api/history`, newest first, with `limit` (up to 500) and `before`. With several projects configured, add `project=ID`.

Commands use `POST /api/action` with JSON:

```json
{"action":"reviewability","payload":{"revision":"C"},"expected_version":1}
```

Use the current version; stale writes reject. In a project with several stacks, a command about code must name its `stack` in the payload. The CLI equivalent is `dashboard.py --data .state-new --apply command.json`. Existing commands include verify, prepare scoped packet, record typed disposition, explicitly replace reviewer, reshape, update planning and record observation. The UI exposes these local operations. Work done by agents is described in [RUNS.md](RUNS.md).

Recorded observations and dispositions require explicit provenance. In your own project its `classification` is `external_observation`; in an invented one it is `synthetic_external_observation`:

```json
{"source":"synthetic fixture","observer":"Example reviewer","observed_at":"D1","classification":"synthetic_external_observation"}
```

This local prototype treats identities and source authority as supplied data, not an authentication service. Source references are not executable code.
