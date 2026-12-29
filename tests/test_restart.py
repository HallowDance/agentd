"""Tests for the restart on new code: the daemon notices a changed agentd.py, waits for running work, and restarts
once; code that doesn't compile is not loaded.

Run with `python3 -m unittest discover -s tests`."""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


class Restart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "agentd.py"
        self.src.write_text("x = 1\n")
        patch = mock.patch.object(agentd, "SELF", self.src)
        patch.start()
        self.addCleanup(patch.stop)
        d = agentd.Daemon.__new__(agentd.Daemon)  # just enough of a daemon for the methods under test
        d.db, d.lock = agentd.open_db(":memory:"), threading.Lock()
        d.cfg = {"owner": "me", "notify_cmd": []}
        d.owner, d.repos, d.running, d.cleaning, d.clones, d.fb_seen = "me", {}, {}, {}, None, {}
        d.hooks = agentd.PostMerge(None, None, None)
        d.code, d.restart_for, d.bad_code = agentd.code_stamp(), None, None
        d.notes = []
        d.notify = lambda key, event, pr=None, wait=False: d.notes.append((key, event))
        self.d = d

    def test_stamp_follows_the_content(self):
        old = agentd.code_stamp()
        self.assertEqual(agentd.code_stamp(), old)
        self.src.write_text("x = 2\n")
        self.assertNotEqual(agentd.code_stamp(), old)
        self.assertIsNone(agentd.code_stamp(self.src.parent / "missing.py"))

    def test_unchanged_code_does_not_restart(self):
        self.assertFalse(self.d.restart_due())
        self.assertIsNone(self.d.restart_for)

    def test_waits_for_running_agents_then_restarts_once(self):
        old = self.d.code
        self.d.running["o/r#1"] = object()
        self.src.write_text("x = 2\n")
        new = agentd.code_stamp()
        with self.assertLogs("agentd", "INFO") as logs:
            self.assertFalse(self.d.restart_due())
        self.assertIn("restarting once o/r#1 finish", logs.output[0])
        self.assertEqual(self.d.restart_for, new)
        self.assertFalse(self.d.restart_due())  # still running: no restart, no notification
        self.assertEqual(self.d.notes, [])
        del self.d.running["o/r#1"]
        with self.assertLogs("agentd", "INFO") as logs:
            self.assertTrue(self.d.restart_due())
        self.assertEqual(logs.output, [f"INFO:agentd:agentd code changed ({old} -> {new}); restarting"])
        self.assertEqual(self.d.notes, [(f"agentd ({old} -> {new})", "restarting")])
        # The new process loads the new code and sees nothing to restart for: no loop.
        self.d.code, self.d.restart_for = agentd.code_stamp(), None
        self.assertFalse(self.d.restart_due())

    def test_waits_for_post_merge_and_clean(self):
        self.src.write_text("x = 2\n")
        self.d.hooks.pending["o/agentd"] = {"tasks": []}
        self.assertFalse(self.d.restart_due())
        self.d.hooks.pending.clear()
        self.d.cleaning["o/r#2"] = object()
        self.assertFalse(self.d.restart_due())
        self.d.cleaning.clear()
        self.assertTrue(self.d.restart_due())

    def test_pending_restart_launches_nothing(self):
        self.src.write_text("x = 2\n")
        self.d.running["o/r#1"] = object()
        self.d.restart_due()
        it = {"id": "I1", "status": "Ready", "content": {"number": 3, "subs": [], "state": "OPEN"}}
        with mock.patch.object(self.d, "launch") as launch:
            self.d.card("o/r#3", it, {})
        launch.assert_not_called()

    def test_broken_code_is_reported_once_and_not_loaded(self):
        self.src.write_text("def broken(:\n")
        with self.assertLogs("agentd", "ERROR"):
            self.assertFalse(self.d.restart_due())
        self.assertFalse(self.d.restart_due())
        self.assertEqual([e for _, e in self.d.notes], ["not restarting"])
        self.assertIsNone(self.d.restart_for)
        self.src.write_text("x = 3\n")  # fixed: restart as usual
        self.assertTrue(self.d.restart_due())

    def test_restart_on_update_off(self):
        self.d.cfg["restart_on_update"] = False
        self.src.write_text("x = 2\n")
        self.assertFalse(self.d.restart_due())

    def test_run_execs_itself_after_the_change(self):
        self.d.recover, self.d.coord = mock.Mock(), mock.Mock()
        ticks = []
        self.d.tick = lambda: ticks.append(1)
        with mock.patch.object(agentd.time, "sleep", side_effect=lambda s: self.src.write_text("x = 2\n")), \
                mock.patch.object(agentd.os, "execv", side_effect=SystemExit) as execv, \
                mock.patch.object(agentd.logging, "shutdown"):
            with self.assertRaises(SystemExit):
                self.d.run()
        self.assertEqual(len(ticks), 2)  # noticed on the poll after the change
        self.d.coord.close.assert_called_once()
        self.assertEqual(execv.call_args.args[0], sys.executable)
        self.assertEqual(execv.call_args.args[1][:2], [sys.executable, str(self.src)])


class TelegramText(unittest.TestCase):
    def test_daemon_event_has_no_issue_link(self):
        text = agentd.Daemon.telegram_text("agentd (a -> b)", "restarting")
        self.assertEqual(text, "🔄 <b>Restarting on new code</b>\nagentd (a -&gt; b)")


if __name__ == "__main__":
    unittest.main()
