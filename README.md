# agentd

Assign GitHub issues to Claude Code (or Codex) agents from a GitHub Projects board, like assigning work to developers.

You write an issue and drag its card to **Ready**. A local daemon picks it up, works in a git worktree, asks questions on the issue when it needs to, and opens a PR for review.

## Board

One user-level GitHub Project holds cards from any repo. Its `Status` field must have these options:

| Status | Meaning |
|---|---|
| Backlog | Your notes; ignored by the daemon |
| Ready | Go: start a new task, or resume with your new comments |
| In progress | An agent is running (set by the daemon) |
| Needs input | The agent asked questions on the issue. Reply there and it resumes on its own |
| In review | PR open; the issue gets a comment linking it. Comment on the PR, then write `AGENT GO` (or move the card to Ready) to iterate |
| Done | Merge the PR; the daemon removes the worktree. Closing the issue or merging the PR moves the card here too |

### Model per card

Add an optional single-select field named `Model` to the board, with options such as `Sonnet` and `Opus`. A card's
value (lowercased) goes to `claude --model`, ahead of the repo's and the global `model`; cards without a value use
those as before. It is read at every launch and resume, so changing it applies from the next run. Codex ignores it and
uses `codex_model`.

```sh
gh project field-create <N> --owner <you> --name Model --data-type SINGLE_SELECT --single-select-options "Sonnet,Opus"
```

To see it on the cards, enable the field in the board view's settings. The built-in "Linked pull requests" field shows
each card's PR there too.

### Review rounds

Comment on the PR or its issue as much as you like. When the round is complete, write `AGENT GO` (all caps, as whole
words) in a comment, review or inline comment and the agent resumes on the next poll with every comment since its last
run; you don't need to move the card. Change the word with `review_codeword`, or set `review_auto_resume = false` and
move the card to **Ready** by hand (that always works). A merged PR moves the card to Done. A PR closed without merging moves it to Needs input, and the next round opens a new PR. Comments posted
under your account by other tools (e.g. your own Claude sessions using `gh`) count as yours, so keep the word out of them.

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
- The agent's session ID is stored in `~/.local/state/agentd/agentd.db`, so feedback rounds resume the same conversation.
  Claude's ID is saved before the run starts: after a daemon restart or a timeout, the task resumes that session
  (a restart puts its card back in Ready on its own). Codex reports its ID only at the end, so an interrupted Codex
  task is parked in Needs input.
- Only comments by `owner` count as feedback. Daemon comments carry the `🤖 **agentd**` marker and are skipped.
- Agents always run without user hooks and without Co-Authored-By trailers. `git push`, `git fetch`, `systemctl` and `sudo` are denied.

### Coordination

Tasks on one repo share a git directory (worktrees of one clone), so two `git fetch`es at once can fail on the ref
lock. The daemon and its agents coordinate through a channel the daemon owns:

- **Socket.** The daemon listens on `$XDG_RUNTIME_DIR/agentd.sock` (or `~/.local/state/agentd/agentd.sock`), mode
  0600. It speaks newline-delimited JSON-RPC 2.0, and every request carries `"protocol": 1` and a token in its params.
  Unknown methods and protocol versions get a JSON-RPC error. Only one daemon can listen at a time.
- **Tokens.** Each agent turn gets a random token, kept only in the daemon's memory. It maps to that task, and every
  request made with it is scoped to the task's worktree and base branch. The token is revoked when the turn ends
  (a daemon restart revokes all of them), and a request with an unknown token gets an error.
- **MCP shim.** `agentd mcp` is a stdio MCP server with no state of its own. It reads `AGENTD_TOKEN` and
  `AGENTD_SOCKET` from its environment and forwards each tool call to the socket. If the daemon is unreachable, the
  tool returns an error result. Claude gets it through `--mcp-config` (a file under `~/.local/state/agentd`, mode 0600,
  deleted after the turn) with `mcp__agentd__*` allowed. Codex gets it through `-c mcp_servers.agentd.*`.

Tools:

| Tool | What it does |
|---|---|
| `fetch_base` | Fetches the task's base branch from `origin` and returns `origin/<base>` and its commit |
| `peers(paths?)` | The other active tasks on the repo: issue, branch, phase, claims and changed files |
| `claim(paths, reason, ttl_minutes=30)` / `release(paths?)` | Advisory leases on paths; `claim` returns the overlapping claims other tasks hold |
| `note(text, paths?)` / `notes(since_id?, paths?)` | The repo's notice board for agents |

All fetches go through one helper: the daemon's own (new worktree, before each agent turn, before pushing) and
`fetch_base`. It holds one lock per clone (`git rev-parse --git-common-dir`). A caller that arrives while a fetch runs
waits and shares its result, and a fetch that succeeded in the last `fetch_coalesce_seconds` (20) counts as fresh, so
many agents asking at once cost one network fetch. The daemon fetches before every turn, so agents rebase onto
`origin/<base>` and only call `fetch_base` when they need a newer one. Claude can't run `git fetch`; Codex is only told
not to (as with `git push`).

Agents on one repo never wait for each other or negotiate live (a reply may never come). They share a view, leave
notes and hold leases that expire on their own:

- **Peers.** `peers` lists the repo's other tasks that have a worktree and aren't Done, with their changed files
  (`git diff --name-only origin/<base>...HEAD`, plus uncommitted and untracked ones). The daemon caches each task's
  set in the `task_files` table, re-reads it after every turn and when it is older than `peers_ttl_seconds` (30).
  With `paths`, only peers whose changed files or claims match are listed. An answer holds at most 20 peers and 50
  files each, and sets `truncated` when it cut any.
