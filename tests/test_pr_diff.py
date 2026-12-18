"""Patches GitHub's file list leaves out are read from the pull request's whole diff."""

from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import threading
import time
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


def _patches(diff) -> dict:
    """Each file's patch in ``diff``, keyed by path: what the fill can use (pr_diff._parts)."""
    return {path: part[0] for path, part in pr_diff._parts(diff).items() if part[0]}


def _file(name: str, patch=None, additions: int = 1, deletions: int = 0, status: str = "modified", **extra):
    item = {"filename": name, "status": status, "additions": additions, "deletions": deletions}
    if patch is not None:
        item["patch"] = patch
    item.update(extra)
    return item


class PatchesFromDiffTest(unittest.TestCase):
    def test_each_file_gets_github_s_patch_shape(self) -> None:
        patches = _patches(DIFF)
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
        out, filled = pr_diff.fill_missing_patches([_file("m.py", additions=2, deletions=1)], lambda: diff)
        self.assertEqual(list(filled), ["m.py"])
        self.assertEqual(out[0]["patch"], "@@ -1,1 +1,1 @@\n-a\n+b\n@@ -40,1 +40,2 @@\n c\n+d")

    def test_a_part_that_is_not_utf8_is_left_out_and_the_others_still_read(self) -> None:
        latin1 = b"diff --git a/menu.txt b/menu.txt\n--- a/menu.txt\n+++ b/menu.txt\n@@ -1 +1 @@\n-caf\xe9\n+the\n"
        patches = _patches(latin1 + DIFF.encode("utf-8"))
        self.assertNotIn("menu.txt", patches, "never read with replacement characters")
        self.assertIn("scripts/big.js", patches)

    def test_a_name_that_is_not_utf8_is_never_a_key(self) -> None:
        diff = '\n'.join(['diff --git "a/caf\\351.txt" "b/caf\\351.txt"', '--- "a/caf\\351.txt"',
                          '+++ "b/caf\\351.txt"', "@@ -1 +1 @@", "-a", "+b", ""])
        self.assertEqual(_patches(diff), {})

    def test_a_path_with_two_parts_is_not_filled(self) -> None:
        # A symlink replaced by a file: git deletes one and adds the other under one name.
        diff = "\n".join([
            "diff --git a/link b/link", "deleted file mode 120000", "--- a/link", "+++ /dev/null",
            "@@ -1 +0,0 @@", "-target", "\\ No newline at end of file",
            "diff --git a/link b/link", "new file mode 100644", "--- /dev/null", "+++ b/link",
            "@@ -0,0 +1 @@", "+text", "",
        ])
        self.assertEqual(_patches(diff), {})

    def test_a_diff_cut_inside_its_last_line_drops_that_part(self) -> None:
        whole = "diff --git a/z.py b/z.py\n--- a/z.py\n+++ b/z.py\n@@ -1 +1 @@\n-a\n+complete line\n"
        self.assertIn("z.py", _patches(DIFF.encode() + whole.encode()))
        self.assertNotIn("z.py", _patches(DIFF.encode() + whole.encode()[:-6]))
        self.assertIn("app.py", _patches(DIFF.encode() + whole.encode()[:-6]))
        # Cut inside the next part's header: the part before it is whole and still read.
        self.assertIn("z.py", _patches(DIFF.encode() + whole.encode() + b"diff --g"))

    def test_a_hunkless_header_names_a_path_only_when_both_names_agree(self) -> None:
        # A binary rename x -> y: its header names two paths, so it claims neither, and
        # the text file y in another part is still read.
        diff = "\n".join(["diff --git a/x b/y", "similarity index 100%", "rename from x", "rename to y",
                          "diff --git a/y b/y", "--- a/y", "+++ b/y", "@@ -1 +1 @@", "-a", "+b", ""])
        self.assertEqual(_patches(diff), {"y": "@@ -1 +1 @@\n-a\n+b"})
        # "a/x b/y b/x b/y" is the one file "x b/y", named the same on both sides; quoted names
        # that agree name one path too, and quoted names that differ name none.
        self.assertEqual(pr_diff._same_path("diff --git a/x b/y b/x b/y"), "x b/y")
        self.assertEqual(pr_diff._same_path('diff --git "a/caf\\303\\251" "b/caf\\303\\251"'), "caf\u00e9")
        self.assertIsNone(pr_diff._same_path('diff --git "a/caf\\303\\251" "b/the"'))

    def test_a_hunkless_rename_claims_no_path(self) -> None:
        # git -M: a change to the file "x b/y", then the pure rename x -> "y b/x b/y", whose
        # header reads "a/x b/y b/x b/y" too. The rename names two paths: the patch of "x b/y" stays.
        diff = "\n".join([
            "diff --git a/x b/y b/x b/y", "index 3367afd..3e75765 100644", "--- a/x b/y\t", "+++ b/x b/y\t",
            "@@ -1 +1 @@", "-old", "+new",
            "diff --git a/x b/y b/x b/y", "similarity index 100%", "rename from x", "rename to y b/x b/y", "",
        ])
        self.assertEqual(_patches(diff), {"x b/y": "@@ -1 +1 @@\n-old\n+new"})

    def test_a_quoted_path_with_a_hunkless_second_part_is_not_filled(self) -> None:
        # git's own output for a binary file "café" replaced by a symlink: a hunkless binary
        # deletion and a symlink addition, both under the quoted name.
        diff = "\n".join([
            'diff --git "a/caf\\303\\251" "b/caf\\303\\251"', "deleted file mode 100644", "index 9583496..0000000",
            'Binary files "a/caf\\303\\251" and /dev/null differ',
            'diff --git "a/caf\\303\\251" "b/caf\\303\\251"', "new file mode 120000", "index 0000000..1de5659",
            "--- /dev/null", '+++ "b/caf\\303\\251"', "@@ -0,0 +1 @@", "+target", "\\ No newline at end of file", "",
        ])
        changed = _file("caf\u00e9", additions=1, deletions=0, status="changed",
                        sha="1de565933b05f74c75ff9a6520af5f9f8a5a2f1d")
        out, filled = pr_diff.fill_missing_patches([changed], lambda: diff)
        self.assertEqual(list(filled), [])
        self.assertNotIn("patch", out[0])

    def test_quoted_names_decode_git_s_escapes(self) -> None:
        diff = "\n".join(['diff --git "a/tab\\there \\"q\\".txt" "b/tab\\there \\"q\\".txt"',
                          '--- "a/tab\\there \\"q\\".txt"', '+++ "b/tab\\there \\"q\\".txt"',
                          "@@ -1 +1 @@", "-a", "+b", ""])
        self.assertEqual(_patches(diff), {'tab\there "q".txt': "@@ -1 +1 @@\n-a\n+b"})

    def test_hunk_lines_that_look_like_file_headers_stay_in_the_patch(self) -> None:
        # A deleted line "-- a/decoy.py" and an added line "++ b/decoy.py" read as "--- " and "+++ ".
        diff = "\n".join([
            "diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py",
            "@@ -1,3 +1,3 @@", " keep", "-old", "--- a/decoy.py", "+new", "+++ b/decoy.py", "",
        ])
        out, _ = pr_diff.fill_missing_patches([_file("app.py", additions=2, deletions=2)], lambda: diff)
        self.assertEqual(out[0]["patch"], "@@ -1,3 +1,3 @@\n keep\n-old\n--- a/decoy.py\n+new\n+++ b/decoy.py")

    def test_a_path_with_a_hunkless_second_part_is_not_filled(self) -> None:
        # A symlink replaced by a binary file: one part with a hunk, one without.
        diff = "\n".join([
            "diff --git a/link b/link", "deleted file mode 120000", "--- a/link", "+++ /dev/null",
            "@@ -1 +0,0 @@", "-target", "\\ No newline at end of file",
            "diff --git a/link b/link", "new file mode 100644", "Binary files /dev/null and b/link differ", "",
        ])
        self.assertEqual(_patches(diff), {})

    def test_a_rename_to_a_name_that_is_not_utf8_is_never_a_key(self) -> None:
        diff = "\n".join(['diff --git a/ok.txt "b/caf\\351.txt"', "--- a/ok.txt", '+++ "b/caf\\351.txt"',
                          "@@ -1 +1 @@", "-a", "+b", ""])
        # The new name is unreadable: the part is not keyed by the old one either.
        self.assertNotIn("caf\ufffd.txt", _patches(diff))
        self.assertNotIn("ok.txt", _patches(diff))

    def test_an_empty_or_hunkless_diff_gives_nothing(self) -> None:
        self.assertEqual(_patches(""), {})
        self.assertEqual(_patches("diff --git a/x b/x\nold mode 100644\nnew mode 100755\n"), {})


