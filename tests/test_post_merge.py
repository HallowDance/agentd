"""Tests for the per-repo post_merge hook: when it runs, coalescing, the timeout and failure reports.

Run with `python3 -m unittest discover -s tests`."""
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def task(n, repo="o/r", pr=None):
    return {"key": f"{repo}#{n}", "repo": repo, "number": n, "pr": pr or 100 + n, "base": "main"}


class Hooks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.clone = self.tmp / "clone"
        self.clone.mkdir()
        git("init", "-q", "-b", "main", cwd=self.clone)
        self.fetches, self.comments, self.notes = [], [], []
        self.hooks = agentd.PostMerge(lambda cd, base: self.fetches.append((cd, base)),
                                      lambda repo, n, body: self.comments.append((repo, n, body)),
                                      lambda key, event, pr=None: self.notes.append((key, event, pr)),
                                      log_dir=self.tmp / "logs")

    def rc(self, cmd, **kw):
        return {"path": str(self.clone), "post_merge": cmd, **kw}

    def wait(self, timeout=20):
        end = time.monotonic() + timeout
        while True:
            with self.hooks.lock:
                if not (self.hooks.threads or self.hooks.pending):
                    return
            self.assertLess(time.monotonic(), end, "post_merge still running")
            self.hooks.start()
            time.sleep(0.02)

    def runs(self):
        f = self.clone / "runs"
        return f.read_text().splitlines() if f.exists() else []

    def test_no_config_no_run(self):
        self.hooks.add("o/r", {"path": str(self.clone)}, task(1))
        self.hooks.add("o/r", {"path": str(self.clone), "post_merge": ""}, task(2))
        self.hooks.start()
        self.assertEqual((self.hooks.pending, self.hooks.threads), ({}, {}))
        self.assertEqual(self.fetches, [])
        self.assertFalse((self.tmp / "logs").exists())

    def test_success(self):
        self.hooks.add("o/r", self.rc("pwd >> runs; echo out; echo err >&2"), task(1))
        self.hooks.start()
        self.wait()
        self.assertEqual(self.runs(), [str(self.clone)])
        self.assertEqual(self.fetches, [(str(self.clone / ".git"), "main")])
        text = (self.tmp / "logs" / "o-r.log").read_text()
        self.assertIn("PR #101\n$ pwd >> runs", text)
        self.assertIn("out\nerr\n--- exited with code 0 after ", text)
        self.assertEqual((self.comments, self.notes), ([], []))

    def test_merges_in_one_poll_share_a_run(self):
        rc = self.rc("echo x >> runs")
        for n in (1, 2, 3):
            self.hooks.add("o/r", rc, task(n))
        self.hooks.start()
        self.wait()
        self.assertEqual(len(self.runs()), 1)
        self.assertIn("PR #101, #102, #103", (self.tmp / "logs" / "o-r.log").read_text())

    def test_merges_during_a_run_share_one_more(self):
        gate = self.tmp / "gate"
        rc = self.rc(f"echo x >> runs; while [ ! -e {gate} ]; do sleep 0.02; done")
        self.hooks.add("o/r", rc, task(1))
        self.hooks.start()
        while not self.runs():
            time.sleep(0.02)
        for n in (2, 3, 4):  # arrive while the first run is going, over several polls
            self.hooks.add("o/r", rc, task(n))
            self.hooks.start()
        self.assertEqual(len(self.hooks.threads), 1)
        gate.touch()
        self.wait()
        self.assertEqual(len(self.runs()), 2)

    def test_repos_run_independently(self):
        other = self.tmp / "other"
        other.mkdir()
        git("init", "-q", "-b", "main", cwd=other)
        gate = self.tmp / "gate"
        self.hooks.add("o/r", self.rc(f"while [ ! -e {gate} ]; do sleep 0.02; done"), task(1))
        self.hooks.add("o/s", {"path": str(other), "post_merge": "touch done"}, task(2, repo="o/s"))
        self.hooks.start()
        end = time.monotonic() + 10
        while not (other / "done").exists():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)
        gate.touch()
        self.wait()

    def test_start_does_not_block(self):
        gate = self.tmp / "gate"
        self.hooks.add("o/r", self.rc(f"while [ ! -e {gate} ]; do sleep 0.02; done"), task(1))
        began = time.monotonic()
        self.hooks.start()
        self.assertLess(time.monotonic() - began, 1)
        gate.touch()
        self.wait()

    def test_failure_is_reported(self):
        cmd = "for i in $(seq 1 60); do echo line $i; done; echo '```'; exit 3"
        self.hooks.add("o/r", self.rc(cmd), task(1))
        self.hooks.add("o/r", self.rc(cmd), task(2))
        self.hooks.start()
        self.wait()
        self.assertEqual([(r, n) for r, n, _ in self.comments], [("o/r", 1), ("o/r", 2)])
        body = self.comments[0][2]
        self.assertIn("exited with code 3 after PR #101 merged", body)
        self.assertIn("\n````\n", body)  # a fence longer than the output's own
        self.assertIn("line 60", body)
        self.assertNotIn("line 20\n", body)
        self.assertEqual(body.count("\nline "), agentd.PostMerge.TAIL_LINES - 1)
        self.assertEqual(self.notes, [("o/r#1", "post-merge failed", 101), ("o/r#2", "post-merge failed", 102)])
        self.assertIn("--- exited with code 3", (self.tmp / "logs" / "o-r.log").read_text())

    def test_failure_leaves_the_clone_alone(self):
        upstream = self.tmp / "upstream"
        git("init", "-q", "--bare", "-b", "main", str(upstream), cwd=self.tmp)
        (self.clone / "f").write_text("one\n")
        git("add", "f", cwd=self.clone)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one", cwd=self.clone)
        git("remote", "add", "origin", str(upstream), cwd=self.clone)
        git("push", "-q", "origin", "main", cwd=self.clone)
        other = self.tmp / "other"
        git("clone", "-q", str(upstream), str(other), cwd=self.tmp)
        (other / "f").write_text("two\n")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "two", cwd=other)
        git("push", "-q", "origin", "main", cwd=other)
        (self.clone / "f").write_text("local edit\n")  # the pull would overwrite it, so git refuses
        hooks = agentd.PostMerge(lambda cd, base: git("--git-dir", cd, "fetch", "-q", "origin", base, cwd=self.tmp),
                                 lambda repo, n, body: self.comments.append((repo, n, body)),
                                 lambda key, event, pr=None: self.notes.append((key, event, pr)),
                                 log_dir=self.tmp / "logs")
        self.hooks = hooks
        hooks.add("o/r", self.rc("git pull -q --ff-only origin main"), task(1))
        hooks.start()
        self.wait()
        self.assertEqual((self.clone / "f").read_text(), "local edit\n")
        self.assertEqual(git("log", "--format=%s", "main", cwd=self.clone).split(), ["one"])
        self.assertEqual(git("log", "--format=%s", "origin/main", cwd=self.clone).split()[0], "two")
        self.assertEqual(len(self.comments), 1)
        self.assertRegex(self.comments[0][2], r"exited with code [1-9]")
        self.assertEqual(self.notes, [("o/r#1", "post-merge failed", 101)])

    def test_timeout_kills_the_group(self):
        pidfile = self.tmp / "pid"
        cmd = f"sleep 60 & echo $! > {pidfile}; echo started; wait"
        self.hooks.add("o/r", self.rc(cmd, post_merge_timeout_minutes=0.01), task(1))
        began = time.monotonic()
        self.hooks.start()
        self.wait()
        self.assertLess(time.monotonic() - began, 10)
        child = int(pidfile.read_text())
        time.sleep(0.1)
        self.assertFalse(Path(f"/proc/{child}").exists() and "Z" not in
                         Path(f"/proc/{child}/stat").read_text().split()[2])
        self.assertIn("timed out after 0.01 minutes", self.comments[0][2])
        self.assertIn("started", self.comments[0][2])
        self.assertEqual(len(self.notes), 1)

    def test_a_failing_fetch_still_runs_the_hook(self):
        def fetch(cd, base):
            raise RuntimeError("offline")
        self.hooks.fetch = fetch
        self.hooks.add("o/r", self.rc("echo x >> runs"), task(1))
        self.hooks.start()
        self.wait()
        self.assertEqual(len(self.runs()), 1)


