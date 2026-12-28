"""Tests for reading the agent's verdict from its final message, and the screenshots on parked cards.

Run with `python3 -m unittest discover -s tests`."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


class Verdict(unittest.TestCase):
    def test_at_the_start(self):
        self.assertEqual(agentd.verdict("DONE: shipped"), "DONE: shipped")

    def test_after_a_preamble(self):
        text = "That notification was for my own wait loop.\n\nDONE: Hovering shows the name.\n\n**What changed**"
        self.assertEqual(agentd.verdict(text), "DONE: Hovering shows the name.\n\n**What changed**")
        self.assertEqual(agentd.verdict("Checks are green.\n  NEEDS_INPUT: 1. Which one?"), "NEEDS_INPUT: 1. Which one?")

    def test_only_at_the_start_of_a_line(self):
        text = "I'll end with DONE: once the checks pass."
        self.assertEqual(agentd.verdict(text), text)


class Parked(unittest.TestCase):
    def daemon(self):
        d = agentd.Daemon.__new__(agentd.Daemon)  # just enough of a daemon for handle()'s park paths
        d.parked = []
        d.publish_shots = lambda t, text: text.replace(".agentd-shots/a.png", "https://example/a.png")
        d.park = lambda t, body: d.parked.append(body)
        return d

    def test_questions_get_their_screenshots(self):
        d = self.daemon()
        d.handle({"key": "o/r#1", "repo": "o/r", "number": 1}, "NEEDS_INPUT: 1. Like this? ![x](.agentd-shots/a.png)")
        self.assertIn("](https://example/a.png)", d.parked[0])

    def test_so_does_a_message_without_a_verdict(self):
        d = self.daemon()
        d.handle({"key": "o/r#1", "repo": "o/r", "number": 1}, "Ran out of turns. ![x](.agentd-shots/a.png)")
        self.assertIn("without a DONE/NEEDS_INPUT verdict", d.parked[0])
        self.assertIn("](https://example/a.png)", d.parked[0])


if __name__ == "__main__":
    unittest.main()
