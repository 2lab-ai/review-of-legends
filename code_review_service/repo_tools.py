"""Read-only repository tools for a model: read a file, search the code, list files.

``llm_runner --repo-dir`` offers these to the model that checks findings
(finding_check.py). Everything is read from one commit's git objects, never
from the working tree: no path can leave the repository, a symlink is only its
target text, and nothing in the checkout is executed. Secret paths
(review_scope.is_secret_path) are refused, as they are in every prompt.

The model picks the arguments and the repository is attacker-influenced, so
every call is bounded: time, bytes read from git, lines and characters
returned, and the characters all calls of one conversation may return.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import review_scope

MAX_READ_LINES = 400
MAX_LINE_CHARS = 400
MAX_RESULT_CHARS = 30000
MAX_MATCHES = 80
MAX_FILES = 200
MAX_PATTERN_CHARS = 300
# A glob becomes a Python regex: many wildcards in one could backtrack for minutes.
MAX_GLOB_WILDCARDS = 12
MAX_BLOB_BYTES = 4 * 1024 * 1024
MAX_GIT_BYTES = 16 * 1024 * 1024
GIT_TIMEOUT_SECONDS = 30
# What one conversation may read in all: past it every call says so, and the model answers.
MAX_TOTAL_CHARS = 500000
NO_MATCHES = "no matches"

_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# git grep's extended regex has none of these; \b has no portable form and is dropped (it only widens a search).
_ERE_CLASSES = {"\\w": "[[:alnum:]_]", "\\W": "[^[:alnum:]_]", "\\d": "[0-9]", "\\D": "[^0-9]",
                "\\s": "[[:space:]]", "\\S": "[^[:space:]]", "\\b": ""}

DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "read_file",
        "description": (
            f"Read a file of the repository at the reviewed commit, with line numbers. At most {MAX_READ_LINES} "
            "lines per call: give start_line to read on."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "path from the repository root"},
                "start_line": {"type": "integer", "description": "first line, 1 by default"},
                "end_line": {"type": "integer", "description": "last line"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search",
        "description": (
            "Search every text file of the repository at the reviewed commit; returns path:line: text. The pattern "
            "is plain text unless regex is true (POSIX extended)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "glob": {"type": "string", "description": "only paths matching this glob, e.g. src/**/*.cs or *.sql"},
                "regex": {"type": "boolean"},
                "ignore_case": {"type": "boolean"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "list_files",
        "description": f"List the repository's files matching a glob (at most {MAX_FILES}).",
        "input_schema": {
            "type": "object",
            "properties": {"glob": {"type": "string", "description": "e.g. src/**/*Test*.cs, *.sql or config/**"}},
            "required": ["glob"],
        },
    },
]


class ToolError(ValueError):
    """The call cannot be answered; the text goes back to the model."""


def _git_env() -> Dict[str, str]:
    env = dict(os.environ)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    return env


def _clip(line: str) -> str:
    return line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS] + " …[line cut]"


class RepoTools:
    """The tools over ``commit`` of the clone at ``repo_dir``."""

    definitions = DEFINITIONS

    def __init__(self, repo_dir: Any, commit: str, max_total_chars: int = MAX_TOTAL_CHARS) -> None:
        if not _COMMIT.fullmatch(str(commit)):
            raise ValueError("commit must be a full object id")
        self.repo_dir = Path(repo_dir)
        self.commit = str(commit)
        self.max_total_chars = max_total_chars
        self._paths: Optional[List[str]] = None
        self.reset()

    def reset(self) -> None:
        """A new conversation: its own count of calls and its own reading budget."""
        self.calls = 0
        self.reads = 0  # calls that showed code: a listing, an empty search or a refused call is none
        self.chars_left = self.max_total_chars

    # ------------------------------------------------------------------ git
    def _git(self, args: List[str], limit: int = MAX_GIT_BYTES) -> Tuple[int, bytes, bool]:
        """``(exit code, stdout, cut)``: at most ``limit`` bytes are read, then git is killed."""
        proc = subprocess.Popen(
            ["git", "--no-replace-objects", "-C", str(self.repo_dir), *args],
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
            raise ToolError(f"that took longer than {GIT_TIMEOUT_SECONDS}s; narrow it with a glob")
        return (0 if cut else code), data[:limit], cut

    def file_text(self, path: str) -> str:
        """The text of ``path`` at the commit. ToolError when it is secret, missing, binary or too large."""
        path = str(path).strip().removeprefix("./")
        if not path or "\0" in path:
            raise ToolError("give a path from the repository root")
        if review_scope.is_secret_path(path):
            raise ToolError(f"{path} is a secret path and is never read")
        spec = f"{self.commit}:{path}"
        code, kind, _ = self._git(["cat-file", "-t", spec])
        if code != 0:
            raise ToolError(f"no file {path} at this commit; paths start at the repository root")
        if kind.strip() != b"blob":
            raise ToolError(f"{path} is a directory; use list_files with {path}/**")
        code, data, cut = self._git(["cat-file", "blob", spec], limit=MAX_BLOB_BYTES)
        if cut:
            raise ToolError(f"{path} is larger than {MAX_BLOB_BYTES} bytes; use search")
        if code != 0:
            raise ToolError(f"{path} could not be read")
        if b"\0" in data[:8000]:
            raise ToolError(f"{path} is a binary file")
        return data.decode("utf-8", errors="replace")

    def paths(self) -> List[str]:
        """Every file at the commit but the secret ones."""
        if self._paths is None:
            code, data, cut = self._git(["ls-tree", "-r", "-z", "--name-only", self.commit])
            if code != 0 or cut:
                # Part of the list would say that files that exist do not.
                raise ToolError("the repository could not be listed; use search")
            names = data.decode("utf-8", errors="replace").split("\0")
            self._paths = [name for name in names if name and not review_scope.is_secret_path(name)]
        return self._paths

    # ---------------------------------------------------------------- tools
    def read_file(self, args: Dict[str, Any]) -> str:
        path = args.get("path")
        if not isinstance(path, str):
            raise ToolError("read_file needs a path")
        lines = self.file_text(path).splitlines()
        start = max(1, _whole(args.get("start_line"), 1))
        end = min(len(lines), _whole(args.get("end_line"), len(lines)), start + MAX_READ_LINES - 1)
        if not lines:
            raise ToolError(f"{path} is empty")
        if start > len(lines):
            raise ToolError(f"{path} has {len(lines)} lines")
        out: List[str] = []
        used = 0
        last = start - 1
        for number in range(start, end + 1):
            line = f"{number}\t{_clip(lines[number - 1])}"
            if used + len(line) > MAX_RESULT_CHARS and out:
                break
            out.append(line)
            used += len(line) + 1
            last = number
        if not out:
            raise ToolError(f"lines {start}-{end} of {path} are no range")
        return "\n".join([f"{path}, lines {start}-{last} of {len(lines)}", *out])

    def search(self, args: Dict[str, Any]) -> str:
        pattern = args.get("pattern")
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
        command += ["-e", pattern, self.commit]
        wanted = _glob(args["glob"]) if args.get("glob") else None
        if wanted is not None:
            # Few enough files: git searches only those, so matches elsewhere cannot use up what is read.
            named = [path for path in self.paths() if wanted.fullmatch(path)]
            if not named:
                return NO_MATCHES
            if len(named) <= MAX_FILES:
                command += ["--", *(f":(literal){path}" for path in named)]
        code, data, cut = self._git(command)
        if code == 1 and not data:
            return NO_MATCHES
        if code not in (0, 1):
            raise ToolError("git could not search for that pattern (POSIX extended regex, balanced parentheses)")
        out: List[str] = []
        total = 0
        for raw in data.decode("utf-8", errors="replace").split("\n"):
            # With -z and -n git ends the path AND the line number with a NUL: "<commit>:<path>\0<line>\0<text>".
            parts = raw.split("\0", 2)
            if len(parts) != 3:
                continue
            path = parts[0].split(":", 1)[-1]
            if review_scope.is_secret_path(path) or (wanted is not None and not wanted.fullmatch(path)):
                continue
            total += 1
            if len(out) < MAX_MATCHES:
                out.append(f"{path}:{parts[1]}: {_clip(parts[2].strip())}")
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
        found = [path for path in self.paths() if wanted.fullmatch(path)]
        if not found:
            return "no files match"
        shown = found[:MAX_FILES]
        if len(found) > len(shown):
            shown = shown + [f"[{len(found)} files, {len(shown)} shown]"]
        return "\n".join(shown)

    def call(self, name: Any, args: Any) -> Tuple[str, bool]:
        """``(result text, is_error)`` for one tool call; never raises for what the model sent."""
        self.calls += 1
        tools = {"read_file": self.read_file, "search": self.search, "list_files": self.list_files}
        if name not in tools:
            return f"there is no tool {str(name)[:60]!r}", True
        if self.chars_left <= 0:
            return "the reading budget of this conversation is used up: answer now with what you have read", True
        try:
            text = tools[name](args if isinstance(args, dict) else {})
        except ToolError as exc:
            return str(exc)[:500], True
        except (OSError, re.error) as exc:
            return f"the call failed: {type(exc).__name__}", True
        room = min(MAX_RESULT_CHARS + 1000, self.chars_left)
        if len(text) > room:
            text = text[:room] + "\n[cut]"
        self.chars_left -= len(text)
        if name != "list_files" and text != NO_MATCHES:
            self.reads += 1
        return text, False


def _glob(value: Any) -> "re.Pattern[str]":
    if not isinstance(value, str) or not value.strip():
        raise ToolError("the glob must be text, e.g. src/**/*.cs")
    if len(value) > MAX_PATTERN_CHARS or sum(value.count(char) for char in "*?") > MAX_GLOB_WILDCARDS:
        raise ToolError("that glob is too long or has too many wildcards")
    return review_scope.glob_regex(value)


def _whole(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return int(value)
    except (ValueError, OverflowError):
        return default
