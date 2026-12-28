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
    def run_it(self, session):
        d = agentd.Daemon.__new__(agentd.Daemon)
        d.cfg = {}
        d.coord = mock.Mock(path="/tmp/coord")
        d.repo_conf = lambda repo: {}
        d.mcp_server = lambda token, path: {}
        d.put = lambda key, **kw: None
        t = {"key": "o/r#1", "repo": "o/r", "number": 1, "branch": "b", "base": "master", "model": None, "worktree": "/tmp"}
        prompt = "secret prompt " + "x" * 200_000
        result = json.dumps({"type": "result", "result": "ok", "session_id": "s"})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(agentd, "STATE_DIR", Path(tmp)), \
                mock.patch.object(agentd, "stream", return_value=mock.Mock(stdout=result, stderr="", returncode=0)) as st:
            d.run_claude(t, prompt, session, "tok", lambda ev: None)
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


if __name__ == "__main__":
    unittest.main()
