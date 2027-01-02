"""Tests for the orphaned-PR sweep: open PRs from agentd's branches whose task it no longer tracks while the card is
Done or the issue closed.

Run with `python3 -m unittest discover -s tests`."""
import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


class Sweep(unittest.TestCase):
    def setUp(self):
        d = self.d = agentd.Daemon.__new__(agentd.Daemon)  # just enough of a daemon for sweep_prs()
        d.db, d.lock = agentd.open_db(":memory:"), threading.Lock()
        self.addCleanup(d.db.close)
        d.cfg = {"owner": "o", "orphan_prs": "act"}
        d.owner, d.repos, d.running, d.cleaning, d.clones = "o", {}, {}, {}, None
        d.restart_for = d.prs_swept_at = None
        d.board, d.coord, d.hooks = mock.Mock(), mock.Mock(), mock.Mock()
        d.comment, d.notify = mock.Mock(), mock.Mock()
        d.repo_conf = lambda repo: {"path": "/src"}
        # a task agentd cleaned up after a failed merge, its PR still open
        d.put("o/r#5", repo="o/r", number=5, item_id="i5", title="x", branch="agent/5-x", base="main", pr=9,
              worktree=None, phase="done", since="2026-01-01T00:00:00+00:00")
        self.prs = [{"number": 9, "headRefName": "agent/5-x", "baseRefName": "main", "mergeable": "MERGEABLE"},
                    {"number": 3, "headRefName": "feature/y", "baseRefName": "main", "mergeable": "MERGEABLE"}]
        self.merge_error = None  # stderr of a refused `gh pr merge`
        self.calls = []

    def card(self, status, state="CLOSED", n=5):
        return {f"o/r#{n}": {"id": f"i{n}", "status": status,
                             "content": {"number": n, "title": "x", "state": state, "subs": []}}}

    def gh_json(self, *args):
        if args[:2] == ("pr", "list"):
            return self.prs
        if args[:2] == ("pr", "view"):
            return {"state": "OPEN"}
        raise AssertionError(args)

    def fake_run(self, args, **kw):
        self.calls.append(args)
        if args[:3] == ["gh", "pr", "merge"] and self.merge_error:
            return subprocess.CompletedProcess(args, 1, "", self.merge_error)
        return subprocess.CompletedProcess(args, 0, "", "")

    def sweep(self, cards):
        with mock.patch.object(agentd, "gh_json", side_effect=self.gh_json), \
                mock.patch.object(agentd.subprocess, "run", side_effect=self.fake_run), \
                self.assertLogs(agentd.log, "INFO") as logs:
            self.d.sweep_prs(cards)
        return "\n".join(logs.output)

    def test_done_and_mergeable_merges(self):
        out = self.sweep(self.card("Done"))
        self.assertIn(["gh", "pr", "merge", "9", "-R", "o/r", "--merge", "--delete-branch"], self.calls)
        self.assertEqual(self.d.get("o/r#5")["phase"], "done")
        self.d.comment.assert_not_called()
        self.d.board.set_status.assert_not_called()
        self.d.notify.assert_called_once_with("o/r#5", "done", 9)
        self.assertIn("o/r#5 PR #9 is open (card Done, issue closed, mergeable MERGEABLE); merge it", out)
        self.assertIn("1 open agent PRs, 1 to merge (1 merged)", out)

    def test_done_with_conflicts_goes_back_to_review(self):
        self.prs[0]["mergeable"] = "CONFLICTING"
        self.merge_error = "Pull Request has merge conflicts"
        out = self.sweep(self.card("Done"))
        self.assertIn(["gh", "issue", "reopen", "5", "-R", "o/r"], self.calls)
        self.d.board.set_status.assert_called_once_with("i5", "In review")
        body = self.d.comment.call_args.args[2]
        self.assertIn("couldn't merge PR #9", body)
        self.assertIn("Pull Request has merge conflicts", body)
        self.d.notify.assert_called_once_with("o/r#5", "failed", 9)
        t = self.d.get("o/r#5")
        self.assertEqual((t["phase"], t["pr"], t["item_id"]), ("review", 9, "i5"))  # card() takes it from here
        self.assertIn("1 sent back to review", out)

    def test_closed_directly_goes_back_to_review(self):
        self.prs[0]["mergeable"] = "CONFLICTING"
        out = self.sweep(self.card("In review"))
        self.assertFalse([c for c in self.calls if c[:3] == ["gh", "pr", "merge"]])
        self.assertIn(["gh", "issue", "reopen", "5", "-R", "o/r"], self.calls)
        self.d.board.set_status.assert_called_once_with("i5", "In review")
        body = self.d.comment.call_args.args[2]
        self.assertIn("PR #9 is still open", body)
        self.assertIn("merge conflicts with `main`", body)
        self.d.notify.assert_called_once_with("o/r#5", "orphaned PR", 9)
        self.assertEqual(self.d.get("o/r#5")["phase"], "review")
        self.assertIn("reopen the issue and move the card to In review", out)

    def test_already_handled_does_nothing(self):
        cards = self.card("In review")
        self.sweep(cards)
        self.d.comment.reset_mock(), self.d.notify.reset_mock(), self.d.board.reset_mock()
        self.calls.clear()
        self.sweep(cards)  # the task is tracked again, so it's card()'s from now on
        self.assertEqual(self.calls, [])
        self.d.comment.assert_not_called()
        self.d.notify.assert_not_called()
        self.d.board.set_status.assert_not_called()

    def test_tracked_running_and_unfinished_tasks_are_left_alone(self):
        self.d.put("o/r#5", phase="review")
        self.sweep(self.card("Done"))
        self.d.put("o/r#5", phase="done")
        self.d.running["o/r#5"] = object()
        self.sweep(self.card("Done"))
        del self.d.running["o/r#5"]
        self.sweep(self.card("In review", state="OPEN"))
        self.assertEqual(self.calls, [])
        self.d.comment.assert_not_called()
        self.d.notify.assert_not_called()

    def test_off_the_board_is_reported_once(self):
        self.d.repos = {"o/r": {}}  # a configured repo, with no card for issue #5
        out = self.sweep({})
        self.assertIn("o/r PR #9 is open but issue #5 is not on the board", out)
        self.sweep({})
        self.d.notify.assert_called_once_with("o/r#5", "orphaned PR", 9)
        self.d.comment.assert_not_called()
        self.prs = []  # once it's closed the marker goes, so a new finding is reported again
        self.sweep({})
        self.assertIsNone(self.d.db.execute("select 1 from orphans").fetchone())

    def test_log_only_by_default(self):
        self.d.cfg = {"owner": "o"}
        self.prs.append({"number": 10, "headRefName": "agent/6-y", "baseRefName": "main", "mergeable": "UNKNOWN"})
        out = self.sweep({**self.card("Done"), **self.card("In review", n=6)})
        self.assertEqual(self.calls, [])
        self.d.comment.assert_not_called()
        self.d.notify.assert_not_called()
        self.d.board.set_status.assert_not_called()
        self.assertEqual(self.d.get("o/r#5")["phase"], "done")
        self.assertIsNone(self.d.get("o/r#6"))
        self.assertIn("would merge it", out)
        self.assertIn("would reopen the issue", out)
        self.assertIn("PR sweep (log only): 2 open agent PRs, 1 to merge (0 merged), 1 sent back to review", out)

    def test_off_per_repo(self):
        self.d.repos = {"o/r": {"orphan_prs": "off"}}
        with mock.patch.object(agentd, "gh_json", side_effect=AssertionError("no listing")), \
                self.assertLogs(agentd.log, "INFO"):
            self.d.sweep_prs(self.card("Done"))

    def test_runs_hourly_after_the_cards(self):
        d = self.d
        d.board.items.return_value = []
        d.swept_at, d.prs_swept_at, d.trim = float("inf"), None, lambda: None
        d.sweep_prs = mock.Mock()
        with mock.patch.object(agentd, "CONFIG", Path("/nonexistent")), self.assertLogs("agentd", "ERROR"):
            d.tick()  # the config can't be read: logged, the previous one is kept
        d.sweep_prs.assert_called_once_with({})
        d.prs_swept_at = agentd.time.monotonic()
        with mock.patch.object(agentd, "CONFIG", Path("/nonexistent")), self.assertLogs("agentd", "ERROR"):
            d.tick()
        d.sweep_prs.assert_called_once()


if __name__ == "__main__":
    unittest.main()
