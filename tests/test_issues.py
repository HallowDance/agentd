"""Tests for create_issue: the schema built from the board's fields, validation, and the calls that create a card.

Run with `python3 -m unittest discover -s tests`."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import agentd  # noqa: E402

FIELDS = [
    {"id": "S", "name": "Status", "dataType": "SINGLE_SELECT",
     "options": [{"id": f"s{i}", "name": n, "description": ""} for i, n in enumerate(agentd.STATUSES)]},
    {"id": "P", "name": "Priority", "dataType": "SINGLE_SELECT",
     "options": [{"id": "p0", "name": "P0", "description": "drop everything"}, {"id": "p1", "name": "P1"}]},
    {"id": "Z", "name": "Size", "dataType": "SINGLE_SELECT",
     "options": [{"id": "zs", "name": "S"}, {"id": "zl", "name": "L"}]},
    {"id": "M", "name": "Model", "dataType": "SINGLE_SELECT",
     "options": [{"id": "ms", "name": "Sonnet"}, {"id": "mo", "name": "Opus"}]},
    {"id": "E", "name": "Estimate", "dataType": "NUMBER"},
    {"id": "T", "name": "Target date", "dataType": "DATE"},
    {"id": "G", "name": "Progress", "dataType": "TEXT"},
    {"id": "N", "name": "Notes", "dataType": "TEXT"},
    {"id": "R", "name": "Repository", "dataType": "REPOSITORY"},
    {"id": "Ti", "name": "Title", "dataType": "TITLE"},
]


class Gh:
    """Stands in for `gh`: records every command and answers the few whose output create_issue reads."""

    def __init__(self, fields=FIELDS):
        self.calls, self.fields = [], fields

    def sh(self, args, cwd=None, check=True, input=None):
        self.calls.append(args)
        if args[:3] == ["gh", "issue", "create"]:
            return "https://github.com/o/r/issues/7\n"
        if args[:2] == ["gh", "api"] and any("addProjectV2ItemById" in a for a in args):
            return json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": "ITEM"}}}})
        if args[:2] == ["gh", "api"] and any("fields(first" in a for a in args):
            return json.dumps({"data": {"user": {"projectV2": {"fields": {"nodes": self.fields}}}}})
        if args[:2] == ["gh", "api"] and any("projectItems" in a for a in args):
            n = next(a for a in args if a.startswith("number="))[7:]
            items = [{"id": "OLD", "project": {"id": "PROJ"}}] if n == "5" else [{"id": "X", "project": {"id": "other"}}]
            issue = {"id": f"NODE-{n}", "projectItems": {"nodes": items}} if n != "404" else None
            return json.dumps({"data": {"repository": {"issue": issue}}})
        if args[:3] == ["gh", "issue", "view"]:
            return json.dumps({"id": f"NODE-{args[3]}"})
        return ""

    def edits(self):
        return {a[a.index("--field-id") + 1]: a[a.index("--field-id") + 2:] for a in self.calls
                if a[:3] == ["gh", "project", "item-edit"]}


def board(gh):
    b = agentd.Board.__new__(agentd.Board)
    b.owner, b.number, b.progress, b.project_id = "o", "1", "Progress", "PROJ"
    with mock.patch.object(agentd, "sh", gh.sh):
        b.load_fields()
    return b


GOOD = {"repo": "o/r", "title": "Add export", "body": "Do it.", "priority": "P1", "size": "S", "model": "Opus"}


class Schema(unittest.TestCase):
    def test_fields_become_arguments(self):
        s = board(Gh()).issue_schema()
        self.assertEqual(s["required"], ["repo", "title", "body", "priority", "size", "model"])
        p = s["properties"]
        self.assertEqual(p["priority"]["enum"], ["P0", "P1"])
        self.assertIn("P0: drop everything", p["priority"]["description"])
        self.assertEqual(p["estimate"]["type"], "number")
        self.assertIn("pattern", p["target_date"])
        self.assertIn("notes", p)
        for gone in ("status", "progress", "repository", "title_"):  # not settable, or ours
            self.assertNotIn(gone, p)

    def test_task_repo_is_the_default(self):
        s = board(Gh()).issue_schema("o/r")
        self.assertNotIn("repo", s["required"])
        self.assertIn("default o/r", s["properties"]["repo"]["description"])

    def test_field_help(self):
        s = board(Gh()).issue_schema(help={"Size": "S is under an hour."})
        self.assertIn("S is under an hour.", s["properties"]["size"]["description"])

    def test_progress_field_and_status(self):
        b = board(Gh())
        self.assertEqual(b.progress_id, "G")
        self.assertEqual(b.options["Ready"], "s1")

    def test_missing_status_options(self):
        with self.assertRaises(SystemExit):
            board(Gh([f for f in FIELDS if f["name"] != "Status"]))


class Check(unittest.TestCase):
    def setUp(self):
        self.b = board(Gh())

    def bad(self, args, *expected):
        with self.assertRaises(ValueError) as e:
            self.b.check_issue(args)
        for x in expected:
            self.assertIn(x, str(e.exception))

    def test_must_pick_every_single_select(self):
        self.bad({k: v for k, v in GOOD.items() if k != "size"}, "`size` is required: one of ['S', 'L']")

    def test_bad_values(self):
        self.bad({**GOOD, "priority": "P9", "estimate": "3", "target_date": "next week", "bogus": 1},
                 "`priority` must be one of", "`estimate` must be a number", "`target_date` must be a date",
                 "unknown argument 'bogus'")
        self.bad({**GOOD, "repo": "nope"}, "`repo` must be owner/name")
        self.bad({**GOOD, "parent": "epic"}, "`parent` must be")

    def test_good(self):
        repo, title, body, labels, parent, values = self.b.check_issue(
            {**GOOD, "priority": "p1", "estimate": 3, "parent": "#12", "labels": ["ui"]})
        self.assertEqual((repo, title, parent, labels), ("o/r", "Add export", ("o/r", 12), ["ui"]))
        self.assertEqual(values, {"Priority": "P1", "Size": "S", "Model": "Opus", "Estimate": 3})


class Create(unittest.TestCase):
    def test_creates_the_card_with_its_fields(self):
        gh = Gh()
        b = board(gh)
        gh.calls.clear()
        with mock.patch.object(agentd, "sh", gh.sh):
            out = b.create_issue({**GOOD, "estimate": 2, "target_date": "2027-01-15", "parent": "o/epics#3",
                                  "labels": ["ui"]})
        create = gh.calls[0]
        self.assertEqual(create[:5], ["gh", "issue", "create", "-R", "o/r"])
        self.assertIn("--label", create)
        self.assertEqual(gh.edits(), {"S": ["--single-select-option-id", "s0"],  # Backlog
                                      "P": ["--single-select-option-id", "p1"],
                                      "Z": ["--single-select-option-id", "zs"],
                                      "M": ["--single-select-option-id", "mo"],
                                      "E": ["--number", "2"], "T": ["--date", "2027-01-15"]})
        sub = next(a for a in gh.calls if any("addSubIssue" in x for x in a))
        self.assertIn("p=NODE-3", sub)
        self.assertIn("c=NODE-7", sub)
        self.assertEqual(out["url"], "https://github.com/o/r/issues/7")
        self.assertEqual(out["fields"]["Parent issue"], "o/epics#3")
        self.assertEqual(out["warnings"], [])

    def test_invalid_creates_nothing(self):
        gh = Gh()
        b = board(gh)
        gh.calls.clear()
        with mock.patch.object(agentd, "sh", gh.sh), self.assertRaises(ValueError):
            b.create_issue({**GOOD, "model": "Haiku"})
        self.assertEqual(gh.calls, [])

    def test_a_failed_field_is_a_warning(self):
        gh = Gh()
        b = board(gh)

        def sh(args, **kw):
            if args[:3] == ["gh", "project", "item-edit"] and "Z" in args:
                raise RuntimeError("boom")
            return gh.sh(args, **kw)
        with mock.patch.object(agentd, "sh", sh):
            out = b.create_issue(GOOD)
        self.assertNotIn("Size", out["fields"])
        self.assertEqual(out["warnings"], ["Size not set: boom"])


class Update(unittest.TestCase):
    def setUp(self):
        self.gh = Gh()
        self.b = board(self.gh)
        self.gh.calls.clear()

    def update(self, **args):
        with mock.patch.object(agentd, "sh", self.gh.sh):
            return self.b.update_card(args)

    def test_card_on_the_board(self):
        out = self.update(issue="https://github.com/o/r/issues/5", size="L", model="sonnet", parent="#3")
        self.assertEqual(self.gh.edits(), {"Z": ["--single-select-option-id", "zl"],
                                           "M": ["--single-select-option-id", "ms"]})
        self.assertNotIn("S", self.gh.edits())  # Status untouched
        self.assertTrue(all(a[a.index("--id") + 1] == "OLD" for a in self.gh.calls if "item-edit" in a))
        self.assertEqual(out["fields"], {"Size": "L", "Model": "Sonnet", "Parent issue": "o/r#3"})

    def test_issue_not_on_the_board_goes_to_backlog(self):
        out = self.update(issue="o/r#6", priority="P0")
        self.assertEqual(out["fields"], {"Status": "Backlog", "Priority": "P0"})
        self.assertEqual(self.gh.edits()["S"], ["--single-select-option-id", "s0"])

    def test_refused(self):
        for args, msg in (({"issue": "o/r#5"}, "nothing to set"), ({"issue": "nope", "size": "S"}, "`issue` must be"),
                          ({"issue": "o/r#5", "status": "Ready"}, "unknown argument 'status'"),
                          ({"size": "S"}, "`issue` is required")):
            with self.assertRaises(ValueError) as e:
                self.update(**args)
            self.assertIn(msg, str(e.exception))
        self.assertEqual(self.gh.calls, [])
        with self.assertRaises(ValueError):
            self.update(issue="o/r#404", size="S")


class Channel(unittest.TestCase):
    def setUp(self):
        self.gh = Gh()
        self.c = agentd.Coord(lambda: {})
        self.c.board = board(self.gh)
        self.addCleanup(self.c.close)

    def call(self, method, token="", **params):
        return self.c.handle({"jsonrpc": "2.0", "id": 1, "method": method,
                              "params": {"protocol": 1, "token": token, **params}})

    def test_without_a_token_only_the_card_tools(self):
        tools = self.call("tools")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["create_issue", "update_card"])
        self.assertIn("repo", tools[0]["inputSchema"]["required"])
        self.assertEqual(self.call("notes")["error"]["code"], agentd.Coord.UNKNOWN_TOKEN)
        self.assertEqual(self.call("tools", token="forged")["error"]["code"], agentd.Coord.UNKNOWN_TOKEN)

    def test_agents_get_every_tool_and_their_repo(self):
        token = self.c.mint({"key": "o/r#1", "repo": "o/r", "worktree": "/wt", "base": "main"})
        tools = {t["name"]: t for t in self.call("tools", token=token)["result"]["tools"]}
        self.assertIn("peers", tools)
        self.assertNotIn("update_card", tools)
        self.assertIn("owner's sessions", self.call("update_card", token=token, issue="o/r#5", size="S")["error"]["message"])
        self.assertNotIn("repo", tools["create_issue"]["inputSchema"]["required"])
        with mock.patch.object(agentd, "sh", self.gh.sh):
            out = self.call("create_issue", token=token, **{k: v for k, v in GOOD.items() if k != "repo"})
        self.assertEqual(out["result"]["repo"], "o/r")

    def test_rate_limit_counts_only_valid_calls(self):
        self.c.ISSUES_PER_HOUR = 2
        with mock.patch.object(agentd, "sh", self.gh.sh):
            self.assertIn("error", self.call("create_issue", **{**GOOD, "size": "XXL"}))
            self.assertIn("result", self.call("create_issue", **GOOD))
            self.assertIn("result", self.call("create_issue", **GOOD))
            self.assertIn("rate limit", self.call("create_issue", **GOOD)["error"]["message"])


class McpToolsList(unittest.TestCase):
    """`agentd mcp` asks the daemon for its tools, and falls back when the daemon is down."""

    def tools(self, env):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
        r = subprocess.run([sys.executable, str(ROOT / "agentd.py"), "mcp"], env={**os.environ, **env},
                           input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True,
                           timeout=30)
        return [t["name"] for t in json.loads(r.stdout.splitlines()[0])["result"]["tools"]]

    def test_from_the_daemon(self):
        c = agentd.Coord(lambda: {})
        c.board = board(Gh())
        self.addCleanup(c.close)
        path = Path(tempfile.mkdtemp()) / "s.sock"
        c.serve(path)
        self.assertEqual(self.tools({"AGENTD_SOCKET": str(path), "AGENTD_TOKEN": ""}), ["create_issue", "update_card"])

    def test_daemon_down(self):
        down = str(Path(tempfile.mkdtemp()) / "none.sock")
        self.assertEqual(self.tools({"AGENTD_SOCKET": down, "AGENTD_TOKEN": ""}), [])
        self.assertIn("peers", self.tools({"AGENTD_SOCKET": down, "AGENTD_TOKEN": "t"}))


if __name__ == "__main__":
    unittest.main()