class FillMissingPatchesTest(unittest.TestCase):
    def test_only_files_without_a_patch_are_filled_from_one_diff_fetch(self) -> None:
        given = _file("app.py", patch="@@ -1 +1 @@\n-given\n+given2")
        big = _file("scripts/big.js", additions=3, status="added")
        logo = _file("logo.png", additions=0, status="added")
        files = [given, big, logo]
        calls = []
        out, filled = pr_diff.fill_missing_patches(files, lambda: calls.append(1) or DIFF)
        self.assertEqual(len(calls), 1)
        self.assertEqual(filled, {"scripts/big.js": ("0000000", "3333333", "", "100644", "")},
                         "each filled path with its blobs, modes and old path (none: an added file)")
        self.assertIs(out[0], given, "a file GitHub sent with a patch keeps it (GitHub's own patch wins)")
        self.assertTrue(out[1]["patch"].startswith("@@ -0,0 +1,3 @@"))
        self.assertNotIn("patch", big, "the caller's file is not changed")
        self.assertIs(out[2], logo)

    def test_no_diff_is_fetched_when_every_changed_file_has_a_patch(self) -> None:
        files = [_file("app.py", patch="@@ -1 +1 @@\n-a\n+b"), _file("logo.png", additions=0)]

        def fail():
            raise AssertionError("fetched")

        self.assertEqual(pr_diff.fill_missing_patches(files, fail), (files, {}))

    def test_a_file_the_diff_does_not_carry_stays_without_a_patch(self) -> None:
        out, filled = pr_diff.fill_missing_patches([_file("huge.sql", additions=5000)], lambda: DIFF)
        self.assertEqual(list(filled), [])
        self.assertNotIn("patch", out[0])

    def test_one_fetch_fills_every_missing_patch(self) -> None:
        files = [_file("scripts/big.js", additions=3, status="added"),
                 _file("gone.sql", additions=0, deletions=1, status="removed"),
                 _file("new/name.py", additions=1, deletions=1, status="renamed")]
        calls = []
        out, filled = pr_diff.fill_missing_patches(files, lambda: calls.append(1) or DIFF)
        self.assertEqual(len(calls), 1)
        self.assertEqual(list(filled), ["scripts/big.js", "gone.sql", "new/name.py"])
        self.assertEqual(out[1]["patch"], "@@ -1,1 +0,0 @@\n-DROP TABLE x;")

    def test_a_patch_of_another_blob_is_not_used(self) -> None:
        # Same path, same line count, another revision: the index line names another blob.
        other = _file("scripts/big.js", additions=3, status="added", sha="9" * 40)
        self.assertEqual(list(pr_diff.fill_missing_patches([other], lambda: DIFF)[1]), [])
        same = _file("scripts/big.js", additions=3, status="added", sha="3333333" + "a" * 33)
        self.assertEqual(list(pr_diff.fill_missing_patches([same], lambda: DIFF)[1]), ["scripts/big.js"])
        # A removed file has no blob after the change: its old one matches.
        gone = _file("gone.sql", additions=0, deletions=1, status="removed", sha="4444444" + "b" * 33)
        self.assertEqual(list(pr_diff.fill_missing_patches([gone], lambda: DIFF)[1]), ["gone.sql"])

    def test_the_same_total_split_otherwise_is_not_used(self) -> None:
        # app.py's patch adds 1 and deletes 1; GitHub says 2 added, 0 deleted.
        other = _file("app.py", additions=2, deletions=0)
        self.assertEqual(list(pr_diff.fill_missing_patches([other], lambda: DIFF)[1]), [])

    def test_a_hunk_cut_short_is_not_used(self) -> None:
        # The header promises 2 old and 2 new lines; the trailing context line is missing.
        cut = "diff --git a/c.py b/c.py\n--- a/c.py\n+++ b/c.py\n@@ -1,2 +1,2 @@\n-a\n+b\n"
        self.assertEqual(list(pr_diff.fill_missing_patches([_file("c.py", additions=1, deletions=1)], lambda: cut)[1]), [])

    def test_a_hunk_line_without_a_diff_prefix_is_not_used(self) -> None:
        # Only " ", "+", "-" and "\\" start a hunk line: other text (a cut marker, an empty
        # line) is not the file's context, and the patch is not counted as read in full.
        # Counted as context, either one would complete the hunk's 3 old and 3 new lines.
        for stray in ("[diff truncated]", ""):
            with self.subTest(stray=stray):
                diff = "\n".join(["diff --git a/c.py b/c.py", "--- a/c.py", "+++ b/c.py",
                                  "@@ -1,3 +1,3 @@", " keep", stray, "-old", "+new", ""])
                self.assertEqual(list(pr_diff.fill_missing_patches([_file("c.py", additions=1, deletions=1)], lambda: diff)[1]), [])

    def test_no_diff_is_fetched_for_files_the_caller_does_not_want(self) -> None:
        fetch = mock.Mock(return_value=DIFF)
        files = [_file("scripts/big.js", additions=3, status="added")]
        self.assertEqual(pr_diff.fill_missing_patches(files, fetch, wanted=lambda item: False), (files, {}))
        fetch.assert_not_called()
        out, filled = pr_diff.fill_missing_patches(files + [_file("gone.sql", additions=0, deletions=1, status="removed")],
                                                   fetch, wanted=lambda item: item["filename"] == "gone.sql")
        self.assertEqual(list(filled), ["gone.sql"], "only the wanted file is filled")
        self.assertNotIn("patch", out[0])

    def test_a_patch_whose_lines_differ_from_github_s_count_is_not_used(self) -> None:
        # Another revision's patch, or one cut short: the file stays unread instead.
        for additions in (2, 900):
            with self.subTest(additions=additions):
                out, filled = pr_diff.fill_missing_patches([_file("scripts/big.js", additions=additions)], lambda: DIFF)
                self.assertEqual(list(filled), [])
                self.assertNotIn("patch", out[0])


class PatchTurnsTest(unittest.TestCase):
    """pr_diff.patch_turns: a patch turns one file text into exactly another, last newline included."""

    CASES = (
        ("a whole hunk", "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c", "a\nb\nc\n", "a\nB\nc\n", True),
        ("another new line", "@@ -1,3 +1,3 @@\n a\n-b\n+X\n c", "a\nb\nc\n", "a\nB\nc\n", False),
        ("an unchanged tail", "@@ -2 +2 @@\n-b\n+B", "a\nb\nc\n", "a\nB\nc\n", True),
        ("a tail that differs", "@@ -1,2 +1,2 @@\n a\n-b\n+B", "a\nb\nc\n", "a\nB\nd\n", False),
        ("a tail whose newline differs", "@@ -2 +2 @@\n-b\n+B", "a\nb\nc\n", "a\nB\nc", False),
        ("an added file", "@@ -0,0 +1,2 @@\n+x\n+y", None, "x\ny\n", True),
        ("an added file without a last newline", "@@ -0,0 +1,2 @@\n+x\n+y\n\\ No newline at end of file", None, "x\ny", True),
        ("a last newline the patch does not show", "@@ -0,0 +1,2 @@\n+x\n+y", None, "x\ny", False),
        ("a removed file", "@@ -1,2 +0,0 @@\n-x\n-y", "x\ny\n", None, True),
        ("a last newline added", "@@ -1,2 +1,2 @@\n a\n-b\n\\ No newline at end of file\n+b", "a\nb", "a\nb\n", True),
        ("a last newline dropped", "@@ -1,2 +1,2 @@\n a\n-b\n+b\n\\ No newline at end of file", "a\nb\n", "a\nb", True),
        ("a dropped newline still there", "@@ -1,2 +1,2 @@\n a\n-b\n+b\n\\ No newline at end of file", "a\nb\n", "a\nb\n", False),
        ("a symlink", "@@ -1 +1 @@\n-old/t\n\\ No newline at end of file\n+new/t\n\\ No newline at end of file",
         "old/t", "new/t", True),
        ("two hunks", "@@ -1,1 +1,1 @@\n-a\n+b\n@@ -3,1 +3,2 @@\n c\n+d", "a\nx\nc\n", "b\nx\nc\nd\n", True),
        # The marker says the line before it is its side's last: no line of that side may follow.
        ("a misplaced end-of-file marker", "@@ -0,0 +1,2 @@\n+x\n\\ No newline at end of file\n+y", None, "x\ny", False),
        ("a backslash line that is not the marker", "@@ -0,0 +1 @@\n+x\n\\ oops", None, "x", False),
        # A side marked as ending has no line after it, in the tail or between hunks either.
        ("an end-of-file marker before an unchanged tail",
         "@@ -1 +1 @@\n-old\n+new\n\\ No newline at end of file", "old\nkeep\n", "new\nkeep\n", False),
        ("an end-of-file marker before another hunk",
         "@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+b\n@@ -3 +3 @@\n-c\n+d", "a\nx\nc\n", "b\nx\nd\n", False),
        ("an end-of-file marker on both sides before one more line",
         "@@ -1 +1 @@\n a\n\\ No newline at end of file", "a\nb", "a\nb", False),
        # A marker right after a hunk header belongs to no line of that hunk.
        ("an end-of-file marker right after a hunk header",
         "@@ -1 +1 @@\n-a\n+b\n@@ -2 +1,0 @@\n\\ No newline at end of file\n-x", "a\nx\n", "b", False),
        ("a line between hunks that differs", "@@ -1 +1 @@\n-a\n+b\n@@ -3 +3 @@\n-c\n+d", "a\nx\nc\n", "b\nY\nd\n", False),
        ("a hunk past the end", "@@ -9 +9 @@\n-a\n+b", "a\n", "b\n", False),
        # The right text, but a new-side start that is not where the hunk lands.
        ("a new side that starts too late", "@@ -1 +2 @@\n-old\n+new", "old\n", "new\n", False),
        ("a new side that starts too early", "@@ -2 +1 @@\n-b\n+B", "a\nb\n", "a\nB\n", False),
    )

    def test_cases(self) -> None:
        for name, patch, old, new, expected in self.CASES:
            with self.subTest(name):
                self.assertEqual(expected, pr_diff.patch_turns(patch, (old or "").encode(), (new or "").encode()))

    def test_crlf_files_are_compared_as_they_are(self) -> None:
        # git's own diff of CRLF files, read as bytes: the patch turns the exact CRLF blobs, and
        # not a head blob with LF endings.
        old, new = b"a\r\nb\r\nc\r\n", b"a\r\nB\r\nc\r\n"
        # `git -c core.autocrlf=false diff --no-index a b` of those two files, byte for byte.
        diff = (b"diff --git a/a b/b\nindex b5eff57..d5a6cc6 100644\n--- a/a\n+++ b/b\n"
                b"@@ -1,3 +1,3 @@\n a\r\n-b\r\n+B\r\n c\r\n")
        patch = next(part[0] for part in pr_diff._parts(diff).values() if part[0])
        self.assertIn("\r", patch)
        self.assertTrue(pr_diff.patch_turns(patch, old, new))
        self.assertFalse(pr_diff.patch_turns(patch, old, new.replace(b"\r\n", b"\n")))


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


MERGE_BASE, HEAD_SHA = "9e" * 20, "c" * 40


# The files the head of DIFF's added files holds (their patches' lines, last newline included).
BIG_JS = "const a = 1\n+++ an added line that starts with three pluses\n--- an added line that starts with three minuses"
CLIENT_TS = "// <auto-generated />\nexport const x = 1;\n"
T_TS = "1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a"
T_MS = "2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b"
T_HS = "3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c"
T_HL = "4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d"
T_MD = "5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e"
T_HD = "6f6f6f6f6f6f6f6f6f6f6f6f6f6f6f6f6f6f6f6f"


