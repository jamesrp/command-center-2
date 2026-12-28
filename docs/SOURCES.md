# Sources

A source reads facts from somewhere else and stores them as observations. It never writes back, and it does not decide what a fact means for the person. That is the inbox's job. The [foundation](FOUNDATION.md) describes the observation contract and the store.

There is one source today: pull requests, their reviews and their merge attempts from GitHub.

## Try it

```sh
python3 -E -S -B -m sources demo --output .demo/sources
python3 -E -S -B dashboard.py --inbox .demo/sources/inbox-config.json --as-of 2044-09-16T08:45:00Z
```

Open http://127.0.0.1:8765/sources and choose **Read now**. The recordings are invented. Restart with a later `--as-of` to move through the day:

| Time | What the recording shows |
|---|---|
| `08:45` | #41 is approved and passing |
| `14:00` | #41 still looks ready, but its merge attempt failed a check. #42 has merged |
| `15:20` | The read fails, and the earlier facts stay |
| `16:30` | #41 has a new revision, so its approval is out of date and a new review is requested |

A replay cannot go back to an earlier time. To begin again, delete `command-center.replay.sqlite3` in the demo folder.

## Configure it

Without a `sources` section nothing is read, and the page is not shown. Add the section to the inbox configuration:

```json
"actor_aliases": ["your-login"],
"sources": {
  "github": {
    "reader": "gh",
    "watch": [
      {"repository": "club/field-guide", "search": "label:offline-guide", "project": "field-guide", "stack": "main"},
      {"repository": "club/handouts", "numbers": [7], "project": "volunteer-handout"}
    ]
  }
}
```

- `reader` is `gh` for the real GitHub, or `recorded` with a `recordings` folder.
- Each `watch` entry says which pull requests belong to which project. Use `numbers`, or `search` with GitHub's search terms, such as `head:guide/` or `author:robin-fields`. The repository and "open pull requests only" are added for you. If two entries match the same pull request, the first one wins.
- `stack` and `workstream` are optional. Name only ones that the project has. Leave `stack` out if the project has no code stacks in the app.
- A search may match at most 50 pull requests. A wider one is refused, not cut short.
- The GitHub address comes from `github_base`, so an enterprise server needs no other setting.
- Put your GitHub login in `actor_aliases`, because reviewers are reported by login.

`gh` is the official GitHub program, using the sign-in you already have. This app never sees the token and only sends GET requests.

An open app reads its live sources by itself: as soon as it starts, because the configuration may have changed, then every 15 minutes, and when an agent run in a watched project ends, with a second look two minutes later. Runs that end soon after each other share a read, at most one every two minutes. To change the interval, add `"read_every_minutes": 30` to `sources`, next to `github`. `0` turns reading by itself off. A replay never does it.

You can also choose **Read now**, or run this command, for example from a scheduled job:

```sh
python3 -E -S -B -m sources refresh --inbox path/to/inbox-config.json
```

An open Sources page then updates by itself. The command exits with code 1 if anything could not be read. The `gh` reader refuses to run with a replay clock.

## What is reported

The source name is `github` and the item ID is `owner/name#number`.

| Fact | Meaning |
|---|---|
| `head` | The commit that the checks describe. A review of any other commit was of an older version |
| `branch`, `base` | The pull request's own branch and the one it merges into. In a stack, the `base` of one is the `branch` of another. `branch` is `None` for a fork |
| `reviewers` | One row per person, or per team as `owner/team`. `requested` means a review is owed now, and replaces an earlier verdict. Its `at` is the time of their last review, if any: the request came later. Otherwise it is the latest approval, request for changes or dismissal, with the commit that was reviewed. A later comment does not withdraw a verdict. Nobody owes a review once it has merged or closed |
| `checks` | All checks and commit statuses on the head commit. `failing` if any fails, else `pending` if any is unfinished. A cancelled check counts as failing. GitHub does not say here which ones are required |
| `failing_checks` | Their names |
| `mergeable` | Whether it merges without conflicts. It says nothing about approval or checks |
| `base_revision` | The newest commit of the base branch that this branch contains. A check that tests a trial merge may have used a later one |
| `behind_base` | Whether the base branch has commits that this branch lacks |
| `auto_merge` | Whether it is set to merge by itself once it is ready. GitHub clears this when the pull request enters a merge queue |
| `asked` | `explicit` while any review is requested, from anyone |

