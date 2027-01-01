"""Which changed files of a pull request the reviewer agents read: the review scope.

Generated files, documentation and vendored dependencies are left out of the
diff by default; an operator brings a category back per repository
(``exclude_categories``) or one path at a time (``include``). Secret paths —
credential files such as ``.env`` or ``id_rsa`` — are left out of every prompt
the service builds (the diff, and the repository rules), and no setting brings
them back. A runner that reads the checkout itself (the Codex rollback runner)
is outside that guarantee. ``files_not_read`` then names every file the
agents did not read in full and why, so a review never looks complete when it
was not.

The setting lives in this service's config. A repository may add two keys of
its own in ``.github/rol.config`` (REPO_CONFIG_PATH): ``generated`` (globs of
its generated code, left out like the generated category) and
``exclude_comments`` (the agents are asked not to review comment text; the
diff keeps every line, since a comment can be code). The service reads that file at the pull request's base commit,
never at its head, so a pull request cannot widen or narrow its own review;
neither key can bring back a file the config leaves out. A file a pattern
leaves out is still listed by name on the review, so moving code into a
``*.min.js`` or a ``docs/*.md`` does not hide it from the people reading it.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

import dataclasses
import json
import posixpath
import re
from typing import Any, Callable, Iterable

# Why a file is not in the diff the agents read. The first five are review
# scope decisions; the next three are what the diff itself could not carry;
# the last is a file GitHub sent no patch for whose patch in the pull
# request's diff could not be verified against the reviewed commits.
SECRET = "secret"
CONFIGURED = "configured"
GENERATED = "generated"
DOCUMENTATION = "documentation"
VENDORED = "vendored"
NOT_OPENED = "not-opened"
NO_PATCH = "no-patch"
BINARY = "binary"
CUT_PATCH = "cut-patch"
UNVERIFIED = "unverified"

CATEGORIES = (GENERATED, DOCUMENTATION, VENDORED)
DEFAULT_EXCLUDE_CATEGORIES = CATEGORIES
# Reasons that make a review partial: a file it chose to review, it did not read.
PARTIAL_REASONS = frozenset({NOT_OPENED})

REASON_TEXT = {
    SECRET: "secret path, left out of every prompt",
    CONFIGURED: "excluded by review_scope.exclude",
    GENERATED: "generated file",
    DOCUMENTATION: "documentation",
    VENDORED: "vendored dependency",
    NOT_OPENED: "nobody opened its whole diff",
    NO_PATCH: "GitHub sent no patch (the diff is too large)",
    BINARY: "no text diff (binary file)",
    CUT_PATCH: "GitHub's patch is shorter than the change (cut by GitHub)",
    UNVERIFIED: "GitHub sent no patch, and the pull request's diff for it could not be verified against the reviewed commits",
}

SECRET_PATTERNS = (
    "**/.ssh/**",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    ".netrc",
    "_netrc",
    ".npmrc",
    ".pypirc",
    ".dockercfg",
    "**/.docker/config.json",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
)
# .env and .env.<anything> are secret, except the templates projects commit on purpose.
ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist"})

GENERATED_PATTERNS = (
    # Dependency lock files: written by the package manager.
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "Cargo.lock",
    "poetry.lock",
    "Pipfile.lock",
    "uv.lock",
    "pdm.lock",
    "composer.lock",
    "Gemfile.lock",
    "go.sum",
    "Package.resolved",
    "Podfile.lock",
    "pubspec.lock",
    "mix.lock",
    "flake.lock",
    "gradle.lockfile",
    "packages.lock.json",
    ".terraform.lock.hcl",
    # Minified bundles and source maps.
    "*.min.js",
    "*.min.mjs",
    "*.min.css",
    "*.js.map",
    "*.mjs.map",
    "*.css.map",
    # Code generators' conventional names.
    "*.pb.go",
    "*.pb.cc",
    "*.pb.h",
    "*.pb.swift",
    "*_pb2.py",
    "*_pb2.pyi",
    "*_pb2_grpc.py",
    "*.gen.go",
    "*_generated.go",
    "zz_generated*.go",
    "*.generated.*",
    "*.g.dart",
    "*.freezed.dart",
    "*.designer.cs",
    # Test snapshots and committed build output.
    "**/__snapshots__/**",
    "*.snap",
    "**/dist/**",
    "**/.next/**",
    "**/.nuxt/**",
    "**/.svelte-kit/**",
)
DOCUMENTATION_PATTERNS = (
    "*.{md,mdx,markdown,rst,adoc,asciidoc,rdoc,textile}",
    "**/{docs,doc}/**/*.txt",
    # Project notices, with no extension or .txt (a bare HISTORY* would take history.py).
    "{LICENSE,LICENCE,COPYING,NOTICE,AUTHORS,CONTRIBUTORS,CHANGELOG,CHANGES,HISTORY}",
    "{LICENSE,LICENCE,COPYING,NOTICE,AUTHORS,CONTRIBUTORS,CHANGELOG,CHANGES,HISTORY}.txt",
)
# Markdown, but no documentation: a repository's instructions to its own reviews (repo_memory.py, made_reviewers.py).
INSTRUCTION_PATTERNS = (".rol/orchestrator.md", ".rol/memory/*.md", ".rol/reviewers/*.md")
VENDORED_PATTERNS = (
    "**/vendor/**",
    "**/node_modules/**",
    "**/bower_components/**",
    "**/.yarn/{cache,releases,unplugged,sdks}/**",
    ".pnp.cjs",
    ".pnp.loader.mjs",
    "**/Pods/**",
    "**/Carthage/**",
)

# The notices generators write in a comment at the top of a file: Go's
# "Code generated ... DO NOT EDIT.", "@generated" (Meta, Buck, others) and
# .NET's "<auto-generated />" (Entity Framework migrations, NSwag clients), which
# Visual Studio writes after a byte order mark. Only a
# comment line counts, not code that mentions the words, and only its first
# GENERATED_HEADER_CHARS characters are read: a PR-supplied line can be megabytes
# long, and the bounded gap keeps the match linear.
GENERATED_HEADER = re.compile(
    r"[\ufeff\s]*(?://|#|/\*|\*|--|<!--|;|%)\s*(?:Code generated\b[^\n]{0,200}?\bDO NOT EDIT\b|@generated\b|<auto-generated\b)"
)
GENERATED_HEADER_LINES = 5
GENERATED_HEADER_CHARS = 300
_HUNK = re.compile(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_LINE = re.compile(r"^[^\n]*", re.MULTILINE)

# The repository's own scope file, read at the pull request's base commit.
REPO_CONFIG_PATH = ".github/rol.config"
REPO_CONFIG_MAX_BYTES = 65536
REPO_CONFIG_KEYS = ("exclude_comments", "generated")
MAX_GENERATED_GLOBS = 200


def glob_regex(pattern: str) -> "re.Pattern[str]":
    """A compiled, case-insensitive regex for one path glob.

    ``**`` spans directories, ``*`` and ``?`` stay inside one, ``{a,b}`` is a
    choice and ``[...]`` a character class. A pattern without a ``/`` matches
    the file name at any depth, like a .gitignore line; a leading ``/``
    anchors it at the repository root.
    """
    text = pattern.strip()
    anchored = text.startswith("/")
    text = text.lstrip("/")
    prefix = "" if anchored or "/" in text else "(?:.*/)?"
    # DOTALL: a Git path may hold a line feed, and a secret pattern must still match it.
    return re.compile(prefix + _translate(text), re.IGNORECASE | re.DOTALL)


def _translate(text: str) -> str:
    """The regex for a glob body; each ``{a,b}`` choice is a glob in its own right."""
    out = []
    i = 0
    while i < len(text):
        char = text[i]
        if text.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif text.startswith("/**", i) and i + 3 == len(text):
            out.append("(?:/.*)?")
            i += 3
        elif text.startswith("**", i):
            out.append(".*")
            i += 2
        elif char == "*":
            out.append("[^/]*")
            i += 1
        elif char == "?":
            out.append("[^/]")
            i += 1
        elif char == "{":
            end = text.find("}", i)
            if end < 0:
                out.append(re.escape(char))
                i += 1
                continue
            choices = text[i + 1:end].split(",")
            out.append("(?:" + "|".join(_translate(choice) for choice in choices) + ")")
            i = end + 1
        elif char == "[":
            end = text.find("]", i + 1)
            if end < 0:
                out.append(re.escape(char))
                i += 1
                continue
            body = text[i + 1:end]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = end + 1
        else:
            out.append(re.escape(char))
            i += 1
    return "".join(out)


def _compile(patterns: Iterable[str]) -> tuple:
    return tuple(glob_regex(pattern) for pattern in patterns)


_SECRET = _compile(SECRET_PATTERNS)
_CATEGORY_PATTERNS = {
    GENERATED: _compile(GENERATED_PATTERNS),
    DOCUMENTATION: _compile(DOCUMENTATION_PATTERNS),
    VENDORED: _compile(VENDORED_PATTERNS),
}
_INSTRUCTIONS = _compile(INSTRUCTION_PATTERNS)
_TELLS_REVIEWS = _compile((*INSTRUCTION_PATTERNS, "rules/**/*.md", REPO_CONFIG_PATH))


def _matches(path: str, patterns: Iterable["re.Pattern[str]"]) -> bool:
    return any(pattern.fullmatch(path) for pattern in patterns)


def is_secret_path(path: str) -> bool:
    """Whether ``path`` names a credential file that must never reach a model (by name only)."""
    if not path:
        return False
    base = posixpath.basename(path).lower()
    if base not in ENV_TEMPLATES and (base == ".env" or base.startswith(".env.")):
        return True
    return _matches(path, _SECRET)


def instructs_reviews(file_info: dict[str, Any]) -> bool:
    """Whether this change, a rename without a line of diff included, touches what later reviews are told:
    ``.rol/``, the repository's rules (service.load_repository_rules) and its review config."""
    return any(_matches(str(file_info.get(key) or ""), _TELLS_REVIEWS) for key in ("filename", "previous_filename"))


