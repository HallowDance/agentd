"""Tests for the daemon's poll loop and repo settings: per-card isolation, repo tables without `path`, owner
feedback and notifications.

Run with `python3 -m unittest discover -s tests`."""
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
    d.cleaning = {}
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
        d.swept_at, d.trim = float("inf"), lambda: None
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


class Notify(unittest.TestCase):
    def test_missing_notify_cmd_is_logged(self):
        d = daemon({"owner": "me", "notify_cmd": ["/nonexistent/notify-send"]})
        with self.assertLogs("agentd", "WARNING") as logs:
            d.notify("me/a#1", "done")
        self.assertIn("notify_cmd failed", logs.output[0])


if __name__ == "__main__":
    unittest.main()
