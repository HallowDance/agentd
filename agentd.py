#!/usr/bin/env python3
"""agentd: GitHub Projects board -> headless Claude Code (or Codex) agents -> pull requests.

`agents` in the config lists the agents in order of preference. When one hits its usage limit the
next one takes over the task in the same worktree, and new tasks go to it until the limit resets.

Card flow (Status field):
  Ready        -> daemon picks it up (fresh task, or resume with new feedback)
  In progress  -> agent running in a worktree on branch agent/<n>-<slug>
  Needs input  -> agent asked questions on the issue; your reply resumes it
  In review    -> PR open (linked on the issue); comment on it, and end your round with AGENT GO (or move the card to Ready)
  Done         -> open PR merged (move the card here to merge), worktree removed

An issue with sub-issues is an Epic and gets no agent of its own. Ready moves it to In progress and
releases its open sub-issues one at a time, in the Epic's order: the next goes to Ready once the one
before it is closed. With all of them closed the Epic goes to Done.
"""
import argparse
import base64
import fnmatch
import hashlib
import html
import json
import logging
import os
import re
import secrets
import signal
import socket
import socketserver
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

MARK = "🤖 **agentd**"
CONFIG = Path(os.environ.get("AGENTD_CONFIG", "~/.config/agentd/config.toml")).expanduser()
STATE_DIR = Path("~/.local/state/agentd").expanduser()
LEFTOVERS = STATE_DIR / "leftovers"  # uncommitted diffs of worktrees removed at cleanup
SWEEP_SECONDS = 3600  # how often the sweep looks for finished and orphaned worktrees, and for orphaned PRs
AGENT_BRANCH_RE = re.compile(r"^agent/(\d+)-")  # agentd's branches: agent/<issue number>-<slug>
CLEAN_TIMEOUT = 1800  # seconds an idle `clean` may run before its process group is killed
SELF = Path(__file__).resolve()  # the code this process runs; a change to it restarts the daemon (see code_stamp)
STATUSES = ["Backlog", "Ready", "In progress", "Needs input", "In review", "Done"]
PARKED = {"review": "In review", "waiting": "Needs input"}  # task phase -> card status

# Always denied, on top of the per-repo lists: the daemon pushes, never the agent,
# agents must not touch services running from the source checkouts, and they fetch through the
# fetch_base tool, which serializes fetches per clone.
BASE_DISALLOWED = ["Bash(git push:*)", "Bash(git fetch:*)", "Bash(systemctl:*)", "Bash(sudo:*)"]
AGENT_NAMES = {"claude": "Claude", "codex": "Codex"}
# Notification event -> (emoji, label) for the Telegram message's first line.
EVENTS = {"ready for review": ("🟣", "In review"), "needs input": ("🟠", "Needs input"), "failed": ("🔴", "Failed"),
          "done": ("✅", "Done"), "waiting for usage": ("⏳", "Waiting for usage"),
          "interrupted by a restart": ("🔁", "Interrupted by a restart"),
          "post-merge failed": ("🔴", "Post-merge hook failed"),
          "restarting": ("🔄", "Restarting on new code"), "not restarting": ("🔴", "New code does not compile")}
SHOTS_DIR = ".agentd-shots"   # agent screenshots, uploaded by the daemon and linked from the PR
SHOTS_BRANCH = "agentd-shots"  # orphan branch in the task's repo that holds them; never merged
SHOTS_RE = re.compile(r"\]\((" + re.escape(SHOTS_DIR) + r"/([\w.-]+\.(?:png|jpe?g|gif|webp)))\)")
VERDICT_RE = re.compile(r"^[ \t]*(?:DONE|NEEDS_INPUT):", re.M)
# Plan usage limits only ("hit your limit", "usage limit reached", Codex's "usage limit"). A bare "rate limit",
# "quota" or "overloaded" is a transient API error (429/529) and fails the run like any other.
LIMIT_RE = re.compile(r"hit your [\w ]*limit|usage limit", re.I)

SYSTEM_PROMPT = """\
You are an autonomous developer working on GitHub issue {repo}#{number}, unattended.
You are in a git worktree on branch {branch}. Nobody is watching the terminal.

- Read AGENTS.md / CLAUDE.md / README first and follow the repo's conventions.
- If the issue is ambiguous, or a decision is genuinely the owner's, stop and ask instead of guessing.
- Commit your work on the current branch with clear messages. Do not add Co-Authored-By trailers.
- Keep the branch linear on top of origin/{base}: rebase onto `origin/{base}`, which the daemon fetches before each of
  your turns. Call the `fetch_base` tool for a newer one, never `git fetch`.
  Never merge {base} into the branch, and don't re-create commits that are already on {base}.
- Do not push, switch branches, touch other checkouts, or restart services. The daemon pushes and opens the PR.
- Run the build and the fast checks the repo's docs name for development, and say what you ran. Skip slow
  end-to-end suites (smoke runs, test servers started only to test) unless the repo's docs ask for them per change.
- Work you notice outside this issue's scope goes in a new issue (the `create_issue` tool), not in this branch.
- Once you have read the code and planned the change, call the `estimate` tool with how many more steps you expect
  to need, and again when the plan changes a lot. The owner sees the ETA it gives on the card.
- When the change is visible (UI, rendering, maps, art, cutscenes), take screenshots the way the repo's docs
  describe, save them as PNG files in `{shots}/` at the worktree root (never commit them), and embed them in your
  DONE description as `![caption]({shots}/name.png)`. The daemon uploads them. Skip this for invisible changes.

Stop any background commands you started (test servers, watchers) before your final message.

Your FINAL message must start with exactly one of:
DONE: <PR description in markdown: what changed, how you verified it, what the reviewer should check>
NEEDS_INPUT: <numbered questions for the owner>
"""

HANDOFF = """\
Another agent started this task in this worktree and stopped part-way because it ran out of usage.
Check `git status`, `git diff` and `git log origin/{base}..HEAD` to see what it did, then finish the task."""

REBASE = """\
Before I push, the branch must sit on top of the latest origin/{base}, but `git rebase origin/{base}` stops on
conflicts ({base} moved on since you started). origin/{base} is freshly fetched: run `git rebase origin/{base}`, resolve each
conflict keeping the intent of both sides, `git rebase --continue`, re-run the project's checks, then end with DONE:
as before. Don't merge {base} into the branch."""

log = logging.getLogger("agentd")


def verdict(text):
    """The final message from its DONE:/NEEDS_INPUT: line on: agents sometimes write a line or two before it."""
    m = VERDICT_RE.search(text)
    return text[m.start():].lstrip() if m else text


class LimitHit(Exception):
    """The agent's plan is out of usage until `until`."""

    def __init__(self, msg, until):
        super().__init__(msg)
        self.until = until


def reset_time(msg, cooldown_minutes):
    """When a usage limit lifts, from the agent's error text; `cooldown_minutes` from now if unknown.

    Claude: "... resets 1:50am (Europe/Sofia)" (or "resets Dec 27, 1:50am (...)", or "...|<epoch>").
    Codex: "... try again in 2 days 3 hours 5 minutes" (or "try again at 3:05 PM").
    """
    now = utcnow()
    if m := re.search(r"\|(\d{10})\b", msg):
        return datetime.fromtimestamp(int(m[1]), timezone.utc)
    if m := re.search(r"try again in ((?:\s*\d+\s*(?:days?|hours?|minutes?|mins?)[ ,and]*)+)", msg, re.I):
        n = {u[0]: int(v) for v, u in re.findall(r"(\d+)\s*(day|hour|min)", m[1], re.I)}
        return now + timedelta(days=n.get("d", 0), hours=n.get("h", 0), minutes=n.get("m", 0) + 1)
    if m := re.search(r"(?:resets|try again at)\s+(?:([A-Z][a-z]{2}) (\d{1,2}),?\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)"
                      r"(?:\s*\(([^)]+)\))?", msg, re.I):
        mon, day, hh, mm, ampm, tz = m.groups()
        try:
            zone = ZoneInfo(tz) if tz else datetime.now().astimezone().tzinfo
        except Exception:
            zone = datetime.now().astimezone().tzinfo
        local = now.astimezone(zone)
        hour = int(hh) % 12 + (12 if ampm.lower() == "pm" else 0)
        at = local.replace(hour=hour, minute=int(mm or 0), second=0, microsecond=0)
        if mon:
            at = at.replace(month=datetime.strptime(mon, "%b").month, day=int(day))
            if at < local:
                at = at.replace(year=at.year + 1)
        elif at < local:
            at += timedelta(days=1)
        return at.astimezone(timezone.utc)
    return now + timedelta(minutes=cooldown_minutes)


def sh(args, cwd=None, check=True, input=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, input=input)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(args[:3])} failed: {r.stderr.strip()[-1500:]}")
    return r.stdout


def gh_json(*args):
    return json.loads(sh(["gh", *args]))


def utcnow():
    return datetime.now(timezone.utc)


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def git_common_dir(path):
    """The git directory shared by a clone and all its worktrees."""
    return sh(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=path).strip()


# --- coordination channel ----------------------------------------------------
# The daemon serves newline-delimited JSON-RPC 2.0 on a Unix socket; `agentd mcp` is the stdio MCP server each
# agent runs, and forwards its tool calls there. Every request carries `protocol` and the run's `token` in params.
# Without a token (the owner's own Claude sessions) only OWNER_METHODS answer.

