"""review_pr end to end: a real git clone, the real runner and MCP server, and a fake model behind HTTP.

The fake model plays every part. ``Review.lead`` scripts the orchestrator turn
by turn; ``Review.reviewers`` scripts what each reviewer answers after it has
opened the change.
"""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import dashboard_execution as dx
from code_review_service import orchestrator as orc
from code_review_service import review_session, review_tools
from code_review_service import service as svc
from tests.fake_model import FakeModel, results, say, turns, use
from tests.test_dashboard_integration import FakeStore
from tests.test_progress_comment import _FakeClient
from tests.test_review_tools import git, make_change

RUNNER = ROOT / "code_review_service" / "llm_runner.py"
BEFORE = {
    "src/rules.py": "def save(mode, rules):\n    guard(rules)\n    send(mode, rules)\n",
    "src/caller.py": "from rules import save\nsave('open', [])\n",
    "README.md": "old\n",
}
AFTER = {
    "src/rules.py": "def save(mode, rules):\n    # address rules are sent on their own\n    payload = country(rules)\n    send(mode, payload)\n",
    "src/extra.py": "LIMIT = 10\n",
    "README.md": "new\n",
}
PATCHES = [
    {"filename": "README.md", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-old\n+new"},
    {"filename": "src/extra.py", "status": "added", "additions": 1, "deletions": 0, "patch": "@@ -0,0 +1 @@\n+LIMIT = 10"},
    {"filename": "src/rules.py", "status": "modified", "additions": 3, "deletions": 2,
     "patch": "@@ -1,3 +1,4 @@\n def save(mode, rules):\n-    guard(rules)\n-    send(mode, rules)\n"
              "+    # address rules are sent on their own\n+    payload = country(rules)\n+    send(mode, payload)"},
]
LOST = {"path": "src/rules.py", "line": 3, "existing_code": "    payload = country(rules)", "priority": 1, "title": "[P1] Rules are lost",
        "body": "Other rules get dropped.", "failure_scenario": "Save one address rule.", "assumes": "nothing else sends them", "confidence": 0.9}
GUARD = {**LOST, "priority": 2, "title": "[P2] The guard is gone", "body": "guard() is no longer called.", "existing_code": "    send(mode, payload)"}
KEEP = {"sources": ["correctness#1"], "path": "src/rules.py", "line": 3, "existing_code": "    payload = country(rules)", "priority": 1,
        "title": "Address rules are lost on save", "body": "Send them too.", "failure_scenario": "Save with one address rule: it is gone.",
        "evidence": [{"path": "src/rules.py", "side": "before", "quote": "    send(mode, rules)"}]}
DROP = {"id": "correctness#1", "why": "wrong", "observation": False, "reason": "Address rules never enter this list.",
        "evidence": [{"path": "src/rules.py", "quote": "    # address rules are sent on their own"}]}


def call(*agents: str, paths: list | None = None) -> tuple:
    return (orc.RUN_REVIEWERS, {"reviewers": [
        {"agent": agent, "instructions": f"Look at how rules are saved, {agent}.", **({"paths": paths} if paths else {})} for agent in agents]})


def report(findings: list = (), not_posted: list = (), **more) -> tuple:
    return (orc.SUBMIT_REPORT, {"summary": "Changes how rules are saved.", "reviewer_choice": "Only rule handling changed.",
                                "findings": list(findings), "not_posted": list(not_posted), **more})


class _Client(_FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.statuses: list = []
        self.posted: list = []
        self.pr: dict = {}
        self.access: list = []  # what collaborator answers, one a call; "write" once they are used up

    def collaborator(self, login):
        return self.access.pop(0) if self.access else "write", 5002

    def get_pr(self, number):
        return self.pr

    def list_files(self, number):
        return [dict(item) for item in PATCHES]

    def create_review(self, number, commit_id, body, comments, event="COMMENT"):
        self.posted.append((body, comments, event))
        return super().create_review(number, commit_id, body, comments, event=event)

    def create_commit_status(self, sha, state, description, target_url="", context=""):
        self.statuses.append((context, state, description))


class Review(unittest.TestCase):
    """``self.lead``: the orchestrator's turns, each a list of tool calls or a function of the request that gives one."""

    new_client = _Client
    before = after = None  # other files than BEFORE and AFTER

    def setUp(self) -> None:
        self.lead: list = []
        self.reviewers = {"correctness": [LOST], "security": [], "tests": []}
        self.reads = [("diff", {})]
        self.model = FakeModel(self.play)
        self.addCleanup(self.model.close)
        self.lead_requests: list = []

    def play(self, request):
        prompt = request["messages"][0]["content"]
        if prompt.startswith("You lead the review"):
            self.lead_requests.append(request)
            if turns(request) >= len(self.lead):
                return say("I am done.")
            step = self.lead[turns(request)]
            return use(*(step(request) if callable(step) else step))
        agent = next(agent for agent in self.reviewers if f"FOCUS OF {agent}." in prompt)
        if turns(request) == 0 and self.reads:
            return use(*self.reads)
        found = self.reviewers[agent]
        if isinstance(found, tuple):
            return found
        return say(json.dumps({"summary": f"{agent} looked", "overall_correctness": "patch is correct", "findings": found}))

    def review(self, required=("correctness",), reuse=None, bucket=None, then=None, force=False, raises=None, **config_more):
        """``bucket``: the repository's part of the ledger; ``then(config, config_path)`` runs before the files go; ``raises``: what the
        review ends with."""
        self.client = self.new_client()
        self.store = FakeStore()
        self.logged: list = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin"
            base, head = make_change(origin, self.before or BEFORE, self.after or AFTER)
            (root / "config").mkdir()
            for agent in self.reviewers:
                (root / f"{agent}.md").write_text(f"FOCUS OF {agent}.\n\nMore.", encoding="utf-8")
            config = {
                "repositories": ["owner/repo"],
                "agents": [{"id": agent, "prompt_path": f"../{agent}.md", "required": agent in required} for agent in self.reviewers],
                "agent_runner": {"command": [
                    sys.executable, str(RUNNER), "--prompt-file", "{prompt_file}", "--response-file", "{response_file}", "--meta-file",
                    "{meta_file}", "--base-url", self.model.url, "{model_policy_args}", "--output-contract", "{output_contract}",
                    "--attempts", "1", "--retry-delay", "0", "--fallback-reserve", "0"]},
                "model_policy": {"model": "m-1", "effort": "low", "fallback_models": []},
                "orchestrator": {"model": "m-lead", "effort": "high"},
                "min_successful_agents": 3, "max_review_comments": 30, "work_dir": str(root / "work"),
                "progress_comment": {"enabled": True}, "approval": {"enabled": False}, "executive_summary": {"enabled": False},
                "visual_outline": {"enabled": False}, "cleanup_run_dir": True, **config_more,
            }
            config_path = root / "config" / "reviewer.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            pr = {"number": 3, "head": {"sha": head, "ref": "feature"}, "base": {"sha": base, "ref": "main"}, "title": "t", "body": "",
                  "user": {"login": "x", "id": 5002}, "html_url": "https://github.invalid/pr/3"}
            self.client.pr = pr
            if reuse is not None:
                reuse = reuse(head, base)
            with mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: git(root, "clone", "-q", str(origin), str(run_dir))), \
                 mock.patch.object(svc, "log", self.logged.append):
                posted = None
                with self.assertRaises(raises) if raises else contextlib.nullcontext():
                    posted = svc.review_pr(self.client, config, config_path, pr, {"reviewed": {}} if bucket is None else bucket, reuse_results=reuse,
                                           recorder=dx.DashboardRecorder(self.store, logger=lambda message: None), force=force)
                if then is not None:
                    then(config, config_path)
            traces = list((root / "work").rglob("tools.jsonl"))
            self.trace = [json.loads(line) for line in traces[0].read_text(encoding="utf-8").splitlines()] if traces else []
        self.run_row = next(iter(self.store.runs.values()))
        self.assertEqual(self.model.errors, [])
        return posted

    @property
    def body(self) -> str:
        return self.client.posted[-1][0]

    @property
    def comments(self) -> list:
        return self.client.posted[-1][1]

    def status(self, context: str = "review-of-legends/required/main") -> str:
        return [state for name, state, _ in self.client.statuses if name == context][-1]


