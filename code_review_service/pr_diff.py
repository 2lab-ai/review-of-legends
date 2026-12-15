"""Patches GitHub's file list leaves out, taken from the whole diff of the reviewed commits.

GitHub's ``pulls/{n}/files`` sends no ``patch`` for a file whose diff is large
(a 104 KB added file with 1,476 lines, for one), even when the pull request as
a whole is small. The diff of the same commits
(``Accept: application/vnd.github.v3.diff``) still carries that file, so the
review reads it from there instead of leaving the file unread.

Only files that changed lines and arrived without a patch are filled, and only
with a patch that carries exactly the added and deleted lines GitHub counts for
the file: a patch of another revision, or one GitHub cut, is not used. Each
file's part of the diff is decoded on its own, strictly: a file whose bytes are
not UTF-8 (a Latin-1 source file), whose name cannot be read, or that appears
twice (a type change: one part deletes it, one adds it) is not filled. A file
that is not filled is reported unread, as before.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

_OCTAL = re.compile(r"\\([0-7]{1,3})")
_ESCAPES = {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def _git_path(raw: str, prefix: str) -> Optional[str]:
    """``b/src/a.py`` or git's quoted ``"b/caf\\303\\251.py"`` → ``src/a.py``; None for
    ``/dev/null`` or a name that is not UTF-8 (two such names must never share a key)."""
    raw = raw.rstrip("\r")
    # git appends a tab when the name ends in a space; nothing else follows the name.
    if "\t" in raw:
        raw = raw.split("\t", 1)[0]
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
        try:
            raw = out.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not raw.startswith(prefix):
        return None  # /dev/null included
    return raw[len(prefix):]


def _patch_lines(patch: str) -> int:
    """The added and deleted lines a patch carries (inside hunks)."""
    count = 0
    in_hunk = False
    for raw in patch.split("\n"):
        if raw.startswith("@@"):
            in_hunk = True
        elif in_hunk and raw[:1] in ("+", "-"):
            count += 1
    return count


def patches_from_diff(diff: Union[bytes, str]) -> Dict[str, str]:
    """Each file's patch in a unified git diff, keyed by its path after the change.

    The patch has GitHub's ``patch`` shape: from the first ``@@`` hunk header to
    the end of the file's part, without the ``diff --git``, index and
    ``---``/``+++`` lines, and without a trailing newline. A deleted file is
    keyed by its old path. Not listed: a file with no hunk (binary, a pure
    rename or a mode change), a part that is not UTF-8, and a path that has
    two parts.
    """
    data = diff.encode("utf-8") if isinstance(diff, str) else bytes(diff)
    lines = data.split(b"\n")
    starts = [index for index, line in enumerate(lines) if line.startswith(b"diff --git ")]
    patches: Dict[str, str] = {}
    seen_twice = set()
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        try:
            part = [line.decode("utf-8") for line in lines[start:end]]
        except UnicodeDecodeError:
            continue
        old_path: Optional[str] = None
        new_path: Optional[str] = None
        hunk_at: Optional[int] = None
        for index, line in enumerate(part[1:], 1):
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
        if path in patches or path in seen_twice:
            seen_twice.add(path)
            patches.pop(path, None)
            continue
        body = part[hunk_at:]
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
    files: List[Dict[str, Any]], fetch_diff: Callable[[], Union[bytes, str]]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """``files`` with the patches GitHub left out filled from the diff ``fetch_diff`` returns.

    ``fetch_diff`` is called once, and only when a file needs a patch. A patch is
    used only when its added and deleted lines equal GitHub's count for the
    file. Returns the files (a filled file is a copy; the others are the same
    objects, in the same order) and the paths that were filled. An exception
    from ``fetch_diff`` propagates: the caller decides whether a review goes on
    without those files.
    """
    if not any(needs_patch(item) for item in files):
        return files, []
    patches = patches_from_diff(fetch_diff())
    out: List[Dict[str, Any]] = []
    filled: List[str] = []
    for item in files:
        path = str(item.get("filename") or "")
        patch = patches.get(path) if needs_patch(item) else None
        if patch and _patch_lines(patch) == _changed(item):
            item = dict(item, patch=patch)
            filled.append(path)
        out.append(item)
    return out, filled