def has_generated_header(
    patch: str,
    removed: bool = False,
    first_lines: int = GENERATED_HEADER_LINES,
    base_only: bool = False,
    new_file: bool = False,
) -> bool:
    """Whether the patch shows a generator's header in the file's first ``first_lines`` lines.

    Only lines the patch carries count, so a header outside every hunk is not
    seen; the path patterns cover the rest. The new side is read (added and
    context lines); for a ``removed`` file, whose every line is deleted, the
    old side is. With ``base_only`` the notice must be in the file after the
    change and, unless the file is new (``new_file``: GitHub lists it as added),
    before it too (by the old side's lines): a pull request cannot take an
    existing hand-written file out of its own review by writing a generator's
    notice into it, a generated file whose notice the change rewrites (a
    version bump) stays generated, and one whose notice the change removes is
    reviewed.

    One pass reads the sides the answer needs. The pattern runs only on lines
    in the header, and the scan stops as soon as the answer is known: every
    side it needs has the notice or is past the header (hunks come in
    ascending order, so no later line can be in it), or one has neither.
    """
    # A side the answer does not need starts out satisfied.
    before = not (removed or (base_only and not new_file))
    after = removed
    old_line = new_line = None  # set together by the first hunk header
    # Lazily, one line at a time: an early stop leaves the rest unread. Only "\n" ends a line
    # (not splitlines): a U+2028 inside a diff line must not shift the count.
    for line in _LINE.finditer(patch):
        raw = line.group()
        hunk = _HUNK.match(raw)
        if hunk:
            old_line, new_line = int(hunk.group(1)), int(hunk.group(2))
        elif old_line is not None and not raw.startswith("\\"):
            kind = raw[:1]
            old_top = kind != "+" and old_line <= first_lines
            new_top = kind != "-" and new_line <= first_lines
            if (old_top or new_top) and GENERATED_HEADER.match(raw[1:1 + GENERATED_HEADER_CHARS]):
                before = before or old_top
                after = after or new_top
            if kind != "+":
                old_line += 1
            if kind != "-":
                new_line += 1
        else:
            continue
        if (before and after) or (not before and old_line > first_lines) or (not after and new_line > first_lines):
            break
    return before and after


