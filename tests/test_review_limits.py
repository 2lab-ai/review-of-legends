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
from tests import orchestration
from tests.orchestration import everyone_reviews as setUpModule, reviews_end as tearDownModule  # noqa: F401


def _file(name: str, patch: str | None = "@@ -1,1 +1,2 @@\n context\n+added\n", **extra) -> dict:
    item = {"filename": name, "status": "modified", "additions": 1, "deletions": 0, "changes": 1}
    if patch is not None:
        item["patch"] = patch
    item.update(extra)
    return item


def whole_diff_chars(files: list) -> int:
    """The length of a diff of ``files``: headers, status lines and patches, one after the other."""
    return len("\n".join(
        f"diff --git a/{item['filename']} b/{item['filename']}\n# status: {item['status']}\n"
        + (item.get("patch") or "[patch omitted by GitHub API]") + "\n" for item in files))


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
    def test_it_names_both_numbers_and_where_the_limit_is_set(self) -> None:
        text = "\n".join(limits.stacked_pr_advice(274012, 180000, "dashboard"))
        self.assertIn("the diff of the files it reviews is 274,012 characters and one reviewer opens up to 180,000", text)
        self.assertIn("set on the dashboard", text)
        self.assertIn("**stacked pull requests**", text)
        self.assertIn("Keep each part under 180,000 characters of diff.", text)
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

    def test_a_patch_github_cut_short_makes_the_size_a_floor(self) -> None:
        text = "\n".join(limits.stacked_pr_advice(1000, 10000, "dashboard", at_least=True))
        self.assertIn("the diff of the files it reviews is at least 1,000 characters", text)

    def test_a_diff_one_reviewer_can_open_is_not_too_large(self) -> None:
        self.assertEqual(limits.stacked_pr_advice(180000, 180000, "config"), [])


class DiffCharsTest(unittest.TestCase):
    def test_the_needed_size_is_the_diff_s_length(self) -> None:
        files = [_file("a.py"), _file("b.py", patch="@@ -1 +1 @@\n-x\n+y"), _file("c.bin", patch=None)]
        self.assertEqual(svc.diff_chars_needed(files), whole_diff_chars(files))
        self.assertEqual(svc.diff_chars_needed(files[:1]), whole_diff_chars(files[:1]))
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
    def run_review(self, files: list[dict], max_diff_chars: int, stored: dict | None = None, unopened: set = frozenset()):
        """``(client, the limit each reviewer's reader got)``."""
        given: list[int] = []

        def fake_run_agent(agent, *args, tools=None, **kwargs):
            given.append(tools.reader.max_diff_chars)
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
                    mock.patch.object(orchestration, "unopened", set(unopened)), \
                    mock.patch.object(dashboard_execution.DashboardRecorder, "setting", setting):
                svc.review_pr(client, config, ROOT / "config" / "reviewer.json", pr, {"reviewed": {}})
        return client, given

    def big(self) -> list[dict]:
        return [_file("app.py"), _file("big.py", patch="@@ -1,1 +1,2 @@\n a\n+" + "x" * 900 + "\n")]

    def test_unread_files_of_a_large_change_tell_the_author_to_stack_with_the_numbers(self) -> None:
        files = self.big()
        client, _ = self.run_review(files, max_diff_chars=400, unopened={"big.py"})
        body = client.reviews[0][0]
        self.assertIn("**Partial review:**", body)
        self.assertIn(f"the diff of the files it reviews is {whole_diff_chars(files):,} characters and one reviewer opens "
                      "up to 400 (`max_diff_chars`, config/reviewer.json)", body)
        self.assertIn("**stacked pull requests**", body)

    def test_a_large_change_that_was_read_in_full_gets_no_advice(self) -> None:
        # Several reviewers share it: the limit is one reviewer's, not the review's.
        client, _ = self.run_review(self.big(), max_diff_chars=400)
        self.assertIn("Files read in full: 2/2\n", client.reviews[0][0])
        self.assertNotIn("stacked pull requests", client.reviews[0][0])

    def test_an_unread_file_of_a_small_change_is_named_without_the_advice(self) -> None:
        client, _ = self.run_review(self.big(), max_diff_chars=180000, unopened={"big.py"})
        self.assertIn("- `big.py` — nobody opened its whole diff", client.reviews[0][0])
        self.assertNotIn("stacked pull requests", client.reviews[0][0])

    def test_the_dashboard_value_decides_how_much_a_reviewer_opens(self) -> None:
        self.assertEqual(self.run_review(self.big(), max_diff_chars=400)[1], [400])
        self.assertEqual(self.run_review(self.big(), max_diff_chars=400, stored={"max_diff_chars": 10000})[1], [10000])

    def test_files_left_out_by_the_scope_alone_bring_no_stacking_advice(self) -> None:
        # README.md is left out as documentation: not read, yet the review is not partial.
        client, _ = self.run_review([_file("app.py"), _file("README.md")], max_diff_chars=400)
        self.assertNotIn("stacked", client.reviews[0][0])

    def test_only_a_reviewed_file_github_cut_short_makes_the_size_a_floor(self) -> None:
        app = _file("app.py", patch="@@ -1,1 +1,2 @@\n a\n+" + "x" * 20000 + "\n")
        short = [app, _file("gen.py", additions=5000)]
        client, _ = self.run_review(short, max_diff_chars=10000, unopened={"app.py"})
        self.assertIn(f"the diff of the files it reviews is at least {whole_diff_chars(short):,} characters", client.reviews[0][0])
        # README.md (documentation, left out) carries 1 of its 5,000 counted lines: the reviewed size is exact.
        client, _ = self.run_review([app, _file("README.md", additions=5000)], max_diff_chars=10000, unopened={"app.py"})
        self.assertIn(f"the diff of the files it reviews is {whole_diff_chars([app]):,} characters", client.reviews[0][0])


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
