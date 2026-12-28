# A complete configuration

This is one whole configuration file, for one person with one project. It has a pull request source, a worker that can push, a view of sessions started elsewhere, and the main chat. To use it:

1. Create the project and the file with `tools/new_project.py`, as in the [README](../README.md#use-it-for-your-own-work).
2. Give the agent [a clone of its own](RUNS.md#an-agent-that-can-push).
3. Copy the sections you want into your file, and replace the values in the table below.
4. Restart the dashboard.

```json
{
  "version": 1,
  "actor": "Your name",
  "actor_aliases": ["your-login"],
  "github_base": "https://github.com",
  "allowed_link_hosts": ["github.com"],
  "signal_file": "signals.json",
  "projects": [
    {"id": "trail-maps", "priority": "P1", "journal_dir": "projects/trail-maps", "local_operations": true}
  ],
  "sources": {
    "github": {
      "reader": "gh",
      "watch": [
        {"repository": "example/trail-maps", "search": "author:your-login", "project": "trail-maps"}
      ]
    }
  },
  "runs": {
    "workers": [
      {
        "name": "trail-maps",
        "where": "Laptop",
        "agent": {
          "provider": "codex",
          "access": "edit",
          "projects": {"trail-maps": "/home/you/agents/trail-maps"},
          "args": [
            "-c", "sandbox_workspace_write.network_access=true",
            "-c", "sandbox_workspace_write.writable_roots=[\"/home/you/agents/trail-maps/.git\"]"
          ]
        }
      },
      {"name": "laptop-sessions", "where": "Laptop", "sessions": "local"},
      {"name": "box-1-sessions", "where": "box-1", "sessions": ["ssh", "-o", "BatchMode=yes", "box-1"]}
    ]
  },
  "goals": {"failed_merges": {"example/trail-maps": "trail-maps"}},
  "chat": {"provider": "codex"}
}
```

| Replace | With |
|---|---|
| `Your name`, `your-login` | Your name, and your GitHub login in both places |
| `trail-maps` | Your project ID. It must be the same in `projects`, `watch` and the worker's `projects` |
| `example/trail-maps` | The repository, as `owner/name`, in both places. See [sources](SOURCES.md#configure-it) for other ways to choose pull requests |
| `/home/you/agents/trail-maps` | The full path of the agent's clone, in both places. On a Mac it begins with `/Users/` |
| `box-1` | A machine that `ssh` reaches without a password prompt. Delete the line if you have none |

- **This worker may push, and its network access is open.** Read [what it can do](RUNS.md#an-agent-that-can-push) first. For an agent that only changes files, leave out `args`.
- **For Claude Code**, set `provider` to `claude`. For the worker, also replace `args` with the `allow` rules in that same section.
- **Goals work without a section.** The Goals page appears once there is a worker. Here the section lets that worker fix [failed merges](GOALS.md#failed-merges-outside-goals) of your pull requests without asking you, if the fix is trivial. Leave it out if you do not want that. It can also change the [default limits](GOALS.md#guardrails).
- **Long waits.** Add `"long_wait_days": 5` beside `projects` to change after how many working days Today suggests asking someone who [keeps your work waiting](INBOX.md#what-each-fact-becomes). Without it that is 3.
- **Schedules need no section.** The [Schedules](SCHEDULES.md) page appears once there is a worker.
- **Leave out what you do not use.** Only the fields before `sources` are needed, and of those `actor_aliases` and `github_base` are optional.

If the dashboard does not start, the message names the file and the field. Each section may appear only once, so put all workers in one `runs` section.

The other settings are described with each feature: [projects and links](INBOX.md#configuration), [sources](SOURCES.md#configure-it), [runs](RUNS.md#configuration), [chat](CHAT.md#turn-it-on), [goals](GOALS.md#guardrails), and [your own adapters](FOUNDATION.md#private-adapters).
