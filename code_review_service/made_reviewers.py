"""The reviewers of one repository beside the configured ones: made by the orchestrator, or brought by the repository.

- **made**: the orchestrator writes a subject and instructions with the tool
  ``create_reviewer`` and may call it at once. With ``keep`` it is registered
  for the repository (store table ``repo_reviewers``) and offered in later
  reviews;
- **own**: ``.rol/reviewers/<id>.md`` at the base commit.

Such a reviewer is a configured one in everything but its origin: the same
review tools, answer format, model and checks. It is never a required one, it
cannot take the name of a configured one, and its instructions come before the
rules of the answer, which it cannot change. What is registered follows the
rules of memory (repo_memory.why_read_only): not for a pull request from a
fork, and only once the review is posted.

This module does no I/O. Standard library only (macOS's stock Python 3.9).
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

from . import repo_memory, timing

CREATE, RETIRE = "create_reviewer", "retire_reviewer"
TOOLS = (CREATE, RETIRE)

FOLDER = ".rol/reviewers/"
ID = re.compile(r"[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?")
MAX_SUBJECT_CHARS = 200
MIN_INSTRUCTIONS_CHARS = 80
MAX_INSTRUCTIONS_CHARS = 6_000
MAX_OWN_CHARS = 16_000
MAX_MADE = 3
MAX_KEPT = 12
MAX_OWN = 12
#: Names that stand for something else in a review: who leads it, its other runs and its phases.
RESERVED = frozenset({"orchestrator", "visual-outline", "executive-summary", "unknown", *timing.PHASES})

MADE, KEPT, OWN = "made", "kept", "own"


@dataclasses.dataclass(frozen=True)
class Reviewer:
    id: str
    subject: str
    instructions: str
    origin: str  # MADE in this review, KEPT from an earlier one, or the repository's OWN
    keep: bool = False
    why: str = ""
    pr: int = 0

    def about(self) -> str:
        """How the orchestrator reads it in the list of those it may call."""
        source = {
            MADE: "made in this review", OWN: f"the repository's own, {FOLDER}{self.id}.md",
            KEPT: "kept from an earlier review" + (f", #{self.pr}" if self.pr else ""),
        }[self.origin]
        return f"{self.subject} ({source})"


def check(name: Any, subject: Any, instructions: Any, taken: Iterable[str] = ()) -> Tuple[str, str, str]:
    """A reviewer as it may be made; ValueError says what is wrong with it."""
    reviewer = str(name or "").strip()
    if not ID.fullmatch(reviewer):
        raise ValueError("an id is up to 40 lower-case letters, digits and hyphens and begins with a letter, such as migration-order")
    if reviewer in RESERVED or reviewer in taken:
        raise ValueError(f"{reviewer} is the name of a configured reviewer or of a part of the review: choose another one")
    line, text = " ".join(repo_memory.clean(subject).split()), repo_memory.clean(instructions)
    if not line or len(line) > MAX_SUBJECT_CHARS:
        raise ValueError(f"the subject is one line of up to {MAX_SUBJECT_CHARS} characters: what it looks at")
    if not MIN_INSTRUCTIONS_CHARS <= len(text) <= MAX_INSTRUCTIONS_CHARS:
        raise ValueError(f"the instructions have {MIN_INSTRUCTIONS_CHARS} to {MAX_INSTRUCTIONS_CHARS} characters; yours have {len(text)}")
    if repo_memory.credential_in(line, text):
        raise ValueError("that looks like a credential: no reviewer holds one")
    return reviewer, line, text


def own_reviewers(files: Mapping[str, str], taken: Iterable[str]) -> Tuple[List[Reviewer], List[str]]:
    """The reviewers under ``.rol/reviewers/`` and what was left out, with the reason."""
    found: List[Reviewer] = []
    notes: List[str] = []
    names = set(taken) | RESERVED
    for path in sorted(files):
        if not path.startswith(FOLDER) or not path.endswith(".md"):
            continue
        name, text = path[len(FOLDER):-3], repo_memory.clean(files[path])
        if not ID.fullmatch(name):
            notes.append(f"{path} is no reviewer: its name is not of lower-case letters, digits and hyphens")
        elif name in names:
            notes.append(f"{path} is not used: {name} is the name of a configured reviewer or of a part of the review")
        elif not text:
            notes.append(f"{path} is empty")
        elif len(found) >= MAX_OWN:
            notes.append(f"{path} is not used: more than {MAX_OWN} files")
        else:
            found.append(Reviewer(name, repo_memory.hook_of(text), text[:MAX_OWN_CHARS], OWN))
    return found, notes


class Roster:
    """Who can be called beside the configured reviewers in one review, and what it registers for later ones.

    ``taken`` are the ids of every configured agent, also of those this
    repository does not use. ``read_only`` says why nothing can be registered.
    ``on_made`` is told of each reviewer before it can be called.
    """

    def __init__(
        self, kept: Sequence[Mapping[str, Any]] = (), own: Sequence[Reviewer] = (), taken: Iterable[str] = (), read_only: str = "",
        on_made: Callable[[Reviewer], None] = lambda reviewer: None,
    ) -> None:
        self._taken = frozenset(taken)
        self.read_only = read_only
        self.on_made = on_made
        self._reviewers: Dict[str, Reviewer] = {item.id: item for item in own if item.id not in self._taken}
        self._kept = {str(row["id"]) for row in kept}
        self._off = {str(row["id"]) for row in kept if not row.get("enabled", True)}
        for row in kept:
            if row.get("enabled", True) and str(row["id"]) not in self._reviewers and str(row["id"]) not in self._taken | RESERVED:
                self._reviewers[str(row["id"])] = Reviewer(
                    str(row["id"]), str(row["subject"]), str(row["instructions"]), KEPT, pr=int(row.get("pr") or 0))
        self._made: Dict[str, Reviewer] = {}
        self._retired: Dict[str, str] = {}

    @property
    def reviewers(self) -> List[Reviewer]:
        return list(self._reviewers.values())

    @property
    def made(self) -> List[Reviewer]:
        return list(self._made.values())

    @property
    def retired(self) -> Dict[str, str]:
        return dict(self._retired)

    def ids(self) -> frozenset:
        return frozenset(self._reviewers) | frozenset(self._retired)

    def edits(self) -> List[Dict[str, Any]]:
        """What to register once the review is posted (dashboard_store.write_reviewers)."""
        return [
            *({"id": name, "delete": True, "why": why} for name, why in self._retired.items()),
            *({"id": item.id, "subject": item.subject, "instructions": item.instructions, "why": item.why}
              for item in self._made.values() if item.keep),
        ]

    # ------------------------------------------------------------------ tools
    def definitions(self) -> List[Dict[str, Any]]:
        create = {
            "name": CREATE,
            "description": (
                "Make a reviewer for a look at this change that none on the list has. You can call it with run_reviewers right "
                f"away; it gets the same tools as the others. At most {MAX_MADE} in a review."
                + ("" if self.read_only else " With keep, later reviews of this repository can call it too.")
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "lower-case letters, digits and hyphens, such as migration-order"},
                    "subject": {"type": "string", "description": f"one line, up to {MAX_SUBJECT_CHARS} characters: what it looks at"},
                    "instructions": {
                        "type": "string",
                        "description": (
                            f"up to {MAX_INSTRUCTIONS_CHARS} characters: what to look for and how to tell that it is wrong, with the facts "
                            "about this repository it needs. What is special about this one change goes into the assignment instead"
                        ),
                    },
                    "keep": {
                        "type": "boolean",
                        "description": "register it for later reviews of this repository: only when changes like this one will come again",
                    },
                    "why": {"type": "string", "description": "one sentence: what the reviewers on the list would miss"},
                },
                "required": ["id", "subject", "instructions", "keep", "why"],
            },
        }
        if self.read_only:
            return [create]
        return [create, {
            "name": RETIRE,
            "description": "Unregister a reviewer kept from an earlier review: it finds nothing useful, or another one covers its subject.",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "why": {"type": "string", "description": "one sentence"}},
                "required": ["id", "why"],
            },
        }]

    def call(self, name: str, args: Mapping[str, Any]) -> Tuple[str, bool]:
        """``(answer, is_error)`` of one of ``TOOLS``."""
        try:
            return (self._retire(args) if name == RETIRE else self._create(args)), False
        except ValueError as exc:
            return str(exc), True

    def _create(self, args: Mapping[str, Any]) -> str:
        reviewer, subject, instructions = check(args.get("id"), args.get("subject"), args.get("instructions"), self._taken)
        if reviewer in self._off:
            raise ValueError(f"{reviewer} was switched off by an admin of this repository: do without it")
        why = " ".join(repo_memory.clean(args.get("why")).split())[:repo_memory.MAX_WHY_CHARS]
        if not why:
            raise ValueError("say why: what would the reviewers on the list miss")
        known = self._reviewers.get(reviewer)
        if known is not None and known.origin == OWN:
            raise ValueError(f"{reviewer} is the repository's own reviewer: call it, or choose another id")
        if reviewer not in self._made and len(self._made) >= MAX_MADE:
            raise ValueError(f"a review makes at most {MAX_MADE} reviewers")
        keep = args.get("keep") is True
        if keep and not self.read_only:
            kept = (self._kept - set(self._retired)) | {item.id for item in self._made.values() if item.keep}
            if reviewer not in kept and len(kept) >= MAX_KEPT:
                raise ValueError(f"this repository keeps {MAX_KEPT} reviewers already: retire one first, or make this one without keep")
        made = Reviewer(reviewer, subject, instructions, MADE, keep=keep and not self.read_only, why=why)
        self.on_made(made)
        self._retired.pop(reviewer, None)
        self._made[reviewer] = self._reviewers[reviewer] = made
        if made.keep:
            return f"{reviewer} can be called now; it is registered for later reviews when this one is posted"
        return f"{reviewer} can be called now, in this review only" + (f": {self.read_only}" if keep else "")

    def _retire(self, args: Mapping[str, Any]) -> str:
        if self.read_only:
            raise ValueError(f"nothing can be changed for later reviews: {self.read_only}")
        reviewer = str(args.get("id") or "").strip()
        why = " ".join(repo_memory.clean(args.get("why")).split())[:repo_memory.MAX_WHY_CHARS]
        if reviewer not in self._kept or reviewer in self._made:
            raise ValueError(f"{reviewer[:60]!r} is not a reviewer kept from an earlier review")
        if not why:
            raise ValueError("say why in one sentence")
        self._retired[reviewer] = why
        self._reviewers.pop(reviewer, None)
        return f"{reviewer} is no longer offered; it is unregistered when this review is posted"


def made_lines(roster: Roster, plain: Callable[[str], str] = lambda text: text) -> List[str]:
    """What the posted review says about the reviewers it made or retired; nothing when there are none."""
    lines = [f"- `{item.id}`: {plain(item.subject.rstrip('.'))}. " + ("It is kept for later reviews of this repository." if item.keep else "For this review only.")
             for item in roster.made]
    lines += [f"- `{name}` was retired: {plain(why)}" for name, why in roster.retired.items()]
    return ["Reviewers the orchestrator made or changed:", *lines] if lines else []
