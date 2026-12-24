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

### Epics

An issue with sub-issues is an Epic. It never gets an agent of its own. Move it to **Ready** and the daemon sets it to
In progress and moves its first open sub-issue to Ready (adding it to the board if needed). The next sub-issue follows
once the one before it is closed, in the order the sub-issues have on the Epic. Each release is posted as a comment on
the Epic. When all sub-issues are closed the Epic goes to Done.

To pause an Epic, move it out of In progress (e.g. to Backlog); the sub-issue already released keeps going. Move it
back to Ready to continue. Only sub-issues in Backlog (or without a status) are released; one you already moved
elsewhere holds the queue until it is closed. Up to 50 sub-issues per Epic are read.

## How it works

- Polls the board with `gh` every `poll_seconds`.
- New task: creates the worktree `~/agents/worktrees/<repo>-<n>` on the branch `agent/<n>-<slug>` from `origin/<default branch>`, then runs `claude -p` headless with the issue as the prompt.
- The agent commits locally and ends with `DONE:` or `NEEDS_INPUT:`. On `DONE:` the daemon pushes and opens (or updates) the PR with `Closes #n`.
- The Claude session ID is stored in `~/.local/state/agentd/agentd.db`, so feedback rounds resume the same conversation.
- Only comments by `owner` count as feedback. Daemon comments carry the `🤖 **agentd**` marker and are skipped.
- Agents always run without user hooks and without Co-Authored-By trailers. `git push`, `systemctl` and `sudo` are denied.

## Requirements

- Linux or macOS with Python 3.11+ (uses only the standard library)
- `git`
- [GitHub CLI](https://cli.github.com/) (`gh`), logged in with the `project` scope
- [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude`), logged in
- Optional: `notify-send` for desktop notifications, systemd for running it as a user service

agentd stores no credentials of its own. It runs `gh` and `claude`, which use their own logins.

## Setup

1. **Install the script.**

   ```sh
   git clone https://github.com/HallowDance/agentd.git
   mkdir -p ~/.local/bin
   ln -s "$PWD/agentd/agentd.py" ~/.local/bin/agentd
   ```

2. **Give `gh` access to Projects.**

   ```sh
   gh auth login                 # if needed
   gh auth refresh -s project
   ```

3. **Create the board.** Create a project under your user account (`github.com/users/<you>/projects`; organization projects are not supported). Edit its `Status` field so it has exactly the options in the table above. Add issues from any of your repos as cards.

4. **Configure.**

   ```sh
   mkdir -p ~/.config/agentd
   cp agentd/config.example.toml ~/.config/agentd/config.toml
   $EDITOR ~/.config/agentd/config.toml
   ```

   Set `owner` to your GitHub login, `project` to the board number from its URL, Any repo with a card on the board works without config: agentd finds a local clone whose `origin` points at it under `search_roots` (default: your home directory, 5 levels deep), or clones it into `clone_root` (default `~/agents/repos`). Add a `[repos."owner/name"]` table only to pick a specific clone (`path`) or to set per-repo options. Set `AGENTD_CONFIG` to use a different config path. The config is re-read on every poll, so you don't need to restart after editing it.

5. **Try one pass.**

   ```sh
   agentd once      # one poll; waits for any agents it launched
   agentd status    # tasks, phases, PRs
   ```

6. **Run it as a service (systemd).**

   ```sh
   mkdir -p ~/.config/systemd/user
   cp agentd/contrib/agentd.service ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user enable --now agentd
   journalctl --user -u agentd -f
   ```

   The unit runs `~/.local/bin/agentd`. User services get a minimal `PATH`, so if `gh` or `claude` aren't in `/usr/bin` or `/usr/local/bin`, add a line such as `Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin` under `[Service]`. To keep the service running after you log out, run `loginctl enable-linger`.

## Files

| Path | Contents |
|---|---|
| `~/.config/agentd/config.toml` | Board, repos and limits (see `config.example.toml`) |
| `~/.local/state/agentd/agentd.db` | Task state and Claude session IDs (SQLite) |
| `worktree_root` (default `~/agents/worktrees`) | One git worktree per issue |

## Safety

Agents run unattended with `permission_mode` (default `auto`) and your local credentials: your git config, your `gh` login, your Claude account. Treat every card as code you are about to run.

- Put only issues you wrote on the board. An issue body on a public repo written by someone else is an untrusted prompt.
- Only comments by `owner` are passed to the agent as feedback. Comments by anyone else are ignored.
- `git push`, `systemctl` and `sudo` are always denied. Tighten things further per repo with `disallowed_tools`, or use `permission_mode = "acceptEdits"`.
- The `setup` command from the config runs through `bash` in every new worktree.

Built with Claude Code. Released under the [MIT License](LICENSE).
