"""Patches GitHub's file list leaves out, taken from the whole diff of the reviewed commits.

GitHub's ``pulls/{n}/files`` sends no ``patch`` for a file whose diff is large
(a 104 KB added file with 1,476 lines, for one), even when the pull request as
a whole is small. The diff of the same commits
(``Accept: application/vnd.github.v3.diff``) still carries that file, so the
review reads it from there instead of leaving the file unread.

Only files that changed lines and arrived without a patch are filled, and only
with a patch that carries exactly the added and deleted lines GitHub counts for
the file and, when the file list names the file's blob (``sha``), whose
``index`` line names the same blob: a patch of another revision, or one GitHub
cut, is not used. Each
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
_INDEX = re.compile(r"index ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})(?: |$)")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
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


_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _unquoted_same_path(header: str) -> Optional[str]:
    """The path of ``diff --git a/X b/X`` when both names are the same and unquoted, else None.

    Only such a header names one path for certain: ``a/x b/y b/z`` splits two ways.
    """
    rest = header[len("diff --git "):]
    if not rest.startswith("a/") or (len(rest) - 5) % 2:
        return None
    name = rest[2:2 + (len(rest) - 5) // 2]
    return name if name and rest == f"a/{name} b/{name}" else None


def _is_dev_null(raw: str) -> bool:
    return raw.rstrip("\r").split("\t", 1)[0] == "/dev/null"


def _complete_counts(patch: str) -> Optional[Tuple[int, int]]:
    """``(added, deleted)`` lines of a patch whose every hunk carries the lines its header
    counts, or None for a patch with a hunk cut short (or none)."""
    added = deleted = 0
    old_left = new_left = None
    for raw in patch.split("\n"):
        hunk = _HUNK.match(raw)
        if hunk:
            if old_left or new_left:
                return None
            old_left = int(hunk.group(1) if hunk.group(1) is not None else 1)
            new_left = int(hunk.group(2) if hunk.group(2) is not None else 1)
            continue
        if old_left is None or raw.startswith("\\"):
            continue
        kind = raw[:1]
        if kind == "+":
            added += 1
            new_left -= 1
        elif kind == "-":
            deleted += 1
            old_left -= 1
        else:
            old_left -= 1
            new_left -= 1
        if old_left < 0 or new_left < 0:
            return None
    if old_left is None or old_left or new_left:
        return None
    return added, deleted


def patches_from_diff(diff: Union[bytes, str]) -> Dict[str, str]:
    """Each file's patch in a unified git diff, keyed by its path after the change.

    The patch has GitHub's ``patch`` shape: from the first ``@@`` hunk header to
    the end of the file's part, without the ``diff --git``, index and
    ``---``/``+++`` lines, and without a trailing newline. A deleted file is
    keyed by its old path. Not listed: a file with no hunk (binary, a pure
    rename or a mode change), a part that is not UTF-8, and a path that has
    two parts.
    """
    return {path: part[0] for path, part in _parts(diff).items() if part[0]}


def _parts(diff: Union[bytes, str]) -> Dict[str, Tuple[str, str, str]]:
    """``{path: (patch, old blob, new blob)}`` (patches_from_diff); a blob is ``""`` when the
    part has no ``index`` line."""
    data = diff.encode("utf-8") if isinstance(diff, str) else bytes(diff)
    if data and not data.endswith(b"\n"):
        # A diff cut inside its last line: that line is not whole, nor is the part it is in.
        whole = data[:data.rfind(b"\n") + 1]
        tail = data[len(whole):]
        if (b"diff --git ").startswith(tail[:11]):
            data = whole  # the cut line was the next part's header: the parts before are whole
        else:
            cut_at = whole.rfind(b"\ndiff --git ")
            data = whole[:cut_at + 1] if cut_at >= 0 else b""
    lines = data.split(b"\n")
    starts = [index for index, line in enumerate(lines) if line.startswith(b"diff --git ")]
    parts: Dict[str, Tuple[str, str, str]] = {}
    seen_twice = set()
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        try:
            part = [line.decode("utf-8") for line in lines[start:end]]
        except UnicodeDecodeError:
            continue
        old_path: Optional[str] = None
        new_path: Optional[str] = None
        old_blob = new_blob = ""
        unreadable = False
        hunk_at: Optional[int] = None
        for index, line in enumerate(part[1:], 1):
            if line.startswith("@@"):
                hunk_at = index
                break
            blobs = _INDEX.match(line)
            if blobs:
                old_blob, new_blob = blobs.group(1), blobs.group(2)
            elif line.startswith("--- "):
                old_path = _git_path(line[4:], "a/")
                unreadable = unreadable or (old_path is None and not _is_dev_null(line[4:]))
            elif line.startswith("+++ "):
                new_path = _git_path(line[4:], "b/")
                unreadable = unreadable or (new_path is None and not _is_dev_null(line[4:]))
        if unreadable:
            continue  # a name that is not UTF-8: never keyed, not even by the other name
        path = new_path or old_path
        if not path:
            # A part without ---/+++ lines (binary, a mode change) still names its path.
            path = _unquoted_same_path(part[0])
        if path and (path in parts or path in seen_twice):
            # Two parts under one path (a type change): neither is the file's patch.
            seen_twice.add(path)
            parts.pop(path, None)
            continue
        if hunk_at is None or not path:
            if path:
                seen_twice.discard(path)
                parts[path] = ("", old_blob, new_blob)  # marks the path as seen; never filled
            continue
        body = part[hunk_at:]
        # The text ends in "\n": its last split piece is empty, not a context line.
        while body and body[-1] == "":
            body.pop()
        parts[path] = ("\n".join(body), old_blob, new_blob)
    return parts


def _same_blob(file_info: Dict[str, Any], old_blob: str, new_blob: str) -> bool:
    """Whether the diff part is of the file the list names: its blob, when the list gives one.

    GitHub's ``sha`` is the file's blob after the change; a removed file has no
    blob after it, so either side may match there.
    """
    listed = str(file_info.get("sha") or "")
    if not _FULL_SHA.fullmatch(listed):
        return True  # nothing to compare: the line count still has to match
    candidates = [new_blob] + ([old_blob] if file_info.get("status") == "removed" else [])
    return any(blob and listed.startswith(blob) for blob in candidates)


def _changed(file_info: Dict[str, Any]) -> int:
    counts = _counts(file_info)
    return counts[0] + counts[1] if counts else 0


def _counts(file_info: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """GitHub's ``(additions, deletions)`` for the file, or None when it does not say."""
    try:
        return int(file_info.get("additions") or 0), int(file_info.get("deletions") or 0)
    except (TypeError, ValueError):
        return None


