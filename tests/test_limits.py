"""Tests for telling plan usage limits from transient API errors.

Run with `python3 -m unittest discover -s tests`."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


class CheckLimit(unittest.TestCase):
    def daemon(self):
        d = agentd.Daemon.__new__(agentd.Daemon)
        d.cfg = {}
        return d

    def test_plan_limits_raise(self):
        for msg in ("Claude AI usage limit reached|1893456000",
                    "You've hit your limit · resets 1:50am (Europe/Sofia)",
                    "You've hit your usage limit. Try again in 2 hours 5 minutes."):
            with self.assertRaises(agentd.LimitHit, msg=msg):
                self.daemon().check_limit(msg)

    def test_epoch_reset(self):
        with self.assertRaises(agentd.LimitHit) as cm:
            self.daemon().check_limit("Claude AI usage limit reached|1893456000")
        self.assertEqual(cm.exception.until, datetime.fromtimestamp(1893456000, timezone.utc))

    def test_transient_errors_do_not(self):
        for msg in ("API Error: 429 rate_limit_error", "API Error: 529 Overloaded", "Overloaded",
                    "Rate limit exceeded, retry later", "quota exceeded for this request"):
            self.daemon().check_limit(msg)


if __name__ == "__main__":
    unittest.main()
