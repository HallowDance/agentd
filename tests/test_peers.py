"""Tests for peers, claims and notes on the coordination channel.

Run with `python3 -m unittest discover -s tests`."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


COORDS = []


def coord(ttl=30, retention=7):
    c = agentd.Coord(lambda: {"peers_ttl_seconds": ttl, "notes_retention_days": retention})
    c.clock = Clock()
    COORDS.append(c)
    return c


def tearDownModule():
    for c in COORDS:
        c.close()


def add_task(c, n, repo="o/r", phase="running", worktree=None, **kw):
    key = f"{repo}#{n}"
    cols = {"key": key, "repo": repo, "number": n, "title": f"issue {n}", "branch": f"agent/{n}-x",
            "worktree": worktree or f"/wt/{n}", "base": "main", "phase": phase, **kw}
    c.db.execute(f"insert into tasks({', '.join(cols)}) values({', '.join('?' * len(cols))})", list(cols.values()))
    c.db.commit()
    return {"key": key, "repo": repo, "worktree": cols["worktree"], "base": "main"}


def call(c, task, method, **params):
    token = c.mint(task)
    resp = c.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": {"protocol": 1, "token": token, **params}})
    c.revoke(token)
    return resp


def ok(c, task, method, **params):
    resp = call(c, task, method, **params)
    if "error" in resp:
        raise AssertionError(resp["error"])
    return resp["result"]


class GlobTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(agentd.norm_glob("./src//x/"), "src/x/*")
        self.assertEqual(agentd.norm_glob("/src/**/a.py"), "src/*a.py")
        self.assertEqual(agentd.norm_glob("/wt/1/src/a.py", "/wt/1"), "src/a.py")
        self.assertEqual(agentd.norm_glob("."), "*")
        self.assertRaises(ValueError, agentd.norm_glob, "  ")

    def test_overlap(self):
        self.assertTrue(agentd.overlap("src/x/*", "src/x/a.py"))
        self.assertTrue(agentd.overlap("src/*", "src/x/*"))
        self.assertFalse(agentd.overlap("src/x/*", "src/y/*"))
        self.assertFalse(agentd.overlap("src/x/*", "docs/x.md"))


class ClaimTest(unittest.TestCase):
    def setUp(self):
        self.c = coord()
        self.a, self.b = add_task(self.c, 1), add_task(self.c, 2)

    def test_overlap_is_returned(self):
        ok(self.c, self.a, "claim", paths=["src/x/*"], reason="refactor x")
        r = ok(self.c, self.b, "claim", paths=["src/x/a.py"], reason="fix a")
        self.assertEqual(r["claimed"], ["src/x/a.py"])
        self.assertEqual([(o["key"], o["glob"], o["reason"], o["title"]) for o in r["overlaps"]],
                         [("o/r#1", "src/x/*", "refactor x", "issue 1")])

    def test_no_overlap_is_not_returned(self):
        ok(self.c, self.a, "claim", paths=["src/x/*"], reason="refactor x")
        self.assertEqual(ok(self.c, self.b, "claim", paths=["src/y/*", "docs/*"], reason="y")["overlaps"], [])

    def test_own_and_other_repo_claims_are_not_overlaps(self):
        other = add_task(self.c, 3, repo="o/other")
        ok(self.c, other, "claim", paths=["src/x/*"], reason="elsewhere")
        ok(self.c, self.a, "claim", paths=["src/x/*"], reason="mine")
        self.assertEqual(ok(self.c, self.a, "claim", paths=["src/x/a.py"], reason="mine")["overlaps"], [])

    def test_claims_expire(self):
        ok(self.c, self.a, "claim", paths=["src/x/*"], reason="x", ttl_minutes=5)
        self.c.clock.t += 4 * 60
        self.assertEqual(len(ok(self.c, self.b, "claim", paths=["src/x/a.py"], reason="a")["overlaps"]), 1)
        self.c.clock.t += 2 * 60
        self.assertEqual(ok(self.c, self.b, "claim", paths=["src/x/a.py"], reason="a")["overlaps"], [])
        self.c.prune()
        self.assertEqual(self.c.q("select count(*) n from claims where key = 'o/r#1'")[0]["n"], 0)

    def test_claiming_again_renews(self):
        ok(self.c, self.a, "claim", paths=["src/x/*"], reason="x", ttl_minutes=5)
        self.c.clock.t += 4 * 60
        ok(self.c, self.a, "claim", paths=["src/x/*"], reason="x", ttl_minutes=5)
        self.c.clock.t += 4 * 60
        self.assertEqual(len(ok(self.c, self.b, "claim", paths=["src/x/a.py"], reason="a")["overlaps"]), 1)
        self.assertEqual(self.c.q("select count(*) n from claims where key = 'o/r#1'")[0]["n"], 1)

    def test_release(self):
        ok(self.c, self.a, "claim", paths=["src/x/*", "src/y/*"], reason="x")
        self.assertEqual(ok(self.c, self.a, "release", paths=["src/x/"])["released"], 1)
        self.assertEqual(ok(self.c, self.b, "claim", paths=["src/x/a.py"], reason="a")["overlaps"], [])
        self.assertEqual(ok(self.c, self.a, "release")["released"], 1)

    def test_dropped_when_the_task_parks(self):
        ok(self.c, self.a, "claim", paths=["src/x/*"], reason="x")
        d = agentd.Daemon.__new__(agentd.Daemon)  # just enough of a daemon for park()
        d.coord, d.comment, d.notify = self.c, lambda *a: None, lambda *a: None
        d.board = type("B", (), {"set_status": lambda *a: None})()
        d.put = lambda key, **kw: None
        d.park({**self.a, "number": 1, "item_id": "I"}, "questions")
        self.assertEqual(ok(self.c, self.b, "claim", paths=["src/x/a.py"], reason="a")["overlaps"], [])

    def test_bad_arguments(self):
        self.assertIn("error", call(self.c, self.a, "claim", paths=[], reason="x"))
        self.assertIn("error", call(self.c, self.a, "claim", paths=["a"], reason=""))
        self.assertIn("error", call(self.c, self.a, "claim", paths=["a"], reason="x", ttl_minutes=-1))


class NotesTest(unittest.TestCase):
    def setUp(self):
        self.c = coord()
        self.a, self.b = add_task(self.c, 1), add_task(self.c, 2)

    def post(self, task, n, **kw):
        ids = []
        for i in range(n):
            ids.append(ok(self.c, task, "note", text=f"note {i}", **kw)["id"])
            self.c.clock.t += 1
        return ids

    def test_cursor_paging(self):
        ids = self.post(self.a, 25)
        first = ok(self.c, self.b, "notes")
        self.assertEqual([n["id"] for n in first["notes"]], ids[:20][::-1])  # newest first
        self.assertTrue(first["more"])
        second = ok(self.c, self.b, "notes", since_id=first["cursor"])
        self.assertEqual([n["id"] for n in second["notes"]], ids[20:][::-1])
        self.assertFalse(second["more"])
        third = ok(self.c, self.b, "notes", since_id=second["cursor"])
        self.assertEqual((third["notes"], third["cursor"]), ([], second["cursor"]))
        new = self.post(self.a, 1)
        self.assertEqual([n["id"] for n in ok(self.c, self.b, "notes", since_id=second["cursor"])["notes"]], new)

    def test_paths_filter(self):
        x = ok(self.c, self.a, "note", text="renaming stage -> step", paths=["content/quests/*.json"])["id"]
        ok(self.c, self.a, "note", text="docs only", paths=["docs/*"])
        everyone = ok(self.c, self.a, "note", text="repo-wide: tests are slow today")["id"]
        got = ok(self.c, self.b, "notes", paths=["content/quests/a.json"])
        self.assertEqual([n["id"] for n in got["notes"]], [everyone, x])
        self.assertEqual(got["notes"][1]["paths"], ["content/quests/*.json"])

    def test_rate_limit(self):
        self.post(self.a, 30)
        resp = call(self.c, self.a, "note", text="one too many")
        self.assertIn("rate limit", resp["error"]["message"])
        ok(self.c, self.b, "note", text="another task is not limited")
        self.c.clock.t += 3600
        ok(self.c, self.a, "note", text="an hour later")

    def test_length_limit(self):
        ok(self.c, self.a, "note", text="x" * 1000)
        self.assertIn("1000", call(self.c, self.a, "note", text="x" * 1001)["error"]["message"])

    def test_notes_are_per_repo(self):
        other = add_task(self.c, 3, repo="o/other")
        ok(self.c, other, "note", text="elsewhere")
        self.assertEqual(ok(self.c, self.a, "notes")["notes"], [])

    def test_prune(self):
        self.post(self.a, 1)
        self.c.clock.t += 8 * 86400
        kept = self.post(self.b, 1)
        self.c.prune()
        self.assertEqual([n["id"] for n in ok(self.c, self.b, "notes")["notes"]], kept)
        done = (agentd.utcnow() - timedelta(days=2)).isoformat()
        self.c.db.execute("update tasks set phase = 'done', done_at = ? where key = 'o/r#2'", (done,))
        self.c.prune()
        self.assertEqual(ok(self.c, self.a, "notes")["notes"], [])


class PeersTest(unittest.TestCase):
    def setUp(self):
        self.c = coord(ttl=30)
        self.files = {}
        self.reads = []

        def changed(worktree, base):
            self.reads.append(worktree)
            return self.files.get(worktree, [])

        self.c.changed_files = changed

    def test_lists_active_peers_on_the_repo(self):
        me = add_task(self.c, 1)
        add_task(self.c, 2, phase="review")
        add_task(self.c, 3, phase="done")
        add_task(self.c, 4, phase="epic")
        add_task(self.c, 5, repo="o/other")
        self.files["/wt/2"] = ["src/a.py"]
        got = ok(self.c, me, "peers")
        self.assertEqual(got["peers"], [{"key": "o/r#2", "title": "issue 2", "branch": "agent/2-x", "phase": "review",
                                         "claims": [], "files": ["src/a.py"], "file_count": 1}])
        self.assertFalse(got["truncated"])

    def test_filter_by_files_and_claims(self):
        me, by_file, by_claim = add_task(self.c, 1), add_task(self.c, 2), add_task(self.c, 3)
        add_task(self.c, 4)
        self.files["/wt/2"] = ["lib/z.py", "src/x/a.py"]
        self.files["/wt/4"] = ["docs/readme.md"]
        ok(self.c, by_claim, "claim", paths=["src/x/*"], reason="x")
        got = ok(self.c, me, "peers", paths=["src/x/a.py"])
        self.assertEqual([p["key"] for p in got["peers"]], ["o/r#2", "o/r#3"])
        self.assertEqual(got["peers"][0]["files"], ["src/x/a.py", "lib/z.py"])  # the matching ones first
        self.assertEqual([c["glob"] for c in got["peers"][1]["claims"]], ["src/x/*"])

    def test_caps(self):
        me = add_task(self.c, 1)
        for n in range(2, 30):
            add_task(self.c, n)
        self.files["/wt/2"] = [f"f{i:03}" for i in range(80)]
        got = ok(self.c, me, "peers")
        self.assertEqual(len(got["peers"]), 20)
        self.assertTrue(got["truncated"])
        first = next(p for p in got["peers"] if p["key"] == "o/r#2")
        self.assertEqual((len(first["files"]), first["file_count"]), (50, 80))

    def test_files_truncated_alone_sets_the_flag(self):
        me = add_task(self.c, 1)
        add_task(self.c, 2)
        self.files["/wt/2"] = [f"f{i:03}" for i in range(51)]
        self.assertTrue(ok(self.c, me, "peers")["truncated"])

    def test_cache_hits_inside_ttl(self):
        me = add_task(self.c, 1)
        add_task(self.c, 2)
        self.files["/wt/2"] = ["a.py"]
        for _ in range(5):
            ok(self.c, me, "peers")
        self.assertEqual(self.reads, ["/wt/2"])
        self.files["/wt/2"] = ["a.py", "b.py"]
        self.c.clock.t += 29
        self.assertEqual(ok(self.c, me, "peers")["peers"][0]["files"], ["a.py"])
        self.c.clock.t += 2
        self.assertEqual(ok(self.c, me, "peers")["peers"][0]["files"], ["a.py", "b.py"])
        self.assertEqual(len(self.reads), 2)

    def test_refresh_after_a_turn_updates_the_cache(self):
        me, peer = add_task(self.c, 1), add_task(self.c, 2)
        ok(self.c, me, "peers")
        self.files["/wt/2"] = ["new.py"]
        self.c.refresh_files(peer)  # what the daemon does when a turn ends
        self.assertEqual(ok(self.c, me, "peers")["peers"][0]["files"], ["new.py"])

    def test_summary(self):
        me = add_task(self.c, 1)
        self.assertEqual(self.c.summary(me), "")
        add_task(self.c, 2)
        s = self.c.summary(me)
        self.assertTrue(s.startswith('1 other agent is working on this repo: o/r#2 "issue 2" (running).'), s)
        self.assertIn("`peers`", s)


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class TwoTaskSmokeTest(unittest.TestCase):
    """Two worktrees of a scratch clone, talking to a real socket through `agentd mcp`."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="agentd-peers-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        origin, clone = tmp / "origin", tmp / "clone"
        git("init", "-q", "-b", "main", str(origin), cwd=tmp)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            git("config", k, v, cwd=origin)
        (origin / "src" / "x").mkdir(parents=True)
        (origin / "src" / "x" / "a.py").write_text("a = 1\n")
        git("add", ".", cwd=origin)
        git("commit", "-q", "-m", "one", cwd=origin)
        git("clone", "-q", str(origin), str(clone), cwd=tmp)
        self.c = agentd.Coord(lambda: {})
        self.c.serve(tmp / "agentd.sock")
        self.addCleanup(self.c.close)
        self.sock, self.tasks = str(tmp / "agentd.sock"), {}
        for n in (1, 2):
            wt = tmp / f"wt{n}"
            git("worktree", "add", "-q", "-b", f"agent/{n}", str(wt), "origin/main", cwd=clone)
            self.tasks[n] = add_task(self.c, n, worktree=str(wt))
        (tmp / "wt1" / "src" / "x" / "a.py").write_text("a = 2\n")  # A edits without committing

    def tool(self, n, name, **arguments):
        token = self.c.mint(self.tasks[n])
        self.addCleanup(self.c.revoke, token)
        env = {**os.environ, "AGENTD_TOKEN": token, "AGENTD_SOCKET": self.sock}
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        r = subprocess.run([sys.executable, str(ROOT / "agentd.py"), "mcp"], env=env, capture_output=True,
                           text=True, input=json.dumps(msg) + "\n", timeout=30)
        result = json.loads(r.stdout)["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def test_b_sees_a(self):
        self.tool(1, "claim", paths=["src/x/*"], reason="refactoring x")
        peers = self.tool(2, "peers", paths=["src/x/a.py"])["peers"]
        self.assertEqual([p["key"] for p in peers], ["o/r#1"])
        self.assertEqual(peers[0]["claims"][0]["glob"], "src/x/*")
        self.assertEqual(peers[0]["files"], ["src/x/a.py"])
        self.assertEqual(self.tool(2, "peers", paths=["docs/*"])["peers"], [])
        self.tool(1, "note", text="renaming a -> b in src/x/a.py", paths=["src/x/a.py"])
        self.assertEqual([n["key"] for n in self.tool(2, "notes", paths=["src/x/*"])["notes"]], ["o/r#1"])


if __name__ == "__main__":
    unittest.main()
