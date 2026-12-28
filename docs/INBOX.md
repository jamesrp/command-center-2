# Inbox

The inbox answers one question: what needs you now? It reads projects, sources and agent runs, and changes nothing. [Card actions](ACTIONS.md) record what you decide about a card.

```python
import inbox
inbox.cards(app)   # every card in rank order: today, watch, then held
inbox.view(app)    # the same cards with only safe links, plus quiet items and warnings; this is /api/inbox
                  # with card actions, it also has what you decided and a set_aside list
```

## Lanes

| Lane | What it holds |
|---|---|
| Today | Things only you can move. If a source does not say who has an item, it is here only when it was explicitly asked for or is due within a day |
| Watch | Someone else has it, or nothing shows that it needs you yet |
| Held back | It may matter, but the facts behind it no longer match. The card says why |

A card that someone else holds is never in Today. When your next step is to find a replacement or to ask again, that step is yours, so the card is too. `details.waiting_on` then names the other person.

Nothing disappears silently. Items that need nothing are in `quiet`, each with a reason. Anything that could not be read is in `warnings`, and hides nothing else.

## Order in Today

1. P0 work.
2. Anything that unblocks another person or team.
3. P1 decisions that are yours and overdue.
4. Optional P0 nudges.
5. P1, then ancillary, then personal.

Within each of these: priority, then due time with overdue first and undated last, then work that is already approved, then explicit asks.

## What each fact becomes

The rules are in `inbox_rules.py`. They follow the kinds in [the foundation](FOUNDATION.md).

- **Decision, dependency, request.** In Today if you hold it. Otherwise it waits in Watch until its `nudge_at`, or a day before `due`, and only if you asked for it or nobody is named as asking. If the holder is away until after the due time, the card asks you to find someone else.
- **A request that an agent found.** One with `found_by` follows the same rules, and says that the agent may have misread it. The `quote` is shown as a quotation. With a `doubt` the card asks you to check whether it is still open, and one that is yours stays in Today.
- **Your pull request.** Each of these is its own card, so one can clear without the others:
  - *Fix*: changes requested, failing checks, merge conflicts, open threads, or a failed merge attempt on the current commit, even when every check passed. If the source does not say which commit failed, the card says that it may already be fixed. New code alone does not answer a requested change, because it may be a plain rebase. The card stays, and says that the code has changed, until the reviewer acts or is asked to look again. If it is known that the request was answered, because an agent that was told of it succeeded and the code changed while it worked, or because you said so to a goal, it is no longer something to fix. The card then says *Ask Kim to look at #7 again*, or names only what else is wrong. The app does not ask the reviewer. It cannot see who pushed, or whether you told the agent to leave that request alone, so it says only that the agent has finished and the code has changed. For an agent that you started from the card, the change must have been read before the agent ended, or carry a time from the source that is no later. Otherwise the card stays a fix. If the same checks fail on a stack of pull requests, only the lowest of yours has the card, and it counts the others. Existing approvals stay visible. If the base branch has moved, the card says that this may be why the checks fail, not that it is. If a failed attempt names no commit but the pull request still had an earlier one after it, the new commit has not failed. If the merge system rules out checks and conflicts, and every approval came after the failure, or none stands and nobody was asked, the failure is a doubt on the next step instead.
  - *Fix*, wrong base: an approved pull request whose base is still the branch of one that has merged or was closed. A merge would put the work in that old branch. The card says that the base may be right, unless the two are known to have been steps of one stack. Right after a merge the card is in Watch, because the code host may move the base by itself. A base that is no usual main branch and that nothing reports on is a doubt on the merge.
  - *Merge*: approved, with nothing reported in the way. A base branch that has moved on does not matter until a merge fails. In a stack only the lowest open pull request can be merged, so the ones above it need nothing yet. The same holds for one that a project's merge order puts after other work. If no source reports on that work, or the order has a conflict about it, or it is set to merge by itself before its turn, the card is in Watch and says so. If it is unclear whether that one is really a step in a stack or still open, the card stays in Watch and says so. If it is set to merge by itself, or is merging now, it needs nothing. If its last merge attempt stopped or was cancelled while it is still set to merge by itself, it is in Watch. When several sources report attempts, a failure on this commit stands until another report is clearly about a later attempt.
  - *Find a reviewer*: nobody was asked, or everyone who still has to review is away. All the pull requests in a stack that wait for the same people share one card.
  - *Waiting*: the reviewer has it.