class Triggers(unittest.TestCase):
    """The daemon queues the hook when it merges a PR and when it sees one merged on GitHub."""

    def daemon(self):
        d = agentd.Daemon.__new__(agentd.Daemon)
        d.cfg, d.repos, d.clones = {}, {"o/r": {"path": "/x", "post_merge": "true"}}, None
        d.hooks = mock.Mock()
        d.board = mock.Mock()
        d.cleanup = mock.Mock()
        return d

    def test_pr_closed_merged(self):
        d = self.daemon()
        t = task(1)
        with mock.patch.object(agentd, "gh_json", return_value={"state": "MERGED"}):
            self.assertTrue(d.pr_closed(t, "item"))
        d.hooks.add.assert_called_once_with("o/r", d.repos["o/r"], t)

    def test_merge_from_the_board(self):
        d = self.daemon()
        t = task(1)
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(agentd, "gh_json", return_value={"state": "OPEN"}), \
                mock.patch.object(agentd.subprocess, "run", return_value=ok):
            self.assertTrue(d.merge(t, "item"))
        d.hooks.add.assert_called_once_with("o/r", d.repos["o/r"], t)

    def test_already_closed_unmerged_pr_queues_nothing(self):
        d = self.daemon()
        with mock.patch.object(agentd, "gh_json", return_value={"state": "CLOSED"}):
            self.assertTrue(d.merge(task(1), "item"))
        d.hooks.add.assert_not_called()


if __name__ == "__main__":
    unittest.main()
