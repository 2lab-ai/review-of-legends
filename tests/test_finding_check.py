"""P0/P1 findings are checked against the repository before they are posted.

A production release (2026-12-23): 44 of 55 P1 findings were closed as wrong,
about two thirds of them because the answer was in code the diff did not show. These tests
pin what the check may do (lower or leave out a finding, with evidence that is
really in the reviewed commit) and what it may never do (lose a finding
because a run failed, or because a model made its evidence up).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import approver
from code_review_service import dashboard_execution as dx
from code_review_service import finding_check as fc
from code_review_service import llm_runner
from code_review_service import repo_tools
from code_review_service import service as svc
from tests import test_llm_runner as tlr
from tests.shipped_config import load_shipped_config
from tests.test_dashboard_integration import FakeStore
from tests.test_required_agents import _config, _write_config
from tests.test_required_status import _StatusClient

RUNNER = ROOT / "code_review_service" / "llm_runner.py"
FIREWALL = """def country_rules(rules):
    # Only country rules go in here; address rules are sent on their own.
    return [rule for rule in rules if rule.kind == "country"]


def save(mode, rules):
    payload = country_rules(rules)
    send(mode, payload)
"""


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True, capture_output=True, text=True, env=env,
    )
    return out.stdout.strip()


def make_repo(root: Path, files: dict) -> str:
    """A repository with ``files`` in one commit; its full id."""
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
    git(root, "add", "-A", "-f")
    git(root, "commit", "-q", "-m", "x")
    return git(root, "rev-parse", "HEAD")


class RepoToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("OUTSIDE", encoding="utf-8")
        self.root.mkdir()
        os.symlink(str(outside), str(self.root / "link.txt"))
        self.commit = make_repo(self.root, {
            "src/firewall.py": FIREWALL,
            "src/deep/Service.cs": "class Service { int Total(int a) { return a; } }\n",
            "config/.env": "TOKEN=country-secret\n",
            "logo.bin": b"\0\1\2country",
            "empty.py": "",
            "long.txt": "".join(f"row {n}\n" for n in range(1, 1001)),
        })
        self.tools = repo_tools.RepoTools(self.root, self.commit)

    def test_reads_a_range_with_line_numbers_and_says_how_long_the_file_is(self) -> None:
        text, failed = self.tools.call("read_file", {"path": "src/firewall.py", "start_line": 2, "end_line": 3})
        self.assertFalse(failed)
        self.assertEqual(text.splitlines()[0], "src/firewall.py, lines 2-3 of 8")
        self.assertIn('3\t    return [rule for rule in rules if rule.kind == "country"]', text)
        text, _ = self.tools.call("read_file", {"path": "long.txt"})
        self.assertIn(f"lines 1-{repo_tools.MAX_READ_LINES} of 1000", text)

    def test_reads_the_commit_and_neither_the_working_tree_nor_a_later_commit(self) -> None:
        (self.root / "src/firewall.py").write_text("changed later\n", encoding="utf-8")
        (self.root / "src/new.py").write_text("changed later\n", encoding="utf-8")
        for step in ("on disk", "in a later commit"):
            with self.subTest(step):
                tools = repo_tools.RepoTools(self.root, self.commit)
                self.assertIn("country_rules", tools.call("read_file", {"path": "src/firewall.py"})[0])
                self.assertEqual(tools.call("search", {"pattern": "changed later"}), ("no matches", False))
                self.assertEqual(tools.call("list_files", {"glob": "src/*.py"})[0], "src/firewall.py")
            git(self.root, "add", "-A")
            git(self.root, "commit", "-q", "--allow-empty", "-m", "later")

    def test_a_glob_finds_its_match_behind_any_number_of_others(self) -> None:
        run = self.tools._git
        self.tools._git = lambda args, limit=0: run(args, 300 if args[0] == "grep" else repo_tools.MAX_GIT_BYTES)
        text, failed = self.tools.call("search", {"pattern": "r", "glob": "src/deep/*.cs"})
        self.assertFalse(failed)
        self.assertIn("src/deep/Service.cs", text)

    def test_nothing_outside_the_repository_and_no_secret_path_is_read(self) -> None:
        for path in ("../outside.txt", "/etc/hosts", str(self.root / "src/firewall.py"), "", "src", "logo.bin", "nope.py"):
            _, failed = self.tools.call("read_file", {"path": path})
            self.assertTrue(failed, path)
        self.assertNotIn("OUTSIDE", self.tools.call("read_file", {"path": "link.txt"})[0])
        text, failed = self.tools.call("read_file", {"path": "config/.env"})
        self.assertTrue(failed)
        self.assertNotIn("country-secret", text)
        self.assertNotIn("country-secret", self.tools.call("search", {"pattern": "country"})[0])
        self.assertNotIn(".env", self.tools.call("list_files", {"glob": "**"})[0])

    def test_search_is_plain_text_unless_asked_and_takes_the_usual_classes(self) -> None:
        text, _ = self.tools.call("search", {"pattern": "country_rules(rules)"})
        self.assertEqual([line.split(": ")[0] for line in text.splitlines()], ["src/firewall.py:1", "src/firewall.py:7"])
        text, _ = self.tools.call("search", {"pattern": r"\bint\s+Total\(\w+ a\)", "regex": True, "glob": "src/**/*.cs"})
        self.assertTrue(text.startswith("src/deep/Service.cs:1: "), text)
        self.assertEqual(self.tools.call("search", {"pattern": "Total", "glob": "*.py"})[0], "no matches")
        self.assertTrue(self.tools.call("search", {"pattern": "(", "regex": True})[1])

    def test_what_a_model_sends_never_raises(self) -> None:
        for name, args in (("rm", {}), ("read_file", None), ("read_file", {"path": 3}), ("search", {"pattern": "a\nb"}),
                           ("search", {"pattern": "-O/tmp/x"}), ("list_files", {"glob": "*" * 40}), ("list_files", {}),
                           ("read_file", {"path": "long.txt", "start_line": float("inf")}),
                           ("read_file", {"path": "long.txt", "start_line": 5000}), ("search", {"pattern": "x", "glob": 7})):
            text, _ = self.tools.call(name, args)
            self.assertIsInstance(text, str)

    def test_a_conversation_has_a_reading_budget(self) -> None:
        tools = repo_tools.RepoTools(self.root, self.commit, max_total_chars=100)
        text, failed = tools.call("read_file", {"path": "long.txt"})
        self.assertFalse(failed)
        self.assertLessEqual(len(text), 100 + len("\n[cut]"))
        text, failed = tools.call("read_file", {"path": "long.txt"})
        self.assertTrue(failed)
        self.assertIn("answer now", text)
        tools.reset()
        self.assertFalse(tools.call("read_file", {"path": "long.txt"})[1])

    def test_what_git_could_not_give_in_full_is_an_error_and_not_an_answer(self) -> None:
        tools = repo_tools.RepoTools(self.root, self.commit)
        tools._git = lambda args, limit=10, run=tools._git: run(args, limit)
        self.assertEqual(tools.call("list_files", {"glob": "*.py"}), ("the repository could not be listed; use search", True))
        run = self.tools._git
        self.tools._git = lambda args, **more: (0, run(args, **more)[1], True)
        with mock.patch.object(repo_tools, "MAX_FILES", 0), mock.patch.object(self.tools, "_paths", ["a.sql"]):
            text, failed = self.tools.call("search", {"pattern": "country", "glob": "*.sql"})
        self.assertTrue(failed, "a cut search that shows nothing is not an empty one")
        self.assertIn("more specific", text)
        self.assertIn("src/firewall.py:1", self.tools.call("search", {"pattern": "country"})[0])
        self.tools._git = lambda args, **more: (128, b"", False) if args[:2] == ["cat-file", "blob"] else run(args, **more)
        self.assertEqual(self.tools.call("read_file", {"path": "long.txt"}), ("long.txt could not be read", True))

    def test_a_commit_must_be_a_full_id(self) -> None:
        for commit in ("HEAD", "--output=x", self.commit[:12], ""):
            with self.assertRaises(ValueError):
                repo_tools.RepoTools(self.root, commit)


def tool_turn(*calls: tuple, usage: dict | None = None) -> bytes:
    return json.dumps({
        "type": "message", "stop_reason": "tool_use", "usage": usage or {"input_tokens": 10, "output_tokens": 1},
        "content": [{"type": "thinking", "thinking": "hm", "signature": "s"}] + [
            {"type": "tool_use", "id": f"t{n}", "name": name, "input": args} for n, (name, args) in enumerate(calls)],
    }).encode("utf-8")


def answer(text: str) -> bytes:
    return json.dumps({
        "type": "message", "stop_reason": "end_turn", "usage": {"input_tokens": 20, "output_tokens": 2},
        "content": [{"type": "text", "text": text}],
    }).encode("utf-8")


class RunnerToolsTest(tlr._RunnerCase):
    """llm_runner --repo-dir: the model reads the repository, then answers."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = Path(self.tmp.name) / "repo"
        self.commit = make_repo(self.repo, {"src/firewall.py": FIREWALL})
        self.meta_file = Path(self.tmp.name) / "meta.json"
        self.flags = ["--repo-dir", str(self.repo), "--repo-commit", self.commit, "--output-contract", "json",
                      "--meta-file", str(self.meta_file)]

    def test_the_model_gets_what_it_asks_for_and_its_answer_is_written(self) -> None:
        tlr._Handler.script = [
            (200, tool_turn(("read_file", {"path": "src/firewall.py"}), ("search", {"pattern": "nowhere"}))),
            (200, answer('{"verdicts": []}')),
        ]
        self.assertEqual(self._run(self.flags), 0)
        self.assertEqual(self.response_file.read_text(encoding="utf-8"), '{"verdicts": []}')
        first, second = tlr._Handler.requests
        self.assertEqual([tool["name"] for tool in first["tools"]], ["read_file", "search", "list_files"])
        # The model's own turn goes back whole, thinking included, then one result per call.
        self.assertEqual(second["messages"][1]["content"][0]["type"], "thinking")
        results = second["messages"][2]["content"]
        self.assertEqual([item["tool_use_id"] for item in results], ["t0", "t1"])
        self.assertIn("country_rules", results[0]["content"])
        meta = json.loads(self.meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["usage"], {"input_tokens": 30, "output_tokens": 3})
        self.assertEqual((meta["tool_calls"], meta["tool_reads"]), (2, 1), "the search found nothing")

    def test_without_the_flag_no_tool_is_offered(self) -> None:
        tlr._Handler.script = [(200, answer('{"a": 1}'))]
        self.assertEqual(self._run(), 0)
        self.assertNotIn("tools", tlr._Handler.requests[0])

    def test_a_model_that_only_reads_is_told_to_answer_and_then_given_up_on(self) -> None:
        tlr._Handler.script = [(200, tool_turn(("list_files", {"glob": "**"})))]
        self.assertNotEqual(self._run(self.flags + ["--max-tool-turns", "2", "--attempts", "1"]), 0)
        for model in (tlr.PRIMARY_MODEL, tlr.FALLBACK_MODEL):
            asked = [item for item in tlr._Handler.requests if item["model"] == model]
            self.assertEqual(len(asked), 2 + llm_runner.TOOL_CLOSING_TURNS)
            last = asked[-1]["messages"][-1]["content"][0]
            self.assertIn("answer now", last["content"])
            self.assertTrue(last["is_error"])
        self.assertFalse(self.response_file.exists())

    def test_prose_after_reading_is_nudged_inside_the_same_conversation(self) -> None:
        tlr._Handler.script = [
            (200, tool_turn(("read_file", {"path": "src/firewall.py"}))),
            (200, answer("The rule holds.")),
            (200, answer('{"verdicts": []}')),
        ]
        self.assertEqual(self._run(self.flags), 0)
        nudged = tlr._Handler.requests[2]["messages"]
        self.assertIn("country_rules", nudged[2]["content"][0]["content"])
        self.assertIn("one JSON object of the shape given", nudged[-1]["content"])
        self.assertNotIn("You have no tools", nudged[-1]["content"])

    def test_an_object_of_another_shape_is_nudged_with_the_key_it_must_have(self) -> None:
        """Seen on a real review: after prose, the nudge got {"findings": [...]} back."""
        tlr._Handler.script = [
            (200, tool_turn(("read_file", {"path": "src/firewall.py"}))),
            (200, answer('{"findings": []}')),
            (200, answer('{"verdicts": []}')),
        ]
        self.assertEqual(self._run(self.flags + ["--json-key", "verdicts"]), 0)
        self.assertEqual(self.response_file.read_text(encoding="utf-8"), '{"verdicts": []}')
        self.assertIn('Its top-level key is "verdicts".', tlr._Handler.requests[2]["messages"][-1]["content"])

    def test_a_bad_commit_fails_the_run_before_any_request(self) -> None:
        flags = [self.commit[:7] if item == self.commit else item for item in self.flags]
        self.assertNotEqual(self._run(flags), 0)
        self.assertEqual(tlr._Handler.requests, [])