- **Claims.** `claim` always succeeds. Paths are normalized globs relative to the repo root (`fnmatch`, where `*`
  also matches `/`; a trailing `/` means everything below), and two globs overlap when either matches the other.
  Claiming a glob again renews it. Claims expire after `ttl_minutes` (at most a day), and the daemon drops a task's
  claims when its turn ends, when it parks and when it goes Done (and all of them on start), so a crashed agent
  holds nothing.
- **Notes.** `notes` returns up to 20 notes after `since_id`, newest first, with a `cursor` to pass as the next
  `since_id` and `more` when another page follows. With `paths` it keeps notes about matching paths and notes
  without paths (about the whole repo). A note holds at most 1,000 characters, and a task can post 30 an hour.
  Notes are pruned on every poll after `notes_retention_days` (7), or one day after their task went Done. They are
  for agents only and never go to Telegram.

When a turn starts and other tasks are active on the repo, its prompt ends with a line naming them and asking the
agent to call `peers` and `notes` before editing shared files. A task alone on its repo gets nothing extra.
`agentd status` shows each task's note count and live claims.

### Codex fallback

Set `agents = ["claude", "codex"]` to keep working when Claude runs out of usage. The list is the order of preference
(default: Claude only).

- When an agent reports its usage limit, agentd notes when it resets, comments on the issue, and the next agent
  continues in the same worktree with a fresh session. It is told another agent worked there and to check the git state.
- New tasks go to the next agent until the limit resets. A task keeps the agent whose session it has, while that agent
  has usage.
- With every agent out of usage, the card goes back to **Ready** and starts on its own after the soonest reset.
  Feedback you posted is kept for that run.
- The reset time comes from the agent's error text; if it can't be read, agentd waits `limit_cooldown_minutes` (60).

Codex runs as `codex exec --json` in the `workspace-write` sandbox with approvals off. It can write only the worktree,
the repo's `.git` and `codex_writable_roots`, and it runs with `--ignore-rules`, because "allow" rules in
`~/.codex/rules` let commands run outside the sandbox. The sandbox blocks `systemctl --user`, `sudo` and writes outside
those roots. Unlike Claude's `disallowed_tools`, it can't block single commands: with `codex_network = true` (default)
an agent could still run `git push`. Set `codex_network = false` for repos that build offline.

## Requirements

- Linux or macOS with Python 3.11+ (uses only the standard library)
- `git`
- [GitHub CLI](https://cli.github.com/) (`gh`), logged in with the `project` scope
- [Claude Code](https://docs.claude.com/en/docs/claude-code) (`claude`), logged in
- Optional: [Codex CLI](https://github.com/openai/codex) (`codex`), logged in, for the fallback
- Optional: `notify-send` for desktop notifications, a Telegram bot for phone notifications, systemd for running it as a user service

agentd stores no credentials of its own, apart from the optional Telegram bot token. It runs `gh`, `claude` and `codex`, which use their own logins.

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

7. **Optional: get notifications on your phone (Telegram).** Every desktop notification (ready for review, needs
   input, failed, done, waiting for usage) can also go to a Telegram chat: the status in bold with an emoji, then the issue and PR as short links.

   1. In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot` and follow the prompts. Save the token
      it gives you: `install -m 600 /dev/null ~/.config/agentd/telegram-token`, then paste the token into that file.
   2. Send any message to your new bot, then find your chat id:

      ```sh
      curl -s "https://api.telegram.org/bot$(cat ~/.config/agentd/telegram-token)/getUpdates" | grep -o '"chat":{"id":[0-9-]*'
      ```

   3. Add the table to the config, above the `[repos.…]` tables. The config is re-read on every poll, so no restart is
      needed once the daemon runs a version with Telegram support.

      ```toml
      [telegram]
      chat_id = 123456789
      # token_file = "~/.config/agentd/telegram-token"   # the default
      ```

## Files

| Path | Contents |
|---|---|
| `~/.config/agentd/config.toml` | Board, repos and limits (see `config.example.toml`) |
| `~/.local/state/agentd/agentd.db` | Task state, session IDs, usage-limit reset times, and claims, notes and changed files for [coordination](#coordination) (SQLite) |
| `$XDG_RUNTIME_DIR/agentd.sock` | The [coordination](#coordination) socket (fallback `~/.local/state/agentd/agentd.sock`) |
| `worktree_root` (default `~/agents/worktrees`) | One git worktree per issue |

## Safety

Agents run unattended with `permission_mode` (default `auto`) and your local credentials: your git config, your `gh` login, your Claude (and Codex) account. Treat every card as code you are about to run.

- Put only issues you wrote on the board. An issue body on a public repo written by someone else is an untrusted prompt.
- Only comments by `owner` are passed to the agent as feedback. Comments by anyone else are ignored.
- `git push`, `git fetch`, `systemctl` and `sudo` are always denied for Claude (Codex: see [Codex fallback](#codex-fallback)). Tighten things further per repo with `disallowed_tools`, or use `permission_mode = "acceptEdits"`.
- The `setup` command from the config runs through `bash` in every new worktree.

## Development

```sh
python3 -m unittest discover -s tests
```

Built with Claude Code. Released under the [MIT License](LICENSE).
