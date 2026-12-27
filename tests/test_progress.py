"""Tests for the progress shown on running cards: streamed agent output, token counts, ETAs.

Run with `python3 -m unittest discover -s tests`."""
import json
import subprocess
import sys
import threading
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


def py(code):
    return [sys.executable, "-c", code]


class Stream(unittest.TestCase):
    def test_events_arrive_while_running(self):
        seen = []
        code = "import json,sys\nfor i in range(3): print(json.dumps({'i': i}), flush=True)\nprint('not json')"
        r = agentd.stream(py(code), None, 30, seen.append)
        self.assertEqual(seen, [{"i": 0}, {"i": 1}, {"i": 2}])
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.endswith("not json\n"))

    def test_input_stderr_and_exit_code(self):
        code = "import sys\nprint(sys.stdin.read().upper())\nprint('oops', file=sys.stderr)\nsys.exit(3)"
        r = agentd.stream(py(code), None, 30, lambda ev: None, input="hi " * 50_000)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout.strip(), "HI " * 49_999 + "HI")
        self.assertEqual(r.stderr, "oops\n")

    def test_timeout_kills(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            agentd.stream(py("import time; time.sleep(30)"), None, 0.3, lambda ev: None)

    def test_a_failing_handler_does_not_stop_the_run(self):
        def boom(ev):
            raise KeyError("x")
        r = agentd.stream(py("print('{}')"), None, 30, boom)
        self.assertEqual(r.returncode, 0)


def assistant(mid, out, cache_read=1000):
    return {"type": "assistant", "message": {"id": mid, "usage": {
        "input_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": cache_read,
        "output_tokens": out}}}


class Numbers(unittest.TestCase):
    def test_claude_turn(self):
        p = agentd.Progress("claude")
        p.event(assistant("m1", 10))
        p.event(assistant("m1", 40))  # the same message again, with more output: counted once
        p.event(assistant("m2", 5, cache_read=2000))
        self.assertIn("3k in / 45 out · 2 steps", p.text())
        p.event({"type": "result", "num_turns": 2, "total_cost_usd": 0.5, "usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 3000,
            "output_tokens": 60}})
        p.event(assistant("m3", 7))  # the next turn (e.g. the rebase) adds on top
        self.assertIn("4k in / 67 out · 3 steps", p.text())
        final = p.text(final=True)
        self.assertTrue(final.startswith("Claude · took 0m · "))
        self.assertIn("$0.50", final)

    def test_codex_turn(self):
        p = agentd.Progress("codex")
        for _ in range(4):
            p.event({"type": "item.completed", "item": {}})
        p.event({"type": "turn.completed", "usage": {"input_tokens": 1_500_000, "cached_input_tokens": 1_000_000,
                                                     "output_tokens": 12_000}})
        self.assertEqual(p.text(), "Codex · 0m · 1.5M in / 12k out · 4 steps")

    def test_eta(self):
        p = agentd.Progress("claude", [20 * 60])
        self.assertIn(" · ETA ~", p.text())
        self.assertNotIn("ETA", p.text(final=True))
        p.started -= timedelta(minutes=21)
        self.assertIn(" · past ETA ~", p.text())

    def test_runtime(self):
        p = agentd.Progress("claude")
        p.started -= timedelta(minutes=83)
        self.assertEqual(p.text(), "Claude · 1h23m")

    def test_human(self):
        self.assertEqual([agentd.human(n) for n in (950, 45_200, 1_234_567)], ["950", "45k", "1.2M"])


def minutes_left(at):
    return round((at - agentd.utcnow()).total_seconds() / 60)


