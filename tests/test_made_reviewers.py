"""Reviewers the orchestrator makes: what one may be, when it is registered, and that it runs like any other."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import dashboard_store
from code_review_service import made_reviewers as made
from code_review_service import orchestrator as orc
from code_review_service import service as svc
from code_review_service.dashboard_store import DashboardStore
from tests import test_orchestrated_review as review_tests
from tests.test_orchestrated_review import LOST, Review, call, report

INSTRUCTIONS = "FOCUS OF rule-order.\n\nRules are sent in the order of mode, address, country. Check that every caller of send() keeps it."
NEW = {"id": "rule-order", "subject": "Whether rules are sent in the order the device needs", "instructions": INSTRUCTIONS, "keep": True,
       "why": "Nobody on the list knows the order."}
KEPT = {"kind": "reviewer", "name": "wire-format", "hook": "The wire format", "text": "FOCUS OF wire-format.\n\n" + "Look at bytes. " * 10, "enabled": True,
        "revision": 5, "pr": 12}
ROW = {"kind": "reviewer", "name": "rule-order", "revision": 0, "hook": NEW["subject"], "text": INSTRUCTIONS, "why": NEW["why"]}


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
        self.assertEqual(roster.edits(), [ROW])
        self.assertEqual(made.made_lines(roster)[1:], [
            "- `rule-order`: Whether rules are sent in the order the device needs. To be kept for later reviews of this repository.",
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
                             ({"instructions": INSTRUCTIONS + " token: ghp_" + "a" * 36}, "credential"),
                             ({"why": "The old one had password=hunter2hunter2."}, "credential"), ({"id": "sk-" + "a" * 20}, "credential")):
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
        full = made.Roster([{**KEPT, "name": f"k{number}"} for number in range(made.MAX_KEPT)])
        self.assertIn("retire one first", full.call("create_reviewer", NEW)[0])
        self.assertFalse(full.call("create_reviewer", {**NEW, "keep": False})[1])
        self.assertFalse(full.call("retire_reviewer", {"id": "k1", "why": "Finds nothing."})[1])
        self.assertFalse(full.call("create_reviewer", {**NEW, "id": "other"})[1])
        self.assertNotIn("k1", [item.id for item in full.reviewers])
        self.assertIn("retire one first", full.call("create_reviewer", {**NEW, "id": "k1"})[0], "its place is taken: it cannot come back as well")

    def test_one_an_admin_switched_off_stays_off(self) -> None:
        roster = made.Roster([{**KEPT, "enabled": False}])
        self.assertEqual(roster.reviewers, [])
        self.assertIn("switched off by an admin", roster.call("create_reviewer", {**NEW, "id": "wire-format"})[0])
        self.assertTrue(roster.call("retire_reviewer", {"id": "wire-format", "why": "Finds nothing."})[1], "the row says that it is off: it stays")
        self.assertEqual(roster.edits(), [])

    def test_a_kept_one_is_replaced_or_retired_as_the_review_read_it(self) -> None:
        for name, args, edit in (("create_reviewer", {**NEW, "id": "wire-format"}, {**ROW, "name": "wire-format", "revision": 5}),
                                 ("retire_reviewer", {"id": "wire-format", "why": "Finds nothing."},
                                  {"kind": "reviewer", "name": "wire-format", "revision": 5, "why": "Finds nothing.", "delete": True})):
            with self.subTest(name=name):
                roster = self.roster()
                self.assertFalse(roster.call(name, args)[1])
                self.assertEqual(roster.edits(), [edit])
        roster.call("create_reviewer", {**NEW, "id": "wire-format", "keep": False})
        self.assertEqual(roster.edits(), [edit], "one for this review only does not bring it back")

    def test_only_a_kept_one_that_is_offered_can_be_retired(self) -> None:
        for own, taken in (([], ["wire-format"]), ([made.Reviewer("wire-format", "s", "t", made.OWN)], [])):
            with self.subTest(taken=taken):
                roster = made.Roster([KEPT], own, taken)
                self.assertTrue(roster.call("retire_reviewer", {"id": "wire-format", "why": "Finds nothing."})[1])
                self.assertEqual((len(roster.reviewers), roster.edits()), (len(own), []))
        self.assertIn("credential", self.roster().call("retire_reviewer", {"id": "wire-format", "why": "password=hunter2hunter2"})[0])

    def test_without_the_right_to_make_one_it_has_no_tools(self) -> None:
        roster = self.roster(can_make=False)
        self.assertEqual((roster.definitions(), len(roster.reviewers)), ([], 2))
        self.assertTrue(roster.call("create_reviewer", NEW)[1])

    def test_the_repositorys_own_files(self) -> None:
        found, notes = made.own_reviewers({
            ".rol/reviewers/money.md": "# Amounts\n\nCents, never floats.", ".rol/reviewers/security.md": "x", ".rol/reviewers/Bad.md": "x",
            ".rol/reviewers/empty.md": "\n", ".rol/orchestrator.md": "x"}, ["security"])
        self.assertEqual([(item.id, item.subject, item.origin) for item in found], [("money", "Amounts", "own")])
        self.assertEqual(len(notes), 3)

    def test_a_made_one_can_be_for_this_review_only_after_all(self) -> None:
        roster = self.roster()
        roster.call("create_reviewer", NEW)
        self.assertEqual(roster.staged(), ["- register the reviewer rule-order: Nobody on the list knows the order."])
        self.assertEqual(roster.call("retire_reviewer", {"id": "rule-order", "why": "Too narrow."}), ("rule-order is for this review only", False))
        self.assertEqual((roster.edits(), roster.staged()), ([], []))
        self.assertIn("rule-order", [item.id for item in roster.reviewers], "it can still be called")
        roster.call("create_reviewer", {**NEW, "id": "wire-format"})
        roster.call("retire_reviewer", {"id": "wire-format", "why": "Finds nothing."})
        self.assertEqual(roster.edits(), [{"kind": "reviewer", "name": "wire-format", "revision": 5, "why": "Finds nothing.", "delete": True}],
                         "the one it had replaced goes")

    def test_a_configured_name_wins_over_a_kept_one(self) -> None:
        self.assertEqual(made.Roster([KEPT], taken=["wire-format"]).reviewers, [])


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = DashboardStore(Path(folder.name) / "d.sqlite3")

    LIMITS = {"page": 40, "reviewer": 1}

    def write(self, *edits, by: str = "orchestrator", **more) -> list:
        return self.store.write_repo_notes(7, list(edits), by, self.LIMITS, **more)

    def test_registering_using_switching_off_and_removing(self) -> None:
        self.assertEqual(self.write(ROW, repo="acme-corp/app", pr=7), [""])
        (row,) = self.store.repo_notes(7)
        before = len(self.store.events_after(0))
        self.write(repo="acme-corp/renamed", used=[("rule-order", row["revision"]), ("rule-order", row["revision"] + 1), ("gone", 1)])
        self.assertEqual([event["kind"] for event in self.store.events_after(0)][before:], ["memory_updated"], "an open page shows the new count")
        self.write(repo="acme-corp/renamed", used=[("gone", 1)])
        self.assertEqual(len(self.store.events_after(0)), before + 1, "nothing changed")
        (row,) = self.store.repo_notes(7)
        self.assertEqual((row["repo"], row["enabled"], row["pr"], row["uses"], row["text"]), ("acme-corp/renamed", True, 7, 1, INSTRUCTIONS))
        self.assertEqual(self.write({**ROW, "name": "second"}), ["the repository has 1 already"])
        seen = row["revision"]
        switch = {"kind": "reviewer", "name": "rule-order", "revision": seen, "enabled": False}
        self.assertEqual(self.write(switch, by="owner@company.example"), [""])
        self.assertFalse(self.store.repo_notes(7)[0]["enabled"])
        delete = {"kind": "reviewer", "name": "rule-order", "revision": seen, "delete": True, "why": "x"}
        self.assertEqual(self.write(delete), ["it was changed meanwhile"], "a review that saw it on does not undo an admin's switch")
        self.assertEqual(self.write({**ROW, "revision": seen}), ["it was changed meanwhile"])
        self.assertEqual(self.write({**delete, "revision": self.store.repo_notes(7)[0]["revision"]}), [""])
        self.assertEqual((self.store.repo_notes(7), self.write(delete)), ([], ["it was deleted meanwhile"]))
        self.assertEqual([row["action"] for row in self.store.repo_notes_log(7)], ["deleted", "switched off", "added"])

    def test_the_log_is_bounded_whatever_is_written(self) -> None:
        self.write(ROW)
        for number in range(6):
            with mock.patch.object(dashboard_store, "MAX_NOTES_LOG", 4):
                self.write({"kind": "reviewer", "name": "rule-order", "revision": self.store.repo_notes(7)[0]["revision"], "enabled": bool(number % 2)})
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM repo_notes_log").fetchone()[0], 4)


class InTheReviewTest(Review):
    def setUp(self) -> None:
        super().setUp()
        self.reviewers.update({"rule-order": [LOST], "wire-format": [], "money": []})
        self.kept: list = []
        self.files: dict = {}
        self.reading = None
        self.head = 7

    def review(self, *args, **config):
        store = review_tests.FakeStore()
        store.notes[7] = list(self.kept)
        store.repo_notes = mock.Mock(side_effect=self.reading or store.repo_notes)
        original, extra = svc.review_pr, ("rule-order", "wire-format", "money")

        def inside(client, given, path, pr, *more, **kwargs):
            pr["head"]["repo"], pr["base"]["repo"] = {"id": self.head}, {"id": 7}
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
        self.assertIn("- `rule-order`: Whether rules are sent in the order the device needs. To be kept for later reviews", self.body)
        self.assertIn("Written for later reviews: reviewer rule-order.", self.client.progress_bodies[-1])
        self.assertIn("**rule-order · P1 · Address rules are lost on save**", self.comments[0]["body"])
        self.assertEqual(self.store.note_writes, [{"repo_id": 7, "repo": "owner/repo", "edits": [ROW], "pr": 3, "run_id": "run-1", "used": []}])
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
        self.assertEqual([(write["edits"], write["used"]) for write in self.store.note_writes], [([], [("wire-format", 5)])], "the use of a kept one is counted")

    def test_a_fork_can_call_a_kept_one_and_leaves_no_trace_of_it(self) -> None:
        self.kept, self.head = [KEPT], 8
        self.lead = [[("diff", {})], [call("correctness", "wire-format")], [report([review_tests.KEEP])]]
        self.assertTrue(self.review())
        self.assertIn("Reviewers: correctness, wire-format;", self.body)
        self.assertEqual(self.store.note_writes, [], "not even that it was used")

    def test_a_blocker_only_a_made_reviewer_raised_does_not_fail_the_merge_check(self) -> None:
        self.reviewers["correctness"] = []
        self.lead = [[("diff", {})], [("create_reviewer", {**NEW, "keep": False})], [call("correctness", "rule-order")],
                     [report([{**review_tests.KEEP, "sources": ["rule-order#1"]}])]]
        self.assertTrue(self.review())
        self.assertEqual(self.status(), "success", "it is never a required reviewer")
        self.assertIn("patch is incorrect", self.body)
        self.assertEqual(self.store.note_writes, [])

    def test_a_review_that_is_not_posted_registers_nothing_and_its_answer_is_not_kept_for_a_retry(self) -> None:
        self.reviewers["rule-order"] = []
        self.lead = [[("diff", {})], [("create_reviewer", NEW)], [call("correctness", "rule-order")]]
        self.assertFalse(self.review())
        self.assertEqual(self.store.note_writes, [])
        self.assertEqual([item["agent"] for item in json.loads(json.dumps(self.run_row["agent_results"]))], ["correctness"])

    def test_after_a_blocker_it_raised_a_retry_starts_from_nothing(self) -> None:
        self.reviewers["correctness"] = []
        self.lead = [[("diff", {})], [("create_reviewer", NEW)], [call("correctness", "rule-order")]]
        self.assertFalse(self.review())
        self.assertEqual(self.run_row["agent_results"], [], "the clean answers alone would hide it")
        self.assertTrue(any("a reviewer of this repository raised a P0/P1" in line for line in self.logged))

    def test_a_comment_with_its_finding_behind_it_is_never_resolved_by_the_bot(self) -> None:
        for other, keyed in (("security", True), ("rule-order", False)):
            with self.subTest(other=other):
                self.reviewers.update({"security": [], "rule-order": [], other: [LOST]})
                self.lead = [[("diff", {})], [("create_reviewer", {**NEW, "keep": False})], [call("correctness", "security", "rule-order")],
                             [report([{**review_tests.KEEP, "sources": ["correctness#1", other + "#1"]}])]]
                self.assertTrue(self.review())
                (comment,) = self.comments
                self.assertIn(f"Raised by correctness, {other}", comment["body"])
                meta = json.loads(base64.b64decode(comment["body"].split("<!-- review-of-legends-finding ")[1].split(" -->")[0]))
                self.assertEqual(bool(meta["instr"]), keyed)

    def with_own_runners(self, default: dict | None, **config) -> None:
        """A review in which every configured reviewer and the orchestrator have a runner of their own."""
        original = svc.review_pr

        def own_runners(client, given, path, pr, *more, **kwargs):
            runner = given.pop("agent_runner")
            given.update({"agent_runner": default} if default else {})
            given["agents"] = [{**agent, "runner": runner} for agent in given["agents"]]
            given["orchestrator"] = {**given["orchestrator"], "runner": runner}
            return original(client, given, path, pr, *more, **kwargs)

        self.lead = [[("diff", {})], [call("correctness")], [report([review_tests.KEEP])]]
        with mock.patch.object(svc, "review_pr", own_runners):
            self.assertTrue(self.review(**config))

    def test_a_default_runner_nobody_uses_does_not_hide_the_model_policy(self) -> None:
        for make, published in ((False, True), (True, False)):
            with self.subTest(make=make):
                self.with_own_runners({"command": ["legacy", "{prompt_file}"]}, orchestrator={"model": "m-lead", "effort": "high", "make_reviewers": make})
                self.assertEqual("Model policy: " in self.body, published)

    def test_without_a_default_runner_there_are_none(self) -> None:
        self.kept, self.files = [KEPT], {".rol/reviewers/money.md": "# Amounts\n\nFOCUS OF money. Cents, never floats.\n"}
        self.with_own_runners(None)
        tool = next(tool for tool in self.lead_requests[0]["tools"] if tool["name"] == orc.RUN_REVIEWERS)
        self.assertNotIn("wire-format", json.dumps(tool))
        self.assertNotIn("create_reviewer", [tool["name"] for tool in self.lead_requests[0]["tools"]])
        self.assertTrue(any("no agent_runner.command: .rol/reviewers/ is not used" in line for line in self.logged))

    def test_one_that_was_called_stays_as_it_is(self) -> None:
        self.reviewers["rule-order"] = []
        answers = []
        self.lead = [[("diff", {})], [("create_reviewer", NEW)], [call("correctness", "rule-order")],
                     [("create_reviewer", {**NEW, "instructions": INSTRUCTIONS + " Or names."})],
                     lambda request: (answers.append(request["messages"][-1]["content"][0]["content"]), [report([review_tests.KEEP])])[1]]
        self.assertTrue(self.review())
        self.assertIn("was called in this review already", answers[0])
        self.assertEqual(self.store.note_writes[0]["edits"], [ROW])

    def test_when_it_is_not_known_who_is_switched_off_none_is_made(self) -> None:
        self.reading = RuntimeError("down")
        self.lead = [[("diff", {})], [("create_reviewer", NEW)], [call("correctness")], [report([review_tests.KEEP])]]
        self.assertTrue(self.review())
        self.assertNotIn("create_reviewer", [tool["name"] for tool in self.lead_requests[0]["tools"]])
        self.assertEqual(self.store.note_writes, [])

    def test_the_name_of_a_configured_one_that_is_switched_off_is_taken(self) -> None:
        self.kept = [KEPT]
        self.lead = [[("diff", {})], [call("correctness")], [report([review_tests.KEEP])]]
        self.assertTrue(self.review(**{svc.DECLARED_AGENTS: ["wire-format"]}))
        self.assertNotIn("wire-format", self.body)
        config = json.loads((ROOT / "config" / "reviewer.json").read_text(encoding="utf-8"))
        config["agents"][-1]["enabled"] = False
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "reviewer.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            self.assertIn(config["agents"][-1]["id"], svc.load_config(path)[svc.DECLARED_AGENTS])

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