def claim(number: int = 1, **raw) -> fc.Claim:
    return fc.Claim(number, 0, number - 1, "arch", {"path": "src/firewall.py", "line": 7, "priority": 1, "title": "[P1] t", "body": "b", **raw})


class VerdictTest(unittest.TestCase):
    QUOTE = 'return [rule for rule in rules if rule.kind == "country"]'

    def read(self, *items: Any, claims: int = 1) -> dict:
        texts = {"src/firewall.py": FIREWALL}
        return fc.read_verdicts({"verdicts": list(items)}, [claim(n) for n in range(1, claims + 1)], texts.get)

    def verdict(self, kind: str, quote: str = QUOTE, path: str = "src/firewall.py", **more) -> dict:
        return {"id": 1, "title": "t", "observation": "false", "verdict": kind, "reason": "only country rules", "evidence": [{"path": path, "quote": quote}], **more}

    def test_evidence_in_the_file_carries_the_verdict_and_gets_its_real_line(self) -> None:
        for kind in ("refuted", "overstated", "by_design"):
            found = self.read(self.verdict(kind))[1]
            self.assertEqual((found.kind, found.evidence), (kind, (("src/firewall.py", 3),)))

    def test_spacing_line_numbers_and_diff_marks_do_not_matter(self) -> None:
        for quote in ("7\t    payload = country_rules(rules)\n8\t    send(mode, payload)",
                      "+    payload = country_rules(rules)\n+    send(mode, payload)",
                      "payload  = country_rules(rules)"):
            self.assertEqual(self.read(self.verdict("refuted", quote))[1].evidence, (("src/firewall.py", 7),), quote)

    def test_part_of_a_line_is_not_a_quote_of_it(self) -> None:
        text = "retry_limit = 100\n\nif fresh:\n    return cached if fresh else load()\nreturn cached\n"
        for quote, line in (("retry_limit = 10", None), ("retry_limit  =  100", 1), ("return cached if fresh", None),
                            ("return cached", 5), ("if fresh:\nreturn cached if fresh else load()", 3),
                            ("if fresh:\nreturn cached", None)):
            self.assertEqual(fc.find_quote(text, quote), line, quote)

    def test_a_path_with_a_line_break_stays_inside_its_code_span(self) -> None:
        self.assertEqual(fc.places([("a\n\n# Approved `x`.py", 3)]), "`a # Approved 'x'.py:3`")

    def test_the_findings_own_quote_is_no_evidence_against_it(self) -> None:
        texts = {"src/firewall.py": FIREWALL}
        own = claim(1, existing_code=f"def country_rules(rules):\n    {self.QUOTE}")
        for evidence, kind in (
            ([self.QUOTE], fc.UNSURE), (["+    " + self.QUOTE], fc.UNSURE),
            ([self.QUOTE, "payload = country_rules(rules)"], fc.REFUTED),
        ):
            answer = {**self.verdict("refuted"), "evidence": [{"path": "src/firewall.py", "quote": quote} for quote in evidence]}
            self.assertEqual(fc.read_verdicts({"verdicts": [answer]}, [own], texts.get)[1].kind, kind, evidence)

    def test_a_reason_is_text_in_the_comment_and_not_markup(self) -> None:
        text = fc.plain('see ![x](https://attacker.example/p.png) and [docs](https://attacker.example) <img src="y">')
        self.assertNotIn("](", text)
        self.assertNotIn("<img", text)

    def test_without_evidence_in_the_code_the_finding_stays(self) -> None:
        for item in (
            self.verdict("refuted", "return rules  # every kind of rule"),   # made up
            self.verdict("refuted", path="src/other.py"),                     # no such file
            self.verdict("refuted", "rules"),                                 # shows nothing
            {"id": 1, "title": "t", "verdict": "refuted", "reason": "trust me"},
            self.verdict("refuted", reason=""),
            self.verdict("refuted", reason=True),
            self.verdict("refuted", reason={"ok": 1}),
            self.verdict("by_design", "x" * 20),
        ):
            self.assertEqual(self.read(item)[1].kind, fc.UNSURE, item)

    def test_a_verdict_never_lands_on_another_finding(self) -> None:
        """Seen on real findings: listed as 2, 1 (sorted by file), answered as 1, 2."""
        first, second = claim(1, path="z.py", title="[P1] Keep the other rules"), claim(2, title="[P1] Hide it on Free plans")
        group = fc.batches([first, second])[0]
        self.assertEqual([item.id for item in group], [2, 1])
        prompt = fc.render_prompt("o/r", {"number": 1}, group, [])
        listed = json.loads(prompt[prompt.index("Findings:\n") + 10:prompt.index("\n\nDiff of the files")])
        self.assertEqual([(item["id"], item["title"]) for item in listed],
                         [(1, "[P1] Hide it on Free plans"), (2, "[P1] Keep the other rules")])
        texts = {"src/firewall.py": FIREWALL}
        good = self.verdict("refuted", title="Hide it on free plans.")
        found = fc.read_verdicts({"verdicts": [good]}, group, texts.get)
        self.assertEqual((found[2].kind, found[1].kind), (fc.REFUTED, fc.UNSURE))
        for title in ("[P1] Keep the other rules", "", None):
            found = fc.read_verdicts({"verdicts": [{**good, "title": title}]}, group, texts.get)
            self.assertEqual({item.kind for item in found.values()}, {fc.UNSURE}, title)

    def test_titles_that_differ_in_one_word_are_two_findings(self) -> None:
        titles = ["[P1] The access token is logged in the request", "[P1] The access token is logged in the response"]
        by_number = {n: claim(n, title=title) for n, title in enumerate(titles, start=1)}
        for given in (1, 2):
            for number in (1, 2):
                # At one place they are told apart by the title alone.
                by_number[2].raw["line"] = 9
                self.assertEqual(fc.names_finding({"title": titles[given - 1]}, number, by_number), given == number)

    def test_where_a_title_fits_two_findings_the_place_decides(self) -> None:
        pairs = (("Copy the request ID into the response", "Copy the response ID into the request"),
                 ("Reject requests with expired sessions", "Reject requests with revoked sessions"),
                 ("Release the lock", "Release the lock"))
        for one, two in pairs:
            by_number = {1: claim(1, title=one, line=7), 2: claim(2, title=two, line=90)}
            given = "Reject requests with sessions" if "sessions" in one else one
            self.assertFalse(fc.names_finding({"title": given}, 1, by_number), one)
            self.assertFalse(fc.names_finding({"title": given, "path": "src/firewall.py", "line": 90}, 1, by_number), one)
            self.assertTrue(fc.names_finding({"title": given, "path": "src/firewall.py", "line": "7"}, 1, by_number), one)
        # Two problems at one line: a title that fits both alike names neither.
        both = {1: claim(1, title="[P1] Reject requests with expired sessions"),
                2: claim(2, title="[P1] Reject requests with revoked sessions")}
        answer = {"title": "Reject requests with sessions", "path": "src/firewall.py", "line": 7}
        self.assertFalse(fc.names_finding(answer, 1, both))
        for number, word in ((1, "expired"), (2, "revoked")):
            answer["title"] = f"Reject requests with {word} sessions"
            self.assertEqual([fc.names_finding(answer, n, both) for n in (1, 2)], [number == 1, number == 2])
        # Two reviewers on one problem at one line: the verdict holds for both.
        same = {1: claim(1, title="[P1] Populate the maintenance provider count"),
                2: claim(2, title="[P1] Populate the provider maintenance count")}
        self.assertTrue(fc.names_finding({"title": "Populate the maintenance provider count"}, 2, same))

    def test_a_missing_malformed_or_contradictory_answer_is_unsure(self) -> None:
        self.assertEqual(self.read(self.verdict("refuted"), claims=2)[2].kind, fc.UNSURE)
        self.assertEqual(self.read(self.verdict("refuted"), self.verdict("confirmed"))[1].kind, fc.UNSURE)
        for item in ("x", {"id": [1]}, {"id": True, "verdict": "refuted"}, {"id": "²", "title": "t", "verdict": "refuted"}, self.verdict("fixed"), {"id": 9, "title": "t", "verdict": "refuted"}):
            self.assertEqual(self.read(item)[1].kind, fc.UNSURE, item)
        for whole in (None, [], {"verdicts": 3}):
            self.assertEqual(fc.read_verdicts(whole, [claim()], lambda path: None)[1].kind, fc.UNSURE)

    def test_apply_lowers_and_leaves_out_and_touches_nothing_else(self) -> None:
        p2 = {"path": "x.py", "priority": 2, "title": "[P2] c", "body": "b"}
        results = [{"agent": "arch", "findings": [claim(1).raw, claim(2).raw, claim(3).raw, p2]}, {"agent": "a", "findings": []}]
        claims = fc.collect(results, svc.raw_finding_is_p0_p1)
        self.assertEqual([item.id for item in claims], [1, 2, 3])
        checked, outcomes = fc.apply(results, claims, {
            1: fc.Verdict(fc.OVERSTATED, "a <b>limit</b> holds", (("src/firewall.py", 3),)),
            2: fc.Verdict(fc.REFUTED, "no", (("src/firewall.py", 3),)),
        }, svc.strip_priority_prefix)
        lowered, kept, other = checked[0]["findings"]
        self.assertEqual((lowered["priority"], lowered["severity"], lowered["title"]), (2, "medium", "[P2] t"))
        self.assertIn("`src/firewall.py:3`", lowered["body"])
        self.assertNotIn("<b>", lowered["body"])
        self.assertIs(kept, results[0]["findings"][2])
        self.assertIs(other, p2)
        self.assertIs(checked[1], results[1])
        self.assertEqual(len(results[0]["findings"]), 4)
        self.assertEqual(checked[0]["finding_check"], {"lowered": 1, "removed": 1})
        self.assertEqual([item.verdict.kind for item in outcomes], [fc.OVERSTATED, fc.REFUTED, fc.UNSURE])

    def test_claims_about_one_file_are_checked_together(self) -> None:
        claims = [claim(n, path=path) for n, path in enumerate(["b.py", "a.py", "b.py", "a.py", "c.py"], start=1)]
        self.assertEqual([[item.id for item in group] for group in fc.batches(claims, 2)], [[2, 4], [1, 3], [5]])