@dataclasses.dataclass(frozen=True)
class ScopeSettings:
    """One repository's review scope, resolved from config (settings_for)."""

    exclude_categories: frozenset = frozenset(DEFAULT_EXCLUDE_CATEGORIES)
    include: tuple = ()  # compiled globs reviewed even when a category leaves them out
    exclude: tuple = ()  # compiled globs left out on top of the categories
    generated: tuple = ()  # compiled globs of the repository's own generated code (the generated category)
    exclude_comments: bool = False  # the agents are asked not to review comment text (render_prompt)


def fingerprint(settings: ScopeSettings) -> str:
    """The same text for the same scope, in every process: what a review keeps of the scope it used."""
    return json.dumps([
        sorted(settings.exclude_categories), *([glob.pattern for glob in globs] for globs in (settings.include, settings.exclude, settings.generated)),
        settings.exclude_comments])


@dataclasses.dataclass(frozen=True)
class Scope:
    """The files the agents read and the ones left out, each in GitHub's order."""

    reviewed: tuple  # GitHub file dicts
    excluded: tuple  # (path, reason)


def file_reason(
    file_info: dict[str, Any], settings: ScopeSettings, trust_header: Callable[[], bool] = lambda: True
) -> str | None:
    """Why the review leaves this file out, or None when the agents read it.

    Order: a secret path always; then the operator's ``exclude``; then
    ``include``, which beats every category; then the categories. A
    generator's notice in the patch makes an existing file generated only when
    ``trust_header()`` says so: GitHub's patch is three-dot, its old side the
    merge base, not the base branch now. It is asked only then, when the notice
    alone would leave an existing file out (service.review_pr asks GitHub for
    the merge base, once).
    """
    path = str(file_info.get("filename") or "")
    previous = str(file_info.get("previous_filename") or "")
    # A file renamed away from a secret name still carries that content in its patch.
    if is_secret_path(path) or is_secret_path(previous):
        return SECRET
    if _matches(path, settings.exclude):
        return CONFIGURED
    if _matches(path, settings.include):
        return None
    for category in CATEGORIES:
        if category not in settings.exclude_categories:
            continue
        if _matches(path, _CATEGORY_PATTERNS[category]) and not (category == DOCUMENTATION and _matches(path, _INSTRUCTIONS)):
            return category
        if category == GENERATED and _matches(path, settings.generated):
            return GENERATED
        status = file_info.get("status")
        if category == GENERATED and has_generated_header(
            str(file_info.get("patch") or ""), removed=status == "removed", base_only=True, new_file=status == "added"
        ) and (status == "added" or trust_header()):
            return GENERATED
    return None


