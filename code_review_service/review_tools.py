"""Read-only tools over a pull request: diff it, and explore the repository before and after it.

No prompt of this service carries a diff. Every reviewer, and the orchestrator
that calls them, opens the change itself with these tools (served over MCP by
review_mcp.py): which files changed, the diff of the ones it picks, and any
file of the repository on either side of the change.

``Change`` is the pull request in its clone: *before* is the merge base of the
base branch and the head (the old side of the diff GitHub shows), *after* is
the head. ``Reader`` is one conversation's access to it, with its own reading
budget; ``Coverage`` records whose reader opened which file's diff in full, so
the review can say which files nobody read.

Everything comes from the two commits' git objects, never from the working
tree: no path can leave the repository, a symlink is only its target text, and
nothing in the checkout is executed. Secret paths (review_scope.is_secret_path)
are refused. The model picks the arguments and the repository is
attacker-influenced, so every call is bounded: time, bytes read from git, lines
and characters returned, and the characters all calls of a conversation return.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

import collections
import dataclasses
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import review_scope

BEFORE = "before"
AFTER = "after"
SIDES = (AFTER, BEFORE)

MAX_READ_LINES = 600
MAX_LINE_CHARS = 400
#: A diff line is what is under review: far longer than a context line before it is cut.
MAX_DIFF_LINE_CHARS = 20000
MAX_RESULT_CHARS = 30000
MAX_DIFF_RESULT_CHARS = 60000
MAX_CONTEXT_LINES = 60
DEFAULT_CONTEXT_LINES = 3
MAX_MATCHES = 80
MAX_FILES = 200
MAX_CHANGED_LISTED = 1000
MAX_PATTERN_CHARS = 300
MAX_DIFF_PATHS = 200
# A glob becomes a Python regex: many wildcards in one could backtrack for minutes.
MAX_GLOB_WILDCARDS = 12
MAX_GLOB_CHOICES = 64
MAX_BLOB_BYTES = 4 * 1024 * 1024
MAX_GIT_BYTES = 16 * 1024 * 1024
#: More than any conversation may open, and a bound on the lines one diff is held as.
MAX_DIFF_BYTES = 4 * 1024 * 1024
LINE_OVERHEAD = 60  # bytes a line takes in memory besides its text
GIT_TIMEOUT_SECONDS = 30
#: What one conversation may read besides diffs; the diffs have their own limit (max_diff_chars).
MAX_READ_CHARS = 600000
#: What a line of code takes on average, to say a limit in lines (changed_files counts lines).
CHARS_PER_LINE = 50
MAX_DIFF_CACHE_CHARS = 32 * 1024 * 1024
NO_MATCHES = "no matches"

_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# git grep's extended regex has none of these; \b has no portable form and is dropped (it only widens a search).
_ERE_CLASSES = {"\\w": "[[:alnum:]_]", "\\W": "[^[:alnum:]_]", "\\d": "[0-9]", "\\D": "[^0-9]",
                "\\s": "[[:space:]]", "\\S": "[^[:space:]]", "\\b": ""}

_SIDE = {
    "type": "string",
    "enum": list(SIDES),
    "description": "after (default): the repository with this pull request; before: without it",
}
DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "changed_files",
        "description": (
            "List the files this pull request changes, with status, added and deleted lines, and a note on each file "
            "that is outside this review. Start here."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"glob": {"type": "string", "description": "only paths matching this glob, e.g. src/**/*.py"}},
        },
    },
    {
        "name": "diff",
        "description": (
            "Diff this pull request yourself: the unified diff, before against after, of the changed files you name. "
            "Without paths it is the diff of every file in this review. A long result says what is left and how to go on."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array", "items": {"type": "string"},
                    "description": "changed files, as paths from the repository root or globs",
                },
                "context_lines": {
                    "type": "integer",
                    "description": f"unchanged lines around each change, {DEFAULT_CONTEXT_LINES} by default, at most {MAX_CONTEXT_LINES}",
                },
                "start_line": {"type": "integer", "description": "with one path: go on from this line of its diff"},
            },
        },
    },
    {
        "name": "read_file",
        "description": (
            f"Read a file of the repository, before or after the change, with line numbers. At most {MAX_READ_LINES} "
            "lines per call: give start_line to read on."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "path from the repository root"},
                "side": _SIDE,
                "start_line": {"type": "integer", "description": "first line, 1 by default"},
                "end_line": {"type": "integer", "description": "last line"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search",
        "description": (
            "Search every text file of the repository, before or after the change; returns path:line: text. The "
            "pattern is plain text unless regex is true (POSIX extended)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "side": _SIDE,
                "glob": {"type": "string", "description": "only paths matching this glob, e.g. src/**/*.cs or *.sql"},
                "regex": {"type": "boolean"},
                "ignore_case": {"type": "boolean"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "list_files",
        "description": f"List the repository's files matching a glob, before or after the change (at most {MAX_FILES}).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "glob": {"type": "string", "description": "e.g. src/**/*Test*.cs, *.sql or config/**"},
                "side": _SIDE,
            },
            "required": ["glob"],
        },
    },
]


class ToolError(ValueError):
    """The call cannot be answered; the text goes back to the model."""


class GitTimeout(ToolError):
    """Git did not answer in time: nothing is known, which is not the same as nothing being there."""


@dataclasses.dataclass(frozen=True)
class ChangedFile:
    """One file of the change. ``added`` and ``deleted`` are None for what git calls binary."""

    path: str
    status: str
    old_path: str = ""
    added: Optional[int] = None
    deleted: Optional[int] = None


def _git_env() -> Dict[str, str]:
    env = dict(os.environ)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    return env


def _clip(line: str, limit: int = MAX_LINE_CHARS) -> str:
    return line if len(line) <= limit else line[:limit] + " …[line cut]"


def plain_path(path: str) -> str:
    """The one spelling of a path that the tools go by: without spaces around it and without a leading ``./``."""
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path


def _lines(text: str) -> List[str]:
    """Lines as git and GitHub count them: a form feed or U+2028 ends none (str.splitlines would)."""
    return [line.removesuffix("\r") for line in text.removesuffix("\n").split("\n")] if text else []


class Change:
    """The pull request in its clone. Shared by every reader of a review; safe to use from several threads."""

    def __init__(self, repo_dir: Any, base: str, head: str) -> None:
        for commit in (base, head):
            if not _COMMIT.fullmatch(str(commit)):
                raise ValueError("base and head must be full object ids")
        self.repo_dir = Path(repo_dir)
        self.commits = {AFTER: str(head), BEFORE: self._merge_base(str(base), str(head))}
        self._lock = threading.Lock()
        self._files: Optional[Tuple[ChangedFile, ...]] = None
        self._secret_names: Optional[FrozenSet[str]] = None
        self._hidden: FrozenSet[str] = frozenset()
        self._paths: Dict[str, List[str]] = {}
        self._diffs: "collections.OrderedDict[Tuple[str, int], List[str]]" = collections.OrderedDict()
        self._diff_chars = 0

    # ------------------------------------------------------------------ git
    def git(self, args: Sequence[str], limit: int = MAX_GIT_BYTES) -> Tuple[int, bytes, bool]:
        """``(exit code, stdout, cut)``: at most ``limit`` bytes are read, then git is killed."""
        proc = subprocess.Popen(
            ["git", "--no-replace-objects", "-c", "core.quotePath=false", "-C", str(self.repo_dir), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_git_env(),
        )
        timed_out = threading.Event()

        def stop() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(GIT_TIMEOUT_SECONDS, stop)
        timer.start()
        try:
            assert proc.stdout is not None
            data = proc.stdout.read(limit + 1)
            cut = len(data) > limit
            if cut:
                proc.kill()
            proc.stdout.close()
            code = proc.wait()
        finally:
            timer.cancel()
        if timed_out.is_set():
            raise GitTimeout(f"that took longer than {GIT_TIMEOUT_SECONDS}s; narrow it with a glob")
        return (0 if cut else code), data[:limit], cut

    def _merge_base(self, base: str, head: str) -> str:
        code, data, _ = self.git(["merge-base", base, head])
        found = data.decode("ascii", errors="replace").strip()
        if code != 0 or not _COMMIT.fullmatch(found):
            raise ValueError("the base and the head have no common commit in this clone")
        return found

    # --------------------------------------------------------------- change
    def files(self) -> Tuple[ChangedFile, ...]:
        """Every changed file, secret ones included (the readers leave those out)."""
        with self._lock:
            if self._files is None:
                self._files = self._read_files()
            return self._files

    def _read_files(self) -> Tuple[ChangedFile, ...]:
        both = [self.commits[BEFORE], self.commits[AFTER]]
        options = ["--no-ext-diff", "--no-textconv", "-M", "-z"]
        code, raw, cut = self.git(["diff", "--raw", *options, *both])
        if code != 0 or cut:
            raise ToolError("the changed files could not be listed")
        code, stat, cut = self.git(["diff", "--numstat", *options, *both])
        if code != 0 or cut:
            raise ToolError("the changed files could not be counted")
        counts: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
        parts = iter(stat.decode("utf-8", errors="replace").split("\0"))
        for entry in parts:
            if not entry:
                continue
            added, deleted, path = (entry.split("\t", 2) + ["", ""])[:3]
            if not path:  # a rename: the old and the new path follow
                next(parts, "")
                path = next(parts, "")
            counts[path] = (int(added) if added.isdigit() else None, int(deleted) if deleted.isdigit() else None)
        found: List[ChangedFile] = []
        parts = iter(raw.decode("utf-8", errors="replace").split("\0"))
        for entry in parts:
            if not entry.startswith(":"):
                continue
            status = entry.split(" ")[-1][:1]
            path, old = next(parts, ""), ""
            if status in ("R", "C"):
                old, path = path, next(parts, "")
            added_count, deleted_count = counts.get(path, (None, None))
            name = {"A": "added", "D": "removed", "R": "renamed", "C": "copied"}.get(status, "modified")
            found.append(ChangedFile(path, name, old, added_count, deleted_count))
        return tuple(found)

    def secret(self, path: str) -> bool:
        """Whether ``path`` may never be shown: by its name, or by the other name of a rename in this change."""
        return review_scope.is_secret_path(path) or path in self._hidden or path in self._renamed_secrets()

    def secret_file(self, item: ChangedFile) -> bool:
        return self.secret(item.path) or bool(item.old_path) and self.secret(item.old_path)

    def hide(self, paths: Iterable[Any]) -> None:
        """Never show ``paths`` either: called before anybody reads."""
        self._hidden = frozenset(map(str, paths))

    def _renamed_secrets(self) -> FrozenSet[str]:
        files = self.files()
        with self._lock:
            if self._secret_names is None:
                # Both ways: a file renamed to a secret name was the same secret under its old one.
                self._secret_names = frozenset(name for item in files if item.old_path and _secret(item)
                                               for name in (item.path, item.old_path))
            return self._secret_names

    def diff_lines(self, item: ChangedFile, context: int) -> List[str]:
        """The unified diff of one file, as lines."""
        key = (item.path, context)
        with self._lock:
            if key in self._diffs:
                self._diffs.move_to_end(key)
                return self._diffs[key]
        # .gitattributes of the pull request can call a text file binary, which would hide its change here.
        as_text = ["--text"] if item.added is None and self._is_text(item) else []
        code, data, cut = self.git([
            "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M", *as_text, f"-U{context}",
            self.commits[BEFORE], self.commits[AFTER], "--", *self._only(item),
        ], limit=MAX_DIFF_BYTES)
        if cut:
            raise ToolError(f"the diff of {item.path} is larger than {MAX_DIFF_BYTES} bytes; read parts of the file instead")
        if code != 0:
            raise ToolError(f"git could not diff {item.path}")
        lines = _lines(data.decode("utf-8", errors="replace"))
        size = _held(lines)
        with self._lock:
            if key not in self._diffs:
                self._diffs[key] = lines
                self._diff_chars += size
            while self._diff_chars > MAX_DIFF_CACHE_CHARS and len(self._diffs) > 1:
                _, old_lines = self._diffs.popitem(last=False)
                self._diff_chars -= _held(old_lines)
        return lines

    def _only(self, item: ChangedFile) -> List[str]:
        """The pathspecs of this file alone.

        A name also stands for everything below it: where a directory took a
        file's place, the diff of the file would bring along what is in there,
        a secret path included. A file moved into a directory of its own name
        ("tool" to "tool/main.py") is below one of its names itself, so there
        the others are named one by one.
        """
        names = [name for name in dict.fromkeys((item.path, item.old_path)) if name]
        only = [f":(literal){name}" for name in names]
        for name in names:
            below = f"{name}/"
            if not any(other.startswith(below) for other in names):
                only.append(f":(exclude,literal){below}")
                continue
            others = {path for file in self.files() for path in (file.path, file.old_path) if path.startswith(below)} - set(names)
            if len(others) > MAX_CHANGED_LISTED:
                raise ToolError(f"too many files changed below {name}; read {item.path} with read_file instead")
            only += [f":(exclude,literal){other}" for other in sorted(others)]
        return only

    def _is_text(self, item: ChangedFile) -> bool:
        for side, path in ((BEFORE, item.old_path or item.path), (AFTER, item.path)):
            code, data, _ = self.git(["cat-file", "blob", f"{self.commits[side]}:{path}"], limit=8000)
            if code == 0 and b"\0" in data:
                return False
        return True

    # ----------------------------------------------------------- repository
    def file_text(self, path: str, side: str = AFTER) -> str:
        """The text of ``path`` on ``side``. ToolError when it is secret, missing, binary or too large."""
        path = plain_path(str(path))
        if "\0" in path or any(part in ("", ".", "..") for part in path.split("/")):
            # Git resolves "src/../x" and "src//x" itself: one file, one spelling, and the secret check reads that one.
            raise ToolError("give a plain path from the repository root")
        if self.secret(path):
            raise ToolError(f"{path} is a secret path and is never read")
        spec = f"{self.commits[side]}:{path}"
        code, kind, _ = self.git(["cat-file", "-t", spec])
        if code != 0:
            raise ToolError(f"no file {path} {side} the change; paths start at the repository root")
        if kind.strip() != b"blob":
            raise ToolError(f"{path} is a directory; use list_files with {path}/**")
        code, data, cut = self.git(["cat-file", "blob", spec], limit=MAX_BLOB_BYTES)
        if cut:
            raise ToolError(f"{path} is larger than {MAX_BLOB_BYTES} bytes; use search")
        if code != 0:
            raise ToolError(f"{path} could not be read")
        if b"\0" in data[:8000]:
            raise ToolError(f"{path} is a binary file")
        return data.decode("utf-8", errors="replace")

    def has(self, path: str) -> bool:
        """Whether ``path`` is a file before or after the change, asked by name: a repository can be too large to list."""
        if not path or "\0" in path:
            return False
        return any(self.git(["cat-file", "-t", f"{commit}:{path}"])[1].strip() == b"blob" for commit in self.commits.values())

    def paths(self, side: str = AFTER) -> List[str]:
        """Every file on ``side`` but the secret ones."""
        with self._lock:
            if side in self._paths:
                return self._paths[side]
        code, data, cut = self.git(["ls-tree", "-r", "-z", "--name-only", self.commits[side]])
        if code != 0 or cut:
            # Part of the list would say that files that exist do not.
            raise ToolError("the repository could not be listed; use search")
        names = data.decode("utf-8", errors="replace").split("\0")
        found = [name for name in names if name and not self.secret(name)]
        with self._lock:
            self._paths[side] = found
        return found


class Coverage:
    """Which files' diffs were opened to the last line, and by whose reader."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shown: Dict[Tuple[str, str, int], List[Tuple[int, int]]] = {}
        self._full: Dict[str, set] = {}

    def add(self, who: str, item: ChangedFile, context: int, start: int, end: int, total: int) -> None:
        """Lines ``start``..``end`` of the ``total`` of this file's diff were shown to ``who``."""
        with self._lock:
            spans = self._shown.setdefault((who, item.path, context), [])
            spans.append((start, end))
            reached = 0
            for first, last in sorted(spans):
                if first > reached + 1:
                    break
                reached = max(reached, last)
            if reached >= total:
                # The old name too: GitHub may list a rename as a removed and an added file.
                self._full.setdefault(who, set()).update(name for name in (item.path, item.old_path) if name)

    def forget(self, who: str) -> None:
        """``who`` starts over: what an earlier conversation opened, the next one has not seen."""
        with self._lock:
            self._full.pop(who, None)
            for key in [key for key in self._shown if key[0] == who]:
                del self._shown[key]

    def read_by(self, who: str) -> FrozenSet[str]:
        with self._lock:
            return frozenset(self._full.get(who, ()))

    def read(self) -> FrozenSet[str]:
        """The files at least one reader opened in full."""
        with self._lock:
            return frozenset(path for paths in self._full.values() for path in paths)