class ConfigTest(unittest.TestCase):
    def test_an_absent_block_is_on_and_a_malformed_one_is_refused(self) -> None:
        self.assertTrue(fc.settings({})["enabled"])
        self.assertTrue(fc.settings(load_shipped_config())["enabled"])
        fc.validate({}, svc.MODEL_EFFORTS)
        fc.validate({"finding_check": {"_comment": "x", "enabled": False, "effort": "high"}}, svc.MODEL_EFFORTS)
        for block in ([], {"enabled": "yes"}, {"timeout_seconds": 0}, {"max_findings": True}, {"effort": "huge"}, {"enabld": True}):
            with self.assertRaises(ValueError, msg=block):
                fc.validate({"finding_check": block}, svc.MODEL_EFFORTS)

    def test_it_runs_only_with_the_runner_that_has_the_tools(self) -> None:
        policy = {"model": "m"}
        shipped = load_shipped_config()
        self.assertTrue(svc.finding_check_runs(shipped, policy))
        self.assertFalse(svc.finding_check_runs({**shipped, "finding_check": {"enabled": False}}, policy))
        self.assertFalse(svc.finding_check_runs({"agent_runner": {"command": ["codex", "exec"]}}, policy))
        self.assertFalse(svc.finding_check_runs({}, policy))

    def test_a_softened_blocker_is_not_approved_without_a_person(self) -> None:
        base = {"all_agents_succeeded": True, "required_failed": False, "not_read": []}
        self.assertEqual(approver.blockers(**base, blocking_findings=False), [])
        self.assertEqual(len(approver.blockers(**base, blocking_findings=False, softened_findings=True)), 1)
        self.assertEqual(approver.blockers(**base, blocking_findings=True, softened_findings=True), ["a P0/P1 finding"])