class OrchestratedReviewTest(Review):
    def test_the_orchestrator_calls_whom_it_wants_and_its_report_is_what_is_posted(self) -> None:
        self.reviewers["security"] = [GUARD]
        self.lead = [
            [(orc.REVIEW_STATUS, {}), ("changed_files", {}), ("diff", {"paths": ["src/rules.py"]})],
            [call("correctness", "security")],
            [("search", {"pattern": "save("}), ("read_file", {"path": "src/rules.py", "side": "before"})],
            [report([{**KEEP, "sources": ["correctness#1", "security#1"]}])],
        ]
        self.assertTrue(self.review())
        # Two of three were called, and only they ran: the configuration says who may, not who must.
        ran = {request["messages"][0]["content"].split("FOCUS OF ")[1].split(".")[0] for request in self.model.requests
               if "FOCUS OF" in request["messages"][0]["content"] and not request["messages"][0]["content"].startswith("You lead")}
        self.assertEqual(ran, {"correctness", "security"})
        self.assertIn("Reviewers: correctness, security; not called: tests. Only rule handling changed.", self.body)
        self.assertIn("Findings: 2 raised by the reviewers, 1 in the report.", self.body)
        # One finding for the two, on the changed line.
        (comment,) = self.comments
        self.assertEqual((comment["path"], comment["line"]), ("src/rules.py", 3))
        self.assertIn("P1 - Address rules are lost on save", comment["body"])
        self.assertIn("_Raised by correctness, security._", comment["body"])
        self.assertIn("- **correctness**: patch is incorrect", self.body)
        self.assertNotIn("- **orchestrator**: patch is", self.body, "it found nothing itself; this would read as its verdict")
        self.assertEqual(self.status(), "failure")
        self.assertIn("Files read in full: 2/3", self.body)
        self.assertIn("- `README.md` — documentation", self.body)
        # The orchestrator runs on its own model and effort, the reviewers on the policy's.
        self.assertEqual({(r["model"], r["output_config"]["effort"]) for r in self.lead_requests}, {("m-lead", "high")})
        self.assertEqual({(r["model"], r["output_config"]["effort"]) for r in self.model.requests if r not in self.lead_requests}, {("m-1", "low")})
        rows = {row["id"]: row["status"] for row in self.run_row["agents"]}
        self.assertEqual(rows, {"orchestrator": "done", "correctness": "done", "security": "done"})
        self.assertEqual((self.run_row["successful_agents"], self.run_row["total_agents"]), (2, 2))

    def test_no_prompt_carries_the_change_and_every_model_can_open_it(self) -> None:
        self.lead = [[("diff", {})], [call("correctness", paths=["src/rules.py"])], [report([KEEP])]]
        self.assertTrue(self.review())
        prompts = {request["messages"][0]["content"] for request in self.model.requests}
        self.assertEqual(len(prompts), 2)
        for prompt in prompts:
            for part in ("country(rules)", "guard(rules)", "LIMIT = 10", "@@ ", "src/extra.py"):
                self.assertNotIn(part, prompt)
        reviewer = next(prompt for prompt in prompts if not prompt.startswith("You lead"))
        self.assertIn("Look at how rules are saved, correctness.\n\nOpen the whole diff of these files:\n- src/rules.py", reviewer)
        reviewers_turns = [r for r in self.model.requests if r["messages"][0]["content"] == reviewer]
        self.assertEqual([tool["name"] for tool in reviewers_turns[0]["tools"]], ["changed_files", "diff", "read_file", "search", "list_files"])
        self.assertIn("+    payload = country(rules)", results(reviewers_turns[1])[0]["content"])
        self.assertEqual({(entry["who"], entry["tool"]) for entry in self.trace},
                         {("orchestrator", "diff"), ("orchestrator", "run_reviewers"), ("orchestrator", "submit_report"), ("correctness", "diff")})

    def test_a_refuted_p1_neither_blocks_nor_reaches_the_author_but_is_listed(self) -> None:
        self.lead = [[call("correctness")], [report([], [DROP])]]
        self.assertTrue(self.review())
        self.assertEqual((self.comments, self.status()), ([], "success"))
        self.assertIn("<summary>What the orchestrator did not take over as raised: 1 not posted</summary>", self.body)
        self.assertIn("**P1** `src/rules.py:3` (correctness): Rules are lost — _not true of the code_: Address rules never enter "
                      "this list. (`src/rules.py:2`)", self.body)

    def test_a_lowered_p1_is_listed_with_its_reason_even_without_a_line_to_post_it_on(self) -> None:
        lowered = {**KEEP, "priority": 2, "lowered_because": "A retry sends them again.", "line": 900, "existing_code": "not in the diff",
                   "evidence": DROP["evidence"]}
        self.lead = [[call("correctness")], [report([lowered])]]
        self.assertTrue(self.review())
        self.assertEqual((self.comments, self.status()), ([], "success"))
        self.assertIn("did not take over as raised: 1 P0/P1 lowered</summary>", self.body)
        self.assertIn("(correctness): Rules are lost — _posted with a lower priority_: A retry sends them again. (`src/rules.py:2`)", self.body)

    def test_a_long_list_of_what_was_left_out_never_makes_the_body_too_long(self) -> None:
        self.reviewers["correctness"] = [{**GUARD, "title": "[P2] " + "t" * 150} for _ in range(120)]
        left = [{"id": f"correctness#{n}", "why": "minor", "reason": "r" * orc.MAX_REASON_CHARS} for n in range(1, 121)]
        self.lead = [[call("correctness")], [report([], left)]]
        self.assertTrue(self.review())
        self.assertLessEqual(len(self.body), svc.MAX_REVIEW_BODY_CHARS)
        self.assertIn(f"- …and {120 - svc.MAX_LEFT_OUT_SHOWN} more", self.body)
        tight = orc.Report(left=[orc.Left(orc.Raised("a#1", "a", GUARD, 2, False), orc.MINOR, "r")])
        budget = [40]
        self.assertEqual((svc.left_out_section(tight, budget), budget), ([], [40]))

    def test_a_report_that_is_wrong_comes_back_with_what_to_repair(self) -> None:
        def repaired(request):
            (answer,) = results(request)
            self.assertTrue(answer["is_error"])
            self.assertIn("not accounted for", answer["content"])
            self.assertIn("correctness#1", answer["content"])
            return [report([KEEP])]

        self.lead = [[call("correctness")], [report()], repaired]
        self.assertTrue(self.review())
        self.assertEqual(len(self.comments), 1)

    def test_a_finding_the_report_never_settles_is_posted_as_it_was_raised(self) -> None:
        self.lead = [[call("correctness")]] + [[report([], [{**DROP, "evidence": []}])]] * (orc.MAX_REPAIRS + 1)
        self.assertTrue(self.review())
        self.assertIn("P1 - Rules are lost", self.comments[0]["body"])
        self.assertEqual(self.status(), "failure")
        self.assertIn("1 not settled and posted as raised", self.body)

    def test_what_the_orchestrator_finds_itself_blocks_like_a_required_reviewers(self) -> None:
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness")], [report([{**KEEP, "sources": []}])]]
        self.assertTrue(self.review())
        self.assertEqual((len(self.comments), self.status()), (1, "failure"))
        self.assertIn("Findings: none raised by a reviewer, 1 found by the orchestrator, 1 in the report.", self.body)

    def test_a_p1_only_the_orchestrator_says_and_nothing_shows_is_listed_and_blocks_nothing(self) -> None:
        self.reviewers["correctness"] = []
        unproven = report([{**KEEP, "sources": [], "evidence": [{"path": "src/rules.py", "quote": "    never_in_the_file(rules)"}]}])
        self.lead = [[call("correctness")]] + [[unproven]] * (orc.MAX_REPAIRS + 1)
        self.assertTrue(self.review())
        self.assertEqual((self.comments, self.status()), ([], "success"))
        self.assertIn("- **P1** `src/rules.py:3` (orchestrator): Address rules are lost on save — _not proven_:", self.body)

    def test_a_run_that_failed_beside_one_that_answered_stays_open_until_it_is_repeated(self) -> None:
        twice = (orc.RUN_REVIEWERS, {"reviewers": [{"agent": "correctness", "instructions": "a"}, {"agent": "correctness", "instructions": "THE OTHER"}]})
        play = self.play
        broken = True

        def other_part_fails(request):
            if broken and "THE OTHER" in request["messages"][0]["content"]:
                return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}
            return play(request)

        self.model.close()
        self.model = FakeModel(other_part_fails)
        self.addCleanup(self.model.close)
        self.reviewers.update(correctness=[], security=[LOST])

        def told(request):
            self.assertRegex(results(request)[0]["content"], r"correctness(\.2)? failed: what they were asked")
            return [report([{**KEEP, "sources": ["security#1"]}])]

        found = report([{**KEEP, "sources": ["security#1"]}])
        self.lead = [[twice, call("security")], [found], told]
        self.assertTrue(self.review())
        self.assertIn("Reviewers: correctness (2 times, 1 did not finish), security; not called: tests.", self.body)
        self.assertEqual(self.status(), "failure", "a P1 anybody raised fails the check of a required reviewer that did not finish")

        def again(request):
            nonlocal broken
            broken = False
            return [call("correctness")]

        self.lead = [[twice, call("security")], again, [found]]
        self.assertTrue(self.review())
        self.assertIn("Reviewers: correctness (3 times), security; not called: tests.", self.body)
        self.assertEqual(self.status(), "success")

    def test_only_a_required_reviewers_blocker_fails_the_check_unless_it_was_not_called(self) -> None:
        self.reviewers.update(correctness=[], security=[LOST])
        kept = {**KEEP, "sources": ["security#1"]}
        for agents, state in ((("correctness", "security"), "success"), (("security",), "failure")):
            with self.subTest(called=agents):
                self.lead = [[call(*agents)], [report([kept])]]
                self.assertTrue(self.review())
                self.assertEqual(self.status(), state)
                self.assertIn("P1 - Address rules are lost on save", self.comments[0]["body"])

    def test_it_may_review_a_change_alone_but_not_without_opening_it(self) -> None:
        def told(request):
            self.assertIn("nobody has opened the change", results(request)[0]["content"])
            return [("diff", {})]

        self.lead = [[report()], told, [report()]]
        self.assertTrue(self.review())
        self.assertIn("Reviewers: none, the orchestrator reviewed the change itself; not called: correctness, security, tests.", self.body)
        self.assertEqual(self.status(), "success")

    def test_a_file_nobody_opened_is_pointed_out_once_and_then_named_on_the_review(self) -> None:
        def told(request):
            self.assertIn("nobody has opened in full (1): src/extra.py", results(request)[0]["content"])
            return [report()]

        self.reads = [("diff", {"paths": ["src/rules.py"]})]
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness")], [report()], told]
        self.assertTrue(self.review())
        self.assertIn("Files read in full: 1/3 (partial review)", self.body)
        self.assertIn("- `src/extra.py` — nobody opened its whole diff", self.body)
        self.assertNotIn("stacked pull requests", self.body, "its size is not why")

    def test_a_reviewer_that_opened_nothing_has_failed(self) -> None:
        def told(request):
            self.assertIn("agent opened no part of the change", results(request)[0]["content"])
            return [("diff", {}), report()]

        self.reads = []
        self.lead = [[call("security")], told]
        self.assertFalse(self.review(), "the only reviewer called did not review")
        self.assertEqual(self.run_row["stage"], "quorum")

    def test_an_answer_with_findings_nobody_can_read_has_failed(self) -> None:
        self.reviewers.update(security="the token is logged", tests=[LOST, "and more"], correctness=LOST)

        def told(request):
            text = results(request)[0]["content"]
            self.assertEqual(text.count("findings in a shape nobody can read"), 2)
            self.assertIn('"id": "correctness#1"', text, "a single object is a list of one")
            return [report([KEEP])]

        self.lead = [[call("correctness", "security", "tests")], told, [report([KEEP])]]
        self.review(min_successful_agents=1)
        self.assertEqual(len(self.comments), 1)

    def test_a_fallback_model_does_not_inherit_what_the_first_one_opened(self) -> None:
        play = self.play

        def first_model_fails_after_reading(request):
            if request["model"] == "m-1" and turns(request) == 1:
                return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}}
            if request["model"] == "m-2":
                return say(json.dumps({"summary": "looks fine", "findings": []}))  # it opened nothing itself
            return play(request)

        self.play = first_model_fails_after_reading
        self.model.close()
        self.model = FakeModel(first_model_fails_after_reading)
        self.addCleanup(self.model.close)
        self.lead = [[call("security")], [("diff", {}), report()]]
        self.assertFalse(self.review(model_policy={"model": "m-1", "effort": "low", "fallback_models": ["m-2"]}))
        self.assertIn("agent opened no part of the change", str(self.run_row["agents"]))

    def test_a_required_reviewer_that_was_called_and_failed_ends_the_attempt(self) -> None:
        self.reviewers["correctness"] = (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}})
        self.lead = [[call("correctness", "security", "tests")], [("diff", {})], [report()]]
        self.assertFalse(self.review())
        self.assertEqual((self.client.posted, self.run_row["stage"], self.status()), ([], "required", "error"))

    def test_a_failed_reviewer_can_be_called_again(self) -> None:
        self.reviewers["correctness"] = (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}})

        def again(request):
            self.assertIn('"status": "failed"', results(request)[0]["content"])
            self.reviewers["correctness"] = [LOST]
            return [call("correctness")]

        self.lead = [[call("correctness")], again, [report([{**KEEP, "sources": ["correctness.2#1"]}])]]
        self.assertTrue(self.review())
        self.assertEqual({row["id"]: row["status"] for row in self.run_row["agents"]},
                         {"orchestrator": "done", "correctness": "failed", "correctness.2": "done"})
        self.assertIn("Reviewers: correctness (2 times); not called: security, tests.", self.body)

    def test_without_a_report_nothing_is_posted_and_what_the_reviewers_found_is_kept(self) -> None:
        self.lead = [[call("correctness")]]  # then it only talks
        self.assertFalse(self.review())
        self.assertEqual((self.client.posted, self.run_row["stage"], self.status()), ([], "orchestrator", "error"))
        self.assertIn("without a submit_report call that was accepted", self.run_row["error"])
        self.assertEqual([item["agent"] for item in self.run_row["agent_results"]], ["correctness"])

    def test_what_two_runs_of_one_reviewer_found_is_kept_together(self) -> None:
        self.lead = [[(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "correctness", "instructions": "a"}, {"agent": "correctness", "instructions": "b"}]})]]
        self.assertFalse(self.review())
        (kept,) = self.run_row["agent_results"]
        # The policy's model took over from the one that only talked, and called two more.
        self.assertEqual((kept["agent"], len(kept["findings"])), ("correctness", 4))

    def test_a_status_never_says_a_reviewer_passed_that_was_not_called(self) -> None:
        self.lead = [[call("tests")], [report()]]
        self.assertTrue(self.review())
        (text,) = [text for name, state, text in self.client.statuses if name.endswith("required/main") and state == "success"]
        self.assertEqual(text, "no P0/P1 finding; the orchestrator did not call correctness")

    def test_a_retry_remembers_that_a_run_of_a_reviewer_had_failed(self) -> None:
        def reuse(head, base):
            # The commits of each review of this test are new ones; the kept results are for these.
            return {"run_id": "r0", "head_sha": head, "results": {item["agent"]: {**item, svc.REVIEWED_BASE_KEY: base} for item in kept}}

        self.reviewers.update(correctness=[], security=[LOST])
        twice = (orc.RUN_REVIEWERS, {"reviewers": [
            {"agent": "correctness", "instructions": "a"}, {"agent": "correctness", "instructions": "THE OTHER", "paths": ["src/extra.py"]}]})
        play = self.play
        self.model.close()
        self.model = FakeModel(lambda request: (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no"}})
                               if "THE OTHER" in request["messages"][0]["content"] else play(request))
        self.addCleanup(self.model.close)
        self.lead = [[twice, call("security")]]  # then it hands in no report
        self.assertFalse(self.review(min_successful_agents=1, model_policy={"model": "m-1", "effort": "low", "fallback_models": []},
                                     orchestrator={"model": "", "effort": "high"}))
        kept = list(self.run_row["agent_results"])
        self.assertEqual({item["agent"]: item.get(review_session.UNFINISHED) for item in kept}, {"correctness": ["src/extra.py"], "security": None})
        found = report([{**KEEP, "sources": ["security#1"]}])
        self.lead = [[(orc.REVIEW_STATUS, {}), ("diff", {})], [found], [found]]
        self.assertTrue(self.review(reuse=reuse, min_successful_agents=1))
        self.assertIn("another run of it failed there", json.dumps(self.lead_requests[-1]["messages"]))
        self.assertEqual(self.status(), "failure", "a required reviewer still has files to read")
        self.reads = [("diff", {"paths": ["src/extra.py"]})]
        self.lead = [[call("correctness", paths=["src/extra.py"]), ("diff", {})], [found]]
        self.assertTrue(self.review(reuse=reuse, min_successful_agents=1))
        self.assertEqual(self.status(), "success", "the files of the failed run were read, and no others need to be")

    def test_every_run_counts_in_the_tokens(self) -> None:
        self.lead = [[call("correctness"), call("correctness")], [report([{**KEEP, "sources": ["correctness#1", "correctness.2#1"]}])]]
        self.assertTrue(self.review())
        # Three turns of the orchestrator's two, and two turns each of the reviewer's two runs.
        self.assertIn("in 60 / out 12 (3/3 runner invocations reported usage)", self.body)

    def test_a_softened_or_unplaced_blocker_is_never_approved(self) -> None:
        trusted = {"approval": {"enabled": True, "trusted_authors": ["x"]}, "review_scope": {"exclude_categories": []}}
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness")], [report()]]
        self.assertTrue(self.review(**trusted))
        self.assertEqual(self.client.posted[-1][2], "APPROVE", "the control")
        self.lead = [[call("correctness")], [report()]]
        summary: list = []
        with mock.patch.object(svc, "run_executive_summary_agent", lambda *args, **kwargs: summary.append(1)), \
             mock.patch.object(_Client, "get_pr", lambda client, number: {
                 **client.pr, "base": {**client.pr["base"], **({"sha": "f" * 40} if summary else {})}}):
            self.assertTrue(self.review(**trusted, executive_summary={"enabled": True}))
        self.assertEqual((summary, self.client.posted[-1][2]), ([1], "COMMENT"), "a parent landed while the last model ran")
        reads: list = []

        def unreadable_once(client, number):
            reads.append(1)
            if len(reads) == 1:
                raise svc.ServiceError("GitHub API GET failed: 502")
            return client.pr

        self.lead = [[call("correctness")], [report()]]
        with mock.patch.object(_Client, "get_pr", unreadable_once):
            self.assertTrue(self.review(**trusted))
        self.assertEqual(self.client.posted[-1][2], "COMMENT", "the base was never confirmed for the list that was reviewed")
        listings: list = []
        real = _Client.list_files

        def base_moves_during_the_last_list(client, number):
            listings.append(1)
            if len(listings) == 2:
                client.pr = {**client.pr, "base": {**client.pr["base"], "sha": "f" * 40}}
            return real(client, number)

        def another_patch(client, number):
            listings.append(1)
            return [*real(client, number)[:-1], {**PATCHES[-1], "patch": PATCHES[-1]["patch"] + " // 2"}] if len(listings) == 2 else real(client, number)

        def retargeted(client, number):
            listings.append(1)
            if len(listings) == 2:
                client.pr = {**client.pr, "base": {**client.pr["base"], "ref": "release"}}
            return real(client, number)

        for change in (base_moves_during_the_last_list, another_patch, retargeted):
            with self.subTest(change=change.__name__), mock.patch.object(_Client, "list_files", change):
                listings.clear()
                self.lead = [[call("correctness")], [report()]]
                self.assertTrue(self.review(**trusted))
                self.assertEqual((len(listings), self.client.posted[-1][2]), (2, "COMMENT"))
        self.lead = [[call("correctness")], [report()]]
        with mock.patch.object(svc.review_scope, "instructs_reviews", side_effect=[False, True, False]):
            self.assertTrue(self.review(**trusted))
        self.assertEqual(self.client.posted[-1][2], "COMMENT", "what later reviews are told is approved by a person")
        self.lead = [[call("correctness")], [report()], [report()]]
        with mock.patch.dict(PATCHES[1], {"additions": 7}):
            self.assertTrue(self.review(**trusted))
        self.assertEqual(self.client.posted[-1][2], "COMMENT", "the list is of another diff")
        elsewhere = {**KEEP, "sources": [], "line": 900, "existing_code": "guard(rules) is gone"}
        for raised, answer in (([], report([elsewhere])), ([LOST], report([], [DROP])),
                               ([LOST], report([{**KEEP, "priority": 2, "lowered_because": "x", "evidence": DROP["evidence"]}]))):
            with self.subTest(answer=answer):
                self.reviewers["correctness"] = raised
                self.lead = [[call("correctness")], [answer]]
                self.assertTrue(self.review(required=(), **trusted))
                self.assertEqual(self.client.posted[-1][2], "COMMENT")

    def test_a_base_that_moves_while_the_files_are_listed_has_them_listed_again(self) -> None:
        def client(*bases, head="h"):
            return mock.Mock(repo="o/r", list_files=mock.Mock(side_effect=[["first"], ["second"], ["third"]]),
                             get_pr=mock.Mock(side_effect=[{"base": base, "head": {"sha": head}} for base in bases]))

        pr = {"base": {"sha": "a", "ref": "main"}, "head": {"sha": "h"}}
        at = lambda sha, ref="main": {"sha": sha, "ref": ref}
        self.assertEqual(svc.list_files_of_base(client(at("a")), pr, 1), (["first"], "a", True))
        self.assertEqual(svc.list_files_of_base(client(at("b"), at("b")), pr, 1), (["second"], "b", True))
        self.assertEqual(svc.list_files_of_base(client(), pr, 1), (["first"], "a", False), "it could not be read again")
        live = at("a")

        def listing(number):  # the base moves while the first list is on its way
            old, live["sha"] = live["sha"] == "a", "b"
            return ["old"] if old else ["new"]

        moving = mock.Mock(repo="o/r", list_files=listing, get_pr=lambda number: {"base": dict(live), "head": {"sha": "h"}})
        self.assertEqual(svc.list_files_of_base(moving, pr, 1), (["new"], "b", True))
        for bases, why in (([at("b"), at("c"), at("d")], "moved 3 times"), ([at("a", "release")], "retargeted to release")):
            with self.assertRaisesRegex(svc.ServiceError, why):
                svc.list_files_of_base(client(*bases), pr, 1)
        with self.assertRaisesRegex(svc.ServiceError, "got a new commit"):
            svc.list_files_of_base(client(at("b"), head="h2"), pr, 1)
        ours = {**pr, "base": {**pr["base"], "repo": {"id": 7}}}
        self.assertTrue(svc.list_files_of_base(client({**at("a"), "repo": {"id": 7}}), ours, 1)[2])
        with self.assertRaisesRegex(svc.ServiceError, "o/r is another repository now"):
            svc.list_files_of_base(client({**at("a"), "repo": {"id": 8}}), ours, 1)

    def test_a_secrets_rename_that_only_github_sees_is_hidden_from_the_models(self) -> None:
        def told(request):
            self.assertEqual([block.get("is_error") for block in results(request)], [True, None])
            self.assertIn("secret path", results(request)[0]["content"])
            self.assertNotIn("KEY", results(request)[1]["content"])
            return [report()]

        listed = [*PATCHES, {"filename": ".env", "previous_filename": "notes.txt", "status": "renamed", "additions": 0, "deletions": 0}]
        self.lead = [[("read_file", {"path": "notes.txt", "side": "before"}), ("diff", {})], told, [report()]]
        with mock.patch.dict(BEFORE, {"notes.txt": "KEY=1\n"}), mock.patch.dict(AFTER, {"notes.txt": None}), \
             mock.patch(f"{__name__}.PATCHES", listed):
            self.assertTrue(self.review())

    def test_a_command_shared_with_the_reviewers_finds_its_file_in_a_run_without_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = {"command": ["/bin/cat", "{mcp_config}"]}
            run = svc.run_model("summary", "p", runner, Path(tmp), Path(tmp), "o/r", {"number": 1}, contract="text", timeout=30)
            self.assertEqual((run.failure, json.loads(run.answer)), ("", {"mcpServers": {}}))
            # The executive summary renders the command by itself.
            with mock.patch.object(svc, "run_command", return_value=mock.Mock(returncode=0, stdout="{}", stderr="")) as ran:
                svc.run_executive_summary_agent({"agent_runner": runner, "executive_summary": {"enabled": True, "prompt_path": str(ROOT / "agents/executive-summary.md")}},
                                                Path(tmp), Path(tmp), "o/r", {"number": 1}, [], [], [])
            self.assertEqual(json.loads(Path(ran.call_args.args[0][1]).read_text(encoding="utf-8")), {"mcpServers": {}})

    def test_a_list_of_another_diff_than_the_clones_is_not_covered_by_reading_the_clone(self) -> None:
        self.lead = [[("diff", {})], [report()]]
        with mock.patch.dict(PATCHES[1], {"additions": 7}):
            self.assertTrue(self.review())
        self.assertIn("- `src/extra.py` — nobody opened its whole diff", self.body)
        self.assertTrue(any("not the same change in GitHub's list" in line for line in self.logged))
        self.reviewers["correctness"] = []
        self.lead = [[call("correctness"), ("diff", {"paths": ["README.md"]})], [report()], [report()]]
        real, seen = svc.ReviewEvidence, []
        with mock.patch.dict(PATCHES[1], {"additions": 7}), \
             mock.patch.object(svc, "ReviewEvidence", lambda **fields: seen.append(fields["seen"]) or real(**fields)):
            self.assertTrue(self.review())
        self.assertEqual(seen, [{"correctness": {"src/rules.py"}, orc.ID: set()}],
                         "neither that file nor one outside the review settles an earlier thread")

    def test_a_retry_hands_over_what_an_earlier_attempt_found(self) -> None:
        def reuse(head, base):
            scoped = [item for item in PATCHES if item["filename"] != "README.md"]
            return {"run_id": "r0", "head_sha": head, "results": {"correctness": {
                "agent": "correctness", "summary": "kept", "findings": [LOST], svc.REVIEWED_BASE_KEY: base,
                svc.REVIEWED_DIFF_KEY: svc.review_diff_fingerprint(scoped)}}}

        def told(request):
            self.assertIn("answered in an earlier try on this commit", results(request)[0]["content"])
            self.assertIn('"id": "correctness#1"', results(request)[0]["content"])
            return [("diff", {})]

        self.lead = [[(orc.REVIEW_STATUS, {})], told, [report([KEEP])]]
        self.assertTrue(self.review(reuse=reuse))
        self.assertEqual(len(self.model.requests), len(self.lead_requests), "no reviewer ran again")
        self.assertEqual(len(self.comments), 1)


class SessionTest(unittest.TestCase):
    """What the orchestrator's tools refuse, without a model."""

    def session(self, **options) -> review_session.ReviewSession:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base, head = make_change(Path(tmp.name) / "repo", BEFORE, AFTER)
        self.ran: list = []

        def run(call_, tools, seconds):
            self.ran.append((call_.name, seconds))
            return {"agent": call_.agent, "summary": "ok", "findings": [LOST]}

        session = review_session.ReviewSession(
            review_tools.Change(Path(tmp.name) / "repo", base, head), [{"id": "a", "about": "A"}, {"id": "b", "about": "B"}], run,
            in_review=["src/rules.py"], priority_of=svc.extract_priority, is_blocking=svc.raw_finding_is_p0_p1, **options)
        self.addCleanup(session.close)
        session.connect_orchestrator(options.pop("seconds", 10 ** 6))
        return session

    def test_bad_calls_say_why_and_run_nobody(self) -> None:
        session = self.session(max_runs=2)
        for args, why in (
            ({}, "at least one entry"), ({"reviewers": [{"agent": "x", "instructions": "i"}]}, "you may call a, b"),
            ({"reviewers": [{"agent": "a"}]}, "write its instructions"), ({"reviewers": [3]}, "there is no reviewer"),
            ({"reviewers": [{"agent": "a", "instructions": "i", "paths": "src"}]}, "paths is a list"),
            ({"reviewers": [{"agent": "a", "instructions": "i"}] * 3}, "2 calls are left"),
        ):
            with self.subTest(args=args):
                text, failed = session.call(orc.RUN_REVIEWERS, args)
                self.assertTrue(failed)
                self.assertIn(why, text)
        self.assertEqual(self.ran, [])

    def test_runs_are_numbered_and_leave_time_for_the_report(self) -> None:
        session = self.session()
        session._deadline = time.monotonic() + review_session.REPORT_RESERVE_SECONDS + 300
        text, failed = session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}] * 2 + [{"agent": "b", "instructions": "i"}]})
        self.assertFalse(failed)
        self.assertEqual({item["id"] for run in json.loads(text.split("\n\n")[0]) for item in run["findings"]}, {"a#1", "a.2#1", "b#1"})
        self.assertTrue(all(200 < seconds <= 300 for _, seconds in self.ran), self.ran)
        self.assertIn("nobody has opened in full (1): src/rules.py", text)
        session._deadline = time.monotonic() + review_session.REPORT_RESERVE_SECONDS + 10
        self.assertIn("no time left", session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})[0])

    def test_without_reviewers_the_tool_is_not_offered(self) -> None:
        self.assertNotIn(orc.RUN_REVIEWERS, [tool["name"] for tool in orc.tool_definitions([])])
        self.assertIn(orc.RUN_REVIEWERS, [tool["name"] for tool in orc.tool_definitions(["a"])])

    def test_what_a_reviewer_opened_in_part_was_opened(self) -> None:
        session = self.session()

        def run(call_, tools, seconds):
            tools.reader.call("read_file", {"path": "src/rules.py"})  # a changed file, but not its diff
            return {"agent": call_.agent, "summary": "ok", "findings": []}

        session._run_reviewer = run
        session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})
        text, failed = session.call(orc.SUBMIT_REPORT, report()[1])
        self.assertTrue(failed)
        self.assertIn("nobody has opened in full (1): src/rules.py", text)
        self.assertEqual(session.call(orc.SUBMIT_REPORT, report()[1]), ("accepted", False))

    def test_a_failed_assignment_is_made_up_for_by_who_opens_its_files(self) -> None:
        session = self.session()
        session._in_review = ("src/rules.py", "src/extra.py", "README.md")

        def run(call_, tools, seconds):
            if call_.instructions == "fail":
                return {"agent": call_.agent, "summary": "s", "findings": [], "error": "timeout"}
            if call_.instructions == "open":
                tools.reader.call("diff", {"paths": list(call_.paths)})
            return {"agent": call_.agent, "summary": "s", "findings": []}

        session._run_reviewer = run

        def ask(instructions, *paths):
            self.answer = session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": instructions, "paths": list(paths)}]})[0]
            return [run.name for run in session.failed_runs()]

        self.assertEqual(ask("fail", "src/rules.py", "src/extra.py"), ["a"])
        self.assertEqual(ask("open", "README.md"), ["a"], "another assignment")
        self.assertEqual(ask("open", "src/rules.py"), ["a"], "half of it")
        self.assertNotIn("did_not_open_in_full", self.answer)
        self.assertEqual(ask("answer unseen", "src/extra.py"), ["a"], "asked to, but it opened nothing")
        self.assertIn('"did_not_open_in_full": [\n   "src/extra.py"', self.answer)
        self.assertEqual(ask("open", "./src/extra.py"), [])
        self.assertEqual(ask("fail"), ["a.6"])
        self.assertIn('"was_asked": "fail"', self.answer)
        self.assertEqual(ask("open", "src/rules.py", "README.md"), ["a.6"], "it was asked about every file")
        self.assertEqual(ask("open"), [])

    def test_a_glob_in_an_assignment_stands_for_its_files(self) -> None:
        session = self.session()
        session._in_review = ("src/rules.py", "src/extra.py", "README.md")
        session._run_reviewer = lambda run, tools, seconds: (
            tools.reader.call("diff", {"paths": ["src/rules.py"]}), {"agent": run.agent, "summary": "s", "findings": []})[1]
        text, _ = session.call(orc.RUN_REVIEWERS, {"reviewers": [
            {"agent": "a", "instructions": "i", "paths": ["src/*.py", "src/rules.py", "docs/outside.md"]}]})
        self.assertEqual(session.runs[0].paths, ("src/rules.py", "src/extra.py", "docs/outside.md"))
        self.assertIn('"did_not_open_in_full": [\n   "src/extra.py"\n  ]', text)

    def test_an_assignment_that_is_too_large_is_refused_and_not_cut(self) -> None:
        session = self.session()
        session._in_review = tuple(f"src/f{n}.py" for n in range(201))
        for paths, why in ((["src/*.py"], "that is 201 files, one call takes 200"), ([f"{n}*" for n in range(21)], "more than 20 globs"),
                           (["src/f1.py", "lib/*.py"], "lib/*.py matches no file under review"), (["{a,b}" * 7], "more than 64 patterns")):
            text, failed = session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i", "paths": paths}]})
            self.assertTrue(failed)
            self.assertIn(why, text)
        self.assertEqual((self.ran, session.runs), ([], []))
        session._in_review = tuple(f"app/[locale]/p{n}.tsx" for n in range(30))
        self.assertFalse(session.call(orc.RUN_REVIEWERS, {"reviewers": [
            {"agent": "a", "instructions": "i", "paths": list(session._in_review)}]})[1], "these are names, not globs")
        for there in (review_tools.AFTER, review_tools.BEFORE):
            with mock.patch.object(session.change, "paths", lambda side=review_tools.AFTER: ["app/[id]/page.tsx"] if side == there else []):
                self.assertEqual(session._files_of(["app/[id]/page.tsx"] * 3), ["app/[id]/page.tsx"], "also of a file outside the review")
        with self.assertRaisesRegex(review_tools.ToolError, "more than 400 paths"):
            session._files_of(["x"] * 401)

    def test_a_reviewer_that_cannot_start_any_more_has_failed_and_is_not_waited_for(self) -> None:
        told: list = []
        session = self.session(on_change=lambda runs: told.append([(run.name, run.failed) for run in runs]))
        session._one(late := session._new_run("a"), time.monotonic() + review_session.MIN_REVIEWER_SECONDS - 5)
        self.assertEqual((late.failed, self.ran), (True, []))
        queued: list = []

        def no_thread(work, *args):
            queued.append((work, args))  # as the executor does: it is in the queue before the thread is asked for
            raise RuntimeError("can't start new thread")

        with mock.patch.object(session._pool, "submit", no_thread):
            text, failed = session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "b", "instructions": "i"}]})
        self.assertFalse(failed)
        self.assertIn("could not be started", text)
        self.assertEqual(told[-1], [("b", True)], "and it is shown as failed, not as running")
        for work, args in queued:
            work(*args)  # another worker comes by later
        self.assertEqual(self.ran, [], "what was given up on does not run after all")
        session.call("diff", {})
        self.assertNotIn("still at work", session.call(orc.SUBMIT_REPORT, report()[1])[0])

    def test_a_reviewer_taken_by_a_worker_although_its_submission_failed_is_waited_for(self) -> None:
        session = self.session()
        submit, started, failed, release = session._pool.submit, threading.Event(), threading.Event(), threading.Event()

        def run(call_, tools, seconds):
            started.set()
            release.wait(20)
            return {"agent": call_.agent, "summary": "ok", "findings": [LOST]}

        def taken_then_failed(*args):
            submit(*args)
            started.wait(20)
            failed.set()
            raise RuntimeError("can't start new thread")

        session._run_reviewer = run
        answers: list = []
        with mock.patch.object(session._pool, "submit", taken_then_failed):
            caller = threading.Thread(target=lambda: answers.append(
                session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})))
            caller.start()
            self.assertTrue(failed.wait(20))
            caller.join(0.3)
            self.assertEqual((caller.is_alive(), answers), (True, []), "it waits for the reviewer at work")
            release.set()
            caller.join(20)
        self.assertIn('"id": "a#1"', answers[0][0])

    def test_two_calls_at_once_share_the_calls_that_are_left(self) -> None:
        session = self.session(max_runs=1)
        real, first = session._files_of, [True]

        def files_of(paths):
            if first.pop() if first else False:  # the other call comes while this one is being worked out
                session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "b", "instructions": "i"}]})
            return real(paths)

        session._files_of = files_of
        text, failed = session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})
        self.assertEqual((failed, [run.name for run in session.runs]), (True, ["b"]))
        self.assertIn("0 calls are left", text)

    def test_what_a_failed_run_leaves_open_shrinks_with_what_is_read_since(self) -> None:
        session = self.session(kept=[{"agent": "a", "summary": "s", "findings": [], review_session.UNFINISHED: ["src/rules.py", "src/extra.py"]}])
        session._in_review = ("src/rules.py", "src/extra.py")
        session._run_reviewer = lambda run, tools, seconds: (
            tools.reader.call("diff", {"paths": list(run.paths)}), {"agent": run.agent, "summary": "s", "findings": []})[1]
        self.assertEqual(session.unfinished(), {"a": ["src/extra.py", "src/rules.py"]})
        session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i", "paths": ["src/rules.py"]}]})
        self.assertEqual(session.unfinished(), {"a": ["src/extra.py"]})
        self.assertIn('"did_not_open_in_full": [\n   "src/extra.py"\n  ]', session.status())
        session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i", "paths": ["src/extra.py"]}]})
        self.assertEqual((session.unfinished(), session.failed_runs()), ({}, []))
        self.assertNotIn("another run of it failed", session.status())

    def test_a_repository_that_cannot_be_read_just_now_settles_nothing(self) -> None:
        session = self.session()
        session.call("diff", {})
        with mock.patch.object(session.change, "file_text", side_effect=review_tools.GitTimeout("slow")):
            for _ in range(orc.MAX_REPAIRS + 2):
                text, failed = session.call(orc.SUBMIT_REPORT, report([{**KEEP, "sources": []}])[1])
                self.assertTrue(failed)
                self.assertIn("could not be read", text)
        self.assertEqual((session.repairs, session.call(orc.SUBMIT_REPORT, report([{**KEEP, "sources": []}])[1])), (0, ("accepted", False)))

    def test_nothing_is_shown_once_the_review_is_over(self) -> None:
        shown: list = []
        session = self.session(on_change=shown.append)
        session.close()
        session._tell([])
        self.assertEqual(shown, [])

    def test_an_answer_that_is_no_report_is_never_accepted(self) -> None:
        session = self.session()
        session.call("diff", {})
        for _ in range(orc.MAX_REPAIRS + 3):
            text, failed = session.call(orc.SUBMIT_REPORT, {"summary": "fine"})
            self.assertTrue(failed)
            self.assertIn("findings must be a list", text)
        self.assertIsNone(session.report)
        self.assertEqual(session.call(orc.SUBMIT_REPORT, report()[1]), ("accepted", False))

    def test_what_a_failed_run_saw_resolves_no_thread(self) -> None:
        session = self.session()

        def run(call_, tools, seconds):
            tools.reader.call("diff", {"paths": list(call_.paths)})
            return {"agent": call_.agent, "summary": "s", "findings": [], **({"error": "timeout"} if call_.instructions == "fail" else {})}

        session._run_reviewer = run
        session.call(orc.RUN_REVIEWERS, {"reviewers": [
            {"agent": "a", "instructions": "fail", "paths": ["src/rules.py"]}, {"agent": "a", "instructions": "ok", "paths": ["src/extra.py"]}]})
        self.assertEqual(session.read_by()["a"], {"src/extra.py"})

    def test_two_reviewers_read_what_does_not_fit_one(self) -> None:
        session = self.session(max_diff_chars=330)
        session._in_review = ("src/rules.py", "src/extra.py")
        session._run_reviewer = lambda run, tools, seconds: (
            tools.reader.call("diff", {"paths": list(run.paths)}), {"agent": run.agent, "summary": "s", "findings": []})[1]
        session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})
        self.assertNotEqual(review_tools.unread(session._in_review, session.coverage), [])
        session.call(orc.RUN_REVIEWERS, {"reviewers": [
            {"agent": agent, "instructions": "i", "paths": [path]} for agent, path in (("a", "src/rules.py"), ("b", "src/extra.py"))]})
        self.assertEqual(review_tools.unread(session._in_review, session.coverage), [])

    def test_results_of_an_earlier_attempt_use_up_no_call(self) -> None:
        session = self.session(max_runs=1, kept=[{"agent": "a", "summary": "kept", "findings": []}])
        self.assertIn("Calls left: 1", session.status())
        self.assertFalse(session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})[1])
        self.assertIn("0 calls are left", session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})[0])

    def test_after_the_report_the_review_is_over(self) -> None:
        session = self.session()
        session.call("diff", {})
        self.assertEqual(session.call(orc.SUBMIT_REPORT, report()[1]), ("accepted", False))
        self.assertTrue(session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})[1])

    def test_a_failing_progress_update_or_trace_costs_no_answer(self) -> None:
        failing = mock.Mock(side_effect=OSError("disk full"))
        session = self.session(on_change=failing, trace=failing)
        self.assertEqual(session._traced("x", lambda name, args: ("done", False))("t", {}), ("done", False))
        text, failed = session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})
        self.assertFalse(failed)
        self.assertIn('"id": "a#1"', text)

    def test_a_reviewer_that_raises_costs_only_itself(self) -> None:
        session = self.session()
        session._run_reviewer = mock.Mock(side_effect=RuntimeError("broken"))
        text, failed = session.call(orc.RUN_REVIEWERS, {"reviewers": [{"agent": "a", "instructions": "i"}]})
        self.assertFalse(failed)
        self.assertIn('"status": "failed"', text)
        self.assertIn("error", session.results()[0])


if __name__ == "__main__":
    unittest.main()
