"""Auto-approve through the approver key (code_review_service/approver.py).

A passing posted review approves the reviewed head as a second account, with
that account's key, through gh; a failing one dismisses that account's earlier
approvals. Per repository on by default; nothing happens without the key.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

from code_review_service import approver, review_scope
from code_review_service import service as svc
from tests.orchestration import everyone_reviews as setUpModule, reviews_end as tearDownModule  # noqa: F401

HEAD = "a" * 40
OLD = "b" * 40
FINE = "github_pat_" + "X" * 40
CLASSIC = "ghp_" + "Y" * 36


class FakeGh:
    """Stands in for subprocess.run: answers the gh api calls approver makes."""

    def __init__(self, login: str = "approver-bot", reviews: Optional[List[Dict[str, Any]]] = None,
                 fail: Optional[Dict[str, str]] = None, rules: Optional[List[Dict[str, Any]]] = None,
                 reviews_after_post: Optional[List[Dict[str, Any]]] = None, listing_lags: bool = False) -> None:
        self.login = login
        self.reviews = reviews or []
        self.fail = fail or {}
        self.rules = rules or []
        self.reviews_after_post = reviews_after_post
        self.listing_lags = listing_lags  # a dismissed review is still listed as APPROVED
        self.post_tried = False
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, argv, input=None, env=None, **kwargs):  # noqa: A002 - subprocess.run's name
        args = argv[1:]
        self.calls.append({"args": args, "input": input, "env": env})
        if "--method" in args and "POST" in args:
            self.post_tried = True
        for needle, message in self.fail.items():
            if needle in " ".join(args):
                return subprocess.CompletedProcess(argv, 1, "", f"gh: {message}")
        path = args[1] if args[:1] == ["api"] and len(args) > 1 and not args[1].startswith("--") else (
            args[3] if len(args) > 3 else ""
        )
        if args[:2] == ["api", "user"]:
            return subprocess.CompletedProcess(argv, 0, self.login + "\n", "")
        if "/rules/branches/" in path:
            # gh --paginate --jq: one pull_request rule per line, across every page.
            return subprocess.CompletedProcess(argv, 0, "".join(json.dumps(rule) + "\n" for rule in self.rules), "")
        if "/reviews?per_page=100" in path:
            reviews = self.reviews_after_post if self.post_tried and self.reviews_after_post is not None else self.reviews
            lines = "".join(json.dumps(review) + "\n" for review in reviews)
            return subprocess.CompletedProcess(argv, 0, lines, "")
        if "--method" in args and "POST" in args:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"id": 99, "html_url": "https://github.com/x/y/pull/7#r"}), "")
        if "--method" in args and "PUT" in args:
            # A dismissed review is listed as DISMISSED from then on, as GitHub does.
            for review in self.reviews:
                if path.endswith("/reviews/%s/dismissals" % review.get("id")) and not self.listing_lags:
                    review["state"] = "DISMISSED"
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        if path.endswith("/pulls?per_page=1"):
            return subprocess.CompletedProcess(argv, 0, "0\n", "")
        return subprocess.CompletedProcess(argv, 0, "true\n", "")

    def posts(self) -> List[Dict[str, Any]]:
        return [json.loads(call["input"]) for call in self.calls if "POST" in call["args"]]

    def dismissed(self) -> List[str]:
        return [call["args"][3] for call in self.calls if "PUT" in call["args"]]


class SettingsTest(unittest.TestCase):
    def test_on_by_default_even_without_a_block(self) -> None:
        settings = approver.repository_settings({}, "o/r")
        self.assertEqual((settings["enabled"], settings["source"]), (True, "default"))

    def test_dashboard_beats_config_beats_default(self) -> None:
        config = {"auto_approve": {"enabled": False, "repositories": {"O/R": {"enabled": True}}}}
        self.assertEqual(approver.repository_settings(config, "o/r")["source"], "config")
        self.assertTrue(approver.repository_settings(config, "o/r")["enabled"])
        self.assertFalse(approver.repository_settings(config, "o/other")["enabled"])
        stored = {"repositories": {"o/r": {"enabled": False}}}
        settings = approver.repository_settings(config, "o/r", stored)
        self.assertEqual((settings["enabled"], settings["source"]), (False, "dashboard"))

    def test_unreadable_dashboard_choices_are_off(self) -> None:
        settings = approver.repository_settings({}, "o/r", None, key_present=True, readable=False)
        self.assertEqual(settings, {"enabled": False, "source": "unreadable", "key": True})

    def test_validate_refuses_malformed_blocks(self) -> None:
        base = {"repositories": ["o/r"]}
        for block in (
            [],
            {"enabled": "yes"},
            {"token_path": ""},
            {"unknown": 1},
            {"repositories": []},
            {"repositories": {"o/typo": {"enabled": True}}},
            {"repositories": {"o/r": {"enabled": "on"}}},
            {"repositories": {"o/r": {"other": True}}},
        ):
            with self.assertRaises(ValueError, msg=block):
                approver.validate(dict(base, auto_approve=block))
        approver.validate(dict(base, auto_approve={"_comment": "x", "enabled": False, "repositories": {"O/R": {"enabled": True}}}))

    def test_load_config_rejects_a_bad_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reviewer.json"
            path.write_text(json.dumps({
                "repositories": ["o/r"],
                "agents": [{"id": i, "prompt_path": "x"} for i in "abc"],
                "auto_approve": {"repositories": {"o/typo": {"enabled": True}}},
            }), encoding="utf-8")
            with self.assertRaises(svc.ServiceError):
                svc.load_config(path)

    def test_validate_stored_keeps_listed_repositories_only(self) -> None:
        value = approver.validate_stored({"repositories": {"o/R": {"enabled": False}}}, ["o/r"])
        self.assertEqual(value, {"repositories": {"o/r": {"enabled": False}}})
        for bad in ({"repositories": {"o/x": {"enabled": True}}}, {"repositories": {"o/r": {}}}, {"x": {}}):
            with self.assertRaises(ValueError):
                approver.validate_stored(bad, ["o/r"])

    def test_shipped_config_turns_it_on(self) -> None:
        config = json.loads((Path(__file__).resolve().parents[1] / "config" / "reviewer.json").read_text())
        self.assertIs(config["auto_approve"]["enabled"], True)
        approver.validate(config)


class KeyFileTest(unittest.TestCase):
    def test_written_private_and_read_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "approver.token"
            approver.write_token(path, FINE + "\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(approver.read_token(path), FINE)
            self.assertTrue(approver.clear_token(path))
            self.assertIsNone(approver.read_token(path))
            self.assertFalse(approver.clear_token(path))

    def test_a_file_others_can_read_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "approver.token"
            path.write_text(FINE)
            os.chmod(path, 0o644)
            with self.assertRaises(approver.ApproverError) as caught:
                approver.read_token(path)
            self.assertIn("chmod 600", str(caught.exception))
            self.assertNotIn(FINE, str(caught.exception))

    def test_malformed_keys_are_refused(self) -> None:
        for text in ("", "short", "two words " + FINE, FINE + "\n" + FINE):
            with self.assertRaises(approver.ApproverError):
                approver.check_token_text(text)

    def test_token_path_is_relative_to_the_config(self) -> None:
        self.assertEqual(approver.token_path({}, Path("/etc/rol")), Path("/etc/rol/approver.token").resolve())
        config = {"auto_approve": {"token_path": "/srv/keys/a.token"}}
        self.assertEqual(approver.token_path(config, Path("/etc/rol")), Path("/srv/keys/a.token").resolve())

    def test_the_default_key_never_lands_in_an_installed_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            (tree / "code_review_service").mkdir(parents=True)
            (tree / "config").mkdir()
            default = approver.token_path({}, tree / "config")
            self.assertEqual(default, (Path.home() / ".config/review-of-legends/approver.token").resolve())
            self.assertFalse(approver.inside_tree(default, tree / "config"))
            inside = approver.token_path({"auto_approve": {"token_path": "approver.token"}}, tree / "config")
            self.assertTrue(approver.inside_tree(inside, tree / "config"))


class GhTest(unittest.TestCase):
    def test_gh_gets_the_key_and_nothing_else_from_the_daemon(self) -> None:
        fake = FakeGh()
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "host-token", "ROL_SECRET": "s"}):
            approver.approver_login("gh", FINE, runner=fake)
        env = fake.calls[0]["env"]
        self.assertEqual(env["GH_TOKEN"], FINE)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("ROL_SECRET", env)
        # A private, empty gh config: the host's gh login is never read or changed.
        self.assertEqual(env["GH_CONFIG_DIR"], env["HOME"])
        self.assertNotEqual(env["GH_CONFIG_DIR"], os.path.expanduser("~/.config/gh"))
        self.assertFalse(os.path.exists(env["GH_CONFIG_DIR"]), "the private config is removed after the call")

    def test_a_failure_carries_the_status_and_never_the_key(self) -> None:
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", f"gh: Unprocessable {FINE} (HTTP 422)")

        with self.assertRaises(approver.ApproverError) as caught:
            approver.gh("gh", FINE, ["api", "user"], runner=runner)
        self.assertEqual(caught.exception.status, 422)
        self.assertNotIn(FINE, str(caught.exception))

    def test_a_missing_gh_is_an_approver_error(self) -> None:
        with self.assertRaises(approver.ApproverError):
            approver.gh("/nonexistent/gh-binary", FINE, ["api", "user"])

    def test_approve_pins_the_reviewed_commit(self) -> None:
        fake = FakeGh()
        approver.approve("gh", FINE, "o/r", 7, HEAD, "ok", runner=fake)
        self.assertEqual(fake.posts(), [{"commit_id": HEAD, "event": "APPROVE", "body": "ok"}])
        self.assertIn("repos/o/r/pulls/7/reviews", fake.calls[0]["args"])


class SettleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.config: Dict[str, Any] = {"repositories": ["o/r"]}
        self.logs: List[str] = []
        self.pr = {"head": {"sha": HEAD}, "base": {"ref": "main"}, "state": "open", "draft": False, "changed_files": 3}
        self.files = [{"filename": f"f{i}.py", "status": "modified", "sha": "s", "patch": "+x"} for i in range(3)]
        self.listed = list(self.files)
        self.reviewer = "review-bot[bot]"
        self.gate: Optional[str] = None

    def key(self) -> None:
        approver.write_token(self.dir / "approver.token", FINE)

    def settle(self, fake: FakeGh, reasons=(), author: str = "dev", stored=None, files_total: int = 3,
               stored_readable: bool = True, current_pr=None, current_files=None,
               **scope) -> str:
        read_stored = scope.pop("read_stored", lambda: (stored, stored_readable))
        return approver.settle(
            config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD, base_ref="main",
            pr_author=author, reasons=list(reasons), files_total=files_total,
            reviewed_diff=approver.diff_identity(self.files), read_stored=read_stored,
            current_pr=current_pr or (lambda: self.pr), current_files=current_files or (lambda: self.listed),
            reviewer_login=scope.pop("reviewer_login", lambda: self.reviewer),
            approval_gate=scope.pop("approval_gate", lambda: self.gate),
            version="v1.4.0", log=self.logs.append, runner=fake, **scope,
        )

    def test_a_moved_base_approves_only_where_the_repository_scope_is_the_same(self) -> None:
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        asked = []

        def holds(base):
            asked.append(base)
            return False

        note = approver.settle(
            config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD, base_ref="main",
            pr_author="dev", reasons=[], files_total=3, reviewed_diff=approver.diff_identity(self.files),
            read_stored=lambda: (None, True), current_pr=lambda: moved, current_files=lambda: self.listed,
            reviewer_login=lambda: self.reviewer, approval_gate=lambda: self.gate, version="v1.4.0",
            log=self.logs.append, runner=FakeGh(), scope_base="d" * 40, scope_holds=holds,
        )
        self.assertEqual(asked, ["e" * 40])
        self.assertIn("review scope there is not the one this review used", note)
        same = approver.settle(
            config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD, base_ref="main",
            pr_author="dev", reasons=[], files_total=3, reviewed_diff=approver.diff_identity(self.files),
            read_stored=lambda: (None, True), current_pr=lambda: moved, current_files=lambda: self.listed,
            reviewer_login=lambda: self.reviewer, approval_gate=lambda: self.gate, version="v1.4.0",
            log=self.logs.append, runner=FakeGh(), scope_base="d" * 40, scope_holds=lambda base: True,
        )
        self.assertIn("Approved by approver-bot", same)

    def settle_scope(self, fake: FakeGh, current, holds) -> str:
        """``current``: the pull request GitHub returns, or a list of them, one per read (the last
        repeats; an exception in the list is raised by that read)."""
        # The number of reads per try varies (an approval reads the pull request again), so a
        # list's last answer repeats instead of running out.
        reads = current if isinstance(current, list) else [current]
        current_pr = mock.Mock(side_effect=itertools.chain(reads, itertools.repeat(reads[-1])))
        return self.settle(fake, current_pr=current_pr, scope_base="d" * 40, scope_holds=holds)

    def approved_at_head(self, **fake) -> FakeGh:
        return FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"}], **fake)

    # A scope that cannot be checked takes the head's approval back first (fail closed); settlement
    # then starts over from a fresh read, and a scope found the same approves again.

    @staticmethod
    def unavailable(text: str = "GitHub API GET failed: 503", status: int = 503) -> Exception:
        error = svc.ServiceError(text)
        error.status_code = status  # type: ignore[attr-defined]
        return error

    def test_an_unknown_base_is_read_again_before_anything_is_decided(self) -> None:
        # One answer without the base sha: the approval is taken back, the pull request is read
        # again, and the scope at the base it names then approves again.
        self.key()
        fake = self.approved_at_head()
        holds = mock.Mock(return_value=True)
        no_sha = dict(self.pr, base={"ref": "main"})
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(fake, [no_sha, dict(self.pr, base={"ref": "main", "sha": "e" * 40})], holds)
        holds.assert_called_once_with("e" * 40)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        self.assertEqual(len(fake.posts()), 1)
        self.assertIn("Approved by approver-bot", note)

    def test_a_scope_read_that_fails_is_retried_and_approves_again(self) -> None:
        # One 503, then the file reads and the scope holds: the approval taken back is given again.
        self.key()
        fake = self.approved_at_head()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        flaky = mock.Mock(side_effect=[self.unavailable(), True])

        def on_wait(seconds):
            # Taken back before the wait, and nothing approved yet.
            self.assertEqual([review["state"] for review in fake.reviews], ["DISMISSED"])
            self.assertEqual(fake.posts(), [])

        # During the wait the base moves to f: the retry reads the scope at f, not at e again.
        with mock.patch.object(approver.time, "sleep", side_effect=on_wait) as sleep:
            note = self.settle_scope(fake, [moved, dict(moved, base={"ref": "main", "sha": "f" * 40})], flaky)
        self.assertEqual(flaky.call_args_list, [mock.call("e" * 40), mock.call("f" * 40)])
        sleep.assert_called_once_with(approver.SCOPE_RETRY_DELAYS[0])
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        self.assertEqual([post["commit_id"] for post in fake.posts()], [HEAD])
        self.assertIn("Approved by approver-bot", note)

    def test_a_retry_takes_back_what_stands_and_skips_what_it_took_back(self) -> None:
        # GitHub's first listing missed approval 2 (or it came during the wait), and still lists
        # review 1 as approved after its dismissal. A retry that finds the scope different takes 2
        # back; review 1 is not dismissed again.
        self.key()
        fake = self.approved_at_head(listing_lags=True)
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})

        def sleep(seconds):
            fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        with mock.patch.object(approver.time, "sleep", side_effect=sleep):
            note = self.settle_scope(fake, moved, mock.Mock(side_effect=[self.unavailable(), False]))
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                            "repos/o/r/pulls/7/reviews/2/dismissals"])
        self.assertIn("not the one this review used", note)
        self.assertIn("Dismissed 1 earlier approval(s) of this head while its review scope could not be checked", note)
        self.assertNotIn("may still stand", note)
        # Stale listings on every try, and a new approval listed at each wait: each review is
        # dismissed exactly once across the three tries (the ids add up from try to try).
        fake = self.approved_at_head(listing_lags=True)
        late = iter([2, 3])

        def another(seconds):
            fake.reviews.append({"id": next(late), "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        with mock.patch.object(approver.time, "sleep", side_effect=another):
            note = self.settle_scope(fake, moved, mock.Mock(side_effect=self.unavailable()))
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/%d/dismissals" % i for i in (1, 2, 3)])
        self.assertIn("Dismissed 3 earlier approval(s) of this head", note)

    def test_a_switch_turned_off_or_unreadable_during_a_wait_is_honored(self) -> None:
        # On before the wait; during the first (or the second) wait the switch turns off or cannot be
        # read, and GitHub lists approval 2 only now. The next try reads the switch again, approves
        # nothing though the scope matches then, and takes the late approval back.
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        off = ({"repositories": {"o/r": {"enabled": False}}}, True)
        for at_wait, during, said in ((1, off, "auto-approve was turned off"),
                                      (1, (None, False), "the dashboard's auto-approve choices could not be read"),
                                      (2, off, "auto-approve was turned off")):
            with self.subTest(at_wait=at_wait, said=said):
                fake = self.approved_at_head()
                read_stored = mock.Mock(return_value=(None, True))
                waits = []

                def wait(seconds, fake=fake, read_stored=read_stored, waits=waits, at_wait=at_wait, during=during):
                    waits.append(seconds)
                    if len(waits) == at_wait:
                        read_stored.return_value = during
                        fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

                holds = [self.unavailable()] * at_wait + [True]
                with mock.patch.object(approver.time, "sleep", side_effect=wait):
                    note = self.settle(fake, current_pr=lambda: moved, scope_base="d" * 40, read_stored=read_stored,
                                       scope_holds=mock.Mock(side_effect=holds))
                self.assertEqual(read_stored.call_count, at_wait + 1)
                self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                                    "repos/o/r/pulls/7/reviews/2/dismissals"])
                self.assertIn(said + " while the review scope could not be checked", note)
                self.assertEqual(fake.posts(), [])

    def test_a_retry_keeps_the_first_try_s_key_and_account(self) -> None:
        # The key file is removed, or replaced by another account's, during the wait. The retry acts
        # as the account whose approvals the first try took back: it reads neither the key nor the
        # account again, and takes back that account's approval GitHub lists only now.
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        for change in (lambda path: path.unlink(), lambda path: approver.write_token(path, CLASSIC)):
            with self.subTest():
                self.key()
                fake = self.approved_at_head()

                def wait(seconds, fake=fake, change=change):
                    change(self.dir / "approver.token")
                    fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

                with mock.patch.object(approver.time, "sleep", side_effect=wait), \
                        mock.patch.object(approver, "approver_login", wraps=approver.approver_login) as identity:
                    note = self.settle_scope(fake, moved, mock.Mock(side_effect=[self.unavailable(), False]))
                identity.assert_called_once()
                self.assertIn("not the one this review used", note)
                self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                                    "repos/o/r/pulls/7/reviews/2/dismissals"])
                self.assertTrue(all(call["env"]["GH_TOKEN"] == FINE for call in fake.calls if call["env"]),
                                "every call with the first try's key")

    def test_a_review_that_named_no_base_commit_still_has_its_scope_checked(self) -> None:
        # The review's pull request named no base commit (service-only scope, scope_base ""). The base
        # named now is checked against that scope like a moved one.
        self.key()
        current = lambda: dict(self.pr, base={"ref": "main", "sha": "e" * 40})  # noqa: E731
        for holds, said in ((False, "not the one this review used"), (True, "Approved by approver-bot")):
            with self.subTest(holds=holds):
                check = mock.Mock(return_value=holds)
                note = self.settle(FakeGh(), current_pr=current, scope_base="", scope_holds=check)
                check.assert_called_once_with("e" * 40)
                self.assertIn(said, note)

    def test_a_note_names_the_failure_not_the_response(self) -> None:
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        leaky = self.unavailable("GitHub API GET failed: 503 <a href='https://x:secret@proxy'>retry</a>")
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(FakeGh(), moved, mock.Mock(side_effect=leaky))
        self.assertIn("(HTTP 503)", note)
        self.assertNotIn("secret", note)
        self.assertNotIn("<a", note)
        self.assertFalse([line for line in self.logs if "secret" in line or "<a" in line], "nor in the log")
        # Retries whose PR reads all fail: the note and their log lines name the status only.
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(FakeGh(), [moved, leaky], mock.Mock(side_effect=self.unavailable()))
        self.assertIn("the pull request could not be read again (HTTP 503)", note)
        self.assertNotIn("secret", note)
        self.assertNotIn("<a", note)
        self.assertTrue([line for line in self.logs if "could not be read again (HTTP 503)" in line])
        self.assertFalse([line for line in self.logs if "secret" in line or "<a" in line])

    def test_failed_pull_request_reads_on_the_retries_still_take_back_a_late_approval(self) -> None:
        # Every retry's PR read fails, and GitHub lists approval 2 only after the first try: the
        # approver's own listing still runs on each try, and 2 is taken back.
        self.key()
        fake = self.approved_at_head()
        late = iter([2, 3])  # one new approval listed at each wait: the last try must clean up too

        def appear(seconds):
            fake.reviews.append({"id": next(late), "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        down = self.unavailable("GitHub API GET failed: 502", 502)
        with mock.patch.object(approver.time, "sleep", side_effect=appear):
            note = self.settle_scope(fake, [dict(self.pr, base={"ref": "main", "sha": "e" * 40}), down],
                                     mock.Mock(side_effect=self.unavailable()))
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/%d/dismissals" % i for i in (1, 2, 3)])
        self.assertIn("the pull request could not be read again (HTTP 502)", note)
        self.assertIn("Dismissed 3 earlier approval(s) of this head", note)
        self.assertEqual(fake.posts(), [])

    def test_a_retry_whose_approval_write_is_unconfirmed_is_not_repeated(self) -> None:
        # The retry sends the POST and its handling raises (not a gh error): the write may have
        # landed, so the last try does not run, and the note says it could not be confirmed.
        self.key()
        fake = FakeGh()
        with mock.patch.object(approver.time, "sleep") as sleep, \
                mock.patch.object(approver, "approve", side_effect=RuntimeError("connection reset")) as approve:
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=[self.unavailable(), True, True]))
        approve.assert_called_once()
        sleep.assert_called_once()
        self.assertIn("the approval of aaaaaaaaaaaa could not be confirmed (RuntimeError): check the pull request's "
                      "reviews before retriggering", note)

    def test_a_retry_whose_approval_post_was_refused_is_not_repeated(self) -> None:
        # The scope holds on the retry, and GitHub refuses the approval (422): it is not sent again,
        # and the note says none was posted.
        self.key()
        fake = FakeGh(fail={"POST": "Unprocessable Entity (HTTP 422)"})
        with mock.patch.object(approver.time, "sleep") as sleep:
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertEqual(1, sum(1 for call in fake.calls if "POST" in call["args"]))
        sleep.assert_called_once()
        self.assertIn("GitHub refused the approval of aaaaaaaaaaaa (HTTP 422): no approval was posted", note)

    def test_a_retarget_during_the_wait_takes_back_a_late_approval(self) -> None:
        # Same head and file list, but the retry finds the pull request targeting release.
        self.key()
        fake = self.approved_at_head()

        def late(seconds):
            fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        reads = [dict(self.pr, base={"ref": "main", "sha": "e" * 40}), dict(self.pr, base={"ref": "release", "sha": "f" * 40})]
        with mock.patch.object(approver.time, "sleep", side_effect=late):
            note = self.settle_scope(fake, reads, mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertIn("now targets release, not the reviewed main", note)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                            "repos/o/r/pulls/7/reviews/2/dismissals"])
        self.assertEqual(fake.posts(), [])

    def test_a_diff_that_changes_during_the_retries_is_caught_by_the_fresh_checks(self) -> None:
        # The first answer names no base; the retarget that names one also changes the diff under
        # the same head. The retry checks the diff again before the scope: nothing is approved.
        self.key()
        fake = self.approved_at_head()
        holds = mock.Mock(return_value=True)
        reads = [dict(self.pr, base={"ref": "main"}), dict(self.pr, base={"ref": "main", "sha": "e" * 40})]
        # The retarget grew the listing (the first try does not list files: its base is unnamed).
        self.listed = self.listed + [{"filename": "extra.py", "status": "added", "sha": "s", "patch": "+y"}]
        def late(seconds):
            fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        with mock.patch.object(approver.time, "sleep", side_effect=late):
            note = self.settle_scope(fake, reads, holds)
        holds.assert_called_once_with("e" * 40)  # the base and its scope come before the file list
        self.assertIn("diff changed since this review", note)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                            "repos/o/r/pulls/7/reviews/2/dismissals"], "the late one by the retry")
        self.assertEqual(fake.posts(), [])

    def test_whatever_ends_the_retries_leaves_no_unchecked_approval(self) -> None:
        # The approval was taken back before the wait, and whatever ends the retry (a head that moves,
        # an answer without a head, a close at the same head, a failed read) takes back an approval
        # of the reviewed head listed late, and none of a newer head's.
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        limited = self.unavailable("GitHub API GET failed: 403 API rate limit exceeded", 403)
        for answer, why, sleeps in (
                (dict(moved, head={"sha": "9" * 40}), "moved on since this review", 1),
                (dict(moved, head={}), "GitHub's answer named no head commit", 2),
                (dict(moved, state="closed"), "moved on since this review", 1),
                (dict(moved, draft=True), "the pull request is a draft", 1),
                (svc.ServiceError("GitHub API GET failed: 502"), "could not be read again (ServiceError)", 2),
                (limited, "could not be read again (HTTP 403)", 1),  # a rate limit ends the retries
                (approver.ApproverError("gh api failed: HTTP 429 slow down", status=429), "could not be read again (HTTP 429)", 1)):
            with self.subTest(why=why, answer=str(answer)[:40]):
                fake = self.approved_at_head()
                flaky = mock.Mock(side_effect=self.unavailable())
                late = iter([2, 3])

                def appear(seconds):
                    # An approval of the reviewed head listed late, one of a newer head (99...), and a
                    # person's approval of the reviewed head: only the approver's of this head go.
                    fake.reviews.append({"id": next(late), "state": "APPROVED", "commit_id": HEAD,
                                         "login": "approver-bot"})
                    fake.reviews.append({"id": 50 + len(fake.reviews), "state": "APPROVED", "commit_id": "9" * 40,
                                         "login": "approver-bot"})
                    fake.reviews.append({"id": 80 + len(fake.reviews), "state": "APPROVED", "commit_id": HEAD,
                                         "login": "a-person"})

                with mock.patch.object(approver.time, "sleep", side_effect=appear) as sleep:
                    note = self.settle_scope(fake, [moved, answer], flaky)
                self.assertIn(why, note)
                self.assertEqual(sleep.call_count, sleeps)
                ended = [review["id"] for review in fake.reviews
                         if review["commit_id"] == HEAD and review["login"] == "approver-bot"]
                self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/%d/dismissals" % i for i in ended],
                                 "every approval of the reviewed head by the approver; no newer head's, no person's")
                self.assertEqual(fake.posts(), [])

    def test_a_retry_that_ends_before_listing_reviews_says_an_approval_may_stand(self) -> None:
        # The scope recovers, but the reviews cannot be listed on the retries (a rate limit, or failures
        # to the last try): nothing could be checked or taken back, so the note says an approval
        # listed late may still stand.
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        for status, waits in ((429, 1), (502, 2)):
            with self.subTest(status=status):
                down = approver.ApproverError("gh api failed (HTTP %d)" % status, status=status)
                listings = mock.Mock(side_effect=[[], down, down])
                with mock.patch.object(approver.time, "sleep") as sleep, \
                        mock.patch.object(approver, "list_reviews", listings):
                    note = self.settle_scope(FakeGh(), moved, mock.Mock(side_effect=[self.unavailable(), True, True]))
                self.assertEqual(sleep.call_count, waits)
                self.assertIn("Trying again failed (HTTP %d). An approval of this head GitHub listed late may "
                              "still stand" % status, note)

    def test_a_retry_answer_missing_what_the_checks_need_is_unknown(self) -> None:
        # The checks below need the count (GitHub's 3,000-file cap), the state and the draft flag: a
        # retry's answer without one of them, or with the wrong type, is malformed, not a pass. A later
        # complete answer approves.
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        without = lambda key: {k: v for k, v in moved.items() if k != key}  # noqa: E731
        for bad in (without("changed_files"), dict(moved, changed_files="3001"), dict(moved, changed_files=True),
                    without("state"), without("draft"), dict(moved, draft="true")):
            with self.subTest(bad={k: bad.get(k) for k in ("changed_files", "state", "draft")}):
                fake = self.approved_at_head()
                with mock.patch.object(approver.time, "sleep"):
                    note = self.settle_scope(fake, [moved, bad], mock.Mock(side_effect=self.unavailable()))
                self.assertIn("GitHub's answer for the pull request was malformed", note)
                self.assertEqual(fake.posts(), [])
                fake = self.approved_at_head()
                with mock.patch.object(approver.time, "sleep"):
                    note = self.settle_scope(fake, [moved, bad, moved], mock.Mock(side_effect=[self.unavailable(), True]))
                self.assertIn("Approved by approver-bot", note)

    def test_a_read_that_fails_on_a_retry_takes_back_a_late_approval(self) -> None:
        # The scope recovers, but the posting account, the approval gate or the changed files cannot be
        # read (or the listing cannot be fingerprinted): unknown, so an approval listed late is taken
        # back with the approver's own key; a rate limit ends the retries there.
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})

        def late(seconds):  # the settlement running now (``fake`` is rebound per case)
            if len(fake.reviews) == 1:
                fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        for callback, initial, said in (("reviewer_login", [], "the posting account"),
                                        ("approval_gate", [], "the approval gate"),
                                        ("current_files", [], "the changed files")):
            for status, waits in ((429, 1), (502, 2)):
                with self.subTest(callback=callback, status=status):
                    fake = self.approved_at_head()
                    error = self.unavailable("GitHub API GET failed: %d" % status, status)
                    check = mock.Mock(side_effect=[*initial, error, error])
                    with mock.patch.object(approver.time, "sleep", side_effect=late) as sleep:
                        note = self.settle(fake, current_pr=lambda: moved, scope_base="d" * 40,
                                           scope_holds=mock.Mock(side_effect=[self.unavailable(), True, True]),
                                           **{callback: check})
                    self.assertEqual(sleep.call_count, waits)
                    self.assertIn("%s could not be read again (HTTP %d)" % (said, status), note)
                    self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                                        "repos/o/r/pulls/7/reviews/2/dismissals"])
                    self.assertEqual(fake.posts(), [])
        # A listing GitHub answered but with an entry that is not a file: the same, not a crash.
        fake = self.approved_at_head()
        with mock.patch.object(approver.time, "sleep", side_effect=late):
            note = self.settle(fake, current_pr=lambda: moved, scope_base="d" * 40,
                               current_files=mock.Mock(return_value=[None]),
                               scope_holds=mock.Mock(side_effect=[self.unavailable(), True, True]))
        self.assertIn("the changed files could not be read again (AttributeError)", note)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                            "repos/o/r/pulls/7/reviews/2/dismissals"])

    def test_a_retarget_takes_an_approval_back_although_the_posting_account_is_unknown(self) -> None:
        self.key()
        fake = self.approved_at_head()
        unknown = mock.Mock(side_effect=self.unavailable())
        note = self.settle(fake, current_pr=lambda: dict(self.pr, base={"ref": "release", "sha": "e" * 40}), reviewer_login=unknown)
        self.assertIn("now targets release", note)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        unknown.assert_not_called()

    def test_a_retry_posts_nothing_once_the_configured_key_changed(self) -> None:
        # The scope recovers on the retry, but the key file was removed or replaced during the wait:
        # the first key took the approval back, and no new approval is posted.
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        for change in (lambda path: path.unlink(), lambda path: approver.write_token(path, CLASSIC)):
            with self.subTest():
                self.key()
                fake = self.approved_at_head()
                with mock.patch.object(approver.time, "sleep", side_effect=lambda seconds: change(self.dir / "approver.token")):
                    note = self.settle_scope(fake, moved, mock.Mock(side_effect=[self.unavailable(), True]))
                self.assertIn("the approver key was removed or replaced during the retries", note)
                self.assertEqual(fake.posts(), [])
                self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])

    def test_a_retry_does_not_post_over_an_approval_that_stands(self) -> None:
        # GitHub still lists the dismissed review 1 as approved, and review 2 (not this settlement's
        # dismissal) stands: the recovered retry reports it and posts nothing.
        self.key()
        fake = self.approved_at_head(listing_lags=True)

        def wait(seconds):
            fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        with mock.patch.object(approver.time, "sleep", side_effect=wait):
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertIn("Already approved by approver-bot", note)
        self.assertEqual(fake.posts(), [])
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])

    def test_no_base_known_anywhere_is_unknown_to_the_end(self) -> None:
        # The review named no base commit, and no settlement read names one either: the approval is
        # taken back, the scope is never read at an empty ref, and nothing is posted.
        self.key()
        fake = self.approved_at_head()
        holds = mock.Mock(return_value=True)
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle(fake, current_pr=lambda: dict(self.pr, base={"ref": "main"}), scope_base="",
                               scope_holds=holds)
        holds.assert_not_called()
        self.assertIn("GitHub did not name the pull request's base commit", note)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        self.assertEqual(fake.posts(), [])

    def test_a_malformed_answer_on_a_retry_is_unknown(self) -> None:
        # A head that is not an object, or an answer that is a list: unknown, the late approval is
        # taken back, and a valid answer on the last try approves once.
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        for malformed in (dict(self.pr, head="abc"), [{}]):
            with self.subTest(malformed=str(malformed)[:30]):
                fake = self.approved_at_head()

                def late(seconds, fake=fake):
                    if len(fake.reviews) == 1:
                        fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

                with mock.patch.object(approver.time, "sleep", side_effect=late):
                    note = self.settle_scope(fake, [moved, malformed, moved],
                                             mock.Mock(side_effect=[self.unavailable(), True]))
                self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                                    "repos/o/r/pulls/7/reviews/2/dismissals"])
                self.assertEqual(len(fake.posts()), 1)
                self.assertIn("Approved by approver-bot", note)
                # Malformed on every retry: unknown to the end.
                fake = self.approved_at_head()
                with mock.patch.object(approver.time, "sleep"):
                    note = self.settle_scope(fake, [moved, malformed], mock.Mock(side_effect=self.unavailable()))
                self.assertIn("GitHub's answer for the pull request was malformed", note)

    def test_a_failed_pull_request_read_on_a_retry_is_tried_again(self) -> None:
        # The scope read at e fails, then the pull request read fails once: the last try reads both
        # again, and the scope holds.
        self.key()
        fake = self.approved_at_head()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        flaky = mock.Mock(side_effect=[self.unavailable(), True])
        with mock.patch.object(approver.time, "sleep") as sleep:
            note = self.settle_scope(fake, [moved, svc.ServiceError("GitHub API GET failed: 502"), moved], flaky)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("Approved by approver-bot", note)

    def test_a_scope_that_stays_unreadable_leaves_no_approval(self) -> None:
        self.key()
        fake = self.approved_at_head()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        unreadable = mock.Mock(side_effect=self.unavailable())
        with mock.patch.object(approver.time, "sleep") as sleep:
            note = self.settle_scope(fake, moved, unreadable)
        self.assertEqual(unreadable.call_count, len(approver.SCOPE_RETRY_DELAYS) + 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2.0, 5.0])
        self.assertEqual(fake.posts(), [])
        self.assertIn("could not be read (HTTP 503); retrigger the review", note)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        # A scope read and found different takes it back too.
        fake = self.approved_at_head()
        self.assertIn("not the one this review used", self.settle_scope(fake, moved, lambda base: False))
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])

    def test_a_try_whose_scope_is_unknown_lists_no_files(self) -> None:
        # The base and its scope come before the file list: three tries, no listing of the files.
        self.key()
        files = mock.Mock(return_value=self.listed)
        with mock.patch.object(approver.time, "sleep"):
            self.settle(self.approved_at_head(), current_pr=lambda: dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                        current_files=files, scope_base="d" * 40, scope_holds=mock.Mock(side_effect=self.unavailable()))
        files.assert_not_called()

    def test_a_rate_limited_scope_read_is_not_retried_inside_the_window(self) -> None:
        self.key()
        fake = self.approved_at_head()
        limited = self.unavailable("GitHub API GET failed: 429 slow down", 429)
        holds = mock.Mock(side_effect=limited)
        with mock.patch.object(approver.time, "sleep") as sleep:
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}), holds)
        holds.assert_called_once()
        sleep.assert_not_called()
        self.assertIn("retrigger the review", note)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])

    def test_a_dismissal_that_fails_is_reported_at_once(self) -> None:
        # The approval could not be taken back: no retry hides that behind a later note.
        self.key()
        fake = self.approved_at_head(fail={"dismissals": "<b>proxy says x:secret</b> (HTTP 500)"})
        holds = mock.Mock(side_effect=self.unavailable())
        with mock.patch.object(approver.time, "sleep") as sleep:
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}), holds)
        sleep.assert_not_called()
        self.assertIn("may still stand (the dismissal failed (HTTP 500))", note)
        self.assertFalse([text for text in [note] + self.logs if "secret" in text or "<b>" in text], "status only")
        # Reviews that cannot be listed are the same: an approval may still stand.
        fake = FakeGh(fail={"reviews?per_page=100": "Bad Gateway (HTTP 502)"})
        with mock.patch.object(approver.time, "sleep") as sleep:
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=self.unavailable()))
        sleep.assert_not_called()
        self.assertIn("could not be read (HTTP 503)", note)
        self.assertIn("may still stand (the pull request's reviews could not be listed (HTTP 502))", note)

    def test_a_dismissed_review_still_listed_as_approved_does_not_count(self) -> None:
        # GitHub lists the review this settlement dismissed as APPROVED for a while: the retry
        # does not take it for a standing approval, and approves again.
        self.key()
        fake = self.approved_at_head(listing_lags=True)
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertIn("Approved by approver-bot", note)
        self.assertEqual([post["commit_id"] for post in fake.posts()], [HEAD])

    def test_an_ambiguous_post_is_not_confirmed_by_the_review_it_replaced(self) -> None:
        # GitHub still lists the dismissed review as approved, and the replacement POST fails with
        # a 502: the old review is no evidence that the new one landed.
        self.key()
        fake = self.approved_at_head(listing_lags=True, fail={"POST": "<i>x:secret@proxy</i> (HTTP 502)"})
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertIn("has an unknown outcome (HTTP 502)", note)
        self.assertIn("not listed yet", note)
        self.assertFalse([text for text in [note] + self.logs if "secret" in text or "<i>" in text], "status only")
        self.assertEqual(1, sum(1 for call in fake.calls if "POST" in call["args"]))

    def test_a_replacement_found_after_an_ambiguous_post_still_gets_the_final_check(self) -> None:
        # The POST answers 502 but landed as review 99; GitHub lists it beside the stale review 1.
        # 99 is taken for the approval, the head then moves, and 99 is withdrawn: one POST.
        self.key()
        fake = self.approved_at_head(listing_lags=True, fail={"POST": "Bad Gateway (HTTP 502)"})
        landed = {"id": 99, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"}
        fake.reviews_after_post = [dict(fake.reviews[0]), landed]
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(fake, [moved, moved, dict(moved, head={"sha": "9" * 40})],
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertEqual(1, sum(1 for call in fake.calls if "POST" in call["args"]))
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                            "repos/o/r/pulls/7/reviews/99/dismissals"])
        self.assertIn("Approval withdrawn: the head moved to 999999999999", note)

    def test_an_unknown_post_and_a_failed_confirmation_are_reported_by_status(self) -> None:
        # The retry's POST answers 502 and the listing that would confirm it answers 503: one
        # POST, an unknown outcome, and both statuses without either response body.
        self.key()
        fake = FakeGh(fail={"POST": "<i>post-secret</i> (HTTP 502)"})
        listings = [[], [], approver.ApproverError("gh api failed: <i>list-secret</i>", status=503)]
        with mock.patch.object(approver.time, "sleep"), mock.patch.object(approver, "list_reviews", side_effect=listings):
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertEqual(1, sum(1 for call in fake.calls if "POST" in call["args"]))
        self.assertIn("has an unknown outcome (HTTP 502)", note)
        self.assertTrue([line for line in self.logs if "(HTTP 502; listing: HTTP 503)" in line])
        self.assertFalse([text for text in [note] + self.logs if "secret" in text or "<i>" in text])

    def test_an_incomplete_listing_does_not_get_past_the_scope_take_back(self) -> None:
        # GitHub counts 4 changed files, the review read 3, and the scope read fails once: the
        # standing approval is taken back before the wait, and the count still blocks a replacement.
        self.key()
        fake = self.approved_at_head()
        incomplete = dict(self.pr, base={"ref": "main", "sha": "e" * 40}, changed_files=4)

        def on_wait(seconds):
            self.assertEqual([review["state"] for review in fake.reviews], ["DISMISSED"])
            fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        with mock.patch.object(approver.time, "sleep", side_effect=on_wait) as sleep:
            note = self.settle_scope(fake, incomplete, mock.Mock(side_effect=[self.unavailable(), True]))
        sleep.assert_called_once()
        self.assertIn("the review read 3 of the 4 changed files", note)
        # Review 1 before the wait; review 2, listed late, by the retry that found the count short.
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                            "repos/o/r/pulls/7/reviews/2/dismissals"])
        self.assertEqual(fake.posts(), [])

    def test_a_file_list_that_fails_after_the_scope_recovered_is_tried_again(self) -> None:
        # The scope recovers on the first retry and the file list fails: a 502 leaves the last try
        # to approve, once; a 429 ends the retries there, with nothing posted.
        self.key()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        for status, waits, posts in ((502, 2, 1), (429, 1, 0)):
            with self.subTest(status=status):
                fake = FakeGh()
                failed = self.unavailable("GitHub API GET failed: %d" % status, status)
                files = mock.Mock(side_effect=[failed, self.listed, self.listed, self.listed])

                def late(seconds, fake=fake):
                    if not fake.reviews:  # an approval of the reviewed head, listed only now
                        fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

                with mock.patch.object(approver.time, "sleep", side_effect=late) as sleep:
                    note = self.settle(fake, current_pr=lambda: moved, current_files=files, scope_base="d" * 40,
                                       scope_holds=mock.Mock(side_effect=[self.unavailable(), True, True]))
                self.assertEqual(sleep.call_count, waits)
                self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/2/dismissals"],
                                 "the failed file list took the late approval back")
                self.assertEqual(len(fake.posts()), posts)
                if not posts:
                    self.assertIn("the changed files could not be read again (HTTP 429)", note)

    def test_an_answer_without_a_base_branch_is_unknown_not_a_retarget(self) -> None:
        # The base names its commit but not its branch, or there is no base at all (or base: null):
        # unknown, not a retarget and not "main". The approval is taken back and nothing is posted until
        # an answer names the reviewed branch; then the head is approved again after one wait.
        self.key()
        named = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        for base in ({"sha": "e" * 40}, {}, None):
            with self.subTest(base=base):
                unnamed = dict(self.pr, base=base)
                fake = self.approved_at_head()
                with mock.patch.object(approver.time, "sleep"):
                    note = self.settle_scope(fake, unnamed, mock.Mock(return_value=True))
                self.assertIn("GitHub did not name the pull request's base", note)
                self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
                self.assertEqual(fake.posts(), [])
                with mock.patch.object(approver.time, "sleep") as sleep:
                    note = self.settle_scope(self.approved_at_head(), [unnamed, named], mock.Mock(return_value=True))
                sleep.assert_called_once()
                self.assertIn("Approved by approver-bot", note)

    def test_a_posted_approval_that_cannot_be_withdrawn_is_reported_by_status(self) -> None:
        # The retry's POST lands, the read after it fails, and withdrawing review 99 fails too.
        self.key()
        fake = FakeGh(fail={"99/dismissals": "<i>x:secret@proxy</i> (HTTP 500)"})
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(fake, [moved, moved, self.unavailable("GitHub API GET failed: 503 <i>secret</i>"), moved],
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertIn("the approval could not be withdrawn (HTTP 500): dismiss it by hand", note)
        self.assertFalse([text for text in [note] + self.logs if "secret" in text or "<i>" in text])

    def test_a_failed_check_after_a_successful_post_withdraws_it_once(self) -> None:
        # The scope recovers and the POST lands; the read right after it fails. The new approval is
        # withdrawn (fail closed), nothing is posted again, and later reads would have succeeded.
        self.key()
        fake = FakeGh()
        moved = dict(self.pr, base={"ref": "main", "sha": "e" * 40})
        with mock.patch.object(approver.time, "sleep"):
            note = self.settle_scope(fake, [moved, moved, self.unavailable("GitHub API GET failed: 503 secret"), moved],
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertEqual(1, len(fake.posts()))
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/99/dismissals"])
        self.assertIn("Approval withdrawn: the pull request could not be read again (HTTP 503)", note)
        self.assertNotIn("secret", note)

    def test_a_recovered_scope_still_goes_through_the_approval_gate(self) -> None:
        self.key()
        fake = self.approved_at_head()

        def on_wait(seconds):
            self.gate = "the branch keeps approvals after a push"
            fake.reviews.append({"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"})

        with mock.patch.object(approver.time, "sleep", side_effect=on_wait):
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}),
                                     mock.Mock(side_effect=[self.unavailable(), True]))
        self.assertIn("Not approved: the branch keeps approvals after a push.", note)
        self.assertEqual(fake.posts(), [])
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals",
                                            "repos/o/r/pulls/7/reviews/2/dismissals"], "the late one too")

    def test_a_rate_limit_on_a_retried_scope_read_ends_the_retries(self) -> None:
        self.key()
        fake = FakeGh()
        limited = self.unavailable("GitHub API GET failed: 429 slow down", 429)
        holds = mock.Mock(side_effect=[self.unavailable(), limited, True])
        with mock.patch.object(approver.time, "sleep") as sleep:
            note = self.settle_scope(fake, dict(self.pr, base={"ref": "main", "sha": "e" * 40}), holds)
        sleep.assert_called_once()
        self.assertEqual(holds.call_count, 2)
        self.assertIn("(HTTP 429)", note)
        self.assertEqual(fake.posts(), [])

    def filled_reasons(self) -> list:
        """A review whose agents passed it, but that read one file from the pull request's diff."""
        return approver.blockers(all_agents_succeeded=True, blocking_findings=False, required_failed=False,
                                 not_read=[], filled=1)

    def test_a_review_that_read_a_file_from_the_pull_request_s_diff_is_not_approved(self) -> None:
        # An approval rests only on GitHub's own per-file patches: nothing is posted.
        self.assertEqual(["1 file(s) recovered from the pull request's diff, not from GitHub's own per-file patches"],
                         self.filled_reasons())
        self.key()
        fake = FakeGh()
        self.settle(fake, reasons=self.filled_reasons())
        self.assertEqual([post for post in fake.posts() if post.get("event") == "APPROVE"], [])

    def test_a_filled_review_takes_back_an_earlier_approval_of_its_head(self) -> None:
        # An approval of this head given earlier (by a version that approved filled reviews, or
        # before the base moved and changed the diff) must not stand where GitHub keeps it.
        self.key()
        fake = FakeGh(reviews=[{"id": 4, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"}])
        note = self.settle(fake, reasons=self.filled_reasons())
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/4/dismissals"])
        self.assertIn("Dismissed 1", note)
        self.assertEqual([post for post in fake.posts() if post.get("event") == "APPROVE"], [])

    def test_a_base_that_moves_during_the_approval_alone_does_not_withdraw_it(self) -> None:
        # Every file came from GitHub's list, which did not change: the approval holds the
        # head and that list, not the base commit.
        self.key()
        fake = FakeGh()
        note = self.settle(fake, current_pr=lambda: dict(
            self.pr, base={"ref": "main", "sha": ("e" if fake.post_tried else "d") * 40}))
        self.assertEqual(len(fake.posts()), 1)
        self.assertEqual(fake.dismissed(), [])
        self.assertIn("Approved by approver-bot", note)

    def test_a_passing_review_is_approved_at_its_head(self) -> None:
        self.key()
        fake = FakeGh()
        note = self.settle(fake)
        self.assertEqual([post["commit_id"] for post in fake.posts()], [HEAD])
        self.assertEqual(fake.posts()[0]["event"], "APPROVE")
        self.assertIn("Approved by approver-bot", note)

    def test_already_approved_at_this_head_is_not_approved_again(self) -> None:
        self.key()
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": HEAD, "login": "Approver-Bot"}])
        note = self.settle(fake)
        self.assertEqual(fake.posts(), [])
        self.assertIn("Already approved", note)

    def test_an_approval_of_an_older_head_does_not_count(self) -> None:
        self.key()
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}])
        self.settle(fake)
        self.assertEqual(len(fake.posts()), 1)

    def test_nothing_is_approved_when_the_pr_moved_on(self) -> None:
        self.key()
        base = dict(self.pr)
        for change in ({"head": {"sha": OLD}}, {"state": "closed"}, {"draft": True}, {"base": {"ref": "develop"}}):
            self.pr = dict(base, **change)
            fake = FakeGh()
            note = self.settle(fake)
            self.assertEqual(fake.posts(), [], change)
            self.assertTrue(note.startswith("Not approved"), note)

    def test_a_file_list_shorter_than_the_pr_is_not_approved(self) -> None:
        """GitHub lists at most 3000 files: a review that saw fewer than the PR has reviewed part of it."""
        self.key()
        fake = FakeGh()
        note = self.settle(fake, files_total=2)
        self.assertEqual(fake.posts(), [])
        self.assertIn("2 of the 3 changed files", note)

    def test_the_approver_does_not_approve_its_own_pull_request(self) -> None:
        self.key()
        fake = FakeGh()
        note = self.settle(fake, author="APPROVER-BOT")
        self.assertEqual(fake.posts(), [])
        self.assertIn("opened this pull request", note)

    def test_a_failing_review_dismisses_the_approvers_approvals_only(self) -> None:
        self.key()
        fake = FakeGh(reviews=[
            {"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"},
            {"id": 2, "state": "APPROVED", "commit_id": OLD, "login": "a-person"},
            {"id": 3, "state": "COMMENTED", "commit_id": HEAD, "login": "approver-bot"},
        ])
        note = self.settle(fake, reasons=["a P0/P1 finding"])
        self.assertEqual(fake.posts(), [])
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        self.assertIn("Dismissed 1", note)
        dismissal = [json.loads(call["input"]) for call in fake.calls if "PUT" in call["args"]][0]
        self.assertEqual(dismissal["event"], "DISMISS")
        self.assertIn("a P0/P1 finding", dismissal["message"])

    def test_a_failing_review_of_a_head_that_moved_on_dismisses_nothing(self) -> None:
        self.key()
        self.pr = {"head": {"sha": OLD}, "state": "open"}
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}])
        self.assertEqual(self.settle(fake, reasons=["a P0/P1 finding"]), "")
        self.assertEqual(fake.dismissed(), [])

    def test_a_refused_dismissal_is_said(self) -> None:
        self.key()
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}],
                      fail={"dismissals": "Forbidden (HTTP 403)"})
        note = self.settle(fake, reasons=["not every agent finished"])
        self.assertIn("could not be dismissed", note)

    def test_switched_off_approves_nothing_but_still_takes_back_on_fail(self) -> None:
        self.key()
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}])
        self.assertEqual(self.settle(fake, stored={"repositories": {"o/r": {"enabled": False}}}), "")
        self.config["auto_approve"] = {"enabled": False}
        self.assertEqual(self.settle(fake), "")
        self.assertEqual(fake.calls, [], "a passing head with the switch off calls nothing")
        # An approval given while it was on does not outlive a failing head.
        note = self.settle(fake, reasons=["a P0/P1 finding"])
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        self.assertIn("Dismissed 1", note)

    def test_unreadable_dashboard_choices_approve_nothing(self) -> None:
        """The dashboard may have switched the repository off: unknown is not the config's on."""
        self.key()
        fake = FakeGh()
        note = self.settle(fake, stored_readable=False)
        self.assertEqual(fake.posts(), [])
        self.assertIn("could not be read", note)
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}])
        self.settle(fake, reasons=["a P0/P1 finding"], stored_readable=False)
        self.assertEqual(len(fake.dismissed()), 1, "dismissal does not need the switch")

    def test_a_push_during_the_approval_withdraws_it(self) -> None:
        self.key()
        reads = [dict(self.pr), dict(self.pr, head={"sha": OLD})]
        fake = FakeGh()
        note = self.settle(fake, current_pr=lambda: reads.pop(0))
        self.assertEqual(len(fake.posts()), 1)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/99/dismissals"])
        self.assertIn("Approval withdrawn", note)

    def test_an_unconfirmed_head_after_the_post_withdraws_the_approval(self) -> None:
        self.key()
        reads: List[Any] = [dict(self.pr)]

        def current() -> Dict[str, Any]:
            if reads:
                return reads.pop(0)
            raise RuntimeError("HTTP 502")

        fake = FakeGh()
        note = self.settle(fake, current_pr=current)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/99/dismissals"])
        self.assertIn("could not be read again", note)

    def test_a_withdrawal_that_fails_says_the_approval_still_stands(self) -> None:
        self.key()
        reads = [dict(self.pr), dict(self.pr, head={"sha": OLD})]
        fake = FakeGh(fail={"dismissals": "Forbidden (HTTP 403)"})
        note = self.settle(fake, current_pr=lambda: reads.pop(0))
        self.assertEqual(len(fake.posts()), 1)
        self.assertIn("could not be withdrawn", note)
        self.assertIn("dismiss it by hand", note)

    def test_a_retarget_dismisses_this_heads_earlier_approval(self) -> None:
        """The head is the same, the diff is not: an approval of it covers what was not reviewed."""
        self.key()
        self.pr = dict(self.pr, base={"ref": "develop"})
        fake = FakeGh(reviews=[{"id": 4, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"}])
        note = self.settle(fake)
        self.assertEqual(fake.posts(), [])
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/4/dismissals"])
        self.assertIn("now targets develop", note)
        self.pr = dict(self.pr, base={"ref": "main"})
        self.listed = [dict(self.files[0], patch="+y")] + self.files[1:]
        fake = FakeGh(reviews=[{"id": 4, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"}])
        self.assertIn("Dismissed 1", self.settle(fake))

    def test_a_diff_that_changed_under_the_same_head_is_not_approved(self) -> None:
        """Retargeted, or a stacked parent landed in the base: same head, another diff."""
        self.key()
        self.listed = [dict(self.files[0], patch="+y")] + self.files[1:]
        fake = FakeGh()
        note = self.settle(fake)
        self.assertEqual(fake.posts(), [])
        self.assertIn("diff changed", note)

    def test_a_post_with_an_unknown_outcome_is_reconciled(self) -> None:
        self.key()
        landed = [{"id": 5, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"}]
        fake = FakeGh(fail={"--method POST": "Bad Gateway (HTTP 502)"}, reviews_after_post=landed)
        note = self.settle(fake)
        self.assertIn("Approved by approver-bot", note)
        # It landed, then the head moved: the found approval is the one withdrawn.
        reads = [dict(self.pr), dict(self.pr, head={"sha": OLD})]
        fake = FakeGh(fail={"--method POST": "Bad Gateway (HTTP 502)"}, reviews_after_post=landed)
        self.settle(fake, current_pr=lambda: reads.pop(0))
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/5/dismissals"])
        # Not listed (yet): still unknown, never "not approved".
        fake = FakeGh(fail={"--method POST": "Bad Gateway (HTTP 502)"}, reviews_after_post=[])
        note = self.settle(fake)
        self.assertIn("unknown outcome", note)
        self.assertIn("not listed yet", note)
        # A definite refusal is not looked for.
        fake = FakeGh(fail={"--method POST": "Unprocessable Entity (HTTP 422)"}, reviews_after_post=landed)
        self.assertTrue(self.settle(fake).startswith("Not approved"))
        self.assertEqual(sum("/reviews?per_page=100" in " ".join(c["args"]) for c in fake.calls), 1)

    def test_a_post_whose_outcome_cannot_be_checked_says_so(self) -> None:
        self.key()

        class Gh(FakeGh):
            def __call__(self, argv, **kwargs):
                if self.post_tried and "/reviews?per_page=100" in " ".join(argv):
                    return subprocess.CompletedProcess(argv, 1, "", "gh: timeout")
                return super().__call__(argv, **kwargs)

        fake = Gh(fail={"--method POST": "connection reset"})
        note = self.settle(fake)
        self.assertIn("unknown outcome", note)
        self.assertIn("dismiss it by hand", note)

    def test_a_diff_that_changed_during_the_post_withdraws_the_approval(self) -> None:
        self.key()
        listings = [self.files, [dict(self.files[0], patch="+z")] + self.files[1:]]
        self.listed = None  # type: ignore[assignment]
        fake = FakeGh()
        note = approver.settle(
            config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD, base_ref="main",
            pr_author="dev", reasons=[], files_total=3, reviewed_diff=approver.diff_identity(self.files), read_stored=lambda: (None, True),
            current_pr=lambda: self.pr, current_files=lambda: listings.pop(0), reviewer_login=lambda: "",
            approval_gate=lambda: None, version="v", log=self.logs.append, runner=fake,
        )
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/99/dismissals"])
        self.assertIn("diff changed", note)

    def test_a_repository_where_an_approval_outlives_a_push_is_not_approved(self) -> None:
        self.key()
        self.gate = 'the ruleset "develop" asks for an approval but keeps it on later pushes'
        fake = FakeGh()
        note = self.settle(fake)
        self.assertEqual(fake.posts(), [])
        self.assertIn("keeps it on later pushes", note)

    def test_a_gate_that_cannot_be_read_approves_nothing(self) -> None:
        self.key()

        def gate() -> Optional[str]:
            raise svc.ServiceError("GitHub HTTP 403")

        fake = FakeGh()
        note = approver.settle(
            config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD, base_ref="main",
            pr_author="dev", reasons=[], files_total=3, reviewed_diff=approver.diff_identity(self.files), read_stored=lambda: (None, True),
            current_pr=lambda: self.pr, current_files=lambda: self.files, reviewer_login=lambda: "",
            approval_gate=gate, version="v", log=self.logs.append, runner=fake,
        )
        self.assertEqual(fake.posts(), [])
        self.assertTrue(note.startswith("Not approved"), note)

    def test_the_review_account_itself_is_not_an_approver(self) -> None:
        self.key()
        self.reviewer = "Approver-Bot"
        fake = FakeGh()
        note = self.settle(fake)
        self.assertEqual(fake.posts(), [])
        self.assertIn("posts the reviews", note)

    def test_a_key_file_that_is_not_text_never_raises(self) -> None:
        path = self.dir / "approver.token"
        path.write_bytes(b"\xff\xfe" + b"x" * 30)
        os.chmod(path, 0o600)
        fake = FakeGh()
        note = self.settle(fake)
        self.assertEqual(fake.calls, [])
        self.assertIn("not text", note)
        self.assertIn("not text", self.settle(fake, reasons=["x"]))
        self.assertEqual(approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7,
                                                 head_sha=HEAD, current_pr=lambda: self.pr, log=self.logs.append,
                                                 runner=fake), "")

    def test_without_a_key_nothing_runs_and_the_log_says_so(self) -> None:
        fake = FakeGh()
        self.assertEqual(self.settle(fake), "")
        self.assertEqual(fake.calls, [])
        self.assertTrue(any("no approver key" in line for line in self.logs))

    def test_an_unsafe_key_file_is_reported_not_used(self) -> None:
        path = self.dir / "approver.token"
        path.write_text(FINE)
        os.chmod(path, 0o644)
        fake = FakeGh()
        note = self.settle(fake)
        self.assertEqual(fake.calls, [])
        self.assertIn("chmod 600", note)

    def test_a_gh_failure_never_raises(self) -> None:
        self.key()
        fake = FakeGh(fail={"--method POST": "Unprocessable Entity (HTTP 422)"})
        note = self.settle(fake)
        self.assertTrue(note.startswith("Not approved"), note)

        def broken() -> Dict[str, Any]:
            raise RuntimeError("boom")

        note = approver.settle(
            config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD, base_ref="main",
            pr_author="dev", reasons=[], files_total=3, reviewed_diff="", read_stored=lambda: (None, True), current_pr=broken,
            current_files=lambda: [], reviewer_login=lambda: "", approval_gate=lambda: None, version="v",
            log=self.logs.append, runner=FakeGh(),
        )
        self.assertIn("see the service log", note)

    def test_withdraw_stale_dismisses_approvals_of_other_commits_only(self) -> None:
        self.key()
        fake = FakeGh(reviews=[
            {"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"},
            {"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"},
            {"id": 3, "state": "APPROVED", "commit_id": OLD, "login": "a-person"},
        ])
        note = approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7,
                                       head_sha=HEAD, current_pr=lambda: self.pr, log=self.logs.append, runner=fake)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/1/dismissals"])
        self.assertIn("Dismissed 1", note)
        # Whatever the switch says, and silently without a key.
        self.config["auto_approve"] = {"enabled": False}
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}])
        approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7,
                                head_sha=HEAD, current_pr=lambda: self.pr, log=self.logs.append, runner=fake)
        self.assertEqual(len(fake.dismissed()), 1)
        (self.dir / "approver.token").unlink()
        fake = FakeGh()
        self.assertEqual(approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7,
                                                 head_sha=HEAD, current_pr=lambda: self.pr, log=self.logs.append,
                                                 runner=fake), "")
        self.assertEqual(fake.calls, [])

    def test_a_queued_review_of_an_older_head_withdraws_nothing(self) -> None:
        """The PR moved on and the newer head may already be approved: an old head's run keeps out."""
        self.key()
        self.pr = dict(self.pr, head={"sha": OLD})
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}])
        self.assertEqual(approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7,
                                                 head_sha=HEAD, current_pr=lambda: self.pr, log=self.logs.append,
                                                 runner=fake), "")
        self.assertEqual(fake.dismissed(), [])

    def test_a_head_reviewed_again_loses_its_own_approval_first(self) -> None:
        self.key()
        fake = FakeGh(reviews=[{"id": 2, "state": "APPROVED", "commit_id": HEAD, "login": "approver-bot"}])
        approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD,
                                current_pr=lambda: self.pr, log=self.logs.append, runner=fake)
        self.assertEqual(fake.dismissed(), [], "a first review keeps the head's own approval")
        note = approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD,
                                       current_pr=lambda: self.pr, log=self.logs.append, include_head=True,
                                       runner=fake)
        self.assertEqual(fake.dismissed(), ["repos/o/r/pulls/7/reviews/2/dismissals"])
        self.assertIn("Dismissed 1", note)

    def test_a_stale_approval_that_cannot_be_dismissed_is_said(self) -> None:
        self.key()
        fake = FakeGh(reviews=[{"id": 1, "state": "APPROVED", "commit_id": OLD, "login": "approver-bot"}],
                      fail={"dismissals": "Forbidden (HTTP 403)"})
        note = approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7, head_sha=HEAD,
                                       current_pr=lambda: self.pr, log=self.logs.append, runner=fake)
        self.assertIn("dismiss it by hand", note)

    def test_withdraw_stale_never_raises(self) -> None:
        self.key()
        fake = FakeGh(fail={"api user": "Bad credentials (HTTP 401)"})
        self.assertEqual(approver.withdraw_stale(config=self.config, config_dir=self.dir, repo="o/r", number=7,
                                                 head_sha=HEAD, current_pr=lambda: self.pr, log=self.logs.append,
                                                 runner=fake), "")
        self.assertTrue(any("checking earlier approvals failed" in line for line in self.logs))

    def test_blockers_name_every_reason(self) -> None:
        self.assertEqual(approver.blockers(all_agents_succeeded=True, blocking_findings=False,
                                           required_failed=False, not_read=[]), [])
        self.assertEqual(len(approver.blockers(all_agents_succeeded=False, blocking_findings=True,
                                               required_failed=True, not_read=[("a", "budget")])), 4)

    def test_what_later_reviews_are_told_is_approved_by_a_person(self) -> None:
        moved = {"filename": ".rol/orchestrator.md", "previous_filename": "docs/notes.md", "status": "renamed", "changes": 0}
        gone = {"filename": "docs/old.md", "previous_filename": ".rol/reviewers/money.md", "status": "renamed", "changes": 0}
        self.assertEqual([review_scope.instructs_reviews(item) for item in (moved, gone, {"filename": ".rol/README.md"}, {},
                                                                             {"filename": "security.txt", "previous_filename": "rules/api/security.md"},
                                                                             {"filename": ".github/rol.config"})], [True, True, False, False, True, True])
        self.assertEqual(approver.blockers(all_agents_succeeded=True, blocking_findings=False, required_failed=False, not_read=[], instructions=2),
                         ["2 file(s) that instruct later reviews changed: a person decides"])

    def test_any_file_not_reviewed_in_full_blocks_whatever_the_reason(self) -> None:
        """Too large for the diff budget, cut by GitHub, no patch, binary, or left out by
        the review scope: only a pull request whose every file was reviewed is approved."""
        for reason in ("budget", "cut-patch", "no-patch", "binary", "documentation", "generated",
                       "vendored", "configured", "secret"):
            reasons = approver.blockers(all_agents_succeeded=True, blocking_findings=False,
                                        required_failed=False, not_read=[("x", reason)])
            self.assertEqual(reasons, [f"1 changed file(s) not reviewed in full ({reason} 1)"], reason)
        reasons = approver.blockers(all_agents_succeeded=True, blocking_findings=False, required_failed=False,
                                    not_read=[("a.md", "documentation"), ("b.md", "documentation"), ("big.py", "budget")])
        self.assertEqual(reasons, ["3 changed file(s) not reviewed in full (budget 1, documentation 2)"])