def needs_patch(file_info: Dict[str, Any]) -> bool:
    """A file that changed lines but came from GitHub's file list without a patch."""
    return not file_info.get("patch") and _changed(file_info) > 0


def fill_missing_patches(
    files: List[Dict[str, Any]], fetch_diff: Callable[[], Union[bytes, str]]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """``files`` with the patches GitHub left out filled from the diff ``fetch_diff`` returns.

    ``fetch_diff`` is called once, and only when a file needs a patch. A patch is
    used only when every hunk carries the lines its header counts, its added and
    its deleted lines each equal GitHub's count for the file, and its blob is the
    one the list names (_same_blob). Returns the files (a filled file is a copy; the others are the same
    objects, in the same order) and the paths that were filled. An exception
    from ``fetch_diff`` propagates: the caller decides whether a review goes on
    without those files.
    """
    if not any(needs_patch(item) for item in files):
        return files, []
    parts = _parts(fetch_diff())
    out: List[Dict[str, Any]] = []
    filled: List[str] = []
    for item in files:
        path = str(item.get("filename") or "")
        part = parts.get(path) if needs_patch(item) else None
        if part and part[0] and _complete_counts(part[0]) == _counts(item) and _same_blob(item, part[1], part[2]):
            item = dict(item, patch=part[0])
            filled.append(path)
        out.append(item)
    return out, filled