PROTOCOL = 1
TOOLS = [{"name": "fetch_base",
          "description": "Fetch the task's base branch from origin, so origin/<base> is current, and return its commit. "
                         "Use this instead of `git fetch`: fetches of one clone are serialized, and calls that overlap "
                         "share one fetch.",
          "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}]
_GLOBS = {"type": "array", "items": {"type": "string"},
          "description": "Paths or fnmatch globs relative to the repo root, e.g. \"src/x/*\" (`*` also matches `/`)"}
TOOLS += [
    {"name": "peers",
     "description": "List the other agents' active tasks on this repo: issue, branch, phase, the paths they claimed and "
                    "the files they changed. With `paths`, only peers whose changed or claimed files match. Call it "
                    "before editing files other tasks may touch.",
     "inputSchema": {"type": "object", "properties": {"paths": _GLOBS}, "additionalProperties": False}},
    {"name": "claim",
     "description": "Take an advisory lease on paths you are about to edit, so other agents can steer clear. It always "
                    "succeeds and returns the overlapping claims other tasks hold: pick other files or keep your edits "
                    "there small. Claims expire after `ttl_minutes` and are dropped when your turn ends.",
     "inputSchema": {"type": "object", "properties": {
         "paths": _GLOBS, "reason": {"type": "string", "description": "What you are doing there"},
         "ttl_minutes": {"type": "number", "default": 30}}, "required": ["paths", "reason"],
         "additionalProperties": False}},
    {"name": "release",
     "description": "Drop your claims on `paths` (exactly as claimed), or all of them without `paths`.",
     "inputSchema": {"type": "object", "properties": {"paths": _GLOBS}, "additionalProperties": False}},
    {"name": "note",
     "description": "Post a note on this repo's board for the other agents, e.g. \"renaming QuestDef.stage -> step in "
                    "content/quests/*.json\". At most 1000 characters and 30 notes per hour. Nobody replies "
                    "live: agents read the board with `notes`.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "paths": _GLOBS},
                     "required": ["text"], "additionalProperties": False}},
    {"name": "notes",
     "description": "Read this repo's notes, newest first: up to 20 after `since_id`. Pass the returned `cursor` as "
                    "`since_id` for the next page (while `more` is true) or to see only new notes later. With `paths`, "
                    "only notes about matching paths, plus notes about the whole repo.",
     "inputSchema": {"type": "object", "properties": {"since_id": {"type": "integer"}, "paths": _GLOBS},
                     "additionalProperties": False}},
    {"name": "estimate",
     "description": "Say how many more steps (model calls: each tool call or reply is one) you expect this task to "
                    "need, checks and the final message included. Call it once you have a plan, and again when the "
                    "plan changes a lot. The daemon turns it into the ETA on the card and returns that time.",
     "inputSchema": {"type": "object", "properties": {
         "remaining_steps": {"type": "integer", "minimum": 1, "maximum": 1000}},
         "required": ["remaining_steps"], "additionalProperties": False}},
]
CREATE_ISSUE = ("Create a GitHub issue for agentd and put it on the board in Backlog with its fields filled. Use this "
                "instead of `gh issue create`. Pick every field deliberately: an agent works on the card with the "
                "Model it names, and the owner sorts the board by the rest. The owner moves it to Ready.")
UPDATE_CARD = ("Set board fields (Model, Priority, Size, dates, ...) on an existing issue's card, or add it to an Epic. "
               "An issue not on the board yet is added in Backlog. Status is never changed: the owner moves cards. "
               "Use it to fill in cards that are missing values.")
OWNER_METHODS = {"tools", "create_issue", "update_card"}
def code_stamp(path=None):
    """A short hash of agentd's source file (following the symlink), or None when it can't be read."""
    try:
        return hashlib.sha256(Path(path or SELF).read_bytes()).hexdigest()[:10]
    except OSError:
        return None


def worktree_name(repo, number):
    """The worktree directory name for `owner/name#number`; unique per owner, unlike the old `name-number`."""
    return f"{repo.replace('/', '-')}-{number}"


LIVE = "phase not in ('done', 'epic') and worktree is not null"  # tasks that have (or had) an agent in a worktree


def open_db(path):
    """The state database: tasks, usage limits, job durations (runs), and the coordination tables (claims, notes,
    task_files)."""
    db = sqlite3.connect(path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("""create table if not exists tasks(
        key text primary key, repo text, number int, item_id text, title text,
        branch text, worktree text, base text, session text, pr int,
        phase text, since text)""")
    # databases from before the Codex fallback / the Model field / the coordination channel / the cleanup sweep
    for col, kind in (("agent", "text"), ("model", "text"), ("files_at", "real"), ("done_at", "text"),
                      ("parked_at", "text"), ("cleaned_at", "text"), ("cleanup_failed", "int")):
        try:
            db.execute(f"alter table tasks add column {col} {kind}")
        except sqlite3.OperationalError:
            pass
    db.executescript("""
        create table if not exists limits(agent text primary key, until text);
        create table if not exists claims(id integer primary key, repo text, key text, glob text, reason text,
                                          expires real);
        create index if not exists claims_repo on claims(repo, expires);
        create index if not exists claims_key on claims(key);
        create table if not exists notes(id integer primary key autoincrement, repo text, key text, ts real,
                                         text text, paths text);
        create index if not exists notes_repo on notes(repo, id);
        create index if not exists notes_key on notes(key, ts);
        create table if not exists task_files(key text, path text, primary key(key, path));
        create table if not exists runs(repo text, kind text, seconds real, ended text);
        create table if not exists orphans(pr text primary key, reason text, at text);""")
    for col, kind in (("size", "text"), ("steps", "int"), ("agent", "text")):  # runs from before step-based ETAs
        try:
            db.execute(f"alter table runs add column {col} {kind}")
        except sqlite3.OperationalError:
            pass
    db.commit()
    return db


def norm_glob(g, worktree=None):
    """A path or glob relative to the repo root: no `./` or leading `/`, `**` as `*` (which matches `/` already),
    and a trailing `/` meaning everything below."""
    if not isinstance(g, str) or not g.strip() or len(g) > 300:
        raise ValueError(f"bad path {g!r}: want a non-empty string of at most 300 characters")
    g = g.strip().replace("\\", "/")
    if worktree and g.startswith(worktree.rstrip("/") + "/"):
        g = g[len(worktree.rstrip("/")) + 1:]
    g = re.sub(r"\*+", "*", re.sub(r"(\*\*/)+", "*", re.sub(r"/+", "/", g)))
    while g.startswith("./"):
        g = g[2:]
    g = g.lstrip("/")
    if g in ("", "."):
        return "*"
    return g + "*" if g.endswith("/") else g


def overlap(a, b):
    """Whether two normalized globs may name the same file (each tried as a literal against the other)."""
    return fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a)


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def socket_path():
    rt = os.environ.get("XDG_RUNTIME_DIR")
    return Path(rt) / "agentd.sock" if rt else STATE_DIR / "agentd.sock"


def rpc_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


class Coord:
    """The daemon's side of the channel: run tokens, the per-clone fetch lock, peers, claims and notes, and the
    socket server.

    `settings` returns the current config (it is re-read on every poll). `db` is the state database (an in-memory
    one by default) and `db_lock` the lock its other users hold around it."""

    UNKNOWN_TOKEN, UNSUPPORTED_PROTOCOL, FAILED = -32001, -32002, -32000
    MAX_PEERS, MAX_FILES, MAX_NOTES, MAX_GLOBS = 20, 50, 20, 50
    NOTE_CHARS, NOTES_PER_HOUR, MAX_TTL_MINUTES = 1000, 30, 24 * 60
    ISSUES_PER_HOUR = 20

    def __init__(self, settings, db=None, db_lock=None):
        self.settings = settings
        self.own_db = db is None
        self.db = open_db(":memory:") if self.own_db else db
        self.db_lock = db_lock or threading.Lock()
        self.clock = time.time
        self.lock = threading.Lock()
        self.tokens = {}  # token -> the task it was minted for; only in memory, so a restart kills them all
        self.fetch_locks = {}  # git common dir -> lock held while fetching
        self.fetched = {}  # (common dir, base) -> (monotonic time the last fetch ended, its error or None)
        self.file_locks = {}  # task key -> lock held while refreshing its changed files
        self.server = self.path = None
        self.board = None  # set by the daemon; create_issue needs it
        self.on_estimate = None  # set by the daemon: (task key, steps left) -> the job's new ETA or None
        self.created = {}  # task key ("owner" without a token) -> times it created issues, for the rate limit
        self.methods = {"fetch_base": self.fetch_base, "peers": self.peers, "claim": self.claim,
                        "release": self.release, "note": self.note, "notes": self.notes,
                        "estimate": self.estimate, "tools": self.tools,
                        "create_issue": self.create_issue, "update_card": self.update_card}

    # --- tokens ---

    def mint(self, t):
        """A token for one agent run on task `t`; every request made with it is scoped to that task."""
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.tokens[token] = {"key": t["key"], "repo": t["repo"], "worktree": t["worktree"], "base": t["base"]}
        return token

    def revoke(self, token):
        with self.lock:
            self.tokens.pop(token, None)

    # --- fetch ---

    def fetch(self, common_dir, base):
        """`git fetch origin <base>` for the clone whose git dir is `common_dir`, one fetch at a time per clone.

        Single-flight: a caller that arrives while a fetch runs waits for it and shares its result, and a fetch that
        succeeded in the last `fetch_coalesce_seconds` counts as fresh, so N callers at once cost one fetch."""
        asked = time.monotonic()
        with self.lock:
            lock = self.fetch_locks.setdefault(common_dir, threading.Lock())
        with lock:
            done, error = self.fetched.get((common_dir, base), (None, None))
            window = float(self.settings().get("fetch_coalesce_seconds", 20))
            if done is not None and (done >= asked or (not error and time.monotonic() - done < window)):
                if error:
                    raise RuntimeError(error)
                return
            try:
                sh(["git", "--git-dir", common_dir, "fetch", "origin", base])
            except RuntimeError as e:
                self.fetched[common_dir, base] = (time.monotonic(), str(e))
                raise
            self.fetched[common_dir, base] = (time.monotonic(), None)

    def fetch_base(self, task, params):
        cd = git_common_dir(task["worktree"])
        self.fetch(cd, task["base"])
        commit = sh(["git", "--git-dir", cd, "rev-parse", f"refs/remotes/origin/{task['base']}"]).strip()
        return {"ref": f"origin/{task['base']}", "commit": commit}

    # --- peers, claims and notes ---

    def q(self, sql, args=()):
        with self.db_lock:
            rows = self.db.execute(sql, args).fetchall()
            self.db.commit()
        return rows

    def globs(self, task, params, required=False):
        """The normalized `paths` argument (deduplicated, in order); [] when absent and not `required`."""
        paths = params.get("paths")
        if paths is None and not required:
            return []
        if not isinstance(paths, list) or not paths or len(paths) > self.MAX_GLOBS:
            raise ValueError(f"`paths` must be a list of 1 to {self.MAX_GLOBS} paths or globs")
        return list(dict.fromkeys(norm_glob(p, task.get("worktree")) for p in paths))

    def live_claims(self, repo, exclude=None):
        """Unexpired claims on `repo`, minus `exclude`'s own."""
        return self.q("select c.key, c.glob, c.reason, c.expires, t.title from claims c left join tasks t "
                      "on t.key = c.key where c.repo = ? and c.expires > ? and c.key != ? order by c.id",
                      (repo, self.clock(), exclude or ""))

    @staticmethod
    def claim_view(c, title=True):
        out = {"glob": c["glob"], "reason": c["reason"], "expires": iso(c["expires"])}
        return {"key": c["key"], "title": c["title"], **out} if title else out

    def claim(self, task, params):
        globs = self.globs(task, params, required=True)
        reason = params.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("`reason` must say what you are doing there")
        ttl = params.get("ttl_minutes", 30)
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
            raise ValueError("`ttl_minutes` must be a positive number")
        expires = self.clock() + 60 * min(ttl, self.MAX_TTL_MINUTES)
        with self.db_lock:  # claiming a glob again renews the lease
            self.db.execute(f"delete from claims where key = ? and glob in ({', '.join('?' * len(globs))})",
                            (task["key"], *globs))
            self.db.executemany("insert into claims(repo, key, glob, reason, expires) values(?, ?, ?, ?, ?)",
                                [(task["repo"], task["key"], g, reason.strip()[:300], expires) for g in globs])
            self.db.commit()
        others = [c for c in self.live_claims(task["repo"], task["key"]) if any(overlap(c["glob"], g) for g in globs)]
        return {"claimed": globs, "expires": iso(expires), "overlaps": [self.claim_view(c) for c in others]}

    def release(self, task, params):
        globs = self.globs(task, params)
        where, args = ("key = ?", [task["key"]])
        if globs:
            where += f" and glob in ({', '.join('?' * len(globs))})"
            args += globs
        with self.db_lock:
            n = self.db.execute(f"delete from claims where {where}", args).rowcount
            self.db.commit()
        return {"released": n}

    def drop_claims(self, key=None):
        """Drop `key`'s claims (every task's without one): its run ended, it parked or it is Done."""
        with self.db_lock:
            if key is None:
                self.db.execute("delete from claims")
            else:
                self.db.execute("delete from claims where key = ?", (key,))
            self.db.commit()

    def note(self, task, params):
        text, globs = params.get("text"), self.globs(task, params)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("`text` must be a non-empty string")
        text = text.strip()
        if len(text) > self.NOTE_CHARS:
            raise ValueError(f"a note holds at most {self.NOTE_CHARS} characters; this one has {len(text)}")
        now = self.clock()
        with self.db_lock:
            recent = self.db.execute("select count(*) from notes where key = ? and ts > ?",
                                     (task["key"], now - 3600)).fetchone()[0]
            if recent >= self.NOTES_PER_HOUR:
                raise ValueError(f"rate limit: at most {self.NOTES_PER_HOUR} notes per task per hour")
            nid = self.db.execute("insert into notes(repo, key, ts, text, paths) values(?, ?, ?, ?, ?)",
                                  (task["repo"], task["key"], now, text, json.dumps(globs))).lastrowid
            self.db.commit()
        return {"id": nid}

    def notes(self, task, params):
        """Up to MAX_NOTES notes after `since_id`, the oldest page first so the cursor never skips any, each page
        newest first."""
        since, globs = params.get("since_id") or 0, self.globs(task, params)
        if isinstance(since, bool) or not isinstance(since, int) or since < 0:
            raise ValueError("`since_id` must be a note id (a non-negative integer)")
        rows = self.q("select id, key, ts, text, paths from notes where repo = ? and id > ? order by id",
                      (task["repo"], since))
        found, cursor, more = [], since, False
        for r in rows:
            paths = json.loads(r["paths"] or "[]")
            if globs and paths and not any(overlap(p, g) for p in paths for g in globs):
                cursor = r["id"]
                continue
            if len(found) == self.MAX_NOTES:
                more = True
                break
            found.append({"id": r["id"], "key": r["key"], "ts": iso(r["ts"]), "text": r["text"], "paths": paths})
            cursor = r["id"]
        return {"notes": found[::-1], "cursor": cursor, "more": more}

    def peer_rows(self, task):
        return self.q(f"select key, title, branch, phase, worktree, base, files_at from tasks where repo = ? "
                      f"and key != ? and {LIVE} order by phase != 'running', key", (task["repo"], task["key"]))

    @staticmethod
    def changed_files(worktree, base):
        """Files the branch in `worktree` changed against origin/<base>, committed or not (untracked included)."""
        if not worktree or not Path(worktree).is_dir():
            return []
        found = set()
        for args in (["diff", "--name-only", f"origin/{base}...HEAD"], ["diff", "--name-only", "HEAD"],
                     ["ls-files", "--others", "--exclude-standard"]):
            found.update(filter(None, sh(["git", "-c", "core.quotePath=false", *args], cwd=worktree,
                                         check=False).splitlines()))
        return sorted(found)

    def refresh_files(self, t, ttl=None):
        """Re-read task `t`'s changed files into task_files; with `ttl`, only when the set is older than that.
        -> the files."""
        with self.lock:
            lock = self.file_locks.setdefault(t["key"], threading.Lock())
        with lock:  # concurrent callers wait for one refresh and read its result
            if ttl is not None:
                row = self.q("select files_at from tasks where key = ?", (t["key"],))
                at = row[0]["files_at"] if row else None
                if at is not None and self.clock() - at < ttl:
                    return [r["path"] for r in self.q("select path from task_files where key = ? order by path",
                                                      (t["key"],))]
            files = self.changed_files(t["worktree"], t["base"])
            with self.db_lock:
                self.db.execute("delete from task_files where key = ?", (t["key"],))
                self.db.executemany("insert into task_files(key, path) values(?, ?)", [(t["key"], f) for f in files])
                self.db.execute("update tasks set files_at = ? where key = ?", (self.clock(), t["key"]))
                self.db.commit()
            return files

    def peers(self, task, params):
        globs = self.globs(task, params)
        ttl = float(self.settings().get("peers_ttl_seconds", 30))
        claims = {}
        for c in self.live_claims(task["repo"], task["key"]):
            claims.setdefault(c["key"], []).append(c)
        found, truncated = [], False
        for r in self.peer_rows(task):
            files, held = self.refresh_files(r, ttl), claims.get(r["key"], [])
            if globs:
                hit = [f for f in files if any(fnmatch.fnmatchcase(f, g) for g in globs)]
                if not hit and not any(overlap(c["glob"], g) for c in held for g in globs):
                    continue
                files = hit + sorted(set(files) - set(hit))  # the matching ones first
            if len(found) == self.MAX_PEERS:
                truncated = True
                break
            truncated |= len(files) > self.MAX_FILES
            found.append({"key": r["key"], "title": r["title"], "branch": r["branch"], "phase": r["phase"],
                          "claims": [self.claim_view(c, title=False) for c in held],
                          "files": files[:self.MAX_FILES], "file_count": len(files)})
        return {"peers": found, "truncated": truncated}

    def summary(self, task):
        """A line for the start of a turn naming the other tasks on the repo; "" when there are none."""
        rows = self.peer_rows(task)
        if not rows:
            return ""
        shown = ", ".join(f"{r['key']} \"{r['title']}\" ({r['phase']})" for r in rows[:10])
        if len(rows) > 10:
            shown += f" and {len(rows) - 10} more"
        n = len(rows)
        return (f"{n} other agent{'s are' if n > 1 else ' is'} working on this repo: {shown}. Call the `peers` and "
                "`notes` tools before editing shared files, `claim` the files you are about to change, and leave a "
                "`note` about changes the others must know of (renames, moved files, changed interfaces).")

    def prune(self):
        """Drop expired claims, notes older than `notes_retention_days` or from tasks Done for over a day, and the
        changed-file sets of finished tasks."""
        days = float(self.settings().get("notes_retention_days", 7))
        now, day_ago = self.clock(), (utcnow() - timedelta(days=1)).isoformat()
        with self.db_lock:
            self.db.execute("delete from claims where expires <= ?", (now,))
            self.db.execute("delete from notes where ts < ?", (now - days * 86400,))
            self.db.execute("delete from notes where key in "
                            "(select key from tasks where phase = 'done' and done_at < ?)", (day_ago,))
            self.db.execute("delete from task_files where key in "
                            "(select key from tasks where phase in ('done', 'epic'))")
            self.db.commit()

    def estimate(self, task, params):
        left = params.get("remaining_steps")
        if isinstance(left, bool) or not isinstance(left, int) or not 1 <= left <= 1000:
            raise ValueError("`remaining_steps` must be a whole number from 1 to 1000")
        if not self.on_estimate:
            raise ValueError("no running job to estimate")
        eta = self.on_estimate(task["key"], left)
        return {"eta": eta.astimezone().strftime("%H:%M %Z") if eta else None}

    # --- issues ---

    def tools(self, task, params):
        """The caller's MCP tools: an agent's (with a token) get the coordination tools and create_issue, the owner's
        sessions create_issue and update_card. Their schemas come from the board's current fields."""
        tools = list(TOOLS) if task["repo"] else []
        if self.board:
            help = self.settings().get("field_help")
            tools.append({"name": "create_issue", "description": CREATE_ISSUE,
                          "inputSchema": self.board.issue_schema(task["repo"], help)})
            if not task["repo"]:
                tools.append({"name": "update_card", "description": UPDATE_CARD,
                              "inputSchema": self.board.card_schema(help)})
        return {"tools": tools}

    def create_issue(self, task, params):
        if not self.board:
            raise ValueError("no board to put the issue on")
        args = {k: v for k, v in params.items() if k not in ("protocol", "token")}
        now = self.clock()
        with self.lock:
            recent = [t for t in self.created.get(task["key"], []) if t > now - 3600]
            if len(recent) >= self.ISSUES_PER_HOUR:
                raise ValueError(f"rate limit: at most {self.ISSUES_PER_HOUR} issues per hour")
            self.created[task["key"]] = recent
        self.board.check_issue(args, task["repo"])  # nothing counts against the limit until it is valid
        with self.lock:
            self.created[task["key"]].append(now)
        out = self.board.create_issue(args, task["repo"])
        log.info("%s created %s#%s", task["key"], out["repo"], out["number"])
        return out

    def update_card(self, task, params):
        """Only the owner's sessions: an agent changing cards (its own Model, say) is not wanted."""
        if task["repo"] or not self.board:
            raise ValueError("update_card is only for the owner's sessions")
        out = self.board.update_card({k: v for k, v in params.items() if k not in ("protocol", "token")})
        log.info("owner updated %s: %s", out["url"], out["fields"])
        return out

    # --- rpc ---

    def handle(self, req):
        """One JSON-RPC request -> its response (None for a notification)."""
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
            return rpc_error(req.get("id") if isinstance(req, dict) else None, -32600, "invalid request")
        if "id" not in req:
            return None
        rid, params = req["id"], req.get("params")
        if not isinstance(params, dict):
            return rpc_error(rid, -32602, "params must be an object")
        if params.get("protocol") != PROTOCOL:
            return rpc_error(rid, self.UNSUPPORTED_PROTOCOL,
                             f"unsupported protocol {params.get('protocol')!r}; this daemon speaks {PROTOCOL}")
        method = self.methods.get(req["method"])
        if method is None:
            return rpc_error(rid, -32601, f"unknown method {req['method']!r}")
        with self.lock:
            task = self.tokens.get(params.get("token"))
        if task is None and not params.get("token") and req["method"] in OWNER_METHODS:
            task = {"key": "owner", "repo": None, "worktree": None, "base": None}
        if task is None:
            return rpc_error(rid, self.UNKNOWN_TOKEN, "unknown or expired token")
        try:
            return {"jsonrpc": "2.0", "id": rid, "result": method(task, params)}
        except Exception as e:
            log.warning("%s: %s failed: %s", task["key"], req["method"], e)
            return rpc_error(rid, self.FAILED, str(e)[-1500:])

    def serve(self, path):
        """Listen on the Unix socket `path` (mode 0600) in a background thread."""
        path = Path(path)
        if path.exists():
            with socket.socket(socket.AF_UNIX) as s:
                try:
                    s.connect(str(path))
                except OSError:
                    path.unlink()  # left behind by a daemon that died
                else:
                    raise SystemExit(f"another agentd is listening on {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        old = os.umask(0o177)
        try:
            self.server = socketserver.ThreadingUnixStreamServer(str(path), _Conn)
        finally:
            os.umask(old)
        self.server.daemon_threads = True
        self.server.coord, self.path = self, path
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.path.unlink(missing_ok=True)
            self.server = None
        if self.own_db:
            self.db.close()


class _Conn(socketserver.StreamRequestHandler):
    """One client connection: a request per line, a response per line."""

    def handle(self):
        for line in self.rfile:
            if not line.strip():
                continue
            try:
                req = json.loads(line)
            except ValueError:
                resp = rpc_error(None, -32700, "parse error")
            else:
                resp = self.server.coord.handle(req)
            if resp is not None:
                self.wfile.write(json.dumps(resp).encode() + b"\n")
                self.wfile.flush()


def human(n):
    """A token count for a card: 950, 45k, 1.2M."""
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.0f}k"
    return f"{n / 1_000_000:.1f}M"


def stream(args, cwd, timeout, on_event, input=None):
    """subprocess.run(args, capture_output=True, text=True, timeout=timeout) that also hands every stdout line that
    parses as a JSON object to `on_event` as it arrives."""
    p = subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    err, killed = [], threading.Event()

    def feed():
        try:
            p.stdin.write(input)
            p.stdin.close()
        except OSError:  # the agent exited before reading it all; its exit code says why
            pass

    def kill():
        killed.set()
        p.kill()

    reader = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
    reader.start()
    if input is not None:
        threading.Thread(target=feed, daemon=True).start()
    timer = threading.Timer(timeout, kill)
    timer.start()
    out = []
    try:
        with p:  # closes the pipes
            for line in p.stdout:
                out.append(line)
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    try:
                        on_event(ev)
                    except Exception as e:  # the numbers on the card are never worth a failed run
                        log.warning("progress event failed: %s", e)
            code = p.wait()
            reader.join()
    finally:
        timer.cancel()
        if p.poll() is None:
            p.kill()
    if killed.is_set():
        raise subprocess.TimeoutExpired(args, timeout)
    return subprocess.CompletedProcess(args, code, "".join(out), "".join(err))


class Progress:
    """One job's numbers so far (runtime, tokens, steps, cost), for the card's progress field.

    A job is every turn between picking the card up and parking it: a rebase turn and a fallback agent's turns count
    too. `history` is how many seconds finished jobs like it took, and `rate` their seconds per step, for the ETA."""

    def __init__(self, agent, history=(), rate=None):
        self.agent, self.history, self.rate = agent, sorted(history), rate
        self.started = utcnow()
        self.lock = threading.Lock()
        self.tokens_in = self.tokens_out = self.steps = 0  # turns that finished
        self.cost = None
        self.live = {}  # message id -> usage, for the Claude turn running now
        self.estimate = None  # (steps done, steps left) when the agent last called `estimate`

    def event(self, ev):
        """A `claude --output-format stream-json` or `codex exec --json` event."""
        kind = ev.get("type")
        with self.lock:
            if kind == "assistant":  # one event per content block, each with the message's usage so far
                msg = ev.get("message") or {}
                self.live[msg.get("id")] = msg.get("usage") or {}
            elif kind == "result":  # the turn's totals replace what its messages said
                self.live = {}
                self.add(ev.get("usage") or {})
                self.steps += ev.get("num_turns") or 0
                if ev.get("total_cost_usd") is not None:
                    self.cost = (self.cost or 0) + ev["total_cost_usd"]
            elif kind == "item.completed":
                self.steps += 1
            elif kind == "turn.completed":
                u = ev.get("usage") or {}  # Codex: input_tokens already counts the cached ones
                self.tokens_in += u.get("input_tokens") or 0
                self.tokens_out += u.get("output_tokens") or 0

    def estimated(self, left):
        """The agent expects `left` more steps -> the new ETA."""
        with self.lock:
            steps = self.steps + len(self.live)
            self.estimate = (steps, left)
        return self.eta(utcnow(), steps)

    def eta(self, now, steps):
        """When the job should end, or None with nothing to go by. Once the agent estimated the steps left, they are
        timed at this job's own pace (after 10 steps) or that of finished jobs. Otherwise, or when the agent ran past
        its estimate, it is the median length of the finished jobs that took longer than this one has so far, or of
        the longest one when none did (the ETA is then past)."""
        elapsed = (now - self.started).total_seconds()
        if self.estimate and (left := sum(self.estimate) - steps) > 0:
            rate = elapsed / steps if steps >= 10 else self.rate or (elapsed / steps if steps >= 3 else None)
            if rate:
                return now + timedelta(seconds=left * rate)
        if not self.history:
            return None
        return self.started + timedelta(seconds=statistics.median([s for s in self.history if s > elapsed] or
                                                                  self.history[-1:]))

    def add(self, u):
        self.tokens_in += sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                      "cache_read_input_tokens"))
        self.tokens_out += u.get("output_tokens") or 0

    def text(self, final=False):
        """E.g. "Claude · 12m · ETA ~14:20 · 1.2M in / 45k out · 23 steps"; with `final`, how the job ended up."""
        with self.lock:
            live = self.live.values()
            t_in = self.tokens_in + sum(sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                                    "cache_read_input_tokens")) for u in live)
            t_out = self.tokens_out + sum(u.get("output_tokens") or 0 for u in live)
            steps = self.steps + len(self.live)
            cost = self.cost
        now = utcnow()
        mins = int((now - self.started).total_seconds() // 60)
        took = f"{mins // 60}h{mins % 60:02d}m" if mins >= 60 else f"{mins}m"
        parts = [AGENT_NAMES.get(self.agent, self.agent), f"took {took}" if final else took]
        if not final and (eta := self.eta(now, steps)):
            at = eta.astimezone().strftime("%H:%M")
            parts.append(f"ETA ~{at}" if eta > now else f"past ETA ~{at}")
        if t_in or t_out:
            parts.append(f"{human(t_in)} in / {human(t_out)} out")
        if steps:
            parts.append(f"{steps} step{'s' * (steps != 1)}")
        if final and cost:
            parts.append(f"${cost:.2f}")
        if final:
            parts.append(f"ended {now.astimezone().strftime('%b %d %H:%M')}")
        return " · ".join(parts)


def run_hook(cmd, cwd, timeout):
    """`bash -c cmd` in `cwd`, in its own process group -> (exit code, stdout and stderr interleaved). The exit code
    is None when it ran past `timeout` seconds; then the whole group is killed."""
    p = subprocess.Popen(["bash", "-c", cmd], cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            out, _ = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # something outside the group still holds the pipe
            p.kill()
            out = ""
        return None, out


class PostMerge:
    """Runs a repo's `post_merge` command in its main clone after its PRs merge, so a deployment that runs from the
    clone stays in step with the remote.

    Runs happen in a background thread, one at a time per repo. PRs that merge in the same poll, or while a run is
    going, share the next run. A failed run is reported on each merged issue and never retried."""

    LOG_DIR = STATE_DIR / "post_merge"
    TAIL_LINES = 40

    def __init__(self, fetch, comment, notify, log_dir=None):
        self.fetch, self.comment, self.notify = fetch, comment, notify  # Coord.fetch, Daemon.comment, Daemon.notify
        self.log_dir = Path(log_dir or self.LOG_DIR)
        self.lock = threading.Lock()
        self.pending = {}  # repo -> {"rc": its repo table, "tasks": [merged tasks]} waiting for the next run
        self.threads = {}  # repo -> the thread running its hook

    def add(self, repo, rc, t):
        """Queue a run for `repo` because task `t`'s PR merged. Nothing without `post_merge` in `rc`."""
        if not rc.get("post_merge"):
            return
        with self.lock:
            p = self.pending.setdefault(repo, {"tasks": []})
            p["rc"] = rc  # the newest config wins
            if all(x["key"] != t["key"] for x in p["tasks"]):
                p["tasks"].append({"key": t["key"], "number": t["number"], "pr": t["pr"], "base": t["base"]})

    def start(self):
        """Start a thread for each repo with merges queued and no run going. The daemon calls it after each poll;
        a running thread picks up what was queued meanwhile by itself."""
        with self.lock:
            for repo in self.pending:
                if repo not in self.threads:
                    th = threading.Thread(target=self.loop, args=(repo,), daemon=True, name=f"post_merge {repo}")
                    self.threads[repo] = th
                    th.start()

    def loop(self, repo):
        while True:
            with self.lock:
                batch = self.pending.pop(repo, None)
                if batch is None:
                    del self.threads[repo]
                    return
            try:
                self.run(repo, batch["rc"], batch["tasks"])
            except Exception:
                log.exception("%s: post_merge failed", repo)

    def log_path(self, repo):
        return self.log_dir / f"{repo.replace('/', '-')}.log"

    def run(self, repo, rc, tasks):
        src = Path(rc["path"]).expanduser()
        base = rc.get("base") or tasks[-1]["base"]
        prs = ", ".join(f"#{x['pr']}" for x in tasks)
        try:  # so a `git pull` in the hook sees the merge
            self.fetch(git_common_dir(src), base)
        except Exception as e:
            log.warning("%s: fetch before post_merge failed: %s", repo, e)
        minutes = float(rc.get("post_merge_timeout_minutes", 15))
        log.info("%s: running post_merge for PR %s in %s", repo, prs, src)
        began = time.monotonic()
        code, out = run_hook(rc["post_merge"], src, minutes * 60)
        took = time.monotonic() - began
        what = f"timed out after {minutes:g} minutes" if code is None else f"exited with code {code}"
        path = self.log_path(repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        if out and not out.endswith("\n"):
            out += "\n"
        with path.open("a") as f:
            f.write(f"=== {utcnow().isoformat(timespec='seconds')} PR {prs}\n$ {rc['post_merge']}\n{out}"
                    f"--- {what} after {took:.1f}s\n\n")
        if code == 0:
            log.info("%s: post_merge for PR %s done in %.0fs", repo, prs, took)
            return
        log.warning("%s: post_merge for PR %s %s; output in %s", repo, prs, what, path)
        tail = "\n".join(out.rstrip().splitlines()[-self.TAIL_LINES:]) or "(no output)"
        fence = "`" * max(3, 1 + max((len(m) for m in re.findall(r"`+", tail)), default=0))
        for x in tasks:
            body = (f"The `post_merge` command for {repo} {what} after PR #{x['pr']} merged. I left the clone at "
                    f"`{src}` as it is and won't retry: fix it there by hand. The full output is in `{path}`.\n\n"
                    f"Last {self.TAIL_LINES} lines:\n\n{fence}\n{tail}\n{fence}")
            try:
                self.comment(repo, x["number"], body)
            except Exception as e:
                log.warning("%s: post_merge failure comment failed: %s", x["key"], e)
            self.notify(x["key"], "post-merge failed", x["pr"])


class Board:
    FIELDS_QUERY = """query($owner: String!, $number: Int!) { user(login: $owner) { projectV2(number: $number) {
      fields(first: 50) { nodes { ... on ProjectV2FieldCommon { id name dataType }
        ... on ProjectV2SingleSelectField { options { id name description } } } } } } }"""
    SETTABLE = ("SINGLE_SELECT", "NUMBER", "DATE", "TEXT")  # field types item-edit can write
    ISSUE_KEYS = ("repo", "title", "body", "labels", "parent")  # create_issue arguments that are not board fields

    def __init__(self, owner, number, progress="Progress"):
        self.owner, self.number, self.progress = owner, str(number), progress
        self.project_id = gh_json("project", "view", self.number, "--owner", owner, "--format", "json")["id"]
        self.load_fields()

    def load_fields(self):
        """Read the board's fields: Status, the optional progress text field (a running card's runtime, ETA and
        tokens), and `issue_fields`, the ones create_issue fills (by argument name, e.g. "target_date")."""
        nodes = gh_json("api", "graphql", "-f", f"query={self.FIELDS_QUERY}", "-f", f"owner={self.owner}",
                        "-F", f"number={self.number}")["data"]["user"]["projectV2"]["fields"]["nodes"]
        fields = {f["name"]: f for f in nodes if f.get("dataType") in self.SETTABLE}
        status = fields.get("Status") or {"options": []}
        options = {o["name"]: o["id"] for o in status["options"]}
        missing = [s for s in STATUSES if s not in options]
        if missing:
            raise SystemExit(f"Status field is missing options: {missing}")
        progress = fields.get(self.progress)
        issue_fields = {}
        for name, f in fields.items():
            arg = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
            if name not in ("Status", self.progress) and arg and arg not in self.ISSUE_KEYS:
                issue_fields.setdefault(arg, f)
        self.field_id, self.options = status["id"], options
        self.progress_id = progress["id"] if progress and progress["dataType"] == "TEXT" else None
        self.issue_fields = issue_fields

    # `gh project item-list` serves a stale Status for a while after an edit, which
    # would relaunch finished cards, so read the field through GraphQL instead.
    ITEMS_QUERY = """query($owner: String!, $number: Int!, $cursor: String) {
      user(login: $owner) { projectV2(number: $number) { items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { id
          fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          model: fieldValueByName(name: "Model") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          size: fieldValueByName(name: "Size") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          content { __typename ... on Issue { number title body state repository { nameWithOwner }
            subIssues(first: 50) { nodes { id number title state repository { nameWithOwner } } } } } } } } } }"""

    def items(self):
        items, cursor = [], None
        while True:
            args = ["api", "graphql", "-f", f"query={self.ITEMS_QUERY}", "-f", f"owner={self.owner}",
                    "-F", f"number={self.number}"]
            if cursor:
                args += ["-f", f"cursor={cursor}"]
            page = gh_json(*args)["data"]["user"]["projectV2"]["items"]
            for n in page["nodes"]:
                c = n.get("content") or {}
                items.append({"id": n["id"], "status": (n.get("fieldValueByName") or {}).get("name"),
                              "content": {"type": c.get("__typename"), "number": c.get("number"),
                                          "title": c.get("title"), "body": c.get("body"),
                                          "model": (n.get("model") or {}).get("name"), "state": c.get("state"),
                                          "size": (n.get("size") or {}).get("name"),
                                          "repository": (c.get("repository") or {}).get("nameWithOwner", ""),
                                          "subs": [{"id": s["id"], "number": s["number"], "title": s["title"],
                                                    "open": s["state"] == "OPEN",
                                                    "repository": s["repository"]["nameWithOwner"]}
                                                   for s in ((c.get("subIssues") or {}).get("nodes") or [])]}})
            if not page["pageInfo"]["hasNextPage"]:
                return items
            cursor = page["pageInfo"]["endCursor"]

    def add(self, content_id):
        """Put an issue on the board -> its item id."""
        q = """mutation($p: ID!, $c: ID!) { addProjectV2ItemById(input: {projectId: $p, contentId: $c}) { item { id } } }"""
        return gh_json("api", "graphql", "-f", f"query={q}", "-f", f"p={self.project_id}",
                       "-f", f"c={content_id}")["data"]["addProjectV2ItemById"]["item"]["id"]

    def set_status(self, item_id, status):
        sh(["gh", "project", "item-edit", "--id", item_id, "--project-id", self.project_id,
            "--field-id", self.field_id, "--single-select-option-id", self.options[status]])

    def field_props(self, help=None):
        """The board fields as schema properties -> (properties, names of the single-select ones). `help` maps field
        names to guidance on picking a value."""
        help, props, selects = help or {}, {}, []
        for arg, f in self.issue_fields.items():
            desc = f"The card's {f['name']} field."
            if help.get(f["name"]):
                desc += " " + help[f["name"]]
            if f["dataType"] == "SINGLE_SELECT":
                opts = f["options"]
                if not opts:
                    continue
                said = "; ".join(f"{o['name']}: {o['description']}" for o in opts if o.get("description"))
                props[arg] = {"type": "string", "enum": [o["name"] for o in opts],
                              "description": desc + (f" ({said})" if said else "")}
                selects.append(arg)
            elif f["dataType"] == "NUMBER":
                props[arg] = {"type": "number", "description": desc}
            elif f["dataType"] == "DATE":
                props[arg] = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$", "description": desc + " YYYY-MM-DD"}
            else:
                props[arg] = {"type": "string", "description": desc}
        return props, selects

    PARENT = {"type": "string", "description": "Epic to add this to as a sub-issue: \"#12\" in the same repo or "
                                               "\"owner/name#12\""}

    def issue_schema(self, repo=None, help=None):
        """create_issue's input schema: every single-select field is required, from the board's current options;
        the other fields are optional. `repo` is the default repo (required without one)."""
        fields, selects = self.field_props(help)
        props = {
            "repo": {"type": "string", "description": "owner/name" + (f"; default {repo}" if repo else "")},
            "title": {"type": "string", "description": "Short imperative title, e.g. \"Add CSV export to reports\""},
            "body": {"type": "string", "description": "Markdown. The full brief for the agent that will work on it "
                     "without you: goal, context, where in the code, acceptance criteria, what is out of scope."},
            "labels": {"type": "array", "items": {"type": "string"}, "description": "Existing labels of the repo"},
            "parent": self.PARENT, **fields}
        required = ["title", "body"] if repo else ["repo", "title", "body"]
        return {"type": "object", "properties": props, "required": required + selects, "additionalProperties": False}

    def card_schema(self, help=None):
        """update_card's input schema: the issue, then any board fields to set (Status stays the owner's)."""
        fields, _ = self.field_props(help)
        props = {"issue": {"type": "string", "description": "\"owner/name#12\" or an issue URL"},
                 "parent": self.PARENT, **fields}
        return {"type": "object", "properties": props, "required": ["issue"], "additionalProperties": False}

    @staticmethod
    def parse_ref(ref, repo=None):
        """"#12", "12", "owner/name#12" or an issue URL -> (repo, number); None if it is none of those."""
        ref = str(ref).strip()
        if m := re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)/?", ref):
            return m[1], int(m[2])
        m = re.fullmatch(r"(?:([\w.-]+/[\w.-]+))?#?(\d+)", ref)
        return (m[1] or repo, int(m[2])) if m and (m[1] or repo) else None

    def check_args(self, args, schema, errors):
        for k in args:
            if k not in schema["properties"]:
                errors.append(f"unknown argument {k!r}")
        for k in schema["required"]:
            if args.get(k) in (None, ""):
                errors.append(f"`{k}` is required" + (f": one of {schema['properties'][k]['enum']}"
                                                      if "enum" in schema["properties"].get(k, {}) else ""))

    def check_parent(self, args, repo, errors):
        if args.get("parent") in (None, ""):
            return None
        parent = self.parse_ref(args["parent"], repo)
        if not parent:
            errors.append(f"`parent` must be \"#12\" or \"owner/name#12\", not {args['parent']!r}")
        return parent

    def check_fields(self, args, errors):
        """The board-field arguments in `args` -> {field name: value}; problems go to `errors`."""
        values = {}
        for arg, f in self.issue_fields.items():
            v = args.get(arg)
            if v in (None, ""):
                continue
            if f["dataType"] == "SINGLE_SELECT":
                option = next((o for o in f["options"] if o["name"].lower() == str(v).lower()), None)
                if option is None:
                    errors.append(f"`{arg}` must be one of {[o['name'] for o in f['options']]}, not {v!r}")
                    continue
                v = option["name"]
            elif f["dataType"] == "NUMBER":
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    errors.append(f"`{arg}` must be a number")
                    continue
            elif f["dataType"] == "DATE":
                try:
                    datetime.strptime(str(v), "%Y-%m-%d")
                except ValueError:
                    errors.append(f"`{arg}` must be a date as YYYY-MM-DD, not {v!r}")
                    continue
            elif not isinstance(v, str):
                errors.append(f"`{arg}` must be a string")
                continue
            values[f["name"]] = v
        return values

    def check_issue(self, args, repo=None):
        """Validate create_issue `args` against the schema -> (repo, title, body, labels, parent, {field: value}).
        Raises ValueError naming every problem, before anything is created."""
        errors = []
        self.check_args(args, self.issue_schema(repo), errors)
        repo = args.get("repo") or repo
        if repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", str(repo)):
            errors.append(f"`repo` must be owner/name, not {repo!r}")
        title, body = args.get("title"), args.get("body")
        if title is not None and (not isinstance(title, str) or not title.strip() or len(title) > 256):
            errors.append("`title` must be a non-empty string of at most 256 characters")
        if body is not None and not isinstance(body, str):
            errors.append("`body` must be a string")
        labels = args.get("labels") or []
        if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
            errors.append("`labels` must be a list of label names")
        parent = self.check_parent(args, repo, errors)
        values = self.check_fields(args, errors)
        if errors:
            raise ValueError("; ".join(errors))
        return repo, title.strip(), body, [x.strip() for x in labels], parent, values

    def check_card(self, args):
        """Validate update_card `args` -> (repo, number, parent, {field: value}); ValueError naming every problem."""
        errors = []
        self.check_args(args, self.card_schema(), errors)
        ref = self.parse_ref(args["issue"]) if args.get("issue") not in (None, "") else None
        if args.get("issue") not in (None, "") and not ref:
            errors.append(f"`issue` must be \"owner/name#12\" or an issue URL, not {args['issue']!r}")
        parent = self.check_parent(args, ref and ref[0], errors)
        values = self.check_fields(args, errors)
        if not errors and not values and not parent:
            errors.append("nothing to set: pass at least one field or `parent`")
        if errors:
            raise ValueError("; ".join(errors))
        return *ref, parent, values

    def set_fields(self, item, node, values, parent, done):
        """Set `values` ({field name: value}) on board item `item` and add issue `node` to `parent`, recording what
        was set in `done` -> the problems, as warnings."""
        warnings = []
        for name, v in values.items():
            f = next(f for f in self.issue_fields.values() if f["name"] == name)
            if f["dataType"] == "SINGLE_SELECT":
                flag = ["--single-select-option-id", next(o["id"] for o in f["options"] if o["name"] == v)]
            else:
                flag = [{"NUMBER": "--number", "DATE": "--date"}.get(f["dataType"], "--text"), str(v)]
            try:
                sh(["gh", "project", "item-edit", "--id", item, "--project-id", self.project_id,
                    "--field-id", f["id"], *flag])
                done[name] = v
            except RuntimeError as e:
                warnings.append(f"{name} not set: {e}")
        if parent:
            try:
                pid = gh_json("issue", "view", str(parent[1]), "-R", parent[0], "--json", "id")["id"]
                q = "mutation($p: ID!, $c: ID!) { addSubIssue(input: {issueId: $p, subIssueId: $c}) { issue { id } } }"
                sh(["gh", "api", "graphql", "-f", f"query={q}", "-f", f"p={pid}", "-f", f"c={node}"])
                done["Parent issue"] = f"{parent[0]}#{parent[1]}"
            except RuntimeError as e:
                warnings.append(f"not added to {parent[0]}#{parent[1]}: {e}")
        return warnings

    def create_issue(self, args, repo=None):
        """Create the issue, put it on the board in Backlog and fill its fields -> what was done. Problems after the
        issue exists (a field that could not be set, a missing Epic) are reported, not raised."""
        repo, title, body, labels, parent, values = self.check_issue(args, repo)
        cmd = ["gh", "issue", "create", "-R", repo, "--title", title, "--body", body or ""]
        for label in labels:
            cmd += ["--label", label]
        url = sh(cmd).strip().splitlines()[-1]
        number = int(url.rstrip("/").rsplit("/", 1)[1])
        node = gh_json("issue", "view", str(number), "-R", repo, "--json", "id")["id"]
        item = self.add(node)
        self.set_status(item, "Backlog")
        done = {"Status": "Backlog"}
        warnings = self.set_fields(item, node, values, parent, done)
        return {"url": url, "repo": repo, "number": number, "fields": done, "warnings": warnings}

    ITEM_QUERY = """query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) {
      issue(number: $number) { id projectItems(first: 50) { nodes { id project { id } } } } } }"""

    def update_card(self, args):
        """Set board fields on an existing issue's card; an issue not on the board yet is added in Backlog."""
        repo, number, parent, values = self.check_card(args)
        owner, name = repo.split("/")
        issue = gh_json("api", "graphql", "-f", f"query={self.ITEM_QUERY}", "-f", f"owner={owner}",
                        "-f", f"name={name}", "-F", f"number={number}")["data"]["repository"]["issue"]
        if not issue:
            raise ValueError(f"no issue {repo}#{number}")
        item = next((n["id"] for n in issue["projectItems"]["nodes"] if n["project"]["id"] == self.project_id), None)
        done = {}
        if item is None:
            item = self.add(issue["id"])
            self.set_status(item, "Backlog")
            done["Status"] = "Backlog"
        warnings = self.set_fields(item, issue["id"], values, parent, done)
        return {"url": f"https://github.com/{repo}/issues/{number}", "fields": done, "warnings": warnings}

    def set_progress(self, item_id, text):
        if self.progress_id:
            sh(["gh", "project", "item-edit", "--id", item_id, "--project-id", self.project_id,
                "--field-id", self.progress_id, "--text", text])


class Daemon:
    def __init__(self, cfg):
        self.cfg = cfg
        self.owner = cfg["owner"]
        self.repos = cfg.get("repos", {})
        self.clones = None  # "owner/name" (lowercase) -> local clone path, from scan_clones()
        self.board = Board(self.owner, cfg["project"], cfg.get("progress_field", "Progress"))
        if not self.board.progress_id:
            log.info("no %r text field on the board; running cards get no runtime/ETA/tokens",
                     cfg.get("progress_field", "Progress"))
        self.root = Path(cfg.get("worktree_root", "~/agents/worktrees")).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.db = open_db(STATE_DIR / "agentd.db")
        self.lock = threading.Lock()
        self.running = {}
        self.cleaning = {}  # task key -> the thread running its idle `clean` (see trim)
        self.fb_seen = {}  # task key -> GitHub time of the newest feedback handed to its next run
        self.progress = {}  # task key -> Progress of its running job
        self.swept_at = None  # time.monotonic() of the last sweep
        self.prs_swept_at = None  # time.monotonic() of the last orphaned-PR sweep
        self.coord = Coord(lambda: self.cfg, self.db, self.lock)
        self.coord.board = self.board
        self.coord.on_estimate = self.estimated
        self.coord.serve(socket_path())
        self.hooks = PostMerge(self.coord.fetch, self.comment, self.notify)
        self.code = code_stamp()  # the source this process loaded
        self.restart_for = None  # stamp of new code waiting for running work to finish (see restart_due)
        self.bad_code = None  # stamp of new code that failed to compile; not loaded until it changes again

    # --- state ---------------------------------------------------------------

    def get(self, key):
        with self.lock:
            return self.db.execute("select * from tasks where key=?", (key,)).fetchone()

    def put(self, key, **kw):
        # Parking starts the idle clock for `clean`; the next run allows another clean.
        if kw.get("phase") in PARKED:
            kw.setdefault("parked_at", utcnow().isoformat())
        elif kw.get("phase") == "running":
            kw.setdefault("cleaned_at", None)
        with self.lock:
            cols = ", ".join(kw)
            marks = ", ".join("?" * len(kw))
            updates = ", ".join(f"{k}=excluded.{k}" for k in kw)
            self.db.execute(f"insert into tasks(key, {cols}) values(?, {marks}) "
                            f"on conflict(key) do update set {updates}", (key, *kw.values()))
            self.db.commit()

    def limited_until(self, agent):
        """When `agent`'s usage limit lifts, or None if it has usage left."""
        with self.lock:
            row = self.db.execute("select until from limits where agent=?", (agent,)).fetchone()
        until = row and parse_ts(row["until"])
        return until if until and until > utcnow() else None

    def set_limit(self, agent, until):
        with self.lock:
            self.db.execute("insert into limits(agent, until) values(?, ?) on conflict(agent) do update "
                            "set until=excluded.until", (agent, until.isoformat()))
            self.db.commit()

    def opt(self, rc, name, default=None):
        """A per-repo setting, falling back to the top-level one."""
        return rc.get(name, self.cfg.get(name, default))

    def agents(self, repo):
        return [a for a in self.opt(self.repo_table(repo), "agents", ["claude"]) if a in AGENT_NAMES]

    def pick(self, repo, prefer=None):
        """The agent to run on `repo`: `prefer` if it has usage left, else the first one that has; None if none has."""
        free = [a for a in self.agents(repo) if not self.limited_until(a)]
        return prefer if prefer in free else next(iter(free), None)

    @staticmethod
    def session_agent(t):
        """The agent whose session the task can resume (rows from before the fallback are Claude's)."""
        return (t["agent"] or "claude") if t and t["session"] else None

    def recover(self):
        """Tasks that were running when the daemon died go back to Ready when their session can be resumed
        (Claude's id is saved before the run starts); the rest (Codex, whose id comes at the end) are parked.
        No run survived the restart, so no claim is held any more."""
        self.coord.drop_claims()
        for t in self.db.execute("select * from tasks where phase='running'").fetchall():
            log.warning("recovering interrupted task %s", t["key"])
            if self.session_agent(t) == "claude" and t["worktree"] and Path(t["worktree"]).exists():
                self.comment(t["repo"], t["number"], "The daemon restarted while I was working. I'll pick up where I left off.")
                self.board.set_status(t["item_id"], "Ready")
                self.put(t["key"], phase="interrupted")
                continue
            self.comment(t["repo"], t["number"], "The daemon restarted while I was working. "
                         "Move the card to **Ready** to resume.")
            self.board.set_status(t["item_id"], "Needs input")
            self.put(t["key"], phase="waiting")
            self.notify(t["key"], "interrupted by a restart")
        self.sweep()

    # --- github --------------------------------------------------------------

    def comment(self, repo, number, body):
        sh(["gh", "issue", "comment", str(number), "-R", repo, "--body", f"{MARK}\n\n{body}"])

    def publish_shots(self, t, summary):
        """Upload the screenshots `summary` embeds from the worktree's SHOTS_DIR to SHOTS_BRANCH and point the
        links there, so they render on the PR (also for private repos: the viewer's GitHub login fetches them)."""
        refs = dict.fromkeys(SHOTS_RE.findall(summary))
        if not refs:
            return summary
        repo, wt = t["repo"], Path(t["worktree"])
        stamp = utcnow().strftime("%Y%m%d-%H%M%S")
        try:
            self.ensure_shots_branch(repo)
        except Exception as e:
            log.warning("%s: no %s branch: %s", t["key"], SHOTS_BRANCH, e)
            return SHOTS_RE.sub(lambda m: f"]({m[1]}) _(upload failed)_", summary)
        for rel, name in refs:
            f = wt / rel
            path = f"{t['number']}/{stamp}-{name}"
            try:
                body = {"message": f"Screenshot for #{t['number']}", "branch": SHOTS_BRANCH,
                        "content": base64.b64encode(f.read_bytes()).decode()}
                sh(["gh", "api", "-X", "PUT", f"repos/{repo}/contents/{path}", "--input", "-"], input=json.dumps(body))
                new = f"https://github.com/{repo}/blob/{SHOTS_BRANCH}/{path}?raw=true"
            except Exception as e:
                log.warning("%s: screenshot %s not uploaded: %s", t["key"], rel, e)
                new = f"{rel}) _(upload failed"
            summary = summary.replace(f"]({rel})", f"]({new})")
        return summary

    def ensure_shots_branch(self, repo):
        """Create SHOTS_BRANCH as a parentless commit with a README if the repo lacks it."""
        if subprocess.run(["gh", "api", f"repos/{repo}/git/ref/heads/{SHOTS_BRANCH}"], capture_output=True).returncode == 0:
            return
        blob = gh_json("api", "-X", "POST", f"repos/{repo}/git/blobs", "-f", "encoding=utf-8",
                       "-f", "content=Screenshots agentd attached to pull requests. Never merged.\n")["sha"]
        tree = json.loads(sh(["gh", "api", "-X", "POST", f"repos/{repo}/git/trees", "--input", "-"], input=json.dumps(
            {"tree": [{"path": "README.md", "mode": "100644", "type": "blob", "sha": blob}]})))["sha"]
        commit = gh_json("api", "-X", "POST", f"repos/{repo}/git/commits", "-f", "message=agentd screenshots",
                         "-f", f"tree={tree}")["sha"]
        sh(["gh", "api", "-X", "POST", f"repos/{repo}/git/refs", "-f", f"ref=refs/heads/{SHOTS_BRANCH}", "-f", f"sha={commit}"])

    def notify(self, key, event, pr=None, wait=False):
        """Tell the owner that task `key` reached `event` (a key of EVENTS); `pr` is its PR number, if any.
        A `key` without "#" is about the daemon itself. With `wait`, Telegram is sent before returning."""
        cmd = self.cfg.get("notify_cmd", ["notify-send", "agentd"])
        if cmd:
            try:
                subprocess.run([*cmd, f"{key} {event}"], capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired) as e:  # e.g. no notify-send on a headless box
                log.warning("notify_cmd failed: %s", e)
        tg = self.cfg.get("telegram")
        if tg:
            t = self.get(key)
            text = self.telegram_text(key, event, t["title"] if t else None, pr)
            if wait:
                self.telegram(tg, text)
            else:
                threading.Thread(target=self.telegram, args=(tg, text), daemon=True).start()

    @staticmethod
    def telegram_text(key, event, title=None, pr=None):
        """The status on its own line, then the issue as a short link with its title, then the PR."""
        emoji, label = EVENTS.get(event, ("🔔", event))
        if "#" not in key:
            return f"{emoji} <b>{html.escape(label)}</b>\n{html.escape(key)}"
        repo, n = key.split("#")
        base = f"https://github.com/{repo}"
        issue = f'<a href="{base}/issues/{n}">{html.escape(repo.split("/")[1])}#{n}</a>'
        lines = [f"{emoji} <b>{html.escape(label)}</b>", f"{issue} {html.escape(title)}" if title else issue]
        if pr:
            lines.append(f'<a href="{base}/pull/{pr}">PR #{pr}</a>')
        return "\n".join(lines)

    @staticmethod
    def telegram(tg, text):
        """Send the HTML `text` to a Telegram chat through the Bot API."""
        try:
            token = Path(tg.get("token_file", "~/.config/agentd/telegram-token")).expanduser().read_text().strip()
            data = urllib.parse.urlencode({"chat_id": tg["chat_id"], "text": text, "parse_mode": "HTML",
                                           "link_preview_options": json.dumps({"is_disabled": True})}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15).close()
        except Exception as e:  # never let a notification stop the daemon
            log.warning("telegram notification failed: %s", e)

    def feedback(self, t, review=False):
        """Owner comments on the issue and PR posted since the agent's last run.

        With `review`, for a card waiting In review: "" unless the PR is still open and one of the new comments
        contains `review_codeword` (all caps, whole words), the owner's sign that the round of comments is done."""
        since = parse_ts(t["since"])
        found = []

        def add(login, ts, body, where):  # GitHub logins are case-insensitive
            if (login or "").lower() == self.owner.lower() and MARK not in (body or "") and body and parse_ts(ts) > since:
                found.append((ts, f"[{where}]\n{body.strip()}"))

        repo, n = t["repo"], t["number"]
        for c in gh_json("issue", "view", str(n), "-R", repo, "--json", "comments")["comments"]:
            add(c["author"]["login"], c["createdAt"], c["body"], "issue comment")
        if t["pr"]:
            pr = gh_json("pr", "view", str(t["pr"]), "-R", repo, "--json", "comments,reviews,state")
            if review and pr["state"] != "OPEN":
                return ""
            for c in pr["comments"]:
                add(c["author"]["login"], c["createdAt"], c["body"], "PR comment")
            for r in pr["reviews"]:
                add(r["author"]["login"], r["submittedAt"], r["body"], f"PR review ({r['state']})")
            for c in gh_json("api", f"repos/{repo}/pulls/{t['pr']}/comments", "--paginate"):
                add(c["user"]["login"], c["created_at"], c["body"], f"PR inline comment on {c['path']}:{c.get('line')}")
        if found:  # GitHub's clock, not ours: a slow local clock must not make this feedback look new again
            self.fb_seen[t["key"]] = max(parse_ts(ts) for ts, _ in found)
        if review:
            word = re.compile(rf"(?<!\w){re.escape(self.cfg.get('review_codeword', 'AGENT GO'))}(?!\w)")
            if not any(word.search(body) for _, body in found):
                return ""
        return "\n\n".join(body for _, body in sorted(found))

    # --- loop ----------------------------------------------------------------

    def tick(self):
        # Re-read the config so new repos and limits apply without a restart
        # (a restart interrupts every running agent).
        try:
            self.cfg = tomllib.loads(CONFIG.read_text())
            self.repos = self.cfg.get("repos", {})
        except (OSError, tomllib.TOMLDecodeError):
            log.exception("config reload failed; keeping the previous one")
        try:
            self.coord.prune()
        except sqlite3.Error:
            log.exception("pruning claims and notes failed")
        try:  # new fields and options reach create_issue and the progress field without a restart
            self.board.load_fields()
        except (RuntimeError, ValueError, KeyError, SystemExit) as e:
            log.warning("re-reading the board's fields failed; keeping the previous ones: %s", e)
        items = self.board.items()
        cards = {self.key(it["content"]): it for it in items if (it.get("content") or {}).get("type") == "Issue"}
        if self.swept_at is None or time.monotonic() - self.swept_at >= SWEEP_SECONDS:
            self.sweep(cards)
        if not self.restart_for:  # a pending restart waits for running cleans, so start no new ones
            self.trim()
        for key, it in cards.items():
            if key in self.running or key in self.cleaning:  # a clean in its worktree: launch after it
                continue
            try:
                self.card(key, it, cards)
            except Exception:  # one card's GitHub hiccup must not hold up the rest of the board
                log.exception("%s: handling the card failed", key)
        # After the cards, so a task card() just finished is seen as untracked, and one it acted on is not acted on twice.
        if self.prs_swept_at is None or time.monotonic() - self.prs_swept_at >= SWEEP_SECONDS:
            self.sweep_prs(cards)

    def card(self, key, it, cards):
        """One poll's work on a card that has no job running."""
        c = it["content"]
        repo = key.split("#")[0]
        status, t = it.get("status"), self.get(key)
        # A pending restart launches nothing, so the running agents drain and it can go ahead.
        full = len(self.running) >= self.cfg.get("max_parallel", 2) or bool(self.restart_for)

        if c["subs"]:
            if status == "Ready" or (status == "In progress" and t and t["phase"] == "epic"):
                self.epic(key, repo, c, it, t, cards)
            elif status == "Done" and t and t["phase"] != "done":
                self.cleanup(t)
            return
        if t and t["phase"] not in ("done", "epic") and c.get("state") == "CLOSED" and status != "Done":
            state = self.pr_state(t) if t["pr"] else None
            if state == "OPEN":  # e.g. the merge from Done failed after the project's workflow closed the issue
                log.info("%s was closed but PR #%s is still open; reopening it", key, t["pr"])
                self.reopen(t)
                self.board.set_status(it["id"], "In review")
                self.comment(repo, c["number"], f"I reopened this issue because PR #{t['pr']} is still open and "
                             "unmerged. Move the card to **Done** to merge it, or close the PR to drop it.")
                return
            log.info("%s was closed; moving the card to Done", key)
            if state == "MERGED":  # its PR's "Closes #n" closed it
                self.merged(t)
            self.board.set_status(it["id"], "Done")
            self.cleanup(t)
            return
        if status == "In review" and t and t["phase"] == "review" and t["pr"] and self.pr_closed(t, it["id"]):
            return
        if status == "Ready" and not full:
            if not self.pick(repo, self.session_agent(t)):
                return  # every agent is out of usage: the card waits in Ready
            fb = self.feedback(t) if t and t["session"] else None
            self.launch(key, repo, c, it["id"], fb)
        elif status == "Needs input" and t and t["session"] and not full:
            fb = self.feedback(t)
            if fb and self.pick(repo, self.session_agent(t)):
                self.launch(key, repo, c, it["id"], fb)
        elif status == "In review" and t and t["phase"] == "review" and t["session"] and not full \
                and self.cfg.get("review_auto_resume", True):
            fb = self.feedback(t, review=True)  # the codeword in a new comment: no need to move the card
            if fb and self.pick(repo, self.session_agent(t)):
                self.launch(key, repo, c, it["id"], fb)
        elif status == "Done" and t and t["phase"] != "done":
            if t["pr"] and not self.merge(t, it["id"], closed=c.get("state") == "CLOSED"):
                return
            self.cleanup(t)
        elif status == "In progress" and t and t["phase"] in PARKED:
            # Nothing is running, so something else moved the card (e.g. GitHub's
            # "Pull request linked to issue" workflow). Put it back.
            log.info("restoring %s to %s", key, PARKED[t["phase"]])
            self.board.set_status(it["id"], PARKED[t["phase"]])

    def pr_closed(self, t, item_id):
        """Handle a PR that is no longer open: merged -> Done; closed unmerged -> Needs input, and the next DONE
        opens a new PR. True when it was handled."""
        state = self.pr_state(t)
        if state == "MERGED":
            log.info("%s: PR #%s merged; moving the card to Done", t["key"], t["pr"])
            self.merged(t)
            self.board.set_status(item_id, "Done")
            self.cleanup(t)
        elif state == "CLOSED":
            log.info("%s: PR #%s closed without merging", t["key"], t["pr"])
            self.put(t["key"], pr=None)
            self.park(t, f"PR #{t['pr']} was closed without merging. Reply here with what to change, or move the card "
                         "to **Ready**, and I'll open a new PR.")
        return state != "OPEN"

    def merge(self, t, item_id, closed=False):
        """The owner moved the card to Done: merge its open PR (rebasing once if GitHub refuses). True when the PR
        is no longer open; False puts the card back In review with the reason on the issue, and reopens the issue
        when it is `closed` (a project workflow closes issues that reach Done)."""
        repo, pr = t["repo"], t["pr"]
        state = self.pr_state(t)
        if state != "OPEN":
            if state == "MERGED":  # merged on GitHub before the card got here
                self.merged(t)
            return True
        method = self.opt(self.repo_table(repo), "merge_method", "merge")
        for retry in (False, True):
            r = subprocess.run(["gh", "pr", "merge", str(pr), "-R", repo, f"--{method}", "--delete-branch"],
                               capture_output=True, text=True)
            if not r.returncode:
                log.info("%s: merged PR #%s from the board", t["key"], pr)
                self.merged(t)
                return True
            err = (r.stderr or r.stdout).strip()[-1000:]
            if retry or not (t["worktree"] and Path(t["worktree"]).exists() and self.rebase(t)):
                break
            if pre := self.pre_push(t):
                err = f"after rebasing, the repo's `pre_push` check failed:\n{pre}"
                break
            sh(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                "push", "--force-with-lease", "origin", t["branch"]], cwd=t["worktree"])
        log.warning("%s: could not merge PR #%s: %s", t["key"], pr, err)
        if closed:
            self.reopen(t)
        self.comment(repo, t["number"], f"I couldn't merge PR #{pr}:\n\n```\n{err}\n```\n\nThe card is back in "
                     "**In review**. Fix it on the PR, or move the card to **Ready** with a comment and I'll sort it out.")
        self.board.set_status(item_id, "In review")
        self.notify(t["key"], "failed", pr)
        return False

    def reopen(self, t):
        """Reopen task `t`'s issue; a failure is only logged."""
        r = subprocess.run(["gh", "issue", "reopen", str(t["number"]), "-R", t["repo"]], capture_output=True, text=True)
        if r.returncode:
            log.warning("%s: could not reopen the issue: %s", t["key"], (r.stderr or r.stdout).strip()[-500:])

    def open_pr(self, repo, branch):
        """The number of the open PR from `branch`, or None (also when GitHub can't be asked)."""
        try:
            prs = gh_json("pr", "list", "-R", repo, "--head", branch, "--state", "open", "--json", "number")
        except (RuntimeError, ValueError, KeyError) as e:
            log.warning("%s: looking up an open PR for %s failed: %s", repo, branch, e)
            return None
        return prs[0]["number"] if prs else None

    def merged(self, t):
        """Task `t`'s PR merged: queue its repo's post_merge hook, if it has one (it starts after the poll)."""
        try:
            self.hooks.add(t["repo"], self.repo_conf(t["repo"]), t)
        except Exception as e:
            log.warning("%s: post_merge not queued: %s", t["key"], e)

    def key(self, c):
        repo = c.get("repository", "")
        return f"{repo if '/' in repo else f'{self.owner}/{repo}'}#{c['number']}"

    def epic(self, key, repo, c, it, t, cards):
        """Release the Epic's first open sub-issue when it is still in Backlog; Done when none is open."""
        if it.get("status") != "In progress":
            self.board.set_status(it["id"], "In progress")
        if not t or t["phase"] != "epic":
            self.put(key, repo=repo, number=c["number"], item_id=it["id"], title=c["title"], phase="epic",
                     since=utcnow().isoformat())
        sub = next((s for s in c["subs"] if s["open"]), None)
        if sub is None:
            log.info("epic %s: all sub-issues closed", key)
            self.comment(repo, c["number"], "All sub-issues are closed. Moving the Epic to **Done**.")
            self.board.set_status(it["id"], "Done")
            self.put(key, phase="done", done_at=utcnow().isoformat())
            self.notify(key, "done")
            return
        card = cards.get(self.key(sub))
        if card and card.get("status") not in (None, "Backlog"):
            return  # being worked on, waiting for the owner, or in review: the next one waits until it is closed
        item_id = card["id"] if card else self.board.add(sub["id"])
        self.board.set_status(item_id, "Ready")
        if card:
            card["status"] = "Ready"
        ref = f"#{sub['number']}" if sub["repository"] == repo else f"{sub['repository']}#{sub['number']}"
        log.info("epic %s: released %s", key, ref)
        self.comment(repo, c["number"], f"Moved {ref} ({sub['title']}) to **Ready**. "
                     "The next sub-issue follows once it is closed.")

    def launch(self, key, repo, issue, item_id, feedback):
        log.info("launching %s (%s%s)", key, "resume" if feedback is not None else "new",
                 f", model {issue['model']}" if issue.get("model") else "")
        th = threading.Thread(target=self.job, args=(key, repo, issue, item_id, feedback), daemon=True)
        self.running[key] = th
        th.start()

    # --- repos -------------------------------------------------------------

    def repo_table(self, repo):
        """The repo's [repos] table, or {}."""
        return next((v for k, v in self.repos.items() if k.lower() == repo.lower()), {})

    def repo_conf(self, repo):
        """The repo's [repos] table, with the `path` of a local clone found or made on demand when it names none."""
        rc = self.repo_table(repo)
        if rc.get("path"):
            return rc
        if self.clones is None or repo.lower() not in self.clones:
            self.clones = self.scan_clones()
        if repo.lower() not in self.clones:
            dest = Path(self.cfg.get("clone_root", "~/agents/repos")).expanduser() / repo.replace("/", "-")
            log.info("no local clone of %s; cloning into %s", repo, dest)
            sh(["gh", "repo", "clone", repo, str(dest)])
            self.clones[repo.lower()] = str(dest)
        return {**rc, "path": self.clones[repo.lower()]}

    def scan_clones(self):
        """Map GitHub repos to local clones under search_roots (shallowest clone wins)."""
        skip = {"node_modules", "target", "venv", "__pycache__"}
        found = {}
        for top in self.cfg.get("search_roots", ["~"]) + [self.cfg.get("clone_root", "~/agents/repos")]:
            top = os.path.expanduser(top)
            for root, dirs, _ in os.walk(top):
                if ".git" in dirs:
                    url = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"],
                                         capture_output=True, text=True).stdout.strip()
                    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
                    if m and (m[1].lower() not in found or root.count(os.sep) < found[m[1].lower()].count(os.sep)):
                        found[m[1].lower()] = root
                depth = root.count(os.sep) - top.count(os.sep)
                dirs[:] = sorted(d for d in dirs if depth < 5 and not d.startswith(".") and d not in skip
                                 and os.path.join(root, d) != str(self.root))
        return found

    def prepare(self, key, repo, issue, item_id):
        rc = self.repo_conf(repo)
        src = Path(rc["path"]).expanduser()
        head = ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
        if not rc.get("base") and subprocess.run(head, cwd=src, capture_output=True).returncode:
            sh(["git", "remote", "set-head", "origin", "--auto"], cwd=src)
        base = rc.get("base") or sh(head, cwd=src).strip().removeprefix("origin/")
        self.coord.fetch(git_common_dir(src), base)
        slug = re.sub(r"[^a-z0-9]+", "-", issue["title"].lower()).strip("-")[:40]
        branch = f"agent/{issue['number']}-{slug}"
        old = self.get(key)
        stored = Path(old["worktree"]) if old and old["worktree"] else None
        wt = stored or self.root / worktree_name(repo, issue["number"])  # tasks keep the path they were made with
        if not wt.exists():
            start = f"origin/{branch}" if self.fetch_branch(src, branch, old) else f"origin/{base}"
            sh(["git", "worktree", "add", "-B", branch, str(wt), start], cwd=src)
            if rc.get("setup"):
                sh(["bash", "-c", rc["setup"]], cwd=wt)
        exclude = Path(sh(["git", "rev-parse", "--git-common-dir"], cwd=wt).strip())
        exclude = (exclude if exclude.is_absolute() else wt / exclude) / "info" / "exclude"
        if f"/{SHOTS_DIR}/" not in (exclude.read_text() if exclude.exists() else ""):
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a") as f:
                f.write(f"\n/{SHOTS_DIR}/\n")
        # A fresh start (e.g. after a failed merge closed the task) keeps the branch's open PR.
        pr = self.open_pr(repo, branch)
        self.put(key, repo=repo, number=issue["number"], item_id=item_id, title=issue["title"],
                 branch=branch, worktree=str(wt), base=base, session=None, pr=pr,
                 phase="running", since=utcnow().isoformat())
        return self.get(key)

    def fetch_branch(self, src, branch, old):
        """Fetch the task's branch from origin and say whether a recreated worktree should start from it.

        A relaunch that started from the base would push over the commits already on the branch (and its PR): the
        push's lease checks against the clone's old `origin/<branch>`, which still matches. A branch whose PR was
        merged starts from the base instead. When origin has no such branch, a stale tracking ref is dropped so the
        push's lease expects none."""
        ref = f"refs/remotes/origin/{branch}"
        r = subprocess.run(["git", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"],
                           cwd=src, capture_output=True, text=True)
        if r.returncode == 2:
            sh(["git", "update-ref", "-d", ref], cwd=src)
            return False
        if r.returncode:
            raise RuntimeError(f"git ls-remote failed: {r.stderr.strip()[-1500:]}")
        if old and old["pr"]:
            try:
                if self.pr_state(old) == "MERGED":
                    return False
            except RuntimeError as e:  # keeping the commits is the safe side
                log.warning("%s: could not check PR #%s: %s", old["key"], old["pr"], e)
        sh(["git", "fetch", "origin", f"+refs/heads/{branch}:{ref}"], cwd=src)
        return True

    def job(self, key, repo, issue, item_id, feedback):
        started = utcnow().isoformat()
        n = issue["number"]
        prog = reporter = None
        stop = threading.Event()
        try:
            self.board.set_status(item_id, "In progress")
            t = self.get(key)
            prev_since = t["since"] if t else None
            agent = self.pick(repo, self.session_agent(t))
            if agent is None:  # another job used up the last agent since the tick checked
                self.board.set_status(item_id, "Ready")
                return
            resumable = t and t["session"] and t["worktree"] and Path(t["worktree"]).exists()
            kind = "new"
            if resumable and agent == self.session_agent(t):
                kind = "resume"
                self.put(key, item_id=item_id, phase="running")
                session = t["session"]
                if t["phase"] == "interrupted":
                    prompt = ("The daemon restarted while you were working and stopped your last turn. Check `git status` "
                              "and `git log` to see where you were, then continue the task.")
                    if feedback:
                        prompt += "\n\nNew feedback from the owner:\n\n" + feedback
                else:
                    prompt = ("New feedback from the owner:\n\n" + feedback) if feedback else \
                        "The owner moved the card back to Ready without new comments. Re-check your work and finish."
            elif resumable:  # the session's agent is out of usage: another one takes over the worktree
                self.put(key, item_id=item_id, phase="running")
                session, prompt = None, self.fresh_prompt(issue, t, feedback)
            else:
                t = self.prepare(key, repo, issue, item_id)
                session, prompt = None, self.fresh_prompt(issue, t, feedback)
            seen = self.fb_seen.pop(key, None)
            self.put(key, since=max(parse_ts(started), seen).isoformat() if seen else started, model=(issue.get("model") or "").lower() or None)
            saved = self.get(key)["session"], self.get(key)["agent"]
            size = issue.get("size")
            prog = self.progress[key] = Progress(agent, self.history(repo, kind, size), self.step_rate(repo, agent))
            if self.board.progress_id:
                reporter = threading.Thread(target=self.report, args=(item_id, prog, stop), daemon=True)
                reporter.start()
            while True:
                try:
                    result, session = self.run_agent(agent, self.get(key), prompt, session)
                    break
                except RuntimeError as e:
                    if not session or "No conversation found" not in str(e):
                        raise
                    log.warning("%s: session %s is gone; starting a new one in the worktree", key, session)
                    session, prompt = None, self.fresh_prompt(issue, self.get(key), feedback)
                except LimitHit as e:
                    if session is None:  # the id saved for a run that never started
                        self.put(key, session=saved[0], agent=saved[1])
                    self.set_limit(agent, e.until)
                    log.warning("%s: %s is out of usage until %s: %s", key, agent, e.until, e)
                    name, nxt = AGENT_NAMES[agent], self.pick(repo)
                    if nxt is None:
                        soonest = min(filter(None, map(self.limited_until, self.agents(repo))))
                        self.comment(repo, n, f"{name} is out of usage ({e}). No other agent has usage left, so the "
                                     f"card is back in **Ready** and continues on its own after {self.when(soonest)}.")
                        self.board.set_status(item_id, "Ready")
                        self.put(key, phase="waiting", since=prev_since or started)  # keep the feedback unread
                        self.notify(key, "waiting for usage")
                        return
                    self.comment(repo, n, f"{name} is out of usage until {self.when(e.until)}. "
                                 f"{AGENT_NAMES[nxt]} continues in the same worktree.")
                    agent, session, prompt = nxt, None, self.fresh_prompt(issue, self.get(key), feedback)
                    prog.agent = nxt
                    self.put(key, session=None, agent=nxt)
            self.put(key, session=session, agent=agent)
            if result.startswith("DONE:") and not self.rebase(self.get(key)):
                # One turn for the agent to resolve the conflicts itself.
                try:
                    result, session = self.run_agent(agent, self.get(key), REBASE.format(base=self.get(key)["base"]),
                                                     session)
                except LimitHit as e:  # record it, or the next run would pick the same agent and fail again
                    self.set_limit(agent, e.until)
                    log.warning("%s: %s is out of usage until %s: %s", key, agent, e.until, e)
                    return self.park(self.get(key), f"{AGENT_NAMES[agent]} ran out of usage while rebasing onto "
                                     f"`{self.get(key)['base']}`. Move the card to **Ready** and I'll try again.")
                self.put(key, session=session)
                if result.startswith("DONE:") and not self.rebase(self.get(key)):
                    return self.park(self.get(key), f"My branch conflicts with `{self.get(key)['base']}` and I could "
                                     "not rebase it cleanly. Move the card to **Ready** and I'll try again.")
            if result.startswith("DONE:"):  # questions and failures say nothing about how long the work takes
                self.record(repo, kind, prog, size)
            self.handle(self.get(key), result)
        except Exception as e:
            log.exception("%s failed", key)
            try:
                self.comment(repo, n, f"Run failed:\n\n```\n{str(e)[-1500:]}\n```\n\nMove the card to **Ready** to retry.")
                self.board.set_status(item_id, "Needs input")
            except Exception:
                log.exception("could not report failure for %s", key)
            self.put(key, phase="waiting")
            self.notify(key, "failed")
        finally:
            self.progress.pop(key, None)
            stop.set()
            if reporter:
                reporter.join(timeout=30)
                try:
                    self.board.set_progress(item_id, prog.text(final=True))
                except Exception as e:
                    log.warning("%s: progress not written: %s", key, e)
            self.running.pop(key, None)

    def report(self, item_id, prog, stop):
        """Write the job's progress to its card now and every `progress_seconds` while it changes, until `stop`."""
        last = None
        while True:
            text = prog.text()
            if text != last:
                try:
                    self.board.set_progress(item_id, text)
                    last = text
                except Exception as e:  # the next round tries again
                    log.warning("progress not written: %s", e)
            if stop.wait(self.cfg.get("progress_seconds", 60)):
                return

    def history(self, repo, kind, size=None):
        """How many seconds the last 20 finished `kind` jobs ("new" task or "resume") took: those of the card's
        `size` on the repo, else all on the repo, else on all repos, whichever first has 3; [] when none has."""
        tries = [("repo = ? and kind = ?", (repo, kind)), ("kind = ?", (kind,))]
        if size:
            tries.insert(0, ("repo = ? and kind = ? and size = ?", (repo, kind, size)))
        with self.lock:
            for where, args in tries:
                secs = [r[0] for r in self.db.execute(f"select seconds from runs where {where} order by rowid desc "
                                                      "limit 20", args)]
                if len(secs) >= 3:
                    return secs
        return []

    def step_rate(self, repo, agent):
        """The median seconds per step of `agent`'s last 20 finished jobs on the repo, or on all repos while the repo
        has fewer than 3; None with fewer than 3 to go by."""
        with self.lock:
            for where, args in (("repo = ? and agent = ?", (repo, agent)), ("agent = ?", (agent,))):
                rates = [r[0] / r[1] for r in self.db.execute(f"select seconds, steps from runs where {where} and "
                                                              "steps > 0 order by rowid desc limit 20", args)]
                if len(rates) >= 3:
                    return statistics.median(rates)
        return None

    def estimated(self, key, left):
        """The agent of `key`'s running job expects `left` more steps -> the job's new ETA."""
        prog = self.progress.get(key)
        if prog is None:
            raise ValueError("no job is running for this task")
        log.info("%s: the agent expects %d more steps", key, left)
        return prog.estimated(left)

    def record(self, repo, kind, prog, size=None):
        """Remember how long a finished job took and in how many steps, for later ETAs."""
        with self.lock:
            self.db.execute("insert into runs(repo, kind, seconds, ended, size, steps, agent) "
                            "values(?, ?, ?, ?, ?, ?, ?)",
                            (repo, kind, (utcnow() - prog.started).total_seconds(), utcnow().isoformat(), size,
                             prog.steps, prog.agent))
            self.db.commit()

    @staticmethod
    def when(at):
        return at.astimezone().strftime("%b %d %H:%M %Z")

    def fresh_prompt(self, issue, t, feedback):
        """The prompt for a new session; it says so when the worktree already holds another agent's work."""
        prompt = f"# {issue['title']}\n\n{issue.get('body') or '(no description)'}"
        wt = t["worktree"]
        if sh(["git", "status", "--porcelain"], cwd=wt).strip() or \
                int(sh(["git", "rev-list", "--count", f"origin/{t['base']}..HEAD"], cwd=wt).strip()):
            prompt += "\n\n" + HANDOFF.format(base=t["base"])
        if feedback:
            prompt += "\n\nFeedback from the owner:\n\n" + feedback
        return prompt

    def run_agent(self, agent, t, prompt, session):
        """Run one agent turn -> (final message, session id). Raises LimitHit when the agent is out of usage.

        origin/<base> is fetched first, and the turn gets a fresh token for the agentd MCP server and a line about
        the other tasks on the repo, if any. When it ends, its claims are dropped and its changed files re-read
        for `peers`."""
        try:
            self.coord.fetch(git_common_dir(t["worktree"]), t["base"])
        except RuntimeError as e:  # a stale origin/<base> is no reason to skip the turn
            log.warning("%s: fetch before the turn failed: %s", t["key"], e)
        if others := self.coord.summary(t):
            prompt += "\n\n" + others
        token = self.coord.mint(t)
        prog = self.progress.get(t["key"])
        try:
            result, session = (self.run_codex if agent == "codex" else self.run_claude)(
                t, prompt, session, token, prog.event if prog else lambda ev: None)
            return verdict(result), session
        finally:
            self.coord.revoke(token)
            self.coord.drop_claims(t["key"])
            try:
                self.coord.refresh_files(t)
            except Exception as e:
                log.warning("%s: reading the changed files failed: %s", t["key"], e)

    @staticmethod
    def system_prompt(t):
        return SYSTEM_PROMPT.format(repo=t["repo"], number=t["number"], branch=t["branch"], base=t["base"],
                                    shots=SHOTS_DIR)

    @staticmethod
    def mcp_server(token, path):
        """How an agent starts `agentd mcp`, as an MCP server config."""
        return {"command": sys.executable, "args": [os.path.realpath(__file__), "mcp"],
                "env": {"AGENTD_TOKEN": token, "AGENTD_SOCKET": str(path)}}

    def run_claude(self, t, prompt, session, token, on_event):
        rc = self.repo_conf(t["repo"])
        settings = {"disableAllHooks": True, "includeCoAuthoredBy": False}
        mcp = STATE_DIR / f"mcp-{re.sub(r'[^A-Za-z0-9]+', '-', t['key'])}.json"
        fd = os.open(mcp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"mcpServers": {"agentd": self.mcp_server(token, self.coord.path)}}, f)
        args = ["claude", "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", self.opt(rc, "permission_mode", "auto"),
                "--settings", json.dumps(settings), "--mcp-config", str(mcp),
                "--append-system-prompt", self.system_prompt(t),
                "--disallowedTools", *BASE_DISALLOWED, *rc.get("disallowed_tools", []),
                "--allowedTools", "mcp__agentd__*", *rc.get("allowed_tools", [])]
        if model := t["model"] or self.opt(rc, "model"):  # the card's Model field wins
            args += ["--model", model]
        if session:
            args += ["--resume", session]
        else:
            # Save the id before the run, so a restart or timeout can resume the session.
            session = str(uuid.uuid4())
            self.put(t["key"], session=session, agent="claude")
            args += ["--session-id", session]
        timeout = 60 * self.opt(rc, "timeout_minutes", 60)
        try:
            r = stream(args, t["worktree"], timeout, on_event, input=prompt)  # stdin: no argv size cap, not in ps
        finally:
            mcp.unlink(missing_ok=True)
        out, said = None, None  # the run's last result, and the newest assistant text with a verdict
        for line in r.stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "result":
                out = ev
            elif ev.get("type") == "assistant":
                for block in (ev.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "text" and VERDICT_RE.search(
                            block.get("text") or ""):
                        said = block["text"]
        if out is None:
            msg = (r.stderr or r.stdout).strip()
            self.check_limit(msg)
            raise RuntimeError(f"claude exited {r.returncode}: {msg[-1500:]}")
        if out.get("is_error"):
            self.check_limit(str(out.get("result")))
            raise RuntimeError(f"claude error: {str(out.get('result'))[-1500:]}")
        result = (out.get("result") or "").strip()
        if said and not VERDICT_RE.search(result):
            # A background command that ended after the verdict starts one more turn (a task notification), whose
            # reply ("that needs no action") becomes the result. The verdict before it is the agent's answer.
            log.info("%s: no verdict in the last reply; using the verdict before it", t["key"])
            result = said.strip()
        return result, out["session_id"]

    def check_limit(self, msg):
        if LIMIT_RE.search(msg):
            raise LimitHit(msg.strip()[-500:], reset_time(msg, self.cfg.get("limit_cooldown_minutes", 60)))

    def run_codex(self, t, prompt, session, token, on_event):
        """`codex exec` in a workspace-write sandbox: it can write only the worktree, the repo's .git and
        `codex_writable_roots`. It runs without the user's exec-policy rules, whose "allow" entries
        would let commands skip the sandbox."""
        rc = self.repo_conf(t["repo"])
        git_dir = git_common_dir(t["worktree"])
        roots = [git_dir, *(os.path.expanduser(p) for p in self.opt(rc, "codex_writable_roots", []))]
        net = "true" if self.opt(rc, "codex_network", True) else "false"
        last = STATE_DIR / f"codex-{re.sub(r'[^A-Za-z0-9]+', '-', t['key'])}.txt"
        flags = ["--json", "--ignore-rules", "-o", str(last),
                 "-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"',
                 "-c", f"sandbox_workspace_write.network_access={net}",
                 "-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}"]
        mcp = self.mcp_server(token, self.coord.path)
        flags += ["-c", f"mcp_servers.agentd.command={json.dumps(mcp['command'])}",
                  "-c", f"mcp_servers.agentd.args={json.dumps(mcp['args'])}",
                  "-c", "mcp_servers.agentd.tool_timeout_sec=600",  # a fetch_base may wait behind another fetch
                  *(x for k, v in mcp["env"].items() for x in ("-c", f"mcp_servers.agentd.env.{k}={json.dumps(v)}"))]
        if model := self.opt(rc, "codex_model"):
            flags += ["-m", model]
        if session:
            args = ["codex", "exec", "resume", *flags, session, "-"]
        else:
            args = ["codex", "exec", *flags, "-"]
            prompt = self.system_prompt(t) + "\n\n" + prompt
        last.unlink(missing_ok=True)
        timeout = 60 * self.opt(rc, "timeout_minutes", 60)
        r = stream(args, t["worktree"], timeout, on_event, input=prompt)
        thread, errors, completed = session, [], False
        for line in r.stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("type")
            if kind == "thread.started":
                thread = ev["thread_id"]
            elif kind == "turn.completed":
                completed = True
            elif kind == "error":
                errors.append(ev.get("message") or "")
            elif kind == "turn.failed":
                errors.append((ev.get("error") or {}).get("message") or "")
        if r.returncode or not completed:  # errors a turn recovered from (retries) don't count
            msg = "\n".join(dict.fromkeys(filter(None, errors))) or r.stderr.strip()
            self.check_limit(msg)
            raise RuntimeError(f"codex exited {r.returncode}: {msg[-1500:]}")
        return (last.read_text().strip() if last.exists() else ""), thread

    def rebase(self, t):
        """Put the branch on top of the latest origin/<base>; rebasing also drops merge commits and commits
        already upstream. False (rebase aborted) on conflicts."""
        wt, base = t["worktree"], t["base"]
        self.coord.fetch(git_common_dir(wt), base)
        merges = sh(["git", "rev-list", "--merges", f"origin/{base}..HEAD"], cwd=wt).strip()
        on_top = subprocess.run(["git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"], cwd=wt).returncode == 0
        if on_top and not merges:
            return True
        r = subprocess.run(["git", "-c", "core.editor=true", "rebase", "--autostash", f"origin/{base}"],
                           cwd=wt, capture_output=True, text=True)
        if r.returncode:
            subprocess.run(["git", "rebase", "--abort"], cwd=wt, capture_output=True)
            log.warning("%s: rebase onto origin/%s failed: %s", t["key"], base, (r.stdout + r.stderr).strip()[-500:])
            return False
        log.info("%s: rebased onto origin/%s", t["key"], base)
        return True

    def handle(self, t, result):
        """Act on the agent's verdict. Every DONE also lands on the issue (with a link to the PR), so the board's
        side panel shows each round; a reply to an existing PR goes on the PR as well."""
        key, repo, n = t["key"], t["repo"], t["number"]
        if result.startswith("DONE:"):
            summary = result.removeprefix("DONE:").strip()
            ahead = int(sh(["git", "rev-list", "--count", f"origin/{t['base']}..HEAD"], cwd=t["worktree"]).strip())
            if not ahead:
                return self.park(t, f"I finished but made no commits:\n\n{summary}")
            if err := self.pre_push(t):
                return self.park(t, f"The repo's `pre_push` check failed, so I didn't push:\n\n```\n{err}\n```\n\n"
                                    f"{summary}\n\nMove the card to **Ready** to retry.")
            # gh's credential helper covers https remotes (ssh ones ignore it)
            sh(["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                "push", "-u", "--force-with-lease", "origin", t["branch"]], cwd=t["worktree"])
            summary = self.publish_shots(t, summary)
            if not t["pr"] and (pr := self.open_pr(repo, t["branch"])):  # a PR the task lost track of
                self.put(key, pr=pr)
                t = self.get(key)
            if t["pr"]:
                url = sh(["gh", "pr", "comment", str(t["pr"]), "-R", repo, "--body", f"{MARK}\n\n{summary}"]).strip()
                # On the issue too, so the board's side panel shows the round (screenshots included).
                self.comment(repo, n, f"Updated PR #{t['pr']}: {url or 'see the PR'}\n\n{summary}")
            else:
                url = sh(["gh", "pr", "create", "-R", repo, "--head", t["branch"], "--base", t["base"],
                          "--title", t["title"], "--body", f"Closes #{n}\n\n{summary}\n\n---\n{MARK}"]).strip()
                self.put(key, pr=int(url.rstrip("/").rsplit("/", 1)[1]))
                self.comment(repo, n, f"Opened {url} for review. Move the card to **Done** to merge it.\n\n{summary}")
            self.board.set_status(t["item_id"], "In review")
            self.put(key, phase="review")
            self.notify(key, "ready for review", self.get(key)["pr"])
        elif result.startswith("NEEDS_INPUT:"):
            questions = self.publish_shots(t, result.removeprefix("NEEDS_INPUT:").strip())
            self.park(t, questions + "\n\n_Reply here and I'll continue._")
        else:
            self.park(t, "I stopped without a DONE/NEEDS_INPUT verdict. Last message:\n\n"
                      + self.publish_shots(t, result[-3000:]))

    def pre_push(self, t):
        """Run the repo's `pre_push` command in the task's worktree before a push -> None when it passed (or there
        is none), else the last 40 lines of its output. A repo whose git pre-push hook runs a long check can do the
        check here instead, while no connection to GitHub is open: the hook then finds it done (the remote closes a
        push that sits idle while a hook runs)."""
        rc = self.repo_table(t["repo"])
        if not (cmd := rc.get("pre_push")):
            return None
        minutes = float(rc.get("pre_push_timeout_minutes", 30))
        code, out = run_hook(cmd, t["worktree"], minutes * 60)
        if code == 0:
            return None
        tail = "\n".join(out.strip().splitlines()[-40:])
        return f"{'timed out' if code is None else f'exit {code}'}\n{tail}"

    def park(self, t, body):
        self.comment(t["repo"], t["number"], body)
        self.board.set_status(t["item_id"], "Needs input")
        self.put(t["key"], phase="waiting")
        self.coord.drop_claims(t["key"])
        self.notify(t["key"], "needs input")

    def cleanup(self, t):
        """The task is finished: remove its worktree (saving uncommitted tracked changes first), delete its local
        branch when the PR merged or there was none, and mark it done. A worktree that can't be removed is flagged
        `cleanup_failed`, and the sweep tries again."""
        self.coord.drop_claims(t["key"])
        first = t["phase"] != "done"
        if not t["worktree"]:  # an Epic that never had an agent
            self.put(t["key"], phase="done", done_at=utcnow().isoformat())
            return
        wt = Path(t["worktree"])
        src = self.git_dir(wt) or Path(self.repo_conf(t["repo"])["path"]).expanduser()
        gone = self.remove_worktree(wt, src)
        if first:
            self.put(t["key"], phase="done", done_at=utcnow().isoformat())
        self.put(t["key"], cleanup_failed=0 if gone else 1)
        if gone:
            if t["branch"] and self.branch_disposable(t):
                r = subprocess.run(["git", "branch", "-D", t["branch"]], cwd=src, capture_output=True, text=True)
                if r.returncode and "not found" not in r.stderr:
                    log.warning("%s: keeping branch %s: %s", t["key"], t["branch"], r.stderr.strip())
            log.info("cleaned up %s", t["key"])
        if first:
            self.notify(t["key"], "done")
        return gone

    def branch_disposable(self, t):
        """True when the local branch can go: the PR merged, or there never was one."""
        if not t["pr"]:
            return True
        try:
            return self.pr_state(t) == "MERGED"
        except (RuntimeError, ValueError, KeyError) as e:
            log.warning("%s: keeping branch %s; PR state unknown: %s", t["key"], t["branch"], e)
            return False

    def pr_state(self, t):
        return gh_json("pr", "view", str(t["pr"]), "-R", t["repo"], "--json", "state")["state"]

    @staticmethod
    def git_dir(wt):
        """The git directory shared with the worktree's clone, or None when `wt` is not a git worktree."""
        if not (wt / ".git").exists():
            return None
        r = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=wt,
                           capture_output=True, text=True)
        return Path(r.stdout.strip()) if not r.returncode else None

    def remove_worktree(self, wt, src):
        """Remove the worktree `wt` of the clone at `src` (a work tree or its git dir). Modified tracked files are
        saved as a patch under LEFTOVERS first; untracked and ignored files (setup links, build output, scratch) are
        dropped. True when the directory is gone."""
        if wt.exists():
            dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=wt,
                                   capture_output=True, text=True)
            if dirty.returncode or dirty.stdout.strip():
                diff = subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=wt, capture_output=True, text=True)
                if dirty.returncode or diff.returncode:
                    log.warning("keeping %s: can't save its changes: %s", wt, (dirty.stderr + diff.stderr).strip())
                    return False
                LEFTOVERS.mkdir(parents=True, exist_ok=True)
                patch = LEFTOVERS / f"{wt.name}.patch"
                if patch.exists():
                    patch = LEFTOVERS / f"{wt.name}-{utcnow():%Y%m%d%H%M%S}.patch"
                patch.write_text(diff.stdout)
                log.warning("%s had uncommitted changes; saved them to %s", wt, patch)
            r = subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=src, capture_output=True,
                               text=True)
            if r.returncode and wt.exists():
                log.warning("could not remove %s: %s", wt, r.stderr.strip())
                return False
        subprocess.run(["git", "worktree", "prune"], cwd=src, capture_output=True)
        return not wt.exists()

    def sweep(self, cards=None):
        """Remove the worktrees under worktree_root that nothing needs any more: their task is done (or its card is
        Done and its PR closed), or no task has them at all. Worktrees of running, waiting and in-review tasks stay."""
        self.swept_at = time.monotonic()
        if not self.root.is_dir():
            return
        with self.lock:
            rows = self.db.execute("select * from tasks where worktree is not null").fetchall()
            cleaning = set(self.cleaning)
        by_path = {}
        for t in rows:
            by_path.setdefault(os.path.realpath(t["worktree"]), []).append(t)
        # A starting job creates its worktree before it writes the path to its task.
        busy = set()
        for k in (*self.running, *cleaning):
            repo, n = k.split("#")
            busy |= {worktree_name(repo, n), f"{repo.split('/')[-1]}-{n}"}  # new-style and old-style directory
        for wt in sorted(self.root.iterdir()):
            if wt.is_symlink() or not wt.is_dir() or wt.name in busy:
                continue
            tasks = by_path.get(os.path.realpath(wt), [])
            try:
                if not tasks:
                    src = self.git_dir(wt)
                    if not src:
                        log.warning("sweep: %s is not a git worktree; leaving it alone", wt)
                    elif self.remove_worktree(wt, src):
                        log.info("removed orphan worktree %s", wt)
                elif all(t["key"] not in self.running and t["key"] not in cleaning and self.finished(t, cards)
                         for t in tasks):
                    for t in tasks:
                        self.cleanup(t)
            except Exception:
                log.exception("sweep: cleaning up %s failed", wt)

    def finished(self, t, cards):
        """True when the task's worktree can go: the task is done, or its card is Done and its PR is closed."""
        if t["phase"] == "done":
            return True
        card = (cards or {}).get(t["key"])
        return bool(card and card.get("status") == "Done" and t["pr"]
                    and t["phase"] in PARKED and self.pr_state(t) in ("MERGED", "CLOSED"))

    def sweep_prs(self, cards):
        """Find open PRs from agentd's branches whose task agentd no longer tracks (cleaned up after a failed merge,
        or after the issue was closed) while the work is finished on the board: the issue is closed or the card is
        Done. A Done card's PR is merged (the owner approved it); a closed issue's is sent back to In review. A PR
        whose issue is not on the board is only reported. `orphan_prs` = "log" (the default) only logs what it would
        do, "act" does it, "off" skips the repo. An acted-on task is tracked again, so card() handles it from then."""
        self.prs_swept_at = time.monotonic()
        repos = {r.lower(): r for r in [*self.repos, *(k.split("#")[0] for k in cards)]}
        counts = {"open": 0, "merge": 0, "merged": 0, "back": 0, "off the board": 0}
        acting = False
        for repo in sorted(repos.values()):
            mode = self.opt(self.repo_table(repo), "orphan_prs", "log")
            if mode not in ("log", "act"):
                continue
            acting |= mode == "act"
            try:
                prs = gh_json("pr", "list", "-R", repo, "--state", "open", "--limit", "1000",
                              "--json", "number,headRefName,baseRefName,mergeable")
            except Exception as e:
                log.warning("PR sweep: listing %s's open PRs failed: %s", repo, e)
                continue
            seen = set()
            for pr in prs:
                m = AGENT_BRANCH_RE.match(pr["headRefName"])
                if not m:
                    continue
                counts["open"] += 1
                seen.add(f"{repo}#{pr['number']}")
                try:
                    found = self.orphan_pr(repo, int(m[1]), pr, cards, mode == "act")
                except Exception:
                    log.exception("PR sweep: handling %s PR #%s failed", repo, pr["number"])
                    continue
                if found:
                    counts[found] += 1
                    counts["merge"] += found == "merged"
            with self.lock:  # markers of PRs that are no longer open
                for (k,) in self.db.execute("select pr from orphans").fetchall():
                    if k.lower().startswith(f"{repo.lower()}#") and k not in seen:
                        self.db.execute("delete from orphans where pr=?", (k,))
                self.db.commit()
        log.info("PR sweep%s: %d open agent PRs, %d to merge (%d merged), %d sent back to review, %d off the board",
                 "" if acting else " (log only)", counts["open"], counts["merge"], counts["merged"], counts["back"],
                 counts["off the board"])

    def orphan_pr(self, repo, n, pr, cards, act):
        """One open PR from the branch of issue `n` -> what the sweep found: "merge" or "merged" (card Done), "back"
        (issue closed), "off the board", or None (agentd still tracks it, or the work isn't finished)."""
        key, num = f"{repo}#{n}", pr["number"]
        t = self.get(key)
        if key in self.running or (t and t["phase"] not in ("done", "epic")):
            return None
        it = cards.get(key)
        verb = "" if act else "would "
        if not it:
            marker = f"{repo}#{num}"
            with self.lock:
                if self.db.execute("select 1 from orphans where pr=?", (marker,)).fetchone():
                    return "off the board"
            log.warning("PR sweep: %s PR #%s is open but issue #%s is not on the board; %snotify", repo, num, n, verb)
            if act:
                self.notify(key, "orphaned PR", num)
                with self.lock:
                    self.db.execute("insert or replace into orphans(pr, reason, at) values(?, ?, ?)",
                                    (marker, "off the board", utcnow().isoformat()))
                    self.db.commit()
            return "off the board"
        c = it["content"]
        closed = c.get("state") == "CLOSED"
        if it.get("status") != "Done" and not closed:
            return None  # still in front of the owner; a later move to Done is caught by the next sweep
        state = f"card {it.get('status') or 'without status'}, issue {'closed' if closed else 'open'}, " \
                f"mergeable {pr.get('mergeable') or 'UNKNOWN'}"
        if it.get("status") == "Done":
            log.info("PR sweep: %s PR #%s is open (%s); %smerge it", key, num, state, verb)
            if not act:
                return "merge"
            t = self.revive(key, repo, n, it, pr, t)
            if not self.merge(t, it["id"], closed=closed):  # it reopened the issue, commented, In review, notified
                return "back"
            self.cleanup(self.get(key))
            if not t["worktree"]:  # cleanup() tells only about tasks with a worktree
                self.notify(key, "done", num)
            return "merged"
        log.info("PR sweep: %s PR #%s is open (%s); %sreopen the issue and move the card to In review", key, num,
                 state, verb)
        if not act:
            return "back"
        t = self.revive(key, repo, n, it, pr, t)
        self.reopen(t)
        self.board.set_status(it["id"], "In review")
        conflict = f" GitHub reports merge conflicts with `{pr['baseRefName']}`." \
            if pr.get("mergeable") == "CONFLICTING" else ""
        self.comment(repo, n, f"I reopened this issue because PR #{num} is still open and unmerged.{conflict} "
                     "Move the card to **Done** to merge it, or close the PR to drop it.")
        self.notify(key, "orphaned PR", num)
        return "back"

    def revive(self, key, repo, n, it, pr, t):
        """Track an orphaned PR's task again, parked In review, so card() handles its next moves."""
        self.put(key, repo=repo, number=n, item_id=it["id"], title=it["content"].get("title") or (t and t["title"]),
                 branch=pr["headRefName"], base=pr["baseRefName"], pr=pr["number"], phase="review",
                 since=t["since"] if t and t["since"] else utcnow().isoformat())
        return self.get(key)

    def trim(self):
        """Start the repo's `clean` command, in a background thread, once in each worktree parked longer than
        idle_clean_hours with no agent in it, to free build output. It runs again only after the task's next agent
        run. While it runs, the task is in `self.cleaning` and tick() leaves its card alone, so no agent starts in
        the worktree (and the worktree is not removed) until the clean is over."""
        with self.lock:
            rows = self.db.execute("select * from tasks where phase in ('waiting', 'review') and cleaned_at is null "
                                   "and worktree is not null").fetchall()
        for t in rows:
            rc = self.repo_table(t["repo"])
            parked = t["parked_at"] or t["since"]
            if not rc.get("clean") or t["key"] in self.running or t["key"] in self.cleaning or not parked \
                    or not Path(t["worktree"]).is_dir():
                continue
            if utcnow() - parse_ts(parked) < timedelta(hours=self.opt(rc, "idle_clean_hours", 24)):
                continue
            log.info("%s: idle since %s; running clean in %s", t["key"], parked, t["worktree"])
            th = threading.Thread(target=self.clean, args=(t["key"], rc["clean"], t["worktree"]), daemon=True,
                                  name=f"clean {t['key']}")
            with self.lock:
                self.cleaning[t["key"]] = th
            th.start()

    def clean(self, key, cmd, wt):
        """Run one `clean` (the thread trim() starts), then mark the task cleaned so it runs once per parking."""
        try:
            code, out = run_hook(cmd, wt, CLEAN_TIMEOUT)
            if code is None:
                log.warning("%s: clean timed out after %ds: %s", key, CLEAN_TIMEOUT, out.strip()[-500:])
            elif code:
                log.warning("%s: clean failed: %s", key, out.strip()[-500:])
            else:
                log.info("%s: clean done", key)
            self.put(key, cleaned_at=utcnow().isoformat())
        except Exception:
            log.exception("%s: clean failed", key)
        finally:
            with self.lock:
                self.cleaning.pop(key, None)

    def restart_due(self):
        """True when agentd's source changed since this process loaded it and nothing is running any more: no agent,
        no idle `clean`, no `post_merge`. Until then card() launches nothing new. New code that doesn't compile is
        reported once and ignored until the file changes again. `restart_on_update = false` turns this off."""
        new = code_stamp()
        if not self.cfg.get("restart_on_update", True) or not self.code or not new or new in (self.code, self.bad_code):
            self.restart_for = None
            return False
        if self.restart_for != new:
            try:
                compile(SELF.read_bytes(), str(SELF), "exec")
            except (SyntaxError, ValueError, OSError) as e:
                log.error("agentd code changed (%s -> %s) but does not compile; not restarting: %s", self.code, new, e)
                self.bad_code, self.restart_for = new, None
                self.notify(f"agentd ({self.code} -> {new})", "not restarting")
                return False
        with self.hooks.lock:
            hooks = sorted({*self.hooks.threads, *self.hooks.pending})
        busy = [*self.running, *self.cleaning, *(f"post_merge {r}" for r in hooks)]
        if self.restart_for != new:
            self.restart_for = new
            if busy:
                log.info("agentd code changed (%s -> %s); launching nothing new, restarting once %s finish",
                         self.code, new, ", ".join(busy))
        if busy:
            return False
        log.info("agentd code changed (%s -> %s); restarting", self.code, new)
        self.notify(f"agentd ({self.code} -> {new})", "restarting", wait=True)
        return True

    def run(self):
        self.recover()
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("tick failed")
            self.hooks.start()
            try:
                if self.restart_due():
                    break
            except Exception:
                log.exception("checking for new agentd code failed")
            time.sleep(self.cfg.get("poll_seconds", 120))  # the config tick() just re-read
        # Same PID, so systemd sees no exit; the new process's recover() finds no running task.
        self.coord.close()
        logging.shutdown()
        os.execv(sys.executable, [sys.executable, str(SELF), *sys.argv[1:]])


