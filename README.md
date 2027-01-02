# agentd

[![tests](https://github.com/HallowDance/agentd/actions/workflows/tests.yml/badge.svg)](https://github.com/HallowDance/agentd/actions/workflows/tests.yml)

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
| In review | PR open; the issue gets a comment with the link and the agent's summary (screenshots included), so the board's side panel shows it. Comment on the issue or PR, then write `AGENT GO` (or move the card to Ready) to iterate |
| Done | Move the card here to merge: the daemon merges the open PR (`merge_method`, default `merge`; one rebase and retry if GitHub refuses), deletes the branch and removes the worktree. If the merge still fails, the card goes back to In review with the error on the issue, and the issue is reopened if a project workflow closed it. Closing the issue or merging the PR yourself moves the card here too |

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

### Progress on cards

Add an optional text field named `Progress` to the board and the daemon writes a running card's numbers into it when
the job starts and every `progress_seconds` (default 60) while they change:

```
Claude · 12m · ETA ~14:20 · 1.2M in / 45k out · 23 steps
```

Tokens in count cache reads and writes; steps are the agent's model calls (Claude) or completed items (Codex). Codex
reports its tokens only when its turn ends. Once the agent has a plan it calls the `estimate` MCP tool with the steps it
expects to need, and the ETA times those at the job's own pace (after 10 steps) or that of the agent's last 20 finished
jobs on the repo. Before that, or when the agent runs past its estimate, the ETA comes from the last 20 finished jobs of
the same kind (new task or resumed one) and the card's `Size`, falling back to all sizes on the repo, then every repo,
until 3 have finished: the median length of those that took longer than this job so far. Only jobs that ended with a
PR count, not ones that stopped with questions or failed; the ETA is left out until 3 have finished. When the job ends
the field keeps its totals, e.g. `Claude · took 23m · 1.9M in / 61k out · 41 steps · $1.84 · ended Dec 26 14:31` (the
cost is what the API would charge). The board's fields are re-read on every poll, so a new field is picked up without
a restart.

```sh
gh project field-create <N> --owner <you> --name Progress --data-type TEXT
```

### Creating issues

Let Claude file issues through agentd's `create_issue` MCP tool rather than `gh issue create`. The tool's arguments
come from the board's fields on every poll: every single-select field (`Model`, `Priority`, `Size`, ...) is a required
choice from its current options, and the number, date and text fields (`Estimate`, `Start date`, `Target date`) are
optional, so the agent has to pick a value for each. It creates the issue, adds it to the board in **Backlog**, sets
the fields, and with `parent` (`#12` or `owner/name#12`) adds it to that Epic as a sub-issue. You review the card and
move it to Ready. A field it could not set comes back as a warning; arguments that don't fit the board are refused
before anything is created.

agentd's own agents have the tool already (defaulting to their task's repo); they are told to file work outside their
issue's scope with it. For your interactive Claude sessions, e.g. an idea session that ends in a list of issues, add
the server once:

```sh
claude mcp add --scope user agentd -- python3 /path/to/agentd.py mcp
```

Without `AGENTD_TOKEN` the server offers `create_issue` and `update_card`, and it needs the daemon running (it talks
to the daemon's socket, which only your user can open). `update_card` takes an issue (`owner/name#12` or its URL) and
any of the same fields, all optional, plus `parent`: use it to fill in cards that are missing values. It never changes
Status, and an issue that is not on the board yet is added in Backlog. agentd's agents don't get it, so they can't
change cards (their own Model, say). Up to 20 new issues per hour per caller. To steer the values, describe
each field in the config:

```toml
[field_help]
Size = "XS: a one-line fix. S: under an hour. M: an afternoon. L: a day or more. XL: split it into an Epic."
Model = "Opus for design work or tricky bugs, Sonnet for the rest."
Priority = "P0: blocks other work. P1: next up. P2: some day."
```

Option descriptions set on the board itself are included too.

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

- Polls the board with `gh` every `poll_seconds`, up to `max_parallel` agents at once.
- New task: creates the worktree `~/agents/worktrees/<owner>-<repo>-<n>` on the branch `agent/<n>-<slug>` from `origin/<default branch>`, then runs `claude -p` headless with the issue as the prompt, sent on stdin.
- The agent commits locally and ends with `DONE:` or `NEEDS_INPUT:`. On `DONE:` the daemon rebases the branch onto the latest base (one more agent turn if it conflicts), pushes, and opens (or updates) the PR with `Closes #n`. It then comments `Opened <url> for review.` plus the agent's summary on the issue and moves the card to **In review**. A reply on an existing PR goes on the PR as a comment, and on the issue with a link to it.
- The verdict is read from the agent's final message. When Claude's last reply has none (a background command that ended after the agent's `DONE:` starts one more turn to report it), the newest reply that has one counts.
- A task with no commits, no verdict, or a rebase it can't finish goes to **Needs input** with a comment saying why. A failed run (crash, timeout, error) does too, with the error in the comment; move the card to **Ready** to retry.
- The agent's session ID is stored in `~/.local/state/agentd/agentd.db`, so feedback rounds resume the same conversation.
- Only comments by `owner` count as feedback. Daemon comments carry the `🤖 **agentd**` marker and are skipped.
- Screenshots: for visible changes the agent saves PNGs in `.agentd-shots/` at the worktree root (git-ignored via
  the repo's `info/exclude`) and embeds them as `![caption](.agentd-shots/name.png)`. Before posting, the daemon
  uploads each one to the orphan branch `agentd-shots` in the task's repo (`<n>/<timestamp>-<name>`, never merged)
  and points the link there; GitHub renders it for anyone who can read the repo, private ones included. A failed
  upload leaves the local path and an "(upload failed)" note.
- Agents always run without user hooks and without Co-Authored-By trailers. `git push`, `git fetch`, `systemctl` and `sudo` are denied.

### Restarts and closed cards

- **Daemon restart.** A Claude task that was running resumes its session: its card goes back to **Ready** with a comment, and the next poll continues it (the agent is told to check `git status` and `git log`). Claude's session ID is saved before the run starts, so this also covers a timeout. Codex reports its ID only at the end, so an interrupted Codex task is parked in **Needs input**; move it to **Ready** to start it again. A restart also revokes every [token](#coordination) and drops every claim.
- **New agentd code.** The daemon notices when its own source file (`agentd.py`, following the `~/.local/bin`
  symlink) has changed since it started, on the poll after the change: a merged agentd PR that the clone's
  [`post_merge`](#post-merge-hook) `git pull` brought in, or a hand edit. From then on it launches no new agent (Ready
  cards wait; merges, cleanup and the rest of the poll go on) and starts no idle `clean`. Once no agent, `clean` or
  `post_merge` is running, it logs `agentd code changed (<old> -> <new>); restarting`, sends a 🔄 notification and
  replaces itself with the new code (`execv`, same PID, so systemd sees no exit). No running session is cut off, and
  the new process starts with nothing to recover. `<old>` and `<new>` are short hashes of the file. New code that does
  not compile is not loaded: the daemon logs the error, sends a 🔴 notification once and keeps running the old code
  until the file changes again. Set `restart_on_update = false` to turn this off and restart by hand.
  To have merged agentd PRs reach the running daemon, give agentd's own repo table a `post_merge` that pulls:

  ```toml
  [repos."me/agentd"]
  path = "~/src/agentd"   # the clone ~/.local/bin/agentd points into
  post_merge = "git pull --ff-only"
  ```
- **Issue closed.** The card moves to **Done** and the worktree is removed (on the next poll after the agent's turn, if one is running). If the task's PR is still open, the daemon reopens the issue instead, keeps the card in **In review** and comments why.
- **PR merged.** The card moves to **Done** and the worktree is removed.
- **PR closed without merging.** The card moves to **Needs input** with a comment. Reply with what to change (or move it to **Ready**) and the next `DONE:` opens a new PR.
- **Card moved to Done by hand.** The open PR is merged first (see the Board table), then the same cleanup.

Closing an issue or merging a PR is noticed on the next poll.

### Worktree cleanup

- **Removal.** Cleanup runs `git worktree remove --force`, so untracked and ignored files (the `setup` symlinks, build
  output, scratch dirs, screenshots) go with the worktree. Changes to tracked files are saved first with
  `git diff --binary HEAD` to `~/.local/state/agentd/leftovers/<owner>-<repo>-<n>.patch` (the log names the file); apply one
  with `git apply`. The local branch `agent/<n>-<slug>` is deleted too when the PR was merged or there was no PR. A
  closed, unmerged PR keeps its branch.
- **Sweep.** At startup and then about once an hour, the daemon goes through the directories in `worktree_root` and
  removes those whose task is done, whose card is Done with a merged or closed PR, or that no task knows about
  (orphans; only git worktrees, anything else is left alone with a warning). A removal that failed (a locked
  worktree, say) is retried here and is logged as `cleaned up` only once the directory is gone. Worktrees of running,
  waiting and in-review tasks are never touched, and nothing outside `worktree_root` is.
- **Idle trim.** A repo with a `clean` command gets it run once in each worktree whose task has been parked in
  **Needs input** or **In review** for `idle_clean_hours` with no agent in it, e.g.
  `clean = "cargo clean --manifest-path server/Cargo.toml"`. It runs again only after the task's next agent turn
  has parked it again. It must free build output only: the worktree stays in use. It runs in the background, so a
  slow clean doesn't hold up the poll, in its own process group, which is killed after 30 minutes. While it runs,
  the daemon leaves that card alone: a launch (a Ready move, a reply, the review codeword) waits for the first poll
  after the clean ends, and the worktree is not removed until then either.

### Orphaned PRs

Once a task is cleaned up, agentd stops watching it. An open PR can be left behind, for example after a merge from
**Done** failed before agentd kept such tasks, or after the issue was closed on GitHub (by hand or by a project's
auto-close workflow) and the card moved to **Done**. At startup and then about once an hour, the daemon lists the open
PRs in every repo of the config and the board. For each PR from an `agent/<n>-...` branch whose task it no longer
tracks, it looks at issue `#n`'s card:

- **Card Done:** the PR is merged as if the card had just been moved there. If GitHub refuses (conflicts, say), the
  issue is reopened, the card goes back to **In review** with GitHub's error on the issue, and you get a `failed`
  notification.
- **Issue closed, card not Done:** the issue is reopened, the card goes to **In review** with a comment (it mentions
  merge conflicts when GitHub reports any), and you get an `orphaned PR` notification.
- **Issue not on the board:** a warning is logged and you get one `orphaned PR` notification. Nothing else happens.
- **Issue open, card not Done:** nothing happens. If you move the card to **Done** later, the next sweep merges the PR.

A PR it acted on is tracked again as an In review task, so the normal card handling takes over and the sweep doesn't
act on it twice. Each finding is logged on one line, and each sweep ends with a `PR sweep: ...` summary line. PRs from
other branches are never touched.

`orphan_prs` controls the sweep (per repo too): `"log"` (the default) only logs what it would do, `"act"` does it,
`"off"` skips the repo. Look at the log of the first sweep (`journalctl --user -u agentd | grep 'PR sweep'`) before you
set `"act"`. The config is re-read on every poll, but the sweep itself runs only hourly or at a restart.

### Post-merge hook

Some repos run straight from their local clone (a game server, a wiki). To keep that clone in step with the remote,
give the repo a `post_merge` command:

```toml
[repos."me/game"]
path = "~/src/game"
post_merge = "git pull --ff-only && cargo build --release --manifest-path server/Cargo.toml"
# post_merge_timeout_minutes = 15
```

- **When.** After the daemon merges a PR because you moved the card to Done, and when it notices a PR merged on
  GitHub (the PR's state, or its issue closed by the merge). Without `post_merge` nothing runs.
- **How.** The daemon first fetches the PR's base branch in the clone (so a `git pull` sees the merge), then runs
  `bash -c "<post_merge>"` with the clone's `path` as the working directory, in a background thread: polling and
  other cards carry on meanwhile. One run per repo at a time. PRs that merge in the same poll, or while a run is
  going, share one more run after it, never one each. After `post_merge_timeout_minutes` (default 15) the command's
  whole process group is killed.
- **Log.** Each run is appended to `~/.local/state/agentd/post_merge/<owner>-<repo>.log`: a timestamped header with
  the PR numbers and the command, then its stdout and stderr, then the exit code (or the timeout) and how long it took.
- **Success** is a log line. **Failure** (non-zero exit, timeout, or e.g. `git pull --ff-only` refusing because the
  clone has local changes or has diverged) sends a 🔴 *Post-merge hook failed* notification and comments on each
  merged issue with the exit code and the last 40 lines of output. It is never retried, and agentd never resets,
  stashes or force-updates the clone: fix it by hand.

The command runs non-interactively as you, with no terminal. A step that needs `sudo`, such as restarting a system
service, has to be set up by you beforehand, e.g. with a `NOPASSWD` sudoers rule for exactly that command, or by
running the service as a systemd user unit (`systemctl --user restart ...`). agentd does not work around a password
prompt; the step fails and you get the failure report.

### Pre-push check

A repo whose git `pre-push` hook runs a long check can have agentd run that check before it pushes:

```toml
[repos."me/game"]
pre_push = "tools/dev/check.sh"
# pre_push_timeout_minutes = 30
```

agentd runs `bash -c "<pre_push>"` in the task's worktree before each push: when an agent finishes, and after it
rebases a PR it is asked to merge. GitHub opens the push connection before git runs the hook, and closes a push that
sits idle for minutes while a slow hook works; checking first, with no connection open, lets the hook see the work
done (for example a stamp the check leaves) and finish in seconds. A failure or a timeout (default 30 minutes) pushes
nothing: the card goes to **Needs input** with the last 40 lines of output (or, when merging, the merge is reported
as failed with them).

### Status and notifications

`agentd status` reads only the database (no config needed), so it works while the daemon runs or not. One line per task, tab-separated:

```
me/app#12	review	15	agent/12-fix-login	claude	opus	0 notes
me/app#13	running	None	agent/13-docs	claude	None	1 note
  claims docs/* until Dec 25 21:06 EET: rewrite
claude out of usage until Dec 26 01:51 EET
```

| Column | Meaning |
|---|---|
| 1 | Task: `owner/repo#issue` |
| 2 | Phase: `running`, `interrupted` (waiting to resume after a restart), `waiting` (Needs input, or Ready waiting for usage), `review`, `epic`, `done` |
| 3 | PR number, or `None` |
| 4 | Branch |
| 5 | Agent whose session the task holds (`claude` or `codex`) |
| 6 | Model from the card's `Model` field (lowercased), or `None` |
| 7 | Notes the task has posted that are still stored |

Indented `claims` lines list the task's live [claims](#claim--release). A last line per agent says when its usage limit lifts.

Each time a task changes state, `notify_cmd` runs with `<task> <event>` appended (`notify-send agentd "me/app#12 ready for review"`; set `[]` to turn it off; a missing command is logged and skipped), and the [Telegram](#setup) message goes out if configured:

| Emoji | Status | Event |
|---|---|---|
| 🟣 | In review | A PR is open for review |
| 🟠 | Needs input | The agent asked questions, or stopped without a verdict |
| 🔴 | Failed | The run failed; the card is in Needs input |
| ✅ | Done | The issue or PR is closed and the worktree cleaned up (also an Epic finishing) |
| ⏳ | Waiting for usage | Every agent is out of usage; the card waits in Ready |
| 🔁 | Interrupted by a restart | A Codex task was parked by a daemon restart |
| 🔴 | Post-merge hook failed | The repo's [`post_merge`](#post-merge-hook) command failed or timed out |
| 🔄 | Restarting on new code | agentd's own code changed and nothing is running: it [restarts](#restarts-and-closed-cards) |
| 🔴 | New code does not compile | agentd's code changed but has a syntax error; the old code keeps running |

The two daemon events have no task: `notify_cmd` gets `agentd (<old> -> <new>) <event>`, and the Telegram message
has that text in place of the issue link.

The Telegram message has three lines: the emoji and status in bold, the issue as a short link plus its title, and the PR link when there is one.

```
🟣 In review
agentd#18 Coordination channel 3: README
PR #20
```

### Codex fallback

Set `agents = ["claude", "codex"]` to keep working when Claude runs out of usage. The list is the order of preference
(default: Claude only).

- When an agent reports its usage limit, agentd notes when it resets, comments on the issue, and the next agent
  continues in the same worktree with a fresh session. It is told another agent worked there and to check the git state.
- New tasks go to the next agent until the limit resets. A task keeps the agent whose session it has, while that agent
  has usage.
- With every agent out of usage, the card goes back to **Ready** and starts on its own after the soonest reset.
  Feedback you posted is kept for that run.
- Only plan usage limits count: "You've hit your limit", "usage limit reached" and Codex's "You've hit your usage
  limit". Transient API errors such as `429 rate_limit_error`, "Overloaded" or a plain "quota" message are ordinary
  failures: the card is parked with the error and you retry it.
- The reset time comes from the agent's error text; if it can't be read, agentd waits `limit_cooldown_minutes` (60).

Codex runs as `codex exec --json` in the `workspace-write` sandbox with approvals off. It can write only the worktree,
the repo's `.git` and `codex_writable_roots`, and it runs with `--ignore-rules`, because "allow" rules in
`~/.codex/rules` let commands run outside the sandbox. The sandbox blocks `systemctl --user`, `sudo` and writes outside
those roots. Unlike Claude's `disallowed_tools`, it can't block single commands: with `codex_network = true` (default)
an agent could still run `git push`. Set `codex_network = false` for repos that build offline.

## Coordination

Agents working on one repo share a git directory (their worktrees belong to one clone), so two `git fetch`es at once can fail on the ref lock, and two agents can edit the same files without knowing. The daemon owns a small channel that every agent reaches as an MCP server called `agentd`.

What it is for:

- Serializing `git fetch` per clone, so agents never race on it.
- Showing an agent what the other tasks on its repo are changing, and letting them mark files they are about to edit.
- A notice board for things the others must know ("renamed X to Y").

What it doesn't do: agents never wait for each other or negotiate live (a reply might never come), and claims are advisory. The daemon blocks no edit and no push; two agents that ignore each other's claims still conflict, and the rebase before the push catches that.

### How it works

- **Socket.** The daemon listens on `$XDG_RUNTIME_DIR/agentd.sock`, or `~/.local/state/agentd/agentd.sock` when `XDG_RUNTIME_DIR` is unset, with mode 0600. It speaks newline-delimited JSON-RPC 2.0, and every request carries `"protocol": 1` and a `token` in its params. A wrong protocol version or an unknown method gets a JSON-RPC error. A socket left by a dead daemon is replaced; if another daemon is listening, the new one exits with `another agentd is listening on <path>`. That includes `agentd once` while the service runs.
- **Tokens.** Each agent turn gets a random token, kept only in the daemon's memory. It maps to that task, so every request made with it is scoped to the task's repo, worktree and base branch. The token is revoked when the turn ends, and a daemon restart revokes all of them. A request with an unknown token gets an error.
- **MCP shim.** `agentd mcp` is a stdio MCP server with no state of its own. It reads `AGENTD_TOKEN` and `AGENTD_SOCKET` (default: the socket path above) from its environment and forwards each tool call to the socket. If the daemon is unreachable, the tool returns an error result instead of hanging the agent.
- **Protocol version.** `PROTOCOL = 1` in `agentd.py`; the shim reports it as the server version. Daemon and shim are the same file, so a mismatch only happens if an agent keeps a shim running across an upgrade of the daemon.

### How each agent gets it

The daemon mints a token and writes the config before each turn.

**Claude** gets `--mcp-config <file>` and `--allowedTools mcp__agentd__*`. The file is `~/.local/state/agentd/mcp-<owner>-<repo>-<n>.json`, mode 0600, deleted when the turn ends:

```json
{"mcpServers": {"agentd": {
  "command": "/usr/bin/python3",
  "args": ["/home/you/agentd/agentd.py", "mcp"],
  "env": {"AGENTD_TOKEN": "<random>", "AGENTD_SOCKET": "/run/user/1000/agentd.sock"}}}}
```

`command` is the Python that runs the daemon and `args[0]` the real path of `agentd.py` (the symlink is resolved).

**Codex** gets the same server as `-c` overrides on `codex exec`:

```
-c mcp_servers.agentd.command="/usr/bin/python3"
-c mcp_servers.agentd.args=["/home/you/agentd/agentd.py", "mcp"]
-c mcp_servers.agentd.tool_timeout_sec=600
-c mcp_servers.agentd.env.AGENTD_TOKEN="<random>"
-c mcp_servers.agentd.env.AGENTD_SOCKET="/run/user/1000/agentd.sock"
```

The timeout is long because a `fetch_base` can wait behind another agent's fetch. The Codex token shows up in the process list, readable by your own user only; it is useless once the turn ends.

If other tasks are active on the repo, the prompt of a turn ends with a line naming them and asking the agent to call `peers` and `notes` before editing shared files, to `claim` what it edits and to leave a `note`. A task alone on its repo gets nothing extra.

### Tools

Every tool returns its result as JSON text. The examples below are real output; `o/r#2` is another task on the repo. Paths are relative to the repo root.

`create_issue` is documented in [Creating issues](#creating-issues).

#### `fetch_base`

No arguments. Fetches the task's base branch from `origin` and returns the ref and its commit.

```json
{"ref": "origin/main", "commit": "71cba2625b32322e241c5c3e5de15de4fefccc7b"}
```

All fetches go through one helper: the daemon's own (new worktree, before each agent turn, before and during the rebase) and this tool. It holds one lock per clone (`git rev-parse --git-common-dir`). A caller that arrives while a fetch runs waits and shares its result, and a fetch that succeeded in the last `fetch_coalesce_seconds` counts as fresh, so many agents asking at once cost one network fetch. A failed fetch is reported to every caller that waited on it. The daemon fetches before every turn, so agents rebase onto `origin/<base>` and only call `fetch_base` when they need a newer one.

#### `peers`

| Argument | |
|---|---|
| `paths` (optional) | List of paths or globs. Only peers whose changed files or claims match are returned |

The other tasks on the repo that have a worktree and aren't Done: issue key, title, branch, phase, claims, and changed files (`git diff --name-only origin/<base>...HEAD`, plus uncommitted and untracked files). The daemon caches each task's file set in the `task_files` table and re-reads it after every turn, and when it is older than `peers_ttl_seconds`. With `paths`, matching files are listed first. At most 20 peers and 50 files each; `file_count` is the real number and `truncated` is true when anything was cut.

```json
{"peers": [{"key": "o/r#2", "title": "t2", "branch": "agent/2-y", "phase": "running",
            "claims": [{"glob": "src/*", "reason": "renaming stage", "expires": "2026-12-25T19:21:34+00:00"}],
            "files": ["src/app.py"], "file_count": 1}],
 "truncated": false}
```

#### `claim` / `release`

| Tool | Arguments |
|---|---|
| `claim` | `paths` (1 to 50, required), `reason` (required), `ttl_minutes` (default 30, at most 1440) |
| `release` | `paths` (optional; exactly as claimed). Without it, all the task's claims |

`claim` always succeeds. It returns the normalized globs, when they expire, and the claims other tasks hold that overlap them, so the agent can pick other files or keep its edits there small. Globs are `fnmatch` patterns (`*` also matches `/`, `**` counts as `*`, a trailing `/` means everything below), and two globs overlap when either matches the other. Claiming a glob again renews it. `release` returns how many claims it dropped.

```json
> claim {"paths": ["src/app.py"], "reason": "fix"}
{"claimed": ["src/app.py"], "expires": "2026-12-25T19:21:34+00:00",
 "overlaps": [{"key": "o/r#2", "title": "t2", "glob": "src/*", "reason": "renaming stage",
               "expires": "2026-12-25T19:21:34+00:00"}]}
> release {}
{"released": 1}
```

Claims expire on their own. The daemon also drops a task's claims when its turn ends, when it parks, and when it goes Done, and all of them on start, so a crashed agent holds nothing.

#### `note` / `notes`

| Tool | Arguments |
|---|---|
| `note` | `text` (required, at most 1,000 characters), `paths` (optional). 30 notes per task per hour |
| `notes` | `since_id` (optional integer), `paths` (optional) |

`notes` returns up to 20 notes after `since_id`, newest first, with a `cursor` to pass as the next `since_id`, and `more` when another page follows. With `paths` it keeps notes about matching paths and notes without paths (about the whole repo). Notes are visible to every task on the repo. They are for agents only and never go to Telegram or GitHub.

```json
> note {"text": "renamed QuestDef.stage to step", "paths": ["src/"]}
{"id": 1}
> notes {}
{"notes": [{"id": 1, "key": "o/r#2", "ts": "2026-12-25T18:51:34+00:00",
            "text": "renamed QuestDef.stage to step", "paths": ["src/*"]}],
 "cursor": 1, "more": false}
```

Notes are pruned on every poll after `notes_retention_days`, or one day after their task went Done.

#### `estimate`

| Argument | |
|---|---|
| `remaining_steps` (required) | Whole number from 1 to 1000: model calls the agent still expects, checks and the final message included |

The agent calls it once it has a plan, and again when the plan changes a lot. The daemon turns it into the card's ETA
(see [Progress on cards](#progress-on-cards)) and returns that time, or `null` when there is nothing to time the steps
by yet.

```json
> estimate {"remaining_steps": 25}
{"eta": "14:20 EET"}
```

### Config keys

| Key | Default | Meaning |
|---|---|---|
| `fetch_coalesce_seconds` | 20 | A fetch of `origin/<base>` this recent counts as fresh |
| `peers_ttl_seconds` | 30 | `peers` re-reads a task's changed files when they are older than this |
| `notes_retention_days` | 7 | Notes older than this are deleted |

All three are re-read on every poll. The socket path and the limits above (20 peers, 50 files, 1,000 characters, 30 notes an hour, 1 day of claim) are fixed in the code.

### Troubleshooting

- **The agent says the daemon is unreachable.** The error names the socket path: `agentd daemon unreachable at <path>: ...`. Check the daemon runs (`systemctl --user status agentd`) and that the file exists (`ls -l $XDG_RUNTIME_DIR/agentd.sock`, mode `srw-------`). The daemon creates it on start and removes it on a clean stop. A socket left by a crash is replaced by the next daemon.
- **`another agentd is listening on <path>`.** A second daemon started, e.g. `agentd once` while the service runs. Stop one of them.
- **`unknown or expired token`.** The turn ended or the daemon restarted since the token was minted, and the agent kept using the old shim. A restart already puts Claude tasks back to Ready, which starts a new turn with a new token. If an agent persists, move its card to Ready.
- **No `mcp__agentd__*` tools in the agent.** Look at `~/.local/state/agentd/` during a turn for the `mcp-*.json` file and check its `command` and `args` paths exist. For Codex, check that `codex exec` accepts `-c mcp_servers...` (a current version does).
- **Test the shim by hand.** The handshake and `tools/list` need no daemon and no valid token. A tool call reaches the daemon, which rejects a made-up token:

  ```sh
  printf '%s\n' \
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
    '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
    '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"notes","arguments":{}}}' \
    | AGENTD_TOKEN=x ~/.local/bin/agentd mcp
  ```

  The first reply is `{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "agentd", "version": "1"}}}`, the second lists the seven coordination tools, and the third returns `agentd: unknown or expired token` with `isError: true` when the daemon is up, or `agentd daemon unreachable at <path>: ...` when it is down. Set `AGENTD_SOCKET` to test another socket.
- **Logs.** The daemon logs to stderr: `journalctl --user -u agentd -f` for the service. Failed tool calls appear as `<task>: <tool> failed: <error>`, and `agentd once` prints to the terminal.

### Safety

Through the channel an agent can read the other tasks' key, title, branch, phase, claims and changed file names on its own repo, read and post notes, hold advisory claims, set the ETA on its own card's progress field, file new issues in Backlog (`create_issue`, 20 an hour), and make the daemon run `git fetch origin <its base branch>` in its own clone. It can't read file contents, reach another repo's tasks (the token carries the repo), run any other command, push, or change a card's Status or other fields. The socket is mode 0600 and every call needs a live token.

Notes and claim reasons come from agents, so treat them as untrusted input: an agent that reads a note is reading text another agent (or whatever that agent read) wrote.

Claude can't run `git fetch` (denied in `BASE_DISALLOWED`), so `fetch_base` is its only way to fetch. Codex has no per-command deny list (see [Codex fallback](#codex-fallback)); only its prompt tells it to use `fetch_base`, so it can still run `git fetch` itself and race another agent on the ref lock.

## Configuration

`config.example.toml` lists every key. The config is re-read on every poll; `[repos."owner/name"]` tables can override the keys marked below.

| Key | Default | Per repo | Meaning |
|---|---|---|---|
| `owner` | required | | GitHub login that owns the board; only this user's comments count |
| `project` | required | | Board number from its URL |
| `poll_seconds` | 120 | | Time between polls (a change applies from the next poll) |
| `max_parallel` | 2 | | Agents running at once |
| `timeout_minutes` | 60 | yes | Kill a turn after this long |
| `permission_mode` | `auto` | yes | Claude's permission mode; `acceptEdits` is stricter |
| `model` | Claude's default | yes | `claude --model` (a card's `Model` field wins) |
| `agents` | `["claude"]` | yes | Agents in order of preference (see [Codex fallback](#codex-fallback)) |
| `merge_method` | `merge` | yes | How a card moved to Done merges its PR: `merge`, `squash` or `rebase` |
| `limit_cooldown_minutes` | 60 | | Wait when an agent's reset time can't be read |
| `codex_model` | from `~/.codex/config.toml` | yes | Codex's model |
| `codex_network` | `true` | yes | Network inside the Codex sandbox |
| `codex_writable_roots` | `[]` | yes | Extra writable directories for Codex |
| `worktree_root` | `~/agents/worktrees` | | One worktree per issue |
| `orphan_prs` | `log` | yes | Open agent PRs left behind by finished tasks: `log`, `act` or `off` (see [Orphaned PRs](#orphaned-prs)) |
| `idle_clean_hours` | 24 | yes | Parked this long, a worktree gets the repo's `clean` command (see [Worktree cleanup](#worktree-cleanup)) |
| `notify_cmd` | `["notify-send", "agentd"]` | | Command run with `<task> <event>` appended; `[]` disables it |
| `restart_on_update` | `true` | | Restart on agentd's own new code once no agent runs (see [Restarts](#restarts-and-closed-cards)) |
| `review_auto_resume` | `true` | | Resume In review cards on the codeword |
| `review_codeword` | `AGENT GO` | | Case-sensitive, whole words |
| `progress_field` | `Progress` | | Board text field for [progress on cards](#progress-on-cards) |
| `progress_seconds` | 60 | | How often a running card's progress is rewritten |
| `[field_help]` | none | | Board field name -> guidance for `create_issue` (see [Creating issues](#creating-issues)) |
| `search_roots` | `["~"]` | | Where to look for local clones (5 levels deep) |
| `clone_root` | `~/agents/repos` | | Where repos with no local clone are cloned, into `<owner>-<repo>` |
| `fetch_coalesce_seconds` | 20 | | See [Coordination](#config-keys) |
| `peers_ttl_seconds` | 30 | | See [Coordination](#config-keys) |
| `notes_retention_days` | 7 | | See [Coordination](#config-keys) |
| `[telegram]` `chat_id`, `token_file` | none; `~/.config/agentd/telegram-token` | | See [Setup](#setup) |

Only in a repo table: `path` (a specific local clone; without it the clone is found under `search_roots` as for repos with no table), `base` (default: origin's HEAD branch), `setup` (shell command run once in each new worktree), `clean` (shell command that frees build output in an idle worktree, see [Worktree cleanup](#worktree-cleanup)), `post_merge` and `post_merge_timeout_minutes` (see [Post-merge hook](#post-merge-hook)), `allowed_tools` and `disallowed_tools` (extra Claude tool rules; `git push`, `git fetch`, `systemctl` and `sudo` stay denied).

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

   Set `owner` to your GitHub login and `project` to the board number from its URL. Any repo with a card on the board works without config: agentd finds a local clone whose `origin` points at it under `search_roots` (default: your home directory, 5 levels deep), or clones it into `clone_root` (default `~/agents/repos`). Add a `[repos."owner/name"]` table only to pick a specific clone (`path`) or to set per-repo options. Set `AGENTD_CONFIG` to use a different config path. The config is re-read on every poll, so you don't need to restart after editing it.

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
   input, failed, done, waiting for usage, interrupted by a restart, post-merge hook failed) can also go to a Telegram chat: the status in bold
   with an emoji, then the issue and PR as short links (see [Status and notifications](#status-and-notifications)).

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

      The token file holds only the bot token and is read on each send. A failed send is logged
      (`telegram notification failed: ...`) and never stops the daemon.

## Files

| Path | Contents |
|---|---|
| `~/.config/agentd/config.toml` | Board, repos and limits (see `config.example.toml`) |
| `~/.local/state/agentd/agentd.db` | SQLite. Tables: `tasks` (state, session IDs, PR, model), `limits` (usage-limit reset times), `runs` (how long finished jobs took, in how many steps, for [ETAs](#progress-on-cards)), and for [coordination](#coordination) `claims`, `notes` and `task_files` (each task's changed files) |
| `$XDG_RUNTIME_DIR/agentd.sock` | The [coordination](#coordination) socket, mode 0600 (fallback `~/.local/state/agentd/agentd.sock`) |
| `~/.local/state/agentd/mcp-<owner>-<repo>-<n>.json` | The Claude MCP config of a running turn, mode 0600, deleted when the turn ends |
| `~/.local/state/agentd/codex-<owner>-<repo>-<n>.txt` | Codex's last message of a running turn |
| `~/.local/state/agentd/leftovers/<owner>-<repo>-<n>.patch` | Uncommitted tracked changes of a worktree removed at cleanup |
| `~/.local/state/agentd/post_merge/<owner>-<repo>.log` | Output of each [post-merge hook](#post-merge-hook) run |
| `~/.config/agentd/telegram-token` | Optional bot token, `chmod 600` |
| `worktree_root` (default `~/agents/worktrees`) | One git worktree per issue, named `<owner>-<repo>-<n>` (older ones are `<repo>-<n>`; a task keeps the path it was made with) |

## Safety

Agents run unattended with `permission_mode` (default `auto`) and your local credentials: your git config, your `gh` login, your Claude (and Codex) account. Treat every card as code you are about to run.

- Put only issues you wrote on the board. An issue body on a public repo written by someone else is an untrusted prompt.
- Only comments by `owner` are passed to the agent as feedback. Comments by anyone else are ignored.
- `git push`, `git fetch`, `systemctl` and `sudo` are always denied for Claude (Codex: see [Codex fallback](#codex-fallback)). Tighten things further per repo with `disallowed_tools`, or use `permission_mode = "acceptEdits"`.
- The `setup` command from the config runs through `bash` in every new worktree, and `clean` in idle ones.
- The `post_merge` command runs through `bash` in the repo's main clone after each merge, as you. Anything merged
  there (including what an agent wrote) is what it builds and runs, so review PRs as code you deploy.

## Development

```sh
python3 -m unittest discover -s tests
```

CI runs the same command on Python 3.11, 3.12 and 3.13 for every push to `master` and every pull request (`.github/workflows/tests.yml`).

Built with Claude Code. Released under the [MIT License](LICENSE).
