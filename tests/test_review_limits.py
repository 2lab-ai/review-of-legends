"""The diff limit (max_diff_chars): config, the dashboard's value, and the stacked-PR advice."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from code_review_service import dashboard_execution
from code_review_service import review_limits as limits
from code_review_service import review_scope as scope
from code_review_service import service as svc


def _file(name: str, patch: str | None = "@@ -1,1 +1,2 @@\n context\n+added\n", **extra) -> dict:
    item = {"filename": name, "status": "modified", "additions": 1, "deletions": 0, "changes": 1}
    if patch is not None:
        item["patch"] = patch
    item.update(extra)
    return item


def whole_diff_chars(files: list) -> int:
    """The length of the agents' diff of ``files`` with no limit, as the builder writes it:
    an expected size independent of diff_chars_needed, which the review body reports."""
    return len(svc.diff_and_shown_files(files, max_chars=10 ** 9)[0])


class ValidateTest(unittest.TestCase):
    def test_a_stored_value_is_a_whole_number_in_range(self) -> None:
        self.assertEqual(limits.validate_stored({"max_diff_chars": 400000}), {"max_diff_chars": 400000})
        for bad, why in (
            ({}, "send max_diff_chars"),
            ({"max_diff_chars": True}, "whole number"),
            ({"max_diff_chars": "400000"}, "whole number"),
            ({"max_diff_chars": 400000.0}, "whole number"),
            ({"max_diff_chars": 9999}, "from 10,000 to 2,000,000"),
            ({"max_diff_chars": 2000001}, "from 10,000 to 2,000,000"),
            ({"max_diff_chars": 400000, "max_lines": 5000}, "unknown fields: max_lines"),
            ([], "must be an object"),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, why):
                limits.validate_stored(bad)

    def test_the_config_value_must_be_a_positive_whole_number(self) -> None:
        self.assertEqual(limits.config_max_diff_chars({}), 180000)
        self.assertEqual(limits.config_max_diff_chars({"max_diff_chars": 400}), 400)
        for bad in ("lots", "", 0, -1, True, 1.5, "0", None, [1]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                limits.config_max_diff_chars({"max_diff_chars": bad})
        # What int() read before this setting existed still reads: an upgrade does not break that config.
        for good in ("400000", " 400000 ", "+400_000", 400000.0):
            with self.subTest(good=good):
                self.assertEqual(limits.config_max_diff_chars({"max_diff_chars": good}), 400000)
                self.assertEqual(limits.effective({"max_diff_chars": good}, None), (400000, "config"))


class EffectiveTest(unittest.TestCase):
    def test_the_dashboard_value_beats_the_config(self) -> None:
        self.assertEqual(limits.effective({"max_diff_chars": 180000}, {"max_diff_chars": 400000}), (400000, "dashboard"))

    def test_without_a_dashboard_value_the_config_then_the_default_applies(self) -> None:
        self.assertEqual(limits.effective({"max_diff_chars": 250000}, None), (250000, "config"))
        self.assertEqual(limits.effective({}, None), (180000, "default"))

    def test_a_stored_value_that_no_longer_validates_is_ignored(self) -> None:
        self.assertEqual(limits.effective({"max_diff_chars": 250000}, {"max_diff_chars": 5}), (250000, "config"))


class AdviceTest(unittest.TestCase):
    def test_the_budget_names_both_numbers_and_where_the_limit_is_set(self) -> None:
        text = "\n".join(limits.stacked_pr_advice(["budget"], 274012, 180000, "dashboard"))
        self.assertIn("the diff of the files it reviews is 274,012 characters and this review reads up to 180,000", text)
        self.assertIn("set on the dashboard", text)
        self.assertIn("**stacked pull requests**", text)
        self.assertIn("Keep each part under 180,000 characters of diff.", text)
        self.assertNotIn("Spread a large file", text)
        self.assertIn("smaller parts, each built on the one before it, reviewed and merged in order", text)
        # A squash commit is not an ancestor of the next part: its diff would hold both parts again.
        # The restack, in words: only the next part's own commits, the merge caveat, then update the
        # branch, retarget and restack; no git command whose safe form depends on the author's setup.
        self.assertIn("If a part is squash-merged, move only the next part's own commits onto the updated base, "
                      "leaving out every commit the squash already includes", text)
        self.assertIn("a rebase drops merge commits, so check that changes made in a merge survive", text)
        self.assertRegex(text, r"update that pull request's branch, retarget the pull request to that base, "
                               r"and restack the parts after it")
        for command in ("git push", "git rebase"):
            self.assertNotIn(command, text)

    def test_a_file_github_will_not_send_asks_to_spread_its_change(self) -> None:
        text = "\n".join(limits.stacked_pr_advice(["no-patch"], 1000, 180000, "config"))
        self.assertIn("GitHub does not send the whole diff of a file this large", text)
        self.assertIn("Spread a large file's change over several parts too", text)
        # A part GitHub sends whole is still cut past this deployment's limit.
        self.assertIn("Keep each part under 180,000 characters of diff.", text)
        self.assertNotIn("this review reads up to", text, "the cause stays GitHub's alone")
        self.assertIn("squash-merged", text)

    def test_a_patch_github_cut_short_makes_the_size_a_floor(self) -> None:
        text = "\n".join(limits.stacked_pr_advice(["budget"], 20142, 10000, "dashboard", at_least=True))
        self.assertIn("the diff of the files it reviews is at least 20,142 characters", text)

    def test_both_limits_name_both_causes_and_both_asks(self) -> None:
        lines = limits.stacked_pr_advice(["cut-patch", "budget"], 274012, 180000, "config")
        # A file without its whole patch counts only what was sent: the size is a floor.
        self.assertEqual(lines[0], "**Too large to review in full:** the diff of the files it reviews is at least "
                                   "274,012 characters and this review reads up to 180,000 (`max_diff_chars`, "
                                   "config/reviewer.json); GitHub does not send the whole diff of a file this large.")
        self.assertIn("Keep each part under 180,000 characters of diff. Spread a large file's change", lines[1])


class UnverifiedAdviceTest(unittest.TestCase):
    def test_a_file_whose_recovered_patch_was_not_verified_is_one_github_sent_no_patch_for(self) -> None:
        # GitHub sent no patch (too large); the patch recovered from the pull request's diff could
        # not be verified. The advice names that cause, alone or beside the budget, and the size
        # counted without that file is a floor.
        alone = limits.stacked_pr_advice(["unverified"], 1000, 180000, "config")
        self.assertIn("GitHub does not send the whole diff of a file this large", alone[0])
        self.assertNotEqual("**Too large to review in full:** .", alone[0])
        both = "\n".join(limits.stacked_pr_advice(["unverified", "budget"], 274012, 180000, "config"))
        self.assertIn("at least 274,012 characters", both)


class DiffCharsTest(unittest.TestCase):
    def test_the_needed_size_is_the_uncut_diff_s_length(self) -> None:
        files = [_file("a.py"), _file("b.py", patch="@@ -1 +1 @@\n-x\n+y"), _file("c.bin", patch=None)]
        text, _ = svc.diff_and_shown_files(files, max_chars=10 ** 9)
        self.assertEqual(svc.diff_chars_needed(files), len(text))
        self.assertEqual(svc.diff_chars_needed(files[:1]), len(svc.diff_and_shown_files(files[:1], 10 ** 9)[0]))
        self.assertEqual(svc.diff_chars_needed([]), 0)


class _Client:
    repo = "acme-corp/app"

    def __init__(self, files: list[dict]) -> None:
        self.files = files
        self.reviews: list[tuple[str, list]] = []

    def bot_login(self):
        return "review-of-legends-bot"

    def list_files(self, number):
        return self.files

    def create_review(self, number, commit_id, body, comments, event="COMMENT"):
        self.reviews.append((body, comments))
        return {"id": 1}

    def upsert_issue_comment(self, number, marker, body):
        return {"id": 2}

    def create_commit_status(self, sha, state, description, target_url="", context=""):
        pass


class ReviewPrLimitTest(unittest.TestCase):
    def run_review(self, files: list[dict], max_diff_chars: int, stored: dict | None = None) -> tuple[_Client, list]:
        seen: list[str] = []

        def fake_run_agent(agent, config, config_dir, run_dir, repo, pr, files, diff_text, *args, **kwargs):
            seen.append(diff_text)
            return {"agent": agent["id"], "summary": "ok", "findings": []}

        def setting(_recorder, key):
            return stored if key == limits.SETTING else None

        client = _Client(files)
        with tempfile.TemporaryDirectory() as tmp:
            config = {
                "agents": [{"id": "correctness", "enabled": True, "prompt_path": "../agents/correctness.md"}],
                "agent_runner": {"command": ["true"]},
                "min_successful_agents": 0,
                "max_review_comments": 30,
                "max_diff_chars": max_diff_chars,
                "work_dir": str(Path(tmp) / "work"),
                "progress_comment": {"enabled": False},
                "executive_summary": {"enabled": False},
                "visual_outline": {"enabled": False},
            }
            pr = {"number": 5, "head": {"sha": "abcdef1234567890"}, "base": {"ref": "main"},
                  "title": "t", "body": "", "user": {"login": "someone"}}
            with mock.patch.object(svc, "clone_pr_source", lambda *a, **k: None), \
                    mock.patch.object(svc, "run_agent", fake_run_agent), \
                    mock.patch.object(dashboard_execution.DashboardRecorder, "setting", setting):
                svc.review_pr(client, config, ROOT / "config" / "reviewer.json", pr, {"reviewed": {}})
        return client, seen

    def big(self) -> list[dict]:
        return [_file("app.py"), _file("big.py", patch="@@ -1,1 +1,2 @@\n a\n+" + "x" * 900 + "\n")]

    def test_a_cut_review_tells_the_author_to_stack_with_the_numbers(self) -> None:
        files = self.big()
        client, _ = self.run_review(files, max_diff_chars=400)
        body = client.reviews[0][0]
        self.assertIn("**Partial review:**", body)
        needed = whole_diff_chars(files)
        self.assertIn(f"the diff of the files it reviews is {needed:,} characters and this review reads up to 400 "
                      "(`max_diff_chars`, config/reviewer.json)", body)
        self.assertIn("**stacked pull requests**", body)

    def test_the_dashboard_value_decides_how_much_the_agents_read(self) -> None:
        # The config alone cuts big.py; the dashboard's 10,000 reads it in full.
        client, seen = self.run_review(self.big(), max_diff_chars=400, stored={"max_diff_chars": 10000})
        self.assertIn("x" * 900, seen[0])
        body = client.reviews[0][0]
        self.assertIn("Files read in full: 2/2\n", body)
        self.assertNotIn("stacked pull requests", body)

    def test_a_lower_dashboard_value_cuts_what_the_config_would_read(self) -> None:
        files = [_file("app.py"), _file("big.py", patch="@@ -1,1 +1,2 @@\n a\n+" + "x" * 20000 + "\n")]
        client, seen = self.run_review(files, max_diff_chars=180000, stored={"max_diff_chars": 10000})
        self.assertNotIn("x" * 20000, seen[0])
        self.assertIn("this review reads up to 10,000 (`max_diff_chars`, set on the dashboard)", client.reviews[0][0])
        # Every patch is whole: the size is exact, not a floor.
        self.assertIn(f"the diff of the files it reviews is {whole_diff_chars(files):,} characters", client.reviews[0][0])

    def test_files_left_out_by_the_scope_alone_bring_no_stacking_advice(self) -> None:
        # README.md is left out as documentation: not read, yet the review is not partial.
        client, _ = self.run_review([_file("app.py"), _file("README.md")], max_diff_chars=180000)
        self.assertNotIn("stacked", client.reviews[0][0])

    def test_a_patch_github_cut_short_past_the_budget_gives_the_size_as_a_floor(self) -> None:
        # gen.py's patch carries 1 of the 5,000 lines GitHub counts, and the budget cuts it off:
        # it is listed as past the budget, yet the size counts only GitHub's short patch.
        files = [_file("app.py", patch="@@ -1,1 +1,2 @@\n a\n+" + "x" * 20000 + "\n"),
                 _file("gen.py", additions=5000)]
        client, _ = self.run_review(files, max_diff_chars=10000)
        body = client.reviews[0][0]
        self.assertIn(f"the diff of the files it reviews is at least {whole_diff_chars(files):,} characters", body)
        self.assertIn("past the diff budget", body)

    def test_a_short_patch_the_scope_leaves_out_does_not_make_the_size_a_floor(self) -> None:
        # README.md (documentation, left out) carries 1 of its 5,000 counted lines; the reviewed
        # app.py patch is whole: the size of the reviewed files is exact.
        app = _file("app.py", patch="@@ -1,1 +1,2 @@\n a\n+" + "x" * 20000 + "\n")
        client, _ = self.run_review([app, _file("README.md", additions=5000)], max_diff_chars=10000)
        body = client.reviews[0][0]
        self.assertIn(f"the diff of the files it reviews is {whole_diff_chars([app]):,} characters", body)
        self.assertNotIn("at least", body)

    def test_a_known_floor_skips_scanning_the_patches_past_the_budget(self) -> None:
        # huge.sql has no patch (a no-patch reason: the size is a floor already), so the
        # patches past the budget are not scanned for it.
        scanned: list = []
        real = scope.patch_incomplete

        def counting(file_info):
            scanned.append(file_info.get("filename"))
            return real(file_info)

        files = [_file("huge.sql", patch=None, additions=5000),
                 _file("app.py", patch="@@ -1,1 +1,2 @@\n a\n+" + "x" * 20000 + "\n")]
        with mock.patch.object(scope, "patch_incomplete", side_effect=counting):
            client, _ = self.run_review(files, max_diff_chars=10000)
        self.assertNotIn("app.py", scanned, "app.py is past the budget: only the floor scan would read it")
        self.assertIn("is at least", client.reviews[0][0])

    def test_a_file_github_sent_no_patch_for_asks_for_a_part_of_its_own(self) -> None:
        client, _ = self.run_review([_file("app.py"), _file("huge.sql", patch=None, additions=5000)], max_diff_chars=180000)
        body = client.reviews[0][0]
        self.assertIn("GitHub does not send the whole diff of a file this large", body)
        self.assertNotIn("this review reads up to", body)


class ConfigLoadTest(unittest.TestCase):
    def test_a_bad_config_value_fails_at_load(self) -> None:
        shipped = svc.load_config(ROOT / "config" / "reviewer.json")
        shipped["max_diff_chars"] = "lots"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reviewer.json"
            path.write_text(__import__("json").dumps(shipped), encoding="utf-8")
            with self.assertRaisesRegex(svc.ServiceError, "max_diff_chars must be a whole number"):
                svc.load_config(path)


if __name__ == "__main__":
    unittest.main()