A base branch that has moved is normal, and says nothing by itself. Whether a pull request still works on the new base shows when someone tries to merge it.

Not reported: unresolved review threads, and whether every required approval is in. `None` always means that GitHub did not say.

### Merge attempts

A pull request can be approved, passing and free of conflicts, and still fail when it is merged. So the latest attempt to merge it is an item of its own, of kind `merge_attempt`:

| Fact | Meaning |
|---|---|
| `pull_request` | `owner/name#number`, the same as the ID of the pull request |
| `attempt` | Different for each attempt. Act on one failure once |
| `status` | `running`, `merged`, `failed`, `cancelled`, or `ended`: it stopped without merging and the source did not say why |
| `cause`, `failing_checks`, `reason` | `checks`, `conflict` or `other`, the names, and the merge system's own words |
| `head`, `base_revision` | The commits that were tried together. If `head` is not the pull request's current `head`, or is `None`, there may be a newer version. From GitHub, it is named only if the pull request was seen in the queue, or if someone had reviewed that commit before it entered |
| `started_at`, `finished_at` | When |

From GitHub, only attempts through its merge queue are visible:

- `failed` needs the queue's checks to have run in GitHub Actions. Otherwise the attempt is `ended`, which also covers a person taking the pull request out of the queue. GitHub gives the reason only through GraphQL, which this source does not use. A check that is not required can be named as well, because GitHub does not say here which ones are.
- A merge that GitHub refuses on the spot leaves no trace.
- This part has not been tried on a real merge queue. GitHub documents the start of the queue's branch names. The rest of the name and the two timeline events (`added_to_merge_queue` and `removed_from_merge_queue`) come from published examples. If they differ, attempts are missing or `ended`. If a push does not take a pull request out of the queue, `head` can name a commit that was pushed after it entered.

If another system merges your pull requests, report its attempts from a private source, as below.

## Staying current

- The latest read is current, so loading an older recording cannot replace newer facts. An answer whose update time is earlier than the one already stored is dropped as outdated, even if it was read later.
- A finished check does not move the update time, so the version is computed from the reported facts.
- After its base changes, GitHub needs a moment to work out whether a pull request has conflicts. The app asks again for a few seconds. If there is still no answer, the last one for the same commit and base branch stands.
- A pull request that no entry finds any more is still read by number until it has merged or closed, as long as its repository is in `watch`. If a search fails, what it found before stays with that entry.
- After you remove an entry or change its project, workstream or stack, the page marks what it left behind as "no longer watched", and the inbox no longer sees it.
- A finished check that failed is read again each time. Checks that passed, reviews and comparisons are asked for again only when GitHub shows a change (a new commit, a later update time, a base that moved) or when the earlier answer is 30 minutes old. So a change that GitHub does not show, such as passed checks that are run again on the same commit, is seen in the first read after those 30 minutes. That no checks exist is only remembered once a pull request has been quiet for six hours. `observed_at` is the time of the read, even for a fact that was remembered. This memory ends with the app, so the first read after a start takes longest. An approved pull request, or one set to merge by itself, is always checked for a merge attempt.
- The same holds for a source whose whole section you remove: what it reported stays in the store, but the rest of the app no longer sees it. It comes back if you add the section again. If you also remove a private adapter, the app cannot tell its items from ones written by hand, so they stay. Another program that writes facts to the store needs a source name of its own, not one that the app knows, such as `github`.
- If GitHub does not answer in time, refuses three connections in a row, or says that you are signed out or over its rate limit, the rest of that read is skipped. One failure that affects many pull requests is one message with a count.
- When nothing could be read, an open app tries again after two minutes.
- If some pull requests cannot be read, the others are stored and the source shows the error. If nothing can be read, everything stays as it was.

## Reading from another feature

`app.sources.refresh(name)` reads one source and returns its `counts` and `problems`. A read counts whoever asked for it, so a feature that reads on its own schedule does not cause a second one. `app.sources` is `None` when no source is configured. A read that fails, in full or in part, is described in `problems`. `SourceError` means that nothing was tried, because another read is running or a live source met a replay clock. `StoreError` means that the result could not be stored, for example because the store was busy. Unattended callers should expect both and try again later.

## Adding another source

