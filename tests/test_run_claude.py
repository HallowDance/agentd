"""Tests for how run_claude hands the prompt to the claude CLI.

Run with `python3 -m unittest discover -s tests`."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


class RunClaude(unittest.TestCase):
    def run_it(self, session, stdout=None):
        d = agentd.Daemon.__new__(agentd.Daemon)
        d.cfg = {}
        d.coord = mock.Mock(path="/tmp/coord")
        d.repo_conf = lambda repo: {}
        d.mcp_server = lambda token, path: {}
        d.put = lambda key, **kw: None
        t = {"key": "o/r#1", "repo": "o/r", "number": 1, "branch": "b", "base": "master", "model": None, "worktree": "/tmp"}
        prompt = "secret prompt " + "x" * 200_000
        result = stdout or json.dumps({"type": "result", "result": "ok", "session_id": "s"})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(agentd, "STATE_DIR", Path(tmp)), \
                mock.patch.object(agentd, "stream", return_value=mock.Mock(stdout=result, stderr="", returncode=0)) as st:
            self.out = d.run_claude(t, prompt, session, "tok", lambda ev: None)
        return prompt, st

    def test_prompt_goes_on_stdin_not_argv(self):
        for session in (None, "abc"):
            prompt, st = self.run_it(session)
            args = st.call_args.args[0]
            self.assertEqual(st.call_args.kwargs["input"], prompt)
            self.assertFalse(any("secret prompt" in a for a in args))
            self.assertEqual(args[:2], ["claude", "-p"])
            self.assertEqual(args[2], "--output-format")
            self.assertIn("--resume" if session else "--session-id", args)


def text(s, mid="m"):
    return json.dumps({"type": "assistant", "message": {"id": mid, "content": [{"type": "text", "text": s}]}})


class Verdict(RunClaude):
    def result(self, *lines):
        self.run_it("abc", "\n".join(lines))
        return self.out[0]

    def test_verdict_before_a_task_notification(self):
        # adventure_realms#420: a background command ended after DONE, and the reply to its notification came last
        done = "DONE: Cooking at a campfire now animates the player."
        late = "That notification is only the background test-server startup finishing. The report above stands."
        got = self.result(text("Status: adding the showcase entry", "m1"), text(done, "m2"),
                          json.dumps({"type": "user", "message": {"content": "<task-notification>...</task-notification>"}}),
                          text(late, "m3"), json.dumps({"type": "result", "result": late, "session_id": "s"}))
        self.assertEqual(got, done)

    def test_the_last_verdict_wins(self):
        got = self.result(text("NEEDS_INPUT: 1. which file?", "m1"), text("DONE: did it", "m2"),
                          json.dumps({"type": "result", "result": "all set", "session_id": "s"}))
        self.assertEqual(got, "DONE: did it")

    def test_a_result_with_a_verdict_is_kept(self):
        got = self.result(text("DONE: first try", "m1"),
                          json.dumps({"type": "result", "result": "Preamble.\nDONE: final", "session_id": "s"}))
        self.assertEqual(got, "Preamble.\nDONE: final")

    def test_no_verdict_anywhere(self):
        got = self.result(text("just chatting", "m1"), json.dumps({"type": "result", "result": "bye", "session_id": "s"}))
        self.assertEqual(got, "bye")


if __name__ == "__main__":
    unittest.main()