class RulesetProblemTest(unittest.TestCase):
    KEEPS = {"required_approving_review_count": 1, "dismiss_stale_reviews_on_push": False,
             "require_code_owner_review": False, "require_last_push_approval": False}

    def ruleset(self, **params):
        return {"id": 1, "name": "develop", "rules": [{"type": "deletion"},
                                                        {"type": "pull_request", "parameters": dict(self.KEEPS, **params)}]}

    def test_an_approval_kept_on_later_pushes_anywhere_is_a_problem(self) -> None:
        self.assertIn('"develop"', approver.ruleset_problem([self.ruleset()]))
        # Code owners alone ask for an approval too.
        self.assertIsNotNone(approver.ruleset_problem([self.ruleset(required_approving_review_count=0,
                                                                     require_code_owner_review=True)]))
        self.assertIsNotNone(approver.ruleset_problem([self.ruleset(required_approving_review_count=0,
                                                                     required_reviewers=[{"minimum_approvals": 1}])]))
        # Approval of the last push is not enough.
        self.assertIsNotNone(approver.ruleset_problem([self.ruleset(require_last_push_approval=True,
                                                                     required_approving_review_count=2)]))

    def test_stale_dismissal_or_no_approval_is_fine(self) -> None:
        self.assertIsNone(approver.ruleset_problem([self.ruleset(dismiss_stale_reviews_on_push=True)]))
        self.assertIsNone(approver.ruleset_problem([self.ruleset(required_approving_review_count=0)]))
        self.assertIsNone(approver.ruleset_problem([{"name": "checks", "rules": [{"type": "required_status_checks"}]}]))
        self.assertIsNone(approver.ruleset_problem([]))
        with self.assertRaises(approver.ApproverError):
            approver.ruleset_problem([True])  # type: ignore[list-item]


