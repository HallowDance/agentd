"""Tests for the daemon's poll loop and repo settings: per-card isolation, repo tables without `path`, owner
feedback and notifications.

Run with `python3 -m unittest discover -s tests`."""
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


def daemon(cfg=None):
    d = agentd.Daemon.__new__(agentd.Daemon)  # just enough of a daemon for the methods under test
    d.db, d.lock = agentd.open_db(":memory:"), threading.Lock()
    d.cfg = cfg or {"owner": "Me"}
    d.owner, d.repos, d.running, d.clones, d.fb_seen = d.cfg["owner"], d.cfg.get("repos", {}), {}, None, {}
    d.cleaning, d.restart_for = {}, None
    return d


class RepoConf(unittest.TestCase):
    def test_table_without_path_finds_the_clone(self):
        d = daemon({"owner": "me", "repos": {"me/app": {"model": "opus"}}})
        d.scan_clones = lambda: {"me/app": "/src/app"}
        self.assertEqual(d.repo_conf("me/app"), {"model": "opus", "path": "/src/app"})

    def test_table_path_wins(self):
        d = daemon({"owner": "me", "repos": {"Me/App": {"path": "~/x"}}})
        d.scan_clones = mock.Mock(side_effect=AssertionError("no scan needed"))
        self.assertEqual(d.repo_conf("me/app"), {"path": "~/x"})

    def test_agents_never_scan(self):
        d = daemon({"owner": "me", "agents": ["claude", "codex", "bogus"]})
        d.scan_clones = mock.Mock(side_effect=AssertionError("agents() must not look for clones"))
        self.assertEqual(d.agents("me/app"), ["claude", "codex"])


class Tick(unittest.TestCase):
    def test_a_failing_card_does_not_stop_the_others(self):
        d = daemon()
        d.coord = mock.Mock()
        d.board = mock.Mock()
        d.board.items.return_value = [
            {"id": "i1", "content": {"type": "Issue", "number": 1, "repository": "me/a"}},
            {"id": "i2", "content": {"type": "Issue", "number": 2, "repository": "me/a"}}]
        d.swept_at, d.prs_swept_at, d.trim = float("inf"), float("inf"), lambda: None
        seen = []

        def card(key, it, cards):
            seen.append(key)
            raise RuntimeError("boom")

        d.card = card
        with mock.patch.object(agentd, "CONFIG", Path("/nonexistent")), self.assertLogs("agentd", "ERROR"):
            d.tick()
        self.assertEqual(seen, ["me/a#1", "me/a#2"])


class Feedback(unittest.TestCase):
    def test_owner_login_is_case_insensitive(self):
        d = daemon({"owner": "HallowDance"})
        t = {"key": "me/a#1", "repo": "me/a", "number": 1, "pr": None, "since": "2026-01-01T00:00:00+00:00"}
        comments = {"comments": [
            {"author": {"login": "hallowdance"}, "createdAt": "2026-02-01T00:00:00Z", "body": "please fix"},
            {"author": {"login": "someone"}, "createdAt": "2026-02-01T00:00:00Z", "body": "ignore me"}]}
        with mock.patch.object(agentd, "gh_json", return_value=comments):
            self.assertEqual(d.feedback(t), "[issue comment]\nplease fix")


