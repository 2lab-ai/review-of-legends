"""Patches GitHub's file list leaves out are read from the pull request's whole diff."""

from __future__ import annotations

import io
import unittest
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

    def test_a_filled_patch_shorter_than_github_s_count_is_still_cut(self) -> None:
        files = [_file("scripts/big.js", additions=900, status="added")]
        filled, _ = pr_diff.fill_missing_patches(files, lambda: DIFF)
        self.assertEqual(self._not_read(filled), [("scripts/big.js", scope.CUT_PATCH)])


class _Response(io.BytesIO):
    def __init__(self, body, headers=None) -> None:
        super().__init__(body if isinstance(body, bytes) else body.encode("utf-8"))
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ClientListFilesTest(unittest.TestCase):
    def _client(self):
        # No gh login on CI: the constructor must not ask gh for a token.
        with mock.patch.object(svc.GitHubClient, "_load_token", return_value="token"):
            client = svc.GitHubClient("acme-corp/app")
        client._auth_token = lambda: "token"  # type: ignore[assignment]
        return client

    def test_list_files_reads_missing_patches_from_the_pull_request_diff(self) -> None:
        files = '[{"filename": "scripts/big.js", "status": "added", "additions": 3, "deletions": 0}]'
        seen = []

        def urlopen(request, timeout=None):
            seen.append((request.full_url, request.get_header("Accept")))
            return _Response(files if request.full_url.endswith("/files?per_page=100") else DIFF)

        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), mock.patch.object(svc, "log"):
            out = self._client().list_files(7)
        self.assertEqual(seen, [
            ("https://api.github.com/repos/acme-corp/app/pulls/7/files?per_page=100", "application/vnd.github+json"),
            ("https://api.github.com/repos/acme-corp/app/pulls/7", "application/vnd.github.v3.diff"),
        ])
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))

    def test_a_diff_that_is_not_utf8_is_still_read(self) -> None:
        # A Latin-1 file elsewhere in the pull request: the diff is not valid UTF-8.
        # Strict decoding raised UnicodeDecodeError, which failed the whole fetch.
        files = '[{"filename": "scripts/big.js", "status": "added", "additions": 3, "deletions": 0}]'
        latin1 = ("diff --git a/menu.txt b/menu.txt\n--- a/menu.txt\n+++ b/menu.txt\n@@ -1 +1 @@\n-caf").encode() \
            + b"\xe9\n+the\n" + DIFF.encode("utf-8")

        def urlopen(request, timeout=None):
            return _Response(files if request.full_url.endswith("/files?per_page=100") else latin1)

        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), mock.patch.object(svc, "log"):
            out = self._client().list_files(7)
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))

    def test_a_failed_diff_fetch_leaves_the_files_as_github_sent_them(self) -> None:
        files = '[{"filename": "scripts/big.js", "status": "added", "additions": 3, "deletions": 0}]'

        def urlopen(request, timeout=None):
            if request.full_url.endswith("/files?per_page=100"):
                return _Response(files)
            raise svc.urllib.error.HTTPError(request.full_url, 406, "diff too large", {}, io.BytesIO(b"too large"))

        logged = []
        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), mock.patch.object(svc, "log", logged.append):
            out = self._client().list_files(7)
        self.assertNotIn("patch", out[0])
        self.assertTrue(any("stay unread" in line for line in logged), logged)


if __name__ == "__main__":
    unittest.main()
