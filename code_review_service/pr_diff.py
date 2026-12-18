"""Patches GitHub's file list leaves out, taken from the pull request's whole diff.

GitHub's ``pulls/{n}/files`` sends no ``patch`` for a file whose diff is large
(a 104 KB added file with 1,476 lines, for one), even when the pull request as
a whole is small. The pull request's diff (``pulls/{n}`` with
``Accept: application/vnd.github.v3.diff``, the same comparison) still carries
that file, so the review reads it from there instead of leaving the file unread.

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

import codecs
import io
import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

_INDEX = re.compile(r"index ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})(?: ([0-7]{6}))?\r?$")
#: A full git object ID as GitHub writes it (SHA-1).
FULL_SHA = re.compile(r"[0-9a-f]{40}")



def _git_path(raw: str, prefix: str) -> Optional[str]:
    """``b/src/a.py`` or git's quoted ``"b/caf\\303\\251.py"`` → ``src/a.py``; None for
    ``/dev/null`` or a name that is not UTF-8 (two such names must never share a key)."""
    raw = raw.rstrip("\r")
    # git appends a tab when the name ends in a space; nothing else follows the name.
    if "\t" in raw:
        raw = raw.split("\t", 1)[0]
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        # git's C quoting (octal bytes, \t, \", \\) is a bytes literal's escaping.
        try:
            raw = codecs.escape_decode(raw[1:-1].encode("utf-8"))[0].decode("utf-8")
        except ValueError:  # a name that is not UTF-8 (UnicodeDecodeError), a trailing backslash
            return None
    if not raw.startswith(prefix):
        return None  # /dev/null included
    return raw[len(prefix):]


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _same_path(header: str) -> Optional[str]:
    """The one path a ``diff --git`` header names when both names are the same, quoted
    (``"a/caf\\303\\251" "b/caf\\303\\251"``) or not, else None.

    Only such a header names one path for certain: ``a/x b/y b/z`` splits two ways.
    git quotes one name the same way after ``a/`` and ``b/``; unquoted, the
    header's length fixes the name's, so at most one split matches.
    """
    quoted = re.fullmatch(r'diff --git ("a/((?:[^"\\]|\\.)*)") "b/\2"', header)
    if quoted:
        return _git_path(quoted.group(1), "a/")
    match = re.fullmatch(r"diff --git a/(.+) b/\1", header)
    return match.group(1) if match else None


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
            old_left = int(hunk.group(2) if hunk.group(2) is not None else 1)
            new_left = int(hunk.group(4) if hunk.group(4) is not None else 1)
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
        elif kind == " ":
            old_left -= 1
            new_left -= 1
        else:
            return None  # a hunk line starts with " ", "+", "-" or "\\"; anything else is not a patch
        if old_left < 0 or new_left < 0:
            return None
    if old_left is None or old_left or new_left:
        return None
    return added, deleted


def _parts(diff: Union[bytes, str]) -> Dict[str, Tuple[str, str, str, str, str, str]]:
    """Each file's ``(patch, old blob, new blob, old mode, new mode, old path)`` in a unified git
    diff, keyed by its path after the change; a blob is ``""`` when the part has no ``index``
    line, a mode ``""`` when the part names none for that side (an added file has no old mode),
    the old path ``""`` for an added file (or a part without a ``---`` line).

    The patch has GitHub's ``patch`` shape: from the first ``@@`` hunk header to
    the end of the file's part, without the ``diff --git``, index and
    ``---``/``+++`` lines, and without a trailing newline. A deleted file is
    keyed by its old path. The patch is ``""`` (never filled) for a file with
    no hunk (binary, a pure rename or a mode change) and for a path that has
    two parts (a type change). Not listed: a part that is not UTF-8, and a
    hunkless rename or copy, whose header names two paths.
    """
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
    parts: Dict[str, Tuple[str, str, str, str, str, str]] = {}
    # Each part decoded on its own: a newline byte never occurs inside a UTF-8 sequence.
    for section in re.split(rb"(?m)(?=^diff --git )", data)[1:]:
        try:
            part = section.decode("utf-8").split("\n")
        except UnicodeDecodeError:
            continue
        old_path: Optional[str] = None
        new_path: Optional[str] = None
        old_blob = new_blob = ""
        modes = ["", ""]
        unreadable = False
        hunk_at: Optional[int] = None
        for index, line in enumerate(part[1:], 1):
            if line.startswith("@@"):
                hunk_at = index
                break
            blobs = _INDEX.match(line)
            if blobs:
                # A mode on the index line is both sides': the file kept its type.
                old_blob, new_blob, shared_mode = blobs.groups("")
                modes = [mode or shared_mode for mode in modes]
            elif line.startswith(("old mode ", "deleted file mode ", "new mode ", "new file mode ")):
                # Only the new side's headers start with "new ".
                modes[int(line.startswith("new "))] = line.split("mode ", 1)[1].strip()
            elif line.startswith("--- "):
                old_path = _git_path(line[4:], "a/")
                unreadable = unreadable or (old_path is None and not _is_dev_null(line[4:]))
            elif line.startswith("+++ "):
                new_path = _git_path(line[4:], "b/")
                unreadable = unreadable or (new_path is None and not _is_dev_null(line[4:]))
        if unreadable:
            continue  # a name that is not UTF-8: never keyed, not even by the other name
        path = new_path or old_path
        if not path and not any(line.startswith(("rename from ", "copy from ")) for line in part[1:hunk_at]):
            # A part without ---/+++ lines (binary, a mode change) still names its path;
            # a rename or copy names two, so it claims neither.
            path = _same_path(part[0])
        if not path:
            continue
        patch = "" if hunk_at is None or path in parts else "\n".join(part[hunk_at:]).rstrip("\n")
        parts[path] = (patch, old_blob, new_blob, modes[0], modes[1], old_path or "")
    return parts


class _Lines:
    """A file's lines one at a time (bytes, so text that is not UTF-8 outside the hunks still
    compares), without splitting the whole file: a file of millions of short lines stays one
    bytes object. ``read`` counts the lines handed out."""

    def __init__(self, data: bytes) -> None:
        self.lines = iter(io.BytesIO(data))
        self.read = 0

    def next(self) -> Optional[bytes]:
        line = next(self.lines, None)
        if line is None:
            return None
        self.read += 1
        return line.removesuffix(b"\n")


#: What a side the patch marked as ended hands out for a line it still has: equal to nothing.
_PAST_END = object()


def patch_turns(patch: str, old: bytes, new: bytes) -> bool:
    """Whether ``patch`` turns the file ``old`` into exactly ``new`` (b"": no file on that side),
    last newline included: each hunk starts where its header says on both sides, its context
    and deleted lines are ``old``'s there and its context and added lines ``new``'s, every line
    between and after the hunks is the same in both, and a side marked as ending ("\\ No
    newline at end of file") has no line after the one marked. The files are compared as bytes
    (the patch's lines encoded as UTF-8) and walked a line at a time, never split whole."""
    old_data, new_data = old, new
    old_lines, new_lines = _Lines(old_data), _Lines(new_data)
    previous = ""
    ended: set = set()  # the sides whose last line the patch has marked

    def next_line(side: str) -> Any:
        """The side's next line, None past its end, _PAST_END for a line after the one marked last."""
        line = (old_lines if side == "-" else new_lines).next()
        return _PAST_END if (line is not None and side in ended) else line

    for raw in patch.split("\n"):
        hunk = _HUNK.match(raw)
        if hunk:
            old_start = int(hunk.group(1)) - (0 if hunk.group(2) == "0" else 1)
            new_start = int(hunk.group(3)) - (0 if hunk.group(4) == "0" else 1)
            if old_start < old_lines.read:
                return False
            while old_lines.read < old_start:  # the lines between two hunks are the same on both sides
                line = next_line("-")
                if line is None or line is _PAST_END or next_line("+") != line:
                    return False
            if new_lines.read != new_start:
                return False
            previous = ""  # a marker must follow a line of its own hunk
            continue
        if raw.startswith("\\"):
            if raw != "\\ No newline at end of file" or not previous:
                return False
            # The last line of the side(s) of the line before it: nothing may follow there.
            ended.update("-+" if previous == " " else previous)
            continue
        kind, text = raw[:1], raw[1:].encode("utf-8")
        if (kind in (" ", "-") and next_line("-") != text) or (kind in (" ", "+") and next_line("+") != text):
            return False
        previous = kind
    tail = 0
    while True:  # the lines after the last hunk are the same on both sides
        line = next_line("-")
        if line is _PAST_END or next_line("+") != line:
            return False
        if line is None:
            break
        tail += 1
    old_eol, new_eol = old_data.endswith(b"\n"), new_data.endswith(b"\n")
    if tail:  # the last line is no hunk's: it, and its newline, stay as they were
        return old_eol == new_eol
    # The last line is in a hunk: it ends in a newline unless the patch says otherwise.
    return ((not old_data or old_eol == ("-" not in ended))
            and (not new_data or new_eol == ("+" not in ended)))


def _same_blob(file_info: Dict[str, Any], old_blob: str, new_blob: str) -> bool:
    """Whether the diff part is of the file the list names: its blob, when the list gives one.

    GitHub's ``sha`` is the file's blob after the change; a removed file has no
    blob after it, so either side may match there.
    """
    listed = str(file_info.get("sha") or "")
    if not FULL_SHA.fullmatch(listed):
        return True  # nothing to compare: the line count still has to match
    candidates = [new_blob] + ([old_blob] if file_info.get("status") == "removed" else [])
    return any(blob and listed.startswith(blob) for blob in candidates)


def _counts(file_info: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """GitHub's ``(additions, deletions)`` for the file, or None when it does not say."""
    try:
        return int(file_info.get("additions") or 0), int(file_info.get("deletions") or 0)
    except (TypeError, ValueError):
        return None


def needs_patch(file_info: Dict[str, Any]) -> bool:
    """A file that changed lines but came from GitHub's file list without a patch."""
    return not file_info.get("patch") and sum(_counts(file_info) or ()) > 0


def fill_missing_patches(
    files: List[Dict[str, Any]],
    fetch_diff: Callable[[], Union[bytes, str]],
    wanted: Callable[[Dict[str, Any]], bool] = lambda item: True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[str, str, str, str, str]]]:
    """``files`` with the patches GitHub left out filled from the diff ``fetch_diff`` returns.

    Only files ``wanted`` accepts are filled (the caller's review scope: a file
    no agent reads is not worth a fetch). ``fetch_diff`` is called once, and
    only when such a file needs a patch. A patch is used only when every hunk
    carries the lines its header counts, its added and its deleted lines each
    equal GitHub's count for the file, and its blob is the one the list names
    (_same_blob). Returns the files (a filled file is a copy; the others are the
    same objects, in the same order) and the paths that were filled, each with
    the blobs and modes its part names before and after the change and its old
    path (``""`` where it names none). An
    exception from ``fetch_diff`` propagates: the caller decides whether a
    review goes on without those files.
    """
    if not any(needs_patch(item) and wanted(item) for item in files):
        return files, {}
    parts = _parts(fetch_diff())
    out: List[Dict[str, Any]] = []
    filled: Dict[str, Tuple[str, str, str, str, str]] = {}
    for item in files:
        path = str(item.get("filename") or "")
        part = parts.get(path) if needs_patch(item) and wanted(item) else None
        if part and part[0] and _complete_counts(part[0]) == _counts(item) and _same_blob(item, part[1], part[2]):
            item = dict(item, patch=part[0])
            filled[path] = (part[1], part[2], part[3], part[4], part[5])
        out.append(item)
    return out, filled
