"""Tests for worktree cleanup: forced removal, saved patches, retries, the sweep and the idle `clean`.

Run with `python3 -m unittest discover -s tests`."""
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.src = self.tmp / "r"
        self.src.mkdir()
        git("init", "-q", "-b", "main", cwd=self.src)
        git("config", "user.email", "t@t", cwd=self.src)
        git("config", "user.name", "t", cwd=self.src)
        (self.src / "a.txt").write_text("one\n")
        git("add", ".", cwd=self.src)
        git("commit", "-qm", "init", cwd=self.src)
        leftovers = mock.patch.object(agentd, "LEFTOVERS", self.tmp / "leftovers")
        leftovers.start()
        self.addCleanup(leftovers.stop)
        self.d = self.daemon()

    def daemon(self):
        d = agentd.Daemon.__new__(agentd.Daemon)  # just enough of a daemon for cleanup(), sweep() and trim()
        d.db, d.lock = agentd.open_db(":memory:"), threading.Lock()
        self.addCleanup(d.db.close)
        d.cfg, d.repos, d.running, d.cleaning = {}, {}, {}, {}
        d.prs_swept_at = float("inf")  # no orphaned-PR sweep (see test_orphans)
        d.root = self.tmp / "worktrees"
        d.root.mkdir()
        d.coord = type("C", (), {"drop_claims": lambda *a: None})()
        d.notified = []
        d.notify = lambda key, event, pr=None: d.notified.append((key, event))
        d.repo_conf = lambda repo: {"path": str(self.src)}
        d.pr_state = lambda t: "MERGED"
        return d

    def worktree(self, n, phase="review", pr=None, **kw):
        """A worktree like agentd's, with a setup symlink and build output, and its task row."""
        wt, branch = self.d.root / f"r-{n}", f"agent/{n}-x"
        git("worktree", "add", "-q", "-b", branch, str(wt), "main", cwd=self.src)
        (wt / "venv").symlink_to(self.tmp)
        (wt / "target" / "debug").mkdir(parents=True)
        (wt / "target" / "debug" / "app").write_text("binary")
        self.d.put(f"o/r#{n}", repo="o/r", number=n, branch=branch, worktree=str(wt), base="main", pr=pr,
                   phase=phase, since=agentd.utcnow().isoformat(), **kw)
        return wt, branch

    def branches(self):
        return git("branch", "--format=%(refname:short)", cwd=self.src).split()