class Reader:
    """One conversation's tools over a change.

    ``outside`` maps each changed file the review leaves out to why, in words:
    it is marked in the list and left out of a diff that names no path.
    """

    definitions = DEFINITIONS

    def __init__(
        self, change: Change, who: str = "reader", *, coverage: Optional[Coverage] = None,
        outside: Optional[Mapping[str, str]] = None, max_diff_chars: int = 180000, max_read_chars: int = MAX_READ_CHARS,
    ) -> None:
        self.change = change
        self.who = who
        self.coverage = coverage or Coverage()
        self.outside = dict(outside or {})
        self.max_diff_chars = max_diff_chars
        self.max_read_chars = max_read_chars
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """A new conversation: another model, that has seen nothing of what the one before it opened."""
        with self._lock:  # a call of the one before may still be at work: what it shows must not count for this one
            self.diff_left = self.max_diff_chars
            self.read_left = self.max_read_chars
            self.opened = 0  # calls that showed a changed file
            self._shown: List[Tuple[Any, ...]] = []  # what the call at hand showed, for the coverage
            self.coverage.forget(self.who)

    def call(self, name: Any, args: Any) -> Tuple[str, bool]:
        """``(result text, is_error)`` for one tool call; never raises for what the model sent."""
        tools = {"changed_files": self.changed_files, "diff": self.diff, "read_file": self.read_file,
                 "search": self.search, "list_files": self.list_files}
        if name not in tools:
            return f"there is no tool {str(name)[:60]!r}", True
        args = args if isinstance(args, dict) else {}
        with self._lock:
            self._shown = []
            try:
                if name == "diff":
                    text = self.diff(args)
                    self._count_shown()
                    return text, False
                if self.read_left <= 0:
                    return "the reading budget of this conversation is used up: answer with what you have read", True
                text = tools[name](args)
            except ToolError as exc:
                return str(exc)[:500], True
            except (OSError, re.error) as exc:
                return f"the call failed: {type(exc).__name__}", True
            if len(text) > self.read_left:
                text = text[: self.read_left] + "\n[cut: the reading budget of this conversation is used up]"
            else:
                self._count_shown()
            self.read_left -= len(text)
            return text, False

    def _count_shown(self) -> None:
        """Only now: a call that failed half way, or an answer that was cut, showed nobody what it had put together."""
        for shown in self._shown:
            self.coverage.add(self.who, *shown)

    # ---------------------------------------------------------- the change
    def changed_files(self, args: Dict[str, Any]) -> str:
        wanted = _glob(args["glob"]) if args.get("glob") else None
        out: List[str] = []
        total = secret = used = 0
        for item in self.change.files():
            if wanted is not None and not wanted.fullmatch(item.path):
                continue
            if self.change.secret_file(item):
                secret += 1
                continue
            total += 1
            name = f"{item.old_path} -> {item.path}" if item.old_path else item.path
            size = "binary" if item.added is None else f"+{item.added} -{item.deleted}"
            line = f"{item.status} {name} {size}"
            if item.path in self.outside:
                line += f" [outside this review: {self.outside[item.path]}]"
            if len(out) < MAX_CHANGED_LISTED and used + len(line) < MAX_RESULT_CHARS:
                out.append(line)
                used += len(line) + 1
        if total > len(out):
            out.append(f"[{total} files, {len(out)} shown; narrow it with a glob]")
        if secret:
            out.append(f"[{secret} changed file(s) with a secret path are not shown]")
        if not out:
            return "no changed file matches"
        out.append(f"[you may open {self.max_diff_chars} characters of diff in this conversation, about "
                   f"{self.max_diff_chars // CHARS_PER_LINE} lines; {max(self.diff_left, 0)} characters are left]")
        return "\n".join(out)

    def diff(self, args: Dict[str, Any]) -> str:
        context = min(max(_whole(args.get("context_lines"), DEFAULT_CONTEXT_LINES), 0), MAX_CONTEXT_LINES)
        if self.diff_left <= 0:
            raise ToolError(f"you have opened {self.max_diff_chars} characters of diff, the most one conversation may; "
                            "go on with what you have read")
        chosen = self._chosen(args.get("paths"))
        start = max(1, _whole(args.get("start_line"), 1))
        if start > 1 and len(chosen) != 1:
            raise ToolError("start_line goes with exactly one path")
        room = min(MAX_DIFF_RESULT_CHARS, self.diff_left)
        out: List[str] = []
        left: List[str] = []
        for index, item in enumerate(chosen):
            lines = self.change.diff_lines(item, context)
            shown = [_clip(line, MAX_DIFF_LINE_CHARS) for line in lines]
            size = sum(len(line) + 1 for line in shown)
            if out and size > room:
                left = [entry.path for entry in chosen[index:]]
                break
            if not lines:
                out.append(f"{item.path}: {item.status}, no change in its content")
                self._shown.append((item, context, 1, 0, 0))
                continue
            if start > len(lines):
                raise ToolError(f"the diff of {item.path} has {len(lines)} lines")
            last = start - 1
            for number in range(start, len(lines) + 1):
                cost = len(shown[number - 1]) + 1
                if cost > room and last >= start:
                    break
                out.append(shown[number - 1])
                room -= cost
                last = number
            # A line that was cut was not read: the spans around it count, and leave a gap.
            first = start
            for number in range(start, last + 1):
                if len(lines[number - 1]) > MAX_DIFF_LINE_CHARS:
                    if number > first:
                        self._shown.append((item, context, first, number - 1, len(lines)))
                    first = number + 1
            if last >= first:
                self._shown.append((item, context, first, last, len(lines)))
            if last < len(lines):
                same = f", context_lines {context}" if context != DEFAULT_CONTEXT_LINES else ""  # the lines are counted with it
                out.append(f"[lines {start}-{last} of the {len(lines)} of this diff; go on with paths [\"{item.path}\"]{same} "
                           f"and start_line {last + 1}]")
        if left:
            names = ", ".join(left[:50]) + (f" and {len(left) - 50} more" if len(left) > 50 else "")
            out.append(f"[not shown yet, call diff again: {names}]")
        text = "\n".join(out)
        self.diff_left -= len(text)
        self.opened += 1
        return text

    def _chosen(self, paths: Any) -> List[ChangedFile]:
        files = self.change.files()
        if paths is None or paths == []:
            chosen = [item for item in files if item.path not in self.outside and not self.change.secret_file(item)]
            if not chosen:
                raise ToolError("no changed file is in this review")
            return chosen
        if isinstance(paths, str):
            paths = [paths]
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths) or len(paths) > MAX_DIFF_PATHS:
            raise ToolError(f"paths is a list of at most {MAX_DIFF_PATHS} paths")
        found: Dict[str, ChangedFile] = {}
        for path in paths:
            name = plain_path(path)
            matched = [item for item in files if name in (item.path, item.old_path)]
            if not matched and is_glob(name):
                wanted = _glob(name)
                matched = [item for item in files if wanted.fullmatch(item.path) and not self.change.secret_file(item)]
            if not matched:
                raise ToolError(f"{name[:200]} is not a changed file; changed_files lists them")
            if any(self.change.secret_file(item) for item in matched):
                raise ToolError(f"{name[:200]} is a secret path and is never shown")
            found.update((item.path, item) for item in matched)
        return list(found.values())

    # ------------------------------------------------------ the repository
    def read_file(self, args: Dict[str, Any]) -> str:
        path, side = args.get("path"), _side(args)
        if not isinstance(path, str):
            raise ToolError("read_file needs a path")
        path = plain_path(path)
        lines = _lines(self.change.file_text(path, side))
        start = max(1, _whole(args.get("start_line"), 1))
        end = min(len(lines), _whole(args.get("end_line"), len(lines)), start + MAX_READ_LINES - 1)
        if not lines:
            raise ToolError(f"{path} is empty")
        if start > len(lines):
            raise ToolError(f"{path} has {len(lines)} lines")

        def head(last: int) -> str:
            return f"{path} ({side} the change), lines {start}-{last} of {len(lines)}"

        out: List[str] = []
        used = len(head(end)) + 1
        last = start - 1
        for number in range(start, end + 1):
            line = f"{number}\t{_clip(lines[number - 1])}"
            if used + len(line) > min(MAX_RESULT_CHARS, self.read_left) and out:
                break
            out.append(line)
            used += len(line) + 1
            last = number
        if not out:
            raise ToolError(f"lines {start}-{end} of {path} are no range")
        self._note_change_read(path, side, start, last, lines)
        return "\n".join([head(last), *out])

    def _note_change_read(self, path: str, side: str, start: int, last: int, lines: List[str]) -> None:
        """Reading a changed file opens the change; an added (or removed) one read to the end is its whole diff."""
        item = next((item for item in self.change.files() if path in (item.path, item.old_path)), None)
        if item is None:
            return
        self.opened += 1
        whole = {"added": AFTER, "removed": BEFORE}.get(item.status) == side
        if whole and not any(len(line) > MAX_LINE_CHARS for line in lines[start - 1:last]):
            self._shown.append((item, -1, start, last, len(lines)))

    def search(self, args: Dict[str, Any]) -> str:
        pattern, side = args.get("pattern"), _side(args)
        if not isinstance(pattern, str) or not pattern.strip() or "\n" in pattern or "\0" in pattern:
            raise ToolError("search needs a one-line pattern")
        if len(pattern) > MAX_PATTERN_CHARS:
            raise ToolError(f"the pattern is longer than {MAX_PATTERN_CHARS} characters")
        regex = args.get("regex") is True
        if regex:
            pattern = re.sub(r"\\[wWdDsSb]", lambda match: _ERE_CLASSES[match.group(0)], pattern)
        command = ["grep", "-z", "-n", "-I", "--no-color", "--full-name", "-E" if regex else "-F"]
        if args.get("ignore_case") is True:
            command.append("-i")
        command += ["-e", pattern, self.change.commits[side]]
        wanted = _glob(args["glob"]) if args.get("glob") else None
        if wanted is not None:
            # Few enough files: git searches only those, so matches elsewhere cannot use up what is read.
            named = [path for path in self.change.paths(side) if wanted.fullmatch(path)]
            if not named:
                return NO_MATCHES
            if len(named) <= MAX_FILES:
                command += ["--", *(f":(literal){path}" for path in named)]
        code, data, cut = self.change.git(command)
        if code == 1 and not data:
            return NO_MATCHES
        if code not in (0, 1):
            raise ToolError("git could not search for that pattern (POSIX extended regex, balanced parentheses)")
        out: List[str] = []
        shown: Dict[str, bool] = {}
        total = used = 0
        for raw in data.decode("utf-8", errors="replace").split("\n"):
            # With -z and -n git ends the path AND the line number with a NUL: "<commit>:<path>\0<line>\0<text>".
            parts = raw.split("\0", 2)
            commit, _, path = parts[0].partition(":")
            if len(parts) != 3 or commit != self.change.commits[side]:
                continue  # a path that holds a line feed: its end alone would pass for a path of its own
            if path not in shown:  # once for each file, not for each of its lines
                shown[path] = not self.change.secret(path) and (wanted is None or wanted.fullmatch(path))
            if not shown[path]:
                continue
            total += 1
            line = f"{path}:{parts[1]}: {_clip(parts[2].strip())}"
            if len(out) < MAX_MATCHES and used + len(line) < MAX_RESULT_CHARS:
                out.append(line)
                used += len(line) + 1
        if not out and cut:
            # What was read ends before any match that counts: "no matches" would be a guess.
            raise ToolError("too many matches elsewhere to see any under that glob; search for something more specific")
        if not out:
            return NO_MATCHES
        if total > len(out) or cut:
            out.append(f"[{'more than ' if cut else ''}{total} matches, {len(out)} shown; narrow the pattern or the glob]")
        return "\n".join(out)

    def list_files(self, args: Dict[str, Any]) -> str:
        wanted = _glob(args.get("glob"))
        found = [path for path in self.change.paths(_side(args)) if wanted.fullmatch(path)]
        if not found:
            return "no files match"
        shown = found[:MAX_FILES]
        if len(found) > len(shown):
            shown = shown + [f"[{len(found)} files, {len(shown)} shown]"]
        return "\n".join(shown)