def select_files(
    files: Iterable[dict[str, Any]], settings: ScopeSettings, trust_header: Callable[[], bool] = lambda: True
) -> Scope:
    reviewed = []
    excluded = []
    for file_info in files:
        reason = file_reason(file_info, settings, trust_header)
        if reason is None:
            reviewed.append(file_info)
        else:
            excluded.append((str(file_info.get("filename") or "<unknown>"), reason))
    return Scope(tuple(reviewed), tuple(excluded))


def files_not_read(scope: Scope, read: Iterable[str]) -> list:
    """Every changed file nobody read in full: ``[(path, reason)]``.

    ``read`` is the set of files whose whole diff a reviewer or the
    orchestrator opened (review_tools.Coverage). A binary file has no text to
    read (GitHub counts nothing added or deleted) and is always listed; a
    rename with no change has nothing to read and never is.

    The files that make the review partial come first, so a list cut for
    length still names them.
    """
    seen = frozenset(read)
    missing = list(scope.excluded)
    for file_info in scope.reviewed:
        path = str(file_info.get("filename") or "<unknown>")
        if has_text_diff(file_info):
            if path not in seen:
                missing.append((path, NOT_OPENED))
        elif file_info.get("status") != "renamed":
            missing.append((path, BINARY))
    return sorted(missing, key=lambda item: item[1] not in PARTIAL_REASONS)


def has_text_diff(file_info: dict[str, Any]) -> bool:
    """Whether GitHub shows, or counts, changed lines in the file."""
    return bool(file_info.get("patch") or _changed(file_info))


def patch_gaps(scope: Scope, unverified: Iterable[str] = ()) -> list:
    """The files under review GitHub sent no whole patch for: ``[(path, reason)]``.

    The reviewers open such a file with their own tools all the same; its lines
    may get no inline comment, and an approval, which rests on GitHub's own
    per-file patches, does not cover it. ``unverified`` names those whose patch
    in the pull request's diff could not be verified against the reviewed commits.
    """
    doubtful = frozenset(unverified)
    gaps = []
    for file_info in scope.reviewed:
        path = str(file_info.get("filename") or "<unknown>")
        if not file_info.get("patch"):
            if path in doubtful:
                gaps.append((path, UNVERIFIED))
            elif _changed(file_info):
                gaps.append((path, NO_PATCH))
        elif patch_incomplete(file_info):
            gaps.append((path, CUT_PATCH))
    return gaps