class ApprovalGateTest(unittest.TestCase):
    """svc.approval_gate_problem: every active branch ruleset of the repository, and classic protection."""

    class Client:
        repo = "o/r"

        def __init__(self, listed, details, protected, classic=()):
            self.listed, self.details, self.protected, self.classic = listed, details, protected, set(classic)
            self.paths: List[str] = []

        def request(self, method, path, paginate=False):
            self.paths.append(path)
            if path.startswith("repos/o/r/rulesets?"):
                return self.listed
            if path.startswith("repos/o/r/rulesets/"):
                return self.details[int(path.split("/")[-1].split("?")[0])]
            if path.startswith("repos/o/r/branches?protected=true"):
                return [{"name": name} for name in self.protected]
            name = urllib.parse.unquote(path.split("/branches/", 1)[1])
            return {"protected": True, "protection": {"enabled": name in self.classic}}

    def test_an_organization_ruleset_on_another_branch_counts(self) -> None:
        keeps = {"type": "pull_request", "parameters": {"required_approving_review_count": 1,
                                                        "dismiss_stale_reviews_on_push": False}}
        client = self.Client(
            [{"id": 1, "target": "branch", "enforcement": "active"},
             {"id": 2, "target": "branch", "enforcement": "evaluate"},
             {"id": 3, "target": "tag", "enforcement": "active"}],
            {1: {"id": 1, "name": "org: release branches", "rules": [keeps]}},
            ["main"],
        )
        self.assertIn("org: release branches", svc.approval_gate_problem(client))
        self.assertIn("repos/o/r/rulesets?includes_parents=true&per_page=100", client.paths)
        self.assertNotIn("repos/o/r/rulesets/2?includes_parents=true", client.paths, "evaluate mode enforces nothing")

    def test_classic_protection_on_any_branch_is_a_problem(self) -> None:
        client = self.Client([], {}, ["main", "release/1"], classic=["release/1"])
        self.assertIn("release/1 has classic branch protection", svc.approval_gate_problem(client))
        self.assertIn("repos/o/r/branches/release%2F1", client.paths)

    def test_a_repository_whose_approvals_never_outlive_a_push(self) -> None:
        fresh = {"type": "pull_request", "parameters": {"required_approving_review_count": 1,
                                                        "dismiss_stale_reviews_on_push": True}}
        client = self.Client([{"id": 1, "target": "branch", "enforcement": "active"}],
                             {1: {"id": 1, "name": "main", "rules": [fresh]}}, ["main"])
        self.assertIsNone(svc.approval_gate_problem(client))

    def test_too_many_protected_branches_to_check(self) -> None:
        client = self.Client([], {}, [f"b{i}" for i in range(svc.MAX_PROTECTED_BRANCHES_CHECKED + 1)])
        self.assertIn("protected branches", svc.approval_gate_problem(client))