def _held(lines: List[str]) -> int:
    """About what these lines take in memory: a file of very short lines is mostly overhead."""
    return sum(map(len, lines)) + LINE_OVERHEAD * len(lines)


def _secret(item: ChangedFile) -> bool:
    return review_scope.is_secret_path(item.path) or review_scope.is_secret_path(item.old_path)


def _side(args: Dict[str, Any]) -> str:
    side = args.get("side") or AFTER
    if side not in SIDES:
        raise ToolError('side is "after" or "before"')
    return side


class Glob:
    """A path glob with the meaning of ``review_scope.glob_regex``, for patterns a model sends.

    That one is a regular expression, which tries every way to divide a path
    between the wildcards and the choices. Here the model picks the pattern and
    the pull request the paths, so a path is read once, with every place in the
    pattern it can be at: the time is the path's length times the pattern's.
    Choices are written out first, as a shell does.
    """

    def __init__(self, pattern: str) -> None:
        text = pattern.strip()
        rooted = text.startswith("/") or "/" in text.lstrip("/")
        text = text.lstrip("/")
        choices, at = [""], 0
        while at < len(text):
            # A character class is copied whole: a brace in it is one of its characters.
            close = text.find({"[": "]", "{": "}"}.get(text[at], "\0"), at + 1)
            end = close if close > 0 else at
            parts = text[at + 1:close].split(",") if close > 0 and text[at] == "{" else [text[at:end + 1]]
            choices = [choice + part for choice in choices for part in parts]
            if len(choices) > MAX_GLOB_CHOICES:
                raise ToolError(f"that glob stands for more than {MAX_GLOB_CHOICES} patterns; ask for fewer at a time")
            at = end + 1
        self._patterns = [([] if rooted else [(_DIRS, None)]) + _glob_tokens(choice) for choice in dict.fromkeys(choices)]

    def fullmatch(self, path: str) -> bool:
        return any(_glob_matches(tokens, path) for tokens in self._patterns)