def _changed(file_info: dict[str, Any]) -> int:
    """The added plus deleted lines GitHub counts for a file."""
    try:
        return int(file_info.get("additions") or 0) + int(file_info.get("deletions") or 0)
    except (TypeError, ValueError):
        return 0


def patch_incomplete(file_info: dict[str, Any]) -> bool:
    """Whether GitHub's patch for a file carries fewer added and deleted lines than
    GitHub counts for it: no patch, or one GitHub cut short."""
    return _patch_lines(str(file_info.get("patch") or "")) < _changed(file_info)


def _patch_lines(patch: str) -> int:
    """The added and deleted lines a patch carries (inside hunks; ``+++x`` there is an added line)."""
    count = 0
    in_hunk = False
    for raw in patch.split("\n"):
        if raw.startswith("@@"):
            in_hunk = True
        elif in_hunk and raw[:1] in ("+", "-"):
            count += 1
    return count


def is_partial(not_read: Iterable[tuple]) -> bool:
    """Whether the agents skipped a file this review chose to read (cut, or no patch)."""
    return any(reason in PARTIAL_REASONS for _, reason in not_read)


def _string_list(value: Any, where: str) -> list:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ValueError(f"{where} must be a list of non-empty strings")
    return [item.strip() for item in value]


def _glob_list(value: Any, where: str) -> list:
    """A list of globs that compile: a bad one fails at startup, not in every review."""
    patterns = _string_list(value, where)
    for pattern in patterns:
        try:
            glob_regex(pattern)
        except re.error as exc:
            raise ValueError(f"{where}: {pattern!r} is not a valid glob ({exc})") from None
    return patterns


def _categories(value: Any, where: str) -> list:
    names = _string_list(value, where)
    unknown = sorted(set(names) - set(CATEGORIES))
    if unknown:
        raise ValueError(f"{where} names unknown categories {unknown}; use {list(CATEGORIES)}")
    return names