class Cleanup(Base):
    def test_forced_removal_with_untracked_files(self):
        wt, branch = self.worktree(1, pr=5)
        with self.assertLogs(agentd.log, "INFO") as logs:
            self.assertTrue(self.d.cleanup(self.d.get("o/r#1")))
        self.assertFalse(wt.exists())
        self.assertNotIn(branch, self.branches())
        self.assertEqual(self.d.get("o/r#1")["phase"], "done")
        self.assertIn("cleaned up o/r#1", "\n".join(logs.output))
        self.assertEqual(self.d.notified, [("o/r#1", "done")])
        self.assertFalse((self.tmp / "leftovers").exists())  # nothing tracked changed: no patch
        self.assertTrue(self.tmp.exists())  # the symlink's target survives

    def test_branch_kept_when_the_pr_was_not_merged(self):
        wt, branch = self.worktree(1, pr=5)
        self.d.pr_state = lambda t: "CLOSED"
        self.d.cleanup(self.d.get("o/r#1"))
        self.assertFalse(wt.exists())
        self.assertIn(branch, self.branches())

    def test_branch_deleted_without_a_pr(self):
        wt, branch = self.worktree(1)
        self.d.pr_state = lambda t: self.fail("no PR to ask about")
        self.d.cleanup(self.d.get("o/r#1"))
        self.assertNotIn(branch, self.branches())

    def test_tracked_changes_are_saved_as_a_patch(self):
        wt, _ = self.worktree(1)
        (wt / "a.txt").write_text("two\n")
        (wt / "b.txt").write_text("new\n")
        git("add", "b.txt", cwd=wt)
        with self.assertLogs(agentd.log, "WARNING"):
            self.d.cleanup(self.d.get("o/r#1"))
        self.assertFalse(wt.exists())
        patch = (self.tmp / "leftovers" / "r-1.patch").read_text()
        self.assertIn("+two", patch)
        self.assertIn("+new", patch)
        self.assertNotIn("target", patch)
        r = subprocess.run(["git", "apply", "--check"], cwd=self.src, input=patch, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_failed_removal_is_retried_by_the_sweep(self):
        wt, branch = self.worktree(1, pr=5)
        git("worktree", "lock", str(wt), cwd=self.src)  # --force once does not remove a locked worktree
        with self.assertLogs(agentd.log, "INFO") as logs:
            self.assertFalse(self.d.cleanup(self.d.get("o/r#1")))
        self.assertNotIn("cleaned up", "\n".join(logs.output))
        self.assertTrue(wt.exists())
        self.assertIn(branch, self.branches())
        t = self.d.get("o/r#1")
        self.assertEqual((t["phase"], t["cleanup_failed"]), ("done", 1))

        with self.assertLogs(agentd.log, "WARNING"):
            self.d.sweep()  # still locked
        self.assertTrue(wt.exists())
        git("worktree", "unlock", str(wt), cwd=self.src)
        with self.assertLogs(agentd.log, "INFO") as logs:
            self.d.sweep()
        self.assertIn("cleaned up o/r#1", "\n".join(logs.output))
        self.assertFalse(wt.exists())
        self.assertNotIn(branch, self.branches())
        self.assertEqual(self.d.get("o/r#1")["cleanup_failed"], 0)
        self.assertEqual(self.d.notified, [("o/r#1", "done")])  # notified once

    def test_sweep_skips_live_tasks(self):
        running, _ = self.worktree(1, phase="running")
        waiting, _ = self.worktree(2, phase="waiting")
        review, _ = self.worktree(3, phase="review", pr=7)
        interrupted, _ = self.worktree(4, phase="interrupted")
        starting = self.d.root / "r-5"  # its job made the worktree but hasn't written its task yet
        git("worktree", "add", "-q", "-b", "agent/5-x", str(starting), "main", cwd=self.src)
        self.d.running = {"o/r#5": None}
        merged, _ = self.worktree(6, phase="review", pr=8)
        open_pr, _ = self.worktree(9, phase="review", pr=9)
        self.d.pr_state = lambda t: "OPEN" if t["pr"] == 9 else "MERGED"
        cards = {"o/r#3": {"status": "In review"}, "o/r#6": {"status": "Done"}, "o/r#9": {"status": "Done"}}
        self.d.sweep(cards)
        for wt in (running, waiting, review, interrupted, starting, open_pr):
            self.assertTrue(wt.exists(), wt)
        self.assertFalse(merged.exists())
        self.assertEqual(self.d.get("o/r#6")["phase"], "done")

    def test_sweep_skips_running_new_style_worktree(self):
        starting = self.d.root / "o-r-5"  # owner-qualified, made by a job that hasn't written its task yet
        git("worktree", "add", "-q", "-b", "agent/5-x", str(starting), "main", cwd=self.src)
        self.d.running = {"o/r#5": None}
        self.d.sweep()
        self.assertTrue(starting.exists())
        self.d.running = {}
        self.d.sweep()
        self.assertFalse(starting.exists())

    def test_prepare_names_worktrees_per_owner(self):
        self.d.cfg, self.d.coord = {}, mock.Mock()
        self.d.base = None
        paths = []
        for repo in ("a/app", "b/app"):
            self.d.repo_conf = lambda r: {"path": str(self.src), "base": "main"}
            with mock.patch.object(agentd, "sh") as sh, mock.patch.object(agentd, "git_common_dir"), \
                    mock.patch.object(agentd.Path, "exists", return_value=True), \
                    mock.patch.object(agentd.Path, "read_text", return_value=f"/{agentd.SHOTS_DIR}/"):
                sh.return_value = "/x"
                t = self.d.prepare(f"{repo}#5", repo, {"number": 5, "title": "t"}, "i")
            paths.append(t["worktree"])
        self.assertNotEqual(paths[0], paths[1])
        self.assertEqual(Path(paths[0]).name, "a-app-5")
        # a task that already has a worktree keeps its stored path
        self.d.put("a/app#6", repo="a/app", number=6, worktree=str(self.d.root / "app-6"), phase="done")
        with mock.patch.object(agentd, "sh") as sh, mock.patch.object(agentd, "git_common_dir"), \
                mock.patch.object(agentd.Path, "exists", return_value=True), \
                mock.patch.object(agentd.Path, "read_text", return_value=f"/{agentd.SHOTS_DIR}/"):
            sh.return_value = "/x"
            t = self.d.prepare("a/app#6", "a/app", {"number": 6, "title": "t"}, "i")
        self.assertEqual(Path(t["worktree"]).name, "app-6")

    def relaunch_setup(self):
        """`src` cloned from a bare origin that has the task's branch with one commit, cleaned up locally."""
        origin = self.tmp / "origin.git"
        git("clone", "-q", "--bare", str(self.src), str(origin), cwd=self.tmp)
        git("remote", "add", "origin", str(origin), cwd=self.src)
        git("fetch", "-q", "origin", cwd=self.src)
        wt, branch = self.worktree(5, pr=9)
        (wt / "b.txt").write_text("work\n")
        git("add", "b.txt", cwd=wt)
        git("commit", "-qm", "work", cwd=wt)
        git("push", "-q", "-u", "origin", branch, cwd=wt)
        work = git("rev-parse", "HEAD", cwd=wt).strip()
        self.d.pr_state = lambda t: "CLOSED"
        self.d.cleanup(self.d.get("o/r#5"))  # the PR wasn't merged: the local branch stays
        git("branch", "-D", branch, cwd=self.src)
        self.d.cfg, self.d.coord = {}, mock.Mock()
        self.d.repo_conf = lambda r: {"path": str(self.src), "base": "main"}
        return origin, branch, work

    def relaunch(self):
        t = self.d.prepare("o/r#5", "o/r", {"number": 5, "title": "x"}, "i")
        return git("rev-parse", "HEAD", cwd=t["worktree"]).strip()

    def test_relaunch_starts_from_the_remote_branch(self):
        _, branch, work = self.relaunch_setup()
        self.d.pr_state = lambda t: "OPEN"
        self.assertEqual(self.relaunch(), work)
        # the push's lease would refuse to replace the PR's commits if the new run rewrote them
        t = self.d.get("o/r#5")
        (Path(t["worktree"]) / "c.txt").write_text("more\n")
        git("add", "c.txt", cwd=t["worktree"])
        git("commit", "-qm", "more", cwd=t["worktree"])
        git("push", "-q", "--force-with-lease", "origin", branch, cwd=t["worktree"])
        self.assertIn(work, git("rev-list", f"origin/{branch}", cwd=self.src))

    def test_relaunch_after_a_merge_starts_from_the_base(self):
        _, _, work = self.relaunch_setup()
        self.d.pr_state = lambda t: "MERGED"
        self.assertEqual(self.relaunch(), git("rev-parse", "main", cwd=self.src).strip())

    def test_relaunch_without_a_remote_branch_drops_the_stale_ref(self):
        origin, branch, _ = self.relaunch_setup()
        git("branch", "-D", branch, cwd=origin)  # deleted on GitHub
        self.d.pr_state = lambda t: self.fail("no branch, no PR to ask about")
        self.assertEqual(self.relaunch(), git("rev-parse", "main", cwd=self.src).strip())
        r = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}"], cwd=self.src)
        self.assertNotEqual(r.returncode, 0)

    def test_sweep_removes_orphans_only_under_the_root(self):
        orphan = self.d.root / "r-7"
        git("worktree", "add", "-q", "-b", "agent/7-x", str(orphan), "main", cwd=self.src)
        (orphan / "venv").symlink_to(self.tmp)
        (orphan / "a.txt").write_text("edited\n")
        outside = self.tmp / "elsewhere"
        git("worktree", "add", "-q", "-b", "agent/8-x", str(outside), "main", cwd=self.src)
        plain = self.d.root / "notes"  # not a git worktree
        plain.mkdir()
        (self.d.root / "link").symlink_to(outside)
        with self.assertLogs(agentd.log, "INFO"):
            self.d.sweep()
        self.assertFalse(orphan.exists())
        self.assertIn("+edited", (self.tmp / "leftovers" / "r-7.patch").read_text())
        self.assertTrue(outside.exists())
        self.assertTrue(plain.exists())
        self.assertIn("agent/7-x", self.branches())  # an orphan's branch is not known to be merged

    def test_sweep_runs_hourly(self):
        calls = []
        self.d.sweep = lambda cards=None: (calls.append(1), setattr(self.d, "swept_at", agentd.time.monotonic()))
        self.d.swept_at = None
        self.d.cfg = {}
        self.d.coord = type("C", (), {"prune": lambda s: None})()
        self.d.board = type("B", (), {"load_fields": lambda s: None, "items": lambda s: []})()
        with mock.patch.object(agentd, "CONFIG", self.tmp / "missing.toml"), self.assertLogs(agentd.log):
            self.d.tick()
            self.d.tick()
            self.assertEqual(len(calls), 1)
            self.d.swept_at -= agentd.SWEEP_SECONDS
            self.d.tick()
        self.assertEqual(len(calls), 2)