_ONE, _STAR, _ALL, _DIRS, _TAIL = "one", "star", "all", "dirs", "tail"


def _glob_tokens(text: str) -> List[Tuple[str, Any]]:
    """``(kind, test for one character)`` for each part of a glob without choices."""
    out: List[Tuple[str, Any]] = []
    at = 0
    while at < len(text):
        char = text[at]
        close = text.find("]", at + 1) if char == "[" else -1
        if text.startswith("**/", at):
            out.append((_DIRS, None))  # "" or "any/thing/"
            at += 3
        elif text.startswith("/**", at) and at + 3 == len(text):
            out.append((_TAIL, None))  # "" or "/anything"
            at += 3
        elif text.startswith("**", at):
            out.append((_ALL, None))
            at += 2
        elif char == "*":
            out.append((_STAR, None))
            at += 1
        elif char == "?":
            out.append((_ONE, lambda one: one != "/"))
            at += 1
        elif close > 0:
            body = text[at + 1:close]
            body = ("^" + body[1:] if body.startswith("!") else body).replace("\\", "\\\\")
            out.append((_ONE, re.compile(f"[{body}]", re.IGNORECASE | re.DOTALL).fullmatch))
            at = close + 1
        else:
            # As glob_regex compares: str.lower and casefold know other pairs of letters.
            out.append((_ONE, re.compile(re.escape(char), re.IGNORECASE).fullmatch))
            at += 1
    return out