class Estimate(unittest.TestCase):
    def test_no_history_no_eta(self):
        self.assertIsNone(agentd.Progress("claude").eta(agentd.utcnow(), 0))

    def test_only_jobs_longer_than_this_one_count(self):
        p = agentd.Progress("claude", [m * 60 for m in (5, 10, 30, 50)])
        self.assertEqual(minutes_left(p.eta(agentd.utcnow(), 0)), 20)  # the median of all four
        p.started -= timedelta(minutes=12)
        self.assertEqual(minutes_left(p.eta(agentd.utcnow(), 0)), 28)  # of 30 and 50, 12 minutes in
        p.started -= timedelta(minutes=50)
        self.assertEqual(minutes_left(p.eta(agentd.utcnow(), 0)), -12)  # past the longest

    def test_the_agents_steps_at_the_finished_jobs_pace(self):
        p = agentd.Progress("claude", [600], rate=30)
        p.steps = 4
        self.assertEqual(minutes_left(p.estimated(20)), 10)

    def test_its_own_pace_after_ten_steps(self):
        p = agentd.Progress("claude", rate=30)
        p.started -= timedelta(minutes=10)
        p.steps = 12  # 50 s a step
        self.assertEqual(minutes_left(p.estimated(12)), 10)
        p.started -= timedelta(minutes=5)
        p.steps = 18  # still 50 s a step, 6 left
        self.assertEqual(minutes_left(p.eta(agentd.utcnow(), 18)), 5)

    def test_past_the_estimate_the_history_takes_over(self):
        p = agentd.Progress("claude", [3600], rate=30)
        p.estimated(5)
        self.assertEqual(minutes_left(p.eta(agentd.utcnow(), 5)), 60)

    def test_without_any_pace_the_history_stands(self):
        p = agentd.Progress("claude", [600])
        self.assertEqual(minutes_left(p.estimated(5)), 10)


class Eta(unittest.TestCase):
    def daemon(self):
        d = agentd.Daemon.__new__(agentd.Daemon)  # just enough of a daemon for eta() and record()
        d.db, d.lock = agentd.open_db(":memory:"), threading.Lock()
        self.addCleanup(d.db.close)
        return d

    def runs(self, d, repo, kind, *minutes, size=None):
        d.db.executemany("insert into runs(repo, kind, seconds, ended, size) values(?, ?, ?, '', ?)",
                         [(repo, kind, 60 * m, size) for m in minutes])

    def test_needs_three_runs(self):
        d = self.daemon()
        self.runs(d, "o/r", "new", 10, 20)
        self.assertEqual(d.history("o/r", "new"), [])

    def test_the_repos_runs(self):
        d = self.daemon()
        self.runs(d, "o/r", "new", 10, 30, 20, 90)
        self.runs(d, "o/other", "new", 1, 1, 1)
        self.runs(d, "o/r", "resume", 2, 2, 2)
        self.assertEqual(sorted(d.history("o/r", "new")), [600, 1200, 1800, 5400])
        self.assertEqual(d.history("o/r", "resume"), [120] * 3)

    def test_falls_back_to_all_repos(self):
        d = self.daemon()
        self.runs(d, "o/r", "new", 50)
        self.runs(d, "o/other", "new", 10, 10)
        self.assertEqual(sorted(d.history("o/r", "new")), [600, 600, 3000])

    def test_the_cards_size_first(self):
        d = self.daemon()
        self.runs(d, "o/r", "new", 5, 5, 5, size="S")
        self.runs(d, "o/r", "new", 60, 60, size="L")
        self.assertEqual(d.history("o/r", "new", "S"), [300] * 3)
        self.assertEqual(sorted(d.history("o/r", "new", "L")), [300] * 3 + [3600] * 2)  # too few L runs yet

    def test_record(self):
        d = self.daemon()
        p = agentd.Progress("claude")
        p.started -= timedelta(minutes=7)
        p.steps = 14
        for _ in range(3):
            d.record("o/r", "new", p, "M")
        self.assertEqual([round(s) for s in d.history("o/r", "new", "M")], [420] * 3)
        self.assertEqual(round(d.step_rate("o/r", "claude")), 30)
        self.assertIsNone(d.step_rate("o/r", "codex"))

    def test_estimate_reaches_the_running_job(self):
        d = self.daemon()
        d.progress = {"o/r#1": agentd.Progress("claude", rate=60)}
        c = agentd.Coord(lambda: {})
        self.addCleanup(c.close)
        c.on_estimate = d.estimated
        task = {"key": "o/r#1", "repo": "o/r", "worktree": None, "base": "main"}
        self.assertIsNotNone(c.estimate(task, {"remaining_steps": 10})["eta"])
        self.assertEqual(d.progress["o/r#1"].estimate, (0, 10))
        for bad in (0, 1001, 2.5, True, "3"):
            with self.assertRaises(ValueError):
                c.estimate(task, {"remaining_steps": bad})
        with self.assertRaises(ValueError):
            c.estimate({**task, "key": "o/r#2"}, {"remaining_steps": 3})


class Board(unittest.TestCase):
    def test_no_field_no_writes(self):
        b = agentd.Board.__new__(agentd.Board)
        b.progress_id = None
        b.set_progress("item", "text")  # would run `gh` otherwise


if __name__ == "__main__":
    unittest.main()
