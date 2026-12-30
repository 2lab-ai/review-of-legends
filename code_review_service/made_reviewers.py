"""The reviewers of one repository beside the configured ones: made by the orchestrator, or brought by the repository.

- **made**: the orchestrator writes a subject and instructions with the tool
  ``create_reviewer`` and may call it at once. With ``keep`` it is registered
  for the repository (store table ``repo_notes``) and offered in later
  reviews;
- **own**: ``.rol/reviewers/<id>.md`` at the base commit.

Such a reviewer is a configured one in everything but its origin: the same
review tools, answer format, model and checks. It is never a required one, it
cannot take the name of a configured one, and its instructions come before the
rules of the answer, which it cannot change. What is registered follows the
rules of memory (repo_memory.why_read_only): not for a pull request from a
fork, and only once the review is posted. One that has been called in a review
keeps its instructions to its end (review_session): a second answer under the
same name must not make up for a failed look at something else.

This module does no I/O. Standard library only (macOS's stock Python 3.9).
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

from . import repo_memory, timing

CREATE, RETIRE = "create_reviewer", "retire_reviewer"
TOOLS = (CREATE, RETIRE)
KIND = "reviewer"  # in the store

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
    if repo_memory.credential_in(reviewer, line, text):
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

    ``kept`` are the registered ones, ``{"name", "hook", "text", "revision",
    "enabled", "pr"}``. ``taken`` are the ids of every configured agent, also
    of those that are switched off or that this repository does not use.
    ``read_only`` says why nothing can be registered. Without ``can_make`` it
    offers the reviewers it has and no tool. ``on_made`` is told of each
    reviewer before it can be called.
    """

    def __init__(
        self, kept: Sequence[Mapping[str, Any]] = (), own: Sequence[Reviewer] = (), taken: Iterable[str] = (), read_only: str = "",
        can_make: bool = True, on_made: Callable[[Reviewer], None] = lambda reviewer: None,
    ) -> None:
        self._taken = frozenset(taken)
        self.read_only = read_only
        self.can_make = can_make
        self.on_made = on_made
        self._reviewers: Dict[str, Reviewer] = {item.id: item for item in own if item.id not in self._taken}
        self._kept = {str(row["name"]): int(row.get("revision") or 0) for row in kept}
        self._off = {str(row["name"]) for row in kept if not row.get("enabled", True)}
        for row in kept:
            name = str(row["name"])
            if name not in self._off and name not in self._reviewers and name not in self._taken | RESERVED:
                self._reviewers[name] = Reviewer(name, str(row["hook"]), str(row["text"]), KEPT, pr=int(row.get("pr") or 0))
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

    def used(self, called: Iterable[str]) -> List[Tuple[str, int]]:
        """The kept reviewers among ``called``, each with the revision that ran."""
        return [(item.id, self._kept[item.id]) for item in self.reviewers if item.origin == KEPT and item.id in called]

    def staged(self) -> List[str]:
        """What this review registers or retires so far (as repo_memory.Memory.staged)."""
        return [*(f"- register the reviewer {item.id}: {item.why}" for item in self.made if item.keep),
                *(f"- retire the reviewer {name}: {why}" for name, why in self._retired.items())]

    def edits(self) -> List[Dict[str, Any]]:
        """What to register once the review is posted (dashboard_store.write_repo_notes)."""
        def row(name: str, why: str, **what: Any) -> Dict[str, Any]:
            return {"kind": KIND, "name": name, "revision": self._kept.get(name, 0), "why": why, **what}

        return [*(row(name, why, delete=True) for name, why in self._retired.items()),
                *(row(item.id, item.why, hook=item.subject, text=item.instructions) for item in self._made.values() if item.keep)]

    # ------------------------------------------------------------------ tools
    def definitions(self) -> List[Dict[str, Any]]:
        if not self.can_make:
            return []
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
            "description": (
                "Unregister a reviewer kept from an earlier review: it finds nothing useful, or another one covers its subject. "
                "One made in this review is then for this review only."),
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "why": {"type": "string", "description": "one sentence"}},
                "required": ["id", "why"],
            },
        }]

    def call(self, name: str, args: Mapping[str, Any]) -> Tuple[str, bool]:
        """``(answer, is_error)`` of one of ``TOOLS``."""
        if not self.can_make:
            return "no reviewer can be made or changed in this review", True
        try:
            return (self._retire(args) if name == RETIRE else self._create(args)), False
        except ValueError as exc:
            return str(exc), True

    def _create(self, args: Mapping[str, Any]) -> str:
        reviewer, subject, instructions = check(args.get("id"), args.get("subject"), args.get("instructions"), self._taken)
        if reviewer in self._off:
            raise ValueError(f"{reviewer} was switched off by an admin of this repository: do without it")
        why = repo_memory.reason(args.get("why"), "what would the reviewers on the list miss")
        known = self._reviewers.get(reviewer)
        if known is not None and known.origin == OWN:
            raise ValueError(f"{reviewer} is the repository's own reviewer: call it, or choose another id")
        if reviewer not in self._made and len(self._made) >= MAX_MADE:
            raise ValueError(f"a review makes at most {MAX_MADE} reviewers")
        keep = args.get("keep") is True
        if keep and not self.read_only:
            kept = (set(self._kept) - set(self._retired)) | {item.id for item in self._made.values() if item.keep} | {reviewer}
            if len(kept) > MAX_KEPT:
                raise ValueError(f"this repository keeps {MAX_KEPT} reviewers already: retire one first, or make this one without keep")
        made = Reviewer(reviewer, subject, instructions, MADE, keep=keep and not self.read_only, why=why)
        self.on_made(made)
        if made.keep:
            self._retired.pop(reviewer, None)  # it takes the place of the one that was retired
        self._made[reviewer] = self._reviewers[reviewer] = made
        if made.keep:
            return f"{reviewer} can be called now; it is registered for later reviews when this one is posted"
        return f"{reviewer} can be called now, in this review only" + (f": {self.read_only}" if keep else "")

    def _retire(self, args: Mapping[str, Any]) -> str:
        if self.read_only:
            raise ValueError(f"nothing can be changed for later reviews: {self.read_only}")
        reviewer = str(args.get("id") or "").strip()
        known = self._reviewers.get(reviewer)
        # One an admin switched off, or whose name a configured or an own one has now, is not on the list: it is left to people.
        if known is None or known.origin != KEPT and not known.keep:
            raise ValueError(f"{reviewer[:60]!r} is not a reviewer kept from an earlier review")
        why = repo_memory.reason(args.get("why"), "what does it cost to keep it")
        if reviewer in self._kept:
            self._retired[reviewer] = why
        if known.origin == MADE:
            self._made[reviewer] = self._reviewers[reviewer] = dataclasses.replace(known, keep=False)
            return f"{reviewer} is for this review only"
        del self._reviewers[reviewer]
        return f"{reviewer} is no longer offered; it is unregistered when this review is posted"


def made_lines(roster: Roster, plain: Callable[[str], str] = lambda text: text) -> List[str]:
    """What the posted review says about the reviewers it made or retired; nothing when there are none."""
    lines = [f"- `{item.id}`: {plain(item.subject.rstrip('.'))}. " + ("To be kept for later reviews of this repository." if item.keep else "For this review only.")
             for item in roster.made]
    lines += [f"- `{name}` is to be retired: {plain(why)}" for name, why in roster.retired.items()]
    return ["Reviewers the orchestrator made or changed:", *lines] if lines else []