class OpenPr(unittest.TestCase):
    """A task whose branch has an open PR keeps it through a failed merge, a closed issue and a fresh start."""

    def setUp(self):
        self.d = daemon()
        self.d.board, self.d.coord, self.d.hooks = mock.Mock(), mock.Mock(), mock.Mock()
        self.d.comment, self.d.notify, self.d.cleanup = mock.Mock(), mock.Mock(), mock.Mock()
        self.d.put("o/r#1", repo="o/r", number=1, item_id="i", branch="agent/1-x", base="main", pr=7,
                   worktree=None, phase="review")

    def gh(self, *args, **kw):
        """Every `gh` call; the PR is open and GitHub refuses to merge it."""
        self.calls.append(args[0])
        return subprocess.CompletedProcess(args[0], 1, "", "Pull Request has merge conflicts")

    def test_failed_merge_on_a_closed_issue_keeps_the_task(self):
        self.calls = []
        card = {"id": "i", "status": "Done",
                "content": {"number": 1, "state": "CLOSED", "subs": [], "title": "x"}}
        with mock.patch.object(agentd, "gh_json", return_value={"state": "OPEN"}), \
                mock.patch.object(agentd.subprocess, "run", side_effect=self.gh):
            self.d.card("o/r#1", card, {})
            # the next poll still sees the issue closed (as if the reopen hadn't landed yet), card In review
            card["status"] = "In review"
            self.d.card("o/r#1", card, {})
        self.d.board.set_status.assert_called_with("i", "In review")
        self.assertNotIn(mock.call("i", "Done"), self.d.board.set_status.call_args_list)
        self.d.cleanup.assert_not_called()
        self.assertIn(["gh", "issue", "reopen", "1", "-R", "o/r"], self.calls)
        t = self.d.get("o/r#1")
        self.assertEqual((t["pr"], t["phase"]), (7, "review"))

    def test_closed_issue_with_a_merged_pr_is_cleaned_up(self):
        card = {"id": "i", "status": "In review", "content": {"number": 1, "state": "CLOSED", "subs": []}}
        with mock.patch.object(agentd, "gh_json", return_value={"state": "MERGED"}):
            self.d.card("o/r#1", card, {})
        self.d.board.set_status.assert_called_with("i", "Done")
        self.d.cleanup.assert_called_once()

    def test_prepare_keeps_the_open_pr(self):
        self.d.cfg, self.d.root = {}, Path("/wt")
        self.d.repo_conf = lambda r: {"path": "/src", "base": "main"}

        def sh(args, **kw):
            if args[:3] == ["gh", "pr", "list"]:
                self.assertIn("agent/1-x", args)
                return '[{"number": 7}]'
            return "/x"

        with mock.patch.object(agentd, "sh", side_effect=sh), mock.patch.object(agentd, "git_common_dir"), \
                mock.patch.object(agentd.Path, "exists", return_value=True), \
                mock.patch.object(agentd.Path, "read_text", return_value=f"/{agentd.SHOTS_DIR}/"):
            t = self.d.prepare("o/r#1", "o/r", {"number": 1, "title": "x"}, "i")
        self.assertEqual(t["pr"], 7)

    def test_done_without_a_stored_pr_updates_the_open_one(self):
        self.d.put("o/r#1", pr=None, worktree="/wt")
        self.d.publish_shots = lambda t, text: text
        cmds = []

        def sh(args, **kw):
            cmds.append(args)
            if args[:3] == ["gh", "pr", "list"]:
                return '[{"number": 7}]'
            return "1" if args[:2] == ["git", "rev-list"] else "https://github.com/o/r/pull/7#c"

        with mock.patch.object(agentd, "sh", side_effect=sh):
            self.d.handle(self.d.get("o/r#1"), "DONE: fixed")
        self.assertFalse([c for c in cmds if c[:3] == ["gh", "pr", "create"]])
        self.assertTrue([c for c in cmds if c[:4] == ["gh", "pr", "comment", "7"]])
        self.assertEqual(self.d.get("o/r#1")["pr"], 7)
        self.assertEqual(self.d.get("o/r#1")["phase"], "review")


class Notify(unittest.TestCase):
    def test_missing_notify_cmd_is_logged(self):
        d = daemon({"owner": "me", "notify_cmd": ["/nonexistent/notify-send"]})
        with self.assertLogs("agentd", "WARNING") as logs:
            d.notify("me/a#1", "done")
        self.assertIn("notify_cmd failed", logs.output[0])


if __name__ == "__main__":
    unittest.main()