Write an object with `name`, `title`, `live` and `read(now, known)`, as described in `sources/__init__.py`, and keep it outside this repository as a [private adapter](FOUNDATION.md#private-adapters):

```python
def register(app, settings):
    app.add_adapter('source', 'club-diary', ClubDiary)
```

For example, this reports a merge that failed elsewhere:

```python
class LandingBot:
    name, title, live = 'landing-bot', 'Landing bot', True

    def __init__(self, settings, app):
        self.settings = settings

    def read(self, now, known):
        attempts = [dict(
            source=self.name, external_id=job['pull_request'], version=job['id'] + job['status'], kind='merge_attempt',
            subject=dict(project=self.settings['project']), observed_at=now.isoformat(),
            facts=dict(pull_request=job['pull_request'], attempt=job['id'], status='failed', cause='checks',
                       failing_checks=['unit'], head=job['commit'], reason=job['message']),
            link=dict(label='Log', url=job['log'])) for job in read_jobs()]
        return now, attempts, []
```

Here `job['pull_request']` is like `club/field-guide#41`. Using it as `external_id` keeps one item per pull request, holding the latest attempt. `version` must change when the facts do; `contracts.content_version()` can work it out. The class's `name` must match the registered name. It is called with its own section of `sources` in the configuration, here `sources.club-diary`, and the app. The source is used only if that section exists. Kinds other than pull requests appear on the page as a plain list of their facts. Storage, freshness, errors, the page, the command and reading while the app is open are shared. A live source is read when any agent run ends, unless it has `projects`, a set of project IDs to limit that to.

### News

A source can also have `news(now, external_ids, known)`. A waiting [goal](GOALS.md#when-it-looks) calls it about every 30 seconds with the pull requests that can merge next, and the app does the same for those that get an agent when their [merge fails outside goals](GOALS.md#failed-merges-outside-goals). `known` is what this source reported last. Return a short text if something is new, for example that a merge failed, and `None` otherwise. The text must change when something else happens. The app then reads the source at once. Keep it cheap: one request, not a full read.

```python
    def news(self, now, external_ids, known):
        seen = {o['external_id']: o['version'] for o in known}
        for job in read_jobs():
            if job['pull_request'] in external_ids and seen.get(job['pull_request']) != job['id'] + job['status']:
                return job['pull_request'] + ' ' + job['id'] + ' ' + job['status']
```

Without it, a goal notices what this source has to say when it is next read. The GitHub source makes one request for each of these pull requests, and a second one for the end of its timeline where a merge may be under way. Goals and the looks outside them together look at five pull requests in 30 seconds at most, which is about 1,200 requests an hour. Each source with `news` is asked separately. GitHub usually allows 5,000 an hour for everything you are signed in to.

### Commits since a review

`since_review(now, external_id, person, revision, at)` returns what the author would ask this person to look at again. `revision` and `at` are those of the review, and may be `None`. It is called when [the page about it](INBOX.md#before-you-ask-a-reviewer-again) opens, and only then. Raise `SourceError` if it cannot be read. The answer has these fields:

| Field | Meaning |
|---|---|
| `head`, `state` | The newest commit, and `open`, `merged` or `closed` |
| `history` | `added` if commits were only added, `rewritten` if the reviewed ones were replaced, `unknown` if the reviewed version cannot be found. Then `commits` holds all of them |
| `commits` | Those that are new or different, oldest first: `id`, `title`, `message`, `author`, `at`, `url`, `kind` (`new`, `rewritten` or `merge`), `before` (the commit it replaces, or `None`), `files` and `more_files` (whether some are missing). `files` is `None` if it is not known what the commit changes |
| `files` | `name`, `was` (its earlier name), `status`, `added`, `removed`, `patch`, `cut` (whether the patch goes on) and `difference`: for a commit that replaces one, rows of `+`, `-` or a space and a changed line, or `None` |
| `same`, `gone` | How many commits are as they were, and the first lines of those that are no longer there |
| `comments` | The threads that this person wrote in: `ids`, `kind` (`code`, `review` or `conversation`), `person`, `body`, `url`, `at`, `current` (since that review), `path`, `line`, `code`, `replies` (`person`, `body`) |
| `url`, `compare_url`, `notes` | Links, and sentences about what is missing |

The GitHub source makes about 6 requests for this, and one more for each commit that is new or was replaced, or two for a merge.

## Recordings

Each JSON file holds `read_at` and either `responses`, which maps an API path to its answer, or `error`, which replays a failed read. The newest file made at or before the current time is used. Do not commit real answers.