class ClassicProtectionTest(unittest.TestCase):
    def test_only_the_classic_switch_counts(self) -> None:
        class Client:
            repo = "o/r"

            def __init__(self, answer):
                self.answer = answer
                self.paths = []

            def request(self, method, path):
                self.paths.append(path)
                return self.answer

        ruleset_only = Client({"protected": True, "protection": {"enabled": False}})
        self.assertFalse(svc.classic_branch_protection(ruleset_only, "release/1"))
        self.assertEqual(ruleset_only.paths, ["repos/o/r/branches/release%2F1"])
        self.assertTrue(svc.classic_branch_protection(Client({"protection": {"enabled": True}}), "main"))
        with self.assertRaises(svc.ServiceError):
            svc.classic_branch_protection(Client({"protected": True}), "main")


class RecorderReadSettingTest(unittest.TestCase):
    def test_unreadable_only_when_an_attached_store_fails(self) -> None:
        from code_review_service import dashboard_execution

        class Store:
            def __init__(self, fail: bool) -> None:
                self.fail = fail

            def get_setting(self, key):
                if self.fail:
                    raise OSError("database is locked")
                return {"value": {"repositories": {"o/r": {"enabled": False}}}}

        self.assertEqual(dashboard_execution.DashboardRecorder(None).read_setting("k"), (None, True))
        self.assertEqual(dashboard_execution.DashboardRecorder(Store(True), logger=lambda _m: None).read_setting("k"),
                         (None, False))
        self.assertEqual(dashboard_execution.DashboardRecorder(Store(False)).read_setting("k"),
                         ({"repositories": {"o/r": {"enabled": False}}}, True))
        self.assertTrue(dashboard_execution.dashboard_configured({"dashboard": {"enabled": True}}))
        self.assertFalse(dashboard_execution.dashboard_configured({"dashboard": {"enabled": False}}))