- **Someone who keeps your work waiting.** If a review you asked for or a question you asked is still open after `long_wait_days`, Today has one card for that person, with everything of yours that has waited so long and the longest wait in days. It counts P0 and P1 projects only, leaves out people who are away, drafts, pull requests that you have to fix first, and questions with a due or nudge time, and is an optional nudge. Of several people, the one who holds up the most work comes first, including your pull requests stacked on those. The wait began at the latest when the source last changed the item, so the real one may be longer. It does not include time as a draft, or before that person's last review. If you mark the card done or hand it off, it comes back for a new wait, or a week later if the silence goes on. If you put it off, it comes back for a new wait or at the time you chose. The app asks nobody. Approvals recorded only in a project have no time, so they do not count.
- **Someone else's pull request.** In Today if your review is requested, or if the code changed after you asked for changes.
- **Work.** Idle, paused and healthy work needs nothing. A possible stall is in Today only if the work is recorded as mattering.
- **Agent run.** In Today if it is waiting for you, lost or failed. A finished run is in Watch, under *Finished by agents*, until a day after you open its card. Opening or deciding the card that the agent was started from counts too. One that nobody opens leaves after 30 days. The same holds for what a goal's agent did without asking you. A run that ended and is listed by a goal needs nothing, because the goal checks the result. The same holds for a run that succeeded or failed and is `settled`, for example because a newer run of its schedule succeeded. One that is lost or asks you something always keeps its card.
- **Goal.** In Today when it needs you. The fixes it lists are in Watch under its agents' name, also while it asks you about something else. If the goal pauses, stops or has not reported for a day, those fixes return to Today, except where an agent is still working.
- **Approval recorded in a project.** In Today if you are the reviewer and the evidence is ready, if a reviewer withheld it, or if the reviewer is away. Otherwise it is in Watch, under the reviewer's name. A signal about the same approval joins the same card.
- **Dependency recorded in a project.** The same rules as any other dependency.
- **Merge order recorded in a project.** What you can merge, fix or review now, with nothing recorded before it, is one card for each of those steps. Approved items whose checks are running are in Watch. Conflicts in the order are one optional card. If an item's pull request is also reported directly, that report counts instead. Everyone else's next steps are on the project page.

## Before you ask a reviewer again

The card *Ask Kim to look at #7 again* leads to a page that shows what Kim would see. A *Fix* card leads there too if the code changed after a requested change. The page is read from the source each time it opens, so it can be newer than Today, and says so. It has:

- **What to look at first**: comments that no agent accounts for or that it left as they are, answers that do not fit the commits, commits that no comment explains, decisions made while coding, agents that did not finish, checks that fail, and everything that the page cannot show.
- **Each comment** that came with the review or after it, beside what the agent says it did, the commit it names and any reply it suggests. The app checks two things: that such a commit is among the new ones, and that it changes the file that the comment is about. If the reviewer wrote there again after the agent began, it says that the account may not cover that. Whether the change is right is for you to judge.
- **Each commit that is new or different** since the review, with what it changes and the decisions noted in its message. After a rebase, commits that only moved are counted, not listed. Nearby lines that changed count as a difference, because the same line in another place is another change. And a changed one shows how it differs from what Kim read. A merge shows only what it changes besides bringing in other work.
- **What agents said**, for each agent that this app started for the pull request since then, also one that failed or was stopped. A commit may be by someone else.

Agents that are sent to a requested change are asked to account for each comment in their summary, as a line `COMMENT 1234: done | what changed | first line of the commit` or `COMMENT 1234: not done | why | suggested reply`. Without these lines, the page says that a comment has no account.

If you stand behind it, ask the reviewer where the pull request is reviewed. The app asks nobody. If not, *Have an agent change something* on the card starts another agent with your words.