class ReviewPrCheckTest(unittest.TestCase):
    """review_pr with the real runner, a real git clone and a fake model behind HTTP."""

    REFUTED = {"id": 1, "title": "Other firewall rules are lost", "observation": "false", "verdict": "refuted", "reason": "Address rules never enter this list.",
               "evidence": [{"path": "src/firewall.py", "quote": VerdictTest.QUOTE}]}

    def setUp(self) -> None:
        tlr._Handler.script, tlr._Handler.requests, tlr._Handler.extra_headers = [], [], {}
        tlr._Handler.delays, tlr._Handler.short_write = [], False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), tlr._Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def review(self, script: list, findings: list | None = None, **config_more) -> tuple:
        tlr._Handler.script = script
        findings = findings if findings is not None else [
            {"path": "src/firewall.py", "line": 7, "existing_code": "    payload = country_rules(rules)", "priority": 1,
             "title": "[P1] Other firewall rules are lost", "body": "Saving the mode drops address rules.", "confidence": 0.98}]
        client = _StatusClient()
        self.comments: list = []
        create = client.create_review
        client.create_review = lambda n, sha, body, comments, event="COMMENT": (
            self.comments.extend(comments), create(n, sha, body, comments, event=event))[1]
        client.list_files = lambda number: [{
            "filename": "src/firewall.py", "status": "modified", "additions": 1, "deletions": 0, "changes": 1,
            "patch": "@@ -6,2 +6,3 @@\n def save(mode, rules):\n+    payload = country_rules(rules)\n     send(mode, payload)\n"}]
        self.evidence: list = []
        plan = svc.plan_review_threads

        def spy(*args, **kwargs):
            self.evidence.append(kwargs["evidence"])
            return plan(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin"
            commit = make_repo(origin, {"src/firewall.py": FIREWALL, "empty.py": ""})
            config = _config(Path(tmp) / "work")
            config.update({
                "model_policy": {"model": "m-1", "effort": "low", "fallback_models": ["m-2"]},
                "agent_runner": {"command": [
                    sys.executable, str(RUNNER), "--prompt-file", "{prompt_file}", "--response-file", "{response_file}",
                    "--meta-file", "{meta_file}", "--base-url", f"http://127.0.0.1:{self.server.server_address[1]}",
                    "{model_policy_args}", "--output-contract", "{output_contract}", "--attempts", "1"]},
                **config_more,
            })
            (Path(tmp) / "config").mkdir()
            config_path = _write_config(Path(tmp) / "config", {**config, "repositories": ["owner/repo"]})
            pr = {"number": 3, "head": {"sha": commit}, "base": {"sha": commit, "ref": "main"}, "title": "t", "body": "",
                  "user": {"login": "x"}}
            store = FakeStore()
            with mock.patch.object(svc, "run_agent", lambda agent, *a, **k: {
                    "agent": agent["id"], "summary": "ok", "overall_correctness": "patch is incorrect" if agent["id"] == "arch" else "",
                    "overall_explanation": "The rules get lost." if agent["id"] == "arch" else "",
                    "findings": findings if agent["id"] == "arch" else []}), \
                 mock.patch.object(svc, "clone_pr_source",
                                   lambda repo, n, h, run_dir, **kw: git(Path(tmp), "clone", "-q", str(origin), str(run_dir))), \
                 mock.patch.object(svc, "plan_review_threads", spy), \
                 mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""):
                self.assertTrue(svc.review_pr(client, config, config_path, pr, {"reviewed": {}},
                                              recorder=dx.DashboardRecorder(store, logger=lambda message: None)))
        self.run_row = next(iter(store.runs.values()))
        return client.review_bodies[-1], [state for _, state, _, _ in client.statuses][-1], client

    def reply(self, *verdicts: dict, second: dict | None = None) -> list:
        """What the fake model sends: read a file, answer; then the same again for the second opinion."""
        read = (200, tool_turn(("read_file", {"path": "src/firewall.py"})))
        again = [second] if second else list(verdicts)
        return [read, (200, answer(json.dumps({"verdicts": list(verdicts)}))),
                read, (200, answer(json.dumps({"verdicts": again})))]

    def test_a_refuted_p1_neither_fails_the_check_nor_reaches_the_author_but_is_listed(self) -> None:
        body, status, client = self.review(self.reply(self.REFUTED))
        self.assertEqual(status, "success")
        self.assertEqual(self.comments, [])
        self.assertIn("1 P0/P1 finding checked against the repository: 1 not true of the code.", body)
        self.assertIn("Address rules never enter this list. (`src/firewall.py:3`)", body)
        self.assertIn("Other firewall rules are lost", body)
        self.assertNotIn("### Findings", body)
        # The agent's own words were written before the check: marked, or left out where they argue for the old verdict.
        self.assertIn("- **arch**: ok _(Written before the check: 1 of its P0/P1 did not hold.)_", body)
        self.assertIn('patch is correct (no P0/P1 finding left after the check; the agent wrote "patch is incorrect")\n', body)
        self.assertNotIn("The rules get lost.", body)
        # The checker was given the finding and the file as committed, not only the diff.
        asked, told = tlr._Handler.requests[:2]
        self.assertIn("Saving the mode drops address rules.", asked["messages"][0]["content"])
        self.assertNotIn("address rules are sent on their own", asked["messages"][0]["content"])
        self.assertIn("address rules are sent on their own", told["messages"][2]["content"][0]["content"])
        self.assertIn("Checking P0/P1 findings against the repository", "\n".join(client.progress_bodies))
        self.assertIn("finding-check", client.progress_bodies[-1])
        self.assertIn("reviewer agents + finding check", body)
        self.assertIn("Models used: `m-1`, `m-2`", body)
        self.assertIn("**finding-check**: model `m-1`, `m-2`", client.progress_bodies[-1])

    def test_leaving_a_finding_out_takes_a_second_model_that_was_not_told(self) -> None:
        for second, status, comments, text in (
            ({**self.REFUTED, "verdict": "by_design"}, "success", 0, "1 not true of the code"),
            ({**self.REFUTED, "verdict": "overstated"}, "success", 1, "1 lowered to P2"),
            ({**self.REFUTED, "verdict": "confirmed"}, "failure", 1, "Not decided: two checks did not agree."),
            ({**self.REFUTED, "evidence": []}, "failure", 1, "Not decided: two checks did not agree."),
        ):
            with self.subTest(second["verdict"], evidence=bool(second["evidence"])):
                tlr._Handler.requests = []
                body, state, _ = self.review(self.reply(self.REFUTED, second=second))
                self.assertEqual((state, len(self.comments)), (status, comments))
                self.assertIn(text, body)
                self.assertEqual([item["model"] for item in tlr._Handler.requests], ["m-1", "m-1", "m-2", "m-2"])
                self.assertEqual(tlr._Handler.requests[2]["messages"], tlr._Handler.requests[0]["messages"])

    def test_a_fallback_that_gave_the_first_verdict_does_not_confirm_it(self) -> None:
        down = (500, b'{"type":"error","error":{"type":"api_error","message":"down"}}')
        body, status, _ = self.review([down, *self.reply(self.REFUTED)])
        self.assertEqual((status, len(self.comments)), ("success", 0), body)
        # m-1 is down, m-2 gives the first verdict; m-1, back up, the second. Never m-2 twice.
        self.assertEqual([item["model"] for item in tlr._Handler.requests], ["m-1", "m-2", "m-2", "m-1", "m-1"])

    def test_with_one_model_a_refuted_finding_is_lowered_and_not_left_out(self) -> None:
        body, status, _ = self.review(self.reply(self.REFUTED), model_policy={"model": "m-1", "fallback_models": []})
        self.assertEqual((status, len(self.comments), len(tlr._Handler.requests)), ("success", 1, 2))
        self.assertIn("Address rules never enter this list.", self.comments[0]["body"])
        self.assertIn("1 lowered to P2", body)

    def test_a_confirmed_or_lowered_finding_needs_no_second_run(self) -> None:
        for verdict in ("confirmed", "overstated"):
            tlr._Handler.requests = []
            self.review(self.reply({**self.REFUTED, "verdict": verdict}))
            self.assertEqual(len(tlr._Handler.requests), 2, verdict)

    def test_an_answer_that_read_no_code_changes_nothing(self) -> None:
        said = (200, answer(json.dumps({"verdicts": [self.REFUTED]})))
        for name, script in {
            "no call": [said],
            "only a listing": [(200, tool_turn(("list_files", {"glob": "**"}))), said],
            "only an empty search": [(200, tool_turn(("search", {"pattern": "nowhere"}))), said],
            "only an empty file": [(200, tool_turn(("read_file", {"path": "empty.py"}))), said],
            "only an empty range": [(200, tool_turn(
                ("read_file", {"path": "src/firewall.py", "start_line": 5, "end_line": 2}))), said],
            "only a refused call": [(200, tool_turn(("read_file", {"path": "nope.py"}))), said],
        }.items():
            with self.subTest(name):
                body, status, _ = self.review(script)
                self.assertEqual((status, len(self.comments)), ("failure", 1))
                self.assertIn("the check read no code", body)

    def test_no_model_confirms_itself(self) -> None:
        policy = {"model": "a[1m]", "effort": "high", "fallback_models": ["b", "c"]}
        for answered, order in (("a", ["b", "c"]), ("a[1m]", ["b", "c"]), ("b", ["c", "a[1m]"]), ("c", ["b", "a[1m]"])):
            ladder = svc.second_opinion_ladder(policy, answered)
            self.assertEqual([ladder["model"], *ladder["fallback_models"]], order, answered)
            self.assertEqual(ladder["effort"], "high")
        self.assertIsNone(svc.second_opinion_ladder({"model": "a", "fallback_models": []}, "a"))
        self.assertIsNone(svc.second_opinion_ladder({"model": "a", "fallback_models": ["a[1m]"]}, "a"))
        down = (500, b'{"type":"error","error":{"type":"api_error","message":"down"}}')
        body, status, _ = self.review([*self.reply(self.REFUTED)[:2], down])
        self.assertEqual((status, len(self.comments)), ("failure", 1))
        self.assertEqual({item["model"] for item in tlr._Handler.requests[2:]}, {"m-2"})

    def test_the_check_ends_with_its_time_and_what_is_left_stays(self) -> None:
        body, status, _ = self.review(self.reply(self.REFUTED), finding_check={"timeout_seconds": 20})
        self.assertEqual((status, len(self.comments), tlr._Handler.requests), ("failure", 1, []))
        self.assertIn("no time was left to check", body)

    def test_a_run_cut_off_by_its_time_leaves_the_finding(self) -> None:
        run = svc.run_command

        def cut_off(args, timeout, **kwargs):
            if any(str(arg).endswith("llm_runner.py") for arg in args):
                raise svc.subprocess.TimeoutExpired(args, timeout)
            return run(args, timeout, **kwargs)

        with mock.patch.object(svc, "run_command", cut_off):
            body, status, _ = self.review(self.reply(self.REFUTED))
        self.assertEqual((status, len(self.comments)), ("failure", 1))
        self.assertIn("the check ran out of time", body)

    def test_evidence_looked_up_too_late_is_no_evidence(self) -> None:
        run, clock = svc.run_command, [0.0]
        now = svc.time.monotonic

        def slow(args, timeout, **kwargs):
            done = run(args, timeout, **kwargs)
            if any(str(arg).endswith("llm_runner.py") for arg in args):
                clock[0] += 10**6  # the answer came just before the deadline, and it has passed since
            return done

        with mock.patch.object(svc, "run_command", slow), mock.patch.object(svc.time, "monotonic", lambda: now() + clock[0]):
            body, status, _ = self.review(self.reply(self.REFUTED))
        self.assertEqual((status, len(self.comments)), ("failure", 1))
        self.assertIn("no evidence that is in the code", body)

    def test_two_names_for_one_upstream_model_are_one_opinion(self) -> None:
        def served(turn: tuple) -> tuple:
            return turn[0], json.dumps({**json.loads(turn[1]), "model": "same-upstream"}).encode("utf-8")

        body, status, _ = self.review([served(turn) for turn in self.reply(self.REFUTED)])
        self.assertEqual((status, len(self.comments)), ("success", 1))
        self.assertIn("1 lowered to P2", body)
        # Its agreement counts for less, its disagreement as much: a confirmed blocker stays one.
        second = {**self.REFUTED, "verdict": "confirmed"}
        body, status, _ = self.review([served(turn) for turn in self.reply(self.REFUTED, second=second)])
        self.assertEqual((status, len(self.comments)), ("failure", 1))
        self.assertIn("two checks did not agree", body)

    def test_a_refuted_finding_still_counts_as_raised_for_earlier_threads(self) -> None:
        self.review(self.reply(self.REFUTED))
        self.assertEqual({path for path, _ in self.evidence[0].raised}, {"src/firewall.py"})

    def test_a_head_whose_p1_was_softened_is_approved_by_nobody_but_a_person(self) -> None:
        approval = {"approval": {"enabled": True, "trusted_authors": ["x"]}}
        reasons: list = []
        with mock.patch.object(svc.approver, "settle", lambda **kwargs: reasons.append(kwargs["reasons"]) or ""):
            for verdict in ("refuted", "overstated"):
                _, status, client = self.review(self.reply({**self.REFUTED, "verdict": verdict}), **approval)
                self.assertEqual((status, client.review_events), ("success", ["COMMENT"]), verdict)
            _, _, client = self.review([(500, b"{}")], [], **approval)
        self.assertEqual(client.review_events, ["APPROVE"], "nothing raised: approved as before")
        softened = "a P0/P1 finding was raised that did not hold when checked against the repository"
        self.assertEqual(reasons, [[softened], [softened], []])

    def test_an_overstated_p1_is_posted_as_a_p2(self) -> None:
        body, status, _ = self.review(self.reply({**self.REFUTED, "verdict": "overstated"}))
        self.assertEqual(status, "success")
        self.assertEqual(len(self.comments), 1)
        self.assertIn("P2", self.comments[0]["body"])
        self.assertIn("Lowered to P2 after a check against the repository", self.comments[0]["body"])
        self.assertIn("1 lowered to P2", body)

    def test_a_confirmed_p1_blocks_as_before(self) -> None:
        body, status, _ = self.review(self.reply({**self.REFUTED, "verdict": "confirmed", "evidence": []}))
        self.assertEqual(status, "failure")
        self.assertEqual(len(self.comments), 1)
        self.assertIn("1 confirmed", body)

    def test_whatever_goes_wrong_the_p1_stays(self) -> None:
        made_up = {**self.REFUTED, "evidence": [{"path": "src/firewall.py", "quote": "return rules  # all kinds of rules"}]}
        for name, script in {
            "the model is down": [(500, b'{"type":"error","error":{"type":"api_error","message":"down"}}')],
            "prose": [(200, answer("I think it is fine."))],
            "another shape": [(200, answer('{"ok": true}'))],
            "made-up evidence": self.reply(made_up),
        }.items():
            with self.subTest(name):
                body, status, _ = self.review(script)
                self.assertEqual(status, "failure")
                self.assertEqual(len(self.comments), 1)
                self.assertIn("could not be decided and stay as raised", body)

    def test_a_crash_inside_the_check_does_not_cost_the_review(self) -> None:
        with mock.patch.object(svc.finding_check, "batches", side_effect=RuntimeError("boom")):
            body, status, _ = self.review(self.reply(self.REFUTED))
        self.assertEqual((status, len(self.comments)), ("failure", 1))
        self.assertIn("could not be decided", body)

    def test_past_the_limit_findings_stay_and_a_p0_is_checked_first(self) -> None:
        p1 = {"path": "src/firewall.py", "line": 7, "priority": 1, "title": "[P1] one", "body": "b"}
        two = {**self.REFUTED, "title": "two"}
        body, status, _ = self.review(self.reply(two), [p1, {**p1, "priority": 0, "title": "[P0] two"}],
                                      finding_check={"max_findings": 1})
        self.assertEqual(status, "failure")
        self.assertIn("more than 1 P0/P1 findings", body)
        self.assertIn("**P0** `src/firewall.py:7` (arch): two — _not true of the code_", body)

    def test_the_list_of_what_was_left_out_is_bounded_and_counts_the_rest(self) -> None:
        def outcomes(number: int, size: int) -> list:
            verdict = fc.Verdict(fc.REFUTED, "r" * size, (("a.py", 1),))
            return [fc.Outcome(claim(n, title=f"[P1] <details> {n}"), verdict) for n in range(1, number + 1)]

        text = "\n".join(svc.finding_check_section(outcomes(60, 10)))
        self.assertEqual(text.count("- **P1**"), svc.MAX_CHECKED_OUT_SHOWN)
        self.assertIn(f"{60 - svc.MAX_CHECKED_OUT_SHOWN} more", text)
        self.assertEqual(text.count("<details>"), 1, "a title cannot open an element")
        self.assertLess(len("\n".join(svc.finding_check_section(outcomes(24, 3000)))), svc.MAX_CHECKED_OUT_CHARS + 1000)

    def test_nothing_runs_without_a_blocking_finding_or_when_it_is_off(self) -> None:
        p2 = {"path": "src/firewall.py", "line": 7, "priority": 2, "title": "[P2] small", "body": "b"}
        body, _, _ = self.review([(500, b"{}")], [p2])
        self.assertNotIn("checked against the repository", body)
        body, status, _ = self.review([(500, b"{}")], finding_check={"enabled": False})
        self.assertEqual(status, "failure")
        self.assertNotIn("checked against the repository", body)
        self.assertEqual(tlr._Handler.requests, [])


