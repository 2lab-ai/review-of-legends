"""Reviewers the orchestrator makes: what one may be, when it is registered, and that it runs like any other."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import made_reviewers as made
from code_review_service import orchestrator as orc
from code_review_service import service as svc
from code_review_service.dashboard_store import DashboardStore
from tests import test_orchestrated_review as review_tests
from tests.test_orchestrated_review import LOST, Review, call, report

INSTRUCTIONS = "FOCUS OF rule-order.\n\nRules are sent in the order of mode, address, country. Check that every caller of send() keeps it."
NEW = {"id": "rule-order", "subject": "Whether rules are sent in the order the device needs", "instructions": INSTRUCTIONS, "keep": True,
       "why": "Nobody on the list knows the order."}
KEPT = {"id": "wire-format", "subject": "The wire format", "instructions": "FOCUS OF wire-format.\n\n" + "Look at bytes. " * 10, "enabled": True, "pr": 12}


class RosterTest(unittest.TestCase):
    def roster(self, **more) -> made.Roster:
        self.told: list = []
        return made.Roster([KEPT], [made.Reviewer("money", "Amounts", "Look at amounts.", made.OWN)], ["correctness", "security"],
                           on_made=self.told.append, **more)

    def test_the_list_says_where_each_one_comes_from(self) -> None:
        self.assertEqual({item.id: item.about() for item in self.roster().reviewers}, {
            "money": "Amounts (the repository's own, .rol/reviewers/money.md)", "wire-format": "The wire format (kept from an earlier review, #12)"})

    def test_a_made_one_can_be_called_and_is_registered_only_with_keep(self) -> None:
        roster = self.roster()
        self.assertEqual(roster.call("create_reviewer", NEW), ("rule-order can be called now; it is registered for later reviews when this one is posted", False))
        self.assertIn("in this review only", roster.call("create_reviewer", {**NEW, "id": "once", "keep": False})[0])
        self.assertEqual([item.id for item in self.told], ["rule-order", "once"])
        self.assertEqual(roster.edits(), [{"id": "rule-order", "subject": NEW["subject"], "instructions": INSTRUCTIONS, "why": NEW["why"]}])
        self.assertEqual(made.made_lines(roster)[1:], [
            "- `rule-order`: Whether rules are sent in the order the device needs. It is kept for later reviews of this repository.",
            "- `once`: Whether rules are sent in the order the device needs. For this review only."])

    def test_a_fork_can_have_one_made_but_not_registered(self) -> None:
        roster = self.roster(read_only="the pull request comes from a fork")
        self.assertEqual([tool["name"] for tool in roster.definitions()], ["create_reviewer"])
        text, failed = roster.call("create_reviewer", NEW)
        self.assertEqual((text, failed), ("rule-order can be called now, in this review only: the pull request comes from a fork", False))
        self.assertEqual(roster.edits(), [])
        self.assertTrue(roster.call("retire_reviewer", {"id": "wire-format", "why": "x"})[1])

    def test_what_is_refused(self) -> None:
        for change, said in (({"id": "Rule Order"}, "lower-case"), ({"id": "../x"}, "lower-case"), ({"id": "9x"}, "begins with a letter"),
                             ({"id": "security"}, "configured reviewer"), ({"id": "orchestrator"}, "configured reviewer"), ({"id": "checking"}, "part of the review"),
                             ({"id": "money"}, "repository's own"), ({"subject": ""}, "subject"), ({"subject": "x" * 201}, "subject"),
                             ({"instructions": "Look."}, "80 to 6000"), ({"instructions": "x" * 6001}, "80 to 6000"), ({"why": " "}, "say why"),
                             ({"instructions": INSTRUCTIONS + " token: ghp_" + "a" * 36}, "credential")):
            with self.subTest(change=change):
                roster = self.roster()
                text, failed = roster.call("create_reviewer", {**NEW, **change})
                self.assertTrue(failed)
                self.assertIn(said, text)
                self.assertEqual((self.told, roster.edits()), ([], []))

    def test_three_in_a_review_and_twelve_kept(self) -> None:
        roster = self.roster()
        for number in range(3):
            self.assertFalse(roster.call("create_reviewer", {**NEW, "id": f"r{number}"})[1])
        self.assertIn("at most 3", roster.call("create_reviewer", {**NEW, "id": "r3"})[0])
        self.assertFalse(roster.call("create_reviewer", {**NEW, "id": "r1", "subject": "Better"})[1], "one can be improved")
        full = made.Roster([{**KEPT, "id": f"k{number}"} for number in range(made.MAX_KEPT)])
        self.assertIn("retire one first", full.call("create_reviewer", NEW)[0])
        self.assertFalse(full.call("create_reviewer", {**NEW, "keep": False})[1])
        self.assertFalse(full.call("retire_reviewer", {"id": "k1", "why": "Finds nothing."})[1])
        self.assertFalse(full.call("create_reviewer", {**NEW, "id": "other"})[1])
        self.assertNotIn("k1", [item.id for item in full.reviewers])

    def test_one_an_admin_switched_off_stays_off(self) -> None:
        roster = made.Roster([{**KEPT, "enabled": False}])
        self.assertEqual(roster.reviewers, [])
        self.assertIn("switched off by an admin", roster.call("create_reviewer", {**NEW, "id": "wire-format"})[0])

    def test_the_repositorys_own_files(self) -> None:
        found, notes = made.own_reviewers({
            ".rol/reviewers/money.md": "# Amounts\n\nCents, never floats.", ".rol/reviewers/security.md": "x", ".rol/reviewers/Bad.md": "x",
            ".rol/reviewers/empty.md": "\n", ".rol/orchestrator.md": "x"}, ["security"])
        self.assertEqual([(item.id, item.subject, item.origin) for item in found], [("money", "Amounts", "own")])
        self.assertEqual(len(notes), 3)

    def test_a_configured_name_wins_over_a_kept_one(self) -> None:
        self.assertEqual(made.Roster([KEPT], taken=["wire-format"]).reviewers, [])


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = DashboardStore(Path(folder.name) / "d.sqlite3")

    def test_registering_using_switching_off_and_removing(self) -> None:
        edit = {key: NEW[key] for key in ("id", "subject", "instructions", "why")}
        self.assertEqual(self.store.write_reviewers("Acme-Corp/App", [edit], "orchestrator", 12, pr=7), ["rule-order"])
        self.store.write_reviewers("acme-corp/app", [], "orchestrator", 12, used=["rule-order", "gone"])
        (row,) = self.store.repo_reviewers("acme-corp/APP")
        self.assertEqual((row["enabled"], row["pr"], row["uses"], row["instructions"]), (True, 7, 1, INSTRUCTIONS))
        self.store.write_reviewers("acme-corp/app", [{"id": "rule-order", "enabled": False}], "owner@company.example", 12)
        self.assertFalse(self.store.repo_reviewers("acme-corp/app")[0]["enabled"])
        self.assertEqual(self.store.write_reviewers("acme-corp/app", [{**edit, "id": "second"}], "orchestrator", 1), [], "there is room for one")
        self.store.write_reviewers("acme-corp/app", [{"id": "rule-order", "delete": True}], "owner@company.example", 12)
        self.assertEqual(self.store.repo_reviewers("acme-corp/app"), [])
        self.assertEqual([row["action"] for row in self.store.memory_log("acme-corp/app")], ["deleted", "switched off", "added"])


class InTheReviewTest(Review):
    def setUp(self) -> None:
        super().setUp()
        self.reviewers.update({"rule-order": [LOST], "wire-format": [], "money": []})
        self.kept: list = []
        self.files: dict = {}
        self.head = "owner/repo"

    def review(self, *args, **config):
        store = review_tests.FakeStore()
        store.reviewers["owner/repo"] = list(self.kept)
        original, extra = svc.review_pr, ("rule-order", "wire-format", "money")

        def inside(client, given, path, pr, *more, **kwargs):
            pr["head"]["repo"], pr["base"]["repo"] = {"full_name": self.head}, {"full_name": "owner/repo"}
            given["agents"] = [agent for agent in given["agents"] if agent["id"] not in extra]
            return original(client, given, path, pr, *more, **kwargs)

        with mock.patch.object(svc, "review_pr", inside), mock.patch.object(review_tests, "FakeStore", lambda: store), \
             mock.patch.object(review_tests, "BEFORE", {**review_tests.BEFORE, **self.files}), \
             mock.patch.object(review_tests, "AFTER", {**review_tests.AFTER, **self.files}):
            return super().review(*args, **config)

    def test_one_is_made_called_and_registered(self) -> None:
        finding = {**review_tests.KEEP, "sources": ["rule-order#1"]}
        self.lead = [[("diff", {})], [("create_reviewer", NEW)], [(orc.REVIEW_STATUS, {})], [call("correctness", "rule-order")], [report([finding, {
            **review_tests.KEEP, "sources": ["correctness#1"], "title": "Also raised"}])]]
        self.assertTrue(self.review())
        ran = [r for r in self.model.requests if "FOCUS OF rule-order." in r["messages"][0]["content"] and r not in self.lead_requests]
        self.assertTrue(ran)
        self.assertEqual({r["model"] for r in ran}, {"m-1"}, "it runs on the reviewers' model")
        self.assertEqual([tool["name"] for tool in ran[0]["tools"]], ["changed_files", "diff", "read_file", "search", "list_files"])
        self.assertIn("Return only valid JSON matching this schema", ran[0]["messages"][0]["content"].split("FOCUS OF rule-order.")[1])
        self.assertIn("Reviewers: correctness, rule-order; not called: security, tests.", self.body)
        self.assertIn("- `rule-order`: Whether rules are sent in the order the device needs. It is kept for later reviews", self.body)
        self.assertIn("**rule-order · P1 · Address rules are lost on save**", self.comments[0]["body"])
        ((repo, (edit,), number, used),) = self.store.reviewer_writes
        self.assertEqual((repo, edit["id"], number, used), ("owner/repo", "rule-order", 3, []))
        self.assertIn("rule-order", {row["id"] for row in self.run_row["agents"]})

    def test_a_kept_one_and_the_repositorys_own_are_offered(self) -> None:
        self.kept = [KEPT]
        self.files = {".rol/reviewers/money.md": "# Amounts\n\nFOCUS OF money. Cents, never floats.\n"}
        seen = []
        self.lead = [[("diff", {}), (orc.REVIEW_STATUS, {})],
                     lambda request: (seen.append(request["messages"][-1]["content"][1]["content"]), [call("correctness", "wire-format", "money")])[1],
                     [report([review_tests.KEEP])]]
        self.assertTrue(self.review())
        self.assertIn("- wire-format: The wire format (kept from an earlier review, #12)", seen[0])
        self.assertIn("- money: Amounts (the repository's own, .rol/reviewers/money.md)", seen[0])
        self.assertEqual(self.store.reviewer_writes, [("owner/repo", [], 3, ["wire-format"])], "the use of a kept one is counted")

    def test_a_blocker_only_a_made_reviewer_raised_does_not_fail_the_merge_check(self) -> None:
        self.reviewers["correctness"] = []
        self.lead = [[("diff", {})], [("create_reviewer", {**NEW, "keep": False})], [call("correctness", "rule-order")],
                     [report([{**review_tests.KEEP, "sources": ["rule-order#1"]}])]]
        self.assertTrue(self.review())
        self.assertEqual(self.status(), "success", "it is never a required reviewer")
        self.assertIn("patch is incorrect", self.body)
        self.assertEqual(self.store.reviewer_writes, [])

    def test_a_review_that_is_not_posted_registers_nothing(self) -> None:
        self.lead = [[("diff", {})], [("create_reviewer", NEW)], [call("rule-order")]]
        self.assertFalse(self.review())
        self.assertEqual(self.store.reviewer_writes, [])

    def test_switched_off_it_cannot_make_any_but_the_repositorys_own_stay(self) -> None:
        self.files = {".rol/reviewers/money.md": "# Amounts\n\nFOCUS OF money. Cents, never floats.\n"}
        self.lead = [[("diff", {})], [("create_reviewer", NEW)], [call("correctness", "money")], [report([review_tests.KEEP])]]
        self.assertTrue(self.review(orchestrator={"model": "m-lead", "effort": "high", "make_reviewers": False}))
        self.assertNotIn("create_reviewer", [tool["name"] for tool in self.lead_requests[0]["tools"]])
        self.assertIn("money", self.body)
        with self.assertRaisesRegex(ValueError, "make_reviewers"):
            svc.validate_orchestrator_config({"orchestrator": {"make_reviewers": 1}})


if __name__ == "__main__":
    unittest.main()