class Trim(Base):
    def park(self, n, hours, phase="waiting"):
        wt, _ = self.worktree(n, phase=phase)
        self.d.put(f"o/r#{n}", parked_at=(agentd.utcnow() - timedelta(hours=hours)).isoformat())
        return wt

    def setUp(self):
        super().setUp()
        self.d.repos = {"O/R": {"path": str(self.src), "clean": "rm -rf target; echo x >> cleans"}}

    def trim(self):
        """trim(), then wait for the cleans it started."""
        self.d.trim()
        self.wait()

    def wait(self, timeout=20):
        end = time.monotonic() + timeout
        while self.d.cleaning:
            self.assertLess(time.monotonic(), end, "clean still running")
            time.sleep(0.02)

    def test_cleans_idle_parked_tasks_once(self):
        idle, fresh = self.park(1, 25), self.park(2, 1, phase="review")
        with self.assertLogs(agentd.log, "INFO"):
            self.trim()
            self.trim()
        self.assertFalse((idle / "target").exists())
        self.assertEqual((idle / "cleans").read_text(), "x\n")
        self.assertTrue((fresh / "target").exists())
        self.assertIsNotNone(self.d.get("o/r#1")["cleaned_at"])

        self.d.put("o/r#1", phase="running")  # the next run allows another clean once it parks again
        self.assertIsNone(self.d.get("o/r#1")["cleaned_at"])
        self.d.put("o/r#1", phase="waiting")
        self.trim()
        self.assertEqual((idle / "cleans").read_text(), "x\n")  # parked just now
        self.d.put("o/r#1", parked_at=(agentd.utcnow() - timedelta(hours=30)).isoformat())
        with self.assertLogs(agentd.log, "INFO"):
            self.trim()
        self.assertEqual((idle / "cleans").read_text(), "x\nx\n")

    def test_never_while_an_agent_runs(self):
        wt = self.park(1, 25)
        self.d.running = {"o/r#1": None}
        self.trim()
        self.assertTrue((wt / "target").exists())
        self.assertIsNone(self.d.get("o/r#1")["cleaned_at"])
        running = self.park(2, 25, phase="running")  # the phase alone keeps it out too
        self.d.put("o/r#1", phase="running")
        self.d.running = {}
        self.trim()
        self.assertTrue((wt / "target").exists())
        self.assertTrue((running / "target").exists())

    def test_hours_per_repo_and_no_clean_command(self):
        self.d.cfg = {"idle_clean_hours": 100}
        self.d.repos["O/R"]["idle_clean_hours"] = 2
        wt = self.park(1, 3)
        with self.assertLogs(agentd.log, "INFO"):
            self.trim()
        self.assertFalse((wt / "target").exists())
        del self.d.repos["O/R"]["clean"]
        other = self.park(2, 300)
        self.trim()
        self.assertTrue((other / "target").exists())

    def test_a_slow_clean_does_not_block(self):
        gate = self.tmp / "gate"
        self.d.repos["O/R"]["clean"] = f"echo x >> cleans; while [ ! -e {gate} ]; do sleep 0.02; done; sleep 2"
        wt = self.park(1, 25)
        began = time.monotonic()
        with self.assertLogs(agentd.log, "INFO"):
            self.d.trim()
            self.assertLess(time.monotonic() - began, 1)
            self.assertIn("o/r#1", self.d.cleaning)
            self.d.trim()  # at most one clean per task at a time
            self.assertEqual(len(self.d.cleaning), 1)
            self.assertIsNone(self.d.get("o/r#1")["cleaned_at"])
            gate.touch()
            self.wait()
        self.assertEqual((wt / "cleans").read_text(), "x\n")
        self.assertIsNotNone(self.d.get("o/r#1")["cleaned_at"])

    def test_no_launch_or_removal_while_cleaning(self):
        gate = self.tmp / "gate"
        self.d.repos["O/R"]["clean"] = f"while [ ! -e {gate} ]; do sleep 0.02; done"
        wt = self.park(1, 25, phase="review")
        self.d.put("o/r#1", session="s")
        launched = []
        self.d.launch = lambda *a: launched.append(a)
        self.d.pick = lambda repo, agent: True
        self.d.session_agent = lambda t: "claude"
        self.d.feedback = lambda t, review=False: "go"
        self.d.cleanup = lambda t: launched.append("cleanup")
        self.d.swept_at = agentd.time.monotonic()
        self.d.coord = type("C", (), {"prune": lambda s: None})()
        self.d.key = lambda c: f"o/r#{c['number']}"
        card = {"id": "item", "status": "Ready", "content": {"type": "Issue", "number": 1, "subs": [], "title": "x"}}
        self.d.board = type("B", (), {"load_fields": lambda s: None, "items": lambda s: [card]})()
        with mock.patch.object(agentd, "CONFIG", self.tmp / "missing.toml"), self.assertLogs(agentd.log):
            self.d.tick()  # starts the clean, then leaves the card alone
            self.assertIn("o/r#1", self.d.cleaning)
            self.assertEqual(launched, [])
            self.d.sweep({"o/r#1": dict(card, status="Done")})
            self.assertTrue(wt.exists())
            gate.touch()
            self.wait()
            self.d.tick()
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0][0], "o/r#1")

    def test_timeout_kills_the_group(self):
        pidfile = self.tmp / "pid"
        self.d.repos["O/R"]["clean"] = f"sleep 60 & echo $! > {pidfile}; wait"
        self.park(1, 25)
        began = time.monotonic()
        with mock.patch.object(agentd, "CLEAN_TIMEOUT", 0.5), self.assertLogs(agentd.log, "INFO") as logs:
            self.trim()
        self.assertLess(time.monotonic() - began, 10)
        child = int(pidfile.read_text())
        time.sleep(0.1)
        self.assertFalse(Path(f"/proc/{child}").exists() and "Z" not in
                         Path(f"/proc/{child}/stat").read_text().split()[2])
        self.assertIn("clean timed out", "\n".join(logs.output))
        self.assertIsNotNone(self.d.get("o/r#1")["cleaned_at"])


if __name__ == "__main__":
    unittest.main()