Limits: GitHub does not say here which comments are resolved. It does not show that only a file's mode changed, such as making it executable. A change that moved between two places with the same lines around it counts as the same. If it no longer has the reviewed commit, the page shows every commit and says so. Another source can offer the same with [`since_review`](SOURCES.md#commits-since-a-review). Without it, only what agents said is shown.

## When things change underneath

- **New code revision.** Only an observation whose subject names a revision can be affected. It stays where it was, marked "Check against new revision", and its `evidence_key` changes. Checks on work are held back instead. Everything else is untouched.
- **Ended stack.** Asks about a stack that was absorbed or closed are held back. Agent runs and goals keep their place, with a note, because they may still be working.
- **Old facts.** After 24 hours without a new read, a card says so. Your own asks stay in Today. Suggestions to nudge, check or find a reviewer move to Watch. A source that has not been read for a day, or has never been read, is a warning.
- **Unreadable project.** Its approvals cannot be shown, and a warning says so. Asks from other sources stay.

`details` holds what the card actions need: `action`, `weight`, `facts`, and where they apply `waiting_on`, `approved_by`, `pull_requests`, `gate`, `items`, `checked_revision` and `current_revision`.

## Configuration

`tools/prepare_inbox.py --output .demo` creates an invented demo and refuses to overwrite. Configuration version 1 includes:

- `actor`, and optional `actor_aliases`: the names that sources use for you, including a review team if its requests are yours.
- Optional `long_wait_days`: how many working days someone may take before Today suggests asking them. It is 3 unless set. Saturdays and Sundays do not count, by UTC.
- Optional `as_of`: a fixed replay time. Without it the inbox uses the real time.
- `github_base`, and the exact `allowed_link_hosts`. Other addresses are never linked.
- `signal_file`, relative to the configuration file.
- `projects`, each with `id`, `journal_dir`, `priority` (`P0`, `P1`, `ancillary` or `personal`) and optional `local_operations`, which is off unless set.

[A complete example](CONFIGURATION.md) shows the other sections. [The foundation](FOUNDATION.md) covers `store_file`. Restart the server after changing the configuration.

## Signal file

Sources should report observations. The signal file is for notes written by hand, and it carries its own wording: `{"version": 1, "signals": [...]}`.

Every signal needs a unique `id`, `project_id`, `kind`, `owner`, `ask_origin` (`explicit` or `inferred`), `why_now`, `consequence`, `next_move`, `observed_at`, `expires_at`, `evidence` and usually `facts`. `title` is optional; without it, the first statement of `next_move` is the title.

| Kind | Facts, and what else it needs |
|---|---|
| `review` | `primary_reviewer_out` or `critical_fixups`. Needs `revision`, `requirement_id`, `scope` and `seat`. A reviewer who is out must be the current one, named with `reviewer_id` and `reviewer_generation` |
| `bounded_review` | `status` `unstarted`, and `unblocks_team`. Needs the same approval fields |
| `work_check` | `status`, `material`, and `stall_evidence` for a recorded stall. Needs `revision` |
| `build_decision` | `status`, and optional `latest_useful` |
| `dependency` | `status`, `nudge_at`, `latest_useful`, `required_response` |
| `redirect` | `status` `pending`: someone asked the wrong person |

- If a project has several stacks with the same revision or approval names, `stack` says which one is meant.
- An expired signal moves to Watch and asks for a check.
- Signals with the same kind, project, revision, approval and `decision_identity` become one card. If the same decision has notices for several revisions, one is shown: the unexpired one for the current revision, or else the one that needs you most. The others are listed as needing nothing.
- A signal that breaks a rule is ignored with a warning. If two share an ID, neither is used.

A signal with this field resolves one decision. It needs a `decision_identity`, usable evidence, the current reviewer for an approval, and a later `observed_at` than the signal it clears:

```json
{"resolution": {"status": "resolved", "authoritative": true, "authority": "Club secretary", "reason": "Chose cloth maps"}}
```

It clears attention only. It never approves, merges or proves anything. If it is not clearly newer, the card stays and says so. The file has no history, so putting an old file back also brings back its old signals. Observations do not have this problem.