def _block(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    block: dict[str, Any] = {}
    if "exclude_categories" in raw:
        block["exclude_categories"] = _categories(raw["exclude_categories"], f"{where}.exclude_categories")
    for key in ("include", "exclude", "generated"):
        if key in raw:
            block[key] = _glob_list(raw[key], f"{where}.{key}")
    if len(block.get("generated", ())) > MAX_GENERATED_GLOBS:
        raise ValueError(f"{where}.generated holds more than {MAX_GENERATED_GLOBS} globs")
    if "exclude_comments" in raw:
        if not isinstance(raw["exclude_comments"], bool):
            raise ValueError(f"{where}.exclude_comments must be true or false")
        block["exclude_comments"] = raw["exclude_comments"]
    return block


#: JSON nested deeper than this is refused. Python up to 3.13 raised
#: RecursionError on such input; 3.14 parses it, so the depth is checked here.
JSON_MAX_DEPTH = 100

#: The only characters the depth count reads: brackets, and what opens, closes
#: or escapes inside a string. A character class never backtracks, so the scan
#: is one linear pass even over an unterminated string.
_JSON_DEPTH_CHARS = re.compile(r'[\[\]{}"\\]')
_JSON_SPACE = re.compile(r"[ \t\r\n]*")


def json_text_deeper_than(text: str, limit: int) -> bool:
    """Whether JSON text opens more than ``limit`` lists and objects inside each other.

    Read from the text, before ``json.loads``: the whole root value counts (a
    member a later duplicate key replaces too), memory stays constant, nothing
    recurses, and the time is linear in the text. Brackets inside strings do
    not count, and the scan ends where the root value closes (``json.loads``
    rejects anything after it). This is not a syntax check: only brackets
    outside strings count, so malformed text that goes past the limit is
    reported as too deep before ``json.loads`` sees it. Text within the limit,
    valid or not, is left to ``json.loads``, and so is text whose root is not a
    list or an object (``null [[[...``): nothing after a scalar is part of it.
    """
    start = _JSON_SPACE.match(text).end()  # an index, not a copy of the text
    if text[start:start + 1] not in ("[", "{"):
        return False
    depth = 0
    in_string = False
    escaped_at = -1  # the index a backslash in a string escapes
    for match in _JSON_DEPTH_CHARS.finditer(text, start):
        at, char = match.start(), match.group()
        if in_string:
            if at == escaped_at:
                continue
            if char == "\\":
                escaped_at = at + 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                return True
        elif char in "]}":
            depth -= 1
            if depth == 0:
                return False
    return False


def parse_repo_config(text: str) -> dict[str, Any]:
    """The scope keys of a repository's ``.github/rol.config`` (a JSON object), checked.

    Only ``exclude_comments`` and ``generated`` are read; a key starting with
    ``_`` is a comment. Any other key fails the file, so a misspelt one is
    reported instead of silently doing nothing. Raises ValueError.
    """
    where = REPO_CONFIG_PATH
    def no_constant(name: str) -> Any:
        raise ValueError(f"{name} is not JSON")

    if json_text_deeper_than(text, JSON_MAX_DEPTH):
        raise ValueError(f"{where} is nested too deeply (more than {JSON_MAX_DEPTH} levels)")
    try:
        raw = json.loads(text, parse_constant=no_constant)
    except ValueError as exc:
        raise ValueError(f"{where} is not valid JSON ({exc})") from None
    except RecursionError:
        raise ValueError(f"{where} is nested too deeply") from None
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a JSON object")
    unknown = sorted(str(key) for key in raw if not str(key).startswith("_") and key not in REPO_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"{where} has unknown keys {unknown}; use {list(REPO_CONFIG_KEYS)}")
    return _block({key: raw[key] for key in REPO_CONFIG_KEYS if key in raw}, where)


def describe_repo_config(block: dict[str, Any], settings: ScopeSettings) -> str:
    """What a repository's scope file asks for, in a few words (the review's header line).

    ``settings`` is the scope in effect: the comment switch says what the review
    did, and when the service's config overrode the file.
    """
    parts = []
    if "exclude_comments" in block:
        effective = settings.exclude_comments
        part = "comment text not reviewed" if effective else "comments reviewed"
        if effective != block["exclude_comments"]:
            part += " (the service config overrides the file)"
        parts.append(part)
    if block.get("generated"):
        count = len(block["generated"])
        parts.append(f"{count} generated-code glob{'s' if count != 1 else ''}")
    return ", ".join(parts) or "no scope keys"


def validate(config: dict[str, Any]) -> None:
    """Raise ValueError when ``config.review_scope`` has a bad shape. Absent means the defaults."""
    raw = config.get("review_scope")
    if raw is None:
        return
    _block(raw, "config.review_scope")
    per_repo = raw.get("repositories", {})
    if not isinstance(per_repo, dict):
        raise ValueError("config.review_scope.repositories must be an object keyed by owner/name")
    for repo, block in per_repo.items():
        if not isinstance(repo, str) or not _REPOSITORY.fullmatch(repo):
            raise ValueError(f"config.review_scope.repositories key {repo!r} is not owner/name")
        _block(block, f"config.review_scope.repositories[{repo}]")


def settings_for(config: dict[str, Any], repo: str, repo_config: dict[str, Any] | None = None) -> ScopeSettings:
    """The review scope of ``repo``.

    The global block, then the repository's own ``.github/rol.config``
    (``repo_config``, parse_repo_config), then the config's per-repository
    block: each key set later replaces the earlier one, except ``generated``,
    whose globs add up across all three. Repository keys compare
    case-insensitively, as GitHub names do. The config was validated at load
    time (validate).
    """
    raw = config.get("review_scope") or {}
    merged = _block(raw, "config.review_scope")
    generated = list(merged.get("generated", ()))
    layers = [repo_config or {}]
    for name, block in (raw.get("repositories") or {}).items():
        if name.lower() == str(repo).lower():
            layers.append(_block(block, f"config.review_scope.repositories[{name}]"))
    for layer in layers:
        merged.update(layer)
        generated.extend(layer.get("generated", ()))
    return ScopeSettings(
        exclude_categories=frozenset(merged.get("exclude_categories", DEFAULT_EXCLUDE_CATEGORIES)),
        include=_compile(merged.get("include", ())),
        exclude=_compile(merged.get("exclude", ())),
        generated=_compile(generated),
        exclude_comments=bool(merged.get("exclude_comments", False)),
    )
