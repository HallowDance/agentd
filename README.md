# agentd

Assign GitHub issues to Claude Code agents from a GitHub Projects board, like assigning work to developers.

You write an issue and drag its card to **Ready**. A local daemon picks it up, works in a git worktree, asks questions on the issue when it needs to, and opens a PR for review.

## Board

One user-level GitHub Project holds cards from any repo. Its `Status` field must have these options:

| Status | Meaning |
|---|---|
| Backlog | Your notes; ignored by the daemon |
| Ready | Go: start a new task, or resume with your new comments |
| In progress | An agent is running (set by the daemon) |
| Needs input | The agent asked questions on the issue. Reply there and it resumes on its own |
| In review | PR open. Comment on the PR, then move the card to Ready to iterate |
| Done | Merge the PR; the daemon removes the worktree |

## How it works

- Polls the board with `gh` every `poll_seconds`.
- New task: creates the worktree `~/agents/worktrees/<repo>-<n>` on the branch `agent/<n>-<slug>` from `origin/<default branch>`, then runs `claude -p` headless with the issue as the prompt.
- The agent commits locally and ends with `DONE:` or `NEEDS_INPUT:`. On `DONE:` the daemon pushes and opens (or updates) the PR with `Closes #n`.
- The Claude session ID is stored in `~/.local/state/agentd/agentd.db`, so feedback rounds resume the same conversation.
- Only comments by `owner` count as feedback. Daemon comments carry the `🤖 **agentd**` marker and are skipped.
- Agents always run without user hooks and without Co-Authored-By trailers. `git push`, `systemctl` and `sudo` are denied.

## Setup

```sh
gh auth refresh -s project          # gh needs the project scope
cp config.example.toml ~/.config/agentd/config.toml   # edit repos + project number
python3 agentd.py once              # one pass, waits for launched agents
ln -s ~/hobbies/dev/python/agentd/contrib/agentd.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now agentd
journalctl --user -u agentd -f
python3 agentd.py status            # tasks, phases, PRs
```

## Safety

Agents run unattended with `permission_mode` (default `auto`). Put only issues you wrote on the board. An issue body on a public repo written by someone else is an untrusted prompt.

Built with Claude Code.
