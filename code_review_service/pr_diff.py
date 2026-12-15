"""Patches GitHub's file list leaves out, taken from the pull request's whole diff.

GitHub's ``pulls/{n}/files`` sends no ``patch`` for a file whose diff is large
(a 104 KB added file with 1,476 lines, for one), even when the pull request as
a whole is small. The pull request's diff (``Accept: application/vnd.github.v3.diff``)
still carries that file, so the review reads it from there instead of leaving
the file unread.

Only files that changed lines and arrived without a patch are filled. A file
the whole diff does not carry either (binary, or a diff GitHub refuses to
send) keeps no patch and is reported as before. A filled patch whose added
and deleted lines fall short of GitHub's count is still caught as cut by
``review_scope.files_not_read``.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

_OCTAL = re.compile(r"\\([0-7]{1,3})")
_ESCAPES = {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def _git_path(raw: str, prefix: str) -> Optional[str]:
    """``b/src/a.py`` or git's quoted ``"b/caf\\303\\251.py"`` → ``src/a.py``; ``/dev/null`` → None."""
    raw = raw.rstrip("\r")
    # git appends a tab when the name ends in a space; nothing else follows the name.
    if "\t" in raw:
        raw = raw.split("\t", 1)[0]
    if raw == "/dev/null":
        return None
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        body = raw[1:-1]
        out = bytearray()
        i = 0
        while i < len(body):
            char = body[i]
            if char != "\\" or i + 1 == len(body):
                out += char.encode("utf-8")
                i += 1
                continue
            octal = _OCTAL.match(body, i)
            if octal:
                out.append(int(octal.group(1), 8) & 0xFF)
                i = octal.end()
                continue
            out += _ESCAPES.get(body[i + 1], body[i + 1]).encode("utf-8")
            i += 2
        raw = out.decode("utf-8", errors="replace")
    if not raw.startswith(prefix):
        return None
    return raw[len(prefix):]


def patches_from_diff(diff_text: str) -> Dict[str, str]:
    """Each file's patch in a unified git diff, keyed by its path after the change.

    The patch has GitHub's ``patch`` shape: from the first ``@@`` hunk header to
    the end of the file's section, without the ``diff --git``, index and
    ``---``/``+++`` lines, and without a trailing newline. A deleted file is
    keyed by its old path. A file with no hunk (binary, a pure rename or a mode
    change) is not listed.
    """
    patches: Dict[str, str] = {}
    lines = diff_text.split("\n")
    starts = [index for index, line in enumerate(lines) if line.startswith("diff --git ")]
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        old_path: Optional[str] = None
        new_path: Optional[str] = None
        hunk_at: Optional[int] = None
        for index in range(start + 1, end):
            line = lines[index]
            if line.startswith("@@"):
                hunk_at = index
                break
            if line.startswith("--- "):
                old_path = _git_path(line[4:], "a/")
            elif line.startswith("+++ "):
                new_path = _git_path(line[4:], "b/")
        path = new_path or old_path
        if hunk_at is None or not path:
            continue
        body = lines[hunk_at:end]
        # The text ends in "\n": its last split piece is empty, not a context line.
        while body and body[-1] == "":
            body.pop()
        patches[path] = "\n".join(body)
    return patches


def _changed(file_info: Dict[str, Any]) -> int:
    try:
        return int(file_info.get("additions") or 0) + int(file_info.get("deletions") or 0)
    except (TypeError, ValueError):
        return 0


def needs_patch(file_info: Dict[str, Any]) -> bool:
    """A file that changed lines but came from GitHub's file list without a patch."""
    return not file_info.get("patch") and _changed(file_info) > 0


def fill_missing_patches(
    files: List[Dict[str, Any]], fetch_diff: Callable[[], str]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """``files`` with the patches GitHub left out filled from the pull request's diff.

    ``fetch_diff`` is called once, and only when a file needs a patch. Returns the
    files (a filled file is a copy; the others are the same objects, in the same
    order) and the paths that were filled. An exception from ``fetch_diff``
    propagates: the caller decides whether a review goes on without those files.
    """
    if not any(needs_patch(item) for item in files):
        return files, []
    patches = patches_from_diff(fetch_diff())
    out: List[Dict[str, Any]] = []
    filled: List[str] = []
    for item in files:
        path = str(item.get("filename") or "")
        patch = patches.get(path) if needs_patch(item) else None
        if patch:
            item = dict(item, patch=patch)
            filled.append(path)
        out.append(item)
    return out, filled