class ReviewPrFillTest(unittest.TestCase):
    # The reviewed commits' trees: nothing at the merge base yet, the added files at the head.
    TREES = {MERGE_BASE: {}, HEAD_SHA: {"scripts": ("tree", T_HS, "040000"), "src": ("tree", T_HD, "040000")},
             T_HS: {"big.js": ("blob", "3333333" + "a" * 33, "100644")},
             T_HD: {"client.ts": ("blob", "3333333" + "b" * 33, "100644")}}
    BLOBS = {"3333333" + "a" * 33: BIG_JS, "3333333" + "b" * 33: CLIENT_TS}

    def review(self, listed, diff=DIFF, rol_config=None, trees=None, findings=(), blobs=None):
        """review_pr over ``listed``, with ``diff`` as the pull request's diff, ``rol_config``
        as its ``.github/rol.config``, ``trees`` ({sha: {name: (type, sha)}}) as the git trees of
        the merge base, the head and their directories, and ``findings`` from the agent: (the agents' diffs, settle's kwargs,
        the client, whose ``pull_diff`` is a mock and whose ``reviews`` hold (body, comments))."""

        class Client:
            repo = "acme-corp/app"
            reviews = []

            def bot_login(self):
                return "review-of-legends-bot"

            def list_files(self, number):
                return [dict(item) for item in listed]

            pull_diff = mock.Mock(return_value=diff.encode("utf-8"))

            def merge_base(self, base, head, deadline=None):
                return MERGE_BASE

            def tree(self, sha, deadline=None, max_bytes=None):
                return dict((trees or ReviewPrFillTest.TREES)[sha])

            def blob(self, sha, deadline=None, max_bytes=None):
                return (blobs or ReviewPrFillTest.BLOBS)[sha].encode("utf-8")
            # GitHub's clock is a minute past the pull request's last update.
            server_time = None

            def get_pr(self, number, deadline=None):
                self.server_time = dt.datetime(2026, 12, 1, 10, 1, tzinfo=dt.timezone.utc).timestamp()
                return {"base": {"sha": "b" * 40, "ref": "main"}, "head": {"sha": "c" * 40},
                        "updated_at": "2026-12-01T10:00:00Z"}

            def repository_file(self, path, ref):
                return rol_config

            def create_review(self, number, commit_id, body, comments, event="COMMENT"):
                self.reviews.append(body)
                self.comments.extend(comments)
                return {"id": 1}

            comments = []

            def upsert_issue_comment(self, number, marker, body):
                return {"id": 2}

            def create_commit_status(self, *args, **kwargs):
                pass

        seen = []

        def fake_run_agent(agent, config, config_dir, run_dir, repo, pr, files, diff_text, *args, **kwargs):
            seen.append(diff_text)
            return {"agent": agent["id"], "summary": "ok", "findings": [dict(finding) for finding in findings]}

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
            settled = []

            def settle(**kwargs):
                settled.append(kwargs)
                return ""

            with mock.patch.object(svc, "clone_pr_source", lambda *a, **k: None), \
                    mock.patch.object(svc, "load_repository_rules", lambda *a, **k: ""), \
                    mock.patch.object(svc.approver, "settle", settle), \
                    mock.patch.object(svc, "run_agent", fake_run_agent):
                svc.review_pr(client, config, root / "config" / "reviewer.json", pr, {"reviewed": {}})
        return seen, settled, client

    def test_the_review_reads_a_file_github_sent_without_a_patch(self) -> None:
        with mock.patch.object(svc.approver, "diff_identity", wraps=svc.approver.diff_identity) as identity:
            seen, settled, client = self.review([
                _file("app.py", patch="@@ -1 +1 @@\n-old\n+new", additions=1, deletions=1),
                _file("scripts/big.js", additions=3, status="added"),
            ])
        client.pull_diff.assert_called_once_with(7, deadline=mock.ANY)
        # The approval is for GitHub's listing as it came, which a later listing reproduces.
        listed = identity.call_args_list[0].args[0]
        self.assertNotIn("patch", next(item for item in listed if item["filename"] == "scripts/big.js"))
        # A file came from the pull request's diff: the review says so and does not pass for approval.
        self.assertIn("1 file(s) recovered from the pull request's diff, not from GitHub's own per-file patches",
                      settled[0]["reasons"])
        self.assertIn("Recovered from the pull request's diff: 1 file(s) GitHub sent without a patch; "
                      "this review is not auto-approved", client.reviews[0])
        # The scope was read at that base too: a moved base re-checks it before approving.
        self.assertEqual(settled[0]["scope_base"], "b" * 40)
        self.assertTrue(settled[0]["scope_holds"]("b" * 40), "no file at either base: the same scope")
        self.assertIn("+const a = 1", seen[0])
        self.assertIn("Files read in full: 2/2  \n", client.reviews[0])

    def test_no_diff_is_fetched_for_a_file_the_scope_leaves_out(self) -> None:
        # No agent reads it, so it is not worth a fetch, and the approval does not depend on the
        # base it would come from: a lock file (generated by default), and a file the base's
        # .github/rol.config names generated (the filter uses the repository's scope too).
        app = _file("app.py", patch="@@ -1 +1 @@\n-old\n+new", additions=1, deletions=1)
        cases = ((_file("package-lock.json", additions=3, status="modified"), None),
                 (_file("scripts/big.js", additions=3, status="added"), '{"generated": ["scripts/**"]}'))
        for excluded, rol_config in cases:
            with self.subTest(filename=excluded["filename"]):
                seen, settled, client = self.review([app, excluded], rol_config=rol_config)
                client.pull_diff.assert_not_called()
                self.assertIn("+new", seen[0], "app.py still reaches the agents")
                self.assertEqual(settled[0]["reasons"], [s for s in settled[0]["reasons"] if "pull request's diff" not in s])
                self.assertNotIn("Recovered from the pull request's diff", client.reviews[0])

    def test_a_filled_file_the_scope_then_leaves_out_still_withholds_the_approval(self) -> None:
        # Its path is in the scope, so it is filled; the filled patch opens with a generated-code
        # notice, so no agent reads it. That exclusion rests on the pull request's diff, so the
        # review is still not auto-approved.
        diff = "\n".join(["diff --git a/src/client.ts b/src/client.ts", "new file mode 100644",
                          "index 0000000..3333333", "--- /dev/null", "+++ b/src/client.ts",
                          "@@ -0,0 +1,2 @@", "+// <auto-generated />", "+export const x = 1;", ""])
        seen, settled, client = self.review([
            _file("app.py", patch="@@ -1 +1 @@\n-old\n+new", additions=1, deletions=1),
            _file("src/client.ts", additions=2, status="added"),
        ], diff=diff)
        client.pull_diff.assert_called_once_with(7, deadline=mock.ANY)
        self.assertNotIn("export const x", seen[0], "left out as generated")
        # Classified as generated (the fill worked), not unread for want of a patch.
        self.assertIn("`src/client.ts` — generated file", client.reviews[0])
        self.assertNotIn("GitHub sent no patch", client.reviews[0])
        self.assertTrue(any("1 file(s) recovered from the pull request's diff" in reason for reason in settled[0]["reasons"]))


    def test_an_unverified_fill_alone_blocks_the_approval(self) -> None:
        # app.py has GitHub's patch; src/b.py's recovered patch does not match the merge base. The
        # agents pass it; the only blocker left is the unverified file, and the review is partial.
        diff = "\n".join(["diff --git a/src/b.py b/src/b.py", "index 4444444..5555555 100644", "--- a/src/b.py",
                          "+++ b/src/b.py", "@@ -1,2 +1,2 @@", " keep", "-old b", "+new b", ""])
        trees = {MERGE_BASE: {"src": ("tree", T_MS, "040000")}, HEAD_SHA: {"src": ("tree", T_HS, "040000")},
                 T_MS: {"b.py": ("blob", "9" * 40, "100644")}, T_HS: {"b.py": ("blob", "5555555" + "f" * 33, "100644")}}
        listed = [_file("app.py", patch="@@ -1 +1 @@\n-old\n+new", additions=1, deletions=1),
                  _file("src/b.py", additions=1, deletions=1)]
        seen, settled, client = self.review(listed, diff=diff, trees=trees)
        self.assertEqual(["1 changed file(s) not reviewed in full (unverified 1)"], settled[0]["reasons"])
        self.assertIn("Files read in full: 1/2 (partial review)", client.reviews[0])

    def test_only_a_fill_that_checks_out_is_read_and_gets_inline_comments(self) -> None:
        # Two files GitHub sent without a patch, both in the pull request's diff. src/a.py's blobs
        # are the reviewed commits'; src/b.py's old side is not the file at the merge base (a base
        # moved and back while the diff was served). Only src/a.py reaches the agents and gets an
        # inline comment; src/b.py goes back out and is listed unverified.
        diff = "\n".join([
            "diff --git a/src/a.py b/src/a.py", "index 1111111..2222222 100644", "--- a/src/a.py", "+++ b/src/a.py",
            "@@ -1,2 +1,2 @@", " keep", "-old a", "+new a",
            "diff --git a/src/b.py b/src/b.py", "index 4444444..5555555 100644", "--- a/src/b.py", "+++ b/src/b.py",
            "@@ -1,2 +1,2 @@", " keep", "-the line only the transient base had", "+new b", "",
        ])
        trees = {MERGE_BASE: {"src": ("tree", T_MS, "040000")}, HEAD_SHA: {"src": ("tree", T_HS, "040000")},
                 T_MS: {"a.py": ("blob", "1111111" + "f" * 33, "100644"), "b.py": ("blob", "9" * 40, "100644")},
                 T_HS: {"a.py": ("blob", "2222222" + "f" * 33, "100644"), "b.py": ("blob", "5555555" + "f" * 33, "100644")}}
        findings = [{"path": "src/a.py", "line": 2, "title": "[P2] a finding on a", "body": "b"},
                    {"path": "src/b.py", "line": 2, "title": "[P2] a finding on b", "body": "b"}]
        listed = [_file("src/a.py", additions=1, deletions=1), _file("src/b.py", additions=1, deletions=1)]
        blobs = {"1111111" + "f" * 33: "keep\nold a\n", "2222222" + "f" * 33: "keep\nnew a\n"}
        seen, settled, client = self.review(listed, diff=diff, trees=trees, findings=findings, blobs=blobs)
        self.assertIn("+new a", seen[0])
        self.assertNotIn("the line only the transient base had", seen[0])
        self.assertEqual(["src/a.py"], [comment["path"] for comment in client.comments])
        self.assertIn("Files read in full: 1/2", client.reviews[0])
        self.assertIn("`src/b.py` — GitHub sent no patch, and the pull request's diff for it could not be "
                      "verified against the reviewed commits", client.reviews[0])


class UnverifiedFillsTest(unittest.TestCase):
    def test_a_file_name_cannot_break_the_log_line(self) -> None:
        client = mock.Mock(repo="acme-corp/app")
        client.merge_base.return_value = MERGE_BASE
        client.tree.return_value = {}
        logged = []
        verified = []
        with mock.patch.object(svc, "log", logged.append):
            svc._check_fills(client, [{"filename": "a\nforged: line", "status": "modified"}],
                             {"a\nforged: line": ("1111111", "2222222", "100644", "100644", "a\nforged: line")},
                             "b" * 40, HEAD_SHA, time.monotonic() + 60, verified)
        self.assertEqual([], verified)
        self.assertTrue([line for line in logged if "'a\\nforged: line' is not the change" in line], logged)
        self.assertFalse([line for line in logged if "\n" in line], logged)

    def test_only_a_patchless_record_of_a_doubled_path_is_listed_unverified(self) -> None:
        # The file list named x.py twice, once with GitHub's patch: that record was read.
        files = [_file("x.py", patch="@@ -1 +1 @@\n-a\n+b", additions=1, deletions=1),
                 _file("x.py", additions=1, deletions=1)]
        selected = scope.select_files(files, scope.settings_for({}, "acme-corp/app"))
        listed = scope.files_not_read(selected, {"x.py"}, ["x.py"])
        self.assertEqual([("x.py", scope.UNVERIFIED)], listed)


class _Response(io.BytesIO):
    def __init__(self, body, headers=None) -> None:
        super().__init__(body if isinstance(body, bytes) else body.encode("utf-8"))
        self.headers = headers or {}


