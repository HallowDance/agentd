"""Tests for the per-repo pre_push check that runs before agentd pushes."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


class PrePush(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wt = Path(self.tmp.name)
        self.d = agentd.Daemon.__new__(agentd.Daemon)
        self.t = {"repo": "o/r", "worktree": str(self.wt)}

    def tearDown(self):
        self.tmp.cleanup()

    def conf(self, **kw):
        self.d.repos = {"o/r": kw}

    def test_no_command_passes(self):
        self.conf()
        self.assertIsNone(self.d.pre_push(self.t))

    def test_runs_in_the_worktree_and_passes(self):
        self.conf(pre_push="touch checked")
        self.assertIsNone(self.d.pre_push(self.t))
        self.assertTrue((self.wt / "checked").exists())

    def test_failure_returns_exit_code_and_tail(self):
        self.conf(pre_push="for i in $(seq 1 60); do echo line$i; done; exit 3")
        err = self.d.pre_push(self.t)
        self.assertTrue(err.startswith("exit 3"))
        self.assertIn("line60", err)
        self.assertNotIn("line20\n", err)  # only the last 40 lines

    def test_timeout(self):
        self.conf(pre_push="sleep 5", pre_push_timeout_minutes=0.01)
        self.assertTrue(self.d.pre_push(self.t).startswith("timed out"))


if __name__ == "__main__":
    unittest.main()