def _glob_matches(tokens: Sequence[Tuple[str, Any]], path: str) -> bool:
    end = len(tokens)

    def reach(places: Iterable[Tuple[int, bool]]) -> set:
        """``places`` and those behind parts that may stand for nothing. The flag: inside a part that spans directories."""
        found = set()
        for at, inside in places:
            found.add((at, inside))
            while at < end and tokens[at][0] != _ONE and not (inside and tokens[at][0] == _DIRS):
                at, inside = at + 1, False
                found.add((at, inside))
        return found

    places = reach([(0, False)])
    for char in path:
        after = set()
        for at, inside in places:
            kind, test = tokens[at] if at < end else ("", None)
            if kind == _ONE:
                if test(char):
                    after.add((at + 1, False))
            elif kind == _ALL or (kind == _STAR and char != "/"):
                after.add((at, False))
            elif kind == _DIRS:
                after.add((at, True))
                if char == "/":
                    after.add((at + 1, False))
            elif kind == _TAIL and (inside or char == "/"):
                after.add((at, True))
        places = reach(after)
        if not places:
            return False
    return (end, False) in places


def _glob(value: Any) -> Glob:
    if not isinstance(value, str) or not value.strip():
        raise ToolError("the glob must be text, e.g. src/**/*.cs")
    if len(value) > MAX_PATTERN_CHARS or sum(value.count(char) for char in "*?") > MAX_GLOB_WILDCARDS:
        raise ToolError("that glob is too long or has too many wildcards")
    return Glob(value)


