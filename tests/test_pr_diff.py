"""Patches GitHub's file list leaves out are read from the pull request's whole diff."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from code_review_service import pr_diff
from code_review_service import review_scope as scope
from code_review_service import service as svc

# A pull request diff as GitHub's ``application/vnd.github.v3.diff`` sends it.
DIFF = "\n".join([
    "diff --git a/app.py b/app.py",
    "index 1111111..2222222 100644",
    "--- a/app.py",
    "+++ b/app.py",
    "@@ -1,2 +1,2 @@",
    " keep",
    "-old",
    "+new",
    "diff --git a/scripts/big.js b/scripts/big.js",
    "new file mode 100644",
    "index 0000000..3333333",
    "--- /dev/null",
    "+++ b/scripts/big.js",
    "@@ -0,0 +1,3 @@",
    "+const a = 1",
    "++++ an added line that starts with three pluses",
    "+--- an added line that starts with three minuses",
    "\\ No newline at end of file",
    "diff --git a/gone.sql b/gone.sql",
    "deleted file mode 100644",
    "index 4444444..0000000",
    "--- a/gone.sql",
    "+++ /dev/null",
    "@@ -1,1 +0,0 @@",
    "-DROP TABLE x;",
    "diff --git a/old/name.py b/new/name.py",
    "similarity index 90%",
    "rename from old/name.py",
    "rename to new/name.py",
    "index 5555555..6666666 100644",
    "--- a/old/name.py",
    "+++ b/new/name.py",
    "@@ -3,1 +3,1 @@",
    "-x = 1",
    "+x = 2",
    "diff --git a/logo.png b/logo.png",
    "new file mode 100644",
    "index 0000000..7777777",
    "Binary files /dev/null and b/logo.png differ",
    'diff --git "a/caf\\303\\251 menu.txt" "b/caf\\303\\251 menu.txt"',
    "index 8888888..9999999 100644",
    '--- "a/caf\\303\\251 menu.txt"',
    '+++ "b/caf\\303\\251 menu.txt"',
    "@@ -1 +1 @@",
    "-tea",
    "+coffee",
    "",
])


def _file(name: str, patch=None, additions: int = 1, deletions: int = 0, status: str = "modified", **extra):
    item = {"filename": name, "status": status, "additions": additions, "deletions": deletions}
    if patch is not None:
        item["patch"] = patch
    item.update(extra)
    return item


class PatchesFromDiffTest(unittest.TestCase):
    def test_each_file_gets_github_s_patch_shape(self) -> None:
        patches = pr_diff.patches_from_diff(DIFF)
        self.assertEqual(patches["app.py"], "@@ -1,2 +1,2 @@\n keep\n-old\n+new")
        # Hunk lines that look like ---/+++ headers stay in the patch.
        self.assertEqual(patches["scripts/big.js"], "\n".join([
            "@@ -0,0 +1,3 @@",
            "+const a = 1",
            "++++ an added line that starts with three pluses",
            "+--- an added line that starts with three minuses",
            "\\ No newline at end of file",
        ]))
        self.assertEqual(patches["gone.sql"], "@@ -1,1 +0,0 @@\n-DROP TABLE x;", "a deleted file is keyed by its old path")
        self.assertEqual(patches["new/name.py"], "@@ -3,1 +3,1 @@\n-x = 1\n+x = 2", "a rename is keyed by its new path")
        self.assertEqual(patches["café menu.txt"], "@@ -1 +1 @@\n-tea\n+coffee", "git's quoted octal path")
        self.assertNotIn("logo.png", patches, "a binary file has no patch")

    def test_a_patch_keeps_every_hunk(self) -> None:
        diff = "\n".join([
            "diff --git a/m.py b/m.py", "--- a/m.py", "+++ b/m.py",
            "@@ -1,1 +1,1 @@", "-a", "+b", "@@ -40,1 +40,2 @@", " c", "+d", "",
        ])
        self.assertEqual(pr_diff.patches_from_diff(diff)["m.py"], "@@ -1,1 +1,1 @@\n-a\n+b\n@@ -40,1 +40,2 @@\n c\n+d")

    def test_a_part_that_is_not_utf8_is_left_out_and_the_others_still_read(self) -> None:
        latin1 = b"diff --git a/menu.txt b/menu.txt\n--- a/menu.txt\n+++ b/menu.txt\n@@ -1 +1 @@\n-caf\xe9\n+the\n"
        patches = pr_diff.patches_from_diff(latin1 + DIFF.encode("utf-8"))
        self.assertNotIn("menu.txt", patches, "never read with replacement characters")
        self.assertIn("scripts/big.js", patches)

    def test_a_name_that_is_not_utf8_is_never_a_key(self) -> None:
        diff = '\n'.join(['diff --git "a/caf\\351.txt" "b/caf\\351.txt"', '--- "a/caf\\351.txt"',
                          '+++ "b/caf\\351.txt"', "@@ -1 +1 @@", "-a", "+b", ""])
        self.assertEqual(pr_diff.patches_from_diff(diff), {})

    def test_a_path_with_two_parts_is_not_filled(self) -> None:
        # A symlink replaced by a file: git deletes one and adds the other under one name.
        diff = "\n".join([
            "diff --git a/link b/link", "deleted file mode 120000", "--- a/link", "+++ /dev/null",
            "@@ -1 +0,0 @@", "-target", "\\ No newline at end of file",
            "diff --git a/link b/link", "new file mode 100644", "--- /dev/null", "+++ b/link",
            "@@ -0,0 +1 @@", "+text", "",
        ])
        self.assertEqual(pr_diff.patches_from_diff(diff), {})

    def test_a_diff_cut_inside_its_last_line_drops_that_part(self) -> None:
        whole = "diff --git a/z.py b/z.py\n--- a/z.py\n+++ b/z.py\n@@ -1 +1 @@\n-a\n+complete line\n"
        self.assertIn("z.py", pr_diff.patches_from_diff(DIFF.encode() + whole.encode()))
        self.assertNotIn("z.py", pr_diff.patches_from_diff(DIFF.encode() + whole.encode()[:-6]))
        self.assertIn("app.py", pr_diff.patches_from_diff(DIFF.encode() + whole.encode()[:-6]))
        # Cut inside the next part's header: the part before it is whole and still read.
        self.assertIn("z.py", pr_diff.patches_from_diff(DIFF.encode() + whole.encode() + b"diff --g"))

    def test_a_hunkless_header_names_a_path_only_when_both_names_agree(self) -> None:
        # A binary rename x -> y: its header names two paths, so it claims neither, and
        # the text file y in another part is still read.
        diff = "\n".join(["diff --git a/x b/y", "similarity index 100%", "rename from x", "rename to y",
                          "diff --git a/y b/y", "--- a/y", "+++ b/y", "@@ -1 +1 @@", "-a", "+b", ""])
        self.assertEqual(pr_diff.patches_from_diff(diff), {"y": "@@ -1 +1 @@\n-a\n+b"})
        # "a/x b/y b/x b/y" is the one file "x b/y", named the same on both sides.
        self.assertEqual(pr_diff._unquoted_same_path("diff --git a/x b/y b/x b/y"), "x b/y")
        self.assertIsNone(pr_diff._unquoted_same_path('diff --git "a/caf\\303\\251" "b/caf\\303\\251"'))

    def test_a_path_with_a_hunkless_second_part_is_not_filled(self) -> None:
        # A symlink replaced by a binary file: one part with a hunk, one without.
        diff = "\n".join([
            "diff --git a/link b/link", "deleted file mode 120000", "--- a/link", "+++ /dev/null",
            "@@ -1 +0,0 @@", "-target", "\\ No newline at end of file",
            "diff --git a/link b/link", "new file mode 100644", "Binary files /dev/null and b/link differ", "",
        ])
        self.assertEqual(pr_diff.patches_from_diff(diff), {})

    def test_a_rename_to_a_name_that_is_not_utf8_is_never_a_key(self) -> None:
        diff = "\n".join(['diff --git a/ok.txt "b/caf\\351.txt"', "--- a/ok.txt", '+++ "b/caf\\351.txt"',
                          "@@ -1 +1 @@", "-a", "+b", ""])
        # The new name is unreadable: the part is not keyed by the old one either.
        self.assertNotIn("caf\ufffd.txt", pr_diff.patches_from_diff(diff))
        self.assertNotIn("ok.txt", pr_diff.patches_from_diff(diff))

    def test_an_empty_or_hunkless_diff_gives_nothing(self) -> None:
        self.assertEqual(pr_diff.patches_from_diff(""), {})
        self.assertEqual(pr_diff.patches_from_diff("diff --git a/x b/x\nold mode 100644\nnew mode 100755\n"), {})


class FillMissingPatchesTest(unittest.TestCase):
    def test_only_files_without_a_patch_are_filled_from_one_diff_fetch(self) -> None:
        given = _file("app.py", patch="@@ -1 +1 @@\n-given\n+given2")
        big = _file("scripts/big.js", additions=3, status="added")
        logo = _file("logo.png", additions=0, status="added")
        files = [given, big, logo]
        calls = []
        out, filled = pr_diff.fill_missing_patches(files, lambda: calls.append(1) or DIFF)
        self.assertEqual(len(calls), 1)
        self.assertEqual(filled, ["scripts/big.js"])
        self.assertIs(out[0], given, "a file GitHub sent with a patch keeps it (GitHub's own patch wins)")
        self.assertTrue(out[1]["patch"].startswith("@@ -0,0 +1,3 @@"))
        self.assertNotIn("patch", big, "the caller's file is not changed")
        self.assertIs(out[2], logo)

    def test_no_diff_is_fetched_when_every_changed_file_has_a_patch(self) -> None:
        files = [_file("app.py", patch="@@ -1 +1 @@\n-a\n+b"), _file("logo.png", additions=0)]

        def fail():
            raise AssertionError("fetched")

        self.assertEqual(pr_diff.fill_missing_patches(files, fail), (files, []))

    def test_a_file_the_diff_does_not_carry_stays_without_a_patch(self) -> None:
        out, filled = pr_diff.fill_missing_patches([_file("huge.sql", additions=5000)], lambda: DIFF)
        self.assertEqual(filled, [])
        self.assertNotIn("patch", out[0])

    def test_one_fetch_fills_every_missing_patch(self) -> None:
        files = [_file("scripts/big.js", additions=3, status="added"),
                 _file("gone.sql", additions=0, deletions=1, status="removed"),
                 _file("new/name.py", additions=1, deletions=1, status="renamed")]
        calls = []
        out, filled = pr_diff.fill_missing_patches(files, lambda: calls.append(1) or DIFF)
        self.assertEqual(len(calls), 1)
        self.assertEqual(filled, ["scripts/big.js", "gone.sql", "new/name.py"])
        self.assertEqual(out[1]["patch"], "@@ -1,1 +0,0 @@\n-DROP TABLE x;")

    def test_a_patch_of_another_blob_is_not_used(self) -> None:
        # Same path, same line count, another revision: the index line names another blob.
        other = _file("scripts/big.js", additions=3, status="added", sha="9" * 40)
        self.assertEqual(pr_diff.fill_missing_patches([other], lambda: DIFF)[1], [])
        same = _file("scripts/big.js", additions=3, status="added", sha="3333333" + "a" * 33)
        self.assertEqual(pr_diff.fill_missing_patches([same], lambda: DIFF)[1], ["scripts/big.js"])
        # A removed file has no blob after the change: its old one matches.
        gone = _file("gone.sql", additions=0, deletions=1, status="removed", sha="4444444" + "b" * 33)
        self.assertEqual(pr_diff.fill_missing_patches([gone], lambda: DIFF)[1], ["gone.sql"])

    def test_the_same_total_split_otherwise_is_not_used(self) -> None:
        # app.py's patch adds 1 and deletes 1; GitHub says 2 added, 0 deleted.
        other = _file("app.py", additions=2, deletions=0)
        self.assertEqual(pr_diff.fill_missing_patches([other], lambda: DIFF)[1], [])

    def test_a_hunk_cut_short_is_not_used(self) -> None:
        # The header promises 2 old and 2 new lines; the trailing context line is missing.
        cut = "diff --git a/c.py b/c.py\n--- a/c.py\n+++ b/c.py\n@@ -1,2 +1,2 @@\n-a\n+b\n"
        self.assertEqual(pr_diff.fill_missing_patches([_file("c.py", additions=1, deletions=1)], lambda: cut)[1], [])

    def test_a_patch_whose_lines_differ_from_github_s_count_is_not_used(self) -> None:
        # Another revision's patch, or one cut short: the file stays unread instead.
        for additions in (2, 900):
            with self.subTest(additions=additions):
                out, filled = pr_diff.fill_missing_patches([_file("scripts/big.js", additions=additions)], lambda: DIFF)
                self.assertEqual(filled, [])
                self.assertNotIn("patch", out[0])


class ScopeAfterFillTest(unittest.TestCase):
    DEFAULTS = scope.settings_for({}, "acme-corp/app")

    def _not_read(self, files):
        selected = scope.select_files(files, self.DEFAULTS)
        _, shown = svc.diff_and_shown_files(list(selected.reviewed), max_chars=180000)
        return scope.files_not_read(selected, shown)

    def test_a_filled_file_is_read_and_the_review_is_not_partial(self) -> None:
        files = [_file("app.py", patch="@@ -1 +1 @@\n-a\n+b", additions=1, deletions=1),
                 _file("scripts/big.js", additions=3, status="added")]
        self.assertEqual(self._not_read(files), [("scripts/big.js", scope.NO_PATCH)], "before: unread")
        filled, _ = pr_diff.fill_missing_patches(files, lambda: DIFF)
        self.assertEqual(self._not_read(filled), [])

    def test_a_patch_of_another_size_leaves_the_file_unread(self) -> None:
        files = [_file("scripts/big.js", additions=900, status="added")]
        filled, _ = pr_diff.fill_missing_patches(files, lambda: DIFF)
        self.assertEqual(self._not_read(filled), [("scripts/big.js", scope.NO_PATCH)])


class ReviewPrFillTest(unittest.TestCase):
    def test_the_review_reads_a_file_github_sent_without_a_patch(self) -> None:
        compared = []

        class Client:
            repo = "acme-corp/app"
            reviews = []

            def bot_login(self):
                return "review-of-legends-bot"

            def list_files(self, number):
                return [_file("app.py", patch="@@ -1 +1 @@\n-old\n+new", additions=1, deletions=1),
                        _file("scripts/big.js", additions=3, status="added")]

            def compare_diff(self, base, head):
                compared.append((base, head))
                return DIFF.encode("utf-8")

            def get_pr(self, number):
                return {"base": {"sha": "b" * 40}, "head": {"sha": "c" * 40}}

            def repository_file(self, path, ref):
                return None  # no .github/rol.config

            def create_review(self, number, commit_id, body, comments, event="COMMENT"):
                self.reviews.append(body)
                return {"id": 1}

            def upsert_issue_comment(self, number, marker, body):
                return {"id": 2}

            def create_commit_status(self, *args, **kwargs):
                pass

        seen = []

        def fake_run_agent(agent, config, config_dir, run_dir, repo, pr, files, diff_text, *args, **kwargs):
            seen.append(diff_text)
            return {"agent": agent["id"], "summary": "ok", "findings": []}

        client = Client()
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            config = {
                "agents": [{"id": "correctness", "enabled": True, "prompt_path": "../agents/correctness.md"}],
                "agent_runner": {"command": ["true"]}, "min_successful_agents": 0, "max_review_comments": 30,
                "work_dir": str(Path(tmp) / "work"), "progress_comment": {"enabled": False},
                "executive_summary": {"enabled": False}, "visual_outline": {"enabled": False},
            }
            pr = {"number": 7, "head": {"sha": "c" * 40}, "base": {"ref": "main", "sha": "b" * 40},
                  "title": "t", "body": "", "user": {"login": "someone"}}
            identities = []
            real_identity = svc.approver.diff_identity

            def diff_identity(files):
                identities.append([dict(item) for item in files])
                return real_identity(files)

            settled = []

            def settle(**kwargs):
                settled.append(kwargs)
                return ""

            with mock.patch.object(svc, "clone_pr_source", lambda *a, **k: None), \
                    mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""), \
                    mock.patch.object(svc.approver, "diff_identity", diff_identity), \
                    mock.patch.object(svc.approver, "settle", settle), \
                    mock.patch.object(svc, "run_agent", fake_run_agent):
                svc.review_pr(client, config, root / "config" / "reviewer.json", pr, {"reviewed": {}})
        self.assertEqual(compared, [("b" * 40, "c" * 40)], "the diff of exactly the reviewed commits")
        # The approval is for GitHub's listing as it came, which a later listing reproduces.
        self.assertTrue(identities, "the approver was asked")
        self.assertNotIn("patch", next(item for item in identities[0] if item["filename"] == "scripts/big.js"))
        # A file came from the diff of base...head: the approval must also hold that base.
        self.assertEqual(settled[0]["reviewed_base"], "b" * 40)
        # The scope was read at that base too: a moved base re-checks it before approving.
        self.assertEqual(settled[0]["scope_base"], "b" * 40)
        self.assertTrue(settled[0]["scope_holds"]("b" * 40), "no file at either base: the same scope")
        self.assertIn("+const a = 1", seen[0])
        self.assertIn("Files read in full: 2/2\n", client.reviews[0])


class _Response(io.BytesIO):
    def __init__(self, body, headers=None) -> None:
        super().__init__(body if isinstance(body, bytes) else body.encode("utf-8"))
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ReviewFillTest(unittest.TestCase):
    """svc.fill_missing_patches: the diff of the reviewed commits, through the real client."""

    BASE, HEAD = "b" * 40, "c" * 40
    FILES = [{"filename": "scripts/big.js", "status": "added", "additions": 3, "deletions": 0}]

    def _client(self):
        # No gh login on CI: the constructor must not ask gh for a token.
        with mock.patch.object(svc.GitHubClient, "_load_token", return_value="token"):
            client = svc.GitHubClient("acme-corp/app")
        client._auth_token = lambda: "token"  # type: ignore[assignment]
        return client

    def unmoved(self) -> str:
        return '{"base": {"sha": "%s"}, "head": {"sha": "%s"}}' % (self.BASE, self.HEAD)

    def fill(self, urlopen, base=BASE, head=HEAD, logged=None):
        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), \
                mock.patch.object(svc, "log", (logged if logged is not None else []).append):
            return svc.fill_missing_patches(self._client(), [dict(item) for item in self.FILES], base, head, 7)

    def test_the_diff_of_exactly_the_reviewed_commits_fills_the_patch(self) -> None:
        seen = []

        def urlopen(request, timeout=None):
            seen.append((request.full_url, request.get_header("Accept")))
            return _Response(self.unmoved() if request.full_url.endswith("/pulls/7") else DIFF)

        out = self.fill(urlopen)
        self.assertEqual(seen, [
            (f"https://api.github.com/repos/acme-corp/app/compare/{self.BASE}...{self.HEAD}",
             "application/vnd.github.v3.diff"),
            # Read again after the diff: still the same base and head.
            ("https://api.github.com/repos/acme-corp/app/pulls/7", "application/vnd.github+json"),
        ])
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))

    def test_a_latin1_file_elsewhere_does_not_stop_the_fill(self) -> None:
        # Decoding the whole diff strictly raised UnicodeDecodeError and failed the fetch.
        latin1 = b"diff --git a/menu.txt b/menu.txt\n--- a/menu.txt\n+++ b/menu.txt\n@@ -1 +1 @@\n-caf\xe9\n+the\n"
        out = self.fill(lambda request, timeout=None: _Response(
            self.unmoved() if request.full_url.endswith("/pulls/7") else latin1 + DIFF.encode("utf-8")))
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))

    def test_a_refused_diff_leaves_the_files_as_github_sent_them(self) -> None:
        def urlopen(request, timeout=None):
            raise svc.urllib.error.HTTPError(request.full_url, 406, "diff too large", {}, io.BytesIO(b"too large"))

        logged = []
        out = self.fill(urlopen, logged=logged)
        self.assertNotIn("patch", out[0])
        self.assertTrue(any("stay unread" in line for line in logged), logged)

    def test_without_both_commits_nothing_is_fetched(self) -> None:
        def urlopen(request, timeout=None):
            raise AssertionError("fetched")

        self.assertNotIn("patch", self.fill(urlopen, base="")[0])
        self.assertNotIn("patch", self.fill(urlopen, head="")[0])

    def test_a_pull_request_that_moved_meanwhile_gets_nothing_filled(self) -> None:
        # Retargeted, or its base advanced: the file list may be of another comparison.
        moved = '{"base": {"sha": "%s"}, "head": {"sha": "%s"}}' % ("d" * 40, self.HEAD)

        def urlopen(request, timeout=None):
            return _Response(moved if request.full_url.endswith("/pulls/7") else DIFF)

        logged = []
        self.assertNotIn("patch", self.fill(urlopen, logged=logged)[0])
        self.assertTrue(any("moved while its files were read" in line for line in logged), logged)

    def test_a_raw_request_is_one_uncached_page(self) -> None:
        client = self._client()
        for flags in ({"paginate": True}, {"conditional": True}, {"with_next": True}):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                client.request("GET", "repos/acme-corp/app/pulls/7", accept="application/vnd.github.v3.diff", **flags)


if __name__ == "__main__":
    unittest.main()
