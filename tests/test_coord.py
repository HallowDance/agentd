"""Tests for the coordination channel: the fetch lock, run tokens and the `agentd mcp` shim.

Run with `python3 -m unittest discover -s tests`."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402


COORDS = []


def coord(window=20):
    COORDS.append(agentd.Coord(lambda: {"fetch_coalesce_seconds": window}))
    return COORDS[-1]


def tearDownModule():
    for c in COORDS:
        c.close()


class FakeGit:
    """Stands in for `agentd.sh`: records fetches and how many ran at once per git dir."""

    def __init__(self, delay=0.0, barrier=None, gate=None):
        self.delay, self.barrier, self.gate = delay, barrier, gate
        self.lock = threading.Lock()
        self.fetches, self.active, self.peak = [], {}, {}

    def __call__(self, args, cwd=None, check=True):
        if args[1:3] == ["rev-parse", "--path-format=absolute"]:
            return f"{cwd}/.git\n"
        if "rev-parse" in args:
            return "abc123\n"
        git_dir, base = args[2], args[-1]
        with self.lock:
            self.fetches.append((git_dir, base))
            self.active[git_dir] = self.active.get(git_dir, 0) + 1
            self.peak[git_dir] = max(self.peak.get(git_dir, 0), self.active[git_dir])
        try:
            if self.barrier:
                self.barrier.wait()
            if self.gate:
                self.gate.wait(5)
            time.sleep(self.delay)
        finally:
            with self.lock:
                self.active[git_dir] -= 1
        return ""


def run_all(*calls):
    threads = [threading.Thread(target=f, args=a) for f, *a in calls]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)


class FetchTest(unittest.TestCase):
    def test_serialized_per_common_dir(self):
        git, c = FakeGit(delay=0.1), coord()
        with mock.patch.object(agentd, "sh", git):
            run_all((c.fetch, "/r/.git", "main"), (c.fetch, "/r/.git", "dev"), (c.fetch, "/r/.git", "rel"))
        self.assertEqual(len(git.fetches), 3)
        self.assertEqual(git.peak["/r/.git"], 1)

    def test_parallel_across_repos(self):
        # Both fetches must be inside `sh` at once to pass the barrier; serialized, it would break.
        git, c = FakeGit(barrier=threading.Barrier(2, timeout=5)), coord()
        errors = []

        def fetch(d):
            try:
                c.fetch(d, "main")
            except Exception as e:
                errors.append(e)

        with mock.patch.object(agentd, "sh", git):
            run_all((fetch, "/a/.git"), (fetch, "/b/.git"))
        self.assertEqual(errors, [])
        self.assertEqual(len(git.fetches), 2)

    def test_coalesced_inside_window(self):
        git, c = FakeGit(), coord(window=20)
        with mock.patch.object(agentd, "sh", git):
            c.fetch("/r/.git", "main")
            c.fetch("/r/.git", "main")
        self.assertEqual(len(git.fetches), 1)

    def test_fetches_again_after_window(self):
        git, c = FakeGit(), coord(window=0)
        with mock.patch.object(agentd, "sh", git):
            c.fetch("/r/.git", "main")
            c.fetch("/r/.git", "main")
        self.assertEqual(len(git.fetches), 2)

    def test_waiters_share_the_running_fetch(self):
        gate = threading.Event()
        git, c = FakeGit(gate=gate), coord(window=0)  # no window: only single-flight can merge them
        with mock.patch.object(agentd, "sh", git):
            first = threading.Thread(target=c.fetch, args=("/r/.git", "main"))
            first.start()
            while not git.fetches:
                time.sleep(0.01)
            waiters = [threading.Thread(target=c.fetch, args=("/r/.git", "main")) for _ in range(3)]
            for th in waiters:
                th.start()
            time.sleep(0.1)
            gate.set()
            for th in [first, *waiters]:
                th.join(5)
        self.assertEqual(len(git.fetches), 1)

    def test_failure_is_shared_with_waiters_but_not_cached(self):
        gate, calls = threading.Event(), []

        def failing(args, cwd=None, check=True):
            calls.append(args)
            gate.wait(5)
            raise RuntimeError("git fetch failed: cannot lock ref")

        c, errors = coord(), []

        def fetch():
            try:
                c.fetch("/r/.git", "main")
            except RuntimeError as e:
                errors.append(str(e))

        with mock.patch.object(agentd, "sh", failing):
            first = threading.Thread(target=fetch)
            first.start()
            while not calls:
                time.sleep(0.01)
            second = threading.Thread(target=fetch)
            second.start()
            time.sleep(0.1)
            gate.set()
            first.join(5)
            second.join(5)
            self.assertEqual((len(calls), len(errors)), (1, 2))
            self.assertRaises(RuntimeError, c.fetch, "/r/.git", "main")  # a later caller retries
        self.assertEqual(len(calls), 2)


TASK = {"key": "o/r#1", "repo": "o/r", "worktree": "/wt", "base": "main"}


def req(method="fetch_base", **params):
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": {"protocol": 1, **params}}


class RpcTest(unittest.TestCase):
    def setUp(self):
        self.git, self.c = FakeGit(), coord()
        patcher = mock.patch.object(agentd, "sh", self.git)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_valid_token(self):
        token = self.c.mint(TASK)
        resp = self.c.handle(req(token=token))
        self.assertEqual(resp, {"jsonrpc": "2.0", "id": 7, "result": {"ref": "origin/main", "commit": "abc123"}})
        self.assertEqual(self.git.fetches, [("/wt/.git", "main")])

    def test_unknown_token(self):
        self.c.mint(TASK)
        resp = self.c.handle(req(token="nope"))
        self.assertEqual(resp["error"]["code"], agentd.Coord.UNKNOWN_TOKEN)
        self.assertEqual(self.git.fetches, [])

    def test_expired_token(self):
        token = self.c.mint(TASK)
        self.c.revoke(token)
        self.assertEqual(self.c.handle(req(token=token))["error"]["code"], agentd.Coord.UNKNOWN_TOKEN)

    def test_unknown_method_and_protocol(self):
        token = self.c.mint(TASK)
        self.assertEqual(self.c.handle(req("lock", token=token))["error"]["code"], -32601)
        bad = req(token=token)
        bad["params"]["protocol"] = 2
        self.assertEqual(self.c.handle(bad)["error"]["code"], agentd.Coord.UNSUPPORTED_PROTOCOL)

    def test_notification_gets_no_answer(self):
        r = req(token="x")
        del r["id"]
        self.assertIsNone(self.c.handle(r))


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class ShimTest(unittest.TestCase):
    """`agentd mcp` as a subprocess against a daemon socket and a real clone with a local origin."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="agentd-test-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        origin, clone = tmp / "origin", tmp / "clone"
        git("init", "-q", "-b", "main", str(origin), cwd=tmp)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            git("config", k, v, cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "one", cwd=origin)
        git("clone", "-q", str(origin), str(clone), cwd=tmp)
        git("commit", "-q", "--allow-empty", "-m", "two", cwd=origin)
        self.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=origin, capture_output=True,
                                   text=True).stdout.strip()
        self.c = coord()
        self.c.serve(tmp / "agentd.sock")
        self.addCleanup(self.c.close)
        self.token = self.c.mint({"key": "o/r#1", "repo": "o/r", "worktree": str(clone), "base": "main"})
        self.sock, self.clone = str(tmp / "agentd.sock"), clone

    def shim(self, messages, token=None, sock=None):
        env = {**os.environ, "AGENTD_TOKEN": token or self.token, "AGENTD_SOCKET": sock or self.sock}
        r = subprocess.run([sys.executable, str(ROOT / "agentd.py"), "mcp"], env=env, capture_output=True, text=True,
                           input="".join(json.dumps(m) + "\n" for m in messages), timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return {m["id"]: m for m in map(json.loads, r.stdout.splitlines())}

    def test_round_trip(self):
        out = self.shim([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fetch_base", "arguments": {}}},
        ])
        self.assertEqual(sorted(out), [1, 2, 3])
        self.assertEqual(out[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", out[1]["result"]["capabilities"])
        self.assertEqual([t["name"] for t in out[2]["result"]["tools"]],
                         ["fetch_base", "peers", "claim", "release", "note", "notes", "estimate"])
        call = out[3]["result"]
        self.assertFalse(call["isError"], call)
        self.assertEqual(json.loads(call["content"][0]["text"]), {"ref": "origin/main", "commit": self.head})
        fetched = subprocess.run(["git", "rev-parse", "origin/main"], cwd=self.clone, capture_output=True,
                                 text=True).stdout.strip()
        self.assertEqual(fetched, self.head)

    def test_bad_token_is_an_error_result(self):
        out = self.shim([{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "fetch_base", "arguments": {}}}], token="stale")
        self.assertTrue(out[1]["result"]["isError"])
        self.assertIn("token", out[1]["result"]["content"][0]["text"])

    def test_daemon_unreachable_is_an_error_result(self):
        out = self.shim([{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "fetch_base", "arguments": {}}}], sock=self.sock + ".missing")
        self.assertTrue(out[1]["result"]["isError"])
        self.assertIn("unreachable", out[1]["result"]["content"][0]["text"])

    def test_socket_is_private(self):
        self.assertEqual(os.stat(self.sock).st_mode & 0o777, 0o600)

    def test_second_daemon_refuses_a_live_socket(self):
        self.assertRaises(SystemExit, coord().serve, self.sock)


if __name__ == "__main__":
    unittest.main()