def tool_result(text, error=False):
    return {"content": [{"type": "text", "text": text}], "isError": error}


def daemon_request(path, token, method, arguments):
    """One request to the daemon -> (result, None), or (None, error message) when it fails or is unreachable."""
    req = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**arguments, "protocol": PROTOCOL, "token": token}}
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(600)
            s.connect(path)
            s.sendall(json.dumps(req).encode() + b"\n")
            resp = json.loads(s.makefile("rb").readline())
    except (OSError, ValueError) as e:
        return None, f"agentd daemon unreachable at {path}: {e}"
    if "error" in resp:
        return None, f"agentd: {resp['error'].get('message')}"
    return resp.get("result"), None


def daemon_call(path, token, method, arguments):
    """Forward one tool call to the daemon -> an MCP tool result; an unreachable daemon is an error result."""
    result, error = daemon_request(path, token, method, arguments)
    return tool_result(error, error=True) if error else tool_result(json.dumps(result))


def mcp():
    """`agentd mcp`: a stdio MCP server (one JSON-RPC message per line) that forwards tool calls to the daemon.
    It keeps no state; AGENTD_TOKEN and AGENTD_SOCKET come from the agent's MCP config. Without AGENTD_TOKEN (the
    owner's own sessions) it offers only create_issue and update_card."""
    token, path = os.environ.get("AGENTD_TOKEN", ""), os.environ.get("AGENTD_SOCKET") or str(socket_path())

    def send(msg):
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send(rpc_error(None, -32700, "parse error"))
            continue
        if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
            continue  # notifications (notifications/initialized, cancellations) need no answer
        rid, method, params = msg["id"], msg["method"], msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "agentd", "version": str(PROTOCOL)}}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":  # create_issue's schema comes from the board, so ask the daemon
            result, error = daemon_request(path, token, "tools", {})
            if error:
                log.warning("%s", error)
            send({"jsonrpc": "2.0", "id": rid, "result": result or {"tools": TOOLS if token else []}})
        elif method == "tools/call":
            send({"jsonrpc": "2.0", "id": rid,
                  "result": daemon_call(path, token, params.get("name"), params.get("arguments") or {})})
        else:
            send(rpc_error(rid, -32601, f"unknown method {method!r}"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "once", "status", "mcp"], nargs="?", default="run")
    a = ap.parse_args()
    if a.cmd == "mcp":
        return mcp()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if a.cmd == "status":  # needs only the database, not the config
        if not (STATE_DIR / "agentd.db").exists():
            raise SystemExit(f"no state yet: {STATE_DIR / 'agentd.db'} does not exist")
        db = sqlite3.connect(STATE_DIR / "agentd.db")
        cols = {r[1] for r in db.execute("pragma table_info(tasks)")}
        agent, model = ("agent" if "agent" in cols else "null"), ("model" if "model" in cols else "null")
        coord = db.execute("select 1 from sqlite_master where name='notes'").fetchone()
        notes = "(select count(*) from notes n where n.key = tasks.key)" if coord else "0"
        for row in db.execute(f"select key, phase, pr, branch, {agent}, {model}, {notes} from tasks order by key"):
            print(*row[:-1], f"{row[-1]} note{'' if row[-1] == 1 else 's'}", sep="\t")
            if coord:
                for glob, reason, expires in db.execute("select glob, reason, expires from claims where key = ? and "
                                                        "expires > ? order by id", (row[0], time.time())):
                    print(f"  claims {glob} until {Daemon.when(datetime.fromtimestamp(expires, timezone.utc))}: "
                          f"{reason}")
        if db.execute("select 1 from sqlite_master where name='limits'").fetchone():
            for agent, until in db.execute("select agent, until from limits"):
                if parse_ts(until) > utcnow():
                    print(f"{agent} out of usage until {Daemon.when(parse_ts(until))}")
        return
    d = Daemon(tomllib.loads(CONFIG.read_text()))
    if a.cmd == "once":
        d.tick()
        for th in list(d.running.values()):
            th.join()
        d.coord.close()
    else:
        d.run()


if __name__ == "__main__":
    main()