class ReviewPrWiringTest(unittest.TestCase):
    """review_pr settles approval once, after a confirmed POST, with the review's verdict."""

    def _review(self, findings: List[Dict[str, Any]], extra_files: Optional[List[Dict[str, Any]]] = None,
                failing: tuple = (), required: tuple = (), post_error: Optional[Exception] = None,
                dry_run: bool = False, dashboard: bool = False, stale_note: str = "", reviewed_before: bool = False):
        from tests.test_progress_comment import _FakeClient

        events: List[str] = []

        class Client(_FakeClient):
            def list_files(self, number):
                return super().list_files(number) + list(extra_files or [])

            def get_pr(self, number):
                return {"head": {"sha": "abc123456789"}, "base": {"ref": "main"}, "state": "open"}

            def create_review(self, number, commit_id, body, comments, event="COMMENT"):
                if post_error is not None:
                    self.review_calls += 1
                    raise post_error
                return super().create_review(number, commit_id, body, comments, event)

        config = {
            "agents": [{"id": i, "prompt_path": "x", **({"required": True} if i in required else {})} for i in "abc"],
            "agent_runner": {"command": ["r", "{model_policy_args}"]},
            "max_review_comments": 30, "max_diff_chars": 180000, "min_successful_agents": 2,
            "marker": svc.MARKER, "summary_marker": svc.SUMMARY_MARKER, "progress_marker": svc.PROGRESS_MARKER,
            "progress_comment": {"enabled": True}, "executive_summary": {"enabled": False},
            **({"dashboard": {"enabled": True}} if dashboard else {}),
        }
        client = Client()
        calls: List[Dict[str, Any]] = []
        self.withdrawn: List[Dict[str, Any]] = []

        def settle(**kwargs):
            events.append("settle")
            calls.append(kwargs)
            return "Approved by approver-bot at abc123456789."

        def withdraw(**kwargs):
            events.append("withdraw")
            self.withdrawn.append(kwargs)
            return stale_note

        def run_agent(agent, *a, **k):
            events.append("agent")
            if agent["id"] in failing:
                return {"agent": agent["id"], "error": "timed out"}
            return {"agent": agent["id"], "summary": "ok", "findings": findings}

        with tempfile.TemporaryDirectory() as tmp:
            config["work_dir"] = str(Path(tmp) / "work")
            pr = {"number": 3, "head": {"sha": "abc123456789"}, "base": {"sha": "b" * 12, "ref": "main"}, "title": "t",
                  "body": "", "user": {"login": "dev"}}
            with mock.patch.object(svc, "run_agent", run_agent), \
                 mock.patch.object(svc, "clone_pr_source", lambda repo, n, h, run_dir, **kw: run_dir.mkdir(parents=True, exist_ok=True)), \
                 mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""), \
                 mock.patch.object(approver, "settle", settle), \
                 mock.patch.object(approver, "withdraw_stale", withdraw):
                state = {"reviewed": {"3": {"head_sha": "abc123456789"}}} if reviewed_before else {"reviewed": {}}
                try:
                    svc.review_pr(client, config, Path(tmp) / "config" / "reviewer.json", pr, state,
                                  dry_run=dry_run, force=reviewed_before)
                except svc.ServiceError:
                    pass
        return client, calls, events

    def test_a_clean_review_settles_with_no_reasons_and_reports_it(self) -> None:
        client, calls, events = self._review([])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["reasons"], [])
        self.assertEqual((calls[0]["repo"], calls[0]["number"], calls[0]["head_sha"], calls[0]["pr_author"],
                          calls[0]["base_ref"]), ("owner/repo", 3, "abc123456789", "dev", "main"))
        self.assertEqual(calls[0]["files_total"], 1)
        self.assertEqual(calls[0]["reviewed_diff"], approver.diff_identity(client.list_files(3)))
        self.assertEqual(calls[0]["reviewer_login"](), "review-of-legends-bot")
        self.assertTrue(callable(calls[0]["approval_gate"]))
        # No dashboard here: the switch is the config's, readable.
        self.assertEqual(calls[0]["read_stored"](), (None, True))
        # The App's own review stays a COMMENT (approval.enabled is off).
        self.assertEqual(client.review_events, ["COMMENT"])
        self.assertIn("Approved by approver-bot", client.progress_bodies[-1])
        # Earlier approvals of other commits are checked once, before any agent runs.
        self.assertEqual([(kw["number"], kw["head_sha"]) for kw in self.withdrawn], [(3, "abc123456789")])
        self.assertEqual(events[0], "withdraw")
        self.assertEqual(events[-1], "settle")

    def test_a_head_reviewed_again_withdraws_its_own_approval_before_the_agents(self) -> None:
        self._review([], reviewed_before=True)
        self.assertIs(self.withdrawn[0]["include_head"], True)
        self._review([])
        self.assertIs(self.withdrawn[0]["include_head"], False)

    def test_stale_approvals_are_checked_even_when_the_review_is_never_posted(self) -> None:
        client, calls, events = self._review([], failing=("a", "b"))
        self.assertEqual(client.review_calls, 0, "quorum not met: nothing posted")
        self.assertEqual(calls, [])
        self.assertEqual(events[0], "withdraw")

    def test_a_dashboard_store_that_did_not_open_makes_the_switch_unreadable(self) -> None:
        """Configured but not attached: the dashboard may have switched the repository off."""
        _, calls, _ = self._review([], dashboard=True)
        self.assertIs(calls[0]["read_stored"]()[1], False)

    def test_the_switch_is_read_again_on_every_try(self) -> None:
        # review_pr hands settlement a reader, not a snapshot: each call reads the dashboard again.
        _, calls, _ = self._review([])
        on, off = {"repositories": {"owner/repo": {"enabled": True}}}, {"repositories": {"owner/repo": {"enabled": False}}}
        with mock.patch.object(svc.dashboard_execution.DashboardRecorder, "read_setting",
                               side_effect=[(on, True), (off, True)]) as read_setting:
            self.assertEqual([calls[0]["read_stored"]() for _ in range(2)], [(on, True), (off, True)])
        self.assertEqual([call.args[-1] for call in read_setting.call_args_list], [approver.SETTING] * 2)
        # A configured dashboard whose store is attached: its answers come back as the store gave them,
        # readable, and unreadable when a read fails (never the service's own setting instead).
        _, calls, _ = self._review([], dashboard=True)
        with mock.patch.object(svc.dashboard_execution.DashboardRecorder, "has_store",
                               new_callable=mock.PropertyMock, return_value=True), \
                mock.patch.object(svc.dashboard_execution.DashboardRecorder, "read_setting",
                                  side_effect=[(on, True), (off, True), (None, False)]):
            self.assertEqual([calls[0]["read_stored"]() for _ in range(3)], [(on, True), (off, True), (None, False)])

    def test_an_earlier_approval_left_standing_is_said_when_no_review_is_posted(self) -> None:
        note = "An approval by approver-bot of an earlier commit could not be dismissed (HTTP 403); dismiss it by hand."
        client, calls, _ = self._review([], failing=("a", "b"), stale_note=note)
        self.assertEqual(calls, [])
        self.assertIn("dismiss it by hand", client.progress_bodies[-1])

    def test_an_unposted_or_unconfirmed_review_never_reaches_the_approver(self) -> None:
        definite = svc.ServiceError("HTTP 422 Unprocessable")
        definite.status_code = 422
        unknown = svc.ServiceError("connection reset")
        unknown.transport_error = True
        for error in (definite, unknown):
            client, calls, _ = self._review([], post_error=error)
            self.assertEqual(client.review_calls, 1, error)
            self.assertEqual(calls, [], error)
        _, calls, events = self._review([], dry_run=True)
        self.assertEqual(calls, [])
        self.assertNotIn("withdraw", events, "a dry run touches no approval")

    def test_a_failed_agent_settles_with_a_reason(self) -> None:
        _, calls, _ = self._review([], failing=("c",))
        self.assertEqual(len(calls), 1)
        self.assertIn("not every agent finished", calls[0]["reasons"])

    def test_a_required_reviewers_failed_verdict_settles_with_a_reason(self) -> None:
        finding = {"title": "[P1] broken", "body": "b", "priority": 1, "severity": "high",
                   "file": "a.py", "line": 2, "confidence": 0.9}
        _, calls, _ = self._review([finding], required=("a",))
        self.assertIn("a required reviewer failed", calls[0]["reasons"])
        self.assertIn("a P0/P1 finding", calls[0]["reasons"])

    def test_a_file_the_agents_did_not_read_settles_with_a_reason(self) -> None:
        """A documentation file left out by the review scope: the review passes, but not every
        file was reviewed, so it is not approved."""
        readme = {"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0, "changes": 1,
                  "patch": "@@ -1,1 +1,2 @@\n context\n+added\n"}
        _, calls, _ = self._review([], extra_files=[readme])
        self.assertEqual(calls[0]["reasons"], ["1 changed file(s) not reviewed in full (documentation 1)"])
        self.assertEqual(calls[0]["files_total"], 2)

    def test_a_p1_finding_settles_with_a_reason(self) -> None:
        finding = {"title": "[P1] broken", "body": "b", "priority": 1, "severity": "high",
                   "file": "x.py", "line": 1, "confidence": 0.9}
        _, calls, _ = self._review([finding])
        self.assertEqual(len(calls), 1)
        self.assertIn("a P0/P1 finding", calls[0]["reasons"])