def _whole(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return int(value)
    except (ValueError, OverflowError):
        return default


def is_glob(path: str) -> bool:
    return any(char in path for char in "*?[{")


def matching(glob: str, files: Iterable[str]) -> List[str]:
    """The ``files`` a glob stands for. ToolError for one that is none or stands for too much."""
    try:
        wanted = _glob(glob)
    except re.error:
        raise ToolError("that is no glob") from None
    return [path for path in files if wanted.fullmatch(path)]


def differing(change: Change, listed: Iterable[Mapping[str, Any]]) -> FrozenSet[str]:
    """The files of GitHub's list that are not the same change in the clone, by name and counted lines.

    The list is read after the pull request's base commit was: when the base
    moved in between, it describes another diff than the one the models open,
    and what they opened says nothing about it.
    """
    try:
        here = {item.path: (item.added or 0, item.deleted or 0) for item in change.files()}
    except ToolError:
        here = {}
    return frozenset(
        str(item.get("filename")) for item in listed
        if here.get(str(item.get("filename"))) != (item.get("additions") or 0, item.get("deletions") or 0))


def unread(files: Iterable[str], coverage: Coverage) -> List[str]:
    """The ``files`` no reader opened in full, in order."""
    seen = coverage.read()
    return [path for path in files if path not in seen]