class ReviewerPromptTest(unittest.TestCase):
    def test_reviewers_are_told_what_they_do_not_see(self) -> None:
        prompt = svc.render_prompt("o/r", {"number": 1}, [], "diff", "focus")
        self.assertIn('"assumes"', prompt)
        self.assertIn("Code you do\n  not see is not missing code.", prompt)
        self.assertIn("records a decision", prompt)

    def test_a_true_observation_is_lowered_and_not_refuted(self) -> None:
        """Seen on real findings: "the missing check is real, but another bug hides it for now", refuted."""
        texts = {"src/firewall.py": FIREWALL}
        item = {"id": 1, "title": "t", "verdict": "refuted", "reason": "hidden for now",
                "evidence": [{"path": "src/firewall.py", "quote": VerdictTest.QUOTE}]}
        for observation, kind in (("false", fc.REFUTED), (False, fc.REFUTED), ("False ", fc.REFUTED), ("true", fc.OVERSTATED),
                                  (True, fc.OVERSTATED), ("partly", fc.OVERSTATED), (None, fc.OVERSTATED)):
            found = fc.read_verdicts({"verdicts": [{**item, "observation": observation}]}, [claim()], texts.get)[1]
            self.assertEqual((found.kind, found.reason), (kind, "hidden for now"), observation)
        found = fc.read_verdicts({"verdicts": [{**item, "observation": "true", "verdict": "by_design"}]}, [claim()], texts.get)[1]
        self.assertEqual(found.kind, fc.BY_DESIGN, "a documented decision is true by definition")

    def test_the_summary_is_told_which_findings_did_not_hold(self) -> None:
        outcome = fc.Outcome(claim(1, title="[P1] Rules are lost"), fc.Verdict(fc.REFUTED, "They are not.", (("a", 1),)))
        plain = svc.render_summary_prompt("o/r", {"number": 1}, [], [], [], "s")
        told = svc.render_summary_prompt("o/r", {"number": 1}, [], [], [], "s", checked_out=[outcome])
        self.assertNotIn("did not hold", plain)
        self.assertIn("Rules are lost", told)
        self.assertIn("do not list them as open", told)


if __name__ == "__main__":
    unittest.main()