class ApproverCommandTest(unittest.TestCase):
    """``approver set|status|clear`` against a fake gh on PATH."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.gh = root / "gh"
        self.gh.write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  "api user --jq .login") if [ -n "$GH_TOKEN" ]; then echo approver-bot; else echo "${HOST_LOGIN:-host-reviewer}"; fi ;;\n'
            '  *"pulls?per_page=1"*) echo 0 ;;\n'
            '  *"rules/branches"*) ;;\n'
            '  *".default_branch"*) echo main ;;\n'
            "  *) echo true ;;\n"
            "esac\n"
        )
        self.gh.chmod(0o755)
        self.config = root / "config" / "reviewer.json"
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({
            "repositories": ["o/r"],
            "agents": [{"id": i, "prompt_path": "x"} for i in "abc"],
            "gh_bin": str(self.gh),
            "auto_approve": {"token_path": "../keys/approver.token"},
        }), encoding="utf-8")
        self.key = root / "keys" / "approver.token"
        self.source = root / "pat.txt"
        # The host's gh login (no GH_TOKEN) is someone else, whatever the shell running the tests has.
        environ = mock.patch.dict(os.environ, {"GH_TOKEN": "", "HOST_LOGIN": "host-reviewer"})
        environ.start()
        self.addCleanup(environ.stop)

    def run_cli(self, *args: str, gate: Optional[str] = None) -> tuple:
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), \
             mock.patch.object(sys, "stdin", io.StringIO("")), \
             mock.patch.object(svc, "approval_gate_problem", lambda client: gate):
            code = svc.main(["--config", str(self.config), "approver", *args])
        return code, out.getvalue() + err.getvalue()

    def test_set_saves_a_fine_grained_key_privately(self) -> None:
        self.source.write_text(FINE + "\n")
        code, out = self.run_cli("set", "--token-file", str(self.source))
        self.assertEqual(code, 0, out)
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        self.assertEqual(approver.read_token(self.key), FINE)
        self.assertIn("approver-bot", out)
        self.assertNotIn(FINE, out)
        code, out = self.run_cli("status")
        self.assertEqual(code, 0, out)
        self.assertIn("approver key: %s -> approver-bot" % self.key.resolve(), out)
        self.assertIn("o/r: ok", out)
        self.assertIn("o/r: an approval does not outlive a push", out)
        code, out = self.run_cli("status", gate='the ruleset "develop" asks for an approval but keeps it on later pushes')
        self.assertIn('WARNING the ruleset "develop"', out)
        code, out = self.run_cli("clear")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.key.exists())

    def test_the_account_that_posts_the_reviews_cannot_be_the_approver(self) -> None:
        """Without an App the host's gh login posts the reviews: its own key is refused."""
        self.source.write_text(FINE)
        with mock.patch.dict(os.environ, {"HOST_LOGIN": "approver-bot"}):
            code, out = self.run_cli("set", "--token-file", str(self.source))
        self.assertEqual(code, 1)
        self.assertIn("posts the reviews", out)
        self.assertFalse(self.key.exists())

    def test_a_key_path_inside_the_installed_tree_is_refused(self) -> None:
        (self.config.parent.parent / "code_review_service").mkdir()
        data = json.loads(self.config.read_text())
        data["auto_approve"] = {"token_path": "approver.token"}
        self.config.write_text(json.dumps(data))
        self.source.write_text(FINE)
        code, out = self.run_cli("set", "--token-file", str(self.source))
        self.assertEqual(code, 1)
        self.assertIn("inside the installed tree", out)
        self.assertFalse((self.config.parent / "approver.token").exists())

    def test_a_classic_token_is_refused_unless_allowed(self) -> None:
        self.source.write_text(CLASSIC)
        code, out = self.run_cli("set", "--token-file", str(self.source))
        self.assertEqual(code, 1)
        self.assertIn("fine-grained", out)
        self.assertFalse(self.key.exists())
        code, out = self.run_cli("set", "--token-file", str(self.source), "--allow-broad-token")
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("status")
        self.assertIn("not a fine-grained token", out)

    def test_status_without_a_key_says_how_to_set_one(self) -> None:
        code, out = self.run_cli("status")
        self.assertEqual(code, 0, out)
        self.assertIn("not set", out)
        self.assertIn("o/r: on (config default)", out)


if __name__ == "__main__":
    unittest.main()