class ReviewFillTest(unittest.TestCase):
    """svc.fill_missing_patches through the real client: a read of the pull request, its diff,
    a read after it, and for a file with an old side, the file at the reviewed merge base."""

    BASE, HEAD = "b" * 40, "c" * 40
    JSON, DIFF_TYPE = "application/vnd.github+json", "application/vnd.github.v3.diff"
    FILES = [_file("scripts/big.js", status="added", additions=3)]
    # A modified file: its old side (blob 1111111) is checked against the merge base.
    MODIFIED = [_file("src/app.py", additions=1, deletions=1)]
    MODIFIED_DIFF = "\n".join(["diff --git a/src/app.py b/src/app.py", "index 1111111..2222222 100644",
                               "--- a/src/app.py", "+++ b/src/app.py", "@@ -1,2 +1,2 @@", " keep", "-old", "+new", ""])
    TWO_FILES = MODIFIED + [_file("src/b.py", additions=1, deletions=1)]
    RENAMED = [_file("lib/new.py", status="renamed", additions=1, deletions=1, previous_filename="src/old.py")]
    RENAMED_DIFF = "\n".join(["diff --git a/src/old.py b/lib/new.py", "similarity index 90%", "rename from src/old.py",
                              "rename to lib/new.py", "index 1111111..2222222 100644", "--- a/src/old.py",
                              "+++ b/lib/new.py", "@@ -1,2 +1,2 @@", " keep", "-old", "+new", ""])
    TWO_FILE_DIFF = MODIFIED_DIFF + "\n".join(["diff --git a/src/b.py b/src/b.py", "index 4444444..5555555 100644",
                                               "--- a/src/b.py", "+++ b/src/b.py", "@@ -1 +1 @@", "-x", "+y", ""])

    def modified_checks(self, old_blob="1111111" + "f" * 33, new_blob="2222222" + "f" * 33, new_mode="100644",
                        old_text="keep\nold\n", two=False):
        """The answers that check src/app.py (and, with ``two``, src/b.py beside it): their tree
        entries at the merge base and at the head, then their texts there."""
        return [self.merge_base(), self.tree(src=("tree", T_MS)),
                self.tree(**{"app.py": ("blob", old_blob), "b.py": ("blob", "4444444" + "f" * 33)}),
                self.tree(src=("tree", T_HS)),
                self.tree(**{"app.py": ("blob", new_blob, new_mode), "b.py": ("blob", "5555555" + "f" * 33)}),
                _Response(old_text), _Response("keep\nnew\n")] + ([_Response("x\n"), _Response("y\n")] if two else [])

    def _client(self):
        # No gh login on CI: the constructor must not ask gh for a token.
        with mock.patch.object(svc.GitHubClient, "_load_token", return_value="token"):
            client = svc.GitHubClient("acme-corp/app")
        client._auth_token = lambda: "token"  # type: ignore[assignment]
        return client

    def read(self, base=BASE, head=HEAD, ref="main", updated="10:00:00", date="10:01:00"):
        """The pull request as GitHub sends it: updated at ``updated``, read at ``date`` (both on
        2026-12-01, UTC); ``date`` is the response's Date header, GitHub's clock."""
        body = '{"base": {"sha": "%s", "ref": "%s"}, "head": {"sha": "%s"}, "updated_at": "2026-12-01T%sZ"}' % (
            base, ref, head, updated)
        return _Response(body, {"Date": "Tue, 01 Dec 2026 %s GMT" % date} if date else {})

    @staticmethod
    def error(code: int):
        return svc.urllib.error.HTTPError("https://api.github.com/repos/acme-corp/app/pulls/7", code, "refused", {},
                                          io.BytesIO(b"refused"))

    @staticmethod
    def merge_base():
        return _Response('{"merge_base_commit": {"sha": "%s"}}' % MERGE_BASE)

    @staticmethod
    def tree(**entries):
        """A git tree answer: name=(type, sha) or (type, sha, mode) for each entry; the mode
        defaults to a regular file's, a directory's or a submodule's."""
        modes = {"blob": "100644", "tree": "040000", "commit": "160000"}
        rows = [{"path": name, "type": entry[0], "sha": entry[1], "mode": entry[2] if len(entry) > 2 else modes[entry[0]]}
                for name, entry in entries.items()]
        return _Response(json.dumps({"sha": "0" * 40, "tree": rows, "truncated": False}))

    def added_checks(self):
        """The answers that verify FILES' scripts/big.js: absent at the merge base, blob 3333333 at
        the head, holding the patch's lines."""
        return [self.merge_base(), self.tree(README=("blob", "1" * 40)),
                self.tree(scripts=("tree", T_TS)), self.tree(**{"big.js": ("blob", "3333333" + "a" * 33)}),
                _Response(BIG_JS)]

    def requests(self, urlopen) -> list:
        """(url, Accept) of every request ``urlopen`` (a Mock) answered."""
        return [(call.args[0].full_url, call.args[0].get_header("Accept")) for call in urlopen.call_args_list]

    def accepts(self, urlopen) -> list:
        return [accept for _, accept in self.requests(urlopen)]

    def fill(self, urlopen, base=BASE, head=HEAD, logged=None, slept=None, files=None):
        """The files after the fill; the paths filled and unverified land in self.filled and self.unverified."""
        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), \
                mock.patch.object(svc.time, "sleep", (slept if slept is not None else []).append), \
                mock.patch.object(svc, "log", (logged if logged is not None else []).append):
            out, self.filled, self.unverified = svc.fill_missing_patches(
                self._client(), [dict(item) for item in files or self.FILES], base, head, 7, "main")
        return out

    def test_the_diff_of_exactly_the_reviewed_commits_fills_the_patch(self) -> None:
        urlopen = mock.Mock(side_effect=[self.read(), _Response(DIFF), self.read()] + self.added_checks())
        out = self.fill(urlopen)
        self.assertEqual(self.requests(urlopen), [
            # Read just before the diff ...
            ("https://api.github.com/repos/acme-corp/app/pulls/7", self.JSON),
            # ... the pull request's own diff: the comparison its file list comes from ...
            ("https://api.github.com/repos/acme-corp/app/pulls/7", self.DIFF_TYPE),
            # ... and just after it: the same base, head, base branch and updated_at.
            ("https://api.github.com/repos/acme-corp/app/pulls/7", self.JSON),
            # The reviewed commits' merge base, where the added file must not exist yet (its root
            # tree has no scripts/), and the head, whose git tree names the file's new blob.
            (f"https://api.github.com/repos/acme-corp/app/compare/{self.BASE}...{self.HEAD}?per_page=1&page=2", self.JSON),
            (f"https://api.github.com/repos/acme-corp/app/git/trees/{MERGE_BASE}", self.JSON),
            (f"https://api.github.com/repos/acme-corp/app/git/trees/{self.HEAD}", self.JSON),
            (f"https://api.github.com/repos/acme-corp/app/git/trees/{T_TS}", self.JSON),
            # The head's file itself: the patch must turn nothing into exactly it.
            (f"https://api.github.com/repos/acme-corp/app/git/blobs/{'3333333' + 'a' * 33}",
             "application/vnd.github.raw+json"),
        ])
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))
        self.assertEqual((["scripts/big.js"], []), (self.filled, self.unverified))

    def test_a_file_added_below_a_former_submodule_checks_out(self) -> None:
        # The submodule scripts/ became a tracked directory holding the added scripts/big.js: at the
        # merge base the path is below a submodule, so the repository's tree has no file there.
        urlopen = mock.Mock(side_effect=[self.read(), _Response(DIFF), self.read(), self.merge_base(),
                                         self.tree(scripts=("commit", "7" * 40)), self.tree(scripts=("tree", T_TS)),
                                         self.tree(**{"big.js": ("blob", "3333333" + "a" * 33)}), _Response(BIG_JS)])
        out = self.fill(urlopen)
        self.assertEqual((["scripts/big.js"], []), (self.filled, self.unverified))
        self.assertIn("patch", out[0])

    def test_a_rename_whose_destination_is_already_at_the_merge_base_is_unverified(self) -> None:
        # src/old.py -> lib/new.py, but the merge base already holds lib/new.py as the head has it:
        # the reviewed diff does not change lib/new.py, so the patch is not its change.
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(self.RENAMED_DIFF), self.read(), self.merge_base(),
            self.tree(src=("tree", T_MS), lib=("tree", T_MD)), self.tree(**{"old.py": ("blob", "1111111" + "f" * 33)}),
            self.tree(lib=("tree", T_HL)), self.tree(**{"new.py": ("blob", "2222222" + "f" * 33)}),
            self.tree(**{"new.py": ("blob", "2222222" + "f" * 33)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n")])
        out = self.fill(urlopen, files=self.RENAMED)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["lib/new.py"]), (self.filled, self.unverified))
        self.assertFalse([url for url, _ in self.requests(urlopen) if "/git/blobs/" in url])

    def test_a_rename_whose_source_is_still_at_the_head_is_unverified(self) -> None:
        # The reviewed head keeps src/old.py and adds lib/new.py: a copy, not the rename the patch
        # shows, whose agents would see only the edits against src/old.py.
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(self.RENAMED_DIFF), self.read(), self.merge_base(),
            self.tree(src=("tree", T_MS)), self.tree(**{"old.py": ("blob", "1111111" + "f" * 33)}),
            self.tree(lib=("tree", T_HL), src=("tree", T_HS)), self.tree(**{"new.py": ("blob", "2222222" + "f" * 33)}),
            self.tree(**{"old.py": ("blob", "1111111" + "f" * 33)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n")])
        out = self.fill(urlopen, files=self.RENAMED)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["lib/new.py"]), (self.filled, self.unverified))
        self.assertFalse([url for url, _ in self.requests(urlopen) if "/git/blobs/" in url])

    def test_a_rename_within_a_directory_on_both_sides_checks_out(self) -> None:
        # src/old.py -> src/new.py with src/ and an unchanged sibling in both commits: the parent
        # directory is no file at either path, so the patch stays.
        renamed = [_file("src/new.py", status="renamed", additions=1, deletions=1, previous_filename="src/old.py")]
        diff = self.RENAMED_DIFF.replace("lib/new.py", "src/new.py")
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(),
            self.tree(src=("tree", T_MS)),
            self.tree(**{"old.py": ("blob", "1111111" + "f" * 33), "keep.py": ("blob", "9" * 40)}),
            self.tree(src=("tree", T_HS)),
            self.tree(**{"new.py": ("blob", "2222222" + "f" * 33), "keep.py": ("blob", "9" * 40)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n")])
        out = self.fill(urlopen, files=renamed)
        self.assertIn("patch", out[0])
        self.assertEqual((["src/new.py"], []), (self.filled, self.unverified))

    def test_a_renamed_file_is_checked_at_its_old_path_and_its_new_one(self) -> None:
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(self.RENAMED_DIFF), self.read(), self.merge_base(),
            self.tree(src=("tree", T_MS)), self.tree(**{"old.py": ("blob", "1111111" + "f" * 33)}),
            self.tree(lib=("tree", T_HL)), self.tree(**{"new.py": ("blob", "2222222" + "f" * 33)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n")])
        out = self.fill(urlopen, files=self.RENAMED)
        self.assertEqual([f"https://api.github.com/repos/acme-corp/app/git/trees/{T_MS}",
                          f"https://api.github.com/repos/acme-corp/app/git/trees/{T_HL}"],
                         [url for url, _ in self.requests(urlopen)][5:8:2])
        self.assertIn("patch", out[0])
        self.assertEqual((["lib/new.py"], []), (self.filled, self.unverified))

    def test_a_symlink_is_checked_by_its_own_blob(self) -> None:
        # The git tree names the link's blob (its target path), never the target file's blob.
        link = [_file("docs/link", additions=1, deletions=1)]
        diff = "\n".join(["diff --git a/docs/link b/docs/link", "index aaaaaaa..bbbbbbb 120000", "--- a/docs/link",
                          "+++ b/docs/link", "@@ -1 +1 @@", "-old/target", "\\ No newline at end of file", "+new/target",
                          "\\ No newline at end of file", ""])
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(),
            self.tree(docs=("tree", T_MD)), self.tree(link=("blob", "aaaaaaa" + "0" * 33, "120000")),
            self.tree(docs=("tree", T_HD)), self.tree(link=("blob", "bbbbbbb" + "0" * 33, "120000")),
            _Response("old/target"), _Response("new/target")])
        self.fill(urlopen, files=link)
        self.assertEqual((["docs/link"], []), (self.filled, self.unverified))
        self.assertEqual([f"https://api.github.com/repos/acme-corp/app/git/blobs/{'aaaaaaa' + '0' * 33}",
                          f"https://api.github.com/repos/acme-corp/app/git/blobs/{'bbbbbbb' + '0' * 33}"],
                         [url for url, _ in self.requests(urlopen) if "/git/blobs/" in url],
                         "each side read by its own link blob's ID")

    def test_a_fill_that_does_not_check_out_goes_back_to_github_s_entry(self) -> None:
        # Another old blob at the merge base (a base moved and back while the diff was served),
        # another new blob at the head (a head moved and back), or an "added" file that already
        # exists at the merge base: the patch is dropped and the file is unverified.
        cases = (
            ("old side", self.MODIFIED, self.MODIFIED_DIFF, lambda: self.modified_checks(old_blob="9" * 40)),
            ("new side", self.MODIFIED, self.MODIFIED_DIFF, lambda: self.modified_checks(new_blob="8" * 40)),
            # The same blob, now a symlink at the head: a file and a link to its text share a blob ID.
            ("file type", self.MODIFIED, self.MODIFIED_DIFF, lambda: self.modified_checks(new_mode="120000")),
            # Blobs whose IDs share the index line's 7-character prefixes but hold other text.
            ("content", self.MODIFIED, self.MODIFIED_DIFF, lambda: self.modified_checks(old_text="keep\nother\n")),
            ("gitlink at the merge base", self.FILES, DIFF, lambda: [
                self.merge_base(), self.tree(scripts=("tree", T_MS)), self.tree(**{"big.js": ("commit", "7" * 40)}),
                self.tree(scripts=("tree", T_HS)), self.tree(**{"big.js": ("blob", "3333333" + "a" * 33)})]),
            ("added", self.FILES, DIFF, lambda: [
                self.merge_base(), self.tree(scripts=("tree", T_MS)), self.tree(**{"big.js": ("blob", "3333333" + "f" * 33)}),
                self.tree(scripts=("tree", T_HS)), self.tree(**{"big.js": ("blob", "3333333" + "a" * 33)})]),
        )
        for case, files, diff, checks in cases:
            with self.subTest(case=case):
                # The blob answers would let the patch pass: only the tree checks may stop it.
                blobs = [_Response(BIG_JS)] if files is self.FILES else []
                urlopen = mock.Mock(side_effect=[self.read(), _Response(diff), self.read()] + checks() + blobs)
                out = self.fill(urlopen, files=files)
                self.assertNotIn("patch", out[0], "no agent reads it")
                self.assertEqual(([], [files[0]["filename"]]), (self.filled, self.unverified))
                if files is self.FILES:
                    self.assertFalse([url for url, _ in self.requests(urlopen) if "/git/blobs/" in url],
                                     "a file that exists at the merge base is no addition: no blob is read")

    def test_two_files_in_one_directory_read_each_tree_once(self) -> None:
        urlopen = mock.Mock(side_effect=[self.read(), _Response(self.TWO_FILE_DIFF), self.read()]
                            + self.modified_checks(two=True))
        self.fill(urlopen, files=self.TWO_FILES)
        self.assertEqual(12, urlopen.call_count, "the commits' trees once each for both files, then four blobs")
        self.assertEqual((["src/app.py", "src/b.py"], []), (self.filled, self.unverified))

    def test_a_tree_entry_of_another_shape_is_not_taken_for_absence(self) -> None:
        # An added file: a merge-base root tree whose entry lacks a usable path, has a type
        # GitHub does not write, or a short object ID must not read as "no scripts/" (or as a blob).
        # A name listed twice (a blob, then a tree) is not an answer either.
        for entry in ('{"path": 5, "type": "tree", "sha": "%s", "mode": "040000"}' % ("1" * 40),
                      '{"path": "scripts", "type": "directory", "sha": "%s", "mode": "040000"}' % ("1" * 40),
                      '{"path": "scripts", "type": "tree", "sha": "1111111", "mode": "040000"}',
                      '{"path": "scripts", "type": "tree", "sha": "%s", "mode": "100644"}' % ("1" * 40),
                      '{"path": "scripts/big.js", "type": "blob", "sha": "%s", "mode": "100644"}' % ("3" * 40),
                      '{"path": "scripts", "type": "blob", "sha": "%s", "mode": "100644"}, '
                      '{"path": "scripts", "type": "tree", "sha": "%s", "mode": "040000"}' % ("1" * 40, "2" * 40)):
            with self.subTest(entry=entry):
                urlopen = mock.Mock(side_effect=[
                    self.read(), _Response(DIFF), self.read(), self.merge_base(),
                    _Response('{"tree": [%s], "truncated": false}' % entry),
                    self.tree(scripts=("tree", T_TS)), self.tree(**{"big.js": ("blob", "3333333" + "a" * 33)})])
                out = self.fill(urlopen)
                self.assertNotIn("patch", out[0])
                self.assertEqual(([], ["scripts/big.js"]), (self.filled, self.unverified))
                self.assertEqual(5, urlopen.call_count, "nothing asked after the bad answer")

    def test_a_comparison_over_its_cap_is_not_read_and_verifies_nothing(self) -> None:
        compared = _Response('{"merge_base_commit": {"sha": "%s"}, "files": []}' % MERGE_BASE, {"Content-Length": "99"})
        urlopen = mock.Mock(side_effect=[self.read(), _Response(self.MODIFIED_DIFF), self.read(), compared])
        with mock.patch.object(svc, "FILL_CHECK_MAX_COMPARE_BYTES", 50), \
                mock.patch.object(compared, "read", wraps=compared.read) as read:
            out = self.fill(urlopen, files=self.MODIFIED)
        read.assert_not_called()
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["src/app.py"]), (self.filled, self.unverified))
        self.assertEqual(4, urlopen.call_count, "no tree asked for")

    def test_a_merge_base_that_is_not_an_object_id_stops_the_checks(self) -> None:
        # A ref would name a moving commit: nothing is looked up in its tree.
        urlopen = mock.Mock(side_effect=[self.read(), _Response(self.MODIFIED_DIFF), self.read(),
                                         _Response('{"merge_base_commit": {"sha": "main"}}')])
        out = self.fill(urlopen, files=self.MODIFIED)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["src/app.py"]), (self.filled, self.unverified))
        self.assertEqual(4, urlopen.call_count, "no tree asked for")

    def deadline_run(self, late_at: int = -1):
        """Fill TWO_FILES on a 30-second budget with a mocked clock: the merge base
        takes 10 s, and the body of answer ``late_at`` ends 25 s later. Returns the urlopen mock."""
        clock = [0.0]
        answers = [self.read(), _Response(self.TWO_FILE_DIFF), self.read()] + self.modified_checks(two=True)

        class Late(_Response):
            def read(self, size=-1):
                body = super().read(size)
                clock[0] += 25.0  # the end of the body comes after the deadline
                return body

        def answer(request, timeout=None, context=None):
            index = urlopen.call_count - 1
            if index == 3:
                clock[0] += 10.0  # the merge base takes 10 s
            reply = answers[index]
            return Late(reply.getvalue(), reply.headers) if index == late_at else reply

        urlopen = mock.Mock(side_effect=answer)
        with mock.patch.object(svc.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(svc, "FILL_CHECK_SECONDS", 30.0):
            self.out = self.fill(urlopen, files=self.TWO_FILES)
        return urlopen

    def test_each_lookup_gets_only_what_is_left_of_the_budget(self) -> None:
        urlopen = self.deadline_run()
        self.assertEqual((["src/app.py", "src/b.py"], []), (self.filled, self.unverified))
        # The merge base took 10 of the 30 seconds: every tree and blob request then gets the 20 left.
        lookups = urlopen.call_args_list[3:]
        self.assertEqual([30.0] + [20.0] * 8, [call.kwargs["timeout"] for call in lookups])

    def test_a_lookup_that_ends_past_the_deadline_verifies_nothing(self) -> None:
        # src/b.py's last blob ends after the budget, once read in full: src/app.py was verified
        # before, src/b.py is not.
        self.deadline_run(late_at=11)
        self.assertEqual((["src/app.py"], ["src/b.py"]), (self.filled, self.unverified))
        self.assertEqual([True, False], ["patch" in item for item in self.out])

    def test_a_file_replaced_by_a_directory_checks_out_both_ways(self) -> None:
        # The file tool becomes the directory tool/: at the head, tool is a tree (no file there);
        # at the merge base, tool/main.py is under a file (no file there either).
        files = [_file("tool", status="removed", additions=0, deletions=1), _file("tool/main.py", status="added")]
        diff = "\n".join(["diff --git a/tool b/tool", "deleted file mode 100755", "index 1111111..0000000",
                          "--- a/tool", "+++ /dev/null", "@@ -1 +0,0 @@", "-#!/bin/sh",
                          "diff --git a/tool/main.py b/tool/main.py", "new file mode 100644", "index 0000000..2222222",
                          "--- /dev/null", "+++ b/tool/main.py", "@@ -0,0 +1 @@", "+print(1)", ""])
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(),
            self.tree(tool=("blob", "1111111" + "f" * 33, "100755")), self.tree(tool=("tree", T_HS)),
            _Response("#!/bin/sh\n"), self.tree(**{"main.py": ("blob", "2222222" + "f" * 33)}), _Response("print(1)\n")])
        out = self.fill(urlopen, files=files)
        self.assertEqual((["tool", "tool/main.py"], []), (self.filled, self.unverified))
        self.assertTrue(all("patch" in item for item in out))

    def test_a_removed_file_must_be_gone_at_the_head(self) -> None:
        gone = [_file("gone.sql", status="removed", additions=0, deletions=1)]
        # Still there at the head, but empty: the deletion hunk would turn the old text into it,
        # so only the absence check can reject that fill (both blobs are answered).
        empty = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
        for head_tree, kept in ((self.tree(README=("blob", "1" * 40)), True),
                                (self.tree(**{"gone.sql": ("blob", empty)}), False)):
            with self.subTest(kept=kept):
                urlopen = mock.Mock(side_effect=[self.read(), _Response(DIFF), self.read(), self.merge_base(),
                                                 self.tree(**{"gone.sql": ("blob", "4444444" + "f" * 33)}), head_tree,
                                                 _Response("DROP TABLE x;\n"), _Response("")])
                out = self.fill(urlopen, files=gone)
                self.assertEqual(kept, "patch" in out[0])
                self.assertEqual((["gone.sql"], []) if kept else ([], ["gone.sql"]), (self.filled, self.unverified))
                if not kept:
                    self.assertFalse([url for url, _ in self.requests(urlopen) if "/git/blobs/" in url])

    def test_a_rename_from_another_path_than_the_file_list_names_is_unverified(self) -> None:
        # The file list says src/old.py -> lib/new.py; the diff's part comes from src/b.py.
        diff = self.RENAMED_DIFF.replace("src/old.py", "src/b.py")
        urlopen = mock.Mock(side_effect=[self.read(), _Response(diff), self.read(), self.merge_base()])
        out = self.fill(urlopen, files=self.RENAMED)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["lib/new.py"]), (self.filled, self.unverified))
        self.assertEqual(4, urlopen.call_count, "no tree is read for it")

    def test_two_files_with_the_same_blobs_read_each_blob_once(self) -> None:
        two = self.MODIFIED + [_file("src/b.py", additions=1, deletions=1)]
        diff = self.MODIFIED_DIFF + self.MODIFIED_DIFF.replace("app.py", "b.py")
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(), self.tree(src=("tree", T_MS)),
            self.tree(**{"app.py": ("blob", "1111111" + "f" * 33), "b.py": ("blob", "1111111" + "f" * 33)}),
            self.tree(src=("tree", T_HS)),
            self.tree(**{"app.py": ("blob", "2222222" + "f" * 33), "b.py": ("blob", "2222222" + "f" * 33)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n")])
        self.fill(urlopen, files=two)
        self.assertEqual((["src/app.py", "src/b.py"], []), (self.filled, self.unverified))
        self.assertEqual(10, urlopen.call_count, "two blob reads for both files")

    def test_an_oversized_blob_shared_by_two_files_is_asked_for_once(self) -> None:
        two = self.MODIFIED + [_file("src/b.py", additions=1, deletions=1)]
        diff = self.MODIFIED_DIFF + self.MODIFIED_DIFF.replace("app.py", "b.py")
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(), self.tree(src=("tree", T_MS)),
            self.tree(**{"app.py": ("blob", "1111111" + "f" * 33), "b.py": ("blob", "1111111" + "f" * 33)}),
            self.tree(src=("tree", T_HS)),
            self.tree(**{"app.py": ("blob", "2222222" + "f" * 33), "b.py": ("blob", "2222222" + "f" * 33)}),
            _Response("keep\nold\n" + "#" * 41, {"Content-Length": "50"})])
        with mock.patch.object(svc, "FILL_CHECK_MAX_BYTES", 12):
            self.fill(urlopen, files=two)
        self.assertEqual(([], ["src/app.py", "src/b.py"]), (self.filled, self.unverified))
        self.assertEqual(9, urlopen.call_count, "the oversized blob once, for both files")

    def hanging(self, answers, capacity=4):
        """A urlopen that serves ``answers`` and then hangs until released (or 10 s). The test gets
        ``capacity`` slots of its own (``self.slots``) and a mocked log; at its end the hung worker
        is released and its slot waited for before either goes."""
        release = threading.Event()
        slots = self.slots = threading.BoundedSemaphore(capacity)
        for patcher in (mock.patch.object(svc, "FILL_CHECK_WORKERS", slots), mock.patch.object(svc, "log")):
            patcher.start()
            self.addCleanup(patcher.stop)

        def drain():
            release.set()
            taken = [slots.acquire(timeout=5) for _ in range(capacity)]
            for _ in filter(None, taken):
                slots.release()
            self.assertTrue(all(taken), "every recovery thread ended")

        self.addCleanup(drain)
        answers = list(answers)

        def answer(request, timeout=None, context=None):
            if answers:
                return answers.pop(0)
            release.wait(10)
            raise OSError("released")

        return mock.Mock(side_effect=answer), release

    def test_a_check_that_hangs_outside_tls_does_not_hold_the_review(self) -> None:
        # The merge-base request hangs (in DNS, a proxy): at the deadline the review goes on with
        # every fill unverified.
        urlopen, _ = self.hanging([self.read(), _Response(self.MODIFIED_DIFF), self.read()])
        logged = []
        started = time.monotonic()
        with mock.patch.object(svc, "FILL_CHECK_SECONDS", 0.5):
            out = self.fill(urlopen, files=self.MODIFIED, logged=logged)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["src/app.py"]), (self.filled, self.unverified))
        self.assertTrue(any("ran past" in line for line in logged), logged)

    def test_a_diff_that_hangs_does_not_hold_the_review(self) -> None:
        # The pull request's diff itself hangs: the same wall-clock bound covers it.
        urlopen, _ = self.hanging([self.read()])
        started = time.monotonic()
        with mock.patch.object(svc, "FILL_CHECK_SECONDS", 0.5):
            out = self.fill(urlopen, files=self.MODIFIED)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual([self.JSON, self.DIFF_TYPE], self.accepts(urlopen), "the review went on during the diff request")
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], []), (self.filled, self.unverified), "no patch was had to verify")

    def test_a_check_still_running_at_the_deadline_keeps_what_it_verified(self) -> None:
        # src/app.py checks out; src/b.py's first blob hangs until after the review has gone on:
        # src/app.py keeps its patch, src/b.py stays patchless and unverified.
        urlopen, _ = self.hanging([self.read(), _Response(self.TWO_FILE_DIFF), self.read()]
                                  + self.modified_checks(two=True)[:7])
        with mock.patch.object(svc, "FILL_CHECK_SECONDS", 1.0):
            out = self.fill(urlopen, files=self.TWO_FILES)
        self.assertEqual((["src/app.py"], ["src/b.py"]), (self.filled, self.unverified))
        self.assertEqual([True, False], ["patch" in item for item in out])

    def test_a_rename_from_a_deep_path_is_ordered_by_its_deeper_path(self) -> None:
        # a/b/c/old.py -> aaa.py is listed first; top.py, a root-level edit, is checked first and
        # verifies on the two root trees; the rename then runs out of a budget of four trees.
        files = [_file("aaa.py", status="renamed", additions=1, deletions=1, previous_filename="a/b/c/old.py"),
                 _file("top.py", additions=1, deletions=1)]
        diff = "\n".join(["diff --git a/a/b/c/old.py b/aaa.py", "similarity index 90%", "rename from a/b/c/old.py",
                          "rename to aaa.py", "index 1111111..2222222 100644", "--- a/a/b/c/old.py", "+++ b/aaa.py",
                          "@@ -1,2 +1,2 @@", " keep", "-old", "+new",
                          "diff --git a/top.py b/top.py", "index 1111111..2222222 100644", "--- a/top.py", "+++ b/top.py",
                          "@@ -1,2 +1,2 @@", " keep", "-old", "+new", ""])
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(),
            self.tree(a=("tree", T_MS), **{"top.py": ("blob", "1111111" + "e" * 33)}),
            self.tree(**{"top.py": ("blob", "2222222" + "e" * 33), "aaa.py": ("blob", "2222222" + "f" * 33)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n"),
            self.tree(b=("tree", T_MD)), self.tree(c=("tree", T_HD))])
        with mock.patch.object(svc, "FILL_CHECK_MAX_TREES", 4):
            out = self.fill(urlopen, files=files)
        self.assertEqual((["top.py"], ["aaa.py"]), (self.filled, self.unverified))
        self.assertEqual([False, True], ["patch" in item for item in out])

    def test_no_recovery_request_is_sent_once_the_quota_falls_under_the_reserve(self) -> None:
        # The diff's answer says 999 requests are left: the read that would confirm it is not sent.
        urlopen = mock.Mock(side_effect=[self.read(), _Response(DIFF, {"X-RateLimit-Remaining": "999"}), self.read()])
        out = self.fill(urlopen)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["scripts/big.js"]), (self.filled, self.unverified))
        self.assertEqual(2, urlopen.call_count)
        # Mid-check: src/app.py's head blob says 999 left; src/app.py stays verified, and src/b.py's
        # blobs are not asked for.
        checks = self.modified_checks(two=True)
        checks[6] = _Response("keep\nnew\n", {"X-RateLimit-Remaining": "999"})
        urlopen = mock.Mock(side_effect=[self.read(), _Response(self.TWO_FILE_DIFF), self.read()] + checks)
        out = self.fill(urlopen, files=self.TWO_FILES)
        self.assertEqual((["src/app.py"], ["src/b.py"]), (self.filled, self.unverified))
        self.assertEqual(10, urlopen.call_count)

    def test_a_low_api_quota_leaves_the_files_as_github_sent_them(self) -> None:
        client = self._client()
        client.rate_limit_remaining = svc.FILL_CHECK_QUOTA_RESERVE - 1
        urlopen = mock.Mock()
        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), mock.patch.object(svc, "log"):
            out, filled, unverified = svc.fill_missing_patches(client, [dict(item) for item in self.FILES],
                                                               self.BASE, self.HEAD, 7, "main")
        urlopen.assert_not_called()
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], []), (filled, unverified))

    def test_a_confirming_read_that_hangs_leaves_the_diff_s_paths_unverified(self) -> None:
        # The diff carried scripts/big.js's patch; the read after it hangs past the deadline: the
        # file is unverified (not "GitHub sent no patch"), and its patch is not used.
        urlopen, _ = self.hanging([self.read(), _Response(DIFF)])
        with mock.patch.object(svc, "FILL_CHECK_SECONDS", 0.5):
            out = self.fill(urlopen)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["scripts/big.js"]), (self.filled, self.unverified))

    def test_a_check_that_outlives_its_review_keeps_its_slot_until_it_ends(self) -> None:
        with mock.patch.object(svc, "FILL_CHECK_SECONDS", 0.5):
            stuck, release = self.hanging([self.read()], capacity=1)
            slots = self.slots
            self.fill(stuck)  # its diff request hangs past the review's deadline
            idle = mock.Mock()
            logged = []
            out = self.fill(idle, logged=logged)
            idle.assert_not_called()  # the slot is still the stuck check's
            self.assertNotIn("patch", out[0])
            self.assertTrue(any("too many fill checks" in line for line in logged), logged)
            release.set()
            self.assertTrue(slots.acquire(timeout=5), "the slot comes back when the stuck check ends")
            slots.release()
            out = self.fill(mock.Mock(side_effect=[self.read(), _Response(DIFF), self.read()] + self.added_checks()))
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))

    def test_a_check_that_cannot_start_gives_its_slot_back(self) -> None:
        slots = threading.BoundedSemaphore(1)
        urlopen = mock.Mock()
        logged = []
        with mock.patch.object(svc, "FILL_CHECK_WORKERS", slots), \
                mock.patch.object(svc.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            out = self.fill(urlopen, logged=logged)
        self.assertNotIn("patch", out[0])
        urlopen.assert_not_called()
        self.assertTrue(slots.acquire(blocking=False), "the slot is free again")
        self.assertTrue(any("could not start" in line for line in logged), logged)

    def test_an_oversized_tree_is_asked_for_once(self) -> None:
        # src/app.py and src/b.py share the merge base's oversized root tree: one request for it.
        urlopen = mock.Mock(side_effect=[self.read(), _Response(self.TWO_FILE_DIFF), self.read()]
                            + self.modified_checks(two=True))
        with mock.patch.object(svc, "FILL_CHECK_MAX_TREE_BYTES", 10):
            self.fill(urlopen, files=self.TWO_FILES)
        self.assertEqual(([], ["src/app.py", "src/b.py"]), (self.filled, self.unverified))
        self.assertEqual(5, urlopen.call_count, "the compare request and the one oversized tree")

    def test_the_tree_that_crosses_the_entry_budget_verifies_nothing(self) -> None:
        # top.py: one entry at the merge base, two at the head, a budget of two entries in all.
        top = [_file("top.py", additions=1, deletions=1)]
        diff = self.MODIFIED_DIFF.replace("src/app.py", "top.py")
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(),
            self.tree(**{"top.py": ("blob", "1111111" + "f" * 33)}),
            self.tree(**{"top.py": ("blob", "2222222" + "f" * 33), "other": ("blob", "3" * 40)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n")])
        with mock.patch.object(svc, "FILL_CHECK_MAX_TREE_ENTRIES", 2):
            out = self.fill(urlopen, files=top)
        self.assertNotIn("patch", out[0])
        self.assertEqual(([], ["top.py"]), (self.filled, self.unverified))

    def test_an_unchanged_line_that_is_not_utf8_does_not_stop_the_check(self) -> None:
        answers = self.modified_checks()
        answers[-2:] = [_Response(b"keep\nold\n#caf\xe9\n"), _Response(b"keep\nnew\n#caf\xe9\n")]
        urlopen = mock.Mock(side_effect=[self.read(), _Response(self.MODIFIED_DIFF), self.read()] + answers)
        out = self.fill(urlopen, files=self.MODIFIED)
        self.assertEqual((["src/app.py"], []), (self.filled, self.unverified))
        self.assertIn("patch", out[0])

    def test_a_path_listed_twice_is_not_checked(self) -> None:
        # The file list changed between its pages: one path, two records. Neither is checked.
        urlopen = mock.Mock(side_effect=[self.read(), _Response(DIFF), self.read(), self.merge_base()])
        self.fill(urlopen, files=self.FILES + self.FILES)
        self.assertEqual(([], ["scripts/big.js"]), (self.filled, self.unverified))
        self.assertEqual(4, urlopen.call_count)

    def test_a_late_failure_keeps_the_fills_already_checked(self) -> None:
        # src/app.py checks out; lib/'s tree then fails (HTTP 500, or broken JSON): the check stops
        # there, with no stale mismatch logged and nothing asked after it; lib/b.py and other/c.py
        # (in another subtree, whose answers would pass) stay unverified, src/app.py keeps its patch.
        three = self.MODIFIED + [_file("lib/b.py", additions=1, deletions=1), _file("other/c.py", additions=1, deletions=1)]
        diff = self.MODIFIED_DIFF + "".join(
            "\n".join(["diff --git a/%s b/%s" % (n, n), "index 4444444..5555555 100644",
                       "--- a/%s" % n, "+++ b/%s" % n, "@@ -1 +1 @@", "-x", "+y", ""]) for n in ("lib/b.py", "other/c.py"))
        # An error whose text says "larger than" is a failed lookup too, not a tree over its size.
        said_larger = lambda: svc.urllib.error.HTTPError(  # noqa: E731
            "https://api.github.com/x", 500, "error", {}, io.BytesIO(b"the body is larger than it may be"))
        for case, failure in (("HTTP 500", lambda: self.error(500)), ("broken JSON", lambda: _Response('{"tree": [')),
                              ("HTTP 500 saying larger than", said_larger)):
            with self.subTest(case=case):
                urlopen = mock.Mock(side_effect=[
                    self.read(), _Response(diff), self.read(), self.merge_base(),
                    self.tree(src=("tree", T_MS), lib=("tree", T_MD), other=("tree", T_TS)),
                    self.tree(**{"app.py": ("blob", "1111111" + "f" * 33)}),
                    self.tree(src=("tree", T_HS), lib=("tree", T_HD), other=("tree", T_HL)),
                    self.tree(**{"app.py": ("blob", "2222222" + "f" * 33)}),
                    _Response("keep\nold\n"), _Response("keep\nnew\n"), failure(),
                    self.tree(**{"c.py": ("blob", "4444444" + "f" * 33)}), self.tree(**{"c.py": ("blob", "5555555" + "f" * 33)}),
                    _Response("x\n"), _Response("y\n")])
                logged = []
                out = self.fill(urlopen, files=three, logged=logged)
                self.assertEqual((["src/app.py"], ["lib/b.py", "other/c.py"]), (self.filled, self.unverified))
                self.assertEqual(["patch" in item for item in out], [True, False, False])
                self.assertEqual(11, urlopen.call_count, "nothing asked after the failure")
                self.assertFalse([line for line in logged if "lib/b.py" in line and "is not the change" in line])

    def test_a_deep_file_cannot_spend_the_tree_budget_a_shallow_one_needs(self) -> None:
        # a/b/c/deep.py is listed first, but top.py is checked first: it verifies on the two root
        # trees; deep.py then runs out of a budget of four trees and alone stays unverified.
        files = [_file("a/b/c/deep.py", additions=1, deletions=1), _file("top.py", additions=1, deletions=1)]
        diff = "".join("\n".join(["diff --git a/%s b/%s" % (path, path), "index 1111111..2222222 100644",
                                   "--- a/%s" % path, "+++ b/%s" % path, "@@ -1,2 +1,2 @@", " keep", "-old", "+new", ""])
                       for path in ("a/b/c/deep.py", "top.py"))
        urlopen = mock.Mock(side_effect=[
            self.read(), _Response(diff), self.read(), self.merge_base(),
            self.tree(a=("tree", T_MS), **{"top.py": ("blob", "1111111" + "e" * 33)}),
            self.tree(a=("tree", T_HS), **{"top.py": ("blob", "2222222" + "e" * 33)}),
            _Response("keep\nold\n"), _Response("keep\nnew\n"),
            self.tree(b=("tree", T_MD)), self.tree(c=("tree", T_HD))])
        with mock.patch.object(svc, "FILL_CHECK_MAX_TREES", 4):
            out = self.fill(urlopen, files=files)
        self.assertEqual((["top.py"], ["a/b/c/deep.py"]), (self.filled, self.unverified))
        self.assertEqual([False, True], ["patch" in item for item in out])
        self.assertEqual(10, urlopen.call_count)

    def byte_budget_run(self, oversized):
        """TWO_FILES on a 12-byte blob budget, src/app.py's old blob answered by ``oversized``."""
        trees = self.modified_checks(two=True)[:5]
        urlopen = mock.Mock(side_effect=[self.read(), _Response(self.TWO_FILE_DIFF), self.read()] + trees
                            + [oversized, _Response("x\n"), _Response("y\n")])
        with mock.patch.object(svc, "FILL_CHECK_MAX_BYTES", 12):
            out = self.fill(urlopen, files=self.TWO_FILES)
        return urlopen, out

    def test_a_blob_too_large_by_its_length_is_not_read_and_the_next_file_is_checked(self) -> None:
        oversized = _Response("keep\nold\n" + "#" * 41, {"Content-Length": "50"})
        with mock.patch.object(oversized, "read", wraps=oversized.read) as read:
            urlopen, out = self.byte_budget_run(oversized)
        read.assert_not_called()
        self.assertEqual((["src/b.py"], ["src/app.py"]), (self.filled, self.unverified))
        self.assertEqual([False, True], ["patch" in item for item in out])

    def test_what_an_oversized_blob_read_is_charged_to_the_budget(self) -> None:
        # No length given: 13 bytes are read before the body proves too large, and they are spent.
        # src/b.py then has nothing left: its blobs are not asked for.
        oversized = _Response("keep\nold\n" + "#" * 41)
        with mock.patch.object(oversized, "read", wraps=oversized.read) as read:
            urlopen, _ = self.byte_budget_run(oversized)
        self.assertEqual(([], ["src/app.py", "src/b.py"]), (self.filled, self.unverified))
        self.assertEqual(9, urlopen.call_count)
        read.assert_called_once_with(13)  # the 12-byte budget and one byte to know it is over

    def test_an_edit_that_also_changes_the_mode_is_checked_on_both_sides(self) -> None:
        # old mode 100644, new mode 100755, an index line without a mode.
        script = [_file("run.sh", additions=1, deletions=1)]
        diff = "\n".join(["diff --git a/run.sh b/run.sh", "old mode 100644", "new mode 100755",
                          "index 1111111..2222222", "--- a/run.sh", "+++ b/run.sh", "@@ -1,2 +1,2 @@", " keep", "-old",
                          "+new", ""])
        for base_mode, kept in (("100644", True), ("100755", False)):
            with self.subTest(base_mode=base_mode):
                urlopen = mock.Mock(side_effect=[
                    self.read(), _Response(diff), self.read(), self.merge_base(),
                    self.tree(**{"run.sh": ("blob", "1111111" + "f" * 33, base_mode)}),
                    self.tree(**{"run.sh": ("blob", "2222222" + "f" * 33, "100755")}),
                    _Response("keep\nold\n"), _Response("keep\nnew\n")])
                out = self.fill(urlopen, files=script)
                self.assertEqual(kept, "patch" in out[0])

    def test_the_checks_stop_at_their_tree_and_time_budget(self) -> None:
        # Two trees: the third is not asked for. No time at all: nothing is asked, not even the
        # pull request, so there is no patch to call unverified either.
        for budget, asked, unverified in (({"FILL_CHECK_MAX_TREES": 2}, 6, ["src/app.py"]),
                                          ({"FILL_CHECK_SECONDS": 0.0}, 0, [])):
            with self.subTest(budget=budget), mock.patch.multiple(svc, **budget):
                urlopen = mock.Mock(side_effect=[self.read(), _Response(self.MODIFIED_DIFF), self.read()]
                                    + self.modified_checks())
                out = self.fill(urlopen, files=self.MODIFIED)
                self.assertNotIn("patch", out[0])
                self.assertEqual(([], unverified), (self.filled, self.unverified))
                self.assertEqual(asked, urlopen.call_count)

    def test_a_failed_lookup_stops_the_checks_and_leaves_every_fill_unverified(self) -> None:
        # The merge base cannot be read; a throttle on the first tree; a commit GitHub cannot
        # find; an answer of another shape: no file is taken for checked, nothing more is asked.
        missing = svc.urllib.error.HTTPError("https://api.github.com/x", 404, "Not Found", {},
                                             io.BytesIO(b'{"message": "No commit found for the ref"}'))
        for failure in ([self.error(500)], [self.merge_base(), self.error(429)], [self.merge_base(), missing],
                        [self.merge_base(), _Response('{"tree": "not a list"}')],
                        [self.merge_base(), _Response('{"tree": [], "truncated": true}')]):
            with self.subTest(failure=failure[-1].getvalue() if hasattr(failure[-1], "getvalue") else failure[-1].code):
                urlopen = mock.Mock(side_effect=[self.read(), _Response(self.TWO_FILE_DIFF), self.read()] + failure)
                out = self.fill(urlopen, files=self.TWO_FILES)
                self.assertEqual(3 + len(failure), urlopen.call_count, "nothing asked after the failure")
                self.assertEqual(([], ["src/app.py", "src/b.py"]), (self.filled, self.unverified))
                self.assertFalse([item for item in out if "patch" in item])

    def test_a_change_between_the_two_reads_fills_nothing(self) -> None:
        # Seen only by the read after the diff: retargeted and back (updated_at moved), another
        # branch at the same commit, or a base or head that moved without an edit of the pull
        # request (its base branch advanced, a push) at the same updated_at.
        for changed in (self.read(updated="10:00:58"), self.read(ref="develop"),
                        self.read(base="d" * 40), self.read(head="e" * 40)):
            with self.subTest(changed=changed.getvalue()):
                logged = []
                # The diff and the checks after it would pass: only the revision check stops it.
                urlopen = mock.Mock(side_effect=[self.read(), _Response(DIFF), changed] + self.added_checks())
                self.assertNotIn("patch", self.fill(urlopen, logged=logged)[0])
                self.assertEqual(3, urlopen.call_count, "nothing is checked against the reviewed commits")
                self.assertEqual(([], ["scripts/big.js"]), (self.filled, self.unverified),
                                 "the patch the diff carried is unverified, not unread for size")
                self.assertTrue(any("changed while its diff was read" in line for line in logged), logged)

    def test_a_pull_request_updated_in_the_same_second_is_read_again_before_the_diff(self) -> None:
        # Updated at 10:00:59 and read at 10:01:00: an edit later in that second would not move
        # updated_at, so the read is taken again once it lies 2 seconds behind GitHub's clock.
        slept = []
        urlopen = mock.Mock(side_effect=[self.read(updated="10:00:59", date="10:01:00"),
                                         self.read(updated="10:00:59", date="10:01:01"),
                                         _Response(DIFF), self.read(updated="10:00:59")] + self.added_checks())
        out = self.fill(urlopen, slept=slept)
        self.assertEqual(slept, [1.0])
        self.assertEqual([self.JSON, self.JSON, self.DIFF_TYPE, self.JSON], self.accepts(urlopen)[:4])
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))

    def test_an_edit_during_the_wait_becomes_the_baseline(self) -> None:
        # Too recent at first; an edit (same commits and branch) moves updated_at, and the read
        # after the wait settles: that read, not the first, is what the read after the diff matches.
        urlopen = mock.Mock(side_effect=[self.read(updated="10:00:59", date="10:01:00"),
                                         self.read(updated="10:01:00", date="10:01:03"),
                                         _Response(DIFF), self.read(updated="10:01:00")] + self.added_checks())
        out = self.fill(urlopen)
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))
        self.assertEqual(["scripts/big.js"], self.filled)

    def test_a_push_seen_by_the_read_after_the_wait_fills_nothing(self) -> None:
        # The first read matches but is too recent; the read after the wait is old enough to
        # count but shows a pushed head: the fill stops there, with no diff.
        logged, slept = [], []
        urlopen = mock.Mock(side_effect=[self.read(updated="10:00:59", date="10:01:00"),
                                         self.read(head="e" * 40, updated="10:00:59", date="10:01:02")])
        out = self.fill(urlopen, logged=logged, slept=slept)
        self.assertNotIn("patch", out[0])
        self.assertEqual([1.0], slept)
        self.assertEqual([self.JSON, self.JSON], self.accepts(urlopen))
        self.assertTrue(any("moved before its diff was read" in line for line in logged), logged)

    def test_a_pull_request_that_keeps_changing_is_not_filled(self) -> None:
        # A fresh edit before each read: every read's updated_at is as new as its clock.
        logged, slept = [], []
        urlopen = mock.Mock(side_effect=[self.read(updated=at, date=at) for at in ("10:01:00", "10:01:02", "10:01:04")])
        out = self.fill(urlopen, logged=logged, slept=slept)
        self.assertNotIn("patch", out[0])
        self.assertEqual([self.JSON] * 3, self.accepts(urlopen), "three reads, no diff")
        self.assertEqual([2.0, 2.0], slept, "no wait after the last read")
        self.assertTrue(any("too close to GitHub's clock" in line for line in logged), logged)

    def test_clocks_that_disagree_fill_nothing_without_waiting(self) -> None:
        # updated_at an hour ahead of the response's Date: the wait would never end; nothing is filled.
        logged, slept = [], []
        urlopen = mock.Mock(side_effect=[self.read(updated="11:00:00", date="10:00:00")])
        out = self.fill(urlopen, logged=logged, slept=slept)
        self.assertNotIn("patch", out[0])
        self.assertEqual([], slept)
        self.assertEqual([self.JSON], self.accepts(urlopen))
        self.assertTrue(any("ahead of GitHub's clock" in line for line in logged), logged)

    def test_a_read_without_github_s_clock_does_not_use_an_earlier_one(self) -> None:
        # The client saw GitHub's clock on an earlier answer (the file list, say); the pull request's
        # read carries none, so it cannot count as settled on that earlier clock.
        client = self._client()
        client.server_time = dt.datetime(2026, 12, 1, 10, 1, tzinfo=dt.timezone.utc).timestamp()
        urlopen = mock.Mock(side_effect=[self.read(date=None), self.read(date=None), self.read(date=None)])
        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), mock.patch.object(svc, "log"):
            out, filled, unverified = svc.fill_missing_patches(client, [dict(item) for item in self.FILES],
                                                               self.BASE, self.HEAD, 7, "main")
        self.assertNotIn("patch", out[0])
        self.assertEqual([self.JSON], self.accepts(urlopen), "no diff fetched")

    def test_a_read_without_github_s_clock_fills_nothing(self) -> None:
        # No Date header: nothing tells how far the last update lies behind the read.
        logged = []
        urlopen = mock.Mock(side_effect=[self.read(date=None)])
        out = self.fill(urlopen, logged=logged)
        self.assertNotIn("patch", out[0])
        self.assertEqual([self.JSON], self.accepts(urlopen))
        self.assertTrue(any("unknown" in line for line in logged), logged)

    def test_a_read_after_the_diff_that_fails_fills_nothing(self) -> None:
        logged = []
        urlopen = mock.Mock(side_effect=[self.read(), _Response(DIFF), self.error(502)])
        self.assertNotIn("patch", self.fill(urlopen, logged=logged)[0])
        self.assertEqual([self.JSON, self.DIFF_TYPE, self.JSON], self.accepts(urlopen),
                         "a read, the diff, then the read after it, which got the 502")
        self.assertEqual(([], ["scripts/big.js"]), (self.filled, self.unverified))
        self.assertTrue(any("stay unread" in line and "502" in line for line in logged), logged)

    def test_a_latin1_file_elsewhere_does_not_stop_the_fill(self) -> None:
        # Decoding the whole diff strictly raised UnicodeDecodeError and failed the fetch.
        latin1 = b"diff --git a/menu.txt b/menu.txt\n--- a/menu.txt\n+++ b/menu.txt\n@@ -1 +1 @@\n-caf\xe9\n+the\n"
        out = self.fill(mock.Mock(side_effect=[self.read(), _Response(latin1 + DIFF.encode("utf-8")), self.read()]
                                  + self.added_checks()))
        self.assertTrue(out[0]["patch"].startswith("@@ -0,0 +1,3 @@"))

    def test_a_refused_diff_leaves_the_files_as_github_sent_them(self) -> None:
        logged = []
        urlopen = mock.Mock(side_effect=[self.read(), self.error(406)])
        out = self.fill(urlopen, logged=logged)
        self.assertNotIn("patch", out[0])
        self.assertEqual([self.JSON, self.DIFF_TYPE], self.accepts(urlopen), "the 406 answered the diff request")
        self.assertTrue(any("stay unread" in line and "406" in line for line in logged), logged)

    def test_without_both_commits_nothing_is_fetched(self) -> None:
        for missing in ({"base": ""}, {"head": ""}):
            with self.subTest(missing=missing):
                urlopen = mock.Mock()
                self.assertNotIn("patch", self.fill(urlopen, **missing)[0])
                urlopen.assert_not_called()

    def test_a_pull_request_that_moved_before_the_diff_gets_no_diff_fetched(self) -> None:
        # Retargeted, its base advanced, or a push: the file list may be of another comparison,
        # and the read before the diff already shows it, even when a later read shows the
        # reviewed commits again. A recent updated_at does not buy a wait: no waiting makes
        # that revision the reviewed one.
        for moved in (self.read(base="d" * 40), self.read(head="e" * 40), self.read(ref="develop"),
                      self.read(head="e" * 40, updated="10:00:59", date="10:01:00")):
            with self.subTest(moved=moved.getvalue()):
                logged, slept = [], []
                urlopen = mock.Mock(side_effect=[moved, self.read()])
                self.assertNotIn("patch", self.fill(urlopen, logged=logged, slept=slept)[0])
                self.assertEqual([], slept)
                self.assertEqual([self.JSON], self.accepts(urlopen))
                self.assertTrue(any("moved before its diff was read" in line for line in logged), logged)

    def test_a_request_past_its_deadline_is_not_sent(self) -> None:
        urlopen = mock.Mock()
        with mock.patch.object(svc.urllib.request, "urlopen", urlopen), self.assertRaises(svc.ServiceError):
            self._client().request("GET", "repos/acme-corp/app/pulls/7", deadline=time.monotonic() - 1)
        urlopen.assert_not_called()

    def test_a_diff_that_comes_in_past_the_deadline_is_not_parsed(self) -> None:
        clock = [0.0]

        def answer(request, timeout=None):
            if request.get_header("Accept") == self.DIFF_TYPE:
                clock[0] += 61.0  # the diff's body ends past the 60-second budget
                return _Response(DIFF)
            return self.read()

        urlopen = mock.Mock(side_effect=answer)
        with mock.patch.object(svc.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(svc.pr_diff, "_parts", wraps=svc.pr_diff._parts) as parts:
            out = self.fill(urlopen)
        parts.assert_not_called()
        self.assertNotIn("patch", out[0])
        self.assertEqual(2, urlopen.call_count, "nothing asked after the late diff")

    def test_a_raw_request_is_one_uncached_page(self) -> None:
        client = self._client()
        for flags in ({"paginate": True}, {"conditional": True}, {"with_next": True}):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                client.request("GET", "repos/acme-corp/app/pulls/7", accept="application/vnd.github.v3.diff", **flags)


if __name__ == "__main__":
    unittest.main()
